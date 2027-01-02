"""Unit tests for scripts/nav/planner.py (HeadingFilter, A*, LoS, Pure Pursuit, frontier)."""
from __future__ import annotations

import pathlib
import sys
import unittest

import cv2
import numpy as np

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from nav import (  # noqa: E402
    HeadingFilter,
    LocalCostmap,
    NavGoal,
    angle_diff_deg,
    compute_pure_pursuit_heading,
    compute_wall_tangent_peel,
    line_of_sight_pull,
    pick_frontier,
    plan_local_path,
)


class TestNavPlanner(unittest.TestCase):
    def test_heading_filter_rejects_low_snr_outlier(self):
        hf = HeadingFilter(jump_thresh_deg=55.0, snr_override=6.5)
        a0, src0, _ = hf.update(camera_deg=182.0, camera_snr=7.2)
        self.assertEqual(src0, "camera")
        self.assertAlmostEqual(a0, 182.0, delta=0.5)
        # Single-frame glitch 182 -> 31 with low SNR must be rejected
        a1, src1, _ = hf.update(camera_deg=31.0, camera_snr=4.2)
        self.assertEqual(src1, "rejected_outlier")
        self.assertAlmostEqual(a1, 182.0, delta=0.5)
        # Next real frame returns smoothly
        a2, src2, _ = hf.update(camera_deg=184.0, camera_snr=7.0)
        self.assertEqual(src2, "camera")
        self.assertAlmostEqual(a2, 183.4, delta=1.5)

    def test_pure_pursuit_heading_on_straight_north_path(self):
        path = [(100, 100), (100, 80), (100, 60)]
        hdg, pt = compute_pure_pursuit_heading(path, (100.0, 100.0), lookahead_px=14.0)
        self.assertIsNotNone(hdg)
        self.assertAlmostEqual(hdg, 0.0, delta=1.0)
        self.assertAlmostEqual(pt[1], 86.0, delta=1.0)

    def test_line_of_sight_pull_simplifies_staircase(self):
        walk = np.ones((100, 100), dtype=bool)
        stair = [(10 + i, 10 + i) for i in range(40)]
        pulled = line_of_sight_pull(stair, walk)
        self.assertEqual(pulled[0], (10, 10))
        self.assertEqual(pulled[-1], (49, 49))
        self.assertLessEqual(len(pulled), 3)

    def test_wall_tangent_peel_parallel_to_vertical_wall(self):
        walk = np.zeros((100, 100), dtype=bool)
        walk[:, 40:90] = True
        dmap = cv2.distanceTransform(walk.astype(np.uint8), cv2.DIST_L2, 5)
        hdg_r = compute_wall_tangent_peel(dmap, (44.0, 50.0), prefer_dir=1)
        hdg_l = compute_wall_tangent_peel(dmap, (44.0, 50.0), prefer_dir=-1)
        self.assertIsNotNone(hdg_r)
        self.assertIsNotNone(hdg_l)
        # Parallel to a vertical wall -> North (0) or South (180)
        self.assertTrue(abs(angle_diff_deg(hdg_r, 0.0)) < 10 or abs(angle_diff_deg(hdg_r, 180.0)) < 10)
        self.assertAlmostEqual(abs(angle_diff_deg(hdg_r, hdg_l)), 180.0, delta=5.0)

    def test_pick_frontier_avoids_wall_toward_nw_detour(self):
        walk = np.zeros((200, 200), dtype=bool)
        # Spawn room
        walk[92:120, 75:125] = True
        # Blocking wall NE, open detour NW
        walk[55:115, 58:80] = True
        walk[45:65, 58:145] = True
        dmap = cv2.distanceTransform(walk.astype(np.uint8), cv2.DIST_L2, 5)
        fr = pick_frontier(walk, dmap, (100, 100), (150, 35))
        self.assertIsNotNone(fr)
        # Heading should steer West/NW, never blind NE (35 deg)
        self.assertGreaterEqual(fr["heading_deg"], 200.0)
        self.assertLessEqual(fr["heading_deg"], 340.0)

    def test_plan_local_path_with_costmap_no_blind_fallback(self):
        cm = LocalCostmap(size=240)
        walk = np.zeros((200, 200), dtype=bool)
        walk[80:120, 80:120] = True
        cm.update(walk)
        goal = NavGoal(kind="point", target_xy=(170.0, 30.0), is_rim_clamped=True)
        plan = plan_local_path(cm, goal)
        self.assertFalse(plan.blind_fallback)
        self.assertIn(plan.mode, ("frontier", "blocked_no_frontier", "astar"))


if __name__ == "__main__":
    unittest.main()
