"""Textual application: shared state, session cleanup, screen wiring."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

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
        self._relogin_active = False
        self._relogin_retries: list[Callable[[], None]] = []

    def on_mount(self) -> None:
        from sgbrowser.ui.grids import GridsScreen

        self.push_screen(GridsScreen())

    def on_unmount(self) -> None:
        self.shutting_down = True
        self.close_grid()

    def close_tenant(self, account_id: str) -> None:
        session = self.tenant_sessions.pop(account_id, None)
        if session is not None:
            session.close()

    def close_grid(self) -> None:
        """Close all tenant sessions, then log out of the grid. Idempotent."""
        for account_id in list(self.tenant_sessions):
            self.close_tenant(account_id)
        mgmt, self.grid_mgmt = self.grid_mgmt, None
        self.grid = None
        if mgmt is not None:
            for step in (mgmt.logout, mgmt.close):
                try:
                    step()
                except Exception:  # cleanup must keep going on shutdown paths
                    pass

    # -- thread helper -------------------------------------------------------

    def call_in_ui(self, fn: Callable, *args) -> None:
        """Run `fn(*args)` on the UI thread from a thread worker; ignore a vanished app."""
        try:
            self.call_from_thread(fn, *args)
        except Exception:
            pass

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

        Must be awaited from an async Textual worker (`run_worker(coro)`), because the modals
        are awaited with `push_screen_wait`. Blocking management calls run via
        `asyncio.to_thread` so the UI stays responsive.
        """
        existing = self.tenant_sessions.get(account.id)
        if existing is not None:
            return existing
        grid = self.grid
        if grid is None:
            return None
        error, username = "", ""
        while True:
            result = await self.push_screen_wait(
                LoginModal(f"Tenant {account.name}", error, username)
            )
            if result is None:
                return None
            username, password = result
            mgmt = self.mgmt_factory(grid.admin_url, grid.verify_tls)
            try:
                await asyncio.to_thread(mgmt.login, username, password, account.id)
            except Exception as exc:
                await asyncio.to_thread(_discard, mgmt)
                error = str(exc) if isinstance(exc, ApiError) else f"Unerwarteter Fehler: {exc}"
                continue
            break
        del password  # never kept beyond the login call
        key_id: str | None = None
        try:
            temp = await asyncio.to_thread(
                try_create_temp_key, mgmt, self.config.settings.temp_key_hours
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
        except BaseException as exc:
            if key_id is not None:
                await asyncio.to_thread(_delete_key_quietly, mgmt, key_id)
            await asyncio.to_thread(_discard, mgmt)
            if isinstance(exc, Exception):
                self.notify(f"Tenant-Zugriff fehlgeschlagen: {exc}", severity="error")
                return None
            raise  # cancellation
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
