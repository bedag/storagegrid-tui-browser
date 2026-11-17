"""Object browser of one bucket: folders, paged versions, lock columns, single delete."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from botocore.exceptions import ClientError
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, Static

from sgbrowser.credentials import TenantSession
from sgbrowser.deleter import DeleteResult, advance_version_markers, delete_key_versions
from sgbrowser.objects import (
    BucketLockConfig,
    ObjectPage,
    PageCursor,
    VersionRow,
    fetch_lock_info,
    get_bucket_lock_config,
    list_page,
)
from sgbrowser.ui.modals import ChoiceModal, ConfirmModal, TextPromptModal
from sgbrowser.ui.widgets import TlsWarning
from sgbrowser.units import format_bytes


@dataclass(frozen=True)
class _State:
    prefix: str = ""
    cursor: PageCursor = PageCursor()
    stack: tuple[PageCursor, ...] = ()


def _err(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code") or "ClientError"
    return f"{type(exc).__name__}: {exc}"


def _fmt_time(dt: datetime | None) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M") if dt else ""


def _lock_text(row: VersionRow, known: bool) -> str:
    """`known`: lock info of this row is reliable (fetched, or bucket without Object-Lock)."""
    if not known:
        return "Sperrstatus unbekannt"
    parts = []
    if row.lock_mode:
        parts.append(f"Lock {row.lock_mode} bis {_fmt_time(row.retain_until)}")
    if row.legal_hold:
        parts.append("Legal Hold")
    return ", ".join(parts) if parts else "keine Sperre"


class ObjectsScreen(Screen):
    BINDINGS = [
        Binding("backspace", "up", "Ebene hoch"),
        Binding("pagedown", "next_page", "Weiter", priority=True),
        Binding("pageup", "prev_page", "Zurück", priority=True),
        Binding("g", "jump", "Präfix"),
        Binding("x", "delete", "Löschen"),
        Binding("r", "reload", "Neu laden"),
        Binding("escape", "back", "Zurück"),
    ]

    def __init__(self, session: TenantSession, bucket: str) -> None:
        super().__init__()
        self.session = session
        self.bucket = bucket
        self._state = _State()
        self._next: PageCursor | None = None
        self._lock_cfg: BucketLockConfig | None = None
        self._entries: list[str | VersionRow] = []  # folder name or version row
        self._enriched: set[tuple[str, str]] = set()  # rows whose lock info was fetched
        self._gen = 0

    def compose(self) -> ComposeResult:
        yield Header()
        yield TlsWarning(self.app.grid.verify_tls)  # type: ignore[attr-defined]
        yield Static("", id="objects-status", markup=False)
        yield DataTable(id="objects-table", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns(
            "Key", "Version-ID", "latest", "DM", "Grösse", "Last-Modified",
            "Lock", "Retain-Until", "Legal Hold",
        )  # fmt: skip
        table.focus()
        self._load(self._state, refresh_lock=True)

    # -- status ------------------------------------------------------------

    def _update_status(self, state: _State, loading: bool = False) -> None:
        cfg = self._lock_cfg
        if cfg is None:
            lock = "?"
        elif not cfg.enabled:
            lock = "aus"
        else:
            lock = "an"
            if cfg.default_mode:
                period = f"{cfg.default_days}d" if cfg.default_days else f"{cfg.default_years}y"
                lock += f" (Default {cfg.default_mode} {period})"
        text = (
            f"Bucket: {self.bucket} | Präfix: /{state.prefix} | Object-Lock: {lock}"
            f" | Seite {len(state.stack) + 1}"
        )
        self.query_one("#objects-status", Static).update(text + (" | Lade…" if loading else ""))

    # -- loading -----------------------------------------------------------

    def _load(self, target: _State, refresh_lock: bool = False) -> None:
        self._gen += 1
        gen = self._gen
        if refresh_lock:
            self._lock_cfg = None
        self._update_status(target, loading=True)
        cfg = self._lock_cfg  # None = not loaded or unknown: fetched again
        page_size = self.app.config.settings.page_size  # type: ignore[attr-defined]
        self.run_worker(lambda: self._fetch(gen, target, cfg, page_size), thread=True)

    def _fetch(
        self, gen: int, target: _State, cfg: BucketLockConfig | None, page_size: int
    ) -> None:
        app = self.app
        s3 = self.session.s3
        try:
            if cfg is None:
                try:
                    cfg = get_bucket_lock_config(s3, self.bucket)
                except Exception as exc:
                    # Unknown, NOT "no lock": keep cfg None and report it.
                    app.call_in_ui(  # type: ignore[attr-defined]
                        self._notify_error, f"Object-Lock-Status unbekannt: {_err(exc)}"
                    )
            page = list_page(s3, self.bucket, target.prefix, target.cursor, page_size)
        except Exception as exc:
            app.call_in_ui(self._load_failed, gen, _err(exc))  # type: ignore[attr-defined]
            return
        app.call_in_ui(self._loaded, gen, target, cfg, page)  # type: ignore[attr-defined]
        if (cfg is not None and not cfg.enabled) or not page.rows:
            return
        try:
            rows = fetch_lock_info(s3, self.bucket, page.rows)
        except Exception as exc:
            app.call_in_ui(self._notify_error, f"Lock-Infos fehlgeschlagen: {_err(exc)}")  # type: ignore[attr-defined]
            return
        app.call_in_ui(self._locks_loaded, gen, rows)  # type: ignore[attr-defined]

    def _load_failed(self, gen: int, message: str) -> None:
        if gen == self._gen and self.is_attached:
            self._update_status(self._state)
            self.app.notify(
                f"Objekte konnten nicht geladen werden: {message}", severity="error", markup=False
            )

    def _notify_error(self, message: str) -> None:
        self.app.notify(message, severity="error", markup=False)

    def _loaded(
        self, gen: int, target: _State, cfg: BucketLockConfig | None, page: ObjectPage
    ) -> None:
        if gen != self._gen or not self.is_attached:
            return
        moved = target != self._state
        self._state = target
        self._enriched = set()
        self._lock_cfg = cfg
        self._next = page.next_cursor
        folders = page.folders if not target.stack else []  # folders only on page 1
        prefix = target.prefix
        self._entries = [f[len(prefix) :] if f.startswith(prefix) else f for f in folders]
        self._entries += page.rows
        self._update_status(target)
        self._fill_table(reset_cursor=moved)

    def _locks_loaded(self, gen: int, rows: list[VersionRow]) -> None:
        if gen != self._gen or not self.is_attached:
            return
        self._enriched = {(r.key, r.version_id) for r in rows}
        it = iter(rows)
        self._entries = [next(it) if isinstance(e, VersionRow) else e for e in self._entries]
        self._fill_table()

    def _fill_table(self, reset_cursor: bool = False) -> None:
        table = self.query_one(DataTable)
        keep = 0 if reset_cursor else table.cursor_row
        table.clear()
        prefix = self._state.prefix
        for i, e in enumerate(self._entries):
            if isinstance(e, str):
                # Keys are data, never markup: always wrap them in Text.
                table.add_row(Text(f"📁 {e}"), "", "", "", "", "", "", "", "", key=str(i))
                continue
            hold = "" if e.legal_hold is None else ("ON" if e.legal_hold else "OFF")
            cells = (
                e.key[len(prefix) :] if e.key.startswith(prefix) else e.key,
                e.version_id[:12],
                "●" if e.is_latest else "",
                "DM" if e.is_delete_marker else "",
                "" if e.size is None else format_bytes(e.size),
                _fmt_time(e.last_modified),
                e.lock_mode or "",
                _fmt_time(e.retain_until),
                hold,
            )
            table.add_row(*(Text(c) for c in cells), key=str(i))
        if self._entries:
            table.move_cursor(row=min(keep, len(self._entries) - 1))

    # -- navigation --------------------------------------------------------

    def _selected(self) -> str | VersionRow | None:
        table = self.query_one(DataTable)
        if not self._entries or not 0 <= table.cursor_row < len(self._entries):
            return None
        return self._entries[table.cursor_row]

    # DataTable consumes Enter itself and reports it as RowSelected.
    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        entry = self._selected()
        if isinstance(entry, str):
            self._load(_State(self._state.prefix + entry))

    def action_up(self) -> None:
        prefix = self._state.prefix
        if not prefix:
            return
        head = prefix.rstrip("/").rpartition("/")[0]
        self._load(_State(head + "/" if head else ""))

    def action_next_page(self) -> None:
        st = self._state
        if self._next is not None:
            self._load(_State(st.prefix, self._next, st.stack + (st.cursor,)))

    def action_prev_page(self) -> None:
        st = self._state
        if st.stack:
            self._load(_State(st.prefix, st.stack[-1], st.stack[:-1]))

    def action_jump(self) -> None:
        def done(result: str | None) -> None:
            if result is not None:
                self._load(_State(result.strip()))

        self.app.push_screen(TextPromptModal("Springe zu Präfix", "z.B. logs/2026/"), done)

    def action_reload(self) -> None:
        self._load(self._state, refresh_lock=True)

    def action_back(self) -> None:
        self.app.pop_screen()  # the tenant session stays open (owned by the app)

    # -- delete ------------------------------------------------------------

    def action_delete(self) -> None:
        entry = self._selected()
        if not isinstance(entry, VersionRow):
            self.app.notify("Bitte eine Version auswählen (Ordner lassen sich nicht löschen)")
            return

        def chosen(choice: str | None) -> None:
            if choice == "v":
                self._confirm(entry, 1, False)
            elif choice == "a":
                self.run_worker(lambda: self._count_all(entry), thread=True)

        self.app.push_screen(ChoiceModal(f"Löschen: {entry.key}"), chosen)

    def _count_all(self, entry: VersionRow) -> None:
        s3 = self.session.s3
        count: int | None = 0
        try:
            params: dict = {"Bucket": self.bucket, "Prefix": entry.key}
            while True:
                resp = s3.list_object_versions(**params)
                items = resp.get("Versions", []) + resp.get("DeleteMarkers", [])
                count += sum(1 for v in items if v["Key"] == entry.key)
                if not resp.get("IsTruncated"):
                    break
                advance_version_markers(params, resp)
        except Exception:
            count = None  # the dialog then says "alle Versionen"
        self.app.call_in_ui(self._confirm, entry, count, True)  # type: ignore[attr-defined]

    def _confirm(self, entry: VersionRow, count: int | None, all_versions: bool) -> None:
        if not self.is_attached:
            return
        # Lock data may have arrived while the dialogs were open: use the current row state.
        current = next(
            (
                e
                for e in self._entries
                if isinstance(e, VersionRow)
                and (e.key, e.version_id) == (entry.key, entry.version_id)
            ),
            entry,
        )
        cfg = self._lock_cfg
        known = (current.key, current.version_id) in self._enriched or (
            cfg is not None and not cfg.enabled
        )
        what = "alle Versionen" if count is None else f"{count} Version(en)"
        text = f"Löschen?\nKey: {entry.key}\nBetrifft: {what}\nSperre (gewählte Zeile): {_lock_text(current, known)}"
        if not all_versions:
            text += f"\nVersion-ID: {entry.version_id}"

        def decided(yes: bool | None) -> None:
            if yes:
                self.run_worker(lambda: self._delete(entry, all_versions), thread=True)

        self.app.push_screen(ConfirmModal(text), decided)

    def _delete(self, entry: VersionRow, all_versions: bool) -> None:
        try:
            result = delete_key_versions(
                self.session.s3,
                self.bucket,
                entry.key,
                None if all_versions else [entry.version_id],
                bypass_governance=False,
            )
        except Exception as exc:
            self.app.call_in_ui(self._notify_error, f"Löschen fehlgeschlagen: {_err(exc)}")  # type: ignore[attr-defined]
            return
        self.app.call_in_ui(self._deleted, result)  # type: ignore[attr-defined]

    def _deleted(self, result: DeleteResult) -> None:
        msg = f"{result.deleted} Version(en) gelöscht"
        if result.skipped:
            lines = [f"{s.key} ({(s.version_id or '')[:12]}): {s.code}" for s in result.skipped[:5]]
            more = len(result.skipped) - len(lines)
            if more > 0:
                lines.append(f"… und {more} weitere")
            msg += f", {len(result.skipped)} übersprungen:\n" + "\n".join(lines)
            self.app.notify(msg, severity="warning", timeout=15, markup=False)
        else:
            self.app.notify(msg, markup=False)
        if self.is_attached:
            self._load(self._state)
