"""Stateless S3 helpers: paged version listing, bucket lock info, per-object lock lookup."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime

from botocore.exceptions import ClientError

from sgbrowser.credentials import S3Client

_NOT_CONFIGURED = {
    "NoSuchObjectLockConfiguration",
    "ObjectLockConfigurationNotFoundError",
    "InvalidRequest",
}
_BUCKET_NOT_CONFIGURED = {"ObjectLockConfigurationNotFoundError", "InvalidRequest"}


@dataclass(frozen=True)
class VersionRow:
    key: str
    version_id: str
    is_latest: bool
    is_delete_marker: bool
    size: int | None
    last_modified: datetime
    lock_mode: str | None = None
    retain_until: datetime | None = None
    legal_hold: bool | None = None


@dataclass(frozen=True)
class PageCursor:
    key_marker: str | None = None
    version_id_marker: str | None = None


@dataclass(frozen=True)
class ObjectPage:
    folders: list[str]
    rows: list[VersionRow]
    next_cursor: PageCursor | None


@dataclass(frozen=True)
class BucketLockConfig:
    enabled: bool
    default_mode: str | None
    default_days: int | None
    default_years: int | None


def lock_config_text(cfg: BucketLockConfig | None) -> str:
    """Short status text for a bucket's Object Lock configuration (None = unknown)."""
    if cfg is None:
        return "?"
    if not cfg.enabled:
        return "aus"
    text = "an"
    if cfg.default_mode:
        if cfg.default_days:
            period = f" {cfg.default_days}d"
        elif cfg.default_years:
            period = f" {cfg.default_years}y"
        else:
            period = ""
        text += f" (Default {cfg.default_mode}{period})"
    return text


def _error_code(exc: ClientError) -> str:
    return exc.response.get("Error", {}).get("Code", "")


def list_page(
    s3: S3Client, bucket: str, prefix: str, cursor: PageCursor, page_size: int
) -> ObjectPage:
    params: dict = {
        "Bucket": bucket,
        "Prefix": prefix,
        "Delimiter": "/",
        "MaxKeys": page_size,
    }
    if cursor.key_marker is not None:
        params["KeyMarker"] = cursor.key_marker
    if cursor.version_id_marker is not None:
        params["VersionIdMarker"] = cursor.version_id_marker
    resp = s3.list_object_versions(**params)

    rows = [
        VersionRow(
            key=v["Key"],
            version_id=v.get("VersionId", "null"),
            is_latest=bool(v.get("IsLatest")),
            is_delete_marker=False,
            size=v.get("Size"),
            last_modified=v["LastModified"],
        )
        for v in resp.get("Versions", [])
    ] + [
        VersionRow(
            key=m["Key"],
            version_id=m.get("VersionId", "null"),
            is_latest=bool(m.get("IsLatest")),
            is_delete_marker=True,
            size=None,
            last_modified=m["LastModified"],
        )
        for m in resp.get("DeleteMarkers", [])
    ]
    # Stable multi-pass sort: tie-breaker first, primary key last.
    rows.sort(key=lambda r: not r.is_latest)
    rows.sort(key=lambda r: r.last_modified, reverse=True)
    rows.sort(key=lambda r: r.key)

    folders = [p["Prefix"] for p in resp.get("CommonPrefixes", [])]
    next_cursor = None
    if resp.get("IsTruncated"):
        next_cursor = PageCursor(
            key_marker=resp.get("NextKeyMarker"),
            version_id_marker=resp.get("NextVersionIdMarker"),
        )
    return ObjectPage(folders=folders, rows=rows, next_cursor=next_cursor)


def get_bucket_lock_config(s3: S3Client, bucket: str) -> BucketLockConfig:
    try:
        resp = s3.get_object_lock_configuration(Bucket=bucket)
    except ClientError as exc:
        if _error_code(exc) in _BUCKET_NOT_CONFIGURED:
            return BucketLockConfig(False, None, None, None)
        raise
    cfg = resp.get("ObjectLockConfiguration", {})
    retention = cfg.get("Rule", {}).get("DefaultRetention", {})
    return BucketLockConfig(
        enabled=cfg.get("ObjectLockEnabled") == "Enabled",
        default_mode=retention.get("Mode"),
        # moto reports the unused unit as 0; StorageGRID omits it.
        default_days=retention.get("Days") or None,
        default_years=retention.get("Years") or None,
    )


def get_versioning_status(s3: S3Client, bucket: str) -> str:
    return s3.get_bucket_versioning(Bucket=bucket).get("Status", "Off")


def _lock_info(s3: S3Client, bucket: str, row: VersionRow) -> VersionRow:
    if row.is_delete_marker:
        return row
    mode = until = None
    try:
        ret = s3.get_object_retention(
            Bucket=bucket, Key=row.key, VersionId=row.version_id
        ).get("Retention", {})
        mode, until = ret.get("Mode"), ret.get("RetainUntilDate")
    except ClientError as exc:
        if _error_code(exc) not in _NOT_CONFIGURED:
            raise
    hold: bool | None = None
    try:
        status = (
            s3.get_object_legal_hold(Bucket=bucket, Key=row.key, VersionId=row.version_id)
            .get("LegalHold", {})
            .get("Status")
        )
        hold = None if status is None else status == "ON"
    except ClientError as exc:
        if _error_code(exc) not in _NOT_CONFIGURED:
            raise
    return replace(row, lock_mode=mode, retain_until=until, legal_hold=hold)


def fetch_lock_info(
    s3: S3Client, bucket: str, rows: list[VersionRow], workers: int = 8
) -> list[VersionRow]:
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda r: _lock_info(s3, bucket, r), rows))
