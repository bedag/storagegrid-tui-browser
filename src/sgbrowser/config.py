"""TOML configuration: grid definitions and application settings."""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import tomli_w


class ConfigError(Exception):
    """Raised when the configuration file is invalid."""


@dataclass
class GridConfig:
    name: str
    admin_url: str
    s3_url: str
    verify_tls: bool = True
    tenant_s3_overrides: dict[str, str] = field(default_factory=dict)  # account_id -> s3_url

    def s3_url_for(self, account_id: str) -> str:
        return self.tenant_s3_overrides.get(account_id, self.s3_url)


@dataclass
class Settings:
    delete_workers: int = 16
    temp_key_hours: int = 8
    page_size: int = 100


@dataclass
class AppConfig:
    grids: list[GridConfig]
    settings: Settings


def default_config_path() -> Path:
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / "sgbrowser" / "config.toml"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "sgbrowser" / "config.toml"


def _check_https(value: str, field_name: str, grid_name: str) -> None:
    if not value.startswith("https://"):
        raise ConfigError(f"grid {grid_name!r}: {field_name} must start with https://")


# Allowed ranges (inclusive) of the integer settings.
SETTING_RANGES = {
    "delete_workers": (1, 64),
    "temp_key_hours": (1, 24),
    "page_size": (1, 1000),
}


def _parse_settings(raw: object) -> Settings:
    if not isinstance(raw, dict):
        raise ConfigError("[settings] must be a table")
    values: dict[str, int] = {}
    for name, (low, high) in SETTING_RANGES.items():
        if name not in raw:
            continue
        value = raw[name]
        # bool is a subclass of int: `true` must not pass as 1.
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"settings.{name} must be an integer")
        if not low <= value <= high:
            raise ConfigError(f"settings.{name} must be between {low} and {high}")
        values[name] = value
    return Settings(**values)


def _parse_grid(raw: object) -> GridConfig:
    if not isinstance(raw, dict):
        raise ConfigError("every [[grids]] entry must be a table")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError("grid name must be a non-empty string")
    for key in ("admin_url", "s3_url"):
        if not isinstance(raw.get(key), str):
            raise ConfigError(f"grid {name!r}: {key} is missing")
        _check_https(raw[key], key, name)
    verify_tls = raw.get("verify_tls", True)
    if not isinstance(verify_tls, bool):
        raise ConfigError(f"grid {name!r}: verify_tls must be true or false")
    overrides = raw.get("tenant_s3_overrides", {})
    if not isinstance(overrides, dict):
        raise ConfigError(f"grid {name!r}: tenant_s3_overrides must be a table")
    for account_id, url in overrides.items():
        if not isinstance(url, str):
            raise ConfigError(f"grid {name!r}: tenant_s3_overrides[{account_id!r}] must be a string")
        _check_https(url, f"tenant_s3_overrides[{account_id!r}]", name)
    return GridConfig(
        name=name,
        admin_url=raw["admin_url"],
        s3_url=raw["s3_url"],
        verify_tls=verify_tls,
        tenant_s3_overrides=dict(overrides),
    )


def load_config(path: Path) -> AppConfig:
    if not path.exists():
        return AppConfig(grids=[], settings=Settings())
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc

    raw_grids = data.get("grids", [])
    if not isinstance(raw_grids, list):
        raise ConfigError("grids must be an array of tables ([[grids]])")
    grids: list[GridConfig] = []
    seen: set[str] = set()
    for raw in raw_grids:
        grid = _parse_grid(raw)
        if grid.name in seen:
            raise ConfigError(f"duplicate grid name {grid.name!r}")
        seen.add(grid.name)
        grids.append(grid)

    return AppConfig(grids=grids, settings=_parse_settings(data.get("settings", {})))


def save_config(cfg: AppConfig, path: Path) -> None:
    data = {
        "settings": {
            "delete_workers": cfg.settings.delete_workers,
            "temp_key_hours": cfg.settings.temp_key_hours,
            "page_size": cfg.settings.page_size,
        },
        "grids": [
            {
                "name": g.name,
                "admin_url": g.admin_url,
                "s3_url": g.s3_url,
                "verify_tls": g.verify_tls,
                "tenant_s3_overrides": dict(g.tenant_s3_overrides),
            }
            for g in cfg.grids
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(tomli_w.dumps(data), encoding="utf-8")
