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


# -------------------------------------------------------------- validation

GRID = '[[grids]]\nname="g"\nadmin_url="https://a"\ns3_url="https://s"\n'


def _load(tmp_path, text):
    p = tmp_path / "c.toml"
    p.write_text(text, encoding="utf-8")
    return load_config(p)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("delete_workers", "0"),
        ("delete_workers", "65"),
        ("delete_workers", "true"),
        ("delete_workers", '"16"'),
        ("delete_workers", "1.5"),
        ("temp_key_hours", "0"),
        ("temp_key_hours", "25"),
        ("temp_key_hours", "false"),
        ("page_size", "0"),
        ("page_size", "1001"),
        ("page_size", '"100"'),
    ],
)
def test_rejects_invalid_settings(tmp_path, name, value):
    with pytest.raises(ConfigError, match=name):
        _load(tmp_path, f"[settings]\n{name} = {value}\n")


@pytest.mark.parametrize(
    ("name", "value"),
    [("delete_workers", 1), ("delete_workers", 64), ("temp_key_hours", 1),
     ("temp_key_hours", 24), ("page_size", 1), ("page_size", 1000)],
)
def test_accepts_settings_at_range_bounds(tmp_path, name, value):
    cfg = _load(tmp_path, f"[settings]\n{name} = {value}\n")
    assert getattr(cfg.settings, name) == value


def test_rejects_non_bool_verify_tls(tmp_path):
    with pytest.raises(ConfigError, match="verify_tls"):
        _load(tmp_path, GRID + 'verify_tls = "false"\n')


def test_rejects_non_table_settings(tmp_path):
    with pytest.raises(ConfigError, match="settings"):
        _load(tmp_path, "settings = 5\n")


def test_rejects_non_list_grids(tmp_path):
    with pytest.raises(ConfigError, match="grids"):
        _load(tmp_path, 'grids = "x"\n')


def test_rejects_non_table_grid_entry(tmp_path):
    with pytest.raises(ConfigError, match="grids"):
        _load(tmp_path, "grids = [1]\n")


def test_rejects_non_table_overrides(tmp_path):
    with pytest.raises(ConfigError, match="tenant_s3_overrides"):
        _load(tmp_path, GRID + 'tenant_s3_overrides = "https://o"\n')


def test_unreadable_file_is_config_error(tmp_path):
    p = tmp_path / "dir.toml"
    p.mkdir()  # reading a directory raises OSError
    with pytest.raises(ConfigError, match="dir.toml"):
        load_config(p)


def test_non_utf8_file_is_config_error(tmp_path):
    p = tmp_path / "c.toml"
    p.write_bytes(b'[[grids]]\nname="\xff"\n')
    with pytest.raises(ConfigError, match="c.toml"):
        load_config(p)


def test_default_path_windows_without_appdata(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("APPDATA", raising=False)
    expected = Path.home() / "AppData" / "Roaming" / "sgbrowser" / "config.toml"
    assert default_config_path() == expected
