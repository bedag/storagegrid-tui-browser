import asyncio

import pytest
from textual.widgets import DataTable, Input, Static

from sgbrowser.config import AppConfig, GridConfig, Settings, load_config, save_config
from sgbrowser.mgmt_api import AuthError
from sgbrowser.ui.app import SgBrowserApp
from sgbrowser.ui.grids import GridsScreen
from sgbrowser.ui.modals import ConfirmModal, LoginModal
from sgbrowser.ui.tenants import TenantsScreen


class FakeMgmt:
    def __init__(self, login_error: Exception | None = None):
        self.login_error = login_error
        self.logins: list[str] = []
        self.closed = False
        self.logged_out = False

    def check_api_version(self) -> None:
        pass

    def login(self, username, password, account_id=None) -> None:
        self.logins.append(username)
        if self.login_error:
            raise self.login_error

    def logout(self) -> None:
        self.logged_out = True

    def close(self) -> None:
        self.closed = True


class FakeSession:
    def __init__(self):
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


def grid(name="g1", verify=True):
    return GridConfig(name, f"https://{name}.example:443", f"https://s3.{name}.example", verify)


def make_app(tmp_path, grids=None, fake=None):
    cfg = AppConfig(grids=grids if grids is not None else [grid()], settings=Settings())
    path = tmp_path / "config.toml"
    save_config(cfg, path)
    fake = fake or FakeMgmt()
    return SgBrowserApp(cfg, path, mgmt_factory=lambda url, verify: fake), path, fake


async def wait_for(pilot, cond, tries=100):
    for _ in range(tries):
        await pilot.pause()
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached")


async def login(pilot, password="secret"):
    await pilot.press("enter")
    await pilot.pause()
    await pilot.press(*"admin", "enter", *password, "enter")


def text_of(widget: Static) -> str:
    return str(widget.render())


async def test_lists_grids_from_config(tmp_path):
    app, _, _ = make_app(tmp_path, [grid("a"), grid("b")])
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one(DataTable)
        assert table.row_count == 2
        assert [str(table.get_row_at(i)[0]) for i in range(2)] == ["a", "b"]


async def test_add_grid_saves_config(tmp_path):
    app, path, _ = make_app(tmp_path, [])
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        await pilot.press(*"new", "enter")
        await pilot.press(*"https://adm.example", "enter")
        await pilot.press(*"https://s3.example", "enter")
        await pilot.pause()
        assert isinstance(app.screen, GridsScreen)
    saved = load_config(path)
    assert [g.name for g in saved.grids] == ["new"]
    assert saved.grids[0].admin_url == "https://adm.example"


async def test_add_grid_rejects_http_url_inline(tmp_path):
    app, path, _ = make_app(tmp_path, [])
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        await pilot.press(*"new", "enter")
        await pilot.press(*"http://adm.example", "enter")
        await pilot.press(*"https://s3.example", "enter")
        await pilot.pause()
        assert "https://" in text_of(app.screen.query_one("#grid-error", Static))
        assert not isinstance(app.screen, GridsScreen)
    assert load_config(path).grids == []


async def test_delete_grid_requires_confirm(tmp_path):
    app, path, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("d", "n")
        await pilot.pause()
        assert len(load_config(path).grids) == 1
        await pilot.press("d", "enter")  # Enter defaults to "Nein"
        await pilot.pause()
        assert len(load_config(path).grids) == 1
        await pilot.press("d", "y")
        await pilot.pause()
        assert load_config(path).grids == []


async def test_login_wrong_password_shows_error(tmp_path):
    fake = FakeMgmt(login_error=AuthError(401, "Ungültige Zugangsdaten"))
    app, _, _ = make_app(tmp_path, fake=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await login(pilot)
        await wait_for(
            pilot,
            lambda: isinstance(app.screen, LoginModal)
            and "Ungültige Zugangsdaten" in text_of(app.screen.query_one("#login-error", Static)),
        )
        assert app.is_running
        assert app.screen.query_one("#login-password", Input).value == ""
        assert app.screen.query_one("#login-user", Input).value == "admin"
        assert app.grid_mgmt is None
        assert not any(isinstance(s, TenantsScreen) for s in app.screen_stack)


async def test_login_success_pushes_tenants_screen(tmp_path):
    app, _, fake = make_app(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        await login(pilot)
        await wait_for(pilot, lambda: isinstance(app.screen, TenantsScreen))
        assert fake.logins == ["admin"]
        assert app.grid_mgmt is fake
        assert app.grid.name == "g1"


async def test_tls_warning_shown(tmp_path):
    app, _, _ = make_app(tmp_path, [grid(verify=False)])
    async with app.run_test() as pilot:
        await pilot.pause()
        await login(pilot)
        await wait_for(pilot, lambda: isinstance(app.screen, TenantsScreen))
        warning = app.screen.query_one("#tls-warning", Static)
        assert "TLS-Prüfung deaktiviert" in text_of(warning)
        assert warning.display


async def test_no_tls_warning_when_verifying(tmp_path):
    app, _, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        await login(pilot)
        await wait_for(pilot, lambda: isinstance(app.screen, TenantsScreen))
        assert not app.screen.query_one("#tls-warning", Static).display


async def test_quit_closes_tenant_sessions(tmp_path):
    app, _, fake = make_app(tmp_path)
    session = FakeSession()
    app.tenant_sessions["42"] = session
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()
    assert session.closed == 1
    assert app.tenant_sessions == {}


async def test_close_grid_logs_out_and_is_idempotent(tmp_path):
    app, _, fake = make_app(tmp_path)
    session = FakeSession()
    app.grid_mgmt = fake
    app.tenant_sessions["1"] = session
    app.close_grid()
    app.close_grid()
    assert session.closed == 1
    assert fake.logged_out and fake.closed
    assert app.grid_mgmt is None


async def test_password_not_persisted(tmp_path):
    app, path, _ = make_app(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        await login(pilot, password="hunter2-xyz")
        await wait_for(pilot, lambda: isinstance(app.screen, TenantsScreen))
        assert not any(isinstance(s, LoginModal) for s in app.screen_stack)
        for screen in app.screen_stack:
            assert all("hunter2-xyz" not in i.value for i in screen.query(Input))
    assert "hunter2-xyz" not in path.read_text(encoding="utf-8")
    assert "hunter2-xyz" not in repr(vars(app))


async def test_grid_name_with_markup_shown_raw(tmp_path):
    from textual.widgets._data_table import default_cell_formatter

    g = GridConfig("g[/b]", "https://a.example", "https://s.example", True)
    app, _, _ = make_app(tmp_path, [g])
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one(DataTable)
        assert default_cell_formatter(table.get_row_at(0)[0]).plain == "g[/b]"
        await pilot.press("enter")
        await wait_for(pilot, lambda: isinstance(app.screen, LoginModal))
        assert text_of(app.screen.query_one("#login-title", Static)) == "Login: g[/b]"
        await pilot.pause()
        assert app.is_running


def _unwritable(app, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    app.config_path = blocker / "config.toml"  # mkdir of the parent fails


def _save_errors(app):
    return [n for n in app._notifications if "nicht gespeichert" in n.message]


async def test_add_grid_save_failure_rolls_back(tmp_path):
    app, _, _ = make_app(tmp_path, [grid("a")])
    _unwritable(app, tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        await pilot.press(*"new[/b]", "enter")
        await pilot.press(*"https://adm.example", "enter")
        await pilot.press(*"https://s3.example", "enter")
        await wait_for(pilot, lambda: bool(_save_errors(app)))
        assert isinstance(app.screen, GridsScreen)
        assert [g.name for g in app.config.grids] == ["a"]
        assert app.screen.query_one(DataTable).row_count == 1
        assert all(not n.markup for n in _save_errors(app))
        assert app.is_running


async def test_edit_grid_save_failure_rolls_back(tmp_path):
    app, _, _ = make_app(tmp_path, [grid("a")])
    _unwritable(app, tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("e")
        await pilot.pause()
        await pilot.press("end", *"x", "enter", "enter", "enter")
        await wait_for(pilot, lambda: bool(_save_errors(app)))
        assert [g.name for g in app.config.grids] == ["a"]
        assert str(app.screen.query_one(DataTable).get_row_at(0)[0]) == "a"


async def test_delete_grid_save_failure_rolls_back(tmp_path):
    app, _, _ = make_app(tmp_path, [grid("a"), grid("b")])
    _unwritable(app, tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("d")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmModal))
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(_save_errors(app)))
        assert [g.name for g in app.config.grids] == ["a", "b"]
        assert app.screen.query_one(DataTable).row_count == 2
