#!/usr/bin/env python3
"""Offline minimap navigation replay & benchmark CLI (Phase 0).

Evaluates `minimap_planner` + `pc_auto_story` quest-marker detection and
heading recommendation across a directory of screenshots (e.g.
`cache/pc_bridge/stalls` and `cache/pc_bridge/last_stop.jpg`).

Read-only with respect to the game and never modifies input images.
Optional debug output goes to `cache/nav_eval/` (gitignored).

Usage:
  python scripts/tools/nav_eval.py
  python scripts/tools/nav_eval.py --dir cache/pc_bridge/stalls --image cache/pc_bridge/last_stop.jpg --json-out cache/nav_eval/baseline.json
  python scripts/tools/nav_eval.py --dir cache/pc_bridge/stalls --compare cache/nav_eval/baseline.json --json-out cache/nav_eval/after.json
"""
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

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_DIR = TOOLS_DIR.parent
ROOT_DIR = SCRIPTS_DIR.parent
for _p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import minimap_planner as mp  # noqa: E402
import observe as obs_mod  # noqa: E402
import pc_auto_story as pas  # noqa: E402
from nav import MinimapFrame  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

DEFAULT_STALLS_DIR = ROOT_DIR / "cache" / "pc_bridge" / "stalls"
DEFAULT_LAST_STOP_IMG = ROOT_DIR / "cache" / "pc_bridge" / "last_stop.jpg"
DEFAULT_CACHE_DIR = ROOT_DIR / "cache" / "nav_eval"
SUPPORTED_EXTS = (".jpg", ".jpeg", ".png", ".webp")
CARDINALS_8 = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


def heading_to_bucket(deg: float | None) -> str:
    if deg is None or not math.isfinite(deg):
        return "none"
    idx = int(((float(deg) % 360.0) + 22.5) // 45.0) % 8
    return CARDINALS_8[idx]


def ray_hits_wall(
    walkable: np.ndarray,
    seed_xy: tuple[int, int],
    heading_deg: float | None,
    *,
    max_dist_px: float = 12.0,
    min_free_px: float = 5.0,
) -> bool | None:
    """Return True if walking straight along `heading_deg` hits a non-walkable pixel early."""
    if heading_deg is None or not math.isfinite(heading_deg):
        return None
    if walkable is None or walkable.size == 0 or not np.any(walkable):
        return None
    rad = math.radians(float(heading_deg))
    vx = math.sin(rad)
    vy = -math.cos(rad)
    sx, sy = float(seed_xy[0]), float(seed_xy[1])
    h, w = walkable.shape[:2]
    free_steps = 0.0
    step = 1.0
    d = step
    while d <= max_dist_px:
        nx = int(round(sx + vx * d))
        ny = int(round(sy + vy * d))
        if not (0 <= nx < w and 0 <= ny < h):
            return free_steps < min_free_px
        if not bool(walkable[ny, nx]):
            return free_steps < min_free_px
        free_steps = d
        d += step
    return False


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    arr = np.asarray(values, dtype=np.float64)
    return round(float(np.percentile(arr, pct)), 2)


def _mean(values: list[float]) -> float:
    if not values:
        return 0.0
    return round(float(sum(values) / len(values)), 2)


def _detect_quest_marker(im: Image.Image) -> dict[str, Any] | None:
    """Use upgraded `detect_minimap_quest_marker` when present, else legacy wrapper."""
    fn = getattr(pas, "detect_minimap_quest_marker", None)
    if callable(fn):
        return fn(im)
    xy = pas.detect_minimap_gold_target(im)
    if xy is None:
        return None
    dist = math.hypot(xy[0] - mp.MM_CENTER[0], xy[1] - mp.MM_CENTER[1])
    return {
        "xy": [int(xy[0]), int(xy[1])],
        "dist_px": round(dist, 2),
        "is_rim_clamped": bool(dist >= 66.0),
        "elevation": "unknown",
        "has_portal_badge": False,
        "area": None,
    }


def evaluate_image(
    im: Image.Image,
    label: str = "frame",
    *,
    snap_radius: int = pas.PLAN_SNAP_RADIUS,
    ray_max_px: float = 12.0,
    ray_min_free_px: float = 5.0,
) -> dict[str, Any]:
    """Evaluate minimap extraction, marker detection and heading decision on one frame."""
    t_total0 = time.perf_counter()
    hdg, iou = obs_mod.detect_minimap_heading(im)
    is_world = bool(iou >= pas.WORLD_IOU_MIN)

    frame = MinimapFrame.from_pil(im, heading_deg=hdg, heading_iou=iou, detect_heading=False)
    mm_rgb = frame.mm_rgb
    seg = mp.extract_walkable_mask(mm_rgb, heading_deg=hdg)
    walkable = seg["walkable"]
    dist_map = seg["dist_map"]
    seed_xy = seg.get("seed_xy", mp.MM_CENTER)
    has_geo = bool(seg.get("has_geometry", False))
    walkable_px = int(seg.get("walkable_px", 0))
    extract_ms = float(seg.get("extract_ms", 0.0))

    marker = _detect_quest_marker(frame) if is_world else None
    portal_fn = getattr(pas, "detect_minimap_portal_icons", None)
    portals: list[dict[str, Any]] = []
    if is_world and callable(portal_fn):
        try:
            portals = list(portal_fn(frame, walkable) or [])
        except Exception:
            portals = []

    target_xy = tuple(marker["xy"]) if marker is not None else None
    plan_mode = "none"
    recommended_hdg: float | None = None
    astar_ok = False
    blind_fallback = False
    frontier_score: float | None = None

    if is_world and target_xy is not None:
        plan_fn = getattr(pas, "plan_world_heading", None)
        if callable(plan_fn):
            decision = plan_fn(
                frame,
                marker=marker,
                seg_info=seg,
                portals=portals,
                snap_radius=snap_radius,
            )
            plan_mode = str(decision.get("mode", "none"))
            raw_hdg = decision.get("heading_deg")
            recommended_hdg = round(float(raw_hdg), 1) if raw_hdg is not None else None
            astar_ok = bool(decision.get("astar_ok", plan_mode == "astar"))
            blind_fallback = bool(decision.get("blind_fallback", plan_mode == "fallback_straight"))
            if decision.get("frontier_score") is not None:
                frontier_score = round(float(decision["frontier_score"]), 3)
        else:
            # Baseline behavior before Phase 0: A* if segments exist, else straight atan2 fallback
            plan, _ = mp.plan_from_pil(
                im.convert("RGB"),
                target=(int(target_xy[0]), int(target_xy[1])),
                snap_radius=snap_radius,
                render_diag=False,
            )
            segs = plan.get("segments") or []
            if segs:
                astar_ok = True
                plan_mode = "astar"
                recommended_hdg = round(float(segs[0]["heading_deg"]), 1)
            else:
                ox = float(target_xy[0]) - float(mp.MM_CENTER[0])
                oy = float(target_xy[1]) - float(mp.MM_CENTER[1])
                recommended_hdg = round((math.degrees(math.atan2(ox, -oy)) + 360.0) % 360.0, 1)
                plan_mode = "fallback_straight"
                blind_fallback = True
    elif is_world:
        plan_mode = "no_target" if has_geo else "no_geometry"

    wall_hit = (
        ray_hits_wall(walkable, seed_xy, recommended_hdg, max_dist_px=ray_max_px, min_free_px=ray_min_free_px)
        if is_world and has_geo and recommended_hdg is not None
        else None
    )
    total_ms = round((time.perf_counter() - t_total0) * 1000.0, 2)

    return {
        "file": label,
        "size": list(im.size),
        "is_world": is_world,
        "world_iou": round(float(iou), 3),
        "has_geometry": has_geo,
        "walkable_px": walkable_px,
        "walkable_ratio": round(float(seg.get("walkable_ratio", 0.0)), 3),
        "extract_ms": round(extract_ms, 2),
        "total_ms": total_ms,
        "quest_found": marker is not None,
        "quest_xy": list(marker["xy"]) if marker is not None else None,
        "quest_dist_px": marker.get("dist_px") if marker is not None else None,
        "is_rim_clamped": bool(marker.get("is_rim_clamped", False)) if marker is not None else False,
        "elevation": str(marker.get("elevation", "none")) if marker is not None else "none",
        "has_portal_badge": bool(marker.get("has_portal_badge", False)) if marker is not None else False,
        "portal_icon_count": len(portals),
        "astar_ok": astar_ok,
        "plan_mode": plan_mode,
        "blind_fallback": blind_fallback,
        "recommended_hdg": recommended_hdg,
        "heading_bucket": heading_to_bucket(recommended_hdg),
        "wall_hit": wall_hit,
        "frontier_score": frontier_score,
    }


def summarize_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    world_recs = [r for r in records if r["is_world"]]
    quest_recs = [r for r in world_recs if r["quest_found"]]
    geo_recs = [r for r in world_recs if r["has_geometry"]]
    hdg_recs = [r for r in world_recs if r["recommended_hdg"] is not None]
    wall_checked = [r for r in world_recs if r["wall_hit"] is not None]

    elevation_counts: dict[str, int] = {}
    mode_counts: dict[str, int] = {}
    hdg_dist: dict[str, int] = {k: 0 for k in CARDINALS_8}
    for r in quest_recs:
        ev = r["elevation"]
        elevation_counts[ev] = elevation_counts.get(ev, 0) + 1
    for r in world_recs:
        pm = r["plan_mode"]
        mode_counts[pm] = mode_counts.get(pm, 0) + 1
    for r in hdg_recs:
        b = r["heading_bucket"]
        if b in hdg_dist:
            hdg_dist[b] += 1

    extract_times = [float(r["extract_ms"]) for r in records]
    total_times = [float(r["total_ms"]) for r in records]
    walkable_vals = [float(r["walkable_px"]) for r in geo_recs]

    blind_cnt = sum(1 for r in quest_recs if r["blind_fallback"])
    astar_cnt = sum(1 for r in quest_recs if r["astar_ok"])
    frontier_cnt = sum(1 for r in quest_recs if r["plan_mode"] == "frontier")
    rim_cnt = sum(1 for r in quest_recs if r["is_rim_clamped"])
    portal_badge_cnt = sum(1 for r in quest_recs if r["has_portal_badge"])
    portal_icon_frames = sum(1 for r in world_recs if r["portal_icon_count"] > 0)
    wall_hit_cnt = sum(1 for r in wall_checked if r["wall_hit"])

    n_world = max(1, len(world_recs))
    n_quest = max(1, len(quest_recs))
    n_wall = max(1, len(wall_checked))

    return {
        "frame_count": len(records),
        "world_frame_count": len(world_recs),
        "has_geometry_count": len(geo_recs),
        "has_geometry_rate": round(len(geo_recs) / n_world, 4) if world_recs else 0.0,
        "extract_ms_avg": _mean(extract_times),
        "extract_ms_p95": _percentile(extract_times, 95),
        "total_ms_avg": _mean(total_times),
        "total_ms_p95": _percentile(total_times, 95),
        "walkable_px_avg": _mean(walkable_vals),
        "quest_found_count": len(quest_recs),
        "quest_hit_rate": round(len(quest_recs) / n_world, 4) if world_recs else 0.0,
        "rim_clamped_count": rim_cnt,
        "rim_clamped_rate": round(rim_cnt / n_quest, 4) if quest_recs else 0.0,
        "portal_badge_count": portal_badge_cnt,
        "portal_badge_rate": round(portal_badge_cnt / n_quest, 4) if quest_recs else 0.0,
        "portal_icon_frames": portal_icon_frames,
        "elevation_counts": elevation_counts,
        "astar_direct_success_count": astar_cnt,
        "astar_direct_success_rate": round(astar_cnt / n_quest, 4) if quest_recs else 0.0,
        "frontier_rescue_count": frontier_cnt,
        "blind_fallback_count": blind_cnt,
        "blind_fallback_rate": round(blind_cnt / n_quest, 4) if quest_recs else 0.0,
        "wall_checked_count": len(wall_checked),
        "wall_hit_count": wall_hit_cnt,
        "wall_hit_rate": round(wall_hit_cnt / n_wall, 4) if wall_checked else 0.0,
        "plan_mode_counts": mode_counts,
        "heading_distribution": hdg_dist,
    }


def collect_image_paths(dirs: list[str], images: list[str]) -> list[pathlib.Path]:
    found: list[pathlib.Path] = []
    seen: set[str] = set()

    def _add(p: pathlib.Path) -> None:
        key = str(p.resolve())
        if key not in seen and p.is_file() and p.suffix.lower() in SUPPORTED_EXTS:
            seen.add(key)
            found.append(p)

    if not dirs and not images:
        if DEFAULT_STALLS_DIR.is_dir():
            for p in sorted(DEFAULT_STALLS_DIR.iterdir()):
                _add(p)
        if DEFAULT_LAST_STOP_IMG.is_file():
            _add(DEFAULT_LAST_STOP_IMG)
        return found

    for d in dirs:
        dp = pathlib.Path(d)
        if dp.is_dir():
            for p in sorted(dp.iterdir()):
                _add(p)
        elif dp.is_file():
            _add(dp)
    for img in images:
        _add(pathlib.Path(img))
    return found


def format_comparison(baseline: dict[str, Any], current: dict[str, Any]) -> str:
    b_sum = baseline.get("summary", {})
    c_sum = current.get("summary", {})
    keys = (
        "frame_count",
        "world_frame_count",
        "has_geometry_rate",
        "extract_ms_avg",
        "extract_ms_p95",
        "total_ms_avg",
        "total_ms_p95",
        "walkable_px_avg",
        "quest_found_count",
        "quest_hit_rate",
        "rim_clamped_rate",
        "portal_badge_rate",
        "portal_icon_frames",
        "astar_direct_success_rate",
        "frontier_rescue_count",
        "blind_fallback_count",
        "blind_fallback_rate",
        "wall_hit_count",
        "wall_hit_rate",
    )
    lines = ["=== nav_eval comparison (baseline -> current) ==="]
    for k in keys:
        bv = b_sum.get(k)
        cv = c_sum.get(k)
        delta_s = ""
        if isinstance(bv, (int, float)) and isinstance(cv, (int, float)):
            d = cv - bv
            delta_s = f" ({d:+.4f})" if isinstance(bv, float) or isinstance(cv, float) else f" ({d:+d})"
        lines.append(f"  {k:28s}: {bv} -> {cv}{delta_s}")

    b_frames = {r["file"]: r for r in baseline.get("per_frame", [])}
    changes: list[str] = []
    for r in current.get("per_frame", []):
        br = b_frames.get(r["file"])
        if not br:
            continue
        if br.get("plan_mode") != r.get("plan_mode") or br.get("recommended_hdg") != r.get("recommended_hdg"):
            changes.append(
                f"  {r['file']}: {br.get('plan_mode')}({br.get('recommended_hdg')}) -> "
                f"{r.get('plan_mode')}({r.get('recommended_hdg')}) wall_hit:{br.get('wall_hit')}->{r.get('wall_hit')}"
            )
    lines.append(f"--- changed decisions: {len(changes)} ---")
    lines.extend(changes[:25])
    if len(changes) > 25:
        lines.append(f"  ... ({len(changes) - 25} more)")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Offline minimap navigation replay benchmark CLI")
    ap.add_argument("--dir", action="append", default=[], help="Directory of screenshots (repeatable)")
    ap.add_argument("--image", action="append", default=[], help="Single screenshot path (repeatable)")
    ap.add_argument("--json-out", default=None, help="Optional path to write full JSON summary")
    ap.add_argument("--compare", default=None, help="Optional baseline JSON path to diff against")
    ap.add_argument("--limit", type=int, default=0, help="Optional max frame count (0=all)")
    ap.add_argument("--snap-radius", type=int, default=pas.PLAN_SNAP_RADIUS)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = collect_image_paths(args.dir, args.image)
    if args.limit > 0:
        paths = paths[: args.limit]
    if not paths:
        print(json.dumps({"ok": False, "error": "no images found"}, ensure_ascii=False))
        return 1

    records: list[dict[str, Any]] = []
    for p in paths:
        try:
            with Image.open(p) as im:
                rec = evaluate_image(im, label=p.name, snap_radius=args.snap_radius)
        except Exception as exc:
            rec = {
                "file": p.name,
                "size": [],
                "is_world": False,
                "world_iou": 0.0,
                "has_geometry": False,
                "walkable_px": 0,
                "walkable_ratio": 0.0,
                "extract_ms": 0.0,
                "total_ms": 0.0,
                "quest_found": False,
                "quest_xy": None,
                "quest_dist_px": None,
                "is_rim_clamped": False,
                "elevation": "none",
                "has_portal_badge": False,
                "portal_icon_count": 0,
                "astar_ok": False,
                "plan_mode": "error",
                "blind_fallback": False,
                "recommended_hdg": None,
                "heading_bucket": "none",
                "wall_hit": None,
                "frontier_score": None,
                "error": str(exc),
            }
        records.append(rec)

    payload = {
        "ok": True,
        "summary": summarize_records(records),
        "per_frame": records,
    }
    if args.json_out:
        out_p = pathlib.Path(args.json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.compare:
        base_data = json.loads(pathlib.Path(args.compare).read_text(encoding="utf-8"))
        print(format_comparison(base_data, payload))
    else:
        print(json.dumps(payload["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
