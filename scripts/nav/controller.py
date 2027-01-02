"""Closed-loop Pure Pursuit local navigation controller with tiered memory recovery."""
from __future__ import annotations

import math
import time
from typing import Any

import numpy as np

from .adapter import FakeNavAdapter, NavAdapter
from .costmap import LocalCostmap
from .markers import estimate_minimap_motion
from .planner import (
    HeadingFilter,
    angle_diff_deg,
    compute_wall_tangent_peel,
    count_free_directions,
    heading_deg_between,
    plan_local_path,
)
from .telemetry import NavTelemetry
from .types import (
    ControllerConfig,
    MM_CENTER,
    MinimapFrame,
    NavGoal,
    NavStepResult,
    PathPlan,
    PlannerConfig,
)


class LocalNavController:
    """Backend-agnostic closed-loop local controller over `NavAdapter`.

    Features:
      - Large-angle in-place turns (`|err| > 35°`), medium-angle turn-while-walk
        (`10° < |err| <= 35°`), deadband straight (`<= 10°`).
      - 100~150ms sliced closed-loop movement with `[F]` prompt early brake and
        hard `is_blocked_f` safety stops.
      - Strictly separates unreadable minimap (`moved_px=None`) from terrain stall (`0px`).
      - Tiered memory recovery:
        1. Inject `ObstacleDisk` + block heading + immediate replan;
        2. Distance-field wall tangent peel (L/R alternating, optional `S+Shift` backoff);
        3. Breadcrumb stack backtrack to last junction;
        4. Return `status="need_teleport"` when local remedies are exhausted.
    """

    def __init__(
        self,
        adapter: NavAdapter,
        config: ControllerConfig | None = None,
        *,
        planner_config: PlannerConfig | None = None,
        costmap: LocalCostmap | None = None,
        heading_filter: HeadingFilter | None = None,
        telemetry: NavTelemetry | None = None,
    ) -> None:
        self.adapter = adapter
        self.config = config or ControllerConfig()
        self.planner_config = planner_config or PlannerConfig()
        self.costmap = costmap or LocalCostmap()
        self.heading_filter = heading_filter or HeadingFilter(
            jump_thresh_deg=self.planner_config.heading_jump_thresh_deg,
            snr_override=self.planner_config.heading_snr_override,
        )
        self.telemetry = telemetry

        self.step_idx = 0
        self.stall_streak = 0
        self.tangent_peels = 0
        self.backtracks = 0
        self.peel_dir = 1
        self.last_active_hdg: float | None = None
        self.last_plan: PathPlan | None = None
        self._prev_frame: MinimapFrame | None = None
        self._backtrack_target: tuple[float, float] | None = None

    def reset(self) -> None:
        self.costmap.reset()
        self.heading_filter.reset()
        self.stall_streak = 0
        self.tangent_peels = 0
        self.backtracks = 0
        self.last_active_hdg = None
        self.last_plan = None
        self._prev_frame = None
        self._backtrack_target = None

    def _to_local_goal(self, goal: NavGoal) -> tuple[NavGoal, float | None]:
        """Convert world-space `FakeNavAdapter` target to 200x200 minimap space if applicable."""
        if goal.target_xy is None:
            return goal, None
        if isinstance(self.adapter, FakeNavAdapter):
            dx = float(goal.target_xy[0]) - self.adapter.x
            dy = float(goal.target_xy[1]) - self.adapter.y
            dist = math.hypot(dx, dy)
            mm_x = MM_CENTER[0] + dx
            mm_y = MM_CENTER[1] + dy
            local_goal = NavGoal(
                kind=goal.kind,
                target_xy=(mm_x, mm_y),
                heading_deg=goal.heading_deg,
                radius=goal.radius,
                floor=goal.floor,
                f_targets=goal.f_targets,
                f_excludes=goal.f_excludes,
                has_portal_badge=goal.has_portal_badge,
                is_rim_clamped=(dist >= 66.0) or goal.is_rim_clamped,
            )
            return local_goal, dist
        dist = math.hypot(float(goal.target_xy[0]) - MM_CENTER[0], float(goal.target_xy[1]) - MM_CENTER[1])
        return goal, dist

    def _observe_and_fuse(self, raw_obs: Any) -> tuple[MinimapFrame | None, np.ndarray | None, float]:
        if isinstance(raw_obs, MinimapFrame):
            frame = raw_obs
            mm_walk = (
                self.adapter.last_walkable_crop
                if isinstance(self.adapter, FakeNavAdapter) and self.adapter.last_walkable_crop is not None
                else None
            )
            if mm_walk is None:
                import minimap_planner as mp  # type: ignore

                seg = mp.extract_walkable_mask(frame.mm_rgb, heading_deg=frame.heading_deg)
                mm_walk = seg["walkable"] if seg.get("has_geometry") else None
        else:
            import minimap_planner as mp  # type: ignore

            frame = MinimapFrame.from_pil(raw_obs, detect_heading=True)
            seg = mp.extract_walkable_mask(frame.mm_rgb, heading_deg=frame.heading_deg)
            mm_walk = seg["walkable"] if seg.get("has_geometry") else None

        if mm_walk is None or not np.any(mm_walk):
            return frame, None, -1.0

        self.costmap.update(mm_walk, step=self.step_idx)
        ang, _src, _conf = self.heading_filter.update(
            heading_deg=frame.heading_deg,
            heading_iou=frame.heading_iou,
            camera_deg=frame.camera_deg,
            camera_snr=frame.camera_snr,
        )
        return frame, mm_walk, ang

    def _apply_turn(self, cur_ang: float, desired_hdg: float, *, walk_mode: bool = False) -> tuple[float, bool]:
        """Turn toward `desired_hdg`. Returns `(commanded_deg, turned_inplace)`."""
        if cur_ang < 0.0:
            return 0.0, False
        err = angle_diff_deg(cur_ang, desired_hdg)
        if abs(err) <= self.config.deadband_deg:
            return 0.0, False
        if abs(err) > self.config.inplace_turn_deg:
            step_deg = max(-self.config.max_turn_deg, min(self.config.max_turn_deg, err * self.config.turn_gain))
            self.adapter.turn_deg(step_deg)
            self.heading_filter.predict(step_deg)
            return step_deg, True
        # Medium error (10°..35°): gentle turn pulse before/during walk slice
        step_deg = max(-25.0, min(25.0, err * 0.65))
        self.adapter.turn_deg(step_deg)
        self.heading_filter.predict(step_deg)
        return step_deg, False

    def _shift_from_last_move(self, mv: dict[str, Any], prev_frame: MinimapFrame | None, cur_frame: MinimapFrame | None) -> float | None:
        if "dx" in mv and "dy" in mv:
            dx = float(mv["dx"])
            dy = float(mv["dy"])
            self.costmap.shift(dx, dy)
            return math.hypot(dx, dy)
        moved = mv.get("moved_px")
        if moved is None:
            return None
        if prev_frame is not None and cur_frame is not None:
            vec = estimate_minimap_motion(prev_frame, cur_frame)
            if vec is not None:
                scale = 200.0 / 160.0
                self.costmap.shift(vec[0] * scale, vec[1] * scale)
                return math.hypot(vec[0] * scale, vec[1] * scale)
        return float(moved)

    def _recover_from_stall(self, cur_ang: float) -> NavStepResult:
        """Tiered memory recovery: obstacle disk -> tangent peel -> breadcrumb backtrack -> need_teleport."""
        blk_hdg = self.last_active_hdg if self.last_active_hdg is not None else cur_ang
        if blk_hdg >= 0.0:
            self.costmap.add_obstacle_heading(
                blk_hdg,
                dist_px=self.config.obstacle_inject_dist_px,
                radius=self.config.obstacle_inject_radius_px,
                ttl_steps=self.config.obstacle_ttl_steps,
                step=self.step_idx,
                reason="stall_hit",
            )
            self.costmap.record_blocked_heading(
                blk_hdg,
                ttl=self.config.blocked_heading_ttl_steps,
                reason="stall_hit",
            )

        # Tier 1: first stall just injects the obstacle disk and lets next step immediately replan.
        if self.stall_streak <= 1:
            return NavStepResult(
                status="blocked",
                action="inject_obstacle_replan",
                heading_deg=blk_hdg if blk_hdg >= 0 else None,
                debug={"stall_streak": self.stall_streak, "obstacles": len(self.costmap.obstacles)},
            )

        # Tier 2: wall-tangent peel (with short S+Shift backoff when jammed).
        if self.tangent_peels < self.config.max_tangent_peels:
            self.tangent_peels += 1
            dmap = self.costmap.effective_dist_map()
            tan_hdg = compute_wall_tangent_peel(dmap, (float(self.costmap.center[0]), float(self.costmap.center[1])), prefer_dir=self.peel_dir)
            dir_lbl = "R" if self.peel_dir > 0 else "L"
            self.peel_dir = -self.peel_dir
            self.adapter.key_hold("s+shift", hold_ms=self.config.backoff_hold_ms, post_ms=80)
            if isinstance(self.adapter, FakeNavAdapter):
                self.costmap.shift(self.adapter.last_dx, self.adapter.last_dy)
            if tan_hdg is not None and cur_ang >= 0.0:
                delta = angle_diff_deg(cur_ang, tan_hdg)
                turn = max(-self.config.max_turn_deg, min(self.config.max_turn_deg, delta))
                self.adapter.turn_deg(turn)
                self.heading_filter.predict(turn)
                self.last_active_hdg = tan_hdg
            else:
                turn = self.config.backoff_turn_deg * (-self.peel_dir)
                self.adapter.turn_deg(turn)
                self.heading_filter.predict(turn)
            mv = self.adapter.move_slice("w+shift", 300, stop_on_f=True, stop_on_stall=True)
            if isinstance(self.adapter, FakeNavAdapter):
                self.costmap.shift(self.adapter.last_dx, self.adapter.last_dy)
            return NavStepResult(
                status="moving",
                action=f"tangent_peel_{dir_lbl}",
                moved_px=float(mv.get("moved_px") or 0.0),
                heading_deg=tan_hdg,
                debug={"peel": self.tangent_peels, "obstacles": len(self.costmap.obstacles)},
            )

        # Tier 3: breadcrumb backtrack to previous junction.
        if self.backtracks < self.config.max_backtracks:
            node = self.costmap.breadcrumbs.pop_to_junction(min_free_dirs=2)
            if node is None:
                node = self.costmap.breadcrumbs.pop_to_junction(min_free_dirs=1)
            if node is not None:
                self.backtracks += 1
                self.costmap.mark_visited(amount=2.5, radius=9.0)
                cx, cy = self.costmap.center
                self._backtrack_target = self.costmap.grid_to_mm(node.x, node.y)
                bt_hdg = heading_deg_between((cx, cy), (node.x, node.y))
                if cur_ang >= 0.0:
                    d_ang = angle_diff_deg(cur_ang, bt_hdg)
                    self.adapter.turn_deg(max(-self.config.max_turn_deg, min(self.config.max_turn_deg, d_ang)))
                    self.heading_filter.predict(d_ang)
                mv = self.adapter.move_slice("w+shift", 450, stop_on_f=True, stop_on_stall=True)
                if isinstance(self.adapter, FakeNavAdapter):
                    self.costmap.shift(self.adapter.last_dx, self.adapter.last_dy)
                self.stall_streak = 0
                return NavStepResult(
                    status="moving",
                    action="breadcrumb_backtrack",
                    moved_px=float(mv.get("moved_px") or 0.0),
                    heading_deg=round(bt_hdg, 1),
                    debug={"backtracks": self.backtracks},
                )

        # Tier 4: exhausted local recovery -> escalate to teleport/upper layer.
        return NavStepResult(
            status="need_teleport",
            action="local_recovery_exhausted",
            heading_deg=blk_hdg if blk_hdg >= 0 else None,
            debug={
                "stall_streak": self.stall_streak,
                "tangent_peels": self.tangent_peels,
                "backtracks": self.backtracks,
            },
        )

    def step(self, goal: NavGoal, *, combo: str = "w+shift", portal_icons: list[dict[str, Any]] | None = None) -> NavStepResult:
        t0 = time.perf_counter()
        self.step_idx += 1
        self.costmap.tick()

        local_goal, dist_to_goal = self._to_local_goal(goal)
        if goal.kind == "point" and dist_to_goal is not None and dist_to_goal <= max(goal.radius, self.config.arrival_radius_px):
            return NavStepResult(
                status="arrived",
                action="arrived",
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                debug={"dist_px": round(dist_to_goal, 2)},
            )

        raw_obs = self.adapter.capture()
        frame, mm_walk, cur_ang = self._observe_and_fuse(raw_obs)
        if mm_walk is None:
            return NavStepResult(
                status="no_geometry",
                action="wait_geometry",
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
            )

        # Mark current position visited & record breadcrumb if at a junction/spaced enough.
        self.costmap.mark_visited(amount=0.8, radius=5.0)
        free_dirs = count_free_directions(self.costmap.effective_walkable(), self.costmap.center)
        self.costmap.breadcrumbs.push(
            float(self.costmap.center[0]),
            float(self.costmap.center[1]),
            heading_deg=cur_ang,
            free_dirs=free_dirs,
            step=self.step_idx,
        )

        # Handle active backtrack target if set.
        active_goal = local_goal
        if self._backtrack_target is not None:
            bx, by = self._backtrack_target
            if math.hypot(bx - MM_CENTER[0], by - MM_CENTER[1]) <= 8.0:
                self._backtrack_target = None

        plan = plan_local_path(
            self.costmap,
            active_goal,
            portal_icons=portal_icons,
            config=self.planner_config,
        )
        self.last_plan = plan

        if plan.heading_deg is None:
            res = NavStepResult(
                status="need_teleport" if self.stall_streak >= 2 else "blocked",
                action=plan.mode,
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                debug={"plan_mode": plan.mode},
            )
            if self.telemetry is not None:
                self.telemetry.record({"step": self.step_idx, "status": res.status, "action": res.action})
            return res

        desired_hdg = float(plan.heading_deg)
        self.last_active_hdg = desired_hdg
        cmd_turn, turned_inplace = self._apply_turn(cur_ang, desired_hdg)
        if turned_inplace:
            # Large heading error: finish turning before sprinting to prevent scraping walls.
            res = NavStepResult(
                status="moving",
                action=f"turn_inplace({cmd_turn:+.1f})",
                heading_deg=desired_hdg,
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                debug={"plan_mode": plan.mode, "err": round(angle_diff_deg(cur_ang, desired_hdg), 1)},
            )
            if self.telemetry is not None:
                self.telemetry.record({"step": self.step_idx, "status": res.status, "action": res.action, "hdg": desired_hdg})
            return res

        # Determine bounded slice duration.
        slice_ms = self.config.max_sprint_ms
        if plan.mode == "astar" and dist_to_goal is not None:
            est_ms = int(round((dist_to_goal / max(1.0, self.config.px_per_sec)) * 1000.0))
            slice_ms = max(self.config.slice_ms, min(self.config.max_sprint_ms, est_ms))

        mv = self.adapter.move_slice(
            combo,
            slice_ms,
            stop_on_f=True,
            f_targets=goal.f_targets,
            f_excludes=goal.f_excludes,
            stop_on_stall=True,
            stall_min_px=self.config.stall_min_px,
            stall_patience=self.config.stall_patience,
            is_blocked_f_fn=self.adapter.is_blocked_f,
            anchor_im=raw_obs,
        )
        stopped_tag = str(mv.get("stopped") or "TIME_UP")
        moved_est = self._shift_from_last_move(mv, self._prev_frame, frame)
        self._prev_frame = frame

        if stopped_tag == "F_BLOCKED":
            res = NavStepResult(
                status="stopped",
                action="f_blocked",
                moved_px=float(moved_est or 0.0),
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                f_text=mv.get("f_text"),
                heading_deg=desired_hdg,
                debug={"blocked_keyword": mv.get("blocked_keyword"), "plan_mode": plan.mode},
            )
        elif stopped_tag == "F_PROMPT":
            res = NavStepResult(
                status="f_match",
                action="f_prompt_brake",
                moved_px=float(moved_est or 0.0),
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                f_text=mv.get("f_text"),
                heading_deg=desired_hdg,
                debug={"plan_mode": plan.mode},
            )
        elif moved_est is None:
            # Unreadable minimap != wall hit (preserve pc-freeze-guard semantics).
            res = NavStepResult(
                status="freeze_suspected",
                action="mm_unreadable_hold",
                moved_px=0.0,
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                heading_deg=desired_hdg,
                debug={"plan_mode": plan.mode},
            )
        elif stopped_tag == "STALL_EARLY" or moved_est < self.config.stall_min_px:
            self.stall_streak += 1
            res = self._recover_from_stall(cur_ang)
            res.elapsed_ms = int((time.perf_counter() - t0) * 1000)
        else:
            self.stall_streak = 0
            self.tangent_peels = 0
            res = NavStepResult(
                status="moving",
                action=f"move_{plan.mode}",
                moved_px=round(float(moved_est), 2),
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                heading_deg=desired_hdg,
                debug={"plan_mode": plan.mode, "turn": round(cmd_turn, 1), "batches": mv.get("batches", 0)},
            )

        if self.telemetry is not None:
            self.telemetry.record(
                {
                    "step": self.step_idx,
                    "status": res.status,
                    "action": res.action,
                    "moved_px": res.moved_px,
                    "hdg": res.heading_deg,
                    "ms": res.elapsed_ms,
                }
            )
        return res

    def navigate_to(
        self,
        goal: NavGoal,
        *,
        max_steps: int = 80,
        max_s: float = 30.0,
        combo: str = "w+shift",
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        last_res: NavStepResult | None = None
        steps_used = 0
        history: list[dict[str, Any]] = []
        for _ in range(int(max_steps)):
            if (time.perf_counter() - t0) >= float(max_s):
                break
            steps_used += 1
            last_res = self.step(goal, combo=combo)
            history.append({"step": steps_used, "status": last_res.status, "action": last_res.action, "moved_px": last_res.moved_px})
            if last_res.status in ("arrived", "f_match", "need_teleport", "stopped"):
                break
        final_status = last_res.status if last_res is not None else "stopped"
        return {
            "status": final_status,
            "steps_used": steps_used,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "last_action": last_res.action if last_res is not None else None,
            "f_text": last_res.f_text if last_res is not None else None,
            "history": history[-20:],
        }
