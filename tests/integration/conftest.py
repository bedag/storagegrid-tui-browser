"""Fixtures for the opt-in live-grid tests (``pytest -m integration``).

All variables must be set, otherwise the tests are skipped. The tenant is checked
against the grid API: only tenants whose name starts with ``sgbrowser-test`` are used.
"""

from __future__ import annotations

import os
import threading
import uuid
from dataclasses import dataclass, field

import pytest
from botocore.exceptions import ClientError

from sgbrowser.credentials import TenantSession, make_s3_client, try_create_temp_key
from sgbrowser.deleter import delete_bucket
from sgbrowser.mgmt_api import MgmtClient

TEST_TENANT_PREFIX = "sgbrowser-test"
BUCKET_PREFIX = "sgbrowser-test-"
_GONE_CODES = ("NoSuchBucket", "404", "NotFound")
REQUIRED_VARS = (
    "SGB_IT_ADMIN_URL",
    "SGB_IT_S3_URL",
    "SGB_IT_ACCOUNT_ID",
    "SGB_IT_TENANT_USER",
    "SGB_IT_TENANT_PASSWORD",
    "SGB_IT_GRID_USER",
    "SGB_IT_GRID_PASSWORD",
)


@dataclass(frozen=True)
class ItEnv:
    admin_url: str
    s3_url: str
    account_id: str
    tenant_user: str
    tenant_password: str = field(repr=False)
    grid_user: str
    grid_password: str = field(repr=False)
    verify_tls: bool


@pytest.fixture(scope="session")
def it_env() -> ItEnv:
    missing = [v for v in REQUIRED_VARS if not os.environ.get(v)]
    if missing:
        pytest.skip("Integrationstests: Variablen fehlen: " + ", ".join(missing))
    return ItEnv(
        admin_url=os.environ["SGB_IT_ADMIN_URL"],
        s3_url=os.environ["SGB_IT_S3_URL"],
        account_id=os.environ["SGB_IT_ACCOUNT_ID"],
        tenant_user=os.environ["SGB_IT_TENANT_USER"],
        tenant_password=os.environ["SGB_IT_TENANT_PASSWORD"],
        grid_user=os.environ["SGB_IT_GRID_USER"],
        grid_password=os.environ["SGB_IT_GRID_PASSWORD"],
        verify_tls=os.environ.get("SGB_IT_VERIFY_TLS", "1") != "0",
    )


@pytest.fixture(scope="session")
def grid_mgmt(it_env: ItEnv):
    mgmt = MgmtClient(it_env.admin_url, it_env.verify_tls)
    try:
        mgmt.check_api_version()
        mgmt.login(it_env.grid_user, it_env.grid_password)
        yield mgmt
    finally:
        mgmt.logout()
        mgmt.close()


@pytest.fixture(scope="session")
def test_tenant(it_env: ItEnv, grid_mgmt: MgmtClient):
    """Safety guard: refuses to run against anything but a ``sgbrowser-test*`` tenant."""
    account = next((a for a in grid_mgmt.list_accounts() if a.id == it_env.account_id), None)
    if account is None or not account.name.startswith(TEST_TENANT_PREFIX):
        pytest.exit("Integrationstests nur gegen Test-Tenant sgbrowser-test*", returncode=3)
    return account


@pytest.fixture(scope="session")
def tenant_session(it_env: ItEnv, test_tenant):
    mgmt = MgmtClient(it_env.admin_url, it_env.verify_tls)
    session: TenantSession | None = None
    key_id: str | None = None
    try:
        mgmt.login(it_env.tenant_user, it_env.tenant_password, it_env.account_id)
        temp = try_create_temp_key(mgmt, hours=1)
        if temp is None:
            pytest.fail("Tenant-User darf keine S3-Keys anlegen ('Manage own S3 credentials')")
        creds, key_id = temp
        s3 = make_s3_client(it_env.s3_url, creds, it_env.verify_tls, max_pool=32)
        session = TenantSession(it_env.account_id, mgmt, creds, key_id, s3)
        yield session
    finally:
        if session is not None:
            session.close()  # deletes the temp key, logs out, closes the client
        else:
            if key_id is not None:
                try:
                    mgmt.delete_s3_key(key_id)
                except Exception:
                    pass
            mgmt.logout()
            mgmt.close()


@pytest.fixture
def make_bucket(tenant_session: TenantSession, request):
    """Create ``sgbrowser-test-<uuid8>`` buckets; always removed (with bypass) afterwards.

    Only buckets created through this factory are ever deleted.
    """
    created: list[str] = []

    def factory(*, versioning: bool = False, object_lock: bool = False) -> str:
        name = f"{BUCKET_PREFIX}{uuid.uuid4().hex[:8]}"
        s3 = tenant_session.s3
        kwargs: dict = {"Bucket": name}
        if object_lock:
            kwargs["ObjectLockEnabledForBucket"] = True
        try:
            s3.create_bucket(**kwargs)
        except ClientError as exc:
            if object_lock:
                pytest.skip(f"Grid lehnt Object-Lock-Bucket ab: {exc}")
            raise
        created.append(name)
        if versioning and not object_lock:  # object-lock buckets are versioned already
            s3.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
        return name

    def cleanup() -> None:
        s3 = tenant_session.s3
        left_over: list[str] = []
        for name in created:
            assert name.startswith(BUCKET_PREFIX)
            try:
                result = delete_bucket(
                    s3,
                    name,
                    workers=16,
                    bypass_governance=True,
                    cancel=threading.Event(),
                    on_progress=lambda p: None,
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") in _GONE_CODES:
                    continue  # already gone (e.g. deleted by the test itself)
                left_over.append(f"{name}: {exc}")
                continue
            if not result.bucket_deleted:
                left_over.append(
                    f"{name}: {len(result.skipped)} übersprungen, Fehler {result.bucket_error}"
                )
        if left_over:
            pytest.fail("Test-Buckets nicht aufgeräumt: " + "; ".join(left_over))

    request.addfinalizer(cleanup)
    return factory
