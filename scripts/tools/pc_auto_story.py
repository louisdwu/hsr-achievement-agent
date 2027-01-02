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
from datetime import datetime
import io
import json
import math
import os
import pathlib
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
SKIP_SCORE_MIN = 0.55
CONFIRM_STRIP_MIN = 195.0
CONFIRM_TOP_MIN = 195.0
CONFIRM_TOP_STD_MAX = 25.0
WORLD_IOU_MIN = 0.35
PLAN_SNAP_RADIUS = 24
STALL_DELTA_MIN = 2.0
MINIMAP_CORR_MIN = 0.20
MINIMAP_MOVE_RESET_PX = 3.0
MINIMAP_BLIND_LIMIT = 6
PEEL_STALL_STREAK = 2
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

# Pure-geometric 34x26 Sobel template for HSR dialogue hollow `▷|` icon (1080p space).
_SKIP_TEMPLATE_CACHE: np.ndarray | None = None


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


def detect_minimap_gold_target(im: Image.Image) -> tuple[int, int] | None:
    """Locate the golden quest diamond inside the minimap in normalized 200x200 space."""
    mm_rgb = mp.crop_minimap_rgb(im)
    hsv = cv2.cvtColor(mm_rgb, cv2.COLOR_RGB2HSV)
    mask = cv2.inRange(hsv, np.array([15, 130, 170]), np.array([32, 255, 255]))
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best = None
    for cnt in cnts:
        area = float(cv2.contourArea(cnt))
        if not (12.0 <= area <= 450.0):
            continue
        m = cv2.moments(cnt)
        if m["m00"] <= 0:
            continue
        cx = m["m10"] / m["m00"]
        cy = m["m01"] / m["m00"]
        dist = math.hypot(cx - mp.MM_CENTER[0], cy - mp.MM_CENTER[1])
        if dist < 10.0 or dist > 95.0:
            continue
        if best is None or area > best[0]:
            best = (area, (int(round(cx)), int(round(cy))))
    return best[1] if best else None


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
        state = "photo_success" if photo["found"] else "ui_or_dialogue"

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


def _minimap_motion_px(im_a: Image.Image | None, im_b: Image.Image | None) -> tuple[float, float] | None:
    """Estimate player displacement in 160x160 minimap px via ring-masked phase correlation.

    Masks out both the fixed outer circular bezel and the centered player arrow so
    terrain translation is measured cleanly even when the full-frame delta is high
    from camera rotation. Returns ``(distance_px, response)`` or ``None`` if unreadable.
    """
    if im_a is None or im_b is None:
        return None
    try:
        mask, win = _get_minimap_ring_mask_and_window()
        crops = []
        for im in (im_a, im_b):
            mx1, my1, mx2, my2 = obs_mod._scaled_roi(im, "minimap_box", (28, 42, 348, 362))
            g = np.array(
                im.crop((mx1, my1, mx2, my2)).resize((160, 160), Image.BILINEAR).convert("L"),
                dtype=np.float32,
            )
            hp = g - cv2.GaussianBlur(g, (0, 0), 5.0)
            crops.append(hp * mask * win)
        (dx, dy), response = cv2.phaseCorrelate(crops[0], crops[1])
        if not math.isfinite(response) or response < MINIMAP_CORR_MIN:
            return None
        return float(math.hypot(dx, dy)), float(response)
    except Exception:
        return None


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

    _RETRYABLE = frozenset({"key_hold", "click_at", "mouse_rel", "drag", "scroll_at"})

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
    stall_keep = max(1, int(getattr(args, "stall_keep", STALL_SNAPSHOT_KEEP)))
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
            if state != "world":
                stall_anchor_im = None
                unmoved_blind_streak = 0
                peel_attempted_for_anchor = False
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

                    target = detect_minimap_gold_target(im)
                    target_dist = (
                        math.hypot(target[0] - mp.MM_CENTER[0], target[1] - mp.MM_CENTER[1])
                        if target is not None
                        else None
                    )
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
                        freeze_streak = 0
                        freeze_turn_seen = False
                        prev_turn_err = None
                        prev_desired_hdg = None
                        continue

                    if not initial_map_checked and target_dist is not None and target_dist < INITIAL_MAP_GOTO_DIST_PX:
                        initial_map_checked = True

                    mm_note = "mm=init"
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
                            moved_px, mm_resp = mm
                            unmoved_blind_streak = 0
                            freeze_streak = 0
                            # mm readable but terrain frozen in place still counts as
                            # "turned without the world changing" for the teleport-fail
                            # guard below; only real motion or a changed frame clears it.
                            if moved_px >= MINIMAP_MOVE_RESET_PX or delta >= STALL_DELTA_MIN:
                                freeze_turn_seen = False
                            if moved_px >= MINIMAP_MOVE_RESET_PX:
                                stall_anchor_im = im
                                stall_streak = 0
                                peel_attempted_for_anchor = False
                            else:
                                stall_streak += 1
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

                    if stall_streak >= MAX_STALL_STREAK:
                        if recoveries >= MAX_RECOVERIES:
                            stop_reason = "stall-limit"
                            break
                        recoveries += 1
                        stall_streak = 0
                        unmoved_blind_streak = 0
                        stall_anchor_im = None
                        peel_attempted_for_anchor = False
                        prev_turn_err = None
                        prev_desired_hdg = None
                        cli.note("recover_quest_goto", state=state, reason=f"stall attempt {recoveries}/{MAX_RECOVERIES} {mm_note}")
                        rec = tp.teleport_via_quest_goto(backend="pc_bridge", pc_client=cli)
                        if rec.get("ok"):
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
                            cli.key_hold("s", hold_ms=800, post_ms=150)
                            nav_pc_bridge._turn_deg(cli, 110.0 * peel_dir, px_per_deg)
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
                    else:
                        desired_hdg = None
                        plan_note = "no_target_forward"
                        if target is not None:
                            plan, _ = mp.plan_from_pil(im, target=target, snap_radius=PLAN_SNAP_RADIUS, render_diag=False)
                            segs = plan.get("segments") or []
                            if segs:
                                desired_hdg = float(segs[0]["heading_deg"])
                                plan_note = f"astar_hdg={desired_hdg:.1f}"
                            else:
                                ox = target[0] - mp.MM_CENTER[0]
                                oy = target[1] - mp.MM_CENTER[1]
                                desired_hdg = (math.degrees(math.atan2(ox, -oy)) + 360.0) % 360.0
                                plan_note = f"fallback_hdg={desired_hdg:.1f}"
                        turn_note = ""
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
                        cli.key_hold("w+shift", hold_ms=800, post_ms=150)
                        action_taken = f"nav_sprint({plan_note})"
                        last_action = action_taken
                        cli.note(action_taken, state=state, reason=f"{mm_note} delta={delta:.2f} stall={stall_streak}{turn_note}")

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

            else:
                # ui_or_dialogue (also photo_success fallback after close click fails)
                if delta < 1.2:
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
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    client = pcb.PCBridgeClient(host=args.host, port=args.port, caller="hsr-agent/pc_auto_story")
    return run_loop(args, client=client)


if __name__ == "__main__":
    raise SystemExit(main())
