# StorageGRID TUI-Browser – Design

Datum: 2026-11-17
Status: Entwurf zur Freigabe
Ursprung: `plan.txt` + Brainstorming-Gespräch

## 1. Zweck und Hintergrund

Erfahrene Storage-Admins sollen NetApp-StorageGRID-Cluster direkt aus einer Terminal-Session
heraus ansehen und bearbeiten können, ohne auf einen Host mit Webbrowser wechseln zu müssen.

Zweiter, gleichwertiger Treiber: Das Löschen ganzer Buckets (inkl. aller Objekte und Versionen)
über das Grid-/Tenant-GUI von NetApp dauert sehr lange, weil StorageGRID diese Aufträge
mit niedriger Priorität abarbeitet. Löschen über S3 (z. B. mit dem AWS CLI) ist deutlich schneller.
Das Tool soll dieses schnelle S3-Löschen komfortabel und sicher anbieten.

Zielgruppe: erfahrene Storage-Admins. Keine Endbenutzer, keine Tenant-Kunden.

## 2. Ziele

1. Mehrere StorageGRID-Grids konfigurieren (Admin-URL, S3-URL, TLS-Prüfung).
2. Ein Grid anwählen, mit Grid-Admin-User/Passwort anmelden (Passwort wird nie gespeichert).
3. Alle Tenants des Grids auflisten mit Quota und aktueller Belegung in sinnvoller Einheit.
4. Einen Tenant auswählen und seine Buckets anzeigen.
5. Einen Bucket auswählen und die Objekte inkl. Versionen, Delete-Markern, Object-Lock-Modus,
   Retain-Until-Datum und Legal Hold blockweise anzeigen, mit Blättern durch die Blöcke.
6. Einen Bucket komplett löschen (alle Versionen + Delete-Marker + Bucket selbst) über S3,
   schnell (Batch + parallel), mit Sicherheitsabfrage und Fortschrittsanzeige.
7. Einzelne Objekte/Versionen über S3 löschen, mit Sicherheitsabfrage.

## 3. Nicht-Ziele

- Kein Upload, Download, Kopieren oder Bearbeiten von Objekten.
- Keine Verwaltung von Tenants, Usern, Gruppen, Quotas, Bucket-Einstellungen (Versioning,
  Object-Lock-Konfiguration, Policies usw.).
- Kein Löschen über interne StorageGRID-APIs (z. B. „Delete objects in bucket“ der Tenant-API).
  Gelöscht wird ausschliesslich über das S3-Protokoll.
- Keine Speicherung von Passwörtern oder S3-Secrets – weder in der Config noch im Keyring.
- Keine Option „Bucket nur leeren“: Bucket-Löschen bedeutet immer, dass der Bucket am Ende weg ist.
- Keine Maus-Bedienung als Voraussetzung (darf funktionieren, muss nicht).

## 4. Anti-Ziele (wäre ein Fehlschlag, auch wenn es technisch funktioniert)

- Ein Bucket oder Objekt wird gelöscht, ohne dass der Admin vorher klar gesehen hat, was er löscht.
- Das Bucket-Löschen ist nicht schneller als über das NetApp-GUI.
- Passwörter, Tokens oder S3-Secrets landen auf Disk (Config, Log, Crash-Dump, Shell-History).
- Vom Tool erzeugte temporäre S3-Keys bleiben dauerhaft im Grid liegen.
- TLS-Prüfung ist abgeschaltet, ohne dass der Admin es merkt.
- Das Tool läuft nur unter Unix oder nur unter Windows.

## 5. Rahmenbedingungen

- Python 3.15 als Zielplattform. Entwickelt und getestet wird lokal mit Python 3.14
  (laut User kein relevanter Unterschied); keine Features, die erst ab 3.15 existieren.
- Der Entwicklungsrechner hat **keinen Zugriff** auf die StorageGRID-Cluster. Automatische Tests
  laufen dort ohne Netz; erste echte Tests macht der User auf einem Host mit Grid-Zugang, auf den
  er das Tool von Hand kopiert. Dafür gibt es ein Offline-Bundle (Wheels + Installskripte),
  das ohne Internetzugang installierbar ist.
- Nur Open-Source-Bibliotheken.
- Muss in PowerShell (Windows Terminal) und in modernen Unix-Terminals laufen.
- Vollständig per Tastatur bedienbar.
- StorageGRID-Admin-Interfaces haben gültige Let's-Encrypt-Zertifikate (Standard-Truststore reicht).
- **StorageGRID-Versionen:** aktuell 11.9.0.15; Update in den nächsten Wochen auf 12.0.0.x oder 12.1.x.
  Das Tool muss 11.9 und 12.x unterstützen.
- **Anmeldung:** Grid- und Tenant-Admins sind **lokale User** (kein SSO/SAML, kein LDAP/AD).
  Login per Benutzername/Passwort über `POST /api/v4/authorize` ist damit der einzige nötige Weg.
- **Bucket-Grössen:** unbekannt, können künftig sehr gross werden (Millionen Versionen).
  Alle Abläufe müssen streamend arbeiten, nichts darf alle Keys eines Buckets im Speicher halten.
- **Test-Grid:** vorhanden, trägt aber auch einige produktive Tenants (siehe 8.1).

## 6. Ansätze (betrachtet und entschieden)

| Ansatz | Bewertung |
|---|---|
| **A) Textual + boto3 + httpx** | **Gewählt.** Textual liefert fertige Tabellen, Dialoge, Eingaben, Progress-Bars, läuft auf Windows und Unix, voll tastaturbedienbar. boto3 = gleiche Basis wie AWS CLI. httpx für die Management-APIs. Nachteil: grosses, sich schnell entwickelndes Framework → Version pinnen. |
| B) prompt_toolkit + boto3 + httpx | Sehr stabil unter Windows, aber Low-Level: Tabellen mit Scrollen/Sortieren/Filtern, Dialoge und Fortschritt müssten selbst gebaut werden (~doppelter UI-Aufwand). |
| curses / urwid | Verworfen: unter Windows nicht nativ bzw. schwach unterstützt. |
| aiobotocore (async S3) | Verworfen: kaum Geschwindigkeitsgewinn gegenüber boto3 + Threads, aber harte Kopplung an botocore-Versionen. |

Entscheid des Users: **Ansatz A**.

## 7. Entscheidungen aus dem Gespräch

### 7.1 Konfiguration pro Grid
- `name` (Anzeigename), `admin_url` (z. B. `https://admin.grid-x.example.ch`),
  `s3_url` (Load-Balancer-Endpunkt, z. B. `https://s3.grid-x.example.ch:10443`),
  `verify_tls` (Default `true`).
- S3-Endpunkt wird **fest konfiguriert** (nicht per API ermittelt).
- Optional pro Tenant ein abweichender S3-Endpunkt (Override, per Account-ID).
- `verify_tls = false` ist erlaubt; das Tool zeigt dann beim Verbinden und dauerhaft in der
  Kopfzeile eine sichtbare Warnung.

### 7.2 Anmeldung
- Grid-Admin: User/Passwort beim Anwählen des Grids, nur im Speicher.
- Tenant-Admin: User/Passwort erst, wenn S3 gebraucht wird (Objektliste oder Löschen).
  Die Bucket-Liste selbst kommt aus der Grid-API und braucht kein Tenant-Login.

### 7.3 S3-Credentials (Variante C)
1. Nach Tenant-Login versucht das Tool, über die Tenant-API **temporäre S3-Keys für den
   eingeloggten User** zu erzeugen, mit kurzem Ablauf (Expiry gesetzt).
2. Klappt das nicht (z. B. fehlende Berechtigung „Manage own S3 credentials“), fragt das Tool
   nach Access Key / Secret zur manuellen Eingabe (nicht gespeichert).
3. Selbst erzeugte Keys werden beim Verlassen des Tenants und beim Beenden des Tools wieder gelöscht.
   Die gesetzte Expiry ist das Sicherheitsnetz bei Absturz.

### 7.4 Bucket löschen
- Vorab-Zusammenfassung (vom User bestätigt: **ungefähre Zahlen genügen**):
  Objektanzahl und Grösse aus der Grid-Usage-API mit Zeitstempel der Berechnung,
  Versioning-Status und Object-Lock-Konfiguration des Buckets (inkl. Default-Retention).
  **Kein** Vorab-Scan aller Versionen und keine Lock-Abfragen pro Objekt vor dem Löschen.
  Hinweistext: „Gesperrte Objekte werden übersprungen und am Ende aufgelistet.“
- Bestätigung durch **Abtippen des Bucket-Namens**.
- Löschen in **einem streamenden Durchlauf**: `ListObjectVersions` seitenweise lesen, jede Seite
  (alle Versionen + Delete-Marker, bis 1000) per `DeleteObjects` löschen, mehrere Batches parallel
  (Thread-Pool), danach `DeleteBucket`. Gesperrte Objekte werden anhand der Fehler-Einträge
  der `DeleteObjects`-Antwort (z. B. `AccessDenied`) erkannt und gesammelt.
- Hinweis für den Builder: Unversionierte Buckets liefern über `ListObjectVersions` ebenfalls alle
  Objekte (Version-ID `null`); ein Codepfad genügt. Listing und Löschen laufen gleichzeitig –
  das Listing mit Marker muss trotzdem vollständig durchlaufen; nach dem Durchlauf einmal neu
  listen und Reste erneut behandeln, bevor `DeleteBucket` versucht wird.
- Fortschritt: gelöschte Objekte, Rate (Obj/s), Fehler, verstrichene Zeit; Abbruch möglich
  (laufende Batches werden fertig gemacht, keine neuen gestartet).
- Compliance-Lock und Legal Hold: überspringen, am Ende auflisten; Bucket bleibt dann stehen
  und das Tool meldet klar, warum.
- Governance-Lock: standardmässig überspringen. Explizite Option „Governance umgehen“
  (`BypassGovernanceRetention`) mit eigener zweiter Bestätigung.
- Ziel: Bucket ist am Ende weg. „Nur leeren“ gibt es nicht.

### 7.5 Einzelobjekt löschen
- Auswahl: „nur diese Version“ oder „alle Versionen dieses Keys“.
- Bestätigung per Ja/Nein-Dialog mit Anzeige von Key, Version(en), Lock-Status.
- Gesperrte Versionen wie in 7.4.

### 7.6 Anzeige
- Drill-down: Grids → [Grid-Login] → Tenants → Buckets → [Tenant-Login] → Objekte.
- Tenant-Liste: Name, Account-ID, Quota, belegt, % der Quota; filter- und sortierbar.
- Bucket-Liste: Name, Objektanzahl, Grösse (aus Grid-Usage-API).
- Objektliste (vom User bestätigt): **Ordner-Navigation** entlang `/` (Prefix + Delimiter),
  Enter öffnet einen „Ordner“, Backspace geht eine Ebene hoch. Zusätzlich eine Eingabe
  „Springe zu Präfix/Key“. Spalten: Key, Version-ID, latest, Delete-Marker, Grösse,
  Last-Modified, Lock-Modus, Retain-Until, Legal Hold.
- Blöcke: **100 Zeilen pro Seite, eine Zeile pro Version**; die Versionen eines Keys stehen
  gruppiert untereinander (neueste zuerst). PgDn lädt den nächsten Block per Marker;
  PgUp nutzt die im Speicher gehaltenen Marker der bereits besuchten Seiten (S3 kann nur
  vorwärts paginieren).
- Object-Lock-Status des Buckets (`GetObjectLockConfiguration`) einmal pro Bucket.
- Retention/Legal Hold pro Objekt nur für den sichtbaren Block, parallel abgefragt.
- Grössen automatisch in B/KB/MB/GB/TB, dezimal (Faktor 1000), wie StorageGRID selbst.
- Tastenkürzel unten immer sichtbar (Textual-Footer).

Skizze Tenant-Ansicht:
```
 Grid: prod-bern                                     Tenants: 42   ↑↓ wählen  / filtern  Enter öffnen
 Name                   Account-ID            Quota        Belegt      %
 ─────────────────────────────────────────────────────────────────────────
 fin-archive            1234567890123456789   10.0 TB     7.31 TB    73%
 web-assets             9876543210987654321   unlimited   412.5 GB    –
 q zurück · r neu laden · s sortieren
```

## 8. Technische Eckpunkte (Vorgaben an den Builder)

- Bibliotheken: `textual`, `boto3`, `httpx`; Versionen pinnen.
- API-Version: beim Verbinden `GET /api/versions` abfragen und v4 verwenden (von 11.9 und 12.x
  unterstützt); fehlt v4, klare Fehlermeldung statt Raten. *(Builder-Entscheid, von Claude gesetzt.)*
- Management-API: StorageGRID Grid-/Tenant-Management-API (v4), Bearer-Token aus `POST /api/v4/authorize`
  (Grid: ohne `accountId`; Tenant: mit `accountId`). Logout beim Verlassen (`DELETE /api/v4/authorize`).
  Relevante Endpunkte (vom Builder gegen die Ziel-StorageGRID-Version zu verifizieren):
  - `GET /api/v4/grid/accounts` (paginiert) – Tenants inkl. Quota (`policy.quotaObjectBytes`).
  - `GET /api/v4/grid/accounts/{id}/usage` – Belegung, Objektanzahl, Bucket-Details.
  - `POST /api/v4/org/users/current-user/s3-access-keys` (mit `expires`) /
    `DELETE .../s3-access-keys/{id}` – temporäre S3-Keys.
- S3: boto3 mit `endpoint_url = s3_url`, Path-Style-Adressierung, `verify` gemäss `verify_tls`,
  `max_pool_connections` ≥ Anzahl Lösch-Threads. Blockierende boto3/httpx-Aufrufe laufen in
  Textual-Workern (Threads), nie im UI-Thread.
- Config: TOML-Datei im Benutzer-Config-Verzeichnis (Windows: `%APPDATA%\sgbrowser\config.toml`,
  Unix: `~/.config/sgbrowser/config.toml`), Pfad per CLI-Option überschreibbar.
  Lesen mit `tomllib` (stdlib). Grids im Tool anlegen/bearbeiten/löschen und zurückschreiben.
- Secrets: nie loggen, nie in Exceptions/Tracebacks auf Disk schreiben.
- Installation: als Python-Paket mit Entry-Point, installierbar via `pipx` / `uv tool install`.

### 8.1 Testen

*(Von Claude gesetzt, da das Test-Grid auch produktive Tenants trägt.)*
- Unit-Tests ohne Netz: Formatierung, Config, Lösch-Orchestrierung gegen S3-Mock (`moto`),
  inkl. Fehlerantworten für gesperrte Objekte und Abbruch.
- Integrationstests gegen das Test-Grid nur **opt-in** (z. B. Umgebungsvariable) und nur in
  einem **eigens dafür angelegten Test-Tenant**, dessen Account-ID explizit konfiguriert ist.
  Die Tests verweigern den Start, wenn sie auf einen anderen Tenant zeigen. Buckets, die die
  Tests anlegen und löschen, tragen ein festes Präfix (z. B. `sgbrowser-test-`).
- Manuelle Abnahme auf 11.9 und nach dem Update erneut auf 12.x.

## 9. Dem Builder überlassen

- Projekt-/Modulstruktur, Paketname und Kommandoname (Vorschlag: `sgbrowser`).
- Genaue Tastenbelegung (sinnvolle, konsistente Defaults; Footer zeigt sie an).
- Default-Parallelität beim Löschen (Vorschlag: 16 Threads, per Config einstellbar).
- Expiry-Dauer der temporären S3-Keys (Vorschlag: 8 Stunden).
- Teststrategie (Unit-Tests für Lösch-Logik und Formatierung; S3-Mock z. B. mit `moto`).
- Darstellung von Fehlern (Toast/Dialog), Logging (ohne Secrets) in Datei optional.
