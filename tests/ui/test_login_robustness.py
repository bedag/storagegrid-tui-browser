import asyncio
import threading

from textual.widgets import Static
from test_app_grids import FakeMgmt, grid, login, make_app, text_of, wait_for

from sgbrowser.config import AppConfig, Settings, save_config
from sgbrowser.ui.app import SgBrowserApp
from sgbrowser.ui.grids import GridsScreen
from sgbrowser.ui.modals import LoginModal
from sgbrowser.ui.tenants import TenantsScreen


class SlowMgmt(FakeMgmt):
    def __init__(self):
        super().__init__()
        self.gate = threading.Event()

    def login(self, username, password, account_id=None):
        self.gate.wait(5)
        super().login(username, password)


def app_with(tmp_path, factory, grids=None):
    cfg = AppConfig(grids=grids or [grid()], settings=Settings())
    save_config(cfg, tmp_path / "c.toml")
    return SgBrowserApp(cfg, tmp_path / "c.toml", mgmt_factory=factory)


async def test_factory_failure_reopens_login(tmp_path):
    def boom(url, verify):
        raise ValueError("bad tls setup")

    app = app_with(tmp_path, boom)
    async with app.run_test() as pilot:
        await pilot.pause()
        await login(pilot)
        await wait_for(
            pilot,
            lambda: isinstance(app.screen, LoginModal)
            and "bad tls setup" in text_of(app.screen.query_one("#login-error", Static)),
        )
        assert app.grid_mgmt is None


async def test_concurrent_login_is_ignored(tmp_path):
    fake = SlowMgmt()
    calls = []

    def factory(url, verify):
        calls.append(url)
        return fake

    app = app_with(tmp_path, factory)
    async with app.run_test() as pilot:
        await pilot.pause()
        await login(pilot)
        await wait_for(pilot, lambda: len(calls) == 1 and isinstance(app.screen, GridsScreen))
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, GridsScreen)  # no second login dialog
        fake.gate.set()
        await wait_for(pilot, lambda: isinstance(app.screen, TenantsScreen))
        assert len(calls) == 1
        assert sum(isinstance(s, TenantsScreen) for s in app.screen_stack) == 1


async def test_quit_during_login_cleans_up(tmp_path):
    fake = SlowMgmt()
    app = app_with(tmp_path, lambda u, v: fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await login(pilot)
        await wait_for(pilot, lambda: app.grid_mgmt is fake)
        await pilot.press("q")
        await pilot.pause()
    fake.gate.set()
    for _ in range(100):
        if fake.logged_out and fake.closed:
            break
        await asyncio.sleep(0.02)
    assert fake.logged_out and fake.closed


async def test_notify_warning_on_insecure_connect(tmp_path):
    app, _, _ = make_app(tmp_path, [grid(verify=False)])
    async with app.run_test() as pilot:
        await pilot.pause()
        await login(pilot)
        await wait_for(pilot, lambda: isinstance(app.screen, TenantsScreen))
        assert any(
            n.severity == "warning" and "TLS" in n.message for n in app._notifications
        )
