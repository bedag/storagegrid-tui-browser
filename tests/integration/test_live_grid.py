"""Live tests against a dedicated StorageGRID test tenant (opt-in, ``-m integration``)."""

from __future__ import annotations

import base64
import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError

from sgbrowser.credentials import try_create_temp_key
from sgbrowser.deleter import DeleteProgress, delete_bucket
from sgbrowser.mgmt_api import MgmtClient
from sgbrowser.objects import PageCursor, fetch_lock_info, list_page

pytestmark = pytest.mark.integration

_KEYS_PATH = "/api/v4/org/users/current-user/s3-access-keys"


def _bucket_gone(s3, bucket: str) -> bool:
    try:
        s3.head_bucket(Bucket=bucket)
    except ClientError as exc:
        return exc.response["Error"]["Code"] in ("404", "NoSuchBucket", "NotFound")
    return False


def test_api_version_and_login(it_env, grid_mgmt):
    mgmt = MgmtClient(it_env.admin_url, it_env.verify_tls)
    try:
        mgmt.check_api_version()  # raises if API v4 is unsupported
    finally:
        mgmt.close()
    assert grid_mgmt.list_accounts()  # the grid login from the fixture works


def test_temp_key_create_and_delete(it_env, test_tenant):
    mgmt = MgmtClient(it_env.admin_url, it_env.verify_tls)
    try:
        mgmt.login(it_env.tenant_user, it_env.tenant_password, it_env.account_id)
        temp = try_create_temp_key(mgmt, hours=1)
        assert temp is not None, "Tenant-User braucht 'Manage own S3 credentials'"
        _, key_id = temp
        try:
            ids = [str(k["id"]) for k in mgmt._request("GET", _KEYS_PATH) or []]
            assert key_id in ids
        finally:
            mgmt.delete_s3_key(key_id)
        ids = [str(k["id"]) for k in mgmt._request("GET", _KEYS_PATH) or []]
        assert key_id not in ids
    finally:
        mgmt.logout()
        mgmt.close()


def test_list_accounts_and_usage(it_env, grid_mgmt, test_tenant):
    accounts = grid_mgmt.list_accounts()
    assert any(a.id == it_env.account_id for a in accounts)
    usage = grid_mgmt.account_usage(it_env.account_id)
    assert usage.object_count >= 0
    assert usage.data_bytes >= 0
    assert isinstance(usage.buckets, list)


def test_delete_versioned_bucket_end_to_end(tenant_session, make_bucket):
    s3 = tenant_session.s3
    bucket = make_bucket(versioning=True)
    keys = [f"obj-{i:05d}" for i in range(2000)]

    def put_twice(key: str) -> None:
        s3.put_object(Bucket=bucket, Key=key, Body=b"v1")
        s3.put_object(Bucket=bucket, Key=key, Body=b"v2")

    with ThreadPoolExecutor(max_workers=32) as pool:
        list(pool.map(put_twice, keys))

    last: list[DeleteProgress] = []
    started = time.monotonic()
    result = delete_bucket(
        s3,
        bucket,
        workers=16,
        bypass_governance=False,
        cancel=threading.Event(),
        on_progress=last.append,
    )
    elapsed = time.monotonic() - started
    print(f"\ndelete_bucket: {result.deleted} Versionen in {elapsed:.1f}s")
    assert result.bucket_deleted, result
    assert not result.skipped
    assert result.deleted == 4000
    assert _bucket_gone(s3, bucket)


def test_delete_unversioned_multi_page_bucket_end_to_end(tenant_session, make_bucket):
    # Unversioned listings page with VersionId "null"; pagination must not send an
    # empty version-id-marker (InvalidArgument) nor restart from the top.
    s3 = tenant_session.s3
    bucket = make_bucket(versioning=False)
    keys = [f"obj-{i:05d}" for i in range(1500)]
    with ThreadPoolExecutor(max_workers=32) as pool:
        list(pool.map(lambda k: s3.put_object(Bucket=bucket, Key=k, Body=b"x"), keys))

    result = delete_bucket(
        s3,
        bucket,
        workers=16,
        bypass_governance=False,
        cancel=threading.Event(),
        on_progress=lambda p: None,
    )
    assert result.bucket_deleted, result
    assert not result.skipped
    assert result.deleted == 1500
    assert _bucket_gone(s3, bucket)


def test_object_lock_governance_skip_and_bypass(tenant_session, make_bucket):
    s3 = tenant_session.s3
    bucket = make_bucket(object_lock=True)  # skips if the grid has no Object Lock
    s3.put_object_lock_configuration(
        Bucket=bucket,
        ObjectLockConfiguration={
            "ObjectLockEnabled": "Enabled",
            "Rule": {"DefaultRetention": {"Mode": "GOVERNANCE", "Days": 1}},
        },
    )
    s3.put_object(Bucket=bucket, Key="locked.txt", Body=b"x")

    without = delete_bucket(
        s3, bucket, workers=4, bypass_governance=False,
        cancel=threading.Event(), on_progress=lambda p: None,
    )
    assert not without.bucket_deleted
    assert without.skipped, "governance-protected object must be skipped"
    assert not _bucket_gone(s3, bucket)

    with_bypass = delete_bucket(
        s3, bucket, workers=4, bypass_governance=True,
        cancel=threading.Event(), on_progress=lambda p: None,
    )
    assert with_bypass.bucket_deleted, with_bypass
    assert _bucket_gone(s3, bucket)


def test_retention_and_legal_hold_read(tenant_session, make_bucket):
    s3 = tenant_session.s3
    bucket = make_bucket(object_lock=True)  # skips if the grid has no Object Lock
    until = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)
    body = b"x"
    s3.put_object(
        Bucket=bucket,
        Key="held.txt",
        Body=body,
        # StorageGRID requires a Content-MD5 or x-amz-checksum-* *header* when Object
        # Lock parameters are sent. boto3 doesn't treat PutObject as checksum-required
        # (client uses "when_required"), and ChecksumAlgorithm would send the checksum
        # as an aws-chunked trailer, not a header — so set Content-MD5 explicitly.
        ContentMD5=base64.b64encode(hashlib.md5(body).digest()).decode("ascii"),
        ObjectLockMode="GOVERNANCE",
        ObjectLockRetainUntilDate=until,
        ObjectLockLegalHoldStatus="ON",
    )
    try:
        page = list_page(s3, bucket, "", PageCursor(), 100)
        rows = fetch_lock_info(s3, bucket, page.rows)
        assert [r.key for r in rows] == ["held.txt"]
        row = rows[0]
        assert row.lock_mode == "GOVERNANCE"
        assert row.retain_until is not None
        assert abs(row.retain_until - until) <= timedelta(seconds=2)
        assert row.legal_hold is True
    finally:
        # A legal hold blocks deletion even with bypass: release it so cleanup works.
        for v in s3.list_object_versions(Bucket=bucket).get("Versions", []):
            s3.put_object_legal_hold(
                Bucket=bucket, Key=v["Key"], VersionId=v["VersionId"],
                LegalHold={"Status": "OFF"},
            )
