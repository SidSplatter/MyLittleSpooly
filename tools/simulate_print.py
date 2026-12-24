#!/usr/bin/env python3
"""Offline simulator for My Little Spooly state machine scenarios."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bambu_mqtt
import bot as bot_module
import config
import db
import main


REAL_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "sample_real_print_slice_info.config"


def make_cfg(db_path: Path, dry_run: bool = False) -> config.Config:
    return config.Config(
        p1s_ip="127.0.0.1",
        p1s_serial="SIM",
        p1s_access_code="SIM",
        p1s_ftps_port=990,
        p1s_mqtt_port=8883,
        telegram_bot_token="",
        telegram_allowed_chat_ids=set(),
        db_path=db_path,
        default_low_warn_g=150.0,
        log_level="WARNING",
        dry_run=dry_run,
    )


class FakeBot:
    def __init__(self) -> None:
        self.messages: list[str] = []
        self.pending_actions = bot_module.PendingActionStore()

    async def notify_allowed_chats(self, text: str, reply_markup=None) -> None:
        self.messages.append(text)


def status(**kwargs):
    return bambu_mqtt.BambuStatus(**kwargs)


async def scenario_normal_print() -> None:
    with tempfile.TemporaryDirectory() as td:
        conn = db.connect(Path(td) / "sim.db")
        db.init_db(conn)
        spool_id = db.add_spool(conn, name="PLA Weiss", material="PLA", initial_g=1000.0, remaining_g=1000.0, low_warn_g=150.0)
        db.assign_slot(conn, 0, spool_id)
        controller = main.SpoolyController(make_cfg(Path(td) / "sim.db", False), conn, telegram_bot=FakeBot())
        xml = REAL_FIXTURE.read_text(encoding="utf-8")
        with patch("main.bambu_ftps.download_slice_info_xml", return_value=xml):
            await controller.handle_status(status(gcode_state="RUNNING", mc_percent=5, subtask_name="Fenster.3mf", gcode_file="Fenster_Schanier_Abdeckung01.3mf", tray_now=0))
            await controller.handle_status(status(gcode_state="PAUSE", mc_percent=50, tray_now=0))
            await controller.handle_status(status(gcode_state="RUNNING", mc_percent=60, tray_now=0))
            await controller.handle_status(status(gcode_state="FINISH", mc_percent=100, tray_now=0))
        spool = db.get_spool(conn, spool_id)
        assert spool is not None
        assert abs(spool["remaining_g"] - 994.53) < 0.01, spool["remaining_g"]
        logs = db.list_usage_log(conn)
        assert len(logs) == 1 and logs[0]["source"] == "auto_finish"
        conn.close()


async def scenario_late_filename() -> None:
    with tempfile.TemporaryDirectory() as td:
        conn = db.connect(Path(td) / "sim.db")
        db.init_db(conn)
        spool_id = db.add_spool(conn, name="PLA Weiss", material="PLA", initial_g=1000.0, remaining_g=1000.0)
        db.assign_slot(conn, 0, spool_id)
        fake_bot = FakeBot()
        controller = main.SpoolyController(make_cfg(Path(td) / "sim.db", False), conn, telegram_bot=fake_bot)
        xml = REAL_FIXTURE.read_text(encoding="utf-8")
        with patch("main.bambu_ftps.download_slice_info_xml", return_value=xml):
            await controller.handle_status(status(gcode_state="RUNNING", mc_percent=1, tray_now=0))  # no filename yet
            await controller.handle_status(status(gcode_state="RUNNING", mc_percent=20, gcode_file="Fenster_Schanier_Abdeckung01.3mf", tray_now=0))
            await controller.handle_status(status(gcode_state="FINISH", mc_percent=100, tray_now=0))
        spool = db.get_spool(conn, spool_id)
        assert abs(spool["remaining_g"] - 994.53) < 0.01
        conn.close()


async def scenario_failed_estimate() -> None:
    with tempfile.TemporaryDirectory() as td:
        conn = db.connect(Path(td) / "sim.db")
        db.init_db(conn)
        spool_id = db.add_spool(conn, name="PLA Weiss", material="PLA", initial_g=1000.0, remaining_g=1000.0)
        db.assign_slot(conn, 0, spool_id)
        fake_bot = FakeBot()
        controller = main.SpoolyController(make_cfg(Path(td) / "sim.db", False), conn, telegram_bot=fake_bot)
        xml = REAL_FIXTURE.read_text(encoding="utf-8")
        with patch("main.bambu_ftps.download_slice_info_xml", return_value=xml):
            await controller.handle_status(status(gcode_state="RUNNING", mc_percent=10, subtask_name="Fenster.3mf", tray_now=0))
            await controller.handle_status(status(gcode_state="FAILED", mc_percent=42, tray_now=0))
        spool = db.get_spool(conn, spool_id)
        assert abs(spool["remaining_g"] - 1000.0) < 0.01  # no auto 100%
        assert fake_bot.messages
        msg = fake_bot.messages[-1]
        # 5.47 * 42% = 2.2974
        assert "2.3 g" in msg or "2.30 g" in msg or "2.297" in msg
        conn.close()


async def scenario_multicolor_unresolved() -> None:
    with tempfile.TemporaryDirectory() as td:
        conn = db.connect(Path(td) / "sim.db")
        db.init_db(conn)
        s1 = db.add_spool(conn, name="A", material="PLA", initial_g=1000.0, remaining_g=1000.0)
        s2 = db.add_spool(conn, name="B", material="PLA", initial_g=1000.0, remaining_g=1000.0)
        db.assign_slot(conn, 0, s1)
        db.assign_slot(conn, 1, s2)
        fake_bot = FakeBot()
        controller = main.SpoolyController(make_cfg(Path(td) / "sim.db", False), conn, telegram_bot=fake_bot)
        xml = """<config><plate><metadata key="index" value="1"/>
          <filament id="1" type="PLA" used_g="5.0" used_m="1.0" />
          <filament id="2" type="PLA" used_g="3.0" used_m="1.0" />
        </plate></config>"""
        with patch("main.bambu_ftps.download_slice_info_xml", return_value=xml):
            await controller.handle_status(status(gcode_state="RUNNING", mc_percent=1, subtask_name="multi.3mf", ams_mapping=[0, 255]))
            await controller.handle_status(status(gcode_state="FINISH", mc_percent=100, ams_mapping=[0, 255]))
        assert abs(db.get_spool(conn, s1)["remaining_g"] - 1000.0) < 0.01
        assert abs(db.get_spool(conn, s2)["remaining_g"] - 1000.0) < 0.01
        assert any("nicht eindeutig" in m for m in fake_bot.messages)
        conn.close()


async def scenario_restart_dedupe() -> None:
    with tempfile.TemporaryDirectory() as td:
        conn = db.connect(Path(td) / "sim.db")
        db.init_db(conn)
        spool_id = db.add_spool(conn, name="PLA Weiss", material="PLA", initial_g=1000.0, remaining_g=1000.0)
        db.assign_slot(conn, 0, spool_id)
        xml = """<config><plate><metadata key="index" value="1"/><filament id="1" type="PLA" used_g="10.0" used_m="1.0" /></plate></config>"""
        c1 = main.SpoolyController(make_cfg(Path(td) / "sim.db", False), conn, telegram_bot=FakeBot())
        with patch("main.bambu_ftps.download_slice_info_xml", return_value=xml):
            await c1.handle_status(status(gcode_state="RUNNING", mc_percent=10, subtask_name="same.3mf", tray_now=0))
            await c1.handle_status(status(gcode_state="FINISH", mc_percent=100, tray_now=0))
            # Duplicate finish after restart/new controller should not book again.
            c2 = main.SpoolyController(make_cfg(Path(td) / "sim.db", False), conn, telegram_bot=FakeBot())
            await c2.handle_status(status(gcode_state="FINISH", mc_percent=100, tray_now=0))
        spool = db.get_spool(conn, spool_id)
        assert abs(spool["remaining_g"] - 990.0) < 0.01
        logs = db.list_usage_log(conn)
        assert len(logs) == 1
        conn.close()


async def main_async() -> int:
    scenarios = [
        ("normal_print_pause_resume_finish", scenario_normal_print),
        ("late_gcode_file", scenario_late_filename),
        ("failed_estimate_42_percent", scenario_failed_estimate),
        ("multicolor_unresolved_255", scenario_multicolor_unresolved),
        ("restart_dedupe", scenario_restart_dedupe),
    ]
    failures = 0
    for name, fn in scenarios:
        try:
            await fn()
            print(f"[PASS] {name}")
        except Exception as exc:
            failures += 1
            print(f"[FAIL] {name}: {exc}")
    if failures:
        print(f"\n{failures} scenario(s) failed.")
        return 1
    print(f"\nAll {len(scenarios)} scenarios passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async()))
