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


if __name__ == "__main__":
    unittest.main()
