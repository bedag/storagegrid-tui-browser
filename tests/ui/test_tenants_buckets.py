import asyncio
import threading
from datetime import datetime, timezone

from test_app_grids import FakeMgmt, text_of, wait_for
from textual.widgets import DataTable, Static

from sgbrowser.config import AppConfig, GridConfig, Settings, save_config
from sgbrowser.mgmt_api import (
    Account,
    AccountUsage,
    AuthError,
    AuthExpiredError,
    BucketUsage,
    PermissionDeniedError,
    S3KeyInfo,
)
from sgbrowser.ui.app import SgBrowserApp
from sgbrowser.ui.buckets import BucketsScreen
from sgbrowser.ui.modals import LoginModal, S3KeyModal
from sgbrowser.ui.objects_view import ObjectsScreen
from sgbrowser.ui.tenants import TenantsScreen

TB = 10**12


def usage(data_bytes=0, buckets=()):
    return AccountUsage(
        datetime(2026, 11, 17, 8, 30, tzinfo=timezone.utc),
        sum(b.object_count for b in buckets),
        data_bytes,
        list(buckets),
    )


ACCOUNTS = [
    Account("1", "finance", 10 * TB),
    Account("2", "ops", None),
    Account("3", "finlab", int(1.6 * TB)),
]
USAGES = {
    "1": usage(int(7.31 * TB), [BucketUsage("reports", 12, 3000), BucketUsage("logs", 5, 10)]),
    "2": usage(2 * TB),
    "3": usage(int(1.5 * TB)),
}


class GridFake(FakeMgmt):
    def __init__(self, accounts=ACCOUNTS, usages=USAGES, expire_list_once=False):
        super().__init__()
        self.accounts = accounts
        self.usages = usages
        self.expire_list_once = expire_list_once
        self.usage_calls: list[str] = []

    def list_accounts(self):
        if self.expire_list_once:
            self.expire_list_once = False
            raise AuthExpiredError(401, "expired")
        return list(self.accounts)

    def account_usage(self, account_id):
        self.usage_calls.append(account_id)
        result = self.usages[account_id]
        if isinstance(result, Exception):
            raise result
        return result


class TenantFake(FakeMgmt):
    def __init__(self, login_error=None, key_error=None):
        super().__init__(login_error)
        self.key_error = key_error
        self.login_gate = threading.Event()
        self.login_gate.set()
        self.key_gate = threading.Event()
        self.key_gate.set()
        self.account_ids: list[str | None] = []
        self.deleted_keys: list[str] = []

    def login(self, username, password, account_id=None):
        self.login_gate.wait(5)
        self.account_ids.append(account_id)
        super().login(username, password)

    def create_s3_key(self, expires):
        self.key_gate.wait(5)
        if self.key_error:
            raise self.key_error
        return S3KeyInfo("key-1", "AKID", "SECRET")

    def delete_s3_key(self, key_id):
        self.deleted_keys.append(key_id)


class Harness:
    def __init__(
        self, tmp_path, grid_fake=None, tenant_fakes=None, grid_cfg=None, s3_error=None
    ):
        self.grid_fake = grid_fake or GridFake()
        self.tenant_fakes = list(tenant_fakes or [TenantFake()])
        self.mgmt_calls: list[str] = []
        self.s3_calls: list[tuple] = []
        self.s3_error = s3_error
        grid_cfg = grid_cfg or GridConfig("g1", "https://adm.example", "https://s3.example", True)
        cfg = AppConfig(grids=[grid_cfg], settings=Settings())
        save_config(cfg, tmp_path / "c.toml")
        self.app = SgBrowserApp(
            cfg,
            tmp_path / "c.toml",
            mgmt_factory=self._mgmt,
            s3_factory=self._s3,
        )

    def _s3(self, *args):
        self.s3_calls.append(args)
        if self.s3_error:
            raise self.s3_error
        return object()

    def _mgmt(self, url, verify):
        self.mgmt_calls.append(url)
        if len(self.mgmt_calls) == 1:
            return self.grid_fake
        return self.tenant_fakes.pop(0)


async def open_tenants(h, pilot):
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()
    await pilot.press(*"admin", "enter", *"secret", "enter")
    await wait_for(pilot, lambda: isinstance(h.app.screen, TenantsScreen))
    await wait_for(pilot, lambda: len(h.grid_fake.usage_calls) >= len(h.grid_fake.accounts))
    await pilot.pause()


def rows(table: DataTable):
    return [[str(c) for c in table.get_row_at(i)] for i in range(table.row_count)]


def names(h):
    return [r[0] for r in rows(h.app.screen.query_one(DataTable))]


async def open_buckets(h, pilot, row=0):
    for _ in range(row):
        await pilot.press("down")
    await pilot.press("enter")
    await wait_for(pilot, lambda: isinstance(h.app.screen, BucketsScreen))


async def tenant_login(pilot, password="secret"):
    await pilot.press("enter")
    await pilot.pause()
    await pilot.press(*"tuser", "enter", *password, "enter")


async def test_tenants_show_quota_and_usage(tmp_path):
    h = Harness(tmp_path)
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await wait_for(pilot, lambda: rows(h.app.screen.query_one(DataTable))[0][3] != "…")
        by_name = {r[0]: r for r in rows(h.app.screen.query_one(DataTable))}
        assert by_name["finance"][2:] == ["10.00 TB", "17", "7.31 TB", "73%"]
        assert by_name["ops"][2:] == ["unlimited", "0", "2.00 TB", "–"]


async def test_failed_usage_shows_question_mark(tmp_path):
    usages = {**USAGES, "2": RuntimeError("boom")}
    h = Harness(tmp_path, GridFake(usages=usages))
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await wait_for(pilot, lambda: all(r[3] != "…" for r in rows(h.app.screen.query_one(DataTable))))
        by_name = {r[0]: r for r in rows(h.app.screen.query_one(DataTable))}
        assert by_name["ops"][3:] == ["?", "?", "?"]
        assert by_name["finance"][5] == "73%"


async def test_filter_tenants(tmp_path):
    h = Harness(tmp_path)
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await pilot.press("slash")
        await pilot.pause()
        await pilot.press(*"FIN", "enter")
        await pilot.pause()
        assert names(h) == ["finance", "finlab"]
        assert "Filter: FIN" in text_of(h.app.screen.query_one("#tenants-status", Static))
        await pilot.press("slash", "enter")  # empty clears
        await pilot.pause()
        assert names(h) == ["finance", "finlab", "ops"]


async def test_sort_cycle(tmp_path):
    h = Harness(tmp_path)
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await wait_for(pilot, lambda: all(r[3] != "…" for r in rows(h.app.screen.query_one(DataTable))))
        assert names(h) == ["finance", "finlab", "ops"]
        await pilot.press("s")  # Belegt desc
        assert names(h) == ["finance", "ops", "finlab"]
        await pilot.press("s")  # % desc (94, 73), unlimited (no %) last
        assert names(h) == ["finlab", "finance", "ops"]
        await pilot.press("s")  # back to name
        assert names(h) == ["finance", "finlab", "ops"]
        assert "Name ↑" in text_of(h.app.screen.query_one("#tenants-status", Static))


async def test_sort_unknown_usage_last(tmp_path):
    h = Harness(tmp_path, GridFake(usages={**USAGES, "1": RuntimeError("x")}))
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await wait_for(pilot, lambda: all(r[3] != "…" for r in rows(h.app.screen.query_one(DataTable))))
        await pilot.press("s")
        assert names(h) == ["ops", "finlab", "finance"]


async def test_expired_token_prompts_relogin(tmp_path):
    h = Harness(tmp_path, GridFake(expire_list_once=True))
    async with h.app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press(*"admin", "enter", *"secret", "enter")
        await wait_for(
            pilot,
            lambda: isinstance(h.app.screen, LoginModal)
            and "Grid-Login" in text_of(h.app.screen.query_one("#login-title", Static)),
        )
        assert any("Sitzung abgelaufen" in n.message for n in h.app._notifications)
        await pilot.press(*"secret2", "enter")  # user name is prefilled
        await wait_for(pilot, lambda: isinstance(h.app.screen, TenantsScreen))
        await wait_for(pilot, lambda: names(h) == ["finance", "finlab", "ops"])
        assert h.grid_fake.logins == ["admin", "admin"]
        assert h.mgmt_calls == ["https://adm.example"]  # re-login reuses the grid client


async def test_reload_refetches(tmp_path):
    h = Harness(tmp_path)
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await wait_for(pilot, lambda: all(r[3] != "…" for r in rows(h.app.screen.query_one(DataTable))))
        h.grid_fake.accounts = [Account("2", "ops", None)]
        await pilot.press("r")
        await wait_for(pilot, lambda: names(h) == ["ops"])


async def test_buckets_from_usage_without_tenant_login(tmp_path):
    h = Harness(tmp_path)
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await wait_for(pilot, lambda: all(r[3] != "…" for r in rows(h.app.screen.query_one(DataTable))))
        calls = len(h.grid_fake.usage_calls)
        await open_buckets(h, pilot)  # "finance"
        await pilot.pause()
        table = h.app.screen.query_one(DataTable)
        assert rows(table) == [["reports", "12", "3.00 KB"], ["logs", "5", "10 B"]]
        assert "Stand: 2026-11-17 08:30:00" in text_of(h.app.screen.query_one("#buckets-status", Static))
        assert h.mgmt_calls == ["https://adm.example"]  # no tenant client created
        assert len(h.grid_fake.usage_calls) == calls  # cached usage, no extra call
        assert not h.app.tenant_sessions


async def test_tenant_session_temp_key_path(tmp_path):
    tenant = TenantFake()
    h = Harness(tmp_path, tenant_fakes=[tenant])
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await open_buckets(h, pilot)
        await tenant_login(pilot)
        await wait_for(pilot, lambda: "1" in h.app.tenant_sessions)
        assert tenant.account_ids == ["1"]
        assert not any(isinstance(s, S3KeyModal) for s in h.app.screen_stack)
        assert h.s3_calls[0][1].access_key == "AKID"
        await wait_for(pilot, lambda: isinstance(h.app.screen, ObjectsScreen))


async def test_tenant_session_manual_key_fallback(tmp_path):
    tenant = TenantFake(key_error=PermissionDeniedError(403, "no"))
    h = Harness(tmp_path, tenant_fakes=[tenant])
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await open_buckets(h, pilot)
        await tenant_login(pilot)
        await wait_for(pilot, lambda: isinstance(h.app.screen, S3KeyModal))
        await pilot.press(*"MYKEY", "enter", *"MYSECRET", "enter")
        await wait_for(pilot, lambda: "1" in h.app.tenant_sessions)
        assert h.s3_calls[0][1].access_key == "MYKEY"
        assert h.s3_calls[0][1].secret_key == "MYSECRET"
        assert tenant.deleted_keys == []


async def test_manual_key_cancel_cleans_up(tmp_path):
    tenant = TenantFake(key_error=PermissionDeniedError(403, "no"))
    h = Harness(tmp_path, tenant_fakes=[tenant])
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await open_buckets(h, pilot)
        await tenant_login(pilot)
        await wait_for(pilot, lambda: isinstance(h.app.screen, S3KeyModal))
        await pilot.press("escape")
        await wait_for(pilot, lambda: tenant.logged_out and tenant.closed)
        assert h.app.tenant_sessions == {}
        assert isinstance(h.app.screen, BucketsScreen)


async def test_tenant_login_cancel_creates_no_client(tmp_path):
    h = Harness(tmp_path)
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await open_buckets(h, pilot)
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(h.app.screen, BucketsScreen)
        assert h.mgmt_calls == ["https://adm.example"]
        await pilot.press("enter")  # can open the dialog again after cancel
        await pilot.pause()
        assert isinstance(h.app.screen, LoginModal)


async def test_tenant_wrong_password_reopens_login(tmp_path):
    bad = TenantFake(login_error=AuthError(401, "Ungültige Zugangsdaten"))
    good = TenantFake()
    h = Harness(tmp_path, tenant_fakes=[bad, good])
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await open_buckets(h, pilot)
        await tenant_login(pilot, "wrong")
        await wait_for(
            pilot,
            lambda: isinstance(h.app.screen, LoginModal)
            and "Ungültige Zugangsdaten" in text_of(h.app.screen.query_one("#login-error", Static)),
        )
        assert bad.logged_out and bad.closed
        await pilot.press(*"secret", "enter")  # user name stays prefilled
        await wait_for(pilot, lambda: "1" in h.app.tenant_sessions)
        assert good.logins == ["tuser"]


async def test_tenant_s3_override_used(tmp_path):
    cfg = GridConfig(
        "g1", "https://adm.example", "https://s3.example", True, {"1": "https://s3-special.example"}
    )
    h = Harness(tmp_path, grid_cfg=cfg)
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await open_buckets(h, pilot)
        await tenant_login(pilot)
        await wait_for(pilot, lambda: bool(h.s3_calls))
        url, creds, verify, workers = h.s3_calls[0]
        assert (url, verify, workers) == ("https://s3-special.example", True, 16)


async def test_leaving_buckets_closes_tenant(tmp_path):
    tenant = TenantFake()
    h = Harness(tmp_path, tenant_fakes=[tenant])
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await open_buckets(h, pilot)
        await tenant_login(pilot)
        await wait_for(pilot, lambda: isinstance(h.app.screen, ObjectsScreen))
        await pilot.press("escape")  # leaves the object view only: the session stays open
        await wait_for(pilot, lambda: isinstance(h.app.screen, BucketsScreen))
        assert "1" in h.app.tenant_sessions and not tenant.logged_out
        await pilot.press("escape")
        await wait_for(pilot, lambda: tenant.logged_out and tenant.closed)
        assert isinstance(h.app.screen, TenantsScreen)
        assert h.app.tenant_sessions == {}
        assert tenant.deleted_keys == ["key-1"]
        assert tenant.logged_out and tenant.closed
        assert h.grid_fake.logged_out is False  # grid session stays open


async def test_back_from_tenants_closes_grid(tmp_path):
    h = Harness(tmp_path)
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await pilot.press("escape")
        await wait_for(pilot, lambda: h.grid_fake.logged_out and h.grid_fake.closed)
        assert h.app.grid_mgmt is None


async def test_leaving_during_tenant_login_cleans_up(tmp_path):
    tenant = TenantFake()
    tenant.login_gate.clear()
    h = Harness(tmp_path, tenant_fakes=[tenant])
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await open_buckets(h, pilot)
        await tenant_login(pilot)
        await wait_for(pilot, lambda: isinstance(h.app.screen, BucketsScreen))
        await pilot.press("escape")  # leave while the login call is blocked
        await pilot.pause()
        tenant.login_gate.set()
        await wait_for(pilot, lambda: tenant.logged_out and tenant.closed)
        assert h.app.tenant_sessions == {}
        assert tenant.deleted_keys == ["key-1"]


async def test_leaving_during_key_creation_deletes_key(tmp_path):
    tenant = TenantFake()
    tenant.key_gate.clear()
    h = Harness(tmp_path, tenant_fakes=[tenant])
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await open_buckets(h, pilot)
        await tenant_login(pilot)
        await wait_for(pilot, lambda: tenant.account_ids == ["1"])
        await pilot.press("escape")
        await pilot.pause()
        tenant.key_gate.set()
        await wait_for(pilot, lambda: tenant.logged_out and tenant.closed)
        assert tenant.deleted_keys == ["key-1"]
        assert h.app.tenant_sessions == {}


async def test_quit_during_tenant_login_cleans_up(tmp_path):
    tenant = TenantFake()
    tenant.login_gate.clear()
    h = Harness(tmp_path, tenant_fakes=[tenant])
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await open_buckets(h, pilot)
        await tenant_login(pilot)
        await wait_for(pilot, lambda: isinstance(h.app.screen, BucketsScreen))
        await pilot.pause()
    tenant.login_gate.set()  # worker was cancelled by app exit; the thread still finishes
    for _ in range(100):
        if tenant.logged_out and tenant.closed:
            break
        await asyncio.sleep(0.02)
    assert tenant.logged_out and tenant.closed


async def test_s3_factory_failure_deletes_key_and_discards_client(tmp_path):
    tenant = TenantFake()
    h = Harness(tmp_path, tenant_fakes=[tenant], s3_error=RuntimeError("bad endpoint"))
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await open_buckets(h, pilot)
        await tenant_login(pilot)
        await wait_for(pilot, lambda: tenant.logged_out and tenant.closed)
        assert tenant.deleted_keys == ["key-1"]
        assert h.app.tenant_sessions == {}
        assert any("bad endpoint" in n.message for n in h.app._notifications)


async def test_concurrent_ensure_creates_one_session(tmp_path):
    h = Harness(tmp_path, tenant_fakes=[TenantFake(), TenantFake()])
    results = []
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        account = ACCOUNTS[0]

        async def ensure():
            results.append(await h.app.ensure_tenant_session(account))

        h.app.run_worker(ensure())
        h.app.run_worker(ensure())
        await pilot.pause()
        await pilot.press(*"tuser", "enter", *"secret", "enter")
        await wait_for(pilot, lambda: len(results) == 2)
        assert results[0] is results[1] is h.app.tenant_sessions["1"]
        assert len(h.mgmt_calls) == 2  # grid + exactly one tenant client
        assert len(h.s3_calls) == 1


class GatedGridFake(GridFake):
    """Grid fake whose login blocks while `gate` is cleared."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.gate = threading.Event()
        self.gate.set()

    def login(self, username, password, account_id=None):
        self.gate.wait(5)
        super().login(username, password, account_id)


def spy_end_relogin(app):
    """Record exceptions raised by the re-login retries (the worker swallows them)."""
    errors: list[Exception] = []
    original = app._end_relogin

    def spy(success):
        try:
            original(success)
        except Exception as exc:
            errors.append(exc)
            raise

    app._end_relogin = spy
    return errors


async def relogin_then_leave(h, pilot, fake):
    await wait_for(pilot, lambda: isinstance(h.app.screen, LoginModal))
    fake.gate.clear()
    await pilot.press(*"secret2", "enter")  # re-login now blocks in the worker thread
    await wait_for(pilot, lambda: not isinstance(h.app.screen, LoginModal))
    await pilot.press("escape")  # leave the screen whose retry is queued
    await pilot.pause()
    fake.gate.set()
    await wait_for(pilot, lambda: not h.app._relogin_active)
    await pilot.pause()


async def test_relogin_retry_after_leaving_buckets_is_ignored(tmp_path):
    fake = GatedGridFake()
    h = Harness(tmp_path, fake)
    errors = spy_end_relogin(h.app)
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        await open_buckets(h, pilot)
        fake.usages = {**USAGES, "1": AuthExpiredError(401, "expired")}
        await pilot.press("r")
        await relogin_then_leave(h, pilot, fake)
        assert isinstance(h.app.screen, TenantsScreen)
        assert errors == []
        assert fake.logins == ["admin", "admin"]


async def test_relogin_retry_after_leaving_tenants_is_ignored(tmp_path):
    fake = GatedGridFake()
    h = Harness(tmp_path, fake)
    errors = spy_end_relogin(h.app)
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        fake.expire_list_once = True
        await pilot.press("r")
        await relogin_then_leave(h, pilot, fake)
        assert not isinstance(h.app.screen, TenantsScreen)
        assert errors == []


async def test_column_headers(tmp_path):
    h = Harness(tmp_path)
    async with h.app.run_test() as pilot:
        await open_tenants(h, pilot)
        labels = [str(c.label) for c in h.app.screen.query_one(DataTable).ordered_columns]
        assert labels == ["Tenants", "Account-ID", "Quota", "Objekte", "Belegt", "%"]
        await pilot.press("enter")
        await wait_for(pilot, lambda: type(h.app.screen).__name__ == "BucketsScreen")
        labels = [str(c.label) for c in h.app.screen.query_one(DataTable).ordered_columns]
        assert labels == ["Buckets", "Objekte", "Grösse"]
