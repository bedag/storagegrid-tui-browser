"""Tenant list screen: quota, usage (loaded in the background), filter, sort, reload."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, Static

from sgbrowser.mgmt_api import Account, AccountUsage, AuthExpiredError
from sgbrowser.ui.modals import TextPromptModal
from sgbrowser.ui.widgets import TlsWarning
from sgbrowser.units import format_bytes, format_percent

USAGE_WORKERS = 8
_SORTS = ("name", "used", "percent")
_SORT_LABELS = {"name": "Name ↑", "used": "Belegt ↓", "percent": "% ↓"}


def _percent(account: Account, usage: AccountUsage | None) -> float | None:
    if usage is None or not account.quota_bytes:
        return None
    return usage.data_bytes * 100 / account.quota_bytes


class TenantsScreen(Screen):
    BINDINGS = [
        Binding("enter", "open", "Buckets"),
        Binding("slash", "filter", "Filter"),
        Binding("s", "sort", "Sortierung"),
        Binding("r", "reload", "Neu laden"),
        Binding("escape", "back", "Zurück"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._accounts: list[Account] = []
        # account id -> usage; None = loading failed; absent = still pending
        self._usage: dict[str, AccountUsage | None] = {}
        self._filter = ""
        self._sort = "name"
        self._gen = 0  # invalidates results of workers started before a reload

    def compose(self) -> ComposeResult:
        yield Header()
        yield TlsWarning(self.app.grid.verify_tls)  # type: ignore[attr-defined]
        yield Static("", id="tenants-status", markup=False)
        yield DataTable(id="tenants-table", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("Tenants", "Account-ID", "Quota", "Objekte", "Belegt", "%")
        table.focus()
        self._load()

    # -- loading -----------------------------------------------------------

    def _load(self) -> None:
        self._gen += 1
        self._accounts = []
        self._usage = {}
        self._refresh_view()
        gen = self._gen
        self.run_worker(lambda: self._fetch_accounts(gen), thread=True)

    def _fetch_accounts(self, gen: int) -> None:
        app = self.app
        mgmt = app.grid_mgmt  # type: ignore[attr-defined]
        if mgmt is None:
            return
        try:
            accounts = mgmt.list_accounts()
        except AuthExpiredError:
            app.call_in_ui(app.relogin_grid, self._retry_load)  # type: ignore[attr-defined]
            return
        except Exception as exc:
            app.call_in_ui(self._load_failed, gen, str(exc))  # type: ignore[attr-defined]
            return
        app.call_in_ui(self._accounts_loaded, gen, accounts)  # type: ignore[attr-defined]

    def _retry_load(self) -> None:
        # Runs after a grid re-login, possibly after the user left this screen.
        if self.is_attached:
            self._load()

    def _load_failed(self, gen: int, message: str) -> None:
        if gen == self._gen and self.is_attached:
            self.app.notify(
                f"Tenants konnten nicht geladen werden: {message}", severity="error", markup=False
            )

    def _accounts_loaded(self, gen: int, accounts: list[Account]) -> None:
        if gen != self._gen or not self.is_attached:
            return
        self._accounts = accounts
        self._refresh_view()
        self._start_usage()

    def _start_usage(self) -> None:
        """Load usage for every tenant that has none yet, at most 8 calls at a time."""
        pending = [a for a in self._accounts if a.id not in self._usage]
        if not pending:
            return
        gen = self._gen
        self.run_worker(lambda: self._fetch_usage(gen, pending), thread=True)

    def _fetch_usage(self, gen: int, accounts: list[Account]) -> None:
        app = self.app
        mgmt = app.grid_mgmt  # type: ignore[attr-defined]
        if mgmt is None:
            return

        def one(account: Account) -> tuple[str, AccountUsage | None, bool]:
            try:
                return account.id, mgmt.account_usage(account.id), False
            except AuthExpiredError:
                return account.id, None, True
            except Exception:
                return account.id, None, False

        expired = False
        with ThreadPoolExecutor(USAGE_WORKERS) as pool:
            for future in as_completed([pool.submit(one, a) for a in accounts]):
                account_id, usage, was_expired = future.result()
                if was_expired:
                    expired = True  # stays pending; retried after re-login
                    continue
                app.call_in_ui(self._usage_loaded, gen, account_id, usage)  # type: ignore[attr-defined]
        if expired:
            app.call_in_ui(app.relogin_grid, self._retry_usage)  # type: ignore[attr-defined]

    def _retry_usage(self) -> None:
        if self.is_attached:
            self._start_usage()

    def _usage_loaded(self, gen: int, account_id: str, usage: AccountUsage | None) -> None:
        if gen != self._gen or not self.is_attached:
            return
        self._usage[account_id] = usage
        self._refresh_view()

    # -- table ---------------------------------------------------------------

    def _visible(self) -> list[Account]:
        needle = self._filter.casefold()
        rows = [
            a for a in self._accounts if not needle or needle in a.name.casefold() or needle in a.id
        ]
        usage = self._usage

        def used_key(a: Account) -> tuple[bool, int]:
            u = usage.get(a.id)
            return (u is None, -(u.data_bytes if u else 0))

        def percent_key(a: Account) -> tuple[bool, float]:
            p = _percent(a, usage.get(a.id))
            return (p is None, -(p or 0))

        if self._sort == "used":
            rows.sort(key=used_key)
        elif self._sort == "percent":
            rows.sort(key=percent_key)
        else:
            rows.sort(key=lambda a: a.name.casefold())
        return rows

    def _refresh_view(self) -> None:
        table = self.query_one(DataTable)
        selected = self._selected()
        rows = self._visible()
        table.clear()
        for a in rows:
            usage = self._usage.get(a.id)
            if a.id not in self._usage:
                objects = used = pct = "…"
            elif usage is None:
                objects = used = pct = "?"
            else:
                objects = str(usage.object_count)
                used = format_bytes(usage.data_bytes)
                pct = format_percent(usage.data_bytes, a.quota_bytes)
            cells = (a.name, a.id, format_bytes(a.quota_bytes), objects, used, pct)
            table.add_row(*(Text(c) for c in cells), key=a.id)
        if selected is not None:
            for i, a in enumerate(rows):
                if a.id == selected.id:
                    table.move_cursor(row=i)
                    break
        grid = self.app.grid  # type: ignore[attr-defined]
        self.query_one("#tenants-status", Static).update(
            f"Grid: {grid.name} | Filter: {self._filter or '–'}"
            f" | Sortierung: {_SORT_LABELS[self._sort]}"
        )

    def _selected(self) -> Account | None:
        row = self.query_one(DataTable).cursor_row
        rows = self._visible()
        return rows[row] if 0 <= row < len(rows) else None

    # -- actions ---------------------------------------------------------------

    # DataTable consumes Enter itself and reports it as RowSelected.
    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        self.action_open()

    def action_open(self) -> None:
        from sgbrowser.ui.buckets import BucketsScreen

        account = self._selected()
        if account is not None:
            self.app.push_screen(BucketsScreen(account, self._usage.get(account.id)))

    def action_filter(self) -> None:
        def done(text: str | None) -> None:
            if text is not None:
                self._filter = text.strip()
                self._refresh_view()

        self.app.push_screen(
            TextPromptModal("Filter (Name oder Account-ID, leer = alle)", self._filter), done
        )

    def action_sort(self) -> None:
        self._sort = _SORTS[(_SORTS.index(self._sort) + 1) % len(_SORTS)]
        self._refresh_view()

    def action_reload(self) -> None:
        self._load()

    def action_back(self) -> None:
        self.app.pop_screen()
        self.app.close_grid_async()  # type: ignore[attr-defined]
