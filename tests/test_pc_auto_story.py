"""Offline unit tests for scripts/tools/pc_auto_story.py."""
from __future__ import annotations

import pathlib
import sys
import types
import unittest
from unittest import mock

import numpy as np
from PIL import Image

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
TOOLS_DIR = SCRIPTS_DIR / "tools"
for _p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pc_auto_story as pas  # noqa: E402
import ui_coords  # noqa: E402


class TestPCAutoStoryScalingAndDetection(unittest.TestCase):
    def test_ref_coords_scale_to_1080p_and_1440p(self):
        self.assertEqual(ui_coords.ref_to_client(*pas.SKIP_BTN_REF, 1920, 1080), (1458, 60))
        self.assertEqual(ui_coords.ref_to_client(*pas.CONFIRM_BTN_REF, 1920, 1080), (1162, 760))
        self.assertEqual(ui_coords.ref_to_client(*pas.SKIP_BTN_REF, 2560, 1440), pas.SKIP_BTN_REF)
        self.assertEqual(ui_coords.ref_to_client(*pas.CONFIRM_BTN_REF, 2560, 1440), pas.CONFIRM_BTN_REF)

    def test_flat_white_and_black_do_not_trigger_confirm_or_skip(self):
        for color in ((0, 0, 0), (255, 255, 255)):
            im = Image.new("RGB", (1920, 1080), color=color)
            self.assertFalse(pas.detect_skip_confirm_dialog(im)["found"])
            self.assertFalse(pas.detect_skip_button(im)["found"])

    def test_dry_run_and_aspect_guard(self):
        fake = mock.MagicMock()
        fake.status.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 40, 50))
        args = types.SimpleNamespace(max_steps=2, max_minutes=1.0, interval_s=0.0, no_skip=False, dry_run=True)
        with mock.patch("sys.stdout"):
            rc = pas.run_loop(args, client=fake)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.capture_pil_image.call_count, 2)
        fake.click_at.assert_not_called()
        fake.key_hold.assert_not_called()

        # Non-16:9 rejected cleanly
        fake2 = mock.MagicMock()
        fake2.status.return_value = {"target": {"pid": 1234}, "details": {"width": 1024, "height": 768}}
        with mock.patch("sys.stdout"):
            rc2 = pas.run_loop(args, client=fake2)
        self.assertEqual(rc2, 2)

    def test_combat_toggle_debounced(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 40, 50))
        combat_info = {
            "state": "combat",
            "size": [1920, 1080],
            "combat": {"in_combat": True, "auto_battle": False, "speed_2x": True},
        }
        args = types.SimpleNamespace(max_steps=4, max_minutes=1.0, interval_s=0.0, no_skip=False, dry_run=False)
        with (
            mock.patch.object(pas, "classify_pc_state", return_value=combat_info),
            mock.patch.object(pas.time, "sleep"),
            mock.patch.object(pas.time, "monotonic", side_effect=[0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0]),
            mock.patch("sys.stdout"),
        ):
            rc = pas.run_loop(args, client=fake)
        self.assertEqual(rc, 0)
        # Only clicked once despite 4 consecutive combat frames with auto_battle=False
        self.assertEqual(fake.click_at.call_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
