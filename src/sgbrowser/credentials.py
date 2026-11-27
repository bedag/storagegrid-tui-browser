"""S3 client factory and tenant session with temporary S3 keys."""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import boto3
from botocore.config import Config

from sgbrowser.mgmt_api import MgmtClient, PermissionDeniedError

# boto3 clients have no importable runtime type; keep the annotation honest.
S3Client = Any

_REGION = "us-east-1"


@dataclass(frozen=True)
class S3Credentials:
    access_key: str
    secret_key: str = field(repr=False)


def make_s3_client(
    endpoint_url: str,
    creds: S3Credentials,
    verify_tls: bool,
    max_pool: int,
) -> S3Client:
    """Build a boto3 S3 client with explicit credentials (no AWS env/config needed)."""
    client = boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=creds.access_key,
        aws_secret_access_key=creds.secret_key,
        region_name=_REGION,
        verify=verify_tls,
        config=Config(
            s3={"addressing_style": "path"},
            max_pool_connections=max_pool,
            retries={"max_attempts": 5, "mode": "standard"},
            # Only checksums the API requires; no flexible checksums on every request.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            # Empty map = connect directly; botocore would otherwise take
            # HTTP(S)_PROXY from the environment (same reason as MgmtClient).
            proxies={},
        ),
    )
    client.meta.events.register("before-sign.s3.DeleteObjects", _add_content_md5)
    return client


def _add_content_md5(request, **kwargs) -> None:
    """DeleteObjects needs Content-MD5 on StorageGRID; boto3 >= 1.36 only sends a CRC32.

    Runs before signing, so the header is covered by the signature.
    """
    if "Content-MD5" in request.headers:
        return
    body = request.body or b""
    if isinstance(body, str):
        body = body.encode("utf-8")
    elif not isinstance(body, bytes):  # file-like body
        pos = body.tell()
        data = body.read()
        body.seek(pos)
        body = data
    request.headers["Content-MD5"] = base64.b64encode(hashlib.md5(body).digest()).decode("ascii")


def try_create_temp_key(
    mgmt: MgmtClient, hours: int, now: datetime | None = None
) -> tuple[S3Credentials, str] | None:
    """Create a temporary S3 key valid for `hours`.

    Returns (credentials, key_id), or None if the user may not create keys.
    Other API errors are propagated.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=hours)
    try:
        info = mgmt.create_s3_key(expires)
    except PermissionDeniedError:
        return None
    return S3Credentials(info.access_key, info.secret_key), info.id


class TenantSession:
    """An open tenant: S3 client plus the cleanup owed when the session ends."""

    def __init__(
        self,
        account_id: str,
        mgmt: MgmtClient,
        creds: S3Credentials,
        temp_key_id: str | None,
        s3: S3Client,
    ):
        self.account_id = account_id
        self.mgmt = mgmt
        self.s3 = s3
        self._creds = creds
        self._temp_key_id = temp_key_id
        self._closed = False

    def close(self) -> None:
        """Delete the temporary key (if any) and log out. Idempotent; errors are swallowed."""
        if self._closed:
            return
        self._closed = True
        if self._temp_key_id is not None:
            try:
                self.mgmt.delete_s3_key(self._temp_key_id)
            except Exception:  # cleanup must keep going on shutdown paths
                pass
        try:
            self.mgmt.logout()
        except Exception:  # cleanup must keep going on shutdown paths
            pass
        try:
            self.mgmt.close()
        except Exception:  # cleanup must keep going on shutdown paths
            pass
