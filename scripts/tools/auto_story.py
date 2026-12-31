#!/usr/bin/env python3
"""Fully local zero-LLM auto-story runner for Android (`android_scrcpy`).

⚠️ 仅限本地使用，不允许提交上游 PR（local-only; DO NOT include in upstream PRs）。

Loops autonomously through:
  1. OPEN_WORLD_NAV  : Tracks the yellow quest diamond on the minimap (0..360 deg),
                       steers camera with UHID right stick, sprints with left stick + RB,
                       auto-unsticks from walls/air-walls, and presses A on interact prompts.
  2. DIALOGUE        : Detects top-right `跳过` (+ confirm popup) and safe dialogue options,
                       advances lines with gamepad `A` (zero risk of clicking open-world UI).
  3. COMBAT          : Detects combat HUD; enables 2x speed & auto-battle if off and waits.
  4. SAFETY_STOP     : Never clicks hard-blocked redline words (claim/fuel/stellar jade/warp/salvage);
                       saves diagnostic frame and resets gamepad neutral on exit or hard stall.

Usage:
  HSR_BACKEND=android_scrcpy .venv/bin/python scripts/tools/auto_story.py
  HSR_BACKEND=android_scrcpy .venv/bin/python scripts/tools/auto_story.py --max-minutes 20 --no-skip
  HSR_BACKEND=android_scrcpy .venv/bin/python scripts/tools/auto_story.py --image cache/observe/latest.jpg --json
"""
from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import sys
import time
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent.parent
ROOT_DIR = SCRIPT_DIR.parent
for p in (str(SCRIPT_DIR), str(SCRIPT_DIR / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

import config_loader  # noqa: E402
import observe as obs_mod  # noqa: E402
import steer_probe  # noqa: E402
import ui_coords  # noqa: E402

try:
    import numpy as np
    from PIL import Image
except Exception:
    np = None
    Image = None

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

DEBUG_OUT = ROOT_DIR / "cache" / "android" / "auto_story_stop.jpg"
SKIP_LIST_PATH = ROOT_DIR / "cache" / "android" / "auto_story_skipped.json"
# Quest-list clipboard icon / close / skip taps in 1280x720 Android gamepad mode
QUEST_LIST_ICON_TAP = (28, 158)
QUEST_CLOSE_BTN_TAP = (1235, 42)
ICON_SKIP_TAP = (972, 48)
# Marker-loss recovery: never tap the quest tracker (opens the quest panel; A then teleports)
MARKER_NEAR_DIST_PX = 40.0
MARKER_ALIGNED_TOL_DEG = 25.0
MAX_MARKER_PROBES = 3
MARKER_PROBE_MS = 1000
MAX_MARKER_WAIT_FRAMES = 2
# Minimap edge-clamp band (~53-55px) while genuinely sprinting toward a far marker
EDGE_CLAMP_DIST_PX = 50.0
EDGE_CLAMP_MOVED_PX = 2.5
EDGE_CLAMP_ALIGNED_TOL_DEG = 20.0
# Consecutive interact prompts that do not resolve -> treat as "blocked by geometry"
MAX_INTERACT_STREAK = 3
# D: run the cross-floor check every N nav slices (opens the big map, compares
# the player's floor with the quest target floor).
CROSS_FLOOR_CHECK_ROUNDS = 20
# Camera bearing tolerance (deg) considered "aligned" after a closed-loop turn
STEER_TOL_DEG = 8.0
# How far (normalized minimap px) a clamped quest marker may be snapped onto the
# nearest walkable pixel.  Quest markers sit on the minimap rim most of the time,
# so a generous radius is required to obtain a route at all.
PLAN_SNAP_RADIUS = 24
# How far (screen px) the quest marker may drift on the minimap before the route
# is recomputed.  Planning costs CPU, so small marker jitter must not re-trigger it.
PLAN_REPLAN_MOVE_PX = 3.0
# Repeated NO_PATH while the quest marker sits pinned to the minimap rim (grey
# stair blocks make the goal unreachable, 2026-12-31 tower staircase): keep
# walking the last heading and re-plan only every NO_PATH_REPLAN_ROUNDS rounds.
NO_PATH_REPLAN_ROUNDS = 6
# A target heading that flips >90 deg against last round's heading is planning
# jitter (path candidates alternate between rounds, 2026-12-31 ±160 deg swings):
# keep the previous heading for up to HEADING_HOLD_ROUNDS rounds instead of
# whipping the camera around.
HEADING_HYSTERESIS_DEG = 90.0
HEADING_HOLD_ROUNDS = 2
# Repeat-recovery guard: a quest-goto teleport that succeeded <60 s ago with the
# player having moved <5 px since would only teleport to the same anchor again.
QGOTO_REPEAT_WINDOW_S = 60.0
QGOTO_REPEAT_MOVED_PX = 5.0
QUEST_HEADERS_IGNORE = (
    "开拓任务", "开拓续闻", "冒险任务", "同行任务", "日常任务", "任务列表",
    "全部任务", "已追踪", "追踪中", "已完成", "推荐", "任务",
)


def pick_next_quest_candidate(
    hits: list[dict[str, Any]],
    skipped: set[str],
    current_title: str = "",
) -> dict[str, Any] | None:
    """Filter OCR hits from the left quest list and return the next non-skipped quest item."""
    norm_skipped = {ui_coords.norm_text(s) for s in skipped if s}
    norm_cur = ui_coords.norm_text(current_title)
    for h in sorted(hits, key=lambda item: item["y"]):
        txt = str(h.get("text", "")).strip()
        nt = ui_coords.norm_text(txt)
        if len(nt) < 2:
            continue
        if any(txt == hdr or nt == ui_coords.norm_text(hdr) for hdr in QUEST_HEADERS_IGNORE):
            continue
        if ui_coords.is_blocked_text(txt)[0]:
            continue
        if norm_cur and (nt == norm_cur or ui_coords.text_match_score(txt, current_title) >= 0.78):
            continue
        if any(nt == sk or (len(sk) >= 3 and (sk in nt or nt in sk)) for sk in norm_skipped):
            continue
        return h
    return None


def _load_skip_list() -> set[str]:
    if not SKIP_LIST_PATH.exists():
        return set()
    try:
        data = json.loads(SKIP_LIST_PATH.read_text(encoding="utf-8"))
        return set(str(x) for x in data if str(x).strip()) if isinstance(data, list) else set()
    except Exception:
        return set()


def _save_skip_list(skipped: set[str]) -> None:
    try:
        SKIP_LIST_PATH.parent.mkdir(parents=True, exist_ok=True)
        SKIP_LIST_PATH.write_text(json.dumps(sorted(skipped), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass


def _read_current_quest_title(im) -> str:
    w, h = im.size
    hits = _find_ocr_hits(im, (int(w * 0.03), int(h * 0.24), int(w * 0.25), int(h * 0.36)))
    if not hits:
        return ""
    hits.sort(key=lambda x: x["y"])
    return hits[0]["text"]


def _switch_to_next_quest(and_b, skipped: set[str], current_title: str) -> dict[str, Any]:
    """Open the quest list panel, pick the next unseen quest, and track/teleport to it."""
    if current_title:
        skipped.add(current_title)
        _save_skip_list(skipped)

    and_b.pad_reset()
    and_b.tap(*QUEST_LIST_ICON_TAP)
    time.sleep(1.1)
    im = and_b.capture_pil_image()
    w, h = im.size

    list_hits = _find_ocr_hits(im, (int(w * 0.05), int(h * 0.16), int(w * 0.35), int(h * 0.88)))
    cand = pick_next_quest_candidate(list_hits, skipped, current_title=current_title)
    if cand is None:
        # Close quest panel cleanly before stopping
        and_b.tap(*QUEST_CLOSE_BTN_TAP)
        return {"ok": False, "reason": "ALL_QUESTS_EXHAUSTED", "candidates_seen": len(list_hits)}

    and_b.tap(cand["x"], cand["y"])
    time.sleep(0.6)
    im2 = and_b.capture_pil_image()

    # Check bottom-right action buttons (`追踪` / `传送` / `前往`)
    btn_hits = _find_ocr_hits(im2, (int(w * 0.62), int(h * 0.78), int(w * 0.98), int(h * 0.97)))
    action = "SELECTED_ONLY"
    for bh in btn_hits:
        t = bh["text"]
        if any(k in t for k in ("传送", "前往")) and not ui_coords.is_blocked_text(t, [t])[0]:
            and_b.tap(bh["x"], bh["y"])
            action = f"TELEPORT:{t}"
            time.sleep(5.5)
            return {"ok": True, "quest": cand["text"], "action": action}
    for bh in btn_hits:
        t = bh["text"]
        if "追踪" in t and "取消" not in t and not ui_coords.is_blocked_text(t, [t])[0]:
            and_b.tap(bh["x"], bh["y"])
            action = f"TRACK:{t}"
            time.sleep(0.8)
            break

    # Check if panel is still open; close it to return to open world
    im3 = and_b.capture_pil_image()
    _, iou3 = obs_mod.detect_minimap_heading(im3)
    if iou3 < 0.45:
        and_b.tap(*QUEST_CLOSE_BTN_TAP)
        time.sleep(0.7)
    return {"ok": True, "quest": cand["text"], "action": action}


def angle_diff_deg(current: float, target: float) -> float:
    """Shortest signed delta in [-180, +180] (positive = clockwise)."""
    return ((target - current + 540.0) % 360.0) - 180.0


def find_quest_marker_on_minimap(im) -> dict[str, Any]:
    """Detect the golden/yellow quest diamond/marker inside the minimap circle.

    Returns:
      {
        "found": bool,
        "deg": float | None,     # 0=N, 90=E, 180=S, 270=W
        "dist_px": float | None, # Distance from minimap center
        "px_count": int,
        "center": [cx, cy] | None,
      }
    """
    if np is None:
        return {"found": False, "deg": None, "dist_px": None, "px_count": 0, "center": None}

    mx1, my1, mx2, my2 = obs_mod._scaled_roi(im, "minimap_box", (28, 42, 348, 362))
    w, h = im.size
    mx1, my1 = max(0, mx1), max(0, my1)
    mx2, my2 = min(w, mx2), min(h, my2)
    if mx2 - mx1 < 20 or my2 - my1 < 20:
        return {"found": False, "deg": None, "dist_px": None, "px_count": 0, "center": None}

    patch = np.array(im.crop((mx1, my1, mx2, my2)).convert("RGB"), dtype=np.int16)
    cx = (mx2 - mx1) / 2.0
    cy = (my2 - my1) / 2.0
    radius = min(cx, cy) * 0.96
    yy, xx = np.mgrid[0 : patch.shape[0], 0 : patch.shape[1]]
    rr = np.hypot(xx - cx, yy - cy)

    r, g, b = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
    # Bright golden-yellow quest diamond (main/side story marker). Excludes pale cyan cone & white walls.
    yellow = (
        (r >= 200)
        & (g >= 170)
        & (b <= 130)
        & ((r - b) >= 85)
        & ((g - b) >= 55)
        & (rr >= 10.0)
        & (rr <= radius)
    )
    ys, xs = np.where(yellow)
    cnt = int(len(xs))
    if cnt < 6:
        return {"found": False, "deg": None, "dist_px": None, "px_count": cnt, "center": None}

    # Pick the largest/brightest local cluster via median (immune to stray 1-2 px glints)
    qx = float(np.median(xs))
    qy = float(np.median(ys))
    dx = qx - cx
    dy = qy - cy
    dist = round(float(math.hypot(dx, dy)), 1)
    deg = round((math.degrees(math.atan2(dx, -dy)) + 360.0) % 360.0, 1)
    return {
        "found": True,
        "deg": deg,
        "dist_px": dist,
        "px_count": cnt,
        "center": [round(mx1 + qx, 1), round(my1 + qy, 1)],
    }


def classify_state(im, allow_combat: bool = True) -> dict[str, Any]:
    """Classify current frame into OPEN_WORLD / COMBAT / UI_OR_DIALOGUE."""
    hdg, iou = obs_mod.detect_minimap_heading(im)
    if iou >= 0.30:
        cam, snr = obs_mod.detect_minimap_camera(im)
        has_f, f_ratio = obs_mod.detect_f_prompt(im)
        q = find_quest_marker_on_minimap(im)
        return {
            "state": "OPEN_WORLD",
            "heading_deg": hdg,
            "heading_iou": iou,
            "camera_deg": cam,
            "camera_snr": snr,
            "has_f_prompt": has_f,
            "f_ratio": f_ratio,
            "quest": q,
        }

    combat = None
    if allow_combat:
        combat = obs_mod.detect_combat_state(im, heading_iou=iou, ocr_sp=False)
        if combat and combat.get("in_combat"):
            return {"state": "COMBAT", "heading_iou": iou, "combat": combat}

    return {"state": "UI_OR_DIALOGUE", "heading_iou": iou, "combat": None}


def _find_ocr_hits(im, roi_xyxy: tuple[int, int, int, int]) -> list[dict[str, Any]]:
    x1, y1, x2, y2 = roi_xyxy
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(im.width, x2), min(im.height, y2)
    if x2 <= x1 + 4 or y2 <= y1 + 4:
        return []
    ocr = obs_mod._get_ocr()
    res, _ = ocr(np.array(im.crop((x1, y1, x2, y2))))
    hits = []
    for item in (res or []):
        if len(item) < 3:
            continue
        box, txt, sc = item[0], str(item[1]).strip(), float(item[2])
        if not txt or sc < 0.45:
            continue
        xs = [float(pt[0]) for pt in box]
        ys = [float(pt[1]) for pt in box]
        hits.append({
            "text": txt,
            "score": round(sc, 3),
            "x": int(round(x1 + sum(xs) / max(1, len(xs)))),
            "y": int(round(y1 + sum(ys) / max(1, len(ys)))),
        })
    return hits


def _safe_tap(and_b, x: int, y: int, text: str = "", explicit_kws: list[str] | None = None) -> bool:
    if text:
        blocked, _ = ui_coords.is_blocked_text(text, explicit_kws)
        if blocked:
            return False
    and_b.tap(x, y)
    return True


def is_minigame_2d(im) -> bool:
    """Detect 2D side-scrolling minigames (e.g. 「二次元JUMP!」) via OCR.

    Caller must ensure no minimap is visible (heading_iou < 0.30).
    """
    w, h = im.size
    tl_hits = _find_ocr_hits(im, (0, 0, int(w * 0.30), int(h * 0.12)))
    tl_text = "".join(x.get("text", "") for x in tl_hits)
    tl_upper = tl_text.upper()
    if "二次元JUMP" in tl_upper or ("二次元" in tl_text and "JUMP" in tl_upper):
        return True

    br_hits = _find_ocr_hits(im, (int(w * 0.72), int(h * 0.62), w, int(h * 0.92)))
    return any(("跳跃" in x.get("text", "")) or ("冲刺" in x.get("text", "")) for x in br_hits)


def _handle_ui_or_dialogue(im, and_b, allow_skip: bool = True) -> str:
    w, h = im.size
    # 0. Escape accidental Team Setup page (e.g. triggered by false-positive combat tap)
    bot_hits = _find_ocr_hits(im, (int(w * 0.55), int(h * 0.80), int(w * 0.98), int(h * 0.98)))
    if any("快速编队" in x["text"] or "已启用" in x["text"] for x in bot_hits):
        and_b.pad_btn("b", 200)
        time.sleep(0.7)
        return "ESCAPE_TEAM_SETUP"

    # 1. Skip handling (existing popup -> top-right text -> gamepad icon-only `>|`)
    if allow_skip:
        pop_hits = _find_ocr_hits(im, (int(w * 0.25), int(h * 0.20), int(w * 0.78), int(h * 0.78)))
        if any("是否跳过" in x["text"] for x in pop_hits):
            for mh in pop_hits:
                if "确认" in mh["text"] or "确定" in mh["text"]:
                    if not ui_coords.is_blocked_text(mh["text"], ["确认", "确定", "跳过"])[0]:
                        and_b.pad_btn("a", 200)
                        time.sleep(0.9)
                        return "SKIP_POPUP_CONFIRMED"

        top_hits = _find_ocr_hits(im, (int(w * 0.72), 0, w, int(h * 0.16)))
        for hit in top_hits:
            if "跳过" in hit["text"]:
                if _safe_tap(and_b, hit["x"], hit["y"], hit["text"], ["跳过"]):
                    time.sleep(0.55)
                    # Check confirmation popup center
                    im2 = and_b.capture_pil_image()
                    mid_hits = _find_ocr_hits(im2, (int(w * 0.25), int(h * 0.45), int(w * 0.85), int(h * 0.82)))
                    for mh in mid_hits:
                        if mh["text"] in ("确认", "跳过", "确定") or "确认" in mh["text"]:
                            if not ui_coords.is_blocked_text(mh["text"], ["确认", "确定", "跳过"])[0]:
                                and_b.pad_btn("a", 200)
                                time.sleep(0.9)
                                return "SKIP_CONFIRMED"
                    return "SKIP_TAPPED"

        # Gamepad-mode icon-only Skip button `>|` at (972, 48), guarded by `(A) 继续` in bottom-right
        br_hits = _find_ocr_hits(im, (int(w * 0.86), int(h * 0.90), w, h))
        if any("继续" in x["text"] for x in br_hits):
            and_b.tap(*ICON_SKIP_TAP)
            time.sleep(0.65)
            im2 = and_b.capture_pil_image()
            mid_hits = _find_ocr_hits(im2, (int(w * 0.25), int(h * 0.22), int(w * 0.78), int(h * 0.78)))
            if any("是否跳过" in mh["text"] for mh in mid_hits):
                for mh in mid_hits:
                    if "确认" in mh["text"] or "确定" in mh["text"]:
                        if not ui_coords.is_blocked_text(mh["text"], ["确认", "确定", "跳过"])[0]:
                            and_b.pad_btn("a", 200)
                            time.sleep(0.9)
                            return "ICON_SKIP_CONFIRMED"
            # Even if skip icon wasn't available for this line, advance safely
            and_b.pad_btn("a", 250)
            return "ICON_SKIP_FALLBACK_A"

    # 2. Dialogue choices on right-mid area (avoid bottom-left buttons)
    choice_hits = _find_ocr_hits(im, (int(w * 0.56), int(h * 0.36), int(w * 0.96), int(h * 0.78)))
    safe_choices = [
        c for c in choice_hits
        if len(c["text"]) >= 2 and not ui_coords.is_blocked_text(c["text"])[0]
        and not any(bad in c["text"] for bad in ("退出", "放弃", "取消", "返回", "重置"))
    ]
    if safe_choices and len(safe_choices) <= 5:
        # Tap bottom-most safe dialogue option? First option is usually safer for story continuity
        c0 = min(safe_choices, key=lambda c: c["y"])
        # Heuristic: skip tapping random UI labels if only 1 huge/button-like word matches `确认`
        if any(k in c0["text"] for k in ("确认", "确定", "继续", "开始")):
            _safe_tap(and_b, c0["x"], c0["y"], c0["text"], [c0["text"]])
            return f"TAP_CONFIRM:{c0['text']}"

    # 2.5 Guard against 2D side-scrolling minigames where A means Jump instead of Advance
    if is_minigame_2d(im):
        return "MINIGAME_2D"

    # 2.6 Close finished SMS/phone message threads with B (A does nothing here)
    sms_hits = _find_ocr_hits(im, (int(w * 0.56), int(h * 0.65), int(w * 0.96), int(h * 0.92)))
    if any("对话结束" in x.get("text", "") for x in sms_hits):
        and_b.pad_btn("b", 200)
        time.sleep(0.8)
        return "SMS_CLOSE_B"

    # 3. Default dialogue advance via gamepad A (safe on non-open-world screens)
    and_b.pad_btn("a", 250)
    return "PRESS_A"


def _handle_combat(combat: dict[str, Any], and_b) -> str:
    actions = []
    if not combat.get("auto_battle"):
        ax, ay = ui_coords.get_ui_point("combat_auto_battle", (1152, 35))
        and_b.tap(ax, ay)
        actions.append("AUTO_ON")
        time.sleep(0.2)
    if not combat.get("speed_2x"):
        sx, sy = ui_coords.get_ui_point("combat_speed_2x", (1090, 35))
        and_b.tap(sx, sy)
        actions.append("SPEED_2X")
    time.sleep(1.5)
    return "+".join(actions) if actions else "COMBAT_WAIT"


def _turn_step(and_b, delta_deg: float, cal: dict[str, Any], steer_mode: str = "right_stick") -> int:
    """Rotate the camera by `delta_deg` using the configured steering channel.

    `steer_mode`:
      * ``right_stick`` — historical damped right-stick controller (Windows / PC).
      * ``left_stick``  — left-stick horizontal push, the ONLY working turning channel
        on the ``android_scrcpy`` backend (right stick rx produces no camera rotation).
    """
    turn = steer_probe.compute_stick_turn(delta_deg, cal, steer_mode)
    if turn.axis == "none":
        return 0
    if turn.axis == "lx":
        # Left stick horizontal push: lx>0 => clockwise (world bearing grows), lx<0 => counter-clockwise.
        and_b.pad_stick(turn.magnitude, 0, 0, 0, turn.ms)
    else:
        and_b.pad_stick(0, 0, turn.magnitude, 0, turn.ms)
    time.sleep(0.22)
    return turn.ms


def _read_stable_camera(and_b, tries: int = 3, tol_deg: float = 15.0) -> tuple[float, float]:
    """Read the minimap camera cone until 2 consecutive frames agree within `tol_deg`.

    A single-frame read can jump when the cone is occluded (v47: 182→31→184 while
    turning), which made closed-loop steering circle forever.  Returns
    ``(camera_deg, snr)``; ``(-1.0, 0.0)`` when no stable pair is found.
    """

    def _once() -> tuple[float, float]:
        return obs_mod.detect_minimap_camera(and_b.capture_pil_image())

    try:
        return obs_mod.stable_minimap_camera(_once, tries=tries, tol_deg=tol_deg)
    except Exception:
        return -1.0, 0.0


def _steer_closed_loop(
    and_b,
    target_deg: float,
    cam_deg: float,
    cal: dict[str, Any],
    steer_mode: str,
    max_iters: int = 2,
) -> dict[str, Any]:
    """Turn the camera onto `target_deg`, re-reading the angle after every push.

    On the `android_scrcpy` backend the left-stick push turns the *character* and
    the camera only follows afterwards, so a single open-loop push is never
    accurate enough.  This helper therefore measures the residual error after each
    push and applies a corrective push until the camera is close enough (or the
    iteration budget runs out).
    """
    total_ms = 0
    cur = cam_deg
    iters = 0
    for iters in range(1, max(1, max_iters) + 1):
        err = angle_diff_deg(cur, target_deg) if cur >= 0 else 0.0
        if abs(err) <= STEER_TOL_DEG:
            break
        total_ms += _turn_step(and_b, err, cal, steer_mode)
        if steer_mode != steer_probe.STEER_MODE_LEFT:
            # Right stick has no camera lag on PC: one push is enough.
            break
        time.sleep(0.25)
        cam_read = _read_stable_camera(and_b)
        if cam_read[0] >= 0:
            cur = cam_read[0]
        else:
            # Camera cone unreadable (occluded): fall back to the player chevron.
            try:
                im = and_b.capture_pil_image()
                cur = obs_mod.detect_minimap_heading(im)[0]
            except Exception:
                break
    return {"turn_ms": total_ms, "iters": iters, "final_cam": cur}


def _plan_next_leg(im, marker: dict[str, Any]) -> dict[str, Any]:
    """Plan a walkable path from the player to the quest marker on the minimap.

    Returns a dict with:
      ``ok``       - whether a usable path was produced
      ``heading``  - world bearing (deg) of the first path segment to follow
      ``slice_ms`` - suggested sprint duration for that segment
      ``reason``   - why planning failed (for the fallback log)

    Planning failure must never abort a run: the caller falls back to the plain
    "dash straight at the marker" behaviour.
    """
    center = marker.get("center")
    if not center:
        return {"ok": False, "reason": "NO_MARKER_CENTER", "heading": None, "slice_ms": None}
    try:
        import minimap_planner as mp

        roi = mp.minimap_roi(im)
        nx, ny = mp.screen_px_to_normalized(center[0], center[1], roi)
        target = (int(round(nx)), int(round(ny)))
        # The quest marker is usually clamped to the minimap rim, i.e. outside
        # the walkable polygon -> snap generously so a route can still be found.
        res, _ = mp.plan_from_pil(im, label="auto_story", target=target, render_diag=False, snap_radius=PLAN_SNAP_RADIUS)
    except Exception as exc:  # planner must never take the run down
        return {"ok": False, "reason": f"PLAN_EXC:{exc}", "heading": None, "slice_ms": None}

    if not res.get("has_geometry", True):
        return {"ok": False, "reason": "NO_MINIMAP_GEOMETRY", "heading": None, "slice_ms": None}
    segs = res.get("segments") or []
    if not segs:
        return {"ok": False, "reason": "NO_PATH", "heading": None, "slice_ms": None}

    seg0 = segs[0]
    heading = float(seg0["heading_deg"])
    # Cap each sprint slice so we replan around corners instead of hugging walls.
    slice_ms = max(320, min(1350, int(seg0.get("est_sprint_ms") or 900)))
    return {
        "ok": True,
        "reason": "PLANNED",
        "heading": heading,
        "slice_ms": slice_ms,
        "segments": len(segs),
        "path_px_len": res.get("path_px_len"),
        "walkable_ratio": res.get("walkable_ratio"),
        "goal_xy": res.get("goal_xy"),
    }


def _reprobe_steer_mode(and_b, cal: dict[str, Any], current_mode: str) -> str:
    """Re-detect the steering channel after a teleport (scene/floor may have changed).

    If the calibration pins an explicit `steer_mode` we keep it; otherwise the
    right-stick effectiveness is re-measured and the left stick is used when the
    right stick turns out to be dead again.
    """
    explicit = str(cal.get("steer_mode") or "").strip().lower()
    if explicit in steer_probe.STEER_MODES:
        return explicit
    try:
        probe = steer_probe.probe_steer_mode(and_b)
    except Exception:
        return current_mode
    return steer_probe.resolve_steer_mode(cal, probe)


def _read_map_context(and_b) -> dict[str, Any]:
    """Read the current floor / submap from the big map (opens it if needed).

    Returns ``{"floor": str, "submap": str, "ok": bool}``.  Never raises: a failure
    just means "floor unknown" and the caller keeps the previous value.
    """
    out: dict[str, Any] = {"floor": "", "submap": "", "ok": False}
    try:
        import teleport as tp

        with tp.TeleportRunner(backend="android_scrcpy") as runner:
            hdr = runner.ensure_map_open()
            im = runner.grab_pil()
            out["submap"] = hdr.get("submap_guess") or ""
            out["floor"] = runner.detect_current_floor(im)
            out["ok"] = bool(out["floor"] or out["submap"])
    except Exception:
        return out
    return out


#: Last successful quest-goto recovery teleport (time + HUD frame).  A repeat
#: trigger <60 s later with the player barely moved since would only teleport to
#: the same anchor again (2026-12-31 LANDING_NOT_CONFIRMED loop), so the
#: recovery chain skips straight to the anchor escape hatch instead.
_QGOTO_LAST_OK: dict[str, Any] = {"ts": 0.0, "im": None}


def _note_quest_goto_success(and_b) -> None:
    """Remember the last successful quest-goto teleport (time + HUD frame)."""
    try:
        _QGOTO_LAST_OK["ts"] = time.time()
        _QGOTO_LAST_OK["im"] = and_b.capture_pil_image()
    except Exception:
        pass


def _skip_repeat_quest_goto(and_b) -> dict[str, Any] | None:
    """Return skip info when repeating quest-goto right now cannot move the player.

    Conditions: the last successful quest-goto happened <QGOTO_REPEAT_WINDOW_S s
    ago AND the player moved <QGOTO_REPEAT_MOVED_PX px since (HUD minimap phase
    correlation).  Returns ``{"age_s", "moved_px"}`` or None.  Never raises.
    """
    last = _QGOTO_LAST_OK
    if last.get("im") is None:
        return None
    age = time.time() - float(last.get("ts") or 0.0)
    if age > QGOTO_REPEAT_WINDOW_S:
        return None
    try:
        import teleport as tp

        moved = tp.hud_minimap_motion_px(last["im"], and_b.capture_pil_image())
        moved_f = float(moved) if moved is not None else None
    except Exception:
        return None
    if moved_f is not None and moved_f < QGOTO_REPEAT_MOVED_PX:
        return {"age_s": round(age, 1), "moved_px": round(moved_f, 1)}
    return None


def _recover_via_quest_goto(and_b, state: str, step_num: int) -> dict[str, Any]:
    """Teleport to the tracked quest via the map gold diamond (前往 flow).

    Cross-floor capable and independent of realm anchors: works on maps like
    悬锋城 where white/cyan anchor diamonds don't exist (v47 `NO_ANCHOR_CANDIDATES`
    root cause).  Never raises.
    """
    result: dict[str, Any] = {"ok": False, "reason": "UNKNOWN", "strategy": "quest_goto"}
    try:
        import teleport as tp

        res = tp.teleport_via_quest_goto(backend="android_scrcpy")
    except Exception as exc:
        res = {"ok": False, "reason": f"QUEST_GOTO_EXC:{exc}"}
    result["ok"] = bool(res.get("ok"))
    result["reason"] = res.get("reason") or ("OK" if result["ok"] else "QUEST_GOTO_FAILED")
    result["quest_xy"] = res.get("quest_xy")
    result["target_floor"] = res.get("target_floor")
    if result["ok"]:
        _note_quest_goto_success(and_b)
    print(json.dumps({
        "step": step_num,
        "state": state,
        "action": "RECOVER_TELEPORT" if result["ok"] else "RECOVER_FAILED",
        "strategy": "quest_goto",
        "quest_xy": result["quest_xy"],
        "floor": result["target_floor"],
        "reason": result["reason"],
    }, ensure_ascii=False), flush=True)
    return result


def _check_cross_floor(and_b, step_num: int) -> dict[str, Any]:
    """Open the big map and compare the player's floor with the quest target floor.

    Detection only (no elevator / floor-button state machine): on mismatch the
    caller runs the quest-goto teleport, which is inherently cross-floor capable.

    Returns ``{"ok", "floor", "target_floor", "mismatch", "reason"}``;
    ``target_floor`` is None when the quest panel shows no reliable floor token
    (``target_floor: null``).  Never raises.
    """
    out: dict[str, Any] = {"ok": False, "floor": "", "target_floor": None, "mismatch": False, "reason": ""}
    try:
        import teleport as tp

        with tp.TeleportRunner(backend="android_scrcpy") as runner:
            runner.ensure_map_open()
            im = runner.grab_pil()
            out["floor"] = runner.detect_current_floor(im)
            player = runner.detect_player_marker(runner.grab_bgr())
            dia = runner.find_gold_quest_diamond(im, player_xy=player)
            if not dia.get("found"):
                out["reason"] = "NO_GOLD_QUEST_DIAMOND"
            else:
                runner.click(dia["x"], dia["y"], post_ms=550)
                panel = runner.read_right_panel(runner.grab_pil())
                texts = list(panel.get("titles") or []) + list(panel.get("btn_texts") or [])
                out["target_floor"] = tp.parse_floor_from_texts(texts)
                out["ok"] = bool(out["floor"])
                out["mismatch"] = tp.floors_differ(out["floor"], out["target_floor"])
            if not out["mismatch"]:
                # Nothing to fix: close the map again (esc == gamepad B here).
                runner.key("esc", hold_ms=80, post_ms=600)
    except Exception as exc:
        out["reason"] = out["reason"] or f"EXC:{exc}"
    return out


def _recover_via_anchor(and_b, state: str, step_num: int) -> dict[str, Any]:
    """Stuck recovery: quest-goto teleport FIRST, then nearest realm anchor.

    Strategy chain (v48):
      1. ``teleport_via_quest_goto`` — map gold diamond → 前往 → 确认（cross-floor
         capable，大地图无界域锚点也能用）.
      2. ``teleport_to_nearest_anchor`` — historical white/cyan-diamond escape hatch.

    Rule (user, 2026-12-31): when stuck, teleport FIRST and retry, instead of
    grinding against the wall or turning in place.

    Never raises: a failed recovery is reported as ``{"ok": False, "attempts":
    [...]}`` so the caller can count attempts and eventually escalate.
    """
    result: dict[str, Any] = {
        "ok": False,
        "anchor": None,
        "reason": "UNKNOWN",
        "strategy": None,
        "attempts": [],
    }
    try:
        import teleport as tp
    except Exception as exc:
        result["reason"] = f"RECOVER_EXC:{exc}"
        print(json.dumps({"step": step_num, "state": state, "action": "RECOVER_FAILED", "reason": result["reason"]}, ensure_ascii=False), flush=True)
        return result

    # --- Step 1: quest-goto (cross-floor capable, quest-accurate) ---
    # Skip a repeat quest-goto that cannot move the player: the last successful
    # teleport happened <60 s ago and the player has barely moved since (<5 px),
    # so the same teleport would only hit the same anchor again (2026-12-31
    # LANDING_NOT_CONFIRMED).  Try the anchor escape hatch instead.
    skip = _skip_repeat_quest_goto(and_b)
    q_attempt: dict[str, Any] | None = None
    if skip:
        print(json.dumps({
            "step": step_num,
            "state": state,
            "action": "RECOVER_QGOTO_SKIP",
            "age_s": skip["age_s"],
            "moved_px": skip["moved_px"],
        }, ensure_ascii=False), flush=True)
    else:
        try:
            qres = tp.teleport_via_quest_goto(backend="android_scrcpy")
        except Exception as exc:
            qres = {"ok": False, "reason": f"QUEST_GOTO_EXC:{exc}"}
        q_attempt = {"strategy": "quest_goto", "ok": bool(qres.get("ok")), "reason": qres.get("reason") or ""}
        result["attempts"].append(q_attempt)
        if q_attempt["ok"]:
            _note_quest_goto_success(and_b)
            result.update(
                ok=True,
                strategy="quest_goto",
                quest_xy=qres.get("quest_xy"),
                target_floor=qres.get("target_floor"),
                floor=qres.get("target_floor"),
                reason="OK",
            )
            print(json.dumps({
                "step": step_num,
                "state": state,
                "action": "RECOVER_TELEPORT",
                "strategy": "quest_goto",
                "quest_xy": result["quest_xy"],
                "floor": result["floor"],
                "reason": "OK",
            }, ensure_ascii=False), flush=True)
            return result

    # --- Step 2: nearest realm anchor (historical path) ---
    try:
        res = tp.teleport_to_nearest_anchor(backend="android_scrcpy")
    except Exception as exc:
        res = {"ok": False, "reason": f"RECOVER_EXC:{exc}"}
    a_attempt = {"strategy": "anchor", "ok": bool(res.get("ok")), "reason": res.get("reason") or ""}
    result["attempts"].append(a_attempt)
    result["ok"] = a_attempt["ok"]
    result["anchor"] = res.get("anchor")
    result["floor"] = res.get("floor")
    result["submap"] = res.get("submap")
    result["strategy"] = "anchor" if a_attempt["ok"] else None
    result["reason"] = res.get("reason") or ("OK" if result["ok"] else "RECOVER_FAILED")
    print(json.dumps({
        "step": step_num,
        "state": state,
        "action": "RECOVER_TELEPORT" if result["ok"] else "RECOVER_FAILED",
        "strategy": result["strategy"],
        "anchor": result["anchor"],
        "floor": result["floor"],
        "submap": result.get("submap"),
        "quest_goto_reason": q_attempt["reason"] if q_attempt else "SKIPPED_RECENT_TELEPORT",
        "reason": result["reason"],
        "attempts": result["attempts"],
    }, ensure_ascii=False), flush=True)
    return result


def _handle_interact_prompt(and_b, im, f_text: str) -> str:
    """Press A on an interact prompt (调查 / 门 / 闸门).

    Android quirk: a long press can be swallowed by the game, and 150 ms is only
    reliable for plain world interactions.  Portrait-style prompts (调查 / 门 / 闸门)
    need 250-350 ms, so pick the hold time from the prompt text.
    """
    blocked, _ = ui_coords.is_blocked_text(f_text)
    if blocked:
        return "INTERACT_BLOCKED"
    hold = 300 if any(k in f_text for k in ("调查", "门", "闸门")) else 150
    and_b.pad_btn("a", hold)
    return f"INTERACT_A:{hold}"


def run_auto_story(
    max_minutes: float = 15.0,
    allow_skip: bool = True,
    allow_combat_auto: bool = True,
    max_stall_rounds: int = 8,
    max_no_progress_rounds: int = 8,
    auto_next_quest: bool = True,
    max_quest_switches: int = 10,
    steer_mode: str | None = None,
    max_recovery_attempts: int = 3,
    enable_planner: bool = True,
) -> int:

    if config_loader.get_backend() != "android_scrcpy":
        print(json.dumps({"ok": False, "error": "auto_story.py currently targets HSR_BACKEND=android_scrcpy"}, ensure_ascii=False))
        return 1

    from backends import android_scrcpy as and_b

    alive, st = and_b.is_daemon_alive()
    if not alive:
        print(json.dumps({"ok": False, "error": "android_scrcpy daemon not running", "status": st}, ensure_ascii=False))
        return 1

    cal = and_b.load_android_calibration()
    l_mag = int(cal.get("left_stick_magnitude", 32000))
    rb_mask = 1 << and_b.BUTTON_BITS["rb"]
    skipped_quests = _load_skip_list()

    # Steering channel: on this backend the right stick cannot rotate the camera at
    # all, so probe once and fall back to the left-stick horizontal push.
    probe_result = None
    if steer_mode is None:
        try:
            probe_result = steer_probe.probe_steer_mode(and_b)
        except Exception as exc:
            probe_result = {"right_stick_effective": False, "error": str(exc)}
    resolved_mode = steer_probe.resolve_steer_mode(cal, probe_result)
    if steer_mode is not None:
        resolved_mode = steer_mode

    t0 = time.time()
    deadline = t0 + max(0.5, max_minutes) * 60.0
    step_num = 0
    stuck_streak = 0
    no_marker_streak = 0
    steer_streak = 0
    combat_streak = 0
    best_dist_px: float | None = None
    no_progress_rounds: int = 0
    quests_switched = 0
    last_state = None
    last_im = None
    prev_ui_gray = None
    ui_static_streak = 0
    stop_reason = "MAX_TIME"
    last_marker_deg: float | None = None
    last_marker_dist_px: float | None = None
    last_marker_aligned = False
    marker_probe_streak = 0
    recovery_attempts = 0
    fused = False  # B: armed after a failed recovery — no key presses afterwards
    nav_rounds = 0  # nav slices since start; drives the cross-floor check cadence
    interact_streak = 0
    current_floor = ""
    current_submap = ""
    plan_cache: dict[str, Any] | None = None
    plan_cache_marker: tuple[float, float] | None = None
    last_nav_heading: float | None = None
    no_path_hold = 0
    heading_hold = 0

    def _note_recovery_failure() -> bool:
        """Record one failed recovery and arm the post-fuse key guard.

        Returns True when the retry cap is hit (caller must stop).
        """
        nonlocal recovery_attempts, fused, stop_reason
        recovery_attempts += 1
        fused = True  # B: from now on the main loop must not press any key
        if stop_reason == "MAX_TIME":
            stop_reason = "RECOVER_FAILED"  # provisional until cap / guard break
        return recovery_attempts >= max_recovery_attempts

    def _note_recovery_success() -> None:
        nonlocal recovery_attempts, fused, stop_reason
        recovery_attempts = 0
        fused = False
        if stop_reason == "RECOVER_FAILED":
            stop_reason = "MAX_TIME"

    def _reset_nav_trackers() -> None:
        nonlocal stuck_streak, best_dist_px, no_progress_rounds, steer_streak, plan_cache, plan_cache_marker
        nonlocal last_nav_heading, no_path_hold, heading_hold
        stuck_streak = 0
        best_dist_px = None
        no_progress_rounds = 0
        steer_streak = 0
        plan_cache = None
        plan_cache_marker = None
        last_nav_heading = None
        no_path_hold = 0
        heading_hold = 0
        _reset_marker_tracking()

    def _resync_after_teleport() -> None:
        """After a successful teleport: re-read floor/submap and re-probe steering."""
        nonlocal current_floor, current_submap, resolved_mode
        ctx = _read_map_context(and_b)
        if ctx.get("floor"):
            current_floor = ctx["floor"]
        if ctx.get("submap"):
            current_submap = ctx["submap"]
        resolved_mode = _reprobe_steer_mode(and_b, cal, resolved_mode)

    def _reset_motion_reference() -> None:
        """Reset the motion baseline — e.g. after the big map was opened and closed."""
        try:
            im_now = and_b.capture_pil_image()
            _, iou_now = obs_mod.detect_minimap_heading(im_now)
            obs_mod.compute_minimap_motion(im_now, iou_now, reset=True)
        except Exception:
            pass

    def _reset_marker_tracking() -> None:
        nonlocal no_marker_streak, marker_probe_streak
        nonlocal last_marker_deg, last_marker_dist_px, last_marker_aligned
        no_marker_streak = 0
        marker_probe_streak = 0
        last_marker_deg = None
        last_marker_dist_px = None
        last_marker_aligned = False

    print(json.dumps({
        "phase": "start",
        "max_minutes": max_minutes,
        "allow_skip": allow_skip,
        "allow_combat_auto": allow_combat_auto,
        "max_no_progress_rounds": max_no_progress_rounds,
        "auto_next_quest": auto_next_quest,
        "max_quest_switches": max_quest_switches,
        "skipped_loaded": len(skipped_quests),
        "steer_mode": resolved_mode,
        "steer_probe": probe_result,
        "enable_planner": enable_planner,
        "max_recovery_attempts": max_recovery_attempts,
    }), flush=True)


    try:
        while time.time() < deadline:
            step_num += 1
            im = and_b.capture_pil_image()
            last_im = im
            info = classify_state(im, allow_combat=allow_combat_auto)
            state = info["state"]

            if state == "COMBAT":
                combat_streak += 1
                steer_streak = 0
                if combat_streak < 2:
                    print(json.dumps({"step": step_num, "state": "COMBAT_DEBOUNCE", "streak": combat_streak}), flush=True)
                    time.sleep(0.5)
                    continue
                and_b.pad_reset()
                act = _handle_combat(info["combat"], and_b)
                stuck_streak = 0
                _reset_marker_tracking()
                best_dist_px = None
                no_progress_rounds = 0
                print(json.dumps({"step": step_num, "state": state, "action": act}), flush=True)
                last_state = state
                continue
            combat_streak = 0

            if state == "UI_OR_DIALOGUE":
                steer_streak = 0
                if fused:
                    # B (post-fuse key guard): after a failed recovery the "UI"
                    # frame is almost always the big map still open — PRESS_A there
                    # spins on the map (v47 steps 34-37). Stop immediately, touch
                    # nothing; handing over to needs_attention is the operator's job.
                    print(json.dumps({
                        "step": step_num,
                        "state": state,
                        "action": "POST_FUSE_KEY_GUARD",
                        "stop_reason": stop_reason,
                    }, ensure_ascii=False), flush=True)
                    last_im = im
                    last_state = state
                    break
                and_b.pad_reset()
                # Detect frozen non-open-world screens (menus where A does nothing, e.g. character/team page)
                gray = np.asarray(im.convert("L").resize((64, 36)), dtype=np.int16) if np is not None else None
                if gray is not None and prev_ui_gray is not None:
                    diff = float(np.abs(gray - prev_ui_gray).mean())
                    ui_static_streak = ui_static_streak + 1 if diff < 1.0 else 0
                else:
                    ui_static_streak = 0
                prev_ui_gray = gray
                if ui_static_streak >= 5:
                    and_b.pad_btn("b", 200)
                    time.sleep(0.6)
                    print(json.dumps({"step": step_num, "state": state, "action": "UI_STUCK_BACK", "streak": ui_static_streak}), flush=True)
                    ui_static_streak = 0
                    prev_ui_gray = None
                    stuck_streak = 0
                    _reset_marker_tracking()
                    best_dist_px = None
                    no_progress_rounds = 0
                    last_state = state
                    continue
                act = _handle_ui_or_dialogue(im, and_b, allow_skip=allow_skip)
                if act == "MINIGAME_2D":
                    and_b.pad_reset()
                    stop_reason = "MINIGAME_2D_NEED_VISION"
                    print(json.dumps({"step": step_num, "state": "MINIGAME_2D", "action": "STOP_NEED_VISION"}), flush=True)
                    last_state = "MINIGAME_2D"
                    break
                stuck_streak = 0
                _reset_marker_tracking()
                best_dist_px = None
                no_progress_rounds = 0
                print(json.dumps({"step": step_num, "state": state, "action": act}), flush=True)
                last_state = state
                time.sleep(0.45)
                continue

            ui_static_streak = 0
            prev_ui_gray = None

            # OPEN_WORLD
            if info["has_f_prompt"]:
                steer_streak = 0
                and_b.pad_reset()
                f_txt = obs_mod.ocr_f_prompt_text(im) or ""
                act = _handle_interact_prompt(and_b, im, f_txt)
                if act != "INTERACT_BLOCKED":
                    interact_streak += 1
                    print(json.dumps({"step": step_num, "state": state, "action": act, "f_text": f_txt, "streak": interact_streak}, ensure_ascii=False), flush=True)
                    time.sleep(0.9)
                    if interact_streak >= MAX_INTERACT_STREAK:
                        # The prompt does not go away: something is blocking us.
                        # Teleport back to an anchor instead of mashing A forever.
                        interact_streak = 0
                        rec = _recover_via_anchor(and_b, state, step_num)
                        if rec.get("ok"):
                            _note_recovery_success()
                            _reset_nav_trackers()
                            continue
                        if _note_recovery_failure():
                            stop_reason = "INTERACT_BLOCKED"
                            last_im = im
                            last_state = state
                            break
                    else:
                        stuck_streak = 0
                        _reset_marker_tracking()
                        best_dist_px = None
                        no_progress_rounds = 0
                        continue
                else:
                    interact_streak = 0

            q = info["quest"]
            if not q["found"]:
                steer_streak = 0
                no_marker_streak += 1
                and_b.pad_reset()
                # Occlusion near the target: last marker was close and we were facing it.
                near_aligned = (
                    last_marker_dist_px is not None
                    and last_marker_dist_px <= MARKER_NEAR_DIST_PX
                    and last_marker_aligned
                )
                if near_aligned and marker_probe_streak < MAX_MARKER_PROBES:
                    # Short RB sprint along the current heading to get past furniture.
                    # No screen tap: tapping the quest tracker opens the quest panel and
                    # a later PRESS_A would hit 前往 and teleport the character away.
                    marker_probe_streak += 1
                    and_b.pad_set(lx=0, ly=-l_mag, rx=0, ry=0, buttons=rb_mask)
                    time.sleep(MARKER_PROBE_MS / 1000.0)
                    and_b.pad_reset()
                    print(json.dumps({
                        "step": step_num,
                        "state": state,
                        "action": "NO_MARKER_DASH_PROBE",
                        "streak": no_marker_streak,
                        "probe": marker_probe_streak,
                        "run_ms": MARKER_PROBE_MS,
                        "last_dist_px": last_marker_dist_px,
                        "last_deg": last_marker_deg,
                    }), flush=True)
                    continue
                if not near_aligned and no_marker_streak <= MAX_MARKER_WAIT_FRAMES:
                    # Wait 1-2 frames for the quest icon to refresh, without any tap.
                    time.sleep(0.45)
                    print(json.dumps({"step": step_num, "state": state, "action": "WAIT_MARKER", "streak": no_marker_streak}), flush=True)
                    continue
                stop_reason = "NO_QUEST_MARKER"
                last_im = im
                last_state = state
                print(json.dumps({
                    "step": step_num,
                    "state": state,
                    "action": "NO_QUEST_MARKER_STOP",
                    "streak": no_marker_streak,
                    "probes": marker_probe_streak,
                }), flush=True)
                break

            _reset_marker_tracking()
            use_cam = info["camera_deg"] >= 0 and info.get("camera_snr", 0.0) >= 4.0
            cam = info["camera_deg"] if use_cam else info["heading_deg"]
            src = "cam" if use_cam else "hdg"

            # D: cross-floor awareness — every ~20 nav rounds, compare the player's
            # floor with the quest target floor; quest-goto-teleport on mismatch.
            nav_rounds += 1
            if nav_rounds % CROSS_FLOOR_CHECK_ROUNDS == 0 and not fused:
                cf = _check_cross_floor(and_b, step_num)
                if cf.get("floor"):
                    current_floor = cf["floor"]
                print(json.dumps({
                    "step": step_num,
                    "state": state,
                    "action": "CROSS_FLOOR_CHECK",
                    "floor": cf.get("floor") or "",
                    "target_floor": cf.get("target_floor"),
                    "mismatch": bool(cf.get("mismatch")),
                    "reason": cf.get("reason") or "",
                }, ensure_ascii=False), flush=True)
                if cf.get("mismatch"):
                    rec = _recover_via_quest_goto(and_b, state, step_num)
                    if rec.get("ok"):
                        _note_recovery_success()
                        _reset_nav_trackers()
                        last_state = state
                        _resync_after_teleport()
                        continue
                    if _note_recovery_failure():
                        stop_reason = "CROSS_FLOOR_TELEPORT_FAILED"
                        last_im = im
                        last_state = state
                        break
                    # Below cap: keep navigating; the fused UI guard will stop us
                    # if the failed flow left the map open.
                else:
                    # Reference frame may now be a map screenshot: reset baseline.
                    _reset_motion_reference()

            # Plan a walkable route on the minimap instead of dashing straight at the
            # marker.  Complex maps (Amphoreus multi-floor interiors) need the detour.
            # Planning costs ~50-150 ms of CPU, so the result is cached and only
            # recomputed when the marker has actually moved (or after a sprint,
            # which invalidates the cache).
            plan = None
            hold_heading = False
            if enable_planner:
                center = q.get("center")
                marker_key = (float(center[0]), float(center[1])) if center else None
                stale = (
                    marker_key is None
                    or plan_cache is None
                    or plan_cache_marker is None
                    or math.hypot(
                        marker_key[0] - plan_cache_marker[0],
                        marker_key[1] - plan_cache_marker[1],
                    ) > PLAN_REPLAN_MOVE_PX
                )
                if no_path_hold > 0 and last_nav_heading is not None:
                    # Edge-clamped target (repeated NO_PATH, 2026-12-31 rim
                    # diamond over grey stair blocks): keep walking the last
                    # heading and re-plan at a low rate instead of every round.
                    no_path_hold -= 1
                    hold_heading = True
                elif stale:
                    plan = _plan_next_leg(im, q)
                    plan_cache = plan
                    plan_cache_marker = marker_key
                    if (
                        not plan.get("ok")
                        and plan.get("reason") == "NO_PATH"
                        and last_nav_heading is not None
                    ):
                        no_path_hold = NO_PATH_REPLAN_ROUNDS - 1
                        hold_heading = True
                else:
                    plan = plan_cache

            if plan and plan.get("ok"):
                target_deg = float(plan["heading"])
                run_ms = int(plan["slice_ms"])
                nav_src = "plan"
            elif hold_heading:
                # Hold the previous heading: the target is clamped on the rim
                # and no route exists right now (NO_PATH).
                target_deg = float(last_nav_heading)
                run_ms = 900
                nav_src = "plan"
                print(json.dumps({
                    "step": step_num,
                    "state": state,
                    "action": "NO_PATH_HOLD",
                    "heading": target_deg,
                    "hold_rounds": no_path_hold + 1,
                }), flush=True)
            else:
                # Planner unavailable / no geometry -> fall back to the plain
                # "walk straight at the marker" behaviour (never abort the run).
                target_deg = q["deg"]
                run_ms = 750 if (q["dist_px"] is not None and q["dist_px"] < 26.0) else 1200
                nav_src = "direct"
                if enable_planner and plan is not None and plan.get("reason") != "PLANNED":
                    print(json.dumps({
                        "step": step_num,
                        "state": state,
                        "action": "PLAN_FALLBACK",
                        "reason": plan.get("reason"),
                    }), flush=True)

            # Heading hysteresis: a target that flips >90 deg against last
            # round's heading is planning jitter (path candidates alternate /
            # rim marker swings, 2026-12-31 ±160 deg per-round flips) — keep
            # the old heading for a couple of rounds instead of reversing.
            if (
                heading_hold > 0
                and last_nav_heading is not None
                and abs(angle_diff_deg(target_deg, last_nav_heading)) > HEADING_HYSTERESIS_DEG
            ):
                print(json.dumps({
                    "step": step_num,
                    "state": state,
                    "action": "HEADING_HOLD",
                    "kept": last_nav_heading,
                    "rejected": target_deg,
                    "remaining": heading_hold - 1,
                }), flush=True)
                target_deg = float(last_nav_heading)
                heading_hold -= 1
            else:
                heading_hold = HEADING_HOLD_ROUNDS

            err = angle_diff_deg(cam, target_deg) if cam >= 0 else 0.0
            # Remember where/how the marker was last seen for the lost-marker recovery above.
            last_marker_deg = target_deg
            last_marker_dist_px = q["dist_px"]
            last_marker_aligned = abs(err) <= MARKER_ALIGNED_TOL_DEG
            last_nav_heading = target_deg

            if abs(err) > 18.0 and steer_streak < 4:
                steer_streak += 1
                and_b.pad_reset()
                if resolved_mode == steer_probe.STEER_MODE_LEFT:
                    # Closed loop: the camera lags the character on this backend,
                    # so push, re-measure and correct.
                    sl = _steer_closed_loop(and_b, target_deg, cam, cal, resolved_mode)
                    turn_ms = sl["turn_ms"]
                    cam_after = sl["final_cam"]
                else:
                    turn_ms = _turn_step(and_b, err, cal, resolved_mode)
                    cam_after = cam
                print(json.dumps({"step": step_num, "state": state, "action": "STEER", "src": src, "nav": nav_src, "cam": round(cam, 1), "target": target_deg, "err": round(err, 1), "turn_ms": turn_ms, "streak": steer_streak, "steer_mode": resolved_mode, "cam_after": round(cam_after, 1) if cam_after >= 0 else None}), flush=True)
                continue

            steer_streak = 0
            # Sprint along the planned leg (or straight at the marker) for one slice,
            # then re-plan from the fresh frame.
            and_b.pad_set(lx=0, ly=-l_mag, rx=0, ry=0, buttons=rb_mask)
            time.sleep(run_ms / 1000.0)
            and_b.pad_reset()

            im_after = and_b.capture_pil_image()
            _, iou_a = obs_mod.detect_minimap_heading(im_after)
            _, moved_px, possibly_stuck = obs_mod.compute_minimap_motion(im_after, iou_a)
            # The player moved: the old route is stale, force a re-plan next round.
            plan_cache = None
            plan_cache_marker = None

            if possibly_stuck:
                stuck_streak += 1
                side = l_mag if (stuck_streak % 2 == 1) else -l_mag
                # Back off wall / air-wall and sidestep
                and_b.pad_stick(0, l_mag, 0, 0, 650)
                and_b.pad_stick(side, -l_mag // 2, 0, 0, 750)
                print(json.dumps({"step": step_num, "state": state, "action": "UNSTICK", "streak": stuck_streak, "moved_px": moved_px}), flush=True)
                if stuck_streak >= max_stall_rounds:
                    # Stuck: quest-goto / anchor teleport FIRST, retry from there
                    # instead of stopping the whole run.
                    rec = _recover_via_anchor(and_b, state, step_num)
                    if rec.get("ok"):
                        _note_recovery_success()
                        _reset_nav_trackers()
                        last_im = im_after
                        last_state = state
                        # Teleporting can change the floor / scene: re-read the map
                        # context and re-probe the steering mode.
                        _resync_after_teleport()
                        continue
                    if _note_recovery_failure():
                        stop_reason = "RECOVERY_EXHAUSTED"
                        last_im = im_after
                        break
            else:
                stuck_streak = 0
                print(json.dumps({"step": step_num, "state": state, "action": "RUN", "run_ms": run_ms, "nav": nav_src, "dist_px": q["dist_px"], "moved_px": moved_px, "src": src, "err": round(err, 1), "floor": current_floor, "submap": current_submap}), flush=True)

            dist_px = q["dist_px"]
            if dist_px is not None:
                if (
                    dist_px >= EDGE_CLAMP_DIST_PX
                    and moved_px is not None and moved_px >= EDGE_CLAMP_MOVED_PX
                    and abs(err) <= EDGE_CLAMP_ALIGNED_TOL_DEG
                ):
                    # Marker is clamped at the minimap edge while we are genuinely
                    # sprinting along it: normal long-distance travel, not a wall loop.
                    no_progress_rounds = 0
                elif best_dist_px is None or dist_px < best_dist_px - 4.0:
                    best_dist_px = dist_px
                    no_progress_rounds = 0
                else:
                    no_progress_rounds += 1
                    if max_no_progress_rounds > 0 and no_progress_rounds >= max_no_progress_rounds:
                        and_b.pad_reset()
                        print(json.dumps({
                            "step": step_num,
                            "state": "OPEN_WORLD",
                            "action": "NO_PROGRESS_WALL_LOOP",
                            "best_dist_px": best_dist_px,
                            "dist_px": dist_px,
                            "rounds": no_progress_rounds,
                        }), flush=True)
                        # No progress against the wall: recover via teleport, then retry.
                        rec = _recover_via_anchor(and_b, state, step_num)
                        if rec.get("ok"):
                            _note_recovery_success()
                            _reset_nav_trackers()
                            last_im = im_after
                            last_state = state
                            # Teleporting can change the floor / scene: re-read the
                            # map context and re-probe the steering mode.
                            _resync_after_teleport()
                            continue
                        if _note_recovery_failure():
                            stop_reason = "NO_PROGRESS_WALL_LOOP"
                            last_im = im_after
                            last_state = state
                            break
            last_state = state

    except KeyboardInterrupt:
        stop_reason = "USER_INTERRUPT"
    finally:
        try:
            and_b.pad_reset()
        except Exception:
            pass
        if last_im is not None and stop_reason != "MAX_TIME":
            try:
                DEBUG_OUT.parent.mkdir(parents=True, exist_ok=True)
                last_im.save(str(DEBUG_OUT), "JPEG", quality=80)
            except Exception:
                pass

    elapsed_s = round(time.time() - t0, 1)
    print(json.dumps({
        "ok": stop_reason in ("MAX_TIME", "USER_INTERRUPT"),
        "stop_reason": stop_reason,
        "steps": step_num,
        "elapsed_s": elapsed_s,
        "last_state": last_state,
        "debug_image": str(DEBUG_OUT) if DEBUG_OUT.exists() and stop_reason != "MAX_TIME" else None,
    }, ensure_ascii=False))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Fully automatic local story runner (yellow marker + dialogue + combat).")
    parser.add_argument("--image", default="", help="Offline test on an existing screenshot (prints JSON state)")
    parser.add_argument("--json", action="store_true", help="JSON output flag for offline check")
    parser.add_argument("--max-minutes", type=float, default=15.0, help="Max autonomous runtime in minutes")
    parser.add_argument("--no-skip", action="store_true", help="Do not tap top-right Skip button")
    parser.add_argument("--no-combat-auto", action="store_true", help="Do not auto-enable combat auto-battle/2x")
    parser.add_argument("--max-stall-rounds", type=int, default=8, help="Stop or switch quest after N consecutive stuck recoveries")
    parser.add_argument("--max-no-progress-rounds", type=int, default=8, help="Stop after N OPEN_WORLD RUN/UNSTICK rounds without quest dist_px shrinking by >4px (0 disables)")
    parser.add_argument("--no-next-quest", action="store_true", help="Do not auto-switch to the next quest when current finishes or stalls")
    parser.add_argument("--max-quest-switches", type=int, default=10, help="Max automatic quest switches per run")
    parser.add_argument("--steer-mode", default=None, choices=["right_stick", "left_stick"],
                        help="Force the steering channel (default: probe once, then auto-select)")
    parser.add_argument("--no-planner", action="store_true",
                        help="Disable minimap A* path planning (fall back to straight-line dashes)")
    parser.add_argument("--max-recovery-attempts", type=int, default=3,
                        help="Max consecutive failed teleport recoveries before stopping (needs_attention)")
    args = parser.parse_args()

    if args.image:
        im = Image.open(args.image).convert("RGB")
        print(json.dumps(classify_state(im, allow_combat=(not args.no_combat_auto)), ensure_ascii=False))
        return 0

    return run_auto_story(
        max_minutes=args.max_minutes,
        allow_skip=(not args.no_skip),
        allow_combat_auto=(not args.no_combat_auto),
        max_stall_rounds=args.max_stall_rounds,
        max_no_progress_rounds=args.max_no_progress_rounds,
        auto_next_quest=(not args.no_next_quest),
        max_quest_switches=args.max_quest_switches,
        steer_mode=args.steer_mode,
        max_recovery_attempts=args.max_recovery_attempts,
        enable_planner=(not args.no_planner),
    )


if __name__ == "__main__":
    raise SystemExit(main())
