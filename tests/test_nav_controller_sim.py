"""2D simulation integration tests & safety checks for LocalNavController."""
from __future__ import annotations

import pathlib
import sys
import unittest

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from nav import ControllerConfig, FakeNavAdapter, LocalNavController, NavGoal, Win32NavAdapter  # noqa: E402
from nav.replay import run_all_scenarios  # noqa: E402


class TestNavControllerSim(unittest.TestCase):
    def test_all_5_replay_scenarios_pass(self):
        report = run_all_scenarios()
        for sc in report["scenarios"]:
            with self.subTest(scenario=sc["name"]):
                self.assertTrue(sc["ok"], msg=f"Scenario failed: {sc}")
        self.assertEqual(report["passed"], 5)

    def test_f_prompt_hard_block_stops_immediately(self):
        m = np.full((240, 240), False, dtype=bool)
        m[40:200, 95:145] = True
        f_zones = [{"xy": (120.0, 140.0), "radius": 8.0, "text": "前往跃迁商店"}]
        adapter = FakeNavAdapter(m, (120.0, 175.0), heading_deg=0.0, f_zones=f_zones, px_per_sec=36.0)
        ctrl = LocalNavController(adapter, ControllerConfig(max_sprint_ms=800, px_per_sec=36.0))
        res = ctrl.navigate_to(NavGoal(kind="point", target_xy=(120.0, 70.0)), max_steps=15)
        self.assertEqual(res["status"], "stopped")
        self.assertEqual(res["last_action"], "f_blocked")
        self.assertTrue(adapter.blocked_f_hits)

    def test_unreadable_motion_does_not_inject_false_obstacle(self):
        m = np.full((240, 240), True, dtype=bool)
        adapter = FakeNavAdapter(m, (120.0, 120.0), heading_deg=0.0)

        def _freeze_move(*args, **kwargs):
            return {"stopped": "TIME_UP", "moved_px": None, "batches": 2, "elapsed_ms": 300}

        adapter.move_slice = _freeze_move  # type: ignore[assignment]
        ctrl = LocalNavController(adapter)
        res = ctrl.step(NavGoal(kind="point", target_xy=(120.0, 60.0)))
        self.assertEqual(res.status, "freeze_suspected")
        self.assertEqual(len(ctrl.costmap.obstacles), 0)

    def test_win32_adapter_lazy_import_safe(self):
        ad = Win32NavAdapter()
        self.assertIsNone(ad._nav_ctrl)


if __name__ == "__main__":
    unittest.main()
