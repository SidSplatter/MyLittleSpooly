import unittest

import bot


class BotHelperTests(unittest.TestCase):
    def test_parse_slot_arg(self) -> None:
        self.assertEqual(bot.parse_slot_arg("1"), 0)
        self.assertEqual(bot.parse_slot_arg("4"), 3)
        self.assertEqual(bot.parse_slot_arg("ext"), 254)
        with self.assertRaises(ValueError):
            bot.parse_slot_arg("5")

    def test_parse_neu_args(self) -> None:
        data = bot.parse_neu_args("/neu Elegoo PLA Schwarz | Elegoo | PLA | Schwarz | 1000 | 250")
        self.assertEqual(data["name"], "Elegoo PLA Schwarz")
        self.assertEqual(data["brand"], "Elegoo")
        self.assertEqual(data["material"], "PLA")
        self.assertEqual(data["color"], "Schwarz")
        self.assertAlmostEqual(data["initial_g"], 1000.0)
        self.assertAlmostEqual(data["tare_g"], 250.0)

    def test_callback_data_length_and_roundtrip(self) -> None:
        store = bot.PendingActionStore()
        action = store.create("job-key-very-long-name-1234567890", "failed_booking", {"spool_id": 1, "estimate_g": 3.2})
        for suffix in ("est", "weigh", "ign"):
            cb = bot.encode_callback(action.token, suffix)
            self.assertLessEqual(len(cb.encode("utf-8")), 64)
            decoded = bot.decode_callback(cb)
            self.assertEqual(decoded, (action.token, suffix))

    def test_auth_filter(self) -> None:
        b = bot.SpoolyBot(token="dummy", allowed_chat_ids={123}, conn=None, dry_run=True)
        self.assertTrue(b.is_allowed(123))
        self.assertFalse(b.is_allowed(999))
        self.assertFalse(b.is_allowed(None))

    def test_format_spool_line(self) -> None:
        line = bot.format_spool_line(
            {"id": 1, "name": "Test", "brand": "Elegoo", "material": "PLA", "color": "Schwarz", "initial_g": 1000.0, "remaining_g": 500.0, "low_warn_g": 150.0},
            slot_id=0,
        )
        self.assertIn("#1", line)
        self.assertIn("AMS 1", line)
        self.assertIn("500.0 g", line)


if __name__ == "__main__":
    unittest.main()
