#!/usr/bin/env python3
"""Read-only diagnostic script for Bambu Lab P1S local MQTT and implicit FTPS."""

from __future__ import annotations

import argparse
import ftplib
import json
import os
import re
import socket
import ssl
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

try:
    from dotenv import load_dotenv
except ImportError:
    sys.exit("Fehler: python-dotenv fehlt. Bitte 'pip install -r requirements.txt' ausführen.")

try:
    import paho.mqtt.client as mqtt
except ImportError:
    sys.exit("Fehler: paho-mqtt fehlt. Bitte 'pip install -r requirements.txt' ausführen.")


REPO_ROOT = Path(__file__).resolve().parent.parent
LIST_LINE_RE = re.compile(
    r"^\S+\s+\d+\s+\S+\s+\S+\s+(\d+)\s+\S+\s+\S+\s+\S+\s+(.+)$"
)
SAFE_PRINT_KEYS = (
    "gcode_state",
    "mc_percent",
    "mc_remaining_time",
    "subtask_name",
    "gcode_file",
    "print_error",
    "ams_mapping",
    "tray_now",
    "vt_tray",
)


def make_insecure_ssl_context() -> ssl.SSLContext:
    """Create a TLS context that accepts the P1S self-signed certificate."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class BambuImplicitFTPS(ftplib.FTP_TLS):
    """Implicit FTPS client (port 990) with TLS session reuse for data channel."""

    def __init__(self, context: ssl.SSLContext) -> None:
        super().__init__(context=context)
        self.encoding = "utf-8"

    def connect(
        self,
        host: str = "",
        port: int = 0,
        timeout: float = -999,
        source_address: tuple[str, int] | None = None,
    ) -> str:
        if host:
            self.host = host
        if port > 0:
            self.port = port
        if timeout != -999:
            self.timeout = timeout

        raw_sock = socket.create_connection(
            (self.host, self.port), self.timeout, source_address
        )
        self.af = raw_sock.family
        # Implicit TLS: wrap control socket before reading the server banner.
        self.sock = self.context.wrap_socket(raw_sock, server_hostname=self.host)
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    def ntransfercmd(
        self, cmd: str, rest: int | None = None
    ) -> tuple[socket.socket, int | None]:
        # Call FTP.ntransfercmd (not FTP_TLS) so we can inject control TLS session.
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(
                conn,
                server_hostname=self.host,
                session=self.sock.session,
            )
        return conn, size

    def download_file(self, remote_path: str, local_path: Path) -> int:
        self.voidcmd("TYPE I")
        bytes_written = 0
        with self.transfercmd(f"RETR {remote_path}") as conn:
            with local_path.open("wb") as fh:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    fh.write(chunk)
                    bytes_written += len(chunk)

        # Some embedded FTPS servers skip clean TLS close_notify after transfer.
        try:
            self.voidresp()
        except (TimeoutError, OSError, ssl.SSLError, ftplib.error_temp) as exc:
            print(f"[WARN] Abschlussantwort nach Download unvollständig ({exc}); prüfe ZIP...")
        return bytes_written


def load_config() -> dict[str, Any]:
    load_dotenv(REPO_ROOT / ".env")
    ip = os.getenv("P1S_IP", "").strip()
    serial = os.getenv("P1S_SERIAL", "").strip()
    access_code = os.getenv("P1S_ACCESS_CODE", "").strip()

    missing = [
        name
        for name, val in (
            ("P1S_IP", ip),
            ("P1S_SERIAL", serial),
            ("P1S_ACCESS_CODE", access_code),
        )
        if not val
    ]
    if missing:
        sys.exit(f"Fehler: Fehlende Variablen in .env: {', '.join(missing)}")

    return {
        "ip": ip,
        "serial": serial,
        "access_code": access_code,
        "mqtt_port": int(os.getenv("P1S_MQTT_PORT", "8883")),
        "ftps_port": int(os.getenv("P1S_FTPS_PORT", "990")),
    }


def merge_print_state(state: dict[str, Any], payload: dict[str, Any]) -> list[str]:
    updated_keys: list[str] = []
    if not isinstance(payload, dict):
        return updated_keys

    state.setdefault("_seen_keys", set()).update(payload.keys())

    for key in SAFE_PRINT_KEYS:
        if key in payload:
            state[key] = payload[key]
            updated_keys.append(key)

    if isinstance(payload.get("ams"), dict):
        ams_state = state.setdefault("ams", {})
        for key, value in payload["ams"].items():
            if key == "ams" and isinstance(value, list):
                ams_state["ams"] = value
            else:
                ams_state[key] = value
        updated_keys.append("ams")

    return updated_keys


def print_ams_summary(state: dict[str, Any]) -> None:
    ams = state.get("ams", {})
    if isinstance(ams, dict) and "tray_now" in ams:
        print(f"  ams.tray_now: {ams['tray_now']!r}")
    units = ams.get("ams", []) if isinstance(ams, dict) else []
    for unit in units:
        unit_id = unit.get("id", "?")
        for tray in unit.get("tray", []):
            tid = tray.get("id", "?")
            ttype = tray.get("tray_type") or "-"
            tcolor = tray.get("tray_color") or "-"
            tbrand = tray.get("tray_sub_brands") or ""
            label = f"{ttype} {tbrand}".strip()
            print(f"  AMS {unit_id} Slot {tid}: {label} (Farbe: {tcolor})")
    vt = state.get("vt_tray")
    if isinstance(vt, dict) and vt.get("tray_type"):
        print(
            f"  Aussenspule (vt_tray): {vt.get('tray_type')} "
            f"(Farbe: {vt.get('tray_color', '-')})"
        )


def run_mqtt_check(
    cfg: dict[str, Any], duration_s: int, save_path: Path | None
) -> dict[str, Any]:
    print(f"\n=== MQTT-Diagnose ({cfg['ip']}:{cfg['mqtt_port']}, {duration_s} s) ===")
    state: dict[str, Any] = {}
    msg_count = 0
    connected_evt = threading.Event()
    connect_error: list[str] = []
    lock = threading.Lock()

    report_topic = f"device/{cfg['serial']}/report"
    request_topic = f"device/{cfg['serial']}/request"
    client_id = f"my-little-spooly-diag-{int(time.time())}"

    use_v2 = hasattr(mqtt, "CallbackAPIVersion")
    if use_v2:
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, client_id=client_id
        )

        def on_connect(cli, userdata, flags, reason_code, properties):
            if getattr(reason_code, "is_failure", reason_code != 0):
                connect_error.append(str(reason_code))
                connected_evt.set()
                return
            print("[OK] MQTT verbunden, abonniere Report-Topic und sende 1x pushall...")
            cli.subscribe(report_topic)
            push_cmd = {
                "pushing": {
                    "sequence_id": "0",
                    "command": "pushall",
                    "version": 1,
                    "push_target": 1,
                }
            }
            cli.publish(request_topic, json.dumps(push_cmd))
            connected_evt.set()

    else:
        client = mqtt.Client(client_id=client_id)

        def on_connect(cli, userdata, flags, rc):
            if rc != 0:
                connect_error.append(f"rc={rc}")
                connected_evt.set()
                return
            print("[OK] MQTT verbunden, abonniere Report-Topic und sende 1x pushall...")
            cli.subscribe(report_topic)
            push_cmd = {
                "pushing": {
                    "sequence_id": "0",
                    "command": "pushall",
                    "version": 1,
                    "push_target": 1,
                }
            }
            cli.publish(request_topic, json.dumps(push_cmd))
            connected_evt.set()

    def on_message(cli, userdata, msg):
        nonlocal msg_count
        try:
            data = json.loads(msg.payload.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return
        print_block = data.get("print")
        if not isinstance(print_block, dict):
            return
        with lock:
            msg_count += 1
            updated = merge_print_state(state, print_block)
            if msg_count <= 3 or "gcode_state" in updated or "ams_mapping" in updated:
                short = {
                    k: state.get(k)
                    for k in ("gcode_state", "mc_percent", "subtask_name", "gcode_file", "ams_mapping", "tray_now")
                    if k in state
                }
                print(f"  [MSG #{msg_count}] {short}")

    client.on_connect = on_connect
    client.on_message = on_message
    client.username_pw_set("bblp", cfg["access_code"])
    client.tls_set_context(make_insecure_ssl_context())
    client.tls_insecure_set(True)

    try:
        client.connect(cfg["ip"], cfg["mqtt_port"], keepalive=30)
        client.loop_start()
        if not connected_evt.wait(timeout=10):
            print("[FEHLER] MQTT-Verbindungs-Timeout nach 10 s.")
            return {}
        if connect_error:
            print(f"[FEHLER] MQTT-Verbindung abgelehnt: {connect_error[0]}")
            return {}
        time.sleep(duration_s)
    except KeyboardInterrupt:
        print("\n[INFO] MQTT-Beobachtung durch Benutzer beendet.")
    finally:
        client.loop_stop()
        try:
            client.disconnect()
        except Exception:
            pass

    with lock:
        seen_keys = sorted(state.pop("_seen_keys", set()))
        snapshot = dict(state)

    print(f"\nMQTT-Zusammenfassung ({msg_count} print-Pakete empfangen):")
    for key in SAFE_PRINT_KEYS:
        if key in snapshot and key != "vt_tray":
            print(f"  {key}: {snapshot[key]!r}")
    print_ams_summary(snapshot)
    print(f"  Anzahl beobachteter print-Felder: {len(seen_keys)}")

    if save_path is not None and snapshot:
        save_path.parent.mkdir(parents=True, exist_ok=True)
        out = {
            "print_keys": seen_keys,
            "sanitized_state": snapshot,
        }
        save_path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[OK] Anonymisiertes MQTT-Fixture gespeichert: {save_path}")

    return snapshot


def list_3mf_files(ftp: BambuImplicitFTPS) -> list[tuple[str, int | None]]:
    found: list[tuple[str, int | None]] = []
    for directory in ("/", "/cache"):
        lines: list[str] = []
        try:
            ftp.retrlines(f"LIST {directory}", lines.append)
        except (ftplib.error_perm, OSError, ssl.SSLError) as exc:
            print(f"  [INFO] Verzeichnis {directory} nicht lesbar: {exc}")
            continue

        print(f"\n  Inhalt {directory}:")
        dir_count = 0
        for line in lines:
            match = LIST_LINE_RE.match(line.strip())
            if not match:
                continue
            size_b = int(match.group(1))
            name = match.group(2).strip()
            if not name.lower().endswith(".3mf"):
                continue
            full_path = name if name.startswith("/") else f"{directory.rstrip('/')}/{name}"
            found.append((full_path, size_b))
            print(f"    {full_path} ({size_b / 1024:.1f} KiB)")
            dir_count += 1
        if dir_count == 0:
            print("    (keine .3mf-Dateien)")
    return found


def pick_target_file(
    explicit_file: str | None,
    files: list[tuple[str, int | None]],
    mqtt_state: dict[str, Any],
) -> str | None:
    if explicit_file:
        return explicit_file

    candidates: list[str] = []
    for key in ("subtask_name", "gcode_file"):
        raw = mqtt_state.get(key)
        if isinstance(raw, str) and raw.strip():
            stem = Path(raw.strip()).name
            candidates.append(stem.lower())
            if stem.lower().endswith(".3mf"):
                candidates.append(stem[:-4].lower())

    for path, _ in files:
        base = Path(path).name.lower()
        base_stem = base[:-4] if base.endswith(".3mf") else base
        if any(c == base or c == base_stem for c in candidates):
            return path
    return None


def inspect_3mf_slice_info(tmp_path: Path, save_xml: Path | None) -> None:
    with zipfile.ZipFile(tmp_path, "r") as zf:
        names = zf.namelist()
        target_entry = next(
            (n for n in names if n.lower() == "metadata/slice_info.config"), None
        )
        if target_entry is None:
            print("[FEHLER] Metadata/slice_info.config nicht im ZIP gefunden.")
            meta_entries = [n for n in names if n.lower().startswith("metadata/")]
            print(f"  Vorhandene Metadata-Einträge: {meta_entries[:15]}")
            return

        xml_bytes = zf.read(target_entry)

    xml_text = xml_bytes.decode("utf-8", errors="replace")
    print(f"\n[OK] Gefunden: {target_entry} ({len(xml_bytes)} Bytes)")
    print("--- Roh-XML ---")
    print(xml_text.strip())
    print("--- Geparste Filamente ---")

    root = ET.fromstring(xml_text)
    filaments = root.findall(".//filament")
    if not filaments:
        print("  (Keine <filament>-Tags gefunden)")
    for elem in filaments:
        print(f"  <filament> {dict(elem.attrib)}")

    if save_xml is not None:
        save_xml.parent.mkdir(parents=True, exist_ok=True)
        save_xml.write_text(xml_text, encoding="utf-8")
        print(f"[OK] XML-Fixture gespeichert: {save_xml}")


def run_ftps_check(
    cfg: dict[str, Any],
    explicit_file: str | None,
    mqtt_state: dict[str, Any],
    save_xml: Path | None,
) -> bool:
    print(f"\n=== FTPS-Diagnose ({cfg['ip']}:{cfg['ftps_port']}, Implicit TLS) ===")
    ftp = BambuImplicitFTPS(context=make_insecure_ssl_context())
    tmp_path: Path | None = None

    try:
        welcome = ftp.connect(cfg["ip"], cfg["ftps_port"], timeout=15)
        print(f"[OK] Verbunden: {welcome.strip()}")
        ftp.login("bblp", cfg["access_code"])
        ftp.prot_p()
        ftp.set_pasv(True)
        print("[OK] Login & PROT P (Datenkanal verschlüsselt) erfolgreich.")

        files = list_3mf_files(ftp)
        target = pick_target_file(explicit_file, files, mqtt_state)

        if target is None:
            print(
                "\n[INFO] Kein eindeutiger Dateitreffer für automatischen Download."
                " Bitte bei Bedarf gezielt erneut aufrufen mit:\n"
                "  python3 tools/test_p1s_conn.py --ftps-only --file \"/cache/<DATEI>.3mf\""
            )
            return True

        print(f"\nLade Ziel-Datei nach /tmp: {target}")
        with tempfile.NamedTemporaryFile(suffix=".3mf", delete=False) as tmp:
            tmp_path = Path(tmp.name)

        size_written = ftp.download_file(target, tmp_path)
        print(f"[OK] Heruntergeladen: {size_written / 1024:.1f} KiB")
    except (OSError, ssl.SSLError, ftplib.all_errors) as exc:
        print(f"[FEHLER] FTPS fehlgeschlagen: {exc}")
        return False
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()

    try:
        if tmp_path is not None and tmp_path.exists():
            if not zipfile.is_zipfile(tmp_path):
                print("[FEHLER] Heruntergeladene Datei ist kein gültiges ZIP/.3mf-Archiv.")
                return False
            inspect_3mf_slice_info(tmp_path, save_xml)
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
            print("[OK] Temporäre .3mf-Datei wieder gelöscht.")

    return True


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Lesendes P1S-Diagnoseskript (MQTT + Implicit FTPS)"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--mqtt-only", action="store_true", help="Nur MQTT prüfen (ideal während Druck)"
    )
    mode.add_argument("--ftps-only", action="store_true", help="Nur FTPS prüfen")
    parser.add_argument(
        "--mqtt-seconds", type=int, default=15, help="MQTT-Beobachtungsdauer in Sekunden"
    )
    parser.add_argument(
        "--file", type=str, default=None, help="Exakter .3mf-Pfad auf der SD-Karte"
    )
    parser.add_argument(
        "--save-xml",
        type=Path,
        default=None,
        help="Optional: slice_info.config als Fixture speichern",
    )
    parser.add_argument(
        "--save-mqtt",
        type=Path,
        default=None,
        help="Optional: bereinigten MQTT-Snapshot als JSON speichern",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    cfg = load_config()
    mqtt_state: dict[str, Any] = {}

    if not args.ftps_only:
        mqtt_state = run_mqtt_check(cfg, args.mqtt_seconds, args.save_mqtt)

    if not args.mqtt_only:
        ok = run_ftps_check(cfg, args.file, mqtt_state, args.save_xml)
        if not ok:
            sys.exit(1)


if __name__ == "__main__":
    main()
