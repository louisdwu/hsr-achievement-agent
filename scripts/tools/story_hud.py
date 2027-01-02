#!/usr/bin/env python3
"""HUD overlay for `pc_auto_story.py` status (Windows tkinter, click-through).

⚠️ 仅限本地使用，不允许提交上游 PR（local-only; DO NOT include in upstream PRs）。

A borderless always-on-top semi-transparent tkinter window, by default centered
on the top edge of the StarRail game window. Runs as a detached process
(spawned by `story_ctl start`, or standalone:
`python scripts/tools/story_hud.py`), refreshing every second from
`cache/pc_bridge/story_state.json`:

  - updated within 15s          -> green  自动剧情中 · step N · <action>
  - expired + recent auto stop  -> orange 已自动停止：<reason>（监工恢复中）
  - manual stop marker          -> red    已停止（人工）
  - no state file / watchdog off-> gray   监工未运行

The window is WS_EX_LAYERED|WS_EX_TRANSPARENT so clicks pass through to the game.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import pathlib
import sys
import time
from typing import Any

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_DIR = TOOLS_DIR.parent
ROOT_DIR = SCRIPTS_DIR.parent
for _p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import story_ctl as ctl  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

DEFAULT_STATE_FILE = ROOT_DIR / "cache" / "pc_bridge" / "story_state.json"
DEFAULT_WATCHDOG_PID_FILE = ROOT_DIR / "cache" / "pc_bridge" / "story_watchdog.pid"
DEFAULT_MANUAL_FLAG_FILE = ROOT_DIR / "cache" / "pc_bridge" / "manual_stop.flag"
DEFAULT_STOP_FILE = ROOT_DIR / "cache" / "pc_bridge" / "last_stop.json"

HUD_FRESH_S = 15.0
HUD_COLORS = {
    "green": "#22c55e",
    "orange": "#f97316",
    "red": "#ef4444",
    "gray": "#9ca3af",
}
HUD_BG = "#101014"
HUD_FONT = ("Microsoft YaHei UI", 20, "bold")


def read_json_file(path: pathlib.Path | str) -> dict[str, Any] | None:
    p = pathlib.Path(path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _parse_updated_at(payload: dict[str, Any] | None) -> float | None:
    if not isinstance(payload, dict):
        return None
    ts = payload.get("updated_at")
    if not isinstance(ts, str) or not ts.strip():
        return None
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def state_age_s(payload: dict[str, Any] | None, now_s: float | None = None) -> float | None:
    updated = _parse_updated_at(payload)
    if updated is None:
        return None
    ref = time.time() if now_s is None else float(now_s)
    return max(0.0, ref - updated)


def watchdog_alive(pid_file: pathlib.Path | str = DEFAULT_WATCHDOG_PID_FILE) -> bool:
    meta = ctl._read_pid_file(pathlib.Path(pid_file))
    if isinstance(meta, dict) and isinstance(meta.get("pid"), int):
        return ctl._pid_alive(int(meta["pid"]))
    procs = ctl.list_watchdog_processes()
    return bool(procs)


def _short(text: Any, limit: int = 42) -> str:
    s = str(text or "").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def resolve_hud_view(
    *,
    state_payload: dict[str, Any] | None,
    state_age_s_value: float | None,
    manual_stop: bool,
    watchdog_running: bool,
    last_stop: dict[str, Any] | None,
    fresh_s: float = HUD_FRESH_S,
) -> dict[str, str]:
    """Pure HUD state mapping: returns {"text", "color"}."""
    if state_payload is not None and state_age_s_value is not None and state_age_s_value <= fresh_s:
        step = state_payload.get("step")
        step_lbl = str(step) if isinstance(step, (int, float)) else "-"
        action = _short(state_payload.get("action"))
        return {"text": f"自动剧情中 · step {step_lbl} · {action}", "color": "green"}
    if manual_stop:
        return {"text": "已停止（人工）", "color": "red"}
    if state_payload is None or not watchdog_running:
        return {"text": "监工未运行", "color": "gray"}
    if isinstance(last_stop, dict) and not last_stop.get("ok", True):
        reason = _short(last_stop.get("reason") or "未知原因", 30)
        return {"text": f"已自动停止：{reason}（监工恢复中）", "color": "orange"}
    return {"text": "已停止", "color": "gray"}


def compute_view(
    *,
    state_file: pathlib.Path | str = DEFAULT_STATE_FILE,
    watchdog_pid_file: pathlib.Path | str = DEFAULT_WATCHDOG_PID_FILE,
    manual_flag_file: pathlib.Path | str = DEFAULT_MANUAL_FLAG_FILE,
    stop_file: pathlib.Path | str = DEFAULT_STOP_FILE,
    now_s: float | None = None,
) -> dict[str, str]:
    state_payload = read_json_file(state_file)
    age = state_age_s(state_payload, now_s=now_s)
    return resolve_hud_view(
        state_payload=state_payload,
        state_age_s_value=age,
        manual_stop=ctl.read_manual_stop_flag(manual_flag_file) is not None,
        watchdog_running=watchdog_alive(watchdog_pid_file),
        last_stop=ctl.read_last_stop(stop_file),
    )


# --- Win32 helpers (best-effort; only used inside the tkinter UI process) ---

GAME_WINDOW_CLASS = "UnityWndClass"
GAME_WINDOW_TITLES = ("崩坏：星穹铁道", "Honkai: Star Rail")


def _user32():
    import ctypes

    try:
        return ctypes.windll.user32
    except Exception:
        return None


def find_game_window_rect() -> tuple[int, int, int, int] | None:
    """Return (left, top, width, height) of the game window, or None."""
    user32 = _user32()
    if user32 is None:
        return None
    hwnd = user32.FindWindowW(GAME_WINDOW_CLASS, None)
    if not hwnd:
        for title in GAME_WINDOW_TITLES:
            hwnd = user32.FindWindowW(None, title)
            if hwnd:
                break
    if not hwnd:
        return None

    import ctypes

    class _RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    rect = _RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return int(rect.left), int(rect.top), max(1, int(rect.right - rect.left)), max(1, int(rect.bottom - rect.top))


def screen_size() -> tuple[int, int] | None:
    user32 = _user32()
    if user32 is None:
        return None
    try:
        return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
    except Exception:
        return None


def _set_click_through(hwnd: int) -> bool:
    """Apply WS_EX_LAYERED|WS_EX_TRANSPARENT|WS_EX_TOOLWINDOW so clicks pass through."""
    import ctypes

    user32 = _user32()
    if user32 is None or not hwnd:
        return False
    GWL_EXSTYLE = -20
    WS_EX_LAYERED = 0x00080000
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOOLWINDOW = 0x00000080
    get_long = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
    set_long = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
    try:
        style = get_long(hwnd, GWL_EXSTYLE)
        set_long(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW)
        return True
    except Exception:
        return False


def build_and_run(*, refresh_s: float = 1.0, alpha: float = 0.85) -> None:  # pragma: no cover - GUI loop
    """Create the tkinter overlay and run the 1s refresh loop (never returns)."""
    import tkinter as tk

    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    try:
        root.attributes("-alpha", float(alpha))
    except Exception:
        pass
    root.configure(bg=HUD_BG)

    label = tk.Label(
        root,
        text="监工启动中…",
        font=HUD_FONT,
        fg=HUD_COLORS["gray"],
        bg=HUD_BG,
        padx=18,
        pady=8,
    )
    label.pack()

    root.update_idletasks()
    try:
        hwnd = root.winfo_id()
        user32 = _user32()
        if user32 is not None:
            parent = user32.GetParent(hwnd)
            _set_click_through(parent or hwnd)
    except Exception:
        pass

    def tick() -> None:
        try:
            view = compute_view()
            label.configure(text=view["text"], fg=HUD_COLORS.get(view["color"], HUD_COLORS["gray"]))
            root.update_idletasks()
            w = max(1, root.winfo_reqwidth())
            rect = find_game_window_rect()
            if rect is not None:
                left, top, gw, _gh = rect
                x = int(left + (gw - w) / 2)
                y = int(top + 8)
            else:
                scr = screen_size()
                if scr is not None:
                    x, y = max(0, (scr[0] - w) // 2), 8
                else:
                    x, y = 40, 8
            root.geometry(f"+{max(0, x)}+{max(0, y)}")
        except Exception:
            pass
        root.after(max(100, int(refresh_s * 1000)), tick)

    tick()
    root.mainloop()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="pc_auto_story HUD overlay (local-only)")
    ap.add_argument("--refresh-s", type=float, default=1.0)
    ap.add_argument("--alpha", type=float, default=0.85)
    ap.add_argument("--print-once", action="store_true", help="Print the current view JSON and exit (no GUI)")
    args = ap.parse_args(argv)
    if args.print_once:
        import json as _json

        print(_json.dumps(compute_view(), ensure_ascii=False))
        return 0
    build_and_run(refresh_s=args.refresh_s, alpha=args.alpha)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
