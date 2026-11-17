"""Tenant list screen (placeholder until Task 8)."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import Footer, Header, Static

from sgbrowser.ui.widgets import TlsWarning


class TenantsScreen(Screen):
    BINDINGS = [Binding("escape", "back", "Zurück")]

    def compose(self) -> ComposeResult:
        grid = self.app.grid  # type: ignore[attr-defined]
        yield Header()
        yield TlsWarning(grid.verify_tls)
        yield Static(f"Grid: {grid.name}", id="tenants-placeholder")
        yield Footer()

    def action_back(self) -> None:
        self.app.pop_screen()
        self.app.close_grid()  # type: ignore[attr-defined]
