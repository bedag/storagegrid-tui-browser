from __future__ import annotations

from datetime import datetime, timezone

import pytest

from sgbrowser.credentials import S3Credentials, TenantSession, make_s3_client, try_create_temp_key
from sgbrowser.mgmt_api import ApiError, PermissionDeniedError, S3KeyInfo


class FakeMgmt:
    def __init__(
        self,
        *,
        create_error: Exception | None = None,
        delete_error: Exception | None = None,
    ):
        self.create_error = create_error
        self.delete_error = delete_error
        self.created_expires: list[datetime] = []
        self.deleted: list[str] = []
        self.logout_calls = 0
        self.close_calls = 0

    def create_s3_key(self, expires: datetime) -> S3KeyInfo:
        self.created_expires.append(expires)
        if self.create_error is not None:
            raise self.create_error
        return S3KeyInfo(id="id1", access_key="AK", secret_key="SK")

    def delete_s3_key(self, key_id: str) -> None:
        self.deleted.append(key_id)
        if self.delete_error is not None:
            raise self.delete_error

    def logout(self) -> None:
        self.logout_calls += 1

    def close(self) -> None:
        self.close_calls += 1


NOW = datetime(2026, 11, 17, 10, 0, tzinfo=timezone.utc)


def test_temp_key_created_with_expiry():
    mgmt = FakeMgmt()

    result = try_create_temp_key(mgmt, hours=8, now=NOW)

    assert mgmt.created_expires == [datetime(2026, 11, 17, 18, 0, tzinfo=timezone.utc)]
    assert result == (S3Credentials("AK", "SK"), "id1")


def test_temp_key_permission_denied_returns_none():
    mgmt = FakeMgmt(create_error=PermissionDeniedError(403, "forbidden"))

    assert try_create_temp_key(mgmt, hours=8, now=NOW) is None


def test_temp_key_other_api_errors_propagate():
    mgmt = FakeMgmt(create_error=ApiError(500, "boom"))

    with pytest.raises(ApiError, match="boom"):
        try_create_temp_key(mgmt, hours=8, now=NOW)


def test_close_deletes_temp_key_and_logs_out():
    mgmt = FakeMgmt()
    session = TenantSession(
        "acc1", mgmt, S3Credentials("AK", "SK"), "id1", s3=object()
    )

    session.close()

    assert mgmt.deleted == ["id1"]
    assert mgmt.logout_calls == 1
    assert mgmt.close_calls == 1


def test_close_manual_keys_does_not_delete_key():
    mgmt = FakeMgmt()
    session = TenantSession(
        "acc1", mgmt, S3Credentials("AK", "SK"), None, s3=object()
    )

    session.close()

    assert mgmt.deleted == []
    assert mgmt.logout_calls == 1
    assert mgmt.close_calls == 1


def test_close_is_idempotent_and_swallows_errors():
    mgmt = FakeMgmt(delete_error=ApiError(500, "cannot delete"))
    session = TenantSession(
        "acc1", mgmt, S3Credentials("AK", "SK"), "id1", s3=object()
    )

    session.close()
    session.close()

    assert mgmt.deleted == ["id1"]
    assert mgmt.logout_calls == 1
    assert mgmt.close_calls == 1


def test_secret_not_in_repr():
    creds = S3Credentials("AK", "TOPSECRET")

    assert "TOPSECRET" not in repr(creds)
    assert "TOPSECRET" not in repr(TenantSession(
        "acc1", FakeMgmt(), creds, None, s3=object()
    ))


def test_make_s3_client_path_style():
    client = make_s3_client(
        "https://s3.example.test:10443",
        S3Credentials("AK", "SK"),
        verify_tls=False,
        max_pool=4,
    )

    assert client.meta.config.s3["addressing_style"] == "path"
    assert client.meta.endpoint_url == "https://s3.example.test:10443"
    assert client.meta.region_name == "us-east-1"


class _Sent(Exception):
    """Stops a request right before it would go on the wire."""


def _capture_headers(client, operation: str) -> dict:
    seen: dict = {}

    def stop(request, **kwargs):
        seen["headers"] = dict(request.headers)
        seen["body"] = request.body
        raise _Sent

    client.meta.events.register(f"before-send.s3.{operation}", stop)
    return seen


def test_delete_objects_sends_content_md5():
    # StorageGRID requires Content-MD5 on DeleteObjects; boto3 >= 1.36 only sends CRC32.
    import base64
    import hashlib

    client = make_s3_client(
        "https://s3.example.test", S3Credentials("AK", "SK"), verify_tls=True, max_pool=4
    )
    seen = _capture_headers(client, "DeleteObjects")

    with pytest.raises(_Sent):
        client.delete_objects(Bucket="bk", Delete={"Objects": [{"Key": "a"}], "Quiet": True})

    body = seen["body"]
    body = body if isinstance(body, bytes) else body.encode()
    expected = base64.b64encode(hashlib.md5(body).digest()).decode()
    md5 = seen["headers"].get("Content-MD5")
    assert md5 is not None
    assert (md5.decode() if isinstance(md5, bytes) else md5) == expected
    assert client.meta.config.request_checksum_calculation == "when_required"
    assert client.meta.config.response_checksum_validation == "when_required"


def test_other_operations_get_no_content_md5():
    client = make_s3_client(
        "https://s3.example.test", S3Credentials("AK", "SK"), verify_tls=True, max_pool=4
    )
    seen = _capture_headers(client, "ListObjectVersions")

    with pytest.raises(_Sent):
        client.list_object_versions(Bucket="bk")

    assert "Content-MD5" not in seen["headers"]


def test_make_s3_client_ignores_proxy_environment(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    client = make_s3_client("https://s3.example:10443", S3Credentials("AK", "SK"), True, 4)
    proxy_config = client._endpoint.http_session._proxy_config
    assert proxy_config.proxy_url_for("https://s3.example:10443/bucket") is None
    assert proxy_config.proxy_url_for("http://s3.example/bucket") is None
