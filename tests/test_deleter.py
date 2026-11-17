import threading
import time

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from moto.core.models import DEFAULT_ACCOUNT_ID
from moto.s3.models import s3_backends

from sgbrowser.deleter import (
    DeleteProgress,
    DeleteResult,
    SkippedObject,
    delete_bucket,
    delete_key_versions,
)

BUCKET = "del-bucket"


def _client():
    return boto3.client(
        "s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y"
    )


@pytest.fixture
def moto_s3():
    with mock_aws():
        yield _client()


def _versioned(s3, bucket=BUCKET):
    s3.create_bucket(Bucket=bucket)
    s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})


def _bulk_put(bucket, keys, body=b"x"):
    """Write objects straight into moto's backend: same state as put_object,
    without the per-request HTTP round trip (keeps the 5000-version test fast)."""
    backend = s3_backends[DEFAULT_ACCOUNT_ID]["aws"]
    for key in keys:
        backend.put_object(bucket, key, body)


def _run(s3, bucket=BUCKET, *, workers=4, bypass=False, cancel=None, progress=None, **kw):
    return delete_bucket(
        s3,
        bucket,
        workers=workers,
        bypass_governance=bypass,
        cancel=cancel or threading.Event(),
        on_progress=progress or (lambda p: None),
        **kw,
    )


def _bucket_gone(s3, bucket=BUCKET):
    with pytest.raises(ClientError) as exc:
        s3.head_bucket(Bucket=bucket)
    return exc.value.response["Error"]["Code"] in ("404", "NoSuchBucket")


# --------------------------------------------------------------------------- FakeS3


class FakeS3:
    """Scripted S3 fake.

    ``passes`` is a list (one entry per listing pass) of pages; a page is a list
    of ``(key, version_id)`` tuples. A listing call without ``KeyMarker`` starts
    a new pass; passes beyond the script list nothing.
    """

    def __init__(
        self,
        passes,
        *,
        error_codes=None,
        delay=0.0,
        bucket_error=None,
        batch_error=None,
    ):
        self.passes = passes
        self.error_codes = error_codes or {}
        self.delay = delay
        self.bucket_error = bucket_error
        self.batch_error = batch_error
        self.pass_index = -1
        self.delete_calls = []  # list of kwargs dicts
        self.delete_bucket_calls = 0
        self.list_calls = 0
        self._lock = threading.Lock()

    def list_object_versions(self, *, Bucket, MaxKeys=1000, KeyMarker=None, VersionIdMarker=None, Prefix=None):
        self.list_calls += 1
        if KeyMarker is None:
            self.pass_index += 1
            page_no = 0
        else:
            page_no = int(KeyMarker.removeprefix("page-"))
        pages = self.passes[self.pass_index] if self.pass_index < len(self.passes) else []
        page = pages[page_no] if page_no < len(pages) else []
        resp = {
            "Versions": [
                {"Key": k, "VersionId": v, "IsLatest": True} for k, v in page if not k.startswith("dm-")
            ],
            "DeleteMarkers": [
                {"Key": k, "VersionId": v, "IsLatest": True} for k, v in page if k.startswith("dm-")
            ],
            "IsTruncated": page_no + 1 < len(pages),
        }
        if resp["IsTruncated"]:
            resp["NextKeyMarker"] = f"page-{page_no + 1}"
            resp["NextVersionIdMarker"] = "x"
        return resp

    def delete_objects(self, **kwargs):
        with self._lock:
            self.delete_calls.append(kwargs)
        if self.delay:
            time.sleep(self.delay)
        if self.batch_error is not None:
            raise self.batch_error
        errors = [
            {"Key": o["Key"], "VersionId": o["VersionId"], "Code": self.error_codes[o["Key"]], "Message": "nope"}
            for o in kwargs["Delete"]["Objects"]
            if o["Key"] in self.error_codes
        ]
        return {"Errors": errors} if errors else {}

    def delete_bucket(self, *, Bucket):
        self.delete_bucket_calls += 1
        if self.bucket_error:
            raise ClientError(
                {"Error": {"Code": self.bucket_error, "Message": "still has objects"}}, "DeleteBucket"
            )
        return {}

    def sent_keys(self):
        return [o["Key"] for call in self.delete_calls for o in call["Delete"]["Objects"]]


# ----------------------------------------------------------------------------- moto


def test_deletes_all_versions_and_bucket(moto_s3):
    s3 = moto_s3
    _versioned(s3)
    keys = [f"k/{i:05d}" for i in range(2500)]
    _bulk_put(BUCKET, keys, b"1")
    _bulk_put(BUCKET, keys, b"2")
    assert len(s3.list_object_versions(Bucket=BUCKET, Prefix="k/00000")["Versions"]) == 2
    for i in range(10):
        s3.delete_object(Bucket=BUCKET, Key=f"k/{i:05d}")  # creates delete markers

    result = _run(s3, workers=8)

    assert result.deleted == 5010
    assert result.skipped == []
    assert result.bucket_deleted is True
    assert result.bucket_error is None
    assert result.cancelled is False
    assert _bucket_gone(s3)


def test_unversioned_bucket(moto_s3):
    s3 = moto_s3
    s3.create_bucket(Bucket=BUCKET)
    for i in range(30):
        s3.put_object(Bucket=BUCKET, Key=f"obj-{i}", Body=b"x")

    result = _run(s3)

    assert result.deleted == 30
    assert result.bucket_deleted is True
    assert _bucket_gone(s3)


def test_progress_reported(moto_s3):
    s3 = moto_s3
    _versioned(s3)
    _bulk_put(BUCKET, [f"p/{i}" for i in range(1200)])
    seen: list[DeleteProgress] = []

    result = _run(s3, progress=seen.append)

    assert result.deleted == 1200
    assert seen, "on_progress never called"
    # Calls run outside the engine lock and may arrive out of order: the newest wins.
    newest = max(seen, key=lambda p: p.deleted + p.errors)
    assert newest.deleted == 1200
    assert newest.listed == 1200
    assert newest.errors == 0


def test_slow_progress_callback_does_not_block_other_batches():
    fake = FakeS3([[[("a", "1")], [("b", "2")]]])
    second_arrived = threading.Event()
    calls = []
    unblocked_by_second = []

    def on_progress(p):
        calls.append(p)
        if len(calls) == 1:  # a slow UI round trip on the first batch
            unblocked_by_second.append(second_arrived.wait(1))
        else:
            second_arrived.set()

    result = _run(fake, workers=2, progress=on_progress)

    assert unblocked_by_second == [True]  # the other batch reported while the first waited
    assert result.deleted == 2


def test_delete_key_versions_single(moto_s3):
    s3 = moto_s3
    _versioned(s3)
    v1 = s3.put_object(Bucket=BUCKET, Key="a", Body=b"1")["VersionId"]
    v2 = s3.put_object(Bucket=BUCKET, Key="a", Body=b"2")["VersionId"]

    result = delete_key_versions(s3, BUCKET, "a", [v1], bypass_governance=False)

    assert result == DeleteResult(
        deleted=1, skipped=[], bucket_deleted=False, cancelled=False, bucket_error=None
    )
    remaining = [v["VersionId"] for v in s3.list_object_versions(Bucket=BUCKET).get("Versions", [])]
    assert remaining == [v2]


def test_delete_key_versions_all_exact_key(moto_s3):
    s3 = moto_s3
    _versioned(s3)
    for body in (b"1", b"2", b"3"):
        s3.put_object(Bucket=BUCKET, Key="a", Body=body)
    s3.delete_object(Bucket=BUCKET, Key="a")  # delete marker on "a"
    s3.put_object(Bucket=BUCKET, Key="ab", Body=b"keep")

    result = delete_key_versions(s3, BUCKET, "a", None, bypass_governance=False)

    assert result.deleted == 4
    assert result.skipped == []
    assert result.bucket_deleted is False
    listing = s3.list_object_versions(Bucket=BUCKET)
    assert [v["Key"] for v in listing.get("Versions", [])] == ["ab"]
    assert listing.get("DeleteMarkers", []) == []


# ---------------------------------------------------------------------------- FakeS3


def test_locked_objects_skipped_bucket_kept():
    page = [("free-1", "v1"), ("locked", "v9"), ("free-2", "v2")]
    fake = FakeS3([[page], [[("locked", "v9")]]], error_codes={"locked": "AccessDenied"})

    result = _run(fake)

    assert result.deleted == 2
    assert result.skipped == [SkippedObject("locked", "v9", "AccessDenied", "nope")]
    assert result.bucket_deleted is False
    assert result.bucket_error is None
    assert fake.delete_bucket_calls == 0
    assert fake.sent_keys().count("locked") == 1  # not re-sent in pass 2
    assert fake.pass_index >= 1  # a second pass did happen


def test_batch_exception_marks_whole_batch_skipped():
    fake = FakeS3(
        [[[("a", "1"), ("b", "2")]]],
        batch_error=ClientError({"Error": {"Code": "SlowDown", "Message": "busy"}}, "DeleteObjects"),
    )

    result = _run(fake)

    assert result.deleted == 0
    assert {(s.key, s.version_id, s.code) for s in result.skipped} == {("a", "1", "SlowDown"), ("b", "2", "SlowDown")}
    assert result.bucket_deleted is False
    assert fake.delete_bucket_calls == 0


def test_non_client_error_uses_class_name():
    fake = FakeS3([[[("a", "1")]]], batch_error=ConnectionResetError("boom"))

    result = _run(fake)

    assert [(s.key, s.code) for s in result.skipped] == [("a", "ConnectionResetError")]
    assert result.bucket_deleted is False


def test_bypass_governance_flag_passed():
    fake = FakeS3([[[("a", "1")]]])

    result = _run(fake, bypass=True)

    assert result.bucket_deleted is True
    assert fake.delete_calls
    assert all(call["BypassGovernanceRetention"] is True for call in fake.delete_calls)
    assert fake.delete_calls[0]["Delete"] == {"Objects": [{"Key": "a", "VersionId": "1"}], "Quiet": True}


def test_no_bypass_flag_by_default():
    fake = FakeS3([[[("a", "1")]]])

    _run(fake)

    assert fake.delete_calls
    assert all("BypassGovernanceRetention" not in call for call in fake.delete_calls)


def test_cancel_stops_submitting():
    pages = [[(f"k{i}", "v")] for i in range(50)]
    fake = FakeS3([pages, pages, pages], delay=0.05)
    cancel = threading.Event()

    def on_progress(p):
        cancel.set()

    started = time.monotonic()
    result = _run(fake, workers=2, cancel=cancel, progress=on_progress)

    assert result.cancelled is True
    assert result.bucket_deleted is False
    assert fake.delete_bucket_calls == 0
    assert len(fake.delete_calls) < 10
    assert fake.pass_index == 0  # no further pass after cancel
    assert time.monotonic() - started < 5


def test_cancel_drops_queued_batches():
    workers = 4
    pages = [[(f"k{i}", "v")] for i in range(50)]
    fake = FakeS3([pages], delay=0.1)
    cancel = threading.Event()
    calls_at_cancel = []

    def on_progress(p):
        if not cancel.is_set():
            calls_at_cancel.append(len(fake.delete_calls))
            cancel.set()

    result = _run(fake, workers=workers, cancel=cancel, progress=on_progress)

    assert result.cancelled is True
    assert calls_at_cancel
    # semaphore allows workers*2 submitted batches; the queued ones must not run
    assert len(fake.delete_calls) <= calls_at_cancel[0] + workers
    assert len(fake.delete_calls) <= workers
    assert fake.delete_bucket_calls == 0


def test_cancel_before_start_submits_nothing():
    fake = FakeS3([[[("a", "1")]]])
    cancel = threading.Event()
    cancel.set()

    result = _run(fake, cancel=cancel)

    assert result.cancelled is True
    assert fake.delete_calls == []
    assert fake.delete_bucket_calls == 0


def test_new_objects_during_delete_cleaned_in_second_pass():
    page_a = [("a1", "1"), ("a2", "2")]
    page_b = [("b1", "3")]
    fake = FakeS3([[page_a], [page_b], []])

    result = _run(fake)

    assert sorted(fake.sent_keys()) == ["a1", "a2", "b1"]
    assert result.deleted == 3
    assert result.bucket_deleted is True
    assert fake.delete_bucket_calls == 1
    assert fake.pass_index == 2  # third pass listed nothing and stopped


def test_max_passes_respected():
    fake = FakeS3([[[("x", str(i))]] for i in range(10)])

    result = _run(fake, max_passes=3)

    assert len(fake.delete_calls) == 3
    assert result.deleted == 3


def test_bucket_not_empty_reported():
    fake = FakeS3([[[("a", "1")]]], bucket_error="BucketNotEmpty")

    result = _run(fake)

    assert result.deleted == 1
    assert result.bucket_deleted is False
    assert result.bucket_error == "BucketNotEmpty"
    assert result.cancelled is False


def test_batches_capped_at_1000_entries():
    page = [(f"k{i}", "v") for i in range(1000)]
    fake = FakeS3([[page, page[:5]]])

    result = _run(fake)

    assert [len(c["Delete"]["Objects"]) for c in fake.delete_calls] == [1000, 5]
    assert result.deleted == 1005


def test_delete_key_versions_reports_errors():
    fake = FakeS3([], error_codes={"locked": "AccessDenied"})

    result = delete_key_versions(fake, BUCKET, "locked", ["v1", "v2"], bypass_governance=True)

    assert result.deleted == 0
    assert {s.version_id for s in result.skipped} == {"v1", "v2"}
    assert result.bucket_deleted is False
    assert fake.delete_calls[0]["BypassGovernanceRetention"] is True


# ------------------------------------------------------------------ pagination markers


class MarkerFake:
    """Lists scripted responses and records the parameters of every listing call."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.list_calls: list[dict] = []
        self.delete_calls: list[dict] = []

    def list_object_versions(self, **kwargs):
        self.list_calls.append(kwargs)
        if len(self.list_calls) > 10:
            raise AssertionError("endless listing loop")
        return self.responses.pop(0) if self.responses else {"IsTruncated": False}

    def delete_objects(self, **kwargs):
        self.delete_calls.append(kwargs)
        return {}

    def delete_bucket(self, *, Bucket):
        return {}


def _page(*keys, truncated, **markers):
    resp = {"Versions": [{"Key": k, "VersionId": "null"} for k in keys], "IsTruncated": truncated}
    resp.update(markers)
    return resp


def test_no_empty_version_id_marker_sent():
    # Unversioned listings may omit NextVersionIdMarker: sending VersionIdMarker=""
    # makes botocore emit "version-id-marker=", which S3 rejects (InvalidArgument).
    fake = MarkerFake([_page("a", truncated=True, NextKeyMarker="a"), _page("b", truncated=False)])

    result = _run(fake, max_passes=1)

    assert result.deleted == 2
    assert fake.list_calls[1]["KeyMarker"] == "a"
    assert "VersionIdMarker" not in fake.list_calls[1]


def test_version_id_marker_passed_when_present():
    fake = MarkerFake(
        [
            _page("a", truncated=True, NextKeyMarker="a", NextVersionIdMarker="v9"),
            _page("b", truncated=False),
        ]
    )

    _run(fake, max_passes=1)

    assert fake.list_calls[1]["VersionIdMarker"] == "v9"


def test_truncated_without_next_key_marker_raises():
    # Restarting from the top would loop forever when the first page is all skipped.
    fake = MarkerFake([_page("a", truncated=True)] * 5)

    with pytest.raises(RuntimeError, match="IsTruncated ohne NextKeyMarker"):
        _run(fake)


def test_delete_key_versions_truncated_without_next_key_marker_raises():
    fake = MarkerFake([_page("k", truncated=True)] * 5)

    with pytest.raises(RuntimeError, match="IsTruncated ohne NextKeyMarker"):
        delete_key_versions(fake, BUCKET, "k", None, bypass_governance=False)


def test_unversioned_multi_page_bucket_real_requests(moto_s3):
    s3 = moto_s3
    s3.create_bucket(Bucket=BUCKET)
    _bulk_put(BUCKET, [f"u/{i:05d}" for i in range(1500)])
    urls: list[str] = []
    s3.meta.events.register(
        "before-send.s3.ListObjectVersions", lambda request, **kw: urls.append(request.url)
    )

    result = _run(s3)

    assert result.deleted == 1500
    assert result.bucket_deleted is True
    assert len(urls) >= 2  # really paginated
    assert not any("version-id-marker=&" in u or u.endswith("version-id-marker=") for u in urls)
    assert _bucket_gone(s3)
