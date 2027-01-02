"""Unit tests for scripts/nav/types.py and scripts/nav/markers.py (pure CPU)."""
from __future__ import annotations

import pathlib
import sys
import unittest

import cv2
import numpy as np
from PIL import Image

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from nav import (  # noqa: E402
    MM_CENTER,
    MM_SIZE,
    MinimapFrame,
    NavGoal,
    NavMarker,
    ObstacleDisk,
    Pose2D,
    detect_minimap_enemies,
    detect_minimap_portal_icons,
    detect_minimap_quest_marker,
    detect_minimap_quest_nav_marker,
    estimate_minimap_motion,
)


def _blank_mm(bg=(35, 38, 45)) -> np.ndarray:
    arr = np.zeros((MM_SIZE, MM_SIZE, 3), dtype=np.uint8)
    arr[:, :] = bg
    return arr


def _draw_gold_diamond(mm: np.ndarray, cx: int, cy: int, r: int = 7) -> None:
    pts = np.array([[cx, cy - r], [cx + r, cy], [cx, cy + r], [cx - r, cy]], dtype=np.int32)
    cv2.fillConvexPoly(mm, pts, (245, 200, 45))


def _draw_portal_glyph(mm: np.ndarray, x: int, y: int) -> None:
    # Horizontal arrow `->` with 2px gap before vertical bar `|`
    mm[y + 3, x : x + 6] = (245, 245, 245)
    mm[y + 2, x + 4] = (245, 245, 245)
    mm[y + 4, x + 4] = (245, 245, 245)
    mm[y : y + 7, x + 8 : x + 10] = (245, 245, 245)


class TestNavTypesAndMarkers(unittest.TestCase):
    def test_minimap_frame_caches_hsv_and_gray(self):
        mm = _blank_mm()
        frame = MinimapFrame.from_rgb(mm, heading_deg=45.0, heading_iou=0.8)
        hsv1 = frame.hsv
        hsv2 = frame.hsv
        g1 = frame.gray
        g2 = frame.gray
        self.assertIs(hsv1, hsv2)
        self.assertIs(g1, g2)
        self.assertEqual(frame.motion_gray_160.shape, (160, 160))

    def test_dataclasses_basic_contract(self):
        p = Pose2D(x=10.0, y=20.0, heading_deg=90.0)
        m = NavMarker(kind="quest", x=140.2, y=35.8, dist_px=76.0, is_rim_clamped=True, has_portal_badge=True)
        self.assertEqual(m.xy, (140, 36))
        self.assertTrue(m.to_dict()["has_portal_badge"])
        g = NavGoal(kind="point", target_xy=(100.0, 50.0))
        d = ObstacleDisk(x=100.0, y=90.0, radius=5.0)
        self.assertEqual(p.space, "local")
        self.assertEqual(g.kind, "point")
        self.assertEqual(d.reason, "stall_hit")

    def test_detect_quest_marker_portal_badge_suppresses_down(self):
        mm = _blank_mm()
        _draw_gold_diamond(mm, 145, 50, r=7)
        _draw_portal_glyph(mm, 145, 56)
        frame = MinimapFrame.from_rgb(mm)
        res = detect_minimap_quest_marker(frame)
        self.assertIsNotNone(res)
        self.assertTrue(res["has_portal_badge"])
        self.assertEqual(res["elevation"], "same")
        nm = detect_minimap_quest_nav_marker(frame)
        self.assertIsNotNone(nm)
        self.assertEqual(nm.kind, "quest")

    def test_detect_portal_icons_finds_crisp_rejects_glare_and_wall(self):
        mm = _blank_mm((30, 32, 38))
        walk = np.zeros((MM_SIZE, MM_SIZE), dtype=bool)
        walk[110:170, 70:130] = True
        # Crisp standalone portal icon over dark background near walkable area
        _draw_portal_glyph(mm, 95, 130)
        # Bright solid wall strip (high fill ratio) should be rejected
        mm[60:67, 70:90] = (240, 240, 240)
        # Bright vertical smear on bright background (low dark_px) should be rejected
        mm[105:130, 140:162] = (180, 180, 180)
        mm[110:124, 148:153] = (245, 245, 245)

        icons = detect_minimap_portal_icons(MinimapFrame.from_rgb(mm), walk)
        self.assertEqual(len(icons), 1)
        self.assertAlmostEqual(icons[0]["xy"][0], 100, delta=4)
        self.assertAlmostEqual(icons[0]["xy"][1], 133, delta=4)

    def test_detect_minimap_enemies_finds_red_dot(self):
        mm = _blank_mm()
        cv2.circle(mm, (100, 60), 4, (230, 40, 40), -1)
        enemies = detect_minimap_enemies(MinimapFrame.from_rgb(mm))
        self.assertEqual(len(enemies), 1)
        self.assertEqual(enemies[0].kind, "enemy")
        self.assertAlmostEqual(enemies[0].dist_px, 40.0, delta=2.0)

    def test_estimate_minimap_motion_shift(self):
        rng = np.random.default_rng(7)
        base = rng.integers(40, 160, size=(200, 200, 3), dtype=np.uint8)
        base = cv2.GaussianBlur(base, (5, 5), 1.2)
        shifted = np.roll(np.roll(base, 6, axis=1), -4, axis=0)
        vec = estimate_minimap_motion(MinimapFrame.from_rgb(base), MinimapFrame.from_rgb(shifted))
        self.assertIsNotNone(vec)
        dx, dy, resp = vec
        self.assertGreater(resp, 0.3)
        self.assertAlmostEqual(dx, 6.0 * (160.0 / 200.0), delta=1.5)
        self.assertAlmostEqual(dy, -4.0 * (160.0 / 200.0), delta=1.5)

    def test_crop_fast_matches_minimap_size_from_pil(self):
        im = Image.new("RGB", (1920, 1080), (20, 25, 30))
        frame = MinimapFrame.from_pil(im, detect_heading=False)
        self.assertEqual(frame.mm_rgb.shape, (MM_SIZE, MM_SIZE, 3))
        self.assertEqual(MM_CENTER, (100, 100))


if __name__ == "__main__":
    unittest.main()
