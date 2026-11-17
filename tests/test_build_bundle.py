import subprocess
import sys
from pathlib import Path

import pytest

from sgbrowser import __version__

ROOT = Path(__file__).resolve().parent.parent

# Compiled packages are only tolerated for the test dependencies (moto and friends).
TEST_ONLY_COMPILED = {"cryptography", "cffi", "markupsafe", "pyyaml", "charset_normalizer"}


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
    compiled = {n.split("-")[0].lower().replace("-", "_") for n in names if not n.endswith("-none-any.whl")}
    assert compiled <= TEST_ONLY_COMPILED, compiled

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
