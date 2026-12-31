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


def _turn_step(and_b, delta_deg: float, cal: dict[str, Any]) -> int:
    mag = int(cal.get("right_stick_magnitude", 32000))
    # Damped right-stick gain prevents overshooting/oscillation under scrcpy frame latency
    base_rate = float(cal.get("deg_per_sec_cw" if delta_deg >= 0 else "deg_per_sec_ccw") or cal.get("deg_per_sec") or 150.0)
    eff_rate = max(base_rate * 1.9, 290.0)
    gain = 0.68 if abs(delta_deg) > 40.0 else 0.58
    step = max(-165.0, min(165.0, delta_deg * gain))
    ms = max(60, min(420, int(round(abs(step) / eff_rate * 1000.0))))
    rx = mag if step >= 0 else -mag
    and_b.pad_stick(0, 0, rx, 0, ms)
    time.sleep(0.22)
    return ms


def run_auto_story(
    max_minutes: float = 15.0,
    allow_skip: bool = True,
    allow_combat_auto: bool = True,
    max_stall_rounds: int = 8,
    max_no_progress_rounds: int = 8,
    auto_next_quest: bool = True,
    max_quest_switches: int = 10,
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
                if not ui_coords.is_blocked_text(f_txt)[0]:
                    and_b.pad_btn("a", 150)
                    print(json.dumps({"step": step_num, "state": state, "action": "INTERACT_A", "f_text": f_txt}, ensure_ascii=False), flush=True)
                    time.sleep(0.9)
                    stuck_streak = 0
                    _reset_marker_tracking()
                    best_dist_px = None
                    no_progress_rounds = 0
                    continue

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
            target_deg = q["deg"]
            err = angle_diff_deg(cam, target_deg) if cam >= 0 else 0.0
            # Remember where/how the marker was last seen for the lost-marker recovery above.
            last_marker_deg = target_deg
            last_marker_dist_px = q["dist_px"]
            last_marker_aligned = abs(err) <= MARKER_ALIGNED_TOL_DEG

            if abs(err) > 18.0 and steer_streak < 4:
                steer_streak += 1
                and_b.pad_reset()
                turn_ms = _turn_step(and_b, err, cal)
                print(json.dumps({"step": step_num, "state": state, "action": "STEER", "src": src, "cam": round(cam, 1), "target": target_deg, "err": round(err, 1), "turn_ms": turn_ms, "streak": steer_streak}), flush=True)
                continue

            steer_streak = 0
            # Sprint toward the yellow quest marker for ~1.1s, then check motion
            run_ms = 750 if (q["dist_px"] is not None and q["dist_px"] < 26.0) else 1200
            and_b.pad_set(lx=0, ly=-l_mag, rx=0, ry=0, buttons=rb_mask)
            time.sleep(run_ms / 1000.0)
            and_b.pad_reset()

            im_after = and_b.capture_pil_image()
            _, iou_a = obs_mod.detect_minimap_heading(im_after)
            _, moved_px, possibly_stuck = obs_mod.compute_minimap_motion(im_after, iou_a)

            if possibly_stuck:
                stuck_streak += 1
                side = l_mag if (stuck_streak % 2 == 1) else -l_mag
                # Back off wall / air-wall and sidestep
                and_b.pad_stick(0, l_mag, 0, 0, 650)
                and_b.pad_stick(side, -l_mag // 2, 0, 0, 750)
                print(json.dumps({"step": step_num, "state": state, "action": "UNSTICK", "streak": stuck_streak, "moved_px": moved_px}), flush=True)
                if stuck_streak >= max_stall_rounds:
                    if auto_next_quest and quests_switched < max_quest_switches:
                        cur_title = _read_current_quest_title(im_after)
                        sw = _switch_to_next_quest(and_b, skipped_quests, cur_title)
                        print(json.dumps({"step": step_num, "state": state, "action": "SWITCH_QUEST_ON_STUCK", "prev": cur_title, **sw}, ensure_ascii=False), flush=True)
                        if not sw.get("ok"):
                            stop_reason = sw.get("reason", "ALL_QUESTS_EXHAUSTED")
                            last_im = im_after
                            break
                        quests_switched += 1
                        _reset_marker_tracking()
                        stuck_streak = 0
                        best_dist_px = None
                        no_progress_rounds = 0
                        continue
                    stop_reason = "STUCK_MAX_ROUNDS"
                    last_im = im_after
                    break
            else:
                stuck_streak = 0
                print(json.dumps({"step": step_num, "state": state, "action": "RUN", "run_ms": run_ms, "dist_px": q["dist_px"], "moved_px": moved_px, "src": src, "err": round(err, 1)}), flush=True)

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
    )


if __name__ == "__main__":
    raise SystemExit(main())
