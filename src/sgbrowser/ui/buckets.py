"""Bucket list of one tenant, taken from the grid usage API (no tenant login needed)."""

from __future__ import annotations

from collections.abc import Callable

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, Static

from sgbrowser.credentials import TenantSession
from sgbrowser.mgmt_api import Account, AccountUsage, AuthExpiredError, BucketUsage
from sgbrowser.ui.widgets import TlsWarning
from sgbrowser.units import format_bytes


class BucketsScreen(Screen):
    BINDINGS = [
        Binding("enter", "open", "Objekte"),
        Binding("x", "delete", "Bucket löschen"),
        Binding("r", "reload", "Neu laden"),
        Binding("escape", "back", "Zurück"),
    ]

    def __init__(self, account: Account, usage: AccountUsage | None = None) -> None:
        super().__init__()
        self.account = account
        self._usage = usage
        self._opening = False
        self._gen = 0

    def compose(self) -> ComposeResult:
        yield Header()
        yield TlsWarning(self.app.grid.verify_tls)  # type: ignore[attr-defined]
        yield Static("", id="buckets-status", markup=False)
        yield DataTable(id="buckets-table", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Buckets", "Objekte", "Grösse")
        self.query_one(DataTable).focus()
        if self._usage is not None:
            self._refresh_view()
        else:
            self._load()

    # -- loading -----------------------------------------------------------

    def _load(self) -> None:
        self._gen += 1
        gen = self._gen
        self.query_one("#buckets-status", Static).update(f"Tenant: {self.account.name} | Lade…")
        self.run_worker(lambda: self._fetch(gen), thread=True)

    def _fetch(self, gen: int) -> None:
        app = self.app
        mgmt = app.grid_mgmt  # type: ignore[attr-defined]
        if mgmt is None:
            return
        try:
            usage = mgmt.account_usage(self.account.id)
        except AuthExpiredError:
            app.call_in_ui(app.relogin_grid, self._retry_load)  # type: ignore[attr-defined]
            return
        except Exception as exc:
            app.call_in_ui(self._load_failed, gen, str(exc))  # type: ignore[attr-defined]
            return
        app.call_in_ui(self._loaded, gen, usage)  # type: ignore[attr-defined]

    def _retry_load(self) -> None:
        # Runs after a grid re-login, possibly after the user left this screen.
        if self.is_attached:
            self._load()

    def _load_failed(self, gen: int, message: str) -> None:
        if gen == self._gen and self.is_attached:
            self.query_one("#buckets-status", Static).update(f"Tenant: {self.account.name}")
            self.app.notify(
                f"Buckets konnten nicht geladen werden: {message}", severity="error", markup=False
            )

    def _loaded(self, gen: int, usage: AccountUsage) -> None:
        if gen == self._gen and self.is_attached:
            self._usage = usage
            self._refresh_view()

    def _refresh_view(self) -> None:
        usage = self._usage
        assert usage is not None
        table = self.query_one(DataTable)
        table.clear()
        for b in usage.buckets:
            table.add_row(
                Text(b.name), str(b.object_count), format_bytes(b.data_bytes), key=b.name
            )
        when = usage.calculation_time
        stand = when.isoformat(sep=" ", timespec="seconds") if when else "unbekannt"
        self.query_one("#buckets-status", Static).update(
            f"Tenant: {self.account.name} | Stand: {stand}"
        )

    # -- actions ---------------------------------------------------------------

    # DataTable consumes Enter itself and reports it as RowSelected.
    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        self.action_open()

    def _selected_bucket(self) -> BucketUsage | None:
        if self._usage is None or not self._usage.buckets:
            return None
        row = self.query_one(DataTable).cursor_row
        buckets = self._usage.buckets
        return buckets[row] if 0 <= row < len(buckets) else None

    def action_open(self) -> None:
        bucket = self._selected_bucket()
        if self._opening or bucket is None:
            return
        from sgbrowser.ui.objects_view import ObjectsScreen

        self._with_session(lambda session: ObjectsScreen(session, bucket.name))

    def action_delete(self) -> None:
        bucket = self._selected_bucket()
        if self._opening or bucket is None:
            return
        from sgbrowser.ui.delete_bucket import DeleteBucketScreen

        # Captured now: the usage may be reloaded while the tenant login runs.
        when = self._usage.calculation_time  # type: ignore[union-attr]
        workers = self.app.config.settings.delete_workers  # type: ignore[attr-defined]
        self._with_session(
            lambda session: DeleteBucketScreen(session, bucket, when, workers),
            self._after_delete,
        )

    def _with_session(
        self, make_screen: Callable[[TenantSession], Screen], callback: Callable | None = None
    ) -> None:
        """Open the tenant session (login if needed), then push `make_screen(session)`."""
        self._opening = True
        # App-owned worker: leaving this screen must not cancel a login in flight.
        self.app.run_worker(self._push_with_session(self.app, make_screen, callback))

    async def _push_with_session(self, app, make_screen, callback) -> None:
        try:
            session = await app.ensure_tenant_session(self.account)
            if session is None:
                return
            if not self.is_attached:  # user left while the login ran: release the session
                app.close_tenant_async(self.account.id)
                return
            app.push_screen(make_screen(session), callback)
        finally:
            self._opening = False

    def _after_delete(self, _started: bool | None) -> None:
        if self.is_attached:
            self._load()

    def action_reload(self) -> None:
        self._load()

    def action_back(self) -> None:
        self.app.pop_screen()
        self.app.close_tenant_async(self.account.id)  # type: ignore[attr-defined]
