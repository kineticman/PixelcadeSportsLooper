import os
import re
import sys
import threading
import unittest
from unittest.mock import patch

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'app')
sys.path.insert(0, APP_DIR)

import looper


class RandomClockTests(unittest.TestCase):
    def _show(self, **clock):
        with patch.object(looper, '_pixelcade_display_get') as get, \
                patch.object(looper, '_sleep'):
            looper._display_clock({'clock': clock}, 'http://pixelcade', threading.Event())
        return get.call_args[1]['params']

    def test_random_sends_a_real_view_and_never_repeats_back_to_back(self):
        shown = [self._show(type='random')['clockType'] for _ in range(200)]

        self.assertLessEqual(set(shown), set(looper.CLOCK_TYPES))
        self.assertTrue(all(a != b for a, b in zip(shown, shown[1:])))

    def test_random_ignores_auto_cycle(self):
        self.assertNotIn('autoCycle', self._show(type='random', auto_cycle=True))

    def test_fixed_type_is_unchanged(self):
        params = self._show(type='tron', auto_cycle=True)

        self.assertEqual(params['clockType'], 'tron')
        self.assertEqual(params['autoCycle'], 'true')

    def test_views_match_the_admin_ui(self):
        with open(os.path.join(APP_DIR, 'templates', 'index.html'), encoding='utf-8') as f:
            select = f.read().split('id="clockType">')[1].split('</select>')[0]

        options = re.findall(r'value="(\w+)"', select)
        self.assertEqual(options, ['random', *looper.CLOCK_TYPES])


if __name__ == '__main__':
    unittest.main()
