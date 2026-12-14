import os
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from app import looper


class FogImageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        patcher = patch.object(looper, 'CUSTOM_ART_DIR', self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _prepare(self, code):
        current = {'weather_code': code, 'temperature_2m': 44.1, 'is_day': 1}
        with patch.object(looper, '_current_conditions', return_value=current):
            return looper._prepare_fog_image('43016')

    def test_fog_renders_replacement_image(self):
        Image.new('RGB', (128, 32)).save(os.path.join(self.dir, 'fog.png'))

        self.assertTrue(self._prepare(45))
        with Image.open(os.path.join(self.dir, 'fognow.png')) as image:
            self.assertEqual(image.size, (128, 32))

    def test_other_weather_uses_widget(self):
        self.assertFalse(self._prepare(3))

    def test_missing_art_uses_widget(self):
        self.assertFalse(self._prepare(45))

    def test_fog_image_is_sent_twice(self):
        with patch.object(looper, '_prepare_fog_image', return_value=True), \
                patch.object(looper, '_pixelcade_display_get') as display, \
                patch.object(looper, '_sleep', return_value=False):
            looper._display_weather({'weather': {'zip_code': '43016'}}, 'http://pixel', None)

        self.assertEqual(display.call_count, 2)


if __name__ == '__main__':
    unittest.main()
