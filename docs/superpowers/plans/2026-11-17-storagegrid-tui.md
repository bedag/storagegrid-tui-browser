# StorageGRID TUI-Browser Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ein tastaturbedienbares Terminal-Tool `sgbrowser`, das StorageGRID-Grids, Tenants, Buckets und Objekte anzeigt und Buckets/Objekte schnell über S3 löscht.

**Architecture:** Reine Backend-Module ohne UI-Abhängigkeit (`config`, `mgmt_api`, `credentials`, `objects`, `deleter`, `units`) plus eine Textual-App unter `sgbrowser/ui/`, die das Backend über injizierbare Factories nutzt. Blockierende Netzwerkaufrufe (httpx, boto3) laufen in Textual-Thread-Workern. Bucket-Löschen läuft streamend: Listing-Seiten werden sofort als `DeleteObjects`-Batches in einen begrenzten Thread-Pool gegeben.

**Tech Stack:** Python 3.15, textual, boto3, httpx, tomli-w; Tests: pytest, pytest-asyncio, moto, respx-frei (httpx `MockTransport`).

**Spec:** `docs/superpowers/specs/2026-11-17-storagegrid-tui-design.md`

## Global Constraints

- Zielplattform Python **3.15**; entwickelt und getestet wird lokal mit **Python 3.14** → `requires-python = ">=3.14"`. Keine Features, die erst ab 3.15 existieren.
- **Der Entwicklungsrechner hat keinen Zugriff auf die StorageGRID-Cluster.** Alle automatischen Tests laufen lokal ohne Netz (httpx `MockTransport`, moto, Fakes). Erste echte Tests macht der User auf einem Host mit Grid-Zugang, auf den er das Tool von Hand kopiert (Offline-Bundle, Task 11).
- Nur Open-Source-Bibliotheken: `textual`, `boto3`, `httpx`, `tomli-w`; Dev: `pytest`, `pytest-asyncio`, `moto[s3]`.
- Versionen pinnen: `requirements.lock` per `pip freeze` nach Installation, eingecheckt.
- Läuft in PowerShell/Windows Terminal und Unix-Terminals; vollständig per Tastatur bedienbar.
- Passwörter, Tokens, S3-Secrets nie auf Disk, nie in Logs, nie in `repr()`.
- Gelöscht wird ausschliesslich über S3 (`DeleteObjects`, `DeleteObject`, `DeleteBucket`), nie über die StorageGRID-Management-API.
- Management-API v4; beim Verbinden `GET /api/versions` prüfen; StorageGRID 11.9 und 12.x.
- `verify_tls` Default `true`; bei `false` sichtbare Warnung in der Kopfzeile.
- Grössen dezimal (Faktor 1000): B, KB, MB, GB, TB, PB.
- Objektliste: 100 Zeilen pro Seite, eine Zeile pro Version, Ordner-Navigation per `/`.
- Bucket-Löschen: Bestätigung durch Abtippen des Bucket-Namens; Bucket ist am Ende weg (kein „nur leeren“).
- Defaults: `delete_workers = 16`, `temp_key_hours = 8`, `page_size = 100`.
- Config: Windows `%APPDATA%\sgbrowser\config.toml`, sonst `$XDG_CONFIG_HOME/sgbrowser/config.toml` bzw. `~/.config/sgbrowser/config.toml`; überschreibbar per `--config`.

## Review Focus

1. **Falsches Passwort / Netzwerkfehler / Timeout beim Login** → Dialog bleibt offen mit verständlicher Meldung, kein Absturz. (Task 3, Task 7)
2. **Abgelaufener Token (HTTP 401) mitten in der Navigation** → `AuthExpiredError`, UI fordert neues Login statt Traceback. (Task 3, Task 8)
3. **Während des Löschens schreibt ein Client neue Objekte** → zweiter Listing-Durchlauf räumt Reste; schlägt `DeleteBucket` trotzdem fehl (`BucketNotEmpty`), meldet das Ergebnis es klar, kein Absturz. (Task 6)
4. **Tool wird mit offenem Tenant beendet (q, Ctrl+C, Fehler)** → temporärer S3-Key wird gelöscht und Tenant ausgeloggt. (Task 4, Task 7)
5. **Keys mit Sonderzeichen/Unicode, Keys mit abschliessendem `/`, Quota `null` oder `0`** → korrekt gruppiert bzw. „unlimited“/„–“ statt Division durch null. (Task 1, Task 5)

---

## File Structure

```
pyproject.toml                      Paket, Entry-Point sgbrowser, Abhängigkeiten
requirements.lock                   gepinnte Versionen (pip freeze)
README.md                           Installation, Config-Beispiel, Tasten
src/sgbrowser/__init__.py
src/sgbrowser/__main__.py           python -m sgbrowser
src/sgbrowser/cli.py                argparse (--config), startet App
src/sgbrowser/units.py              format_bytes, format_percent
src/sgbrowser/config.py             GridConfig, Settings, AppConfig, load/save, default_config_path
src/sgbrowser/mgmt_api.py           MgmtClient (httpx) + Datenklassen + Fehler
src/sgbrowser/credentials.py        S3Credentials, make_s3_client, TenantSession, try_create_temp_key
src/sgbrowser/objects.py            ObjectPage/VersionRow, list_page, fetch_lock_info, get_bucket_lock_config
src/sgbrowser/deleter.py            delete_bucket, delete_key_versions, DeleteProgress, DeleteResult
src/sgbrowser/ui/app.py             SgBrowserApp, Factories, Session-Verwaltung, Cleanup
src/sgbrowser/ui/modals.py          LoginModal, ConfirmModal, S3KeyModal, GridFormModal, TextPromptModal
src/sgbrowser/ui/grids.py           GridsScreen
src/sgbrowser/ui/tenants.py         TenantsScreen
src/sgbrowser/ui/buckets.py         BucketsScreen
src/sgbrowser/ui/objects_view.py    ObjectsScreen
src/sgbrowser/ui/delete_bucket.py   DeleteBucketScreen
tests/...                           pro Modul ein Testfile, UI-Tests unter tests/ui/
tests/integration/                  opt-in gegen Test-Grid
```

---

### Task 1: Projektgerüst und Einheiten-Formatierung

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `src/sgbrowser/__init__.py`, `src/sgbrowser/units.py`
- Test: `tests/test_units.py`

**Interfaces:**
- Produces: `format_bytes(n: int | None) -> str`, `format_percent(used: int, quota: int | None) -> str`

- [ ] **Step 0: Umgebung prüfen und Repo anlegen**

Run: `py -3.14 --version` → Expected: `Python 3.14.x`.
Run: `git init` im Projektverzeichnis; `.gitignore` mit `.venv/`, `__pycache__/`, `*.egg-info/`, `.pytest_cache/`, `dist/`, `build/`.
Run: `py -3.14 -m venv .venv`, dann `.venv` aktivieren.

- [ ] **Step 1: `pyproject.toml` anlegen**

Build-Backend `hatchling`, `src`-Layout, `requires-python = ">=3.14"`, Dependencies `textual`, `boto3`, `httpx`, `tomli-w`; optional-dependencies `dev = ["pytest", "pytest-asyncio", "moto[s3]"]`; `[project.scripts] sgbrowser = "sgbrowser.cli:main"`; `[tool.pytest.ini_options] asyncio_mode = "auto"`, `markers = ["integration", "slow"]`, `addopts = "-m 'not integration'"`.
Run: `pip install -e .[dev]` → ohne Fehler. Dann `pip freeze --exclude-editable > requirements.lock`.

- [ ] **Step 2: Failing tests schreiben**

```python
from sgbrowser.units import format_bytes, format_percent

def test_format_bytes():
    assert format_bytes(0) == "0 B"
    assert format_bytes(999) == "999 B"
    assert format_bytes(1000) == "1.00 KB"
    assert format_bytes(412_500_000_000) == "412.50 GB"
    assert format_bytes(7_310_000_000_000) == "7.31 TB"
    assert format_bytes(10**16) == "10.00 PB"
    assert format_bytes(None) == "unlimited"

def test_format_percent():
    assert format_percent(7_310, 10_000) == "73%"
    assert format_percent(5, None) == "–"
    assert format_percent(5, 0) == "–"
    assert format_percent(12_000, 10_000) == "120%"
```

- [ ] **Step 3: Run** `pytest tests/test_units.py -v` → FAIL (ImportError)

- [ ] **Step 4: `units.py` implementieren** — zwei Nachkommastellen ab KB, ganze Bytes darunter; Prozent gerundet auf ganze Zahl.

- [ ] **Step 5: Run** `pytest tests/test_units.py -v` → PASS

- [ ] **Step 6: Commit** `git add -A && git commit -m "feat: project scaffold and size formatting"`

---

### Task 2: Konfiguration

**Files:**
- Create: `src/sgbrowser/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces:
  ```python
  @dataclass
  class GridConfig:
      name: str
      admin_url: str
      s3_url: str
      verify_tls: bool = True
      tenant_s3_overrides: dict[str, str] = field(default_factory=dict)  # account_id -> s3_url
      def s3_url_for(self, account_id: str) -> str: ...
  @dataclass
  class Settings:
      delete_workers: int = 16
      temp_key_hours: int = 8
      page_size: int = 100
  @dataclass
  class AppConfig:
      grids: list[GridConfig]
      settings: Settings
  def default_config_path() -> Path
  def load_config(path: Path) -> AppConfig        # fehlende Datei -> leere AppConfig
  def save_config(cfg: AppConfig, path: Path) -> None  # legt Verzeichnis an
  class ConfigError(Exception)
  ```

TOML-Format:
```toml
[settings]
delete_workers = 16
temp_key_hours = 8
page_size = 100

[[grids]]
name = "prod-bern"
admin_url = "https://admin.grid-x.example.ch"
s3_url = "https://s3.grid-x.example.ch:10443"
verify_tls = true
[grids.tenant_s3_overrides]
"12345678901234567890" = "https://s3-special.example.ch"
```

- [ ] **Step 1: Failing tests**

```python
def test_roundtrip(tmp_path):
    p = tmp_path / "sub" / "config.toml"
    cfg = AppConfig(grids=[GridConfig("g1", "https://a", "https://s3", False, {"42": "https://o"})], settings=Settings())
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

def test_rejects_duplicate_grid_names(tmp_path): ...  # zwei Grids "g" -> ConfigError("duplicate")

def test_default_path_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32"); monkeypatch.setenv("APPDATA", r"C:\x")
    assert default_config_path() == Path(r"C:\x") / "sgbrowser" / "config.toml"

def test_default_path_xdg(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux"); monkeypatch.setenv("XDG_CONFIG_HOME", "/cfg")
    assert default_config_path() == Path("/cfg/sgbrowser/config.toml")
```

- [ ] **Step 2: Run** `pytest tests/test_config.py -v` → FAIL
- [ ] **Step 3: Implementieren** — Lesen mit `tomllib`, Schreiben mit `tomli_w`; Validierung: `admin_url`/`s3_url` beginnen mit `https://`, Namen eindeutig und nicht leer.
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `feat: TOML config with grid definitions`

---

### Task 3: Management-API-Client

**Files:**
- Create: `src/sgbrowser/mgmt_api.py`
- Test: `tests/test_mgmt_api.py` (httpx `MockTransport`)

**Interfaces:**
- Produces:
  ```python
  class ApiError(Exception): status: int | None; message: str
  class AuthError(ApiError)          # Login abgelehnt (401/403 auf /authorize)
  class AuthExpiredError(ApiError)   # 401 auf anderen Endpunkten
  class PermissionDeniedError(ApiError)  # 403
  class UnsupportedApiError(ApiError)    # v4 fehlt

  @dataclass(frozen=True)
  class Account: id: str; name: str; quota_bytes: int | None
  @dataclass(frozen=True)
  class BucketUsage: name: str; object_count: int; data_bytes: int
  @dataclass(frozen=True)
  class AccountUsage: calculation_time: datetime | None; object_count: int; data_bytes: int; buckets: list[BucketUsage]
  @dataclass(frozen=True)
  class S3KeyInfo: id: str; access_key: str; secret_key: str = field(repr=False)

  class MgmtClient:
      def __init__(self, base_url: str, verify_tls: bool, transport: httpx.BaseTransport | None = None, timeout: float = 30.0)
      def check_api_version(self) -> None                         # GET /api/versions, 4 in data, sonst UnsupportedApiError
      def login(self, username: str, password: str, account_id: str | None = None) -> None  # POST /api/v4/authorize
      def logout(self) -> None                                    # DELETE /api/v4/authorize, Fehler ignorieren
      def list_accounts(self) -> list[Account]                   # GET /api/v4/grid/accounts, paginiert limit=250, marker=<letzte id>, includeMarker=false
      def account_usage(self, account_id: str) -> AccountUsage   # GET /api/v4/grid/accounts/{id}/usage?includeBucketDetail=true
      def create_s3_key(self, expires: datetime) -> S3KeyInfo    # POST /api/v4/org/users/current-user/s3-access-keys {"expires": ISO-8601 UTC}
      def delete_s3_key(self, key_id: str) -> None               # DELETE /api/v4/org/users/current-user/s3-access-keys/{id}
      def close(self) -> None
  ```
  Token wird als `Authorization: Bearer <token>` gesetzt und nie in `repr`/Fehlermeldungen aufgenommen. Login-Body: `{"username", "password", "cookie": false, "csrfToken": false}` plus `"accountId"` bei Tenant-Login. Antwortdaten liegen unter `data`; Fehlermeldung aus `message.text` falls vorhanden. `httpx.TransportError`/Timeout → `ApiError(status=None, message="Verbindung fehlgeschlagen: …")`.

- [ ] **Step 1: Failing tests** — je ein Test mit `MockTransport`-Handler, der Methode, Pfad und Body prüft:
  - `test_check_version_ok` (`{"data":[3,4]}`) und `test_check_version_missing_v4` → `UnsupportedApiError`
  - `test_login_grid_sets_bearer` (Folgeaufruf hat `Authorization: Bearer tok`; Body ohne `accountId`)
  - `test_login_tenant_sends_account_id`
  - `test_login_wrong_password` (401) → `AuthError`
  - `test_connection_error` (Handler wirft `httpx.ConnectError`) → `ApiError` mit `status is None`
  - `test_list_accounts_paginates` (2 Seiten à 250 + 1 Seite mit 3 → 503 Accounts, zweiter Request hat `marker=<id250>`)
  - `test_account_quota_null_is_unlimited` (`policy.quotaObjectBytes: null` → `quota_bytes is None`)
  - `test_account_usage_parses_buckets`
  - `test_expired_token` (401 auf `/grid/accounts`) → `AuthExpiredError`
  - `test_create_s3_key` (Body `expires` endet auf `Z`, Rückgabe gemappt; `"secret" not in repr(key)`)
  - `test_create_s3_key_forbidden` (403) → `PermissionDeniedError`
  - `test_token_not_in_repr` (`"tok" not in repr(client)`)
- [ ] **Step 2: Run** `pytest tests/test_mgmt_api.py -v` → FAIL
- [ ] **Step 3: Implementieren** gemäss Interfaces.
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `feat: StorageGRID management API client`

---

### Task 4: S3-Client und Tenant-Session

**Files:**
- Create: `src/sgbrowser/credentials.py`
- Test: `tests/test_credentials.py`

**Interfaces:**
- Consumes: `MgmtClient`, `S3KeyInfo`, `PermissionDeniedError` (Task 3); `GridConfig`, `Settings` (Task 2)
- Produces:
  ```python
  @dataclass(frozen=True)
  class S3Credentials: access_key: str; secret_key: str = field(repr=False)
  def make_s3_client(endpoint_url: str, creds: S3Credentials, verify_tls: bool, max_pool: int) -> "S3Client"
      # boto3 client "s3", region "us-east-1", Config(s3={"addressing_style": "path"}, max_pool_connections=max_pool, retries={"max_attempts": 5, "mode": "standard"})
  def try_create_temp_key(mgmt: MgmtClient, hours: int, now: datetime | None = None) -> tuple[S3Credentials, str] | None
      # (creds, key_id) oder None bei PermissionDeniedError; andere ApiError werden weitergereicht
  class TenantSession:
      def __init__(self, account_id: str, mgmt: MgmtClient, creds: S3Credentials, temp_key_id: str | None, s3: S3Client)
      account_id: str; mgmt: MgmtClient; s3: S3Client
      def close(self) -> None   # idempotent: delete_s3_key(temp_key_id) falls gesetzt, dann mgmt.logout(), mgmt.close(); Fehler werden geschluckt
  ```

- [ ] **Step 1: Failing tests** (mit einem Fake-`MgmtClient`):
  - `test_temp_key_created_with_expiry`: `now=2026-11-17T10:00Z`, hours=8 → Fake erhält `expires=2026-11-17T18:00Z`; Rückgabe `(S3Credentials("AK","SK"), "id1")`
  - `test_temp_key_permission_denied_returns_none`
  - `test_close_deletes_temp_key_and_logs_out` (Fake zeichnet `delete_s3_key("id1")`, `logout()` auf)
  - `test_close_manual_keys_does_not_delete_key` (`temp_key_id=None`)
  - `test_close_is_idempotent_and_swallows_errors` (Fake wirft beim Löschen; zweites `close()` ruft nichts mehr)
  - `test_secret_not_in_repr`
  - `test_make_s3_client_path_style` (`client.meta.config.s3["addressing_style"] == "path"`, `client.meta.endpoint_url` stimmt)
- [ ] **Step 2: Run** → FAIL
- [ ] **Step 3: Implementieren**
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `feat: S3 client factory and tenant session with temp keys`

---

### Task 5: Objekt-Listing und Lock-Infos

**Files:**
- Create: `src/sgbrowser/objects.py`
- Test: `tests/test_objects.py` (moto `mock_aws`)

**Interfaces:**
- Produces:
  ```python
  @dataclass(frozen=True)
  class VersionRow:
      key: str; version_id: str; is_latest: bool; is_delete_marker: bool
      size: int | None; last_modified: datetime
      lock_mode: str | None = None; retain_until: datetime | None = None; legal_hold: bool | None = None
  @dataclass(frozen=True)
  class PageCursor: key_marker: str | None = None; version_id_marker: str | None = None
  @dataclass(frozen=True)
  class ObjectPage:
      folders: list[str]           # volle Präfixe, z. B. "logs/2026/"
      rows: list[VersionRow]       # sortiert: Key aufsteigend, je Key neueste Version zuerst
      next_cursor: PageCursor | None   # None = letzte Seite
  @dataclass(frozen=True)
  class BucketLockConfig: enabled: bool; default_mode: str | None; default_days: int | None; default_years: int | None
  def list_page(s3, bucket: str, prefix: str, cursor: PageCursor, page_size: int) -> ObjectPage
      # ListObjectVersions(Prefix=prefix, Delimiter="/", MaxKeys=page_size, KeyMarker/VersionIdMarker aus cursor); Versions + DeleteMarkers zusammenführen
  def get_bucket_lock_config(s3, bucket: str) -> BucketLockConfig    # ObjectLockConfigurationNotFoundError -> enabled=False
  def get_versioning_status(s3, bucket: str) -> str                  # "Enabled" | "Suspended" | "Off"
  def fetch_lock_info(s3, bucket: str, rows: list[VersionRow], workers: int = 8) -> list[VersionRow]
      # parallel GetObjectRetention + GetObjectLegalHold pro Nicht-Delete-Marker-Zeile; "nicht konfiguriert"-Fehler -> None; Reihenfolge bleibt
  ```
  Das UI hält einen Stack von `PageCursor` für PgUp (Task 9); dieses Modul ist zustandslos.

- [ ] **Step 1: Failing tests** (Bucket mit Versioning, moto):
  - `test_folders_and_rows_at_root`: Keys `a.txt`, `logs/x`, `logs/y`, `z/` → `folders == ["logs/", "z/"]`, rows nur `a.txt`
  - `test_versions_grouped_newest_first`: `a.txt` 3× geschrieben + gelöscht → 4 Zeilen, erste ist Delete-Marker mit `is_latest`, dann Versionen absteigend nach Zeit
  - `test_paging`: 250 Keys, `page_size=100` → drei Seiten (100/100/50), letzte `next_cursor is None`, keine Doppelten über alle Seiten
  - `test_prefix_listing`: `prefix="logs/"` → rows `logs/x`, `logs/y`
  - `test_unicode_key`: Key `"ordner/äöü €.txt"` erscheint unverändert
  - `test_lock_config_absent` → `enabled is False`
  - `test_lock_config_present` (Bucket mit `ObjectLockEnabledForBucket=True`, Default GOVERNANCE 1 Tag) → `enabled`, `default_mode == "GOVERNANCE"`, `default_days == 1`
  - `test_fetch_lock_info`: ein Objekt mit COMPLIANCE-Retention + Legal Hold ON, eines ohne → Felder gesetzt bzw. `None`; Delete-Marker unverändert
- [ ] **Step 2: Run** → FAIL
- [ ] **Step 3: Implementieren**
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `feat: paged version listing with folders and lock info`

---

### Task 6: Lösch-Engine

**Files:**
- Create: `src/sgbrowser/deleter.py`
- Test: `tests/test_deleter.py` (moto für Normalfälle, `FakeS3` für Fehlerfälle)

**Interfaces:**
- Produces:
  ```python
  @dataclass(frozen=True)
  class SkippedObject: key: str; version_id: str | None; code: str; message: str
  @dataclass(frozen=True)
  class DeleteProgress: listed: int; deleted: int; errors: int; elapsed_s: float
  @dataclass
  class DeleteResult:
      deleted: int; skipped: list[SkippedObject]; bucket_deleted: bool
      cancelled: bool; bucket_error: str | None
  def delete_bucket(s3, bucket: str, *, workers: int, bypass_governance: bool,
                    cancel: threading.Event, on_progress: Callable[[DeleteProgress], None],
                    max_passes: int = 3) -> DeleteResult
  def delete_key_versions(s3, bucket: str, key: str, version_ids: list[str] | None, *,
                          bypass_governance: bool) -> DeleteResult
      # version_ids=None: alle Versionen + Delete-Marker genau dieses Keys (Prefix=key, exakte Gleichheit filtern); bucket_deleted=False
  ```

Algorithmus `delete_bucket` (vom Spec nicht vollständig bestimmt, daher hier festgelegt):
```
for pass in 1..max_passes:
    submitted_this_pass = 0
    for page in ListObjectVersions-Paginator(MaxKeys=1000):    # Versions + DeleteMarkers
        if cancel.is_set(): break
        batch = [(key, vid) for items if (key, vid) not in skipped_set]
        if batch: semaphore.acquire()  # Semaphore(workers * 2) begrenzt Speicher
                  pool.submit(delete_batch, batch)  -> release in finally
        submitted_this_pass += len(batch)
    wait for all futures of this pass
    if cancel.is_set() or submitted_this_pass == 0: break
if not cancel and not skipped: DeleteBucket; ClientError -> bucket_error = Code (z. B. "BucketNotEmpty")
delete_batch: DeleteObjects(Delete={"Objects": [...], "Quiet": True}, BypassGovernanceRetention=bypass_governance nur wenn True)
              Errors-Einträge -> SkippedObject; ganze Batch-Exception -> jedes Objekt als SkippedObject(code=Fehlercode)
on_progress wird nach jedem Batch aufgerufen (thread-safe Zähler mit Lock)
```

- [ ] **Step 1: Failing tests**
  - `test_deletes_all_versions_and_bucket` (moto, versioniert, 2500 Keys mit je 2 Versionen + 10 Delete-Markern) → `deleted == 5010`, `bucket_deleted`, `head_bucket` wirft 404
  - `test_unversioned_bucket` (moto, 30 Objekte) → Bucket weg
  - `test_progress_reported` → letzter `DeleteProgress.deleted == total`, Werte monoton steigend
  - `test_locked_objects_skipped_bucket_kept` (`FakeS3`: `delete_objects` liefert für Key `locked` `Errors=[{"Code":"AccessDenied"}]`) → `skipped` enthält `locked`, `bucket_deleted is False`, `delete_bucket` nie aufgerufen, Key in Pass 2 nicht erneut gesendet
  - `test_bypass_governance_flag_passed` (`FakeS3` prüft `BypassGovernanceRetention is True`) und `test_no_bypass_flag_by_default` (Parameter fehlt)
  - `test_cancel_stops_submitting` (`FakeS3` mit 50 Seiten, `cancel.set()` nach dem ersten Progress) → `cancelled`, deutlich weniger als 50 `delete_objects`-Aufrufe, `bucket_deleted is False`
  - `test_new_objects_during_delete_cleaned_in_second_pass` (`FakeS3` liefert im ersten Durchlauf Seite A, im zweiten Seite B, im dritten nichts) → beide gelöscht, Bucket weg
  - `test_bucket_not_empty_reported` (`FakeS3.delete_bucket` wirft `BucketNotEmpty`) → `bucket_error == "BucketNotEmpty"`, keine Exception
  - `test_delete_key_versions_single` / `test_delete_key_versions_all_exact_key` (moto: Keys `a` und `ab`; alle Versionen von `a` gelöscht, `ab` bleibt)
- [ ] **Step 2: Run** → FAIL
- [ ] **Step 3: Implementieren**
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `feat: streaming parallel S3 delete engine`

---

### Task 7: App-Gerüst, Grid-Verwaltung, Login, Cleanup

**Files:**
- Create: `src/sgbrowser/cli.py`, `src/sgbrowser/__main__.py`, `src/sgbrowser/ui/__init__.py`, `src/sgbrowser/ui/app.py`, `src/sgbrowser/ui/modals.py`, `src/sgbrowser/ui/grids.py`
- Test: `tests/ui/test_app_grids.py` (Textual `App.run_test()` + Pilot)

**Interfaces:**
- Consumes: Tasks 2–4
- Produces:
  ```python
  MgmtFactory = Callable[[str, bool], MgmtClient]                       # (base_url, verify_tls)
  S3Factory = Callable[[str, S3Credentials, bool, int], S3Client]       # wie make_s3_client
  class SgBrowserApp(App):
      def __init__(self, config: AppConfig, config_path: Path, mgmt_factory: MgmtFactory = MgmtClient, s3_factory: S3Factory = make_s3_client)
      config: AppConfig
      grid: GridConfig | None; grid_mgmt: MgmtClient | None
      tenant_sessions: dict[str, TenantSession]      # account_id -> Session
      def close_tenant(self, account_id: str) -> None
      def close_grid(self) -> None                   # schliesst alle Tenants, logout Grid
      # on_unmount ruft close_grid(); cli.main installiert zusätzlich atexit-Fallback
  class LoginModal(ModalScreen[tuple[str, str] | None])       # title: str; Passwortfeld password=True; Esc -> None
  class ConfirmModal(ModalScreen[bool])                       # text: str; y/n, Enter=Nein als Default
  class TextPromptModal(ModalScreen[str | None])              # label, placeholder
  class S3KeyModal(ModalScreen[S3Credentials | None])
  class GridFormModal(ModalScreen[GridConfig | None])         # existing: GridConfig | None
  class GridsScreen(Screen)
  ```
  Kopfzeile (Textual `Header` + eigene `Static#tls-warning`): bei `grid.verify_tls is False` Text `⚠ TLS-Prüfung deaktiviert`; zusätzlich beim Verbinden eine `notify(..., severity="warning")`. Footer zeigt Bindings.
  GridsScreen-Tasten: `enter` verbinden, `a` neu, `e` bearbeiten, `d` löschen (ConfirmModal), `q` beenden.
  Verbinden: `LoginModal` → Worker (`thread=True`): `check_api_version`, `login` → `TenantsScreen` pushen. Bei `ApiError`: Meldung im LoginModal anzeigen und Modal erneut öffnen (Passwort leer).

- [ ] **Step 1: Failing tests** (Fake-`MgmtClient` per Factory):
  - `test_lists_grids_from_config`
  - `test_add_grid_saves_config` (a → Formular ausfüllen → Datei enthält neuen Grid)
  - `test_delete_grid_requires_confirm` (d → n → Grid bleibt; d → y → weg)
  - `test_login_wrong_password_shows_error` (Fake wirft `AuthError`) → Fehlermeldung sichtbar, App läuft, kein Screen-Wechsel
  - `test_login_success_pushes_tenants_screen`
  - `test_tls_warning_shown` (Grid mit `verify_tls=False`)
  - `test_quit_closes_tenant_sessions` (App mit einer eingesetzten Fake-`TenantSession` → nach `q` wurde `close()` aufgerufen)
  - `test_password_not_persisted` (nach Login enthält die Config-Datei das Passwort nicht)
- [ ] **Step 2: Run** `pytest tests/ui/test_app_grids.py -v` → FAIL
- [ ] **Step 3: Implementieren**; `cli.main(argv=None)`: `--config PATH`, lädt Config (bei `ConfigError` Meldung auf stderr, Exit 2), startet App.
- [ ] **Step 4: Run** → PASS; zusätzlich manuell `python -m sgbrowser --config .\tmp.toml` starten, Grid anlegen, mit `q` beenden.
- [ ] **Step 5: Commit** `feat: app shell with grid management and login`

---

### Task 8: Tenants- und Buckets-Ansicht

**Files:**
- Create: `src/sgbrowser/ui/tenants.py`, `src/sgbrowser/ui/buckets.py`
- Modify: `src/sgbrowser/ui/app.py` (Methode `ensure_tenant_session`)
- Test: `tests/ui/test_tenants_buckets.py`

**Interfaces:**
- Consumes: `Account`, `AccountUsage`, `format_bytes`, `format_percent`, `try_create_temp_key`, `TenantSession`, Modals
- Produces:
  ```python
  class TenantsScreen(Screen)    # Spalten: Name, Account-ID, Quota, Belegt, %; Tasten: enter, / (Filter), s (Sortierung zyklisch Name→Belegt↓→%↓), r, escape (zurück + close_grid)
  class BucketsScreen(Screen)    # __init__(account: Account); Spalten: Name, Objekte, Grösse; Kopf: "Stand: <calculation_time>"; Tasten: enter (Objekte), x (Bucket löschen), r, escape (zurück + close_tenant)
  # in SgBrowserApp:
  async def ensure_tenant_session(self, account: Account) -> TenantSession | None
      # existiert -> zurückgeben; sonst LoginModal("Tenant <name>") -> mgmt_factory + login(account_id) -> try_create_temp_key -> bei None S3KeyModal -> s3_factory(grid.s3_url_for(id), ...); Abbruch -> None
  ```
  Belegung pro Tenant: `account_usage` für alle Tenants parallel in einem Worker (max. 8 gleichzeitig); Tabelle erscheint sofort mit Namen, Belegung füllt sich nach.
  `AuthExpiredError` in jedem Worker → Meldung „Sitzung abgelaufen“ + `LoginModal` für das Grid, danach Aktion wiederholen.

- [ ] **Step 1: Failing tests**
  - `test_tenants_show_quota_and_usage` (Quota `None` → `unlimited`, `–`; 10 TB/7.31 TB → `73%`)
  - `test_filter_tenants` (`/` + „fin“ → nur passende Zeilen)
  - `test_sort_cycle`
  - `test_expired_token_prompts_relogin` (Fake wirft beim ersten `list_accounts` `AuthExpiredError`)
  - `test_buckets_from_usage_without_tenant_login` (kein Tenant-Login-Aufruf beim Öffnen)
  - `test_tenant_session_temp_key_path` (Enter auf Bucket → LoginModal → Fake erstellt Key → S3KeyModal erscheint nicht)
  - `test_tenant_session_manual_key_fallback` (Fake `create_s3_key` wirft `PermissionDeniedError` → S3KeyModal erscheint)
  - `test_tenant_s3_override_used` (Override-URL geht an `s3_factory`)
  - `test_leaving_buckets_closes_tenant` (Escape → `TenantSession.close()` aufgerufen)
- [ ] **Step 2: Run** → FAIL
- [ ] **Step 3: Implementieren**
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `feat: tenant and bucket views`

---

### Task 9: Objekt-Ansicht und Einzel-Löschen

**Files:**
- Create: `src/sgbrowser/ui/objects_view.py`
- Test: `tests/ui/test_objects_view.py` (moto-S3 über `s3_factory`)

**Interfaces:**
- Consumes: `list_page`, `PageCursor`, `get_bucket_lock_config`, `fetch_lock_info`, `delete_key_versions`, Modals
- Produces:
  ```python
  class ObjectsScreen(Screen)   # __init__(session: TenantSession, bucket: str)
  ```
  Kopf: Bucket, aktuelles Präfix, Object-Lock an/aus (+ Default-Modus), Seite N.
  Zeilen: zuerst Ordner (`📁 name/`) nur auf Seite 1 des Präfixes, dann Versionen; Spalten Key (relativ zum Präfix), Version-ID (gekürzt auf 12 Zeichen), latest (`●`), DM, Grösse, Last-Modified (lokale Zeit, `YYYY-MM-DD HH:MM`), Lock, Retain-Until, Legal Hold.
  Tasten: `enter` auf Ordner → Präfix rein; `backspace` → Ebene hoch; `pagedown` → `next_cursor` laden, aktuellen Cursor auf Stack; `pageup` → Stack pop; `g` → `TextPromptModal` „Springe zu Präfix“; `x` → Löschen der markierten Zeile; `r` neu laden; `escape` zurück.
  Lock-Infos nur, wenn Bucket-Lock aktiv: nach dem Laden der Seite `fetch_lock_info` im Worker, Tabelle danach aktualisieren.
  `x`: Auswahl-Modal „Nur diese Version“ / „Alle Versionen dieses Keys“ / Abbrechen → `ConfirmModal` mit Key, Anzahl Versionen, Lock-Status → `delete_key_versions` (Bypass-Option nur im Bucket-Löschen, hier `False`) → Ergebnis-Notification, Seite neu laden. Übersprungene Versionen werden mit Code angezeigt.

- [ ] **Step 1: Failing tests**
  - `test_shows_folders_then_rows`
  - `test_enter_folder_and_backspace`
  - `test_pagedown_pageup_roundtrip` (250 Keys: Seite 3 hat 50 Zeilen, zweimal PgUp → wieder Seite 1 mit identischem ersten Key)
  - `test_jump_to_prefix`
  - `test_lock_columns_filled_when_bucket_locked`
  - `test_delete_single_version_requires_confirm` (n → Version existiert; y → weg)
  - `test_delete_all_versions_of_key`
- [ ] **Step 2: Run** → FAIL
- [ ] **Step 3: Implementieren**
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `feat: object browser with paging and single delete`

---

### Task 10: Bucket-Löschen mit Bestätigung und Fortschritt

**Files:**
- Create: `src/sgbrowser/ui/delete_bucket.py`
- Modify: `src/sgbrowser/ui/buckets.py` (Taste `x` öffnet Screen nach `ensure_tenant_session`)
- Test: `tests/ui/test_delete_bucket.py`

**Interfaces:**
- Consumes: `delete_bucket`, `DeleteProgress`, `DeleteResult`, `get_versioning_status`, `get_bucket_lock_config`, `BucketUsage`, `AccountUsage.calculation_time`, `Settings.delete_workers`
- Produces: `class DeleteBucketScreen(Screen)`  # `__init__(session: TenantSession, usage: BucketUsage, calculation_time: datetime | None, workers: int)`

Ablauf:
1. Zusammenfassung: Bucket, ca. Objekte, ca. Grösse, „Stand: …“, Versioning-Status, Object-Lock (Modus/Default-Retention). Fester Text: `Gesperrte Objekte werden übersprungen und am Ende aufgelistet.`
2. Checkbox „Governance-Retention umgehen“ (Default aus). Aktiviert → sofort `ConfirmModal` „Governance-geschützte Objekte werden unwiderruflich gelöscht. Fortfahren?“; Nein setzt Checkbox zurück.
3. Eingabefeld „Zum Bestätigen Bucket-Namen eintippen“; Button/Enter „Löschen“ nur aktiv, wenn Eingabe exakt dem Namen entspricht.
4. Fortschritt (Worker `thread=True`, `on_progress` via `app.call_from_thread`): gelöscht, gelistet, Fehler, Rate Obj/s, verstrichene Zeit, `ProgressBar` gegen die ungefähre Zahl (nicht über 100 % hinaus).
5. `escape`/`c` während des Laufs → `ConfirmModal` „Abbrechen?“ → `cancel.set()`; Screen zeigt „Breche ab, laufende Batches werden fertig gestellt…“.
6. Ergebnis: Bucket gelöscht ✔, oder Grund (abgebrochen / N übersprungen / `bucket_error`) und Tabelle der übersprungenen Objekte (Key, Version, Code), max. 1000 Zeilen + „… und N weitere“. `escape` zurück zur Bucket-Liste, die neu lädt.
Während des Laufs ist `escape` nicht „zurück“, sondern Abbrechen; App-Quit fragt nach und setzt `cancel` vor dem Beenden.

- [ ] **Step 1: Failing tests** (moto-Bucket mit 300 Objekten)
  - `test_delete_button_disabled_until_exact_name` (`"mybucke"` → disabled; `"mybucket"` → enabled; `"MYBUCKET"` → disabled)
  - `test_full_delete_shows_success` (Bucket danach nicht mehr vorhanden)
  - `test_governance_checkbox_requires_second_confirm` (Nein → Checkbox wieder aus)
  - `test_cancel_during_delete` (Fake-S3 mit langsamem `delete_objects`; Abbrechen → Ergebnis „abgebrochen“, Bucket existiert)
  - `test_skipped_objects_listed` (Fake-S3 mit `AccessDenied` für 2 Keys)
- [ ] **Step 2: Run** → FAIL
- [ ] **Step 3: Implementieren**
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `feat: bucket delete screen with confirmation and progress`

---

### Task 11: Offline-Bundle, Integrationstests (opt-in), README, Abnahme

**Files:**
- Create: `scripts/build_bundle.py`, `tests/test_build_bundle.py`, `tests/integration/conftest.py`, `tests/integration/test_live_grid.py`, `README.md`
- Modify: `src/sgbrowser/cli.py` (`--version`)

**Interfaces:**
- Consumes: alle Backend-Module
- Produces: `python scripts/build_bundle.py [--out dist/sgbrowser-bundle]` erzeugt einen kopierbaren Ordner:
  ```
  dist/sgbrowser-bundle/
    wheels/            sgbrowser-<ver>-py3-none-any.whl + alle Abhängigkeiten als Wheels
    install.ps1        py -m venv .venv; .venv\Scripts\pip install --no-index --find-links wheels sgbrowser
    install.sh         python3 -m venv .venv; .venv/bin/pip install --no-index --find-links wheels sgbrowser
    run-tests.ps1/.sh  installiert zusätzlich pytest+moto aus wheels und führt die Integrationstests aus
    tests/integration/ Kopie der Integrationstests
    README.md
  ```
  Umsetzung: `pip wheel . -w wheels` plus `pip download pytest pytest-asyncio moto[s3] --only-binary=:all: -d wheels`. Alle Abhängigkeiten sind reines Python, das Bundle funktioniert also unter Windows und Linux und ohne Internet auf dem Zielhost. Das Skript bricht ab, wenn ein Wheel plattformspezifisch ist (Dateiname nicht `*-none-any.whl`), und nennt das Paket.

- [ ] **Step 0: Bundle-Test schreiben und umsetzen**
  - `test_bundle_installs_offline` (markiert `slow`): Skript in `tmp_path` ausführen → nur `*-none-any.whl` in `wheels/`; frisches venv, `pip install --no-index --find-links wheels sgbrowser` → Exit 0; `sgbrowser --version` gibt die Paketversion aus.
  - Run: `pytest tests/test_build_bundle.py -v` → FAIL, dann `scripts/build_bundle.py` + `--version` implementieren → PASS.

Umgebungsvariablen (nur wenn alle gesetzt, sonst `pytest.skip`): `SGB_IT_ADMIN_URL`, `SGB_IT_S3_URL`, `SGB_IT_ACCOUNT_ID`, `SGB_IT_TENANT_USER`, `SGB_IT_TENANT_PASSWORD`, `SGB_IT_GRID_USER`, `SGB_IT_GRID_PASSWORD`.
Schutz in `conftest.py`: Fixture prüft, dass `SGB_IT_ACCOUNT_ID` per Grid-API existiert **und** der Tenant-Name mit `sgbrowser-test` beginnt; sonst `pytest.exit("Integrationstests nur gegen Test-Tenant sgbrowser-test*", returncode=3)`. Alle Test-Buckets heissen `sgbrowser-test-<uuid8>`; Tests löschen nur Buckets mit diesem Präfix.

- [ ] **Step 1: Tests schreiben** (Marker `integration`):
  - `test_api_version_and_login`
  - `test_temp_key_create_and_delete` (Key danach nicht mehr in `GET /org/users/current-user/s3-access-keys`)
  - `test_list_accounts_and_usage`
  - `test_delete_versioned_bucket_end_to_end` (Bucket mit Versioning, 2000 Objekte × 2 Versionen anlegen → `delete_bucket` → weg; Laufzeit ausgeben)
  - `test_object_lock_governance_skip_and_bypass` (Bucket mit Object-Lock, Default GOVERNANCE 1 Tag: ohne Bypass → übersprungen, Bucket bleibt; mit Bypass → weg). Benötigt Object-Lock im Grid aktiviert; sonst skip.
- [ ] **Step 2: Run** `pytest -m integration -v` ohne Variablen → alle `SKIPPED`
- [ ] **Step 3: README** — Installation (`pipx install .` bzw. `pip install .`), Config-Beispiel (TOML aus Task 2), Tastenübersicht pro Ansicht, Hinweis zu benötigter Tenant-Berechtigung „Manage own S3 credentials“, Hinweis zu Integrationstests und Test-Tenant.
- [ ] **Step 4: Gesamte Suite** `pytest -v` → alle PASS (Integration übersprungen)
- [ ] **Step 5: Manuelle Abnahme** (durch den User, da der Entwicklungsrechner keinen Grid-Zugang hat): `python scripts/build_bundle.py` lokal ausführen, `dist/sgbrowser-bundle/` auf den Host mit Grid-Zugang kopieren, `install.*` ausführen; zuerst `run-tests.*` mit den `SGB_IT_*`-Variablen gegen den Test-Tenant. Dann auf 11.9 in PowerShell/Windows Terminal und in einem Unix-Terminal (z. B. SSH auf Linux-Host) je einmal Grid → Tenant → Bucket → Objekte → Einzel-Löschen in Test-Tenant; Bucket-Löschen eines Test-Buckets; Laufzeit mit dem NetApp-GUI vergleichen. Nach dem Update auf 12.x wiederholen.
- [ ] **Step 6: Commit** `feat: offline bundle; test: opt-in live grid tests; docs: README`
