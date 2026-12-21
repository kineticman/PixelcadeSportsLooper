import unittest
from datetime import datetime

from app import looper

CFG = {'pixelcade': {'quiet_window': {
    'enabled': True,
    'weekday_on': '17:15',
    'weekend_on': '08:00',
    'off': '22:15',
}}}

# 2026-12-21 is a Monday, 2026-12-19 a Saturday.
MON = (2026, 12, 21)
SAT = (2026, 12, 19)


def _at(day, hour, minute=0):
    return datetime(*day, hour, minute)


class QuietWindowTests(unittest.TestCase):
    def test_weekday_quiet_until_evening_power_on(self):
        self.assertTrue(looper.in_quiet_window(CFG, _at(MON, 8, 0)))
        self.assertTrue(looper.in_quiet_window(CFG, _at(MON, 17, 14)))
        self.assertFalse(looper.in_quiet_window(CFG, _at(MON, 17, 15)))

    def test_weekday_quiet_from_power_off(self):
        self.assertFalse(looper.in_quiet_window(CFG, _at(MON, 22, 14)))
        self.assertTrue(looper.in_quiet_window(CFG, _at(MON, 22, 15)))
        self.assertTrue(looper.in_quiet_window(CFG, _at(MON, 0, 30)))

    def test_weekend_powers_on_in_the_morning(self):
        self.assertTrue(looper.in_quiet_window(CFG, _at(SAT, 7, 59)))
        self.assertFalse(looper.in_quiet_window(CFG, _at(SAT, 8, 0)))
        self.assertFalse(looper.in_quiet_window(CFG, _at(SAT, 12, 0)))
        self.assertTrue(looper.in_quiet_window(CFG, _at(SAT, 22, 15)))

    def test_disabled_or_missing_never_quiet(self):
        off = {'pixelcade': {'quiet_window': dict(CFG['pixelcade']['quiet_window'], enabled=False)}}
        self.assertFalse(looper.in_quiet_window(off, _at(MON, 3, 0)))
        self.assertFalse(looper.in_quiet_window({'pixelcade': {}}, _at(MON, 3, 0)))
        self.assertFalse(looper.in_quiet_window({}, _at(MON, 3, 0)))

    def test_malformed_times_disable_the_window(self):
        bad = {'pixelcade': {'quiet_window': {
            'enabled': True, 'weekday_on': '5pm', 'off': '22:15',
        }}}
        self.assertFalse(looper.in_quiet_window(bad, _at(MON, 3, 0)))

    def test_weekend_on_falls_back_to_weekday_on(self):
        cfg = {'pixelcade': {'quiet_window': {
            'enabled': True, 'weekday_on': '17:15', 'off': '22:15',
        }}}
        self.assertTrue(looper.in_quiet_window(cfg, _at(SAT, 9, 0)))


if __name__ == '__main__':
    unittest.main()
