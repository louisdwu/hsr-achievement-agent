"""Offline unit tests for the Amphoreus navigation rework.

Covers the five behaviours the rework introduced:
  1. steering-mode selection (right stick is dead on `android_scrcpy`)
  2. left-stick turn duration maths (positive/negative, clamping, dead-band)
  3. quest-marker pixel -> normalized minimap coordinate conversion
  4. planner failure falls back to the plain straight-line dash
  5. stuck recovery via teleport, including the retry cap
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
TOOLS_DIR = SCRIPTS_DIR / "tools"
for p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import auto_story  # noqa: E402
import steer_probe  # noqa: E402


class TestSteerModeSelection(unittest.TestCase):
    """(1) Which steering channel gets used."""

    def test_explicit_calibration_wins(self):
        cal = {"steer_mode": "left_stick"}
        self.assertEqual(steer_probe.resolve_steer_mode(cal, None), "left_stick")
        self.assertEqual(
            steer_probe.resolve_steer_mode(cal, {"right_stick_effective": True}),
            "left_stick",
        )

    def test_probe_decides_when_calibration_is_silent(self):
        self.assertEqual(
            steer_probe.resolve_steer_mode({}, {"right_stick_effective": True}),
            steer_probe.STEER_MODE_RIGHT,
        )
        self.assertEqual(
            steer_probe.resolve_steer_mode({}, {"right_stick_effective": False}),
            steer_probe.STEER_MODE_LEFT,
        )

    def test_no_probe_keeps_historical_default(self):
        self.assertEqual(steer_probe.resolve_steer_mode({}, None), steer_probe.STEER_MODE_RIGHT)

    def test_auto_story_turn_step_uses_left_stick_axis(self):
        """On Android the turn must go through lx, never rx."""
        fake_b = mock.MagicMock()
        cal = {"left_stick_magnitude": 32000, "left_stick_deg_per_sec": 60.0}
        with mock.patch.object(auto_story.time, "sleep"):
            ms = auto_story._turn_step(fake_b, 30.0, cal, steer_probe.STEER_MODE_LEFT)
        self.assertGreater(ms, 0)
        args = fake_b.pad_stick.call_args_list[0].args
        self.assertEqual(args[0], 32000)   # lx positive -> clockwise
        self.assertEqual(args[2], 0)       # rx unused
        self.assertEqual(args[4], ms)

    def test_auto_story_turn_step_left_stick_negative(self):
        fake_b = mock.MagicMock()
        cal = {"left_stick_magnitude": 32000, "left_stick_deg_per_sec": 60.0}
        with mock.patch.object(auto_story.time, "sleep"):
            auto_story._turn_step(fake_b, -30.0, cal, steer_probe.STEER_MODE_LEFT)
        args = fake_b.pad_stick.call_args_list[0].args
        self.assertEqual(args[0], -32000)  # lx negative -> counter-clockwise


class TestLeftStickTurnMath(unittest.TestCase):
    """(2) Duration maths for the left-stick push."""

    CAL = {"left_stick_magnitude": 32000, "left_stick_deg_per_sec": 60.0}

    def test_positive_and_negative_are_symmetric(self):
        pos = steer_probe.compute_stick_turn(30.0, self.CAL, steer_probe.STEER_MODE_LEFT)
        neg = steer_probe.compute_stick_turn(-30.0, self.CAL, steer_probe.STEER_MODE_LEFT)
        self.assertEqual(pos.axis, "lx")
        self.assertEqual(neg.axis, "lx")
        self.assertEqual(pos.ms, neg.ms)
        self.assertEqual(pos.magnitude, 32000)
        self.assertEqual(neg.magnitude, -32000)

    def test_duration_matches_rate(self):
        turn = steer_probe.compute_stick_turn(60.0, self.CAL, steer_probe.STEER_MODE_LEFT)
        self.assertEqual(turn.ms, 1000)  # 60 deg / 60 deg/s = 1s

    def test_duration_is_clamped(self):
        # A high turn rate makes the raw duration fall below the lower clamp.
        fast = {"left_stick_magnitude": 32000, "left_stick_deg_per_sec": 400.0}
        tiny = steer_probe.compute_stick_turn(7.0, fast, steer_probe.STEER_MODE_LEFT)
        self.assertEqual(tiny.ms, steer_probe.LEFT_TURN_MS_MIN)
        huge = steer_probe.compute_stick_turn(360.0, self.CAL, steer_probe.STEER_MODE_LEFT)
        self.assertEqual(huge.ms, steer_probe.LEFT_TURN_MS_MAX)

    def test_tiny_angle_does_not_move(self):
        turn = steer_probe.compute_stick_turn(2.0, self.CAL, steer_probe.STEER_MODE_LEFT)
        self.assertEqual(turn.axis, "none")
        self.assertEqual(turn.magnitude, 0)
        self.assertEqual(turn.ms, 0)

    def test_right_stick_keeps_legacy_damped_behaviour(self):
        cal = {"deg_per_sec_cw": 152.0, "deg_per_sec_ccw": 152.0, "right_stick_magnitude": 32000}
        turn = steer_probe.compute_stick_turn(90.0, cal, steer_probe.STEER_MODE_RIGHT)
        # Legacy formula: eff_rate = max(152*1.9, 290) = 290, gain 0.68 -> 61.2 deg -> 211 ms
        self.assertEqual(turn.axis, "rx")
        self.assertEqual(turn.ms, 211)
        self.assertEqual(turn.magnitude, 32000)

    def test_unknown_mode_rejected(self):
        with self.assertRaises(ValueError):
            steer_probe.compute_stick_turn(30.0, self.CAL, "joystick")

    def test_closed_loop_stops_when_aligned(self):
        """A camera already on target must not be pushed at all."""
        fake_b = mock.MagicMock()
        cal = {"left_stick_magnitude": 32000, "left_stick_deg_per_sec": 60.0}
        with mock.patch.object(auto_story.time, "sleep"):
            res = auto_story._steer_closed_loop(fake_b, 90.0, 90.0, cal, steer_probe.STEER_MODE_LEFT)
        self.assertEqual(res["turn_ms"], 0)
        fake_b.pad_stick.assert_not_called()

    def test_closed_loop_corrects_residual_error(self):
        """The camera lags on Android: a second corrective push must be issued."""
        fake_b = mock.MagicMock()
        fake_b.capture_pil_image.return_value = mock.MagicMock()
        cal = {"left_stick_magnitude": 32000, "left_stick_deg_per_sec": 60.0}
        # After push 1 the camera sits at 112 deg (12 deg residual); the stable
        # reader confirms it with two agreeing frames; after push 2 it reaches 100.
        readings = [112.0, 112.0, 100.0, 100.0]

        def _cam(_im):
            return (readings.pop(0) if readings else 100.0), 10.0

        with (
            mock.patch.object(auto_story.time, "sleep"),
            mock.patch.object(auto_story.obs_mod, "detect_minimap_camera", side_effect=_cam),
        ):
            # Target 100 deg, camera starts at 130 deg (30 deg off).
            res = auto_story._steer_closed_loop(fake_b, 100.0, 130.0, cal, steer_probe.STEER_MODE_LEFT)
        # After the first push the camera is still 12 deg off -> a second push.
        self.assertEqual(fake_b.pad_stick.call_count, 2)
        self.assertGreater(res["turn_ms"], 0)
        self.assertAlmostEqual(res["final_cam"], 100.0)


class TestMarkerToNormalized(unittest.TestCase):
    """(3) Quest-marker pixel -> planner normalized space."""

    def test_screen_px_to_normalized_uses_roi(self):
        import minimap_planner as mp

        roi = (14, 22, 174, 182)  # Android gamepad minimap box
        nx, ny = mp.screen_px_to_normalized(14, 22, roi)
        self.assertAlmostEqual(nx, 0.0)
        self.assertAlmostEqual(ny, 0.0)
        nx, ny = mp.screen_px_to_normalized(174, 182, roi)
        self.assertAlmostEqual(nx, 200.0)
        self.assertAlmostEqual(ny, 200.0)
        # Centre of the ROI maps to the centre of the 200x200 planner space.
        nx, ny = mp.screen_px_to_normalized(94, 102, roi)
        self.assertAlmostEqual(nx, 100.0)
        self.assertAlmostEqual(ny, 100.0)

    def test_minimap_roi_matches_android_layout(self):
        import minimap_planner as mp
        from PIL import Image

        im = Image.new("RGB", (1280, 720), (0, 0, 0))
        with mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}):
            roi = mp.minimap_roi(im)
        self.assertEqual(roi, (14, 22, 174, 182))

    def test_plan_next_leg_converts_marker_and_plans(self):
        """The planner goal must come from the marker's normalized position."""
        import minimap_planner as mp
        from PIL import Image

        im = Image.new("RGB", (1280, 720), (40, 44, 52))
        marker = {"found": True, "deg": 51.5, "dist_px": 56.0, "center": [138.0, 67.0]}
        fake_result = {
            "ok": True,
            "has_geometry": True,
            "segments": [{"heading_deg": 56.0, "est_sprint_ms": 801, "dist_px": 20.0}],
            "path_px_len": 57,
            "walkable_ratio": 0.82,
            "goal_xy": [145, 52],
        }
        with mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}):
            with mock.patch.object(mp, "plan_from_pil", return_value=(fake_result, None)) as m_plan:
                res = auto_story._plan_next_leg(im, marker)
        self.assertTrue(res["ok"])
        self.assertEqual(res["heading"], 56.0)
        self.assertEqual(res["slice_ms"], 801)
        # The planner must have been called with the normalized marker position.
        target = m_plan.call_args.kwargs["target"]
        self.assertEqual(target, (155, 56))

    def test_plan_failure_returns_reason_and_no_heading(self):
        from PIL import Image

        im = Image.new("RGB", (1280, 720), (40, 44, 52))
        marker = {"found": True, "deg": 0.0, "dist_px": 10.0, "center": [100.0, 100.0]}
        res = auto_story._plan_next_leg(im, marker)
        self.assertFalse(res["ok"])
        self.assertIsNone(res["heading"])
        self.assertTrue(res["reason"])

    def test_plan_next_leg_without_marker_center(self):
        from PIL import Image

        im = Image.new("RGB", (1280, 720), (40, 44, 52))
        res = auto_story._plan_next_leg(im, {"found": False, "deg": None, "dist_px": None})
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "NO_MARKER_CENTER")

    def test_plan_uses_generous_snap_radius(self):
        """Clamped quest markers sit outside the walkable polygon -> snap wide."""
        import minimap_planner as mp
        from PIL import Image

        im = Image.new("RGB", (1280, 720), (40, 44, 52))
        marker = {"found": True, "deg": 51.5, "dist_px": 56.0, "center": [138.0, 67.0]}
        fake_result = {
            "ok": True,
            "has_geometry": True,
            "segments": [{"heading_deg": 56.0, "est_sprint_ms": 801, "dist_px": 20.0}],
            "path_px_len": 57,
            "walkable_ratio": 0.82,
            "goal_xy": [145, 52],
        }
        with mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}):
            with mock.patch.object(mp, "plan_from_pil", return_value=(fake_result, None)) as m_plan:
                auto_story._plan_next_leg(im, marker)
        self.assertEqual(m_plan.call_args.kwargs["snap_radius"], auto_story.PLAN_SNAP_RADIUS)
        self.assertGreaterEqual(auto_story.PLAN_SNAP_RADIUS, 24)


class _FakeBackend:
    """Minimal stand-in for `backends.android_scrcpy`."""

    def __init__(self, im=None):
        self.BUTTON_BITS = {"rb": 5}
        self.im = im
        self.calls: list[tuple] = []

    def is_daemon_alive(self):
        return True, {"ok": True}

    def load_android_calibration(self):
        return {
            "left_stick_magnitude": 32000,
            "right_stick_magnitude": 32000,
            "left_stick_deg_per_sec": 60.0,
            "steer_mode": "left_stick",
        }

    def capture_pil_image(self):
        return self.im

    def pad_reset(self):
        self.calls.append(("pad_reset",))

    def pad_set(self, **kw):
        self.calls.append(("pad_set", kw))

    def pad_stick(self, *a):
        self.calls.append(("pad_stick", a))

    def pad_btn(self, *a):
        self.calls.append(("pad_btn", a))

    def tap(self, *a):
        self.calls.append(("tap", a))


class TestPlannerFallback(unittest.TestCase):
    """(4) A failing planner must degrade to the straight-line dash."""

    def _run_with_plan_failure(self, frames, plan_result):
        fake_im = mock.MagicMock()
        fake_and = _FakeBackend(im=fake_im)
        fake_backends = types.ModuleType("backends")
        fake_backends.android_scrcpy = fake_and
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}),
            mock.patch.dict(sys.modules, {"backends": fake_backends, "backends.android_scrcpy": fake_and}),
            mock.patch.object(auto_story, "classify_state", side_effect=lambda *a, **k: frames[0]),
            mock.patch.object(auto_story, "_plan_next_leg", return_value=plan_result),
            mock.patch.object(auto_story.obs_mod, "detect_minimap_heading", return_value=(90.0, 0.8)),
            mock.patch.object(auto_story.obs_mod, "compute_minimap_motion", return_value=(0.0, 6.0, False)),
            mock.patch.object(auto_story.time, "sleep"),
            mock.patch.object(auto_story.time, "time", side_effect=_clock()),
            redirect_stdout(buf),
        ):
            rc = auto_story.run_auto_story(max_minutes=1.0, steer_mode="left_stick")
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        return rc, events, fake_and

    def test_plan_failure_logs_fallback_and_still_runs(self):
        frame = {
            "state": "OPEN_WORLD",
            "heading_deg": 90.0,
            "heading_iou": 0.8,
            "camera_deg": 90.0,
            "camera_snr": 10.0,
            "has_f_prompt": False,
            "quest": {"found": True, "deg": 90.0, "dist_px": 40.0, "center": [120.0, 90.0]},
        }
        rc, events, fake_and = self._run_with_plan_failure(
            [frame] * 3,
            {"ok": False, "reason": "NO_MINIMAP_GEOMETRY", "heading": None, "slice_ms": None},
        )
        self.assertEqual(rc, 0)
        fallbacks = [e for e in events if e.get("action") == "PLAN_FALLBACK"]
        self.assertTrue(fallbacks)
        self.assertEqual(fallbacks[0]["reason"], "NO_MINIMAP_GEOMETRY")
        # The run must keep going with the direct dash instead of aborting.
        runs = [e for e in events if e.get("action") == "RUN"]
        self.assertTrue(runs)
        self.assertEqual(runs[0]["nav"], "direct")

    def test_successful_plan_is_used_for_heading_and_slice(self):
        frame = {
            "state": "OPEN_WORLD",
            "heading_deg": 90.0,
            "heading_iou": 0.8,
            "camera_deg": 90.0,
            "camera_snr": 10.0,
            "has_f_prompt": False,
            "quest": {"found": True, "deg": 90.0, "dist_px": 40.0, "center": [120.0, 90.0]},
        }
        rc, events, fake_and = self._run_with_plan_failure(
            [frame] * 3,
            {"ok": True, "reason": "PLANNED", "heading": 123.0, "slice_ms": 900},
        )
        self.assertEqual(rc, 0)
        self.assertEqual([e for e in events if e.get("action") == "PLAN_FALLBACK"], [])
        runs = [e for e in events if e.get("action") == "RUN"]
        self.assertTrue(runs)
        self.assertEqual(runs[0]["nav"], "plan")
        self.assertEqual(runs[0]["run_ms"], 900)

    def test_plan_runs_once_per_slice_not_per_frame(self):
        """Planning costs CPU -> it must happen per sprint slice, not per frame."""
        import io
        from contextlib import redirect_stdout

        fake_im = mock.MagicMock()
        fake_and = _FakeBackend(im=fake_im)
        fake_backends = types.ModuleType("backends")
        fake_backends.android_scrcpy = fake_and

        def _frame(cam_deg, i):
            return {
                "state": "OPEN_WORLD",
                "heading_deg": 90.0,
                "heading_iou": 0.8,
                "camera_deg": cam_deg,
                "camera_snr": 10.0,
                "has_f_prompt": False,
                "quest": {"found": True, "deg": 90.0, "dist_px": 40.0,
                          "center": [120.0 + (i % 3) * 0.2, 90.0]},
            }

        # Two misaligned frames (steering) then one aligned frame (sprint).
        pattern = [90.0, 90.0, 123.0]
        counter = {"i": 0}

        def _next_frame(*a, **k):
            i = counter["i"]
            counter["i"] += 1
            return _frame(pattern[i % len(pattern)], i)

        buf = io.StringIO()
        plan_result = {"ok": True, "reason": "PLANNED", "heading": 123.0, "slice_ms": 900}
        with (
            mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}),
            mock.patch.dict(sys.modules, {"backends": fake_backends, "backends.android_scrcpy": fake_and}),
            mock.patch.object(auto_story, "classify_state", side_effect=_next_frame),
            mock.patch.object(auto_story, "_plan_next_leg", return_value=plan_result) as m_plan,
            mock.patch.object(auto_story.obs_mod, "detect_minimap_heading", return_value=(90.0, 0.8)),
            mock.patch.object(auto_story.obs_mod, "compute_minimap_motion", return_value=(0.0, 6.0, False)),
            mock.patch.object(auto_story.time, "sleep"),
            mock.patch.object(auto_story.time, "time", side_effect=_clock()),
            redirect_stdout(buf),
        ):
            auto_story.run_auto_story(max_minutes=1.0, steer_mode="left_stick", max_stall_rounds=99)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        sprints = [e for e in events if e.get("action") == "RUN"]
        steers = [e for e in events if e.get("action") == "STEER"]
        # Planning must happen once per sprint slice, not once per frame.
        self.assertGreater(len(sprints), 1)
        self.assertGreater(len(steers), len(sprints))
        # One plan per slice (the trailing plan belongs to the slice after the
        # last sprint), and far fewer plans than frames.
        self.assertLessEqual(m_plan.call_count, len(sprints) + 1)
        self.assertLess(m_plan.call_count, len(sprints) + len(steers))


def _clock(step: float = 2.0):
    """Monotonic fake clock so the run loop terminates deterministically."""
    state = {"t": 0.0}

    def _next():
        state["t"] += step
        return state["t"]

    return _next


class TestNoPathHoldAndHeadingHysteresis(unittest.TestCase):
    """Sixth-round fixes (2026-12-31 real-device evidence):

    - a rim-clamped target (repeated NO_PATH over grey stair blocks) must keep
      the last heading and re-plan at a low rate, not spin every round;
    - a target heading that flips >90 deg against last round's heading is
      planning jitter and must be held for a couple of rounds (±160 deg
      per-round swings made the character rub in place).
    """

    def _run(self, plan_side_effect, frame):
        import io
        from contextlib import redirect_stdout

        fake_im = mock.MagicMock()
        fake_and = _FakeBackend(im=fake_im)
        fake_backends = types.ModuleType("backends")
        fake_backends.android_scrcpy = fake_and
        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}),
            mock.patch.dict(sys.modules, {"backends": fake_backends, "backends.android_scrcpy": fake_and}),
            mock.patch.object(auto_story, "classify_state", side_effect=lambda *a, **k: frame),
            mock.patch.object(auto_story, "_plan_next_leg", side_effect=plan_side_effect) as m_plan,
            mock.patch.object(auto_story.obs_mod, "detect_minimap_heading", return_value=(90.0, 0.8)),
            mock.patch.object(auto_story.obs_mod, "compute_minimap_motion", return_value=(0.0, 6.0, False)),
            mock.patch.object(auto_story.time, "sleep"),
            mock.patch.object(auto_story.time, "time", side_effect=_clock()),
            redirect_stdout(buf),
        ):
            auto_story.run_auto_story(max_minutes=1.0, steer_mode="left_stick", max_stall_rounds=99)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        return events, m_plan

    # dist_px 56 keeps the clamped-edge fast-travel guard happy (no wall loop).
    FRAME = {
        "state": "OPEN_WORLD",
        "heading_deg": 90.0,
        "heading_iou": 0.8,
        "camera_deg": 90.0,
        "camera_snr": 10.0,
        "has_f_prompt": False,
        "quest": {"found": True, "deg": 90.0, "dist_px": 56.0, "center": [120.0, 90.0]},
    }

    def test_no_path_holds_last_heading_and_replans_at_low_rate(self):
        calls = {"n": 0}

        def plan_side_effect(im, q):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"ok": True, "reason": "PLANNED", "heading": 90.0, "slice_ms": 900}
            return {"ok": False, "reason": "NO_PATH", "heading": None, "slice_ms": None}

        events, m_plan = self._run(plan_side_effect, self.FRAME)
        runs = [e for e in events if e.get("action") == "RUN"]
        holds = [e for e in events if e.get("action") == "NO_PATH_HOLD"]
        self.assertTrue(holds, "expected NO_PATH_HOLD events while the rim target is unreachable")
        self.assertEqual(holds[0]["heading"], 90.0)
        # Every sprint follows the held/planned heading — never the direct dash.
        self.assertTrue(runs)
        self.assertEqual({e["nav"] for e in runs}, {"plan"})
        self.assertEqual([e for e in events if e.get("action") == "PLAN_FALLBACK"], [])
        # Re-planning is throttled: far fewer plan calls than sprint rounds.
        self.assertGreaterEqual(m_plan.call_count, 2)
        self.assertLess(m_plan.call_count, len(runs))

    def test_heading_flip_over_90_deg_is_held_then_accepted(self):
        calls = {"n": 0}

        def plan_side_effect(im, q):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"ok": True, "reason": "PLANNED", "heading": 90.0, "slice_ms": 900}
            return {"ok": True, "reason": "PLANNED", "heading": 270.0, "slice_ms": 900}

        events, _ = self._run(plan_side_effect, self.FRAME)
        holds = [e for e in events if e.get("action") == "HEADING_HOLD"]
        self.assertEqual(len(holds), 2)
        self.assertEqual(holds[0]["kept"], 90.0)
        self.assertEqual(holds[0]["rejected"], 270.0)
        # After the hold budget is exhausted the reversal is accepted: the
        # camera is steered onto 270 deg.
        steers = [e for e in events if e.get("action") == "STEER"]
        self.assertTrue(steers)
        self.assertEqual(steers[0]["target"], 270.0)


class TestTeleportRecovery(unittest.TestCase):
    """(5) Stuck -> teleport to an anchor -> retry, with a retry cap."""

    def setUp(self):
        # The repeat-quest-goto guard is module state; keep tests independent.
        auto_story._QGOTO_LAST_OK.update({"ts": 0.0, "im": None})

    def test_recover_via_anchor_reports_success(self):
        with mock.patch.object(auto_story, "steer_probe", steer_probe):
            with mock.patch.dict(sys.modules, {"teleport": mock.MagicMock()}):
                import teleport as fake_tp

                # Quest-goto finds no diamond -> falls through to the anchor path.
                fake_tp.teleport_via_quest_goto.return_value = {
                    "ok": False, "quest_xy": None, "target_floor": None, "reason": "NO_GOLD_QUEST_DIAMOND",
                }
                fake_tp.teleport_to_nearest_anchor.return_value = {
                    "ok": True, "anchor": "翁法罗斯锚点", "floor": "-1层",
                }
                res = auto_story._recover_via_anchor(_FakeBackend(), "OPEN_WORLD", 7)
        self.assertTrue(res["ok"])
        self.assertEqual(res["anchor"], "翁法罗斯锚点")
        self.assertEqual(res["floor"], "-1层")
        self.assertEqual(res["strategy"], "anchor")
        self.assertEqual([a["strategy"] for a in res["attempts"]], ["quest_goto", "anchor"])

    def test_recover_via_anchor_prefers_quest_goto(self):
        """A: quest-goto teleport runs FIRST and short-circuits the anchor path."""
        with mock.patch.dict(sys.modules, {"teleport": mock.MagicMock()}):
            import teleport as fake_tp

            fake_tp.teleport_via_quest_goto.return_value = {
                "ok": True, "quest_xy": [559, 343], "target_floor": "1层", "reason": "OK",
            }
            res = auto_story._recover_via_anchor(_FakeBackend(), "OPEN_WORLD", 7)
        self.assertTrue(res["ok"])
        self.assertEqual(res["strategy"], "quest_goto")
        self.assertEqual(res["quest_xy"], [559, 343])
        # The anchor fallback must NOT have been called.
        fake_tp.teleport_to_nearest_anchor.assert_not_called()

    def test_recover_via_anchor_never_raises(self):
        with mock.patch.dict(sys.modules, {"teleport": mock.MagicMock()}):
            import teleport as fake_tp

            fake_tp.teleport_via_quest_goto.side_effect = RuntimeError("boom")
            fake_tp.teleport_to_nearest_anchor.side_effect = RuntimeError("boom")
            res = auto_story._recover_via_anchor(_FakeBackend(), "OPEN_WORLD", 7)
        self.assertFalse(res["ok"])
        self.assertIn("RECOVER_EXC", res["reason"])
        self.assertEqual([a["strategy"] for a in res["attempts"]], ["quest_goto", "anchor"])

    def test_stuck_loop_recovers_then_retries(self):
        """A stuck round triggers a teleport recovery and the run continues."""
        import io
        from contextlib import redirect_stdout

        fake_im = mock.MagicMock()
        fake_and = _FakeBackend(im=fake_im)
        fake_backends = types.ModuleType("backends")
        fake_backends.android_scrcpy = fake_and
        frame = {
            "state": "OPEN_WORLD",
            "heading_deg": 90.0,
            "heading_iou": 0.8,
            "camera_deg": 90.0,
            "camera_snr": 10.0,
            "has_f_prompt": False,
            "quest": {"found": True, "deg": 90.0, "dist_px": 40.0, "center": [120.0, 90.0]},
        }
        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}),
            mock.patch.dict(sys.modules, {"backends": fake_backends, "backends.android_scrcpy": fake_and}),
            mock.patch.object(auto_story, "classify_state", side_effect=lambda *a, **k: frame),
            mock.patch.object(auto_story, "_plan_next_leg", return_value={"ok": False, "reason": "NO_PATH", "heading": None, "slice_ms": None}),
            mock.patch.object(auto_story, "_recover_via_anchor", return_value={"ok": True, "anchor": "A", "floor": "-1层"}) as m_rec,
            mock.patch.object(auto_story, "_read_map_context", return_value={"floor": "-1层", "submap": "悬锋城", "ok": True}),
            mock.patch.object(auto_story, "_reprobe_steer_mode", return_value="left_stick"),
            mock.patch.object(auto_story.obs_mod, "detect_minimap_heading", return_value=(90.0, 0.8)),
            mock.patch.object(auto_story.obs_mod, "compute_minimap_motion", return_value=(0.0, 0.5, True)),
            mock.patch.object(auto_story.time, "sleep"),
            mock.patch.object(auto_story.time, "time", side_effect=_clock()),
            redirect_stdout(buf),
        ):
            rc = auto_story.run_auto_story(
                max_minutes=1.0, steer_mode="left_stick", max_stall_rounds=1, max_recovery_attempts=3
            )
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(m_rec.call_count, 1)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        # The run must NOT have stopped after the first recovery.
        self.assertNotEqual(events[-1]["stop_reason"], "RECOVERY_EXHAUSTED")

    def test_recovery_retry_cap_escalates_to_stop(self):
        """After N failed recoveries the run stops instead of looping forever."""
        import io
        from contextlib import redirect_stdout

        fake_im = mock.MagicMock()
        fake_and = _FakeBackend(im=fake_im)
        fake_backends = types.ModuleType("backends")
        fake_backends.android_scrcpy = fake_and
        frame = {
            "state": "OPEN_WORLD",
            "heading_deg": 90.0,
            "heading_iou": 0.8,
            "camera_deg": 90.0,
            "camera_snr": 10.0,
            "has_f_prompt": False,
            "quest": {"found": True, "deg": 90.0, "dist_px": 40.0, "center": [120.0, 90.0]},
        }
        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}),
            mock.patch.dict(sys.modules, {"backends": fake_backends, "backends.android_scrcpy": fake_and}),
            mock.patch.object(auto_story, "classify_state", side_effect=lambda *a, **k: frame),
            mock.patch.object(auto_story, "_plan_next_leg", return_value={"ok": False, "reason": "NO_PATH", "heading": None, "slice_ms": None}),
            mock.patch.object(auto_story, "_recover_via_anchor", return_value={"ok": False, "anchor": None, "reason": "NO_ANCHOR"}) as m_rec,
            mock.patch.object(auto_story.obs_mod, "detect_minimap_heading", return_value=(90.0, 0.8)),
            mock.patch.object(auto_story.obs_mod, "compute_minimap_motion", return_value=(0.0, 0.5, True)),
            mock.patch.object(auto_story.time, "sleep"),
            mock.patch.object(auto_story.time, "time", side_effect=_clock()),
            redirect_stdout(buf),
        ):
            rc = auto_story.run_auto_story(
                max_minutes=1.0, steer_mode="left_stick", max_stall_rounds=1, max_recovery_attempts=3
            )
        self.assertEqual(rc, 0)
        self.assertEqual(m_rec.call_count, 3)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(events[-1]["stop_reason"], "RECOVERY_EXHAUSTED")


    def test_repeat_quest_goto_skipped_when_player_has_not_moved(self):
        """A quest-goto that succeeded <60 s ago with the player barely moved
        (<5 px) would only teleport to the same anchor again — skip straight
        to the anchor escape hatch (2026-12-31 LANDING_NOT_CONFIRMED loop)."""
        import time as _time

        auto_story._QGOTO_LAST_OK.update({"ts": _time.time() - 10.0, "im": object()})
        try:
            with mock.patch.dict(sys.modules, {"teleport": mock.MagicMock()}):
                import teleport as fake_tp

                fake_tp.hud_minimap_motion_px.return_value = 2.0
                fake_tp.teleport_to_nearest_anchor.return_value = {
                    "ok": True, "anchor": "A", "floor": "-1层",
                }
                res = auto_story._recover_via_anchor(_FakeBackend(), "OPEN_WORLD", 7)
            self.assertTrue(res["ok"])
            self.assertEqual([a["strategy"] for a in res["attempts"]], ["anchor"])
            fake_tp.teleport_via_quest_goto.assert_not_called()
            fake_tp.teleport_to_nearest_anchor.assert_called_once()
        finally:
            auto_story._QGOTO_LAST_OK.update({"ts": 0.0, "im": None})

    def test_repeat_quest_goto_not_skipped_when_player_moved(self):
        """A big position change since the last teleport means a fresh
        quest-goto can still make progress — it must run."""
        import time as _time

        auto_story._QGOTO_LAST_OK.update({"ts": _time.time() - 10.0, "im": object()})
        try:
            with mock.patch.dict(sys.modules, {"teleport": mock.MagicMock()}):
                import teleport as fake_tp

                fake_tp.hud_minimap_motion_px.return_value = 240.0
                fake_tp.teleport_via_quest_goto.return_value = {
                    "ok": False, "reason": "LANDING_NOT_CONFIRMED",
                }
                fake_tp.teleport_to_nearest_anchor.return_value = {"ok": False, "reason": "NO_ANCHOR"}
                res = auto_story._recover_via_anchor(_FakeBackend(), "OPEN_WORLD", 7)
            self.assertFalse(res["ok"])
            fake_tp.teleport_via_quest_goto.assert_called_once()
            self.assertEqual([a["strategy"] for a in res["attempts"]], ["quest_goto", "anchor"])
        finally:
            auto_story._QGOTO_LAST_OK.update({"ts": 0.0, "im": None})

    def test_repeat_quest_goto_not_skipped_after_window(self):
        """Past the 60 s window the guard expires and quest-goto runs again."""
        import time as _time

        auto_story._QGOTO_LAST_OK.update({"ts": _time.time() - 120.0, "im": object()})
        try:
            with mock.patch.dict(sys.modules, {"teleport": mock.MagicMock()}):
                import teleport as fake_tp

                fake_tp.teleport_via_quest_goto.return_value = {"ok": False, "reason": "X"}
                fake_tp.teleport_to_nearest_anchor.return_value = {"ok": False, "reason": "NO_ANCHOR"}
                auto_story._recover_via_anchor(_FakeBackend(), "OPEN_WORLD", 7)
            fake_tp.teleport_via_quest_goto.assert_called_once()
        finally:
            auto_story._QGOTO_LAST_OK.update({"ts": 0.0, "im": None})

    def test_quest_goto_success_records_repeat_guard_state(self):
        """A successful quest-goto teleport must arm the repeat guard."""
        with mock.patch.dict(sys.modules, {"teleport": mock.MagicMock()}):
            import teleport as fake_tp

            fake_tp.teleport_via_quest_goto.return_value = {
                "ok": True, "quest_xy": [559, 343], "target_floor": "1层", "reason": "OK",
            }
            fb = _FakeBackend(im=mock.MagicMock())
            res = auto_story._recover_via_quest_goto(fb, "OPEN_WORLD", 3)
        self.assertTrue(res["ok"])
        self.assertGreater(auto_story._QGOTO_LAST_OK["ts"], 0.0)
        self.assertIsNotNone(auto_story._QGOTO_LAST_OK["im"])
        auto_story._QGOTO_LAST_OK.update({"ts": 0.0, "im": None})


if __name__ == "__main__":
    unittest.main()
