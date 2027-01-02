"""RPC client adapter for Lumine2-9070GRE's session-bound `pc_bridge.py`.

Zero win32 / ctypes.windll dependency so hsr-agent can control a DeskClone
child-session StarRail.exe either locally on Windows or remotely from Linux
(e.g. via SSH port-forward to 127.0.0.1:27191).

Key contract notes matching `standalone/windows-rocm-dev5/pc_bridge.py`:
  - Fixed 6-slice 30 Hz action batch (200 ms per batch).
  - Integer bounds: dx/dy in [-10000, 10000], wheel in [-120, 120] (in wheel
    notches; `pc_bridge.py` multiplies each notch by 120 in `plan_action`),
    budget_ms in [210, 1000].
  - Allowed keyboard/mouse tokens: W/A/S/D/SHIFT/F/E/Q/M/V/ESC/ENTER/TAB/1-4
    plus LMB/RMB/MMB. Keys such as SPACE/ALT/CTRL/WIN are rejected loudly.
  - Optional `note` RPC appends external/high-level decisions into
    Lumine2-9070GRE's unified `audit_log.py` timeline without touching input.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import socket
import sys
import time
from typing import Any

from PIL import Image

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import config_loader  # noqa: E402

#: Canonical key tokens accepted by Lumine2-9070GRE `pc_bridge.plan_action`.
KEY_TO_CANON: dict[str, str] = {
    "w": "w",
    "a": "a",
    "s": "s",
    "d": "d",
    "shift": "shift",
    "lshift": "shift",
    "f": "f",
    "e": "e",
    "q": "q",
    "m": "m",
    "v": "v",
    "esc": "esc",
    "escape": "esc",
    "enter": "enter",
    "return": "enter",
    "tab": "tab",
    "1": "1",
    "2": "2",
    "3": "3",
    "4": "4",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "lmb": "lmb",
    "mouse_left": "lmb",
    "left_click": "lmb",
    "rmb": "rmb",
    "mouse_right": "rmb",
    "right_click": "rmb",
    "mmb": "mmb",
    "mouse_middle": "mmb",
}

BATCH_SLOTS = 6
SLICE_SECONDS = 1.0 / 30.0
BATCH_SECONDS = BATCH_SLOTS * SLICE_SECONDS  # 0.2s per batch
MAX_DELTA = 10000
MAX_WHEEL = 120


class PCBridgeError(RuntimeError):
    """Raised when pc_bridge rejects a request or returns an invalid payload."""

    def __init__(self, message: str, result: dict[str, Any] | None = None):
        super().__init__(message)
        self.result = result


def endpoint(host: str | None = None, port: int | None = None) -> tuple[str, int]:
    h = (host or config_loader.get_pc_bridge_host() or "127.0.0.1").strip()
    p = int(port if port is not None else config_loader.get_pc_bridge_port())
    return h, p


def _caller(caller: str | None = None) -> str:
    return (caller or config_loader.get_pc_bridge_caller() or "hsr-agent").strip()


def send_cmd(
    cmd: str,
    host: str | None = None,
    port: int | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    if "\n" in cmd or len(cmd.encode("utf-8")) > 65535:
        raise PCBridgeError("invalid RPC request (newline or oversized)")
    h, p = endpoint(host, port)
    try:
        with socket.create_connection((h, p), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall((cmd + "\n").encode("utf-8"))
            with sock.makefile("rb") as stream:
                data = stream.readline(32 * 1024 * 1024)
    except OSError as exc:
        raise PCBridgeError(f"cannot reach pc_bridge at {h}:{p}: {exc}") from exc
    if not data.endswith(b"\n"):
        raise PCBridgeError("incomplete RPC response from pc_bridge")
    try:
        result = json.loads(data)
    except json.JSONDecodeError as exc:
        raise PCBridgeError(f"invalid JSON from pc_bridge: {exc}") from exc
    if not isinstance(result, dict):
        raise PCBridgeError("unexpected non-object RPC response from pc_bridge")
    if not result.get("ok"):
        raise PCBridgeError(str(result.get("error") or "pc_bridge failed"), result=result)
    return result


def normalize_key(key: str) -> str:
    token = str(key or "").strip().lower()
    if token not in KEY_TO_CANON:
        raise PCBridgeError(
            f"unsupported pc_bridge key {key!r} "
            f"(supported: W/A/S/D/SHIFT/F/E/Q/M/V/ESC/ENTER/TAB/1-4/LMB/RMB/MMB)"
        )
    return KEY_TO_CANON[token]


def parse_combo(combo: str) -> list[str]:
    parts = [p.strip() for p in str(combo or "").replace("-", "+").split("+") if p.strip()]
    if not parts:
        return []
    return list(dict.fromkeys(normalize_key(p) for p in parts))


def make_action(
    keys_slices: list[list[str]] | None = None,
    *,
    dx: int = 0,
    dy: int = 0,
    wheel: int = 0,
    wheel_chunks: int = BATCH_SLOTS,
) -> dict[str, Any]:
    """Build a strict 6-slice pc_bridge action dictionary."""
    dx_i, dy_i, wh_i = int(dx), int(dy), int(wheel)
    wc_i = int(wheel_chunks)
    if not (-MAX_DELTA <= dx_i <= MAX_DELTA):
        raise PCBridgeError(f"dx out of range [{-MAX_DELTA}, {MAX_DELTA}]: {dx_i}")
    if not (-MAX_DELTA <= dy_i <= MAX_DELTA):
        raise PCBridgeError(f"dy out of range [{-MAX_DELTA}, {MAX_DELTA}]: {dy_i}")
    if not (-MAX_WHEEL <= wh_i <= MAX_WHEEL):
        raise PCBridgeError(f"wheel out of range [{-MAX_WHEEL}, {MAX_WHEEL}]: {wh_i}")
    if not (1 <= wc_i <= BATCH_SLOTS):
        raise PCBridgeError(f"wheel_chunks out of range [1, {BATCH_SLOTS}]: {wc_i}")
    if keys_slices is None:
        slices = [[] for _ in range(BATCH_SLOTS)]
    else:
        if not (1 <= len(keys_slices) <= BATCH_SLOTS):
            raise PCBridgeError(f"keys_slices must have 1..{BATCH_SLOTS} items")
        slices = [[normalize_key(k) for k in grp] for grp in keys_slices]
        slices.extend([] for _ in range(BATCH_SLOTS - len(slices)))
    return {
        "dx": dx_i,
        "dy": dy_i,
        "wheel": wh_i,
        "keys": slices,
        "wheel_chunks": wc_i,
    }


def _split_total(total: int, limit: int) -> list[int]:
    """Split an integer delta into chunks each within [-limit, limit]."""
    rem = int(total)
    if rem == 0:
        return [0]
    parts: list[int] = []
    while rem != 0:
        step = max(-limit, min(limit, rem))
        parts.append(step)
        rem -= step
    return parts


class PCBridgeClient:
    """Stateful RPC client bound to one running pc_bridge.py target."""

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        *,
        caller: str | None = None,
        timeout: float = 5.0,
        click_tol_px: int = 6,
        click_max_iters: int = 3,
        send_fn=None,
        sleep_fn=time.sleep,
    ):
        self.host, self.port = endpoint(host, port)
        self.caller = _caller(caller)
        self.timeout = float(timeout)
        self.click_tol_px = int(click_tol_px)
        self.click_max_iters = int(click_max_iters)
        self._send_fn = send_fn
        self._sleep = sleep_fn
        self.target: dict[str, Any] | None = None
        self.last_status: dict[str, Any] | None = None
        self.last_capture_meta: dict[str, Any] = {}

    def _rpc(self, cmd: str, timeout: float | None = None) -> dict[str, Any]:
        t = self.timeout if timeout is None else timeout
        if self._send_fn is not None:
            return self._send_fn(cmd, self.host, self.port, t)
        return send_cmd(cmd, self.host, self.port, timeout=t)

    def status(self) -> dict[str, Any]:
        res = self._rpc("status")
        if res.get("backend") != "pc_win32":
            raise PCBridgeError(f"unexpected bridge backend: {res.get('backend')!r}")
        target = res.get("target")
        if not isinstance(target, dict):
            raise PCBridgeError("pc_bridge status missing target")
        if self.target is not None and target != self.target:
            raise PCBridgeError("pc_bridge target binding changed mid-session")
        self.target = dict(target)
        self.last_status = res
        return res

    def ensure_can_control(self) -> dict[str, Any]:
        st = self.status()
        if not st.get("input_enabled"):
            raise PCBridgeError("pc_bridge input is disabled (bridge running read-only)")
        return st

    def screen_size(self) -> tuple[int, int]:
        st = self.last_status or self.status()
        details = st.get("details") or {}
        target = st.get("target") or {}
        w = details.get("width", target.get("width"))
        h = details.get("height", target.get("height"))
        if w is None or h is None:
            raise PCBridgeError("pc_bridge status missing details.width/height")
        return int(w), int(h)

    def focus(self) -> dict[str, Any]:
        return self._rpc("focus")

    def neutral(self) -> dict[str, Any]:
        if self.target is None:
            return self._rpc("neutral")
        return self._rpc("neutral " + json.dumps(self.target, ensure_ascii=False))

    def note(
        self,
        decision: str = "",
        *,
        reason: str = "",
        state: str | None = None,
        target_dist: str | None = None,
        model: str | None = None,
        error: str | None = None,
        image: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Append a judgment note to Lumine2-9070GRE's unified audit log.

        Best-effort: returns None if the bridge predates the `note` RPC command.
        """
        payload: dict[str, Any] = {"caller": self.caller}
        if decision:
            payload["decision"] = str(decision)
        if reason:
            payload["reason"] = str(reason)
        if state is not None:
            payload["state"] = str(state)
        if target_dist is not None:
            payload["target_dist"] = str(target_dist)
        if model is not None:
            payload["model"] = str(model)
        if error is not None:
            payload["error"] = str(error)
        if image is not None:
            payload["image"] = str(image)
        if isinstance(extra, dict) and extra:
            payload["extra"] = extra
        try:
            return self._rpc("note " + json.dumps(payload, ensure_ascii=False))
        except PCBridgeError:
            return None

    def capture_pil_image(self) -> Image.Image:
        if self.target is None:
            self.status()
        res = self._rpc("snap", timeout=max(self.timeout, 6.0))
        if self.target is not None and res.get("target") != self.target:
            raise PCBridgeError("capture target changed during snap")
        b64 = res.get("jpeg_b64")
        if not isinstance(b64, str) or not b64:
            raise PCBridgeError("snap response missing jpeg_b64")
        self.last_capture_meta = {k: v for k, v in res.items() if k != "jpeg_b64"}
        if "details" in res:
            self.last_status = {
                **(self.last_status or {}),
                "target": res["target"],
                "details": res["details"],
            }
        raw = base64.b64decode(b64)
        return Image.open(io.BytesIO(raw)).convert("RGB")

    def send_action(self, action: dict[str, Any], budget_ms: int = 400) -> dict[str, Any]:
        if self.target is None:
            self.ensure_can_control()
        budget_i = int(budget_ms)
        if not (210 <= budget_i <= 1000):
            raise PCBridgeError(f"budget_ms out of range [210, 1000]: {budget_i}")
        payload = {"target": self.target, "action": action, "budget_ms": budget_i}
        return self._rpc("action " + json.dumps(payload, ensure_ascii=False))

    def key_hold(self, combo: str, hold_ms: int = 80, post_ms: int = 0) -> list[dict[str, Any]]:
        keys = parse_combo(combo)
        if not keys:
            return []
        hold_i = max(0, int(hold_ms))
        results: list[dict[str, Any]] = []
        if hold_i <= 0:
            results.append(self.send_action(make_action([keys, [], [], [], [], []])))
        else:
            remaining = hold_i
            while remaining > 0:
                chunk_ms = min(200, remaining)
                slices_on = max(1, min(BATCH_SLOTS, int(round(chunk_ms / (SLICE_SECONDS * 1000.0)))))
                slices = [list(keys) for _ in range(slices_on)]
                slices.extend([] for _ in range(BATCH_SLOTS - slices_on))
                results.append(self.send_action(make_action(slices)))
                remaining -= chunk_ms
        if post_ms > 0:
            self._sleep(post_ms / 1000.0)
        return results

    def mouse_rel(
        self,
        dx: int = 0,
        dy: int = 0,
        *,
        hold_keys: list[str] | None = None,
        wheel: int = 0,
        post_ms: int = 0,
    ) -> list[dict[str, Any]]:
        xs = _split_total(int(dx), MAX_DELTA)
        ys = _split_total(int(dy), MAX_DELTA)
        n = max(len(xs), len(ys))
        xs.extend([0] * (n - len(xs)))
        ys.extend([0] * (n - len(ys)))
        slices = ([list(hold_keys) for _ in range(BATCH_SLOTS)] if hold_keys else None)
        results: list[dict[str, Any]] = []
        for i in range(n):
            wh = int(wheel) if i == 0 else 0
            results.append(self.send_action(make_action(slices, dx=xs[i], dy=ys[i], wheel=wh)))
        if post_ms > 0:
            self._sleep(post_ms / 1000.0)
        return results

    def _read_cursor(self) -> tuple[int, int] | None:
        st = self.status()
        details = st.get("details") or {}
        cursor = details.get("cursor")
        if isinstance(cursor, (list, tuple)) and len(cursor) == 2:
            try:
                return int(cursor[0]), int(cursor[1])
            except (TypeError, ValueError):
                return None
        return None

    def move_cursor_to(self, x: int, y: int) -> tuple[int, int]:
        tx, ty = int(x), int(y)
        cur = self._read_cursor()
        if cur is None:
            raise PCBridgeError("cursor position unavailable from pc_bridge status")
        for _ in range(self.click_max_iters):
            err_x, err_y = tx - cur[0], ty - cur[1]
            if abs(err_x) <= self.click_tol_px and abs(err_y) <= self.click_tol_px:
                return cur
            self.mouse_rel(err_x, err_y)
            cur = self._read_cursor()
            if cur is None:
                raise PCBridgeError("cursor position lost after relative move")
        err_x, err_y = tx - cur[0], ty - cur[1]
        if abs(err_x) > self.click_tol_px or abs(err_y) > self.click_tol_px:
            raise PCBridgeError(
                f"cursor did not converge to ({tx},{ty}); stopped at ({cur[0]},{cur[1]})"
            )
        return cur

    def click_at(self, x: int, y: int, button: str = "lmb", post_ms: int = 400) -> dict[str, Any]:
        btn = normalize_key(button)
        if btn not in ("lmb", "rmb", "mmb"):
            raise PCBridgeError(f"not a mouse button: {button!r}")
        final_pos = self.move_cursor_to(x, y)
        res = self.send_action(make_action([[btn], [btn], [], [], [], []]))
        if post_ms > 0:
            self._sleep(post_ms / 1000.0)
        return {"ok": True, "pos": list(final_pos), "target": [int(x), int(y)], "button": btn, "result": res}

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        dur_ms: int = 320,
        post_ms: int = 300,
    ) -> dict[str, Any]:
        start_pos = self.move_cursor_to(x1, y1)
        batches = max(1, int(round(max(200, int(dur_ms)) / (BATCH_SLOTS * SLICE_SECONDS * 1000.0))))
        total_dx, total_dy = int(x2) - int(x1), int(y2) - int(y1)
        # Press down without moving on slice 0..1 inside first batch if stationary
        rem_x, rem_y = total_dx, total_dy
        for i in range(batches):
            left = batches - i
            step_dx = int(round(rem_x / left))
            step_dy = int(round(rem_y / left))
            rem_x -= step_dx
            rem_y -= step_dy
            self.mouse_rel(step_dx, step_dy, hold_keys=["lmb"])
        # Release cleanly
        self.send_action(make_action([[] for _ in range(BATCH_SLOTS)]))
        if post_ms > 0:
            self._sleep(post_ms / 1000.0)
        return {"ok": True, "start": list(start_pos), "end": [int(x2), int(y2)], "batches": batches}

    def scroll_at(
        self,
        x: int,
        y: int,
        delta: int,
        repeats: int = 1,
        gap_ms: int = 70,
        post_ms: int = 280,
    ) -> dict[str, Any]:
        """Scroll wheel at (x, y). `delta` may be raw Windows units (±120) or notches (±1)."""
        self.move_cursor_to(x, y)
        raw = int(delta)
        if raw == 0:
            return {"ok": True, "notches": 0, "repeats": 0}
        # pc_bridge.plan_action multiplies wheel by 120, so normalize Win32 ±120 units -> notches.
        if abs(raw) >= 120:
            notches = max(-MAX_WHEEL, min(MAX_WHEEL, int(round(raw / 120.0))))
        else:
            notches = max(-MAX_WHEEL, min(MAX_WHEEL, raw))
        reps = max(1, int(repeats))
        for i in range(reps):
            self.send_action(make_action(wheel=notches, wheel_chunks=1))
            if gap_ms > 0 and i + 1 < reps:
                self._sleep(gap_ms / 1000.0)
        if post_ms > 0:
            self._sleep(post_ms / 1000.0)
        return {"ok": True, "notches": notches, "repeats": reps}


# Module-level convenience wrapper (matches scripts/backends/android_scrcpy.py style)
_DEFAULT_CLIENT: PCBridgeClient | None = None


def get_client() -> PCBridgeClient:
    global _DEFAULT_CLIENT
    h, p = endpoint()
    if _DEFAULT_CLIENT is None or (_DEFAULT_CLIENT.host, _DEFAULT_CLIENT.port) != (h, p):
        _DEFAULT_CLIENT = PCBridgeClient(host=h, port=p)
    return _DEFAULT_CLIENT


def capture_pil_image() -> Image.Image:
    return get_client().capture_pil_image()


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="CLI client for Lumine2-9070GRE pc_bridge.py")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--caller", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")
    ps = sub.add_parser("snap")
    ps.add_argument("output", nargs="?", default="cache/pc_bridge/snap.jpg")
    sub.add_parser("neutral")
    sub.add_parser("focus")

    pn = sub.add_parser("note")
    pn.add_argument("--decision", default="")
    pn.add_argument("--reason", default="")
    pn.add_argument("--state", default=None)
    pn.add_argument("--target-dist", default=None)
    pn.add_argument("--model", default=None)

    args = ap.parse_args(argv)
    client = PCBridgeClient(host=args.host, port=args.port, caller=args.caller)
    if args.cmd == "status":
        print(json.dumps(client.status(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "neutral":
        print(json.dumps(client.neutral(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "focus":
        print(json.dumps(client.focus(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "snap":
        im = client.capture_pil_image()
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        im.save(args.output, quality=92)
        print(json.dumps({"ok": True, "size": list(im.size), "output": args.output, "meta": client.last_capture_meta}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "note":
        res = client.note(
            args.decision,
            reason=args.reason,
            state=args.state,
            target_dist=args.target_dist,
            model=args.model,
        )
        print(json.dumps({"ok": res is not None, "result": res}, ensure_ascii=False, indent=2))
        return 0 if res is not None else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
