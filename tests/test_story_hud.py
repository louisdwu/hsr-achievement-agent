"""Offline unit tests for scripts/tools/story_hud.py."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
TOOLS_DIR = SCRIPTS_DIR / "tools"
for _p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import story_hud as hud  # noqa: E402


def _iso(dt: datetime) -> str:
    return dt.astimezone().isoformat(timespec="seconds")


class TestResolveHudView(unittest.TestCase):
    def test_fresh_state_shows_running_step_and_action_in_green(self):
        view = hud.resolve_hud_view(
            state_payload={"state": "combat", "step": 17, "action": "enable_auto_battle(1150,60,attempt=1/2)"},
            state_age_s_value=3.0,
            manual_stop=False,
            watchdog_running=True,
            last_stop=None,
        )
        self.assertEqual(view["color"], "green")
        self.assertIn("自动剧情中", view["text"])
        self.assertIn("step 17", view["text"])
        self.assertIn("enable_auto_battle", view["text"])

    def test_expired_state_with_recent_auto_stop_is_orange(self):
        view = hud.resolve_hud_view(
            state_payload={"state": "stopped", "step": 40, "action": "exception"},
            state_age_s_value=60.0,
            manual_stop=False,
            watchdog_running=True,
            last_stop={"ok": False, "reason": "exception:PCBridgeError:empty/black/flat capture"},
        )
        self.assertEqual(view["color"], "orange")
        self.assertIn("已自动停止", view["text"])
        self.assertIn("PCBridgeError", view["text"])
        self.assertIn("监工恢复中", view["text"])

    def test_manual_stop_is_red_and_beats_auto_stop(self):
        base = dict(
            state_payload={"state": "stopped", "step": 9, "action": "manual_stop"},
            state_age_s_value=120.0,
            manual_stop=True,
            watchdog_running=True,
            last_stop={"ok": False, "reason": "stall-limit"},
        )
        view = hud.resolve_hud_view(**base)
        self.assertEqual(view, {"text": "已停止（人工）", "color": "red"})

    def test_missing_state_or_watchdog_off_is_gray(self):
        view = hud.resolve_hud_view(
            state_payload=None,
            state_age_s_value=None,
            manual_stop=False,
            watchdog_running=True,
            last_stop=None,
        )
        self.assertEqual(view, {"text": "监工未运行", "color": "gray"})

        view2 = hud.resolve_hud_view(
            state_payload={"state": "stopped", "step": 1, "action": "max-steps"},
            state_age_s_value=120.0,
            manual_stop=False,
            watchdog_running=False,
            last_stop={"ok": False, "reason": "max-minutes"},
        )
        self.assertEqual(view2, {"text": "监工未运行", "color": "gray"})

    def test_expired_clean_stop_is_gray(self):
        view = hud.resolve_hud_view(
            state_payload={"state": "stopped", "step": 300, "action": "noop"},
            state_age_s_value=120.0,
            manual_stop=False,
            watchdog_running=True,
            last_stop={"ok": True, "reason": "max-steps"},
        )
        self.assertEqual(view, {"text": "已停止", "color": "gray"})

    def test_missing_updated_at_is_treated_as_expired(self):
        view = hud.resolve_hud_view(
            state_payload={"state": "combat", "step": 1, "action": "wait_combat"},
            state_age_s_value=None,
            manual_stop=False,
            watchdog_running=True,
            last_stop=None,
        )
        self.assertNotEqual(view["color"], "green")

    def test_long_action_is_truncated(self):
        view = hud.resolve_hud_view(
            state_payload={"state": "world", "step": 2, "action": "nav_sprint(" + "x" * 100 + ")"},
            state_age_s_value=1.0,
            manual_stop=False,
            watchdog_running=True,
            last_stop=None,
        )
        self.assertLessEqual(len(view["text"]), 80)


class TestStateAge(unittest.TestCase):
    def test_state_age_s_parses_updated_at(self):
        now = datetime.now().astimezone()
        payload = {"updated_at": _iso(now - timedelta(seconds=5))}
        self.assertAlmostEqual(hud.state_age_s(payload, now_s=now.timestamp()), 5.0, delta=1.5)

    def test_state_age_s_missing_or_bad(self):
        self.assertIsNone(hud.state_age_s(None))
        self.assertIsNone(hud.state_age_s({}))
        self.assertIsNone(hud.state_age_s({"updated_at": "not-a-date"}))


class TestComputeView(unittest.TestCase):
    def test_compute_view_reads_files_from_disk(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            state_file = root / "story_state.json"
            watchdog_pid_file = root / "story_watchdog.pid"
            manual_flag = root / "manual_stop.flag"
            stop_file = root / "last_stop.json"

            now = datetime.now().astimezone()
            state_file.write_text(
                json.dumps({"state": "world", "step": 5, "action": "nav_sprint", "pid": 1, "updated_at": _iso(now)}),
                encoding="utf-8",
            )
            with mock.patch.object(hud, "watchdog_alive", return_value=True):
                view = hud.compute_view(
                    state_file=state_file,
                    watchdog_pid_file=watchdog_pid_file,
                    manual_flag_file=manual_flag,
                    stop_file=stop_file,
                    now_s=now.timestamp(),
                )
            self.assertEqual(view["color"], "green")
            self.assertIn("nav_sprint", view["text"])

            # Expired + auto stop -> orange
            old = _iso(now - timedelta(seconds=120))
            state_file.write_text(
                json.dumps({"state": "stopped", "step": 5, "action": "noop", "pid": 1, "updated_at": old}),
                encoding="utf-8",
            )
            stop_file.write_text(json.dumps({"ok": False, "reason": "exception:PCBridgeError:flat"}), encoding="utf-8")
            with mock.patch.object(hud, "watchdog_alive", return_value=True):
                view2 = hud.compute_view(
                    state_file=state_file,
                    watchdog_pid_file=watchdog_pid_file,
                    manual_flag_file=manual_flag,
                    stop_file=stop_file,
                    now_s=now.timestamp(),
                )
            self.assertEqual(view2["color"], "orange")

            # Manual stop -> red
            manual_flag.write_text(json.dumps({"timestamp": _iso(now), "source": "story_ctl"}), encoding="utf-8")
            with mock.patch.object(hud, "watchdog_alive", return_value=True):
                view3 = hud.compute_view(
                    state_file=state_file,
                    watchdog_pid_file=watchdog_pid_file,
                    manual_flag_file=manual_flag,
                    stop_file=stop_file,
                    now_s=now.timestamp(),
                )
            self.assertEqual(view3, {"text": "已停止（人工）", "color": "red"})


class TestAnchorCli(unittest.TestCase):
    def test_default_anchor_is_bottom(self):
        args = hud.build_arg_parser().parse_args([])
        self.assertEqual(args.anchor, "bottom")

    def test_cli_accepts_top_and_bottom(self):
        self.assertEqual(hud.build_arg_parser().parse_args(["--anchor", "top"]).anchor, "top")
        self.assertEqual(hud.build_arg_parser().parse_args(["--anchor", "bottom"]).anchor, "bottom")

    def test_cli_rejects_unknown_anchor(self):
        with self.assertRaises(SystemExit):
            hud.build_arg_parser().parse_args(["--anchor", "left"])


class TestClampText(unittest.TestCase):
    def test_short_text_unchanged(self):
        self.assertEqual(hud.clamp_text("自动剧情中 · step 13"), "自动剧情中 · step 13")

    def test_long_text_truncated_with_ellipsis(self):
        out = hud.clamp_text("自动剧情中 · step 13 · " + "unstuck_peel(dir=R)" * 20, limit=64)
        self.assertEqual(len(out), 64)
        self.assertTrue(out.endswith("…"))

    def test_running_view_is_clamped_to_single_line_limit(self):
        view = hud.resolve_hud_view(
            state_payload={"state": "world", "step": 13, "action": "unstuck_peel(" + "x" * 100 + ")"},
            state_age_s_value=1.0,
            manual_stop=False,
            watchdog_running=True,
            last_stop=None,
        )
        self.assertLessEqual(len(view["text"]), hud.HUD_TEXT_MAX_LEN)


class TestComputeHudPosition(unittest.TestCase):
    def test_bottom_pins_strip_above_taskbar_centered_on_work_area(self):
        pos = hud.compute_hud_position(
            anchor="bottom",
            hud_w=400,
            hud_h=32,
            game_rect=None,
            screen=(2560, 1440),
            work_area=(0, 0, 2560, 1392),
        )
        self.assertEqual(pos, (1080, 1360))  # centered; bottom edge touches taskbar top

    def test_bottom_falls_back_to_screen_minus_assumed_taskbar(self):
        pos = hud.compute_hud_position(
            anchor="bottom", hud_w=400, hud_h=32, game_rect=None, screen=(1920, 1080), work_area=None
        )
        self.assertEqual(pos, (760, 1080 - 32 - hud.HUD_FALLBACK_TASKBAR_H))

    def test_bottom_degrades_to_fixed_offset_offline(self):
        pos = hud.compute_hud_position(
            anchor="bottom", hud_w=400, hud_h=32, game_rect=None, screen=None, work_area=None
        )
        self.assertEqual(pos, (40, 40))

    def test_top_keeps_legacy_game_window_anchor(self):
        pos = hud.compute_hud_position(
            anchor="top", hud_w=200, hud_h=32, game_rect=(100, 50, 1920, 1080), screen=(2560, 1440), work_area=(0, 0, 2560, 1392)
        )
        self.assertEqual(pos, (100 + (1920 - 200) // 2, 58))

    def test_top_falls_back_to_screen_top_when_game_absent(self):
        pos = hud.compute_hud_position(
            anchor="top", hud_w=200, hud_h=32, game_rect=None, screen=(2560, 1440), work_area=None
        )
        self.assertEqual(pos, (1180, 8))


class TestHudMutex(unittest.TestCase):
    def test_mutex_acquired_when_free(self):
        handle = hud.acquire_hud_mutex(create_mutex_fn=lambda name: (1234, 0), close_fn=lambda h: None)
        self.assertEqual(handle, 1234)

    def test_mutex_refused_when_already_exists(self):
        closed: list[int] = []
        handle = hud.acquire_hud_mutex(create_mutex_fn=lambda name: (5678, hud.ERROR_ALREADY_EXISTS), close_fn=closed.append)
        self.assertIsNone(handle)
        self.assertEqual(closed, [5678], "second instance must close the dup handle and exit")

    def test_mutex_refused_when_create_fails(self):
        handle = hud.acquire_hud_mutex(create_mutex_fn=lambda name: (0, 5), close_fn=lambda h: None)
        self.assertIsNone(handle)

    def test_mutex_name_is_per_session_local_namespace(self):
        self.assertTrue(hud.HUD_MUTEX_NAME.startswith("Local\\"))

    def test_release_hud_mutex_is_safe_with_stubs(self):
        released: list[int] = []
        hud.release_hud_mutex(99, release_fn=released.append)
        self.assertEqual(released, [99])
        hud.release_hud_mutex(None, release_fn=released.append)
        self.assertEqual(released, [99], "None handle must be a no-op")


if __name__ == "__main__":
    unittest.main()
