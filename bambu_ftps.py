"""Implicit FTPS client and slice_info.config parser for Bambu Lab P1S."""

from __future__ import annotations

import ftplib
import logging
import re
import socket
import ssl
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)
LIST_LINE_RE = re.compile(r"^\S+\s+\d+\s+\S+\s+\S+\s+(\d+)\s+\S+\s+\S+\s+\S+\s+(.+)$")


@dataclass(frozen=True)
class FilamentUsage:
    filament_id: int
    used_g: float
    used_m: float | None
    filament_type: str | None
    color: str | None
    tray_info_idx: str | None
    raw: dict[str, str]


def make_insecure_ssl_context() -> ssl.SSLContext:
    """Create a TLS context that accepts the printer's self-signed certificate."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class BambuImplicitFTPS(ftplib.FTP_TLS):
    """Implicit FTPS client with TLS session reuse for the data channel."""

    def __init__(self, context: ssl.SSLContext | None = None) -> None:
        super().__init__(context=context or make_insecure_ssl_context())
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
        raw_sock = socket.create_connection((self.host, self.port), self.timeout, source_address)
        self.af = raw_sock.family
        self.sock = self.context.wrap_socket(raw_sock, server_hostname=self.host)
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    def ntransfercmd(self, cmd: str, rest: int | None = None) -> tuple[socket.socket, int | None]:
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size

    def download_file(self, remote_path: str, local_path: Path) -> int:
        self.voidcmd("TYPE I")
        bytes_written = 0
        with self.transfercmd(f"RETR {remote_path}") as conn, local_path.open("wb") as fh:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                fh.write(chunk)
                bytes_written += len(chunk)
        try:
            self.voidresp()
        except (TimeoutError, OSError, ssl.SSLError, ftplib.error_temp) as exc:
            LOGGER.warning("Incomplete FTPS transfer completion response after download: %s", exc)
        return bytes_written


def list_3mf_files(client: BambuImplicitFTPS, directory: str) -> list[dict[str, Any]]:
    lines: list[str] = []
    try:
        client.retrlines(f"LIST {directory}", lines.append)
    except (ftplib.error_perm, ftplib.error_temp, OSError) as exc:
        LOGGER.warning("Could not list directory %s: %s", directory, exc)
        return []

    results: list[dict[str, Any]] = []
    for line in lines:
        match = LIST_LINE_RE.match(line)
        if not match:
            continue
        size = int(match.group(1))
        name = match.group(2).strip()
        if not name.lower().endswith(".3mf"):
            continue
        full_path = f"{directory.rstrip('/')}/{name}" if directory != "/" else f"/{name}"
        results.append({"path": full_path, "name": name, "size": size})
    return results


def find_3mf_candidates(client: BambuImplicitFTPS, directories: tuple[str, ...] = ("/cache", "/")) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for directory in directories:
        candidates.extend(list_3mf_files(client, directory))
    # Deduplicate by path while preserving order.
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for item in candidates:
        if item["path"] in seen:
            continue
        seen.add(item["path"])
        unique.append(item)
    return unique


def _normalize_name_for_match(name: str) -> str:
    base = (name or "").strip().replace("\\", "/").split("/")[-1].lower()
    if base.endswith(".gcode.3mf"):
        base = base[: -len(".gcode.3mf")] + ".3mf"
    return base


def resolve_remote_3mf_path(client: BambuImplicitFTPS, requested_path: str) -> str:
    """Resolve a requested .3mf path against printer listings for robust matching."""
    requested = requested_path.strip()
    if not requested:
        return requested
    requested_norm = _normalize_name_for_match(requested)
    requested_base = requested.replace("\\", "/").split("/")[-1]

    candidates = find_3mf_candidates(client, ("/cache", "/"))
    # Exact path match first.
    for item in candidates:
        if item["path"] == requested:
            return requested
    # Case-insensitive base name / .gcode.3mf normalization.
    for item in candidates:
        if _normalize_name_for_match(item["name"]) == requested_norm:
            return item["path"]
    # Fallback: endswith base name (for odd prefixes).
    for item in candidates:
        if item["name"].lower() == requested_base.lower():
            return item["path"]
    return requested


def download_slice_info_xml(
    *,
    host: str,
    port: int,
    access_code: str,
    remote_3mf_path: str,
    timeout: float = 10.0,
) -> str:
    """Download a .3mf via implicit FTPS and return Metadata/slice_info.config XML."""
    tmp_path: Path | None = None
    client = BambuImplicitFTPS()
    try:
        client.connect(host=host, port=port, timeout=timeout)
        client.login("bblp", access_code)
        client.prot_p()
        resolved_path = resolve_remote_3mf_path(client, remote_3mf_path)
        if resolved_path != remote_3mf_path:
            LOGGER.info("Resolved remote 3mf path to listed file: %s", resolved_path)
        with tempfile.NamedTemporaryFile(suffix=".3mf", dir="/tmp", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            client.download_file(resolved_path, tmp_path)
        except Exception:
            # Fallback: try original path once if resolution changed nothing useful.
            if resolved_path != remote_3mf_path:
                client.download_file(remote_3mf_path, tmp_path)
            else:
                # Try resolving again by listing (already did) then raise.
                raise
        with zipfile.ZipFile(tmp_path) as zf:
            with zf.open("Metadata/slice_info.config") as xml_file:
                return xml_file.read().decode("utf-8")
    finally:
        try:
            client.quit()
        except Exception:
            try:
                client.close()
            except Exception:
                pass
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError as exc:
                LOGGER.warning("Could not delete temporary 3mf file %s: %s", tmp_path, exc)


def _parse_float(value: str | None) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _parse_int(value: str | None) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except ValueError:
        return None


def parse_slice_info(xml_content: str, *, plate_index: int | None = None) -> list[FilamentUsage]:
    """Parse filament usage from slice_info.config XML.

    - If plate_index is given, only that plate is considered.
    - Filaments without used_g or with used_g <= 0 are ignored.
    """
    root = ET.fromstring(xml_content)
    usages: list[FilamentUsage] = []

    plates = root.findall(".//plate")
    if not plates:
        plates = [root]

    for plate in plates:
        plate_idx: int | None = None
        for meta in plate.findall("./metadata"):
            if meta.attrib.get("key") == "index":
                plate_idx = _parse_int(meta.attrib.get("value"))
                break
        if plate_index is not None and plate_idx != plate_index:
            continue

        for filament in plate.findall("./filament"):
            attrs = dict(filament.attrib)
            filament_id = _parse_int(attrs.get("id"))
            used_g = _parse_float(attrs.get("used_g"))
            if filament_id is None or used_g is None or used_g <= 0:
                continue
            usages.append(
                FilamentUsage(
                    filament_id=filament_id,
                    used_g=used_g,
                    used_m=_parse_float(attrs.get("used_m")),
                    filament_type=attrs.get("type"),
                    color=attrs.get("color"),
                    tray_info_idx=attrs.get("tray_info_idx"),
                    raw=attrs,
                )
            )
    return usages
