"""Offline unit tests for scripts/tools/story_ctl.py."""
from __future__ import annotations

import io
import json
import pathlib
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock

from PIL import Image

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
TOOLS_DIR = SCRIPTS_DIR / "tools"
for _p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import story_ctl as ctl  # noqa: E402
from backends import pc_bridge as pcb  # noqa: E402


class TestStoryCtlStatus(unittest.TestCase):
    def test_status_aggregates_bridge_auto_story_last_stop_and_audit(self):
        fake_client = mock.MagicMock()
        fake_client.host = "127.0.0.1"
        fake_client.port = 27191
        fake_client.status.return_value = {
            "ok": True,
            "backend": "pc_win32",
            "input_enabled": True,
            "target": {"pid": 4321},
            "details": {"width": 1920, "height": 1080, "cursor": [960, 540]},
        }

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            stop_file = root / "last_stop.json"
            stop_payload = {"ok": False, "reason": "stall-limit", "steps_run": 42}
            stop_file.write_text(json.dumps(stop_payload), encoding="utf-8")

            audit_dir = root / "audit"
            audit_dir.mkdir()
            jsonl = audit_dir / "activity.jsonl"
            # Gaps: 2s, 10s, 4s, 6s, 20s -> median=6.0, max=20.0
            epochs = [1000, 1002, 1012, 1016, 1022, 1042]
            lines = [
                json.dumps(
                    {
                        "ts": f"2027-01-02T16:00:{i:02d}.000+08:00",
                        "epoch_ms": ep * 1000,
                        "component": "pc_bridge",
                        "event": "cmd",
                        "caller": "rpc",
                        "summary": f"step {i}",
                    }
                )
                for i, ep in enumerate(epochs)
            ]
            jsonl.write_text("\n".join(lines) + "\n", encoding="utf-8")

            procs = [{"pid": 9999, "name": "python.exe", "started_at": "2027-01-02T15:59:00+00:00", "cmdline": "python pc_auto_story.py"}]
            st = ctl.collect_status(
                client=fake_client,
                audit_dir=audit_dir,
                stop_file=stop_file,
                process_lister=lambda: procs,
                now_s=1052.0,
            )

        self.assertTrue(st["bridge"]["ok"])
        self.assertTrue(st["bridge"]["input_enabled"])
        self.assertEqual(st["bridge"]["resolution"], [1920, 1080])
        self.assertEqual(st["bridge"]["pid"], 4321)
        self.assertEqual(st["bridge"]["cursor"], [960, 540])
        self.assertTrue(st["auto_story"]["running"])
        self.assertEqual(st["auto_story"]["pid"], 9999)
        self.assertEqual(st["last_stop"], stop_payload)
        self.assertEqual(len(st["audit"]["recent"]), 5)
        self.assertEqual(st["audit"]["max_gap_s"], 20.0)
        self.assertEqual(st["audit"]["median_gap_s"], 6.0)
        self.assertEqual(st["audit"]["idle_s"], 10.0)
        fake_client.capture_pil_image.assert_not_called()

    def test_status_degrades_gracefully_when_missing_or_offline(self):
        fake_client = mock.MagicMock()
        fake_client.host = "127.0.0.1"
        fake_client.port = 27191
        fake_client.status.side_effect = pcb.PCBridgeError("refused")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            st = ctl.collect_status(
                client=fake_client,
                audit_dir=root / "nonexistent_audit",
                stop_file=root / "missing_stop.json",
                process_lister=lambda: None,
            )

        self.assertFalse(st["bridge"]["ok"])
        self.assertIsNone(st["bridge"]["input_enabled"])
        self.assertIsNone(st["auto_story"])
        self.assertIsNone(st["last_stop"])
        self.assertIsNone(st["audit"])


class TestStoryCtlSheet(unittest.TestCase):
    def test_offline_sheet_stitches_four_images_to_960x540(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            colors = [(20, 30, 40), (20, 30, 40), (220, 60, 40), (40, 200, 120)]
            paths = []
            for i, col in enumerate(colors):
                p = root / f"f{i}.png"
                Image.new("RGB", (1920, 1080), color=col).save(p)
                paths.append(str(p))

            out_path = root / "watchdog_sheet.jpg"
            res = ctl.build_offline_sheet(paths, out_path=out_path)
            self.assertTrue(res["ok"])
            self.assertEqual(res["mode"], "offline")
            self.assertEqual(res["size"], [960, 540])
            self.assertEqual(res["frame_count"], 4)
            self.assertEqual(res["verdict"], "moving")
            self.assertFalse(res["stalled"])
            self.assertIsNone(res["frames"][0]["delta"])
            self.assertAlmostEqual(res["frames"][1]["delta"], 0.0, delta=0.5)
            self.assertGreater(res["frames"][2]["delta"], 50.0)
            self.assertTrue(out_path.is_file())
            with Image.open(out_path) as sheet:
                self.assertEqual(sheet.size, (960, 540))

    def test_offline_sheet_static_verdict(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            paths = []
            for i in range(4):
                p = root / f"s{i}.jpg"
                Image.new("RGB", (1280, 720), color=(80, 80, 80)).save(p)
                paths.append(str(p))
            out_path = root / "static.jpg"
            res = ctl.build_offline_sheet(paths, out_path=out_path)
            self.assertEqual(res["verdict"], "static")
            self.assertTrue(res["stalled"])
            self.assertEqual(res["size"], [960, 540])

    def test_sheet_cli_outputs_compact_json_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            p1 = root / "a.png"
            p2 = root / "b.png"
            Image.new("RGB", (640, 360), color=(10, 10, 10)).save(p1)
            Image.new("RGB", (640, 360), color=(100, 100, 100)).save(p2)
            out_path = root / "sheet.jpg"
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = ctl.main(["sheet", "--images", str(p1), str(p2), "--out", str(out_path)])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue().strip())
            self.assertEqual(data["size"], [960, 540])
            self.assertEqual(data["frame_count"], 2)


class TestStoryCtlWatch(unittest.TestCase):
    def _healthy_status(self) -> dict:
        return {
            "bridge": {"ok": True, "input_enabled": True, "resolution": [1920, 1080], "pid": 100},
            "auto_story": {"running": True, "pid": 200},
            "last_stop": None,
            "audit": {"max_gap_s": 2.0, "median_gap_s": 0.5, "idle_s": 1.0},
        }

    def test_watch_triggers_on_auto_story_exit(self):
        exited = self._healthy_status()
        exited["auto_story"] = {"running": False, "pid": None}
        exited["last_stop"] = {"ok": False, "reason": "stall-limit"}
        seq = [self._healthy_status(), exited]
        it = iter(seq)
        t = [0.0]
        rc, payload = ctl.watch_loop(
            interval_s=1.0,
            stall_warn_s=90.0,
            max_minutes=30.0,
            save_sheet=False,
            status_fn=lambda: next(it),
            sleep_fn=lambda dt: t.__setitem__(0, t[0] + dt),
            monotonic_fn=lambda: t[0],
        )
        self.assertEqual(rc, 1)
        self.assertEqual(payload["event"], "auto_story_exited")
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["status"]["last_stop"]["reason"], "stall-limit")
        self.assertEqual(payload["checks"], 2)

    def test_watch_triggers_on_bridge_disconnect_and_input_disabled(self):
        disc = self._healthy_status()
        disc["bridge"] = {"ok": False, "error": "connection refused", "input_enabled": None}
        rc, payload = ctl.watch_loop(
            save_sheet=True,
            status_fn=lambda: disc,
            sheet_fn=mock.MagicMock(side_effect=AssertionError("must not snap offline")),
            monotonic_fn=lambda: 0.0,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(payload["event"], "bridge_disconnected")

        ro = self._healthy_status()
        ro["bridge"]["input_enabled"] = False
        sheet_mock = mock.MagicMock(return_value={"ok": True, "path": "sheet.jpg"})
        rc2, payload2 = ctl.watch_loop(
            save_sheet=True,
            status_fn=lambda: ro,
            sheet_fn=sheet_mock,
            monotonic_fn=lambda: 0.0,
        )
        self.assertEqual(rc2, 1)
        self.assertEqual(payload2["event"], "bridge_input_disabled")
        sheet_mock.assert_called_once()
        self.assertEqual(payload2["sheet"]["path"], "sheet.jpg")

    def test_watch_triggers_on_audit_stall_and_max_minutes(self):
        stalled = self._healthy_status()
        stalled["audit"] = {"max_gap_s": 120.5, "median_gap_s": 1.0, "idle_s": 5.0}
        rc, payload = ctl.watch_loop(
            stall_warn_s=90.0,
            save_sheet=False,
            status_fn=lambda: stalled,
            monotonic_fn=lambda: 0.0,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(payload["event"], "audit_stall")

        t = [0.0]
        rc2, payload2 = ctl.watch_loop(
            interval_s=10.0,
            stall_warn_s=90.0,
            max_minutes=0.25,  # 15s
            save_sheet=False,
            status_fn=self._healthy_status,
            sleep_fn=lambda dt: t.__setitem__(0, t[0] + dt),
            monotonic_fn=lambda: t[0],
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(payload2["event"], "max_minutes")
        self.assertTrue(payload2["ok"])


class TestStoryCtlLifecycleAndNeutral(unittest.TestCase):
    def test_neutral_success_and_error(self):
        ok_cli = mock.MagicMock()
        ok_cli.neutral.return_value = {"ok": True, "held": []}
        res = ctl.send_neutral(client=ok_cli)
        self.assertTrue(res["ok"])
        ok_cli.neutral.assert_called_once()

        err_cli = mock.MagicMock()
        err_cli.neutral.side_effect = pcb.PCBridgeError("offline")
        res2 = ctl.send_neutral(client=err_cli)
        self.assertFalse(res2["ok"])
        self.assertIn("offline", res2["error"])

    def test_start_rejects_duplicate_and_disabled_input(self):
        fake = mock.MagicMock()
        fake.host = "127.0.0.1"
        fake.port = 27191
        fake.status.return_value = {
            "ok": True,
            "input_enabled": False,
            "target": {"pid": 1},
            "details": {"width": 1920, "height": 1080},
        }
        res_ro = ctl.start_auto_story(client=fake, process_lister=lambda: [], popen_fn=mock.MagicMock())
        self.assertFalse(res_ro["ok"])
        self.assertIn("input_enabled", res_ro["error"])

        fake.status.return_value["input_enabled"] = True
        popen = mock.MagicMock()
        res_dup = ctl.start_auto_story(
            client=fake,
            process_lister=lambda: [{"pid": 888, "name": "python.exe", "cmdline": "python pc_auto_story.py"}],
            popen_fn=popen,
        )
        self.assertFalse(res_dup["ok"])
        self.assertIn("already running", res_dup["error"])
        popen.assert_not_called()

    def test_stop_never_targets_game_processes(self):
        self.assertFalse(ctl._is_auto_story_cmdline(r"D:\Games\StarRail.exe pc_auto_story.py", "StarRail.exe"))
        self.assertFalse(ctl._is_auto_story_cmdline(r"D:\Lumine2\Stelle.exe pc_auto_story.py", "Stelle.exe"))
        self.assertFalse(ctl._is_auto_story_cmdline("python scripts/tools/story_ctl.py status", "python.exe"))
        self.assertTrue(ctl._is_auto_story_cmdline(r"D:\hsr-agent\.venv\Scripts\python.exe scripts\tools\pc_auto_story.py", "python.exe"))
        self.assertTrue(ctl._is_tool_cmdline(r"python.exe scripts\tools\story_watchdog.py --interval-s 10", "python.exe", "story_watchdog.py"))
        self.assertTrue(ctl._is_tool_cmdline(r"python.exe scripts\tools\story_hud.py", "python.exe", "story_hud.py"))
        self.assertFalse(ctl._is_tool_cmdline("python.exe scripts\\tools\\story_hud.py", "python.exe", "pc_auto_story.py"))

        fake_cli = mock.MagicMock()
        fake_cli.neutral.return_value = {"ok": True}
        stopper = mock.MagicMock(return_value=True)
        procs = [
            {"pid": 555, "name": "StarRail.exe", "cmdline": "StarRail.exe pc_auto_story.py"},
            {"pid": 666, "name": "python.exe", "cmdline": "python.exe scripts/tools/pc_auto_story.py"},
        ]
        with tempfile.TemporaryDirectory() as td:
            res = ctl.stop_auto_story(
                client=fake_cli,
                pid_file=pathlib.Path(td) / "story_ctl.pid",
                process_lister=lambda: procs,
                hud_process_lister=lambda: [],
                watchdog_process_lister=lambda: [],
                stopper_fn=stopper,
                manual_flag_file=pathlib.Path(td) / "manual_stop.flag",
                state_file=pathlib.Path(td) / "story_state.json",
                schtasks_cleanup_fn=lambda: {"ok": True, "skipped": "stub"},
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["stopped_pids"], [666])
        stopper.assert_called_once_with(666, 5.0)
        fake_cli.neutral.assert_called_once()

    def test_stop_writes_manual_flag_state_and_stops_hud_watchdog(self):
        fake_cli = mock.MagicMock()
        fake_cli.neutral.return_value = {"ok": True}
        stopped: list[int] = []
        stopper = mock.MagicMock(side_effect=lambda pid, t: stopped.append(pid) or True)
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            res = ctl.stop_auto_story(
                client=fake_cli,
                pid_file=root / "story_ctl.pid",
                process_lister=lambda: [{"pid": 111, "name": "python.exe", "cmdline": "python pc_auto_story.py"}],
                hud_process_lister=lambda: [{"pid": 222, "name": "python.exe", "cmdline": "python story_hud.py"}],
                watchdog_process_lister=lambda: [{"pid": 333, "name": "python.exe", "cmdline": "python story_watchdog.py"}],
                stopper_fn=stopper,
                manual_flag_file=root / "manual_stop.flag",
                state_file=root / "story_state.json",
                schtasks_cleanup_fn=lambda: {"ok": True, "skipped": "stub"},
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["stopped_pids"], [111, 333, 222])
            self.assertEqual(res["stopped_watchdog_pids"], [333])
            self.assertEqual(res["stopped_hud_pids"], [222])
            self.assertTrue((root / "manual_stop.flag").is_file())
            state = json.loads((root / "story_state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["state"], "stopped")
            self.assertEqual(state["action"], "manual_stop")
            self.assertEqual(state["source"], "story_ctl.stop")

    def test_start_clears_manual_flag_and_spawns_hud_watchdog(self):
        fake = mock.MagicMock()
        fake.host = "127.0.0.1"
        fake.port = 27191
        fake.status.return_value = {
            "ok": True,
            "input_enabled": True,
            "target": {"pid": 1},
            "details": {"width": 1920, "height": 1080},
        }
        proc = mock.MagicMock()
        proc.pid = 4242
        popen = mock.MagicMock(return_value=proc)
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            flag = root / "manual_stop.flag"
            flag.write_text(json.dumps({"timestamp": "t", "source": "test"}), encoding="utf-8")
            with mock.patch.object(ctl.os, "name", "nt"):
                res = ctl.start_auto_story(
                    client=fake,
                    pid_file=root / "story_ctl.pid",
                    log_file=root / "pc_auto_story.log",
                    process_lister=lambda: [],
                    hud_process_lister=lambda: [],
                    watchdog_process_lister=lambda: [],
                    popen_fn=popen,
                    manual_flag_file=flag,
                    state_file=root / "story_state.json",
                    watchdog_pid_file=root / "story_watchdog.pid",
                    watchdog_log_file=root / "story_watchdog.log",
                    hud_log_file=root / "story_hud.log",
                    hud_spawn_channel="popen",
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["pid"], 4242)
            self.assertTrue(res["hud"]["ok"])
            self.assertEqual(res["hud_pid"], 4242)
            self.assertTrue(res["watchdog"]["ok"])
            self.assertEqual(res["watchdog_pid"], 4242)
            self.assertFalse(flag.exists(), "stale manual-stop flag must be cleared on start")
            state = json.loads((root / "story_state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["state"], "running")
            self.assertEqual(state["source"], "story_ctl.start")
            self.assertEqual(res["watchdog"]["pid_file"], str(root / "story_watchdog.pid"))
            self.assertTrue((root / "story_watchdog.pid").is_file())
            # main + hud + watchdog spawns
            self.assertEqual(popen.call_count, 3)

    def test_watchdog_process_lifecycle(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            pid_file = root / "story_watchdog.pid"
            proc = mock.MagicMock()
            proc.pid = 777
            popen = mock.MagicMock(return_value=proc)
            res = ctl.start_watchdog_process(
                pid_file=pid_file,
                log_file=root / "story_watchdog.log",
                process_lister=lambda: [],
                popen_fn=popen,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["pid"], 777)
            self.assertTrue(pid_file.is_file())
            cmd = popen.call_args.args[0]
            self.assertTrue(str(cmd[1]).endswith("story_watchdog.py"))
            self.assertIn("--max-resumes", cmd)
            self.assertIn("400", cmd)

            # Already running (pid file alive) -> no second spawn
            with mock.patch.object(ctl, "_pid_alive", return_value=True):
                res2 = ctl.start_watchdog_process(
                    pid_file=pid_file,
                    log_file=root / "story_watchdog.log",
                    process_lister=lambda: [],
                    popen_fn=popen,
                )
            self.assertTrue(res2["already_running"])
            self.assertEqual(popen.call_count, 1)

            # Stop via process list
            res3 = ctl.stop_watchdog_process(
                pid_file=pid_file,
                process_lister=lambda: [{"pid": 777, "name": "python.exe", "cmdline": "python story_watchdog.py"}],
                stopper_fn=mock.MagicMock(return_value=True),
            )
            self.assertTrue(res3["ok"])
            self.assertEqual(res3["stopped_pids"], [777])
            self.assertFalse(pid_file.exists())

    def test_summarize_watchdog_reports_state_and_manual_flag(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            pid_file = root / "story_watchdog.pid"
            flag = root / "manual_stop.flag"

            summary = ctl.summarize_watchdog(
                pid_file=pid_file,
                process_lister=lambda: None,
                manual_flag_file=flag,
            )
            self.assertFalse(summary["running"])
            self.assertIsNone(summary["pid"])
            self.assertFalse(summary["manual_stop"])

            pid_file.write_text(json.dumps({"pid": 321, "started_at": "2027-01-02T10:00:00+08:00"}), encoding="utf-8")
            with mock.patch.object(ctl, "_pid_alive", return_value=True):
                summary2 = ctl.summarize_watchdog(
                    pid_file=pid_file,
                    process_lister=lambda: None,
                    manual_flag_file=flag,
                )
            self.assertTrue(summary2["running"])
            self.assertEqual(summary2["pid"], 321)
            self.assertEqual(summary2["started_at"], "2027-01-02T10:00:00+08:00")

            flag.write_text(json.dumps({"timestamp": "t", "source": "test"}), encoding="utf-8")
            summary3 = ctl.summarize_watchdog(
                pid_file=pid_file,
                process_lister=lambda: [],
                manual_flag_file=flag,
            )
            self.assertFalse(summary3["running"])
            self.assertTrue(summary3["manual_stop"])


    def test_start_uses_breakaway_and_falls_back_to_wmi_on_oserror(self):
        fake = mock.MagicMock()
        fake.host = "127.0.0.1"
        fake.port = 27191
        fake.status.return_value = {
            "ok": True,
            "input_enabled": True,
            "target": {"pid": 15224},
            "details": {"width": 1920, "height": 1080},
        }
        proc = mock.MagicMock()
        proc.pid = 43210
        popen_ok = mock.MagicMock(return_value=proc)
        with tempfile.TemporaryDirectory() as td:
            pid_file = pathlib.Path(td) / "story_ctl.pid"
            log_file = pathlib.Path(td) / "pc_auto_story.log"
            aux = pathlib.Path(td) / "aux"
            with mock.patch.object(ctl.os, "name", "nt"):
                res = ctl.start_auto_story(
                    client=fake,
                    pid_file=pid_file,
                    log_file=log_file,
                    process_lister=lambda: [],
                    popen_fn=popen_ok,
                    start_hud=False,
                    start_watchdog=False,
                    manual_flag_file=aux / "manual_stop.flag",
                    state_file=aux / "story_state.json",
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["pid"], 43210)
            self.assertEqual(res["spawn_method"], "popen_breakaway")
            flags = popen_ok.call_args.kwargs.get("creationflags", 0)
            self.assertTrue(flags & 0x01000000)

            popen_fail = mock.MagicMock(side_effect=PermissionError("job forbids breakaway"))
            with (
                mock.patch.object(ctl.os, "name", "nt"),
                mock.patch.object(ctl, "_spawn_detached_via_wmi", return_value=54321) as wmi_mock,
            ):
                res_wmi = ctl.start_auto_story(
                    client=fake,
                    pid_file=pid_file,
                    log_file=log_file,
                    process_lister=lambda: [],
                    popen_fn=popen_fail,
                    start_hud=False,
                    start_watchdog=False,
                    manual_flag_file=aux / "manual_stop.flag",
                    state_file=aux / "story_state.json",
                )
            self.assertTrue(res_wmi["ok"])
            self.assertEqual(res_wmi["pid"], 54321)
            self.assertEqual(res_wmi["spawn_method"], "wmi_create")
            wmi_mock.assert_called_once()


class TestHudSpawnChannel(unittest.TestCase):
    def test_non_interactive_sessions_prefer_schtasks(self):
        # SSH / services sit in session 0; RDP sub-desktops differ from console too.
        self.assertEqual(ctl.decide_hud_spawn_channel(os_name="nt", session_id=0, console_session_id=1), "schtasks")
        self.assertEqual(ctl.decide_hud_spawn_channel(os_name="nt", session_id=4, console_session_id=1), "schtasks")

    def test_interactive_console_session_uses_popen(self):
        self.assertEqual(ctl.decide_hud_spawn_channel(os_name="nt", session_id=1, console_session_id=1), "popen")

    def test_unknown_sessions_fail_safe_to_schtasks(self):
        self.assertEqual(ctl.decide_hud_spawn_channel(os_name="nt", session_id=None, console_session_id=1), "schtasks")
        self.assertEqual(ctl.decide_hud_spawn_channel(os_name="nt", session_id=1, console_session_id=None), "schtasks")
        self.assertEqual(ctl.decide_hud_spawn_channel(os_name="nt", session_id=None, console_session_id=None), "schtasks")

    def test_non_windows_uses_popen(self):
        self.assertEqual(ctl.decide_hud_spawn_channel(os_name="Linux", session_id=0, console_session_id=None), "popen")

    def test_auto_helpers_return_sensible_values_on_this_host(self):
        sid = ctl.current_session_id()
        csid = ctl.console_session_id()
        if ctl.os.name != "nt":
            self.assertIsNone(sid)
            self.assertIsNone(csid)
        else:
            self.assertIsInstance(sid, int)
            self.assertIsInstance(csid, int)


class TestHudSchtasksSpawn(unittest.TestCase):
    def test_spawn_hud_via_schtasks_creates_and_runs(self):
        calls: list[list[str]] = []

        def run_fn(argv, **kwargs):
            calls.append(list(argv))
            return mock.MagicMock(returncode=0, stdout="", stderr="")

        res = ctl.spawn_hud_via_schtasks(["python.exe", "story_hud.py"], run_fn=run_fn)
        self.assertTrue(res["ok"])
        self.assertEqual(res["spawn_method"], "schtasks")
        self.assertEqual(len(calls), 2)
        create_args = calls[0]
        self.assertEqual(create_args[0], "schtasks")
        self.assertEqual(create_args[1], "/Create")
        self.assertIn("/IT", create_args)
        self.assertIn("/ST", create_args)
        self.assertEqual(calls[1], ["schtasks", "/Run", "/TN", "StoryHUD"])
        tr_value = create_args[create_args.index("/TR") + 1]
        self.assertEqual(tr_value, '"python.exe" story_hud.py')

    def test_spawn_hud_via_schtasks_reports_run_failure(self):
        def run_fn(argv, **kwargs):
            rc = 2 if argv[1] == "/Run" else 0
            return mock.MagicMock(returncode=rc, stdout="", stderr="task gone")

        res = ctl.spawn_hud_via_schtasks(["python.exe", "story_hud.py"], run_fn=run_fn)
        self.assertFalse(res["ok"])
        self.assertEqual(res["run_rc"], 2)

    def test_cleanup_hud_schtasks_skips_when_task_missing(self):
        calls: list[list[str]] = []

        def run_fn(argv, **kwargs):
            calls.append(list(argv))
            return mock.MagicMock(returncode=1, stdout="", stderr="ERROR: The system cannot find the file")

        res = ctl.cleanup_hud_schtasks(run_fn=run_fn)
        self.assertTrue(res["ok"])
        self.assertEqual(res["skipped"], "task-not-found")
        self.assertEqual(len(calls), 1)

    def test_cleanup_hud_schtasks_ends_and_deletes_when_present(self):
        calls: list[list[str]] = []

        def run_fn(argv, **kwargs):
            calls.append(list(argv))
            return mock.MagicMock(returncode=0, stdout="", stderr="")

        res = ctl.cleanup_hud_schtasks(run_fn=run_fn)
        self.assertTrue(res["ok"])
        self.assertEqual(["schtasks", "/End", "/TN", "StoryHUD"], calls[1])
        self.assertEqual(["schtasks", "/Delete", "/TN", "StoryHUD", "/F"], calls[2])


class TestEnsureHudRunning(unittest.TestCase):
    def test_no_spawn_when_hud_already_running(self):
        spawned: list[list[str]] = []
        res = ctl.ensure_hud_running(
            hud_process_lister=lambda: [{"pid": 42, "name": "python.exe", "cmdline": "python story_hud.py"}],
            popen_fn=mock.MagicMock(),
            schtasks_fn=lambda cmd: spawned.append(cmd) or {"ok": True},
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["already_running"])
        self.assertEqual(res["pid"], 42)
        self.assertEqual(spawned, [])

    def test_empty_list_triggers_schtasks_channel(self):
        res = ctl.ensure_hud_running(
            hud_process_lister=lambda: [],
            channel="schtasks",
            schtasks_fn=lambda cmd: {"ok": True, "spawn_method": "schtasks"},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["channel"], "schtasks")
        self.assertEqual(res["spawn_method"], "schtasks")

    def test_schtasks_error_is_contained(self):
        def bad_schtasks(cmd):
            raise RuntimeError("schtasks blew up")

        res = ctl.ensure_hud_running(
            hud_process_lister=lambda: [],
            channel="schtasks",
            schtasks_fn=bad_schtasks,
        )
        self.assertFalse(res["ok"])
        self.assertIn("schtasks blew up", res["error"])

    def test_explicit_popen_channel_uses_popen_fn(self):
        with tempfile.TemporaryDirectory() as td:
            proc = mock.MagicMock()
            proc.pid = 31337
            popen = mock.MagicMock(return_value=proc)
            res = ctl.ensure_hud_running(
                hud_process_lister=lambda: [],
                channel="popen",
                popen_fn=popen,
                hud_log_file=pathlib.Path(td) / "story_hud.log",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["pid"], 31337)
            self.assertEqual(res["channel"], "popen")
            cmd = popen.call_args.args[0]
            self.assertTrue(str(cmd[1]).endswith("story_hud.py"))

    def test_start_passes_channel_through(self):
        fake_cli = mock.MagicMock()
        fake_cli.status.return_value = {"ok": True, "input_enabled": True, "target": {"pid": 1}}
        proc = mock.MagicMock()
        proc.pid = 1234
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            captured: dict[str, Any] = {}

            def fake_ensure(**kwargs):
                captured.update(kwargs)
                return {"ok": True, "pid": 5150, "channel": "schtasks", "spawn_method": "schtasks"}

            with mock.patch.object(ctl, "ensure_hud_running", side_effect=fake_ensure):
                res = ctl.start_auto_story(
                    client=fake_cli,
                    pid_file=root / "story_ctl.pid",
                    log_file=root / "pc_auto_story.log",
                    process_lister=lambda: [],
                    hud_process_lister=lambda: [],
                    watchdog_process_lister=lambda: [],
                    popen_fn=mock.MagicMock(return_value=proc),
                    manual_flag_file=root / "manual_stop.flag",
                    state_file=root / "story_state.json",
                    watchdog_pid_file=root / "story_watchdog.pid",
                    watchdog_log_file=root / "story_watchdog.log",
                    hud_log_file=root / "story_hud.log",
                    hud_spawn_channel="schtasks",
                    schtasks_fn=lambda cmd: {"ok": True},
                )
        self.assertTrue(res["ok"])
        self.assertEqual(captured.get("channel"), "schtasks")
        self.assertEqual(res["hud"]["channel"], "schtasks")
        self.assertEqual(res["hud_pid"], 5150)


class TestResolveGuiPythonExecutable(unittest.TestCase):
    def test_returns_sibling_pythonw_when_present_windows_path(self):
        exe = r"D:\Documents\hsr-agent\.venv\Scripts\python.exe"
        expected = r"D:\Documents\hsr-agent\.venv\Scripts\pythonw.exe"
        got = ctl.resolve_gui_python_executable(exe, exists_fn=lambda p: p == expected)
        self.assertEqual(got, expected)

    def test_falls_back_when_pythonw_missing(self):
        exe = r"D:\Documents\hsr-agent\.venv\Scripts\python.exe"
        self.assertEqual(ctl.resolve_gui_python_executable(exe, exists_fn=lambda p: False), exe)

    def test_keeps_pythonw_unchanged(self):
        exe = r"D:\Documents\hsr-agent\.venv\Scripts\pythonw.exe"
        self.assertEqual(ctl.resolve_gui_python_executable(exe, exists_fn=lambda p: False), exe)

    def test_filesystem_roundtrip_with_tempdir(self):
        with tempfile.TemporaryDirectory() as td:
            py = pathlib.Path(td) / "python.exe"
            py.write_text("", encoding="utf-8")
            self.assertEqual(ctl.resolve_gui_python_executable(py), str(py))
            pyw = pathlib.Path(td) / "pythonw.exe"
            pyw.write_text("", encoding="utf-8")
            self.assertEqual(ctl.resolve_gui_python_executable(py), str(pyw))

    def test_build_hud_schtasks_args_preserves_pythonw(self):
        cmd = [r"D:\Documents\hsr-agent\.venv\Scripts\pythonw.exe", r"D:\Documents\hsr-agent\scripts\tools\story_hud.py"]
        args = ctl.build_hud_schtasks_args(cmd)
        tr_value = args[args.index("/TR") + 1]
        self.assertEqual(tr_value, f'"{cmd[0]}" {cmd[1]}')
        self.assertNotIn("python.exe", tr_value)

    def test_ensure_hud_running_uses_resolved_gui_python_for_schtasks_and_popen(self):
        gui_py = r"D:\fake\.venv\Scripts\pythonw.exe"
        seen_schtasks: list[list[str]] = []
        with mock.patch.object(ctl, "resolve_gui_python_executable", return_value=gui_py):
            res_s = ctl.ensure_hud_running(
                hud_process_lister=lambda: [],
                channel="schtasks",
                schtasks_fn=lambda cmd: seen_schtasks.append(list(cmd)) or {"ok": True},
            )
            self.assertTrue(res_s["ok"])
            self.assertEqual(seen_schtasks[0][0], gui_py)
            with tempfile.TemporaryDirectory() as td:
                proc = mock.MagicMock()
                proc.pid = 777
                popen = mock.MagicMock(return_value=proc)
                res_p = ctl.ensure_hud_running(
                    hud_process_lister=lambda: [],
                    channel="popen",
                    popen_fn=popen,
                    hud_log_file=pathlib.Path(td) / "story_hud.log",
                )
                self.assertTrue(res_p["ok"])
                self.assertEqual(popen.call_args.args[0][0], gui_py)


class TestNoWindowAndWin32PidAlive(unittest.TestCase):
    def test_no_window_kwargs_nt_and_posix(self):
        self.assertEqual(ctl._no_window_kwargs("nt"), {"creationflags": 0x08000000})
        self.assertEqual(ctl._no_window_kwargs("posix"), {})
        with mock.patch.object(ctl.os, "name", "nt"):
            self.assertEqual(ctl._no_window_kwargs(), {"creationflags": 0x08000000})
        with mock.patch.object(ctl.os, "name", "posix"):
            self.assertEqual(ctl._no_window_kwargs(), {})

    def _make_fake_kernel32(self, *, handle: int, exit_code: int = 0, exit_ok: bool = True):
        import ctypes
        from ctypes import wintypes

        class FakeKernel32:
            def __init__(self):
                self.open_calls = []
                self.exit_calls = []
                self.closed_handles = []

            def OpenProcess(self, access, inherit, pid):
                self.open_calls.append((access, inherit, pid))
                return handle

            def GetExitCodeProcess(self, h, out_ptr):
                self.exit_calls.append(h)
                if exit_ok:
                    ctypes.cast(out_ptr, ctypes.POINTER(wintypes.DWORD)).contents.value = exit_code
                    return 1
                return 0

            def CloseHandle(self, h):
                self.closed_handles.append(h)
                return 1

        return FakeKernel32()

    def test_pid_alive_win32_still_active_is_true_and_closes_handle(self):
        k32 = self._make_fake_kernel32(handle=0x123456789ABCDEF0, exit_code=ctl.STILL_ACTIVE)
        self.assertTrue(ctl._pid_alive_win32(4321, kernel32=k32, get_last_error_fn=lambda: 0))
        self.assertEqual(k32.open_calls, [(ctl.PROCESS_QUERY_LIMITED_INFORMATION, False, 4321)])
        self.assertEqual(k32.exit_calls, [0x123456789ABCDEF0])
        self.assertEqual(k32.closed_handles, [0x123456789ABCDEF0])

    def test_pid_alive_win32_exited_code_is_false_and_closes_handle(self):
        k32 = self._make_fake_kernel32(handle=42, exit_code=0)
        self.assertFalse(ctl._pid_alive_win32(4321, kernel32=k32, get_last_error_fn=lambda: 0))
        self.assertEqual(k32.closed_handles, [42])

    def test_pid_alive_win32_invalid_parameter_is_false(self):
        k32 = self._make_fake_kernel32(handle=0)
        self.assertFalse(
            ctl._pid_alive_win32(99999, kernel32=k32, get_last_error_fn=lambda: ctl.ERROR_INVALID_PARAMETER)
        )
        self.assertEqual(k32.closed_handles, [])

    def test_pid_alive_win32_access_denied_is_true(self):
        k32 = self._make_fake_kernel32(handle=0)
        self.assertTrue(
            ctl._pid_alive_win32(4, kernel32=k32, get_last_error_fn=lambda: ctl.ERROR_ACCESS_DENIED)
        )
        self.assertEqual(k32.closed_handles, [])

    def test_pid_alive_nt_dispatches_to_win32_without_subprocess(self):
        with mock.patch.object(ctl.os, "name", "nt"), mock.patch.object(
            ctl, "_pid_alive_win32", return_value=True
        ) as win32_mock, mock.patch.object(ctl.subprocess, "run") as run_mock:
            self.assertTrue(ctl._pid_alive(1234))
            win32_mock.assert_called_once_with(1234)
            run_mock.assert_not_called()

    def test_schtasks_calls_pass_create_no_window_on_nt(self):
        seen_kwargs = []

        def run_fn(argv, **kwargs):
            seen_kwargs.append((argv, kwargs))
            return mock.MagicMock(returncode=0, stdout="", stderr="")

        with mock.patch.object(ctl.os, "name", "nt"):
            ctl.spawn_hud_via_schtasks(["pythonw.exe", "story_hud.py"], run_fn=run_fn)
            ctl.cleanup_hud_schtasks(run_fn=run_fn)
        self.assertEqual(len(seen_kwargs), 5)
        for argv, kwargs in seen_kwargs:
            self.assertEqual(kwargs.get("creationflags"), 0x08000000, msg=f"missing CREATE_NO_WINDOW for {argv}")


if __name__ == "__main__":
    unittest.main()
