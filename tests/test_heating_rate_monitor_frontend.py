from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "deploy" / "frontend" / "index.html"
APP = ROOT / "deploy" / "frontend" / "app.html"


class HeatingRateMonitorFrontendTest(unittest.TestCase):
    def test_entries_stay_identical_and_null_measurements_are_not_rendered_as_zero(self):
        index_text = INDEX.read_text(encoding="utf-8")
        self.assertEqual(index_text, APP.read_text(encoding="utf-8"))
        self.assertIn("每日温升监控", index_text)
        self.assertIn("本页面是日级测温衰减筛查，不是实时起火报警，也不代表事故根因定性。", index_text)
        self.assertGreaterEqual(
            index_text.count("if (value === null || value === undefined || value === '') return '-';"),
            4,
        )
        self.assertIn("formatHeatingPoint(point.infrared_temp_c ?? point.value)", index_text)
        self.assertNotIn("<td>{{ point.infrared_temp_c ?? point.value }}</td>", index_text)


if __name__ == "__main__":
    unittest.main()
