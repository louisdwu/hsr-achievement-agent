"""Unified data contracts for the pure-CPU HSR navigation core (`scripts/nav/`)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

import cv2
import numpy as np
from PIL import Image

MM_SIZE = 200
MM_CENTER = (100, 100)
MM_INNER_RADIUS = 74
DEFAULT_MINIMAP_BOX_1080P = (28, 42, 348, 362)

SpaceKind = Literal["local", "bigmap_norm"]
MarkerKind = Literal["quest", "portal", "chest", "anchor", "enemy"]
ElevationKind = Literal["same", "up", "down", "unknown"]
GoalKind = Literal["point", "heading", "frontier", "portal", "route_wp"]
StepStatus = Literal[
    "moving",
    "arrived",
    "f_match",
    "blocked",
    "need_teleport",
    "no_geometry",
    "freeze_suspected",
    "stopped",
]


@dataclass
class Pose2D:
    x: float
    y: float
    space: SpaceKind = "local"
    floor: str | None = None
    heading_deg: float = -1.0
    camera_deg: float = -1.0
    camera_snr: float = 0.0
    confidence: float = 0.0
    source: str = "local_only"


@dataclass
class NavMarker:
    kind: MarkerKind
    x: float
    y: float
    dist_px: float
    is_rim_clamped: bool = False
    elevation: ElevationKind = "unknown"
    has_portal_badge: bool = False
    confidence: float = 1.0
    distance_m: int | None = None
    area: float | None = None

    @property
    def xy(self) -> tuple[int, int]:
        return (int(round(self.x)), int(round(self.y)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "xy": self.xy,
            "x": round(float(self.x), 2),
            "y": round(float(self.y), 2),
            "dist_px": round(float(self.dist_px), 2),
            "is_rim_clamped": bool(self.is_rim_clamped),
            "elevation": self.elevation,
            "has_portal_badge": bool(self.has_portal_badge),
            "confidence": round(float(self.confidence), 3),
            "distance_m": self.distance_m,
            "area": round(float(self.area), 1) if self.area is not None else None,
        }


@dataclass
class ObstacleDisk:
    x: float
    y: float
    radius: float
    weight: float = 1.0
    created_step: int = 0
    ttl_steps: int = 30
    reason: str = "stall_hit"


@dataclass
class NavGoal:
    kind: GoalKind = "point"
    target_xy: tuple[float, float] | None = None
    heading_deg: float | None = None
    radius: float = 6.0
    floor: str | None = None
    f_targets: tuple[str, ...] = ()
    f_excludes: tuple[str, ...] = ()
    has_portal_badge: bool = False
    is_rim_clamped: bool = False


@dataclass
class Waypoint:
    x: float
    y: float
    heading_deg: float | None = None
    dist_px: float = 0.0
    radius: float = 6.0

    @property
    def xy(self) -> tuple[int, int]:
        return (int(round(self.x)), int(round(self.y)))


@dataclass
class NavStepResult:
    status: StepStatus
    action: str
    moved_px: float = 0.0
    elapsed_ms: int = 0
    f_text: str | None = None
    heading_deg: float | None = None
    debug: dict[str, Any] = field(default_factory=dict)


@dataclass
class PathPlan:
    mode: str
    heading_deg: float | None = None
    waypoints: list[Waypoint] = field(default_factory=list)
    segments: list[dict[str, Any]] = field(default_factory=list)
    astar_ok: bool = False
    blind_fallback: bool = False
    frontier_score: float | None = None
    geo_dist: float | None = None
    target_xy: tuple[int, int] | None = None
    lookahead_xy: tuple[int, int] | None = None
    debug: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "mode": self.mode,
            "heading_deg": round(float(self.heading_deg), 1) if self.heading_deg is not None else None,
            "astar_ok": bool(self.astar_ok),
            "blind_fallback": bool(self.blind_fallback),
        }
        if self.segments:
            out["segments"] = self.segments
        if self.frontier_score is not None:
            out["frontier_score"] = round(float(self.frontier_score), 3)
        if self.geo_dist is not None:
            out["geo_dist"] = round(float(self.geo_dist), 1)
        if self.target_xy is not None:
            out["target_xy"] = self.target_xy
        if self.lookahead_xy is not None:
            out["lookahead_xy"] = self.lookahead_xy
        return out


@dataclass
class PlannerConfig:
    snap_radius: int = 16
    wall_weight: float = 14.0
    rdp_eps: float = 3.0
    los_min_clearance: float = 2.5
    lookahead_px: float = 14.0
    visited_weight: float = 1.5
    frontier_min_dist_px: float = 12.0
    frontier_min_clearance_px: float = 1.5
    blocked_heading_penalty_weight: float = 2.5
    portal_bonus_weight: float = 0.35
    heading_jump_thresh_deg: float = 55.0
    heading_snr_override: float = 6.5


@dataclass
class ControllerConfig:
    deadband_deg: float = 10.0
    inplace_turn_deg: float = 35.0
    turn_gain: float = 0.72
    max_turn_deg: float = 120.0
    slice_ms: int = 150
    max_sprint_ms: int = 800
    stall_min_px: float = 1.2
    stall_patience: int = 2
    max_tangent_peels: int = 4
    max_backtracks: int = 3
    obstacle_inject_dist_px: float = 9.0
    obstacle_inject_radius_px: float = 5.5
    obstacle_ttl_steps: int = 30
    blocked_heading_ttl_steps: int = 18
    backoff_hold_ms: int = 350
    backoff_turn_deg: float = 65.0
    px_per_sec: float = 18.0
    arrival_radius_px: float = 6.0


def _scaled_minimap_box(im: Image.Image, base_box: tuple[int, int, int, int] = DEFAULT_MINIMAP_BOX_1080P) -> tuple[int, int, int, int]:
    w, h = im.size
    sx = w / 1920.0
    sy = h / 1080.0
    x1, y1, x2, y2 = base_box
    return (
        max(0, int(round(x1 * sx))),
        max(0, int(round(y1 * sy))),
        min(w, int(round(x2 * sx))),
        min(h, int(round(y2 * sy))),
    )


def crop_minimap_fast(
    im: Image.Image,
    *,
    roi: tuple[int, int, int, int] | None = None,
    size: int = MM_SIZE,
) -> np.ndarray:
    """Crop minimap ROI FIRST and convert only the small patch to RGB.

    Avoids full-frame `im.convert("RGB")` (~10.8ms at 1080p) when only the
    200x200 minimap patch is needed.
    """
    if roi is None:
        try:
            import minimap_planner as mp  # type: ignore

            roi = mp.minimap_roi(im)
        except Exception:
            roi = _scaled_minimap_box(im)
    patch = im.crop(roi)
    if patch.mode != "RGB":
        patch = patch.convert("RGB")
    if patch.size != (size, size):
        patch = patch.resize((size, size), Image.BILINEAR)
    return np.asarray(patch, dtype=np.uint8)


class MinimapFrame:
    """Frame-level preprocessing cache reusing `mm_rgb`, `hsv`, `gray` across stages."""

    __slots__ = (
        "mm_rgb",
        "heading_deg",
        "heading_iou",
        "camera_deg",
        "camera_snr",
        "_hsv",
        "_gray",
        "_motion_gray",
    )

    def __init__(
        self,
        mm_rgb: np.ndarray,
        *,
        heading_deg: float = -1.0,
        heading_iou: float = 0.0,
        camera_deg: float = -1.0,
        camera_snr: float = 0.0,
        hsv: np.ndarray | None = None,
        gray: np.ndarray | None = None,
    ) -> None:
        self.mm_rgb = mm_rgb
        self.heading_deg = float(heading_deg)
        self.heading_iou = float(heading_iou)
        self.camera_deg = float(camera_deg)
        self.camera_snr = float(camera_snr)
        self._hsv = hsv
        self._gray = gray
        self._motion_gray: np.ndarray | None = None

    @property
    def hsv(self) -> np.ndarray:
        if self._hsv is None:
            self._hsv = cv2.cvtColor(self.mm_rgb, cv2.COLOR_RGB2HSV)
        return self._hsv

    @property
    def gray(self) -> np.ndarray:
        if self._gray is None:
            self._gray = cv2.cvtColor(self.mm_rgb, cv2.COLOR_RGB2GRAY)
        return self._gray

    @property
    def motion_gray_160(self) -> np.ndarray:
        if self._motion_gray is None:
            self._motion_gray = cv2.resize(self.gray, (160, 160), interpolation=cv2.INTER_LINEAR).astype(np.float32)
        return self._motion_gray

    @classmethod
    def from_pil(
        cls,
        im: Image.Image,
        *,
        heading_deg: float | None = None,
        heading_iou: float | None = None,
        camera_deg: float = -1.0,
        camera_snr: float = 0.0,
        detect_heading: bool = True,
        roi: tuple[int, int, int, int] | None = None,
    ) -> "MinimapFrame":
        mm_rgb = crop_minimap_fast(im, roi=roi, size=MM_SIZE)
        h_deg = -1.0 if heading_deg is None else float(heading_deg)
        h_iou = 0.0 if heading_iou is None else float(heading_iou)
        if detect_heading and (heading_deg is None or heading_iou is None):
            try:
                import observe as obs_mod  # type: ignore

                det_h, det_iou = obs_mod.detect_minimap_heading(im)
                if heading_deg is None:
                    h_deg = float(det_h)
                if heading_iou is None:
                    h_iou = float(det_iou)
            except Exception:
                pass
        return cls(
            mm_rgb=mm_rgb,
            heading_deg=h_deg,
            heading_iou=h_iou,
            camera_deg=camera_deg,
            camera_snr=camera_snr,
        )

    @classmethod
    def from_rgb(
        cls,
        mm_rgb: np.ndarray,
        *,
        heading_deg: float = -1.0,
        heading_iou: float = 1.0,
        camera_deg: float = -1.0,
        camera_snr: float = 0.0,
    ) -> "MinimapFrame":
        return cls(
            mm_rgb=mm_rgb,
            heading_deg=heading_deg,
            heading_iou=heading_iou,
            camera_deg=camera_deg,
            camera_snr=camera_snr,
        )
