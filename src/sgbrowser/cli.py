"""Command line entry point."""

from __future__ import annotations

import argparse
import atexit
import sys
from pathlib import Path

from sgbrowser import __version__
from sgbrowser.config import ConfigError, default_config_path, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sgbrowser", description="Terminal-UI für NetApp StorageGRID"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Pfad zur Konfigurationsdatei (Standard: Benutzer-Konfigurationsverzeichnis)",
    )
    parser.add_argument("--version", action="version", version=f"sgbrowser {__version__}")
    args = parser.parse_args(argv)

    config_path: Path = args.config if args.config is not None else default_config_path()
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        print(f"Konfigurationsfehler: {exc}", file=sys.stderr)
        return 2

    from sgbrowser.ui.app import SgBrowserApp

    app = SgBrowserApp(config, config_path)
    # Fallback: close_grid() is idempotent, so running it after a normal unmount is harmless.
    atexit.register(app.close_grid)
    app.run()
    # Notfall-Option: Maus komplett abschalten, damit das Terminal selbst
    # markieren/kopieren kann (z. B. Account-ID). Dazu die Zeile oben durch
    # diese ersetzen. Normalerweise reicht Shift + Markieren im Terminal.
    # app.run(mouse=False)
    return 0
