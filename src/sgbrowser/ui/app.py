"""Textual application: shared state, session cleanup, screen wiring."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from textual.app import App

from sgbrowser.config import AppConfig, GridConfig
from sgbrowser.credentials import S3Client, S3Credentials, TenantSession, make_s3_client
from sgbrowser.mgmt_api import MgmtClient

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
        self.shutting_down = False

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
