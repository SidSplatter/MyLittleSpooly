# My Little Spooly (My little Filament Spool Agent)

Ein schlanker, vollständig lokaler Python-Agent zur Verbrauchs- und Restmengenverwaltung von Fremd-Filamenten (ohne Bambu-RFID-Chip, z. B. Elegoo oder Sunlu) auf einem **Bambu Lab P1S**.

Ohne Cloud, ohne Docker und ohne laufende API-Kosten – gedacht für den 24/7-Betrieb auf einem Raspberry Pi (z. B. Pi 3B unter DietPi) mit Steuerung per Telegram-Bot.

## Funktionen

* **Automatische Verbrauchserfassung:** Überwacht den P1S lokal per **MQTT** (`8883/TLS`) und liest beim Druckstart `Metadata/slice_info.config` aus der `.3mf`-Datei via **implizitem FTPS** (`990/TLS`) aus (`used_g` inkl. Purge-/Flush-Volumen).
* **Sicheres Verhalten bei Abbrüchen:** Bei `FAILED` oder manuellen Abbrüchen wird nicht blind das volle Gewicht abgezogen; der Bot schlägt einen Schätzwert (`used_g × Fortschritt`) zur Bestätigung vor.
* **Spulen- & Slot-Verwaltung in SQLite:** Unterstützt AMS-Slots 1–4 sowie die Aussenspule, inklusive Protokollierung jeder Änderung (`usage_log`).
* **Nachwiegen per Küchenwaage:** Mit hinterlegtem Leergewicht (`tare_g`) genügt die Eingabe des Bruttogewichts.
* **Restmengen-Warnung:** Benachrichtigung per Telegram beim Unterschreiten eines konfigurierbaren Schwellenwerts (Standard: `150 g`).
* **Ressourcenschonend:** Einzelner `systemd`-Dienst, im Leerlauf typischerweise ca. 40–70 MB RAM.

## Voraussetzungen

* Bambu Lab P1S im lokalen Netzwerk (IP, Seriennummer und **LAN Access Code**)
* Linux-System / Raspberry Pi mit Python 3 (Standard: `venv` + `systemd`)
* Eigener Telegram-Bot-Token (via `@BotFather`) und eigene Telegram `chat_id`

## Schnelleinstieg

```bash
git clone [https://github.com/](https://github.com/)<DEIN_USER>/my-little-spooly.git
cd my-little-spooly

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# .env mit P1S-Zugangsdaten und Telegram-Token befüllen
```

**Konfigurationshinweis:** Zum ersten Testen `DRY_RUN=true` in der `.env` setzen – so werden geplante Abbuchungen nur protokolliert, ohne die Datenbank zu verändern. `.env` und `*.db*` nicht ins Repository committen.

## Telegram-Befehle

| Befehl | Beschreibung |
| :--- | :--- |
| `/bestand` | Aktive Spulen mit Restgewicht und aktuellem Slot |
| `/slot` | Belegung anzeigen oder Spule zuweisen (z. B. `/slot 1 4`) |
| `/neu` | Neue Spule anlegen |
| `/wiegen` | Restmenge via Bruttogewicht korrigieren (z. B. `/wiegen 4 642`) |
| `/leer` | Spule archivieren und Slot freigeben |
| `/status` | P1S-Verbindung, aktiver Druck und geplanter Verbrauch |
| `/verlauf` | Letzte 10 Buchungen |
| `/help` | Kurzübersicht aller Befehle |

Zugriff haben ausschliesslich die in `TELEGRAM_ALLOWED_CHAT_IDS` eingetragenen Chat-IDs.

## Deployment (Raspberry Pi)

Code-Transfer vom Laptop per `rsync` (ohne Produktionsdatenbank und Secrets zu überschreiben):

```bash
rsync -avz --delete \
  --exclude '.git/' \
  --exclude '.venv/' \
  --exclude '__pycache__/' \
  --exclude '.pytest_cache/' \
  --exclude '.env' \
  --exclude '*.db*' \
  ./ <PI_USER>@<PI_HOST>:/opt/my-little-spooly/
```

Dienst prüfen und Logs verfolgen:

```bash
sudo systemctl status my-little-spooly
journalctl -u my-little-spooly -f
```

## Projektstatus

In Entwicklung – Architektur, Schnittstellen-Details und Entwicklungsregeln stehen in der [`AGENTS.md`](AGENTS.md).

*Hinweis: Es besteht keine Verbindung zu Bambu Lab. Fremdmarken-Bezeichnungen dienen nur der Beschreibung.*