"""Textual application: shared state, session cleanup, screen wiring."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from textual.app import App

from sgbrowser.config import AppConfig, GridConfig
from sgbrowser.credentials import (
    S3Client,
    S3Credentials,
    TenantSession,
    make_s3_client,
    try_create_temp_key,
)
from sgbrowser.mgmt_api import Account, ApiError, MgmtClient
from sgbrowser.ui.modals import LoginModal, S3KeyModal

if TYPE_CHECKING:
    from sgbrowser.ui.delete_bucket import DeleteBucketScreen

MgmtFactory = Callable[[str, bool], MgmtClient]  # (base_url, verify_tls)
S3Factory = Callable[[str, S3Credentials, bool, int], S3Client]  # like make_s3_client


class SgBrowserApp(App):
    TITLE = "sgbrowser"

    def __init__(
        self,
        config: AppConfig,
        config_path: Path,
        mgmt_factory: MgmtFactory = MgmtClient,
        s3_factory: S3Factory = make_s3_client,
    ) -> None:
        super().__init__()
        self.config = config
        self.config_path = config_path
        self.mgmt_factory = mgmt_factory
        self.s3_factory = s3_factory
        self.grid: GridConfig | None = None
        self.grid_mgmt: MgmtClient | None = None
        self.tenant_sessions: dict[str, TenantSession] = {}
        self.grid_username = ""  # not a secret; prefills the re-login dialog
        self.shutting_down = False
        # The running DeleteBucketScreen, if any: quitting asks first and cancels it.
        self.active_delete: DeleteBucketScreen | None = None
        self._relogin_active = False
        self._tenant_locks: dict[str, asyncio.Lock] = {}
        self._relogin_retries: list[Callable[[], None]] = []

    def on_mount(self) -> None:
        from sgbrowser.ui.grids import GridsScreen

        self.push_screen(GridsScreen())

    def on_unmount(self) -> None:
        self.shutting_down = True
        # Exits that bypass action_quit (crash, app.exit() elsewhere, terminal closed) land
        # here with a delete still running: stop it queuing new batches before the session
        # (and its temporary S3 key) is closed below. In-flight batches may still finish.
        if self.active_delete is not None:
            self.active_delete.cancel_now()
        self.close_grid()

    async def action_quit(self) -> None:
        """Quit; while a bucket delete runs, ask first and cancel it before exiting."""
        if self.active_delete is not None:
            self.active_delete.confirm_quit()
            return
        self.exit()

    def close_tenant(self, account_id: str) -> None:
        """Close one tenant session synchronously (shutdown paths)."""
        session = self.tenant_sessions.pop(account_id, None)
        if session is not None:
            session.close()

    def close_tenant_async(self, account_id: str) -> None:
        """Detach the session now, delete key / log out in a background thread (UI paths)."""
        session = self.tenant_sessions.pop(account_id, None)
        if session is not None:
            self.run_worker(session.close, thread=True, exit_on_error=False)

    def _detach_grid(self) -> tuple[list[TenantSession], MgmtClient | None]:
        sessions = list(self.tenant_sessions.values())
        self.tenant_sessions.clear()
        mgmt, self.grid_mgmt = self.grid_mgmt, None
        self.grid = None
        return sessions, mgmt

    @staticmethod
    def _cleanup_grid(sessions: list[TenantSession], mgmt: MgmtClient | None) -> None:
        for session in sessions:
            session.close()  # swallows its own errors
        if mgmt is not None:
            _discard(mgmt)

    def close_grid(self) -> None:
        """Close all tenant sessions, then log out of the grid. Idempotent. Synchronous."""
        self._cleanup_grid(*self._detach_grid())

    def close_grid_async(self) -> None:
        """Like close_grid, but the network cleanup runs in a background thread."""
        sessions, mgmt = self._detach_grid()
        if sessions or mgmt is not None:
            self.run_worker(
                lambda: self._cleanup_grid(sessions, mgmt), thread=True, exit_on_error=False
            )

    # -- thread helper -------------------------------------------------------

    def call_in_ui(self, fn: Callable, *args) -> None:
        """Run `fn(*args)` on the UI thread from a thread worker.

        Silently does nothing only when the app is gone; exceptions raised by `fn` itself
        propagate to the calling worker (which crashes visibly instead of going stale).
        """
        if self.shutting_down or not self.is_running:
            return
        try:
            self.call_from_thread(fn, *args)
        except Exception:
            if self.is_running and not self.shutting_down:
                raise

    # -- grid re-login after an expired token ----------------------------------

    def relogin_grid(self, retry: Callable[[], None]) -> None:
        """Token expired: tell the user, ask for the grid login again, then call `retry`.

        Must run on the UI thread (use `call_in_ui` from workers). Concurrent calls share
        one dialog; every queued `retry` runs after a successful re-login.
        """
        if retry not in self._relogin_retries:
            self._relogin_retries.append(retry)
        if self._relogin_active or self.grid is None:
            return
        self._relogin_active = True
        self.notify("Sitzung abgelaufen", severity="warning")
        self._ask_grid_login()

    def _ask_grid_login(self, error: str = "") -> None:
        grid = self.grid
        if grid is None or self.grid_mgmt is None:
            self._end_relogin(False)
            return

        def done(result: tuple[str, str] | None) -> None:
            if result is None:
                self._end_relogin(False)
                return
            user, password = result
            self.grid_username = user
            self.run_worker(
                lambda: self._relogin_worker(user, password), thread=True, exit_on_error=False
            )

        self.push_screen(LoginModal(f"Grid-Login: {grid.name}", error, self.grid_username), done)

    def _relogin_worker(self, user: str, password: str) -> None:
        mgmt = self.grid_mgmt
        if mgmt is None:
            self.call_in_ui(self._end_relogin, False)
            return
        try:
            mgmt.login(user, password)
        except ApiError as exc:
            self.call_in_ui(self._ask_grid_login, str(exc))
        except Exception as exc:  # keep the dialog flow, never crash
            self.call_in_ui(self._ask_grid_login, f"Unerwarteter Fehler: {exc}")
        else:
            self.call_in_ui(self._end_relogin, True)

    def _end_relogin(self, success: bool) -> None:
        retries, self._relogin_retries = self._relogin_retries, []
        self._relogin_active = False
        if success:
            for retry in retries:
                retry()

    # -- tenant sessions -------------------------------------------------------

    async def ensure_tenant_session(self, account: Account) -> TenantSession | None:
        """Return the open session for `account`, logging in and creating S3 keys if needed.

        Flow: LoginModal -> new MgmtClient logged in with the account id -> temporary S3 key
        (or S3KeyModal when the user may not create keys) -> s3_factory. Returns None when the
        user cancels or setup fails; half-created clients/keys are cleaned up first.

        Concurrency: calls for the same account are serialized, so a second caller gets the
        session the first one created. The created session is registered in
        `tenant_sessions`; a caller that no longer needs it (e.g. its screen was left while
        the login ran) must release it with `close_tenant_async`.

        Must be awaited from an async Textual worker started with `app.run_worker(coro)` (not
        a screen-owned worker, which is cancelled when the screen is left), because the modals
        are awaited with `push_screen_wait`. Blocking management calls run via
        `asyncio.to_thread`, shielded so that a cancelled worker still cleans up the client and
        any temporary key the thread produced.
        """
        lock = self._tenant_locks.setdefault(account.id, asyncio.Lock())
        async with lock:
            existing = self.tenant_sessions.get(account.id)
            if existing is not None:
                return existing
            return await self._create_tenant_session(account)

    async def _shielded(self, fn: Callable, *args, orphan: Callable[[asyncio.Future], None]):
        """Run blocking `fn` in a thread; if we are cancelled meanwhile, hand its result to
        `orphan` (in a thread) once it finishes, so nothing it created leaks."""
        task = asyncio.ensure_future(asyncio.to_thread(fn, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(
                lambda t: threading.Thread(target=orphan, args=(t,), daemon=True).start()
            )
            raise

    async def _login_tenant(self, grid: GridConfig, account: Account) -> MgmtClient | None:
        # Own frame: the password is unreachable as soon as this returns.
        error, username = "", ""
        while True:
            result = await self.push_screen_wait(
                LoginModal(f"Tenant {account.name}", error, username)
            )
            if result is None:
                return None
            username, password = result
            result = None
            mgmt = self.mgmt_factory(grid.admin_url, grid.verify_tls)
            try:
                await self._shielded(
                    mgmt.login, username, password, account.id, orphan=lambda t: _discard(mgmt)
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await asyncio.to_thread(_discard, mgmt)
                error = str(exc) if isinstance(exc, ApiError) else f"Unerwarteter Fehler: {exc}"
                password = ""
                continue
            return mgmt

    async def _create_tenant_session(self, account: Account) -> TenantSession | None:
        grid = self.grid
        if grid is None:
            return None
        mgmt = await self._login_tenant(grid, account)
        if mgmt is None:
            return None
        key_id: str | None = None
        try:

            def orphan_key(t: asyncio.Future) -> None:
                if not t.cancelled() and t.exception() is None and t.result() is not None:
                    _delete_key_quietly(mgmt, t.result()[1])
                _discard(mgmt)

            temp = await self._shielded(
                try_create_temp_key, mgmt, self.config.settings.temp_key_hours, orphan=orphan_key
            )
            if temp is not None:
                creds, key_id = temp
            else:
                manual = await self.push_screen_wait(S3KeyModal())
                if manual is None:
                    await asyncio.to_thread(_discard, mgmt)
                    return None
                creds = manual
            s3 = self.s3_factory(
                grid.s3_url_for(account.id),
                creds,
                grid.verify_tls,
                self.config.settings.delete_workers,
            )
        except asyncio.CancelledError:
            if key_id is not None:
                await asyncio.to_thread(_delete_key_quietly, mgmt, key_id)
            await asyncio.to_thread(_discard, mgmt)
            raise
        except Exception as exc:
            if key_id is not None:
                await asyncio.to_thread(_delete_key_quietly, mgmt, key_id)
            await asyncio.to_thread(_discard, mgmt)
            self.notify(f"Tenant-Zugriff fehlgeschlagen: {exc}", severity="error", markup=False)
            return None
        session = TenantSession(account.id, mgmt, creds, key_id, s3)
        if self.shutting_down or self.grid is None:
            await asyncio.to_thread(session.close)
            return None
        self.tenant_sessions[account.id] = session
        return session


def _delete_key_quietly(mgmt: MgmtClient, key_id: str) -> None:
    try:
        mgmt.delete_s3_key(key_id)
    except Exception:
        pass


def _discard(mgmt: MgmtClient) -> None:
    for step in (mgmt.logout, mgmt.close):
        try:
            step()
        except Exception:
            pass
