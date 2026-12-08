# sgbrowser

> [!WARNING]
> **Not production-ready.** sgbrowser is at an early stage and has only been tested against a
> dedicated test tenant on StorageGRID 11.9. It **permanently deletes data** (whole buckets
> including all versions, and individual object versions); deletions cannot be undone. Do not use
> it on production tenants yet. If you try it, use a test tenant first and run the integration
> tests described below. Use at your own risk.

Keyboard-driven terminal UI (Textual) for NetApp StorageGRID: grid → tenant → bucket → objects,
with deletion of individual object versions and fast, parallel deletion of entire buckets
(including all versions and delete markers) via S3. The Management API (v4) is only used for
login, the tenant list and usage, and temporary S3 keys.

The user interface is in German; key bindings and UI labels below are quoted as they appear.

Requirements: Python >= 3.14, network access to the admin node (Management API, HTTPS) and to
the S3 endpoint (HTTPS). Tested against StorageGRID 11.9 (API v4); repeat the acceptance tests
after upgrading to 12.x.

## Installation

### Offline bundle (target host without internet)

On a machine with internet access:

```
python scripts/build_bundle.py            # creates dist/sgbrowser-bundle/
```

Copy `dist/sgbrowser-bundle/` to the target host and run there:

| Windows (PowerShell)  | Linux                |
|-----------------------|----------------------|
| `.\install.ps1`       | `./install.sh`       |

This creates `.venv` (Python >= 3.14; tries `py -3.14` or `python3.14` first) and installs
offline from `wheels/` (`--no-index --find-links wheels`). Then start it with
`.venv\Scripts\sgbrowser.exe` or `.venv/bin/sgbrowser`. sgbrowser and all its runtime
dependencies are pure Python (`*-none-any.whl`), so the bundle works on Windows and Linux. The
test dependencies (pytest, pytest-asyncio) are pure Python too; the bundle contains only
`*-none-any.whl` files (otherwise the build aborts and names the package).

If Windows blocks the unsigned script, run it with
`powershell -ExecutionPolicy Bypass -File .\install.ps1`.

### pipx / pip

```
pipx install .          # or: pip install .
sgbrowser --version
```

## Configuration

Location: on Windows `%APPDATA%\sgbrowser\config.toml`, otherwise
`$XDG_CONFIG_HOME/sgbrowser/config.toml` or `~/.config/sgbrowser/config.toml`; override with
`sgbrowser --config <file>`. Grids can also be added in the UI (`a`); they are then written to
this file. All URLs must start with `https://`.

```toml
[settings]
delete_workers = 16     # parallel DeleteObjects batches when deleting a bucket (1–64)
temp_key_hours = 8      # lifetime of the temporary S3 keys (1–24)
page_size = 100         # rows per page in the object view (1–1000)

[[grids]]
name = "prod"
admin_url = "https://admin.grid.example.org"
s3_url = "https://s3.grid.example.org:8082"
verify_tls = true       # false only for tests with a self-signed certificate (the UI warns)

[grids.tenant_s3_overrides]   # optional: different S3 endpoint per tenant (account ID)
"12345678901234567890" = "https://s3-other.grid.example.org:8082"
```

**Proxy:** sgbrowser always connects directly to the admin interface and the S3 endpoint.
Proxy environment variables (`HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY`) are deliberately
ignored, because a corporate proxy typically rejects internal grid addresses (error
"Verbindung fehlgeschlagen: 500 Internal Server Error").

**Copying text:** the UI captures the mouse. To select and copy text with the terminal (for
example an account ID), hold **Shift** while selecting. As a fallback, `src/sgbrowser/cli.py`
contains a commented-out `app.run(mouse=False)` that disables mouse capture entirely.

## Usage and key bindings

Flow: choose a grid and connect with a grid admin login → choose a tenant → open a bucket
(the first time you open or delete a bucket you log in to the tenant) → objects. In dialogs,
Enter moves to the next field / confirms and `Esc` cancels. Quit: `q` in the grid list,
`Ctrl+Q` at any time.

| View | Key | Action |
|---|---|---|
| Grids | `Enter` | Connect (grid login) |
| | `a` / `e` / `d` | Add / edit / delete a grid |
| | `q` | Quit |
| Tenants | `Enter` | Open tenant → buckets |
| | `/` | Filter (name or account ID; empty = all) |
| | `s` | Change sort order |
| | `r` | Reload |
| | `Esc` | Back (closes the grid connection) |
| Buckets | `Enter` | Objects of the bucket (tenant login) |
| | `x` | Delete bucket (tenant login) |
| | `r` | Reload |
| | `Esc` | Back to tenants |
| Objects | `Enter` | Open folder (prefix) |
| | `Backspace` | Up one level |
| | `PgDn` / `PgUp` | Next / previous page |
| | `g` | Jump to a prefix |
| | `x` | Delete version (dialog: `v` this version only, `a` all versions of the key, then confirm with `y`) |
| | `r` | Reload (including lock information) |
| | `Esc` | Back to buckets |
| Delete bucket | Type the name + `Enter` | Start deletion (input must match the bucket name exactly) |
| | Checkbox «Governance-Retention umgehen» | Additional confirmation (`y`) |
| | `c` / `Esc` | Cancel the running deletion (with confirmation) / leave the form |
| Confirmation dialogs | `y` | Yes |
| | `n` / `Enter` / `Esc` | No |

The tenant list shows quota, total number of objects ("Objekte"), used space ("Belegt") and the
percentage of the quota. Object counts and sizes come from the grid's usage API, which
StorageGRID updates with a delay.

## S3 access: temporary keys

After the tenant login, sgbrowser creates a **temporary S3 key** for the logged-in tenant user via
the Management API (`temp_key_hours`, default expiry 8 hours). The key is deleted again when you
leave the tenant, when the application exits and in an atexit fallback. It is kept in memory
only; nothing is written to disk. Passwords are never stored.

The tenant user needs the **"Manage own S3 credentials"** permission for this. Without it
(HTTP 403), sgbrowser asks for manually created access/secret keys; these are not deleted,
since sgbrowser did not create them.

## Object Lock / Governance

- The object view shows mode, "retain until" and legal hold for each version.
- Deleting single versions and deleting buckets **without** bypass skips protected versions
  (compliance retention, active governance retention, legal hold); they are listed and the
  bucket is kept.
- When deleting a bucket, «Governance-Retention umgehen» (`BypassGovernanceRetention`) can be
  enabled after an explicit confirmation. This is irreversible and requires the S3 permission
  `s3:BypassGovernanceRetention`. Compliance retention and legal holds can never be bypassed;
  a legal hold must be released first.
- Deletion happens exclusively via S3; the Management API cannot delete objects.

## Integration tests (opt-in, against a real grid)

The regular suite (`pytest`) runs offline (httpx MockTransport, moto; moto is not part of the
bundle) and skips `integration` and `slow`. The live tests run **only against a dedicated test
tenant whose name starts with `sgbrowser-test`**. Create this tenant beforehand (enable Object
Lock if the lock tests should run) and a tenant user with "Manage own S3 credentials" and S3
permissions. The tests check via the grid API that the tenant exists and has such a name, and
otherwise abort with exit code 3 (`Integrationstests nur gegen Test-Tenant sgbrowser-test*`).
Test buckets are named `sgbrowser-test-<uuid8>`; only buckets created by the tests are deleted
(with bypass), and temporary keys are always deleted.

On the target host (in the bundle folder), set the following and then start `run-tests`:

| Variable | Meaning |
|---|---|
| `SGB_IT_ADMIN_URL` | Admin URL, e.g. `https://admin.grid.example.org` |
| `SGB_IT_S3_URL` | S3 endpoint |
| `SGB_IT_ACCOUNT_ID` | Account ID of the test tenant |
| `SGB_IT_TENANT_USER` / `SGB_IT_TENANT_PASSWORD` | Tenant user |
| `SGB_IT_GRID_USER` / `SGB_IT_GRID_PASSWORD` | Grid admin (read-only, used to check the tenant) |
| `SGB_IT_VERIFY_TLS` | Optional; `0` disables certificate verification (default `1`) |

If not all required variables are set, all tests are skipped.

Enter passwords hidden, never in plain text on the command line (shell history):

```powershell
# Windows (PowerShell 7)
$env:SGB_IT_ADMIN_URL = "https://admin.grid.example.org"   # etc.
$env:SGB_IT_GRID_PASSWORD = Read-Host -MaskInput 'Grid password'
$env:SGB_IT_TENANT_PASSWORD = Read-Host -MaskInput 'Tenant password'
.\run-tests.ps1
```

Windows PowerShell 5.1 has no `-MaskInput`; use this instead (same for `SGB_IT_TENANT_PASSWORD`):
`$env:SGB_IT_GRID_PASSWORD = [System.Net.NetworkCredential]::new('', (Read-Host -AsSecureString 'Grid password')).Password`

```sh
# Linux (bash/zsh)
export SGB_IT_ADMIN_URL=https://admin.grid.example.org     # etc.
printf 'Grid password: ';   read -rs SGB_IT_GRID_PASSWORD;   echo; export SGB_IT_GRID_PASSWORD
printf 'Tenant password: '; read -rs SGB_IT_TENANT_PASSWORD; echo; export SGB_IT_TENANT_PASSWORD
./run-tests.sh
```

In a plain POSIX `sh` without `read -s`: `stty -echo; read -r SGB_IT_GRID_PASSWORD; stty echo`.

`run-tests.*` installs pytest and pytest-asyncio from `wheels/` and runs
`pytest -o addopts="" -m integration tests/integration -v`. From the source tree:
`pytest -m integration -v`. The bundle test (`pytest -m slow`) needs internet access for
`pip download`.

Tests: API version and login, creating/deleting a temporary key, tenant list and usage,
deleting a versioned bucket (2000 objects × 2 versions; the run time is printed), deleting an
unversioned bucket across several listing pages (1500 objects), Object Lock/Governance without
and with bypass, reading retention and legal hold. The Object Lock tests are skipped if the grid
rejects Object Lock buckets.

## Manual acceptance

Acceptance needs a host with access to a grid:

1. Run `python scripts/build_bundle.py` and copy `dist/sgbrowser-bundle/` to a host with grid
   access. Run `install.ps1` or `install.sh`.
2. First run `run-tests.*` with the `SGB_IT_*` variables against the test tenant
   `sgbrowser-test…`.
3. On StorageGRID 11.9, both in PowerShell/Windows Terminal and in a Unix terminal (e.g. SSH to
   a Linux host): grid → tenant → bucket → objects → delete a single version in the test tenant;
   delete a test bucket; compare the run time with the NetApp GUI.
4. Repeat after upgrading to 12.x.

## Development

```
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"     # Linux: .venv/bin/pip
pytest                       # offline, without integration/slow
```
