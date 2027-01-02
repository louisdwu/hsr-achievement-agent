"""2D synthetic simulation benchmark suite & pure-CPU profiler for `scripts/nav/`."""
from __future__ import annotations

import argparse
import json
import math
import pathlib
import sys
import time
from typing import Any

import numpy as np
from PIL import Image

NAV_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_DIR = NAV_DIR.parent
ROOT_DIR = SCRIPTS_DIR.parent
for _p in (str(SCRIPTS_DIR), str(SCRIPTS_DIR / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from nav.adapter import FakeNavAdapter  # noqa: E402
from nav.controller import LocalNavController  # noqa: E402
from nav.costmap import LocalCostmap  # noqa: E402
from nav.markers import detect_minimap_portal_icons, detect_minimap_quest_marker  # noqa: E402
from nav.planner import plan_local_path  # noqa: E402
from nav.types import ControllerConfig, MinimapFrame, NavGoal, PlannerConfig  # noqa: E402


try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

def _make_canvas(w: int = 260, h: int = 260, fill: bool = False) -> np.ndarray:
    return np.full((h, w), fill, dtype=bool)


def scenario_courtyard_detour() -> dict[str, Any]:
    """1. Replicates `last_stop.jpg`: NE rim-clamped target, blocking wall, true path via NW."""
    m = _make_canvas(240, 240, False)
    # South spawn plaza
    m[130:175, 65:155] = True
    # Blocking thick wall between player (115, 145) and NE target (178, 70)
    m[90:130, 105:195] = False
    # True corridor going West -> North -> East
    m[65:155, 55:85] = True
    m[50:82, 55:190] = True
    # NE goal chamber
    m[48:88, 155:198] = True
    adapter = FakeNavAdapter(m, (118.0, 150.0), heading_deg=30.0, px_per_sec=28.0)
    ctrl = LocalNavController(adapter, ControllerConfig(max_sprint_ms=550, px_per_sec=28.0))
    goal = NavGoal(kind="point", target_xy=(176.0, 68.0), radius=9.0, is_rim_clamped=True, has_portal_badge=True)
    res = ctrl.navigate_to(goal, max_steps=65, max_s=15.0)
    final_dist = math.hypot(adapter.x - 176.0, adapter.y - 68.0)
    return {
        "name": "courtyard_detour",
        "ok": res["status"] == "arrived" or final_dist <= 12.0,
        "status": res["status"],
        "steps_used": res["steps_used"],
        "final_dist_px": round(final_dist, 1),
        "wall_hits": adapter.wall_hits,
    }


def scenario_invisible_3d_obstacle() -> dict[str, Any]:
    """2. Minimap looks open, physics layer hides a 3D tree root/railing blocking the center."""
    m = _make_canvas(240, 240, False)
    m[45:195, 75:165] = True
    phys = m.copy()
    # Hidden 3D obstacle bar across the center lane (y=115..124, x=100..136)
    phys[114:124, 100:136] = False
    adapter = FakeNavAdapter(m, (118.0, 155.0), heading_deg=0.0, physics_walkable=phys, px_per_sec=28.0)
    ctrl = LocalNavController(adapter, ControllerConfig(max_sprint_ms=450, px_per_sec=28.0))
    goal = NavGoal(kind="point", target_xy=(118.0, 72.0), radius=9.0)
    res = ctrl.navigate_to(goal, max_steps=75, max_s=15.0)
    final_dist = math.hypot(adapter.x - 118.0, adapter.y - 72.0)
    return {
        "name": "invisible_3d_obstacle",
        "ok": res["status"] == "arrived" or final_dist <= 12.0,
        "status": res["status"],
        "steps_used": res["steps_used"],
        "final_dist_px": round(final_dist, 1),
        "obstacles_injected": len(ctrl.costmap.obstacles),
        "wall_hits": adapter.wall_hits,
    }


def scenario_u_dead_end() -> dict[str, Any]:
    """3. Player starts inside a U-shaped cul-de-sac facing target behind back wall."""
    m = _make_canvas(240, 240, False)
    # Interior of U trap (open only to the North at y=75)
    m[80:145, 96:144] = True
    # Top escape corridor going North then looping East & South around the U
    m[50:82, 96:186] = True
    m[50:190, 160:192] = True
    # Outer south target room directly behind the bottom wall of the U
    m[162:192, 98:192] = True
    adapter = FakeNavAdapter(m, (120.0, 130.0), heading_deg=180.0, px_per_sec=28.0)
    ctrl = LocalNavController(adapter, ControllerConfig(max_sprint_ms=550, px_per_sec=28.0))
    goal = NavGoal(kind="point", target_xy=(120.0, 176.0), radius=9.0)
    res = ctrl.navigate_to(goal, max_steps=85, max_s=15.0)
    final_dist = math.hypot(adapter.x - 120.0, adapter.y - 176.0)
    return {
        "name": "u_dead_end",
        "ok": res["status"] == "arrived" or final_dist <= 12.0,
        "status": res["status"],
        "steps_used": res["steps_used"],
        "final_dist_px": round(final_dist, 1),
        "wall_hits": adapter.wall_hits,
    }


def scenario_narrow_corridor() -> dict[str, Any]:
    """4. Winding narrow S-shaped doorway corridor testing LoS pulling + Pure Pursuit."""
    m = _make_canvas(240, 240, False)
    m[155:175, 45:125] = True
    m[105:175, 110:128] = True
    m[105:123, 110:178] = True
    m[62:123, 162:180] = True
    m[60:78, 162:208] = True
    adapter = FakeNavAdapter(m, (56.0, 165.0), heading_deg=90.0, px_per_sec=26.0)
    ctrl = LocalNavController(adapter, ControllerConfig(max_sprint_ms=500, px_per_sec=26.0))
    goal = NavGoal(kind="point", target_xy=(198.0, 69.0), radius=8.0)
    res = ctrl.navigate_to(goal, max_steps=80, max_s=15.0)
    final_dist = math.hypot(adapter.x - 198.0, adapter.y - 69.0)
    return {
        "name": "narrow_corridor",
        "ok": res["status"] == "arrived" or final_dist <= 12.0,
        "status": res["status"],
        "steps_used": res["steps_used"],
        "final_dist_px": round(final_dist, 1),
        "wall_hits": adapter.wall_hits,
        "turn_deg_total": round(adapter.turn_deg_total, 1),
    }


def scenario_f_prompt_brake() -> dict[str, Any]:
    """5. High-speed sprint along corridor accurately brakes on safe `[F]` prompt."""
    m = _make_canvas(240, 240, False)
    m[40:200, 95:145] = True
    f_zones = [{"xy": (120.0, 120.0), "radius": 8.0, "text": "开启战利品"}]
    adapter = FakeNavAdapter(m, (120.0, 175.0), heading_deg=0.0, f_zones=f_zones, px_per_sec=36.0)
    ctrl = LocalNavController(adapter, ControllerConfig(max_sprint_ms=900, px_per_sec=36.0))
    goal = NavGoal(kind="point", target_xy=(120.0, 65.0), radius=6.0, f_targets=("战利品",))
    res = ctrl.navigate_to(goal, max_steps=25, max_s=10.0)
    return {
        "name": "f_prompt_brake",
        "ok": res["status"] == "f_match" and res.get("f_text") == "开启战利品" and not adapter.blocked_f_hits,
        "status": res["status"],
        "steps_used": res["steps_used"],
        "f_text": res.get("f_text"),
        "stop_y": round(adapter.y, 1),
    }


def run_all_scenarios() -> dict[str, Any]:
    results = [
        scenario_courtyard_detour(),
        scenario_invisible_3d_obstacle(),
        scenario_u_dead_end(),
        scenario_narrow_corridor(),
        scenario_f_prompt_brake(),
    ]
    passed = sum(1 for r in results if r["ok"])
    return {
        "ok": passed == len(results),
        "passed": passed,
        "total": len(results),
        "scenarios": results,
    }


def benchmark_pure_cpu(img_dir: pathlib.Path, *, limit: int = 100) -> dict[str, Any]:
    """Measure pure-CPU `markers + costmap.update + planner.plan` latency (no OCR)."""
    import minimap_planner as mp  # noqa: E402
    import observe as obs_mod  # noqa: E402

    paths = sorted([p for p in img_dir.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png")])
    if limit > 0:
        paths = paths[:limit]
    cm = LocalCostmap()
    cfg = PlannerConfig()
    core_ms: list[float] = []
    full_ms: list[float] = []
    world_count = 0

    for p in paths:
        with Image.open(p) as im:
            t_full0 = time.perf_counter()
            hdg, iou = obs_mod.detect_minimap_heading(im)
            if iou < 0.45:
                continue
            world_count += 1
            frame = MinimapFrame.from_pil(im, heading_deg=hdg, heading_iou=iou, detect_heading=False)
            seg = mp.extract_walkable_mask(frame.mm_rgb, heading_deg=hdg)
            walkable = seg["walkable"]

            t_core0 = time.perf_counter()
            marker = detect_minimap_quest_marker(frame)
            portals = detect_minimap_portal_icons(frame, walkable) if (marker and marker.get("has_portal_badge")) else []
            cm.update(walkable)
            if marker is not None:
                goal = NavGoal(
                    kind="point",
                    target_xy=(float(marker["xy"][0]), float(marker["xy"][1])),
                    has_portal_badge=bool(marker.get("has_portal_badge")),
                    is_rim_clamped=bool(marker.get("is_rim_clamped")),
                )
                plan_local_path(cm, goal, portal_icons=portals, config=cfg)
            core_ms.append((time.perf_counter() - t_core0) * 1000.0)
            full_ms.append((time.perf_counter() - t_full0) * 1000.0)

    def _stats(vs: list[float]) -> dict[str, float]:
        if not vs:
            return {"avg_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0}
        arr = np.asarray(vs, dtype=np.float64)
        return {
            "avg_ms": round(float(arr.mean()), 2),
            "p95_ms": round(float(np.percentile(arr, 95)), 2),
            "max_ms": round(float(arr.max()), 2),
        }

    return {
        "world_frames": world_count,
        "core_markers_costmap_plan": _stats(core_ms),
        "full_with_heading_and_extract": _stats(full_ms),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="2D simulation replay & pure-CPU benchmark for scripts/nav/")
    ap.add_argument("--bench-dir", default=None, help="Optional screenshot directory to benchmark pure-CPU latency")
    ap.add_argument("--limit", type=int, default=100)
    args = ap.parse_args(argv)
    out: dict[str, Any] = run_all_scenarios()
    if args.bench_dir:
        out["benchmark"] = benchmark_pure_cpu(pathlib.Path(args.bench_dir), limit=args.limit)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
