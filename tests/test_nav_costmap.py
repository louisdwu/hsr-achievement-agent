"""Unit tests for scripts/nav/costmap.py (log-odds fusion, shift, disks, breadcrumbs)."""
from __future__ import annotations

import pathlib
import sys
import unittest

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from nav import BreadcrumbStack, LocalCostmap  # noqa: E402


class TestNavCostmap(unittest.TestCase):
    def test_log_odds_fusion_smooths_single_frame_noise(self):
        cm = LocalCostmap(size=240)
        open_mask = np.zeros((200, 200), dtype=bool)
        open_mask[60:140, 60:140] = True
        for _ in range(3):
            cm.update(open_mask)
        gx, gy = cm.mm_to_grid(100, 100)
        self.assertTrue(bool(cm.walkable_mask()[int(gy), int(gx)]))
        # One noisy occlusion frame should not instantly wipe established floor
        noisy = open_mask.copy()
        noisy[95:105, 95:105] = False
        cm.update(noisy)
        self.assertTrue(bool(cm.walkable_mask()[int(gy), int(gx)]))

    def test_shift_moves_grid_obstacles_and_breadcrumbs(self):
        cm = LocalCostmap(size=240)
        cm.add_obstacle_disk(120.0, 110.0, radius=5.0, ttl_steps=20)
        cm.breadcrumbs.push(120.0, 120.0, free_dirs=2)
        cm.shift(10.0, -5.0)
        self.assertAlmostEqual(cm.obstacles[0].x, 110.0, delta=0.1)
        self.assertAlmostEqual(cm.obstacles[0].y, 115.0, delta=0.1)
        self.assertAlmostEqual(cm.breadcrumbs.peek().x, 110.0, delta=0.1)
        self.assertAlmostEqual(cm.breadcrumbs.peek().y, 125.0, delta=0.1)

    def test_obstacle_disk_masks_walkable_but_protects_seed(self):
        cm = LocalCostmap(size=240)
        m = np.ones((200, 200), dtype=bool)
        cm.update(m)
        cm.add_obstacle_disk(120.0, 112.0, radius=6.0, ttl_steps=3)
        eff = cm.effective_walkable(protect_seed_px=3.0)
        self.assertFalse(bool(eff[110, 120]))
        self.assertTrue(bool(eff[120, 120]))
        for _ in range(3):
            cm.tick()
        self.assertEqual(len(cm.obstacles), 0)
        self.assertTrue(bool(cm.effective_walkable()[110, 120]))

    def test_visited_heat_and_reset(self):
        cm = LocalCostmap(size=240)
        cm.mark_visited(120.0, 120.0, amount=2.0, radius=5.0)
        self.assertGreater(float(cm.visited_penalty_map()[120, 120]), 1.5)
        cm.reset()
        self.assertEqual(float(cm.visited_penalty_map().max()), 0.0)
        self.assertEqual(len(cm.obstacles), 0)

    def test_breadcrumb_pop_to_junction(self):
        bs = BreadcrumbStack(min_spacing_px=4.0)
        bs.push(100.0, 100.0, free_dirs=3)
        bs.push(110.0, 100.0, free_dirs=1)
        bs.push(120.0, 100.0, free_dirs=1)
        junc = bs.pop_to_junction(min_free_dirs=2)
        self.assertIsNotNone(junc)
        self.assertEqual(junc.x, 100.0)
        self.assertEqual(len(bs), 0)


if __name__ == "__main__":
    unittest.main()
