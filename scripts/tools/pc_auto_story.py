#!/usr/bin/env python3
"""PC child-session auto-story runner powered by `pc_bridge` + A* minimap planning.

⚠️ 仅限本地使用，不允许提交上游 PR（local-only; DO NOT include in upstream PRs）。

Reuses hsr-agent's native PC modules at ANY 16:9 resolution (1920x1080,
2560x1440, 3840x2160) via `ui_coords.ref_to_client`:
  - `backends.pc_bridge`: session-bound WGC capture + Win32 RPC input + audit `note`
  - `observe`: PC minimap heading/camera, F-prompt, OCR, combat HUD state
  - `minimap_planner`: A* centerline path planning around walls/corners
  - `teleport`: cross-floor quest-goto teleport recovery when stuck

All high-level actions, planning decisions, and stop reasons are reported to
Lumine2-9070GRE's unified `audit_log.py` timeline via `pc_bridge.note(...)`.

Usage:
  HSR_BACKEND=pc_bridge python3 scripts/tools/pc_auto_story.py
  HSR_BACKEND=pc_bridge python3 scripts/tools/pc_auto_story.py --max-minutes 30
  HSR_BACKEND=pc_bridge python3 scripts/tools/pc_auto_story.py --dry-run --max-steps 5
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime
import io
import json
import math
import os
import pathlib
import re
import sys
import tempfile
import time
from typing import Any

import cv2
import numpy as np
from PIL import Image

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_DIR = TOOLS_DIR.parent
ROOT_DIR = SCRIPTS_DIR.parent
DEFAULT_STOP_FILE = ROOT_DIR / "cache" / "pc_bridge" / "last_stop.json"
DEFAULT_STATE_FILE = ROOT_DIR / "cache" / "pc_bridge" / "story_state.json"
DEFAULT_NOTIFY_FILE = ROOT_DIR / "cache" / "pc_bridge" / "agent_notify.json"
STALL_DIR = ROOT_DIR / "cache" / "pc_bridge" / "stalls"
STALL_SNAPSHOT_KEEP = 100
AUDIT_LOG_HINT = (
    "Lumine2-9070GRE/standalone/windows-rocm-dev5/audit_log.py "
    "(results/logs/audit/activity.jsonl) / pc_bridge note RPC"
)
# Top-left quest tracker sits right below the minimap in 16:9 PC UI.
QUEST_TITLE_ROI_NORM = (0.015, 0.24, 0.24, 0.40)
for _p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import observe as obs_mod  # noqa: E402
import ui_coords  # noqa: E402
from backends import nav_pc_bridge, pc_bridge as pcb  # noqa: E402
import minimap_planner as mp  # noqa: E402
import teleport as tp  # noqa: E402
from nav import (
    ControllerConfig as _ControllerConfig,
    LocalNavController as _LocalNavController,
    MinimapFrame as _NavMinimapFrame,
    NavGoal as _NavGoal,
    PCBridgeNavAdapter as _PCBridgeNavAdapter,
    markers as _nav_markers,
    planner as _nav_planner,
)  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# Calibrated in 1920x1080 PC client space, stored in 2560x1440 reference space
# so `ui_coords.ref_to_client` scales accurately to 1080p / 1440p / 4K.
SKIP_BTN_REF = (1944, 80)          # 1920x1080 -> (1458, 60)
CONFIRM_BTN_REF = (1549, 1013)     # 1920x1080 -> (1162, 760)
PHOTO_CLOSE_BTN_REF = (2482, 59)   # 1920x1080 -> (1862, 44)
PHOTO_TITLE_ROI_NORM = (0.35, 0.035, 0.65, 0.12)
PHOTO_SUCCESS_KEYWORDS = ("拍摄成功",)
# Right-side Esc Phone Menu panel (calibrated from 2027-01-02 21:31 incident).
PHONE_MENU_ROI_NORM = (0.65, 0.19, 0.95, 0.90)
PHONE_MENU_KEYWORDS = (
    "开拓等级",
    "均衡等级",
    "里程",
    "无名勋礼",
    "游戏工具",
    "联机玩法",
    "教学目录",
    "旅情事记",
    "委托",
    "跃迁",
    "合成",
    "成就",
    "编队",
    "背包",
)
PHONE_MENU_MIN_HITS = 2
PHONE_CLOSE_MAX_ATTEMPTS = 1
PHONE_CLOSE_COOLDOWN_S = 10.0
# Puzzle mini-game UI ROIs (calibrated from 2027-01-02 21:08 Janus Passage incident).
PUZZLE_BOTTOM_ROI_NORM = (0.30, 0.78, 0.70, 0.91)
PUZZLE_RULES_ROI_NORM = (0.78, 0.01, 0.96, 0.10)
PUZZLE_RESET_ROI_NORM = (0.01, 0.79, 0.13, 0.94)
PUZZLE_TL_ROI_NORM = (0.015, 0.07, 0.28, 0.25)
SKIP_SCORE_MIN = 0.55
CONFIRM_STRIP_MIN = 195.0
CONFIRM_TOP_MIN = 195.0
CONFIRM_TOP_STD_MAX = 25.0
WORLD_IOU_MIN = 0.35
PLAN_SNAP_RADIUS = 24
STALL_DELTA_MIN = 2.0
UI_STUCK_DELTA_MIN = 1.2
MINIMAP_CORR_MIN = 0.20
MINIMAP_MOVE_RESET_PX = 3.0
MINIMAP_BLIND_LIMIT = 6
PEEL_STALL_STREAK = 2
UNSTUCK_BACKOFF_STALL_STREAK = 3
UNSTUCK_BACKOFF_HOLD_MS = 1050
UNSTUCK_BACKOFF_TURN_DEG = 120.0
MAX_STALL_STREAK = 4
MAX_RECOVERIES = 3
MAX_UI_STUCK = 8
MAX_SKIP_CLICKS = 20
COMBAT_TOGGLE_COOLDOWN_S = 15.0
COMBAT_TOGGLE_CONFIRM_FRAMES = 2
# Per combat encounter: initial click + at most one retry after a failed
# screenshot confirmation. Prevents toggle-button spam (clicking an already-on
# toggle would switch it OFF again).
MAX_COMBAT_TOGGLE_ATTEMPTS = 2
TURN_DEADBAND_DEG = 16.0
TURN_GAIN = 0.38
TURN_MAX_DEG = 60.0
INITIAL_MAP_GOTO_DIST_PX = 60.0
# Phase 0: structured quest marker, dynamic obstacle disks, frontier exploration & sliced sprint.
QUEST_RIM_CLAMP_DIST_PX = 66.0
ANCHOR_COOLDOWN_STEPS = 20
SPRINT_HOLD_MS = 800
SPRINT_STALL_CHECK_MS = 250
SPRINT_STALL_MIN_PX = 1.5
SPRINT_STALL_PATIENCE = 2
OBSTACLE_INJECT_DIST_PX = 8.0
OBSTACLE_INJECT_RADIUS_PX = 7.0
OBSTACLE_TTL_STEPS = 14
BLOCKED_HEADING_TTL_STEPS = 12
BLOCKED_HEADING_MERGE_DEG = 20.0
BLOCKED_HEADING_SIGMA_DEG = 32.0
# Screen-space yellow quest diamond detection (complements minimap A* navigation).
# Calibrated in 1920x1080 PC client space (scaled via `_to_1080p_bgr`).
SCREEN_DIAMOND_HSV_LOW = (14, 100, 135)
SCREEN_DIAMOND_HSV_HIGH = (34, 255, 255)
SCREEN_DIAMOND_UI_MASKS_1080P = (
    (0, 0, 420, 420),         # top-left minimap + HUD buttons + quest tracker
    (1260, 0, 1920, 115),     # top-right menu icons + latency badge
    (1615, 190, 1920, 700),   # right-side party list
    (0, 880, 320, 1080),      # bottom-left chat / Enter / UID
    (1520, 720, 1920, 1080),  # bottom-right skill buttons
)
SCREEN_DIAMOND_SIZE_MIN = 16
SCREEN_DIAMOND_SIZE_MAX = 56
SCREEN_DIAMOND_ASPECT_MIN = 0.72
SCREEN_DIAMOND_AREA_MIN = 80.0
SCREEN_DIAMOND_AREA_MAX = 1800.0
SCREEN_DIAMOND_EXTENT_RANGE = (0.25, 0.72)
SCREEN_DIAMOND_FILL_RANGE = (0.18, 0.70)
SCREEN_DIAMOND_GOLD_PX_MIN = 50.0
SCREEN_DIAMOND_CORNER_MAX = 0.15
SCREEN_DIAMOND_SYM_MIN = 0.60
SCREEN_DIAMOND_DICE_MIN = 0.72
SCREEN_DIAMOND_RING_CONTRAST_MIN = 35.0
# Conservative steering from screen-diamond horizontal offset [-1, 1].
SCREEN_DIAMOND_DEADBAND_NORM = 0.08
SCREEN_DIAMOND_HALF_FOV_DEG = 45.0
SCREEN_DIAMOND_TURN_GAIN = 0.65
SCREEN_DIAMOND_MAX_TURN_DEG = 32.0
SCREEN_DIAMOND_ASSIST_DIST_PX = 32.0
SCREEN_DIAMOND_ASSIST_GAIN = 0.45
SCREEN_DIAMOND_ASSIST_MAX_TURN_DEG = 14.0
# Capture-freeze guard (2027-01-02 stall incident): with client-bitblt returning a
# frozen frame (settings menu / console window covering the game), the world branch
# kept re-steering toward a stale heading and peeling endlessly. After a real turn
# the frame MUST change; N consecutive delta~0 + mm-unreadable steps despite turns
# => the capture pipeline is frozen: attempt one focus+ESC recovery, else stop clean.
CAPTURE_FREEZE_STREAK_LIMIT = 4
# Post-turn verification: re-read camera_deg after each commanded turn and shrink
# px_per_deg (floor TURN_VERIFY_PPD_FLOOR) when the actual turn overshot the
# commanded step by >TURN_VERIFY_OVERSHOOT_RATIO or went the wrong way.
TURN_VERIFY_OVERSHOOT_RATIO = 1.8
TURN_VERIFY_PPD_FLOOR = 10.0
# Repeated-F loop guard (2027-01-02 incident): repeatable flavor-text prompts
# (e.g. "调查" on a cocoon) keep showing `has_f=True` in world state after F is
# pressed. After F_LOOP_MAX_PRESSES consecutive presses without leaving world,
# losing the prompt, or moving on the minimap, ignore F for F_LOOP_COOLDOWN_STEPS
# and fall through to normal navigation (V / nav_sprint) so we walk away.
F_LOOP_MAX_PRESSES = 3
F_LOOP_COOLDOWN_STEPS = 6
# Transient empty/black/flat capture retry (2027-01-02 fade-to-black incident):
# scene transitions can yield a single empty/black/flat frame before recovering.
TRANSIENT_CAPTURE_RETRIES = 3
TRANSIENT_CAPTURE_RETRY_SLEEP_S = 1.2
_TRANSIENT_CAPTURE_MARKERS = ("empty/black/flat",)
# Foreground-loss wait (2027-01-02 alt-tab incident): pause cleanly and poll
# for game focus without sending inputs or advancing stall/ui_stuck counters.
FOREGROUND_WAIT_MAX_S = 180.0
FOREGROUND_WAIT_POLL_S = 2.5
FOREGROUND_WAIT_NOTE_INTERVAL_S = 15.0
_FOREGROUND_ERROR_MARKERS = ("not foreground", "refused explicit target focus")

# Pure-geometric 34x26 Sobel template for HSR dialogue hollow `▷|` icon (1080p space).
_SKIP_TEMPLATE_CACHE: np.ndarray | None = None
_QUEST_DIAMOND_TEMPLATE_CACHE: tuple[np.ndarray, np.ndarray] | None = None
_QUEST_DISTANCE_RE = re.compile(r"(\d{1,4})\s*(?:米|m\b)", re.IGNORECASE)


def _get_skip_template() -> np.ndarray:
    global _SKIP_TEMPLATE_CACHE
    if _SKIP_TEMPLATE_CACHE is not None:
        return _SKIP_TEMPLATE_CACHE
    scale = 4
    w, h = 34, 26
    canvas = np.zeros((h * scale, w * scale), dtype=np.uint8)
    tri = np.array(
        [[4 * scale, 3 * scale], [4 * scale, 22 * scale], [22 * scale, (25 * scale) // 2]],
        dtype=np.int32,
    )
    cv2.polylines(canvas, [tri], True, 255, 2 * scale, lineType=cv2.LINE_AA)
    cv2.rectangle(canvas, (27 * scale, 3 * scale), (29 * scale, 22 * scale), 255, -1)
    small = cv2.resize(canvas, (w, h), interpolation=cv2.INTER_AREA).astype(np.float32)
    gx = cv2.Sobel(small, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(small, cv2.CV_32F, 0, 1, ksize=3)
    mag = cv2.magnitude(gx, gy)
    mag -= float(mag.mean())
    norm = float(np.linalg.norm(mag))
    _SKIP_TEMPLATE_CACHE = mag / max(norm, 1e-6)
    return _SKIP_TEMPLATE_CACHE


def _to_1080p_bgr(im: Image.Image) -> np.ndarray:
    rgb = np.array(im.convert("RGB"))
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    if bgr.shape[1] != 1920 or bgr.shape[0] != 1080:
        bgr = cv2.resize(bgr, (1920, 1080), interpolation=cv2.INTER_AREA)
    return bgr


def detect_skip_button(im: Image.Image) -> dict[str, Any]:
    w, h = im.size
    bgr = _to_1080p_bgr(im)
    gray = cv2.cvtColor(bgr[40:86, 1430:1490], cv2.COLOR_BGR2GRAY).astype(np.float32)
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    mag = cv2.magnitude(gx, gy)
    tpl = _get_skip_template()
    th, tw = tpl.shape
    best_score = -1.0
    best_xy = (1442, 49)
    for y in range(0, max(1, mag.shape[0] - th + 1)):
        for x in range(0, max(1, mag.shape[1] - tw + 1)):
            patch = mag[y : y + th, x : x + tw]
            p = patch - float(patch.mean())
            n = float(np.linalg.norm(p))
            if n < 1e-5:
                continue
            score = float(np.sum((p / n) * tpl))
            if score > best_score:
                best_score = score
                best_xy = (1430 + x, 40 + y)
    off_ok = abs(best_xy[0] - 1442) <= 10 and abs(best_xy[1] - 49) <= 10
    cx, cy = ui_coords.ref_to_client(SKIP_BTN_REF[0], SKIP_BTN_REF[1], w, h)
    return {
        "found": bool(off_ok and best_score >= SKIP_SCORE_MIN),
        "score": round(best_score, 4),
        "pos_1080p": list(best_xy),
        "click_xy": [cx, cy],
    }


def detect_skip_confirm_dialog(im: Image.Image) -> dict[str, Any]:
    w, h = im.size
    bgr = _to_1080p_bgr(im)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    frame_std = float(np.std(gray))
    strip = gray[740:780, 980:1340]
    top = gray[300:360, 620:1300]
    strip_mean = float(np.mean(strip))
    top_mean = float(np.mean(top))
    top_std = float(np.std(top))
    found = (
        frame_std >= 9.0
        and strip_mean >= CONFIRM_STRIP_MIN
        and top_mean >= CONFIRM_TOP_MIN
        and top_std <= CONFIRM_TOP_STD_MAX
    )
    cx, cy = ui_coords.ref_to_client(CONFIRM_BTN_REF[0], CONFIRM_BTN_REF[1], w, h)
    return {
        "found": bool(found),
        "strip_mean": round(strip_mean, 2),
        "top_mean": round(top_mean, 2),
        "top_std": round(top_std, 2),
        "frame_std": round(frame_std, 2),
        "click_xy": [cx, cy],
    }


@dataclass
class NavMemory:
    """Lightweight session-scoped tactical memory for Phase 0 anti-blind-sprint.

    All coordinates are normalized 200x200 minimap pixels centered at `mp.MM_CENTER`.
    """

    anchor_cooldown_steps: int = ANCHOR_COOLDOWN_STEPS
    blocked_headings: list[dict[str, Any]] = field(default_factory=list)
    local_obstacles: list[list[float]] = field(default_factory=list)  # [ox, oy, r, ttl]
    last_teleport_step: int | None = None
    last_teleport_ok: bool = False
    teleport_count: int = 0

    def record_blocked_heading(
        self,
        angle_deg: float,
        *,
        ttl: int = BLOCKED_HEADING_TTL_STEPS,
        reason: str = "stall",
    ) -> None:
        ang = float(angle_deg) % 360.0
        for item in self.blocked_headings:
            if abs(nav_pc_bridge._angle_diff_deg(item["angle_deg"], ang)) <= BLOCKED_HEADING_MERGE_DEG:
                item["angle_deg"] = round(ang, 1)
                item["ttl"] = max(int(item["ttl"]), int(ttl))
                item["max_ttl"] = max(int(item.get("max_ttl", ttl)), int(ttl))
                item["reason"] = str(reason)
                return
        self.blocked_headings.append(
            {
                "angle_deg": round(ang, 1),
                "ttl": int(ttl),
                "max_ttl": max(1, int(ttl)),
                "reason": str(reason),
            }
        )

    def heading_penalty(self, angle_deg: float, *, sigma_deg: float = BLOCKED_HEADING_SIGMA_DEG) -> float:
        if not self.blocked_headings or sigma_deg <= 0:
            return 0.0
        best = 0.0
        for item in self.blocked_headings:
            diff = abs(nav_pc_bridge._angle_diff_deg(item["angle_deg"], angle_deg))
            if diff >= sigma_deg * 2.0:
                continue
            ttl_ratio = max(0.0, min(1.0, float(item["ttl"]) / max(1.0, float(item.get("max_ttl", BLOCKED_HEADING_TTL_STEPS)))))
            ang_w = max(0.0, 1.0 - diff / (sigma_deg * 2.0))
            best = max(best, ang_w * (0.4 + 0.6 * ttl_ratio))
        return round(min(1.0, best), 4)

    def inject_obstacle(
        self,
        heading_deg: float,
        *,
        dist_px: float = OBSTACLE_INJECT_DIST_PX,
        radius: float = OBSTACLE_INJECT_RADIUS_PX,
        ttl: int = OBSTACLE_TTL_STEPS,
    ) -> None:
        rad = math.radians(float(heading_deg))
        ox = float(mp.MM_CENTER[0]) + math.sin(rad) * float(dist_px)
        oy = float(mp.MM_CENTER[1]) - math.cos(rad) * float(dist_px)
        for obs in self.local_obstacles:
            if math.hypot(obs[0] - ox, obs[1] - oy) <= 4.0:
                obs[0] = ox
                obs[1] = oy
                obs[2] = max(obs[2], float(radius))
                obs[3] = max(obs[3], float(ttl))
                return
        self.local_obstacles.append([round(ox, 2), round(oy, 2), float(radius), float(ttl)])

    def translate(self, dx: float, dy: float) -> None:
        """Shift stored obstacle disks by `(-dx, -dy)` after player minimap displacement."""
        if not self.local_obstacles:
            return
        max_r = float(mp.MM_INNER_RADIUS) + 20.0
        kept: list[list[float]] = []
        for ox, oy, r, ttl in self.local_obstacles:
            nx = ox - float(dx)
            ny = oy - float(dy)
            if math.hypot(nx - mp.MM_CENTER[0], ny - mp.MM_CENTER[1]) <= max_r:
                kept.append([round(nx, 2), round(ny, 2), r, ttl])
        self.local_obstacles = kept

    def tick(self) -> None:
        self.local_obstacles = [[ox, oy, r, ttl - 1.0] for ox, oy, r, ttl in self.local_obstacles if ttl > 1.0]
        next_hdgs: list[dict[str, Any]] = []
        for item in self.blocked_headings:
            nt = int(item["ttl"]) - 1
            if nt > 0:
                item["ttl"] = nt
                next_hdgs.append(item)
        self.blocked_headings = next_hdgs

    def apply_to_walkable(
        self,
        walkable: np.ndarray,
        *,
        seed_xy: tuple[int, int] = mp.MM_CENTER,
        protect_seed_px: float = 3.0,
    ) -> np.ndarray:
        if not self.local_obstacles:
            return walkable
        masked = walkable.copy()
        h, w = masked.shape[:2]
        yy, xx = np.ogrid[:h, :w]
        protect = np.hypot(xx - float(seed_xy[0]), yy - float(seed_xy[1])) <= float(protect_seed_px)
        for ox, oy, r, _ttl in self.local_obstacles:
            disk = (xx - float(ox)) ** 2 + (yy - float(oy)) ** 2 <= float(r) ** 2
            masked[disk & (~protect)] = False
        return masked

    def record_teleport(self, step: int, *, ok: bool = True) -> None:
        self.last_teleport_step = int(step)
        self.last_teleport_ok = bool(ok)
        if ok:
            self.teleport_count += 1

    def is_in_anchor_cooldown(self, step: int) -> bool:
        if self.last_teleport_step is None or not self.last_teleport_ok:
            return False
        return (int(step) - int(self.last_teleport_step)) < max(0, int(self.anchor_cooldown_steps))

    def reset_obstacles(self) -> None:
        self.local_obstacles.clear()
        self.blocked_headings.clear()


def _max_run_lengths(mask: np.ndarray) -> tuple[int, int, int]:
    """Return `(max_h_run, max_v_run, best_right_v_run)` on a boolean 2D patch."""
    return _nav_markers.max_run_lengths(mask)


def _has_portal_badge_pattern(white_patch: np.ndarray) -> bool:
    """Conservatively detect a white `→|` exit badge (horizontal arrow + right vertical bar)."""
    return _nav_markers.has_portal_badge_pattern(white_patch)


def _detect_portal_badge_around(
    hsv: np.ndarray,
    cx: int,
    cy: int,
    half_w: int,
    half_h: int,
) -> bool:
    """Check bright white `→|` badge adjacent to a golden quest diamond (right / below-right)."""
    return _nav_markers.detect_portal_badge_around(hsv, cx, cy, half_w, half_h)


def detect_minimap_quest_marker(im: Image.Image | _NavMinimapFrame) -> dict[str, Any] | None:
    """Detect the golden quest diamond on the minimap with structured navigation semantics.

    Delegates to the shared pure-CPU `scripts/nav/markers.py` implementation while
    preserving the Phase 0 dict contract and accepting either `Image.Image` or `MinimapFrame`.
    """
    return _nav_markers.detect_minimap_quest_marker(im)


def detect_minimap_gold_target(im: Image.Image) -> tuple[int, int] | None:
    """Locate the golden quest diamond inside the minimap in normalized 200x200 space."""
    marker = detect_minimap_quest_marker(im)
    return marker["xy"] if marker is not None else None


def detect_minimap_portal_icons(
    im: Image.Image | _NavMinimapFrame,
    walkable: np.ndarray,
) -> list[dict[str, Any]]:
    """Detect standalone white `→|` entrance/portal icons near the walkable minimap region.

    Delegates to the shared pure-CPU `scripts/nav/markers.py` implementation.
    """
    return _nav_markers.detect_minimap_portal_icons(im, walkable)


def _bfs_geodesic(
    walkable: np.ndarray,
    seed_xy: tuple[int, int],
) -> tuple[np.ndarray, dict[tuple[int, int], tuple[int, int]]]:
    """4-connected BFS returning `(geo_dist_map, came_from)` from `seed_xy`."""
    h, w = walkable.shape[:2]
    geo = np.full((h, w), -1.0, dtype=np.float32)
    came_from: dict[tuple[int, int], tuple[int, int]] = {}
    sx, sy = max(0, min(w - 1, int(seed_xy[0]))), max(0, min(h - 1, int(seed_xy[1])))
    if not bool(walkable[sy, sx]):
        ys, xs = np.where(walkable)
        if len(xs) == 0:
            return geo, came_from
        idx = int(np.argmin((xs - sx) ** 2 + (ys - sy) ** 2))
        sx, sy = int(xs[idx]), int(ys[idx])
    geo[sy, sx] = 0.0
    q = [(sx, sy)]
    head = 0
    while head < len(q):
        cx, cy = q[head]
        head += 1
        nd = geo[cy, cx] + 1.0
        for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
            if 0 <= nx < w and 0 <= ny < h and bool(walkable[ny, nx]) and geo[ny, nx] < 0.0:
                geo[ny, nx] = nd
                came_from[(nx, ny)] = (cx, cy)
                q.append((nx, ny))
    return geo, came_from


def pick_frontier_heading(
    walkable: np.ndarray,
    dist_map: np.ndarray,
    seed_xy: tuple[int, int],
    target_xy: tuple[int, int] | None,
    *,
    nav_mem: NavMemory | None = None,
    portal_icons: list[dict[str, Any]] | None = None,
    has_portal_badge: bool = False,
    min_dist_px: float = 12.0,
    min_clearance_px: float = 1.5,
) -> dict[str, Any] | None:
    """Choose a reachable corridor frontier heading via geodesic BFS (never blind wall-ram).

    Scores reachable pixels with `dist >= min_dist_px` and `clearance >= min_clearance_px` by:
      `1.8 * geo_progress + 0.8 * clearance_bonus + 0.9 * bearing_reduction + portal_bonus - 2.5 * blocked_penalty`.
    Returns a dict with `heading_deg`, `target_xy`, `lookahead_xy`, `geo_dist`, `clearance`, `score`, or `None`.
    """
    if walkable is None or walkable.size == 0 or not np.any(walkable):
        return None
    if nav_mem is not None and nav_mem.local_obstacles:
        eff_walk = nav_mem.apply_to_walkable(walkable, seed_xy=seed_xy)
        eff_dist = cv2.distanceTransform(eff_walk.astype(np.uint8), cv2.DIST_L2, 5)
        eff_dist = np.where(eff_walk, eff_dist, 0.0).astype(np.float32)
    else:
        eff_walk = walkable
        eff_dist = dist_map

    geo, came_from = _bfs_geodesic(eff_walk, seed_xy)
    sx, sy = float(seed_xy[0]), float(seed_xy[1])
    h, w = eff_walk.shape[:2]
    yy, xx = np.mgrid[:h, :w]
    euclid = np.hypot(xx - sx, yy - sy)

    cand_mask = eff_walk & (geo > 0.0) & (euclid >= float(min_dist_px)) & (eff_dist >= float(min_clearance_px))
    if not np.any(cand_mask):
        cand_mask = eff_walk & (geo > 0.0) & (euclid >= 6.0) & (eff_dist >= 0.5)
    if not np.any(cand_mask):
        return None

    cy, cx = np.where(cand_mask)
    c_geo = geo[cy, cx]
    c_clr = eff_dist[cy, cx]
    c_dx = cx.astype(np.float32) - sx
    c_dy = cy.astype(np.float32) - sy
    c_hdg = (np.degrees(np.arctan2(c_dx, -c_dy)) + 360.0) % 360.0

    # Aggregate best point per 15-degree heading sector for fast, stable scoring.
    sector_ids = ((c_hdg + 7.5) // 15.0).astype(np.int32) % 24
    target_hdg: float | None = None
    d0 = 1.0
    if target_xy is not None:
        tx, ty = float(target_xy[0]), float(target_xy[1])
        target_hdg = (math.degrees(math.atan2(tx - sx, -(ty - sy))) + 360.0) % 360.0
        d0 = max(1.0, math.hypot(tx - sx, ty - sy))

    best: dict[str, Any] | None = None
    for sid in np.unique(sector_ids):
        in_s = np.where(sector_ids == sid)[0]
        # Prefer deep & clear pixels within the sector.
        sub_rank = np.minimum(c_geo[in_s], 85.0) + np.minimum(c_clr[in_s], 10.0) * 3.0
        pick = in_s[int(np.argmax(sub_rank))]
        px, py = int(cx[pick]), int(cy[pick])
        g_val = float(c_geo[pick])
        clr_val = float(c_clr[pick])
        hdg_val = float(c_hdg[pick])

        geo_prog = min(g_val, 85.0) / 85.0
        clr_bonus = min(clr_val, 10.0) / 10.0

        bearing_score = 0.0
        if target_hdg is not None and target_xy is not None:
            ang_diff = abs(nav_pc_bridge._angle_diff_deg(hdg_val, target_hdg))
            align = 1.0 - ang_diff / 180.0
            d1 = math.hypot(float(target_xy[0]) - px, float(target_xy[1]) - py)
            dist_gain = max(-0.5, min(1.0, (d0 - d1) / max(1.0, min(d0, 60.0))))
            bearing_score = 0.55 * align + 0.45 * dist_gain

        portal_bonus = 0.0
        if has_portal_badge and portal_icons:
            for pi in portal_icons:
                pix, piy = pi["xy"]
                if math.hypot(px - pix, py - piy) <= 14.0:
                    portal_bonus = 0.35
                    break

        blocked_pen = nav_mem.heading_penalty(hdg_val) if nav_mem is not None else 0.0
        score = 1.8 * geo_prog + 0.8 * clr_bonus + 0.9 * bearing_score + portal_bonus - 2.5 * blocked_pen

        if best is None or score > best["score"]:
            best = {
                "target_xy": (px, py),
                "geo_dist": round(g_val, 1),
                "clearance": round(clr_val, 2),
                "score": round(float(score), 3),
                "blocked_penalty": round(float(blocked_pen), 3),
            }

    if best is None:
        return None

    # Trace BFS path back from winning frontier to pick a smooth lookahead heading around corners.
    cur = best["target_xy"]
    path = [cur]
    while cur in came_from:
        cur = came_from[cur]
        path.append(cur)
        if len(path) > 300:
            break
    path.reverse()
    look_idx = min(len(path) - 1, 18) if len(path) > 1 else 0
    lx, ly = path[look_idx]
    dx = float(lx - seed_xy[0])
    dy = float(ly - seed_xy[1])
    if math.hypot(dx, dy) < 1.5:
        lx, ly = best["target_xy"]
        dx = float(lx - seed_xy[0])
        dy = float(ly - seed_xy[1])
    look_hdg = (math.degrees(math.atan2(dx, -dy)) + 360.0) % 360.0
    best["lookahead_xy"] = (int(lx), int(ly))
    best["heading_deg"] = round(look_hdg, 1)
    return best


def plan_world_heading(
    im: Image.Image | _NavMinimapFrame,
    *,
    marker: dict[str, Any] | None = None,
    seg_info: dict[str, Any] | None = None,
    portals: list[dict[str, Any]] | None = None,
    nav_mem: NavMemory | None = None,
    snap_radius: int = PLAN_SNAP_RADIUS,
    heading_deg: float | None = None,
    frame: _NavMinimapFrame | None = None,
) -> dict[str, Any]:
    """Unified heading planner for live `pc_auto_story` and offline `nav_eval.py`.

    Delegates planning to `scripts/nav/planner.py` (fast flat-index A* + LoS
    pulling + Pure Pursuit + geodesic BFS frontier). Never emits blind `atan2`.
    """
    mm_frame = frame if frame is not None else (
        im if isinstance(im, _NavMinimapFrame) else _NavMinimapFrame.from_pil(im, heading_deg=heading_deg, detect_heading=False)
    )
    if seg_info is None:
        if heading_deg is None and not isinstance(im, _NavMinimapFrame):
            heading_deg, _ = obs_mod.detect_minimap_heading(im)
        seg_info = mp.extract_walkable_mask(mm_frame.mm_rgb, heading_deg=heading_deg if heading_deg is not None else mm_frame.heading_deg)
    if not seg_info.get("has_geometry", False):
        return {"mode": "no_geometry", "heading_deg": None, "astar_ok": False, "blind_fallback": False}

    if marker is None:
        marker = detect_minimap_quest_marker(mm_frame)
    if marker is None:
        return {"mode": "no_target", "heading_deg": None, "astar_ok": False, "blind_fallback": False}

    walkable = seg_info["walkable"]
    dist_map = seg_info["dist_map"]
    seed_xy = tuple(seg_info.get("seed_xy", mp.MM_CENTER))
    if nav_mem is not None and nav_mem.local_obstacles:
        eff_walk = nav_mem.apply_to_walkable(walkable, seed_xy=seed_xy)
        eff_dist = cv2.distanceTransform(eff_walk.astype(np.uint8), cv2.DIST_L2, 5)
        eff_dist = np.where(eff_walk, eff_dist, 0.0).astype(np.float32)
    else:
        eff_walk = walkable
        eff_dist = dist_map

    if portals is None and marker.get("has_portal_badge"):
        try:
            portals = detect_minimap_portal_icons(mm_frame, eff_walk)
        except Exception:
            portals = []

    goal = _NavGoal(
        kind="point",
        target_xy=(float(marker["xy"][0]), float(marker["xy"][1])),
        has_portal_badge=bool(marker.get("has_portal_badge")),
        is_rim_clamped=bool(marker.get("is_rim_clamped")),
    )
    cfg = _nav_planner.PlannerConfig(snap_radius=int(snap_radius))
    plan = _nav_planner.plan_local_path(
        eff_walk,
        goal,
        dist_map=eff_dist,
        seed_xy=(int(seed_xy[0]), int(seed_xy[1])),
        blocked_penalty_fn=(nav_mem.heading_penalty if nav_mem is not None else None),
        portal_icons=portals,
        config=cfg,
    )
    return plan.to_dict()


def _get_quest_diamond_template() -> tuple[np.ndarray, np.ndarray]:
    """Return cached (hollow_diamond_mask, inner_ring_mask) in 32x32 space."""
    global _QUEST_DIAMOND_TEMPLATE_CACHE
    if _QUEST_DIAMOND_TEMPLATE_CACHE is not None:
        return _QUEST_DIAMOND_TEMPLATE_CACHE
    tpl = np.zeros((32, 32), dtype=np.uint8)
    outer = np.array([[16, 1], [31, 16], [16, 31], [1, 16]], dtype=np.int32)
    inner = np.array([[16, 9], [23, 16], [16, 23], [9, 16]], dtype=np.int32)
    cv2.fillPoly(tpl, [outer], 255)
    cv2.fillPoly(tpl, [inner], 0)
    ring = np.zeros((32, 32), dtype=np.uint8)
    cv2.polylines(ring, [inner], True, 255, 2)
    _QUEST_DIAMOND_TEMPLATE_CACHE = (
        (tpl > 0).astype(np.float32),
        ring > 0,
    )
    return _QUEST_DIAMOND_TEMPLATE_CACHE


def _ocr_diamond_distance_m(bgr_1080p: np.ndarray, x: int, y: int, w: int, h: int) -> int | None:
    """Best-effort OCR of the distance label (e.g. '39米') directly below a quest diamond."""
    try:
        ih, iw = bgr_1080p.shape[:2]
        cx = x + w // 2
        x1 = max(0, cx - max(36, int(round(w * 1.8))))
        x2 = min(iw, cx + max(36, int(round(w * 1.8))))
        y1 = max(0, y + h + 2)
        y2 = min(ih, y + h + max(36, int(round(h * 1.5))))
        if x2 <= x1 or y2 <= y1:
            return None
        crop = bgr_1080p[y1:y2, x1:x2]
        if crop.size == 0 or float(np.std(crop)) < 8.0:
            return None
        rgb_crop = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
        ocr = obs_mod._get_ocr()
        res, _ = ocr(rgb_crop)
        if not res:
            return None
        for item in res:
            if not item or len(item) < 3:
                continue
            txt, score = str(item[1]).strip(), float(item[2])
            if score < 0.45:
                continue
            m = _QUEST_DISTANCE_RE.search(txt)
            if m:
                return int(m.group(1))
    except Exception:
        return None
    return None


def detect_screen_quest_diamond(im: Image.Image, *, ocr_distance: bool = False) -> dict[str, Any]:
    """Detect the golden 2D quest waypoint diamond in the main 3D world view.

    Uses lightweight OpenCV (HSV gold threshold + UI exclusion masks + aspect/extent/fill
    + left-right/top-bottom symmetry + pure-geometric hollow-diamond Dice + dark inner
    ring contrast). Works at any 16:9 resolution via `_to_1080p_bgr`.

    Returns a structured dict; `offset_x_norm` is in [-1.0, 1.0] (negative=left of center,
    positive=right of center). `distance_m` is only populated when `ocr_distance=True`.
    """
    cw, ch = im.size
    empty: dict[str, Any] = {
        "found": False,
        "pos": None,
        "pos_1080p": None,
        "bbox_1080p": None,
        "offset_x_norm": 0.0,
        "offset_y_norm": 0.0,
        "area": 0.0,
        "confidence": 0.0,
        "dice": 0.0,
        "sym_x": 0.0,
        "sym_y": 0.0,
        "ring_contrast": 0.0,
        "distance_m": None,
    }
    bgr = _to_1080p_bgr(im)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array(SCREEN_DIAMOND_HSV_LOW), np.array(SCREEN_DIAMOND_HSV_HIGH))
    for mx1, my1, mx2, my2 in SCREEN_DIAMOND_UI_MASKS_1080P:
        mask[my1:my2, mx1:mx2] = 0
    if not np.any(mask):
        return empty

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    cnts, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    tpl, ring_mask = _get_quest_diamond_template()
    tpl_sum = float(tpl.sum())

    best_key: tuple[float, float] | None = None
    best_data: dict[str, Any] | None = None
    for cnt in cnts:
        x, y, bw, bh = cv2.boundingRect(cnt)
        if not (SCREEN_DIAMOND_SIZE_MIN <= bw <= SCREEN_DIAMOND_SIZE_MAX):
            continue
        if not (SCREEN_DIAMOND_SIZE_MIN <= bh <= SCREEN_DIAMOND_SIZE_MAX):
            continue
        aspect = min(bw, bh) / float(max(bw, bh))
        if aspect < SCREEN_DIAMOND_ASPECT_MIN:
            continue
        area = float(cv2.contourArea(cnt))
        if not (SCREEN_DIAMOND_AREA_MIN <= area <= SCREEN_DIAMOND_AREA_MAX):
            continue
        box_area = float(bw * bh)
        extent = area / box_area
        if not (SCREEN_DIAMOND_EXTENT_RANGE[0] <= extent <= SCREEN_DIAMOND_EXTENT_RANGE[1]):
            continue
        patch = (mask[y : y + bh, x : x + bw] > 0).astype(np.float32)
        gold_px = float(patch.sum())
        fill = gold_px / box_area
        if gold_px < SCREEN_DIAMOND_GOLD_PX_MIN:
            continue
        if not (SCREEN_DIAMOND_FILL_RANGE[0] <= fill <= SCREEN_DIAMOND_FILL_RANGE[1]):
            continue
        flipped_x = np.fliplr(patch)
        flipped_y = np.flipud(patch)
        sym_x = float(2.0 * (patch * flipped_x).sum() / max(1.0, gold_px + float(flipped_x.sum())))
        sym_y = float(2.0 * (patch * flipped_y).sum() / max(1.0, gold_px + float(flipped_y.sum())))
        if sym_x < SCREEN_DIAMOND_SYM_MIN or sym_y < SCREEN_DIAMOND_SYM_MIN:
            continue

        p32 = cv2.resize(patch, (32, 32), interpolation=cv2.INTER_AREA)
        pn = (p32 > 0.25).astype(np.float32)
        corner_mean = float(
            (pn[:7, :7].mean() + pn[:7, 25:].mean() + pn[25:, :7].mean() + pn[25:, 25:].mean()) / 4.0
        )
        if corner_mean > SCREEN_DIAMOND_CORNER_MAX:
            continue
        dice = float(2.0 * (pn * tpl).sum() / max(1.0, float(pn.sum()) + tpl_sum))
        if dice < SCREEN_DIAMOND_DICE_MIN:
            continue

        v_patch = hsv[y : y + bh, x : x + bw, 2]
        v32 = cv2.resize(v_patch, (32, 32), interpolation=cv2.INTER_AREA)
        ring_v = float(v32[ring_mask].mean())
        core_v = float(v32[13:19, 13:19].mean())
        ring_contrast = core_v - ring_v
        if ring_contrast < SCREEN_DIAMOND_RING_CONTRAST_MIN:
            continue

        sym = 0.5 * (sym_x + sym_y)
        ring_score = min(1.0, max(0.0, ring_contrast / 80.0))
        conf = 0.55 * dice + 0.25 * sym + 0.20 * ring_score
        cx_1080 = x + bw / 2.0
        cy_1080 = y + bh / 2.0
        off_x = max(-1.0, min(1.0, (cx_1080 - 960.0) / 960.0))
        off_y = max(-1.0, min(1.0, (cy_1080 - 540.0) / 540.0))
        key = (conf, -abs(off_x))
        if best_key is None or key > best_key:
            best_key = key
            cx_cli = int(round(cx_1080 * cw / 1920.0))
            cy_cli = int(round(cy_1080 * ch / 1080.0))
            best_data = {
                "found": True,
                "pos": [cx_cli, cy_cli],
                "pos_1080p": [int(round(cx_1080)), int(round(cy_1080))],
                "bbox_1080p": [int(x), int(y), int(bw), int(bh)],
                "offset_x_norm": round(off_x, 4),
                "offset_y_norm": round(off_y, 4),
                "area": round(area, 1),
                "confidence": round(conf, 4),
                "dice": round(dice, 4),
                "sym_x": round(sym_x, 4),
                "sym_y": round(sym_y, 4),
                "ring_contrast": round(ring_contrast, 2),
                "distance_m": None,
            }

    if best_data is None:
        return empty
    if ocr_distance:
        bx, by, bw, bh = best_data["bbox_1080p"]
        best_data["distance_m"] = _ocr_diamond_distance_m(bgr, bx, by, bw, bh)
    return best_data


def _compute_screen_diamond_turn(
    offset_x_norm: float,
    *,
    gain: float = SCREEN_DIAMOND_TURN_GAIN,
    deadband: float = SCREEN_DIAMOND_DEADBAND_NORM,
    max_turn_deg: float = SCREEN_DIAMOND_MAX_TURN_DEG,
) -> float:
    """Convert normalized horizontal screen offset [-1, 1] into a conservative turn (deg)."""
    if abs(offset_x_norm) <= deadband:
        return 0.0
    raw = float(offset_x_norm) * SCREEN_DIAMOND_HALF_FOV_DEG * float(gain)
    return float(max(-max_turn_deg, min(max_turn_deg, raw)))


def detect_photo_success_popup(im: Image.Image) -> dict[str, Any]:
    """Detect the top-centered '拍摄成功' photo result popup and its close '×' button."""
    w, h = im.size
    cx, cy = ui_coords.ref_to_client(PHOTO_CLOSE_BTN_REF[0], PHOTO_CLOSE_BTN_REF[1], w, h)
    result: dict[str, Any] = {"found": False, "text": "", "score": 0.0, "click_xy": [cx, cy]}
    try:
        frame_gray = np.array(im.resize((320, 180), Image.BILINEAR).convert("L"), dtype=np.float32)
        if float(np.std(frame_gray)) < 9.0:
            return result
        x1 = max(0, int(round(w * PHOTO_TITLE_ROI_NORM[0])))
        y1 = max(0, int(round(h * PHOTO_TITLE_ROI_NORM[1])))
        x2 = min(w, int(round(w * PHOTO_TITLE_ROI_NORM[2])))
        y2 = min(h, int(round(h * PHOTO_TITLE_ROI_NORM[3])))
        if x2 <= x1 or y2 <= y1:
            return result
        crop = im.crop((x1, y1, x2, y2))
        crop_gray = np.array(crop.convert("L"), dtype=np.float32)
        if float(np.std(crop_gray)) < 5.0:
            return result
        ocr = obs_mod._get_ocr()
        res, _ = ocr(np.array(crop))
        if not res:
            return result
        for item in res:
            if not item or len(item) < 3:
                continue
            raw_txt, score = str(item[1]).strip(), float(item[2])
            norm_txt = "".join(raw_txt.split())
            if score >= 0.5 and any(kw in norm_txt for kw in PHOTO_SUCCESS_KEYWORDS):
                result["found"] = True
                result["text"] = raw_txt
                result["score"] = round(score, 4)
                break
    except Exception:
        return result
    return result


def _ocr_roi_items(
    im: Image.Image,
    roi_norm: tuple[float, float, float, float],
    *,
    min_std: float = 8.0,
    min_score: float = 0.45,
) -> list[tuple[str, float]]:
    """Run OCR on a normalized ROI, returning `(normalized_no_space_text, score)` pairs."""
    w, h = im.size
    x1 = max(0, int(round(w * roi_norm[0])))
    y1 = max(0, int(round(h * roi_norm[1])))
    x2 = min(w, int(round(w * roi_norm[2])))
    y2 = min(h, int(round(h * roi_norm[3])))
    if x2 <= x1 or y2 <= y1:
        return []
    crop = im.crop((x1, y1, x2, y2))
    crop_gray = np.array(crop.convert("L"), dtype=np.float32)
    if float(np.std(crop_gray)) < min_std:
        return []
    ocr = obs_mod._get_ocr()
    res, _ = ocr(np.array(crop))
    items: list[tuple[str, float]] = []
    for item in (res or []):
        if not item or len(item) < 3:
            continue
        raw_txt, score = str(item[1]).strip(), float(item[2])
        if score < min_score:
            continue
        norm_txt = "".join(raw_txt.split())
        if norm_txt:
            items.append((norm_txt, score))
    return items


def detect_phone_menu(im: Image.Image) -> dict[str, Any]:
    """Detect the right-side Esc Phone Menu panel via keyword-combination OCR."""
    result: dict[str, Any] = {"found": False, "matched": [], "hit_count": 0, "score": 0.0}
    try:
        frame_gray = np.array(im.resize((320, 180), Image.BILINEAR).convert("L"), dtype=np.float32)
        if float(np.std(frame_gray)) < 9.0:
            return result
        items = _ocr_roi_items(im, PHONE_MENU_ROI_NORM, min_std=10.0, min_score=0.55)
        if not items:
            return result
        matched: list[str] = []
        max_score = 0.0
        for kw in PHONE_MENU_KEYWORDS:
            for txt, sc in items:
                if kw in txt:
                    matched.append(kw)
                    if sc > max_score:
                        max_score = sc
                    break
        result["matched"] = matched
        result["hit_count"] = len(matched)
        result["score"] = round(max_score, 4)
        result["found"] = len(matched) >= PHONE_MENU_MIN_HITS
    except Exception:
        return result
    return result


def detect_puzzle_ui(im: Image.Image) -> dict[str, Any]:
    """Detect puzzle mini-game screens (e.g. Janus Passage) that require human play."""
    result: dict[str, Any] = {"found": False, "label": "", "matched": [], "score": 0.0}
    try:
        frame_gray = np.array(im.resize((320, 180), Image.BILINEAR).convert("L"), dtype=np.float32)
        if float(np.std(frame_gray)) < 9.0:
            return result

        bottom_items = _ocr_roi_items(im, PUZZLE_BOTTOM_ROI_NORM, min_std=8.0, min_score=0.45)
        bottom_txt = "|".join(t for t, _ in bottom_items)
        bottom_score = max((s for _, s in bottom_items), default=0.0)
        if "找寻密径全貌" in bottom_txt or "密径全貌" in bottom_txt:
            kw = "找寻密径全貌" if "找寻密径全貌" in bottom_txt else "密径全貌"
            return {"found": True, "label": "janus_passage", "matched": [kw], "score": round(bottom_score, 4)}

        rules_items = _ocr_roi_items(im, PUZZLE_RULES_ROI_NORM, min_std=8.0, min_score=0.50)
        reset_items = _ocr_roi_items(im, PUZZLE_RESET_ROI_NORM, min_std=8.0, min_score=0.50)
        rules_txt = "|".join(t for t, _ in rules_items)
        reset_txt = "|".join(t for t, _ in reset_items)
        has_rules = "规则说明" in rules_txt
        has_reset = "重置" in reset_txt
        has_rotate = "旋转视角" in bottom_txt
        max_sc = max(
            bottom_score,
            max((s for _, s in rules_items), default=0.0),
            max((s for _, s in reset_items), default=0.0),
        )

        if has_rules and has_reset:
            matched = ["规则说明", "重置"]
            if has_rotate:
                matched.append("旋转视角")
            label = "janus_passage" if ("密径" in bottom_txt or "全貌" in bottom_txt) else "rules_reset_puzzle"
            return {"found": True, "label": label, "matched": matched, "score": round(max_sc, 4)}

        if has_rotate and (has_rules or has_reset or "密径" in bottom_txt or "全貌" in bottom_txt):
            matched = ["旋转视角"]
            if has_rules:
                matched.append("规则说明")
            if has_reset:
                matched.append("重置")
            if "密径" in bottom_txt:
                matched.append("密径")
            if "全貌" in bottom_txt:
                matched.append("全貌")
            label = "janus_passage" if ("密径" in bottom_txt or "全貌" in bottom_txt) else "rotate_view_puzzle"
            return {"found": True, "label": label, "matched": matched, "score": round(max_sc, 4)}

        tl_items = _ocr_roi_items(im, PUZZLE_TL_ROI_NORM, min_std=8.0, min_score=0.45)
        tl_txt = "|".join(t for t, _ in tl_items)
        tl_score = max((s for _, s in tl_items), default=0.0)
        has_janus_tl = "密径之门" in tl_txt or ("密径" in tl_txt and "泰坦" in tl_txt)
        if has_janus_tl and (has_rules or has_reset or "全貌" in bottom_txt or "找寻" in bottom_txt or "密径" in bottom_txt):
            matched = ["密径之门" if "密径之门" in tl_txt else "密径+泰坦"]
            if has_rules:
                matched.append("规则说明")
            if has_reset:
                matched.append("重置")
            if "全貌" in bottom_txt or "找寻" in bottom_txt or "密径" in bottom_txt:
                matched.append("bottom_hint")
            return {"found": True, "label": "janus_passage", "matched": matched, "score": round(max(max_sc, tl_score), 4)}
    except Exception:
        return result
    return result


def classify_pc_state(im: Image.Image) -> dict[str, Any]:
    hdg, iou = obs_mod.detect_minimap_heading(im)
    cam, snr = obs_mod.detect_minimap_camera(im) if iou >= WORLD_IOU_MIN else (-1.0, 0.0)
    combat = obs_mod.detect_combat_state(im, heading_iou=iou, ocr_sp=False)
    has_f, f_ratio = obs_mod.detect_f_prompt(im)
    confirm = detect_skip_confirm_dialog(im)
    skip = detect_skip_button(im)
    w, h = im.size
    px, py = ui_coords.ref_to_client(PHOTO_CLOSE_BTN_REF[0], PHOTO_CLOSE_BTN_REF[1], w, h)
    photo: dict[str, Any] = {"found": False, "text": "", "score": 0.0, "click_xy": [px, py]}
    phone: dict[str, Any] = {"found": False, "matched": [], "hit_count": 0, "score": 0.0}
    puzzle: dict[str, Any] = {"found": False, "label": "", "matched": [], "score": 0.0}

    if confirm["found"]:
        state = "dialogue_confirm"
    elif combat.get("in_combat"):
        state = "combat"
    elif iou >= WORLD_IOU_MIN:
        state = "world"
    elif skip["found"]:
        state = "dialogue_skip"
    else:
        photo = detect_photo_success_popup(im)
        if photo["found"]:
            state = "photo_success"
        else:
            phone = detect_phone_menu(im)
            if phone["found"]:
                state = "phone_menu"
            else:
                puzzle = detect_puzzle_ui(im)
                state = "puzzle_ui" if puzzle["found"] else "ui_or_dialogue"

    return {
        "state": state,
        "size": list(im.size),
        "heading_deg": round(hdg, 1),
        "heading_iou": round(iou, 3),
        "camera_deg": round(cam, 1),
        "camera_snr": round(snr, 2),
        "has_f": bool(has_f),
        "f_ratio": round(f_ratio, 3),
        "combat": combat,
        "skip": skip,
        "confirm": confirm,
        "photo": photo,
        "phone": phone,
        "puzzle": puzzle,
    }


def _frame_delta(im_a: Image.Image | None, im_b: Image.Image) -> float:
    if im_a is None:
        return 999.0
    a = np.array(im_a.resize((320, 180), Image.BILINEAR).convert("L"), dtype=np.float32)
    b = np.array(im_b.resize((320, 180), Image.BILINEAR).convert("L"), dtype=np.float32)
    return float(np.mean(np.abs(a - b)))


_MINIMAP_RING_CACHE: tuple[np.ndarray, np.ndarray] | None = None


def _get_minimap_ring_mask_and_window() -> tuple[np.ndarray, np.ndarray]:
    global _MINIMAP_RING_CACHE
    if _MINIMAP_RING_CACHE is not None:
        return _MINIMAP_RING_CACHE
    yy, xx = np.ogrid[:160, :160]
    r = np.hypot(xx - 80.0, yy - 80.0)
    mask = ((r >= 22.0) & (r <= 66.0)).astype(np.float32)
    win = cv2.createHanningWindow((160, 160), cv2.CV_32F)
    _MINIMAP_RING_CACHE = (mask, win)
    return _MINIMAP_RING_CACHE


def _minimap_motion_vec(im_a: Image.Image | None, im_b: Image.Image | None) -> tuple[float, float, float] | None:
    """Estimate player minimap displacement `(dx, dy, response)` in 160x160 minimap px.

    Delegates to `scripts/nav/markers.py` ring-masked phase correlation.
    """
    return _nav_markers.estimate_minimap_motion(im_a, im_b, corr_min=MINIMAP_CORR_MIN)


def _minimap_motion_px(im_a: Image.Image | None, im_b: Image.Image | None) -> tuple[float, float] | None:
    """Estimate player displacement in 160x160 minimap px via ring-masked phase correlation.

    Returns ``(distance_px, response)`` or ``None`` if unreadable.
    """
    vec = _minimap_motion_vec(im_a, im_b)
    if vec is None:
        return None
    dx, dy, response = vec
    return float(math.hypot(dx, dy)), float(response)


def _compute_damped_turn(
    err: float,
    desired_hdg: float,
    prev_err: float | None,
    prev_desired_hdg: float | None,
    turn_scale: float,
) -> tuple[float, float]:
    """Compute a damped camera turn step and updated scale to prevent ping-pong oscillation."""
    scale = float(turn_scale)
    if (
        prev_err is not None
        and prev_desired_hdg is not None
        and abs(nav_pc_bridge._angle_diff_deg(prev_desired_hdg, desired_hdg)) <= 30.0
        and prev_err * err < 0.0
    ):
        scale = max(0.35, scale * 0.6)
    elif prev_err is not None and prev_err * err > 0.0 and abs(err) > 25.0:
        scale = min(1.0, scale * 1.1)
    if abs(err) <= TURN_DEADBAND_DEG:
        return 0.0, scale
    step = err * TURN_GAIN * scale
    step = max(-TURN_MAX_DEG, min(TURN_MAX_DEG, step))
    return float(step), scale


def _verify_turn_overshoot(
    cli: Any,
    expected_deg: float,
    prev_camera_deg: float,
    px_per_deg: float,
) -> tuple[float, str]:
    """Re-capture once after a commanded turn and adapt px_per_deg on overshoot/reverse.

    Returns (px_per_deg, note). Skips (inputs unchanged, empty note) whenever the
    post-turn camera angle cannot be read (low SNR/IoU) — verification must never
    block the flow.
    """
    try:
        verify_im = cli.capture_pil_image()
        cam, snr = obs_mod.detect_minimap_camera(verify_im)
    except Exception:
        return px_per_deg, ""
    if cam < 0 or snr < 4.0 or prev_camera_deg < 0 or abs(expected_deg) < 1e-3:
        return px_per_deg, ""
    actual = ((cam - prev_camera_deg + 540.0) % 360.0) - 180.0
    overshot = abs(actual) > TURN_VERIFY_OVERSHOOT_RATIO * abs(expected_deg)
    reversed_dir = actual * expected_deg < 0.0 and abs(actual) > 5.0
    if not (overshot or reversed_dir):
        return px_per_deg, ""
    factor = max(0.5, min(1.0, abs(expected_deg) / max(abs(actual), 1e-3)))
    adapted = max(TURN_VERIFY_PPD_FLOOR, float(px_per_deg) * factor)
    if adapted == px_per_deg:
        return px_per_deg, ""
    return adapted, f" ppd={px_per_deg:.2f}->{adapted:.2f}(act={actual:.1f})"


def _is_transient_capture_error(exc: BaseException) -> bool:
    if not isinstance(exc, pcb.PCBridgeError):
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _TRANSIENT_CAPTURE_MARKERS)


def _is_foreground_error(exc: BaseException) -> bool:
    if not isinstance(exc, pcb.PCBridgeError):
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _FOREGROUND_ERROR_MARKERS)


def _wait_for_foreground(
    cli: Any,
    *,
    max_wait_s: float,
    poll_s: float,
    deadline: float,
    state_file: pathlib.Path | None,
    step: int,
    game_pid: int,
    allow_focus: bool,
    initial_error: str,
) -> tuple[bool, float]:
    """Wait without sending inputs until the game returns to foreground.

    Returns ``(recovered, waited_seconds)``. Respects both ``max_wait_s`` and the
    overall loop ``deadline``. Writes ``waiting_foreground`` to ``story_state.json``
    and emits throttled ``cli.note`` entries.
    """
    start = time.monotonic()
    fg_deadline = min(deadline, start + max(0.0, float(max_wait_s)))
    poll_interval = max(0.1, float(poll_s))
    last_note_at = -1e9
    write_story_state(state_file, state="waiting_foreground", step=step, action="waiting_foreground", pid=game_pid)
    try:
        cli.note(
            "waiting_foreground",
            state="waiting_foreground",
            reason=f"paused max={max_wait_s:.0f}s err={initial_error[:120]}",
        )
        last_note_at = start
    except Exception:
        pass

    while True:
        now = time.monotonic()
        remaining = fg_deadline - now
        if remaining <= 0.0:
            return False, max(0.0, now - start)
        time.sleep(min(poll_interval, remaining))
        now = time.monotonic()
        if allow_focus:
            try:
                res = cli.focus()
                if not (isinstance(res, dict) and res.get("ok") is False):
                    return True, max(0.0, now - start)
            except pcb.PCBridgeError as exc:
                err_txt = str(exc)
            except Exception as exc:
                err_txt = str(exc)
        else:
            try:
                cli.capture_pil_image()
                return True, max(0.0, now - start)
            except pcb.PCBridgeError as exc:
                if not _is_foreground_error(exc):
                    raise
                err_txt = str(exc)
        if now - last_note_at >= FOREGROUND_WAIT_NOTE_INTERVAL_S:
            last_note_at = now
            waited = now - start
            write_story_state(state_file, state="waiting_foreground", step=step, action=f"waiting_foreground({waited:.0f}s)", pid=game_pid)
            try:
                cli.note(
                    "waiting_foreground",
                    state="waiting_foreground",
                    reason=f"waited={waited:.0f}s/{max_wait_s:.0f}s err={err_txt[:100]}",
                )
            except Exception:
                pass


def _capture_with_transient_retry(
    cli: Any,
    *,
    max_retries: int = TRANSIENT_CAPTURE_RETRIES,
    sleep_s: float = TRANSIENT_CAPTURE_RETRY_SLEEP_S,
) -> tuple[Image.Image, int]:
    """Capture a frame, retrying briefly on transient empty/black/flat PCBridgeError.

    Only retries errors matching `_TRANSIENT_CAPTURE_MARKERS` (e.g. fade-to-black
    scene transitions). All other PCBridgeError / Exception types propagate immediately.
    Returns `(image, retry_count)`.
    """
    attempts = 0
    while True:
        try:
            return cli.capture_pil_image(), attempts
        except pcb.PCBridgeError as exc:
            if not _is_transient_capture_error(exc) or attempts >= max_retries:
                raise
            attempts += 1
            if sleep_s > 0:
                time.sleep(sleep_s)


def _capture_freeze_recovery_check(cli: Any, ref_im: Image.Image | None) -> tuple[bool, float]:
    """One focus + ESC capture-unfreeze attempt.

    Refocuses the game, taps ESC (dismiss a covering menu), waits ~1s, then
    recaptures and compares against ref_im. Returns (still_frozen, delta); a delta
    below STALL_DELTA_MIN means the capture pipeline is still frozen.
    """
    try:
        cli.focus()
    except Exception:
        pass
    try:
        cli.key_hold("esc", hold_ms=100, post_ms=900)
    except Exception:
        pass
    time.sleep(1.0)
    new_im = cli.capture_pil_image()
    delta = _frame_delta(ref_im, new_im)
    return delta < STALL_DELTA_MIN, delta


class _InputRetryClient:
    """PCBridgeClient wrapper: on `requested input is already held by user`, release
    keys via neutral() and retry the same input action once before propagating."""

    _RETRYABLE = frozenset({"key_hold", "click_at", "mouse_rel", "drag", "scroll_at", "send_action"})

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if name not in _InputRetryClient._RETRYABLE or not callable(attr):
            return attr

        def _call(*args: Any, **kwargs: Any) -> Any:
            try:
                return attr(*args, **kwargs)
            except pcb.PCBridgeError as exc:
                if "already held" not in str(exc).lower():
                    raise
                try:
                    self._inner.neutral()
                except Exception:
                    pass
                return attr(*args, **kwargs)

        return _call


class _StoryNavAdapter(_PCBridgeNavAdapter):
    """pc_auto_story wrapper over `PCBridgeNavAdapter` (no changes to `scripts/nav/` API).

    Preserves F-loop cooldown braking, `_verify_turn_overshoot` adaptive px_per_deg,
    `--legacy-blind-sprint` key_hold movement and last-frame tracking for pc-freeze-guard.
    """

    def __init__(
        self,
        client: Any,
        *,
        px_per_deg: float | None = None,
        f_check_fn: Any | None = None,
        legacy_blind_sprint: bool = False,
    ) -> None:
        super().__init__(client, px_per_deg=px_per_deg)
        self.f_check_fn = f_check_fn
        self.legacy_blind_sprint = bool(legacy_blind_sprint)
        self.on_turn: Any | None = None
        self.camera_deg = -1.0
        self.camera_snr = 0.0
        self.last_frame: Image.Image | None = None

    def turn_deg(self, deg: float) -> dict[str, Any]:
        res = super().turn_deg(deg)
        if abs(float(deg)) > 1e-3:
            if self.on_turn is not None:
                self.on_turn(deg)
            if self.camera_deg >= 0 and self.camera_snr >= 4.0:
                self.px_per_deg, _adapt = _verify_turn_overshoot(
                    self.client, float(deg), self.camera_deg, self.px_per_deg
                )
        return res

    def move_slice(self, combo: str, max_ms: int, **kwargs: Any) -> dict[str, Any]:
        if self.legacy_blind_sprint:
            self.client.key_hold(combo, hold_ms=SPRINT_HOLD_MS, post_ms=150)
            self.last_frame = self.capture()
            return {
                "combo": combo,
                "batches": 1,
                "elapsed_ms": SPRINT_HOLD_MS,
                "stopped": "TIME_UP",
                "f_text": None,
                "blocked_keyword": None,
                "moved_px": None,
                "last_frame": self.last_frame,
            }
        if self.f_check_fn is not None:
            kwargs["f_check_fn"] = self.f_check_fn
        mv = super().move_slice(combo, max_ms, **kwargs)
        if mv.get("last_frame") is not None:
            self.last_frame = mv["last_frame"]
        return mv


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def _atomic_write_bytes(path: pathlib.Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def ocr_quest_title(im: Image.Image | None) -> str | None:
    """Best-effort single-shot OCR on the top-left quest tracker (exit-only)."""
    if im is None:
        return None
    try:
        ocr = obs_mod._get_ocr()
        w, h = im.size
        x1 = max(0, int(round(w * QUEST_TITLE_ROI_NORM[0])))
        y1 = max(0, int(round(h * QUEST_TITLE_ROI_NORM[1])))
        x2 = min(w, int(round(w * QUEST_TITLE_ROI_NORM[2])))
        y2 = min(h, int(round(h * QUEST_TITLE_ROI_NORM[3])))
        if x2 <= x1 or y2 <= y1:
            return None
        crop = im.crop((x1, y1, x2, y2))
        res, _ = ocr(np.array(crop))
        if not res:
            return None
        candidates: list[tuple[float, str]] = []
        for item in res:
            if not item or len(item) < 3:
                continue
            box, raw_txt, score = item[0], str(item[1]).strip(), float(item[2])
            if not raw_txt or score < 0.5:
                continue
            try:
                top_y = float(min(pt[1] for pt in box))
            except Exception:
                top_y = 0.0
            candidates.append((top_y, raw_txt))
        if not candidates:
            return None
        candidates.sort(key=lambda pair: pair[0])
        return candidates[0][1]
    except Exception:
        return None


def _resolve_stop_file(args) -> pathlib.Path | None:
    explicit = getattr(args, "stop_file", None)
    if explicit:
        return pathlib.Path(explicit)
    if getattr(args, "dry_run", False):
        return None
    return DEFAULT_STOP_FILE


def _resolve_state_file(args) -> pathlib.Path | None:
    """HUD state JSON path; None disables writes (dry-run).

    Defaults to next to the stop file so offline tests write into their tempdir.
    """
    explicit = getattr(args, "state_file", None)
    if explicit:
        return pathlib.Path(explicit)
    if getattr(args, "dry_run", False):
        return None
    stop_file = _resolve_stop_file(args)
    if stop_file is not None:
        return stop_file.parent / "story_state.json"
    return DEFAULT_STATE_FILE


def _resolve_stall_dir(args) -> pathlib.Path | None:
    """Stall snapshot directory; None disables writes (dry-run).

    Defaults to `stalls/` next to the stop file (cache/pc_bridge/stalls).
    """
    explicit = getattr(args, "stall_dir", None)
    if explicit:
        return pathlib.Path(explicit)
    if getattr(args, "dry_run", False):
        return None
    stop_file = _resolve_stop_file(args)
    if stop_file is not None:
        return stop_file.parent / "stalls"
    return STALL_DIR


def _prune_stall_snapshots(out_dir: pathlib.Path, keep: int = STALL_SNAPSHOT_KEEP) -> None:
    """Keep only the newest `keep` stall_step*.jpg files (best-effort)."""
    if keep <= 0:
        return
    try:
        files = [p for p in out_dir.glob("stall_step*.jpg") if p.is_file()]
        files.sort(key=lambda p: (p.stat().st_mtime, p.name))
        for old in files[:-keep]:
            old.unlink(missing_ok=True)
    except Exception:
        pass


def save_stall_snapshot(
    frame: Image.Image | None,
    *,
    step: int,
    event: str,
    out_dir: pathlib.Path | str | None = STALL_DIR,
    keep: int = STALL_SNAPSHOT_KEEP,
) -> str | None:
    """Best-effort JPEG snapshot of the current frame into the stalls dir.

    Never raises; returns the written path or None. Files are named
    `stall_step{step:04d}_{event}.jpg` and pruned to the newest `keep` files.
    """
    if frame is None or not event:
        return None
    try:
        safe_event = "".join(c for c in str(event) if c.isalnum() or c in "-_") or "stall"
        directory = pathlib.Path(out_dir) if out_dir is not None else STALL_DIR
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"stall_step{max(0, int(step)):04d}_{safe_event}.jpg"
        buf = io.BytesIO()
        frame.convert("RGB").save(buf, format="JPEG", quality=85)
        _atomic_write_bytes(path, buf.getvalue())
        _prune_stall_snapshots(directory, keep)
        return str(path)
    except Exception:
        return None


def write_story_state(
    path: pathlib.Path | None,
    *,
    state: str | None,
    step: int | None,
    action: str | None,
    pid: int | None,
) -> None:
    """Atomically write the HUD state JSON consumed by `story_hud.py` (best-effort)."""
    if path is None:
        return
    try:
        payload = {
            "state": state,
            "step": int(step) if step is not None else None,
            "action": str(action) if action is not None else None,
            "pid": int(pid) if pid is not None else None,
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        _atomic_write_bytes(pathlib.Path(path), raw)
    except Exception:
        pass


def write_agent_notify(
    notify_file: pathlib.Path | None,
    *,
    decision: str,
    reason: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """Best-effort atomic write of `agent_notify.json` following watchdog schema."""
    if notify_file is None:
        return
    try:
        payload: dict[str, Any] = {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "caller": "hsr-agent/pc_auto_story",
            "decision": decision,
            "reason": reason,
        }
        if isinstance(extra, dict) and extra:
            payload["extra"] = extra
        raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _atomic_write_bytes(pathlib.Path(notify_file), raw)
    except Exception:
        pass


def write_stop_handoff(
    stop_file: pathlib.Path,
    *,
    reason: str,
    last_state: str | None,
    last_action: str | None,
    steps_run: int,
    skip_clicks: int,
    recoveries: int,
    stall_streak: int,
    ui_stuck: int,
    last_frame: Image.Image | None,
) -> dict[str, Any]:
    """Atomically write `last_stop.jpg` (best-effort) and `last_stop.json`."""
    stop_file = pathlib.Path(stop_file)
    stop_file.parent.mkdir(parents=True, exist_ok=True)

    last_frame_path: str | None = None
    if last_frame is not None:
        frame_path = stop_file.parent / "last_stop.jpg"
        try:
            buf = io.BytesIO()
            last_frame.convert("RGB").save(buf, format="JPEG", quality=90)
            _atomic_write_bytes(frame_path, buf.getvalue())
            last_frame_path = str(frame_path)
        except Exception:
            last_frame_path = None

    quest_title = ocr_quest_title(last_frame)
    ok = reason in ("max-steps", "max-minutes")
    payload: dict[str, Any] = {
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "reason": reason,
        "ok": ok,
        "last_state": last_state,
        "last_action": last_action,
        "steps_run": int(steps_run),
        "skip_clicks": int(skip_clicks),
        "recoveries": int(recoveries),
        "stall_streak": int(stall_streak),
        "ui_stuck": int(ui_stuck),
        "last_frame_path": last_frame_path,
        "quest_title": quest_title,
        "audit_log_hint": AUDIT_LOG_HINT,
    }
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(stop_file, raw)
    return payload


def run_loop(args, client: pcb.PCBridgeClient | None = None) -> int:
    cli = client or pcb.PCBridgeClient(caller="hsr-agent/pc_auto_story")
    cli = _InputRetryClient(cli)
    px_per_deg = nav_pc_bridge.load_px_per_deg()
    deadline = time.monotonic() + max(0.1, float(args.max_minutes)) * 60.0
    stop_file = _resolve_stop_file(args)
    state_file = _resolve_state_file(args)
    stall_dir = _resolve_stall_dir(args)
    notify_file = stop_file.parent / "agent_notify.json" if stop_file is not None else None
    stall_keep = max(1, int(getattr(args, "stall_keep", STALL_SNAPSHOT_KEEP)))
    foreground_wait_s = max(0.0, float(getattr(args, "foreground_wait_s", FOREGROUND_WAIT_MAX_S)))
    game_pid = os.getpid()

    def _snap(event: str) -> None:
        # Best-effort evidence snapshot of the current frame (prev_im == latest capture).
        save_stall_snapshot(prev_im, step=max(0, steps_run - 1), event=event, out_dir=stall_dir, keep=stall_keep)

    prev_im: Image.Image | None = None
    stall_anchor_im: Image.Image | None = None
    unmoved_blind_streak = 0
    freeze_streak = 0
    freeze_turn_seen = False
    peel_attempted_for_anchor = False
    backoff_attempted_for_anchor = False
    peel_dir = 1.0
    turn_scale = 1.0
    prev_turn_err: float | None = None
    prev_desired_hdg: float | None = None
    initial_map_checked = False
    navigation_started = False
    last_state: str | None = None
    last_action: str | None = None
    steps_run = 0
    stall_streak = 0
    ui_stuck = 0
    skip_clicks = 0
    recoveries = 0
    last_auto_click_at = -1e9
    last_speed_click_at = -1e9
    auto_off_streak = 0
    speed_off_streak = 0
    auto_click_attempts = 0
    speed_click_attempts = 0
    f_press_streak = 0
    f_anchor_im: Image.Image | None = None
    f_cooldown_steps = 0
    photo_close_attempts = 0
    phone_close_attempts = 0
    last_phone_close_at = -1e9
    nav_mem = NavMemory(anchor_cooldown_steps=ANCHOR_COOLDOWN_STEPS)
    last_active_hdg: float | None = None
    use_legacy_blind_sprint = bool(getattr(args, "legacy_blind_sprint", False))
    use_legacy_nav_branch = bool(getattr(args, "legacy_nav_branch", False))
    force_stall_recovery = False
    nav_adapter: _StoryNavAdapter | None = None
    nav_controller: _LocalNavController | None = None
    if not use_legacy_nav_branch:

        def _mark_nav_turn(_deg: float) -> None:
            nonlocal freeze_turn_seen
            freeze_turn_seen = True

        def _nav_f_check(cur_im: Image.Image) -> tuple[bool, str]:
            has_f_now, _ = obs_mod.detect_f_prompt(cur_im)
            if not has_f_now:
                return False, ""
            txt_now = obs_mod.ocr_f_prompt_text(cur_im) or ""
            blocked_now, _ = ui_coords.is_blocked_text(txt_now)
            if blocked_now:
                return True, txt_now
            if f_cooldown_steps > 0:
                return False, ""
            return True, txt_now

        nav_adapter = _StoryNavAdapter(
            cli,
            px_per_deg=px_per_deg,
            f_check_fn=_nav_f_check,
            legacy_blind_sprint=use_legacy_blind_sprint,
        )
        nav_adapter.on_turn = _mark_nav_turn
        nav_controller = _LocalNavController(
            nav_adapter,
            config=_ControllerConfig(
                max_sprint_ms=SPRINT_HOLD_MS,
                stall_min_px=SPRINT_STALL_MIN_PX,
                stall_patience=SPRINT_STALL_PATIENCE,
            ),
        )
    stop_reason = "max-steps"
    started = False

    try:
        st = cli.status() if args.dry_run else cli.ensure_can_control()
        details = st.get("details") or {}
        target = st.get("target") or {}
        w = int(details["width"] if "width" in details else target["width"])
        h = int(details["height"] if "height" in details else target["height"])
        ok_ar, ratio = ui_coords.check_aspect_16_9(w, h)
        started = True
        try:
            cli.note(
                "pc_auto_story start",
                reason=f"res={w}x{h} ar={ratio:.3f} ok_16_9={ok_ar} dry_run={args.dry_run}",
            )
        except Exception:
            pass
        _emit({"kind": "start", "backend": "pc_bridge", "resolution": [w, h], "aspect_16_9": ok_ar, "ratio": round(ratio, 3), "dry_run": args.dry_run})
        write_story_state(state_file, state="starting", step=0, action="start", pid=game_pid)
        if not ok_ar:
            stop_reason = f"unsupported aspect ratio {w}x{h} ({ratio:.3f}); expected 16:9"
            _emit({"kind": "stop", "reason": stop_reason})
            return 2

        if not args.dry_run and not getattr(args, "no_focus", False):
            try:
                focus_res = cli.focus()
                time.sleep(0.25)
                focus_reason = (
                    json.dumps(focus_res, ensure_ascii=False, default=str)[:120]
                    if isinstance(focus_res, dict)
                    else str(focus_res)[:120]
                )
                try:
                    cli.note("focus_game", reason=focus_reason)
                except Exception:
                    pass
            except pcb.PCBridgeError as exc:
                _emit({"kind": "focus_warning", "error": str(exc)})
                try:
                    cli.note("focus_game", error=str(exc))
                except Exception:
                    pass

        for step in range(int(args.max_steps)):
            if time.monotonic() >= deadline:
                stop_reason = "max-minutes"
                break

            try:
                im, cap_retries = _capture_with_transient_retry(cli)
                if cap_retries > 0:
                    try:
                        cli.note(
                            "capture_transient_retry_ok",
                            reason=f"recovered after {cap_retries} empty/black/flat retry(s)",
                        )
                    except Exception:
                        pass
                steps_run += 1
                info = classify_pc_state(im)
                delta = _frame_delta(prev_im, im)
                prev_im = im
                state = info["state"]
                last_state = state
                action_taken = "noop"

                if args.dry_run:
                    last_action = "dry-run"
                    _emit({"kind": "step", "step": step, "state": state, "delta": round(delta, 2), "action": "dry-run", "info": info})
                    continue

                if state != "combat":
                    auto_off_streak = 0
                    speed_off_streak = 0
                    auto_click_attempts = 0
                    speed_click_attempts = 0
                if state != "photo_success":
                    photo_close_attempts = 0
                if state != "phone_menu":
                    phone_close_attempts = 0
                if state != "world":
                    force_stall_recovery = False
                    stall_anchor_im = None
                    unmoved_blind_streak = 0
                    peel_attempted_for_anchor = False
                    backoff_attempted_for_anchor = False
                    freeze_streak = 0
                    freeze_turn_seen = False
                    prev_turn_err = None
                    prev_desired_hdg = None
                    f_press_streak = 0
                    f_anchor_im = None
                    f_cooldown_steps = 0

                if state == "dialogue_confirm":
                    if skip_clicks >= MAX_SKIP_CLICKS:
                        stop_reason = "max-skip-clicks"
                        break
                    cx, cy = info["confirm"]["click_xy"]
                    cli.click_at(cx, cy, post_ms=1200)
                    skip_clicks += 1
                    ui_stuck = 0
                    stall_streak = 0
                    action_taken = f"click_confirm({cx},{cy})"
                    last_action = action_taken
                    cli.note(action_taken, state=state, reason="dialogue skip confirm popup")

                elif state == "dialogue_skip" and not args.no_skip:
                    if skip_clicks >= MAX_SKIP_CLICKS:
                        stop_reason = "max-skip-clicks"
                        break
                    cx, cy = info["skip"]["click_xy"]
                    cfx, cfy = ui_coords.ref_to_client(*CONFIRM_BTN_REF, im.size[0], im.size[1])
                    cli.click_at(cx, cy, post_ms=900)
                    cli.click_at(cfx, cfy, post_ms=1200)
                    skip_clicks += 1
                    ui_stuck = 0
                    stall_streak = 0
                    action_taken = f"click_skip_and_confirm({cx},{cy}->{cfx},{cfy})"
                    last_action = action_taken
                    _snap("skip_click")
                    cli.note(action_taken, state=state, reason=f"score={info['skip']['score']}")

                elif state == "combat":
                    ui_stuck = 0
                    stall_streak = 0
                    cw, ch = im.size
                    comb = info["combat"]
                    now_mono = time.monotonic()
                    auto_flag = comb.get("auto_battle")
                    speed_flag = comb.get("speed_2x")
                    auto_off_streak = auto_off_streak + 1 if auto_flag is False else 0
                    speed_off_streak = speed_off_streak + 1 if speed_flag is False else 0
                    auto_cd_rem = max(0.0, COMBAT_TOGGLE_COOLDOWN_S - (now_mono - last_auto_click_at))
                    speed_cd_rem = max(0.0, COMBAT_TOGGLE_COOLDOWN_S - (now_mono - last_speed_click_at))
                    # Each toggle may be clicked at most MAX_COMBAT_TOGGLE_ATTEMPTS per
                    # combat encounter: click -> confirm via screenshots (the per-frame
                    # `auto_battle`/`speed_2x` flags) -> at most one retry if still off.
                    # Once the attempt budget is exhausted, never click again (clicking an
                    # already-on toggle would turn it OFF).
                    auto_clickable = (
                        auto_flag is False
                        and auto_click_attempts < MAX_COMBAT_TOGGLE_ATTEMPTS
                        and auto_off_streak >= COMBAT_TOGGLE_CONFIRM_FRAMES
                    )
                    speed_clickable = (
                        speed_flag is False
                        and speed_click_attempts < MAX_COMBAT_TOGGLE_ATTEMPTS
                        and speed_off_streak >= COMBAT_TOGGLE_CONFIRM_FRAMES
                    )
                    note_reason: str | None = None
                    if auto_clickable and auto_cd_rem <= 0.0:
                        ax, ay = ui_coords.ref_to_client(*ui_coords.get_ui_point("combat_auto_battle", (2305, 70)), cw, ch)
                        cli.click_at(ax, ay, post_ms=300)
                        last_auto_click_at = now_mono
                        auto_click_attempts += 1
                        action_taken = (
                            f"enable_auto_battle({ax},{ay},attempt={auto_click_attempts}/{MAX_COMBAT_TOGGLE_ATTEMPTS})"
                        )
                    elif speed_clickable and speed_cd_rem <= 0.0:
                        sx, sy = ui_coords.ref_to_client(*ui_coords.get_ui_point("combat_speed_2x", (2180, 70)), cw, ch)
                        cli.click_at(sx, sy, post_ms=300)
                        last_speed_click_at = now_mono
                        speed_click_attempts += 1
                        action_taken = (
                            f"enable_speed_2x({sx},{sy},attempt={speed_click_attempts}/{MAX_COMBAT_TOGGLE_ATTEMPTS})"
                        )
                    else:
                        time.sleep(2.0)
                        action_taken = "wait_combat"
                        if auto_flag is False:
                            if auto_off_streak < COMBAT_TOGGLE_CONFIRM_FRAMES:
                                note_reason = f"confirm_auto:{auto_off_streak}/{COMBAT_TOGGLE_CONFIRM_FRAMES}"
                            elif auto_click_attempts >= MAX_COMBAT_TOGGLE_ATTEMPTS:
                                note_reason = (
                                    f"exhausted_auto:{auto_click_attempts}/{MAX_COMBAT_TOGGLE_ATTEMPTS}"
                                    "(toggle stays off; needs human)"
                                )
                            else:
                                note_reason = f"cooldown_auto:{auto_cd_rem:.1f}s"
                        elif speed_flag is False:
                            if speed_off_streak < COMBAT_TOGGLE_CONFIRM_FRAMES:
                                note_reason = f"confirm_speed:{speed_off_streak}/{COMBAT_TOGGLE_CONFIRM_FRAMES}"
                            elif speed_click_attempts >= MAX_COMBAT_TOGGLE_ATTEMPTS:
                                note_reason = (
                                    f"exhausted_speed:{speed_click_attempts}/{MAX_COMBAT_TOGGLE_ATTEMPTS}"
                                    "(toggle stays off; needs human)"
                                )
                            else:
                                note_reason = f"cooldown_speed:{speed_cd_rem:.1f}s"
                    last_action = action_taken
                    cli.note(action_taken, state=state, **({"reason": note_reason} if note_reason else {}))

                elif state == "world":
                    ui_stuck = 0
                    last_auto_click_at = -1e9
                    last_speed_click_at = -1e9
                    if info["has_f"]:
                        f_txt = obs_mod.ocr_f_prompt_text(im) or ""
                        blocked, kw = ui_coords.is_blocked_text(f_txt)
                        if blocked:
                            stop_reason = f"blocked-f-prompt:{kw}"
                            cli.note("safety_stop", state=state, reason=stop_reason)
                            break
                        # Real minimap displacement means we left the previous prompt
                        # (possibly entering a new one); clear the loop guard.
                        if f_anchor_im is not None:
                            f_mm = _minimap_motion_px(f_anchor_im, im)
                            if f_mm is not None and f_mm[0] >= MINIMAP_MOVE_RESET_PX:
                                f_press_streak = 0
                                f_anchor_im = None
                                f_cooldown_steps = 0
                        ignore_f = False
                        if f_cooldown_steps > 0:
                            f_cooldown_steps -= 1
                            ignore_f = True
                            cli.note(
                                "f_loop_cooldown",
                                state=state,
                                reason=f"skip_f remaining={f_cooldown_steps}/{F_LOOP_COOLDOWN_STEPS} txt={f_txt[:20]}",
                            )
                        elif f_press_streak >= F_LOOP_MAX_PRESSES:
                            prev_streak = f_press_streak
                            f_press_streak = 0
                            f_cooldown_steps = max(0, F_LOOP_COOLDOWN_STEPS - 1)
                            ignore_f = True
                            cli.note(
                                "f_loop_cooldown",
                                state=state,
                                reason=(
                                    f"triggered after {prev_streak} presses; "
                                    f"skip_f remaining={f_cooldown_steps}/{F_LOOP_COOLDOWN_STEPS} txt={f_txt[:20]}"
                                ),
                            )
                    else:
                        ignore_f = True
                        f_press_streak = 0
                        f_anchor_im = None
                        f_cooldown_steps = 0

                    if info["has_f"] and not ignore_f:
                        if f_anchor_im is None:
                            f_anchor_im = im
                        f_press_streak += 1
                        cli.key_hold("f", hold_ms=100, post_ms=600)
                        action_taken = f"press_f({f_txt[:20]})"
                        last_action = action_taken
                        if f_press_streak == 1:
                            stall_streak = 0
                            unmoved_blind_streak = 0
                            stall_anchor_im = None
                            peel_attempted_for_anchor = False
                            backoff_attempted_for_anchor = False
                            freeze_streak = 0
                        if delta >= STALL_DELTA_MIN:
                            freeze_turn_seen = False
                        cli.note(
                            action_taken,
                            state=state,
                            reason=f"interact prompt detected ({f_press_streak}/{F_LOOP_MAX_PRESSES})",
                        )
                    else:
                        if not navigation_started:
                            cli.key_hold("v", hold_ms=100, post_ms=600)
                            navigation_started = True
                            action_taken = "press_v_navigation"
                            last_action = action_taken
                            cli.note(action_taken, state=state, reason="prefer in-game quest navigation")
                            prev_im = None
                            continue

                        marker = detect_minimap_quest_marker(im)
                        target = marker["xy"] if marker is not None else None
                        target_dist = marker["dist_px"] if marker is not None else None
                        if (
                            not getattr(args, "no_initial_map_goto", False)
                            and not initial_map_checked
                            and (target_dist is None or target_dist >= INITIAL_MAP_GOTO_DIST_PX)
                        ):
                            initial_map_checked = True
                            dist_lbl = f"{target_dist:.1f}" if target_dist is not None else "off"
                            cli.note("initial_map_goto", state=state, reason=f"start dist={dist_lbl}")
                            rec = tp.teleport_via_quest_goto(backend="pc_bridge", pc_client=cli)
                            if not rec.get("ok"):
                                try:
                                    post_st = classify_pc_state(cli.capture_pil_image())["state"]
                                    if post_st != "world":
                                        cli.key_hold("esc", hold_ms=80, post_ms=450)
                                except Exception:
                                    pass
                            action_taken = f"initial_map_goto({rec.get('reason')})"
                            last_action = action_taken
                            cli.note(action_taken, state=state, reason=f"ok={rec.get('ok')} dist={dist_lbl}")
                            prev_im = None
                            stall_anchor_im = None
                            stall_streak = 0
                            unmoved_blind_streak = 0
                            peel_attempted_for_anchor = False
                            backoff_attempted_for_anchor = False
                            freeze_streak = 0
                            freeze_turn_seen = False
                            prev_turn_err = None
                            prev_desired_hdg = None
                            if rec.get("ok"):
                                nav_mem.record_teleport(steps_run, ok=True)
                                nav_mem.local_obstacles.clear()
                                if nav_controller is not None:
                                    nav_controller.reset()
                            continue

                        if not initial_map_checked and target_dist is not None and target_dist < INITIAL_MAP_GOTO_DIST_PX:
                            initial_map_checked = True

                        nav_mem.tick()
                        mm_note = "mm=init"
                        mm_readable = False
                        if stall_anchor_im is None:
                            stall_anchor_im = im
                            if delta < STALL_DELTA_MIN and prev_im is not None:
                                stall_streak += 1
                                freeze_streak += 1
                                _snap("stall")
                                mm_note = f"mm=none,delta={delta:.2f}"
                            else:
                                freeze_streak = 0
                                freeze_turn_seen = False
                        elif last_action and last_action.startswith("unstuck_peel("):
                            stall_anchor_im = im
                            unmoved_blind_streak = 0
                            mm_note = "mm=peel_rebase"
                        else:
                            mm = _minimap_motion_px(stall_anchor_im, im)
                            if mm is not None:
                                mm_readable = True
                                moved_px, mm_resp = mm
                                unmoved_blind_streak = 0
                                freeze_streak = 0
                                # mm readable but terrain frozen in place still counts as
                                # "turned without the world changing" for the teleport-fail
                                # guard below; only real motion or a changed frame clears it.
                                if moved_px >= MINIMAP_MOVE_RESET_PX or delta >= STALL_DELTA_MIN:
                                    freeze_turn_seen = False
                                if moved_px >= MINIMAP_MOVE_RESET_PX:
                                    if nav_mem.local_obstacles:
                                        vec = _minimap_motion_vec(stall_anchor_im, im)
                                        if vec is not None:
                                            scale_mm = float(mp.MM_SIZE) / 160.0
                                            nav_mem.translate(vec[0] * scale_mm, vec[1] * scale_mm)
                                    stall_anchor_im = im
                                    stall_streak = 0
                                    peel_attempted_for_anchor = False
                                    backoff_attempted_for_anchor = False
                                else:
                                    stall_streak += 1
                                    if last_active_hdg is not None:
                                        nav_mem.record_blocked_heading(last_active_hdg, reason="stall")
                                        nav_mem.inject_obstacle(last_active_hdg)
                                    _snap("stall")
                                mm_note = f"mm={moved_px:.1f}px@{mm_resp:.2f}"
                            else:
                                unmoved_blind_streak += 1
                                if delta < STALL_DELTA_MIN or unmoved_blind_streak >= MINIMAP_BLIND_LIMIT:
                                    stall_streak += 1
                                    _snap("stall")
                                if delta < STALL_DELTA_MIN:
                                    freeze_streak += 1
                                else:
                                    freeze_streak = 0
                                    freeze_turn_seen = False
                                mm_note = f"mm=none({unmoved_blind_streak}),delta={delta:.2f}"

                        if freeze_streak >= CAPTURE_FREEZE_STREAK_LIMIT and freeze_turn_seen:
                            freeze_streak = 0
                            freeze_turn_seen = False
                            cli.note(
                                "capture_freeze_detected",
                                state=state,
                                reason=f"{mm_note} attempting focus+esc recovery",
                            )
                            still_frozen, rec_delta = _capture_freeze_recovery_check(cli, im)
                            if still_frozen:
                                stop_reason = "capture-frozen"
                                _snap("capture_frozen")
                                cli.note(
                                    "capture_frozen_stop",
                                    state=state,
                                    reason=f"recovery delta={rec_delta:.2f} capture frozen; clean stop",
                                )
                                break
                            cli.note(
                                "capture_freeze_recovered",
                                state=state,
                                reason=f"recovery delta={rec_delta:.2f}",
                            )
                            prev_im = None
                            continue

                        if force_stall_recovery or stall_streak >= MAX_STALL_STREAK:
                            force_stall_recovery = False
                            if recoveries >= MAX_RECOVERIES:
                                stop_reason = "stall-limit"
                                break
                            recoveries += 1
                            stall_streak = 0
                            unmoved_blind_streak = 0
                            stall_anchor_im = None
                            peel_attempted_for_anchor = False
                            backoff_attempted_for_anchor = False
                            prev_turn_err = None
                            prev_desired_hdg = None
                            if (
                                marker is not None
                                and mm_readable
                                and nav_mem.is_in_anchor_cooldown(steps_run)
                                and not freeze_turn_seen
                            ):
                                # Recently teleported back to this anchor and stuck again:
                                # prefer tangential frontier escape instead of looping to the same anchor.
                                if last_active_hdg is not None:
                                    nav_mem.record_blocked_heading(last_active_hdg, ttl=16, reason="anchor_cooldown")
                                    nav_mem.inject_obstacle(last_active_hdg, ttl=16)
                                esc_turn = UNSTUCK_BACKOFF_TURN_DEG * peel_dir
                                try:
                                    seg_esc = mp.extract_walkable_mask(mp.crop_minimap_rgb(im), heading_deg=info["heading_deg"])
                                    fr_esc = pick_frontier_heading(
                                        seg_esc["walkable"],
                                        seg_esc["dist_map"],
                                        tuple(seg_esc.get("seed_xy", mp.MM_CENTER)),
                                        target,
                                        nav_mem=nav_mem,
                                    )
                                    cur_esc = info["camera_deg"] if info["camera_deg"] >= 0 and info["camera_snr"] >= 4.0 else info["heading_deg"]
                                    if fr_esc is not None and cur_esc >= 0:
                                        esc_turn = nav_pc_bridge._angle_diff_deg(cur_esc, fr_esc["heading_deg"])
                                except Exception:
                                    pass
                                cli.key_hold("s+shift", hold_ms=UNSTUCK_BACKOFF_HOLD_MS, post_ms=150)
                                nav_pc_bridge._turn_deg(cli, esc_turn, px_per_deg)
                                freeze_turn_seen = True
                                peel_dir = -peel_dir
                                action_taken = f"anchor_cooldown_escape(deg={esc_turn:.0f})"
                                last_action = action_taken
                                cli.note(action_taken, state=state, reason=f"{mm_note} attempt={recoveries}/{MAX_RECOVERIES}")
                                continue
                            cli.note("recover_quest_goto", state=state, reason=f"stall attempt {recoveries}/{MAX_RECOVERIES} {mm_note}")
                            rec = tp.teleport_via_quest_goto(backend="pc_bridge", pc_client=cli)
                            if rec.get("ok"):
                                nav_mem.record_teleport(steps_run, ok=True)
                                nav_mem.local_obstacles.clear()
                                if nav_controller is not None:
                                    nav_controller.reset()
                                action_taken = "teleport_quest_goto_ok"
                            else:
                                if freeze_turn_seen:
                                    # Turns kept yielding identical frames: capture is
                                    # frozen. Never peel blind; try one recovery, else stop.
                                    still_frozen, rec_delta = _capture_freeze_recovery_check(cli, im)
                                    freeze_streak = 0
                                    freeze_turn_seen = False
                                    if still_frozen:
                                        stop_reason = "capture-frozen"
                                        _snap("capture_frozen")
                                        cli.note(
                                            "capture_frozen_stop",
                                            state=state,
                                            reason=f"post-teleport delta={rec_delta:.2f} capture frozen; clean stop",
                                        )
                                        break
                                    cli.note(
                                        "capture_freeze_recovered",
                                        state=state,
                                        reason=f"post-teleport delta={rec_delta:.2f}",
                                    )
                                try:
                                    post_st = classify_pc_state(cli.capture_pil_image())["state"]
                                    if post_st != "world":
                                        cli.key_hold("esc", hold_ms=80, post_ms=450)
                                except Exception:
                                    pass
                                cli.key_hold("s+shift", hold_ms=UNSTUCK_BACKOFF_HOLD_MS, post_ms=150)
                                nav_pc_bridge._turn_deg(cli, UNSTUCK_BACKOFF_TURN_DEG * peel_dir, px_per_deg)
                                freeze_turn_seen = True
                                peel_dir = -peel_dir
                                action_taken = f"unstuck_back_turn({rec.get('reason')})"
                            last_action = action_taken
                            cli.note(action_taken, state=state)
                        elif stall_streak == PEEL_STALL_STREAK and not peel_attempted_for_anchor:
                            peel_attempted_for_anchor = True
                            _snap(f"peel_{'R' if peel_dir > 0 else 'L'}")
                            cli.key_hold("s", hold_ms=700, post_ms=150)
                            nav_pc_bridge._turn_deg(cli, 90.0 * peel_dir, px_per_deg)
                            freeze_turn_seen = True
                            cli.key_hold("w+shift", hold_ms=900, post_ms=150)
                            action_taken = f"unstuck_peel(dir={'R' if peel_dir > 0 else 'L'})"
                            peel_dir = -peel_dir
                            prev_turn_err = None
                            prev_desired_hdg = None
                            last_action = action_taken
                            cli.note(action_taken, state=state, reason=f"{mm_note} stall={stall_streak}")
                        elif (
                            stall_streak == UNSTUCK_BACKOFF_STALL_STREAK
                            and peel_attempted_for_anchor
                            and not backoff_attempted_for_anchor
                            and mm_readable
                            and delta >= STALL_DELTA_MIN
                        ):
                            # Big reverse + wide turn to escape V-shaped corners (tree roots/pillars).
                            # Guarded by mm_readable & delta >= STALL_DELTA_MIN so capture freezes
                            # never blindly reverse.
                            backoff_attempted_for_anchor = True
                            dir_lbl = "R" if peel_dir > 0 else "L"
                            _snap(f"backoff_{dir_lbl}")
                            cli.key_hold("s+shift", hold_ms=UNSTUCK_BACKOFF_HOLD_MS, post_ms=150)
                            nav_pc_bridge._turn_deg(cli, UNSTUCK_BACKOFF_TURN_DEG * peel_dir, px_per_deg)
                            freeze_turn_seen = True
                            peel_dir = -peel_dir
                            prev_turn_err = None
                            prev_desired_hdg = None
                            action_taken = f"unstuck_backoff(dir={dir_lbl},deg={UNSTUCK_BACKOFF_TURN_DEG:.0f})"
                            last_action = action_taken
                            cli.note(action_taken, state=state, reason=f"{mm_note} stall={stall_streak}")
                        elif not use_legacy_nav_branch:
                            assert nav_adapter is not None and nav_controller is not None
                            use_screen_diamond = not getattr(args, "no_screen_diamond", False)
                            nav_adapter.camera_deg = info["camera_deg"]
                            nav_adapter.camera_snr = info["camera_snr"]
                            nav_adapter.px_per_deg = px_per_deg
                            cur_hdg = (
                                info["camera_deg"]
                                if info["camera_deg"] >= 0 and info["camera_snr"] >= 4.0
                                else info["heading_deg"]
                            )
                            goal_hdg: float | None = None
                            sd_note = ""
                            if marker is not None:
                                goal = _NavGoal(
                                    kind="point",
                                    target_xy=marker["xy"],
                                    radius=6.0,
                                    has_portal_badge=bool(marker.get("has_portal_badge")),
                                    is_rim_clamped=bool(marker.get("is_rim_clamped")),
                                )
                                if (
                                    use_screen_diamond
                                    and target_dist is not None
                                    and target_dist <= SCREEN_DIAMOND_ASSIST_DIST_PX
                                ):
                                    sd = _nav_markers.detect_screen_quest_marker(im)
                                    if sd.get("found"):
                                        sd_nudge = _compute_screen_diamond_turn(
                                            sd["offset_x_norm"],
                                            gain=SCREEN_DIAMOND_ASSIST_GAIN,
                                            max_turn_deg=SCREEN_DIAMOND_ASSIST_MAX_TURN_DEG,
                                        )
                                        if sd_nudge != 0.0:
                                            nav_adapter.turn_deg(sd_nudge)
                                            sd_note = (
                                                f"sd_assist(off={sd['offset_x_norm']:+.2f},"
                                                f"sd_turn={sd_nudge:.1f})"
                                            )
                            elif use_screen_diamond:
                                sd = _nav_markers.detect_screen_quest_marker(im)
                                if sd.get("found"):
                                    sd_turn = _compute_screen_diamond_turn(sd["offset_x_norm"])
                                    if cur_hdg >= 0:
                                        goal_hdg = round((cur_hdg + sd_turn) % 360.0, 1)
                                    sd_note = (
                                        f"screen_diamond(off={sd['offset_x_norm']:+.2f},"
                                        f"conf={sd['confidence']:.2f})"
                                    )
                                    goal = _NavGoal(kind="heading", heading_deg=goal_hdg)
                                else:
                                    goal = _NavGoal(kind="frontier")
                            else:
                                goal = _NavGoal(kind="frontier")

                            nav_res = nav_controller.step(goal)
                            status = nav_res.status
                            plan_mode = str((nav_res.debug or {}).get("plan_mode") or "")
                            if nav_res.heading_deg is not None:
                                last_active_hdg = nav_res.heading_deg
                            px_per_deg = nav_adapter.px_per_deg
                            if nav_adapter.last_frame is not None:
                                prev_im = nav_adapter.last_frame
                            nav_detail = (
                                f"{mm_note} delta={delta:.2f} stall={stall_streak}"
                                f" status={status} action={nav_res.action}"
                            )
                            if plan_mode:
                                nav_detail += f" plan={plan_mode}"
                            if sd_note:
                                nav_detail += f" {sd_note}"

                            if status == "stopped":
                                kw_b = str((nav_res.debug or {}).get("blocked_keyword") or "")
                                stop_reason = f"blocked-f-prompt:{kw_b}"
                                cli.note("safety_stop", state=state, reason=stop_reason)
                                break
                            if status == "need_teleport":
                                cli.note("nav_need_teleport", state=state, reason=nav_detail)
                                stall_streak = MAX_STALL_STREAK
                                force_stall_recovery = True
                                continue
                            if status == "f_match":
                                action_taken = f"nav_sprint(f_match:{nav_res.f_text or ''})"
                            elif status == "arrived":
                                action_taken = "nav_hold(arrived)"
                            elif status in ("blocked", "no_geometry"):
                                if status == "blocked" and plan_mode in ("blocked_no_frontier", "no_target"):
                                    action_taken = "nav_hold(no_frontier_hold)"
                                    time.sleep(0.15)
                                else:
                                    action_taken = f"nav_hold({status})"
                            else:
                                action_taken = f"nav_sprint({nav_res.action or status})"
                            last_action = action_taken
                            cli.note(action_taken, state=state, reason=nav_detail)
                        else:
                            use_screen_diamond = not getattr(args, "no_screen_diamond", False)
                            desired_hdg = None
                            plan_note = "no_target_forward"
                            turn_note = ""
                            if target is not None:
                                segs: list[dict[str, Any]] = []
                                seg_cache: dict[str, Any] | None = None
                                if nav_mem.local_obstacles:
                                    try:
                                        seg_cache = mp.extract_walkable_mask(
                                            mp.crop_minimap_rgb(im),
                                            heading_deg=info["heading_deg"],
                                        )
                                        if seg_cache.get("has_geometry", False):
                                            seed_obs = tuple(seg_cache.get("seed_xy", mp.MM_CENTER))
                                            eff_w = nav_mem.apply_to_walkable(seg_cache["walkable"], seed_xy=seed_obs)
                                            eff_d = cv2.distanceTransform(eff_w.astype(np.uint8), cv2.DIST_L2, 5)
                                            eff_d = np.where(eff_w, eff_d, 0.0).astype(np.float32)
                                            snapped_obs = mp.snap_to_walkable(target, eff_w, eff_d, max_radius=PLAN_SNAP_RADIUS)
                                            if snapped_obs is not None:
                                                path_obs = mp.astar_centerline(eff_w, eff_d, seed_obs, snapped_obs)
                                                if path_obs:
                                                    segs = mp.waypoints_to_nav_segments(mp.simplify_rdp(path_obs, eps=3.2))
                                    except Exception:
                                        segs = []
                                else:
                                    plan, _ = mp.plan_from_pil(im, target=target, snap_radius=PLAN_SNAP_RADIUS, render_diag=False)
                                    segs = plan.get("segments") or []
                                segs_blocked_rim = False
                                if segs:
                                    cand_hdg = float(segs[0]["heading_deg"])
                                    if (
                                        marker is not None
                                        and marker.get("is_rim_clamped")
                                        and nav_mem.heading_penalty(cand_hdg) > 0.3
                                    ):
                                        segs_blocked_rim = True
                                    else:
                                        desired_hdg = cand_hdg
                                        plan_note = f"astar_hdg={desired_hdg:.1f}"
                                if not segs or segs_blocked_rim:
                                    # Never blind-sprint straight toward a rim-clamped/blocked marker!
                                    # Use geodesic BFS frontier exploration over walkable - local_obstacles.
                                    try:
                                        seg_fr = seg_cache or mp.extract_walkable_mask(
                                            mp.crop_minimap_rgb(im),
                                            heading_deg=info["heading_deg"],
                                        )
                                        portals_fr = (
                                            detect_minimap_portal_icons(im, seg_fr["walkable"])
                                            if (marker is not None and marker.get("has_portal_badge"))
                                            else []
                                        )
                                        fr = pick_frontier_heading(
                                            seg_fr["walkable"],
                                            seg_fr["dist_map"],
                                            tuple(seg_fr.get("seed_xy", mp.MM_CENTER)),
                                            target,
                                            nav_mem=nav_mem,
                                            portal_icons=portals_fr,
                                            has_portal_badge=bool(marker and marker.get("has_portal_badge")),
                                        )
                                    except Exception:
                                        fr = None
                                        portals_fr = []
                                    if fr is not None:
                                        desired_hdg = float(fr["heading_deg"])
                                        plan_note = f"frontier_hdg={desired_hdg:.1f}(sc={fr['score']:.2f})"
                                    elif portals_fr:
                                        px_p, py_p = portals_fr[0]["xy"]
                                        desired_hdg = (math.degrees(math.atan2(px_p - mp.MM_CENTER[0], -(py_p - mp.MM_CENTER[1]))) + 360.0) % 360.0
                                        plan_note = f"portal_hdg={desired_hdg:.1f}"
                                    elif use_screen_diamond:
                                        sd = detect_screen_quest_diamond(im)
                                        if sd.get("found"):
                                            prev_turn_err = None
                                            prev_desired_hdg = None
                                            sd_turn = _compute_screen_diamond_turn(sd["offset_x_norm"])
                                            if sd_turn != 0.0:
                                                nav_pc_bridge._turn_deg(cli, sd_turn, px_per_deg)
                                                freeze_turn_seen = True
                                            plan_note = f"no_frontier_sd(off={sd['offset_x_norm']:+.2f})"
                                        else:
                                            plan_note = "no_frontier_hold"
                                    else:
                                        plan_note = "no_frontier_hold"
                                step_turn = 0.0
                                if desired_hdg is not None:
                                    cur = info["camera_deg"] if info["camera_deg"] >= 0 and info["camera_snr"] >= 4.0 else info["heading_deg"]
                                    if cur >= 0:
                                        err = nav_pc_bridge._angle_diff_deg(cur, desired_hdg)
                                        step_turn, turn_scale = _compute_damped_turn(
                                            err, desired_hdg, prev_turn_err, prev_desired_hdg, turn_scale
                                        )
                                        prev_turn_err = err
                                        prev_desired_hdg = desired_hdg
                                        adapt_note = ""
                                        if step_turn != 0.0:
                                            nav_pc_bridge._turn_deg(cli, step_turn, px_per_deg)
                                            freeze_turn_seen = True
                                            if info["camera_deg"] >= 0 and info["camera_snr"] >= 4.0:
                                                px_per_deg, adapt_note = _verify_turn_overshoot(
                                                    cli, step_turn, info["camera_deg"], px_per_deg
                                                )
                                        turn_note = f" err={err:.1f} turn={step_turn:.1f} ts={turn_scale:.2f}{adapt_note}"
                                # Conservative near-range alignment assist when minimap is already inside deadband.
                                if (
                                    use_screen_diamond
                                    and step_turn == 0.0
                                    and target_dist is not None
                                    and target_dist <= SCREEN_DIAMOND_ASSIST_DIST_PX
                                ):
                                    sd = detect_screen_quest_diamond(im)
                                    if sd.get("found"):
                                        sd_nudge = _compute_screen_diamond_turn(
                                            sd["offset_x_norm"],
                                            gain=SCREEN_DIAMOND_ASSIST_GAIN,
                                            max_turn_deg=SCREEN_DIAMOND_ASSIST_MAX_TURN_DEG,
                                        )
                                        if sd_nudge != 0.0:
                                            nav_pc_bridge._turn_deg(cli, sd_nudge, px_per_deg)
                                            freeze_turn_seen = True
                                            adapt_note = ""
                                            if info["camera_deg"] >= 0 and info["camera_snr"] >= 4.0:
                                                px_per_deg, adapt_note = _verify_turn_overshoot(
                                                    cli, sd_nudge, info["camera_deg"], px_per_deg
                                                )
                                            plan_note = f"{plan_note}+sd_assist"
                                            turn_note = (
                                                f"{turn_note} sd_off={sd['offset_x_norm']:+.2f}"
                                                f" sd_turn={sd_nudge:.1f} sd_conf={sd['confidence']:.2f}{adapt_note}"
                                            )
                            elif use_screen_diamond:
                                sd = detect_screen_quest_diamond(im)
                                if sd.get("found"):
                                    prev_turn_err = None
                                    prev_desired_hdg = None
                                    sd_turn = _compute_screen_diamond_turn(sd["offset_x_norm"])
                                    adapt_note = ""
                                    if sd_turn != 0.0:
                                        nav_pc_bridge._turn_deg(cli, sd_turn, px_per_deg)
                                        freeze_turn_seen = True
                                        if info["camera_deg"] >= 0 and info["camera_snr"] >= 4.0:
                                            px_per_deg, adapt_note = _verify_turn_overshoot(
                                                cli, sd_turn, info["camera_deg"], px_per_deg
                                            )
                                    plan_note = (
                                        f"screen_diamond(off={sd['offset_x_norm']:+.2f},"
                                        f"conf={sd['confidence']:.2f})"
                                    )
                                    turn_note = f" sd_turn={sd_turn:.1f}{adapt_note}"
                            cur_cam_hdg = (
                                info["camera_deg"]
                                if info["camera_deg"] >= 0 and info["camera_snr"] >= 4.0
                                else info["heading_deg"]
                            )
                            last_active_hdg = desired_hdg if desired_hdg is not None else (cur_cam_hdg if cur_cam_hdg >= 0 else None)
                            if plan_note == "no_frontier_hold":
                                # Avoid blind wall-ramming when no navigable frontier exists.
                                time.sleep(0.15)
                                action_taken = f"nav_hold({plan_note})"
                                last_action = action_taken
                                cli.note(action_taken, state=state, reason=f"{mm_note} delta={delta:.2f} stall={stall_streak}{turn_note}")
                            elif use_legacy_blind_sprint:
                                cli.key_hold("w+shift", hold_ms=SPRINT_HOLD_MS, post_ms=150)
                                action_taken = f"nav_sprint({plan_note})"
                                last_action = action_taken
                                cli.note(action_taken, state=state, reason=f"{mm_note} delta={delta:.2f} stall={stall_streak}{turn_note}")
                            else:
                                in_f_cooldown = f_cooldown_steps > 0

                                def _sprint_f_check(cur_im: Image.Image) -> tuple[bool, str]:
                                    has_f_now, _ = obs_mod.detect_f_prompt(cur_im)
                                    if not has_f_now:
                                        return False, ""
                                    txt_now = obs_mod.ocr_f_prompt_text(cur_im) or ""
                                    blocked_now, _ = ui_coords.is_blocked_text(txt_now)
                                    if blocked_now:
                                        return True, txt_now
                                    if in_f_cooldown:
                                        # During F-loop cooldown, ignore safe repeatable prompts.
                                        return False, ""
                                    return True, txt_now

                                sprint_res = nav_pc_bridge._move_loop(
                                    cli,
                                    "w+shift",
                                    SPRINT_HOLD_MS,
                                    stop_on_f=True,
                                    stop_on_stall=True,
                                    stall_check_interval_ms=SPRINT_STALL_CHECK_MS,
                                    stall_min_px=SPRINT_STALL_MIN_PX,
                                    stall_patience=SPRINT_STALL_PATIENCE,
                                    f_check_fn=_sprint_f_check,
                                    motion_fn=_minimap_motion_px,
                                    is_blocked_f_fn=ui_coords.is_blocked_text,
                                    anchor_im=im,
                                )
                                stopped_tag = str(sprint_res.get("stopped") or "TIME_UP")
                                if stopped_tag == "F_BLOCKED":
                                    kw_b = str(sprint_res.get("blocked_keyword") or "")
                                    stop_reason = f"blocked-f-prompt:{kw_b}"
                                    cli.note("safety_stop", state=state, reason=stop_reason)
                                    break
                                if stopped_tag == "STALL_EARLY" and last_active_hdg is not None:
                                    nav_mem.record_blocked_heading(last_active_hdg, reason="stall_early")
                                    nav_mem.inject_obstacle(last_active_hdg)
                                if sprint_res.get("last_frame") is not None:
                                    prev_im = sprint_res["last_frame"]
                                stop_suffix = f",{stopped_tag.lower()}" if stopped_tag != "TIME_UP" else ""
                                action_taken = f"nav_sprint({plan_note}{stop_suffix})"
                                last_action = action_taken
                                cli.note(
                                    action_taken,
                                    state=state,
                                    reason=(
                                        f"{mm_note} delta={delta:.2f} stall={stall_streak}"
                                        f" batches={sprint_res.get('batches', 0)} stopped={stopped_tag}{turn_note}"
                                    ),
                                )

                elif state == "photo_success" and photo_close_attempts < 1:
                    photo_close_attempts += 1
                    cx, cy = info["photo"]["click_xy"]
                    cli.click_at(cx, cy, post_ms=700)
                    stall_streak = 0
                    action_taken = f"close_photo_popup({cx},{cy})"
                    last_action = action_taken
                    cli.note(
                        action_taken,
                        state=state,
                        reason=f"text={info['photo'].get('text', '')} score={info['photo'].get('score', 0.0)}",
                    )

                elif (
                    state == "phone_menu"
                    and phone_close_attempts < PHONE_CLOSE_MAX_ATTEMPTS
                    and (time.monotonic() - last_phone_close_at) >= PHONE_CLOSE_COOLDOWN_S
                ):
                    phone_close_attempts += 1
                    last_phone_close_at = time.monotonic()
                    cli.key_hold("esc", hold_ms=100, post_ms=700)
                    stall_streak = 0
                    action_taken = "close_phone_menu"
                    last_action = action_taken
                    matched = ",".join((info.get("phone") or {}).get("matched") or [])
                    cli.note(action_taken, state=state, reason=f"matched={matched}")

                elif state == "puzzle_ui":
                    pinfo = info.get("puzzle") or {}
                    label = str(pinfo.get("label") or "unknown")
                    stop_reason = f"needs-human-puzzle:{label}"
                    last_action = f"pause_puzzle({label})"
                    _snap("puzzle_needs_human")
                    try:
                        cli.note(
                            "needs_human_puzzle",
                            state=state,
                            reason=f"{stop_reason} matched={','.join(pinfo.get('matched') or [])}",
                        )
                    except Exception:
                        pass
                    write_agent_notify(
                        notify_file,
                        decision="auto_story paused: needs human",
                        reason=stop_reason,
                        extra={
                            "event": "needs_human_puzzle",
                            "label": label,
                            "matched": list(pinfo.get("matched") or []),
                            "steps_run": steps_run,
                        },
                    )
                    break

                else:
                    # ui_or_dialogue (also photo_success/phone_menu fallback after close attempt fails)
                    stuck_modal = state in ("photo_success", "phone_menu")
                    if delta < UI_STUCK_DELTA_MIN or stuck_modal:
                        ui_stuck += 1
                        _snap("ui_stuck")
                    else:
                        ui_stuck = 0
                    if ui_stuck >= MAX_UI_STUCK:
                        stop_reason = "ui-stuck-limit"
                        break
                    if ui_stuck >= 4:
                        cli.key_hold("esc", hold_ms=100, post_ms=500)
                        action_taken = "press_esc_unstick"
                    else:
                        cli.key_hold("f", hold_ms=100, post_ms=450)
                        action_taken = "press_f_advance"
                    last_action = action_taken
                    cli.note(action_taken, state=state, reason=f"delta={delta:.2f} ui_stuck={ui_stuck}")
            except pcb.PCBridgeError as exc:
                if not _is_foreground_error(exc):
                    raise
                recovered, waited_s = _wait_for_foreground(
                    cli,
                    max_wait_s=foreground_wait_s,
                    poll_s=FOREGROUND_WAIT_POLL_S,
                    deadline=deadline,
                    state_file=state_file,
                    step=step,
                    game_pid=game_pid,
                    allow_focus=not getattr(args, "no_focus", False),
                    initial_error=str(exc),
                )
                if not recovered:
                    stop_reason = f"foreground-timeout:{str(exc)[:160]}"
                    try:
                        cli.note("foreground_wait_timeout", state="waiting_foreground", reason=stop_reason)
                    except Exception:
                        pass
                    break
                try:
                    cli.note(
                        "foreground_recovered",
                        state="waiting_foreground",
                        reason=f"resumed after {waited_s:.1f}s",
                    )
                except Exception:
                    pass
                prev_im = None
                continue

            _emit({
                "kind": "step",
                "step": step,
                "state": state,
                "delta": round(delta, 2),
                "action": action_taken,
                "skip_clicks": skip_clicks,
                "stall_streak": stall_streak,
                "ui_stuck": ui_stuck,
            })
            write_story_state(state_file, state=state, step=step, action=action_taken, pid=game_pid)
            if args.interval_s > 0:
                time.sleep(float(args.interval_s))
    except KeyboardInterrupt:
        stop_reason = "interrupted:KeyboardInterrupt"
        raise
    except Exception as exc:
        stop_reason = f"exception:{type(exc).__name__}:{str(exc)[:200]}"
        try:
            save_stall_snapshot(prev_im, step=max(0, steps_run - 1), event="exception", out_dir=stall_dir, keep=stall_keep)
        except Exception:
            pass
        raise
    finally:
        if not args.dry_run:
            try:
                cli.neutral()
            except Exception:
                pass
        write_story_state(state_file, state="stopped", step=max(0, steps_run - 1), action=stop_reason, pid=game_pid)
        if stop_file is not None:
            try:
                write_stop_handoff(
                    stop_file,
                    reason=stop_reason,
                    last_state=last_state,
                    last_action=last_action,
                    steps_run=steps_run,
                    skip_clicks=skip_clicks,
                    recoveries=recoveries,
                    stall_streak=stall_streak,
                    ui_stuck=ui_stuck,
                    last_frame=prev_im,
                )
            except Exception:
                pass
        if started:
            try:
                cli.note("pc_auto_story stop", reason=stop_reason)
            except Exception:
                pass

    _emit({"kind": "stop", "reason": stop_reason, "skip_clicks": skip_clicks, "recoveries": recoveries})
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="PC child-session auto-story runner (pc_bridge + A* minimap planner)")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--max-steps", type=int, default=300)
    ap.add_argument("--max-minutes", type=float, default=30.0)
    ap.add_argument("--interval-s", type=float, default=0.1)
    ap.add_argument("--no-skip", action="store_true")
    ap.add_argument("--no-focus", action="store_true", help="Do not focus the game window on startup")
    ap.add_argument("--no-initial-map-goto", action="store_true", help="Skip one-time map quest-goto check when starting far from the objective")
    ap.add_argument("--no-screen-diamond", action="store_true", help="Disable screen-space yellow quest diamond fallback/assist steering")
    ap.add_argument("--legacy-blind-sprint", action="store_true", help="Fallback to legacy bare key_hold(w+shift, 800ms) instead of closed-loop sliced sprint")
    ap.add_argument("--legacy-nav-branch", action="store_true", help="Use the pre-Phase-1 inline world navigation branch instead of scripts/nav LocalNavController")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--stop-file",
        default=None,
        help="Override structured stop handoff JSON path (default: cache/pc_bridge/last_stop.json; skipped on --dry-run unless explicitly set)",
    )
    ap.add_argument(
        "--state-file",
        default=None,
        help="Override HUD story_state.json path (default: next to the stop file, i.e. cache/pc_bridge/story_state.json; not written on --dry-run)",
    )
    ap.add_argument(
        "--stall-dir",
        default=None,
        help="Override stall snapshot directory (default: cache/pc_bridge/stalls; not written on --dry-run)",
    )
    ap.add_argument(
        "--stall-keep",
        type=int,
        default=STALL_SNAPSHOT_KEEP,
        help="Rolling keep count for stall snapshots (default 100; oldest pruned beyond this)",
    )
    ap.add_argument(
        "--foreground-wait-s",
        type=float,
        default=FOREGROUND_WAIT_MAX_S,
        help="Max seconds to wait (without inputs) when the game loses foreground (default 180)",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    client = pcb.PCBridgeClient(host=args.host, port=args.port, caller="hsr-agent/pc_auto_story")
    return run_loop(args, client=client)


if __name__ == "__main__":
    raise SystemExit(main())
