"""Rolling multi-frame local costmap, obstacle disks, visited heat and breadcrumbs."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np

from .types import MM_CENTER, MM_INNER_RADIUS, MM_SIZE, ObstacleDisk


def _shift_array(arr: np.ndarray, shift_x: int, shift_y: int, fill: float = 0.0) -> np.ndarray:
    """Shift a 2D array by `(shift_x, shift_y)` pixels with constant border fill."""
    if shift_x == 0 and shift_y == 0:
        return arr
    h, w = arr.shape[:2]
    out = np.full_like(arr, fill)
    if abs(shift_x) >= w or abs(shift_y) >= h:
        return out
    src_x1 = max(0, -shift_x)
    src_x2 = min(w, w - shift_x)
    src_y1 = max(0, -shift_y)
    src_y2 = min(h, h - shift_y)
    dst_x1 = src_x1 + shift_x
    dst_x2 = src_x2 + shift_x
    dst_y1 = src_y1 + shift_y
    dst_y2 = src_y2 + shift_y
    out[dst_y1:dst_y2, dst_x1:dst_x2] = arr[src_y1:src_y2, src_x1:src_x2]
    return out


@dataclass
class BreadcrumbNode:
    x: float
    y: float
    heading_deg: float = -1.0
    free_dirs: int = 1
    step: int = 0


class BreadcrumbStack:
    """Tracks reliable player trajectory nodes in costmap-local coordinates."""

    def __init__(self, *, max_len: int = 64, min_spacing_px: float = 6.0) -> None:
        self.max_len = int(max_len)
        self.min_spacing_px = float(min_spacing_px)
        self.nodes: list[BreadcrumbNode] = []

    def push(
        self,
        x: float,
        y: float,
        *,
        heading_deg: float = -1.0,
        free_dirs: int = 1,
        step: int = 0,
    ) -> bool:
        if self.nodes:
            last = self.nodes[-1]
            if math.hypot(x - last.x, y - last.y) < self.min_spacing_px:
                if free_dirs > last.free_dirs:
                    last.free_dirs = int(free_dirs)
                return False
        self.nodes.append(
            BreadcrumbNode(
                x=float(x),
                y=float(y),
                heading_deg=float(heading_deg),
                free_dirs=int(free_dirs),
                step=int(step),
            )
        )
        if len(self.nodes) > self.max_len:
            self.nodes = self.nodes[-self.max_len :]
        return True

    def shift(self, dx_player: float, dy_player: float, *, max_dist: float = 120.0, center: tuple[float, float] = (120.0, 120.0)) -> None:
        """Shift stored breadcrumb positions by `(-dx_player, -dy_player)`."""
        kept: list[BreadcrumbNode] = []
        cx, cy = center
        for n in self.nodes:
            nx = n.x - float(dx_player)
            ny = n.y - float(dy_player)
            if math.hypot(nx - cx, ny - cy) <= max_dist:
                n.x = nx
                n.y = ny
                kept.append(n)
        self.nodes = kept

    def pop_to_junction(self, *, min_free_dirs: int = 2) -> BreadcrumbNode | None:
        """Pop back to the most recent node with at least `min_free_dirs` options."""
        while self.nodes:
            node = self.nodes.pop()
            if node.free_dirs >= min_free_dirs:
                return node
        return None

    def peek(self) -> BreadcrumbNode | None:
        return self.nodes[-1] if self.nodes else None

    def clear(self) -> None:
        self.nodes.clear()

    def __len__(self) -> int:
        return len(self.nodes)


class LocalCostmap:
    """Multi-frame log-odds local occupancy grid centered on the player.

    Maintains a `size x size` grid (default `240x240`, center `(120, 120)`) aligned
    to `200x200` minimap pixels with constant offset `(size - 200) // 2`.
    """

    def __init__(
        self,
        size: int = 240,
        *,
        log_odds_hit: float = 1.15,
        log_odds_miss: float = -1.05,
        log_odds_clip: float = 3.5,
        log_odds_decay: float = 0.96,
        walk_thresh: float = 0.25,
        visited_decay: float = 0.95,
        visited_cap: float = 6.0,
    ) -> None:
        self.size = int(size)
        self.center = (self.size // 2, self.size // 2)
        self.mm_offset = (self.size - MM_SIZE) // 2
        self.log_odds_hit = float(log_odds_hit)
        self.log_odds_miss = float(log_odds_miss)
        self.log_odds_clip = float(log_odds_clip)
        self.log_odds_decay = float(log_odds_decay)
        self.walk_thresh = float(walk_thresh)
        self.visited_decay = float(visited_decay)
        self.visited_cap = float(visited_cap)

        self.log_odds = np.zeros((self.size, self.size), dtype=np.float32)
        self.observed = np.zeros((self.size, self.size), dtype=bool)
        self.visited_heat = np.zeros((self.size, self.size), dtype=np.float32)
        self.obstacles: list[ObstacleDisk] = []
        self.blocked_headings: list[dict[str, Any]] = []
        self.breadcrumbs = BreadcrumbStack()
        self.step_count = 0

        self._sub_dx = 0.0
        self._sub_dy = 0.0
        self._dist_dirty = True
        self._eff_dist_dirty = True
        self._walk_cache: np.ndarray | None = None
        self._dist_cache: np.ndarray | None = None
        self._eff_walk_cache: np.ndarray | None = None
        self._eff_dist_cache: np.ndarray | None = None

        yy, xx = np.mgrid[:MM_SIZE, :MM_SIZE]
        self._mm_obs_mask = np.hypot(xx - MM_CENTER[0], yy - MM_CENTER[1]) <= float(MM_INNER_RADIUS)
        self._grid_yy, self._grid_xx = np.ogrid[: self.size, : self.size]

    def mm_to_grid(self, x: float, y: float) -> tuple[float, float]:
        return (float(x) + self.mm_offset, float(y) + self.mm_offset)

    def grid_to_mm(self, gx: float, gy: float) -> tuple[float, float]:
        return (float(gx) - self.mm_offset, float(gy) - self.mm_offset)

    def reset(self) -> None:
        self.log_odds.fill(0.0)
        self.observed.fill(False)
        self.visited_heat.fill(0.0)
        self.obstacles.clear()
        self.blocked_headings.clear()
        self.breadcrumbs.clear()
        self._sub_dx = 0.0
        self._sub_dy = 0.0
        self._mark_dirty()

    def _mark_dirty(self) -> None:
        self._dist_dirty = True
        self._eff_dist_dirty = True
        self._walk_cache = None
        self._dist_cache = None
        self._eff_walk_cache = None
        self._eff_dist_cache = None

    def shift(self, dx_player: float, dy_player: float) -> None:
        """Shift historical grid, obstacles, visited heat and breadcrumbs after player moves."""
        self._sub_dx += float(dx_player)
        self._sub_dy += float(dy_player)
        ix = int(round(self._sub_dx))
        iy = int(round(self._sub_dy))
        if ix != 0 or iy != 0:
            self._sub_dx -= ix
            self._sub_dy -= iy
            self.log_odds = _shift_array(self.log_odds, -ix, -iy, fill=0.0)
            self.observed = _shift_array(self.observed.astype(np.uint8), -ix, -iy, fill=0).astype(bool)
            self.visited_heat = _shift_array(self.visited_heat, -ix, -iy, fill=0.0)
            self._mark_dirty()

        max_r = float(self.size) * 0.65
        cx, cy = self.center
        kept: list[ObstacleDisk] = []
        for obs in self.obstacles:
            nx = obs.x - float(dx_player)
            ny = obs.y - float(dy_player)
            if math.hypot(nx - cx, ny - cy) <= max_r:
                obs.x = nx
                obs.y = ny
                kept.append(obs)
        if len(kept) != len(self.obstacles) or self.obstacles:
            self._eff_dist_dirty = True
            self._eff_walk_cache = None
            self._eff_dist_cache = None
        self.obstacles = kept
        self.breadcrumbs.shift(dx_player, dy_player, max_dist=max_r, center=(float(cx), float(cy)))

    def update(
        self,
        mm_walkable: np.ndarray,
        *,
        confidence: float = 1.0,
        step: int | None = None,
    ) -> np.ndarray:
        """Fuse a single 200x200 minimap walkable mask into the rolling log-odds grid."""
        if step is not None:
            self.step_count = int(step)
        else:
            self.step_count += 1
        if mm_walkable is None or mm_walkable.size == 0:
            return self.walkable_mask()

        w_bool = mm_walkable.astype(bool)
        if w_bool.shape != (MM_SIZE, MM_SIZE):
            w_bool = cv2.resize(w_bool.astype(np.uint8), (MM_SIZE, MM_SIZE), interpolation=cv2.INTER_NEAREST) > 0

        conf = max(0.15, min(1.5, float(confidence)))
        off = self.mm_offset
        sub = self.log_odds[off : off + MM_SIZE, off : off + MM_SIZE]
        sub *= self.log_odds_decay
        delta = np.where(w_bool, self.log_odds_hit * conf, self.log_odds_miss * conf).astype(np.float32)
        sub[self._mm_obs_mask] = np.clip(
            sub[self._mm_obs_mask] + delta[self._mm_obs_mask],
            -self.log_odds_clip,
            self.log_odds_clip,
        )
        self.observed[off : off + MM_SIZE, off : off + MM_SIZE] |= self._mm_obs_mask
        self._mark_dirty()
        return self.walkable_mask()

    def walkable_mask(self) -> np.ndarray:
        if self._walk_cache is None:
            self._walk_cache = self.observed & (self.log_odds >= self.walk_thresh)
        return self._walk_cache

    def dist_map(self) -> np.ndarray:
        if self._dist_dirty or self._dist_cache is None:
            w = self.walkable_mask()
            if np.any(w):
                d = cv2.distanceTransform(w.astype(np.uint8), cv2.DIST_L2, 5)
                self._dist_cache = np.where(w, d, 0.0).astype(np.float32)
            else:
                self._dist_cache = np.zeros((self.size, self.size), dtype=np.float32)
            self._dist_dirty = False
        return self._dist_cache

    def effective_walkable(self, *, protect_seed_px: float = 3.0) -> np.ndarray:
        """Walkable mask minus active dynamic obstacle disks (protecting player center)."""
        base = self.walkable_mask()
        if not self.obstacles:
            return base
        if self._eff_walk_cache is None:
            masked = base.copy()
            cx, cy = self.center
            protect = (self._grid_xx - cx) ** 2 + (self._grid_yy - cy) ** 2 <= float(protect_seed_px) ** 2
            for obs in self.obstacles:
                disk = (self._grid_xx - obs.x) ** 2 + (self._grid_yy - obs.y) ** 2 <= obs.radius ** 2
                masked[disk & (~protect)] = False
            self._eff_walk_cache = masked
        return self._eff_walk_cache

    def effective_dist_map(self, *, protect_seed_px: float = 3.0) -> np.ndarray:
        if not self.obstacles:
            return self.dist_map()
        if self._eff_dist_dirty or self._eff_dist_cache is None:
            w = self.effective_walkable(protect_seed_px=protect_seed_px)
            if np.any(w):
                d = cv2.distanceTransform(w.astype(np.uint8), cv2.DIST_L2, 5)
                self._eff_dist_cache = np.where(w, d, 0.0).astype(np.float32)
            else:
                self._eff_dist_cache = np.zeros((self.size, self.size), dtype=np.float32)
            self._eff_dist_dirty = False
        return self._eff_dist_cache

    def add_obstacle_disk(
        self,
        x: float,
        y: float,
        *,
        radius: float = 5.5,
        weight: float = 1.0,
        ttl_steps: int = 30,
        step: int | None = None,
        reason: str = "stall_hit",
    ) -> None:
        st = self.step_count if step is None else int(step)
        for obs in self.obstacles:
            if math.hypot(obs.x - x, obs.y - y) <= 4.0:
                obs.x = 0.5 * (obs.x + float(x))
                obs.y = 0.5 * (obs.y + float(y))
                obs.radius = max(obs.radius, float(radius))
                obs.weight = max(obs.weight, float(weight))
                obs.ttl_steps = max(obs.ttl_steps, int(ttl_steps))
                obs.reason = str(reason)
                self._eff_dist_dirty = True
                self._eff_walk_cache = None
                self._eff_dist_cache = None
                return
        self.obstacles.append(
            ObstacleDisk(
                x=float(x),
                y=float(y),
                radius=float(radius),
                weight=float(weight),
                created_step=st,
                ttl_steps=int(ttl_steps),
                reason=str(reason),
            )
        )
        self._eff_dist_dirty = True
        self._eff_walk_cache = None
        self._eff_dist_cache = None

    def add_obstacle_heading(
        self,
        heading_deg: float,
        *,
        dist_px: float = 9.0,
        radius: float = 5.5,
        ttl_steps: int = 30,
        step: int | None = None,
        reason: str = "stall_hit",
    ) -> None:
        rad = math.radians(float(heading_deg))
        ox = float(self.center[0]) + math.sin(rad) * float(dist_px)
        oy = float(self.center[1]) - math.cos(rad) * float(dist_px)
        self.add_obstacle_disk(ox, oy, radius=radius, ttl_steps=ttl_steps, step=step, reason=reason)

    def record_blocked_heading(
        self,
        angle_deg: float,
        *,
        ttl: int = 18,
        merge_deg: float = 20.0,
        reason: str = "stall",
    ) -> None:
        ang = float(angle_deg) % 360.0
        for item in self.blocked_headings:
            diff = abs(((ang - item["angle_deg"] + 540.0) % 360.0) - 180.0)
            if diff <= merge_deg:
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

    def heading_penalty(self, angle_deg: float, *, sigma_deg: float = 28.0) -> float:
        if not self.blocked_headings or sigma_deg <= 0:
            return 0.0
        best = 0.0
        for item in self.blocked_headings:
            diff = abs(((float(angle_deg) - item["angle_deg"] + 540.0) % 360.0) - 180.0)
            if diff >= sigma_deg * 2.0:
                continue
            ttl_ratio = max(0.0, min(1.0, float(item["ttl"]) / max(1.0, float(item.get("max_ttl", 18)))))
            ang_w = max(0.0, 1.0 - diff / (sigma_deg * 2.0))
            best = max(best, ang_w * (0.4 + 0.6 * ttl_ratio))
        return round(min(1.0, best), 4)

    def mark_visited(
        self,
        x: float | None = None,
        y: float | None = None,
        *,
        amount: float = 1.0,
        radius: float = 6.0,
    ) -> None:
        gx = float(self.center[0] if x is None else x)
        gy = float(self.center[1] if y is None else y)
        disk = (self._grid_xx - gx) ** 2 + (self._grid_yy - gy) ** 2 <= float(radius) ** 2
        self.visited_heat[disk] = np.minimum(self.visited_cap, self.visited_heat[disk] + float(amount))

    def visited_penalty_map(self, *, weight: float = 1.0) -> np.ndarray:
        if weight == 1.0:
            return self.visited_heat
        return self.visited_heat * float(weight)

    def tick(self) -> None:
        self.visited_heat *= self.visited_decay
        prev_n = len(self.obstacles)
        kept = []
        for obs in self.obstacles:
            obs.ttl_steps -= 1
            if obs.ttl_steps > 0:
                kept.append(obs)
        self.obstacles = kept
        if len(kept) != prev_n:
            self._eff_dist_dirty = True
            self._eff_walk_cache = None
            self._eff_dist_cache = None
        next_hdgs = []
        for item in self.blocked_headings:
            nt = int(item["ttl"]) - 1
            if nt > 0:
                item["ttl"] = nt
                next_hdgs.append(item)
        self.blocked_headings = next_hdgs

    def minimap_view(self, array: np.ndarray | None = None) -> np.ndarray:
        """Return the `200x200` minimap-aligned center crop of a costmap array."""
        src = self.walkable_mask() if array is None else array
        off = self.mm_offset
        return src[off : off + MM_SIZE, off : off + MM_SIZE]
