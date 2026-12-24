import unittest
from unittest.mock import AsyncMock, patch

import bambu_mqtt
import bot as bot_module
import config
import db
import main


def make_cfg(dry_run: bool = False) -> config.Config:
    return config.Config(
        p1s_ip="127.0.0.1",
        p1s_serial="SERIAL",
        p1s_access_code="CODE",
        p1s_ftps_port=990,
        p1s_mqtt_port=8883,
        telegram_bot_token="",
        telegram_allowed_chat_ids=set(),
        db_path=":memory:",
        default_low_warn_g=150.0,
        log_level="INFO",
        dry_run=dry_run,
    )


class FakeBot:
    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.pending_actions = bot_module.PendingActionStore()

    async def notify_allowed_chats(self, text: str, reply_markup=None) -> None:
        self.messages.append({"text": text, "reply_markup": reply_markup})


class StateMachineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.conn = db.connect(":memory:")
        db.init_db(self.conn)

    async def asyncTearDown(self) -> None:
        self.conn.close()

    def _status(self, **kwargs):
        return bambu_mqtt.BambuStatus(**kwargs)

    async def test_finish_dry_run_does_not_book(self) -> None:
        cfg = make_cfg(dry_run=True)
        spool_id = db.add_spool(self.conn, name="S1", material="PLA", initial_g=1000.0, remaining_g=1000.0, low_warn_g=150.0)
        db.assign_slot(self.conn, 0, spool_id)
        fake_bot = FakeBot()
        controller = main.SpoolyController(cfg, self.conn, telegram_bot=fake_bot)

        with open("tests/fixtures/sample_real_print_slice_info.config", "r", encoding="utf-8") as fh:
            xml = fh.read()
        with patch("main.bambu_ftps.download_slice_info_xml", return_value=xml):
            await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=10, subtask_name="Fenster.3mf", tray_now=0))
            await controller.handle_status(self._status(gcode_state="FINISH", mc_percent=100, tray_now=0))

        spool = db.get_spool(self.conn, spool_id)
        assert spool is not None
        self.assertAlmostEqual(spool["remaining_g"], 1000.0)
        self.assertTrue(any("[DRY-RUN]" in m["text"] for m in fake_bot.messages))
        jobs = self.conn.execute("SELECT * FROM print_jobs").fetchall()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["state"], "FINISH")

    async def test_finish_books_and_warns_low_stock(self) -> None:
        cfg = make_cfg(dry_run=False)
        spool_id = db.add_spool(self.conn, name="S1", material="PLA", initial_g=10.0, remaining_g=10.0, low_warn_g=150.0)
        db.assign_slot(self.conn, 0, spool_id)
        fake_bot = FakeBot()
        controller = main.SpoolyController(cfg, self.conn, telegram_bot=fake_bot)

        xml = """<config><plate><metadata key="index" value="1"/><filament id="1" type="PLA" used_g="5.47" used_m="1.0" /></plate></config>"""
        with patch("main.bambu_ftps.download_slice_info_xml", return_value=xml):
            await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=5, subtask_name="x.3mf", tray_now=0))
            await controller.handle_status(self._status(gcode_state="FINISH", mc_percent=100, tray_now=0))

        spool = db.get_spool(self.conn, spool_id)
        assert spool is not None
        self.assertAlmostEqual(spool["remaining_g"], 4.53, places=2)
        logs = db.list_usage_log(self.conn)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["source"], "auto_finish")
        self.assertTrue(any("Niedriger Filamentbestand" in m["text"] for m in fake_bot.messages))

    async def test_failed_asks_for_estimate_no_auto_100(self) -> None:
        cfg = make_cfg(dry_run=False)
        spool_id = db.add_spool(self.conn, name="S1", material="PLA", initial_g=1000.0, remaining_g=1000.0, low_warn_g=150.0)
        db.assign_slot(self.conn, 0, spool_id)
        fake_bot = FakeBot()
        controller = main.SpoolyController(cfg, self.conn, telegram_bot=fake_bot)

        xml = """<config><plate><metadata key="index" value="1"/><filament id="1" type="PLA" used_g="10.0" used_m="1.0" /></plate></config>"""
        with patch("main.bambu_ftps.download_slice_info_xml", return_value=xml):
            await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=40, subtask_name="x.3mf", tray_now=0))
            await controller.handle_status(self._status(gcode_state="FAILED", mc_percent=40, tray_now=0))

        spool = db.get_spool(self.conn, spool_id)
        assert spool is not None
        self.assertAlmostEqual(spool["remaining_g"], 1000.0)  # no auto booking
        self.assertTrue(fake_bot.messages)
        msg = fake_bot.messages[-1]
        self.assertIn("Schätzwert: 4.0 g", msg["text"])
        self.assertIsNotNone(msg["reply_markup"])

    async def test_dedupe_does_not_double_book(self) -> None:
        cfg = make_cfg(dry_run=False)
        spool_id = db.add_spool(self.conn, name="S1", material="PLA", initial_g=1000.0, remaining_g=1000.0, low_warn_g=150.0)
        db.assign_slot(self.conn, 0, spool_id)
        fake_bot = FakeBot()
        controller = main.SpoolyController(cfg, self.conn, telegram_bot=fake_bot)
        xml = """<config><plate><metadata key="index" value="1"/><filament id="1" type="PLA" used_g="10.0" used_m="1.0" /></plate></config>"""
        with patch("main.bambu_ftps.download_slice_info_xml", return_value=xml):
            await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=5, subtask_name="same.3mf", tray_now=0))
            await controller.handle_status(self._status(gcode_state="FINISH", mc_percent=100, tray_now=0))
            # Simulate duplicate finish event / re-processing same job key already booked
            # Create controller again but job is BOOKED; no active job means it should ignore.
            controller2 = main.SpoolyController(cfg, self.conn, telegram_bot=fake_bot)
            await controller2.handle_status(self._status(gcode_state="FINISH", mc_percent=100, tray_now=0))

        spool = db.get_spool(self.conn, spool_id)
        assert spool is not None
        self.assertAlmostEqual(spool["remaining_g"], 990.0)
        logs = db.list_usage_log(self.conn)
        self.assertEqual(len(logs), 1)

    async def test_multicolor_mapping_resolution(self) -> None:
        cfg = make_cfg(dry_run=False)
        spool_a = db.add_spool(self.conn, name="A", material="PLA", initial_g=1000.0, remaining_g=1000.0)
        spool_b = db.add_spool(self.conn, name="B", material="PLA", initial_g=1000.0, remaining_g=1000.0)
        db.assign_slot(self.conn, 0, spool_a)  # AMS1
        db.assign_slot(self.conn, 1, spool_b)  # AMS2
        fake_bot = FakeBot()
        controller = main.SpoolyController(cfg, self.conn, telegram_bot=fake_bot)

        xml = """<config><plate><metadata key="index" value="1"/>
          <filament id="1" type="PLA" used_g="5.0" used_m="1.0" />
          <filament id="2" type="PLA" used_g="3.0" used_m="1.0" />
        </plate></config>"""
        # filament id 1 -> ams_mapping[0]=0, filament id 2 -> ams_mapping[1]=1
        with patch("main.bambu_ftps.download_slice_info_xml", return_value=xml):
            await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=1, subtask_name="multi.3mf", ams_mapping=[0, 1]))
            await controller.handle_status(self._status(gcode_state="FINISH", mc_percent=100, ams_mapping=[0, 1]))

        self.assertAlmostEqual(db.get_spool(self.conn, spool_a)["remaining_g"], 995.0)
        self.assertAlmostEqual(db.get_spool(self.conn, spool_b)["remaining_g"], 997.0)

    async def test_multicolor_unresolved_does_not_guess(self) -> None:
        cfg = make_cfg(dry_run=False)
        spool_a = db.add_spool(self.conn, name="A", material="PLA", initial_g=1000.0, remaining_g=1000.0)
        db.assign_slot(self.conn, 0, spool_a)
        fake_bot = FakeBot()
        controller = main.SpoolyController(cfg, self.conn, telegram_bot=fake_bot)
        xml = """<config><plate><metadata key="index" value="1"/>
          <filament id="1" type="PLA" used_g="5.0" used_m="1.0" />
          <filament id="2" type="PLA" used_g="3.0" used_m="1.0" />
        </plate></config>"""
        with patch("main.bambu_ftps.download_slice_info_xml", return_value=xml):
            await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=1, subtask_name="multi.3mf", ams_mapping=[0, 255]))
            await controller.handle_status(self._status(gcode_state="FINISH", mc_percent=100, ams_mapping=[0, 255]))

        self.assertAlmostEqual(db.get_spool(self.conn, spool_a)["remaining_g"], 1000.0)
        self.assertTrue(any("nicht eindeutig" in m["text"] for m in fake_bot.messages))

    async def test_partial_delta_keeps_mapping(self) -> None:
        cfg = make_cfg(dry_run=False)
        spool_a = db.add_spool(self.conn, name="A", material="PLA", initial_g=1000.0, remaining_g=1000.0)
        db.assign_slot(self.conn, 0, spool_a)
        fake_bot = FakeBot()
        controller = main.SpoolyController(cfg, self.conn, telegram_bot=fake_bot)
        xml = """<config><plate><metadata key="index" value="1"/><filament id="1" type="PLA" used_g="5.0" used_m="1.0" /></plate></config>"""
        with patch("main.bambu_ftps.download_slice_info_xml", return_value=xml):
            await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=1, subtask_name="x.3mf", gcode_file="x.3mf", tray_now=0, ams_mapping=[0]))
            # delta packet without mapping/filename
            await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=50))
            await controller.handle_status(self._status(gcode_state="FINISH", mc_percent=100))

        self.assertAlmostEqual(db.get_spool(self.conn, spool_a)["remaining_g"], 995.0)


if __name__ == "__main__":
    unittest.main()
