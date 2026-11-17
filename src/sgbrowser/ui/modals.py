"""Reusable modal dialogs."""

from __future__ import annotations

from collections.abc import Iterable

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Checkbox, Input, Label, Static

from sgbrowser.config import GridConfig
from sgbrowser.credentials import S3Credentials

_MODAL_CSS = """
{cls} {{
    align: center middle;
}}
{cls} > Vertical {{
    width: 64;
    height: auto;
    padding: 1 2;
    border: thick $primary;
    background: $surface;
}}
{cls} .error {{
    color: $error;
}}
"""


class LoginModal(ModalScreen[tuple[str, str] | None]):
    """Asks for user name and password. Dismisses with (user, password) or None."""

    DEFAULT_CSS = _MODAL_CSS.format(cls="LoginModal")
    BINDINGS = [Binding("escape", "cancel", "Abbrechen")]

    def __init__(self, title: str, error: str = "", username: str = "") -> None:
        super().__init__()
        self._title = title
        self._error = error
        self._username = username

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._title, id="login-title", markup=False)
            yield Static(self._error, id="login-error", classes="error", markup=False)
            yield Label("Benutzer")
            yield Input(value=self._username, id="login-user")
            yield Label("Passwort")
            yield Input(password=True, id="login-password")

    def on_mount(self) -> None:
        self.query_one("#login-password" if self._username else "#login-user", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        user = self.query_one("#login-user", Input)
        password = self.query_one("#login-password", Input)
        if event.input is user:
            password.focus()
            return
        if not user.value.strip():
            user.focus()
            return
        self.dismiss((user.value.strip(), password.value))

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmModal(ModalScreen[bool]):
    """y/n confirmation; Enter and Esc mean "Nein"."""

    DEFAULT_CSS = _MODAL_CSS.format(cls="ConfirmModal")
    BINDINGS = [
        Binding("y", "yes", "Ja"),
        Binding("n,enter,escape", "no", "Nein"),
    ]

    def __init__(self, text: str) -> None:
        super().__init__()
        self._text = text

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._text, id="confirm-text", markup=False)
            yield Label("[y] Ja    [n/Enter] Nein", markup=False)

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class TextPromptModal(ModalScreen[str | None]):
    """Single-line text prompt. Dismisses with the text or None."""

    DEFAULT_CSS = _MODAL_CSS.format(cls="TextPromptModal")
    BINDINGS = [Binding("escape", "cancel", "Abbrechen")]

    def __init__(self, label: str, placeholder: str = "") -> None:
        super().__init__()
        self._label = label
        self._placeholder = placeholder

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._label, markup=False)
            yield Input(placeholder=self._placeholder, id="prompt-input")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class S3KeyModal(ModalScreen[S3Credentials | None]):
    """Asks for a manually supplied S3 access key / secret key pair."""

    DEFAULT_CSS = _MODAL_CSS.format(cls="S3KeyModal")
    BINDINGS = [Binding("escape", "cancel", "Abbrechen")]

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("S3-Zugangsdaten eingeben")
            yield Static("", id="s3key-error", classes="error", markup=False)
            yield Label("Access Key")
            yield Input(id="s3key-access")
            yield Label("Secret Key")
            yield Input(password=True, id="s3key-secret")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        access = self.query_one("#s3key-access", Input)
        secret = self.query_one("#s3key-secret", Input)
        if event.input is access:
            secret.focus()
            return
        if not access.value.strip() or not secret.value:
            self.query_one("#s3key-error", Static).update("Access Key und Secret Key sind Pflicht")
            return
        self.dismiss(S3Credentials(access.value.strip(), secret.value))

    def action_cancel(self) -> None:
        self.dismiss(None)


class GridFormModal(ModalScreen[GridConfig | None]):
    """Add or edit a grid. Validates like the config loader and shows errors inline."""

    DEFAULT_CSS = _MODAL_CSS.format(cls="GridFormModal")
    BINDINGS = [Binding("escape", "cancel", "Abbrechen")]

    def __init__(
        self,
        existing: GridConfig | None = None,
        existing_names: Iterable[str] = (),
    ) -> None:
        super().__init__()
        self._existing = existing
        self._other_names = {n for n in existing_names if existing is None or n != existing.name}

    def compose(self) -> ComposeResult:
        g = self._existing
        with Vertical():
            yield Label("Grid bearbeiten" if g else "Grid hinzufügen")
            yield Static("", id="grid-error", classes="error", markup=False)
            yield Label("Name")
            yield Input(value=g.name if g else "", id="grid-name")
            yield Label("Admin-URL (https://…)")
            yield Input(value=g.admin_url if g else "", id="grid-admin-url")
            yield Label("S3-URL (https://…)")
            yield Input(value=g.s3_url if g else "", id="grid-s3-url")
            yield Checkbox("TLS-Zertifikat prüfen", g.verify_tls if g else True, id="grid-verify")
            yield Label("Enter im letzten Feld: Speichern    Esc: Abbrechen")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        order = ["grid-name", "grid-admin-url", "grid-s3-url"]
        idx = order.index(event.input.id or "")
        if idx < len(order) - 1:
            self.query_one(f"#{order[idx + 1]}", Input).focus()
        else:
            self._save()

    def _save(self) -> None:
        name = self.query_one("#grid-name", Input).value.strip()
        admin_url = self.query_one("#grid-admin-url", Input).value.strip()
        s3_url = self.query_one("#grid-s3-url", Input).value.strip()
        verify = self.query_one("#grid-verify", Checkbox).value
        error = ""
        if not name:
            error = "Name darf nicht leer sein"
        elif name in self._other_names:
            error = f"Name {name!r} ist bereits vergeben"
        elif not admin_url.startswith("https://"):
            error = "Admin-URL muss mit https:// beginnen"
        elif not s3_url.startswith("https://"):
            error = "S3-URL muss mit https:// beginnen"
        if error:
            self.query_one("#grid-error", Static).update(error)
            return
        overrides = dict(self._existing.tenant_s3_overrides) if self._existing else {}
        self.dismiss(GridConfig(name, admin_url, s3_url, verify, overrides))

    def action_cancel(self) -> None:
        self.dismiss(None)


class ChoiceModal(ModalScreen[str | None]):
    """Offers the delete scope for one key. Dismisses with "v" (this version), "a" (all
    versions) or None (cancelled)."""

    DEFAULT_CSS = _MODAL_CSS.format(cls="ChoiceModal")
    BINDINGS = [
        Binding("v", "choose('v')", "Diese Version"),
        Binding("a", "choose('a')", "Alle Versionen"),
        Binding("escape", "cancel", "Abbrechen"),
    ]

    def __init__(self, title: str) -> None:
        super().__init__()
        self._title = title

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._title, id="choice-title", markup=False)
            yield Label("[v] Nur diese Version", markup=False)
            yield Label("[a] Alle Versionen dieses Keys", markup=False)
            yield Label("[Esc] Abbrechen", markup=False)

    def action_choose(self, choice: str) -> None:
        self.dismiss(choice)

    def action_cancel(self) -> None:
        self.dismiss(None)
