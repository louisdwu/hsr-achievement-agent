"""Offline unit tests for scripts/tools/auto_story.py primitives."""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
TOOLS_DIR = SCRIPTS_DIR / "tools"
for p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import auto_story  # noqa: E402


class TestAutoStoryMath(unittest.TestCase):
    def test_angle_diff_deg_shortest_arc(self):
        self.assertEqual(auto_story.angle_diff_deg(0, 90), 90)
        self.assertEqual(auto_story.angle_diff_deg(90, 0), -90)
        self.assertEqual(auto_story.angle_diff_deg(350, 10), 20)
        self.assertEqual(auto_story.angle_diff_deg(10, 350), -20)
        self.assertEqual(auto_story.angle_diff_deg(180, 180), 0)

    def test_quest_marker_detector_synthetic(self):
        try:
            import numpy as np
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("numpy/Pillow not installed in stdlib-only env")

        im = Image.new("RGB", (1280, 720), (40, 44, 52))
        d = ImageDraw.Draw(im)
        # Draw a bright golden-yellow quest diamond due EAST of Android minimap center (94, 102)
        d.polygon([(140, 94), (147, 101), (140, 108), (133, 101)], fill=(250, 215, 70))

        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}):
            res = auto_story.find_quest_marker_on_minimap(im)
        self.assertTrue(res["found"])
        self.assertLess(abs(res["deg"] - 90.0), 5.0)
        self.assertGreater(res["px_count"], 20)

    def test_quest_marker_detector_empty_frame(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed in stdlib-only env")

        im = Image.new("RGB", (1280, 720), (40, 44, 52))
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}):
            res = auto_story.find_quest_marker_on_minimap(im)
        self.assertFalse(res["found"])
        self.assertIsNone(res["deg"])

    def test_pick_next_quest_candidate_filters_headers_and_skipped(self):
        hits = [
            {"text": "开拓任务", "y": 140, "x": 160},
            {"text": "月与魔术师，王与马戏团", "y": 210, "x": 160},
            {"text": "冒险任务", "y": 280, "x": 160},
            {"text": "钟表把戏：芙尔拉", "y": 350, "x": 160},
            {"text": "钟表把戏：拉洛丝", "y": 420, "x": 160},
            {"text": "一键领取", "y": 490, "x": 160},
        ]
        # Skip current and already-skipped quest; pick next valid quest
        cand = auto_story.pick_next_quest_candidate(
            hits,
            skipped={"钟表把戏：芙尔拉"},
            current_title="月与魔术师，王与马戏团",
        )
        self.assertIsNotNone(cand)
        self.assertEqual(cand["text"], "钟表把戏：拉洛丝")

        # When all valid quests are skipped, return None
        cand_none = auto_story.pick_next_quest_candidate(
            hits,
            skipped={"钟表把戏：芙尔拉", "钟表把戏：拉洛丝"},
            current_title="月与魔术师，王与马戏团",
        )
        self.assertIsNone(cand_none)


class TestAutoStoryAndroidFixes(unittest.TestCase):
    def test_android_minimap_box_calibrated(self):
        import json

        cfg = json.loads((ROOT / "config" / "ui_layout_android_gamepad.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["rois"]["minimap_box"], [14, 22, 174, 182])

    def test_turn_step_damping_and_clamps(self):
        from unittest import mock

        fake_b = mock.MagicMock()
        cal = {"deg_per_sec_cw": 152.0, "deg_per_sec_ccw": 152.0, "right_stick_magnitude": 32000}
        with mock.patch.object(auto_story.time, "sleep") as m_sleep:
            ms_big = auto_story._turn_step(fake_b, 90.0, cal)
            ms_small = auto_story._turn_step(fake_b, -30.0, cal)
            ms_huge = auto_story._turn_step(fake_b, 180.0, cal)
        # eff_rate = max(152 * 1.9, 290) = 290.0
        # 90 * 0.68 = 61.2 -> 61.2 / 290 * 1000 = 211 ms
        self.assertEqual(ms_big, 211)
        # 30 * 0.58 = 17.4 -> 17.4 / 290 * 1000 = 60 ms
        self.assertEqual(ms_small, 60)
        # 180 * 0.68 = 122.4 -> 122.4 / 290 * 1000 = 422 -> clamped to 420 ms
        self.assertEqual(ms_huge, 420)
        self.assertEqual(fake_b.pad_stick.call_args_list[0].args, (0, 0, 32000, 0, 211))
        self.assertEqual(fake_b.pad_stick.call_args_list[1].args, (0, 0, -32000, 0, 60))
        self.assertEqual(m_sleep.call_args_list[0].args, (0.22,))

    def _make_fake_im(self, size=(1280, 720)):
        from unittest import mock

        im = mock.MagicMock()
        im.size = size
        return im

    def test_handle_ui_escape_team_setup(self):
        from unittest import mock

        im = self._make_fake_im()
        fake_b = mock.MagicMock()
        with (
            mock.patch.object(auto_story, "_find_ocr_hits", return_value=[{"text": "快速编队", "x": 900, "y": 660}]),
            mock.patch.object(auto_story.time, "sleep"),
        ):
            act = auto_story._handle_ui_or_dialogue(im, fake_b, allow_skip=True)
        self.assertEqual(act, "ESCAPE_TEAM_SETUP")
        fake_b.pad_btn.assert_called_once_with("b", 200)

    def test_handle_ui_skip_popup_confirmed(self):
        from unittest import mock

        im = self._make_fake_im()
        fake_b = mock.MagicMock()
        ocr_side_effect = [
            [],  # bottom team setup check
            [{"text": "是否跳过当前段落对话", "x": 640, "y": 300}, {"text": "确认", "x": 760, "y": 460}],
        ]
        with (
            mock.patch.object(auto_story, "_find_ocr_hits", side_effect=ocr_side_effect),
            mock.patch.object(auto_story.time, "sleep") as m_sleep,
        ):
            act = auto_story._handle_ui_or_dialogue(im, fake_b, allow_skip=True)
        self.assertEqual(act, "SKIP_POPUP_CONFIRMED")
        fake_b.pad_btn.assert_called_once_with("a", 200)
        fake_b.tap.assert_not_called()
        m_sleep.assert_called_once_with(0.9)

    def test_handle_ui_text_skip_confirmed(self):
        from unittest import mock

        im = self._make_fake_im()
        fake_b = mock.MagicMock()
        fake_b.capture_pil_image.return_value = im
        ocr_side_effect = [
            [],  # bottom team setup
            [],  # open popup
            [{"text": "跳过", "x": 1180, "y": 48}],  # top-right text 跳过
            [{"text": "是否跳过当前段落对话", "x": 640, "y": 300}, {"text": "确认", "x": 760, "y": 460}],
        ]
        with (
            mock.patch.object(auto_story, "_find_ocr_hits", side_effect=ocr_side_effect),
            mock.patch.object(auto_story.time, "sleep") as m_sleep,
        ):
            act = auto_story._handle_ui_or_dialogue(im, fake_b, allow_skip=True)
        self.assertEqual(act, "SKIP_CONFIRMED")
        fake_b.tap.assert_called_once_with(1180, 48)
        fake_b.pad_btn.assert_called_once_with("a", 200)
        self.assertEqual([c.args for c in m_sleep.call_args_list], [(0.55,), (0.9,)])

    def test_handle_ui_skip_popup_blocks_redline_text(self):
        from unittest import mock

        im = self._make_fake_im()
        fake_b = mock.MagicMock()
        ocr_side_effect = [
            [],  # bottom team setup
            [{"text": "是否跳过当前段落对话", "x": 640, "y": 300}, {"text": "一键领取确认", "x": 760, "y": 460}],
            [],  # top-right text 跳过
            [],  # bottom-right 继续
            [],  # dialogue choices
            [],  # minigame top-left
            [],  # minigame bottom-right
            [],  # sms close check
        ]
        with (
            mock.patch.object(auto_story, "_find_ocr_hits", side_effect=ocr_side_effect),
            mock.patch.object(auto_story.time, "sleep"),
        ):
            act = auto_story._handle_ui_or_dialogue(im, fake_b, allow_skip=True)
        self.assertNotEqual(act, "SKIP_POPUP_CONFIRMED")
        fake_b.tap.assert_not_called()
        for call in fake_b.pad_btn.call_args_list:
            self.assertNotEqual(call.args, ("a", 200))

    def test_handle_ui_icon_skip_confirmed_and_fallback(self):
        from unittest import mock

        im = self._make_fake_im()
        fake_b = mock.MagicMock()
        fake_b.capture_pil_image.return_value = im

        # Case 1: bottom-right shows 继续, tapping (972, 48) opens popup -> confirm with gamepad A
        ocr_confirm = [
            [],  # bottom team setup
            [],  # open popup
            [],  # top-right text 跳过
            [{"text": "继续", "x": 1190, "y": 690}],  # bottom-right guard
            [{"text": "是否跳过当前段落对话", "x": 640, "y": 300}, {"text": "确定", "x": 760, "y": 460}],
        ]
        with (
            mock.patch.object(auto_story, "_find_ocr_hits", side_effect=ocr_confirm),
            mock.patch.object(auto_story.time, "sleep") as m_sleep,
        ):
            act = auto_story._handle_ui_or_dialogue(im, fake_b, allow_skip=True)
        self.assertEqual(act, "ICON_SKIP_CONFIRMED")
        fake_b.tap.assert_called_once_with(972, 48)
        fake_b.pad_btn.assert_called_once_with("a", 200)
        self.assertEqual([c.args for c in m_sleep.call_args_list], [(0.65,), (0.9,)])

        # Case 2: bottom-right shows 继续, tapping (972, 48) shows no popup -> fallback press A
        fake_b.reset_mock()
        ocr_fallback = [[], [], [], [{"text": "继续", "x": 1190, "y": 690}], []]
        with (
            mock.patch.object(auto_story, "_find_ocr_hits", side_effect=ocr_fallback),
            mock.patch.object(auto_story.time, "sleep"),
        ):
            act2 = auto_story._handle_ui_or_dialogue(im, fake_b, allow_skip=True)
        self.assertEqual(act2, "ICON_SKIP_FALLBACK_A")
        fake_b.tap.assert_called_once_with(972, 48)
        fake_b.pad_btn.assert_called_once_with("a", 250)

    def test_run_auto_story_combat_debounce_and_steer_cap(self):
        import io
        import itertools
        import json
        import os
        import types
        from contextlib import redirect_stdout
        from unittest import mock

        fake_and = types.SimpleNamespace(
            BUTTON_BITS={"rb": 5},
            is_daemon_alive=lambda: (True, {"ok": True}),
            load_android_calibration=lambda: {"left_stick_magnitude": 32000, "right_stick_magnitude": 32000, "deg_per_sec_cw": 152.0},
            capture_pil_image=lambda: self._make_fake_im(),
            pad_reset=mock.MagicMock(),
            pad_set=mock.MagicMock(),
            pad_stick=mock.MagicMock(),
            pad_btn=mock.MagicMock(),
            tap=mock.MagicMock(),
        )
        fake_backends = types.ModuleType("backends")
        fake_backends.android_scrcpy = fake_and

        frames = [
            {"state": "COMBAT", "heading_iou": 0.1, "combat": {"in_combat": True, "auto_battle": True, "speed_2x": True}},
            {"state": "COMBAT", "heading_iou": 0.1, "combat": {"in_combat": True, "auto_battle": True, "speed_2x": True}},
            # 5 open-world frames with low camera_snr (<4.0) and large heading error -> 4 STEER then 1 RUN
            *[
                {
                    "state": "OPEN_WORLD",
                    "heading_deg": 0.0,
                    "heading_iou": 0.8,
                    "camera_deg": 90.0,
                    "camera_snr": 2.5,
                    "has_f_prompt": False,
                    "quest": {"found": True, "deg": 90.0, "dist_px": 40.0},
                }
            ] * 5,
        ]
        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}),
            mock.patch.dict(sys.modules, {"backends": fake_backends, "backends.android_scrcpy": fake_and}),
            mock.patch.object(auto_story, "classify_state", side_effect=frames),
            mock.patch.object(auto_story, "_handle_combat", return_value="COMBAT_WAIT") as m_combat,
            mock.patch.object(auto_story.obs_mod, "detect_minimap_heading", return_value=(0.0, 0.8)),
            mock.patch.object(auto_story.obs_mod, "compute_minimap_motion", return_value=(0.0, 5.0, False)),
            mock.patch.object(auto_story.time, "sleep"),
            mock.patch.object(auto_story.time, "time", side_effect=[0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 9999.0, 10000.0]),
            redirect_stdout(buf),
        ):
            rc = auto_story.run_auto_story(max_minutes=1.0)

        self.assertEqual(rc, 0)
        self.assertEqual(m_combat.call_count, 1)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        step_events = [e for e in events if "step" in e]
        self.assertEqual(step_events[0]["state"], "COMBAT_DEBOUNCE")
        self.assertEqual(step_events[1]["state"], "COMBAT")
        steer_events = [e for e in step_events if e.get("action") == "STEER"]
        run_events = [e for e in step_events if e.get("action") == "RUN"]
        self.assertEqual(len(steer_events), 4)
        self.assertTrue(all(e["src"] == "hdg" for e in steer_events))
        self.assertEqual([e["streak"] for e in steer_events], [1, 2, 3, 4])
        self.assertEqual(len(run_events), 1)
        self.assertEqual(run_events[0]["src"], "hdg")

    def test_is_minigame_2d_detection(self):
        from unittest import mock

        im = self._make_fake_im()
        # Case 1: top-left combined title 「二次元JUMP!」难度Ⅱ (short-circuits bottom-right OCR)
        with mock.patch.object(
            auto_story,
            "_find_ocr_hits",
            return_value=[{"text": "「二次元JUMP!」难度Ⅱ", "x": 120, "y": 24}],
        ) as m_ocr:
            self.assertTrue(auto_story.is_minigame_2d(im))
            self.assertEqual(m_ocr.call_count, 1)

        # Case 2: top-left split tokens 二次元 + jump
        with mock.patch.object(
            auto_story,
            "_find_ocr_hits",
            return_value=[
                {"text": "二次元", "x": 80, "y": 24},
                {"text": "jump", "x": 160, "y": 24},
            ],
        ):
            self.assertTrue(auto_story.is_minigame_2d(im))

        # Case 3: bottom-right Jump / Dash button
        for kw in ("跳跃", "冲刺"):
            with mock.patch.object(
                auto_story,
                "_find_ocr_hits",
                side_effect=[[], [{"text": kw, "x": 1140, "y": 540}]],
            ):
                self.assertTrue(auto_story.is_minigame_2d(im))

        # Case 4: normal screen without minigame markers
        with mock.patch.object(auto_story, "_find_ocr_hits", side_effect=[[], []]):
            self.assertFalse(auto_story.is_minigame_2d(im))

    def test_handle_ui_stops_on_minigame_2d_without_pressing_a(self):
        from unittest import mock

        im = self._make_fake_im()
        fake_b = mock.MagicMock()
        # No team setup, no popup, no top-right skip, no 继续, no safe confirm choice,
        # then is_minigame_2d matches bottom-right 跳跃
        ocr_side_effect = [
            [],  # bottom team setup
            [],  # popup
            [],  # top-right skip
            [],  # bottom-right 继续
            [],  # dialogue choices
            [],  # minigame top-left
            [{"text": "跳跃", "x": 1140, "y": 540}],  # minigame bottom-right
        ]
        with mock.patch.object(auto_story, "_find_ocr_hits", side_effect=ocr_side_effect):
            act = auto_story._handle_ui_or_dialogue(im, fake_b, allow_skip=True)
        self.assertEqual(act, "MINIGAME_2D")
        fake_b.pad_btn.assert_not_called()
        fake_b.tap.assert_not_called()

    def test_handle_ui_closes_finished_sms_with_b(self):
        from unittest import mock

        im = self._make_fake_im()
        fake_b = mock.MagicMock()
        ocr_side_effect = [
            [],  # bottom team setup
            [],  # popup
            [],  # top-right skip
            [],  # bottom-right 继续
            [],  # dialogue choices
            [],  # minigame top-left
            [],  # minigame bottom-right
            [{"text": "对话结束", "x": 1000, "y": 600}],  # sms close check
        ]
        with (
            mock.patch.object(auto_story, "_find_ocr_hits", side_effect=ocr_side_effect) as m_ocr,
            mock.patch.object(auto_story.time, "sleep") as m_sleep,
        ):
            act = auto_story._handle_ui_or_dialogue(im, fake_b, allow_skip=True)
        self.assertEqual(act, "SMS_CLOSE_B")
        self.assertEqual(
            m_ocr.call_args_list[-1].args[1],
            (int(1280 * 0.56), int(720 * 0.65), int(1280 * 0.96), int(720 * 0.92)),
        )
        fake_b.pad_btn.assert_called_once_with("b", 200)
        fake_b.tap.assert_not_called()
        m_sleep.assert_called_once_with(0.8)

    def test_run_auto_story_stops_and_saves_debug_on_minigame_2d(self):
        import io
        import itertools
        import json
        import os
        import tempfile
        import types
        from contextlib import redirect_stdout
        from unittest import mock

        fake_im = self._make_fake_im()
        fake_and = types.SimpleNamespace(
            BUTTON_BITS={"rb": 5},
            is_daemon_alive=lambda: (True, {"ok": True}),
            load_android_calibration=lambda: {"left_stick_magnitude": 32000, "right_stick_magnitude": 32000, "deg_per_sec_cw": 152.0},
            capture_pil_image=lambda: fake_im,
            pad_reset=mock.MagicMock(),
            pad_set=mock.MagicMock(),
            pad_stick=mock.MagicMock(),
            pad_btn=mock.MagicMock(),
            tap=mock.MagicMock(),
        )
        fake_backends = types.ModuleType("backends")
        fake_backends.android_scrcpy = fake_and

        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            debug_path = pathlib.Path(td) / "auto_story_stop.jpg"
            with (
                mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}),
                mock.patch.dict(sys.modules, {"backends": fake_backends, "backends.android_scrcpy": fake_and}),
                mock.patch.object(auto_story, "DEBUG_OUT", debug_path),
                mock.patch.object(auto_story, "classify_state", return_value={"state": "UI_OR_DIALOGUE", "heading_iou": 0.05, "combat": None}),
                mock.patch.object(auto_story, "_handle_ui_or_dialogue", return_value="MINIGAME_2D"),
                mock.patch.object(auto_story.time, "sleep"),
                mock.patch.object(auto_story.time, "time", side_effect=[0.0, 1.0, 2.0]),
                redirect_stdout(buf),
            ):
                rc = auto_story.run_auto_story(max_minutes=1.0)

        self.assertEqual(rc, 0)
        # pad_reset called at entry, on MINIGAME_2D exit, and in finally
        self.assertGreaterEqual(fake_and.pad_reset.call_count, 2)
        fake_and.pad_btn.assert_not_called()
        fake_im.save.assert_called_once_with(str(debug_path), "JPEG", quality=80)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        stop_evt = [e for e in events if e.get("step") == 1][0]
        self.assertEqual(stop_evt["state"], "MINIGAME_2D")
        self.assertEqual(stop_evt["action"], "STOP_NEED_VISION")
        summary = events[-1]
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["stop_reason"], "MINIGAME_2D_NEED_VISION")
        self.assertEqual(summary["last_state"], "MINIGAME_2D")

    def test_run_auto_story_no_progress_wall_loop_stops(self):
        """No-progress wall loop -> teleport recovery retries -> stop after the cap."""
        import io
        import itertools
        import json
        import os
        import tempfile
        import types
        from contextlib import redirect_stdout
        from unittest import mock

        fake_im = self._make_fake_im()
        fake_and = types.SimpleNamespace(
            BUTTON_BITS={"rb": 5},
            is_daemon_alive=lambda: (True, {"ok": True}),
            load_android_calibration=lambda: {"left_stick_magnitude": 32000, "right_stick_magnitude": 32000, "deg_per_sec_cw": 152.0},
            capture_pil_image=lambda: fake_im,
            pad_reset=mock.MagicMock(),
            pad_set=mock.MagicMock(),
            pad_stick=mock.MagicMock(),
            pad_btn=mock.MagicMock(),
            tap=mock.MagicMock(),
        )
        fake_backends = types.ModuleType("backends")
        fake_backends.android_scrcpy = fake_and

        dists = [50.0, 45.2, 49.6, 44.7, 50.2, 44.3, 49.8, 46.5, 50.6, 45.2, 50.7]
        frames = [
            {
                "state": "OPEN_WORLD",
                "heading_deg": 90.0,
                "heading_iou": 0.8,
                "camera_deg": 90.0,
                "camera_snr": 10.0,
                "has_f_prompt": False,
                "quest": {"found": True, "deg": 90.0, "dist_px": d},
            }
            for d in dists
        ]
        # Cycle the frames: the wall-loop detector now retries via teleport recovery
        # instead of stopping on the first detection.
        cycle = itertools.cycle(frames)
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            debug_path = pathlib.Path(td) / "auto_story_stop.jpg"
            with (
                mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}),
                mock.patch.dict(sys.modules, {"backends": fake_backends, "backends.android_scrcpy": fake_and}),
                mock.patch.object(auto_story, "DEBUG_OUT", debug_path),
                mock.patch.object(auto_story, "classify_state", side_effect=lambda *a, **k: next(cycle)),
                mock.patch.object(auto_story, "_plan_next_leg", return_value={"ok": False, "reason": "NO_PATH", "heading": None, "slice_ms": None}),
                # Recovery is unavailable -> the run must escalate instead of hanging.
                mock.patch.object(auto_story, "_recover_via_anchor", return_value={"ok": False, "anchor": None, "reason": "NO_ANCHOR"}) as m_rec,
                mock.patch.object(auto_story.obs_mod, "detect_minimap_heading", return_value=(90.0, 0.8)),
                # Genuine stall: moved_px < 2.5 must not qualify as edge-clamped travel
                mock.patch.object(auto_story.obs_mod, "compute_minimap_motion", return_value=(0.0, 1.2, False)),
                mock.patch.object(auto_story.time, "sleep"),
                mock.patch.object(auto_story.time, "time", side_effect=[float(i) for i in range(60)]),
                redirect_stdout(buf),
            ):
                rc = auto_story.run_auto_story(max_minutes=1.0, max_no_progress_rounds=8)

        self.assertEqual(rc, 0)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        stop_evts = [e for e in events if e.get("action") == "NO_PROGRESS_WALL_LOOP"]
        self.assertGreaterEqual(len(stop_evts), 1)
        self.assertEqual(stop_evts[0]["state"], "OPEN_WORLD")
        self.assertEqual(stop_evts[0]["best_dist_px"], 45.2)
        self.assertEqual(stop_evts[0]["dist_px"], 45.2)
        self.assertEqual(stop_evts[0]["rounds"], 8)
        # Recovery was attempted, and the run gave up after the configured cap.
        self.assertGreaterEqual(m_rec.call_count, 1)
        summary = events[-1]
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["stop_reason"], "NO_PROGRESS_WALL_LOOP")
        self.assertEqual(summary["last_state"], "OPEN_WORLD")
        fake_im.save.assert_called_once_with(str(debug_path), "JPEG", quality=80)

    def test_run_auto_story_progress_does_not_trigger_wall_loop(self):
        import io
        import itertools
        import json
        import os
        import types
        from contextlib import redirect_stdout
        from unittest import mock

        fake_im = self._make_fake_im()
        fake_and = types.SimpleNamespace(
            BUTTON_BITS={"rb": 5},
            is_daemon_alive=lambda: (True, {"ok": True}),
            load_android_calibration=lambda: {"left_stick_magnitude": 32000, "right_stick_magnitude": 32000, "deg_per_sec_cw": 152.0},
            capture_pil_image=lambda: fake_im,
            pad_reset=mock.MagicMock(),
            pad_set=mock.MagicMock(),
            pad_stick=mock.MagicMock(),
            pad_btn=mock.MagicMock(),
            tap=mock.MagicMock(),
        )
        fake_backends = types.ModuleType("backends")
        fake_backends.android_scrcpy = fake_and

        dists = [55.0, 50.5, 46.0, 41.5, 37.0, 32.5, 28.0, 23.5, 19.0, 14.5]
        frames = [
            {
                "state": "OPEN_WORLD",
                "heading_deg": 90.0,
                "heading_iou": 0.8,
                "camera_deg": 90.0,
                "camera_snr": 10.0,
                "has_f_prompt": False,
                "quest": {"found": True, "deg": 90.0, "dist_px": d},
            }
            for d in dists
        ]
        # t0=0.0, deadline=60.0 -> allow 10 loop iterations then exit MAX_TIME
        times = [0.0] + [float(i + 1) for i in range(len(dists))] + [9999.0, 10000.0]
        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}),
            mock.patch.dict(sys.modules, {"backends": fake_backends, "backends.android_scrcpy": fake_and}),
            mock.patch.object(auto_story, "classify_state", side_effect=frames),
            mock.patch.object(auto_story.obs_mod, "detect_minimap_heading", return_value=(90.0, 0.8)),
            mock.patch.object(auto_story.obs_mod, "compute_minimap_motion", return_value=(0.0, 5.0, False)),
            mock.patch.object(auto_story.time, "sleep"),
            mock.patch.object(auto_story.time, "time", side_effect=times),
            redirect_stdout(buf),
        ):
            rc = auto_story.run_auto_story(max_minutes=1.0, max_no_progress_rounds=8)

        self.assertEqual(rc, 0)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        self.assertEqual([e for e in events if e.get("action") == "NO_PROGRESS_WALL_LOOP"], [])
        self.assertEqual(len([e for e in events if e.get("action") == "RUN"]), len(dists))
        summary = events[-1]
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["stop_reason"], "MAX_TIME")

    def test_run_auto_story_clamped_edge_fast_run_does_not_trigger_wall_loop(self):
        import io
        import itertools
        import json
        import os
        import types
        from contextlib import redirect_stdout
        from unittest import mock

        fake_im = self._make_fake_im()
        fake_and = types.SimpleNamespace(
            BUTTON_BITS={"rb": 5},
            is_daemon_alive=lambda: (True, {"ok": True}),
            load_android_calibration=lambda: {"left_stick_magnitude": 32000, "right_stick_magnitude": 32000, "deg_per_sec_cw": 152.0},
            capture_pil_image=lambda: fake_im,
            pad_reset=mock.MagicMock(),
            pad_set=mock.MagicMock(),
            pad_stick=mock.MagicMock(),
            pad_btn=mock.MagicMock(),
            tap=mock.MagicMock(),
        )
        fake_backends = types.ModuleType("backends")
        fake_backends.android_scrcpy = fake_and

        rounds = 12
        frames = [
            {
                "state": "OPEN_WORLD",
                "heading_deg": 0.0,
                "heading_iou": 0.8,
                "camera_deg": 0.0,
                "camera_snr": 10.0,
                "has_f_prompt": False,
                "quest": {"found": True, "deg": 0.0, "dist_px": 58.0},
            }
            for _ in range(rounds)
        ]
        # t0=0.0, deadline=60.0 -> allow 12 loop iterations then exit MAX_TIME
        times = [0.0] + [float(i + 1) for i in range(rounds)] + [9999.0, 10000.0]
        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}),
            mock.patch.dict(sys.modules, {"backends": fake_backends, "backends.android_scrcpy": fake_and}),
            mock.patch.object(auto_story, "classify_state", side_effect=frames),
            mock.patch.object(auto_story.obs_mod, "detect_minimap_heading", return_value=(0.0, 0.8)),
            mock.patch.object(auto_story.obs_mod, "compute_minimap_motion", return_value=(0.0, 8.0, False)),
            mock.patch.object(auto_story.time, "sleep"),
            mock.patch.object(auto_story.time, "time", side_effect=times),
            redirect_stdout(buf),
        ):
            rc = auto_story.run_auto_story(max_minutes=1.0, max_no_progress_rounds=8)

        self.assertEqual(rc, 0)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        self.assertEqual([e for e in events if e.get("action") == "NO_PROGRESS_WALL_LOOP"], [])
        self.assertEqual(len([e for e in events if e.get("action") == "RUN"]), rounds)
        summary = events[-1]
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["stop_reason"], "MAX_TIME")


    def _make_fake_backend(self):
        import types
        from unittest import mock

        fake_im = self._make_fake_im()
        fake_and = types.SimpleNamespace(
            BUTTON_BITS={"rb": 5},
            is_daemon_alive=lambda: (True, {"ok": True}),
            load_android_calibration=lambda: {"left_stick_magnitude": 32000, "right_stick_magnitude": 32000, "deg_per_sec_cw": 152.0},
            capture_pil_image=lambda: fake_im,
            pad_reset=mock.MagicMock(),
            pad_set=mock.MagicMock(),
            pad_stick=mock.MagicMock(),
            pad_btn=mock.MagicMock(),
            tap=mock.MagicMock(),
        )
        fake_backends = types.ModuleType("backends")
        fake_backends.android_scrcpy = fake_and
        return fake_im, fake_and, fake_backends

    @staticmethod
    def _open_world_frame(found: bool, dist_px: float = 32.0, deg: float = 90.0, cam: float = 90.0):
        return {
            "state": "OPEN_WORLD",
            "heading_deg": cam,
            "heading_iou": 0.8,
            "camera_deg": cam,
            "camera_snr": 10.0,
            "has_f_prompt": False,
            "quest": {"found": found, "deg": deg, "dist_px": dist_px},
        }

    def _run_with_frames(self, frames, **kwargs):
        import io
        import itertools
        import itertools
        import json
        import os
        import tempfile
        from contextlib import redirect_stdout
        from unittest import mock

        fake_im, fake_and, fake_backends = self._make_fake_backend()
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            debug_path = pathlib.Path(td) / "auto_story_stop.jpg"
            with (
                mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}),
                mock.patch.dict(sys.modules, {"backends": fake_backends, "backends.android_scrcpy": fake_and}),
                mock.patch.object(auto_story, "DEBUG_OUT", debug_path),
                mock.patch.object(auto_story, "classify_state", side_effect=frames),
                mock.patch.object(auto_story, "_switch_to_next_quest") as m_switch,
                mock.patch.object(auto_story.obs_mod, "detect_minimap_heading", return_value=(90.0, 0.8)),
                mock.patch.object(auto_story.obs_mod, "compute_minimap_motion", return_value=(0.0, 6.0, False)),
                mock.patch.object(auto_story.time, "sleep"),
                mock.patch.object(auto_story.time, "time", side_effect=itertools.count().__next__),
                redirect_stdout(buf),
            ):
                rc = auto_story.run_auto_story(max_minutes=1.0, **kwargs)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        return rc, events, fake_and, m_switch

    def test_lost_marker_near_aligned_dashes_with_rb_then_stops(self):
        # Last marker at dist=32 with err=0 -> occlusion near target: 3 RB dashes, then safe stop
        frames = [self._open_world_frame(True)] + [self._open_world_frame(False)] * 4
        rc, events, fake_and, m_switch = self._run_with_frames(frames)

        self.assertEqual(rc, 0)
        probes = [e for e in events if e.get("action") == "NO_MARKER_DASH_PROBE"]
        self.assertEqual([e["probe"] for e in probes], [1, 2, 3])
        self.assertTrue(all(e["run_ms"] == 1000 for e in probes))
        self.assertEqual([e["last_dist_px"] for e in probes], [32.0] * 3)
        fake_and.tap.assert_not_called()
        fake_and.pad_btn.assert_not_called()
        m_switch.assert_not_called()
        self.assertEqual(fake_and.pad_set.call_count, 4)  # 1 RUN + 3 probes
        for call in fake_and.pad_set.call_args_list:
            self.assertEqual(call.kwargs, {"lx": 0, "ly": -32000, "rx": 0, "ry": 0, "buttons": 32})
        self.assertEqual(events[-1]["stop_reason"], "NO_QUEST_MARKER")

    def test_lost_marker_recovers_after_probe_and_resumes(self):
        frames = [
            self._open_world_frame(True),
            self._open_world_frame(False),
            self._open_world_frame(True),
            self._open_world_frame(False),
            self._open_world_frame(False),
            self._open_world_frame(False),
            self._open_world_frame(False),
        ]
        rc, events, fake_and, m_switch = self._run_with_frames(frames)

        self.assertEqual(rc, 0)
        probes = [e for e in events if e.get("action") == "NO_MARKER_DASH_PROBE"]
        # Probe counter resets when the marker reappears: 1 probe, 1 RUN, then 3 probes
        self.assertEqual([e["probe"] for e in probes], [1, 1, 2, 3])
        self.assertEqual(len([e for e in events if e.get("action") == "RUN"]), 2)
        fake_and.tap.assert_not_called()
        m_switch.assert_not_called()
        self.assertEqual(events[-1]["stop_reason"], "NO_QUEST_MARKER")

    def test_lost_marker_far_or_unaligned_waits_then_stops_without_taps(self):
        for dist_px, cam in ((60.0, 90.0), (32.0, 0.0)):
            with self.subTest(dist_px=dist_px, cam=cam):
                frames = [self._open_world_frame(True, dist_px=dist_px, cam=cam)] + [self._open_world_frame(False)] * 3
                rc, events, fake_and, m_switch = self._run_with_frames(frames)

                self.assertEqual(rc, 0)
                waits = [e for e in events if e.get("action") == "WAIT_MARKER"]
                self.assertEqual([e["streak"] for e in waits], [1, 2])
                self.assertEqual([e for e in events if e.get("action") == "NO_MARKER_DASH_PROBE"], [])
                fake_and.tap.assert_not_called()
                fake_and.pad_btn.assert_not_called()
                if cam == 0.0:
                    fake_and.pad_set.assert_not_called()  # STEER frame, no sprint at all
                m_switch.assert_not_called()
                self.assertEqual(events[-1]["stop_reason"], "NO_QUEST_MARKER")

    def test_edge_clamped_slow_forward_travel_does_not_trigger_wall_loop(self):
        import io
        import itertools
        import json
        import os
        import tempfile
        from contextlib import redirect_stdout
        from unittest import mock

        fake_im, fake_and, fake_backends = self._make_fake_backend()
        rounds = 12
        times = [0.0] + [float(i + 1) for i in range(rounds)] + [9999.0, 10000.0]
        frames = [self._open_world_frame(True, dist_px=54.0, deg=0.0, cam=0.0) for _ in range(rounds)]
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            with (
                mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}),
                mock.patch.dict(sys.modules, {"backends": fake_backends, "backends.android_scrcpy": fake_and}),
                mock.patch.object(auto_story, "DEBUG_OUT", pathlib.Path(td) / "auto_story_stop.jpg"),
                mock.patch.object(auto_story, "classify_state", side_effect=frames),
                mock.patch.object(auto_story.obs_mod, "detect_minimap_heading", return_value=(0.0, 0.8)),
                mock.patch.object(auto_story.obs_mod, "compute_minimap_motion", return_value=(0.0, 3.0, False)),
                mock.patch.object(auto_story.time, "sleep"),
                mock.patch.object(auto_story.time, "time", side_effect=times),
                redirect_stdout(buf),
            ):
                rc = auto_story.run_auto_story(max_minutes=1.0, max_no_progress_rounds=8)

        self.assertEqual(rc, 0)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        self.assertEqual([e for e in events if e.get("action") == "NO_PROGRESS_WALL_LOOP"], [])
        self.assertEqual(len([e for e in events if e.get("action") == "RUN"]), rounds)
        self.assertEqual(events[-1]["stop_reason"], "MAX_TIME")


if __name__ == "__main__":
    unittest.main()


class TestPostFuseKeyGuard(unittest.TestCase):
    """B: after a failed recovery the loop must stop without pressing any key."""

    def _make_fake_im(self, size=(1280, 720)):
        from unittest import mock

        im = mock.MagicMock()
        im.size = size
        return im

    def test_fuse_stops_before_press_a_on_next_ui_frame(self):
        import io
        import itertools
        import json
        import os
        import types
        from contextlib import redirect_stdout
        from unittest import mock

        fake_im = self._make_fake_im()
        fake_and = types.SimpleNamespace(
            BUTTON_BITS={"rb": 5},
            is_daemon_alive=lambda: (True, {"ok": True}),
            load_android_calibration=lambda: {"left_stick_magnitude": 32000, "right_stick_magnitude": 32000, "deg_per_sec_cw": 152.0},
            capture_pil_image=lambda: fake_im,
            pad_reset=mock.MagicMock(),
            pad_set=mock.MagicMock(),
            pad_stick=mock.MagicMock(),
            pad_btn=mock.MagicMock(),
            tap=mock.MagicMock(),
        )
        fake_backends = types.ModuleType("backends")
        fake_backends.android_scrcpy = fake_and

        # 10 wall-loop rounds (no progress) -> recovery fails -> fused; the very
        # next frame classifies as UI_OR_DIALOGUE (map still open) and must end it.
        dists = [50.0, 45.2, 49.6, 44.7, 50.2, 44.3, 49.8, 46.5, 50.6, 45.5]
        frames = [
            {
                "state": "OPEN_WORLD",
                "heading_deg": 90.0,
                "heading_iou": 0.8,
                "camera_deg": 90.0,
                "camera_snr": 10.0,
                "has_f_prompt": False,
                "quest": {"found": True, "deg": 90.0, "dist_px": d},
            }
            for d in dists
        ]
        frames.append({
            "state": "UI_OR_DIALOGUE",
            "heading_deg": -1.0,
            "heading_iou": 0.1,
            "camera_deg": -1.0,
            "camera_snr": 0.0,
            "has_f_prompt": False,
            "quest": {"found": False, "deg": None, "dist_px": None},
        })
        frames.append({
            "state": "OPEN_WORLD",
            "heading_deg": 90.0,
            "heading_iou": 0.8,
            "camera_deg": 90.0,
            "camera_snr": 10.0,
            "has_f_prompt": False,
            "quest": {"found": True, "deg": 90.0, "dist_px": 50.0},
        })
        queue = list(frames)
        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"HSR_BACKEND": "android_scrcpy"}),
            mock.patch.dict(sys.modules, {"backends": fake_backends, "backends.android_scrcpy": fake_and}),
            mock.patch.object(auto_story, "classify_state", side_effect=lambda *a, **k: queue.pop(0) if queue else frames[-1]),
            mock.patch.object(auto_story, "_plan_next_leg", return_value={"ok": False, "reason": "NO_PATH", "heading": None, "slice_ms": None}),
            mock.patch.object(auto_story, "_recover_via_anchor", return_value={"ok": False, "anchor": None, "reason": "NO_GOLD_QUEST_DIAMOND"}) as m_rec,
            mock.patch.object(auto_story, "_handle_ui_or_dialogue") as m_ui,
            mock.patch.object(auto_story.obs_mod, "detect_minimap_heading", return_value=(90.0, 0.8)),
            mock.patch.object(auto_story.obs_mod, "compute_minimap_motion", return_value=(0.0, 1.2, False)),
            mock.patch.object(auto_story.time, "sleep"),
            mock.patch.object(auto_story.time, "time", side_effect=[float(i) for i in range(60)]),
            redirect_stdout(buf),
        ):
            rc = auto_story.run_auto_story(max_minutes=1.0, max_no_progress_rounds=8, max_recovery_attempts=3)

        self.assertEqual(rc, 0)
        self.assertEqual(m_rec.call_count, 1)
        # The post-fuse UI frame must NOT be handled: no PRESS_A / no dialogue taps.
        m_ui.assert_not_called()
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        guard_evts = [e for e in events if e.get("action") == "POST_FUSE_KEY_GUARD"]
        self.assertEqual(len(guard_evts), 1)
        self.assertEqual(guard_evts[0]["state"], "UI_OR_DIALOGUE")
        summary = events[-1]
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["stop_reason"], "RECOVER_FAILED")
        self.assertEqual(summary["last_state"], "UI_OR_DIALOGUE")
        # Not a single gamepad A press may happen after the fuse.
        pressed = [c.args[0] for c in fake_and.pad_btn.call_args_list if c.args]
        self.assertNotIn("a", pressed)


if __name__ == "__main__":
    unittest.main()
