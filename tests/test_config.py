import sys
from pathlib import Path

import pytest

from sgbrowser.config import (
    AppConfig,
    ConfigError,
    GridConfig,
    Settings,
    default_config_path,
    load_config,
    save_config,
)


def test_roundtrip(tmp_path):
    p = tmp_path / "sub" / "config.toml"
    cfg = AppConfig(
        grids=[GridConfig("g1", "https://a", "https://s3", False, {"42": "https://o"})],
        settings=Settings(),
    )
    save_config(cfg, p)
    assert load_config(p) == cfg


def test_missing_file_gives_empty(tmp_path):
    cfg = load_config(tmp_path / "nope.toml")
    assert cfg.grids == [] and cfg.settings == Settings()


def test_s3_override():
    g = GridConfig("g", "https://a", "https://s3", tenant_s3_overrides={"42": "https://o"})
    assert g.s3_url_for("42") == "https://o"
    assert g.s3_url_for("7") == "https://s3"


def test_rejects_non_https(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[[grids]]\nname="g"\nadmin_url="http://a"\ns3_url="https://s"\n')
    with pytest.raises(ConfigError, match="admin_url"):
        load_config(p)


def test_rejects_duplicate_grid_names(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[[grids]]\nname="g"\nadmin_url="https://a"\ns3_url="https://s"\n'
        '[[grids]]\nname="g"\nadmin_url="https://b"\ns3_url="https://t"\n'
    )
    with pytest.raises(ConfigError, match="duplicate"):
        load_config(p)


def test_default_path_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", r"C:\x")
    assert default_config_path() == Path(r"C:\x") / "sgbrowser" / "config.toml"


def test_default_path_xdg(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/cfg")
    assert default_config_path() == Path("/cfg/sgbrowser/config.toml")
