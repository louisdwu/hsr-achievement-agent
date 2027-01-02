"""Offline unit tests for scripts/tools/nav_eval.py (Phase 0)."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

import cv2
import numpy as np
from PIL import Image

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
TOOLS_DIR = SCRIPTS_DIR / "tools"
for _p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import nav_eval  # noqa: E402


def _make_u_wall_world_frame() -> Image.Image:
    """Synthetic 1920x1080 frame with a minimap: NE wall + NW open corridor + NE rim gold diamond."""
    mm = np.full((200, 200, 3), (35, 35, 42), dtype=np.uint8)
    # Dark-gray walkable region: small stub NE (blocked at ~12px), long open corridor NW.
    walk = np.zeros((200, 200), dtype=np.uint8)
    cv2.circle(walk, (100, 100), 12, 255, -1)
    pts_nw = np.array([[92, 100], [104, 92], [68, 44], [52, 56]], dtype=np.int32)
    cv2.fillPoly(walk, [pts_nw], 255)
    mm[walk > 0] = (68, 68, 74)
    # Crisp bright white wall borders around walkable shape
    contours, _ = cv2.findContours(walk, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    cv2.drawContours(mm, contours, -1, (225, 225, 228), 2)
    # Gold quest diamond rim-clamped NE at (140, 35)
    diam = np.array([[140, 29], [146, 35], [140, 41], [134, 35]], dtype=np.int32)
    cv2.fillPoly(mm, [diam], (255, 210, 40))

    canvas = Image.new("RGB", (1920, 1080), (20, 24, 32))
    # Default PC minimap_box at 1080p: (28,42,348,362) scaled by 0.75 -> (21,32,261,272)
    mm_pil = Image.fromarray(mm).resize((240, 240), Image.BILINEAR)
    canvas.paste(mm_pil, (21, 32))
    return canvas


class TestNavEval(unittest.TestCase):
    def test_heading_to_bucket(self):
        self.assertEqual(nav_eval.heading_to_bucket(0.0), "N")
        self.assertEqual(nav_eval.heading_to_bucket(31.6), "NE")
        self.assertEqual(nav_eval.heading_to_bucket(90.0), "E")
        self.assertEqual(nav_eval.heading_to_bucket(320.0), "NW")
        self.assertEqual(nav_eval.heading_to_bucket(None), "none")

    def test_ray_hits_wall(self):
        walk = np.zeros((200, 200), dtype=bool)
        walk[80:105, 95:105] = True  # corridor to North only
        self.assertFalse(nav_eval.ray_hits_wall(walk, (100, 100), 0.0, max_dist_px=12.0, min_free_px=5.0))
        self.assertTrue(nav_eval.ray_hits_wall(walk, (100, 100), 90.0, max_dist_px=12.0, min_free_px=5.0))
        self.assertIsNone(nav_eval.ray_hits_wall(walk, (100, 100), None))

    def test_evaluate_image_uses_frontier_not_blind_fallback(self):
        im = _make_u_wall_world_frame()
        with mock.patch.object(nav_eval.obs_mod, "detect_minimap_heading", return_value=(320.0, 0.9)):
            rec = nav_eval.evaluate_image(im, label="u_wall.jpg")
        self.assertTrue(rec["is_world"])
        self.assertTrue(rec["quest_found"])
        self.assertTrue(rec["is_rim_clamped"])
        self.assertFalse(rec["blind_fallback"])
        self.assertEqual(rec["plan_mode"], "frontier")
        self.assertIsNotNone(rec["recommended_hdg"])
        # Must steer toward NW corridor (~295..345 deg), NOT NE wall (~30 deg)
        self.assertGreaterEqual(rec["recommended_hdg"], 285.0)
        self.assertLessEqual(rec["recommended_hdg"], 350.0)

    def test_summarize_and_compare_cli(self):
        im = _make_u_wall_world_frame()
        with tempfile.TemporaryDirectory() as td:
            img_path = pathlib.Path(td) / "u_wall.png"
            base_json = pathlib.Path(td) / "base.json"
            im.save(img_path)
            fake_base = {
                "ok": True,
                "summary": {
                    "frame_count": 1,
                    "world_frame_count": 1,
                    "has_geometry_rate": 1.0,
                    "extract_ms_avg": 6.0,
                    "extract_ms_p95": 6.0,
                    "total_ms_avg": 30.0,
                    "total_ms_p95": 30.0,
                    "walkable_px_avg": 1000.0,
                    "quest_found_count": 1,
                    "quest_hit_rate": 1.0,
                    "rim_clamped_rate": 1.0,
                    "portal_badge_rate": 0.0,
                    "portal_icon_frames": 0,
                    "astar_direct_success_rate": 0.0,
                    "frontier_rescue_count": 0,
                    "blind_fallback_count": 1,
                    "blind_fallback_rate": 1.0,
                    "wall_hit_count": 1,
                    "wall_hit_rate": 1.0,
                },
                "per_frame": [
                    {
                        "file": "u_wall.png",
                        "plan_mode": "fallback_straight",
                        "recommended_hdg": 31.6,
                        "wall_hit": True,
                    }
                ],
            }
            base_json.write_text(json.dumps(fake_base), encoding="utf-8")
            with mock.patch.object(nav_eval.obs_mod, "detect_minimap_heading", return_value=(320.0, 0.9)):
                buf_path = pathlib.Path(td) / "after.json"
                rc = nav_eval.main(["--image", str(img_path), "--json-out", str(buf_path), "--compare", str(base_json)])
            self.assertEqual(rc, 0)
            after = json.loads(buf_path.read_text(encoding="utf-8"))
            self.assertEqual(after["summary"]["blind_fallback_count"], 0)
            self.assertEqual(after["summary"]["frontier_rescue_count"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
