"""Offline unit tests for scripts/tools/story_watchdog.py."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
TOOLS_DIR = SCRIPTS_DIR / "tools"
for _p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import story_ctl as ctl  # noqa: E402
import story_watchdog as wd  # noqa: E402


class TestWatchdogDecision(unittest.TestCase):
    def test_running_reports_running(self):
        self.assertEqual(
            wd.decide_watchdog_action(
                running=True, manual_flag=False, resume_times=[], now=100.0, max_resumes=5, window_s=1800.0
            ),
            "running",
        )

    def test_manual_stop_wins_over_everything(self):
        self.assertEqual(
            wd.decide_watchdog_action(
                running=False, manual_flag=True, resume_times=[], now=100.0, max_resumes=5, window_s=1800.0
            ),
            "manual_stop",
        )
        # Even with the fuse exhausted, a manual stop is respected.
        self.assertEqual(
            wd.decide_watchdog_action(
                running=False, manual_flag=True, resume_times=[100.0] * 5, now=100.0, max_resumes=5, window_s=1800.0
            ),
            "manual_stop",
        )

    def test_auto_stop_under_limit_resumes(self):
        self.assertEqual(
            wd.decide_watchdog_action(
                running=False, manual_flag=False, resume_times=[50.0, 80.0], now=100.0, max_resumes=5, window_s=1800.0
            ),
            "resume",
        )

    def test_fuse_blocks_resumes_inside_window(self):
        resume_times = [10.0, 20.0, 30.0, 40.0, 50.0]
        self.assertEqual(
            wd.decide_watchdog_action(
                running=False, manual_flag=False, resume_times=resume_times, now=100.0, max_resumes=5, window_s=1800.0
            ),
            "limit_reached",
        )

    def test_window_slide_reallows_resumes(self):
        resume_times = [0.0, 100.0, 200.0, 300.0, 400.0]
        # now=2000 -> cutoff 200: only 3 resumes inside the 30min (1800s) window
        self.assertEqual(
            wd.decide_watchdog_action(
                running=False, manual_flag=False, resume_times=resume_times, now=2000.0, max_resumes=5, window_s=1800.0
            ),
            "resume",
        )
        # now=1900 -> cutoff 100: 4 recent resumes, still under the fuse
        self.assertEqual(
            wd.decide_watchdog_action(
                running=False, manual_flag=False, resume_times=resume_times, now=1900.0, max_resumes=5, window_s=1800.0
            ),
            "resume",
        )
        # now=1600 -> all 5 resumes inside the window -> fuse trips
        self.assertEqual(
            wd.decide_watchdog_action(
                running=False, manual_flag=False, resume_times=resume_times, now=1600.0, max_resumes=5, window_s=1800.0
            ),
            "limit_reached",
        )

    def test_future_resume_times_are_ignored(self):
        self.assertEqual(
            wd.decide_watchdog_action(
                running=False, manual_flag=False, resume_times=[150.0], now=100.0, max_resumes=5, window_s=1800.0
            ),
            "resume",
        )

    def test_episode_key_identity(self):
        self.assertEqual(wd.episode_key(None), "none")
        self.assertEqual(wd.episode_key({"timestamp": "t1", "reason": "x"}), "t1")
        self.assertEqual(wd.episode_key({"reason": "r"}), "r")
        self.assertEqual(wd.episode_key({}), "unknown")


class TestWatchdogRunLoop(unittest.TestCase):
    def _make_args(self, **overrides):
        defaults = dict(
            interval_s=10.0,
            max_resumes=5,
            window_min=30.0,
            resume_max_steps=400,
            resume_max_minutes=40.0,
        )
        defaults.update(overrides)
        return types.SimpleNamespace(**defaults)

    def _run_two_iterations(self, args, *, lister, stop_file, log_file, manual_flag, notify_file, pid_file, client, ensure_hud_fn=None):
        calls = {"n": 0}

        def sleep_fn(_s):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise KeyboardInterrupt

        if ensure_hud_fn is None:
            ensure_hud_fn = lambda: {"ok": True, "skipped": "stub"}  # noqa: E731

        with mock.patch.object(ctl, "start_auto_story", return_value={"ok": True, "pid": 9999}) as start_mock:
            wd.run_watchdog(
                args,
                process_lister=lister,
                sleep_fn=sleep_fn,
                now_fn=lambda: 1000.0,
                client=client,
                stop_file=stop_file,
                log_file=log_file,
                manual_flag_file=manual_flag,
                pid_file=pid_file,
                notify_file=notify_file,
                ensure_hud_fn=ensure_hud_fn,
            )
        return start_mock

    def _read_log(self, log_file):
        return [json.loads(line) for line in pathlib.Path(log_file).read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_auto_stop_detected_then_resumed_and_notified(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            stop_file = root / "last_stop.json"
            stop_file.write_text(
                json.dumps({"timestamp": "2027-01-02T18:00:00+08:00", "reason": "exception:PCBridgeError:empty/black/flat capture", "ok": False, "steps_run": 37}),
                encoding="utf-8",
            )
            log_file = root / "pc_auto_story.log"
            manual_flag = root / "manual_stop.flag"
            pid_file = root / "story_watchdog.pid"

            client = mock.MagicMock()
            client.note.return_value = {"ok": True}

            lister = mock.MagicMock(side_effect=[[{"pid": 1, "name": "python.exe", "cmdline": "python pc_auto_story.py"}], []])
            start_mock = self._run_two_iterations(
                self._make_args(),
                lister=lister,
                stop_file=stop_file,
                log_file=log_file,
                manual_flag=manual_flag,
                notify_file=root / "agent_notify.json",
                pid_file=pid_file,
                client=client,
            )

            events = [e.get("event") for e in self._read_log(log_file)]
            self.assertEqual(events, ["auto_stop_detected", "auto_resume"])
            detected = self._read_log(log_file)[0]
            self.assertEqual(detected["kind"], "watchdog")
            self.assertIn("PCBridgeError", detected["reason"])
            self.assertEqual(detected["steps_run"], 37)
            resumed = self._read_log(log_file)[1]
            self.assertEqual(resumed["resume_count"], 1)
            self.assertTrue(resumed["ok"])

            client.note.assert_called_once()
            note_kwargs = client.note.call_args.kwargs
            self.assertEqual(client.note.call_args.args[0], "auto_story stopped")
            self.assertIn("PCBridgeError", note_kwargs.get("reason", ""))

            notify = json.loads((root / "agent_notify.json").read_text(encoding="utf-8"))
            self.assertEqual(notify["caller"], "hsr-agent/story_watchdog")
            self.assertEqual(notify["decision"], "auto_story stopped")
            self.assertTrue(notify["note_ok"])

            # resume used the watchdog resume budget parameters
            self.assertEqual(start_mock.call_args.kwargs.get("max_steps"), 400)
            self.assertEqual(start_mock.call_args.kwargs.get("max_minutes"), 40.0)
            self.assertFalse(start_mock.call_args.kwargs.get("start_hud"))
            self.assertFalse(start_mock.call_args.kwargs.get("start_watchdog"))

            # pid file written for the HUD / story_ctl status
            pid_meta = json.loads(pid_file.read_text(encoding="utf-8"))
            self.assertTrue(pid_meta["ok"])
            self.assertTrue(pid_meta["pid"])

    def test_manual_stop_logs_and_clears_flag_without_resume(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            log_file = root / "pc_auto_story.log"
            manual_flag = root / "manual_stop.flag"
            manual_flag.write_text(json.dumps({"timestamp": "t", "source": "story_ctl"}), encoding="utf-8")

            client = mock.MagicMock()
            lister = mock.MagicMock(side_effect=[[], []])
            self._run_two_iterations(
                self._make_args(),
                lister=lister,
                stop_file=root / "last_stop.json",
                log_file=log_file,
                manual_flag=manual_flag,
                notify_file=root / "agent_notify.json",
                pid_file=root / "story_watchdog.pid",
                client=client,
            )

            events = [e.get("event") for e in self._read_log(log_file)]
            self.assertEqual(events, ["manual_stop"])
            self.assertFalse(manual_flag.exists(), "watchdog must clear the manual-stop marker")
            client.note.assert_not_called()

    def test_episode_logged_once_until_new_stop(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            stop_file = root / "last_stop.json"
            stop_file.write_text(json.dumps({"timestamp": "t1", "reason": "stall-limit", "ok": False, "steps_run": 5}), encoding="utf-8")
            log_file = root / "pc_auto_story.log"

            client = mock.MagicMock()
            # Iteration 1 and 2 both see the same stopped episode; iteration 3 sees running.
            lister = mock.MagicMock(side_effect=[[], [], [{"pid": 2, "name": "python.exe", "cmdline": "python pc_auto_story.py"}]])
            calls = {"n": 0}

            def sleep_fn(_s):
                calls["n"] += 1
                if calls["n"] >= 3:
                    raise KeyboardInterrupt

            with mock.patch.object(ctl, "start_auto_story", return_value={"ok": True, "pid": 1}):
                wd.run_watchdog(
                    self._make_args(),
                    process_lister=lister,
                    sleep_fn=sleep_fn,
                    now_fn=lambda: 1000.0,
                    client=client,
                    stop_file=stop_file,
                    log_file=log_file,
                    manual_flag_file=root / "manual_stop.flag",
                    pid_file=root / "story_watchdog.pid",
                    ensure_hud_fn=lambda: {"ok": True, "skipped": "stub"},
                )

            events = [e.get("event") for e in self._read_log(log_file)]
            self.assertEqual(events, ["auto_stop_detected", "auto_resume"])
            client.note.assert_called_once()


class TestWatchdogSendNote(unittest.TestCase):
    def test_send_agent_note_writes_notify_file_even_when_rpc_fails(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            client = mock.MagicMock()
            client.note.side_effect = RuntimeError("bridge down")
            payload = wd.send_agent_note(
                client,
                decision="auto_story stopped",
                reason="exception:PCBridgeError",
                extra={"steps_run": 3},
                notify_file=root / "agent_notify.json",
            )
            self.assertFalse(payload["note_ok"])
            self.assertIn("bridge down", payload["note_error"])
            data = json.loads((root / "agent_notify.json").read_text(encoding="utf-8"))
            self.assertEqual(data["caller"], "hsr-agent/story_watchdog")
            self.assertEqual(data["decision"], "auto_story stopped")
            self.assertEqual(data["extra"]["steps_run"], 3)


class TestWatchdogHudEnsure(unittest.TestCase):
    def test_auto_resume_ensures_hud_and_logs_result(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            stop_file = root / "last_stop.json"
            stop_file.write_text(json.dumps({"timestamp": "t2", "reason": "stall", "ok": False}), encoding="utf-8")
            log_file = root / "pc_auto_story.log"
            client = mock.MagicMock()
            lister = mock.MagicMock(side_effect=[[], []])
            ensure_calls: list[list[str]] = []

            def fake_ensure(**kwargs):
                ensure_calls.append(kwargs)
                return {"ok": True, "spawn_method": "schtasks", "channel": "schtasks"}

            calls = {"n": 0}

            def sleep_fn(_s):
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise KeyboardInterrupt

            args = types.SimpleNamespace(
                interval_s=10.0, max_resumes=5, window_min=30.0, resume_max_steps=400, resume_max_minutes=40.0
            )
            with mock.patch.object(ctl, "start_auto_story", return_value={"ok": True, "pid": 7}):
                wd.run_watchdog(
                    args,
                    process_lister=lister,
                    sleep_fn=sleep_fn,
                    now_fn=lambda: 1000.0,
                    client=client,
                    stop_file=stop_file,
                    log_file=log_file,
                    manual_flag_file=root / "manual_stop.flag",
                    pid_file=root / "story_watchdog.pid",
                    notify_file=root / "agent_notify.json",
                    ensure_hud_fn=fake_ensure,
                )

            self.assertEqual(len(ensure_calls), 1)
            entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            resume_entry = next(e for e in entries if e.get("event") == "auto_resume")
            self.assertTrue(resume_entry["hud"]["ok"])
            self.assertEqual(resume_entry["hud"]["spawn_method"], "schtasks")

    def test_ensure_hud_failure_does_not_break_watchdog(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            stop_file = root / "last_stop.json"
            stop_file.write_text(json.dumps({"timestamp": "t3", "reason": "boom", "ok": False}), encoding="utf-8")
            log_file = root / "pc_auto_story.log"
            client = mock.MagicMock()
            lister = mock.MagicMock(side_effect=[[], []])

            def bad_ensure(**kwargs):
                raise RuntimeError("hud spawn failed")

            calls = {"n": 0}

            def sleep_fn(_s):
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise KeyboardInterrupt

            args = types.SimpleNamespace(
                interval_s=10.0, max_resumes=5, window_min=30.0, resume_max_steps=400, resume_max_minutes=40.0
            )
            with mock.patch.object(ctl, "start_auto_story", return_value={"ok": True, "pid": 7}):
                wd.run_watchdog(
                    args,
                    process_lister=lister,
                    sleep_fn=sleep_fn,
                    now_fn=lambda: 1000.0,
                    client=client,
                    stop_file=stop_file,
                    log_file=log_file,
                    manual_flag_file=root / "manual_stop.flag",
                    pid_file=root / "story_watchdog.pid",
                    notify_file=root / "agent_notify.json",
                    ensure_hud_fn=bad_ensure,
                )

            entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            resume_entry = next(e for e in entries if e.get("event") == "auto_resume")
            self.assertFalse(resume_entry["hud"]["ok"])
            self.assertIn("hud spawn failed", resume_entry["hud"]["error"])


if __name__ == "__main__":
    unittest.main()
