"""Unified minimap & screen icon semantic detection (`scripts/nav/markers.py`).

Uses `MinimapFrame` caching so `mm_rgb`, `hsv`, and `gray` are computed at most
once per frame across quest marker, portal icon, chest, enemy, and motion stages.
"""
from __future__ import annotations

import math
from typing import Any

import cv2
import numpy as np
from PIL import Image

from .types import MM_CENTER, MM_INNER_RADIUS, MM_SIZE, MinimapFrame, NavMarker, crop_minimap_fast

QUEST_RIM_CLAMP_DIST_PX = 66.0
MINIMAP_CORR_MIN = 0.18

_MM_YY, _MM_XX = np.mgrid[:MM_SIZE, :MM_SIZE]
_MM_RR = np.hypot(_MM_XX - MM_CENTER[0], _MM_YY - MM_CENTER[1]).astype(np.float32)
_PORTAL_BRIDGE_KERNEL = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 1))
_NEAR_WALK_KERNEL = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (19, 19))
_RING_CACHE: tuple[np.ndarray, np.ndarray] | None = None
_GOLD_LOWER = np.array([15, 130, 170], dtype=np.uint8)
_GOLD_UPPER = np.array([32, 255, 255], dtype=np.uint8)
_RED_LOWER_1 = np.array([0, 140, 140], dtype=np.uint8)
_RED_UPPER_1 = np.array([10, 255, 255], dtype=np.uint8)
_RED_LOWER_2 = np.array([170, 140, 140], dtype=np.uint8)
_RED_UPPER_2 = np.array([180, 255, 255], dtype=np.uint8)


def _as_frame(frame_or_im: MinimapFrame | Image.Image | np.ndarray) -> MinimapFrame:
    if isinstance(frame_or_im, MinimapFrame):
        return frame_or_im
    if isinstance(frame_or_im, np.ndarray):
        return MinimapFrame.from_rgb(frame_or_im)
    return MinimapFrame.from_rgb(crop_minimap_fast(frame_or_im))


def max_run_lengths(mask: np.ndarray) -> tuple[int, int, int]:
    """Return `(max_h_run, max_v_run, best_right_v_run)` on a boolean 2D patch."""
    if mask.size == 0 or not np.any(mask):
        return 0, 0, 0
    h, w = mask.shape
    max_h = 0
    for y in range(h):
        run = 0
        row = mask[y]
        for x in range(w):
            if row[x]:
                run += 1
                if run > max_h:
                    max_h = run
            else:
                run = 0
    max_v = 0
    right_v = 0
    right_start = max(0, w - max(4, w // 3))
    for x in range(w):
        run = 0
        col_max = 0
        for y in range(h):
            if mask[y, x]:
                run += 1
                if run > col_max:
                    col_max = run
            else:
                run = 0
        if col_max > max_v:
            max_v = col_max
        if x >= right_start and col_max > right_v:
            right_v = col_max
    return max_h, max_v, right_v


def has_portal_badge_pattern(white_patch: np.ndarray) -> bool:
    """Conservatively detect a white `->|` exit badge (horizontal shaft + right vertical bar)."""
    if white_patch.size == 0:
        return False
    if int(white_patch.sum()) < 16:
        return False
    max_h, max_v, right_v = max_run_lengths(white_patch)
    return max_h >= 5 and max(max_v, right_v) >= 4 and right_v >= 4


def detect_portal_badge_around(
    hsv: np.ndarray,
    cx: int,
    cy: int,
    half_w: int,
    half_h: int,
) -> bool:
    """Check bright white `->|` badge adjacent to a golden quest diamond."""
    ih, iw = hsv.shape[:2]
    x1 = max(0, cx - max(8, half_w + 2))
    x2 = min(iw, cx + max(12, half_w + 6))
    y1 = max(0, cy - max(2, half_h // 2))
    y2 = min(ih, cy + max(12, half_h + 7))
    if x2 <= x1 or y2 <= y1:
        return False
    sub = hsv[y1:y2, x1:x2]
    white = (sub[:, :, 2] >= 200) & (sub[:, :, 1] <= 65)
    return has_portal_badge_pattern(white)


def classify_elevation_from_hsv(hsv: np.ndarray, cx: int, cy: int, half_h: int) -> str:
    """Classify bright white elevation chevron above/below an icon using cached HSV."""
    ih, iw = hsv.shape[:2]
    x1, x2 = max(0, cx - 5), min(iw, cx + 6)
    top_y1, top_y2 = max(0, cy - half_h - 6), max(0, cy - half_h)
    bot_y1, bot_y2 = min(ih, cy + half_h + 1), min(ih, cy + half_h + 7)
    top_cnt = 0
    if top_y2 > top_y1 and x2 > x1:
        sub = hsv[top_y1:top_y2, x1:x2]
        top_cnt = int(((sub[:, :, 2] >= 210) & (sub[:, :, 1] <= 55)).sum())
    bot_cnt = 0
    if bot_y2 > bot_y1 and x2 > x1:
        sub = hsv[bot_y1:bot_y2, x1:x2]
        bot_cnt = int(((sub[:, :, 2] >= 210) & (sub[:, :, 1] <= 55)).sum())
    if top_cnt >= 6 and top_cnt >= bot_cnt + 3:
        return "above"
    if bot_cnt >= 6 and bot_cnt >= top_cnt + 3:
        return "below"
    return "same"


def detect_minimap_quest_marker(
    frame_or_im: MinimapFrame | Image.Image | np.ndarray,
) -> dict[str, Any] | None:
    """Detect golden quest diamond on 200x200 minimap with structured semantics."""
    frame = _as_frame(frame_or_im)
    hsv = frame.hsv
    mask = cv2.inRange(hsv, _GOLD_LOWER, _GOLD_UPPER)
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
        dist = math.hypot(cx - MM_CENTER[0], cy - MM_CENTER[1])
        if dist < 10.0 or dist > 95.0:
            continue
        _, _, bw, bh = cv2.boundingRect(cnt)
        if best is None or area > best[0]:
            best = (area, cx, cy, dist, bw, bh)
    if best is None:
        return None
    area, cx, cy, dist, bw, bh = best
    cx_i, cy_i = int(round(cx)), int(round(cy))
    half_w = max(4, bw // 2)
    half_h = max(4, bh // 2)
    has_portal_badge = detect_portal_badge_around(hsv, cx_i, cy_i, half_w, half_h)
    elev_raw = classify_elevation_from_hsv(hsv, cx_i, cy_i, half_h)
    if elev_raw == "above":
        elevation = "up"
    elif elev_raw == "below" and not has_portal_badge:
        elevation = "down"
    else:
        elevation = "same"
    return {
        "xy": (cx_i, cy_i),
        "dist_px": round(dist, 2),
        "is_rim_clamped": bool(dist >= QUEST_RIM_CLAMP_DIST_PX),
        "elevation": elevation,
        "has_portal_badge": bool(has_portal_badge),
        "area": round(area, 1),
    }


def detect_minimap_quest_nav_marker(
    frame_or_im: MinimapFrame | Image.Image | np.ndarray,
) -> NavMarker | None:
    d = detect_minimap_quest_marker(frame_or_im)
    if d is None:
        return None
    return NavMarker(
        kind="quest",
        x=float(d["xy"][0]),
        y=float(d["xy"][1]),
        dist_px=float(d["dist_px"]),
        is_rim_clamped=bool(d["is_rim_clamped"]),
        elevation=d["elevation"],
        has_portal_badge=bool(d["has_portal_badge"]),
        confidence=1.0,
        area=float(d["area"]),
    )


def detect_minimap_portal_icons(
    frame_or_im: MinimapFrame | Image.Image | np.ndarray,
    walkable: np.ndarray,
) -> list[dict[str, Any]]:
    """Detect standalone white `->|` entrance/portal icons near the walkable region.

    Keeps conservative thresholds (`V>=210`, `S<=50`, `dark_px>=10`, `7<=bw<=22`,
    `6<=bh<=18`) validated on 100 real stall frames to reject bright fog/wall glare
    and vertical smears. Note that portal badges attached to the rim-clamped gold
    quest diamond are already reported by `detect_minimap_quest_marker`.
    """
    frame = _as_frame(frame_or_im)
    hsv = frame.hsv
    gray = frame.gray
    h, w = hsv.shape[:2]
    rr = _MM_RR if (h == MM_SIZE and w == MM_SIZE) else np.hypot(
        np.arange(w)[None, :] - MM_CENTER[0],
        np.arange(h)[:, None] - MM_CENTER[1],
    )
    white = (
        (rr >= 16.0)
        & (rr <= float(MM_INNER_RADIUS - 1))
        & (hsv[:, :, 2] >= 210)
        & (hsv[:, :, 1] <= 50)
    )
    if not np.any(white):
        return []
    joined = cv2.dilate(white.astype(np.uint8) * 255, _PORTAL_BRIDGE_KERNEL)
    num_l, _, stats, centroids = cv2.connectedComponentsWithStats(joined, connectivity=8)
    has_walk = walkable is not None and walkable.size > 0 and bool(np.any(walkable))
    near_walkable = (
        cv2.dilate(walkable.astype(np.uint8), _NEAR_WALK_KERNEL) > 0
        if has_walk
        else None
    )
    icons: list[dict[str, Any]] = []
    for lbl in range(1, num_l):
        x = int(stats[lbl, cv2.CC_STAT_LEFT])
        y = int(stats[lbl, cv2.CC_STAT_TOP])
        bw = int(stats[lbl, cv2.CC_STAT_WIDTH])
        bh = int(stats[lbl, cv2.CC_STAT_HEIGHT])
        if not (7 <= bw <= 22 and 6 <= bh <= 18):
            continue
        raw_patch = white[y : y + bh, x : x + bw]
        w_area = int(raw_patch.sum())
        if not (14 <= w_area <= 140):
            continue
        fill = w_area / float(max(1, bw * bh))
        if fill > 0.65:
            continue
        max_h, _, right_v = max_run_lengths(raw_patch)
        if not (max_h >= 4 and right_v >= 4):
            continue
        cx = int(round(centroids[lbl][0]))
        cy = int(round(centroids[lbl][1]))
        if not (0 <= cx < w and 0 <= cy < h):
            continue
        if near_walkable is not None and not bool(near_walkable[cy, cx]):
            continue
        x1, x2 = max(0, x - 2), min(w, x + bw + 2)
        y1, y2 = max(0, y - 2), min(h, y + bh + 2)
        dark_px = int((gray[y1:y2, x1:x2] < 95).sum())
        if dark_px < 10:
            continue
        dist_px = float(math.hypot(cx - MM_CENTER[0], cy - MM_CENTER[1]))
        conf = round(min(1.0, 0.45 + 0.04 * min(max_h, 8) + 0.04 * min(right_v, 8)), 3)
        icons.append(
            {
                "xy": (cx, cy),
                "dist_px": round(dist_px, 1),
                "area": w_area,
                "confidence": conf,
            }
        )
    icons.sort(key=lambda it: (-it["confidence"], it["dist_px"]))
    return icons


def detect_minimap_chests(
    frame_or_im: MinimapFrame | Image.Image | np.ndarray,
    walkable: np.ndarray,
) -> list[NavMarker]:
    """Reuse `minimap_planner.detect_chest_icons` and wrap as `NavMarker`."""
    import minimap_planner as mp  # type: ignore

    frame = _as_frame(frame_or_im)
    raw = mp.detect_chest_icons(frame.mm_rgb, walkable)
    out: list[NavMarker] = []
    for item in raw:
        xy = item.get("xy") or item.get("center") or (0, 0)
        elev_raw = str(item.get("elevation", "same"))
        if elev_raw == "above":
            elev = "up"
        elif elev_raw == "below":
            elev = "down"
        elif elev_raw in ("same", "up", "down"):
            elev = elev_raw
        else:
            elev = "unknown"
        dist_px = float(item.get("dist_px", math.hypot(xy[0] - MM_CENTER[0], xy[1] - MM_CENTER[1])))
        out.append(
            NavMarker(
                kind="chest",
                x=float(xy[0]),
                y=float(xy[1]),
                dist_px=dist_px,
                is_rim_clamped=dist_px >= QUEST_RIM_CLAMP_DIST_PX,
                elevation=elev,  # type: ignore[arg-type]
                confidence=float(item.get("confidence", item.get("score", 0.8))),
                area=float(item["area"]) if item.get("area") is not None else None,
            )
        )
    return out


def detect_minimap_enemies(
    frame_or_im: MinimapFrame | Image.Image | np.ndarray,
) -> list[NavMarker]:
    """Conservative detector for red enemy dots/triangles on the 200x200 minimap."""
    frame = _as_frame(frame_or_im)
    hsv = frame.hsv
    h, w = hsv.shape[:2]
    rr = _MM_RR if (h == MM_SIZE and w == MM_SIZE) else np.hypot(
        np.arange(w)[None, :] - MM_CENTER[0],
        np.arange(h)[:, None] - MM_CENTER[1],
    )
    red = cv2.inRange(hsv, _RED_LOWER_1, _RED_UPPER_1) | cv2.inRange(hsv, _RED_LOWER_2, _RED_UPPER_2)
    red = np.where((rr >= 14.0) & (rr <= float(MM_INNER_RADIUS - 2)), red, 0).astype(np.uint8)
    cnts, _ = cv2.findContours(red, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    out: list[NavMarker] = []
    for cnt in cnts:
        area = float(cv2.contourArea(cnt))
        if not (6.0 <= area <= 120.0):
            continue
        m = cv2.moments(cnt)
        if m["m00"] <= 0:
            continue
        cx = m["m10"] / m["m00"]
        cy = m["m01"] / m["m00"]
        dist = float(math.hypot(cx - MM_CENTER[0], cy - MM_CENTER[1]))
        out.append(
            NavMarker(
                kind="enemy",
                x=float(cx),
                y=float(cy),
                dist_px=round(dist, 2),
                confidence=round(min(0.9, 0.35 + area / 80.0), 3),
                area=round(area, 1),
            )
        )
    out.sort(key=lambda m: m.dist_px)
    return out


def detect_screen_quest_marker(
    im: Image.Image,
    *,
    ocr_distance: bool = False,
) -> dict[str, Any]:
    """Delegate to `pc_auto_story.detect_screen_quest_diamond` (Dice + inner ring).

    Lazily imported so `scripts/nav/markers.py` avoids import cycles.
    """
    import pc_auto_story as pas  # type: ignore

    res = dict(pas.detect_screen_quest_diamond(im, ocr_distance=ocr_distance))
    res.setdefault("has_portal_badge", False)
    return res


def _get_ring_mask_and_window() -> tuple[np.ndarray, np.ndarray]:
    global _RING_CACHE
    if _RING_CACHE is None:
        yy, xx = np.ogrid[:160, :160]
        r = np.hypot(xx - 80.0, yy - 80.0)
        mask = ((r >= 22.0) & (r <= 66.0)).astype(np.float32)
        win = cv2.createHanningWindow((160, 160), cv2.CV_32F)
        _RING_CACHE = (mask, win)
    return _RING_CACHE


def _gray_160(frame_or_im: MinimapFrame | Image.Image) -> np.ndarray:
    if isinstance(frame_or_im, MinimapFrame):
        return frame_or_im.motion_gray_160
    import observe as obs_mod  # type: ignore

    mx1, my1, mx2, my2 = obs_mod._scaled_roi(frame_or_im, "minimap_box", (28, 42, 348, 362))
    return np.asarray(
        frame_or_im.crop((mx1, my1, mx2, my2)).resize((160, 160), Image.BILINEAR).convert("L"),
        dtype=np.float32,
    )


def estimate_minimap_motion(
    frame_a: MinimapFrame | Image.Image | None,
    frame_b: MinimapFrame | Image.Image | None,
    *,
    corr_min: float = MINIMAP_CORR_MIN,
) -> tuple[float, float, float] | None:
    """Estimate `(dx, dy, response)` in 160x160 minimap px via ring-masked phase correlation.

    Uses direct single-step crop+resize when passed `PIL.Image` to avoid double
    resampling blur, and reuses `MinimapFrame.motion_gray_160` when cached.
    Returns `None` when unreadable or correlation is below `corr_min`.
    """
    if frame_a is None or frame_b is None:
        return None
    try:
        mask, win = _get_ring_mask_and_window()
        g0 = _gray_160(frame_a)
        g1 = _gray_160(frame_b)
        hp0 = (g0 - cv2.GaussianBlur(g0, (0, 0), 5.0)) * mask * win
        hp1 = (g1 - cv2.GaussianBlur(g1, (0, 0), 5.0)) * mask * win
        (dx, dy), response = cv2.phaseCorrelate(hp0, hp1)
        if not math.isfinite(response) or response < float(corr_min):
            return None
        return float(dx), float(dy), float(response)
    except Exception:
        return None
