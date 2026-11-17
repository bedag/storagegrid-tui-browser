"""Build the offline bundle: wheels for sgbrowser + dependencies, install/test scripts, README.

Usage: python scripts/build_bundle.py [--out dist/sgbrowser-bundle]

The bundle must install without internet on Windows and Linux hosts:
- sgbrowser and all its runtime dependencies are pure Python (``*-none-any.whl``);
  anything else aborts the build and names the package.
- the opt-in integration tests additionally need pytest, pytest-asyncio and moto[s3].
  moto pulls in compiled packages (cryptography, cffi, ...). These are fetched for
  win_amd64 and manylinux (CPython 3.14) and only used by run-tests.*; they are
  reported but do not abort the build.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY_VERSION = "3.14"
TEST_DEPS = ["pytest", "pytest-asyncio", "moto[s3]", "colorama"]  # colorama: pytest on Windows
WIN_PLATFORMS = ["win_amd64"]
LINUX_PLATFORMS = ["manylinux2014_x86_64", "manylinux_2_17_x86_64", "manylinux_2_28_x86_64"]


class BundleError(Exception):
    pass


def _run(cmd: list[str], what: str) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise BundleError(f"{what} fehlgeschlagen:\n{proc.stdout}\n{proc.stderr}")


def _pip(*args: str) -> list[str]:
    return [sys.executable, "-m", "pip", *args]


def _platform_args(platforms: list[str]) -> list[str]:
    args: list[str] = []
    for p in platforms:
        args += ["--platform", p]
    return args


def _verify_pure(wheels_dir: Path) -> None:
    for whl in sorted(wheels_dir.glob("*.whl")):
        if not whl.name.endswith("-none-any.whl"):
            name = whl.name.split("-")[0]
            raise BundleError(
                f"Wheel {whl.name} ist plattformspezifisch (Paket: {name}); "
                "das Bundle erlaubt für die Laufzeit nur reines Python"
            )


def build(out: Path) -> Path:
    if out.exists():
        shutil.rmtree(out)
    wheels = out / "wheels"
    wheels.mkdir(parents=True)

    _run(_pip("wheel", str(ROOT), "--no-deps", "-w", str(wheels)), "Bauen des sgbrowser-Wheels")
    own = next(wheels.glob("sgbrowser-*-none-any.whl"), None)
    if own is None:
        raise BundleError("sgbrowser-Wheel fehlt oder ist nicht *-none-any.whl")

    # Runtime dependencies: pure Python only, resolved natively and for 'any'.
    _run(
        _pip("download", "--only-binary=:all:", "-d", str(wheels), str(own)),
        "Download der Laufzeit-Abhängigkeiten",
    )
    _run(
        _pip(
            "download", "--only-binary=:all:", "--platform", "any",
            "--python-version", PY_VERSION, "--implementation", "py",
            "-d", str(wheels), str(own),
        ),
        "Download der Laufzeit-Abhängigkeiten (plattformunabhängig)",
    )
    _verify_pure(wheels)

    # Test dependencies: native, then for both target OS (markers follow the build host,
    # hence the explicit colorama). Compiled wheels are tolerated here (moto needs them).
    _run(
        _pip("download", "--only-binary=:all:", "-d", str(wheels), *TEST_DEPS),
        "Download der Test-Abhängigkeiten",
    )
    abi = f"cp{PY_VERSION.replace('.', '')}"
    for platforms in (WIN_PLATFORMS, LINUX_PLATFORMS):
        _run(
            _pip(
                "download", "--only-binary=:all:", *_platform_args(platforms),
                "--python-version", PY_VERSION, "--implementation", "cp",
                "--abi", abi, "--abi", "abi3", "--abi", "none",
                "-d", str(wheels), *TEST_DEPS,
            ),
            f"Download der Test-Abhängigkeiten ({', '.join(platforms)})",
        )

    for name, text in SCRIPTS.items():
        # newline="\n": the .sh files must keep LF line endings; PowerShell accepts LF too.
        with (out / name).open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        if name.endswith(".sh"):
            (out / name).chmod(0o755)
    shutil.copytree(
        ROOT / "tests" / "integration", out / "tests" / "integration",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copy2(ROOT / "README.md", out / "README.md")

    all_wheels = list(wheels.glob("*.whl"))
    specific = sorted(w.name for w in all_wheels if not w.name.endswith("-none-any.whl"))
    print(f"Bundle: {out}")
    print(f"Wheels: {len(all_wheels)} (nur für Tests plattformspezifisch: {len(specific)})")
    return out


_PS_VENV = r"""$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$py = $null
foreach ($cand in @(@("py", "-3.15"), @("py", "-3"), @("python3"), @("python"))) {
    if (Get-Command $cand[0] -ErrorAction SilentlyContinue) {
        $extra = @($cand | Select-Object -Skip 1)
        & $cand[0] @extra -c "import sys; sys.exit(0 if sys.version_info >= (3, 14) else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) { $py = $cand; break }
    }
}
if (-not $py) { throw "Kein Python >= 3.14 gefunden" }
$pyExtra = @($py | Select-Object -Skip 1)
if (-not (Test-Path .venv)) { & $py[0] @pyExtra -m venv .venv }
$venvPy = ".venv\Scripts\python.exe"
"""

_SH_VENV = r"""#!/bin/sh
set -eu
cd "$(dirname "$0")"
PY=""
for cand in python3.15 python3 python; do
    if command -v "$cand" >/dev/null 2>&1 && "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 14) else 1)'; then
        PY="$cand"
        break
    fi
done
[ -n "$PY" ] || { echo "Kein Python >= 3.14 gefunden" >&2; exit 1; }
[ -d .venv ] || "$PY" -m venv .venv
VENV_PY=.venv/bin/python
"""

SCRIPTS = {
    "install.ps1": _PS_VENV
    + "& $venvPy -m pip install --no-index --find-links wheels sgbrowser\n"
    'if ($LASTEXITCODE -ne 0) { throw "Installation fehlgeschlagen" }\n'
    'Write-Host "Fertig. Start: .venv\\Scripts\\sgbrowser.exe"\n',
    "install.sh": _SH_VENV
    + '"$VENV_PY" -m pip install --no-index --find-links wheels sgbrowser\n'
    'echo "Fertig. Start: .venv/bin/sgbrowser"\n',
    "run-tests.ps1": _PS_VENV
    + '& $venvPy -m pip install --no-index --find-links wheels sgbrowser pytest pytest-asyncio "moto[s3]"\n'
    'if ($LASTEXITCODE -ne 0) { throw "Installation fehlgeschlagen" }\n'
    '& $venvPy -m pytest -o addopts="" -m integration tests/integration -v\n'
    "exit $LASTEXITCODE\n",
    "run-tests.sh": _SH_VENV
    + '"$VENV_PY" -m pip install --no-index --find-links wheels sgbrowser pytest pytest-asyncio "moto[s3]"\n'
    'exec "$VENV_PY" -m pytest -o addopts="" -m integration tests/integration -v\n',
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the sgbrowser offline bundle")
    parser.add_argument("--out", type=Path, default=ROOT / "dist" / "sgbrowser-bundle")
    args = parser.parse_args(argv)
    try:
        build(args.out.resolve())
    except BundleError as exc:
        print(f"FEHLER: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
