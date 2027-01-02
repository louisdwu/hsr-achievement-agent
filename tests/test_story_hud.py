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

    def test_fresh_manual_stop_flag_is_immediately_red(self):
        view = hud.resolve_hud_view(
            state_payload={"state": "world", "step": 10, "action": "nav_sprint"},
            state_age_s_value=1.0,
            manual_stop=True,
            watchdog_running=True,
            last_stop=None,
        )
        self.assertEqual(view, {"text": "已停止（人工）", "color": "red"})

    def test_fresh_stopped_exception_is_never_green(self):
        # Exact regression from live HUD: fresh updated_at, step 0, exception action.
        now = datetime.now().astimezone()
        view = hud.resolve_hud_view(
            state_payload={
                "state": "stopped",
                "step": 0,
                "action": "exception:PCBridgeError:target is not foreground",
                "updated_at": _iso(now),
            },
            state_age_s_value=1.0,
            manual_stop=False,
            watchdog_running=True,
            last_stop={
                "timestamp": _iso(now),
                "ok": False,
                "reason": "exception:PCBridgeError:target is not foreground",
            },
        )
        self.assertEqual(view["color"], "orange")
        self.assertIn("窗口失焦", view["text"])
        self.assertNotIn("自动剧情中", view["text"])

        # Same fresh crash when watchdog is NOT running -> red.
        view_no_wd = hud.resolve_hud_view(
            state_payload={
                "state": "stopped",
                "step": 0,
                "action": "exception:PCBridgeError:target is not foreground",
                "updated_at": _iso(now),
            },
            state_age_s_value=1.0,
            manual_stop=False,
            watchdog_running=False,
            last_stop=None,
        )
        self.assertEqual(view_no_wd["color"], "red")
        self.assertIn("窗口失焦", view_no_wd["text"])

    def test_fresh_state_with_error_status_or_reason_is_stopped(self):
        view_status = hud.resolve_hud_view(
            state_payload={"status": "error", "step": 3, "action": "noop"},
            state_age_s_value=2.0,
            manual_stop=False,
            watchdog_running=True,
            last_stop=None,
        )
        self.assertEqual(view_status["color"], "orange")

        view_reason = hud.resolve_hud_view(
            state_payload={"state": "world", "step": 12, "reason": "stall-limit"},
            state_age_s_value=2.0,
            manual_stop=False,
            watchdog_running=True,
            last_stop=None,
        )
        self.assertEqual(view_reason["color"], "orange")
        self.assertIn("卡墙上限", view_reason["text"])

    def test_fresh_clean_stop_is_gray_with_short_reason(self):
        view = hud.resolve_hud_view(
            state_payload={"state": "stopped", "step": 400, "action": "max-steps"},
            state_age_s_value=2.0,
            manual_stop=False,
            watchdog_running=True,
            last_stop={"ok": True, "reason": "max-steps"},
        )
        self.assertEqual(view, {"text": "已停止：步数上限", "color": "gray"})

    def test_last_stop_supersedes_fresh_running_state(self):
        now = datetime.now().astimezone()
        # last_stop is 1s AFTER story_state.updated_at -> not green!
        view = hud.resolve_hud_view(
            state_payload={
                "state": "dialogue_skip",
                "step": 15,
                "action": "click_skip_and_confirm",
                "updated_at": _iso(now - timedelta(seconds=1)),
            },
            state_age_s_value=2.0,
            manual_stop=False,
            watchdog_running=True,
            last_stop={
                "timestamp": _iso(now),
                "ok": False,
                "reason": "exception:PCBridgeError:target is not foreground",
            },
            auto_story_running=False,
        )
        self.assertEqual(view["color"], "orange")
        self.assertIn("窗口失焦", view["text"])

        # Same timestamp skew without explicit auto_story_running (None) -> still not green.
        view_none = hud.resolve_hud_view(
            state_payload={
                "state": "dialogue_skip",
                "step": 15,
                "action": "click_skip_and_confirm",
                "updated_at": _iso(now),
            },
            state_age_s_value=1.0,
            manual_stop=False,
            watchdog_running=True,
            last_stop={
                "timestamp": _iso(now - timedelta(seconds=1)),
                "ok": False,
                "reason": "ui-stuck-limit",
            },
            auto_story_running=None,
        )
        self.assertEqual(view_none["color"], "orange")
        self.assertIn("界面卡住", view_none["text"])

    def test_older_last_stop_does_not_override_fresh_running_state(self):
        now = datetime.now().astimezone()
        view = hud.resolve_hud_view(
            state_payload={
                "state": "dialogue_skip",
                "step": 1,
                "action": "click_skip_and_confirm",
                "updated_at": _iso(now),
            },
            state_age_s_value=1.0,
            manual_stop=False,
            watchdog_running=True,
            last_stop={
                "timestamp": _iso(now - timedelta(seconds=14)),
                "ok": False,
                "reason": "exception:PCBridgeError:target is not foreground",
            },
            auto_story_running=True,
        )
        self.assertEqual(view["color"], "green")
        self.assertIn("自动剧情中", view["text"])

    def test_auto_story_running_false_prevents_green(self):
        view = hud.resolve_hud_view(
            state_payload={"state": "world", "step": 2, "action": "nav_sprint"},
            state_age_s_value=1.0,
            manual_stop=False,
            watchdog_running=True,
            last_stop={"ok": False, "reason": "blocked-f-prompt"},
            auto_story_running=False,
        )
        self.assertEqual(view["color"], "orange")
        self.assertIn("安全拦截", view["text"])

    def test_auto_story_running_true_survives_racy_last_stop(self):
        now = datetime.now().astimezone()
        view = hud.resolve_hud_view(
            state_payload={
                "state": "starting",
                "step": 0,
                "action": "start",
                "updated_at": _iso(now),
            },
            state_age_s_value=0.5,
            manual_stop=False,
            watchdog_running=True,
            last_stop={"timestamp": _iso(now), "ok": False, "reason": "stall-limit"},
            auto_story_running=True,
        )
        self.assertEqual(view["color"], "green")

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


class TestFormatStopReasonShort(unittest.TestCase):
    def test_known_reasons_map_to_short_chinese(self):
        self.assertEqual(
            hud.format_stop_reason_short("exception:PCBridgeError:target is not foreground"),
            "窗口失焦",
        )
        self.assertEqual(hud.format_stop_reason_short("stall-limit"), "卡墙上限")
        self.assertEqual(hud.format_stop_reason_short("ui-stuck-limit"), "界面卡住")
        self.assertEqual(hud.format_stop_reason_short("max-steps"), "步数上限")
        self.assertEqual(hud.format_stop_reason_short("max-minutes"), "时长上限")
        self.assertEqual(hud.format_stop_reason_short("blocked-f-prompt"), "安全拦截")
        self.assertEqual(hud.format_stop_reason_short("manual_stop"), "人工停止")
        self.assertEqual(hud.format_stop_reason_short("KeyboardInterrupt"), "手动中断")
        self.assertEqual(hud.format_stop_reason_short("unsupported aspect ratio 16:10"), "分辨率不符")

    def test_empty_black_flat_keeps_pcbridgeerror(self):
        out = hud.format_stop_reason_short("exception:PCBridgeError:empty/black/flat capture")
        self.assertIn("PCBridgeError", out)
        self.assertIn("画面异常", out)
        self.assertEqual(hud.format_stop_reason_short("empty/black/flat capture"), "画面异常")

    def test_unknown_and_empty_fallbacks(self):
        self.assertEqual(hud.format_stop_reason_short(None), "未知原因")
        self.assertEqual(hud.format_stop_reason_short("   "), "未知原因")
        self.assertEqual(hud.format_stop_reason_short("exception:SomeCustomError:boom"), "SomeCustomError:boom")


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
            story_pid_file = root / "story_ctl.pid"

            now = datetime.now().astimezone()
            state_file.write_text(
                json.dumps({"state": "world", "step": 5, "action": "nav_sprint", "pid": 1, "updated_at": _iso(now)}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(hud, "watchdog_alive", return_value=True),
                mock.patch.object(hud.ctl, "_pid_alive", return_value=True),
            ):
                view = hud.compute_view(
                    state_file=state_file,
                    watchdog_pid_file=watchdog_pid_file,
                    manual_flag_file=manual_flag,
                    stop_file=stop_file,
                    story_pid_file=story_pid_file,
                    now_s=now.timestamp(),
                )
            self.assertEqual(view["color"], "green")
            self.assertIn("nav_sprint", view["text"])

            # Fresh state + dead story pid + newer last_stop -> orange (not green).
            stop_file.write_text(
                json.dumps({
                    "timestamp": _iso(now),
                    "ok": False,
                    "reason": "exception:PCBridgeError:target is not foreground",
                }),
                encoding="utf-8",
            )
            story_pid_file.write_text(json.dumps({"pid": 999999}), encoding="utf-8")
            with (
                mock.patch.object(hud, "watchdog_alive", return_value=True),
                mock.patch.object(hud.ctl, "_pid_alive", return_value=False),
            ):
                view_dead = hud.compute_view(
                    state_file=state_file,
                    watchdog_pid_file=watchdog_pid_file,
                    manual_flag_file=manual_flag,
                    stop_file=stop_file,
                    story_pid_file=story_pid_file,
                    now_s=now.timestamp(),
                )
            self.assertEqual(view_dead["color"], "orange")
            self.assertIn("窗口失焦", view_dead["text"])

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
                    story_pid_file=story_pid_file,
                    auto_story_running=False,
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
                    story_pid_file=story_pid_file,
                    now_s=now.timestamp(),
                )
            self.assertEqual(view3, {"text": "已停止（人工）", "color": "red"})


class TestAutoStoryAlive(unittest.TestCase):
    def test_stale_pid_file_with_live_state_pid_returns_true_and_keeps_hud_green(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            state_file = root / "story_state.json"
            watchdog_pid_file = root / "story_watchdog.pid"
            manual_flag = root / "manual_stop.flag"
            stop_file = root / "last_stop.json"
            story_pid_file = root / "story_ctl.pid"

            now = datetime.now().astimezone()
            state_payload = {
                "state": "ui_or_dialogue",
                "step": 107,
                "action": "press_f_advance",
                "pid": 23696,
                "updated_at": _iso(now),
            }
            state_file.write_text(json.dumps(state_payload), encoding="utf-8")
            story_pid_file.write_text(json.dumps({"pid": 5136}), encoding="utf-8")
            stop_file.write_text(
                json.dumps({
                    "timestamp": _iso(now),
                    "ok": False,
                    "reason": "stall-limit",
                }),
                encoding="utf-8",
            )

            alive_map = {5136: False, 23696: True}
            with mock.patch.object(hud, "read_json_file", wraps=hud.read_json_file) as read_spy:
                self.assertTrue(
                    hud.auto_story_alive(
                        story_pid_file,
                        state_payload=state_payload,
                        state_file=state_file,
                        pid_alive_fn=lambda pid: alive_map.get(pid, False),
                    )
                )
                read_spy.assert_not_called()

            # When state_payload is omitted, reads state_file on demand.
            self.assertTrue(
                hud.auto_story_alive(
                    story_pid_file,
                    state_file=state_file,
                    pid_alive_fn=lambda pid: alive_map.get(pid, False),
                )
            )

            # compute_view should stay green rather than falling back to stale last_stop.json.
            with (
                mock.patch.object(hud, "watchdog_alive", return_value=True),
                mock.patch.object(hud.ctl, "_pid_alive", side_effect=lambda pid: alive_map.get(pid, False)),
            ):
                view = hud.compute_view(
                    state_file=state_file,
                    watchdog_pid_file=watchdog_pid_file,
                    manual_flag_file=manual_flag,
                    stop_file=stop_file,
                    story_pid_file=story_pid_file,
                    now_s=now.timestamp(),
                )
            self.assertEqual(view["color"], "green")
            self.assertIn("自动剧情中", view["text"])
            self.assertIn("107", view["text"])
            self.assertNotIn("卡墙上限", view["text"])

    def test_both_pids_dead_returns_false(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            state_file = root / "story_state.json"
            story_pid_file = root / "story_ctl.pid"
            story_pid_file.write_text(json.dumps({"pid": 5136}), encoding="utf-8")
            self.assertIs(
                hud.auto_story_alive(
                    story_pid_file,
                    state_payload={"pid": 23696},
                    state_file=state_file,
                    pid_alive_fn=lambda _pid: False,
                ),
                False,
            )

    def test_missing_or_invalid_pids_return_none(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            state_file = root / "story_state.json"
            story_pid_file = root / "story_ctl.pid"
            # Missing files
            self.assertIsNone(
                hud.auto_story_alive(
                    story_pid_file,
                    state_file=state_file,
                    pid_alive_fn=lambda _pid: (_ for _ in ()).throw(AssertionError("should not call")),
                )
            )
            # Non-integer / bool / non-positive pid values
            story_pid_file.write_text(json.dumps({"pid": "bad"}), encoding="utf-8")
            for bad_pid in (None, "123", True, 0, -5):
                self.assertIsNone(
                    hud.auto_story_alive(
                        story_pid_file,
                        state_payload={"pid": bad_pid},
                        state_file=state_file,
                        pid_alive_fn=lambda _pid: (_ for _ in ()).throw(AssertionError("should not call")),
                    )
                )


class TestComputeExStyle(unittest.TestCase):
    def test_click_through_sets_transparent_bit(self):
        out = hud.compute_ex_style(0, click_through=True)
        self.assertTrue(out & hud.WS_EX_LAYERED)
        self.assertTrue(out & hud.WS_EX_TOOLWINDOW)
        self.assertTrue(out & hud.WS_EX_TRANSPARENT)

    def test_solid_mode_clears_transparent_bit_and_preserves_others(self):
        custom = 0x00000008  # e.g. WS_EX_TOPMOST
        through = hud.compute_ex_style(custom, click_through=True)
        self.assertTrue(through & hud.WS_EX_TRANSPARENT)
        solid = hud.compute_ex_style(through, click_through=False)
        self.assertTrue(solid & hud.WS_EX_LAYERED)
        self.assertTrue(solid & hud.WS_EX_TOOLWINDOW)
        self.assertTrue(solid & custom)
        self.assertFalse(solid & hud.WS_EX_TRANSPARENT)


class TestComputeResizedBounds(unittest.TestCase):
    TB = (0, 1392, 2560, 48)

    def test_right_edge_clamped_to_taskbar_right_and_width_limits(self):
        # Dragging past taskbar right edge stops at tl + tw.
        x, w = hud.compute_resized_bounds("right", 2200, 300, 500, self.TB)
        self.assertEqual(x, 2200)
        self.assertEqual(x + w, 2560)
        # Dragging too narrow stops at HUD_WIDTH_MIN.
        x2, w2 = hud.compute_resized_bounds("right", 1000, 300, -500, self.TB)
        self.assertEqual((x2, w2), (1000, hud.HUD_WIDTH_MIN))
        # Dragging too wide stops at HUD_WIDTH_MAX.
        x3, w3 = hud.compute_resized_bounds("right", 500, 300, 999, self.TB)
        self.assertEqual((x3, w3), (500, hud.HUD_WIDTH_MAX))

    def test_left_edge_clamped_to_taskbar_left_and_anchors_right(self):
        # Anchored right = 100 + 300 = 400; dragging left by 500 clamps x to 0, w to 400.
        x, w = hud.compute_resized_bounds("left", 100, 300, -500, self.TB)
        self.assertEqual((x, w), (0, 400))
        self.assertEqual(x + w, 400)
        # Dragging right past min width stops at HUD_WIDTH_MIN while keeping right edge anchored.
        x2, w2 = hud.compute_resized_bounds("left", 500, 300, 500, self.TB)
        self.assertEqual(w2, hud.HUD_WIDTH_MIN)
        self.assertEqual(x2 + w2, 800)
        # Dragging left past HUD_WIDTH_MAX stops at HUD_WIDTH_MAX.
        x3, w3 = hud.compute_resized_bounds("left", 1000, 300, -900, self.TB)
        self.assertEqual(w3, hud.HUD_WIDTH_MAX)
        self.assertEqual(x3 + w3, 1300)

    def test_body_move_clamped_inside_taskbar(self):
        self.assertEqual(hud.compute_resized_bounds("body", 100, 400, -500, self.TB), (0, 400))
        self.assertEqual(hud.compute_resized_bounds("body", 2000, 400, 900, self.TB), (2160, 400))
        self.assertEqual(hud.compute_resized_bounds("body", 500, 400, 50, self.TB), (550, 400))

    def test_negative_monitor_origin_and_missing_taskbar(self):
        neg_tb = (-1920, 1032, 1920, 48)
        x, w = hud.compute_resized_bounds("left", -1800, 300, -500, neg_tb)
        self.assertEqual(x, -1920)
        self.assertEqual(x + w, -1500)
        self.assertEqual(hud.compute_resized_bounds("right", 100, 300, 200, None), (100, 500))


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


class TestClampAndFitText(unittest.TestCase):
    def test_short_text_unchanged(self):
        self.assertEqual(hud.clamp_text("自动剧情中 · step 13"), "自动剧情中 · step 13")
        self.assertEqual(hud.truncate_hud_text("自动剧情中 · step 13"), "自动剧情中 · step 13")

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

    def test_fit_hud_text_wide_compact_and_truncate(self):
        measure = lambda t: len(t) * 10  # noqa: E731
        full = "自动剧情中 · step 42 · click_skip_and_confirm"
        self.assertEqual(hud.fit_hud_text(full, 600, measure, compact_text="跑图中 #42"), full)
        self.assertEqual(hud.fit_hud_text(full, 120, measure, compact_text="跑图中 #42"), "跑图中 #42")
        trunc = hud.fit_hud_text("abcdefghij", 55, measure)
        self.assertLessEqual(measure(trunc), 55)
        self.assertTrue(trunc.endswith("…"))
        self.assertEqual(hud.fit_hud_text("abc", 0, measure), "")

    def test_pick_hud_display_text_adapts_to_width(self):
        measure = lambda t: len(t) * 10  # noqa: E731
        view = {"text": "自动剧情中 · step 42 · nav_sprint", "color": "green"}
        payload = {"state": "world", "step": 42, "action": "nav_sprint", "quest_title": "银河列车之旅"}
        wide = hud.pick_hud_display_text(
            view, 760, measure, state_payload=payload, watchdog_running=True, resume_count=2
        )
        self.assertIn("银河列车之旅", wide)
        self.assertIn("恢复2次", wide)
        narrow = hud.pick_hud_display_text(
            view, 120, measure, state_payload=payload, watchdog_running=True
        )
        self.assertEqual(narrow, "跑图中 #42")

    def test_compact_hud_text_variants(self):
        self.assertEqual(
            hud.format_compact_hud_text(
                {"text": "自动剧情中 · step 42 · noop", "color": "green"},
                state_payload={"step": 42},
                watchdog_running=True,
            ),
            "跑图中 #42",
        )
        self.assertEqual(
            hud.format_compact_hud_text(
                {"text": "已自动停止：窗口失焦（监工恢复中）", "color": "orange"},
                last_stop={"ok": False, "reason": "exception:PCBridgeError:target is not foreground"},
                watchdog_running=True,
            ),
            "窗口失焦",
        )
        self.assertEqual(
            hud.format_compact_hud_text(
                {"text": "监工未运行", "color": "gray"},
                watchdog_running=False,
            ),
            "未运行",
        )


class TestResizeEdgeConstant(unittest.TestCase):
    def test_resize_edge_px_is_9(self):
        self.assertEqual(hud.HUD_RESIZE_EDGE_PX, 9)


class TestThrottledErrorLogger(unittest.TestCase):
    def test_logs_once_per_interval_and_tracks_distinct_errors(self):
        with tempfile.TemporaryDirectory() as td:
            log_path = pathlib.Path(td) / "sub" / "story_hud.log"
            logger = hud.ThrottledErrorLogger(log_path, interval_s=60.0)
            self.assertTrue(logger.log("tick", ValueError("boom"), now_s=1700000100.0))
            self.assertFalse(logger.log("tick", ValueError("boom"), now_s=1700000120.0))
            self.assertTrue(logger.log("tick", RuntimeError("other"), now_s=1700000121.0))
            self.assertTrue(logger.log("tick", ValueError("boom"), now_s=1700000161.0))
            lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 3)
            self.assertIn("ValueError: boom", lines[0])
            self.assertIn("RuntimeError: other", lines[1])


class TestTooltipAndMenuHelpers(unittest.TestCase):
    def test_format_tooltip_text_contains_full_details_and_hint(self):
        tip = hud.format_tooltip_text(
            view={"text": "自动剧情中 · step 42 · click_skip_and_confirm…", "color": "green"},
            state_payload={
                "state": "dialogue_skip",
                "step": 42,
                "action": "click_skip_and_confirm(1458,60->1162,760)",
                "skip_clicks": 7,
                "recoveries": 1,
                "quest_title": "开拓者的黎明",
            },
            last_stop={
                "reason": "exception:PCBridgeError:target is not foreground",
                "timestamp": "2027-01-02T20:54:32+08:00",
            },
            watchdog_running=True,
            resume_count=3,
            auto_story_running=True,
        )
        self.assertIn("click_skip_and_confirm(1458,60->1162,760)", tip)
        self.assertIn("步数: 42", tip)
        self.assertIn("跳过: 7", tip)
        self.assertIn("恢复: 1", tip)
        self.assertIn("开拓者的黎明", tip)
        self.assertIn("target is not foreground", tip)
        self.assertIn("2027-01-02T20:54:32+08:00", tip)
        self.assertIn("监工恢复计数: 3", tip)
        self.assertIn("拖条身移动 · 拖左右边缘改宽 · 右键菜单", tip)

    def test_read_watchdog_resume_count_from_state_and_log(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            state_file = root / "wd_state.json"
            log_file = root / "pc_auto_story.log"
            self.assertIsNone(hud.read_watchdog_resume_count(state_file=state_file, log_files=(log_file,)))

            log_file.write_text(
                "\n".join([
                    json.dumps({"kind": "step", "step": 1}),
                    json.dumps({"kind": "watchdog", "event": "auto_resume", "resume_count": 2}),
                    json.dumps({"kind": "watchdog", "event": "auto_resume", "resume_count": 4}),
                ]) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(hud.read_watchdog_resume_count(state_file=state_file, log_files=(log_file,)), 4)

            state_file.write_text(json.dumps({"resume_count": 6}), encoding="utf-8")
            self.assertEqual(hud.read_watchdog_resume_count(state_file=state_file, log_files=(log_file,)), 6)

    def test_resolve_open_target_fallbacks(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            log_f = root / "pc_auto_story.log"
            wd_log = root / "story_watchdog.log"
            stalls = root / "stalls"

            self.assertEqual(hud.resolve_open_target("log", log_file=log_f, watchdog_log_file=wd_log, stall_dir=stalls), root)
            wd_log.write_text("hi", encoding="utf-8")
            self.assertEqual(hud.resolve_open_target("log", log_file=log_f, watchdog_log_file=wd_log, stall_dir=stalls), wd_log)
            log_f.write_text("main", encoding="utf-8")
            self.assertEqual(hud.resolve_open_target("log", log_file=log_f, watchdog_log_file=wd_log, stall_dir=stalls), log_f)

            self.assertEqual(hud.resolve_open_target("stalls", log_file=log_f, watchdog_log_file=wd_log, stall_dir=stalls), root)
            stalls.mkdir()
            self.assertEqual(hud.resolve_open_target("stalls", log_file=log_f, watchdog_log_file=wd_log, stall_dir=stalls), stalls)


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


class TestAnchorModeDecision(unittest.TestCase):
    def test_taskbar_mode_when_shell_traywnd_found(self):
        self.assertEqual(hud.decide_hud_anchor_mode(os_name="nt", taskbar_rect=(0, 1392, 2560, 48)), "taskbar")

    def test_fallback_when_taskbar_missing_or_non_windows(self):
        self.assertEqual(hud.decide_hud_anchor_mode(os_name="nt", taskbar_rect=None), "fallback")
        self.assertEqual(hud.decide_hud_anchor_mode(os_name="Linux", taskbar_rect=(0, 1392, 2560, 48)), "fallback")


class TestHudWidthClamp(unittest.TestCase):
    def test_defaults_inside_range(self):
        self.assertGreaterEqual(hud.HUD_WIDTH_DEFAULT, hud.HUD_WIDTH_MIN)
        self.assertLessEqual(hud.HUD_WIDTH_DEFAULT, hud.HUD_WIDTH_MAX)

    def test_clamp_ranges(self):
        self.assertEqual(hud.clamp_hud_width(50), hud.HUD_WIDTH_MIN)
        self.assertEqual(hud.clamp_hud_width(9999), hud.HUD_WIDTH_MAX)
        self.assertEqual(hud.clamp_hud_width(360), 360)

    def test_clamp_bad_values_fall_back_to_default(self):
        self.assertEqual(hud.clamp_hud_width(None), hud.HUD_WIDTH_DEFAULT)
        self.assertEqual(hud.clamp_hud_width("abc"), hud.HUD_WIDTH_DEFAULT)


class TestTaskbarLayout(unittest.TestCase):
    TB = (0, 1392, 2560, 48)  # x, y, w, h

    def test_default_x_centers_blank_segment_between_rebar_and_tray(self):
        rebar = (0, 1392, 900, 48)
        tray = (2300, 1392, 260, 48)
        x = hud.default_taskbar_x(taskbar_rect=self.TB, rebar_rect=rebar, tray_rect=tray, hud_w=420)
        # blank segment: [900, 2300] -> 1400 wide -> centered strip
        self.assertEqual(x, 900 + (1400 - 420) // 2)

    def test_default_x_falls_back_to_taskbar_center_when_children_missing(self):
        x = hud.default_taskbar_x(taskbar_rect=self.TB, hud_w=420)
        self.assertEqual(x, (2560 - 420) // 2)

    def test_default_x_falls_back_when_blank_too_narrow(self):
        rebar = (0, 1392, 1100, 48)
        tray = (2000, 1392, 560, 48)
        x_wide = hud.default_taskbar_x(taskbar_rect=self.TB, rebar_rect=rebar, tray_rect=tray, hud_w=1000)
        self.assertEqual(x_wide, (2560 - 1000) // 2)

    def test_clamp_taskbar_x_keeps_strip_inside_taskbar(self):
        self.assertEqual(hud.clamp_taskbar_x(-50, self.TB, 400), 0)
        self.assertEqual(hud.clamp_taskbar_x(5000, self.TB, 400), 2560 - 400)
        self.assertEqual(hud.clamp_taskbar_x(1000, self.TB, 400), 1000)
        self.assertEqual(hud.clamp_taskbar_x(None, self.TB, 400), 0)


class TestHudLayoutPersistence(unittest.TestCase):
    def test_missing_or_invalid_file_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self.assertIsNone(hud.load_hud_layout(root / "nope.json"))
            (root / "bad.json").write_text("not json", encoding="utf-8")
            self.assertIsNone(hud.load_hud_layout(root / "bad.json"))
            (root / "empty.json").write_text(json.dumps({}), encoding="utf-8")
            self.assertIsNone(hud.load_hud_layout(root / "empty.json"))

    def test_save_then_load_roundtrip_with_clamped_width(self):
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "pc_bridge" / "story_hud_layout.json"
            self.assertTrue(hud.save_hud_layout(path, x=1234, width=99999))
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["x"], 1234)
            self.assertEqual(data["width"], hud.HUD_WIDTH_MAX)
            layout = hud.load_hud_layout(path)
            self.assertEqual(layout, {"x": 1234, "width": hud.HUD_WIDTH_MAX})

    def test_load_drops_non_int_x_and_clamps_width(self):
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "layout.json"
            path.write_text(json.dumps({"x": "oops", "width": 10}), encoding="utf-8")
            self.assertEqual(hud.load_hud_layout(path), {"width": hud.HUD_WIDTH_MIN})
            path.write_text(json.dumps({"x": 77, "width": "bad"}), encoding="utf-8")
            self.assertEqual(hud.load_hud_layout(path), {"x": 77})

    def test_save_survives_missing_parent_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "a" / "b" / "story_hud_layout.json"
            self.assertTrue(hud.save_hud_layout(path, x=5, width=300))
            self.assertEqual(hud.load_hud_layout(path), {"x": 5, "width": 300})


class TestWin32TopmostAndDiag(unittest.TestCase):
    def test_ensure_topmost_with_bounds_uses_noactivate_and_showwindow(self):
        calls: list[tuple] = []

        class FakeUser32:
            def SetWindowPos(self, hwnd, after, x, y, w, h, flags):
                calls.append((hwnd, after, x, y, w, h, flags))
                return 1

        ok = hud.ensure_topmost(0x1234, x=100, y=1032, w=420, h=48, user32=FakeUser32())
        self.assertTrue(ok)
        self.assertEqual(
            calls,
            [(0x1234, hud.HWND_TOPMOST, 100, 1032, 420, 48, hud.SWP_NOACTIVATE | hud.SWP_SHOWWINDOW)],
        )

    def test_ensure_topmost_without_bounds_and_frame_changed(self):
        calls: list[tuple] = []

        class FakeUser32:
            def SetWindowPos(self, hwnd, after, x, y, w, h, flags):
                calls.append((hwnd, after, x, y, w, h, flags))
                return 1

        ok = hud.ensure_topmost(0x5678, user32=FakeUser32(), frame_changed=True)
        self.assertTrue(ok)
        expected_flags = hud.SWP_NOACTIVATE | hud.SWP_SHOWWINDOW | hud.SWP_NOMOVE | hud.SWP_NOSIZE | hud.SWP_FRAMECHANGED
        self.assertEqual(calls, [(0x5678, hud.HWND_TOPMOST, 0, 0, 0, 0, expected_flags)])

    def test_ensure_topmost_handles_missing_user32_and_errors(self):
        self.assertFalse(hud.ensure_topmost(0, user32=object()))

        class BrokenUser32:
            def SetWindowPos(self, *args):
                raise RuntimeError("boom")

        self.assertFalse(hud.ensure_topmost(0x1, user32=BrokenUser32()))
        with mock.patch.object(hud, "_user32", return_value=None):
            self.assertFalse(hud.ensure_topmost(0x1))

    def test_configure_user32_and_kernel32_set_64bit_signatures(self):
        import ctypes

        class DummyFn:
            def __init__(self):
                self.argtypes = None
                self.restype = None

        class DummyUser32:
            def __init__(self):
                for name in (
                    "FindWindowW",
                    "FindWindowExW",
                    "GetParent",
                    "GetWindowRect",
                    "GetWindowLongPtrW",
                    "SetWindowLongPtrW",
                    "GetWindowLongW",
                    "SetWindowLongW",
                    "SetWindowPos",
                    "IsWindowVisible",
                    "SystemParametersInfoW",
                    "GetSystemMetrics",
                ):
                    setattr(self, name, DummyFn())

        class DummyKernel32:
            def __init__(self):
                for name in ("CreateMutexW", "ReleaseMutex", "CloseHandle"):
                    setattr(self, name, DummyFn())

        u = hud._configure_user32(DummyUser32())
        self.assertIs(u.GetParent.restype, ctypes.c_void_p)
        self.assertEqual(u.GetParent.argtypes, [ctypes.c_void_p])
        self.assertIs(u.GetWindowLongPtrW.restype, ctypes.c_ssize_t)
        self.assertEqual(u.SetWindowLongPtrW.argtypes, [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t])
        self.assertEqual(u.SetWindowPos.argtypes[0], ctypes.c_void_p)
        self.assertEqual(u.SetWindowPos.argtypes[1], ctypes.c_void_p)
        self.assertIs(u.IsWindowVisible.restype, ctypes.c_int)

        k = hud._configure_kernel32(DummyKernel32())
        self.assertIs(k.CreateMutexW.restype, ctypes.c_void_p)
        self.assertEqual(k.ReleaseMutex.argtypes, [ctypes.c_void_p])
        self.assertEqual(k.CloseHandle.argtypes, [ctypes.c_void_p])

    def test_resolve_target_hwnd_handles_64bit_parent_and_fallback(self):
        big_parent = 0x123456789ABC

        class FakeUser32:
            def __init__(self, ret):
                self.ret = ret

            def GetParent(self, hwnd):
                return self.ret

        self.assertEqual(hud._resolve_target_hwnd(0x111, user32=FakeUser32(big_parent)), (big_parent, big_parent))
        self.assertEqual(hud._resolve_target_hwnd(0x111, user32=FakeUser32(0)), (0x111, 0))
        self.assertEqual(hud._resolve_target_hwnd(0x111, user32=FakeUser32(None)), (0x111, 0))

    def test_set_click_through_clears_transparent_and_calls_frame_changed(self):
        ops: list[tuple] = []

        class FakeUser32:
            def GetWindowLongPtrW(self, hwnd, idx):
                return hud.WS_EX_TOPMOST | hud.WS_EX_LAYERED | hud.WS_EX_TRANSPARENT

            def SetWindowLongPtrW(self, hwnd, idx, val):
                ops.append(("set_long", hwnd, idx, val))
                return val

            def SetWindowPos(self, hwnd, after, x, y, w, h, flags):
                ops.append(("set_pos", hwnd, after, flags))
                return 1

        self.assertTrue(hud._set_click_through(0xABC, click_through=False, user32=FakeUser32()))
        self.assertEqual(ops[0][0], "set_long")
        new_style = ops[0][3]
        self.assertTrue(new_style & hud.WS_EX_TOPMOST)
        self.assertTrue(new_style & hud.WS_EX_LAYERED)
        self.assertTrue(new_style & hud.WS_EX_TOOLWINDOW)
        self.assertFalse(new_style & hud.WS_EX_TRANSPARENT)
        self.assertEqual(ops[1][0], "set_pos")
        self.assertEqual(ops[1][2], hud.HWND_TOPMOST)
        self.assertTrue(ops[1][3] & hud.SWP_FRAMECHANGED)
        self.assertTrue(ops[1][3] & hud.SWP_NOACTIVATE)
        self.assertTrue(ops[1][3] & hud.SWP_SHOWWINDOW)

    def test_format_and_append_startup_diag_line(self):
        line = hud.format_startup_diag_line(
            hwnd=0x1010,
            parent=0x2020,
            rect=(1056, 1032, 420, 48),
            tb=(0, 1032, 1920, 48),
            visible=True,
            ex_style=hud.WS_EX_TOPMOST | hud.WS_EX_LAYERED | hud.WS_EX_TOOLWINDOW,
            python_exe=r"D:\venv\Scripts\pythonw.exe",
            ts="2027-01-02T21:15:00+08:00",
        )
        self.assertIn("started hwnd=0x1010 parent=0x2020", line)
        self.assertIn("rect=(1056,1032,420,48)", line)
        self.assertIn("tb=(0,1032,1920,48)", line)
        self.assertIn("visible=True", line)
        self.assertIn("ex_style=0x80088", line)
        self.assertIn(r"python=D:\venv\Scripts\pythonw.exe", line)
        self.assertTrue(line.endswith("\n"))

        with tempfile.TemporaryDirectory() as td:
            log_path = pathlib.Path(td) / "sub" / "story_hud.log"
            self.assertTrue(hud.append_hud_log_line(log_path, line))
            self.assertEqual(log_path.read_text(encoding="utf-8"), line)

    def test_main_handles_none_streams_when_mutex_held(self):
        with (
            mock.patch.object(hud, "acquire_hud_mutex", return_value=None),
            mock.patch.object(hud.sys, "stdout", None),
            mock.patch.object(hud.sys, "stderr", None),
        ):
            rc = hud.main([])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
