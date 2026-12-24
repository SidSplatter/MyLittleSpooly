import unittest
from pathlib import Path

from bambu_ftps import parse_slice_info


FIXTURES = Path(__file__).parent / "fixtures"


class SliceParserTests(unittest.TestCase):
    def test_real_calibration_fixture(self) -> None:
        xml = (FIXTURES / "sample_slice_info.config").read_text(encoding="utf-8")
        usages = parse_slice_info(xml)
        self.assertEqual(len(usages), 1)
        u = usages[0]
        self.assertEqual(u.filament_id, 1)
        self.assertAlmostEqual(u.used_g, 0.44)
        self.assertAlmostEqual(u.used_m or 0.0, 0.17)
        self.assertEqual(u.filament_type, "PLA")
        self.assertEqual(u.color, "")  # calibration sample had empty color
        self.assertEqual(u.raw.get("used_for_object"), "false")

    def test_real_print_fixture(self) -> None:
        xml = (FIXTURES / "sample_real_print_slice_info.config").read_text(encoding="utf-8")
        usages = parse_slice_info(xml)
        self.assertEqual(len(usages), 1)
        u = usages[0]
        self.assertEqual(u.filament_id, 1)
        self.assertAlmostEqual(u.used_g, 5.47)
        self.assertEqual(u.tray_info_idx, "Pc1673a1")
        self.assertEqual(u.color, "#FFFFFF")
        self.assertEqual(u.raw.get("used_for_object"), "true")

    def test_multiplate_filter(self) -> None:
        xml = """<?xml version='1.0' encoding='UTF-8'?>
<config>
  <plate>
    <metadata key="index" value="1" />
    <filament id="1" type="PLA" used_g="10.0" used_m="3.0" />
  </plate>
  <plate>
    <metadata key="index" value="2" />
    <filament id="2" type="PETG" used_g="20.5" used_m="6.0" />
  </plate>
</config>"""
        self.assertEqual([u.used_g for u in parse_slice_info(xml, plate_index=1)], [10.0])
        self.assertEqual([u.used_g for u in parse_slice_info(xml, plate_index=2)], [20.5])
        self.assertEqual([u.used_g for u in parse_slice_info(xml)], [10.0, 20.5])

    def test_ignores_missing_or_zero_used_g(self) -> None:
        xml = """<config><plate><metadata key="index" value="1" />
          <filament id="1" type="PLA" used_g="0" />
          <filament id="2" type="PLA" />
          <filament id="3" type="PLA" used_g="" />
          <filament id="4" type="PLA" used_g="-1" />
          <filament id="5" type="PLA" used_g="3.5" />
        </plate></config>"""
        usages = parse_slice_info(xml)
        self.assertEqual([u.filament_id for u in usages], [5])
        self.assertAlmostEqual(usages[0].used_g, 3.5)

    def test_broken_xml_raises(self) -> None:
        with self.assertRaises(Exception):
            parse_slice_info("<config><plate>")


if __name__ == "__main__":
    unittest.main()
