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
        return Path(os.environ["APPDATA"]) / "sgbrowser" / "config.toml"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "sgbrowser" / "config.toml"


def _check_https(value: str, field_name: str, grid_name: str) -> None:
    if not value.startswith("https://"):
        raise ConfigError(f"grid {grid_name!r}: {field_name} must start with https://")


def _parse_grid(raw: dict) -> GridConfig:
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError("grid name must be a non-empty string")
    for key in ("admin_url", "s3_url"):
        if not isinstance(raw.get(key), str):
            raise ConfigError(f"grid {name!r}: {key} is missing")
        _check_https(raw[key], key, name)
    overrides = raw.get("tenant_s3_overrides", {})
    for account_id, url in overrides.items():
        if not isinstance(url, str):
            raise ConfigError(f"grid {name!r}: tenant_s3_overrides[{account_id!r}] must be a string")
        _check_https(url, f"tenant_s3_overrides[{account_id!r}]", name)
    return GridConfig(
        name=name,
        admin_url=raw["admin_url"],
        s3_url=raw["s3_url"],
        verify_tls=bool(raw.get("verify_tls", True)),
        tenant_s3_overrides=dict(overrides),
    )


def load_config(path: Path) -> AppConfig:
    if not path.exists():
        return AppConfig(grids=[], settings=Settings())
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc

    grids: list[GridConfig] = []
    seen: set[str] = set()
    for raw in data.get("grids", []):
        grid = _parse_grid(raw)
        if grid.name in seen:
            raise ConfigError(f"duplicate grid name {grid.name!r}")
        seen.add(grid.name)
        grids.append(grid)

    raw_settings = data.get("settings", {})
    defaults = Settings()
    settings = Settings(
        delete_workers=raw_settings.get("delete_workers", defaults.delete_workers),
        temp_key_hours=raw_settings.get("temp_key_hours", defaults.temp_key_hours),
        page_size=raw_settings.get("page_size", defaults.page_size),
    )
    return AppConfig(grids=grids, settings=settings)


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
