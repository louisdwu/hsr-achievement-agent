"""Fast pure-CPU local planner, LoS smoothing, Pure Pursuit, frontier BFS & heading filter."""
from __future__ import annotations

import collections
import heapq
import math
from typing import Any, Callable

import cv2
import numpy as np

from .costmap import LocalCostmap
from .types import MM_CENTER, NavGoal, PathPlan, PlannerConfig, Waypoint

_SQRT2 = 1.41421356
_NEIGHBORS_8 = (
    (1, 0, 1.0),
    (-1, 0, 1.0),
    (0, 1, 1.0),
    (0, -1, 1.0),
    (1, 1, _SQRT2),
    (1, -1, _SQRT2),
    (-1, 1, _SQRT2),
    (-1, -1, _SQRT2),
)


def angle_diff_deg(current: float, target: float) -> float:
    return ((float(target) - float(current) + 540.0) % 360.0) - 180.0


def heading_deg_between(p1: tuple[float, float], p2: tuple[float, float]) -> float:
    dx = float(p2[0]) - float(p1[0])
    dy = float(p2[1]) - float(p1[1])
    return (math.degrees(math.atan2(dx, -dy)) + 360.0) % 360.0


class HeadingFilter:
    """Command-predicted dual-source (`camera` + `heading`) angle filter.

    Maintains `prior = prev_angle + commanded_delta`. Rejects single-frame jumps
    larger than `jump_thresh_deg` when `camera_snr < snr_override`, eliminating
    `182 -> 31 -> 184` flickers.
    """

    def __init__(
        self,
        *,
        jump_thresh_deg: float = 55.0,
        snr_override: float = 6.5,
        cam_snr_min: float = 4.0,
        max_rejects: int = 3,
    ) -> None:
        self.jump_thresh_deg = float(jump_thresh_deg)
        self.snr_override = float(snr_override)
        self.cam_snr_min = float(cam_snr_min)
        self.max_rejects = int(max_rejects)
        self.angle_deg: float = -1.0
        self.source: str = "none"
        self.confidence: float = 0.0
        self.last_cmd_delta: float = 0.0
        self._reject_streak: int = 0

    def reset(self) -> None:
        self.angle_deg = -1.0
        self.source = "none"
        self.confidence = 0.0
        self.last_cmd_delta = 0.0
        self._reject_streak = 0

    def predict(self, delta_deg: float) -> None:
        self.last_cmd_delta = float(delta_deg)
        if self.angle_deg >= 0.0:
            self.angle_deg = (self.angle_deg + float(delta_deg)) % 360.0

    def update(
        self,
        *,
        heading_deg: float = -1.0,
        heading_iou: float = 0.0,
        camera_deg: float = -1.0,
        camera_snr: float = 0.0,
    ) -> tuple[float, str, float]:
        use_cam = camera_deg >= 0.0 and camera_snr >= self.cam_snr_min
        if use_cam:
            obs = float(camera_deg) % 360.0
            src = "camera"
            conf = min(1.0, float(camera_snr) / 8.0)
        elif heading_deg >= 0.0 and heading_iou >= 0.40:
            obs = float(heading_deg) % 360.0
            src = "heading"
            conf = min(0.85, float(heading_iou))
        else:
            self.last_cmd_delta = 0.0
            return self.angle_deg, ("hold" if self.angle_deg >= 0.0 else "none"), self.confidence * 0.85

        if self.angle_deg >= 0.0:
            err = abs(angle_diff_deg(self.angle_deg, obs))
            high_trust = (use_cam and camera_snr >= self.snr_override)
            if err > self.jump_thresh_deg and not high_trust and self._reject_streak < self.max_rejects:
                self._reject_streak += 1
                self.last_cmd_delta = 0.0
                return self.angle_deg, "rejected_outlier", self.confidence * 0.9

        self._reject_streak = 0
        self.last_cmd_delta = 0.0
        if self.angle_deg >= 0.0 and src == self.source and abs(angle_diff_deg(self.angle_deg, obs)) < 18.0:
            # Smooth small jitter lightly
            d = angle_diff_deg(self.angle_deg, obs)
            alpha = 0.72 if use_cam else 0.60
            self.angle_deg = (self.angle_deg + alpha * d) % 360.0
        else:
            self.angle_deg = obs
        self.source = src
        self.confidence = round(conf, 3)
        return self.angle_deg, src, self.confidence


def snap_to_walkable(
    xy: tuple[int, int],
    walkable: np.ndarray,
    dist_map: np.ndarray | None = None,
    max_radius: int = 16,
) -> tuple[int, int] | None:
    """Snap a pixel coordinate to the nearest walkable cell within `max_radius`."""
    h, w = walkable.shape[:2]
    tx = max(0, min(w - 1, int(xy[0])))
    ty = max(0, min(h - 1, int(xy[1])))
    if bool(walkable[ty, tx]):
        return (tx, ty)
    r = max(1, int(max_radius))
    x1, x2 = max(0, tx - r), min(w, tx + r + 1)
    y1, y2 = max(0, ty - r), min(h, ty + r + 1)
    sub = walkable[y1:y2, x1:x2]
    if not np.any(sub):
        return None
    ys, xs = np.where(sub)
    xs = xs + x1
    ys = ys + y1
    d2 = (xs - tx) ** 2 + (ys - ty) ** 2
    within = d2 <= r * r
    if not np.any(within):
        return None
    xs, ys, d2 = xs[within], ys[within], d2[within]
    if dist_map is not None:
        clr = dist_map[ys, xs]
        score = d2.astype(np.float32) - np.minimum(clr, 6.0) * 1.5
        idx = int(np.argmin(score))
    else:
        idx = int(np.argmin(d2))
    return (int(xs[idx]), int(ys[idx]))


def astar_costmap(
    walkable: np.ndarray,
    dist_map: np.ndarray,
    start: tuple[int, int],
    goal: tuple[int, int],
    *,
    extra_cost: np.ndarray | None = None,
    wall_weight: float = 14.0,
) -> list[tuple[int, int]]:
    """Fast flat-indexed 8-connected A* biased toward corridor centerlines."""
    h, w = walkable.shape[:2]
    sx = max(0, min(w - 1, int(start[0])))
    sy = max(0, min(h - 1, int(start[1])))
    gx = max(0, min(w - 1, int(goal[0])))
    gy = max(0, min(h - 1, int(goal[1])))
    if (sx, sy) == (gx, gy):
        return [(sx, sy)]
    if not bool(walkable[sy, sx]) or not bool(walkable[gy, gx]):
        return []

    safe_d = np.maximum(dist_map, 0.75)
    penalty = np.minimum(1.0 + float(wall_weight) / (safe_d * safe_d), 25.0).astype(np.float32)
    if extra_cost is not None and extra_cost.shape == (h, w):
        penalty = penalty + np.maximum(extra_cost, 0.0).astype(np.float32)

    pen_flat = penalty.ravel().tolist()
    walk_flat = walkable.astype(bool).ravel().tolist()
    total = h * w
    inf = float("inf")
    g_score = [inf] * total
    parent = [-1] * total
    closed = [False] * total

    s_idx = sy * w + sx
    g_idx = gy * w + gx
    g_score[s_idx] = 0.0

    # Octile heuristic is admissible and faster than hypot in pure Python.
    def _h(x: int, y: int) -> float:
        dx = abs(gx - x)
        dy = abs(gy - y)
        return (dx + dy) + (_SQRT2 - 2.0) * (dx if dx < dy else dy)

    heap: list[tuple[float, int]] = [(_h(sx, sy), s_idx)]
    heappop = heapq.heappop
    heappush = heapq.heappush
    offsets = (
        (1, 0, 1.0, 1),
        (-1, 0, 1.0, -1),
        (0, 1, 1.0, w),
        (0, -1, 1.0, -w),
        (1, 1, _SQRT2, w + 1),
        (1, -1, _SQRT2, -w + 1),
        (-1, 1, _SQRT2, w - 1),
        (-1, -1, _SQRT2, -w - 1),
    )

    while heap:
        _, cur = heappop(heap)
        if closed[cur]:
            continue
        if cur == g_idx:
            path: list[tuple[int, int]] = []
            node = g_idx
            while node != -1:
                path.append((node % w, node // w))
                node = parent[node]
            path.reverse()
            return path
        closed[cur] = True
        cx = cur % w
        cy = cur // w
        cur_g = g_score[cur]

        for dx, dy, step, delta in offsets:
            nx = cx + dx
            ny = cy + dy
            if nx < 0 or nx >= w or ny < 0 or ny >= h:
                continue
            n_idx = cur + delta
            if closed[n_idx] or not walk_flat[n_idx]:
                continue
            if dx and dy:
                if not (walk_flat[cur + dx] and walk_flat[cur + dy * w]):
                    continue
            ng = cur_g + step * pen_flat[n_idx]
            if ng < g_score[n_idx]:
                g_score[n_idx] = ng
                parent[n_idx] = cur
                ddx = gx - nx
                if ddx < 0:
                    ddx = -ddx
                ddy = gy - ny
                if ddy < 0:
                    ddy = -ddy
                hv = (ddx + ddy) + (-0.58578644) * (ddx if ddx < ddy else ddy)
                heappush(heap, (ng + hv, n_idx))

    return []


def _has_line_of_sight(
    p0: tuple[int, int],
    p1: tuple[int, int],
    walkable: np.ndarray,
    dist_map: np.ndarray | None = None,
    min_clearance: float = 1.0,
) -> bool:
    x0, y0 = float(p0[0]), float(p0[1])
    x1, y1 = float(p1[0]), float(p1[1])
    dist = math.hypot(x1 - x0, y1 - y0)
    if dist < 1.0:
        return True
    steps = max(2, int(math.ceil(dist * 1.25)))
    h, w = walkable.shape[:2]
    inv = 1.0 / steps
    for i in range(1, steps):
        t = i * inv
        px = int(round(x0 + (x1 - x0) * t))
        py = int(round(y0 + (y1 - y0) * t))
        if px < 0 or px >= w or py < 0 or py >= h:
            return False
        if not bool(walkable[py, px]):
            return False
        if dist_map is not None and min_clearance > 0.0 and float(dist_map[py, px]) < min_clearance:
            return False
    return True


def line_of_sight_pull(
    path: list[tuple[int, int]],
    walkable: np.ndarray,
    *,
    dist_map: np.ndarray | None = None,
    min_clearance: float = 1.0,
) -> list[tuple[int, int]]:
    """Greedy line-of-sight string-pulling to remove 8-neighbor stair-stepping."""
    if len(path) <= 2:
        return list(path)
    out = [path[0]]
    i = 0
    n = len(path)
    while i < n - 1:
        best = i + 1
        # Search forward from farthest reachable point
        for j in range(n - 1, i + 1, -1):
            if _has_line_of_sight(path[i], path[j], walkable, dist_map=dist_map, min_clearance=min_clearance):
                best = j
                break
        out.append(path[best])
        i = best
    return out


def _point_line_dist(pt: tuple[int, int], a: tuple[int, int], b: tuple[int, int]) -> float:
    ax, ay = a
    bx, by = b
    px, py = pt
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / float(dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def simplify_rdp(path: list[tuple[int, int]], eps: float = 3.0) -> list[tuple[int, int]]:
    if len(path) <= 2:
        return list(path)
    a, b = path[0], path[-1]
    max_d = -1.0
    max_i = 0
    for i in range(1, len(path) - 1):
        d = _point_line_dist(path[i], a, b)
        if d > max_d:
            max_d = d
            max_i = i
    if max_d > eps:
        left = simplify_rdp(path[: max_i + 1], eps)
        right = simplify_rdp(path[max_i:], eps)
        return left[:-1] + right
    return [a, b]


def waypoints_to_segments(
    waypoints: list[tuple[int, int]],
    px_per_sec: float = 18.0,
) -> list[dict[str, Any]]:
    segs: list[dict[str, Any]] = []
    for i in range(len(waypoints) - 1):
        x1, y1 = waypoints[i]
        x2, y2 = waypoints[i + 1]
        dx = x2 - x1
        dy = y2 - y1
        dist_px = math.hypot(dx, dy)
        if dist_px < 1.5:
            continue
        hdg = (math.degrees(math.atan2(dx, -dy)) + 360.0) % 360.0
        est_ms = max(250, min(6000, int(round((dist_px / max(1.0, px_per_sec)) * 1000.0))))
        segs.append(
            {
                "from": [int(x1), int(y1)],
                "to": [int(x2), int(y2)],
                "heading_deg": round(hdg, 1),
                "dist_px": round(dist_px, 1),
                "est_sprint_ms": est_ms,
            }
        )
    return segs


def compute_pure_pursuit_heading(
    path: list[tuple[int, int]] | list[Waypoint],
    pos: tuple[float, float],
    lookahead_px: float = 14.0,
) -> tuple[float | None, tuple[float, float] | None]:
    """Return `(heading_deg, lookahead_xy)` at arc-distance `lookahead_px` along `path`."""
    if not path:
        return None, None
    pts = [p.xy if isinstance(p, Waypoint) else (float(p[0]), float(p[1])) for p in path]
    if len(pts) == 1:
        if math.hypot(pts[0][0] - pos[0], pts[0][1] - pos[1]) < 0.5:
            return None, pts[0]
        return round(heading_deg_between(pos, pts[0]), 1), pts[0]

    px, py = float(pos[0]), float(pos[1])
    best_i = 0
    best_d = float("inf")
    for i, pt in enumerate(pts):
        d = math.hypot(pt[0] - px, pt[1] - py)
        if d < best_d:
            best_d = d
            best_i = i

    rem = max(1.0, float(lookahead_px))
    cur = pts[best_i]
    for j in range(best_i + 1, len(pts)):
        nxt = pts[j]
        seg_len = math.hypot(nxt[0] - cur[0], nxt[1] - cur[1])
        if seg_len >= rem and seg_len > 1e-6:
            t = rem / seg_len
            lx = cur[0] + (nxt[0] - cur[0]) * t
            ly = cur[1] + (nxt[1] - cur[1]) * t
            return round(heading_deg_between(pos, (lx, ly)), 1), (round(lx, 1), round(ly, 1))
        rem -= seg_len
        cur = nxt

    end = pts[-1]
    if math.hypot(end[0] - px, end[1] - py) < 0.5:
        return None, end
    return round(heading_deg_between(pos, end), 1), end


def compute_wall_tangent_peel(
    dist_map: np.ndarray,
    pos: tuple[float, float],
    prefer_dir: int = 1,
) -> float | None:
    """Compute a corridor-aligned tangent heading perpendicular to the distance-map gradient."""
    if dist_map is None or dist_map.size == 0:
        return None
    h, w = dist_map.shape[:2]
    px = max(2, min(w - 3, int(round(pos[0]))))
    py = max(2, min(h - 3, int(round(pos[1]))))
    gx = float(dist_map[py, px + 2] - dist_map[py, px - 2])
    gy = float(dist_map[py + 2, px] - dist_map[py - 2, px])
    if math.hypot(gx, gy) < 1e-3:
        # Try wider neighborhood
        gx = float(np.mean(dist_map[max(0, py - 2) : py + 3, min(w - 1, px + 3)]) - np.mean(dist_map[max(0, py - 2) : py + 3, max(0, px - 3)]))
        gy = float(np.mean(dist_map[min(h - 1, py + 3), max(0, px - 2) : px + 3]) - np.mean(dist_map[max(0, py - 3), max(0, px - 2) : px + 3]))
    if math.hypot(gx, gy) < 1e-3:
        return None
    # Two perpendiculars to outward-from-wall normal (gx, gy): (-gy, gx) and (gy, -gx)
    if prefer_dir >= 0:
        tx, ty = -gy, gx
    else:
        tx, ty = gy, -gx
    return round((math.degrees(math.atan2(tx, -ty)) + 360.0) % 360.0, 1)


def bfs_geodesic(
    walkable: np.ndarray,
    seed_xy: tuple[int, int],
) -> tuple[np.ndarray, list[int]]:
    """Fast flat-indexed 4-connected BFS returning `(geo_dist_map, parent_flat)`."""
    h, w = walkable.shape[:2]
    total = h * w
    geo_flat = [-1.0] * total
    parent = [-1] * total
    sx = max(0, min(w - 1, int(seed_xy[0])))
    sy = max(0, min(h - 1, int(seed_xy[1])))
    walk_flat = walkable.astype(bool).ravel().tolist()
    if not walk_flat[sy * w + sx]:
        ys, xs = np.where(walkable)
        if len(xs) == 0:
            return np.full((h, w), -1.0, dtype=np.float32), parent
        idx = int(np.argmin((xs - sx) ** 2 + (ys - sy) ** 2))
        sx, sy = int(xs[idx]), int(ys[idx])

    s_idx = sy * w + sx
    geo_flat[s_idx] = 0.0
    q = collections.deque([s_idx])
    popleft = q.popleft
    append = q.append
    while q:
        cur = popleft()
        nd = geo_flat[cur] + 1.0
        cx = cur % w
        if cx + 1 < w:
            n = cur + 1
            if walk_flat[n] and geo_flat[n] < 0.0:
                geo_flat[n] = nd
                parent[n] = cur
                append(n)
        if cx > 0:
            n = cur - 1
            if walk_flat[n] and geo_flat[n] < 0.0:
                geo_flat[n] = nd
                parent[n] = cur
                append(n)
        n = cur + w
        if n < total and walk_flat[n] and geo_flat[n] < 0.0:
            geo_flat[n] = nd
            parent[n] = cur
            append(n)
        n = cur - w
        if n >= 0 and walk_flat[n] and geo_flat[n] < 0.0:
            geo_flat[n] = nd
            parent[n] = cur
            append(n)
    return np.asarray(geo_flat, dtype=np.float32).reshape((h, w)), parent


def pick_frontier(
    walkable: np.ndarray,
    dist_map: np.ndarray,
    seed_xy: tuple[int, int],
    target_xy: tuple[float, float] | None,
    *,
    blocked_penalty_fn: Callable[[float], float] | None = None,
    visited_heat: np.ndarray | None = None,
    portal_icons: list[dict[str, Any]] | None = None,
    has_portal_badge: bool = False,
    min_dist_px: float = 12.0,
    min_clearance_px: float = 1.5,
    blocked_weight: float = 2.5,
    portal_weight: float = 0.35,
    visited_weight: float = 0.35,
) -> dict[str, Any] | None:
    """Pick the best reachable corridor frontier heading via geodesic BFS (never blind wall-ram)."""
    if walkable is None or walkable.size == 0 or not np.any(walkable):
        return None
    h, w = walkable.shape[:2]
    geo, parent = bfs_geodesic(walkable, seed_xy)
    sx, sy = float(seed_xy[0]), float(seed_xy[1])
    yy, xx = np.mgrid[:h, :w]
    euclid = np.hypot(xx - sx, yy - sy)

    cand_mask = walkable & (geo > 0.0) & (euclid >= float(min_dist_px)) & (dist_map >= float(min_clearance_px))
    if not np.any(cand_mask):
        cand_mask = walkable & (geo > 0.0) & (euclid >= 6.0) & (dist_map >= 0.5)
    if not np.any(cand_mask):
        return None

    cy, cx = np.where(cand_mask)
    c_geo = geo[cy, cx]
    c_clr = dist_map[cy, cx]
    c_dx = cx.astype(np.float32) - sx
    c_dy = cy.astype(np.float32) - sy
    c_hdg = (np.degrees(np.arctan2(c_dx, -c_dy)) + 360.0) % 360.0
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
        sub_rank = np.minimum(c_geo[in_s], 85.0) + np.minimum(c_clr[in_s], 10.0) * 3.0
        if visited_heat is not None and visited_heat.shape == (h, w):
            sub_rank = sub_rank - visited_heat[cy[in_s], cx[in_s]] * 6.0
        pick = in_s[int(np.argmax(sub_rank))]
        px, py = int(cx[pick]), int(cy[pick])
        g_val = float(c_geo[pick])
        clr_val = float(c_clr[pick])
        hdg_val = float(c_hdg[pick])

        geo_prog = min(g_val, 85.0) / 85.0
        clr_bonus = min(clr_val, 10.0) / 10.0

        bearing_score = 0.0
        if target_hdg is not None and target_xy is not None:
            ang_diff = abs(angle_diff_deg(hdg_val, target_hdg))
            align = 1.0 - ang_diff / 180.0
            d1 = math.hypot(float(target_xy[0]) - px, float(target_xy[1]) - py)
            dist_red = max(-0.5, min(1.0, (d0 - d1) / d0))
            bearing_score = 0.55 * align + 0.45 * dist_red

        portal_bonus = 0.0
        if has_portal_badge and portal_icons:
            best_p_dist = min(math.hypot(float(p["xy"][0]) - px, float(p["xy"][1]) - py) for p in portal_icons)
            portal_bonus = max(0.0, 1.0 - best_p_dist / 50.0) * float(portal_weight)

        vis_pen = 0.0
        if visited_heat is not None and visited_heat.shape == (h, w):
            vis_pen = min(1.0, float(visited_heat[py, px]) / 4.0) * float(visited_weight)

        blk_pen = float(blocked_penalty_fn(hdg_val)) if callable(blocked_penalty_fn) else 0.0
        score = 1.8 * geo_prog + 0.8 * clr_bonus + 0.9 * bearing_score + portal_bonus - float(blocked_weight) * blk_pen - vis_pen
        if best is None or score > best["score"]:
            best = {
                "heading_deg": round(hdg_val, 1),
                "target_xy": (px, py),
                "geo_dist": round(g_val, 1),
                "clearance": round(clr_val, 2),
                "score": round(score, 3),
                "blocked_penalty": round(blk_pen, 3),
            }

    if best is None:
        return None

    # Trace back along geodesic parent array to get a smooth lookahead heading (~14-18px out).
    tx_i, ty_i = best["target_xy"]
    chain: list[tuple[int, int]] = [(tx_i, ty_i)]
    cur_idx = ty_i * w + tx_i
    steps = 0
    while parent[cur_idx] != -1 and steps < 256:
        cur_idx = parent[cur_idx]
        chain.append((cur_idx % w, cur_idx // w))
        steps += 1
    chain.reverse()
    pulled_chain = line_of_sight_pull(chain, walkable, dist_map=dist_map, min_clearance=2.0)
    look_hdg, look_xy = compute_pure_pursuit_heading(pulled_chain, (sx, sy), lookahead_px=16.0)
    if look_hdg is not None and look_xy is not None:
        lx_i, ly_i = int(round(look_xy[0])), int(round(look_xy[1]))
        if not _has_line_of_sight((int(sx), int(sy)), (lx_i, ly_i), walkable, min_clearance=0.0) and len(pulled_chain) > 1:
            lx_i, ly_i = pulled_chain[1]
            look_hdg = round(heading_deg_between((sx, sy), (lx_i, ly_i)), 1)
        best["lookahead_xy"] = (lx_i, ly_i)
        best["heading_deg"] = look_hdg
    else:
        best["lookahead_xy"] = (tx_i, ty_i)
    return best


def count_free_directions(walkable: np.ndarray, pos: tuple[int, int], *, probe_dist: int = 12) -> int:
    """Count how many of 4 cardinal corridors leave `pos` freely (used for breadcrumb junctions)."""
    h, w = walkable.shape[:2]
    px, py = int(pos[0]), int(pos[1])
    free = 0
    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        ok = True
        for d in range(3, probe_dist + 1, 3):
            nx, ny = px + dx * d, py + dy * d
            if not (0 <= nx < w and 0 <= ny < h) or not bool(walkable[ny, nx]):
                ok = False
                break
        if ok:
            free += 1
    return free


def plan_local_path(
    costmap_or_walkable: LocalCostmap | np.ndarray,
    goal: NavGoal,
    *,
    dist_map: np.ndarray | None = None,
    seed_xy: tuple[int, int] | None = None,
    blocked_penalty_fn: Callable[[float], float] | None = None,
    portal_icons: list[dict[str, Any]] | None = None,
    config: PlannerConfig | None = None,
) -> PathPlan:
    """Plan a smooth local path via centerline A* + LoS pulling + Pure Pursuit, or frontier BFS.

    Accepts either a `LocalCostmap` (multi-frame + obstacle disks + visited heat) or
    a raw `(walkable, dist_map)` pair. Never emits blind straight-line `atan2` fallback.
    """
    cfg = config or PlannerConfig()
    extra_cost: np.ndarray | None = None
    visited_heat: np.ndarray | None = None

    if isinstance(costmap_or_walkable, LocalCostmap):
        cm = costmap_or_walkable
        walkable = cm.effective_walkable()
        dmap = cm.effective_dist_map()
        seed = seed_xy if seed_xy is not None else cm.center
        visited_heat = cm.visited_heat
        extra_cost = cm.visited_penalty_map(weight=cfg.visited_weight)
        blk_fn = blocked_penalty_fn if blocked_penalty_fn is not None else cm.heading_penalty
        target_in = cm.mm_to_grid(goal.target_xy[0], goal.target_xy[1]) if goal.target_xy is not None else None
        portals_in = (
            [{"xy": cm.mm_to_grid(p["xy"][0], p["xy"][1]), **{k: v for k, v in p.items() if k != "xy"}} for p in portal_icons]
            if portal_icons
            else None
        )
    else:
        walkable = costmap_or_walkable
        if dist_map is None:
            dmap = cv2.distanceTransform(walkable.astype(np.uint8), cv2.DIST_L2, 5)
            dmap = np.where(walkable, dmap, 0.0).astype(np.float32)
        else:
            dmap = dist_map
        seed = seed_xy if seed_xy is not None else MM_CENTER
        blk_fn = blocked_penalty_fn
        target_in = goal.target_xy
        portals_in = portal_icons

    if walkable is None or walkable.size == 0 or not np.any(walkable):
        return PathPlan(mode="no_geometry")

    if goal.kind == "heading" and goal.heading_deg is not None:
        return PathPlan(mode="heading", heading_deg=round(float(goal.heading_deg) % 360.0, 1))

    if target_in is None and goal.kind != "frontier":
        return PathPlan(mode="no_target")

    # Portal preference: when target has portal badge and a standalone portal icon is nearby & walkable.
    eff_target = target_in
    if goal.has_portal_badge and portals_in and target_in is not None:
        px_p, py_p = portals_in[0]["xy"]
        p_snap = snap_to_walkable((int(round(px_p)), int(round(py_p))), walkable, dmap, max_radius=cfg.snap_radius)
        if p_snap is not None and math.hypot(p_snap[0] - seed[0], p_snap[1] - seed[1]) >= 8.0:
            eff_target = (float(p_snap[0]), float(p_snap[1]))

    if goal.kind != "frontier" and eff_target is not None:
        tx, ty = int(round(eff_target[0])), int(round(eff_target[1]))
        snapped = snap_to_walkable((tx, ty), walkable, dmap, max_radius=cfg.snap_radius)
        start_s = snap_to_walkable(seed, walkable, dmap, max_radius=8) or seed
        if snapped is not None:
            raw_path = astar_costmap(
                walkable,
                dmap,
                start_s,
                snapped,
                extra_cost=extra_cost,
                wall_weight=cfg.wall_weight,
            )
            if raw_path:
                pulled = line_of_sight_pull(raw_path, walkable, dist_map=dmap, min_clearance=cfg.los_min_clearance)
                wps_xy = simplify_rdp(pulled, eps=cfg.rdp_eps)
                segs = waypoints_to_segments(wps_xy)
                pp_hdg, look_xy = compute_pure_pursuit_heading(wps_xy, (float(seed[0]), float(seed[1])), lookahead_px=cfg.lookahead_px)
                if look_xy is not None and not _has_line_of_sight(
                    (int(seed[0]), int(seed[1])),
                    (int(round(look_xy[0])), int(round(look_xy[1]))),
                    walkable,
                    min_clearance=0.0,
                ):
                    pp_hdg = float(segs[0]["heading_deg"]) if segs else None
                    look_xy = (float(wps_xy[1][0]), float(wps_xy[1][1])) if len(wps_xy) > 1 else look_xy
                elif pp_hdg is None and segs:
                    pp_hdg = float(segs[0]["heading_deg"])
                if pp_hdg is not None:
                    blk_pen = float(blk_fn(pp_hdg)) if callable(blk_fn) else 0.0
                    if not (goal.is_rim_clamped and blk_pen > 0.3):
                        waypoints = [Waypoint(x=float(x), y=float(y)) for x, y in wps_xy]
                        return PathPlan(
                            mode="astar",
                            heading_deg=round(pp_hdg, 1),
                            waypoints=waypoints,
                            segments=segs,
                            astar_ok=True,
                            blind_fallback=False,
                            target_xy=snapped,
                            lookahead_xy=(int(round(look_xy[0])), int(round(look_xy[1]))) if look_xy is not None else None,
                            debug={"raw_len": len(raw_path), "pulled_len": len(pulled), "wp_len": len(wps_xy)},
                        )

    frontier = pick_frontier(
        walkable,
        dmap,
        seed,
        target_in,
        blocked_penalty_fn=blk_fn,
        visited_heat=visited_heat,
        portal_icons=portals_in,
        has_portal_badge=goal.has_portal_badge,
        min_dist_px=cfg.frontier_min_dist_px,
        min_clearance_px=cfg.frontier_min_clearance_px,
        blocked_weight=cfg.blocked_heading_penalty_weight,
        portal_weight=cfg.portal_bonus_weight,
    )
    if frontier is not None:
        return PathPlan(
            mode="frontier",
            heading_deg=frontier["heading_deg"],
            astar_ok=False,
            blind_fallback=False,
            frontier_score=frontier["score"],
            geo_dist=frontier["geo_dist"],
            target_xy=frontier["target_xy"],
            lookahead_xy=frontier["lookahead_xy"],
        )

    return PathPlan(mode="blocked_no_frontier", heading_deg=None, astar_ok=False, blind_fallback=False)
