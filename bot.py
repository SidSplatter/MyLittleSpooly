"""Telegram bot commands and callback handling for My Little Spooly."""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import db

LOGGER = logging.getLogger(__name__)

# Callback data prefixes (must stay short; Telegram limit is 64 bytes).
CB_PREFIX = "a"  # action


@dataclass
class PendingAction:
    token: str
    job_key: str
    kind: str  # "failed_booking" | "slot_mapping"
    payload: dict[str, Any] = field(default_factory=dict)


class PendingActionStore:
    """In-memory mapping between short callback tokens and full job keys."""

    def __init__(self) -> None:
        self._by_token: dict[str, PendingAction] = {}
        self._by_job_key: dict[str, str] = {}

    def create(self, job_key: str, kind: str, payload: dict[str, Any] | None = None) -> PendingAction:
        existing = self._by_job_key.get(job_key)
        if existing and existing in self._by_token:
            action = self._by_token[existing]
            action.payload = payload or {}
            action.kind = kind
            return action
        token = secrets.token_hex(4)  # 8 chars, short
        action = PendingAction(token=token, job_key=job_key, kind=kind, payload=payload or {})
        self._by_token[token] = action
        self._by_job_key[job_key] = token
        return action

    def get(self, token: str) -> PendingAction | None:
        return self._by_token.get(token)

    def pop(self, token: str) -> PendingAction | None:
        action = self._by_token.pop(token, None)
        if action:
            self._by_job_key.pop(action.job_key, None)
        return action


def encode_callback(token: str, action: str) -> str:
    data = f"{CB_PREFIX}:{token}:{action}"
    if len(data.encode("utf-8")) > 64:
        raise ValueError("callback_data exceeds Telegram 64-byte limit")
    return data


def decode_callback(data: str) -> tuple[str, str] | None:
    parts = (data or "").split(":", 2)
    if len(parts) != 3 or parts[0] != CB_PREFIX:
        return None
    return parts[1], parts[2]


def slot_label(slot_id: int) -> str:
    if 0 <= slot_id <= 3:
        return f"AMS {slot_id + 1}"
    if slot_id == 254:
        return "Aussenspule"
    return f"Slot {slot_id}"


def parse_slot_arg(value: str) -> int:
    raw = value.strip().lower()
    if raw in {"ext", "extern", "external", "aussen", "aussenspule"}:
        return 254
    num = int(raw)
    # Accept user-facing AMS 1-4.
    if 1 <= num <= 4:
        return num - 1
    if num in {0, 1, 2, 3, 254}:
        return num
    raise ValueError("Invalid slot")


def format_progress_bar(remaining_g: float, initial_g: float, width: int = 10) -> str:
    initial = initial_g if initial_g > 0 else 1.0
    ratio = max(0.0, min(1.0, remaining_g / initial))
    filled = int(round(ratio * width))
    return "█" * filled + "░" * (width - filled)


def format_spool_line(spool: dict[str, Any], slot_id: int | None = None) -> str:
    bar = format_progress_bar(float(spool["remaining_g"]), float(spool["initial_g"]))
    pct = 0.0
    if float(spool["initial_g"]) > 0:
        pct = max(0.0, min(100.0, (float(spool["remaining_g"]) / float(spool["initial_g"])) * 100))
    warn = " ⚠️" if float(spool["remaining_g"]) < float(spool["low_warn_g"]) else ""
    slot_txt = slot_label(slot_id) if slot_id is not None else "Lager"
    color = f" {spool['color']}" if spool.get("color") else ""
    brand = f"{spool['brand']} " if spool.get("brand") else ""
    return (
        f"#{spool['id']} {brand}{spool['name']}{color} ({spool['material']})\n"
        f"  {bar} {spool['remaining_g']:.1f} g / {spool['initial_g']:.0f} g ({pct:.0f}%) [{slot_txt}]{warn}"
    )


def parse_neu_args(text: str) -> dict[str, Any]:
    # Syntax: /neu Name | Marke | Material | Farbe | Netto_g | optional Tara_g
    payload = text.partition(" ")[2].strip()
    parts = [p.strip() for p in payload.split("|")]
    if len(parts) < 5:
        raise ValueError("Syntax: /neu Name | Marke | Material | Farbe | Netto_g | optional Tara_g")
    name, brand, material, color, net = parts[:5]
    tare = parts[5] if len(parts) > 5 else ""
    if not name or not material or not net:
        raise ValueError("Name, Material und Netto_g sind Pflichtfelder.")
    return {
        "name": name,
        "brand": brand or None,
        "material": material,
        "color": color or None,
        "initial_g": float(net),
        "remaining_g": float(net),
        "tare_g": float(tare) if tare else None,
    }


def build_failed_booking_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Schätzwert buchen", callback_data=encode_callback(token, "est")),
                InlineKeyboardButton("Nachgewogen (g)", callback_data=encode_callback(token, "weigh")),
            ],
            [InlineKeyboardButton("Ignorieren", callback_data=encode_callback(token, "ign"))],
        ]
    )


class SpoolyBot:
    def __init__(
        self,
        *,
        token: str,
        allowed_chat_ids: set[int],
        conn,
        dry_run: bool = False,
        status_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.token = token
        self.allowed_chat_ids = set(allowed_chat_ids)
        self.conn = conn
        self.dry_run = dry_run
        self.status_provider = status_provider or (lambda: {})
        self.pending_actions = PendingActionStore()
        self._pending_weight_token_by_chat: dict[int, str] = {}
        self.application: Application | None = None

    def is_allowed(self, chat_id: int | None) -> bool:
        return chat_id is not None and int(chat_id) in self.allowed_chat_ids

    async def reject_if_unauthorized(self, update: Update) -> bool:
        chat = update.effective_chat
        chat_id = chat.id if chat else None
        if self.is_allowed(chat_id):
            return False
        LOGGER.warning("Rejected unauthorized Telegram chat_id=%s", chat_id)
        return True

    def build_application(self) -> Application:
        app = ApplicationBuilder().token(self.token).build()
        app.add_handler(CommandHandler("start", self.cmd_help))
        app.add_handler(CommandHandler("help", self.cmd_help))
        app.add_handler(CommandHandler("bestand", self.cmd_bestand))
        app.add_handler(CommandHandler("slot", self.cmd_slot))
        app.add_handler(CommandHandler("neu", self.cmd_neu))
        app.add_handler(CommandHandler("wiegen", self.cmd_wiegen))
        app.add_handler(CommandHandler("tara", self.cmd_tara))
        app.add_handler(CommandHandler("leer", self.cmd_leer))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CommandHandler("verlauf", self.cmd_verlauf))
        app.add_handler(CommandHandler("cancel", self.cmd_cancel))
        app.add_handler(CallbackQueryHandler(self.on_callback))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text))
        self.application = app
        return app

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_unauthorized(update):
            return
        msg = (
            "My Little Spooly Befehle:\n"
            "/bestand – Spulenbestand und Slots\n"
            "/slot – Slot-Belegung anzeigen oder setzen (/slot 1 4, /slot ext 4, /slot 1 leer)\n"
            "/neu – Neue Spule (/neu Name | Marke | Material | Farbe | Netto_g | optional Tara_g)\n"
            "/tara – Leergewicht setzen/korrigieren (/tara 4 250)\n"
            "/wiegen – Bruttogewicht korrigieren (/wiegen 4 642)\n"
            "/leer – Spule archivieren (/leer 4)\n"
            "/status – P1S/MQTT/Job-Status\n"
            "/verlauf – Letzte 10 Buchungen\n"
            "/cancel – Laufende Gewichtseingabe abbrechen"
        )
        if self.dry_run:
            msg += "\n\nHinweis: DRY_RUN ist aktiv. Automatische Abbuchungen werden nur simuliert."
        await update.effective_message.reply_text(msg)

    async def cmd_bestand(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_unauthorized(update):
            return
        spools = db.list_spools(self.conn)
        slots = db.list_slots(self.conn)
        slot_by_spool = {s["spool_id"]: s["slot_id"] for s in slots if s.get("spool_id") is not None}
        if not spools:
            await update.effective_message.reply_text("Keine aktiven Spulen vorhanden. Lege eine mit /neu an.")
            return
        lines = [format_spool_line(sp, slot_by_spool.get(sp["id"])) for sp in spools]
        await update.effective_message.reply_text("\n\n".join(lines))

    async def cmd_slot(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_unauthorized(update):
            return
        args = context.args
        if not args:
            slots = db.list_slots(self.conn)
            if not slots:
                await update.effective_message.reply_text("Keine Slot-Zuweisungen vorhanden.")
                return
            lines = []
            for s in slots:
                if s.get("spool_id") is None:
                    lines.append(f"{slot_label(int(s['slot_id']))}: leer")
                else:
                    lines.append(f"{slot_label(int(s['slot_id']))}: #{s['spool_id']} {s.get('spool_name') or ''}")
            await update.effective_message.reply_text("\n".join(lines))
            return
        if len(args) != 2:
            await update.effective_message.reply_text("Syntax: /slot <1-4|ext> <spool_id|leer>")
            return
        try:
            slot_id = parse_slot_arg(args[0])
            spool_arg = args[1].strip().lower()
            spool_id = None if spool_arg in {"leer", "none", "frei"} else int(spool_arg)
            db.assign_slot(self.conn, slot_id, spool_id)
        except Exception as exc:
            await update.effective_message.reply_text(f"Slot konnte nicht gesetzt werden: {exc}")
            return
        if spool_id is None:
            await update.effective_message.reply_text(f"{slot_label(slot_id)} wurde freigegeben.")
        else:
            await update.effective_message.reply_text(f"{slot_label(slot_id)} ist jetzt Spule #{spool_id} zugewiesen.")

    async def cmd_neu(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_unauthorized(update):
            return
        try:
            data = parse_neu_args(update.effective_message.text or "")
            spool_id = db.add_spool(self.conn, **data, low_warn_g=150.0)
        except Exception as exc:
            await update.effective_message.reply_text(f"Spule konnte nicht angelegt werden: {exc}")
            return
        await update.effective_message.reply_text(
            f"Spule #{spool_id} angelegt: {data['name']} ({data['material']}), {data['initial_g']:.1f} g netto."
        )

    async def cmd_wiegen(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_unauthorized(update):
            return
        args = context.args
        if len(args) != 2:
            await update.effective_message.reply_text("Syntax: /wiegen <spool_id> <brutto_g>")
            return
        try:
            spool_id = int(args[0])
            gross_g = float(args[1])
            updated = db.set_remaining_by_gross_weight(self.conn, spool_id=spool_id, gross_g=gross_g)
        except Exception as exc:
            msg = str(exc)
            if "tare_g is not set" in msg:
                msg = f"Für diese Spule ist kein Tara-Gewicht gesetzt. Bitte zuerst /tara {args[0]} <tara_g> setzen."
            await update.effective_message.reply_text(f"Gewicht konnte nicht übernommen werden: {msg}")
            return
        await update.effective_message.reply_text(
            f"Spule #{spool_id} aktualisiert. Neues Restgewicht: {updated['remaining_g']:.1f} g."
        )

    async def cmd_tara(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_unauthorized(update):
            return
        args = context.args
        if len(args) != 2:
            await update.effective_message.reply_text("Syntax: /tara <spool_id> <tara_g>")
            return
        try:
            spool_id = int(args[0])
            tare_g = float(args[1])
            updated = db.set_tare_g(self.conn, spool_id=spool_id, tare_g=tare_g)
        except Exception as exc:
            await update.effective_message.reply_text(f"Tara konnte nicht gesetzt werden: {exc}")
            return
        await update.effective_message.reply_text(
            f"Tara für Spule #{spool_id} gesetzt: {updated['tare_g']:.1f} g."
        )

    async def cmd_leer(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_unauthorized(update):
            return
        args = context.args
        if len(args) != 1:
            await update.effective_message.reply_text("Syntax: /leer <spool_id>")
            return
        try:
            spool_id = int(args[0])
            db.archive_spool(self.conn, spool_id, clear_slot=True)
        except Exception as exc:
            await update.effective_message.reply_text(f"Spule konnte nicht archiviert werden: {exc}")
            return
        await update.effective_message.reply_text(f"Spule #{spool_id} wurde archiviert und allfällige Slots wurden freigegeben.")

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_unauthorized(update):
            return
        st = self.status_provider() or {}
        lines = [
            "Status My Little Spooly:",
            f"MQTT verbunden: {'ja' if st.get('mqtt_connected') else 'nein'}",
            f"Druckstatus: {st.get('gcode_state') or 'unbekannt'}",
            f"Datei: {st.get('display_name') or '-'}",
            f"Fortschritt: {st.get('mc_percent') if st.get('mc_percent') is not None else '-'}%",
            f"Letzter Fehlercode: {st.get('print_error') if st.get('print_error') is not None else '-'}",
            f"DRY_RUN: {'aktiv' if self.dry_run else 'inaktiv'}",
        ]
        planned = st.get("planned_g")
        if planned is not None:
            lines.append(f"Geplanter Verbrauch: {planned:.1f} g")
        await update.effective_message.reply_text("\n".join(lines))

    async def cmd_verlauf(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_unauthorized(update):
            return
        rows = db.list_usage_log(self.conn, limit=10)
        if not rows:
            await update.effective_message.reply_text("Noch keine Buchungen vorhanden.")
            return
        lines = []
        for r in rows:
            sign = "+" if float(r["delta_g"]) > 0 else ""
            lines.append(
                f"#{r['id']} {r['created_at']} | #{r['spool_id']} {r.get('spool_name') or ''} | {sign}{float(r['delta_g']):.1f} g | {r['source']}"
            )
        await update.effective_message.reply_text("\n".join(lines))

    async def cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_unauthorized(update):
            return
        chat_id = update.effective_chat.id
        if self._pending_weight_token_by_chat.pop(chat_id, None):
            await update.effective_message.reply_text("Eingabe abgebrochen.")
        else:
            await update.effective_message.reply_text("Keine offene Eingabe.")

    async def on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_unauthorized(update):
            return
        chat_id = update.effective_chat.id
        token = self._pending_weight_token_by_chat.get(chat_id)
        if not token:
            return
        text = (update.effective_message.text or "").strip().replace(",", ".")
        try:
            gross_g = float(text)
        except ValueError:
            await update.effective_message.reply_text("Bitte ein gültiges Bruttogewicht in Gramm senden (z. B. 642) oder /cancel.")
            return
        action = self.pending_actions.get(token)
        if action is None:
            self._pending_weight_token_by_chat.pop(chat_id, None)
            await update.effective_message.reply_text("Die Anfrage ist nicht mehr aktiv.")
            return
        payload = action.payload
        spool_id = payload.get("spool_id")
        if spool_id is None:
            await update.effective_message.reply_text("Keine Spule für diese Anfrage gefunden.")
            return
        try:
            updated = db.set_remaining_by_gross_weight(
                self.conn,
                spool_id=int(spool_id),
                gross_g=gross_g,
                source="manual_weigh",
                job_key=action.job_key,
                note="Manual weight after failed/cancelled print",
            )
            db.update_print_job_state(self.conn, action.job_key, state="BOOKED", finished_at=db.utc_now_iso())
        except Exception as exc:
            await update.effective_message.reply_text(f"Gewicht konnte nicht verbucht werden: {exc}")
            return
        self._pending_weight_token_by_chat.pop(chat_id, None)
        self.pending_actions.pop(token)
        await update.effective_message.reply_text(
            f"Nachgewogenes Restgewicht für Spule #{spool_id} übernommen: {updated['remaining_g']:.1f} g."
        )

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_unauthorized(update):
            return
        query = update.callback_query
        if query is None:
            return
        await query.answer()
        decoded = decode_callback(query.data or "")
        if not decoded:
            return
        token, action = decoded
        pending = self.pending_actions.get(token)
        if pending is None:
            await query.edit_message_text("Diese Aktion ist nicht mehr gültig.")
            return
        if pending.kind == "failed_booking":
            await self._handle_failed_booking_callback(query, pending, action)

    async def _handle_failed_booking_callback(self, query, pending: PendingAction, action: str) -> None:
        payload = pending.payload
        spool_id = payload.get("spool_id")
        estimate_g = float(payload.get("estimate_g", 0.0))
        if action == "ign":
            db.update_print_job_state(self.conn, pending.job_key, state="IGNORED", finished_at=db.utc_now_iso())
            self.pending_actions.pop(pending.token)
            await query.edit_message_text("Abbruch wurde ignoriert. Kein Verbrauch gebucht.")
            return
        if action == "est":
            if self.dry_run:
                db.update_print_job_state(self.conn, pending.job_key, state="IGNORED", finished_at=db.utc_now_iso())
                self.pending_actions.pop(pending.token)
                await query.edit_message_text(
                    f"[DRY-RUN] Schätzwert ({estimate_g:.1f} g) wurde NICHT abgebucht."
                )
                return
            try:
                updated = db.book_usage(
                    self.conn,
                    spool_id=int(spool_id),
                    delta_g=-estimate_g,
                    source="auto_est",
                    job_key=pending.job_key,
                    note="Estimated usage after failed/cancelled print",
                )
                db.update_print_job_state(self.conn, pending.job_key, state="BOOKED", finished_at=db.utc_now_iso())
            except Exception as exc:
                await query.edit_message_text(f"Schätzwert konnte nicht gebucht werden: {exc}")
                return
            self.pending_actions.pop(pending.token)
            await query.edit_message_text(
                f"Schätzwert gebucht: -{estimate_g:.1f} g für Spule #{spool_id}. Neuer Rest: {updated['remaining_g']:.1f} g."
            )
            return
        if action == "weigh":
            chat_id = query.message.chat.id if query.message and query.message.chat else None
            if chat_id is None:
                await query.edit_message_text("Chat konnte nicht ermittelt werden.")
                return
            self._pending_weight_token_by_chat[int(chat_id)] = pending.token
            await query.edit_message_text(
                f"Bitte sende das aktuelle Bruttogewicht (in Gramm) für Spule #{spool_id}. "
                f"Schätzwert wäre {estimate_g:.1f} g. Mit /cancel abbrechen."
            )
            return

    async def send_message(self, chat_id: int, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
        if self.application is None:
            raise RuntimeError("Telegram application not initialized")
        await self.application.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)

    async def notify_allowed_chats(self, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
        for chat_id in sorted(self.allowed_chat_ids):
            try:
                await self.send_message(chat_id, text, reply_markup=reply_markup)
            except Exception:
                LOGGER.exception("Failed to send Telegram message to an allowed chat")
