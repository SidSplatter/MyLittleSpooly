"""Main entry point and print-job state machine for My Little Spooly."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import signal
from dataclasses import dataclass, field
from typing import Any

import bambu_ftps
import bambu_mqtt
import bot as bot_module
import config
import db

LOGGER = logging.getLogger(__name__)

TERMINAL_FAIL_STATES = {"FAILED", "CANCELLED", "ABORT", "ABORTED"}
TERMINAL_OK_STATES = {"FINISH"}
RUNNING_STATES = {"RUNNING", "PREPARE"}


@dataclass
class ActiveJobState:
    job_key: str
    filename: str
    plate_index: int = 1
    gcode_state: str = "IDLE"
    mc_percent: int = 0
    subtask_name: str | None = None
    gcode_file: str | None = None
    tray_now: int | None = None
    ams_mapping: list[Any] | None = None
    planned_filaments: list[dict[str, Any]] = field(default_factory=list)
    resolved_plan: dict[int, float] | None = None  # slot_id -> grams
    unresolved_reason: str | None = None
    started_at: str | None = None
    running_logged: bool = False
    notified_finish: bool = False
    notified_failed: bool = False


def make_job_key(filename: str, started_at: str) -> str:
    base = f"{filename}|{started_at}"
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:16]


def normalize_display_name(status: bambu_mqtt.BambuStatus) -> str:
    for value in (status.subtask_name, status.gcode_file):
        if value:
            name = str(value).strip()
            if name:
                return name
    return "unbekannt.3mf"


def normalize_3mf_filename(name: str) -> str:
    cleaned = (name or "unbekannt.3mf").strip().replace("\\", "/").split("/")[-1]
    if not cleaned.lower().endswith(".3mf"):
        cleaned += ".3mf"
    return cleaned


def resolve_filament_slot(
    *,
    filament_id: int,
    ams_mapping: list[Any] | None,
    tray_now: int | None,
    filament_count: int,
) -> tuple[int | None, str | None]:
    """Resolve a 1-based filament id to a physical slot.

    Returns (slot_id, unresolved_reason).
    """
    # Multi-color / mapping-driven case.
    if ams_mapping:
        idx = filament_id - 1
        if idx < 0 or idx >= len(ams_mapping):
            return None, f"ams_mapping hat keinen Eintrag für Filament {filament_id}"
        mapped = ams_mapping[idx]
        try:
            slot = int(mapped)
        except (TypeError, ValueError):
            return None, f"Ungültiger ams_mapping-Wert für Filament {filament_id}: {mapped!r}"
        if slot in {-1, 255}:
            return None, f"ams_mapping ist unaufgelöst für Filament {filament_id} ({slot})"
        if slot < 0:
            return None, f"Negativer Slot-Wert für Filament {filament_id}: {slot}"
        return slot, None

    # Single-color fallback.
    if filament_count <= 1:
        if tray_now is None or tray_now in {255, -1}:
            return None, "tray_now ist nicht verfügbar oder inaktiv"
        return int(tray_now), None

    return None, "Mehrfarbdruck ohne ams_mapping kann nicht sicher zugeordnet werden"


def resolve_planned_usage(
    filaments: list[dict[str, Any]],
    *,
    ams_mapping: list[Any] | None,
    tray_now: int | None,
) -> tuple[dict[int, float] | None, str | None]:
    """Resolve parsed filament usages to physical slots and aggregate grams."""
    if not filaments:
        return None, "Keine verwertbaren Filament-Verbrauchsdaten gefunden"
    totals: dict[int, float] = {}
    for item in filaments:
        filament_id = int(item["id"])
        used_g = float(item["used_g"])
        slot, reason = resolve_filament_slot(
            filament_id=filament_id,
            ams_mapping=ams_mapping,
            tray_now=tray_now,
            filament_count=len(filaments),
        )
        if slot is None:
            return None, reason
        totals[slot] = totals.get(slot, 0.0) + used_g
    return totals, None


class SpoolyController:
    def __init__(self, cfg: config.Config, conn, telegram_bot: bot_module.SpoolyBot | None = None) -> None:
        self.cfg = cfg
        self.conn = conn
        self.bot = telegram_bot
        self.active: ActiveJobState | None = None
        self._last_state: str | None = None

    async def handle_status(self, status: bambu_mqtt.BambuStatus) -> None:
        state = (status.gcode_state or "UNKNOWN").upper()
        prev = self._last_state
        self._last_state = state

        if state in RUNNING_STATES:
            await self._handle_running(status)
            return

        if prev in RUNNING_STATES and state in TERMINAL_OK_STATES:
            await self._handle_finish(status)
            return

        if prev in RUNNING_STATES and state in TERMINAL_FAIL_STATES:
            await self._handle_failed(status)
            return

        # IDLE/unknown: keep no active transition.
        if state == "IDLE" and self.active and self.active.gcode_state in RUNNING_STATES:
            # Some firmwares may go RUNNING -> IDLE unexpectedly; treat as unknown terminal.
            LOGGER.warning("Observed RUNNING -> IDLE transition without FINISH/FAILED; keeping job for manual review")
        return

    async def _handle_running(self, status: bambu_mqtt.BambuStatus) -> None:
        display_name = normalize_display_name(status)
        started_at = db.utc_now_iso()  # only used for new jobs
        # Resume existing RUNNING job if filename matches and no active object.
        if self.active is None:
            # Try to reuse latest RUNNING job for same filename.
            row = self.conn.execute(
                "SELECT * FROM print_jobs WHERE state='RUNNING' ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            if row is not None and (row["filename"] == display_name or row["filename"] == normalize_3mf_filename(display_name)):
                self.active = ActiveJobState(
                    job_key=row["job_key"],
                    filename=row["filename"],
                    plate_index=int(row["plate_index"] or 1),
                    gcode_state="RUNNING",
                    mc_percent=int(row["last_percent"] or 0),
                    subtask_name=status.subtask_name,
                    gcode_file=status.gcode_file,
                    tray_now=status.tray_now,
                    ams_mapping=status.ams_mapping,
                    started_at=row["started_at"],
                )
                LOGGER.info("Resumed existing RUNNING job from DB (dedupe): %s", self.active.job_key)
            else:
                job_key = make_job_key(display_name, started_at)
                created = db.create_print_job(
                    self.conn,
                    job_key=job_key,
                    filename=display_name,
                    plate_index=1,
                    state="RUNNING",
                    last_percent=int(status.mc_percent or 0),
                    started_at=started_at,
                )
                if not created:
                    # Existing key (unlikely) - resume.
                    LOGGER.info("Job key already exists, resuming: %s", job_key)
                self.active = ActiveJobState(
                    job_key=job_key,
                    filename=display_name,
                    plate_index=1,
                    gcode_state="RUNNING",
                    mc_percent=int(status.mc_percent or 0),
                    subtask_name=status.subtask_name,
                    gcode_file=status.gcode_file,
                    tray_now=status.tray_now,
                    ams_mapping=status.ams_mapping,
                    started_at=started_at,
                )
                LOGGER.info("Started tracking print job %s (%s)", self.active.job_key, display_name)

        # Merge deltas.
        self.active.gcode_state = "RUNNING"
        if status.mc_percent is not None:
            self.active.mc_percent = max(self.active.mc_percent, int(status.mc_percent))
        if status.subtask_name:
            self.active.subtask_name = status.subtask_name
            self.active.filename = status.subtask_name
        if status.gcode_file:
            self.active.gcode_file = status.gcode_file
        if status.tray_now is not None:
            self.active.tray_now = status.tray_now
        if status.ams_mapping is not None:
            self.active.ams_mapping = list(status.ams_mapping)

        # If filename became known later, allow a future FTPS retry.
        if self.active.resolved_plan is None and self.active.unresolved_reason:
            new_name = normalize_3mf_filename(self.active.gcode_file or self.active.subtask_name or self.active.filename)
            if new_name != "unbekannt.3mf" and ("konnte nicht geladen werden" in self.active.unresolved_reason or "Dateiname noch nicht bekannt" in self.active.unresolved_reason):
                self.active.unresolved_reason = None

        if not self.active.running_logged:
            LOGGER.info(
                "RUNNING fields snapshot (no secrets): state=%s percent=%s has_subtask=%s has_gcode_file=%s tray_now=%s has_ams_mapping=%s",
                status.gcode_state,
                status.mc_percent,
                bool(status.subtask_name),
                bool(status.gcode_file),
                status.tray_now,
                status.ams_mapping is not None,
            )
            self.active.running_logged = True

        # Persist progress.
        try:
            db.update_print_job_state(
                self.conn,
                self.active.job_key,
                state="RUNNING",
                last_percent=self.active.mc_percent,
            )
        except Exception:
            LOGGER.exception("Could not update running job progress")

    async def _load_planned_usage(self, active: ActiveJobState) -> None:
        filename = normalize_3mf_filename(active.gcode_file or active.subtask_name or active.filename)
        unknown_name = filename == "unbekannt.3mf"
        if active.resolved_plan is not None:
            return
        if active.unresolved_reason is not None:
            # Re-resolve if we previously lacked mapping but now have it.
            if active.planned_filaments and active.ams_mapping is not None:
                pass
            # Retry when a real filename arrived after an unknown-name/load failure.
            elif (not unknown_name) and ("konnte nicht geladen werden" in active.unresolved_reason or "unbekannt.3mf" in active.unresolved_reason):
                active.unresolved_reason = None
            else:
                return
        if unknown_name and not active.planned_filaments:
            active.unresolved_reason = "Dateiname noch nicht bekannt (wird nachgezogen, sobald gcode_file/subtask_name vorliegt)"
            return
        try:
            xml = await asyncio.to_thread(
                bambu_ftps.download_slice_info_xml,
                host=self.cfg.p1s_ip,
                port=self.cfg.p1s_ftps_port,
                access_code=self.cfg.p1s_access_code,
                remote_3mf_path=f"/cache/{filename}",
            )
        except Exception as exc:
            active.unresolved_reason = f"slice_info.config konnte nicht geladen werden ({exc.__class__.__name__})"
            LOGGER.warning("Could not fetch slice_info for %s: %s", filename, exc)
            return

        try:
            usages = bambu_ftps.parse_slice_info(xml, plate_index=active.plate_index)
        except Exception as exc:
            active.unresolved_reason = f"slice_info.config konnte nicht geparst werden ({exc.__class__.__name__})"
            LOGGER.warning("Could not parse slice_info for %s: %s", filename, exc)
            return

        active.planned_filaments = [
            {
                "id": u.filament_id,
                "used_g": u.used_g,
                "type": u.filament_type,
                "color": u.color,
                "tray_info_idx": u.tray_info_idx,
            }
            for u in usages
        ]
        plan, reason = resolve_planned_usage(active.planned_filaments, ams_mapping=active.ams_mapping, tray_now=active.tray_now)
        active.resolved_plan = plan
        active.unresolved_reason = reason

    async def _handle_finish(self, status: bambu_mqtt.BambuStatus) -> None:
        if self.active is None:
            LOGGER.info("FINISH observed without active job; ignoring")
            return
        active = self.active
        active.gcode_state = "FINISH"
        active.mc_percent = 100
        await self._load_planned_usage(active)
        db.update_print_job_state(
            self.conn,
            active.job_key,
            state="FINISH",
            last_percent=100,
            planned_json=json.dumps(active.planned_filaments, ensure_ascii=False) if active.planned_filaments else None,
            finished_at=db.utc_now_iso(),
        )

        if active.resolved_plan is None:
            msg = (
                f"{'[DRY-RUN] ' if self.cfg.dry_run else ''}Druck beendet: {active.filename}\n"
                f"Verbrauch konnte nicht eindeutig zugeordnet werden: {active.unresolved_reason or 'unbekannt'}\n"
                "Bitte manuell prüfen (/status, /bestand)."
            )
            LOGGER.warning("Finished job unresolved: %s", active.unresolved_reason)
            if self.bot:
                await self.bot.notify_allowed_chats(msg)
            self.active = None
            return

        lines = [f"{'[DRY-RUN] ' if self.cfg.dry_run else ''}Druck beendet: {active.filename}"]
        low_stock: list[dict[str, Any]] = []
        for slot_id, grams in active.resolved_plan.items():
            slot = db.get_slot(self.conn, slot_id)
            spool_id = slot.get("spool_id") if slot else None
            if spool_id is None:
                lines.append(f"- {bot_module.slot_label(slot_id)}: {grams:.1f} g (kein Spool zugewiesen)")
                continue
            spool = db.get_spool(self.conn, int(spool_id))
            if spool is None:
                lines.append(f"- {bot_module.slot_label(slot_id)}: {grams:.1f} g (Spule #{spool_id} nicht gefunden)")
                continue
            if self.cfg.dry_run:
                remaining = float(spool["remaining_g"])
                lines.append(
                    f"- {bot_module.slot_label(slot_id)} #{spool_id} {spool['name']}: -{grams:.1f} g (DRY-RUN, Rest unverändert {remaining:.1f} g)"
                )
            else:
                updated = db.book_usage(
                    self.conn,
                    spool_id=int(spool_id),
                    delta_g=-float(grams),
                    source="auto_finish",
                    job_key=active.job_key,
                    note=f"Auto booking for {active.filename}",
                )
                lines.append(
                    f"- {bot_module.slot_label(slot_id)} #{spool_id} {updated['name']}: -{grams:.1f} g (Rest {updated['remaining_g']:.1f} g)"
                )
                if float(updated["remaining_g"]) < float(updated["low_warn_g"]):
                    low_stock.append(updated)

        if not self.cfg.dry_run:
            db.update_print_job_state(self.conn, active.job_key, state="BOOKED", finished_at=db.utc_now_iso())
        else:
            db.update_print_job_state(self.conn, active.job_key, state="FINISH", finished_at=db.utc_now_iso())

        if self.bot:
            await self.bot.notify_allowed_chats("\n".join(lines))
            for sp in low_stock:
                await self.bot.notify_allowed_chats(
                    f"⚠️ Niedriger Filamentbestand: #{sp['id']} {sp['name']} hat nur noch {sp['remaining_g']:.1f} g."
                )
        self.active = None

    async def _handle_failed(self, status: bambu_mqtt.BambuStatus) -> None:
        if self.active is None:
            LOGGER.info("FAILED observed without active job; ignoring")
            return
        active = self.active
        active.gcode_state = (status.gcode_state or "FAILED").upper()
        if status.mc_percent is not None:
            active.mc_percent = max(active.mc_percent, int(status.mc_percent))
        await self._load_planned_usage(active)
        db.update_print_job_state(
            self.conn,
            active.job_key,
            state="FAILED",
            last_percent=active.mc_percent,
            planned_json=json.dumps(active.planned_filaments, ensure_ascii=False) if active.planned_filaments else None,
            finished_at=db.utc_now_iso(),
        )

        if active.resolved_plan is None or len(active.resolved_plan) != 1:
            msg = (
                f"Druck abgebrochen/fehlgeschlagen: {active.filename} ({active.mc_percent}%)\n"
                f"Automatische Schätzung nicht eindeutig möglich: {active.unresolved_reason or 'mehrere Slots/unklare Zuordnung'}\n"
                "Bitte manuell per /wiegen korrigieren oder ignorieren."
            )
            if self.bot:
                await self.bot.notify_allowed_chats(msg)
            self.active = None
            return

        slot_id, planned_g = next(iter(active.resolved_plan.items()))
        estimate_g = max(0.0, float(planned_g) * (float(active.mc_percent) / 100.0))
        slot = db.get_slot(self.conn, slot_id)
        spool_id = slot.get("spool_id") if slot else None
        if spool_id is None:
            if self.bot:
                await self.bot.notify_allowed_chats(
                    f"Druck abgebrochen/fehlgeschlagen: {active.filename} ({active.mc_percent}%).\n"
                    f"Schätzwert {estimate_g:.1f} g für {bot_module.slot_label(slot_id)}, aber kein Spool zugewiesen."
                )
            self.active = None
            return

        if self.bot:
            action = self.bot.pending_actions.create(
                active.job_key,
                kind="failed_booking",
                payload={"spool_id": int(spool_id), "estimate_g": estimate_g, "slot_id": slot_id},
            )
            keyboard = bot_module.build_failed_booking_keyboard(action.token)
            prefix = "[DRY-RUN] " if self.cfg.dry_run else ""
            await self.bot.notify_allowed_chats(
                (
                    f"{prefix}Druck abgebrochen/fehlgeschlagen: {active.filename}\n"
                    f"Fortschritt: {active.mc_percent}%\n"
                    f"Slot: {bot_module.slot_label(slot_id)} / Spule #{spool_id}\n"
                    f"Geplanter Verbrauch: {planned_g:.1f} g, Schätzwert: {estimate_g:.1f} g\n"
                    "Wie soll gebucht werden?"
                ),
                reply_markup=keyboard,
            )
        self.active = None


async def run_async(cfg: config.Config) -> None:
    logging.basicConfig(level=getattr(logging, cfg.log_level.upper(), logging.INFO), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Prevent token leakage in logs from Telegram HTTP client libraries.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    conn = db.connect(cfg.db_path)
    db.init_db(conn)

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bambu_mqtt.BambuStatus] = asyncio.Queue()

    def on_status(status: bambu_mqtt.BambuStatus, _payload: dict[str, Any]) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, status)
        except RuntimeError:
            # Loop is closing.
            pass

    mqtt_client = bambu_mqtt.BambuMqttClient(
        host=cfg.p1s_ip,
        port=cfg.p1s_mqtt_port,
        serial=cfg.p1s_serial,
        access_code=cfg.p1s_access_code,
        on_status=on_status,
    )

    telegram_bot: bot_module.SpoolyBot | None = None
    telegram_task: asyncio.Task[None] | None = None

    if not cfg.telegram_bot_token:
        LOGGER.warning("TELEGRAM_BOT_TOKEN is missing; running without Telegram bot.")
    else:
        telegram_bot = bot_module.SpoolyBot(
            token=cfg.telegram_bot_token,
            allowed_chat_ids=cfg.telegram_allowed_chat_ids,
            conn=conn,
            dry_run=cfg.dry_run,
            status_provider=lambda: {
                "mqtt_connected": mqtt_client.wait_until_connected(timeout=0),
                "gcode_state": mqtt_client.status.gcode_state,
                "mc_percent": mqtt_client.status.mc_percent,
                "print_error": mqtt_client.status.print_error,
                "display_name": normalize_display_name(mqtt_client.status),
                "planned_g": None,
            },
        )
        app = telegram_bot.build_application()
        await app.initialize()
        await app.start()
        if app.updater is None:
            raise RuntimeError("Telegram application updater is not available")
        await app.updater.start_polling(drop_pending_updates=True)
        telegram_task = asyncio.current_task()  # placeholder not used

    controller = SpoolyController(cfg, conn, telegram_bot=telegram_bot)
    mqtt_client.start()

    stop_event = asyncio.Event()

    def _request_stop() -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except NotImplementedError:
            pass

    async def consume() -> None:
        while not stop_event.is_set():
            try:
                status = await asyncio.wait_for(queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            try:
                await controller.handle_status(status)
            except Exception:
                LOGGER.exception("Error while handling printer status")

    consume_task = asyncio.create_task(consume())
    await stop_event.wait()
    consume_task.cancel()
    try:
        await consume_task
    except asyncio.CancelledError:
        pass

    mqtt_client.stop()
    if telegram_bot and telegram_bot.application:
        app = telegram_bot.application
        if app.updater:
            await app.updater.stop()
        await app.stop()
        await app.shutdown()
    conn.close()


def main() -> int:
    try:
        cfg = config.load_config(require_telegram=False)
    except Exception as exc:
        logging.basicConfig(level=logging.ERROR)
        LOGGER.error("Configuration error: %s", exc)
        return 2

    try:
        asyncio.run(run_async(cfg))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
