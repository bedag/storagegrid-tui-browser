"""Delete a whole bucket: summary, typed-name confirmation, live progress, result."""

from __future__ import annotations

import threading
import time
from datetime import datetime

from botocore.exceptions import ClientError
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    ProgressBar,
    Static,
)

from sgbrowser.credentials import TenantSession
from sgbrowser.deleter import DeleteProgress, DeleteResult, delete_bucket
from sgbrowser.mgmt_api import BucketUsage
from sgbrowser.objects import (
    BucketLockConfig,
    get_bucket_lock_config,
    get_versioning_status,
    lock_config_text,
)
from sgbrowser.ui.modals import ConfirmModal
from sgbrowser.ui.widgets import TlsWarning
from sgbrowser.units import format_bytes

SKIPPED_ROWS_MAX = 1000
UI_UPDATE_INTERVAL_S = 0.1  # at most ~10 progress renders per second
# Codes after which simply running the delete again is likely to succeed. Network failures
# of a whole batch are recorded under the botocore exception's class name.
TRANSIENT_CODES = frozenset(
    {
        "SlowDown",
        "InternalError",
        "ServiceUnavailable",
        "RequestTimeout",
        "503",
        "500",
        "EndpointConnectionError",
        "ReadTimeoutError",
        "ConnectionClosedError",
        "ConnectTimeoutError",
    }
)
GOVERNANCE_LABEL = "Governance-Retention umgehen"
CANCELLING_TEXT = "Breche ab, laufende Batches werden fertig gestellt…"
_LOADING = object()  # metadata not loaded yet (None = load failed / unknown)


def _err(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        err = exc.response.get("Error", {})
        code = err.get("Code") or "ClientError"
        message = err.get("Message")
        return f"{code}: {message}" if message else code
    return f"{type(exc).__name__}: {exc}"


def _duration(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:d}:{s // 60 % 60:02d}:{s % 60:02d}"


def _counts(p: DeleteProgress) -> str:
    rate = p.deleted / p.elapsed_s if p.elapsed_s > 0 else 0.0
    return (
        f"Gelöscht: {p.deleted} | Gelistet: {p.listed} | Fehler: {p.errors}"
        f" | Rate: {rate:.0f} Obj/s | Zeit: {_duration(p.elapsed_s)}"
    )


class DeleteBucketScreen(Screen):
    """Phases: "form" (summary + confirmation) -> "running" -> "done".

    The delete runs in an app-owned thread worker so navigation cannot cancel it; while it
    runs, escape/c ask to cancel and the app's quit asks first (via `app.active_delete`).
    Dismisses with True once the delete was started (the bucket list should reload).
    """

    DEFAULT_CSS = """
    DeleteBucketScreen #delete-summary { padding: 1 2; }
    DeleteBucketScreen #delete-form { height: auto; padding: 0 2; }
    DeleteBucketScreen #delete-form Input { width: 60; }
    DeleteBucketScreen #delete-progress { height: auto; padding: 1 2; display: none; }
    DeleteBucketScreen #delete-result { padding: 0 2; }
    DeleteBucketScreen #delete-result.ok { color: $success; text-style: bold; }
    DeleteBucketScreen #delete-result.failed { color: $error; text-style: bold; }
    DeleteBucketScreen #skipped-table { height: auto; max-height: 20; display: none; }
    DeleteBucketScreen #skipped-more { padding: 0 2; }
    """

    BINDINGS = [
        Binding("escape", "escape", "Zurück / Abbrechen"),
        Binding("c", "cancel_delete", "Abbrechen"),
    ]

    def __init__(
        self,
        session: TenantSession,
        usage: BucketUsage,
        calculation_time: datetime | None,
        workers: int,
    ) -> None:
        super().__init__()
        self.session = session
        self.usage = usage
        self.bucket = usage.name
        self.calculation_time = calculation_time
        self.delete_workers = workers
        self.phase = "form"
        self._versioning: object = _LOADING
        self._lock_cfg: object = _LOADING
        self._cancel = threading.Event()
        self._quit_after = False
        self._progress: DeleteProgress | None = None  # last progress (worker threads write)
        self._last_render = 0.0
        self._progress_lock = threading.Lock()
        # Bypass only counts after the explicit "Ja" in the second confirmation.
        self._governance_confirmed = False
        self._governance_pending = False

    # -- layout ------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        yield TlsWarning(self.app.grid.verify_tls)  # type: ignore[attr-defined]
        with VerticalScroll():
            yield Static("", id="delete-summary", markup=False)
            with Vertical(id="delete-form"):
                yield Checkbox(GOVERNANCE_LABEL, False, id="governance")
                yield Label("Zum Bestätigen Bucket-Namen eintippen")
                yield Input(id="confirm-name")
                yield Button("Löschen", id="delete-button", variant="error", disabled=True)
            with Vertical(id="delete-progress"):
                yield Static("", id="progress-status", markup=False)
                yield Static("", id="progress-text", markup=False)
                yield ProgressBar(id="progress-bar", show_eta=False)
            yield Static("", id="delete-result", markup=False)
            yield DataTable(id="skipped-table", cursor_type="row", zebra_stripes=True)
            yield Static("", id="skipped-more", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#skipped-table", DataTable).add_columns("Key", "Version", "Code")
        self._render_summary()
        self.query_one("#confirm-name", Input).focus()
        self.run_worker(self._load_metadata, thread=True)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "cancel_delete":
            return self.phase == "running"
        return True

    # -- summary -----------------------------------------------------------

    def _load_metadata(self) -> None:
        app = self.app
        s3 = self.session.s3
        try:
            versioning: str | None = get_versioning_status(s3, self.bucket)
        except Exception:
            versioning = None
        try:
            lock: BucketLockConfig | None = get_bucket_lock_config(s3, self.bucket)
        except Exception:
            lock = None  # unknown, NOT "aus"
        app.call_in_ui(self._metadata_loaded, versioning, lock)  # type: ignore[attr-defined]

    def _metadata_loaded(self, versioning: str | None, lock: BucketLockConfig | None) -> None:
        if not self.is_attached:
            return
        self._versioning = versioning
        self._lock_cfg = lock
        self._render_summary()

    def _render_summary(self) -> None:
        when = self.calculation_time
        stand = when.isoformat(sep=" ", timespec="seconds") if when else "unbekannt"
        if self._versioning is _LOADING:
            versioning = "…"
        else:
            versioning = self._versioning or "?"
        lock = "…" if self._lock_cfg is _LOADING else lock_config_text(self._lock_cfg)  # type: ignore[arg-type]
        lines = [
            f"Bucket: {self.bucket}",
            f"Objekte (ca.): {self.usage.object_count}",
            f"Grösse (ca.): {format_bytes(self.usage.data_bytes)}",
            f"Stand: {stand}",
            f"Versioning: {versioning}",
            f"Object-Lock: {lock}",
            "",
            "Gesperrte Objekte werden übersprungen und am Ende aufgelistet.",
        ]
        self.query_one("#delete-summary", Static).update("\n".join(lines))
        cfg = self._lock_cfg
        if cfg is _LOADING:
            state = "Object-Lock wird geprüft"
        elif cfg is None:
            state = "Object-Lock unbekannt"
        elif cfg.enabled:  # type: ignore[attr-defined]
            state = "Object-Lock an"
        else:
            state = "Object-Lock aus, ohne Wirkung"
        self.query_one("#governance", Checkbox).label = f"{GOVERNANCE_LABEL} ({state})"

    # -- confirmation ------------------------------------------------------

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        event.stop()
        if not event.value:  # unchecking (also our own reset below) needs no confirmation
            self._governance_confirmed = False
            return
        self._governance_confirmed = False
        self._governance_pending = True

        def decided(yes: bool | None) -> None:
            self._governance_pending = False
            if not self.is_attached:
                return
            box = self.query_one("#governance", Checkbox)
            if yes and box.value:
                self._governance_confirmed = True
            else:
                self._governance_confirmed = False
                box.value = False

        self.app.push_screen(
            ConfirmModal("Governance-geschützte Objekte werden unwiderruflich gelöscht. Fortfahren?"),
            decided,
        )

    def _name_matches(self) -> bool:
        # Exact: case- and whitespace-sensitive, no strip.
        return self.query_one("#confirm-name", Input).value == self.bucket

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self.query_one("#delete-button", Button).disabled = not self._name_matches()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._start()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "delete-button":
            self._start()

    # -- run -----------------------------------------------------------------

    def _start(self) -> None:
        if self.phase != "form" or not self._name_matches():
            return
        app = self.app
        if self._governance_pending:  # e.g. typeahead: Enter before the dialog was answered
            app.notify("Bitte zuerst die Governance-Rückfrage beantworten", severity="warning")
            return
        if app.active_delete is not None:  # type: ignore[attr-defined]
            app.notify("Es läuft bereits ein Bucket-Löschvorgang", severity="error")
            return
        self.phase = "running"
        bypass = self.query_one("#governance", Checkbox).value and self._governance_confirmed
        self.query_one("#delete-form").display = False
        self.query_one("#delete-progress").display = True
        total = self.usage.object_count
        self.query_one(ProgressBar).update(total=total if total > 0 else None, progress=0)
        self.query_one("#progress-status", Static).update(f"Lösche Bucket {self.bucket}…")
        self._progress = DeleteProgress(0, 0, 0, 0.0)
        self._render_progress()
        app.active_delete = self  # type: ignore[attr-defined]
        self.refresh_bindings()
        # App-owned: leaving or closing this screen must never cancel the delete worker.
        app.run_worker(lambda: self._run(app, bypass), thread=True, exit_on_error=False)

    def _run(self, app, bypass: bool) -> None:
        result: DeleteResult | None = None
        error: str | None = None
        try:
            result = delete_bucket(
                self.session.s3,
                self.bucket,
                workers=self.delete_workers,
                bypass_governance=bypass,
                cancel=self._cancel,
                on_progress=lambda p: self._on_progress(app, p),
            )
        except Exception as exc:  # e.g. a listing error: report it, never crash
            error = _err(exc)
        app.call_in_ui(self._finished, result, error)

    def _on_progress(self, app, progress: DeleteProgress) -> None:
        """Called concurrently from deleter worker threads; keeps only the newest snapshot."""
        with self._progress_lock:
            last = self._progress
            if last is not None and (
                progress.deleted + progress.errors < last.deleted + last.errors
            ):
                return  # a late, older snapshot must not overwrite a newer one
            self._progress = progress
            now = time.monotonic()
            if now - self._last_render < UI_UPDATE_INTERVAL_S:
                return
            self._last_render = now
        app.call_in_ui(self._render_progress)

    def _render_progress(self) -> None:
        p = self._progress
        if p is None or not self.is_attached:
            return
        self.query_one("#progress-text", Static).update(_counts(p))
        bar = self.query_one(ProgressBar)
        if bar.total is not None:
            bar.update(progress=min(p.deleted, bar.total))

    # -- cancel / quit -------------------------------------------------------

    def action_escape(self) -> None:
        if self.phase == "running":
            self.action_cancel_delete()
        else:
            self.dismiss(self.phase == "done")

    def action_cancel_delete(self) -> None:
        if self.phase != "running" or self._cancel.is_set():
            return

        def decided(yes: bool | None) -> None:
            if yes:
                self._request_cancel()

        self.app.push_screen(ConfirmModal("Abbrechen?"), decided)

    def confirm_quit(self) -> None:
        """App quit while the delete runs: ask, then cancel and exit once the worker ends."""
        if self.phase != "running" or self._quit_after:
            return

        def decided(yes: bool | None) -> None:
            if yes:
                self._quit_after = True
                self._request_cancel()
                if self.phase == "done":  # finished while the dialog was open
                    self.app.exit()

        self.app.push_screen(ConfirmModal("Löschen läuft — abbrechen und beenden?"), decided)

    def _request_cancel(self) -> None:
        if self.phase != "running":
            return
        self._cancel.set()
        self.query_one("#progress-status", Static).update(CANCELLING_TEXT)

    def cancel_now(self) -> None:
        """Shutdown path: stop queuing new batches without asking."""
        self._cancel.set()

    # -- result --------------------------------------------------------------

    def _finished(self, result: DeleteResult | None, error: str | None) -> None:
        self.phase = "done"
        app = self.app
        if app.active_delete is self:  # type: ignore[attr-defined]
            app.active_delete = None  # type: ignore[attr-defined]
        if self._quit_after:
            app.exit()
            return
        if not self.is_attached:
            return
        self._render_progress()
        self._settle_bar(result)
        self._show_result(result, error)
        self.refresh_bindings()

    def _settle_bar(self, result: DeleteResult | None) -> None:
        """Put the bar in a final, static state.

        An indeterminate bar (usage reported 0 objects) keeps bouncing until it gets a
        total, and an overestimated total would leave a successful run below 100 %.
        """
        bar = self.query_one(ProgressBar)
        if result is not None and result.bucket_deleted:
            total = bar.total if bar.total is not None else max(result.deleted, 1)
            bar.update(total=total, progress=total)
        elif bar.total is None:
            p = self._progress
            done = p.deleted if p is not None else 0
            listed = p.listed if p is not None else 0
            bar.update(total=max(listed, done, 1), progress=done)

    def _show_result(self, result: DeleteResult | None, error: str | None) -> None:
        status = self.query_one("#progress-status", Static)
        out = self.query_one("#delete-result", Static)
        if result is not None and result.bucket_deleted:
            status.update("Fertig.")
            out.set_class(True, "ok")
            out.update(f"Bucket gelöscht ✔  ({result.deleted} Objekte/Versionen gelöscht)")
            return
        out.set_class(True, "failed")
        lines = [f"Bucket {self.bucket} wurde NICHT gelöscht."]
        if error is not None:
            status.update("Fehler.")
            lines.append(f"Fehler: {error}")
            if self._progress is not None:
                lines.append(f"Bis dahin: {_counts(self._progress)}")
        else:
            assert result is not None
            status.update("Abgebrochen." if result.cancelled else "Fertig.")
            lines.append(f"Gelöscht: {result.deleted}")
            if result.cancelled:
                lines.append("Grund: abgebrochen")
            if result.skipped:
                lines.append(f"Grund: {len(result.skipped)} übersprungen")
            if result.bucket_error:
                lines.append(f"Grund: DeleteBucket fehlgeschlagen ({result.bucket_error})")
            if any(s.code in TRANSIENT_CODES for s in result.skipped):
                lines.append(
                    "Einige Objekte wurden wegen vorübergehender Fehler übersprungen."
                    " Erneut ausführen kann die restlichen Objekte löschen."
                )
            self._fill_skipped(result)
        out.update("\n".join(lines))

    def _fill_skipped(self, result: DeleteResult) -> None:
        if not result.skipped:
            return
        table = self.query_one("#skipped-table", DataTable)
        table.display = True
        for s in result.skipped[:SKIPPED_ROWS_MAX]:
            table.add_row(Text(s.key), Text(s.version_id or ""), Text(s.code))
        more = len(result.skipped) - SKIPPED_ROWS_MAX
        if more > 0:
            self.query_one("#skipped-more", Static).update(f"… und {more} weitere")
        table.focus()
