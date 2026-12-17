"""rainmodel.py's frames (RADAR.md): every 15 minutes for the hours after the nowcast, hourly else, to 48 h."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import rainmodel  # noqa: E402


class Steps(unittest.TestCase):
    def test_quarter_hours_then_hourly(self):
        s = rainmodel.STEPS
        self.assertEqual(s, sorted(set(s)))
        self.assertEqual(s[-1], 48 * 60)
        gaps = {b - a for a, b in zip(s, s[1:]) if 195 <= a < 720}
        self.assertEqual(gaps, {15})
        self.assertTrue(all(b - a == 60 for a, b in zip(s, s[1:]) if a >= 720))

    def test_file_names(self):
        self.assertTrue(rainmodel.step_url('PRR_GSP', '2026-12-17T06:00', 195).endswith('/s/PT003H15M.grib2'))
        self.assertTrue(rainmodel.step_url('PRR_GSP', '2026-12-17T06:00', 2880).endswith('/s/PT048H00M.grib2'))


if __name__ == '__main__':
    unittest.main()
