"""httpx client for the StorageGRID Grid/Tenant Management API v4."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

_PAGE_SIZE = 250


class ApiError(Exception):
    def __init__(self, status: int | None, message: str):
        super().__init__(message)
        self.status = status
        self.message = message

    def __str__(self) -> str:
        return self.message


class AuthError(ApiError):
    """Login rejected (401/403 on /authorize)."""


class AuthExpiredError(ApiError):
    """401 on a non-authorize endpoint: token expired or invalid."""


class PermissionDeniedError(ApiError):
    """403 on a non-authorize endpoint."""


class UnsupportedApiError(ApiError):
    """Management API v4 is not offered by the server."""


@dataclass(frozen=True)
class Account:
    id: str
    name: str
    quota_bytes: int | None


@dataclass(frozen=True)
class BucketUsage:
    name: str
    object_count: int
    data_bytes: int


@dataclass(frozen=True)
class AccountUsage:
    calculation_time: datetime | None
    object_count: int
    data_bytes: int
    buckets: list[BucketUsage]


@dataclass(frozen=True)
class S3KeyInfo:
    id: str
    access_key: str
    secret_key: str = field(repr=False)


def _error_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        msg = body.get("message")
        if isinstance(msg, dict) and msg.get("text"):
            return str(msg["text"])
        if isinstance(msg, str) and msg:
            return msg
    except (ValueError, AttributeError):
        pass
    reason = resp.reason_phrase or "Fehler"
    return f"HTTP {resp.status_code} {reason}"


def _format_expires(expires: datetime) -> str:
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    utc = expires.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _is_v4(value: object) -> bool:
    """True for major API version 4 in any spelling: 4, 4.0, 4.1, "4" or "4.1"."""
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return int(value) == 4
    if isinstance(value, str):
        try:
            return int(value.split(".", 1)[0]) == 4
        except ValueError:
            return False
    return False


class MgmtClient:
    def __init__(
        self,
        base_url: str,
        verify_tls: bool,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
    ):
        self._base_url = base_url.rstrip("/")
        self._token: str | None = None
        # trust_env=False: connect directly, ignoring HTTP(S)_PROXY from the
        # environment — the admin interface is internal and a corporate proxy
        # rejects CONNECT to it ("500 Internal Server Error").
        self._http = httpx.Client(
            verify=verify_tls, transport=transport, timeout=timeout, trust_env=False
        )

    def __repr__(self) -> str:
        return f"MgmtClient(base_url={self._base_url!r}, authenticated={self._token is not None})"

    # -- internals ---------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
        authorize: bool = False,
        auth: bool = True,
    ) -> Any:
        headers = {"Accept": "application/json"}
        if auth and self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            resp = self._http.request(
                method, self._base_url + path, json=json, params=params, headers=headers
            )
        except httpx.HTTPError as exc:  # TransportError, timeouts, invalid URL, ...
            raise ApiError(None, f"Verbindung fehlgeschlagen: {exc}") from None
        if resp.is_success:
            if not resp.content:
                return None
            try:
                body = resp.json()
            except ValueError:
                return None
            return body.get("data") if isinstance(body, dict) else None
        message = _error_message(resp)
        status = resp.status_code
        if authorize and status in (401, 403):
            raise AuthError(status, message)
        if status == 401:
            raise AuthExpiredError(status, message)
        if status == 403:
            raise PermissionDeniedError(status, message)
        raise ApiError(status, message)

    # -- public API --------------------------------------------------------

    def check_api_version(self) -> None:
        data = self._request("GET", "/api/versions", auth=False)
        if not isinstance(data, list) or not any(_is_v4(v) for v in data):
            raise UnsupportedApiError(None, "Management-API v4 wird vom Server nicht unterstützt")

    def login(self, username: str, password: str, account_id: str | None = None) -> None:
        body: dict[str, Any] = {
            "username": username,
            "password": password,
            "cookie": False,
            "csrfToken": False,
        }
        if account_id is not None:
            body["accountId"] = account_id
        token = self._request("POST", "/api/v4/authorize", json=body, authorize=True, auth=False)
        if not isinstance(token, str) or not token:
            raise AuthError(None, "Login lieferte kein Token")
        self._token = token

    def logout(self) -> None:
        try:
            self._request("DELETE", "/api/v4/authorize", authorize=True)
        except Exception:
            pass
        finally:
            self._token = None

    def list_accounts(self) -> list[Account]:
        accounts: list[Account] = []
        marker: str | None = None
        while True:
            params: dict[str, Any] = {"limit": _PAGE_SIZE}
            if marker is not None:
                params["marker"] = marker
                params["includeMarker"] = "false"
            page = self._request("GET", "/api/v4/grid/accounts", params=params) or []
            for item in page:
                quota = (item.get("policy") or {}).get("quotaObjectBytes")
                accounts.append(Account(str(item["id"]), item.get("name", ""), quota))
            if len(page) < _PAGE_SIZE:
                return accounts
            marker = str(page[-1]["id"])

    def account_usage(self, account_id: str) -> AccountUsage:
        data = (
            self._request(
                "GET",
                f"/api/v4/grid/accounts/{account_id}/usage",
                params={"includeBucketDetail": "true"},
            )
            or {}
        )
        buckets = [
            BucketUsage(b["name"], int(b.get("objectCount", 0)), int(b.get("dataBytes", 0)))
            for b in data.get("buckets") or []
        ]
        return AccountUsage(
            calculation_time=_parse_time(data.get("calculationTime")),
            object_count=int(data.get("objectCount", 0)),
            data_bytes=int(data.get("dataBytes", 0)),
            buckets=buckets,
        )

    def create_s3_key(self, expires: datetime) -> S3KeyInfo:
        data = self._request(
            "POST",
            "/api/v4/org/users/current-user/s3-access-keys",
            json={"expires": _format_expires(expires)},
        )
        return S3KeyInfo(
            id=str(data["id"]),
            access_key=data["accessKey"],
            secret_key=data["secretAccessKey"],
        )

    def delete_s3_key(self, key_id: str) -> None:
        self._request("DELETE", f"/api/v4/org/users/current-user/s3-access-keys/{key_id}")

    def close(self) -> None:
        self._http.close()
