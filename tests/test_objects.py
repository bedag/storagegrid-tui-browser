from datetime import datetime, timedelta, timezone

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from sgbrowser.objects import (
    PageCursor,
    VersionRow,
    fetch_lock_info,
    get_bucket_lock_config,
    get_versioning_status,
    list_page,
)

BUCKET = "test-bucket"


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client(
            "s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y"
        )
        client.create_bucket(Bucket=BUCKET)
        client.put_bucket_versioning(
            Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
        )
        yield client


class _MotoRetentionShim:
    """moto 5 does not implement GetObjectRetention (it answers HTTP 500).
    Emulate it from HeadObject, and mimic the real "not configured" error."""

    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        return getattr(self._client, name)

    def get_object_retention(self, **kw):
        head = self._client.head_object(**kw)
        if "ObjectLockMode" not in head:
            raise ClientError(
                {"Error": {"Code": "NoSuchObjectLockConfiguration", "Message": "none"}},
                "GetObjectRetention",
            )
        return {
            "Retention": {
                "Mode": head["ObjectLockMode"],
                "RetainUntilDate": head["ObjectLockRetainUntilDate"],
            }
        }


class _FailingClient:
    def __init__(self, code):
        self._code = code

    def get_object_retention(self, **kw):
        raise ClientError({"Error": {"Code": self._code, "Message": "m"}}, "GetObjectRetention")


def put(s3, key, body=b"x"):
    return s3.put_object(Bucket=BUCKET, Key=key, Body=body)


def first_page(s3, prefix="", size=100):
    return list_page(s3, BUCKET, prefix, PageCursor(), size)


def test_folders_and_rows_at_root(s3):
    for k in ["a.txt", "logs/x", "logs/y", "z/"]:
        put(s3, k)
    page = first_page(s3)
    assert page.folders == ["logs/", "z/"]
    assert [r.key for r in page.rows] == ["a.txt"]
    assert page.next_cursor is None


def test_versions_grouped_newest_first(s3):
    ids = {put(s3, "a.txt", str(i).encode())["VersionId"] for i in range(3)}
    s3.delete_object(Bucket=BUCKET, Key="a.txt")
    rows = first_page(s3).rows
    assert len(rows) == 4
    assert rows[0].is_delete_marker and rows[0].is_latest
    assert rows[0].size is None
    assert {r.version_id for r in rows if not r.is_delete_marker} == ids
    stamps = [r.last_modified for r in rows]
    assert stamps == sorted(stamps, reverse=True)
    assert sum(r.is_latest for r in rows) == 1


def test_paging(s3):
    for i in range(250):
        put(s3, f"k{i:03d}")
    cursor = PageCursor()
    sizes, seen = [], []
    while True:
        page = list_page(s3, BUCKET, "", cursor, 100)
        sizes.append(len(page.rows))
        seen += [(r.key, r.version_id) for r in page.rows]
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    assert sizes == [100, 100, 50]
    assert len(seen) == len(set(seen)) == 250


def test_prefix_listing(s3):
    for k in ["a.txt", "logs/x", "logs/y"]:
        put(s3, k)
    page = first_page(s3, "logs/")
    assert [r.key for r in page.rows] == ["logs/x", "logs/y"]
    assert page.folders == []


def test_unicode_key(s3):
    put(s3, "ordner/äöü €.txt")
    page = first_page(s3, "ordner/")
    assert [r.key for r in page.rows] == ["ordner/äöü €.txt"]


def test_versioning_status(s3):
    assert get_versioning_status(s3, BUCKET) == "Enabled"
    s3.create_bucket(Bucket="plain")
    assert get_versioning_status(s3, "plain") == "Off"
    s3.put_bucket_versioning(Bucket="plain", VersioningConfiguration={"Status": "Suspended"})
    assert get_versioning_status(s3, "plain") == "Suspended"


def test_lock_config_absent(s3):
    cfg = get_bucket_lock_config(s3, BUCKET)
    assert cfg.enabled is False
    assert cfg.default_mode is None


def test_lock_config_present(s3):
    s3.create_bucket(Bucket="locked", ObjectLockEnabledForBucket=True)
    s3.put_object_lock_configuration(
        Bucket="locked",
        ObjectLockConfiguration={
            "ObjectLockEnabled": "Enabled",
            "Rule": {"DefaultRetention": {"Mode": "GOVERNANCE", "Days": 1}},
        },
    )
    cfg = get_bucket_lock_config(s3, "locked")
    assert cfg.enabled
    assert cfg.default_mode == "GOVERNANCE"
    assert cfg.default_days == 1
    assert cfg.default_years is None


def test_fetch_lock_info(s3):
    s3.create_bucket(Bucket="locked", ObjectLockEnabledForBucket=True)
    until = datetime.now(timezone.utc) + timedelta(days=2)
    s3.put_object(
        Bucket="locked", Key="held", Body=b"x",
        ObjectLockMode="COMPLIANCE", ObjectLockRetainUntilDate=until,
        ObjectLockLegalHoldStatus="ON",
    )
    s3.put_object(Bucket="locked", Key="free", Body=b"x")
    s3.delete_object(Bucket="locked", Key="gone")
    s3.put_object(Bucket="locked", Key="gone2", Body=b"x")
    s3.delete_object(Bucket="locked", Key="gone2")
    rows = list_page(s3, "locked", "", PageCursor(), 100).rows
    result = fetch_lock_info(_MotoRetentionShim(s3), "locked", rows)
    assert [r.key for r in result] == [r.key for r in rows]
    by_key = {(r.key, r.is_delete_marker): r for r in result}
    held = by_key[("held", False)]
    assert held.lock_mode == "COMPLIANCE"
    assert held.retain_until is not None
    assert abs((held.retain_until - until).total_seconds()) < 5
    assert held.legal_hold is True
    free = by_key[("free", False)]
    assert free.lock_mode is None and free.retain_until is None
    assert free.legal_hold is None
    marker = by_key[("gone2", True)]
    assert marker.lock_mode is None and marker.legal_hold is None
    assert marker in rows


def test_fetch_lock_info_propagates_unexpected_errors():
    row = VersionRow("k", "v", True, False, 1, datetime.now(timezone.utc))
    with pytest.raises(ClientError):
        fetch_lock_info(_FailingClient("AccessDenied"), "bkt", [row])
    # "not configured" codes are swallowed (legal hold is never reached here)
    for code in ("InvalidRequest", "ObjectLockConfigurationNotFoundError"):
        client = _FailingClient(code)
        client.get_object_legal_hold = lambda **kw: {"LegalHold": {"Status": "OFF"}}
        assert fetch_lock_info(client, "bkt", [row])[0].legal_hold is False


def test_lock_config_text():
    from sgbrowser.objects import BucketLockConfig, lock_config_text

    assert lock_config_text(None) == "?"
    assert lock_config_text(BucketLockConfig(False, None, None, None)) == "aus"
    assert lock_config_text(BucketLockConfig(True, None, None, None)) == "an"
    assert lock_config_text(BucketLockConfig(True, "GOVERNANCE", None, None)) == "an (Default GOVERNANCE)"
    assert lock_config_text(BucketLockConfig(True, "GOVERNANCE", 30, None)) == "an (Default GOVERNANCE 30d)"
    assert lock_config_text(BucketLockConfig(True, "COMPLIANCE", None, 2)) == "an (Default COMPLIANCE 2y)"
