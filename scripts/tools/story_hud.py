#!/usr/bin/env python3
"""HUD status strip for `pc_auto_story.py` (Windows tkinter, click-through).

⚠️ 仅限本地使用，不允许提交上游 PR（local-only; DO NOT include in upstream PRs）。

A borderless always-on-top semi-transparent tkinter strip. By default it sits
at the bottom-center of the primary monitor's work area, just above the
taskbar (`--anchor top` restores the old overlay on the top edge of the
StarRail game window). Runs as a detached process (spawned by
`story_ctl start` via a session-aware channel, or standalone:
`python scripts/tools/story_hud.py`), refreshing every second from
`cache/pc_bridge/story_state.json`:

  - updated within 15s          -> green  自动剧情中 · step N · <action>
  - expired + recent auto stop  -> orange 已自动停止：<reason>（监工恢复中）
  - manual stop marker          -> red    已停止（人工）
  - no state file / watchdog off-> gray   监工未运行

The strip is WS_EX_LAYERED|WS_EX_TRANSPARENT so clicks pass through, and a
single line of short text (truncated with an ellipsis when too long).

Single instance: guarded by the per-session named mutex `Local\\StoryHUD_Mutex`
(see acquire_hud_mutex) — a second instance in the same session exits at once.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import pathlib
import sys
import time
from typing import Any, Callable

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
# Slim strip pinned just above the taskbar (~28-36 px tall).
HUD_FONT = ("Microsoft YaHei UI", 12, "bold")
HUD_TEXT_MAX_LEN = 64
HUD_MUTEX_NAME = r"Local\StoryHUD_Mutex"
DEFAULT_ANCHOR = "bottom"
HUD_FALLBACK_TASKBAR_H = 48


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


def clamp_text(text: Any, limit: int = HUD_TEXT_MAX_LEN) -> str:
    """Single-line short text: truncate with an ellipsis when too long."""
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
        return {"text": clamp_text(f"自动剧情中 · step {step_lbl} · {action}"), "color": "green"}
    if manual_stop:
        return {"text": clamp_text("已停止（人工）"), "color": "red"}
    if state_payload is None or not watchdog_running:
        return {"text": clamp_text("监工未运行"), "color": "gray"}
    if isinstance(last_stop, dict) and not last_stop.get("ok", True):
        reason = _short(last_stop.get("reason") or "未知原因", 30)
        return {"text": clamp_text(f"已自动停止：{reason}（监工恢复中）"), "color": "orange"}
    return {"text": clamp_text("已停止"), "color": "gray"}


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


# --- Single instance guard (per-session named mutex) ---

ERROR_ALREADY_EXISTS = 183


def acquire_hud_mutex(
    name: str = HUD_MUTEX_NAME,
    *,
    create_mutex_fn: Callable[[str], tuple[int, int]] | None = None,
    close_fn: Callable[[int], None] | None = None,
) -> int | None:
    """Try to acquire the single-instance mutex; returns the handle, or None.

    Uses the per-session `Local\\` namespace: this machine runs several sessions
    (SSH/services in session 0, the main desktop in the console session). A
    `Global\\` mutex held by an invisible session-0 stray could block the visible
    desktop instance forever; `Local\\` guarantees at most one HUD per session —
    which is exactly one visible instance on the main desktop — while stray
    instances in other sessions remain collectable by the stop path.
    """
    import ctypes

    if create_mutex_fn is None:
        kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)

        def create_mutex_fn(n: str) -> tuple[int, int]:
            handle = kernel32.CreateMutexW(None, False, n)
            return int(handle), int(ctypes.get_last_error())

    if close_fn is None:
        kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)

        def close_fn(h: int) -> None:
            kernel32.CloseHandle(h)

    try:
        handle, last_error = create_mutex_fn(name)
    except Exception:
        return None
    if not handle:
        return None
    if last_error == ERROR_ALREADY_EXISTS:
        try:
            close_fn(handle)
        except Exception:
            pass
        return None
    return handle


def release_hud_mutex(handle: int | None, *, release_fn: Callable[[int], None] | None = None) -> None:
    """Release and close the mutex handle (best-effort; safe to call twice)."""
    if not handle:
        return
    try:
        if release_fn is not None:
            release_fn(handle)
            return
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
        kernel32.ReleaseMutex(handle)
        kernel32.CloseHandle(handle)
    except Exception:
        pass


# --- Placement ---

SPI_GETWORKAREA = 0x004F


def primary_work_area() -> tuple[int, int, int, int] | None:
    """(x, y, w, h) of the primary monitor work area (excludes the taskbar)."""
    import ctypes

    user32 = _user32()
    if user32 is None:
        return None

    class _RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    rect = _RECT()
    try:
        if not user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
            return None
    except Exception:
        return None
    return (
        int(rect.left),
        int(rect.top),
        max(1, int(rect.right - rect.left)),
        max(1, int(rect.bottom - rect.top)),
    )


def compute_hud_position(
    *,
    anchor: str,
    hud_w: int,
    hud_h: int,
    game_rect: tuple[int, int, int, int] | None,
    screen: tuple[int, int] | None,
    work_area: tuple[int, int, int, int] | None,
) -> tuple[int, int]:
    """Pure placement: bottom -> taskbar strip on the main desktop; top -> legacy overlay."""
    hud_w = max(1, int(hud_w))
    hud_h = max(1, int(hud_h))
    if anchor == "bottom":
        if work_area is not None:
            wx, wy, ww, wh = work_area
            return max(0, wx + (ww - hud_w) // 2), max(0, wy + wh - hud_h)
        if screen is not None:
            return max(0, (screen[0] - hud_w) // 2), max(0, screen[1] - hud_h - HUD_FALLBACK_TASKBAR_H)
        return 40, 40
    # anchor == "top": legacy behavior — top-center of the game window, else screen top.
    if game_rect is not None:
        gx, gy, gw, _gh = game_rect
        return int(gx + (gw - hud_w) / 2), int(gy + 8)
    if screen is not None:
        return max(0, (screen[0] - hud_w) // 2), 8
    return 40, 8


def build_and_run(*, refresh_s: float = 1.0, alpha: float = 0.85, anchor: str = DEFAULT_ANCHOR) -> None:  # pragma: no cover - GUI loop
    """Create the tkinter strip and run the 1s refresh loop (never returns)."""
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
        padx=14,
        pady=5,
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
            h = max(1, root.winfo_reqheight())
            pos = compute_hud_position(
                anchor=anchor,
                hud_w=w,
                hud_h=h,
                game_rect=find_game_window_rect(),
                screen=screen_size(),
                work_area=primary_work_area(),
            )
            root.geometry(f"+{max(0, pos[0])}+{max(0, pos[1])}")
        except Exception:
            pass
        root.after(max(100, int(refresh_s * 1000)), tick)

    tick()
    root.mainloop()


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="pc_auto_story HUD strip (local-only)")
    ap.add_argument("--refresh-s", type=float, default=1.0)
    ap.add_argument("--alpha", type=float, default=0.85)
    ap.add_argument(
        "--anchor",
        choices=("top", "bottom"),
        default=DEFAULT_ANCHOR,
        help="bottom = strip above the taskbar on the main desktop (default); top = legacy overlay on the game window",
    )
    ap.add_argument("--print-once", action="store_true", help="Print the current view JSON and exit (no GUI)")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.print_once:
        import json as _json

        print(_json.dumps(compute_view(), ensure_ascii=False))
        return 0
    mutex_handle = acquire_hud_mutex()
    if mutex_handle is None:
        print(f"story_hud: another instance already holds {HUD_MUTEX_NAME}; exiting.", file=sys.stderr)
        return 2
    try:
        build_and_run(refresh_s=args.refresh_s, alpha=args.alpha, anchor=args.anchor)
    finally:
        release_hud_mutex(mutex_handle)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
