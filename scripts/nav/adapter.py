"""Backend-agnostic navigation adapters (`NavAdapter`, PCBridge, Win32, Fake)."""
from __future__ import annotations

import math
from typing import Any, Protocol, runtime_checkable

import cv2
import numpy as np
from PIL import Image

from .types import MM_CENTER, MM_INNER_RADIUS, MM_SIZE, MinimapFrame


@runtime_checkable
class NavAdapter(Protocol):
    def capture(self) -> Any: ...
    def screen_size(self) -> tuple[int, int]: ...
    def focus(self) -> None: ...
    def neutral(self) -> Any: ...
    def note(self, msg: str, *, state: str = "", reason: str = "") -> None: ...
    def key_hold(self, combo: str, hold_ms: int = 80, post_ms: int = 80) -> Any: ...
    def move_slice(
        self,
        combo: str,
        max_ms: int,
        *,
        stop_on_f: bool = True,
        f_targets: tuple[str, ...] = (),
        f_excludes: tuple[str, ...] = (),
        stop_on_stall: bool = True,
        stall_check_interval_ms: int = 250,
        stall_min_px: float = 1.5,
        stall_patience: int = 2,
        f_check_fn: Any | None = None,
        motion_fn: Any | None = None,
        is_blocked_f_fn: Any | None = None,
        anchor_im: Any | None = None,
    ) -> dict[str, Any]: ...
    def turn_deg(self, deg: float) -> dict[str, Any]: ...
    def click_at(self, x: int, y: int, post_ms: int = 120) -> Any: ...
    def drag(self, x1: int, y1: int, x2: int, y2: int, dur_ms: int = 320, post_ms: int = 120) -> Any: ...
    def scroll_at(self, x: int, y: int, delta: int, repeats: int = 1) -> Any: ...
    def detect_f(self, im: Any) -> tuple[bool, str]: ...
    def is_blocked_f(self, text: str) -> tuple[bool, str]: ...
    def teleport_quest_goto(self) -> dict[str, Any]: ...
    def teleport_nearest_anchor(self) -> dict[str, Any]: ...


class PCBridgeNavAdapter:
    """Wraps `pc_bridge` + `nav_pc_bridge` (preserving `TURN_FLICK_MAX_PX=360` segmented turns)."""

    def __init__(self, client: Any, *, px_per_deg: float | None = None) -> None:
        from backends import nav_pc_bridge  # type: ignore

        self.client = client
        self._npb = nav_pc_bridge
        self.px_per_deg = float(px_per_deg) if px_per_deg is not None else float(nav_pc_bridge.load_px_per_deg())
        self.last_image: Image.Image | None = None

    def capture(self) -> Image.Image:
        im = self.client.capture_pil_image()
        self.last_image = im
        return im

    def screen_size(self) -> tuple[int, int]:
        if self.last_image is not None:
            return self.last_image.size
        im = self.capture()
        return im.size

    def focus(self) -> None:
        if hasattr(self.client, "ensure_can_control"):
            self.client.ensure_can_control()

    def neutral(self) -> Any:
        return self.client.neutral()

    def note(self, msg: str, *, state: str = "", reason: str = "") -> None:
        if hasattr(self.client, "note"):
            self.client.note(msg, state=state, reason=reason)

    def key_hold(self, combo: str, hold_ms: int = 80, post_ms: int = 80) -> Any:
        return self.client.key_hold(combo, hold_ms=hold_ms, post_ms=post_ms)

    def move_slice(
        self,
        combo: str,
        max_ms: int,
        *,
        stop_on_f: bool = True,
        f_targets: tuple[str, ...] = (),
        f_excludes: tuple[str, ...] = (),
        stop_on_stall: bool = True,
        stall_check_interval_ms: int = 250,
        stall_min_px: float = 1.5,
        stall_patience: int = 2,
        f_check_fn: Any | None = None,
        motion_fn: Any | None = None,
        is_blocked_f_fn: Any | None = None,
        anchor_im: Any | None = None,
    ) -> dict[str, Any]:
        return self._npb._move_loop(
            self.client,
            combo,
            int(max_ms),
            stop_on_f=stop_on_f,
            f_targets=list(f_targets) if f_targets else None,
            f_excludes=list(f_excludes) if f_excludes else None,
            stop_on_stall=stop_on_stall,
            stall_check_interval_ms=stall_check_interval_ms,
            stall_min_px=stall_min_px,
            stall_patience=stall_patience,
            f_check_fn=f_check_fn,
            motion_fn=motion_fn,
            is_blocked_f_fn=is_blocked_f_fn,
            anchor_im=anchor_im,
        )

    def turn_deg(self, deg: float) -> dict[str, Any]:
        return self._npb._turn_deg(self.client, float(deg), self.px_per_deg)

    def click_at(self, x: int, y: int, post_ms: int = 120) -> Any:
        return self.client.click_at(int(x), int(y), post_ms=post_ms)

    def drag(self, x1: int, y1: int, x2: int, y2: int, dur_ms: int = 320, post_ms: int = 120) -> Any:
        return self.client.drag(int(x1), int(y1), int(x2), int(y2), dur_ms=dur_ms, post_ms=post_ms)

    def scroll_at(self, x: int, y: int, delta: int, repeats: int = 1) -> Any:
        return self.client.scroll_at(int(x), int(y), int(delta), repeats=repeats)

    def detect_f(self, im: Any) -> tuple[bool, str]:
        import observe as obs_mod  # type: ignore

        has_f, _ = obs_mod.detect_f_prompt(im)
        if not has_f:
            return False, ""
        txt = (obs_mod.ocr_f_prompt_text(im) or "") if hasattr(obs_mod, "ocr_f_prompt_text") else ""
        return True, txt

    def is_blocked_f(self, text: str) -> tuple[bool, str]:
        import ui_coords  # type: ignore

        blocked, kw = ui_coords.is_blocked_text(text)
        return bool(blocked), str(kw or "")

    def teleport_quest_goto(self) -> dict[str, Any]:
        import tools.teleport as tp_mod  # type: ignore

        return tp_mod.teleport_via_quest_goto()

    def teleport_nearest_anchor(self) -> dict[str, Any]:
        return {"ok": False, "reason": "not_implemented_in_phase1"}


class Win32NavAdapter:
    """Thin lazy-loading wrapper over `scripts/nav_ctrl.py` (safe to import on Linux)."""

    def __init__(self) -> None:
        self._nav_ctrl: Any = None

    def _nc(self) -> Any:
        if self._nav_ctrl is None:
            import nav_ctrl  # type: ignore

            self._nav_ctrl = nav_ctrl
        return self._nav_ctrl

    def capture(self) -> Image.Image:
        from win_capture import FastScreenGrabber  # type: ignore

        return FastScreenGrabber().grab_pil()

    def screen_size(self) -> tuple[int, int]:
        return self.capture().size

    def focus(self) -> None:
        self._nc().ensure_can_control()

    def neutral(self) -> Any:
        return self._nc().release_all_keys() if hasattr(self._nc(), "release_all_keys") else None

    def note(self, msg: str, *, state: str = "", reason: str = "") -> None:
        pass

    def key_hold(self, combo: str, hold_ms: int = 80, post_ms: int = 80) -> Any:
        return self._nc().key_hold(combo, hold_ms)

    def move_slice(
        self,
        combo: str,
        max_ms: int,
        *,
        stop_on_f: bool = True,
        f_targets: tuple[str, ...] = (),
        f_excludes: tuple[str, ...] = (),
        stop_on_stall: bool = True,
        stall_check_interval_ms: int = 250,
        stall_min_px: float = 1.5,
        stall_patience: int = 2,
        f_check_fn: Any | None = None,
        motion_fn: Any | None = None,
        is_blocked_f_fn: Any | None = None,
        anchor_im: Any | None = None,
    ) -> dict[str, Any]:
        mv = self._nc().smart_move_loop(
            combo=combo,
            max_ms=int(max_ms),
            poll_ms=80,
            stop_on_f=stop_on_f,
            f_targets=list(f_targets) if f_targets else None,
            f_excludes=list(f_excludes) if f_excludes else None,
            anti_stuck=False,
        )
        # Normalize stopped tags to PCBridgeNavAdapter conventions.
        stopped = str(mv.get("stopped") or "TIME_UP")
        if stopped == "F_TEXT_MATCH":
            stopped = "F_PROMPT"
        elif stopped == "STUCK_EXHAUSTED":
            stopped = "STALL_EARLY"
        return {
            "combo": combo,
            "batches": int(mv.get("batches", 1)),
            "elapsed_ms": int(mv.get("elapsed_ms", 0)),
            "stopped": stopped,
            "f_text": mv.get("f_text"),
            "blocked_keyword": None,
            "moved_px": float(mv.get("moved_px", 0.0)),
            "last_frame": None,
        }

    def turn_deg(self, deg: float) -> dict[str, Any]:
        self._nc().turn_deg(float(deg))
        return {"deg": float(deg)}

    def click_at(self, x: int, y: int, post_ms: int = 120) -> Any:
        return self._nc().click_at(int(x), int(y))

    def drag(self, x1: int, y1: int, x2: int, y2: int, dur_ms: int = 320, post_ms: int = 120) -> Any:
        return self._nc().drag_mouse(int(x1), int(y1), int(x2), int(y2), dur_ms)

    def scroll_at(self, x: int, y: int, delta: int, repeats: int = 1) -> Any:
        return self._nc().scroll_at(int(x), int(y), int(delta))

    def detect_f(self, im: Any) -> tuple[bool, str]:
        import observe as obs_mod  # type: ignore

        has_f, _ = obs_mod.detect_f_prompt(im)
        if not has_f:
            return False, ""
        return True, (obs_mod.ocr_f_prompt_text(im) or "")

    def is_blocked_f(self, text: str) -> tuple[bool, str]:
        import ui_coords  # type: ignore

        blocked, kw = ui_coords.is_blocked_text(text)
        return bool(blocked), str(kw or "")

    def teleport_quest_goto(self) -> dict[str, Any]:
        return {"ok": False, "reason": "not_implemented"}

    def teleport_nearest_anchor(self) -> dict[str, Any]:
        return {"ok": False, "reason": "not_implemented"}


class FakeNavAdapter:
    """Pure in-memory 2D grid simulator implementing `NavAdapter` for offline stress tests.

    Supports separate `minimap_walkable` (perceived) and `physics_walkable` (actual)
    layers so invisible 3D obstacles (tree roots/railings) can be tested rigorously.
    """

    def __init__(
        self,
        minimap_walkable: np.ndarray,
        start_xy: tuple[float, float],
        *,
        heading_deg: float = 0.0,
        physics_walkable: np.ndarray | None = None,
        f_zones: list[dict[str, Any]] | None = None,
        px_per_sec: float = 22.0,
        blocked_keywords: tuple[str, ...] = ("跃迁", "商城", "充值", "删除"),
        heading_noise_deg: float = 0.0,
    ) -> None:
        self.minimap_walkable = minimap_walkable.astype(bool)
        self.physics_walkable = (physics_walkable if physics_walkable is not None else minimap_walkable).astype(bool)
        self.h, self.w = self.minimap_walkable.shape[:2]
        self.x = float(start_xy[0])
        self.y = float(start_xy[1])
        self.heading_deg = float(heading_deg) % 360.0
        self.camera_deg = self.heading_deg
        self.px_per_sec = float(px_per_sec)
        self.f_zones = list(f_zones or [])
        self.blocked_keywords = tuple(blocked_keywords)
        self.heading_noise_deg = float(heading_noise_deg)

        # Telemetry / verification counters
        self.trajectory: list[tuple[float, float]] = [(self.x, self.y)]
        self.wall_hits = 0
        self.turn_deg_total = 0.0
        self.f_hits: list[str] = []
        self.blocked_f_hits: list[str] = []
        self.notes: list[str] = []
        self.last_dx = 0.0
        self.last_dy = 0.0
        self.last_walkable_crop: np.ndarray | None = None

    def crop_walkable_centered(self) -> np.ndarray:
        """Return a `200x200` boolean minimap slice centered on the player `(x, y)`."""
        half = MM_SIZE // 2
        out = np.zeros((MM_SIZE, MM_SIZE), dtype=bool)
        px, py = int(round(self.x)), int(round(self.y))
        src_x1 = max(0, px - half)
        src_x2 = min(self.w, px + half)
        src_y1 = max(0, py - half)
        src_y2 = min(self.h, py + half)
        dst_x1 = src_x1 - (px - half)
        dst_y1 = src_y1 - (py - half)
        dst_x2 = dst_x1 + (src_x2 - src_x1)
        dst_y2 = dst_y1 + (src_y2 - src_y1)
        if src_x2 > src_x1 and src_y2 > src_y1:
            out[dst_y1:dst_y2, dst_x1:dst_x2] = self.minimap_walkable[src_y1:src_y2, src_x1:src_x2]
        self.last_walkable_crop = out
        return out

    def capture(self) -> MinimapFrame:
        wcrop = self.crop_walkable_centered()
        mm_rgb = np.zeros((MM_SIZE, MM_SIZE, 3), dtype=np.uint8)
        mm_rgb[wcrop] = (75, 82, 92)
        mm_rgb[~wcrop] = (28, 30, 36)
        return MinimapFrame.from_rgb(
            mm_rgb,
            heading_deg=self.heading_deg,
            heading_iou=0.92,
            camera_deg=self.camera_deg,
            camera_snr=7.5,
        )

    def screen_size(self) -> tuple[int, int]:
        return (1920, 1080)

    def focus(self) -> None:
        pass

    def neutral(self) -> dict[str, Any]:
        return {"ok": True}

    def note(self, msg: str, *, state: str = "", reason: str = "") -> None:
        self.notes.append(f"{state}:{msg}:{reason}")

    def key_hold(self, combo: str, hold_ms: int = 80, post_ms: int = 80) -> dict[str, Any]:
        tokens = {t.strip() for t in combo.lower().split("+") if t.strip()}
        dist = self.px_per_sec * (max(0, int(hold_ms)) / 1000.0)
        if "s" in tokens and "shift" in tokens:
            mv_hdg = (self.heading_deg + 180.0) % 360.0
            dist *= 0.85
        elif "s" in tokens:
            mv_hdg = (self.heading_deg + 180.0) % 360.0
            dist *= 0.65
        elif "w" in tokens:
            mv_hdg = self.heading_deg
            if "shift" not in tokens:
                dist *= 0.65
        else:
            return {"moved_px": 0.0}
        moved = self._advance(mv_hdg, dist)
        return {"moved_px": moved}

    def _advance(self, heading_deg: float, dist_px: float) -> float:
        rad = math.radians(float(heading_deg))
        vx = math.sin(rad)
        vy = -math.cos(rad)
        steps = max(1, int(math.ceil(dist_px * 2.0)))
        step_d = dist_px / steps
        start_x, start_y = self.x, self.y
        hit_wall = False
        for _ in range(steps):
            nx = self.x + vx * step_d
            ny = self.y + vy * step_d
            ix, iy = int(round(nx)), int(round(ny))
            if 0 <= ix < self.w and 0 <= iy < self.h and bool(self.physics_walkable[iy, ix]):
                self.x = nx
                self.y = ny
            else:
                hit_wall = True
                break
        dx = self.x - start_x
        dy = self.y - start_y
        self.last_dx = dx
        self.last_dy = dy
        moved = math.hypot(dx, dy)
        if hit_wall:
            self.wall_hits += 1
        self.trajectory.append((self.x, self.y))
        return moved

    def _check_f_zones(self) -> str | None:
        for z in self.f_zones:
            zx, zy = z["xy"]
            zr = float(z.get("radius", 6.0))
            if math.hypot(self.x - zx, self.y - zy) <= zr:
                return str(z["text"])
        return None

    def move_slice(
        self,
        combo: str,
        max_ms: int,
        *,
        stop_on_f: bool = True,
        f_targets: tuple[str, ...] = (),
        f_excludes: tuple[str, ...] = (),
        stop_on_stall: bool = True,
        stall_check_interval_ms: int = 250,
        stall_min_px: float = 1.5,
        stall_patience: int = 2,
        f_check_fn: Any | None = None,
        motion_fn: Any | None = None,
        is_blocked_f_fn: Any | None = None,
        anchor_im: Any | None = None,
    ) -> dict[str, Any]:
        tokens = {t.strip() for t in combo.lower().split("+") if t.strip()}
        mv_hdg = (self.heading_deg + 180.0) % 360.0 if "s" in tokens else self.heading_deg
        speed = self.px_per_sec * (1.0 if "shift" in tokens else 0.65)
        slice_ms = 150
        batches = max(1, (int(max_ms) + slice_ms - 1) // slice_ms)
        total_moved = 0.0
        elapsed = 0
        stopped = "TIME_UP"
        f_text: str | None = None
        blocked_kw: str | None = None
        low_streak = 0
        used_batches = 0
        start_x, start_y = self.x, self.y

        for _ in range(batches):
            used_batches += 1
            step_moved = self._advance(mv_hdg, speed * (slice_ms / 1000.0))
            total_moved += step_moved
            elapsed += slice_ms
            if stop_on_f:
                txt = self._check_f_zones()
                if txt is not None:
                    blocked, kw = self.is_blocked_f(txt)
                    if blocked:
                        self.blocked_f_hits.append(txt)
                        stopped = "F_BLOCKED"
                        f_text = txt
                        blocked_kw = kw
                        break
                    if f_excludes and any(ex in txt for ex in f_excludes):
                        pass
                    elif (not f_targets) or ("*" in f_targets) or any(tg in txt for tg in f_targets):
                        self.f_hits.append(txt)
                        stopped = "F_PROMPT"
                        f_text = txt
                        break
            if stop_on_stall:
                if step_moved < max(0.3, float(stall_min_px) * 0.45):
                    low_streak += 1
                    if low_streak >= max(1, int(stall_patience)):
                        stopped = "STALL_EARLY"
                        break
                else:
                    low_streak = 0

        self.last_dx = self.x - start_x
        self.last_dy = self.y - start_y
        return {
            "combo": combo,
            "batches": used_batches,
            "elapsed_ms": elapsed,
            "stopped": stopped,
            "f_text": f_text,
            "blocked_keyword": blocked_kw,
            "moved_px": round(total_moved, 2),
            "dx": round(self.last_dx, 2),
            "dy": round(self.last_dy, 2),
            "last_frame": None,
        }

    def turn_deg(self, deg: float) -> dict[str, Any]:
        d = float(deg)
        self.heading_deg = (self.heading_deg + d) % 360.0
        self.camera_deg = self.heading_deg
        self.turn_deg_total += abs(d)
        return {"deg": round(d, 1)}

    def click_at(self, x: int, y: int, post_ms: int = 120) -> dict[str, Any]:
        return {"ok": True}

    def drag(self, x1: int, y1: int, x2: int, y2: int, dur_ms: int = 320, post_ms: int = 120) -> dict[str, Any]:
        return {"ok": True}

    def scroll_at(self, x: int, y: int, delta: int, repeats: int = 1) -> dict[str, Any]:
        return {"ok": True}

    def detect_f(self, im: Any) -> tuple[bool, str]:
        txt = self._check_f_zones()
        return (txt is not None, txt or "")

    def is_blocked_f(self, text: str) -> tuple[bool, str]:
        t = str(text or "")
        for kw in self.blocked_keywords:
            if kw in t:
                return True, kw
        return False, ""

    def teleport_quest_goto(self) -> dict[str, Any]:
        return {"ok": False, "reason": "fake_adapter"}

    def teleport_nearest_anchor(self) -> dict[str, Any]:
        return {"ok": False, "reason": "fake_adapter"}
