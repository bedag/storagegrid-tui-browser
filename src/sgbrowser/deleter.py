"""Streaming, parallel S3 delete engine.

Empties a bucket (all versions and delete markers) page by page while listing,
deleting each listed page as one ``DeleteObjects`` batch on a worker pool, then
removes the bucket. Deletion goes exclusively through S3.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass

from botocore.exceptions import ClientError

from sgbrowser.credentials import S3Client

log = logging.getLogger(__name__)

_PAGE_SIZE = 1000  # DeleteObjects accepts at most 1000 objects per request

ObjectRef = tuple[str, str | None]  # (key, version_id)


@dataclass(frozen=True)
class SkippedObject:
    key: str
    version_id: str | None
    code: str
    message: str


@dataclass(frozen=True)
class DeleteProgress:
    listed: int
    deleted: int
    errors: int
    elapsed_s: float


@dataclass
class DeleteResult:
    deleted: int
    skipped: list[SkippedObject]
    bucket_deleted: bool
    cancelled: bool
    bucket_error: str | None


# --------------------------------------------------------------------- helpers


def advance_version_markers(params: dict, resp: dict) -> None:
    """Point ``params`` at the page after the truncated ListObjectVersions ``resp``.

    Markers are only sent when the response carries them: an empty
    ``VersionIdMarker`` is sent by botocore as ``version-id-marker=``, which S3
    rejects. A truncated response without ``NextKeyMarker`` cannot be continued;
    restarting from the top would loop forever, so it raises.
    """
    key_marker = resp.get("NextKeyMarker")
    if not key_marker:
        raise RuntimeError("IsTruncated ohne NextKeyMarker")
    params["KeyMarker"] = key_marker
    version_marker = resp.get("NextVersionIdMarker")
    if version_marker:
        params["VersionIdMarker"] = version_marker
    else:
        params.pop("VersionIdMarker", None)


def _iter_version_pages(s3: S3Client, bucket: str, prefix: str | None = None) -> Iterator[list[ObjectRef]]:
    """Yield one list of (key, version_id) per ListObjectVersions page
    (versions + delete markers, at most 1000 entries).

    Reads one page ahead: page N is yielded only after page N+1 was requested.
    The continuation marker is the last entry of page N; deleting page N before
    using its marker breaks pagination on servers that need the marker version
    to still exist (moto does, some S3 implementations may too).
    """
    params: dict = {"Bucket": bucket, "MaxKeys": _PAGE_SIZE}
    if prefix is not None:
        params["Prefix"] = prefix
    pending: list[ObjectRef] | None = None
    while True:
        resp = s3.list_object_versions(**params)
        refs = [(v["Key"], v.get("VersionId")) for v in resp.get("Versions", [])]
        refs += [(m["Key"], m.get("VersionId")) for m in resp.get("DeleteMarkers", [])]
        if pending is not None:
            yield pending
        if not resp.get("IsTruncated"):
            yield refs
            return
        pending = refs
        advance_version_markers(params, resp)


def _error_code(exc: BaseException) -> tuple[str, str]:
    if isinstance(exc, ClientError):
        err = exc.response.get("Error", {})
        return str(err.get("Code") or "ClientError"), str(err.get("Message") or exc)
    return type(exc).__name__, str(exc)


def _delete_batch(
    s3: S3Client, bucket: str, batch: list[ObjectRef], bypass_governance: bool
) -> tuple[int, list[SkippedObject]]:
    """Delete one batch (<= 1000). Never raises: failures become SkippedObjects."""
    objects = []
    for key, vid in batch:
        obj = {"Key": key}
        if vid is not None:
            obj["VersionId"] = vid
        objects.append(obj)
    params: dict = {"Bucket": bucket, "Delete": {"Objects": objects, "Quiet": True}}
    if bypass_governance:
        params["BypassGovernanceRetention"] = True
    try:
        resp = s3.delete_objects(**params)
    except Exception as exc:  # noqa: BLE001 - any failure skips the whole batch
        code, message = _error_code(exc)
        return 0, [SkippedObject(key, vid, code, message) for key, vid in batch]

    errors = resp.get("Errors") or []
    batch_vids: dict[str, list[str | None]] = {}
    for key, vid in batch:
        batch_vids.setdefault(key, []).append(vid)
    skipped = []
    for err in errors:
        key = err.get("Key", "")
        vid = err.get("VersionId")
        if vid is None and len(batch_vids.get(key, [])) == 1:
            vid = batch_vids[key][0]
        skipped.append(
            SkippedObject(key, vid, str(err.get("Code", "Unknown")), str(err.get("Message", "")))
        )
    return len(batch) - len(errors), skipped


# ------------------------------------------------------------------ public API


def delete_bucket(
    s3: S3Client,
    bucket: str,
    *,
    workers: int,
    bypass_governance: bool,
    cancel: threading.Event,
    on_progress: Callable[[DeleteProgress], None],
    max_passes: int = 3,
) -> DeleteResult:
    """Delete every version and delete marker in ``bucket``, then the bucket.

    Listing streams page by page; each page is one DeleteObjects batch on a pool
    of ``workers`` threads. In-flight batches are bounded by a semaphore
    (``workers * 2``). Objects that could not be deleted are skipped (and not
    re-sent in later passes); the bucket is only deleted when nothing was
    skipped and the run was not cancelled.

    ``on_progress`` is called from the worker threads, outside the engine's lock,
    once per finished batch. Calls may therefore overlap and arrive out of order;
    consumers must keep the snapshot with the largest ``deleted + errors`` and
    ignore older ones. Exceptions from the callback are logged and ignored.
    """
    started = time.monotonic()
    lock = threading.Lock()
    slots = threading.Semaphore(max(1, workers) * 2)
    skipped: list[SkippedObject] = []
    skipped_set: set[ObjectRef] = set()
    counters = {"listed": 0, "deleted": 0}

    def run_batch(batch: list[ObjectRef]) -> None:
        try:
            if cancel.is_set():
                # Queued but not started: drop it. Only in-flight requests may finish.
                return
            deleted, batch_skipped = _delete_batch(s3, bucket, batch, bypass_governance)
            with lock:
                counters["deleted"] += deleted
                for s in batch_skipped:
                    skipped.append(s)
                    skipped_set.add((s.key, s.version_id))
                progress = DeleteProgress(
                    listed=counters["listed"],
                    deleted=counters["deleted"],
                    errors=len(skipped),
                    elapsed_s=time.monotonic() - started,
                )
            # Outside the lock: a slow callback must not stall the other batches. Calls may
            # therefore overlap and arrive out of order; the callback keeps the newest one.
            try:
                on_progress(progress)
            except Exception:  # noqa: BLE001 - a UI callback must not kill the run
                log.exception("on_progress callback failed")
        finally:
            slots.release()

    with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="sg-delete") as pool:
        for _ in range(max_passes):
            submitted = 0
            futures: list[Future] = []
            for page in _iter_version_pages(s3, bucket):
                if cancel.is_set():
                    break
                with lock:
                    counters["listed"] += len(page)
                    batch = [ref for ref in page if ref not in skipped_set]
                if not batch:
                    continue
                slots.acquire()
                if cancel.is_set():  # cancel may arrive while waiting for a slot
                    slots.release()
                    break
                futures.append(pool.submit(run_batch, batch))
                submitted += len(batch)
            wait(futures)
            if cancel.is_set() or submitted == 0:
                break

    cancelled = cancel.is_set()
    bucket_deleted = False
    bucket_error: str | None = None
    if not cancelled and not skipped:
        try:
            s3.delete_bucket(Bucket=bucket)
            bucket_deleted = True
        except ClientError as exc:
            bucket_error = _error_code(exc)[0]
    return DeleteResult(
        deleted=counters["deleted"],
        skipped=skipped,
        bucket_deleted=bucket_deleted,
        cancelled=cancelled,
        bucket_error=bucket_error,
    )


def delete_key_versions(
    s3: S3Client,
    bucket: str,
    key: str,
    version_ids: list[str] | None,
    *,
    bypass_governance: bool,
) -> DeleteResult:
    """Delete the given versions of ``key``; ``version_ids=None`` deletes all
    versions and delete markers of exactly this key (not keys sharing the prefix)."""
    if version_ids is not None:
        refs: list[ObjectRef] = [(key, vid) for vid in version_ids]
    else:
        refs = [ref for page in _iter_version_pages(s3, bucket, prefix=key) for ref in page if ref[0] == key]

    deleted = 0
    skipped: list[SkippedObject] = []
    for i in range(0, len(refs), _PAGE_SIZE):
        n, batch_skipped = _delete_batch(s3, bucket, refs[i : i + _PAGE_SIZE], bypass_governance)
        deleted += n
        skipped.extend(batch_skipped)
    return DeleteResult(
        deleted=deleted, skipped=skipped, bucket_deleted=False, cancelled=False, bucket_error=None
    )
