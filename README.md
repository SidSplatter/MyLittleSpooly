# My Little Spooly

Ein schlanker, vollständig lokaler Python-Agent zur Verbrauchs- und Restmengenverwaltung von Fremd-Filamenten (ohne Bambu-RFID-Chip, z. B. Elegoo oder Sunlu) auf einem **Bambu Lab P1S**.

Ohne Cloud, ohne Docker und ohne laufende API-Kosten – gedacht für den 24/7-Betrieb auf einem Raspberry Pi (z. B. Pi 3B unter DietPi) mit Steuerung per Telegram-Bot.

## Funktionen

* **Automatische Verbrauchserfassung:** Überwacht den P1S lokal per **MQTT** (`8883/TLS`) und liest beim Druckstart `Metadata/slice_info.config` aus der `.3mf`-Datei via **implizitem FTPS** (`990/TLS`) aus (`used_g` inkl. Purge-/Flush-Volumen).
* **Sicheres Verhalten bei Abbrüchen:** Bei `FAILED` oder manuellen Abbrüchen wird nicht blind das volle Gewicht abgezogen; der Bot schlägt einen Schätzwert (`used_g × Fortschritt`) zur Bestätigung vor.
* **Spulen- & Slot-Verwaltung in SQLite:** Unterstützt AMS-Slots 1–4 sowie die Aussenspule, inklusive Protokollierung jeder Änderung (`usage_log`).
* **Nachwiegen per Küchenwaage:** Mit hinterlegtem Leergewicht (`tara_g`) genügt die Eingabe des Bruttogewichts.
* **Restmengen-Warnung:** Benachrichtigung per Telegram beim Unterschreiten eines konfigurierbaren Schwellenwerts (Standard: `150 g`).
* **Ressourcenschonend:** Einzelner `systemd`-Dienst, im Leerlauf typischerweise ca. 40–70 MB RAM.

## Voraussetzungen

* Bambu Lab P1S im lokalen Netzwerk (IP, Seriennummer und **LAN Access Code**)
* Linux-System / Raspberry Pi mit Python 3 (Standard: `venv` + `systemd`)
* Eigener Telegram-Bot-Token (via `@BotFather`) und eigene Telegram `chat_id`

## Telegram vorbereiten (BotFather / Chat-ID)

1. In Telegram `@BotFather` öffnen und mit `/newbot` einen Bot erstellen. Den Token nur lokal in `.env` eintragen.
2. Die eigene Chat-ID ermitteln (z. B. via Bot, der die ID anzeigt, oder ein lokales Hilfsskript) und in `TELEGRAM_ALLOWED_CHAT_IDS` eintragen.
3. Mehrere erlaubte Chat-IDs können kommasepariert gesetzt werden. Nicht erlaubte Chats werden vom Bot still verworfen (nur Log-Warnung).

## Schnelleinstieg (lokal / Pi 3B)

```bash
git clone https://github.com/<DEIN_USER>/my-little-spooly.git
cd my-little-spooly

python3 -m venv .venv
# Falls ensurepip auf Debian/DietPi fehlt:
# python3 -m venv --without-pip .venv
# und danach Pakete mit dem System-pip in die venv installieren:
# python3 -m pip --python .venv/bin/python install -r requirements.txt

source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# .env lokal befüllen (keine Secrets committen)
```

**Konfigurationshinweis:** Zum ersten Testen `DRY_RUN=true` in der `.env` setzen – so werden automatische Abbuchungen nur simuliert/protokolliert, ohne `remaining_g` zu verändern. `.env` und `*.db*` nicht ins Repository committen.

## Telegram-Befehle

| Befehl | Beschreibung |
| :--- | :--- |
| `/bestand` | Aktive Spulen mit Restgewicht und aktuellem Slot |
| `/slot` | Belegung anzeigen oder Spule zuweisen (z. B. `/slot 1 4`, `/slot ext 4`) |
| `/neu` | Neue Spule anlegen |
| `/tara` | Leergewicht setzen/korrigieren (z. B. `/tara 4 250`) |
| `/wiegen` | Restmenge via Bruttogewicht korrigieren (z. B. `/wiegen 4 642`) |
| `/leer` | Spule archivieren und Slot freigeben |
| `/status` | P1S-Verbindung, aktiver Druck und geplanter Verbrauch |
| `/verlauf` | Letzte 10 Buchungen |
| `/help` | Kurzübersicht aller Befehle |

Zugriff haben ausschliesslich die in `TELEGRAM_ALLOWED_CHAT_IDS` eingetragenen Chat-IDs.

## Deployment (Raspberry Pi)

Code-Transfer vom Laptop per `deploy.sh` (Standard: `--dry-run`, echte Übertragung nur mit `--apply`):

```bash
PI_TARGET=<PI_USER>@<PI_HOST> ./deploy.sh --dry-run
PI_TARGET=<PI_USER>@<PI_HOST> ./deploy.sh --apply
```

Das Skript schliesst Produktionsdaten/Secrets aus (`.env`, `*.db*`, `.venv/`, `.git/`, Caches).

Dienst prüfen und Logs verfolgen:

```bash
sudo systemctl status my-little-spooly
journalctl -u my-little-spooly -f
```

## Backup (SQLite, WAL-sicher)

Manueller Lauf:

```bash
./tools/backup_db.sh /opt/my-little-spooly/filament.db /opt/my-little-spooly-backups
```

Das Backup nutzt `sqlite3 ".backup"` (konsistent bei WAL) und behält standardmässig die letzten 10 Backups. Standardmässig wird ausserhalb von `/opt/my-little-spooly/` gesichert, damit `deploy.sh --delete` Backups nicht löscht (zusätzlich ist `backups/` im Deploy-Skript ausgeschlossen).

### Wöchentlicher Backup-Timer (`systemd`)

Die Unit-Dateien `my-little-spooly-backup.service` und `my-little-spooly-backup.timer` sind im Repo enthalten. Aktivierung auf dem Pi:

```bash
sudo cp /opt/my-little-spooly/my-little-spooly-backup.service /etc/systemd/system/
sudo cp /opt/my-little-spooly/my-little-spooly-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now my-little-spooly-backup.timer
```

Status prüfen:

```bash
systemctl list-timers my-little-spooly-backup.timer --no-pager
systemctl status my-little-spooly-backup.service --no-pager
```

Manueller Testlauf:

```bash
sudo systemctl start my-little-spooly-backup.service
```

## Projektstatus

In Entwicklung – Architektur, Schnittstellen-Details und Entwicklungsregeln stehen in der [`AGENTS.md`](AGENTS.md).

*Hinweis: Es besteht keine Verbindung zu Bambu Lab. Fremdmarken-Bezeichnungen dienen nur der Beschreibung.*
