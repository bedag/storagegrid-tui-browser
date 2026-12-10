import os
import subprocess
import sys
from pathlib import Path

import pytest

from sgbrowser import __version__

ROOT = Path(__file__).resolve().parent.parent

@pytest.mark.slow
def test_bundle_installs_offline(tmp_path):
    out = tmp_path / "bundle"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "build_bundle.py"), "--out", str(out)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    wheels = out / "wheels"
    names = [w.name for w in wheels.glob("*.whl")]
    assert any(n.startswith("sgbrowser-") and n.endswith("-none-any.whl") for n in names)
    assert all(n.endswith("-none-any.whl") for n in names), [n for n in names if not n.endswith("-none-any.whl")]
    assert not any(n.lower().startswith("moto") for n in names)
    # Versions come from requirements.lock, not "newest on PyPI".
    lock = dict(
        line.strip().split("==", 1)
        for line in (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines()
        if "==" in line
    )
    assert f"textual-{lock['textual']}-py3-none-any.whl" in names, names
    assert any(n.startswith(f"boto3-{lock['boto3']}-") for n in names), names

    for name in ("install.ps1", "install.sh", "run-tests.ps1", "run-tests.sh", "README.md"):
        assert (out / name).is_file(), name
    assert b"\r\n" not in (out / "install.sh").read_bytes()
    assert b"\r\n" not in (out / "run-tests.sh").read_bytes()
    assert (out / "tests" / "integration" / "test_live_grid.py").is_file()

    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    bindir = venv / ("Scripts" if sys.platform == "win32" else "bin")
    py = bindir / ("python.exe" if sys.platform == "win32" else "python")
    inst = subprocess.run(
        [str(py), "-m", "pip", "install", "--no-index", "--find-links", str(wheels), "sgbrowser"],
        capture_output=True,
        text=True,
    )
    assert inst.returncode == 0, inst.stdout + inst.stderr
    exe = bindir / ("sgbrowser.exe" if sys.platform == "win32" else "sgbrowser")
    ver = subprocess.run([str(exe), "--version"], capture_output=True, text=True)
    assert ver.returncode == 0
    assert ver.stdout.strip() == f"sgbrowser {__version__}"

    # The copied integration tree is self-contained: with pytest from the bundle only and no
    # SGB_IT_* variables, everything is skipped and pytest exits 0.
    inst = subprocess.run(
        [str(py), "-m", "pip", "install", "--no-index", "--find-links", str(wheels),
         "pytest", "pytest-asyncio"],
        capture_output=True,
        text=True,
    )
    assert inst.returncode == 0, inst.stdout + inst.stderr
    env = {k: v for k, v in os.environ.items() if not k.startswith("SGB_IT_")}
    run = subprocess.run(
        [str(py), "-m", "pytest", "-o", "addopts=", "-m", "integration", "tests/integration", "-v"],
        cwd=out, capture_output=True, text=True, env=env,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "7 skipped" in run.stdout, run.stdout


def _bundle_scripts():
    import importlib.util

    spec = importlib.util.spec_from_file_location("build_bundle", ROOT / "scripts" / "build_bundle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SCRIPTS


@pytest.mark.parametrize("name", ["install.ps1", "install.sh", "run-tests.ps1", "run-tests.sh"])
def test_scripts_reinstall_sgbrowser_into_existing_venv(name):
    # The version stays 0.1.0 between builds; a plain `pip install sgbrowser` into an
    # existing .venv answers "Requirement already satisfied" and keeps the OLD code.
    script = _bundle_scripts()[name]
    assert "--force-reinstall --no-deps sgbrowser" in script
    lines = script.splitlines()
    deps = next(i for i, l in enumerate(lines) if "--find-links wheels sgbrowser" in l)
    force = next(i for i, l in enumerate(lines) if "--force-reinstall" in l)
    assert force > deps  # dependencies first, then always replace sgbrowser itself
