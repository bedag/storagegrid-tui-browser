import atexit

import pytest

from sgbrowser import cli
from sgbrowser.ui import app as app_module


def test_config_error_exits_2(tmp_path, capsys):
    bad = tmp_path / "bad.toml"
    bad.write_text("x=", encoding="utf-8")
    assert cli.main(["--config", str(bad)]) == 2
    assert "Konfigurationsfehler" in capsys.readouterr().err


def test_version(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.startswith("sgbrowser ")


def test_main_uses_config_path_and_registers_atexit(tmp_path, monkeypatch):
    seen = {}

    class FakeApp:
        def __init__(self, config, config_path):
            seen["path"] = config_path
            seen["grids"] = config.grids

        def close_grid(self):
            pass

        def run(self):
            seen["ran"] = True

    registered = []
    monkeypatch.setattr(app_module, "SgBrowserApp", FakeApp)
    monkeypatch.setattr(atexit, "register", lambda fn, *a: registered.append(fn))
    path = tmp_path / "nope.toml"
    assert cli.main(["--config", str(path)]) == 0
    assert seen == {"path": path, "grids": [], "ran": True}
    assert len(registered) == 1 and registered[0].__name__ == "close_grid"
