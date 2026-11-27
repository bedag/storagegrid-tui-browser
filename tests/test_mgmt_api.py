import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from sgbrowser.mgmt_api import (
    ApiError,
    AuthError,
    AuthExpiredError,
    MgmtClient,
    PermissionDeniedError,
    UnsupportedApiError,
)

BASE = "https://grid.example.com"


def ok(data):
    return httpx.Response(200, json={"status": "success", "apiVersion": "4.0", "data": data})


def err(status, text=None):
    body = {"status": "error", "code": status}
    if text is not None:
        body["message"] = {"text": text, "key": "k"}
    return httpx.Response(status, json=body)


def make(handler, base=BASE):
    return MgmtClient(base, True, transport=httpx.MockTransport(handler))


def test_check_version_ok():
    def h(req):
        assert req.method == "GET" and req.url.path == "/api/versions"
        assert "authorization" not in req.headers
        return ok([3, 4])

    make(h).check_api_version()


def test_check_version_missing_v4():
    with pytest.raises(UnsupportedApiError):
        make(lambda r: ok([2, 3])).check_api_version()


@pytest.mark.parametrize("versions", [[4], ["4"], [4.0], ["3", "4"], ["4.1"], [4.1], ["3.4", "4.1"]])
def test_check_version_accepts_number_or_string(versions):
    make(lambda r: ok(versions)).check_api_version()


@pytest.mark.parametrize("versions", [["3"], ["3.9"], ["5"], [True], [None], ["x"], {"4": 1}])
def test_check_version_rejects_other_values(versions):
    with pytest.raises(UnsupportedApiError):
        make(lambda r: ok(versions)).check_api_version()


def test_login_grid_sets_bearer():
    seen = []

    def h(req):
        seen.append(req)
        if req.url.path == "/api/v4/authorize":
            assert req.method == "POST"
            body = json.loads(req.content)
            assert body == {"username": "u", "password": "p", "cookie": False, "csrfToken": False}
            return ok("tok")
        assert req.headers["Authorization"] == "Bearer tok"
        return ok([])

    c = make(h)
    c.login("u", "p")
    c.list_accounts()
    assert len(seen) == 2


def test_login_tenant_sends_account_id():
    def h(req):
        assert json.loads(req.content)["accountId"] == "123"
        return ok("tok")

    make(h).login("u", "p", account_id="123")


def test_login_wrong_password():
    with pytest.raises(AuthError) as ei:
        make(lambda r: err(401, "Invalid credentials")).login("u", "bad")
    assert "Invalid credentials" in ei.value.message
    assert "bad" not in ei.value.message


def test_login_403_is_auth_error():
    with pytest.raises(AuthError):
        make(lambda r: err(403)).login("u", "p")


def test_connection_error():
    def h(req):
        raise httpx.ConnectError("boom")

    with pytest.raises(ApiError) as ei:
        make(h).login("u", "p")
    assert ei.value.status is None
    assert ei.value.message.startswith("Verbindung fehlgeschlagen")


def test_timeout_error():
    def h(req):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(ApiError) as ei:
        make(h).check_api_version()
    assert ei.value.status is None


def _acc(i):
    return {"id": str(i), "name": f"acc{i}", "policy": {"quotaObjectBytes": 1000}}


def test_list_accounts_paginates():
    reqs = []

    def h(req):
        reqs.append(req)
        assert req.url.path == "/api/v4/grid/accounts"
        assert req.url.params["limit"] == "250"
        marker = req.url.params.get("marker")
        if marker is None:
            return ok([_acc(i) for i in range(250)])
        assert req.url.params["includeMarker"] == "false"
        if marker == "249":
            return ok([_acc(i) for i in range(250, 500)])
        assert marker == "499"
        return ok([_acc(i) for i in range(500, 503)])

    accounts = make(h).list_accounts()
    assert len(accounts) == 503
    assert reqs[1].url.params["marker"] == "249"
    assert len(reqs) == 3
    assert accounts[0].name == "acc0" and accounts[0].quota_bytes == 1000


def test_list_accounts_exact_page_then_empty():
    def h(req):
        if req.url.params.get("marker") is None:
            return ok([_acc(i) for i in range(250)])
        return ok([])

    assert len(make(h).list_accounts()) == 250


def test_account_quota_null_is_unlimited():
    def h(req):
        return ok([{"id": "1", "name": "a", "policy": {"quotaObjectBytes": None}}])

    assert make(h).list_accounts()[0].quota_bytes is None


def test_account_missing_policy_is_unlimited():
    assert make(lambda r: ok([{"id": "1", "name": "a"}])).list_accounts()[0].quota_bytes is None


def test_account_usage_parses_buckets():
    def h(req):
        assert req.method == "GET"
        assert req.url.path == "/api/v4/grid/accounts/42/usage"
        assert req.url.params["includeBucketDetail"] == "true"
        return ok(
            {
                "calculationTime": "2026-11-17T10:00:00.000Z",
                "objectCount": 7,
                "dataBytes": 700,
                "buckets": [
                    {"name": "b1", "objectCount": 3, "dataBytes": 300},
                    {"name": "b2", "objectCount": 4, "dataBytes": 400},
                ],
            }
        )

    u = make(h).account_usage("42")
    assert u.calculation_time == datetime(2026, 11, 17, 10, 0, tzinfo=timezone.utc)
    assert (u.object_count, u.data_bytes) == (7, 700)
    assert [(b.name, b.object_count, b.data_bytes) for b in u.buckets] == [
        ("b1", 3, 300),
        ("b2", 4, 400),
    ]


def test_account_usage_missing_fields():
    u = make(lambda r: ok({"objectCount": 0, "dataBytes": 0})).account_usage("1")
    assert u.calculation_time is None and u.buckets == []


def test_expired_token():
    with pytest.raises(AuthExpiredError):
        make(lambda r: err(401, "expired")).list_accounts()


def test_create_s3_key():
    def h(req):
        assert req.method == "POST"
        assert req.url.path == "/api/v4/org/users/current-user/s3-access-keys"
        assert json.loads(req.content)["expires"] == "2026-11-17T18:00:00.000Z"
        return ok({"id": "kid", "accessKey": "AK", "secretAccessKey": "secret"})

    key = make(h).create_s3_key(datetime(2026, 11, 17, 18, 0, tzinfo=timezone.utc))
    assert (key.id, key.access_key, key.secret_key) == ("kid", "AK", "secret")
    assert "secret" not in repr(key)


def test_create_s3_key_converts_offset_and_naive():
    bodies = []

    def h(req):
        bodies.append(json.loads(req.content)["expires"])
        return ok({"id": "k", "accessKey": "A", "secretAccessKey": "S"})

    c = make(h)
    c.create_s3_key(datetime(2026, 11, 17, 20, 0, tzinfo=timezone(timedelta(hours=2))))
    c.create_s3_key(datetime(2026, 11, 17, 18, 0))
    assert bodies == ["2026-11-17T18:00:00.000Z"] * 2


def test_create_s3_key_forbidden():
    with pytest.raises(PermissionDeniedError):
        make(lambda r: err(403, "no")).create_s3_key(datetime.now(timezone.utc))


def test_delete_s3_key():
    def h(req):
        assert req.method == "DELETE"
        assert req.url.path == "/api/v4/org/users/current-user/s3-access-keys/kid"
        return httpx.Response(204)

    make(h).delete_s3_key("kid")


def test_other_error_is_api_error():
    with pytest.raises(ApiError) as ei:
        make(lambda r: httpx.Response(500, text="oops")).list_accounts()
    assert ei.value.status == 500


def test_logout_swallows_errors_and_clears_token():
    def h(req):
        if req.url.path.endswith("/authorize"):
            if req.method == "POST":
                return ok("tok")
            raise httpx.ConnectError("x")
        assert "authorization" not in req.headers
        return ok([])

    c = make(h)
    c.login("u", "p")
    c.logout()
    c.list_accounts()


def test_logout_sends_delete_with_bearer():
    calls = []

    def h(req):
        calls.append((req.method, req.url.path, req.headers.get("authorization")))
        return ok("tok") if req.method == "POST" else httpx.Response(204)

    c = make(h)
    c.login("u", "p")
    c.logout()
    assert calls[1] == ("DELETE", "/api/v4/authorize", "Bearer tok")


def test_trailing_slash_base_url():
    def h(req):
        assert req.url.path == "/api/versions"
        return ok([4])

    make(h, base=BASE + "/").check_api_version()


def test_token_not_in_repr():
    c = make(lambda r: ok("tok"))
    c.login("u", "p")
    assert "tok" not in repr(c)


def test_close():
    c = make(lambda r: ok([]))
    c.close()
    assert c._http.is_closed


def test_ignores_proxy_environment(monkeypatch):
    # The admin interface is reached directly; a corporate proxy from the
    # environment answered CONNECT with "500 Internal Server Error".
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:3128")
    client = MgmtClient("https://admin.example", verify_tls=True)
    try:
        assert client._http._mounts == {}
    finally:
        client.close()


def test_login_with_real_storagegrid_response_shape():
    # Exact shape returned by a StorageGRID 11.9 admin node for POST /api/v4/authorize.
    token = "ce26f0f8-119c-48d7-aadd-9c3693a8750d"

    def h(req):
        if req.url.path == "/api/v4/authorize":
            return httpx.Response(
                200,
                json={
                    "responseTime": "2026-11-27T14:01:46.380Z",
                    "status": "success",
                    "apiVersion": "4.1",
                    "data": token,
                },
            )
        assert req.headers["Authorization"] == f"Bearer {token}"
        return httpx.Response(
            200, json={"responseTime": "x", "status": "success", "apiVersion": "4.1", "data": []}
        )

    c = make(h)
    c.login("u", "p")
    assert c.list_accounts() == []
