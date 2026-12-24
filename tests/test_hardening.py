import logging
import unittest
from unittest.mock import AsyncMock, patch

import bambu_ftps
import bambu_mqtt
import bot as bot_module
import config
import db
import main


class HardeningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.conn = db.connect(":memory:")
        db.init_db(self.conn)

    async def asyncTearDown(self) -> None:
        self.conn.close()

    def _status(self, **kwargs):
        return bambu_mqtt.BambuStatus(**kwargs)

    def _cfg(self, dry_run=False):
        return config.Config(
            p1s_ip="127.0.0.1", p1s_serial="SERIAL", p1s_access_code="CODE",
            p1s_ftps_port=990, p1s_mqtt_port=8883, telegram_bot_token="", telegram_allowed_chat_ids=set(),
            db_path=":memory:", default_low_warn_g=150.0, log_level="INFO", dry_run=dry_run,
        )

    async def test_late_gcode_file_is_retried(self) -> None:
        spool_id = db.add_spool(self.conn, name="S1", material="PLA", initial_g=1000.0, remaining_g=1000.0)
        db.assign_slot(self.conn, 0, spool_id)
        fake_bot = type("B", (), {"messages": [], "pending_actions": bot_module.PendingActionStore(), "notify_allowed_chats": None})()
        async def notify(text, reply_markup=None):
            fake_bot.messages.append(text)
        fake_bot.notify_allowed_chats = notify
        controller = main.SpoolyController(self._cfg(False), self.conn, telegram_bot=fake_bot)

        xml = """<config><plate><metadata key="index" value="1"/><filament id="1" type="PLA" used_g="5.0" used_m="1.0" /></plate></config>"""
        with patch("main.bambu_ftps.download_slice_info_xml", return_value=xml) as dl:
            # RUNNING arrives before filename is known.
            await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=1, tray_now=0))
            # filename arrives later
            await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=50, gcode_file="late.3mf", tray_now=0))
            await controller.handle_status(self._status(gcode_state="FINISH", mc_percent=100, tray_now=0))

        spool = db.get_spool(self.conn, spool_id)
        self.assertAlmostEqual(spool["remaining_g"], 995.0)
        self.assertTrue(dl.called)

    async def test_pause_then_running_does_not_create_new_job(self) -> None:
        db.add_spool(self.conn, name="S1", material="PLA", initial_g=1000.0, remaining_g=1000.0)
        db.assign_slot(self.conn, 0, 1)
        controller = main.SpoolyController(self._cfg(True), self.conn, telegram_bot=None)
        await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=10, subtask_name="p.3mf", tray_now=0))
        await controller.handle_status(self._status(gcode_state="PAUSE", mc_percent=10, tray_now=0))
        await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=20, tray_now=0))
        jobs = self.conn.execute("SELECT * FROM print_jobs").fetchall()
        self.assertEqual(len(jobs), 1)

    async def test_stale_callback_message(self) -> None:
        # No pending action -> user gets clear invalid-action response.
        # We test store behavior directly.
        store = bot_module.PendingActionStore()
        self.assertIsNone(store.get("missing"))

    def test_filename_normalization_gcode_3mf(self) -> None:
        self.assertEqual(bambu_ftps._normalize_name_for_match("/cache/Test File.gcode.3mf"), "test file.3mf")
        self.assertEqual(bambu_ftps._normalize_name_for_match("Ümlaut Teil.3mf"), "ümlaut teil.3mf")

    def test_db_user_version(self) -> None:
        version = self.conn.execute("PRAGMA user_version;").fetchone()[0]
        self.assertEqual(int(version), db.SCHEMA_VERSION)

    def test_set_tare(self) -> None:
        spool_id = db.add_spool(self.conn, name="S1", material="PLA", initial_g=1000.0, tare_g=None)
        updated = db.set_tare_g(self.conn, spool_id=spool_id, tare_g=250.0)
        self.assertAlmostEqual(updated["tare_g"], 250.0)


if __name__ == "__main__":
    unittest.main()

class FtpNameResolutionTests(unittest.TestCase):
    def test_resolve_uses_exact_listed_path_for_gcode_3mf(self) -> None:
        class FakeClient:
            pass
        requested = "/cache/Beispiel Druck.3mf"
        listed = [{"path": "/cache/Beispiel Druck.gcode.3mf", "name": "Beispiel Druck.gcode.3mf", "size": 123}]
        with patch("bambu_ftps.find_3mf_candidates", return_value=listed):
            resolved = bambu_ftps.resolve_remote_3mf_path(FakeClient(), requested)  # type: ignore[arg-type]
        self.assertEqual(resolved, "/cache/Beispiel Druck.gcode.3mf")

    def test_download_uses_exact_listed_path_for_retr(self) -> None:
        from pathlib import Path
        requested = "/cache/Beispiel Druck.3mf"
        listed_name = "/cache/Beispiel Druck.gcode.3mf"
        calls = {}

        class FakeFtp:
            def __init__(self, context=None):
                pass
            def connect(self, host=None, port=None, timeout=-999, source_address=None):
                return "220"
            def login(self, user, passwd):
                return None
            def prot_p(self):
                return None
            def download_file(self, remote_path, local_path):
                calls["remote_path"] = remote_path
                # create a minimal zip with slice_info.config
                import io, zipfile
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w") as zf:
                    zf.writestr("Metadata/slice_info.config", "<config><plate><metadata key=\"index\" value=\"1\"/><filament id=\"1\" type=\"PLA\" used_g=\"1.0\"/></plate></config>")
                Path(local_path).write_bytes(buf.getvalue())
                return len(buf.getvalue())
            def quit(self):
                return None
            def close(self):
                return None

        with patch("bambu_ftps.BambuImplicitFTPS", FakeFtp), \
             patch("bambu_ftps.find_3mf_candidates", return_value=[{"path": listed_name, "name": "Beispiel Druck.gcode.3mf", "size": 1}]):
            xml = bambu_ftps.download_slice_info_xml(
                host="127.0.0.1", port=990, access_code="x", remote_3mf_path=requested
            )
        self.assertEqual(calls["remote_path"], listed_name)
        self.assertIn("filament", xml)

class StateResetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.conn = db.connect(":memory:")
        db.init_db(self.conn)

    async def asyncTearDown(self) -> None:
        self.conn.close()

    def _status(self, **kwargs):
        return bambu_mqtt.BambuStatus(**kwargs)

    def _cfg(self, dry_run=False):
        return config.Config(
            p1s_ip="127.0.0.1", p1s_serial="SERIAL", p1s_access_code="CODE",
            p1s_ftps_port=990, p1s_mqtt_port=8883, telegram_bot_token="", telegram_allowed_chat_ids=set(),
            db_path=":memory:", default_low_warn_g=150.0, log_level="INFO", dry_run=dry_run,
        )

    async def test_unclear_finish_then_next_job_starts_clean(self) -> None:
        spool_id = db.add_spool(self.conn, name="S1", material="PLA", initial_g=1000.0, remaining_g=1000.0)
        db.assign_slot(self.conn, 0, spool_id)
        controller = main.SpoolyController(self._cfg(False), self.conn, telegram_bot=None)

        bad_xml = """<config><plate><metadata key="index" value="1"/>
          <filament id="1" type="PLA" used_g="5.0" used_m="1.0" />
          <filament id="2" type="PLA" used_g="3.0" used_m="1.0" />
        </plate></config>"""
        good_xml = """<config><plate><metadata key="index" value="1"/><filament id="1" type="PLA" used_g="2.0" used_m="1.0" /></plate></config>"""

        with patch("main.bambu_ftps.download_slice_info_xml", side_effect=[bad_xml, good_xml]):
            # First job: unresolved mapping (255) -> no booking, state reset.
            await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=10, subtask_name="bad.3mf", ams_mapping=[0, 255], tray_now=0))
            await controller.handle_status(self._status(gcode_state="FINISH", mc_percent=100, ams_mapping=[0, 255], tray_now=0))
            mid = db.get_spool(self.conn, spool_id)
            self.assertAlmostEqual(mid["remaining_g"], 1000.0)
            # Next job: clean start, different file, valid single-color mapping.
            await controller.handle_status(self._status(gcode_state="RUNNING", mc_percent=1, subtask_name="good.3mf", tray_now=0))
            await controller.handle_status(self._status(gcode_state="FINISH", mc_percent=100, tray_now=0))

        spool = db.get_spool(self.conn, spool_id)
        self.assertAlmostEqual(spool["remaining_g"], 998.0)
        logs = db.list_usage_log(self.conn)
        self.assertEqual(len(logs), 1)
        self.assertAlmostEqual(float(logs[0]["delta_g"]), -2.0)
