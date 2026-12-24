import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import db


class DbTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.conn = db.connect(self.db_path)
        db.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_add_and_list_spool(self) -> None:
        spool_id = db.add_spool(
            self.conn,
            name="Elegoo PLA Black",
            brand="Elegoo",
            material="PLA",
            color="black",
            initial_g=1000.0,
            tare_g=250.0,
            low_warn_g=150.0,
        )
        spools = db.list_spools(self.conn)
        self.assertEqual(len(spools), 1)
        self.assertEqual(spools[0]["id"], spool_id)
        self.assertEqual(spools[0]["remaining_g"], 1000.0)
        self.assertEqual(spools[0]["tare_g"], 250.0)

    def test_assign_and_list_slot(self) -> None:
        spool_id = db.add_spool(self.conn, name="S1", material="PLA")
        db.assign_slot(self.conn, 0, spool_id)
        slot = db.get_slot(self.conn, 0)
        self.assertIsNotNone(slot)
        assert slot is not None
        self.assertEqual(slot["spool_id"], spool_id)
        slots = db.list_slots(self.conn)
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0]["spool_name"], "S1")

    def test_book_usage_transaction(self) -> None:
        spool_id = db.add_spool(self.conn, name="S1", material="PLA", initial_g=1000.0)
        db.create_print_job(self.conn, job_key="job1", filename="x.3mf", state="FINISH")
        updated = db.book_usage(self.conn, spool_id=spool_id, delta_g=-12.5, source="auto_finish", job_key="job1", note="test")
        self.assertAlmostEqual(updated["remaining_g"], 987.5)
        logs = db.list_usage_log(self.conn)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["source"], "auto_finish")
        self.assertAlmostEqual(logs[0]["delta_g"], -12.5)

    def test_weigh_with_tare(self) -> None:
        spool_id = db.add_spool(self.conn, name="S1", material="PLA", initial_g=1000.0, tare_g=250.0)
        updated = db.set_remaining_by_gross_weight(self.conn, spool_id=spool_id, gross_g=642.0)
        self.assertAlmostEqual(updated["remaining_g"], 392.0)
        logs = db.list_usage_log(self.conn)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["source"], "manual_weigh")

    def test_weigh_without_tare_raises(self) -> None:
        spool_id = db.add_spool(self.conn, name="S1", material="PLA", initial_g=1000.0, tare_g=None)
        with self.assertRaises(ValueError):
            db.set_remaining_by_gross_weight(self.conn, spool_id=spool_id, gross_g=642.0)

    def test_job_deduplication(self) -> None:
        created1 = db.create_print_job(self.conn, job_key="k1", filename="a.3mf", plate_index=1, state="RUNNING")
        created2 = db.create_print_job(self.conn, job_key="k1", filename="a.3mf", plate_index=1, state="RUNNING")
        self.assertTrue(created1)
        self.assertFalse(created2)
        job = db.get_print_job(self.conn, "k1")
        self.assertIsNotNone(job)
        assert job is not None
        self.assertEqual(job["state"], "RUNNING")

    def test_low_stock_signal(self) -> None:
        db.add_spool(self.conn, name="Low", material="PLA", initial_g=100.0, low_warn_g=150.0)
        db.add_spool(self.conn, name="Ok", material="PLA", initial_g=500.0, low_warn_g=150.0)
        low = db.get_low_stock_spools(self.conn)
        self.assertEqual([s["name"] for s in low], ["Low"])

    def test_archive_clears_slot(self) -> None:
        spool_id = db.add_spool(self.conn, name="S1", material="PLA")
        db.assign_slot(self.conn, 1, spool_id)
        db.archive_spool(self.conn, spool_id)
        slot = db.get_slot(self.conn, 1)
        self.assertIsNotNone(slot)
        assert slot is not None
        self.assertIsNone(slot["spool_id"])
        spool = db.get_spool(self.conn, spool_id)
        assert spool is not None
        self.assertEqual(spool["archived"], 1)


if __name__ == "__main__":
    unittest.main()
