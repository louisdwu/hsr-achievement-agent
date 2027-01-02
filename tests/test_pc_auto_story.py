"""Offline unit tests for scripts/tools/pc_auto_story.py."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

import cv2
import numpy as np
from PIL import Image

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
TOOLS_DIR = SCRIPTS_DIR / "tools"
for _p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pc_auto_story as pas  # noqa: E402
import ui_coords  # noqa: E402

EXPECTED_STOP_KEYS = {
    "timestamp",
    "reason",
    "ok",
    "last_state",
    "last_action",
    "steps_run",
    "skip_clicks",
    "recoveries",
    "stall_streak",
    "ui_stuck",
    "last_frame_path",
    "quest_title",
    "audit_log_hint",
}


class TestPCAutoStoryScalingAndDetection(unittest.TestCase):
    def test_ref_coords_scale_to_1080p_and_1440p(self):
        self.assertEqual(ui_coords.ref_to_client(*pas.SKIP_BTN_REF, 1920, 1080), (1458, 60))
        self.assertEqual(ui_coords.ref_to_client(*pas.CONFIRM_BTN_REF, 1920, 1080), (1162, 760))
        self.assertEqual(ui_coords.ref_to_client(*pas.SKIP_BTN_REF, 2560, 1440), pas.SKIP_BTN_REF)
        self.assertEqual(ui_coords.ref_to_client(*pas.CONFIRM_BTN_REF, 2560, 1440), pas.CONFIRM_BTN_REF)

    def test_flat_white_and_black_do_not_trigger_confirm_or_skip(self):
        for color in ((0, 0, 0), (255, 255, 255)):
            im = Image.new("RGB", (1920, 1080), color=color)
            self.assertFalse(pas.detect_skip_confirm_dialog(im)["found"])
            self.assertFalse(pas.detect_skip_button(im)["found"])

    def test_detect_skip_button_matches_hollow_icon_and_rejects_line(self):
        import cv2

        for bg, fg in (((30, 35, 45), (220, 220, 220)), ((210, 215, 220), (80, 80, 80)), ((95, 100, 110), (175, 175, 175))):
            arr = np.full((1080, 1920, 3), bg, dtype=np.uint8)
            # Horizontal edge cutting across the icon (common background clutter)
            arr[58:60, 1430:1490] = (150, 150, 150)
            tri = np.array([[1447, 50], [1447, 69], [1465, 59]], dtype=np.int32)
            cv2.polylines(arr, [tri], True, fg, 2, lineType=cv2.LINE_AA)
            cv2.rectangle(arr, (1470, 50), (1472, 69), fg, -1)
            res = pas.detect_skip_button(Image.fromarray(arr))
            self.assertTrue(res["found"], msg=f"bg={bg} fg={fg} res={res}")
            self.assertEqual(res["click_xy"], [1458, 60])

        # Plain horizontal line across the ROI must not match
        line_arr = np.full((1080, 1920, 3), 60, dtype=np.uint8)
        line_arr[58:60, 1430:1490] = 200
        self.assertFalse(pas.detect_skip_button(Image.fromarray(line_arr))["found"])

    def test_dialogue_skip_clicks_skip_then_confirm_without_popup_detection(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 40, 50))
        skip_state = {
            "state": "dialogue_skip",
            "size": [1920, 1080],
            "skip": {"found": True, "score": 0.83, "click_xy": [1458, 60]},
            "confirm": {"found": False, "click_xy": [1162, 760]},
        }
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = types.SimpleNamespace(
                max_steps=1,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                no_focus=True,
                dry_run=False,
                stop_file=str(stop_file),
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=skip_state),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            self.assertEqual(rc, 0)
            self.assertEqual(
                fake.click_at.call_args_list,
                [
                    mock.call(1458, 60, post_ms=900),
                    mock.call(1162, 760, post_ms=1200),
                ],
            )

    def test_dry_run_and_aspect_guard(self):
        fake = mock.MagicMock()
        fake.status.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 40, 50))
        args = types.SimpleNamespace(max_steps=2, max_minutes=1.0, interval_s=0.0, no_skip=False, dry_run=True)
        with tempfile.TemporaryDirectory() as td:
            default_stop = pathlib.Path(td) / "default" / "last_stop.json"
            with mock.patch.object(pas, "DEFAULT_STOP_FILE", default_stop), mock.patch("sys.stdout"):
                rc = pas.run_loop(args, client=fake)
            self.assertEqual(rc, 0)
            self.assertEqual(fake.capture_pil_image.call_count, 2)
            fake.click_at.assert_not_called()
            fake.key_hold.assert_not_called()
            fake.neutral.assert_not_called()
            self.assertFalse(default_stop.exists())

            # Non-16:9 rejected cleanly without polluting default stop file on dry-run
            fake2 = mock.MagicMock()
            fake2.status.return_value = {"target": {"pid": 1234}, "details": {"width": 1024, "height": 768}}
            with mock.patch.object(pas, "DEFAULT_STOP_FILE", default_stop), mock.patch("sys.stdout"):
                rc2 = pas.run_loop(args, client=fake2)
            self.assertEqual(rc2, 2)
            self.assertFalse(default_stop.exists())

    def _run_combat_sequence(self, states: list[dict], monotonic_values: list[float]):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 40, 50))
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = types.SimpleNamespace(
                max_steps=len(states),
                max_minutes=10.0,
                interval_s=0.0,
                no_skip=False,
                dry_run=False,
                stop_file=str(stop_file),
            )
            with (
                mock.patch.object(pas, "classify_pc_state", side_effect=states),
                mock.patch.object(pas.time, "sleep"),
                mock.patch.object(pas.time, "monotonic", side_effect=monotonic_values),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            self.assertEqual(rc, 0)
            self.assertTrue(stop_file.exists())
        return fake

    @staticmethod
    def _combat_state(*, auto_battle: bool, speed_2x: bool) -> dict:
        return {
            "state": "combat",
            "size": [1920, 1080],
            "combat": {"in_combat": True, "auto_battle": auto_battle, "speed_2x": speed_2x},
        }

    @staticmethod
    def _ui_state() -> dict:
        return {
            "state": "ui_or_dialogue",
            "size": [1920, 1080],
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }

    def test_combat_toggle_single_frame_does_not_click(self):
        fake = self._run_combat_sequence(
            [self._combat_state(auto_battle=False, speed_2x=True)],
            [0.0, 1.0, 1.0],
        )
        fake.click_at.assert_not_called()
        wait_calls = [c for c in fake.note.call_args_list if c.args and c.args[0] == "wait_combat"]
        self.assertEqual(len(wait_calls), 1)
        self.assertEqual(wait_calls[0].kwargs.get("reason"), "confirm_auto:1/2")

    def test_combat_toggle_debounced(self):
        # 2 consecutive frames trigger 1 click; ui_or_dialogue flicker + 2 more combat frames within 15s do not re-click
        states = [
            self._combat_state(auto_battle=False, speed_2x=True),  # streak 1 -> wait
            self._combat_state(auto_battle=False, speed_2x=True),  # streak 2 -> click
            self._combat_state(auto_battle=False, speed_2x=True),  # cooldown -> wait
            self._ui_state(),                                       # resets streak, keeps cooldown
            self._combat_state(auto_battle=False, speed_2x=True),  # streak 1 -> wait
            self._combat_state(auto_battle=False, speed_2x=True),  # streak 2, still in 15s cooldown -> wait
        ]
        # deadline + per-step (deadline check + optional combat now_mono)
        mono = [0.0, 1.0, 1.0, 2.0, 2.0, 3.0, 3.0, 4.0, 5.0, 5.0, 6.0, 6.0]
        fake = self._run_combat_sequence(states, mono)
        self.assertEqual(fake.click_at.call_count, 1)
        expected_auto = ui_coords.ref_to_client(*ui_coords.get_ui_point("combat_auto_battle", (2305, 70)), 1920, 1080)
        self.assertEqual(fake.click_at.call_args.args[:2], expected_auto)
        wait_reasons = [c.kwargs.get("reason") for c in fake.note.call_args_list if c.args and c.args[0] == "wait_combat"]
        self.assertEqual(wait_reasons, ["confirm_auto:1/2", "cooldown_auto:14.0s", "confirm_auto:1/2", "cooldown_auto:11.0s"])

    def test_combat_auto_battle_true_resets_streak(self):
        states = [
            self._combat_state(auto_battle=False, speed_2x=True),  # streak 1 -> wait
            self._combat_state(auto_battle=True, speed_2x=True),   # resets streak -> wait
            self._combat_state(auto_battle=False, speed_2x=True),  # streak 1 again -> wait
        ]
        mono = [0.0, 1.0, 1.0, 2.0, 2.0, 3.0, 3.0]
        fake = self._run_combat_sequence(states, mono)
        fake.click_at.assert_not_called()

        states_plus_one = states + [self._combat_state(auto_battle=False, speed_2x=True)]
        mono_plus_one = mono + [4.0, 4.0]
        fake2 = self._run_combat_sequence(states_plus_one, mono_plus_one)
        self.assertEqual(fake2.click_at.call_count, 1)

    def test_combat_speed_2x_confirm_and_cooldown(self):
        self.assertEqual(pas.COMBAT_TOGGLE_COOLDOWN_S, 15.0)
        self.assertEqual(pas.COMBAT_TOGGLE_CONFIRM_FRAMES, 2)
        states = [
            self._combat_state(auto_battle=True, speed_2x=False),  # streak 1 -> wait
            self._combat_state(auto_battle=True, speed_2x=True),   # reset -> wait
            self._combat_state(auto_battle=True, speed_2x=False),  # streak 1 -> wait
            self._combat_state(auto_battle=True, speed_2x=False),  # streak 2 -> click speed_2x
            self._combat_state(auto_battle=True, speed_2x=False),  # cooldown -> wait
            self._ui_state(),                                       # resets streak, keeps cooldown
            self._combat_state(auto_battle=True, speed_2x=False),  # streak 1 -> wait
            self._combat_state(auto_battle=True, speed_2x=False),  # streak 2, still in cooldown -> wait
        ]
        mono = [0.0, 1.0, 1.0, 2.0, 2.0, 3.0, 3.0, 4.0, 4.0, 5.0, 5.0, 6.0, 7.0, 7.0, 8.0, 8.0]
        fake = self._run_combat_sequence(states, mono)
        self.assertEqual(fake.click_at.call_count, 1)
        expected_speed = ui_coords.ref_to_client(*ui_coords.get_ui_point("combat_speed_2x", (2180, 70)), 1920, 1080)
        self.assertEqual(fake.click_at.call_args.args[:2], expected_speed)
        wait_reasons = [c.kwargs.get("reason") for c in fake.note.call_args_list if c.args and c.args[0] == "wait_combat"]
        self.assertEqual(wait_reasons, [
            "confirm_speed:1/2",
            None,
            "confirm_speed:1/2",
            "cooldown_speed:14.0s",
            "confirm_speed:1/2",
            "cooldown_speed:11.0s",
        ])


    def test_combat_retry_exhausted_stops_clicking(self):
        # Click at t=20, retry at t=40 (cooldown expired), then never click again
        # even though every later frame still reports the toggle off.
        states = [self._combat_state(auto_battle=False, speed_2x=True) for _ in range(5)]
        # init + (deadline, combat) per step; combat timestamps: 0,20,40,60,80
        mono = [0.0, 0.0, 0.0, 20.0, 20.0, 40.0, 40.0, 60.0, 60.0, 80.0, 80.0]
        fake = self._run_combat_sequence(states, mono)
        self.assertEqual(fake.click_at.call_count, 2)
        click_notes = [c.args[0] for c in fake.note.call_args_list if c.args and "enable_auto_battle" in c.args[0]]
        self.assertEqual(len(click_notes), 2)
        self.assertIn("attempt=1/2", click_notes[0])
        self.assertIn("attempt=2/2", click_notes[-1])
        wait_reasons = [c.kwargs.get("reason") for c in fake.note.call_args_list if c.args and c.args[0] == "wait_combat"]
        self.assertEqual(
            wait_reasons,
            ["confirm_auto:1/2"]
            + ["exhausted_auto:2/2(toggle stays off; needs human)"] * (len(wait_reasons) - 1),
        )
        self.assertGreaterEqual(len(wait_reasons), 3)

    def test_combat_attempts_reset_when_reentering_combat(self):
        # Clicks happen once per combat encounter: leaving combat resets the budget.
        states = [
            self._combat_state(auto_battle=False, speed_2x=True),  # streak 1 -> wait
            self._combat_state(auto_battle=False, speed_2x=True),  # streak 2 -> click (attempt 1)
            self._ui_state(),                                       # leaves combat -> budget reset
            self._combat_state(auto_battle=False, speed_2x=True),  # streak 1 -> wait
            self._combat_state(auto_battle=False, speed_2x=True),  # streak 2 -> click (attempt 1 again)
        ]
        mono = [0.0, 0.0, 0.0, 20.0, 20.0, 40.0, 40.0, 60.0, 60.0, 80.0, 80.0]
        fake = self._run_combat_sequence(states, mono)
        self.assertEqual(fake.click_at.call_count, 2)

    def test_run_writes_hud_state_file(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 40, 50))
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            state_file = pathlib.Path(td) / "story_state.json"
            args = types.SimpleNamespace(
                max_steps=1,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                dry_run=False,
                stop_file=str(stop_file),
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._combat_state(auto_battle=True, speed_2x=True)),
                mock.patch.object(pas.time, "sleep"),
                mock.patch.object(pas.time, "monotonic", side_effect=[0.0, 0.0, 1.0]),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            self.assertEqual(rc, 0)
            self.assertTrue(state_file.is_file())
            data = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(
                set(data.keys()),
                {"state", "step", "action", "pid", "updated_at"},
            )
            # The final write marks the stop for the HUD.
            self.assertEqual(data["state"], "stopped")
            self.assertEqual(data["step"], 0)
            self.assertEqual(data["action"], "max-steps")
            self.assertTrue(data["pid"])
            self.assertTrue(data["updated_at"])

        # Dry-run must not write any state file.
        fake2 = mock.MagicMock()
        fake2.status.return_value = {"target": {"pid": 1}, "details": {"width": 1920, "height": 1080}}
        fake2.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 40, 50))
        with tempfile.TemporaryDirectory() as td:
            state_file = pathlib.Path(td) / "story_state.json"
            args = types.SimpleNamespace(
                max_steps=1, max_minutes=1.0, interval_s=0.0, no_skip=False, dry_run=True
            )
            with mock.patch("sys.stdout"):
                rc = pas.run_loop(args, client=fake2)
            self.assertEqual(rc, 0)
            self.assertFalse(state_file.exists())
            self.assertFalse((pathlib.Path(td) / "last_stop.json").exists())

    def test_write_story_state_none_is_noop(self):
        pas.write_story_state(None, state="combat", step=1, action="wait_combat", pid=123)  # must not raise


class TestPCAutoStoryStopHandoff(unittest.TestCase):
    def _make_client(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.status.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        # Static-but-readable minimap: mm motion reads 0px (stall, not capture freeze).
        fake.capture_pil_image.return_value = self._stall_frame()
        return fake

    @staticmethod
    def _stall_frame() -> Image.Image:
        import cv2

        arr = np.full((1080, 1920, 3), 30, dtype=np.uint8)
        mx1, my1, mx2, my2 = pas.obs_mod._scaled_roi(Image.fromarray(arr), "minimap_box", (28, 42, 348, 362))
        mm = np.full((my2 - my1, mx2 - mx1, 3), 50, dtype=np.uint8)
        cv2.line(mm, (40, 20), (180, 240), (190, 190, 190), 8)
        cv2.line(mm, (20, 120), (220, 80), (160, 160, 160), 6)
        arr[my1:my2, mx1:mx2] = mm
        return Image.fromarray(arr)

    def _assert_handoff(self, stop_file: pathlib.Path, *, expect_ok: bool, reason_prefix: str, expect_frame: bool = True):
        self.assertTrue(stop_file.exists(), f"missing stop file: {stop_file}")
        data = json.loads(stop_file.read_text(encoding="utf-8"))
        self.assertEqual(set(data.keys()), EXPECTED_STOP_KEYS)
        self.assertEqual(data["ok"], expect_ok)
        self.assertTrue(data["reason"].startswith(reason_prefix), f"unexpected reason: {data['reason']}")
        self.assertTrue(data["timestamp"])
        self.assertTrue(data["audit_log_hint"])
        if expect_frame:
            frame_path = stop_file.parent / "last_stop.jpg"
            self.assertEqual(data["last_frame_path"], str(frame_path))
            self.assertTrue(frame_path.exists())
            with Image.open(frame_path) as saved:
                self.assertEqual(saved.size, (1920, 1080))
        else:
            self.assertIsNone(data["last_frame_path"])
        return data

    def test_blocked_f_prompt_stops_and_sends_only_neutral(self):
        fake = self._make_client()
        world_f_info = {
            "state": "world",
            "size": [1920, 1080],
            "heading_deg": 0.0,
            "heading_iou": 0.9,
            "camera_deg": 0.0,
            "camera_snr": 8.0,
            "has_f": True,
            "f_ratio": 0.9,
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "sub" / "last_stop.json"
            args = types.SimpleNamespace(
                max_steps=5, max_minutes=1.0, interval_s=0.0, no_skip=False, dry_run=False, stop_file=str(stop_file)
            )
            fake_ocr = mock.MagicMock(return_value=([([[0, 20], [100, 20]], "旧目标", 0.9), ([[0, 4], [100, 4]], "悬锋城主线", 0.95)], 0.01))
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=world_f_info),
                mock.patch.object(pas.obs_mod, "ocr_f_prompt_text", return_value="领取全部奖励"),
                mock.patch.object(pas.obs_mod, "_get_ocr", return_value=fake_ocr) as get_ocr_mock,
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            self.assertEqual(rc, 0)
            data = self._assert_handoff(stop_file, expect_ok=False, reason_prefix="blocked-f-prompt:")
            self.assertEqual(data["last_state"], "world")
            self.assertIsNone(data["last_action"])
            self.assertEqual(data["steps_run"], 1)
            self.assertEqual(data["quest_title"], "悬锋城主线")
            self.assertEqual(get_ocr_mock.call_count, 1)
            fake.key_hold.assert_not_called()
            fake.click_at.assert_not_called()
            fake.neutral.assert_called_once()

    def test_stall_limit_writes_handoff_and_stops_cleanly(self):
        fake = self._make_client()
        world_info = {
            "state": "world",
            "size": [1920, 1080],
            "heading_deg": 0.0,
            "heading_iou": 0.9,
            "camera_deg": 0.0,
            "camera_snr": 8.0,
            "has_f": False,
            "f_ratio": 0.0,
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = types.SimpleNamespace(
                max_steps=40,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                no_initial_map_goto=True,
                legacy_blind_sprint=True,
                dry_run=False,
                stop_file=str(stop_file),
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=world_info),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas.tp, "teleport_via_quest_goto", return_value={"ok": True}) as tp_mock,
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=RuntimeError("ocr boom")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            self.assertEqual(rc, 0)
            data = self._assert_handoff(stop_file, expect_ok=False, reason_prefix="stall-limit")
            self.assertEqual(data["recoveries"], pas.MAX_RECOVERIES)
            self.assertEqual(tp_mock.call_count, pas.MAX_RECOVERIES)
            self.assertIsNone(data["quest_title"])
            self.assertEqual(data["stall_streak"], pas.MAX_STALL_STREAK)
            # Each peel step adds 1 extra key_hold ("s" + "w+shift"); final stall-limit step sends none.
            peel_steps = pas.MAX_RECOVERIES + 1
            self.assertEqual(fake.click_at.call_count, 0)
            self.assertEqual(fake.key_hold.call_count, data["steps_run"] - pas.MAX_RECOVERIES - 1 + peel_steps)
            fake.neutral.assert_called_once()

    def test_ui_stuck_limit_writes_handoff_and_no_extra_keys(self):
        fake = self._make_client()
        ui_info = {
            "state": "ui_or_dialogue",
            "size": [1920, 1080],
            "heading_deg": -1.0,
            "heading_iou": 0.0,
            "camera_deg": -1.0,
            "camera_snr": 0.0,
            "has_f": False,
            "f_ratio": 0.0,
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = types.SimpleNamespace(
                max_steps=20, max_minutes=1.0, interval_s=0.0, no_skip=False, dry_run=False, stop_file=str(stop_file)
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=ui_info),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("missing")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            self.assertEqual(rc, 0)
            data = self._assert_handoff(stop_file, expect_ok=False, reason_prefix="ui-stuck-limit")
            self.assertEqual(data["ui_stuck"], pas.MAX_UI_STUCK)
            self.assertEqual(data["last_state"], "ui_or_dialogue")
            self.assertEqual(data["last_action"], "press_esc_unstick")
            # Frame 0 delta=999 (press f), frames 1..7 ui_stuck=1..7 (press f/esc), frame 8 ui_stuck=8 -> break with no key
            self.assertEqual(fake.key_hold.call_count, pas.MAX_UI_STUCK)
            fake.click_at.assert_not_called()
            fake.neutral.assert_called_once()

    def test_max_steps_writes_ok_true_handoff(self):
        fake = self._make_client()
        ui_info = {
            "state": "ui_or_dialogue",
            "size": [1920, 1080],
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = types.SimpleNamespace(
                max_steps=2, max_minutes=1.0, interval_s=0.0, no_skip=False, dry_run=False, stop_file=str(stop_file)
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=ui_info),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("missing")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            self.assertEqual(rc, 0)
            data = self._assert_handoff(stop_file, expect_ok=True, reason_prefix="max-steps")
            self.assertEqual(data["steps_run"], 2)
            fake.neutral.assert_called_once()

    def test_exception_writes_handoff_and_sends_only_neutral(self):
        fake = self._make_client()
        frame = Image.new("RGB", (1920, 1080), color=(20, 20, 20))
        fake.capture_pil_image.side_effect = [frame, RuntimeError("bridge dropped")]
        ui_info = {
            "state": "ui_or_dialogue",
            "size": [1920, 1080],
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = types.SimpleNamespace(
                max_steps=5, max_minutes=1.0, interval_s=0.0, no_skip=False, dry_run=False, stop_file=str(stop_file)
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=ui_info),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("missing")),
                mock.patch("sys.stdout"),
            ):
                with self.assertRaisesRegex(RuntimeError, "bridge dropped"):
                    pas.run_loop(args, client=fake)
            data = self._assert_handoff(stop_file, expect_ok=False, reason_prefix="exception:RuntimeError:")
            self.assertEqual(data["steps_run"], 1)
            self.assertEqual(fake.key_hold.call_count, 1)
            fake.click_at.assert_not_called()
            fake.neutral.assert_called_once()

    def test_dry_run_with_explicit_stop_file_and_cli_flag(self):
        fake = self._make_client()
        with tempfile.TemporaryDirectory() as td:
            explicit = pathlib.Path(td) / "dry.json"
            parsed = pas.build_parser().parse_args(["--dry-run", "--max-steps", "1", "--interval-s", "0", "--stop-file", str(explicit)])
            with (
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("missing")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(parsed, client=fake)
            self.assertEqual(rc, 0)
            data = self._assert_handoff(explicit, expect_ok=True, reason_prefix="max-steps")
            self.assertEqual(data["last_action"], "dry-run")
            fake.focus.assert_not_called()
            fake.neutral.assert_not_called()


class TestPCAutoStoryAutoFocus(unittest.TestCase):
    def _make_client(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.status.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(30, 50, 70))
        fake.focus.return_value = {"ok": True, "focused": True}
        return fake

    @staticmethod
    def _ui_info() -> dict:
        return {
            "state": "ui_or_dialogue",
            "size": [1920, 1080],
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }

    def test_focus_called_once_on_non_dry_run_default(self):
        fake = self._make_client()
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            parsed = pas.build_parser().parse_args(["--max-steps", "1", "--interval-s", "0", "--stop-file", str(stop_file)])
            self.assertFalse(parsed.no_focus)
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._ui_info()),
                mock.patch.object(pas.time, "sleep") as sleep_mock,
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("missing")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(parsed, client=fake)
            self.assertEqual(rc, 0)
            fake.focus.assert_called_once()
            sleep_mock.assert_any_call(0.25)
            focus_notes = [c for c in fake.note.call_args_list if c.args and c.args[0] == "focus_game"]
            self.assertEqual(len(focus_notes), 1)
            self.assertIn("focused", focus_notes[0].kwargs.get("reason", ""))

    def test_focus_skipped_when_no_focus_flag_set(self):
        fake = self._make_client()
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            parsed = pas.build_parser().parse_args([
                "--no-focus", "--max-steps", "1", "--interval-s", "0", "--stop-file", str(stop_file),
            ])
            self.assertTrue(parsed.no_focus)
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._ui_info()),
                mock.patch.object(pas.time, "sleep") as sleep_mock,
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("missing")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(parsed, client=fake)
            self.assertEqual(rc, 0)
            fake.focus.assert_not_called()
            sleep_mock.assert_not_called()
            focus_notes = [c for c in fake.note.call_args_list if c.args and c.args[0] == "focus_game"]
            self.assertEqual(focus_notes, [])

    def test_focus_skipped_on_dry_run(self):
        fake = self._make_client()
        parsed = pas.build_parser().parse_args(["--dry-run", "--max-steps", "1", "--interval-s", "0"])
        with (
            mock.patch.object(pas, "classify_pc_state", return_value=self._ui_info()),
            mock.patch.object(pas.time, "sleep") as sleep_mock,
            mock.patch("sys.stdout"),
        ):
            rc = pas.run_loop(parsed, client=fake)
        self.assertEqual(rc, 0)
        fake.focus.assert_not_called()
        sleep_mock.assert_not_called()

    def test_focus_skipped_when_aspect_not_16_9(self):
        fake = self._make_client()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1024, "height": 768}}
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            parsed = pas.build_parser().parse_args(["--max-steps", "1", "--interval-s", "0", "--stop-file", str(stop_file)])
            with (
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("missing")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(parsed, client=fake)
        self.assertEqual(rc, 2)
        fake.focus.assert_not_called()

    def test_focus_pc_bridge_error_emits_warning_and_continues(self):
        fake = self._make_client()
        fake.focus.side_effect = pas.pcb.PCBridgeError("focus unsupported")
        emitted: list[dict] = []
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            parsed = pas.build_parser().parse_args(["--max-steps", "1", "--interval-s", "0", "--stop-file", str(stop_file)])
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._ui_info()),
                mock.patch.object(pas, "_emit", side_effect=emitted.append),
                mock.patch.object(pas.time, "sleep") as sleep_mock,
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("missing")),
            ):
                rc = pas.run_loop(parsed, client=fake)
            self.assertEqual(rc, 0)
            fake.focus.assert_called_once()
            sleep_mock.assert_not_called()
            self.assertIn({"kind": "focus_warning", "error": "focus unsupported"}, emitted)
            focus_notes = [c for c in fake.note.call_args_list if c.args and c.args[0] == "focus_game"]
            self.assertEqual(len(focus_notes), 1)
            self.assertEqual(focus_notes[0].kwargs.get("error"), "focus unsupported")
            # Loop continued and executed step 0
            self.assertTrue(any(e.get("kind") == "step" and e.get("step") == 0 for e in emitted))



class TestPCAutoStoryStallTurnAndMapGoto(unittest.TestCase):
    @staticmethod
    def _make_world_image(shift_x: int = 0, shift_y: int = 0, bg: int = 40) -> Image.Image:
        import cv2

        arr = np.full((1080, 1920, 3), bg, dtype=np.uint8)
        mx1, my1, mx2, my2 = pas.obs_mod._scaled_roi(Image.fromarray(arr), "minimap_box", (28, 42, 348, 362))
        mm = np.full((my2 - my1, mx2 - mx1, 3), 50, dtype=np.uint8)
        cv2.line(mm, (40 + shift_x, 20 + shift_y), (180 + shift_x, 240 + shift_y), (190, 190, 190), 8)
        cv2.line(mm, (20 + shift_x, 120 + shift_y), (220 + shift_x, 80 + shift_y), (160, 160, 160), 6)
        cv2.circle(mm, (120 + shift_x, 110 + shift_y), 18, (210, 210, 210), 4)
        arr[my1:my2, mx1:mx2] = mm
        return Image.fromarray(arr)

    def test_minimap_motion_detects_stationary_and_shifted_terrain(self):
        im_a = self._make_world_image(0, 0, bg=20)
        im_same_mm = self._make_world_image(0, 0, bg=200)
        moved_same = pas._minimap_motion_px(im_a, im_same_mm)
        self.assertIsNotNone(moved_same)
        assert moved_same is not None
        self.assertLess(moved_same[0], pas.MINIMAP_MOVE_RESET_PX)

        im_moved = self._make_world_image(16, -10, bg=200)
        moved = pas._minimap_motion_px(im_a, im_moved)
        self.assertIsNotNone(moved)
        assert moved is not None
        self.assertGreater(moved[0], 6.0)

        flat = Image.new("RGB", (1920, 1080), color=(30, 30, 30))
        self.assertIsNone(pas._minimap_motion_px(flat, flat))

    def test_compute_damped_turn_suppresses_reversal_oscillation(self):
        t1, s1 = pas._compute_damped_turn(50.0, 140.0, None, None, 1.0)
        self.assertGreater(t1, 0.0)
        self.assertAlmostEqual(s1, 1.0)
        t2, s2 = pas._compute_damped_turn(-40.0, 138.0, 50.0, 140.0, s1)
        self.assertLess(t2, 0.0)
        self.assertLess(s2, s1)
        t3, _ = pas._compute_damped_turn(10.0, 138.0, -40.0, 138.0, s2)
        self.assertEqual(t3, 0.0)

    def test_camera_spin_with_stationary_minimap_triggers_recovery(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        frames = [self._make_world_image(0, 0, bg=20 if i % 2 == 0 else 210) for i in range(7)]
        fake.capture_pil_image.side_effect = frames
        world_info = {
            "state": "world",
            "size": [1920, 1080],
            "heading_deg": 135.0,
            "heading_iou": 0.9,
            "camera_deg": 135.0,
            "camera_snr": 10.0,
            "has_f": False,
            "f_ratio": 0.0,
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = types.SimpleNamespace(
                max_steps=7,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                no_focus=True,
                no_initial_map_goto=True,
                legacy_blind_sprint=True,
                legacy_nav_branch=True,
                dry_run=False,
                stop_file=str(stop_file),
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=world_info),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas.tp, "teleport_via_quest_goto", return_value={"ok": True}) as tp_mock,
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            self.assertEqual(rc, 0)
            self.assertGreaterEqual(tp_mock.call_count, 1)

    def _run_navigation_positions(self, positions):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {
            "details": {"width": 1920, "height": 1080}
        }
        frames = [self._make_world_image(position, 0) for position in positions]
        fake.capture_pil_image.side_effect = [frames[0], *frames]
        world_info = {
            "state": "world",
            "has_f": False,
            "heading_deg": 0.0,
            "camera_deg": 0.0,
            "camera_snr": 8.0,
        }
        emitted = []
        with tempfile.TemporaryDirectory() as temporary_dir:
            stop_file = pathlib.Path(temporary_dir) / "last_stop.json"
            args = types.SimpleNamespace(
                max_steps=len(frames) + 1,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                no_focus=True,
                no_initial_map_goto=True,
                legacy_blind_sprint=True,
                legacy_nav_branch=True,
                dry_run=False,
                stop_file=str(stop_file),
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=world_info),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas, "_frame_delta", return_value=10.0),
                mock.patch.object(pas, "_emit", side_effect=emitted.append),
                mock.patch.object(pas.tp, "teleport_via_quest_goto", return_value={"ok": True}) as teleport_mock,
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
            ):
                self.assertEqual(pas.run_loop(args, client=fake), 0)
            handoff = json.loads(stop_file.read_text(encoding="utf-8"))
        return fake, teleport_mock, emitted, handoff

    def test_peel_motion_preserves_stall_and_escalates_to_teleport(self):
        for peel_shift in (6, 7):
            with self.subTest(peel_shift=peel_shift):
                fake, teleport_mock, emitted, handoff = self._run_navigation_positions(
                    [0, 0, 0, peel_shift, peel_shift, peel_shift]
                )
                teleport_mock.assert_called_once()
                steps = [event for event in emitted if event["kind"] == "step"]
                self.assertEqual([event["stall_streak"] for event in steps], [0, 1, 2, 2, 3, 0])
                self.assertEqual(sum(event["action"].startswith("unstuck_peel(") for event in steps), 1)
                self.assertEqual(handoff["recoveries"], 1)
                self.assertEqual(fake.key_hold.call_args_list[0], mock.call("v", hold_ms=100, post_ms=600))
                self.assertEqual(sum(call.args[0] == "v" for call in fake.key_hold.call_args_list), 1)

    def test_forward_motion_after_peel_still_resets_stall(self):
        _, teleport_mock, emitted, handoff = self._run_navigation_positions([0, 0, 0, 6, 12])
        teleport_mock.assert_not_called()
        steps = [event for event in emitted if event["kind"] == "step"]
        self.assertEqual([event["stall_streak"] for event in steps], [0, 1, 2, 2, 0])
        self.assertEqual(handoff["stall_streak"], 0)

    def test_repeated_peels_hit_recovery_limit_before_step_budget(self):
        positions = []
        for attempt in range(pas.MAX_RECOVERIES + 1):
            anchor = attempt * 6
            positions.extend([anchor, anchor, anchor, anchor + 6, anchor + 6, anchor + 6])
        _, teleport_mock, emitted, handoff = self._run_navigation_positions(positions)
        self.assertEqual(teleport_mock.call_count, pas.MAX_RECOVERIES)
        self.assertEqual(handoff["reason"], "stall-limit")
        self.assertLess(handoff["steps_run"], 300)
        self.assertEqual(emitted[-1]["reason"], "stall-limit")

    def test_initial_map_goto_runs_once_when_far_and_skips_when_close(self):
        world_info = {
            "state": "world",
            "size": [1920, 1080],
            "heading_deg": 0.0,
            "heading_iou": 0.9,
            "camera_deg": 0.0,
            "camera_snr": 8.0,
            "has_f": False,
            "f_ratio": 0.0,
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }
        fake_far = mock.MagicMock()
        fake_far.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake_far.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 40, 50))
        with tempfile.TemporaryDirectory() as td:
            args = types.SimpleNamespace(
                max_steps=2,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                no_focus=True,
                no_initial_map_goto=False,
                dry_run=False,
                stop_file=str(pathlib.Path(td) / "last_stop.json"),
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=world_info),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value={"xy": (147, 142), "dist_px": 63.1, "is_rim_clamped": False, "elevation": "same", "has_portal_badge": False, "area": 40.0}),
                mock.patch.object(pas.tp, "teleport_via_quest_goto", return_value={"ok": True, "reason": "OK"}) as tp_mock,
                mock.patch.object(pas.mp, "plan_from_pil", return_value=({"segments": []}, None)),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                fake_far.attach_mock(tp_mock, "teleport")
                pas.run_loop(args, client=fake_far)
            self.assertEqual(tp_mock.call_count, 1)
            self.assertLess(
                fake_far.mock_calls.index(mock.call.key_hold("v", hold_ms=100, post_ms=600)),
                fake_far.mock_calls.index(mock.call.teleport(backend="pc_bridge", pc_client=mock.ANY)),
            )

        fake_near = mock.MagicMock()
        fake_near.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake_near.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 40, 50))
        with tempfile.TemporaryDirectory() as td:
            args = types.SimpleNamespace(
                max_steps=2,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                no_focus=True,
                no_initial_map_goto=False,
                dry_run=False,
                stop_file=str(pathlib.Path(td) / "last_stop.json"),
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=world_info),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value={"xy": (116, 112), "dist_px": 20.0, "is_rim_clamped": False, "elevation": "same", "has_portal_badge": False, "area": 40.0}),
                mock.patch.object(pas.tp, "teleport_via_quest_goto", return_value={"ok": True, "reason": "OK"}) as tp_mock,
                mock.patch.object(pas.mp, "plan_from_pil", return_value=({"segments": []}, None)),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                pas.run_loop(args, client=fake_near)
            self.assertEqual(tp_mock.call_count, 0)

class TestPCAutoStoryStallSnapshots(unittest.TestCase):
    @staticmethod
    def _skip_state() -> dict:
        return {
            "state": "dialogue_skip",
            "size": [1920, 1080],
            "skip": {"found": True, "score": 0.83, "click_xy": [1458, 60]},
            "confirm": {"found": False, "click_xy": [1162, 760]},
        }

    @staticmethod
    def _ui_state() -> dict:
        return {
            "state": "ui_or_dialogue",
            "size": [1920, 1080],
            "combat": {"in_combat": False},
        }

    def test_stall_keep_default_is_100(self):
        self.assertEqual(pas.STALL_SNAPSHOT_KEEP, 100)
        parser = pas.build_parser()
        args = parser.parse_args([])
        self.assertEqual(args.stall_keep, 100)
        self.assertEqual(parser.parse_args(["--stall-keep", "7"]).stall_keep, 7)

    def test_save_writes_jpeg_and_prunes_to_keep(self):
        with tempfile.TemporaryDirectory() as td:
            out = pathlib.Path(td) / "stalls"
            for s in range(5):
                path = pas.save_stall_snapshot(
                    Image.new("RGB", (64, 32), color=(s, s, s)),
                    step=s,
                    event="stall",
                    out_dir=out,
                    keep=3,
                )
                self.assertTrue(path)
            files = sorted(p.name for p in out.glob("stall_step*.jpg"))
            self.assertEqual(
                files,
                ["stall_step0002_stall.jpg", "stall_step0003_stall.jpg", "stall_step0004_stall.jpg"],
            )
            with Image.open(out / "stall_step0004_stall.jpg") as im:
                self.assertEqual(im.size, (64, 32))
                self.assertEqual(im.format, "JPEG")

            # Same step + different events -> distinct files, prune keeps newest by mtime
            pas.save_stall_snapshot(Image.new("RGB", (8, 8)), step=5, event="peel_R", out_dir=out, keep=3)
            files2 = sorted(p.name for p in out.glob("stall_step*.jpg"))
            self.assertIn("stall_step0005_peel_R.jpg", files2)
            self.assertEqual(len(files2), 3)

    def test_save_none_frame_and_unwritable_dir_is_best_effort(self):
        self.assertIsNone(pas.save_stall_snapshot(None, step=1, event="stall", out_dir=pathlib.Path(tempfile.gettempdir()) / "unused"))
        with tempfile.TemporaryDirectory() as td:
            blocker = pathlib.Path(td) / "blocker"
            blocker.write_text("not a dir", encoding="utf-8")
            self.assertIsNone(pas.save_stall_snapshot(Image.new("RGB", (8, 8)), step=0, event="stall", out_dir=blocker))

    def _run_args(self, td, max_steps: int):
        td = pathlib.Path(td)
        return types.SimpleNamespace(
            max_steps=max_steps,
            max_minutes=1.0,
            interval_s=0.0,
            no_skip=False,
            no_focus=True,
            dry_run=False,
            stop_file=str(td / "last_stop.json"),
        )

    def test_run_loop_saves_skip_click_snapshots(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 40, 50))
        with tempfile.TemporaryDirectory() as td_raw:
            td = pathlib.Path(td_raw)
            with (
                mock.patch.object(pas, "classify_pc_state", side_effect=[self._skip_state(), self._skip_state()]),
                mock.patch.object(pas.time, "sleep"),
                mock.patch.object(pas.time, "monotonic", side_effect=[0.0, 1.0, 2.0]),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(self._run_args(td, 2), client=fake)
            self.assertEqual(rc, 0)
            stalls = td / "stalls"
            names = sorted(p.name for p in stalls.glob("stall_step*.jpg"))
            self.assertEqual(names, ["stall_step0000_skip_click.jpg", "stall_step0001_skip_click.jpg"])
            with Image.open(stalls / names[0]) as im:
                self.assertEqual(im.size, (1920, 1080))

    def test_exception_path_saves_last_good_frame(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        frame = Image.new("RGB", (1920, 1080), color=(90, 20, 20))
        fake.capture_pil_image.side_effect = [frame, frame, RuntimeError("bridge dropped")]
        with tempfile.TemporaryDirectory() as td_raw:
            td = pathlib.Path(td_raw)
            with (
                mock.patch.object(pas, "classify_pc_state", side_effect=[self._ui_state(), self._ui_state()]),
                mock.patch.object(pas.time, "sleep"),
                mock.patch.object(pas.time, "monotonic", side_effect=[0.0, 1.0, 2.0, 3.0]),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                with self.assertRaisesRegex(RuntimeError, "bridge dropped"):
                    pas.run_loop(self._run_args(td, 5), client=fake)
            stalls = td / "stalls"
            names = sorted(p.name for p in stalls.glob("stall_step*.jpg"))
            # step1 ui_stuck increment (step0 delta is 999 -> reset) + exception snapshot of the last good frame
            self.assertEqual(
                names,
                ["stall_step0001_exception.jpg", "stall_step0001_ui_stuck.jpg"],
            )


class TestPCAutoStoryCaptureFreezeGuard(unittest.TestCase):
    @staticmethod
    def _world_info() -> dict:
        return {
            "state": "world",
            "size": [1920, 1080],
            "heading_deg": 0.0,
            "heading_iou": 0.9,
            "camera_deg": 0.0,
            "camera_snr": 8.0,
            "has_f": False,
            "f_ratio": 0.0,
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }

    @staticmethod
    def _make_frozen_client() -> mock.MagicMock:
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        # Frozen capture: every capture returns the exact same frame.
        fake.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 40, 50))
        return fake

    def test_capture_freeze_recovery_check_thresholds(self):
        cli = mock.MagicMock()
        ref = Image.new("RGB", (64, 64), color=(10, 10, 10))
        # Still frozen: new frame identical to ref -> delta 0 < STALL_DELTA_MIN
        cli.capture_pil_image.return_value = ref
        with mock.patch.object(pas.time, "sleep"):
            frozen, delta = pas._capture_freeze_recovery_check(cli, ref)
        self.assertTrue(frozen)
        self.assertLess(delta, pas.STALL_DELTA_MIN)
        cli.focus.assert_called_once()
        cli.key_hold.assert_called_once_with("esc", hold_ms=100, post_ms=900)

        # Recovered: new frame differs -> delta >= STALL_DELTA_MIN
        cli2 = mock.MagicMock()
        cli2.capture_pil_image.return_value = Image.new("RGB", (64, 64), color=(240, 240, 240))
        with mock.patch.object(pas.time, "sleep"):
            frozen2, delta2 = pas._capture_freeze_recovery_check(cli2, ref)
        self.assertFalse(frozen2)
        self.assertGreaterEqual(delta2, pas.STALL_DELTA_MIN)

    def test_run_loop_stops_capture_frozen_without_teleport_or_back_turn(self):
        fake = self._make_frozen_client()
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = types.SimpleNamespace(
                max_steps=12,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                no_focus=True,
                no_initial_map_goto=True,
                dry_run=False,
                stop_file=str(stop_file),
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._world_info()),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas, "_minimap_motion_px", return_value=None),
                mock.patch.object(pas.tp, "teleport_via_quest_goto", return_value={"ok": True}) as tp_mock,
                mock.patch.object(pas.time, "sleep"),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            self.assertEqual(rc, 0)
            data = json.loads(stop_file.read_text(encoding="utf-8"))
            self.assertEqual(data["reason"], "capture-frozen")
            self.assertFalse(data["ok"])
            # Never teleported and never sent the 110deg back-turn ("s" hold_ms=800):
            # freeze detection stops clean before stall recovery escalates.
            tp_mock.assert_not_called()
            back_turns = [c for c in fake.key_hold.call_args_list if c.args[0] == "s" and c.kwargs.get("hold_ms") == 800]
            self.assertEqual(back_turns, [])
            # Recovery attempted exactly once: focus + ESC.
            fake.focus.assert_called_once()
            esc_calls = [c for c in fake.key_hold.call_args_list if c.args[0] == "esc" and c.kwargs.get("hold_ms") == 100]
            self.assertEqual(len(esc_calls), 1)
            stop_notes = [c for c in fake.note.call_args_list if c.args and c.args[0] == "capture_frozen_stop"]
            self.assertEqual(len(stop_notes), 1)
            stalls = pathlib.Path(td) / "stalls"
            self.assertTrue(list(stalls.glob("stall_step*_capture_frozen.jpg")))

    def test_run_loop_teleport_failure_with_frozen_capture_stops_clean(self):
        fake = self._make_frozen_client()
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = types.SimpleNamespace(
                max_steps=12,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                no_focus=True,
                no_initial_map_goto=True,
                dry_run=False,
                stop_file=str(stop_file),
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._world_info()),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                # Minimap readable but terrain never moves (frozen frame).
                mock.patch.object(pas, "_minimap_motion_px", return_value=(0.0, 0.9)),
                mock.patch.object(pas.tp, "teleport_via_quest_goto", return_value={"ok": False, "reason": "MAP_FAIL"}) as tp_mock,
                mock.patch.object(pas.time, "sleep"),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            self.assertEqual(rc, 0)
            data = json.loads(stop_file.read_text(encoding="utf-8"))
            self.assertEqual(data["reason"], "capture-frozen")
            self.assertEqual(data["recoveries"], 1)
            tp_mock.assert_called_once()
            back_turns = [c for c in fake.key_hold.call_args_list if c.args[0] == "s" and c.kwargs.get("hold_ms") == 800]
            self.assertEqual(back_turns, [])
            stop_notes = [c for c in fake.note.call_args_list if c.args and c.args[0] == "capture_frozen_stop"]
            self.assertEqual(len(stop_notes), 1)


class TestPCAutoStoryTurnVerifyAndInputRetry(unittest.TestCase):
    def test_verify_turn_overshoot_adapts_px_per_deg(self):
        cli = mock.MagicMock()
        cli.capture_pil_image.return_value = Image.new("RGB", (64, 64))

        # Overshoot: commanded 20deg but camera moved 50deg (>1.8x) -> shrink, floor 10.0
        with mock.patch.object(pas.obs_mod, "detect_minimap_camera", return_value=(50.0, 9.0)):
            ppd, note = pas._verify_turn_overshoot(cli, 20.0, 0.0, 14.3)
        self.assertEqual(ppd, pas.TURN_VERIFY_PPD_FLOOR)
        self.assertIn("ppd=14.30->10.00", note)
        self.assertIn("act=50.0", note)

        # Reverse direction (camera wrapped to 330deg, i.e. -30) -> shrink to the floor
        with mock.patch.object(pas.obs_mod, "detect_minimap_camera", return_value=(330.0, 9.0)):
            ppd2, note2 = pas._verify_turn_overshoot(cli, 20.0, 0.0, 14.3)
        self.assertEqual(ppd2, pas.TURN_VERIFY_PPD_FLOOR)
        self.assertIn("act=-30.0", note2)

        # Within ratio -> unchanged, empty note
        with mock.patch.object(pas.obs_mod, "detect_minimap_camera", return_value=(20.0, 9.0)):
            ppd3, note3 = pas._verify_turn_overshoot(cli, 20.0, 0.0, 14.3)
        self.assertEqual(ppd3, 14.3)
        self.assertEqual(note3, "")

        # Unreadable camera (low SNR/IoU) -> skip verification, never block
        with mock.patch.object(pas.obs_mod, "detect_minimap_camera", return_value=(-1.0, 0.0)):
            ppd4, note4 = pas._verify_turn_overshoot(cli, 20.0, 0.0, 14.3)
        self.assertEqual(ppd4, 14.3)
        self.assertEqual(note4, "")

        # Capture raises -> skip verification
        cli.capture_pil_image.side_effect = RuntimeError("bridge down")
        ppd5, note5 = pas._verify_turn_overshoot(cli, 20.0, 0.0, 14.3)
        self.assertEqual(ppd5, 14.3)
        self.assertEqual(note5, "")

    def test_input_retry_client_retries_once_after_neutral(self):
        inner = mock.MagicMock()
        inner.key_hold.side_effect = [
            pas.pcb.PCBridgeError("requested input is already held by user"),
            None,
        ]
        proxy = pas._InputRetryClient(inner)
        self.assertIsNone(proxy.key_hold("w", hold_ms=100))
        self.assertEqual(inner.key_hold.call_count, 2)
        inner.neutral.assert_called_once()

    def test_input_retry_client_propagates_other_errors(self):
        inner = mock.MagicMock()
        inner.click_at.side_effect = pas.pcb.PCBridgeError("bridge exploded")
        proxy = pas._InputRetryClient(inner)
        with self.assertRaisesRegex(pas.pcb.PCBridgeError, "bridge exploded"):
            proxy.click_at(10, 20)
        self.assertEqual(inner.click_at.call_count, 1)
        inner.neutral.assert_not_called()

    def test_input_retry_client_non_retryable_methods_pass_through(self):
        inner = mock.MagicMock()
        inner.status.return_value = {"ok": True}
        proxy = pas._InputRetryClient(inner)
        self.assertEqual(proxy.status(), {"ok": True})
        self.assertEqual(proxy.some_attribute, inner.some_attribute)

    def test_run_loop_inputs_use_retry_wrapper(self):
        # A held-input error on the first press_f is neutral-ed and retried in-loop.
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        frame = Image.new("RGB", (1920, 1080), color=(40, 40, 50))
        fake.capture_pil_image.return_value = frame
        world_f_info = {
            "state": "world",
            "size": [1920, 1080],
            "heading_deg": 0.0,
            "heading_iou": 0.9,
            "camera_deg": 0.0,
            "camera_snr": 8.0,
            "has_f": True,
            "f_ratio": 0.9,
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }
        fake.key_hold.side_effect = [
            pas.pcb.PCBridgeError("requested input is already held by user"),
            None,
        ]
        with tempfile.TemporaryDirectory() as td:
            args = types.SimpleNamespace(
                max_steps=1,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                no_focus=True,
                no_initial_map_goto=True,
                dry_run=False,
                stop_file=str(pathlib.Path(td) / "last_stop.json"),
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=world_f_info),
                mock.patch.object(pas.obs_mod, "ocr_f_prompt_text", return_value="调查"),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            self.assertEqual(rc, 0)
            self.assertEqual(fake.key_hold.call_count, 2)
            fake.neutral.assert_called()  # once from the retry path (+ once in finally)


class TestPCAutoStoryFLoopGuard(unittest.TestCase):
    @staticmethod
    def _world_f_info(has_f: bool = True) -> dict:
        return {
            "state": "world",
            "size": [1920, 1080],
            "heading_deg": 0.0,
            "heading_iou": 0.9,
            "camera_deg": 0.0,
            "camera_snr": 8.0,
            "has_f": has_f,
            "f_ratio": 0.9 if has_f else 0.0,
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }

    @staticmethod
    def _ui_info() -> dict:
        return {
            "state": "ui_or_dialogue",
            "size": [1920, 1080],
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }

    @staticmethod
    def _make_world_frame(shift_x: int = 0) -> Image.Image:
        return TestPCAutoStoryStallTurnAndMapGoto._make_world_image(shift_x=shift_x, shift_y=0)

    def _run_args(self, td: str, max_steps: int) -> types.SimpleNamespace:
        return types.SimpleNamespace(
            max_steps=max_steps,
            max_minutes=1.0,
            interval_s=0.0,
            no_skip=False,
            no_focus=True,
            no_initial_map_goto=True,
            dry_run=False,
            stop_file=str(pathlib.Path(td) / "last_stop.json"),
        )

    def test_repeated_f_triggers_cooldown_and_navigates_with_garbled_ocr(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        stationary = self._make_world_frame(0)
        fake.capture_pil_image.return_value = stationary
        # Garbled OCR text changing every frame must still hit the repeated-F guard.
        ocr_texts = [". , |", "调查", "调香", "| .", "·", "调查", "查"]
        emitted: list[dict] = []
        with tempfile.TemporaryDirectory() as td:
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._world_f_info(True)),
                mock.patch.object(pas.obs_mod, "ocr_f_prompt_text", side_effect=ocr_texts),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas, "_emit", side_effect=emitted.append),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
            ):
                rc = pas.run_loop(self._run_args(td, 7), client=fake)
        self.assertEqual(rc, 0)
        keys = [c.args[0] for c in fake.key_hold.call_args_list]
        # 3 consecutive F presses -> cooldown triggers on step 3 (presses V) -> steps 4..6 run closed-loop nav_sprint (send_action)
        self.assertEqual(keys[:4], ["f", "f", "f", "v"])
        self.assertGreaterEqual(fake.send_action.call_count, 1)
        cooldown_notes = [c for c in fake.note.call_args_list if c.args and c.args[0] == "f_loop_cooldown"]
        self.assertGreaterEqual(len(cooldown_notes), 3)
        # During cooldown navigation steps, stall_streak must NOT be zeroed out by F presses.
        steps = [e for e in emitted if e["kind"] == "step"]
        self.assertGreaterEqual(steps[-1]["stall_streak"], 1)

    def test_f_loop_resets_on_minimap_move_during_cooldown(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        still = self._make_world_frame(0)
        moved = self._make_world_frame(16)
        # steps 0..2: press F (still); step 3: cooldown (still, press v); step 4: moved far -> resets & presses F
        fake.capture_pil_image.side_effect = [still, still, still, still, moved]
        with tempfile.TemporaryDirectory() as td:
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._world_f_info(True)),
                mock.patch.object(pas.obs_mod, "ocr_f_prompt_text", return_value="调查"),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(self._run_args(td, 5), client=fake)
        self.assertEqual(rc, 0)
        keys = [c.args[0] for c in fake.key_hold.call_args_list]
        self.assertEqual(keys, ["f", "f", "f", "v", "f"])

    def test_f_loop_resets_when_prompt_disappears_or_leaving_world(self):
        # Case A: prompt disappears for 1 step after cooldown starts
        fake_a = mock.MagicMock()
        fake_a.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake_a.capture_pil_image.return_value = self._make_world_frame(0)
        states_a = [
            self._world_f_info(True),
            self._world_f_info(True),
            self._world_f_info(True),
            self._world_f_info(True),   # cooldown -> press v
            self._world_f_info(False),  # prompt gone -> reset
            self._world_f_info(True),   # allowed to press f again
        ]
        with tempfile.TemporaryDirectory() as td:
            with (
                mock.patch.object(pas, "classify_pc_state", side_effect=states_a),
                mock.patch.object(pas.obs_mod, "ocr_f_prompt_text", return_value="调查"),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                self.assertEqual(pas.run_loop(self._run_args(td, 6), client=fake_a), 0)
        self.assertEqual([c.args[0] for c in fake_a.key_hold.call_args_list], ["f", "f", "f", "v", "f"])
        self.assertGreaterEqual(fake_a.send_action.call_count, 1)

        # Case B: entering ui_or_dialogue resets cooldown and streak
        fake_b = mock.MagicMock()
        fake_b.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake_b.capture_pil_image.return_value = self._make_world_frame(0)
        states_b = [
            self._world_f_info(True),
            self._world_f_info(True),
            self._world_f_info(True),
            self._world_f_info(True),   # cooldown -> press v
            self._ui_info(),            # leaves world -> reset
            self._world_f_info(True),   # allowed to press f again
        ]
        with tempfile.TemporaryDirectory() as td:
            with (
                mock.patch.object(pas, "classify_pc_state", side_effect=states_b),
                mock.patch.object(pas.obs_mod, "ocr_f_prompt_text", return_value="调查"),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                self.assertEqual(pas.run_loop(self._run_args(td, 6), client=fake_b), 0)
        self.assertEqual([c.args[0] for c in fake_b.key_hold.call_args_list], ["f", "f", "f", "v", "f", "f"])

    def test_blocked_f_prompt_stops_even_during_cooldown(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = self._make_world_frame(0)
        # steps 0..2: press F; step 3: enters cooldown; step 4: blocked prompt MUST stop immediately
        ocr_texts = ["调查", "调查", "调查", "调查", "领取全部奖励"]
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._world_f_info(True)),
                mock.patch.object(pas.obs_mod, "ocr_f_prompt_text", side_effect=ocr_texts),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(self._run_args(td, 8), client=fake)
            self.assertEqual(rc, 0)
            data = json.loads(stop_file.read_text(encoding="utf-8"))
        self.assertTrue(data["reason"].startswith("blocked-f-prompt:"))
        self.assertEqual(data["steps_run"], 5)
        self.assertEqual([c.args[0] for c in fake.key_hold.call_args_list], ["f", "f", "f", "v"])


class TestPCAutoStoryTransientCaptureRetry(unittest.TestCase):
    @staticmethod
    def _ui_info() -> dict:
        return {
            "state": "ui_or_dialogue",
            "size": [1920, 1080],
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }

    def test_is_transient_capture_error_marker_matching(self):
        self.assertTrue(
            pas._is_transient_capture_error(
                pas.pcb.PCBridgeError("Empty/Black/Flat capture; real game pixels unverified")
            )
        )
        self.assertFalse(pas._is_transient_capture_error(pas.pcb.PCBridgeError("target window is not foreground")))
        self.assertFalse(pas._is_transient_capture_error(pas.pcb.PCBridgeError("connection reset")))
        self.assertFalse(pas._is_transient_capture_error(RuntimeError("empty/black/flat capture")))

    def test_run_loop_retries_transient_black_capture_and_recovers(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        good = Image.new("RGB", (1920, 1080), color=(40, 60, 80))
        transient = pas.pcb.PCBridgeError("empty/black/flat capture; real game pixels unverified")
        fake.capture_pil_image.side_effect = [transient, transient, good]
        with tempfile.TemporaryDirectory() as td:
            args = types.SimpleNamespace(
                max_steps=1,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                no_focus=True,
                dry_run=False,
                stop_file=str(pathlib.Path(td) / "last_stop.json"),
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._ui_info()),
                mock.patch.object(pas.time, "sleep") as sleep_mock,
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.capture_pil_image.call_count, 3)
        self.assertEqual(sleep_mock.call_args_list, [mock.call(pas.TRANSIENT_CAPTURE_RETRY_SLEEP_S)] * 2)
        retry_notes = [c for c in fake.note.call_args_list if c.args and c.args[0] == "capture_transient_retry_ok"]
        self.assertEqual(len(retry_notes), 1)
        self.assertIn("2", retry_notes[0].kwargs.get("reason", ""))

    def test_transient_capture_exhausted_raises_and_writes_stop_handoff(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        transient = pas.pcb.PCBridgeError("empty/black/flat capture; real game pixels unverified")
        fake.capture_pil_image.side_effect = [transient] * (pas.TRANSIENT_CAPTURE_RETRIES + 2)
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = types.SimpleNamespace(
                max_steps=2,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                no_focus=True,
                dry_run=False,
                stop_file=str(stop_file),
            )
            with (
                mock.patch.object(pas.time, "sleep") as sleep_mock,
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                with self.assertRaisesRegex(pas.pcb.PCBridgeError, "empty/black/flat"):
                    pas.run_loop(args, client=fake)
            data = json.loads(stop_file.read_text(encoding="utf-8"))
        self.assertEqual(fake.capture_pil_image.call_count, pas.TRANSIENT_CAPTURE_RETRIES + 1)
        self.assertEqual(sleep_mock.call_count, pas.TRANSIENT_CAPTURE_RETRIES)
        self.assertFalse(data["ok"])
        self.assertTrue(data["reason"].startswith("exception:PCBridgeError:empty/black/flat"))
        fake.neutral.assert_called_once()

    def test_non_transient_pc_bridge_error_is_not_retried(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.side_effect = pas.pcb.PCBridgeError("connection reset")
        with tempfile.TemporaryDirectory() as td:
            args = types.SimpleNamespace(
                max_steps=2,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                no_focus=True,
                dry_run=False,
                stop_file=str(pathlib.Path(td) / "last_stop.json"),
            )
            with (
                mock.patch.object(pas.time, "sleep") as sleep_mock,
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                with self.assertRaisesRegex(pas.pcb.PCBridgeError, "connection reset"):
                    pas.run_loop(args, client=fake)
        self.assertEqual(fake.capture_pil_image.call_count, 1)
        sleep_mock.assert_not_called()


class TestPCAutoStoryPhotoSuccessPopup(unittest.TestCase):
    @staticmethod
    def _non_flat_frame(size: tuple[int, int] = (1920, 1080)) -> Image.Image:
        w, h = size
        arr = np.full((h, w, 3), 25, dtype=np.uint8)
        arr[h // 4 :, :] = 180
        arr[int(h * 0.05) : int(h * 0.10), int(w * 0.45) : int(w * 0.55)] = (220, 195, 140)
        return Image.fromarray(arr)

    def test_photo_close_btn_scales_to_1080p_and_1440p(self):
        self.assertEqual(ui_coords.ref_to_client(*pas.PHOTO_CLOSE_BTN_REF, 1920, 1080), (1862, 44))
        self.assertEqual(ui_coords.ref_to_client(*pas.PHOTO_CLOSE_BTN_REF, 2560, 1440), (2482, 59))

    def test_detect_photo_success_popup_matches_and_rejects_noise(self):
        im_1080 = self._non_flat_frame((1920, 1080))
        im_1440 = self._non_flat_frame((2560, 1440))
        hit_ocr = mock.MagicMock(return_value=([([[0, 0], [100, 0], [100, 30], [0, 30]], "拍摄成功", 0.96)], 0.01))
        with mock.patch.object(pas.obs_mod, "_get_ocr", return_value=hit_ocr):
            res = pas.detect_photo_success_popup(im_1080)
            self.assertTrue(res["found"])
            self.assertEqual(res["text"], "拍摄成功")
            self.assertEqual(res["click_xy"], [1862, 44])
            res_1440 = pas.detect_photo_success_popup(im_1440)
            self.assertTrue(res_1440["found"])
            self.assertEqual(res_1440["click_xy"], [2482, 59])

        # Non-matching text (ordinary dialogue/UI) must not trigger
        miss_ocr = mock.MagicMock(return_value=([([[0, 0], [100, 0], [100, 30], [0, 30]], "星穹列车", 0.95)], 0.01))
        with mock.patch.object(pas.obs_mod, "_get_ocr", return_value=miss_ocr):
            self.assertFalse(pas.detect_photo_success_popup(im_1080)["found"])

        # Flat frames must be rejected without calling OCR
        ocr_guard = mock.MagicMock()
        with mock.patch.object(pas.obs_mod, "_get_ocr", return_value=ocr_guard):
            for color in ((0, 0, 0), (255, 255, 255)):
                self.assertFalse(pas.detect_photo_success_popup(Image.new("RGB", (1920, 1080), color=color))["found"])
        ocr_guard.assert_not_called()

        # OCR failure must not raise
        with mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=RuntimeError("ocr down")):
            self.assertFalse(pas.detect_photo_success_popup(im_1080)["found"])

    def test_classify_pc_state_checks_photo_popup_only_in_fallback_branch(self):
        im = self._non_flat_frame((1920, 1080))
        photo_hit = {"found": True, "text": "拍摄成功", "score": 0.95, "click_xy": [1862, 44]}
        with (
            mock.patch.object(pas.obs_mod, "detect_minimap_heading", return_value=(-1.0, 0.0)),
            mock.patch.object(pas.obs_mod, "detect_combat_state", return_value={"in_combat": False}),
            mock.patch.object(pas.obs_mod, "detect_f_prompt", return_value=(False, 0.0)),
            mock.patch.object(pas, "detect_skip_confirm_dialog", return_value={"found": False}),
            mock.patch.object(pas, "detect_skip_button", return_value={"found": False}),
            mock.patch.object(pas, "detect_photo_success_popup", return_value=photo_hit) as photo_mock,
        ):
            st = pas.classify_pc_state(im)
        self.assertEqual(st["state"], "photo_success")
        self.assertEqual(st["photo"]["click_xy"], [1862, 44])
        photo_mock.assert_called_once()

        # World state must not invoke photo popup OCR
        with (
            mock.patch.object(pas.obs_mod, "detect_minimap_heading", return_value=(90.0, 0.9)),
            mock.patch.object(pas.obs_mod, "detect_minimap_camera", return_value=(90.0, 8.0)),
            mock.patch.object(pas.obs_mod, "detect_combat_state", return_value={"in_combat": False}),
            mock.patch.object(pas.obs_mod, "detect_f_prompt", return_value=(False, 0.0)),
            mock.patch.object(pas, "detect_skip_confirm_dialog", return_value={"found": False}),
            mock.patch.object(pas, "detect_skip_button", return_value={"found": False}),
            mock.patch.object(pas, "detect_photo_success_popup", return_value=photo_hit) as photo_mock2,
        ):
            st2 = pas.classify_pc_state(im)
        self.assertEqual(st2["state"], "world")
        photo_mock2.assert_not_called()

    def test_run_loop_closes_photo_popup_once_then_falls_back_to_ui_stuck_esc(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = self._non_flat_frame((1920, 1080))
        photo_state = {
            "state": "photo_success",
            "size": [1920, 1080],
            "photo": {"found": True, "text": "拍摄成功", "score": 0.97, "click_xy": [1862, 44]},
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }
        with tempfile.TemporaryDirectory() as td:
            args = types.SimpleNamespace(
                max_steps=6,
                max_minutes=1.0,
                interval_s=0.0,
                no_skip=False,
                no_focus=True,
                dry_run=False,
                stop_file=str(pathlib.Path(td) / "last_stop.json"),
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=photo_state),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
        self.assertEqual(rc, 0)
        # Clicks X only once, then falls back to ui_stuck -> press_f_advance -> press_esc_unstick
        self.assertEqual(fake.click_at.call_args_list, [mock.call(1862, 44, post_ms=700)])
        keys = [c.args[0] for c in fake.key_hold.call_args_list]
        self.assertEqual(keys, ["f", "f", "f", "esc", "esc"])
        close_notes = [c for c in fake.note.call_args_list if c.args and c.args[0] == "close_photo_popup(1862,44)"]
        self.assertEqual(len(close_notes), 1)


class TestPCAutoStoryScreenQuestDiamond(unittest.TestCase):
    @staticmethod
    def _draw_quest_diamond(arr: np.ndarray, cx: int, cy: int, radius: int = 14) -> np.ndarray:
        """Draw a synthetic HSR-style golden hollow quest diamond (RGB array)."""
        import cv2

        r = radius
        outer = np.array([[cx, cy - r], [cx + r, cy], [cx, cy + r], [cx - r, cy]], dtype=np.int32)
        dark_r = max(3, int(round(r * 0.50)))
        core_r = max(2, int(round(r * 0.30)))
        dark = np.array(
            [[cx, cy - dark_r], [cx + dark_r, cy], [cx, cy + dark_r], [cx - dark_r, cy]],
            dtype=np.int32,
        )
        core = np.array(
            [[cx, cy - core_r], [cx + core_r, cy], [cx, cy + core_r], [cx - core_r, cy]],
            dtype=np.int32,
        )
        # RGB gold ~(220, 178, 72) -> HSV ~(22, 172, 220)
        cv2.fillPoly(arr, [outer], (220, 178, 72))
        cv2.fillPoly(arr, [dark], (40, 26, 10))
        cv2.fillPoly(arr, [core], (242, 234, 185))
        return arr

    def _make_bg(self, width: int = 1920, height: int = 1080, color: tuple[int, int, int] = (75, 115, 155)) -> np.ndarray:
        return np.full((height, width, 3), color, dtype=np.uint8)

    def test_detects_synthetic_diamond_and_reports_offsets(self):
        for cx, cy, expected_sign in ((960, 540, 0), (1416, 232, 1), (282, 459, -1), (1580, 360, 1)):
            arr = self._make_bg()
            self._draw_quest_diamond(arr, cx, cy, radius=14)
            res = pas.detect_screen_quest_diamond(Image.fromarray(arr))
            self.assertTrue(res["found"], msg=f"cx={cx} cy={cy} res={res}")
            self.assertLessEqual(abs(res["pos_1080p"][0] - cx), 2)
            self.assertLessEqual(abs(res["pos_1080p"][1] - cy), 2)
            self.assertEqual(res["pos"], res["pos_1080p"])
            self.assertGreaterEqual(res["confidence"], 0.80)
            self.assertGreaterEqual(res["dice"], pas.SCREEN_DIAMOND_DICE_MIN)
            self.assertGreaterEqual(res["ring_contrast"], pas.SCREEN_DIAMOND_RING_CONTRAST_MIN)
            self.assertGreater(res["area"], pas.SCREEN_DIAMOND_AREA_MIN)
            self.assertIsNone(res["distance_m"])
            if expected_sign == 0:
                self.assertAlmostEqual(res["offset_x_norm"], 0.0, places=2)
            elif expected_sign > 0:
                self.assertGreater(res["offset_x_norm"], 0.3)
            else:
                self.assertLess(res["offset_x_norm"], -0.3)

    def test_scales_coords_for_1440p_client(self):
        arr = self._make_bg(2560, 1440)
        # (1280, 720) in 1440p maps to (960, 540); (1920, 480) maps to (1440, 360)
        self._draw_quest_diamond(arr, 1920, 480, radius=19)
        res = pas.detect_screen_quest_diamond(Image.fromarray(arr))
        self.assertTrue(res["found"], msg=res)
        self.assertLessEqual(abs(res["pos_1080p"][0] - 1440), 3)
        self.assertLessEqual(abs(res["pos_1080p"][1] - 360), 3)
        self.assertLessEqual(abs(res["pos"][0] - 1920), 4)
        self.assertLessEqual(abs(res["pos"][1] - 480), 4)
        self.assertAlmostEqual(res["offset_x_norm"], 0.5, delta=0.02)

    def test_excludes_all_fixed_ui_mask_regions(self):
        ui_positions = [
            (56, 295),    # top-left quest tracker duplicate diamond
            (180, 150),   # top-left minimap diamond
            (1420, 55),   # top-right menu icons
            (1760, 420),  # right-side party list
            (120, 980),   # bottom-left chat / Enter
            (1720, 880),  # bottom-right skill buttons
        ]
        for cx, cy in ui_positions:
            arr = self._make_bg()
            self._draw_quest_diamond(arr, cx, cy, radius=14)
            res = pas.detect_screen_quest_diamond(Image.fromarray(arr))
            self.assertFalse(res["found"], msg=f"UI mask leaked at ({cx},{cy}): {res}")

    def test_rejects_negative_shapes_and_flat_frames(self):
        import cv2

        # Flat frames
        for color in ((0, 0, 0), (255, 255, 255), (220, 180, 70)):
            res = pas.detect_screen_quest_diamond(Image.new("RGB", (1920, 1080), color=color))
            self.assertFalse(res["found"], msg=color)

        # Solid golden square
        sq = self._make_bg()
        cv2.rectangle(sq, (946, 526), (974, 554), (220, 178, 72), -1)
        self.assertFalse(pas.detect_screen_quest_diamond(Image.fromarray(sq))["found"])

        # Solid golden circle (no dark inner ring)
        cir = self._make_bg()
        cv2.circle(cir, (960, 540), 14, (220, 178, 72), -1)
        self.assertFalse(pas.detect_screen_quest_diamond(Image.fromarray(cir))["found"])

        # Solid golden diamond (no dark inner ring / pale core)
        solid_d = self._make_bg()
        pts = np.array([[960, 526], [974, 540], [960, 554], [946, 540]], dtype=np.int32)
        cv2.fillPoly(solid_d, [pts], (220, 178, 72))
        self.assertFalse(pas.detect_screen_quest_diamond(Image.fromarray(solid_d))["found"])

        # Elongated golden bar (bad aspect ratio)
        bar = self._make_bg()
        cv2.rectangle(bar, (920, 530), (1000, 548), (220, 178, 72), -1)
        self.assertFalse(pas.detect_screen_quest_diamond(Image.fromarray(bar))["found"])

        # Tiny sparkle and huge blob
        tiny = self._make_bg()
        self._draw_quest_diamond(tiny, 960, 540, radius=4)
        self.assertFalse(pas.detect_screen_quest_diamond(Image.fromarray(tiny))["found"])
        huge = self._make_bg()
        self._draw_quest_diamond(huge, 960, 540, radius=45)
        self.assertFalse(pas.detect_screen_quest_diamond(Image.fromarray(huge))["found"])

        # Asymmetric golden wedge
        asym = self._make_bg()
        pts_a = np.array([[960, 526], [982, 535], [965, 554], [954, 546]], dtype=np.int32)
        cv2.fillPoly(asym, [pts_a], (220, 178, 72))
        self.assertFalse(pas.detect_screen_quest_diamond(Image.fromarray(asym))["found"])

    def test_optional_distance_ocr_is_opt_in_and_safe(self):
        arr = self._make_bg()
        self._draw_quest_diamond(arr, 1141, 577, radius=14)
        # Put high-contrast noise directly below so std gate passes
        arr[600:625, 1110:1170] = 240
        arr[605:620, 1120:1160] = 30
        im = Image.fromarray(arr)

        with mock.patch.object(pas.obs_mod, "_get_ocr") as get_ocr:
            res_no_ocr = pas.detect_screen_quest_diamond(im)
        self.assertTrue(res_no_ocr["found"])
        self.assertIsNone(res_no_ocr["distance_m"])
        get_ocr.assert_not_called()

        fake_ocr = mock.MagicMock(return_value=([([[0, 0], [30, 0]], "39米", 0.96)], 0.01))
        with mock.patch.object(pas.obs_mod, "_get_ocr", return_value=fake_ocr):
            res_ok = pas.detect_screen_quest_diamond(im, ocr_distance=True)
        self.assertEqual(res_ok["distance_m"], 39)

        fake_ocr_m = mock.MagicMock(return_value=([([[0, 0], [30, 0]], "120 m", 0.80)], 0.01))
        with mock.patch.object(pas.obs_mod, "_get_ocr", return_value=fake_ocr_m):
            res_m = pas.detect_screen_quest_diamond(im, ocr_distance=True)
        self.assertEqual(res_m["distance_m"], 120)

        fake_ocr_low = mock.MagicMock(return_value=([([[0, 0], [30, 0]], "88米", 0.20)], 0.01))
        with mock.patch.object(pas.obs_mod, "_get_ocr", return_value=fake_ocr_low):
            res_low = pas.detect_screen_quest_diamond(im, ocr_distance=True)
        self.assertIsNone(res_low["distance_m"])

        with mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=RuntimeError("ocr down")):
            res_err = pas.detect_screen_quest_diamond(im, ocr_distance=True)
        self.assertTrue(res_err["found"])
        self.assertIsNone(res_err["distance_m"])

    def test_compute_screen_diamond_turn_deadband_sign_and_cap(self):
        self.assertEqual(pas._compute_screen_diamond_turn(0.0), 0.0)
        self.assertEqual(pas._compute_screen_diamond_turn(pas.SCREEN_DIAMOND_DEADBAND_NORM), 0.0)
        self.assertEqual(pas._compute_screen_diamond_turn(-pas.SCREEN_DIAMOND_DEADBAND_NORM), 0.0)
        right = pas._compute_screen_diamond_turn(0.5)
        left = pas._compute_screen_diamond_turn(-0.5)
        self.assertGreater(right, 0.0)
        self.assertAlmostEqual(left, -right, places=6)
        self.assertLessEqual(pas._compute_screen_diamond_turn(1.0, max_turn_deg=20.0), 20.0)
        self.assertGreaterEqual(pas._compute_screen_diamond_turn(-1.0, max_turn_deg=20.0), -20.0)

    def _run_world_steps(
        self,
        *,
        target: tuple[int, int] | None,
        screen_diamond: dict | None,
        no_screen_diamond: bool = False,
        plan_segments: list[dict] | None = None,
        camera_deg: float = 0.0,
        heading_deg: float = 0.0,
    ):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1}, "details": {"width": 1920, "height": 1080}}
        frame = Image.new("RGB", (1920, 1080), color=(40, 50, 60))
        fake.capture_pil_image.return_value = frame
        world_info = {
            "state": "world",
            "size": [1920, 1080],
            "heading_deg": heading_deg,
            "heading_iou": 0.9,
            "camera_deg": camera_deg,
            "camera_snr": 8.0,
            "has_f": False,
            "f_ratio": 0.0,
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }
        sd_val = screen_diamond or {
            "found": False,
            "offset_x_norm": 0.0,
            "confidence": 0.0,
        }
        emitted: list[dict] = []
        with tempfile.TemporaryDirectory() as td:
            args = pas.build_parser().parse_args([
                "--max-steps", "2",
                "--interval-s", "0",
                "--no-focus",
                "--no-initial-map-goto",
                "--legacy-nav-branch",
                "--stop-file", str(pathlib.Path(td) / "last_stop.json"),
                *(["--no-screen-diamond"] if no_screen_diamond else []),
            ])
            marker_val = (
                {
                    "xy": (int(target[0]), int(target[1])),
                    "dist_px": round(float(((target[0] - 100) ** 2 + (target[1] - 100) ** 2) ** 0.5), 2),
                    "is_rim_clamped": False,
                    "elevation": "same",
                    "has_portal_badge": False,
                    "area": 40.0,
                }
                if target is not None
                else None
            )
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=world_info),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=marker_val),
                mock.patch.object(pas, "detect_screen_quest_diamond", return_value=sd_val) as sd_mock,
                mock.patch.object(pas, "_verify_turn_overshoot", side_effect=lambda _c, _d, _p, ppd: (ppd, "")),
                mock.patch.object(pas.nav_pc_bridge, "_turn_deg") as turn_mock,
                mock.patch.object(pas.mp, "plan_from_pil", return_value=({"segments": plan_segments or []}, None)),
                mock.patch.object(pas, "_emit", side_effect=emitted.append),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
            ):
                rc = pas.run_loop(args, client=fake)
        self.assertEqual(rc, 0)
        return fake, sd_mock, turn_mock, emitted

    def test_world_minimap_lost_steers_toward_screen_diamond(self):
        fake, sd_mock, turn_mock, emitted = self._run_world_steps(
            target=None,
            screen_diamond={"found": True, "offset_x_norm": 0.5, "confidence": 0.91},
        )
        sd_mock.assert_called_once()
        turn_mock.assert_called_once()
        turn_deg = turn_mock.call_args.args[1]
        self.assertGreater(turn_deg, 0.0)
        self.assertLessEqual(turn_deg, pas.SCREEN_DIAMOND_MAX_TURN_DEG)
        step_actions = [e["action"] for e in emitted if e.get("kind") == "step"]
        self.assertTrue(any("screen_diamond(" in a for a in step_actions), msg=step_actions)
        self.assertEqual([c.args[0] for c in fake.key_hold.call_args_list], ["v"])
        self.assertGreaterEqual(fake.send_action.call_count, 1)

    def test_world_minimap_lost_centered_diamond_walks_straight(self):
        fake, sd_mock, turn_mock, emitted = self._run_world_steps(
            target=None,
            screen_diamond={"found": True, "offset_x_norm": 0.03, "confidence": 0.90},
        )
        sd_mock.assert_called_once()
        turn_mock.assert_not_called()
        step_actions = [e["action"] for e in emitted if e.get("kind") == "step"]
        self.assertTrue(any("screen_diamond(" in a for a in step_actions), msg=step_actions)
        self.assertEqual([c.args[0] for c in fake.key_hold.call_args_list], ["v"])
        self.assertGreaterEqual(fake.send_action.call_count, 1)

    def test_world_no_screen_diamond_flag_disables_fallback_and_assist(self):
        # Fallback disabled when minimap lost
        _, sd_mock, turn_mock, emitted = self._run_world_steps(
            target=None,
            screen_diamond={"found": True, "offset_x_norm": 0.6, "confidence": 0.92},
            no_screen_diamond=True,
        )
        sd_mock.assert_not_called()
        turn_mock.assert_not_called()
        step_actions = [e["action"] for e in emitted if e.get("kind") == "step"]
        self.assertTrue(any("no_target_forward" in a for a in step_actions), msg=step_actions)

        # Assist disabled when close to minimap target
        _, sd_mock2, turn_mock2, _ = self._run_world_steps(
            target=(100, 80),  # distance 20px from center (100, 100)
            screen_diamond={"found": True, "offset_x_norm": -0.5, "confidence": 0.92},
            no_screen_diamond=True,
            plan_segments=[{"heading_deg": 0.0}],
            camera_deg=0.0,
        )
        sd_mock2.assert_not_called()
        turn_mock2.assert_not_called()

    def test_world_minimap_present_keeps_astar_primary_and_assists_when_close_aligned(self):
        # Far target: A* primary, screen diamond not consulted
        _, sd_far, turn_far, emitted_far = self._run_world_steps(
            target=(100, 50),  # dist=50 > SCREEN_DIAMOND_ASSIST_DIST_PX (32)
            screen_diamond={"found": True, "offset_x_norm": 0.6, "confidence": 0.92},
            plan_segments=[{"heading_deg": 0.0}],
            camera_deg=0.0,
        )
        sd_far.assert_not_called()
        turn_far.assert_not_called()
        self.assertTrue(any("astar_hdg=0.0" in e["action"] for e in emitted_far if e.get("kind") == "step"))

        # Close target, A* wants a turn (> deadband): A* wins, screen diamond not consulted
        _, sd_turn, turn_astar, _ = self._run_world_steps(
            target=(120, 100),  # dist=20
            screen_diamond={"found": True, "offset_x_norm": -0.6, "confidence": 0.92},
            plan_segments=[{"heading_deg": 90.0}],
            camera_deg=0.0,
        )
        sd_turn.assert_not_called()
        turn_astar.assert_called_once()
        self.assertGreater(turn_astar.call_args.args[1], 0.0)

        # Close target, A* inside deadband (step_turn==0): conservative screen-diamond nudge
        _, sd_close, turn_close, emitted_close = self._run_world_steps(
            target=(100, 80),  # dist=20 <= 32
            screen_diamond={"found": True, "offset_x_norm": -0.6, "confidence": 0.92},
            plan_segments=[{"heading_deg": 0.0}],
            camera_deg=0.0,
        )
        sd_close.assert_called_once()
        turn_close.assert_called_once()
        nudge = turn_close.call_args.args[1]
        self.assertLess(nudge, 0.0)
        self.assertGreaterEqual(nudge, -pas.SCREEN_DIAMOND_ASSIST_MAX_TURN_DEG)
        self.assertTrue(any("+sd_assist" in e["action"] for e in emitted_close if e.get("kind") == "step"))


class TestPCAutoStoryForegroundWait(unittest.TestCase):
    @staticmethod
    def _ui_info() -> dict:
        return {
            "state": "ui_or_dialogue",
            "size": [1920, 1080],
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
            "photo": {"found": False},
            "phone": {"found": False},
            "puzzle": {"found": False},
        }

    def test_is_foreground_error_matching(self):
        self.assertTrue(pas._is_foreground_error(pas.pcb.PCBridgeError("target is not foreground; focus it manually")))
        self.assertTrue(pas._is_foreground_error(pas.pcb.PCBridgeError("Windows refused explicit target focus")))
        self.assertFalse(pas._is_foreground_error(pas.pcb.PCBridgeError("empty/black/flat capture")))
        self.assertFalse(pas._is_foreground_error(pas.pcb.PCBridgeError("connection reset")))
        self.assertFalse(pas._is_foreground_error(RuntimeError("target is not foreground")))

    def test_run_loop_waits_for_foreground_and_resumes_without_inputs_or_stall(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        frame = Image.new("RGB", (1920, 1080), color=(40, 60, 80))
        fake.capture_pil_image.side_effect = [
            pas.pcb.PCBridgeError("target is not foreground; focus it manually"),
            frame,
        ]
        # Startup focus succeeds; recovery focus fails once then succeeds.
        fake.focus.side_effect = [
            {"ok": True},
            pas.pcb.PCBridgeError("Windows refused explicit target focus; focus the game manually"),
            {"ok": True},
        ]
        emitted: list[dict] = []
        clock = {"t": 0.0}

        def fake_mono() -> float:
            return clock["t"]

        def fake_sleep(dt: float) -> None:
            clock["t"] += float(dt)

        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            state_file = pathlib.Path(td) / "story_state.json"
            args = pas.build_parser().parse_args([
                "--max-steps", "2",
                "--interval-s", "0",
                "--foreground-wait-s", "30",
                "--stop-file", str(stop_file),
                "--state-file", str(state_file),
            ])
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._ui_info()),
                mock.patch.object(pas.time, "monotonic", side_effect=fake_mono),
                mock.patch.object(pas.time, "sleep", side_effect=fake_sleep),
                mock.patch.object(pas, "_emit", side_effect=emitted.append),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
            ):
                rc = pas.run_loop(args, client=fake)
            data = json.loads(stop_file.read_text(encoding="utf-8"))
        self.assertEqual(rc, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(data["reason"], "max-steps")
        self.assertEqual(data["stall_streak"], 0)
        self.assertEqual(data["ui_stuck"], 0)
        # Only the recovered step 1 pressed f; zero inputs sent while waiting foreground.
        self.assertEqual([c.args[0] for c in fake.key_hold.call_args_list], ["f"])
        note_names = [c.args[0] for c in fake.note.call_args_list if c.args]
        self.assertIn("waiting_foreground", note_names)
        self.assertIn("foreground_recovered", note_names)

    def test_run_loop_foreground_wait_timeout_stops_cleanly(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.side_effect = pas.pcb.PCBridgeError("target is not foreground; focus it manually")
        fake.focus.side_effect = pas.pcb.PCBridgeError("Windows refused explicit target focus")
        clock = {"t": 0.0}

        def fake_mono() -> float:
            return clock["t"]

        def fake_sleep(dt: float) -> None:
            clock["t"] += float(dt)

        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = pas.build_parser().parse_args([
                "--max-steps", "5",
                "--interval-s", "0",
                "--foreground-wait-s", "5",
                "--stop-file", str(stop_file),
            ])
            with (
                mock.patch.object(pas.time, "monotonic", side_effect=fake_mono),
                mock.patch.object(pas.time, "sleep", side_effect=fake_sleep),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            data = json.loads(stop_file.read_text(encoding="utf-8"))
        self.assertEqual(rc, 0)
        self.assertFalse(data["ok"])
        self.assertTrue(data["reason"].startswith("foreground-timeout:"))
        self.assertEqual(data["steps_run"], 0)
        fake.key_hold.assert_not_called()
        fake.click_at.assert_not_called()
        note_names = [c.args[0] for c in fake.note.call_args_list if c.args]
        self.assertIn("foreground_wait_timeout", note_names)


class TestPCAutoStoryPhoneMenu(unittest.TestCase):
    @staticmethod
    def _textured_frame() -> Image.Image:
        arr = np.full((1080, 1920, 3), 30, dtype=np.uint8)
        arr[:, 1240:1830] = 55
        arr[220:960:80, 1280:1800] = 210
        arr[260:940:80, 1280:1780] = 175
        arr[240:540, 1300:1500] = 190
        return Image.fromarray(arr)

    def test_detect_phone_menu_combo_and_negatives(self):
        im = self._textured_frame()
        hit_ocr = mock.MagicMock(
            return_value=(
                [
                    ([[0, 0], [80, 0], [80, 20], [0, 20]], "开拓等级 60", 0.96),
                    ([[0, 30], [80, 30], [80, 50], [0, 50]], "无名勋礼", 0.93),
                    ([[0, 60], [80, 60], [80, 80], [0, 80]], "游戏工具", 0.95),
                ],
                0.01,
            )
        )
        with mock.patch.object(pas.obs_mod, "_get_ocr", return_value=hit_ocr):
            res = pas.detect_phone_menu(im)
        self.assertTrue(res["found"])
        self.assertGreaterEqual(res["hit_count"], 3)
        self.assertIn("开拓等级", res["matched"])
        self.assertIn("无名勋礼", res["matched"])

        # Single keyword hit must NOT trigger phone_menu
        single_ocr = mock.MagicMock(
            return_value=([([[0, 0], [80, 0], [80, 20], [0, 20]], "委托", 0.96)], 0.01)
        )
        with mock.patch.object(pas.obs_mod, "_get_ocr", return_value=single_ocr):
            self.assertFalse(pas.detect_phone_menu(im)["found"])

        # Flat frame skipped without OCR
        ocr_guard = mock.MagicMock()
        with mock.patch.object(pas.obs_mod, "_get_ocr", return_value=ocr_guard):
            self.assertFalse(pas.detect_phone_menu(Image.new("RGB", (1920, 1080), color=(20, 20, 20)))["found"])
        ocr_guard.assert_not_called()

        # OCR failure never raises
        with mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=RuntimeError("ocr down")):
            self.assertFalse(pas.detect_phone_menu(im)["found"])

    def test_classify_pc_state_checks_phone_menu_only_in_fallback(self):
        im = self._textured_frame()
        phone_hit = {"found": True, "matched": ["开拓等级", "游戏工具"], "hit_count": 2, "score": 0.95}
        with (
            mock.patch.object(pas.obs_mod, "detect_minimap_heading", return_value=(-1.0, 0.0)),
            mock.patch.object(pas.obs_mod, "detect_combat_state", return_value={"in_combat": False}),
            mock.patch.object(pas.obs_mod, "detect_f_prompt", return_value=(False, 0.0)),
            mock.patch.object(pas, "detect_skip_confirm_dialog", return_value={"found": False}),
            mock.patch.object(pas, "detect_skip_button", return_value={"found": False}),
            mock.patch.object(pas, "detect_photo_success_popup", return_value={"found": False, "text": "", "score": 0.0, "click_xy": [1862, 44]}),
            mock.patch.object(pas, "detect_phone_menu", return_value=phone_hit) as phone_mock,
            mock.patch.object(pas, "detect_puzzle_ui") as puzzle_mock,
        ):
            st = pas.classify_pc_state(im)
        self.assertEqual(st["state"], "phone_menu")
        phone_mock.assert_called_once()
        puzzle_mock.assert_not_called()

        # World frame must NOT call phone menu or puzzle OCR
        with (
            mock.patch.object(pas.obs_mod, "detect_minimap_heading", return_value=(90.0, 0.9)),
            mock.patch.object(pas.obs_mod, "detect_minimap_camera", return_value=(90.0, 8.0)),
            mock.patch.object(pas.obs_mod, "detect_combat_state", return_value={"in_combat": False}),
            mock.patch.object(pas.obs_mod, "detect_f_prompt", return_value=(False, 0.0)),
            mock.patch.object(pas, "detect_skip_confirm_dialog", return_value={"found": False}),
            mock.patch.object(pas, "detect_skip_button", return_value={"found": False}),
            mock.patch.object(pas, "detect_phone_menu") as phone_mock2,
            mock.patch.object(pas, "detect_puzzle_ui") as puzzle_mock2,
        ):
            st2 = pas.classify_pc_state(im)
        self.assertEqual(st2["state"], "world")
        phone_mock2.assert_not_called()
        puzzle_mock2.assert_not_called()

    def test_run_loop_closes_phone_menu_once_then_escalates_even_with_breathing_delta(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = self._textured_frame()
        phone_state = {
            "state": "phone_menu",
            "size": [1920, 1080],
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
            "photo": {"found": False, "text": "", "score": 0.0, "click_xy": [1862, 44]},
            "phone": {"found": True, "matched": ["开拓等级", "游戏工具"], "hit_count": 2, "score": 0.95},
            "puzzle": {"found": False, "label": "", "matched": [], "score": 0.0},
        }
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = pas.build_parser().parse_args([
                "--max-steps", "12",
                "--interval-s", "0",
                "--no-focus",
                "--stop-file", str(stop_file),
            ])
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=phone_state),
                mock.patch.object(pas, "_frame_delta", return_value=2.2),  # idle breathing delta
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            data = json.loads(stop_file.read_text(encoding="utf-8"))
        self.assertEqual(rc, 0)
        self.assertEqual(data["reason"], "ui-stuck-limit")
        close_notes = [c for c in fake.note.call_args_list if c.args and c.args[0] == "close_phone_menu"]
        self.assertEqual(len(close_notes), 1)
        keys = [c.args[0] for c in fake.key_hold.call_args_list]
        # 1x close_phone_menu (esc) + 3x press_f_advance + 4x press_esc_unstick before break at ui_stuck==8
        self.assertEqual(keys, ["esc", "f", "f", "f", "esc", "esc", "esc", "esc"])


class TestPCAutoStoryPuzzleUI(unittest.TestCase):
    @staticmethod
    def _textured_frame() -> Image.Image:
        arr = np.full((1080, 1920, 3), 25, dtype=np.uint8)
        arr[20:100, 1520:1840] = 200
        arr[880:990, 30:220] = 200
        arr[850:960, 620:1300] = 210
        arr[100:260, 40:500] = 190
        return Image.fromarray(arr)

    def test_detect_puzzle_ui_janus_rules_reset_and_rejects_noise(self):
        im = self._textured_frame()

        # Bottom-center exact Janus prompt
        with mock.patch.object(
            pas,
            "_ocr_roi_items",
            side_effect=lambda _im, roi, **_kw: [("旋转视角，找寻密径全貌", 0.94)] if roi == pas.PUZZLE_BOTTOM_ROI_NORM else [],
        ):
            res = pas.detect_puzzle_ui(im)
        self.assertTrue(res["found"])
        self.assertEqual(res["label"], "janus_passage")

        # Generic puzzle: top-right 规则说明 + bottom-left 重置
        def rules_reset(_im, roi, **_kw):
            if roi == pas.PUZZLE_RULES_ROI_NORM:
                return [("规则说明", 0.95)]
            if roi == pas.PUZZLE_RESET_ROI_NORM:
                return [("重置", 0.92)]
            return []

        with mock.patch.object(pas, "_ocr_roi_items", side_effect=rules_reset):
            res2 = pas.detect_puzzle_ui(im)
        self.assertTrue(res2["found"])
        self.assertEqual(res2["label"], "rules_reset_puzzle")

        # Top-left Janus flavor text + bottom-left 重置 (when sweeping gold glow hides bottom pill)
        def tl_plus_reset(_im, roi, **_kw):
            if roi == pas.PUZZLE_TL_ROI_NORM:
                return [("借契泰坦权能所架设的密径之门", 0.88)]
            if roi == pas.PUZZLE_RESET_ROI_NORM:
                return [("重置", 0.90)]
            return []

        with mock.patch.object(pas, "_ocr_roi_items", side_effect=tl_plus_reset):
            res3 = pas.detect_puzzle_ui(im)
        self.assertTrue(res3["found"])
        self.assertEqual(res3["label"], "janus_passage")

        # Tutorial/ordinary dialogue negatives: single 规则说明 or single 旋转视角 must NOT trigger
        with mock.patch.object(
            pas,
            "_ocr_roi_items",
            side_effect=lambda _im, roi, **_kw: [("规则说明", 0.95)] if roi == pas.PUZZLE_RULES_ROI_NORM else [],
        ):
            self.assertFalse(pas.detect_puzzle_ui(im)["found"])

        with mock.patch.object(
            pas,
            "_ocr_roi_items",
            side_effect=lambda _im, roi, **_kw: [("旋转视角", 0.95)] if roi == pas.PUZZLE_BOTTOM_ROI_NORM else [],
        ):
            self.assertFalse(pas.detect_puzzle_ui(im)["found"])

        with mock.patch.object(
            pas,
            "_ocr_roi_items",
            side_effect=lambda _im, roi, **_kw: [("我们出发吧", 0.95)] if roi == pas.PUZZLE_BOTTOM_ROI_NORM else [],
        ):
            self.assertFalse(pas.detect_puzzle_ui(im)["found"])

        # Flat frame skipped without OCR
        with mock.patch.object(pas, "_ocr_roi_items") as roi_mock:
            self.assertFalse(pas.detect_puzzle_ui(Image.new("RGB", (1920, 1080), color=(0, 0, 0)))["found"])
        roi_mock.assert_not_called()

        # OCR failure never raises
        with mock.patch.object(pas, "_ocr_roi_items", side_effect=RuntimeError("ocr down")):
            self.assertFalse(pas.detect_puzzle_ui(im)["found"])

    def test_run_loop_puzzle_ui_pauses_without_inputs_saves_snapshot_and_notifies(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = self._textured_frame()
        puzzle_state = {
            "state": "puzzle_ui",
            "size": [1920, 1080],
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
            "photo": {"found": False, "text": "", "score": 0.0, "click_xy": [1862, 44]},
            "phone": {"found": False, "matched": [], "hit_count": 0, "score": 0.0},
            "puzzle": {"found": True, "label": "janus_passage", "matched": ["找寻密径全貌"], "score": 0.95},
        }
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            notify_file = pathlib.Path(td) / "agent_notify.json"
            args = pas.build_parser().parse_args([
                "--max-steps", "5",
                "--interval-s", "0",
                "--no-focus",
                "--stop-file", str(stop_file),
            ])
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=puzzle_state),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            data = json.loads(stop_file.read_text(encoding="utf-8"))
            notify = json.loads(notify_file.read_text(encoding="utf-8"))
            stalls = list((pathlib.Path(td) / "stalls").glob("stall_step*_puzzle_needs_human.jpg"))
            last_jpg = pathlib.Path(td) / "last_stop.jpg"
            self.assertTrue(last_jpg.exists())
            self.assertTrue(stalls)
        self.assertEqual(rc, 0)
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "needs-human-puzzle:janus_passage")
        self.assertEqual(data["steps_run"], 1)
        self.assertEqual(notify["reason"], "needs-human-puzzle:janus_passage")
        self.assertEqual(notify["caller"], "hsr-agent/pc_auto_story")
        self.assertEqual(notify["extra"]["event"], "needs_human_puzzle")
        fake.key_hold.assert_not_called()
        fake.click_at.assert_not_called()
        fake.neutral.assert_called_once()
        puzzle_notes = [c for c in fake.note.call_args_list if c.args and c.args[0] == "needs_human_puzzle"]
        self.assertEqual(len(puzzle_notes), 1)


class TestPCAutoStoryUnstuckBackoff(unittest.TestCase):
    @staticmethod
    def _world_info() -> dict:
        return {
            "state": "world",
            "size": [1920, 1080],
            "heading_deg": 0.0,
            "heading_iou": 0.9,
            "camera_deg": 0.0,
            "camera_snr": 8.0,
            "has_f": False,
            "f_ratio": 0.0,
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }

    def test_unstuck_backoff_triggers_at_stall_3_with_valid_mm_and_delta(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        frame = Image.new("RGB", (1920, 1080), color=(40, 50, 60))
        fake.capture_pil_image.return_value = frame
        emitted: list[dict] = []
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = pas.build_parser().parse_args([
                "--max-steps", "7",
                "--interval-s", "0",
                "--no-focus",
                "--no-initial-map-goto",
                "--stop-file", str(stop_file),
            ])
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._world_info()),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas, "_minimap_motion_px", return_value=(0.0, 0.85)),
                mock.patch.object(pas, "_frame_delta", return_value=12.0),  # real corner motion/sway
                mock.patch.object(pas.nav_pc_bridge, "_turn_deg") as turn_mock,
                mock.patch.object(pas.tp, "teleport_via_quest_goto", return_value={"ok": True}) as tp_mock,
                mock.patch.object(pas, "_emit", side_effect=emitted.append),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
            ):
                rc = pas.run_loop(args, client=fake)
            backoff_snaps = list((pathlib.Path(td) / "stalls").glob("stall_step*_backoff_*.jpg"))
            self.assertTrue(backoff_snaps)
        self.assertEqual(rc, 0)
        steps = [e for e in emitted if e.get("kind") == "step"]
        actions = [e["action"] for e in steps]
        self.assertIn("unstuck_peel(dir=R)", actions)
        self.assertTrue(any(a.startswith("unstuck_backoff(dir=L,deg=120)") for a in actions), msg=actions)
        self.assertIn("teleport_quest_goto_ok", actions)
        tp_mock.assert_called_once()
        # Peel called +90, backoff called -120
        turns = [c.args[1] for c in turn_mock.call_args_list]
        self.assertEqual(turns, [90.0, -120.0])
        self.assertIn(mock.call("s+shift", hold_ms=pas.UNSTUCK_BACKOFF_HOLD_MS, post_ms=150), fake.key_hold.call_args_list)

    def test_unstuck_backoff_skipped_when_mm_none_or_frozen_delta(self):
        for mm_val in (None, (0.0, 0.9)):
            with self.subTest(mm_val=mm_val):
                fake = mock.MagicMock()
                fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
                fake.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 40, 50))
                with tempfile.TemporaryDirectory() as td:
                    stop_file = pathlib.Path(td) / "last_stop.json"
                    args = pas.build_parser().parse_args([
                        "--max-steps", "12",
                        "--interval-s", "0",
                        "--no-focus",
                        "--no-initial-map-goto",
                        "--stop-file", str(stop_file),
                    ])
                    with (
                        mock.patch.object(pas, "classify_pc_state", return_value=self._world_info()),
                        mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                        mock.patch.object(pas, "_minimap_motion_px", return_value=mm_val),
                        mock.patch.object(pas.tp, "teleport_via_quest_goto", return_value={"ok": False, "reason": "MAP_FAIL"}),
                        mock.patch.object(pas.time, "sleep"),
                        mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                        mock.patch("sys.stdout"),
                    ):
                        rc = pas.run_loop(args, client=fake)
                    data = json.loads(stop_file.read_text(encoding="utf-8"))
                self.assertEqual(rc, 0)
                self.assertEqual(data["reason"], "capture-frozen")
                s_shift_calls = [c for c in fake.key_hold.call_args_list if c.args and c.args[0] == "s+shift"]
                self.assertEqual(s_shift_calls, [])


class TestPhase0NavHotfix(unittest.TestCase):
    @staticmethod
    def _wrap_minimap_into_1080p(mm_rgb: np.ndarray) -> Image.Image:
        canvas = Image.new("RGB", (1920, 1080), (20, 24, 30))
        mm_pil = Image.fromarray(mm_rgb).resize((240, 240), Image.BILINEAR)
        canvas.paste(mm_pil, (21, 32))
        return canvas

    def test_quest_marker_semantics_and_gold_target_compat(self):
        # 1. Rim-clamped gold diamond with white `→|` badge below-right
        mm_badge = np.full((200, 200, 3), (45, 45, 52), dtype=np.uint8)
        diam = np.array([[140, 29], [146, 35], [140, 41], [134, 35]], dtype=np.int32)
        cv2.fillPoly(mm_badge, [diam], (255, 210, 40))
        # Draw white horizontal arrow + right vertical bar (→|)
        mm_badge[42:44, 134:143] = (248, 248, 248)
        mm_badge[38:47, 145:147] = (248, 248, 248)
        im_badge = self._wrap_minimap_into_1080p(mm_badge)
        m = pas.detect_minimap_quest_marker(im_badge)
        self.assertIsNotNone(m)
        self.assertTrue(m["is_rim_clamped"])
        self.assertTrue(m["has_portal_badge"])
        self.assertEqual(m["elevation"], "same")
        self.assertEqual(pas.detect_minimap_gold_target(im_badge), m["xy"])

        # 2. Ordinary near-center gold diamond with white up-chevron ▲ (NO portal badge)
        mm_up = np.full((200, 200, 3), (45, 45, 52), dtype=np.uint8)
        diam2 = np.array([[120, 74], [126, 80], [120, 86], [114, 80]], dtype=np.int32)
        cv2.fillPoly(mm_up, [diam2], (255, 210, 40))
        mm_up[69:72, 118:123] = (248, 248, 248)  # 15 white pixels above center
        im_up = self._wrap_minimap_into_1080p(mm_up)
        m2 = pas.detect_minimap_quest_marker(im_up)
        self.assertIsNotNone(m2)
        self.assertFalse(m2["is_rim_clamped"])
        self.assertFalse(m2["has_portal_badge"])
        self.assertEqual(m2["elevation"], "up")

    def test_detect_minimap_portal_icons_rejects_wall_and_finds_badge(self):
        mm = np.full((200, 200, 3), (50, 50, 56), dtype=np.uint8)
        walk = np.zeros((200, 200), dtype=bool)
        walk[80:160, 70:130] = True
        # Standalone white `→|` near walkable bottom
        mm[140:142, 92:99] = (250, 250, 250)
        mm[137:145, 101:103] = (250, 250, 250)
        # Straight thin wall border line (must be rejected)
        mm[90:92, 60:140] = (250, 250, 250)
        icons = pas.detect_minimap_portal_icons(self._wrap_minimap_into_1080p(mm), walk)
        self.assertEqual(len(icons), 1)
        self.assertLess(abs(icons[0]["xy"][0] - 97), 6)
        self.assertLess(abs(icons[0]["xy"][1] - 141), 6)

    def test_u_wall_frontier_avoids_ne_blind_fallback(self):
        walk = np.zeros((200, 200), dtype=bool)
        yy, xx = np.mgrid[:200, :200]
        walk |= np.hypot(xx - 100, yy - 100) <= 12
        # Short dead-end stub NE (~30 deg)
        stub = np.zeros((200, 200), dtype=np.uint8)
        cv2.fillPoly(stub, [np.array([[98, 98], [104, 92], [112, 86], [106, 98]], dtype=np.int32)], 255)
        walk |= stub > 0
        # Long wide corridor NW (~315 deg)
        corr = np.zeros((200, 200), dtype=np.uint8)
        cv2.fillPoly(corr, [np.array([[90, 100], [102, 90], [60, 42], [44, 58]], dtype=np.int32)], 255)
        walk |= corr > 0
        dist_map = cv2.distanceTransform(walk.astype(np.uint8), cv2.DIST_L2, 5)
        fr = pas.pick_frontier_heading(walk, dist_map, (100, 100), (140, 35))
        self.assertIsNotNone(fr)
        # Must NOT go NE (~30 deg); must take NW corridor (~285..345 deg)
        self.assertGreaterEqual(fr["heading_deg"], 285.0)
        self.assertLessEqual(fr["heading_deg"], 350.0)

    def test_dynamic_obstacle_disk_steers_around_blocked_direction(self):
        walk = np.zeros((200, 200), dtype=bool)
        walk[50:120, 70:130] = True  # Open 2D room north of player
        dist_map = cv2.distanceTransform(walk.astype(np.uint8), cv2.DIST_L2, 5)
        mem = pas.NavMemory()
        mem.inject_obstacle(0.0, dist_px=10.0, radius=8.0, ttl=14)
        mem.record_blocked_heading(0.0, ttl=12, reason="stall_early")
        fr = pas.pick_frontier_heading(walk, dist_map, (100, 100), (100, 52), nav_mem=mem)
        self.assertIsNotNone(fr)
        diff_from_blocked = abs(pas.nav_pc_bridge._angle_diff_deg(0.0, fr["heading_deg"]))
        self.assertGreater(diff_from_blocked, 20.0)

        # Translating after player moves north shifts obstacle south
        before_y = mem.local_obstacles[0][1]
        mem.translate(0.0, -5.0)
        self.assertAlmostEqual(mem.local_obstacles[0][1], before_y + 5.0, places=2)

    def test_run_loop_sprint_blocks_hard_f_prompt_mid_sprint(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 50, 60))
        world_info = {
            "state": "world",
            "size": [1920, 1080],
            "heading_deg": 0.0,
            "heading_iou": 0.9,
            "camera_deg": 0.0,
            "camera_snr": 8.0,
            "has_f": False,
            "f_ratio": 0.0,
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            args = pas.build_parser().parse_args([
                "--max-steps", "3",
                "--interval-s", "0",
                "--no-focus",
                "--no-initial-map-goto",
                "--legacy-nav-branch",
                "--stop-file", str(stop_file),
            ])
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=world_info),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas.obs_mod, "detect_f_prompt", return_value=(True, 0.9)),
                mock.patch.object(pas.obs_mod, "ocr_f_prompt_text", return_value="跃迁"),
                mock.patch.object(pas.ui_coords, "is_blocked_text", return_value=(True, "跃迁")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
            data = json.loads(stop_file.read_text(encoding="utf-8"))
        self.assertEqual(rc, 0)
        self.assertEqual(data["reason"], "blocked-f-prompt:跃迁")

    def test_legacy_blind_sprint_flag_restores_key_hold(self):
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 50, 60))
        world_info = {
            "state": "world",
            "size": [1920, 1080],
            "heading_deg": 0.0,
            "heading_iou": 0.9,
            "camera_deg": 0.0,
            "camera_snr": 8.0,
            "has_f": False,
            "f_ratio": 0.0,
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }
        with tempfile.TemporaryDirectory() as td:
            args = pas.build_parser().parse_args([
                "--max-steps", "2",
                "--interval-s", "0",
                "--no-focus",
                "--no-initial-map-goto",
                "--legacy-blind-sprint",
                "--legacy-nav-branch",
                "--stop-file", str(pathlib.Path(td) / "last_stop.json"),
            ])
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=world_info),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(args, client=fake)
        self.assertEqual(rc, 0)
        self.assertEqual([c.args[0] for c in fake.key_hold.call_args_list], ["v", "w+shift"])
        fake.send_action.assert_not_called()

    def test_anchor_cooldown_triggers_escape_instead_of_repeat_teleport(self):
        mem = pas.NavMemory(anchor_cooldown_steps=20)
        self.assertFalse(mem.is_in_anchor_cooldown(10))
        mem.record_teleport(12, ok=True)
        self.assertTrue(mem.is_in_anchor_cooldown(26))
        self.assertFalse(mem.is_in_anchor_cooldown(32))


class TestPCAutoStoryLocalNavControllerBranch(unittest.TestCase):
    @staticmethod
    def _world_info() -> dict:
        return {
            "state": "world",
            "size": [1920, 1080],
            "heading_deg": 0.0,
            "heading_iou": 0.9,
            "camera_deg": 0.0,
            "camera_snr": 8.0,
            "has_f": False,
            "f_ratio": 0.0,
            "combat": {"in_combat": False},
            "skip": {"found": False},
            "confirm": {"found": False},
        }

    @staticmethod
    def _make_client() -> mock.MagicMock:
        fake = mock.MagicMock()
        fake.ensure_can_control.return_value = {"target": {"pid": 1234}, "details": {"width": 1920, "height": 1080}}
        fake.capture_pil_image.return_value = Image.new("RGB", (1920, 1080), color=(40, 50, 60))
        return fake

    def _args(self, td: str, max_steps: int, extra: list[str] | None = None):
        return pas.build_parser().parse_args([
            "--max-steps", str(max_steps),
            "--interval-s", "0",
            "--no-focus",
            "--no-initial-map-goto",
            "--no-screen-diamond",
            "--stop-file", str(pathlib.Path(td) / "last_stop.json"),
            *(extra or []),
        ])

    def test_default_wires_controller_and_legacy_flag_falls_back(self):
        from nav import NavGoal as _NG, NavStepResult as _NSR

        fake = self._make_client()
        controller = mock.MagicMock()
        controller.step.return_value = _NSR(status="moving", action="move_astar", moved_px=5.0, debug={"plan_mode": "astar"})
        adapter = mock.MagicMock()
        emitted = []
        with tempfile.TemporaryDirectory() as td:
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._world_info()),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas, "_frame_delta", return_value=10.0),
                mock.patch.object(pas, "_StoryNavAdapter", return_value=adapter) as adapter_cls,
                mock.patch.object(pas, "_LocalNavController", return_value=controller) as ctrl_cls,
                mock.patch.object(pas, "_emit", side_effect=emitted.append),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(self._args(td, 2), client=fake)
            self.assertEqual(rc, 0)
            adapter_cls.assert_called_once()
            ctrl_cls.assert_called_once()
            self.assertEqual(controller.step.call_count, 1)
            goal = controller.step.call_args.args[0]
            self.assertIsInstance(goal, _NG)
            self.assertEqual(goal.kind, "frontier")
            steps = [e for e in emitted if e.get("kind") == "step"]
            self.assertEqual(steps[0]["action"], "nav_sprint(move_astar)")
            for key in ("state", "action", "delta", "skip_clicks", "stall_streak", "ui_stuck"):
                self.assertIn(key, steps[0])

            # --legacy-nav-branch: no controller/adapter at all, inline planner runs.
            adapter_cls.reset_mock()
            ctrl_cls.reset_mock()
            controller.step.reset_mock()
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._world_info()),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas, "_frame_delta", return_value=10.0),
                mock.patch.object(pas, "_StoryNavAdapter", return_value=adapter) as leg_adapter_cls,
                mock.patch.object(pas, "_LocalNavController", return_value=controller) as leg_ctrl_cls,
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc2 = pas.run_loop(self._args(td, 2, ["--legacy-nav-branch"]), client=fake)
            self.assertEqual(rc2, 0)
            leg_adapter_cls.assert_not_called()
            leg_ctrl_cls.assert_not_called()
            controller.step.assert_not_called()
            self.assertGreaterEqual(fake.send_action.call_count, 1)

    def test_status_to_action_mapping_and_blocked_f_prompt(self):
        from nav import NavStepResult as _NSR

        fake = self._make_client()
        controller = mock.MagicMock()
        controller.step.side_effect = [
            _NSR(status="moving", action="move_astar", moved_px=8.0, debug={"plan_mode": "astar"}),
            _NSR(status="f_match", action="f_prompt_brake", f_text="调查", debug={"plan_mode": "astar"}),
            _NSR(status="blocked", action="blocked_no_frontier", debug={"plan_mode": "blocked_no_frontier"}),
            _NSR(status="stopped", action="f_blocked", debug={"blocked_keyword": "跃迁"}),
        ]
        adapter = mock.MagicMock()
        adapter.last_frame = None
        adapter.px_per_deg = 10.0
        emitted = []
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._world_info()),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas, "_frame_delta", return_value=10.0),
                mock.patch.object(pas, "_StoryNavAdapter", return_value=adapter),
                mock.patch.object(pas, "_LocalNavController", return_value=controller),
                mock.patch.object(pas, "_emit", side_effect=emitted.append),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(self._args(td, 6), client=fake)
            data = json.loads(stop_file.read_text(encoding="utf-8"))
        self.assertEqual(rc, 0)
        self.assertEqual(data["reason"], "blocked-f-prompt:跃迁")
        steps = [e for e in emitted if e.get("kind") == "step"]
        self.assertEqual(
            [e["action"] for e in steps],
            [
                "nav_sprint(move_astar)",
                "nav_sprint(f_match:调查)",
                "nav_hold(no_frontier_hold)",
            ],
        )
        self.assertIn(
            mock.call("safety_stop", state="world", reason="blocked-f-prompt:跃迁"),
            fake.note.call_args_list,
        )

    def test_need_teleport_triggers_existing_quest_goto_chain(self):
        from nav import NavStepResult as _NSR

        fake = self._make_client()
        controller = mock.MagicMock()
        controller.step.return_value = _NSR(
            status="need_teleport",
            action="local_recovery_exhausted",
            debug={"stall_streak": 4, "tangent_peels": 4},
        )
        adapter = mock.MagicMock()
        adapter.last_frame = None
        adapter.px_per_deg = 10.0
        with tempfile.TemporaryDirectory() as td:
            stop_file = pathlib.Path(td) / "last_stop.json"
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._world_info()),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value=None),
                mock.patch.object(pas, "_frame_delta", return_value=10.0),
                mock.patch.object(pas, "_StoryNavAdapter", return_value=adapter),
                mock.patch.object(pas, "_LocalNavController", return_value=controller),
                mock.patch.object(pas.tp, "teleport_via_quest_goto", return_value={"ok": True, "reason": "OK"}) as tp_mock,
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(self._args(td, 4), client=fake)
            data = json.loads(stop_file.read_text(encoding="utf-8"))
        self.assertEqual(rc, 0)
        tp_mock.assert_called_once_with(backend="pc_bridge", pc_client=mock.ANY)
        self.assertIn(
            mock.call("nav_need_teleport", state="world", reason=mock.ANY),
            fake.note.call_args_list,
        )
        self.assertEqual(data["recoveries"], 1)

    def test_real_controller_receives_goal_from_minimap_marker(self):
        from nav import NavGoal as _NG

        fake = self._make_client()
        spy_goals = []
        real_cls = pas._LocalNavController

        class _SpyController(real_cls):
            def step(self, goal, **kwargs):
                spy_goals.append(goal)
                return super().step(goal, **kwargs)

        with tempfile.TemporaryDirectory() as td:
            with (
                mock.patch.object(pas, "classify_pc_state", return_value=self._world_info()),
                mock.patch.object(pas, "detect_minimap_quest_marker", return_value={
                    "xy": (120, 95),
                    "dist_px": 20.0,
                    "is_rim_clamped": False,
                    "has_portal_badge": False,
                }),
                mock.patch.object(pas, "_LocalNavController", _SpyController),
                mock.patch.object(pas, "_frame_delta", return_value=10.0),
                mock.patch.object(pas.obs_mod, "_get_ocr", side_effect=ImportError("no ocr")),
                mock.patch("sys.stdout"),
            ):
                rc = pas.run_loop(self._args(td, 2), client=fake)
        self.assertEqual(rc, 0)
        self.assertEqual(len(spy_goals), 1)
        self.assertIsInstance(spy_goals[0], _NG)
        self.assertEqual(spy_goals[0].kind, "point")
        self.assertEqual(spy_goals[0].target_xy, (120, 95))


if __name__ == "__main__":
    unittest.main(verbosity=2)
