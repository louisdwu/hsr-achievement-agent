#!/usr/bin/env python3
"""HUD status strip for `pc_auto_story.py` (Windows tkinter).

⚠️ 仅限本地使用，不允许提交上游 PR（local-only; DO NOT include in upstream PRs）。

By default the strip is **embedded in the main-desktop taskbar itself**: it
snaps onto the blank segment between the pinned icons and the tray
(Shell_TrayWnd), the same height as the taskbar, topmost so the taskbar never
covers it. Drag the body to move it, drag its left/right edge to resize
(120-800 px); position + width persist to `cache/pc_bridge/story_hud_layout.json`.

If Shell_TrayWnd cannot be found (non-Windows / unusual shell), `--anchor
bottom` (default) falls back to a strip just above the taskbar and `--anchor
top` to the legacy overlay on the game window's top edge.

Runs as a detached process (spawned by `story_ctl start` via a session-aware
channel, or standalone: `python scripts/tools/story_hud.py`), refreshing every
second from `cache/pc_bridge/story_state.json`:

  - updated within 15s          -> green  自动剧情中 · step N · <action>
  - expired + recent auto stop  -> orange 已自动停止：<reason>（监工恢复中）
  - manual stop marker          -> red    已停止（人工）
  - no state file / watchdog off-> gray   监工未运行

In the taskbar the strip is clickable/draggable (no WS_EX_TRANSPARENT); the
fallback strip keeps click-through. Single line of short text (truncated with
an ellipsis when too long). Colors: green/gray/orange/red as above.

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
DEFAULT_LAYOUT_FILE = ROOT_DIR / "cache" / "pc_bridge" / "story_hud_layout.json"

HUD_FRESH_S = 15.0
HUD_COLORS = {
    "green": "#22c55e",
    "orange": "#f97316",
    "red": "#ef4444",
    "gray": "#9ca3af",
}
HUD_BG = "#101014"
# Slim strip: embedded in the taskbar by default, ~30 px in the fallback mode.
HUD_FONT = ("Microsoft YaHei UI", 12, "bold")
HUD_TEXT_MAX_LEN = 64
HUD_MUTEX_NAME = r"Local\StoryHUD_Mutex"
DEFAULT_ANCHOR = "bottom"
HUD_FALLBACK_TASKBAR_H = 48

TRAY_WINDOW_CLASS = "Shell_TrayWnd"
TRAY_NOTIFY_CLASS = "TrayNotifyWnd"
REBAR_CLASS = "ReBarWindow32"
HUD_WIDTH_MIN = 120
HUD_WIDTH_MAX = 800
HUD_WIDTH_DEFAULT = 420
HUD_RESIZE_EDGE_PX = 6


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


def _set_click_through(hwnd: int, *, click_through: bool = True) -> bool:
    """Apply WS_EX_LAYERED|WS_EX_TOOLWINDOW (+WS_EX_TRANSPARENT when click_through).

    The taskbar-embedded mode passes click_through=False so the strip can be
    dragged; the fallback strip keeps the pass-through overlay behavior.
    """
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
        extra = WS_EX_LAYERED | WS_EX_TOOLWINDOW
        if click_through:
            extra |= WS_EX_TRANSPARENT
        set_long(hwnd, GWL_EXSTYLE, style | extra)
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


# --- Taskbar embedding: find Shell_TrayWnd and its blank middle segment ---

def _new_rect():
    import ctypes

    class _RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    return _RECT()


def _rect_to_tuple(rect) -> tuple[int, int, int, int]:
    return (
        int(rect.left),
        int(rect.top),
        max(1, int(rect.right - rect.left)),
        max(1, int(rect.bottom - rect.top)),
    )


def find_taskbar_rect() -> tuple[int, int, int, int] | None:
    """(x, y, w, h) of the main-desktop taskbar (Shell_TrayWnd), or None."""
    import ctypes

    user32 = _user32()
    if user32 is None:
        return None
    try:
        hwnd = user32.FindWindowW(TRAY_WINDOW_CLASS, None)
        if not hwnd:
            return None
        rect = _new_rect()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        return _rect_to_tuple(rect)
    except Exception:
        return None


def find_taskbar_child_rects() -> tuple[tuple[int, int, int, int] | None, tuple[int, int, int, int] | None]:
    """(rebar_rect, tray_rect): pinned-icon area and tray/clock area of the taskbar."""
    import ctypes

    user32 = _user32()
    if user32 is None:
        return None, None
    try:
        hwnd = user32.FindWindowW(TRAY_WINDOW_CLASS, None)
        if not hwnd:
            return None, None
        out: list[tuple[int, int, int, int] | None] = []
        for cls in (REBAR_CLASS, TRAY_NOTIFY_CLASS):
            child = user32.FindWindowExW(hwnd, None, cls, None)
            if not child:
                out.append(None)
                continue
            child_rect = _new_rect()
            if user32.GetWindowRect(child, ctypes.byref(child_rect)):
                out.append(_rect_to_tuple(child_rect))
            else:
                out.append(None)
        return out[0], out[1]
    except Exception:
        return None, None


def decide_hud_anchor_mode(*, os_name: str, taskbar_rect: tuple[int, int, int, int] | None) -> str:
    """Pure decision: 'taskbar' when Shell_TrayWnd exists, else 'fallback'."""
    if os_name != "nt":
        return "fallback"
    return "taskbar" if taskbar_rect is not None else "fallback"


def clamp_hud_width(width: Any) -> int:
    """Width stays inside [HUD_WIDTH_MIN, HUD_WIDTH_MAX]."""
    try:
        w = int(width)
    except (TypeError, ValueError):
        return HUD_WIDTH_DEFAULT
    return max(HUD_WIDTH_MIN, min(HUD_WIDTH_MAX, w))


def clamp_taskbar_x(x: Any, taskbar_rect: tuple[int, int, int, int], hud_w: int) -> int:
    """Saved x clamped so the strip stays inside the taskbar rectangle."""
    tl, _tt, tw, _th = taskbar_rect
    try:
        value = int(x)
    except (TypeError, ValueError):
        value = tl
    return max(tl, min(tl + max(0, tw - max(1, int(hud_w))), value))


def default_taskbar_x(
    *,
    taskbar_rect: tuple[int, int, int, int],
    rebar_rect: tuple[int, int, int, int] | None = None,
    tray_rect: tuple[int, int, int, int] | None = None,
    hud_w: int = HUD_WIDTH_DEFAULT,
) -> int:
    """Center of the blank taskbar segment between the pinned icons and the tray.

    Falls back to the taskbar center when the children cannot be inspected or
    the blank segment is narrower than the strip.
    """
    tl, _tt, tw, _th = taskbar_rect
    hud_w = max(1, int(hud_w))
    left_bound = tl
    if rebar_rect is not None:
        left_bound = max(tl, rebar_rect[0] + rebar_rect[2])
    right_bound = tl + tw
    if tray_rect is not None:
        right_bound = min(tl + tw, tray_rect[0])
    blank = right_bound - left_bound
    if blank < hud_w:
        return tl + max(0, (tw - hud_w) // 2)
    return left_bound + (blank - hud_w) // 2


def load_hud_layout(path: pathlib.Path | str) -> dict[str, Any] | None:
    """Load persisted {"x", "width"}; None/invalid fields are dropped, width clamped."""
    payload = read_json_file(path)
    if payload is None:
        return None
    layout: dict[str, Any] = {}
    x = payload.get("x")
    if isinstance(x, int) and not isinstance(x, bool):
        layout["x"] = x
    width = payload.get("width")
    if isinstance(width, (int, float)) and not isinstance(width, bool):
        layout["width"] = clamp_hud_width(width)
    if not layout:
        return None
    return layout


def save_hud_layout(path: pathlib.Path | str, *, x: int, width: int) -> bool:
    """Persist {"x", "width"} (width clamped) to the layout JSON atomically."""
    try:
        path = pathlib.Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "x": int(x),
            "width": clamp_hud_width(width),
        }
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
        return True
    except Exception:
        return False


def build_and_run(*, refresh_s: float = 1.0, alpha: float = 0.85, anchor: str = DEFAULT_ANCHOR, layout_file: pathlib.Path | str = DEFAULT_LAYOUT_FILE) -> None:  # pragma: no cover - GUI loop
    """Create the strip and run the 1s refresh loop (never returns).

    Taskbar mode (Shell_TrayWnd found): embedded in the taskbar, height =
    taskbar height, draggable horizontally, resizable via left/right edge
    (120-800 px), layout persisted to `layout_file`. Fallback mode: click-
    through strip above the taskbar (`--anchor bottom`) or on the game window
    (`--anchor top`).
    """
    import tkinter as tk

    layout = load_hud_layout(layout_file) or {}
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
        padx=10,
        pady=4,
    )
    label.pack(fill="both", expand=True)

    root.update_idletasks()

    st: dict[str, Any] = {
        "style": "none",  # "none" | "through" | "solid"
        "dragging": False,
        "edge": None,
        "press_x": 0,
        "orig_x": 0,
        "orig_w": 0,
        "x": layout.get("x"),
        "w": layout.get("width"),
    }
    hwnd0 = root.winfo_id()

    def sync_style(desired: str) -> None:
        if st["style"] == desired:
            return
        apply_style(click_through=(desired == "through"))
        st["style"] = desired

    def apply_style(*, click_through: bool) -> None:
        try:
            user32 = _user32()
            if user32 is not None:
                parent = user32.GetParent(hwnd0)
                _set_click_through(parent or hwnd0, click_through=click_through)
        except Exception:
            pass

    def place_taskbar(tb: tuple[int, int, int, int]) -> None:
        tl, tt, tw, th = tb
        if st["w"] is None:
            st["w"] = HUD_WIDTH_DEFAULT
        if st["x"] is None:
            rebar, tray = find_taskbar_child_rects()
            st["x"] = default_taskbar_x(taskbar_rect=tb, rebar_rect=rebar, tray_rect=tray, hud_w=int(st["w"]))
        w = clamp_hud_width(st["w"])
        x = clamp_taskbar_x(st["x"], tb, w)
        st["x"], st["w"] = x, w
        root.geometry(f"{w}x{th}+{x}+{tt}")

    def place_fallback() -> None:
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
        root.geometry(f"{w}x{h}+{max(0, pos[0])}+{max(0, pos[1])}")

    def on_press(e) -> None:
        w = root.winfo_width()
        if e.x <= HUD_RESIZE_EDGE_PX:
            st["edge"] = "left"
        elif e.x >= w - HUD_RESIZE_EDGE_PX:
            st["edge"] = "right"
        else:
            st["edge"] = "body"
        st["dragging"] = True
        st["press_x"] = int(e.x_root)
        st["orig_x"] = root.winfo_x()
        st["orig_w"] = root.winfo_width()

    def on_drag(e) -> None:
        if not st["dragging"]:
            return
        try:
            dx = int(e.x_root) - int(st["press_x"])
        except Exception:
            return
        if st["edge"] == "body":
            tb = find_taskbar_rect()
            new_x = st["orig_x"] + dx
            if tb is not None:
                new_x = clamp_taskbar_x(new_x, tb, root.winfo_width())
            st["x"] = new_x
            root.geometry(f"+{max(0, new_x)}+{root.winfo_y()}")
        elif st["edge"] == "right":
            st["w"] = clamp_hud_width(st["orig_w"] + dx)
            root.geometry(f"{int(st['w'])}x{root.winfo_height()}+{root.winfo_x()}+{root.winfo_y()}")
        elif st["edge"] == "left":
            new_w = clamp_hud_width(st["orig_w"] - dx)
            st["x"] = st["orig_x"] + (st["orig_w"] - new_w)
            root.geometry(f"{new_w}x{root.winfo_height()}+{max(0, int(st['x']))}+{root.winfo_y()}")

    def on_release(e) -> None:
        if not st["dragging"]:
            return
        st["dragging"] = False
        st["edge"] = None
        st["x"] = root.winfo_x()
        st["w"] = root.winfo_width()
        save_hud_layout(layout_file, x=int(st["x"]), width=int(st["w"]))

    def on_hover(e) -> None:
        if st["dragging"]:
            return
        try:
            w = root.winfo_width()
            near_edge = e.x <= HUD_RESIZE_EDGE_PX or e.x >= w - HUD_RESIZE_EDGE_PX
            root.configure(cursor="sb_h_double_arrow" if near_edge else "hand2")
        except Exception:
            pass

    root.bind("<ButtonPress-1>", on_press)
    root.bind("<B1-Motion>", on_drag)
    root.bind("<ButtonRelease-1>", on_release)
    root.bind("<Motion>", on_hover)

    def tick() -> None:
        try:
            view = compute_view()
            label.configure(text=view["text"], fg=HUD_COLORS.get(view["color"], HUD_COLORS["gray"]))
            root.update_idletasks()
            if not st["dragging"]:
                tb = find_taskbar_rect()
                if tb is not None:
                    sync_style("solid")
                    place_taskbar(tb)
                else:
                    sync_style("through")
                    place_fallback()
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
        help="fallback placement only (used when Shell_TrayWnd is unavailable): bottom = strip above the taskbar (default); top = legacy overlay on the game window",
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
