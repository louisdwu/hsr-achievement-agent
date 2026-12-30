"""Offline unit tests for scripts/tools/auto_story.py primitives."""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
TOOLS_DIR = SCRIPTS_DIR / "tools"
for p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import auto_story  # noqa: E402


class TestAutoStoryMath(unittest.TestCase):
    def test_angle_diff_deg_shortest_arc(self):
        self.assertEqual(auto_story.angle_diff_deg(0, 90), 90)
        self.assertEqual(auto_story.angle_diff_deg(90, 0), -90)
        self.assertEqual(auto_story.angle_diff_deg(350, 10), 20)
        self.assertEqual(auto_story.angle_diff_deg(10, 350), -20)
        self.assertEqual(auto_story.angle_diff_deg(180, 180), 0)

    def test_quest_marker_detector_synthetic(self):
        try:
            import numpy as np
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("numpy/Pillow not installed in stdlib-only env")

        im = Image.new("RGB", (1280, 720), (40, 44, 52))
        d = ImageDraw.Draw(im)
        # Draw a bright golden-yellow quest diamond due EAST of Android minimap center (92, 101)
        d.polygon([(140, 94), (147, 101), (140, 108), (133, 101)], fill=(250, 215, 70))

        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}):
            res = auto_story.find_quest_marker_on_minimap(im)
        self.assertTrue(res["found"])
        self.assertLess(abs(res["deg"] - 90.0), 5.0)
        self.assertGreater(res["px_count"], 20)

    def test_quest_marker_detector_empty_frame(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed in stdlib-only env")

        im = Image.new("RGB", (1280, 720), (40, 44, 52))
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}):
            res = auto_story.find_quest_marker_on_minimap(im)
        self.assertFalse(res["found"])
        self.assertIsNone(res["deg"])


if __name__ == "__main__":
    unittest.main()
