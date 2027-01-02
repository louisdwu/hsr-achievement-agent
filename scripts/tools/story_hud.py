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

  - updated within 15s (running) -> green  自动剧情中 · step N · <action>
  - stopped / exception / stale  -> orange 已自动停止：<reason>（监工恢复中）
                                    or red 已停止：<reason>（监工未运行时）
  - manual stop marker           -> red    已停止（人工）
  - no state file / watchdog off -> gray   监工未运行

In the taskbar the strip is clickable/draggable (no WS_EX_TRANSPARENT); the
fallback strip keeps click-through. Text adapts to the actual strip width
(full detail when wide, compact label when narrow). Hover shows a detailed
tooltip; right-click opens a quick action menu.

Single instance: guarded by the per-session named mutex `Local\\StoryHUD_Mutex`
(see acquire_hud_mutex) — a second instance in the same session exits at once.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import traceback
from typing import Any, Callable

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_DIR = TOOLS_DIR.parent
ROOT_DIR = SCRIPTS_DIR.parent
for _p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import story_ctl as ctl  # noqa: E402

for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

DEFAULT_STATE_FILE = ROOT_DIR / "cache" / "pc_bridge" / "story_state.json"
DEFAULT_STORY_PID_FILE = ROOT_DIR / "cache" / "pc_bridge" / "story_ctl.pid"
DEFAULT_WATCHDOG_PID_FILE = ROOT_DIR / "cache" / "pc_bridge" / "story_watchdog.pid"
DEFAULT_WATCHDOG_STATE_FILE = ROOT_DIR / "cache" / "pc_bridge" / "story_watchdog_state.json"
DEFAULT_MANUAL_FLAG_FILE = ROOT_DIR / "cache" / "pc_bridge" / "manual_stop.flag"
DEFAULT_STOP_FILE = ROOT_DIR / "cache" / "pc_bridge" / "last_stop.json"
DEFAULT_LAYOUT_FILE = ROOT_DIR / "cache" / "pc_bridge" / "story_hud_layout.json"
DEFAULT_LOG_FILE = ROOT_DIR / "cache" / "pc_bridge" / "story_hud.log"
DEFAULT_AUTO_STORY_LOG_FILE = ROOT_DIR / "cache" / "pc_bridge" / "pc_auto_story.log"
DEFAULT_WATCHDOG_LOG_FILE = ROOT_DIR / "cache" / "pc_bridge" / "story_watchdog.log"
DEFAULT_STALL_DIR = ROOT_DIR / "cache" / "pc_bridge" / "stalls"

HUD_FRESH_S = 15.0
HUD_LAST_STOP_SKEW_S = 2.0
HUD_ERROR_LOG_INTERVAL_S = 60.0
HUD_TOOLTIP_DELAY_MS = 400
HUD_TOOLTIP_HINT = "拖条身移动 · 拖左右边缘改宽 · 右键菜单"

# Subtle, softer contrast palette tailored for dark Windows taskbar embedding.
HUD_COLORS = {
    "green": "#4ade80",
    "orange": "#fb923c",
    "red": "#f87171",
    "gray": "#a1a1aa",
}
HUD_DOT_COLORS = {
    "green": "#22c55e",
    "orange": "#f97316",
    "red": "#ef4444",
    "gray": "#71717a",
}
HUD_BG = "#16161c"
HUD_BORDER_IDLE = "#2a2a36"
HUD_BORDER_DRAG = "#60a5fa"
HUD_TOOLTIP_BG = "#1c1c24"
HUD_TOOLTIP_FG = "#e4e4e7"
HUD_TOOLTIP_BORDER = "#3f3f4e"
HUD_MENU_BG = "#1c1c24"
HUD_MENU_FG = "#e4e4e7"
HUD_MENU_ACTIVE_BG = "#2f3347"
HUD_MENU_ACTIVE_FG = "#ffffff"

# Slim strip: embedded in the taskbar by default, ~30 px in the fallback mode.
HUD_FONT = ("Microsoft YaHei UI", 11, "bold")
HUD_TOOLTIP_FONT = ("Microsoft YaHei UI", 9)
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
HUD_RESIZE_EDGE_PX = 9

# Win32 extended window style & Z-order constants (exposed for pure helpers & tests).
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

_STOP_STATE_KEYWORDS = ("stop", "stopped", "stopping", "exception", "error", "failed", "crash", "exited")
_STOP_ACTION_RE = re.compile(r"(?:^|[^a-z])(stop|stopped|stopping|exception|error|failed|crash|exited)(?:$|[^a-z])")
_STOP_REASON_TOKENS = (
    "stall-limit",
    "ui-stuck-limit",
    "max-steps",
    "max-minutes",
    "blocked-f-prompt",
    "target is not foreground",
    "manual_stop",
    "manual-stop",
    "empty/black/flat",
    "unsupported aspect ratio",
    "keyboardinterrupt",
)
_ERROR_REASON_RE = re.compile(
    r"(exception|error|crash|failed|timeout|foreground|stall-limit|ui-stuck-limit|blocked-f-prompt|empty/black/flat|unsupported aspect ratio)"
)


def read_json_file(path: pathlib.Path | str) -> dict[str, Any] | None:
    p = pathlib.Path(path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _parse_timestamp(
    payload: dict[str, Any] | None,
    keys: tuple[str, ...] = ("updated_at", "timestamp", "stopped_at"),
) -> float | None:
    if not isinstance(payload, dict):
        return None
    for key in keys:
        ts = payload.get(key)
        if not isinstance(ts, str) or not ts.strip():
            continue
        text = ts.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            continue
    return None


def _parse_updated_at(payload: dict[str, Any] | None) -> float | None:
    return _parse_timestamp(payload, keys=("updated_at",))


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


def auto_story_alive(
    pid_file: pathlib.Path | str = DEFAULT_STORY_PID_FILE,
    *,
    state_payload: dict[str, Any] | None = None,
    state_file: pathlib.Path | str = DEFAULT_STATE_FILE,
    pid_alive_fn: Callable[[int], bool] | None = None,
) -> bool | None:
    """Return True if story_state or pid_file tracks a live PID, False if tracked PID(s) are dead, else None."""
    alive_fn = ctl._pid_alive if pid_alive_fn is None else pid_alive_fn
    payload = read_json_file(state_file) if state_payload is None else state_payload
    saw_pid = False

    state_pid = payload.get("pid") if isinstance(payload, dict) else None
    if isinstance(state_pid, int) and not isinstance(state_pid, bool) and state_pid > 0:
        saw_pid = True
        if alive_fn(int(state_pid)):
            return True

    meta = ctl._read_pid_file(pathlib.Path(pid_file))
    meta_pid = meta.get("pid") if isinstance(meta, dict) else None
    if isinstance(meta_pid, int) and not isinstance(meta_pid, bool) and meta_pid > 0:
        saw_pid = True
        if meta_pid != state_pid and alive_fn(int(meta_pid)):
            return True

    return False if saw_pid else None


def _short(text: Any, limit: int = 42) -> str:
    s = str(text or "").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def clamp_text(text: Any, limit: int = HUD_TEXT_MAX_LEN) -> str:
    """Single-line short text: truncate with an ellipsis when too long."""
    s = str(text or "").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def truncate_hud_text(text: Any, limit: int = HUD_TEXT_MAX_LEN) -> str:
    """Backwards-compatible alias for `clamp_text`."""
    return clamp_text(text, limit=limit)


def format_stop_reason_short(reason: Any) -> str:
    """Map verbose stop/exception reasons to short Chinese HUD labels."""
    raw = " ".join(str(reason or "").split()).strip()
    if not raw:
        return "未知原因"
    low = raw.lower()
    if "target is not foreground" in low:
        return "窗口失焦"
    if "stall-limit" in low:
        return "卡墙上限"
    if "ui-stuck-limit" in low:
        return "界面卡住"
    if "max-steps" in low:
        return "步数上限"
    if "max-minutes" in low:
        return "时长上限"
    if "blocked-f-prompt" in low:
        return "安全拦截"
    if "manual_stop" in low or "manual-stop" in low:
        return "人工停止"
    if "empty/black/flat" in low:
        return "PCBridgeError:画面异常" if "pcbridgeerror" in low else "画面异常"
    if "unsupported aspect ratio" in low:
        return "分辨率不符"
    if "keyboardinterrupt" in low or "sigint" in low:
        return "手动中断"
    if low.startswith("exception:"):
        cleaned = raw[len("exception:") :].strip()
        return _short(cleaned or "异常退出", 30)
    return _short(raw, 30)


def _is_error_reason(text: Any) -> bool:
    low = str(text or "").lower()
    return bool(_ERROR_REASON_RE.search(low))


def _is_stopped_state_payload(payload: dict[str, Any] | None) -> bool:
    """True if story_state.json itself reports a stopped/error/exception status."""
    if not isinstance(payload, dict):
        return False
    for key in ("status", "state"):
        val = str(payload.get(key) or "").strip().lower()
        if val and any(kw in val for kw in _STOP_STATE_KEYWORDS):
            return True
    for key in ("reason", "action"):
        val = str(payload.get(key) or "").strip().lower()
        if not val:
            continue
        if _STOP_ACTION_RE.search(val):
            return True
        if any(tok in val for tok in _STOP_REASON_TOKENS):
            return True
    return False


def _last_stop_supersedes_state(
    state_payload: dict[str, Any] | None,
    last_stop: dict[str, Any] | None,
    *,
    skew_s: float = HUD_LAST_STOP_SKEW_S,
) -> bool:
    """True when last_stop.json timestamp is at/after story_state.json updated_at."""
    if not isinstance(last_stop, dict):
        return False
    ts_stop = _parse_timestamp(last_stop, keys=("timestamp", "updated_at", "stopped_at"))
    ts_state = _parse_timestamp(state_payload, keys=("updated_at", "timestamp"))
    if ts_stop is None or ts_state is None:
        return False
    return ts_stop >= ts_state - float(skew_s)


def _pick_stop_reason(
    state_payload: dict[str, Any] | None,
    last_stop: dict[str, Any] | None,
    *,
    prefer_last_stop: bool,
) -> tuple[str, bool]:
    """Return (raw_reason, is_clean_ok) for a stopped view."""
    payload_action = ""
    if isinstance(state_payload, dict):
        generic_vals = ("", "stop", "stopped", "stopping", "noop")
        for key in ("reason", "action", "status", "state"):
            cand = str(state_payload.get(key) or "").strip()
            if cand and cand.lower() not in generic_vals:
                payload_action = cand
                break
        if not payload_action:
            payload_action = str(
                state_payload.get("reason")
                or state_payload.get("action")
                or state_payload.get("status")
                or state_payload.get("state")
                or ""
            ).strip()
    stop_reason = ""
    has_stop_ok = False
    stop_ok = True
    if isinstance(last_stop, dict):
        stop_reason = str(last_stop.get("reason") or "").strip()
        if "ok" in last_stop:
            has_stop_ok = True
            stop_ok = bool(last_stop.get("ok"))

    generic_payload = payload_action.lower() in ("", "stop", "stopped", "stopping", "exception", "error", "noop")
    if stop_reason and (prefer_last_stop or generic_payload):
        is_ok = stop_ok if has_stop_ok else not _is_error_reason(stop_reason)
        return stop_reason, is_ok

    raw = payload_action or stop_reason or "未知原因"
    if has_stop_ok and (prefer_last_stop or not payload_action or generic_payload):
        is_ok = stop_ok
    else:
        is_ok = not _is_error_reason(raw)
    return raw, is_ok


def resolve_hud_view(
    *,
    state_payload: dict[str, Any] | None,
    state_age_s_value: float | None,
    manual_stop: bool,
    watchdog_running: bool,
    last_stop: dict[str, Any] | None,
    fresh_s: float = HUD_FRESH_S,
    auto_story_running: bool | None = None,
) -> dict[str, str]:
    """Pure HUD state mapping: returns {"text", "color"}."""
    if manual_stop:
        return {"text": clamp_text("已停止（人工）"), "color": "red"}

    is_fresh = state_payload is not None and state_age_s_value is not None and state_age_s_value <= fresh_s
    payload_stopped = _is_stopped_state_payload(state_payload)
    stop_supersedes = _last_stop_supersedes_state(state_payload, last_stop)

    if is_fresh:
        stopped_now = payload_stopped or (auto_story_running is False) or (stop_supersedes and auto_story_running is not True)
        if stopped_now:
            raw_reason, is_ok = _pick_stop_reason(
                state_payload,
                last_stop,
                prefer_last_stop=stop_supersedes or not payload_stopped,
            )
            short_reason = format_stop_reason_short(raw_reason)
            if is_ok:
                return {"text": clamp_text(f"已停止：{short_reason}"), "color": "gray"}
            if watchdog_running:
                return {"text": clamp_text(f"已自动停止：{short_reason}（监工恢复中）"), "color": "orange"}
            return {"text": clamp_text(f"已停止：{short_reason}"), "color": "red"}

        step = state_payload.get("step")
        step_lbl = str(step) if isinstance(step, (int, float)) else "-"
        action = _short(state_payload.get("action"))
        return {"text": clamp_text(f"自动剧情中 · step {step_lbl} · {action}"), "color": "green"}

    if state_payload is None or not watchdog_running:
        return {"text": clamp_text("监工未运行"), "color": "gray"}
    if isinstance(last_stop, dict) and not last_stop.get("ok", True):
        reason = format_stop_reason_short(last_stop.get("reason") or "未知原因")
        return {"text": clamp_text(f"已自动停止：{reason}（监工恢复中）"), "color": "orange"}
    if payload_stopped:
        raw_reason, is_ok = _pick_stop_reason(state_payload, last_stop, prefer_last_stop=False)
        if not is_ok and raw_reason.lower() not in ("noop", "stopped", "stop"):
            short_reason = format_stop_reason_short(raw_reason)
            return {"text": clamp_text(f"已自动停止：{short_reason}（监工恢复中）"), "color": "orange"}
    return {"text": clamp_text("已停止"), "color": "gray"}


def compute_view(
    *,
    state_file: pathlib.Path | str = DEFAULT_STATE_FILE,
    watchdog_pid_file: pathlib.Path | str = DEFAULT_WATCHDOG_PID_FILE,
    manual_flag_file: pathlib.Path | str = DEFAULT_MANUAL_FLAG_FILE,
    stop_file: pathlib.Path | str = DEFAULT_STOP_FILE,
    story_pid_file: pathlib.Path | str = DEFAULT_STORY_PID_FILE,
    now_s: float | None = None,
    auto_story_running: bool | None = None,
) -> dict[str, str]:
    state_payload = read_json_file(state_file)
    age = state_age_s(state_payload, now_s=now_s)
    running = (
        auto_story_alive(story_pid_file, state_payload=state_payload, state_file=state_file)
        if auto_story_running is None
        else auto_story_running
    )
    return resolve_hud_view(
        state_payload=state_payload,
        state_age_s_value=age,
        manual_stop=ctl.read_manual_stop_flag(manual_flag_file) is not None,
        watchdog_running=watchdog_alive(watchdog_pid_file),
        last_stop=ctl.read_last_stop(stop_file),
        auto_story_running=running,
    )


# --- Dynamic width-aware text fitting ---


def fit_hud_text(
    text: Any,
    max_px: int,
    measure_fn: Callable[[str], int],
    *,
    compact_text: str | None = None,
) -> str:
    """Fit text into `max_px` pixels using `measure_fn`.

    If `text` fits, return it verbatim. Otherwise, if `compact_text` is
    provided and fits, return `compact_text`; else binary-search the longest
    ellipsis-terminated prefix (of `compact_text` when provided, else `text`)
    that fits within `max_px`.
    """
    s = str(text or "").strip()
    budget = max(0, int(max_px))
    if not s:
        return ""
    if budget == 0:
        return ""
    if measure_fn(s) <= budget:
        return s

    compact = str(compact_text).strip() if compact_text is not None else ""
    if compact and measure_fn(compact) <= budget:
        return compact

    target = compact if compact else s
    ellipsis = "…"
    if measure_fn(ellipsis) > budget:
        return ""

    lo, hi = 0, len(target)
    best = ellipsis
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = target[:mid].rstrip() + ellipsis if mid < len(target) else target
        if measure_fn(candidate) <= budget:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def format_compact_hud_text(
    view: dict[str, str],
    *,
    state_payload: dict[str, Any] | None = None,
    last_stop: dict[str, Any] | None = None,
    manual_stop: bool = False,
    watchdog_running: bool = False,
) -> str:
    """Very short label for narrow (120-200px) taskbar strips."""
    color = view.get("color", "gray")
    if manual_stop or (color == "red" and "人工" in view.get("text", "")):
        return "人工停止"
    if color == "green":
        step = state_payload.get("step") if isinstance(state_payload, dict) else None
        step_lbl = str(step) if isinstance(step, (int, float)) else "-"
        return f"跑图中 #{step_lbl}"
    if color in ("orange", "red"):
        raw_reason, _is_ok = _pick_stop_reason(state_payload, last_stop, prefer_last_stop=True)
        if raw_reason and raw_reason != "未知原因":
            return _short(format_stop_reason_short(raw_reason), 10)
        return "已停止"
    if not watchdog_running or "监工未运行" in view.get("text", ""):
        return "未运行"
    return "已停止"


def build_hud_text_variants(
    view: dict[str, str],
    *,
    state_payload: dict[str, Any] | None = None,
    last_stop: dict[str, Any] | None = None,
    manual_stop: bool = False,
    watchdog_running: bool = False,
    resume_count: int | None = None,
) -> tuple[str, str, str]:
    """Return (wide_text, standard_text, compact_text) for adaptive rendering."""
    standard = str(view.get("text") or "").strip()
    compact = format_compact_hud_text(
        view,
        state_payload=state_payload,
        last_stop=last_stop,
        manual_stop=manual_stop,
        watchdog_running=watchdog_running,
    )
    color = view.get("color", "gray")
    if color == "green" and isinstance(state_payload, dict):
        step = state_payload.get("step")
        step_lbl = str(step) if isinstance(step, (int, float)) else "-"
        action = str(state_payload.get("action") or "").strip()
        parts = [f"自动剧情中 · step {step_lbl}"]
        if action:
            parts.append(action)
        quest = str(state_payload.get("quest_title") or "").strip()
        if quest:
            parts.append(quest)
        if isinstance(resume_count, int) and resume_count > 0:
            parts.append(f"恢复{resume_count}次")
        wide = " · ".join(parts)
        return wide, standard, compact
    if color in ("orange", "red") and not manual_stop:
        raw_reason, _is_ok = _pick_stop_reason(state_payload, last_stop, prefer_last_stop=True)
        short_reason = format_stop_reason_short(raw_reason)
        if color == "orange":
            wide = f"已自动停止：{short_reason}（监工恢复中）"
        else:
            wide = f"已停止：{short_reason}"
        if isinstance(last_stop, dict) and last_stop.get("timestamp"):
            ts_txt = str(last_stop["timestamp"]).strip()
            if "T" in ts_txt:
                ts_txt = ts_txt.split("T", 1)[1][:8]
            wide = f"{wide} · {ts_txt}"
        return wide, standard, compact
    return standard, standard, compact


def pick_hud_display_text(
    view: dict[str, str],
    max_px: int,
    measure_fn: Callable[[str], int],
    *,
    state_payload: dict[str, Any] | None = None,
    last_stop: dict[str, Any] | None = None,
    manual_stop: bool = False,
    watchdog_running: bool = False,
    resume_count: int | None = None,
) -> str:
    """Choose the richest text variant that fits cleanly inside `max_px`."""
    wide, standard, compact = build_hud_text_variants(
        view,
        state_payload=state_payload,
        last_stop=last_stop,
        manual_stop=manual_stop,
        watchdog_running=watchdog_running,
        resume_count=resume_count,
    )
    budget = max(0, int(max_px))
    if wide and measure_fn(wide) <= budget:
        return wide
    if standard and measure_fn(standard) <= budget:
        return standard
    if budget >= 190:
        return fit_hud_text(standard or wide, budget, measure_fn)
    return fit_hud_text(standard or wide, budget, measure_fn, compact_text=compact)


# --- Tooltip & menu helpers ---


def read_watchdog_resume_count(
    state_file: pathlib.Path | str = DEFAULT_WATCHDOG_STATE_FILE,
    log_files: tuple[pathlib.Path | str, ...] = (DEFAULT_AUTO_STORY_LOG_FILE, DEFAULT_WATCHDOG_LOG_FILE),
) -> int | None:
    """Read latest watchdog recovery count from state JSON or recent log tail."""
    meta = read_json_file(state_file)
    if isinstance(meta, dict):
        for key in ("resume_count", "recoveries"):
            val = meta.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                return val

    for lf in log_files:
        p = pathlib.Path(lf)
        if not p.is_file():
            continue
        try:
            with p.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                read_len = min(size, 65536)
                fh.seek(max(0, size - read_len))
                chunk = fh.read().decode("utf-8", errors="ignore")
        except Exception:
            continue
        for line in reversed(chunk.splitlines()):
            line = line.strip()
            if not line.startswith("{") or '"watchdog"' not in line or '"auto_resume"' not in line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if (
                isinstance(rec, dict)
                and rec.get("kind") == "watchdog"
                and rec.get("event") == "auto_resume"
                and isinstance(rec.get("resume_count"), int)
                and not isinstance(rec.get("resume_count"), bool)
            ):
                return int(rec["resume_count"])
    return None


def format_tooltip_text(
    *,
    view: dict[str, str],
    state_payload: dict[str, Any] | None = None,
    last_stop: dict[str, Any] | None = None,
    watchdog_running: bool = False,
    resume_count: int | None = None,
    manual_stop: bool = False,
    auto_story_running: bool | None = None,
) -> str:
    """Pure formatter for the full, untruncated hover tooltip."""
    lines: list[str] = []
    status_line = str(view.get("text") or "").strip() or "未知状态"
    if isinstance(state_payload, dict):
        st_name = str(state_payload.get("state") or state_payload.get("status") or "").strip()
        action = str(state_payload.get("action") or "").strip()
        if st_name or action:
            detail_parts = []
            if st_name:
                detail_parts.append(f"状态: {st_name}")
            if action:
                detail_parts.append(f"动作: {action}")
            lines.append(status_line)
            lines.append(" · ".join(detail_parts))
        else:
            lines.append(status_line)
    else:
        lines.append(status_line)

    # Counters (prefer state_payload, fall back to last_stop).
    step = state_payload.get("step") if isinstance(state_payload, dict) else None
    if step is None and isinstance(last_stop, dict):
        step = last_stop.get("steps_run")
    skips = state_payload.get("skip_clicks") if isinstance(state_payload, dict) else None
    if skips is None and isinstance(last_stop, dict):
        skips = last_stop.get("skip_clicks")
    recoveries = state_payload.get("recoveries") if isinstance(state_payload, dict) else None
    if recoveries is None and isinstance(last_stop, dict):
        recoveries = last_stop.get("recoveries")
    counter_parts = [
        f"步数: {step if step is not None else '-'}",
        f"跳过: {skips if skips is not None else '-'}",
        f"恢复: {recoveries if recoveries is not None else '-'}",
    ]
    if auto_story_running is not None:
        counter_parts.append(f"主进程: {'运行中' if auto_story_running else '未运行'}")
    lines.append(" · ".join(counter_parts))

    quest = None
    if isinstance(state_payload, dict) and state_payload.get("quest_title"):
        quest = str(state_payload["quest_title"]).strip()
    elif isinstance(last_stop, dict) and last_stop.get("quest_title"):
        quest = str(last_stop["quest_title"]).strip()
    if quest:
        lines.append(f"任务: {quest}")

    if isinstance(last_stop, dict) and (last_stop.get("reason") or last_stop.get("timestamp")):
        reason = str(last_stop.get("reason") or "").strip()
        ts = str(last_stop.get("timestamp") or "").strip()
        stop_parts = []
        if reason:
            stop_parts.append(reason)
        if ts:
            stop_parts.append(ts)
        lines.append(f"最近停机: {' @ '.join(stop_parts)}")

    wd_status = "运行中" if watchdog_running else "未运行"
    if manual_stop:
        wd_status += "（人工停止标志存在）"
    if isinstance(resume_count, int) and not isinstance(resume_count, bool):
        wd_status += f" · 监工恢复计数: {resume_count}"
    lines.append(f"监工: {wd_status}")

    lines.append(HUD_TOOLTIP_HINT)
    return "\n".join(lines)


def resolve_open_target(
    kind: str,
    *,
    log_file: pathlib.Path | str = DEFAULT_AUTO_STORY_LOG_FILE,
    watchdog_log_file: pathlib.Path | str = DEFAULT_WATCHDOG_LOG_FILE,
    stall_dir: pathlib.Path | str = DEFAULT_STALL_DIR,
) -> pathlib.Path:
    """Resolve existing file/dir path to open from the HUD context menu."""
    log_p = pathlib.Path(log_file)
    wd_log_p = pathlib.Path(watchdog_log_file)
    stall_p = pathlib.Path(stall_dir)
    if kind == "log":
        if log_p.is_file():
            return log_p
        if wd_log_p.is_file():
            return wd_log_p
        return log_p.parent
    if kind == "stalls":
        if stall_p.is_dir():
            return stall_p
        return stall_p.parent
    return log_p.parent


def _open_path_in_os(path: pathlib.Path) -> None:
    """Best-effort open a file or directory using the OS default handler."""
    target = path if path.exists() else path.parent
    if os.name == "nt":
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])


# --- Rate-limited exception logger ---


class ThrottledErrorLogger:
    """Append HUD exceptions to a log file, rate-limited per unique error key."""

    def __init__(
        self,
        log_path: pathlib.Path | str = DEFAULT_LOG_FILE,
        *,
        interval_s: float = HUD_ERROR_LOG_INTERVAL_S,
    ) -> None:
        self.log_path = pathlib.Path(log_path)
        self.interval_s = float(interval_s)
        self._last_logged: dict[str, float] = {}

    def log(self, context: str, exc: BaseException, *, now_s: float | None = None) -> bool:
        now = time.time() if now_s is None else float(now_s)
        key = f"{context}:{type(exc).__name__}:{str(exc)[:120]}"
        last = self._last_logged.get(key)
        if last is not None and (now - last) < self.interval_s:
            return False
        self._last_logged[key] = now
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                ts = datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds")
            except (OSError, OverflowError, ValueError):
                ts = f"{now:.1f}"
            tb = "".join(traceback.format_exception_only(type(exc), exc)).strip()
            line = f"[{ts}] [{context}] {tb}\n"
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
            return True
        except Exception:
            return False


# --- Win32 helpers (best-effort; only used inside the tkinter UI process) ---

GAME_WINDOW_CLASS = "UnityWndClass"
GAME_WINDOW_TITLES = ("崩坏：星穹铁道", "Honkai: Star Rail")


def _configure_user32(user32: Any) -> Any:
    """Declare 64-bit-safe ctypes argtypes/restype on user32 functions (idempotent)."""
    import ctypes

    if user32 is None:
        return None
    specs = (
        ("FindWindowW", [ctypes.c_wchar_p, ctypes.c_wchar_p], ctypes.c_void_p),
        ("FindWindowExW", [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p], ctypes.c_void_p),
        ("GetParent", [ctypes.c_void_p], ctypes.c_void_p),
        ("GetWindowRect", [ctypes.c_void_p, ctypes.c_void_p], ctypes.c_int),
        ("GetWindowLongPtrW", [ctypes.c_void_p, ctypes.c_int], ctypes.c_ssize_t),
        ("SetWindowLongPtrW", [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t], ctypes.c_ssize_t),
        ("GetWindowLongW", [ctypes.c_void_p, ctypes.c_int], ctypes.c_long),
        ("SetWindowLongW", [ctypes.c_void_p, ctypes.c_int, ctypes.c_long], ctypes.c_long),
        (
            "SetWindowPos",
            [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint],
            ctypes.c_int,
        ),
        ("IsWindowVisible", [ctypes.c_void_p], ctypes.c_int),
        ("SystemParametersInfoW", [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint], ctypes.c_int),
        ("GetSystemMetrics", [ctypes.c_int], ctypes.c_int),
    )
    for name, argtypes, restype in specs:
        fn = getattr(user32, name, None)
        if fn is None:
            continue
        try:
            fn.argtypes = argtypes
            fn.restype = restype
        except Exception:
            pass
    return user32


def _configure_kernel32(kernel32: Any) -> Any:
    """Declare 64-bit-safe ctypes argtypes/restype on kernel32 mutex helpers."""
    import ctypes

    if kernel32 is None:
        return None
    specs = (
        ("CreateMutexW", [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p], ctypes.c_void_p),
        ("ReleaseMutex", [ctypes.c_void_p], ctypes.c_int),
        ("CloseHandle", [ctypes.c_void_p], ctypes.c_int),
    )
    for name, argtypes, restype in specs:
        fn = getattr(kernel32, name, None)
        if fn is None:
            continue
        try:
            fn.argtypes = argtypes
            fn.restype = restype
        except Exception:
            pass
    return kernel32


def _user32():
    import ctypes

    try:
        return _configure_user32(ctypes.windll.user32)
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


def compute_ex_style(style: int, *, click_through: bool) -> int:
    """Pure Win32 extended-style calculation for solid vs click-through modes.

    Always sets WS_EX_LAYERED | WS_EX_TOOLWINDOW. Adds WS_EX_TRANSPARENT when
    `click_through=True`, and explicitly clears it when `click_through=False`
    so switching back to solid mode restores dragging.
    """
    base = int(style) | WS_EX_LAYERED | WS_EX_TOOLWINDOW
    if click_through:
        return base | WS_EX_TRANSPARENT
    return base & ~WS_EX_TRANSPARENT


def _resolve_target_hwnd(hwnd0: int, *, user32: Any = None) -> tuple[int, int]:
    """Return (target_hwnd, parent_hwnd) using 64-bit-safe GetParent."""
    if user32 is None:
        user32 = _user32()
    parent = 0
    if user32 is not None and hwnd0:
        try:
            parent = int(user32.GetParent(hwnd0) or 0)
        except Exception:
            parent = 0
    return (parent or int(hwnd0 or 0)), parent


def ensure_topmost(
    hwnd: int,
    *,
    x: int | None = None,
    y: int | None = None,
    w: int | None = None,
    h: int | None = None,
    user32: Any = None,
    frame_changed: bool = False,
) -> bool:
    """Keep `hwnd` above the taskbar (HWND_TOPMOST) and visible without stealing focus."""
    if user32 is None:
        user32 = _user32()
    if user32 is None or not hwnd:
        return False
    flags = SWP_NOACTIVATE | SWP_SHOWWINDOW
    if frame_changed:
        flags |= SWP_FRAMECHANGED
    if x is None or y is None or w is None or h is None:
        flags |= SWP_NOMOVE | SWP_NOSIZE
        px, py, pw, ph = 0, 0, 0, 0
    else:
        px, py, pw, ph = int(x), int(y), max(1, int(w)), max(1, int(h))
    try:
        set_pos = getattr(user32, "SetWindowPos", None)
        if set_pos is None:
            return False
        return bool(set_pos(hwnd, HWND_TOPMOST, px, py, pw, ph, flags))
    except Exception:
        return False


def _get_window_ex_style(hwnd: int, *, user32: Any = None) -> int | None:
    if user32 is None:
        user32 = _user32()
    if user32 is None or not hwnd:
        return None
    get_long = getattr(user32, "GetWindowLongPtrW", None) or getattr(user32, "GetWindowLongW", None)
    if get_long is None:
        return None
    try:
        return int(get_long(hwnd, GWL_EXSTYLE))
    except Exception:
        return None


def _set_click_through(hwnd: int, *, click_through: bool = True, user32: Any = None) -> bool:
    """Apply WS_EX_LAYERED|WS_EX_TOOLWINDOW (+WS_EX_TRANSPARENT when click_through).

    The taskbar-embedded mode passes click_through=False so the strip can be
    dragged; the fallback strip keeps the pass-through overlay behavior.
    """
    if user32 is None:
        user32 = _user32()
    if user32 is None or not hwnd:
        return False
    get_long = getattr(user32, "GetWindowLongPtrW", None) or getattr(user32, "GetWindowLongW", None)
    set_long = getattr(user32, "SetWindowLongPtrW", None) or getattr(user32, "SetWindowLongW", None)
    if get_long is None or set_long is None:
        return False
    try:
        style = int(get_long(hwnd, GWL_EXSTYLE))
        new_style = compute_ex_style(style, click_through=click_through)
        set_long(hwnd, GWL_EXSTYLE, new_style)
        ensure_topmost(hwnd, user32=user32, frame_changed=True)
        return True
    except Exception:
        return False


def query_window_diag(hwnd: int, *, user32: Any = None) -> dict[str, Any]:
    """Best-effort Win32 diagnostic snapshot (rect, visible, ex_style) for `hwnd`."""
    import ctypes

    if user32 is None:
        user32 = _user32()
    out: dict[str, Any] = {"rect": None, "visible": None, "ex_style": None}
    if user32 is None or not hwnd:
        return out
    try:
        rect = _new_rect()
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            out["rect"] = _rect_to_tuple(rect)
    except Exception:
        pass
    try:
        is_vis = getattr(user32, "IsWindowVisible", None)
        if is_vis is not None:
            out["visible"] = bool(is_vis(hwnd))
    except Exception:
        pass
    out["ex_style"] = _get_window_ex_style(hwnd, user32=user32)
    return out


def format_startup_diag_line(
    *,
    hwnd: int,
    parent: int,
    rect: tuple[int, int, int, int] | None,
    tb: tuple[int, int, int, int] | None,
    visible: bool | None,
    ex_style: int | None,
    python_exe: str | None = None,
    ts: str | None = None,
) -> str:
    """Single-line startup diagnostic log entry written once after initial placement."""
    if ts is None:
        try:
            ts = datetime.now().astimezone().isoformat(timespec="seconds")
        except (OSError, OverflowError, ValueError):
            ts = f"{time.time():.1f}"
    exe = sys.executable if python_exe is None else python_exe
    rect_str = f"({rect[0]},{rect[1]},{rect[2]},{rect[3]})" if rect is not None else "None"
    tb_str = f"({tb[0]},{tb[1]},{tb[2]},{tb[3]})" if tb is not None else "None"
    ex_str = f"0x{int(ex_style) & 0xFFFFFFFF:x}" if ex_style is not None else "None"
    return (
        f"[{ts}] [startup] started hwnd={hex(int(hwnd))} parent={hex(int(parent))} "
        f"rect={rect_str} tb={tb_str} visible={visible} ex_style={ex_str} python={exe}\n"
    )


def append_hud_log_line(log_path: pathlib.Path | str, line: str) -> bool:
    """Best-effort UTF-8 append to `story_hud.log`."""
    try:
        p = pathlib.Path(log_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(line if line.endswith("\n") else line + "\n")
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
        kernel32 = _configure_kernel32(ctypes.WinDLL("kernel32.dll", use_last_error=True))

        def create_mutex_fn(n: str) -> tuple[int, int]:
            handle = kernel32.CreateMutexW(None, False, n)
            return int(handle or 0), int(ctypes.get_last_error())

    if close_fn is None:
        kernel32 = _configure_kernel32(ctypes.WinDLL("kernel32.dll", use_last_error=True))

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

        kernel32 = _configure_kernel32(ctypes.WinDLL("kernel32.dll", use_last_error=True))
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


def compute_resized_bounds(
    edge: str,
    orig_x: int,
    orig_w: int,
    dx: int,
    taskbar_rect: tuple[int, int, int, int] | None,
) -> tuple[int, int]:
    """Pure drag/resize calculation clamped to width limits and taskbar bounds.

    Returns (new_x, new_w). When `taskbar_rect` is given, guarantees
    `tl <= new_x` and `new_x + new_w <= tl + tw`, with width clamped to
    `[HUD_WIDTH_MIN, HUD_WIDTH_MAX]` (or `tw` if the taskbar itself is narrower).
    """
    orig_x = int(orig_x)
    orig_w = int(orig_w)
    dx = int(dx)

    if edge == "right":
        if taskbar_rect is None:
            return orig_x, clamp_hud_width(orig_w + dx)
        tl, _tt, tw, _th = taskbar_rect
        tr = tl + max(1, tw)
        min_w = min(HUD_WIDTH_MIN, max(1, tw))
        x = max(tl, min(tr - min_w, orig_x))
        max_w = min(HUD_WIDTH_MAX, tr - x)
        new_w = max(min(min_w, max_w), min(max_w, orig_w + dx))
        return x, new_w

    if edge == "left":
        if taskbar_rect is None:
            new_w = clamp_hud_width(orig_w - dx)
            return orig_x + (orig_w - new_w), new_w
        tl, _tt, tw, _th = taskbar_rect
        tr = tl + max(1, tw)
        min_w = min(HUD_WIDTH_MIN, max(1, tw))
        orig_right = max(tl + min_w, min(tr, orig_x + orig_w))
        max_w = min(HUD_WIDTH_MAX, orig_right - tl)
        new_w = max(min(min_w, max_w), min(max_w, orig_w - dx))
        new_x = orig_right - new_w
        return new_x, new_w

    # edge == "body" (move horizontally)
    w = clamp_hud_width(orig_w)
    if taskbar_rect is None:
        return orig_x + dx, w
    tl, _tt, tw, _th = taskbar_rect
    w = min(w, max(1, tw))
    return clamp_taskbar_x(orig_x + dx, taskbar_rect, w), w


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


def build_and_run(
    *,
    refresh_s: float = 1.0,
    alpha: float = 0.88,
    anchor: str = DEFAULT_ANCHOR,
    layout_file: pathlib.Path | str = DEFAULT_LAYOUT_FILE,
    log_file: pathlib.Path | str = DEFAULT_LOG_FILE,
) -> None:  # pragma: no cover - GUI loop
    """Create the strip and run the 1s refresh loop (never returns).

    Taskbar mode (Shell_TrayWnd found): embedded in the taskbar, height =
    taskbar height, draggable horizontally, resizable via left/right edge
    (120-800 px), layout persisted to `layout_file`. Fallback mode: click-
    through strip above the taskbar (`--anchor bottom`) or on the game window
    (`--anchor top`).
    """
    import tkinter as tk
    import tkinter.font as tkfont

    err_logger = ThrottledErrorLogger(log_file, interval_s=HUD_ERROR_LOG_INTERVAL_S)
    layout = load_hud_layout(layout_file) or {}
    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    try:
        root.attributes("-alpha", float(alpha))
    except Exception:
        pass
    root.configure(bg=HUD_BG)

    hud_font = tkfont.Font(root=root, family=HUD_FONT[0], size=HUD_FONT[1], weight=HUD_FONT[2])

    container = tk.Frame(
        root,
        bg=HUD_BG,
        highlightthickness=1,
        highlightbackground=HUD_BORDER_IDLE,
        highlightcolor=HUD_BORDER_IDLE,
        bd=0,
    )
    container.pack(fill="both", expand=True)

    status_bar = tk.Frame(container, bg=HUD_DOT_COLORS["gray"], width=4, bd=0)
    status_bar.pack(side="left", fill="y")

    dot_canvas = tk.Canvas(container, width=14, height=14, bg=HUD_BG, highlightthickness=0, bd=0)
    dot_canvas.pack(side="left", padx=(6, 0))
    dot_oval = dot_canvas.create_oval(3, 3, 11, 11, fill=HUD_DOT_COLORS["gray"], outline="")

    label = tk.Label(
        container,
        text="监工启动中…",
        font=hud_font,
        fg=HUD_COLORS["gray"],
        bg=HUD_BG,
        anchor="w",
        padx=6,
        pady=2,
    )
    label.pack(side="left", fill="both", expand=True)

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
        "menu_open": False,
        "tooltip_after": None,
        "tooltip_win": None,
        "view": {"text": "监工启动中…", "color": "gray"},
        "state_payload": None,
        "last_stop": None,
        "manual_stop": False,
        "menu_ref": None,
        "watchdog_running": False,
        "auto_story_running": None,
        "resume_count": None,
        "startup_logged": False,
    }
    hwnd0 = root.winfo_id()

    def _set_border(color: str) -> None:
        try:
            container.configure(highlightbackground=color, highlightcolor=color)
        except Exception:
            pass

    def _measure_px(text: str) -> int:
        try:
            return int(hud_font.measure(text))
        except Exception:
            return len(text) * 12

    def _update_label_text(width_px: int | None = None) -> None:
        w = int(width_px) if width_px is not None else int(st["w"] or root.winfo_width() or HUD_WIDTH_DEFAULT)
        # Reserve space for borders (2) + accent bar (4) + dot (20) + label padding (14).
        avail_px = max(24, w - 40)
        view = st["view"]
        color_key = view.get("color", "gray")
        text_fg = HUD_COLORS.get(color_key, HUD_COLORS["gray"])
        dot_fg = HUD_DOT_COLORS.get(color_key, HUD_DOT_COLORS["gray"])
        shown = pick_hud_display_text(
            view,
            avail_px,
            _measure_px,
            state_payload=st["state_payload"],
            last_stop=st["last_stop"],
            manual_stop=bool(st["manual_stop"]),
            watchdog_running=bool(st["watchdog_running"]),
            resume_count=st["resume_count"],
        )
        label.configure(text=shown, fg=text_fg)
        status_bar.configure(bg=dot_fg)
        dot_canvas.itemconfigure(dot_oval, fill=dot_fg)

    def sync_style(desired: str) -> None:
        if st["style"] == desired:
            return
        apply_style(click_through=(desired == "through"))
        st["style"] = desired

    def _ensure_tk_visible() -> None:
        if st["dragging"] or st["menu_open"]:
            return
        try:
            if root.state() in ("withdrawn", "iconic"):
                root.deiconify()
        except Exception:
            pass
        try:
            root.attributes("-topmost", True)
            root.lift()
        except Exception:
            pass

    def apply_style(*, click_through: bool) -> None:
        try:
            user32 = _user32()
            if user32 is not None:
                target, _parent = _resolve_target_hwnd(hwnd0, user32=user32)
                _set_click_through(target, click_through=click_through, user32=user32)
        except Exception as exc:
            err_logger.log("apply_style", exc)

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
        root.update_idletasks()
        if not st["menu_open"]:
            _ensure_tk_visible()
            target, _parent = _resolve_target_hwnd(hwnd0)
            ensure_topmost(target, x=x, y=tt, w=w, h=th)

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
        px, py = max(0, pos[0]), max(0, pos[1])
        root.geometry(f"{w}x{h}+{px}+{py}")
        root.update_idletasks()
        if not st["menu_open"]:
            _ensure_tk_visible()
            target, _parent = _resolve_target_hwnd(hwnd0)
            ensure_topmost(target, x=px, y=py, w=w, h=h)

    # --- Tooltip ---

    def hide_tooltip(_e=None) -> None:
        after_id = st.get("tooltip_after")
        if after_id is not None:
            st["tooltip_after"] = None
            try:
                root.after_cancel(after_id)
            except Exception:
                pass
        win = st.get("tooltip_win")
        if win is not None:
            st["tooltip_win"] = None
            try:
                win.destroy()
            except Exception:
                pass

    def show_tooltip() -> None:
        st["tooltip_after"] = None
        if st["dragging"] or st["menu_open"]:
            return
        try:
            body = format_tooltip_text(
                view=st["view"],
                state_payload=st["state_payload"],
                last_stop=st["last_stop"],
                watchdog_running=bool(st["watchdog_running"]),
                resume_count=st["resume_count"],
                manual_stop=bool(st["manual_stop"]),
                auto_story_running=st["auto_story_running"],
            )
            win = tk.Toplevel(root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.configure(bg=HUD_TOOLTIP_BORDER)
            lbl = tk.Label(
                win,
                text=body,
                justify="left",
                anchor="w",
                font=HUD_TOOLTIP_FONT,
                bg=HUD_TOOLTIP_BG,
                fg=HUD_TOOLTIP_FG,
                padx=10,
                pady=7,
            )
            lbl.pack(padx=1, pady=1)
            win.update_idletasks()
            tw = win.winfo_reqwidth()
            th = win.winfo_reqheight()
            rx = root.winfo_rootx()
            ry = root.winfo_rooty()
            rw = root.winfo_width()
            scr = screen_size()
            x = rx + max(0, (rw - tw) // 2)
            if scr is not None:
                x = max(4, min(scr[0] - tw - 4, x))
            y = ry - th - 6
            if y < 4:
                y = ry + root.winfo_height() + 6
            win.geometry(f"+{x}+{y}")
            st["tooltip_win"] = win
        except Exception as exc:
            err_logger.log("show_tooltip", exc)

    def schedule_tooltip(_e=None) -> None:
        if st["dragging"] or st["menu_open"]:
            return
        if st.get("tooltip_win") is not None or st.get("tooltip_after") is not None:
            return
        try:
            st["tooltip_after"] = root.after(HUD_TOOLTIP_DELAY_MS, show_tooltip)
        except Exception:
            pass

    # --- Context menu actions ---

    def _run_bg(name: str, fn: Callable[[], Any]) -> None:
        def worker() -> None:
            try:
                fn()
            except Exception as exc:
                err_logger.log(name, exc)
            finally:
                try:
                    root.after(150, tick_once_refresh)
                except Exception:
                    pass

        threading.Thread(target=worker, daemon=True, name=f"story_hud_{name}").start()

    def menu_stop_manual() -> None:
        def action() -> None:
            ctl.write_manual_stop_flag(DEFAULT_MANUAL_FLAG_FILE, source="story_hud_menu")
            ctl.stop_auto_story(
                hud_process_lister=lambda: [],
                schtasks_cleanup_fn=lambda: {"ok": True, "skipped": "hud_menu"},
            )

        _run_bg("menu_stop_manual", action)

    def menu_start_resume() -> None:
        def action() -> None:
            ctl.clear_manual_stop_flag(DEFAULT_MANUAL_FLAG_FILE)
            ctl.start_auto_story(start_hud=False, start_watchdog=True)

        _run_bg("menu_start_resume", action)

    def menu_open_log() -> None:
        try:
            _open_path_in_os(resolve_open_target("log"))
        except Exception as exc:
            err_logger.log("menu_open_log", exc)

    def menu_open_stalls() -> None:
        try:
            _open_path_in_os(resolve_open_target("stalls"))
        except Exception as exc:
            err_logger.log("menu_open_stalls", exc)

    def menu_reset_center() -> None:
        try:
            tb = find_taskbar_rect()
            st["w"] = HUD_WIDTH_DEFAULT
            if tb is not None:
                rebar, tray = find_taskbar_child_rects()
                st["x"] = default_taskbar_x(
                    taskbar_rect=tb, rebar_rect=rebar, tray_rect=tray, hud_w=HUD_WIDTH_DEFAULT
                )
                place_taskbar(tb)
                save_hud_layout(layout_file, x=int(st["x"]), width=int(st["w"]))
                _update_label_text(int(st["w"]))
            else:
                st["x"] = None
                place_fallback()
        except Exception as exc:
            err_logger.log("menu_reset_center", exc)

    def menu_quit() -> None:
        hide_tooltip()
        try:
            root.destroy()
        except Exception:
            pass

    menu = tk.Menu(
        root,
        tearoff=0,
        bg=HUD_MENU_BG,
        fg=HUD_MENU_FG,
        activebackground=HUD_MENU_ACTIVE_BG,
        activeforeground=HUD_MENU_ACTIVE_FG,
        bd=1,
    )
    st["menu_ref"] = menu
    menu.add_command(label="停止自动剧情（人工）", command=menu_stop_manual)
    menu.add_command(label="继续 / 启动自动剧情", command=menu_start_resume)
    menu.add_separator()
    menu.add_command(label="打开运行日志", command=menu_open_log)
    menu.add_command(label="打开卡点截图目录", command=menu_open_stalls)
    menu.add_separator()
    menu.add_command(label="重置到任务栏居中", command=menu_reset_center)
    menu.add_command(label="退出 HUD", command=menu_quit)

    def on_right_click(e) -> None:
        if st["dragging"] or st["menu_ref"] is None:
            return
        hide_tooltip()
        st["menu_open"] = True
        try:
            menu.tk_popup(int(e.x_root), int(e.y_root))
        except Exception as exc:
            err_logger.log("context_menu", exc)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass
            st["menu_open"] = False

    # --- Drag & resize ---

    def _rel_x(e) -> int:
        try:
            return int(e.x_root) - int(root.winfo_rootx())
        except Exception:
            return int(getattr(e, "x", 0))

    def on_press(e) -> None:
        hide_tooltip()
        w = max(1, root.winfo_width())
        rx = _rel_x(e)
        if rx <= HUD_RESIZE_EDGE_PX:
            st["edge"] = "left"
        elif rx >= w - HUD_RESIZE_EDGE_PX:
            st["edge"] = "right"
        else:
            st["edge"] = "body"
        st["dragging"] = True
        st["press_x"] = int(e.x_root)
        st["orig_x"] = root.winfo_x()
        st["orig_w"] = w
        _set_border(HUD_BORDER_DRAG)

    def on_drag(e) -> None:
        if not st["dragging"]:
            return
        try:
            dx = int(e.x_root) - int(st["press_x"])
        except Exception:
            return
        edge = str(st["edge"] or "body")
        tb = find_taskbar_rect()
        new_x, new_w = compute_resized_bounds(edge, int(st["orig_x"]), int(st["orig_w"]), dx, tb)
        st["x"] = new_x
        st["w"] = new_w
        if tb is None and edge == "body":
            root.geometry(f"+{max(0, new_x)}+{root.winfo_y()}")
        else:
            y = tb[1] if tb is not None else root.winfo_y()
            h = tb[3] if tb is not None else root.winfo_height()
            root.geometry(f"{new_w}x{h}+{new_x}+{y}")
            _update_label_text(new_w)

    def on_release(_e) -> None:
        if not st["dragging"]:
            return
        st["dragging"] = False
        st["edge"] = None
        _set_border(HUD_BORDER_IDLE)
        st["x"] = root.winfo_x()
        st["w"] = clamp_hud_width(root.winfo_width())
        save_hud_layout(layout_file, x=int(st["x"]), width=int(st["w"]))
        _update_label_text(int(st["w"]))

    def on_hover(e) -> None:
        if st["dragging"]:
            return
        try:
            w = max(1, root.winfo_width())
            rx = _rel_x(e)
            near_edge = rx <= HUD_RESIZE_EDGE_PX or rx >= w - HUD_RESIZE_EDGE_PX
            cursor = "sb_h_double_arrow" if near_edge else "hand2"
            root.configure(cursor=cursor)
            container.configure(cursor=cursor)
            label.configure(cursor=cursor)
            status_bar.configure(cursor=cursor)
            dot_canvas.configure(cursor=cursor)
        except Exception:
            pass

    for widget in (root, container, status_bar, dot_canvas, label):
        widget.bind("<ButtonPress-1>", on_press)
        widget.bind("<B1-Motion>", on_drag)
        widget.bind("<ButtonRelease-1>", on_release)
        widget.bind("<Motion>", on_hover)
        widget.bind("<Button-3>", on_right_click)
        widget.bind("<Enter>", schedule_tooltip)
        widget.bind("<Leave>", hide_tooltip)

    def _refresh_state_and_ui() -> None:
        state_payload = read_json_file(DEFAULT_STATE_FILE)
        last_stop = ctl.read_last_stop(DEFAULT_STOP_FILE)
        manual_stop = ctl.read_manual_stop_flag(DEFAULT_MANUAL_FLAG_FILE) is not None
        wd_running = watchdog_alive(DEFAULT_WATCHDOG_PID_FILE)
        story_running = auto_story_alive(
            DEFAULT_STORY_PID_FILE,
            state_payload=state_payload,
            state_file=DEFAULT_STATE_FILE,
        )
        resume_count = read_watchdog_resume_count()
        age = state_age_s(state_payload)
        view = resolve_hud_view(
            state_payload=state_payload,
            state_age_s_value=age,
            manual_stop=manual_stop,
            watchdog_running=wd_running,
            last_stop=last_stop,
            auto_story_running=story_running,
        )
        st["view"] = view
        st["state_payload"] = state_payload
        st["last_stop"] = last_stop
        st["manual_stop"] = manual_stop
        st["watchdog_running"] = wd_running
        st["auto_story_running"] = story_running
        st["resume_count"] = resume_count

        tb: tuple[int, int, int, int] | None = None
        if not st["dragging"]:
            tb = find_taskbar_rect()
            if tb is not None:
                sync_style("solid")
                place_taskbar(tb)
            else:
                sync_style("through")
                place_fallback()
        _update_label_text()
        root.update_idletasks()
        if not st["startup_logged"]:
            st["startup_logged"] = True
            target, parent = _resolve_target_hwnd(hwnd0)
            diag = query_window_diag(target)
            append_hud_log_line(
                log_file,
                format_startup_diag_line(
                    hwnd=hwnd0,
                    parent=parent,
                    rect=diag["rect"],
                    tb=tb,
                    visible=diag["visible"],
                    ex_style=diag["ex_style"],
                ),
            )

    def tick_once_refresh() -> None:
        try:
            _refresh_state_and_ui()
        except Exception as exc:
            err_logger.log("refresh", exc)

    def tick() -> None:
        try:
            _refresh_state_and_ui()
        except Exception as exc:
            err_logger.log("tick", exc)
        root.after(max(100, int(refresh_s * 1000)), tick)

    tick()
    root.mainloop()


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="pc_auto_story HUD strip (local-only)")
    ap.add_argument("--refresh-s", type=float, default=1.0)
    ap.add_argument("--alpha", type=float, default=0.88)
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

        if sys.stdout is not None:
            print(_json.dumps(compute_view(), ensure_ascii=False))
        return 0
    mutex_handle = acquire_hud_mutex()
    if mutex_handle is None:
        if sys.stderr is not None:
            try:
                print(f"story_hud: another instance already holds {HUD_MUTEX_NAME}; exiting.", file=sys.stderr)
            except Exception:
                pass
        return 2
    try:
        build_and_run(refresh_s=args.refresh_s, alpha=args.alpha, anchor=args.anchor)
    finally:
        release_hud_mutex(mutex_handle)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
