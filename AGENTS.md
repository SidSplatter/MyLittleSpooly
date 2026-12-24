# AGENTS.md — My Little Spooly

## 1. Projektübersicht

**My Little Spooly** ist ein leichtgewichtiger, vollständig lokaler Python-Agent zur Verbrauchs- und Restmengenverwaltung von Fremd-Filamenten (ohne Bambu-RFID-Chip, z. B. Elegoo, Sunlu) auf einem **Bambu Lab P1S**.

* **Ziel:** Exaktes, automatisches Abbuchen des tatsächlichen Slicer-Verbrauchs (`used_g`) pro Spule nach jedem Druck – inklusive Verwaltung, Nachwiegen, Warnungen und Steuerung per Telegram-Bot.
* **Randbedingungen:**
  * **Null laufende Kosten:** Keine kostenpflichtigen APIs, keine Cloud-Abhängigkeiten.
  * **100 % lokal:** Direkte LAN-Kommunikation mit dem P1S (MQTT + FTPS) + kostenloses Telegram Bot API (Long Polling, kein Webhook/Reverse-Proxy nötig).
  * **Minimaler Ressourcenverbrauch:** Läuft auf einem Raspberry Pi 3B (~1 GB RAM) unter DietPi als einzelner `systemd`-Prozess parallel zum bestehenden Preis-Agenten (Richtwert Leerlauf ~40–70 MB RAM).

---

## 2. Nicht-Ziele (Strikt ausschliessen)

* **Keine Bambu-Cloud** und keine Cloud-Logins.
* **Kein Git / kein Coding-Agent auf dem Raspberry Pi** (Entwicklung und Versionskontrolle ausschliesslich auf dem Laptop).
* **Kein automatisches 100-%-Abbuchen bei abgebrochenen/fehlgeschlagenen Drucken.**

---

## 3. Entwicklungsumgebung & Deployment

| Rolle | Umgebung | Aufgabe |
| :--- | :--- | :--- |
| **Entwicklung & Git** | Laptop (VS Code / VSCodium, OpenCode, GitHub) | Code schreiben, lokal testen (Mocks/Dry-Run), committen |
| **Produktivbetrieb** | Raspberry Pi 3B (DietPi, `venv`, `systemd`) | 24/7-Ausführung des Bots & MQTT-Listeners |
| **Transfer** | SSH + `rsync` vom Laptop auf den Pi | Nur Quellcode und Konfig-Vorlagen übertragen |

### Verbindliche `rsync`-Ausschlüsse
Produktionsdaten und Secrets dürfen beim Deployment **niemals** überschrieben werden:

```bash
rsync -avz --delete \
  --exclude '.git/' \
  --exclude '.venv/' \
  --exclude '__pycache__/' \
  --exclude '.pytest_cache/' \
  --exclude '.env' \
  --exclude '*.db' \
  --exclude '*.db-wal' \
  --exclude '*.db-shm' \
  ./ <PI_USER>@<PI_HOST>:/opt/my-little-spooly/
```

Vor jedem produktiven Sync nach strukturellen Änderungen zuerst mit `--dry-run` prüfen.

---

## 4. Verzeichnisstruktur

```text
my-little-spooly/
├── AGENTS.md                 # Diese Datei
├── README.md                 # Setup- & Betriebsanleitung
├── .gitignore                # Muss .env, *.db*, .venv/, __pycache__/ ausschliessen
├── .env.example              # Dokumentierte Vorlage ohne echte Secrets
├── .env                      # Produktive Secrets (NIEMALS committen!)
├── requirements.txt          # paho-mqtt, python-telegram-bot, python-dotenv
├── my-little-spooly.service  # systemd-Unit (Restart=always, MemoryMax=120M)
├── filament.db               # SQLite-Datenbank (nur auf Pi / lokal im Testbetrieb)
├── main.py                   # Einstiegspunkt, Zustandsautomat, Signal-Handling
├── config.py                 # Laden & Validieren von Umgebungsvariablen
├── db.py                     # SQLite-Schema, Transaktionen, Buchungslogik
├── bambu_mqtt.py             # Dauerhafter TLS-MQTT-Client + Reconnect-Backoff
├── bambu_ftps.py             # Implicit-FTPS-Client (Session-Reuse) + XML-Parser
├── bot.py                    # Telegram-Befehle, Auth-Filter, Inline-Rückfragen
├── tools/
│   └── test_p1s_conn.py      # Einmaliges Diagnoseskript (MQTT + FTPS gegen echten P1S)
└── tests/                    # Unit-Tests mit Mocks (kein Drucker nötig)
    ├── test_db.py
    ├── test_slice_parser.py
    └── test_state_machine.py
```

---

## 5. Technische Architektur & P1S-Schnittstellen

### 5.1 Lokales MQTT (Echtzeit-Status)
* **Host/Port:** `<P1S_IP>:8883` (TLS, selbstsigniertes Zertifikat akzeptieren)
* **Authentifizierung:** User `bblp`, Passwort = `P1S_ACCESS_CODE` (LAN Access Code)
* **Subscribe-Topic:** `device/<P1S_SERIAL>/report`
* **Publish-Topic (für `pushall`):** `device/<P1S_SERIAL>/request`
* **Drosselung beachten:** `pushall` nur einmal beim Verbindungsaufbau (bzw. sparsam mit Cooldown) senden, da der P1S häufige Anfragen üblicherweise ignoriert oder drosselt.
* **Relevante Felder:** `gcode_state`, `mc_percent`, `subtask_name`, `gcode_file`, `tray_now`, `ams_mapping`, `print_error`.
* **Verifizierte Befunde (2026-12-24, `IDLE`-Snapshot):** MQTT-Verbindung/Subscribe/`pushall` funktionieren. `tray_now` lag nicht auf Top-Level vor; der aktive Slot lag unter `ams.tray_now` als String (z. B. `'255'`). `ams_mapping`, `subtask_name` und `gcode_file` waren im `IDLE`-Modus leer bzw. abwesend. Diese Felder müssen beim ersten `RUNNING`-Testdruck (`DRY_RUN=true`) gegen echte Live-Payloads verifiziert werden.
* **Reconnect:** Exponentieller Backoff (z. B. 2 s bis max. 60 s).

### 5.2 Lokales FTPS (`.3mf` / `slice_info.config`)
* **Status:** Teilweise gegen den realen P1S verifiziert (Read-only-Test am 2026-12-24). Grundpfad funktioniert; weitere Szenarien (laufender Druck, Mehrfarb, Abbruch, SD-Direktstart) bleiben offen.
* **Host/Port:** `<P1S_IP>:990` (**implizites TLS**, nicht explizites TLS über Port 21)
* **Authentifizierung:** User `bblp`, Passwort = `P1S_ACCESS_CODE`
* **Verifizierte Befunde (2026-12-24):**
  * Implicit FTPS + Login + `PROT P` + Download mit TLS-Session-Reuse funktionieren.
  * Im geprüften Fall: `/` leer, `.3mf`-Dateien unter `/cache/` gefunden (beide Pfade weiterhin prüfen).
  * `slice_info.config` lag unter `Metadata/slice_info.config`.
  * Stichprobe `pa_line_calib_mode.3mf` (Kalibrierdatei): `used_for_object="false"`, `color=""`, `tray_info_idx=""` (nicht wie ein normaler Druckauftrag behandeln).
  * Beobachtete `<filament>`-Attribute (Stichprobe): `id`, `tray_info_idx`, `type`, `color`, `used_m`, `used_g`, `used_for_object`, `used_for_support`, `group_id`, `nozzle_diameter`, `volume_type`.
* **Pflicht-Eigenheiten:**
  1. **Implicit TLS + TLS-Session-Reuse:** Steuer- und Datenkanal müssen die TLS-Session teilen (`ssl`-Session des Control-Sockets in `ntransfercmd()` übergeben).
  2. **Verbindung sofort schliessen:** Der P1S akzeptiert nur sehr wenige parallele FTPS-Verbindungen. Download → `quit()` / `close()` im `finally`-Block.
  3. **Dateipfad prüfen:** `.3mf` je nach Startart unter `/` oder `/cache/` (oder potenziell weiteren Pfaden) suchen; Trefferpfad im Log festhalten.
  4. **Speicherschonend lesen:** Datei per Stream in ein temporäres File unter `/tmp` schreiben, mit `zipfile` ausschliesslich `Metadata/slice_info.config` extrahieren, XML via `xml.etree.ElementTree` parsen, temporäre `.3mf` sofort im `finally`-Block löschen.
  5. **Kein Blockieren des Event-Loops:** FTPS-Operationen im `asyncio`-Betrieb über `asyncio.to_thread()` auslagern.
* **Parser-Annahme (defensiv):** Relevante Werte stehen in `<filament>`-Tags innerhalb von `<plate>`-Elementen in `Metadata/slice_info.config`. Parser muss `plate`-Elemente nach `index` filtern können (Multi-Plate-Dateien), fehlende/leere Attribute robust behandeln, Einträge ohne `used_g` oder mit `used_g <= 0` ignorieren und unbekannte Attribute nicht als Fehler behandeln. Exakte Semantik weiterer Felder bleibt bis zu zusätzlichen Real-Fixtures vorläufig.

### 5.3 Zustandsautomat & Buchungslogik
Statusübergänge pro Druckjob: `IDLE` → `RUNNING` → `FINISH` | `FAILED` → `BOOKED` (oder `IGNORED`).

* **Deduplizierung:** Jeder Job erhält einen eindeutigen `job_key` (z. B. Hash aus `subtask_name` + Startzeit/Druckdauer), sodass ein Raspi-Neustart während eines laufenden Drucks niemals doppelt abbucht.
* **Slot-Codierung (P1S):** `0..3` = AMS Slots 1–4, `254` = Aussenspule, `255` = kein aktiver Slot.
* **Zuordnung Slicer-Index → physischer Slot:**
  * Bei Einfarbendrucken über `tray_now` auflösen.
  * Bei Mehrfarbendrucken über `ams_mapping` auflösen.
  * Ist die Zuordnung unklar (z. B. fehlendes `ams_mapping` bei Direktstart ab SD-Karte oder nicht belegter Slot), **nicht raten**, sondern per Telegram-Inline-Button nachfragen.
* **Bei `FINISH`:** Exaktes `used_g` pro beteiligtem Slot transaktional von `spools.remaining_g` abziehen, `usage_log`-Eintrag mit `source = 'auto_finish'` schreiben, Telegram-Zusammenfassung senden.
* **Bei `FAILED` / Abbruch:** **Kein** automatisches 100-%-Abbuchen. Schätzwert `used_g * (last_percent / 100)` nur berechnen und per Telegram-Inline-Buttons zur Entscheidung vorlegen:
  * *Schätzwert buchen* (`auto_est`)
  * *Nachgewogen (g)* (`manual_weigh`)
  * *Ignorieren*
* **Mindestbestand:** Sinkt `remaining_g` unter `low_warn_g` (Default `150.0` g), einmalige Warnmeldung per Telegram auslösen.
* **Physikalischer Hinweis (Nachwiegen):** `remaining_g = brutto_g - tare_g`. Ohne bekanntes Leergewicht (`tare_g`) muss der Bot eine klare Fehlermeldung liefern statt einen falschen Wert zu berechnen.

---

## 6. SQLite-Datenbankschema

Beim Start mit `PRAGMA journal_mode=WAL;`, `PRAGMA foreign_keys=ON;` und `PRAGMA busy_timeout=5000;` initialisieren. Alle Gewichtsänderungen und zugehörigen `usage_log`-Einträge müssen in **einer** Transaktion erfolgen.

```sql
CREATE TABLE IF NOT EXISTS spools (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,          -- z. B. "Elegoo PLA Basic Schwarz"
    brand           TEXT,                   -- Elegoo, Sunlu, ...
    material        TEXT NOT NULL,          -- PLA, PETG-CF, ...
    color           TEXT,
    initial_g       REAL NOT NULL DEFAULT 1000.0,
    tare_g          REAL,                   -- Leergewicht der Spule (für Nachwiegen)
    remaining_g     REAL NOT NULL,
    low_warn_g      REAL NOT NULL DEFAULT 150.0,
    archived        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS slots (
    slot_id         INTEGER PRIMARY KEY,    -- 0..3 = AMS, 254 = Aussenspule
    spool_id        INTEGER REFERENCES spools(id),
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS print_jobs (
    job_key         TEXT PRIMARY KEY,       -- Deduplizierung bei Neustarts
    filename        TEXT NOT NULL,
    plate_index     INTEGER DEFAULT 1,
    state           TEXT NOT NULL,          -- RUNNING, FINISH, FAILED, BOOKED, IGNORED
    planned_json    TEXT,                   -- JSON: {"slot_id": grams, ...}
    last_percent    INTEGER DEFAULT 0,
    started_at      TEXT NOT NULL,
    finished_at     TEXT
);

CREATE TABLE IF NOT EXISTS usage_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    spool_id        INTEGER NOT NULL REFERENCES spools(id),
    job_key         TEXT REFERENCES print_jobs(job_key),
    delta_g         REAL NOT NULL,          -- negativ = Verbrauch, positiv = Korrektur
    source          TEXT NOT NULL,          -- auto_finish | auto_est | manual_weigh | refill
    note            TEXT,
    created_at      TEXT NOT NULL
);
```

---

## 7. Telegram-Bot-Befehle & Sicherheit

* **Zugriffskontrolle (Pflicht):** Nur `chat_id`-Werte aus `TELEGRAM_ALLOWED_CHAT_IDS` dürfen Befehle ausführen oder Inline-Buttons bedienen. Alle anderen Anfragen still verwerfen und nur im Log vermerken.

| Befehl | Funktion |
| :--- | :--- |
| `/bestand` | Alle aktiven Spulen mit Restgewicht, Prozentbalken und aktuellem Slot |
| `/slot` | Slot-Belegung anzeigen oder zuweisen (`/slot 1 4` → AMS 1 auf Spule ID 4; Aussenspule z. B. `ext`) |
| `/neu` | Neue Spule anlegen (Dialog oder Kurzsyntax: Name, Marke, Material, Farbe, Netto, optional Tara) |
| `/wiegen` | Restmenge über Brutto-Waagenwert korrigieren (`/wiegen 4 642` → zieht `tare_g` ab) |
| `/leer` | Leere Spule archivieren und ggf. zugewiesenen Slot freigeben |
| `/status` | P1S-Verbindungsstatus, aktiver Druck, Fortschritt, geplanter Verbrauch |
| `/verlauf` | Letzte 10 Buchungen aus `usage_log` |
| `/help` | Kurzübersicht aller Befehle |

*(Hinweis: Im Bot wird für den Benutzer 1-basiert angezeigt – AMS 1–4 – und intern auf `0..3` gemappt.)*

---

## 8. Umgebungsvariablen (`.env`)

Keine Werte im Code hardcoden. Alle Variablen in `.env.example` dokumentieren:

```env
P1S_IP=192.168.1.50
P1S_SERIAL=01P00A000000000
P1S_ACCESS_CODE=12345678
P1S_FTPS_PORT=990
P1S_MQTT_PORT=8883

TELEGRAM_BOT_TOKEN=
TELEGRAM_ALLOWED_CHAT_IDS=123456789

DB_PATH=./filament.db
DEFAULT_LOW_WARN_G=150
LOG_LEVEL=INFO
DRY_RUN=false
```

`DRY_RUN=true` protokolliert geplante Buchungen nur im Log, ohne `spools.remaining_g` zu verändern (für Tests gegen den realen Drucker).

---

## 9. Code-Konventionen & Regeln für Agenten

* **Sprache:** Code, Variablen, Tabellenspalten und Docstrings auf Englisch; Benutzertexte (Telegram-Meldungen, README, Doku) auf Deutsch mit Schweizer Rechtschreibung (**immer `ss`, niemals `ß`**).
* **Logging:** Python `logging`-Modul verwenden (Ausgabe auf stdout/stderr für `journalctl`). **Keine Secrets** (Access Code, Bot-Token) ins Log schreiben.
* **Fehlerbehandlung:** Robuste Exceptions bei Netzwerk-Timeouts, kaputten/unvollständigen `.3mf`-Dateien und unerwarteten MQTT-Payloads. Der Dienst darf wegen eines einzelnen defekten Druckjobs nicht abstürzen.
* **Minimale Abhängigkeiten:** Nur Standardbibliothek + die in `requirements.txt` gelisteten Pakete. Keine schweren Frameworks (kein Flask, kein Pandas, kein SQLAlchemy).
* **Änderungen klein halten:** Bei Aufgaben nur die betroffenen Module ändern; bestehendes Schema nur mit sauberer Migrationslogik erweitern (keine destruktiven `DROP TABLE`-Aktionen).
* **Verifikation vor Abschluss:** Nach jeder Codeänderung Syntax und relevante Unit-Tests ausführen:
  ```bash
  python3 -m py_compile *.py
  pytest -q
  ```
* **Keine unbestätigten Protokoll-Annahmen:** Wo das exakte P1S-Payload-Format vom Firmware-Stand abhängt (z. B. `ams_mapping`, SD-Karten-Pfad, `slice_info.config`-Attribute), den Parser defensiv schreiben und fehlende Felder klar loggen.

---

## 10. Start-Reihenfolge (Meilensteine)

1. **Grundgerüst:** `config.py`, `.env.example`, `requirements.txt`, `db.py`, `my-little-spooly.service`.
2. **Hardware-Check:** `tools/test_p1s_conn.py` gegen den echten P1S laufen lassen; reale MQTT-Payloads und `slice_info.config` prüfen (und Muster anonymisiert als Test-Fixture unter `tests/fixtures/` ablegen).
3. **Kernlogik:** `bambu_ftps.py`, `bambu_mqtt.py`, Zustandsautomat in `main.py` inklusive `DRY_RUN=true` und Unit-Tests.
4. **Telegram-Bot:** `bot.py` mit Auth-Filter, allen Befehlen und Inline-Abfragen für Abbrüche / unklare Slot-Mappings.
5. **Deployment:** `rsync` auf den Pi, `venv` einrichten, `systemd`-Unit aktivieren und per `journalctl -u my-little-spooly -f` überwachen.

---

## 11. Betriebs- & Debug-Befehle (Raspberry Pi)

```bash
# Status prüfen
sudo systemctl status my-little-spooly

# Live-Logs verfolgen
journalctl -u my-little-spooly -f

# Neustart nach rsync-Update
sudo systemctl restart my-little-spooly

# Schnelles DB-Backup (konsistent auch bei WAL-Mode)
sqlite3 /opt/my-little-spooly/filament.db ".backup '/tmp/filament_backup.db'"
```