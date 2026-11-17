"""Grid list screen: add / edit / delete grids and connect (login)."""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, Static

from sgbrowser.config import GridConfig, save_config
from sgbrowser.mgmt_api import ApiError, MgmtClient
from sgbrowser.ui.modals import ConfirmModal, GridFormModal, LoginModal
from sgbrowser.ui.tenants import TenantsScreen


class GridsScreen(Screen):
    BINDINGS = [
        Binding("enter", "connect", "Verbinden"),
        Binding("a", "add", "Neu"),
        Binding("e", "edit", "Bearbeiten"),
        Binding("d", "delete", "Löschen"),
        Binding("q", "quit_app", "Beenden"),
    ]

    _connecting = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(
            "Keine Grids konfiguriert – mit [a] ein Grid hinzufügen.", id="grids-empty", markup=False
        )
        yield DataTable(id="grids-table", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Name", "Admin-URL", "S3-URL", "TLS")
        self._refresh_table()
        self.query_one(DataTable).focus()

    @property
    def _grids(self) -> list[GridConfig]:
        return self.app.config.grids  # type: ignore[attr-defined]

    def _refresh_table(self, select: str | None = None) -> None:
        table = self.query_one(DataTable)
        table.clear()
        for g in self._grids:
            cells = (g.name, g.admin_url, g.s3_url, "ja" if g.verify_tls else "NEIN")
            table.add_row(*(Text(c) for c in cells), key=g.name)
        self.query_one("#grids-empty").display = not self._grids
        table.display = bool(self._grids)
        if select is not None:
            table.move_cursor(row=table.get_row_index(select))

    def _selected(self) -> GridConfig | None:
        row = self.query_one(DataTable).cursor_row
        return self._grids[row] if 0 <= row < len(self._grids) else None

    def _commit(self, before: list[GridConfig], select: str | None = None) -> None:
        """Persist the already-changed grid list; on failure restore ``before``."""
        try:
            save_config(self.app.config, self.app.config_path)  # type: ignore[attr-defined]
        except Exception as exc:  # OSError, or a value TOML cannot encode
            self._grids[:] = before
            select = None
            self.app.notify(
                f"Konfiguration nicht gespeichert: {exc}", severity="error", markup=False
            )
        self._refresh_table(select=select)

    # -- add / edit / delete ----------------------------------------------

    def action_add(self) -> None:
        names = [g.name for g in self._grids]

        def done(result: GridConfig | None) -> None:
            if result is None:
                return
            before = list(self._grids)
            self._grids.append(result)
            self._commit(before, select=result.name)

        self.app.push_screen(GridFormModal(None, names), done)

    def action_edit(self) -> None:
        grid = self._selected()
        if grid is None:
            return
        names = [g.name for g in self._grids]

        def done(result: GridConfig | None) -> None:
            if result is None:
                return
            before = list(self._grids)
            self._grids[self._grids.index(grid)] = result
            self._commit(before, select=result.name)

        self.app.push_screen(GridFormModal(grid, names), done)

    def action_delete(self) -> None:
        grid = self._selected()
        if grid is None:
            return

        def done(confirmed: bool | None) -> None:
            if not confirmed:
                return
            before = list(self._grids)
            self._grids.remove(grid)
            self._commit(before)

        self.app.push_screen(ConfirmModal(f"Grid {grid.name!r} wirklich löschen?"), done)

    def action_quit_app(self) -> None:
        self.app.exit()

    # -- connect -----------------------------------------------------------

    # DataTable consumes Enter itself and reports it as RowSelected.
    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        self.action_connect()

    def action_connect(self) -> None:
        grid = self._selected()
        if grid is not None and not self._connecting:
            self._ask_login(grid)

    def _ask_login(self, grid: GridConfig, error: str = "", username: str = "") -> None:
        def done(result: tuple[str, str] | None) -> None:
            if result is None:
                return
            user, password = result
            self.app.grid_username = user  # type: ignore[attr-defined]
            self._connecting = True
            self.app.notify("Verbinde…")
            # The password lives only in this call chain; it is never stored.
            self.run_worker(
                lambda: self._login_worker(grid, user, password),
                thread=True,
                exit_on_error=False,
            )

        self.app.push_screen(LoginModal(f"Login: {grid.name}", error, username), done)

    def _login_worker(self, grid: GridConfig, user: str, password: str) -> None:
        app = self.app
        mgmt: MgmtClient | None = None
        try:
            mgmt = app.mgmt_factory(grid.admin_url, grid.verify_tls)  # type: ignore[attr-defined]
            # Register before login so close_grid() can clean up an in-flight login.
            app.grid_mgmt = mgmt  # type: ignore[attr-defined]
            mgmt.check_api_version()
            mgmt.login(user, password)
        except ApiError as exc:
            self._login_failed(mgmt, grid, user, str(exc))
            return
        except Exception as exc:  # unexpected: keep the dialog flow, never crash
            self._login_failed(mgmt, grid, user, f"Unerwarteter Fehler: {exc}")
            return
        if app.shutting_down or app.grid_mgmt is not mgmt:  # type: ignore[attr-defined]
            self._discard(mgmt)  # app quit while logging in
            return
        self._call_in_app(self._login_succeeded, mgmt, grid)

    def _call_in_app(self, fn, *args) -> None:
        try:
            self.app.call_from_thread(fn, *args)
        except Exception:  # app already gone
            pass

    @staticmethod
    def _discard(mgmt: MgmtClient | None) -> None:
        if mgmt is None:
            return
        for step in (mgmt.logout, mgmt.close):
            try:
                step()
            except Exception:
                pass

    def _login_failed(
        self, mgmt: MgmtClient | None, grid: GridConfig, user: str, message: str
    ) -> None:
        app = self.app
        if mgmt is not None and app.grid_mgmt is mgmt:  # type: ignore[attr-defined]
            app.grid_mgmt = None  # type: ignore[attr-defined]
        self._discard(mgmt)
        if app.shutting_down:  # type: ignore[attr-defined]
            return
        self._call_in_app(self._reopen_login, grid, message, user)

    def _reopen_login(self, grid: GridConfig, message: str, user: str) -> None:
        self._connecting = False
        self._ask_login(grid, message, user)

    def _login_succeeded(self, mgmt: MgmtClient, grid: GridConfig) -> None:
        app = self.app
        self._connecting = False
        app.grid = grid  # type: ignore[attr-defined]
        app.grid_mgmt = mgmt  # type: ignore[attr-defined]
        if not grid.verify_tls:
            app.notify("TLS-Prüfung ist für dieses Grid deaktiviert", severity="warning", timeout=8)
        app.push_screen(TenantsScreen())
