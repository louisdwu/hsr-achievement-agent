"""Offline unit tests for the pc_bridge backend adapter and teleport/nav integration."""
from __future__ import annotations

import base64
import io
import json
import os
import pathlib
import sys
import types
import unittest
from unittest import mock

from PIL import Image

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
TOOLS_DIR = SCRIPTS_DIR / "tools"
for _p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config_loader  # noqa: E402
from backends import nav_pc_bridge, pc_bridge as pcb  # noqa: E402
import teleport as tp  # noqa: E402


def _make_jpeg_b64(size=(1920, 1080), color=(40, 80, 120)) -> str:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode("ascii")


class FakeBridgeRPC:
    """In-memory fake matching Lumine2-9070GRE pc_bridge.py RPC responses."""

    def __init__(self, *, input_enabled=True, cursor=(500, 500), size=(1920, 1080), note_supported=True):
        self.target = {
            "bridge_id": "test-bridge",
            "session_id": 5,
            "pid": 1234,
            "hwnd": 5678,
            "exe": r"D:\Games\StarRail.exe",
            "desktop": "Default",
            "profile": "hsr_pc",
        }
        self.input_enabled = input_enabled
        self.cursor = list(cursor)
        self.size = size
        self.note_supported = note_supported
        self.calls: list[str] = []
        self.actions: list[dict] = []
        self.notes: list[dict] = []
        self.jpeg_b64 = _make_jpeg_b64(size=size)

    def __call__(self, cmd: str, host: str, port: int, timeout: float) -> dict:
        self.calls.append(cmd)
        head, _, tail = cmd.strip().partition(" ")
        if head == "status":
            return {
                "ok": True,
                "backend": "pc_win32",
                "target": self.target,
                "input_enabled": self.input_enabled,
                "held": [],
                "details": {
                    "cursor": list(self.cursor),
                    "origin": [0, 0],
                    "width": self.size[0],
                    "height": self.size[1],
                },
            }
        if head == "snap":
            return {
                "ok": True,
                "target": self.target,
                "width": self.size[0],
                "height": self.size[1],
                "capture": {"frame_age_ms": 18.5, "method": "native BasicX WindowCapture"},
                "details": {"cursor": list(self.cursor)},
                "jpeg_b64": self.jpeg_b64,
            }
        if head == "neutral":
            return {"ok": True, "held": []}
        if head == "focus":
            return {"ok": True, "backend": "pc_win32", "target": self.target}
        if head == "note":
            if not self.note_supported:
                raise pcb.PCBridgeError("supported commands: status, snap, action, neutral")
            note = json.loads(tail)
            self.notes.append(note)
            return {"ok": True, "recorded": True, "ts": "2027-01-02T16:00:00.000+08:00"}
        if head == "action":
            req = json.loads(tail)
            assert req["target"] == self.target
            assert 210 <= req["budget_ms"] <= 1000
            act = req["action"]
            assert len(act["keys"]) == 6
            assert -10000 <= act["dx"] <= 10000
            assert -10000 <= act["dy"] <= 10000
            assert -120 <= act["wheel"] <= 120
            self.actions.append(act)
            self.cursor[0] = max(0, min(self.size[0] - 1, self.cursor[0] + act["dx"]))
            self.cursor[1] = max(0, min(self.size[1] - 1, self.cursor[1] + act["dy"]))
            return {"ok": True, "executed": True, "batch_completed": True, "slices": 6}
        raise pcb.PCBridgeError(f"unknown command: {head}")


class TestPCBridgeProtocol(unittest.TestCase):
    def test_make_action_bounds_and_keys(self):
        act = pcb.make_action([["W", "shift"]], dx=-120, dy=40, wheel=-1, wheel_chunks=1)
        self.assertEqual(act["keys"], [["w", "shift"], [], [], [], [], []])
        self.assertEqual(act["dx"], -120)
        self.assertEqual(act["wheel"], -1)
        with self.assertRaises(pcb.PCBridgeError):
            pcb.make_action([["space"]])
        with self.assertRaises(pcb.PCBridgeError):
            pcb.make_action(dx=10001)
        with self.assertRaises(pcb.PCBridgeError):
            pcb.make_action(wheel=121)

    def test_click_drag_scroll_and_note(self):
        rpc = FakeBridgeRPC(cursor=(200, 300))
        client = pcb.PCBridgeClient(caller="test-agent", send_fn=rpc, sleep_fn=lambda _: None)
        im = client.capture_pil_image()
        self.assertEqual(im.size, (1920, 1080))

        click_res = client.click_at(640, 360, post_ms=0)
        self.assertTrue(click_res["ok"])
        self.assertEqual(rpc.cursor, [640, 360])
        self.assertEqual(rpc.actions[-1]["keys"][0], ["lmb"])

        drag_res = client.drag(640, 360, 740, 460, dur_ms=400, post_ms=0)
        self.assertTrue(drag_res["ok"])
        self.assertEqual(rpc.cursor, [740, 460])

        scroll_res = client.scroll_at(500, 500, -240, repeats=2, gap_ms=0, post_ms=0)
        self.assertEqual(scroll_res["notches"], -2)
        self.assertEqual(scroll_res["repeats"], 2)

        note_res = client.note("turn left", reason="avoid wall", state="world", target_dist="159m")
        self.assertTrue(note_res["recorded"])
        self.assertEqual(rpc.notes[0]["caller"], "test-agent")

    def test_read_only_bridge_refuses_control_and_note_fallback(self):
        rpc = FakeBridgeRPC(input_enabled=False, note_supported=False)
        client = pcb.PCBridgeClient(send_fn=rpc, sleep_fn=lambda _: None)
        with self.assertRaises(pcb.PCBridgeError):
            client.ensure_can_control()
        self.assertIsNone(client.note("noop"))

    def test_key_hold_multi_batch_and_forbidden_key(self):
        rpc = FakeBridgeRPC()
        client = pcb.PCBridgeClient(send_fn=rpc, sleep_fn=lambda _: None)
        client.key_hold("w+shift", hold_ms=450)
        self.assertEqual(len(rpc.actions), 3)
        self.assertEqual(rpc.actions[0]["keys"][0], ["w", "shift"])
        with self.assertRaises(pcb.PCBridgeError):
            client.key_hold("space", hold_ms=100)

    def test_quest_navigation_v_key_reaches_rpc(self):
        rpc = FakeBridgeRPC()
        client = pcb.PCBridgeClient(send_fn=rpc, sleep_fn=lambda _: None)
        client.key_hold("V", hold_ms=100)
        self.assertEqual(len(rpc.actions), 1)
        self.assertEqual(rpc.actions[0]["keys"][0], ["v"])
        self.assertTrue(all(keys == ["v"] for keys in rpc.actions[0]["keys"][:3]))


class TestPCBridgeTeleportBackend(unittest.TestCase):
    def test_factory_and_methods(self):
        rpc = FakeBridgeRPC(cursor=(100, 100))
        client = pcb.PCBridgeClient(send_fn=rpc, sleep_fn=lambda _: None)
        backend = tp.make_backend("pc_bridge", pc_client=client)
        self.assertEqual(backend.name, "pc_bridge")
        self.assertEqual(backend.screen_size(), (1920, 1080))
        self.assertEqual(backend.grab_pil().size, (1920, 1080))
        backend.ensure_safe()
        backend.open_map()
        backend.click(300, 400, post_ms=0)
        backend.drag(300, 400, 350, 420, dur_ms=200, post_ms=0)
        backend.scroll_at(350, 420, 120, repeats=1, gap_ms=0, post_ms=0)
        backend.key("esc", hold_ms=80, post_ms=0)
        backend.close()
        self.assertIn("neutral " + json.dumps(rpc.target, ensure_ascii=False), rpc.calls)


class TestNavPCBridgeAndConfig(unittest.TestCase):
    def test_config_loader_selects_pc_bridge(self):
        with mock.patch.dict(os.environ, {
            "HSR_BACKEND": "pc_bridge",
            "HSR_PC_BRIDGE_HOST": "127.0.0.1",
            "HSR_PC_BRIDGE_PORT": "27199",
            "HSR_PC_BRIDGE_CALLER": "ci-test",
        }):
            self.assertEqual(config_loader.get_backend(), "pc_bridge")
            self.assertEqual(config_loader.get_pc_bridge_host(), "127.0.0.1")
            self.assertEqual(config_loader.get_pc_bridge_port(), 27199)
            self.assertEqual(config_loader.get_pc_bridge_caller(), "ci-test")

    def test_nav_dispatch_preflight_turn_key_neutral(self):
        rpc = FakeBridgeRPC()
        client = pcb.PCBridgeClient(send_fn=rpc, sleep_fn=lambda _: None)
        args = types.SimpleNamespace(
            commands=["preflight", "turn_deg:15", "key:f,80", "neutral"],
            no_sprint=False,
            exclude="",
            observe=False,
        )
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = nav_pc_bridge.dispatch(args, client=client)
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertEqual(out["backend"], "pc_bridge")
        self.assertEqual(len(out["results"]), 4)
        self.assertTrue(out["results"][0]["input_enabled"])

    def test_turn_to_heading_closed_loop(self):
        rpc = FakeBridgeRPC()
        client = pcb.PCBridgeClient(send_fn=rpc, sleep_fn=lambda _: None)
        readings = iter([(10.0, 0.8, "camera"), (89.0, 0.8, "camera")])
        with mock.patch.object(nav_pc_bridge, "_read_angle", side_effect=lambda *a, **k: next(readings)):
            res = nav_pc_bridge._turn_to_heading(client, 90.0, 5.0, px_per_deg=10.0)
        self.assertEqual(res["final"], 89.0)
        self.assertEqual(res["iters"], 2)
        self.assertTrue(rpc.actions[0]["dx"] > 0)

    def test_measured_pc_bridge_calibration_controls_turn_distance(self):
        calibration_path = str(SCRIPTS_DIR / "calibration.pc_bridge.example.json")
        with mock.patch.object(nav_pc_bridge, "CAL_PATH", calibration_path):
            px_per_deg = nav_pc_bridge.load_px_per_deg()
        client = mock.MagicMock()
        self.assertEqual(px_per_deg, 14.3)
        result = nav_pc_bridge._turn_deg(client, -90.0, px_per_deg)
        self.assertEqual(result["dx"], -1287)
        self.assertEqual(result["segments"], 4)
        # 1287px exceeds the calibrated linear zone -> split into <=360px flicks
        self.assertEqual(
            [call.kwargs["dx"] for call in client.mouse_rel.call_args_list],
            [-360, -360, -360, -207],
        )

    def test_split_flick_dx_segments_and_edge_cases(self):
        self.assertEqual(nav_pc_bridge.TURN_FLICK_MAX_PX, 360)
        self.assertEqual(nav_pc_bridge._split_flick_dx(0), [])
        self.assertEqual(nav_pc_bridge._split_flick_dx(100), [100])
        self.assertEqual(nav_pc_bridge._split_flick_dx(360), [360])
        self.assertEqual(nav_pc_bridge._split_flick_dx(361), [360, 1])
        self.assertEqual(nav_pc_bridge._split_flick_dx(720), [360, 360])
        self.assertEqual(nav_pc_bridge._split_flick_dx(500), [360, 140])
        self.assertEqual(nav_pc_bridge._split_flick_dx(-500), [-360, -140])
        self.assertEqual(nav_pc_bridge._split_flick_dx(1000, max_px=300), [300, 300, 300, 100])
        # sign and total are preserved
        for dx in (-1287, -1, 1, 858, 215):
            segs = nav_pc_bridge._split_flick_dx(dx)
            self.assertEqual(sum(segs), dx)
            self.assertTrue(all(abs(s) <= nav_pc_bridge.TURN_FLICK_MAX_PX for s in segs))
            self.assertTrue(all((s > 0) == (dx > 0) for s in segs))

    def test_turn_deg_segmented_flick_sleeps_between_segments(self):
        client = mock.MagicMock()
        with mock.patch.object(nav_pc_bridge.time, "sleep") as sleep_mock:
            result = nav_pc_bridge._turn_deg(client, 60.0, 14.3)  # dx=858 -> 360+360+138
        self.assertEqual(result["dx"], 858)
        self.assertEqual(result["segments"], 3)
        self.assertEqual(
            [call.kwargs["dx"] for call in client.mouse_rel.call_args_list],
            [360, 360, 138],
        )
        self.assertEqual(sleep_mock.call_count, 2)
        sleep_mock.assert_any_call(nav_pc_bridge.TURN_FLICK_GAP_S)

    def test_turn_deg_small_dx_is_single_flick_without_extra_sleep(self):
        client = mock.MagicMock()
        with mock.patch.object(nav_pc_bridge.time, "sleep") as sleep_mock:
            result = nav_pc_bridge._turn_deg(client, 15.0, 14.3)  # dx=215 (round(214.5)->214)
        self.assertEqual(result["segments"], 1)
        client.mouse_rel.assert_called_once_with(dx=result["dx"], post_ms=80)
        sleep_mock.assert_not_called()


class TestMoveLoopClosedLoop(unittest.TestCase):
    def test_move_loop_breaks_early_on_f_prompt(self):
        rpc = FakeBridgeRPC()
        client = pcb.PCBridgeClient(send_fn=rpc, sleep_fn=lambda _: None)
        states = iter([(False, ""), (True, "调查")])
        res = nav_pc_bridge._move_loop(
            client,
            "w+shift",
            800,
            stop_on_f=True,
            f_check_fn=lambda _im: next(states, (False, "")),
        )
        self.assertEqual(res["stopped"], "F_PROMPT")
        self.assertEqual(res["f_text"], "调查")
        self.assertEqual(res["batches"], 2)
        self.assertIn("neutral " + json.dumps(rpc.target, ensure_ascii=False), rpc.calls)

    def test_move_loop_blocked_f_takes_priority_over_target_filter(self):
        rpc = FakeBridgeRPC()
        client = pcb.PCBridgeClient(send_fn=rpc, sleep_fn=lambda _: None)
        res = nav_pc_bridge._move_loop(
            client,
            "w+shift",
            800,
            stop_on_f=True,
            f_targets=["宝箱"],  # would normally NOT match
            f_check_fn=lambda _im: (True, "跃迁"),
            is_blocked_f_fn=lambda t: (True, "跃迁") if "跃迁" in t else (False, None),
        )
        self.assertEqual(res["stopped"], "F_BLOCKED")
        self.assertEqual(res["blocked_keyword"], "跃迁")
        self.assertEqual(res["batches"], 1)

    def test_move_loop_stall_early_on_zero_px_but_not_on_none(self):
        rpc = FakeBridgeRPC()
        client = pcb.PCBridgeClient(send_fn=rpc, sleep_fn=lambda _: None)
        # Readable 0.0px motion twice -> STALL_EARLY
        res_stall = nav_pc_bridge._move_loop(
            client,
            "w+shift",
            1200,
            stop_on_stall=True,
            stall_check_interval_ms=150,
            stall_min_px=1.5,
            stall_patience=2,
            motion_fn=lambda _a, _b: (0.0, 0.9),
            anchor_im=Image.new("RGB", (64, 64), color=(20, 20, 20)),
        )
        self.assertEqual(res_stall["stopped"], "STALL_EARLY")
        self.assertEqual(res_stall["batches"], 2)
        self.assertEqual(res_stall["moved_px"], 0.0)

        # Unreadable None must NEVER trigger STALL_EARLY (preserve pc-freeze-guard semantics)
        rpc2 = FakeBridgeRPC()
        client2 = pcb.PCBridgeClient(send_fn=rpc2, sleep_fn=lambda _: None)
        res_none = nav_pc_bridge._move_loop(
            client2,
            "w+shift",
            800,
            stop_on_stall=True,
            stall_check_interval_ms=150,
            stall_min_px=1.5,
            stall_patience=2,
            motion_fn=lambda _a, _b: None,
            anchor_im=Image.new("RGB", (64, 64), color=(20, 20, 20)),
        )
        self.assertEqual(res_none["stopped"], "TIME_UP")
        self.assertIsNone(res_none["moved_px"])
        self.assertGreaterEqual(res_none["mm_unreadable_checks"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
