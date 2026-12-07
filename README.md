# sgbrowser

Tastaturgesteuerte Terminal-UI (Textual) für NetApp StorageGRID: Grid → Tenant → Bucket → Objekte,
mit Einzel-Löschen von Objektversionen und schnellem, paralleltem Löschen ganzer Buckets
(inkl. aller Versionen und Delete Markers) über S3. Die Management-API (v4) wird nur für
Login, Tenant-Liste/-Usage und temporäre S3-Keys verwendet.

Voraussetzungen: Python >= 3.14, Netzwerkzugang zu Admin-Node (Management-API, HTTPS) und
S3-Endpunkt (HTTPS). Getestet gegen StorageGRID 11.9 (API v4); nach Updates auf 12.x die
Abnahme wiederholen.

## Installation

### Offline-Bundle (Zielhost ohne Internet)

Auf einem Rechner mit Internet:

```
python scripts/build_bundle.py            # erzeugt dist/sgbrowser-bundle/
```

`dist/sgbrowser-bundle/` auf den Zielhost kopieren und dort ausführen:

| Windows (PowerShell)  | Linux                |
|-----------------------|----------------------|
| `.\install.ps1`       | `./install.sh`       |

Das legt `.venv` an (Python >= 3.14, sucht zuerst `py -3.14` bzw. `python3.14`) und installiert offline aus `wheels/`
(`--no-index --find-links wheels`). Start danach mit `.venv\Scripts\sgbrowser.exe` bzw.
`.venv/bin/sgbrowser`. sgbrowser und alle Laufzeit-Abhängigkeiten sind reines Python
(`*-none-any.whl`), das Bundle läuft daher auf Windows und Linux. Auch die
Testabhängigkeiten (pytest, pytest-asyncio) sind reines Python; das Bundle enthält ausschliesslich
`*-none-any.whl` (der Build bricht sonst ab und nennt das Paket).

### pipx / pip

```
pipx install .          # oder: pip install .
sgbrowser --version
```

## Konfiguration

Pfad: Windows `%APPDATA%\sgbrowser\config.toml`, sonst `$XDG_CONFIG_HOME/sgbrowser/config.toml`
bzw. `~/.config/sgbrowser/config.toml`; abweichend per `sgbrowser --config <datei>`.
Grids lassen sich auch in der UI anlegen (`a`) und werden dann in diese Datei geschrieben.
Alle URLs müssen mit `https://` beginnen.

```toml
[settings]
delete_workers = 16     # parallele DeleteObjects-Batches beim Bucket-Löschen
temp_key_hours = 8      # Gültigkeit der temporären S3-Keys
page_size = 100         # Zeilen pro Seite in der Objektansicht

[[grids]]
name = "prod"
admin_url = "https://admin.grid.example.org"
s3_url = "https://s3.grid.example.org:8082"
verify_tls = true       # false nur für Tests mit selbstsigniertem Zertifikat (die UI warnt)

[grids.tenant_s3_overrides]   # optional: abweichender S3-Endpunkt pro Tenant (Account-ID)
"12345678901234567890" = "https://s3-other.grid.example.org:8082"
```

**Proxy:** `sgbrowser` verbindet sich immer direkt mit Admin-Interface und S3-Endpunkt.
Proxy-Variablen der Umgebung (`HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY`) werden bewusst
ignoriert, weil ein Firmen-Proxy interne Grid-Adressen typischerweise ablehnt
(Meldung „Verbindung fehlgeschlagen: 500 Internal Server Error“).

## Bedienung und Tastenübersicht

Ablauf: Grid wählen und mit Grid-Admin-Login verbinden → Tenant wählen → Bucket öffnen
(beim ersten Öffnen oder Löschen eines Buckets Tenant-Login) → Objekte. Dialoge: Eingabefelder mit Enter weiterschalten / bestätigen, `Esc` bricht ab.
Beenden: `q` in der Grid-Liste, jederzeit `Ctrl+Q`.

| Ansicht | Taste | Aktion |
|---|---|---|
| Grids | `Enter` | Verbinden (Grid-Login) |
| | `a` / `e` / `d` | Grid hinzufügen / bearbeiten / löschen |
| | `q` | Beenden |
| Tenants | `Enter` | Tenant öffnen → Buckets |
| | `/` | Filter (Name oder Account-ID, leer = alle) |
| | `s` | Sortierung umschalten |
| | `r` | Neu laden |
| | `Esc` | Zurück (Grid-Verbindung wird geschlossen) |
| Buckets | `Enter` | Objekte des Buckets (Tenant-Login) |
| | `x` | Bucket löschen (Tenant-Login) |
| | `r` | Neu laden |
| | `Esc` | Zurück zu den Tenants |
| Objekte | `Enter` | In Ordner (Präfix) wechseln |
| | `Backspace` | Eine Ebene hoch |
| | `PgDn` / `PgUp` | Nächste / vorige Seite |
| | `g` | Zu einem Präfix springen |
| | `x` | Version löschen (Dialog: `v` nur diese Version, `a` alle Versionen des Keys, anschliessend `y` bestätigen) |
| | `r` | Neu laden (auch Lock-Infos) |
| | `Esc` | Zurück zu den Buckets |
| Bucket löschen | Name eintippen + `Enter` | Löschen starten (Eingabe muss exakt dem Bucket-Namen entsprechen) |
| | Checkbox «Governance-Retention umgehen» | Zusätzliche Rückfrage (`y`) |
| | `c` / `Esc` | Laufenden Löschvorgang abbrechen (mit Rückfrage) / Formular verlassen |
| Bestätigungsdialoge | `y` | Ja |
| | `n` / `Enter` / `Esc` | Nein |

## S3-Zugriff: temporäre Keys

Nach dem Tenant-Login legt sgbrowser über die Management-API einen **temporären S3-Key** für den
angemeldeten Tenant-User an (`temp_key_hours`, Standard 8 Stunden Ablauf). Der Key wird beim
Verlassen des Tenants, beim Beenden der Anwendung und im atexit-Fallback wieder gelöscht und ist
nur im Speicher; nichts davon wird auf Platte geschrieben. Passwörter werden nicht gespeichert.

Der Tenant-User braucht dafür die Berechtigung **„Manage own S3 credentials“**. Fehlt sie
(HTTP 403), fragt sgbrowser nach manuell erzeugten Access-/Secret-Keys; diese werden nicht
gelöscht, da sie nicht von sgbrowser stammen.

## Object Lock / Governance

- Die Objektansicht zeigt Modus, „Retain until“ und Legal Hold pro Version.
- Einzel-Löschen und Bucket-Löschen **ohne** Bypass überspringen geschützte Versionen
  (Compliance-Retention, aktive Governance-Retention, Legal Hold); sie werden aufgelistet und der
  Bucket bleibt bestehen.
- Beim Bucket-Löschen kann «Governance-Retention umgehen» (`BypassGovernanceRetention`) nach
  expliziter Bestätigung aktiviert werden. Das ist unwiderruflich und setzt das S3-Recht
  `s3:BypassGovernanceRetention` voraus. Compliance-Retention und Legal Hold lassen sich nie
  umgehen; Legal Hold muss vorher aufgehoben werden.
- Gelöscht wird ausschliesslich über S3; die Management-API kann keine Objekte löschen.

## Integrationstests (opt-in, gegen ein echtes Grid)

Die normale Suite (`pytest`) läuft offline (httpx-MockTransport, moto; moto ist nicht Teil des Bundles) und überspringt
`integration` und `slow`. Die Live-Tests laufen **nur gegen einen dedizierten Test-Tenant, dessen
Name mit `sgbrowser-test` beginnt**. Legen Sie diesen Tenant vorab an (Object Lock aktivieren,
wenn die Lock-Tests laufen sollen) und einen Tenant-User mit „Manage own S3 credentials“ und S3-Rechten.
Der Test prüft per Grid-API Existenz und Namen des Tenants und bricht sonst mit Exit-Code 3 ab
(`Integrationstests nur gegen Test-Tenant sgbrowser-test*`). Test-Buckets heissen
`sgbrowser-test-<uuid8>`; es werden nur selbst angelegte Buckets (mit Bypass) gelöscht, temporäre
Keys immer.

Auf dem Zielhost (im Bundle-Ordner) setzen, dann `run-tests` starten:

| Variable | Bedeutung |
|---|---|
| `SGB_IT_ADMIN_URL` | Admin-URL, z. B. `https://admin.grid.example.org` |
| `SGB_IT_S3_URL` | S3-Endpunkt |
| `SGB_IT_ACCOUNT_ID` | Account-ID des Test-Tenants |
| `SGB_IT_TENANT_USER` / `SGB_IT_TENANT_PASSWORD` | Tenant-User |
| `SGB_IT_GRID_USER` / `SGB_IT_GRID_PASSWORD` | Grid-Admin (nur lesend, für die Tenant-Prüfung) |
| `SGB_IT_VERIFY_TLS` | optional; `0` deaktiviert die Zertifikatsprüfung (Standard `1`) |

Sind nicht alle Pflichtvariablen gesetzt, werden alle Tests übersprungen.

Passwörter verdeckt eingeben, nie im Klartext auf der Kommandozeile (Shell-History):

```powershell
# Windows (PowerShell 7)
$env:SGB_IT_ADMIN_URL = "https://admin.grid.example.org"   # usw.
$env:SGB_IT_GRID_PASSWORD = Read-Host -MaskInput 'Grid-Passwort'
$env:SGB_IT_TENANT_PASSWORD = Read-Host -MaskInput 'Tenant-Passwort'
.\run-tests.ps1
```

Windows PowerShell 5.1 kennt `-MaskInput` nicht; dort (analog für `SGB_IT_TENANT_PASSWORD`):
`$env:SGB_IT_GRID_PASSWORD = [System.Net.NetworkCredential]::new('', (Read-Host -AsSecureString 'Grid-Passwort')).Password`

```sh
# Linux (bash/zsh)
export SGB_IT_ADMIN_URL=https://admin.grid.example.org     # usw.
printf 'Grid-Passwort: ';   read -rs SGB_IT_GRID_PASSWORD;   echo; export SGB_IT_GRID_PASSWORD
printf 'Tenant-Passwort: '; read -rs SGB_IT_TENANT_PASSWORD; echo; export SGB_IT_TENANT_PASSWORD
./run-tests.sh
```

In einer reinen POSIX-`sh` ohne `read -s`: `stty -echo; read -r SGB_IT_GRID_PASSWORD; stty echo`.

`run-tests.*` installiert pytest und pytest-asyncio aus `wheels/` und führt
`pytest -o addopts="" -m integration tests/integration -v` aus. Aus dem Quellbaum:
`pytest -m integration -v`. Der Bundle-Test (`pytest -m slow`) braucht Internet für `pip download`.

Tests: API-Version und Login, temporärer Key anlegen/löschen, Tenant-Liste und Usage,
Löschen eines versionierten Buckets (2000 Objekte × 2 Versionen, Laufzeit wird ausgegeben),
Löschen eines unversionierten Buckets über mehrere Listing-Seiten (1500 Objekte),
Object-Lock/Governance ohne und mit Bypass, Lesen von Retention und Legal Hold. Object-Lock-Tests
werden übersprungen, wenn das Grid Object-Lock-Buckets ablehnt.

## Manuelle Abnahme

Auf dem Entwicklungsrechner ist kein Grid erreichbar; die Abnahme erfolgt durch den Anwender:

1. `python scripts/build_bundle.py` ausführen und `dist/sgbrowser-bundle/` auf den Host mit
   Grid-Zugang kopieren. `install.ps1` bzw. `install.sh` ausführen.
2. Zuerst `run-tests.*` mit den `SGB_IT_*`-Variablen gegen den Test-Tenant `sgbrowser-test…`.
3. Auf StorageGRID 11.9 jeweils in PowerShell/Windows Terminal und in einem Unix-Terminal
   (z. B. SSH auf einen Linux-Host): Grid → Tenant → Bucket → Objekte → Einzel-Löschen im
   Test-Tenant; Bucket-Löschen eines Test-Buckets; Laufzeit mit der NetApp-GUI vergleichen.
4. Nach dem Update auf 12.x wiederholen.

## Entwicklung

```
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"     # Linux: .venv/bin/pip
pytest                       # offline, ohne integration/slow
```
