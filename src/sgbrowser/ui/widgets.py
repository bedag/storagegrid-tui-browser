"""Small reusable widgets."""

from __future__ import annotations

from textual.widgets import Static

TLS_WARNING_TEXT = "⚠ TLS-Prüfung deaktiviert"


class TlsWarning(Static):
    """Header-line warning, visible only when TLS verification is off for the open grid."""

    DEFAULT_CSS = """
    TlsWarning {
        width: 100%;
        height: 1;
        background: $error;
        color: $text;
        text-style: bold;
        content-align: center middle;
        display: none;
    }
    TlsWarning.active { display: block; }
    """

    def __init__(self, verify_tls: bool) -> None:
        super().__init__("" if verify_tls else TLS_WARNING_TEXT, id="tls-warning")
        self.set_class(not verify_tls, "active")
