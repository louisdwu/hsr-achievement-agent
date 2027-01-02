#!/usr/bin/env python3
"""Lightweight supervisor control CLI for `pc_auto_story.py` + `pc_bridge`.

⚠️ 仅限本地使用，不允许提交上游 PR（local-only; DO NOT include in upstream PRs）。

Reduces online LLM screenshot spam and token cost:
  - `status`: pure JSON snapshot (bridge / auto_story / last_stop / audit), no image capture
  - `sheet`: capture 1..4 frames (or offline `--images`) into one 960x540 2x2 JPEG + compact JSON
  - `start` / `stop` / `neutral`: safe lifecycle control (never kills StarRail.exe / Stelle.exe)
  - `watch`: silent polling until exit / bridge disconnect / input_enabled=false / audit stall / timeout
  - `watchdog start|stop|status`: auto-resume watchdog lifecycle (`story_watchdog.py`)

Usage:
  python scripts/tools/story_ctl.py status
  python scripts/tools/story_ctl.py status --audit-dir path/to/audit
  python scripts/tools/story_ctl.py sheet --count 4 --interval-s 2.0
  python scripts/tools/story_ctl.py sheet --images a.jpg b.jpg c.jpg d.jpg --out out.jpg
  python scripts/tools/story_ctl.py start --max-steps 300 --max-minutes 30
  python scripts/tools/story_ctl.py stop
  python scripts/tools/story_ctl.py neutral
  python scripts/tools/story_ctl.py watch --interval-s 15 --stall-warn-s 90 --max-minutes 30
  python scripts/tools/story_ctl.py watchdog status
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
import pathlib
import re
import signal
from statistics import median
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFont

TOOLS_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_DIR = TOOLS_DIR.parent
ROOT_DIR = SCRIPTS_DIR.parent
for _p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from backends import pc_bridge as pcb  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

CREATE_NO_WINDOW_FLAG = 0x08000000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87


def _no_window_kwargs(os_name: str | None = None) -> dict[str, int]:
    """Return subprocess creationflags to suppress console windows on Windows."""
    name = os.name if os_name is None else os_name
    if name == "nt":
        return {"creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW_FLAG))}
    return {}

DEFAULT_CACHE_DIR = ROOT_DIR / "cache" / "pc_bridge"
DEFAULT_STOP_FILE = DEFAULT_CACHE_DIR / "last_stop.json"
DEFAULT_SHEET_FILE = DEFAULT_CACHE_DIR / "watchdog_sheet.jpg"
DEFAULT_PID_FILE = DEFAULT_CACHE_DIR / "story_ctl.pid"
DEFAULT_LOG_FILE = DEFAULT_CACHE_DIR / "pc_auto_story.log"
DEFAULT_STATE_FILE = DEFAULT_CACHE_DIR / "story_state.json"
DEFAULT_MANUAL_FLAG_FILE = DEFAULT_CACHE_DIR / "manual_stop.flag"
DEFAULT_WATCHDOG_PID_FILE = DEFAULT_CACHE_DIR / "story_watchdog.pid"
DEFAULT_WATCHDOG_LOG_FILE = DEFAULT_CACHE_DIR / "story_watchdog.log"
DEFAULT_HUD_LOG_FILE = DEFAULT_CACHE_DIR / "story_hud.log"
DEFAULT_AUDIT_DIR = pathlib.Path(
    r"D:\Documents\Lumine2-9070GRE\standalone\windows-rocm-dev5\results\logs\audit"
)
PC_AUTO_STORY_PATH = TOOLS_DIR / "pc_auto_story.py"
STORY_HUD_PATH = TOOLS_DIR / "story_hud.py"
STORY_WATCHDOG_PATH = TOOLS_DIR / "story_watchdog.py"

PROTECTED_PROCESS_NAMES = ("starrail", "stelle")
PYTHON_NAME_RE = re.compile(r"^(?:pythonw?(?:\d+(?:\.\d+)*)?|py)(?:\.exe)?$", re.IGNORECASE)
AUDIT_TAIL_MAX_BYTES = 512 * 1024
AUDIT_WINDOW_LINES = 50
AUDIT_RECENT_COUNT = 5
STALL_DELTA_MIN = 2.0
SLOW_DELTA_MIN = 8.0
DELTA_THUMB_SIZE = (160, 90)
SHEET_DEFAULT_SIZE = (960, 540)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _atomic_write_bytes(path: pathlib.Path, data: bytes) -> None:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: pathlib.Path, payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(path, raw)


def write_story_state_file(
    path: pathlib.Path | str | None = DEFAULT_STATE_FILE,
    *,
    state: str | None,
    step: int | None = None,
    action: str | None = None,
    pid: int | None = None,
    source: str = "story_ctl",
) -> None:
    """Write the HUD state JSON consumed by `story_hud.py` (best-effort)."""
    if path is None:
        return
    try:
        payload = {
            "state": state,
            "step": int(step) if step is not None else None,
            "action": str(action) if action is not None else None,
            "pid": int(pid) if pid is not None else None,
            "source": source,
            "updated_at": _now_iso(),
        }
        _atomic_write_json(pathlib.Path(path), payload)
    except Exception:
        pass


def write_manual_stop_flag(path: pathlib.Path | str = DEFAULT_MANUAL_FLAG_FILE, *, source: str = "story_ctl") -> None:
    try:
        _atomic_write_json(pathlib.Path(path), {"timestamp": _now_iso(), "source": source})
    except Exception:
        pass


def read_manual_stop_flag(path: pathlib.Path | str = DEFAULT_MANUAL_FLAG_FILE) -> dict[str, Any] | None:
    p = pathlib.Path(path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"timestamp": None, "source": "unknown"}
    except Exception:
        return {"timestamp": None, "source": "unknown"}


def clear_manual_stop_flag(path: pathlib.Path | str = DEFAULT_MANUAL_FLAG_FILE) -> bool:
    p = pathlib.Path(path)
    try:
        if p.is_file():
            p.unlink()
            return True
    except OSError:
        pass
    return False


def append_watchdog_log(path: pathlib.Path | str, payload: dict[str, Any]) -> None:
    """Append one JSON line to the shared pc_auto_story log (best-effort)."""
    try:
        p = pathlib.Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _emit_json(payload: dict[str, Any], *, indent: int | None = None) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=indent), flush=True)


def _is_protected_name(text: str) -> bool:
    low = str(text or "").lower()
    return any(tok in low for tok in PROTECTED_PROCESS_NAMES)


def _is_python_name(name: str) -> bool:
    base = os.path.basename(str(name or "").strip())
    return bool(PYTHON_NAME_RE.match(base))


def _is_tool_cmdline(cmdline: str, name: str = "", script_name: str = "pc_auto_story.py") -> bool:
    if not cmdline:
        return False
    low = cmdline.lower()
    if "story_ctl.py" in low:
        return False
    token = re.escape(str(script_name or "").lower())
    if not token:
        return False
    if name and _is_protected_name(name):
        return False
    if name and not _is_python_name(name):
        return False
    # Ensure the script appears as a script path/token, not an arbitrary substring in args like grep.
    return bool(re.search(rf'(?:^|[\s"\\/]){token}(?:$|[\s"])', cmdline, re.IGNORECASE))


def _is_auto_story_cmdline(cmdline: str, name: str = "") -> bool:
    return _is_tool_cmdline(cmdline, name, "pc_auto_story.py")


def _parse_entry_epoch(entry: dict[str, Any]) -> float | None:
    epoch_ms = entry.get("epoch_ms")
    if isinstance(epoch_ms, (int, float)):
        return float(epoch_ms) / 1000.0
    ts = entry.get("ts")
    if isinstance(ts, str) and ts.strip():
        text = ts.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            return None
    return None


def summarize_bridge_status(
    client: pcb.PCBridgeClient | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
) -> dict[str, Any]:
    """Query `pc_bridge` status without grabbing any screenshot."""
    cli = client or pcb.PCBridgeClient(host=host, port=port, caller="hsr-agent/story_ctl")
    h, p = pcb.endpoint(host or cli.host, port if port is not None else cli.port)
    try:
        st = cli.status()
    except Exception as exc:
        return {
            "ok": False,
            "endpoint": f"{h}:{p}",
            "input_enabled": None,
            "resolution": None,
            "pid": None,
            "cursor": None,
            "error": str(exc),
        }

    details = st.get("details") if isinstance(st.get("details"), dict) else {}
    target = st.get("target") if isinstance(st.get("target"), dict) else {}
    w = details.get("width", target.get("width"))
    h_px = details.get("height", target.get("height"))
    resolution = [int(w), int(h_px)] if (w is not None and h_px is not None) else None

    cursor_raw = details.get("cursor")
    cursor: list[int] | None = None
    if isinstance(cursor_raw, (list, tuple)) and len(cursor_raw) == 2:
        try:
            cursor = [int(cursor_raw[0]), int(cursor_raw[1])]
        except (TypeError, ValueError):
            cursor = None

    pid_raw = target.get("pid")
    try:
        pid = int(pid_raw) if pid_raw is not None else None
    except (TypeError, ValueError):
        pid = None

    return {
        "ok": bool(st.get("ok", True)),
        "endpoint": f"{h}:{p}",
        "input_enabled": st.get("input_enabled"),
        "resolution": resolution,
        "pid": pid,
        "cursor": cursor,
    }


def list_tool_processes(script_name: str = "pc_auto_story.py") -> list[dict[str, Any]] | None:
    """Return running `<script_name>` processes, or None if OS inspection is unavailable."""
    own_pid = os.getpid()
    ps_token = re.escape(script_name).replace("\\.", "\\.")
    try:
        if os.name == "nt":
            ps_script = (
                "$ErrorActionPreference='Stop';"
                "Get-CimInstance Win32_Process | "
                f"Where-Object {{ $_.CommandLine -and $_.CommandLine -match '{ps_token}' "
                "-and $_.Name -match '^(pythonw?(\\d+(\\.\\d+)*)?|py)\\.exe$' } | "
                "Select-Object ProcessId,Name,CommandLine,"
                "@{Name='StartedAt';Expression={if($_.CreationDate){$_.CreationDate.ToUniversalTime().ToString('o')}else{$null}}} | "
                "ConvertTo-Json -Compress"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8.0,
                **_no_window_kwargs(),
            )
            if proc.returncode != 0:
                return None
            raw = (proc.stdout or "").strip()
            if not raw:
                return []
            parsed = json.loads(raw)
            rows = parsed if isinstance(parsed, list) else [parsed]
            out: list[dict[str, Any]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                pid = row.get("ProcessId")
                name = str(row.get("Name") or "")
                cmdline = str(row.get("CommandLine") or "")
                if not isinstance(pid, int) or pid == own_pid:
                    continue
                if not _is_tool_cmdline(cmdline, name, script_name):
                    continue
                out.append(
                    {
                        "pid": pid,
                        "name": name,
                        "started_at": row.get("StartedAt"),
                        "cmdline": cmdline,
                    }
                )
            return out

        proc_dir = pathlib.Path("/proc")
        if not proc_dir.is_dir():
            return None
        out = []
        boot_time = _linux_boot_time()
        clk_tck = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        for entry in proc_dir.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == own_pid:
                continue
            try:
                raw_cmd = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            if not raw_cmd:
                continue
            parts = [p.decode("utf-8", errors="replace") for p in raw_cmd.split(b"\x00") if p]
            if not parts:
                continue
            name = os.path.basename(parts[0])
            cmdline = " ".join(parts)
            if not _is_tool_cmdline(cmdline, name, script_name):
                continue
            started_at = _linux_proc_started_at(entry / "stat", boot_time, clk_tck)
            out.append(
                {
                    "pid": pid,
                    "name": name,
                    "started_at": started_at,
                    "cmdline": cmdline,
                }
            )
        return out
    except Exception:
        return None


def list_auto_story_processes() -> list[dict[str, Any]] | None:
    """Return running `pc_auto_story.py` processes, or None if OS inspection is unavailable."""
    return list_tool_processes("pc_auto_story.py")


def list_hud_processes() -> list[dict[str, Any]] | None:
    return list_tool_processes("story_hud.py")


def list_watchdog_processes() -> list[dict[str, Any]] | None:
    return list_tool_processes("story_watchdog.py")


def _linux_boot_time() -> float | None:
    try:
        for line in pathlib.Path("/proc/stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except Exception:
        pass
    return None


def _linux_proc_started_at(stat_path: pathlib.Path, boot_time: float | None, clk_tck: int) -> str | None:
    if boot_time is None or clk_tck <= 0:
        return None
    try:
        text = stat_path.read_text(encoding="utf-8")
        end_comm = text.rfind(")")
        if end_comm < 0:
            return None
        fields = text[end_comm + 2 :].split()
        # Field index 19 after comm corresponds to starttime (field 22 overall).
        start_ticks = int(fields[19])
        ts = boot_time + (start_ticks / float(clk_tck))
        return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
    except Exception:
        return None


def summarize_auto_story(
    process_lister: Callable[[], list[dict[str, Any]] | None] = list_auto_story_processes,
) -> dict[str, Any] | None:
    procs = process_lister()
    if procs is None:
        return None
    if not procs:
        return {
            "running": False,
            "pid": None,
            "started_at": None,
            "cmdline": None,
            "count": 0,
            "processes": [],
        }
    primary = procs[0]
    return {
        "running": True,
        "pid": primary.get("pid"),
        "started_at": primary.get("started_at"),
        "cmdline": primary.get("cmdline"),
        "count": len(procs),
        "processes": procs,
    }


def read_last_stop(stop_file: pathlib.Path | str | None = None) -> dict[str, Any] | None:
    path = pathlib.Path(stop_file) if stop_file else DEFAULT_STOP_FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _resolve_audit_jsonl(audit_dir: pathlib.Path | str | None) -> pathlib.Path:
    if audit_dir:
        p = pathlib.Path(audit_dir)
        if p.suffix.lower() == ".jsonl":
            return p
        return p / "activity.jsonl"
    return DEFAULT_AUDIT_DIR / "activity.jsonl"


def summarize_audit(
    audit_dir: pathlib.Path | str | None = None,
    *,
    recent_n: int = AUDIT_RECENT_COUNT,
    window_n: int = AUDIT_WINDOW_LINES,
    now_s: float | None = None,
) -> dict[str, Any] | None:
    path = _resolve_audit_jsonl(audit_dir)
    if not path.is_file():
        return None
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > AUDIT_TAIL_MAX_BYTES:
                f.seek(size - AUDIT_TAIL_MAX_BYTES)
                chunk = f.read()
                nl = chunk.find(b"\n")
                if nl >= 0:
                    chunk = chunk[nl + 1 :]
            else:
                chunk = f.read()
    except OSError:
        return None

    entries: list[dict[str, Any]] = []
    for raw_line in chunk.decode("utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            entries.append(obj)

    if not entries:
        return None

    window = entries[-max(1, int(window_n)) :]
    timestamps = [t for t in (_parse_entry_epoch(e) for e in window) if t is not None]
    gaps = [
        max(0.0, timestamps[i] - timestamps[i - 1])
        for i in range(1, len(timestamps))
    ]
    ref_now = time.time() if now_s is None else float(now_s)
    idle_s = round(max(0.0, ref_now - timestamps[-1]), 2) if timestamps else None
    max_gap_s = round(max(gaps), 2) if gaps else None
    median_gap_s = round(float(median(gaps)), 2) if gaps else None

    recent = []
    for e in entries[-max(1, int(recent_n)) :]:
        recent.append(
            {
                "ts": e.get("ts"),
                "component": e.get("component"),
                "event": e.get("event"),
                "caller": e.get("caller"),
                "summary": str(e.get("summary") or "")[:160],
            }
        )

    return {
        "path": str(path),
        "window_count": len(window),
        "last_ts": entries[-1].get("ts"),
        "max_gap_s": max_gap_s,
        "median_gap_s": median_gap_s,
        "idle_s": idle_s,
        "recent": recent,
    }


def summarize_watchdog(
    pid_file: pathlib.Path | str = DEFAULT_WATCHDOG_PID_FILE,
    process_lister: Callable[[], list[dict[str, Any]] | None] = list_watchdog_processes,
    manual_flag_file: pathlib.Path | str = DEFAULT_MANUAL_FLAG_FILE,
) -> dict[str, Any]:
    """Summarize story_watchdog.py process state from pid file + process list."""
    pid_meta = _read_pid_file(pathlib.Path(pid_file))
    procs = process_lister() if process_lister is not None else None
    running = bool(procs)
    pid: int | None = None
    started_at = pid_meta.get("started_at") if isinstance(pid_meta, dict) else None
    cmdline: str | None = None
    if procs:
        primary = procs[0]
        pid = primary.get("pid")
        cmdline = primary.get("cmdline")
    elif isinstance(pid_meta, dict) and isinstance(pid_meta.get("pid"), int):
        if _pid_alive(int(pid_meta["pid"])):
            running = True
            pid = int(pid_meta["pid"])
    return {
        "running": running,
        "pid": pid,
        "started_at": started_at,
        "cmdline": cmdline,
        "pid_file": str(pid_file),
        "manual_stop": read_manual_stop_flag(manual_flag_file) is not None,
    }


def collect_status(
    *,
    client: pcb.PCBridgeClient | None = None,
    host: str | None = None,
    port: int | None = None,
    audit_dir: pathlib.Path | str | None = None,
    stop_file: pathlib.Path | str | None = None,
    process_lister: Callable[[], list[dict[str, Any]] | None] = list_auto_story_processes,
    now_s: float | None = None,
) -> dict[str, Any]:
    return {
        "timestamp": _now_iso(),
        "bridge": summarize_bridge_status(client=client, host=host, port=port),
        "auto_story": summarize_auto_story(process_lister=process_lister),
        "watchdog": summarize_watchdog(),
        "last_stop": read_last_stop(stop_file),
        "audit": summarize_audit(audit_dir, now_s=now_s),
    }


def _fit_image_to_cell(im: Image.Image, cell_w: int, cell_h: int) -> Image.Image:
    rgb = im.convert("RGB")
    if rgb.size == (cell_w, cell_h):
        return rgb
    scale = min(cell_w / max(1, rgb.width), cell_h / max(1, rgb.height))
    new_w = max(1, int(round(rgb.width * scale)))
    new_h = max(1, int(round(rgb.height * scale)))
    resized = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (cell_w, cell_h), (24, 24, 28))
    ox = (cell_w - new_w) // 2
    oy = (cell_h - new_h) // 2
    canvas.paste(resized, (ox, oy))
    return canvas


def _frame_delta_array(im: Image.Image) -> np.ndarray:
    small = im.convert("RGB").resize(DELTA_THUMB_SIZE, Image.Resampling.BILINEAR)
    return np.asarray(small, dtype=np.float32)


def _compute_verdict(deltas: list[float], frame_count: int, stall_delta: float = STALL_DELTA_MIN) -> str:
    if frame_count < 2 or not deltas:
        return "single_frame"
    max_d = max(deltas)
    if max_d < stall_delta:
        return "static"
    if max_d < SLOW_DELTA_MIN:
        return "slow_change"
    return "moving"


def build_contact_sheet(
    frames: list[dict[str, Any]],
    out_path: pathlib.Path | str = DEFAULT_SHEET_FILE,
    *,
    width: int = SHEET_DEFAULT_SIZE[0],
    height: int = SHEET_DEFAULT_SIZE[1],
    stall_delta: float = STALL_DELTA_MIN,
    mode: str = "live",
) -> dict[str, Any]:
    """Render up to 4 frames into a single 2x2 JPEG contact sheet and return compact metadata."""
    if not frames:
        raise ValueError("at least one frame is required to build contact sheet")
    selected = frames[-4:] if len(frames) > 4 else list(frames)

    total_w = max(200, int(width))
    total_h = max(120, int(height))
    cell_w = total_w // 2
    cell_h = total_h // 2
    sheet = Image.new("RGB", (total_w, total_h), (18, 18, 22))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()

    prev_arr: np.ndarray | None = None
    frame_meta: list[dict[str, Any]] = []
    deltas: list[float] = []

    for slot in range(4):
        gx = (slot % 2) * cell_w
        gy = (slot // 2) * cell_h
        if slot < len(selected):
            item = selected[slot]
            im = item["image"]
            ts = str(item.get("timestamp") or _now_iso())
            short_ts = ts[11:19] if len(ts) >= 19 and "T" in ts else ts[:19]
            arr = _frame_delta_array(im)
            if prev_arr is None:
                delta: float | None = None
                delta_lbl = ""
            else:
                delta = round(float(np.mean(np.abs(arr - prev_arr))), 2)
                deltas.append(delta)
                delta_lbl = f" d={delta:.1f}"
            prev_arr = arr

            cell = _fit_image_to_cell(im, cell_w, cell_h)
            sheet.paste(cell, (gx, gy))
            label = f"#{slot + 1} {short_ts}{delta_lbl}"
            # Draw high-contrast dark label strip at top-left of the cell
            bar_w = min(cell_w - 8, max(96, len(label) * 7 + 12))
            draw.rectangle((gx + 4, gy + 4, gx + 4 + bar_w, gy + 22), fill=(12, 12, 16))
            draw.text((gx + 9, gy + 7), label, fill=(240, 244, 248), font=font)
            frame_meta.append(
                {
                    "index": slot + 1,
                    "timestamp": ts,
                    "source": item.get("source"),
                    "delta": delta,
                }
            )
        else:
            draw.rectangle((gx, gy, gx + cell_w - 1, gy + cell_h - 1), fill=(26, 26, 32))
            draw.text((gx + 10, gy + 10), f"#{slot + 1} (empty)", fill=(120, 124, 134), font=font)

    # Subtle grid dividers
    draw.line((cell_w, 0, cell_w, total_h), fill=(52, 56, 66), width=1)
    draw.line((0, cell_h, total_w, cell_h), fill=(52, 56, 66), width=1)

    target = pathlib.Path(out_path)
    buf = __import__("io").BytesIO()
    sheet.save(buf, format="JPEG", quality=85)
    _atomic_write_bytes(target, buf.getvalue())

    max_delta = round(max(deltas), 2) if deltas else None
    mean_delta = round(sum(deltas) / len(deltas), 2) if deltas else None
    verdict = _compute_verdict(deltas, len(selected), stall_delta=stall_delta)
    return {
        "ok": True,
        "mode": mode,
        "path": str(target),
        "timestamp": _now_iso(),
        "size": [total_w, total_h],
        "frame_count": len(selected),
        "max_delta": max_delta,
        "mean_delta": mean_delta,
        "stalled": (max_delta < stall_delta) if max_delta is not None else False,
        "verdict": verdict,
        "frames": frame_meta,
    }


def capture_sheet(
    *,
    count: int = 4,
    interval_s: float = 2.0,
    out_path: pathlib.Path | str = DEFAULT_SHEET_FILE,
    width: int = SHEET_DEFAULT_SIZE[0],
    height: int = SHEET_DEFAULT_SIZE[1],
    stall_delta: float = STALL_DELTA_MIN,
    client: pcb.PCBridgeClient | None = None,
    host: str | None = None,
    port: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    cli = client or pcb.PCBridgeClient(host=host, port=port, caller="hsr-agent/story_ctl")
    n = max(1, min(4, int(count)))
    frames: list[dict[str, Any]] = []
    for i in range(n):
        im = cli.capture_pil_image()
        frames.append({"image": im, "timestamp": _now_iso(), "source": "pc_bridge"})
        if i + 1 < n and interval_s > 0:
            sleep_fn(float(interval_s))
    return build_contact_sheet(
        frames,
        out_path=out_path,
        width=width,
        height=height,
        stall_delta=stall_delta,
        mode="live",
    )


def build_offline_sheet(
    image_paths: list[str],
    *,
    out_path: pathlib.Path | str = DEFAULT_SHEET_FILE,
    width: int = SHEET_DEFAULT_SIZE[0],
    height: int = SHEET_DEFAULT_SIZE[1],
    stall_delta: float = STALL_DELTA_MIN,
) -> dict[str, Any]:
    frames: list[dict[str, Any]] = []
    for raw_p in image_paths:
        p = pathlib.Path(raw_p)
        with Image.open(p) as im:
            rgb = im.convert("RGB")
        try:
            mtime_iso = datetime.fromtimestamp(p.stat().st_mtime).astimezone().isoformat(timespec="seconds")
        except OSError:
            mtime_iso = _now_iso()
        frames.append({"image": rgb, "timestamp": mtime_iso, "source": str(p)})
    return build_contact_sheet(
        frames,
        out_path=out_path,
        width=width,
        height=height,
        stall_delta=stall_delta,
        mode="offline",
    )


def _read_pid_file(pid_file: pathlib.Path | str) -> dict[str, Any] | None:
    pid_file = pathlib.Path(pid_file)
    if not pid_file.is_file():
        return None
    try:
        data = json.loads(pid_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


_KERNEL32_CACHE: Any = None


def _get_win32_kernel32() -> Any:
    global _KERNEL32_CACHE
    if _KERNEL32_CACHE is not None:
        return _KERNEL32_CACHE
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = wintypes.BOOL
    _KERNEL32_CACHE = k32
    return k32


def _pid_alive_win32(
    pid: int,
    *,
    kernel32: Any | None = None,
    get_last_error_fn: Callable[[], int] | None = None,
) -> bool:
    """Check Windows PID liveness via OpenProcess + GetExitCodeProcess without spawning tasklist."""
    import ctypes
    from ctypes import wintypes

    if pid <= 0 or pid > 0xFFFFFFFF:
        return False
    k32 = kernel32 if kernel32 is not None else _get_win32_kernel32()
    if get_last_error_fn is None:
        set_err = getattr(ctypes, "set_last_error", None)
        if set_err is not None:
            set_err(0)
        get_err: Callable[[], int] = getattr(ctypes, "get_last_error", lambda: 0)
    else:
        get_err = get_last_error_fn
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        err = int(get_err())
        if err == ERROR_ACCESS_DENIED:
            return True
        if err == ERROR_INVALID_PARAMETER:
            return False
        return False
    try:
        exit_code = wintypes.DWORD(0)
        ok = k32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        if not ok:
            return int(get_err()) == ERROR_ACCESS_DENIED
        return int(exit_code.value) == STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        return _pid_alive_win32(pid)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _stop_pid_gracefully(pid: int, timeout_s: float = 5.0) -> bool:
    """Stop a verified `pc_auto_story.py` PID gracefully without touching game processes."""
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        # Gentle close first (no /F), then forced tree kill only if still alive.
        subprocess.run(
            ["taskkill", "/PID", str(pid)],
            capture_output=True,
            text=True,
            timeout=5.0,
            **_no_window_kwargs(),
        )
        deadline = time.monotonic() + max(0.5, float(timeout_s))
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                return True
            time.sleep(0.25)
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            capture_output=True,
            text=True,
            timeout=5.0,
            **_no_window_kwargs(),
        )
        time.sleep(0.25)
        return not _pid_alive(pid)

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.2)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    time.sleep(0.1)
    return not _pid_alive(pid)


def send_neutral(
    client: pcb.PCBridgeClient | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
) -> dict[str, Any]:
    cli = client or pcb.PCBridgeClient(host=host, port=port, caller="hsr-agent/story_ctl")
    try:
        res = cli.neutral()
        return {"ok": True, "result": res}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _spawn_detached_via_wmi(cmd: list[str], *, log_path: pathlib.Path, cwd: pathlib.Path) -> int | None:
    """Spawn a detached Windows process via WMI Win32_Process.Create to escape SSH Job Objects."""
    if os.name != "nt":
        return None
    try:
        cmd_line = subprocess.list2cmdline(cmd)
        # Use cmd /c to redirect stdout/stderr into log_path and preserve HSR_BACKEND/PYTHONUTF8.
        ps_cmd = (
            f"cmd.exe /c set HSR_BACKEND=pc_bridge&& set PYTHONUTF8=1&& "
            f"{cmd_line} >> \"{log_path}\" 2>&1"
        )
        ps_script = (
            "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
            f"-Arguments @{{CommandLine='{ps_cmd.replace("'", "''")}'; CurrentDirectory='{str(cwd).replace("'", "''")}'}}; "
            "if ($r.ReturnValue -eq 0 -and $r.ProcessId) { Write-Output $r.ProcessId }"
        )
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
            **_no_window_kwargs(),
        )
        out = (res.stdout or "").strip().splitlines()
        if res.returncode == 0 and out and out[-1].strip().isdigit():
            return int(out[-1].strip())
    except Exception:
        return None
    return None


def _spawn_detached(
    cmd: list[str],
    *,
    log_path: pathlib.Path,
    cwd: pathlib.Path,
    popen_fn: Callable[..., Any] = subprocess.Popen,
    env: dict[str, str] | None = None,
) -> tuple[int | None, str]:
    """Spawn a detached process escaping the SSH Job Object.

    Tries `popen` with CREATE_BREAKAWAY_FROM_JOB, falls back to WMI
    Win32_Process.Create, then to a plain detached popen. Returns (pid, method).
    """
    log_path = pathlib.Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
    }
    if env is not None:
        kwargs["env"] = env
    if os.name == "nt":
        breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        base_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )
        kwargs["creationflags"] = base_flags | breakaway_flag
        try:
            with log_path.open("ab") as log_fp:
                proc = popen_fn(cmd, stdout=log_fp, stderr=log_fp, **kwargs)
            return int(proc.pid), "popen_breakaway"
        except OSError:
            # Current Job Object disallows CREATE_BREAKAWAY_FROM_JOB (e.g. non-interactive SSH).
            # Fall back to WMI Win32_Process Create so the pure-TCP runner survives shell exit.
            pid = _spawn_detached_via_wmi(cmd, log_path=log_path, cwd=cwd)
            if pid is not None:
                return pid, "wmi_create"
            kwargs["creationflags"] = base_flags
            with log_path.open("ab") as log_fp:
                proc = popen_fn(cmd, stdout=log_fp, stderr=log_fp, **kwargs)
            return int(proc.pid), "popen_detached_fallback"
    kwargs["start_new_session"] = True
    with log_path.open("ab") as log_fp:
        proc = popen_fn(cmd, stdout=log_fp, stderr=log_fp, **kwargs)
    return int(proc.pid), "popen"


def current_session_id() -> int | None:
    """Session id of the calling process on Windows (None elsewhere / on failure)."""
    if os.name != "nt":
        return None
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        sid = ctypes.c_ulong(0)
        if kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return None


def console_session_id() -> int | None:
    """Session id of the interactive console (main desktop) on Windows."""
    if os.name != "nt":
        return None
    try:
        import ctypes

        value = ctypes.windll.kernel32.WTSGetActiveConsoleSessionId() & 0xFFFFFFFF
        if value == 0xFFFFFFFF:
            return None
        return int(value)
    except Exception:
        return None


STORY_HUD_TASK_NAME = "StoryHUD"


def decide_hud_spawn_channel(
    *,
    os_name: str,
    session_id: int | None,
    console_session_id: int | None,
) -> str:
    """Pure decision: 'popen' only when running inside the interactive console session.

    From SSH / services we sit in session 0 (or another session that differs from
    the console session); a popen/WMI spawn there is invisible. Launching via an
    interactive (`/IT`) scheduled task instead lands the HUD on the main desktop.
    """
    if os_name != "nt":
        return "popen"
    if session_id is None or console_session_id is None:
        return "schtasks"
    return "popen" if int(session_id) == int(console_session_id) else "schtasks"


def resolve_gui_python_executable(
    exe: str | os.PathLike[str] | None = None,
    *,
    exists_fn: Callable[[str], bool] | None = None,
) -> str:
    """Prefer sibling `pythonw.exe` next to `exe` so GUI tools do not open a console window."""
    raw = str(sys.executable if exe is None else exe)
    if not raw:
        return raw
    if "\\" in raw and "/" not in raw:
        win_p = pathlib.PureWindowsPath(raw)
        if win_p.name.lower() == "pythonw.exe":
            return raw
        candidate = str(win_p.with_name("pythonw.exe"))
    else:
        p = pathlib.Path(raw)
        if p.name.lower() == "pythonw.exe":
            return raw
        candidate = str(p.with_name("pythonw.exe"))
    checker = exists_fn if exists_fn is not None else os.path.isfile
    try:
        if checker(candidate):
            return candidate
    except Exception:
        pass
    return raw


def build_hud_schtasks_args(cmd: list[str], *, task_name: str = STORY_HUD_TASK_NAME) -> list[str]:
    """schtasks /Create arguments for the interactive one-shot StoryHUD task.

    Quotes only the executable so Windows Task Scheduler splits <Command> and
    <Arguments> properly instead of treating the entire command line as one
    quoted executable path.
    """
    if not cmd:
        raise ValueError("cmd must not be empty")
    exe = f'"{cmd[0]}"'
    rest = subprocess.list2cmdline(cmd[1:]) if len(cmd) > 1 else ""
    tr_value = f"{exe} {rest}" if rest else exe
    return ["/Create", "/TN", task_name, "/TR", tr_value, "/SC", "ONCE", "/ST", "23:59", "/IT", "/F"]


def spawn_hud_via_schtasks(
    cmd: list[str],
    *,
    task_name: str = STORY_HUD_TASK_NAME,
    run_fn: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Start story_hud.py through an interactive scheduled task (visible desktop)."""
    if os.name != "nt":
        return {"ok": False, "spawn_method": "schtasks", "error": "schtasks requires Windows"}
    result: dict[str, Any] = {"ok": False, "spawn_method": "schtasks", "task": task_name}
    try:
        created = run_fn(["schtasks", *build_hud_schtasks_args(cmd, task_name=task_name)], capture_output=True, text=True, timeout=15.0, **_no_window_kwargs())
        result["create_rc"] = getattr(created, "returncode", -1)
    except Exception as exc:
        result["create_error"] = str(exc)[:200]
        return result
    try:
        run_res = run_fn(["schtasks", "/Run", "/TN", task_name], capture_output=True, text=True, timeout=15.0, **_no_window_kwargs())
        result["run_rc"] = getattr(run_res, "returncode", -1)
        result["stderr"] = str(getattr(run_res, "stderr", "") or "")[:200]
        result["ok"] = result["run_rc"] == 0
    except Exception as exc:
        result["run_error"] = str(exc)[:200]
    return result


def cleanup_hud_schtasks(
    *,
    task_name: str = STORY_HUD_TASK_NAME,
    run_fn: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Best-effort /End + /Delete of the StoryHUD task (only when it exists)."""
    if os.name != "nt":
        return {"ok": True, "skipped": "non-windows"}
    try:
        queried = run_fn(["schtasks", "/Query", "/TN", task_name], capture_output=True, text=True, timeout=15.0, **_no_window_kwargs())
        if getattr(queried, "returncode", 1) != 0:
            return {"ok": True, "skipped": "task-not-found"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200]}
    out: dict[str, Any] = {"ok": True, "task": task_name}
    try:
        ended = run_fn(["schtasks", "/End", "/TN", task_name], capture_output=True, text=True, timeout=15.0, **_no_window_kwargs())
        out["end_rc"] = getattr(ended, "returncode", -1)
    except Exception as exc:
        out["end_error"] = str(exc)[:200]
    try:
        deleted = run_fn(["schtasks", "/Delete", "/TN", task_name, "/F"], capture_output=True, text=True, timeout=15.0, **_no_window_kwargs())
        out["delete_rc"] = getattr(deleted, "returncode", -1)
        out["ok"] = out.get("delete_rc") == 0
    except Exception as exc:
        out["delete_error"] = str(exc)[:200]
        out["ok"] = False
    return out


def ensure_hud_running(
    *,
    hud_process_lister: Callable[[], list[dict[str, Any]] | None] | None = list_hud_processes,
    channel: str | None = None,
    popen_fn: Callable[..., Any] = subprocess.Popen,
    schtasks_fn: Callable[..., dict[str, Any]] = spawn_hud_via_schtasks,
    hud_log_file: pathlib.Path | str = DEFAULT_HUD_LOG_FILE,
) -> dict[str, Any]:
    """Make sure a HUD instance exists: only spawn when no process is found.

    `channel` None -> auto-detect: non-interactive session -> schtasks, else popen.
    Pass `hud_process_lister=None` when the caller already checked for live HUDs.
    """
    procs = hud_process_lister() if hud_process_lister is not None else None
    if procs:
        return {"ok": True, "already_running": True, "pid": (procs[0] or {}).get("pid"), "channel": None}
    if channel is None:
        channel = decide_hud_spawn_channel(
            os_name=os.name, session_id=current_session_id(), console_session_id=console_session_id()
        )
    cmd = [resolve_gui_python_executable(sys.executable), str(STORY_HUD_PATH)]
    if channel == "schtasks":
        try:
            res = schtasks_fn(cmd)
        except Exception as exc:
            res = {"ok": False, "spawn_method": "schtasks", "error": str(exc)[:200]}
        res.setdefault("channel", channel)
        return res
    try:
        pid, method = _spawn_detached(cmd, log_path=pathlib.Path(hud_log_file), cwd=ROOT_DIR, popen_fn=popen_fn)
        return {"ok": pid is not None, "pid": pid, "spawn_method": method, "channel": channel}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200], "channel": channel}


def start_auto_story(
    *,
    client: pcb.PCBridgeClient | None = None,
    host: str | None = None,
    port: int | None = None,
    max_steps: int | None = None,
    max_minutes: float | None = None,
    interval_s: float | None = None,
    no_skip: bool = False,
    no_focus: bool = False,
    stop_file: str | None = None,
    pid_file: pathlib.Path | str = DEFAULT_PID_FILE,
    log_file: pathlib.Path | str = DEFAULT_LOG_FILE,
    process_lister: Callable[[], list[dict[str, Any]] | None] = list_auto_story_processes,
    hud_process_lister: Callable[[], list[dict[str, Any]] | None] = list_hud_processes,
    watchdog_process_lister: Callable[[], list[dict[str, Any]] | None] = list_watchdog_processes,
    popen_fn: Callable[..., Any] = subprocess.Popen,
    start_hud: bool = True,
    start_watchdog: bool = True,
    manual_flag_file: pathlib.Path | str = DEFAULT_MANUAL_FLAG_FILE,
    state_file: pathlib.Path | str = DEFAULT_STATE_FILE,
    watchdog_pid_file: pathlib.Path | str = DEFAULT_WATCHDOG_PID_FILE,
    watchdog_log_file: pathlib.Path | str = DEFAULT_WATCHDOG_LOG_FILE,
    hud_log_file: pathlib.Path | str = DEFAULT_HUD_LOG_FILE,
    hud_spawn_channel: str | None = None,
    schtasks_fn: Callable[..., dict[str, Any]] = spawn_hud_via_schtasks,
) -> dict[str, Any]:
    bridge = summarize_bridge_status(client=client, host=host, port=port)
    if not bridge.get("ok"):
        return {"ok": False, "error": "pc_bridge unreachable", "bridge": bridge}
    if not bridge.get("input_enabled"):
        return {"ok": False, "error": "pc_bridge input_enabled is false", "bridge": bridge}

    auto_state = summarize_auto_story(process_lister=process_lister)
    if auto_state is not None and auto_state.get("running"):
        return {
            "ok": False,
            "error": "pc_auto_story.py is already running",
            "auto_story": auto_state,
        }

    forward_args: list[str] = []
    if host is not None:
        forward_args += ["--host", str(host)]
    if port is not None:
        forward_args += ["--port", str(port)]
    if max_steps is not None:
        forward_args += ["--max-steps", str(int(max_steps))]
    if max_minutes is not None:
        forward_args += ["--max-minutes", str(float(max_minutes))]
    if interval_s is not None:
        forward_args += ["--interval-s", str(float(interval_s))]
    if no_skip:
        forward_args.append("--no-skip")
    if no_focus:
        forward_args.append("--no-focus")
    if stop_file is not None:
        forward_args += ["--stop-file", str(stop_file)]

    cmd = [sys.executable, str(PC_AUTO_STORY_PATH), *forward_args]
    log_path = pathlib.Path(log_file)
    env = os.environ.copy()
    env.setdefault("HSR_BACKEND", "pc_bridge")
    env.setdefault("PYTHONUTF8", "1")

    proc_pid, spawn_method = _spawn_detached(cmd, log_path=log_path, cwd=ROOT_DIR, popen_fn=popen_fn, env=env)

    started_at = _now_iso()
    meta: dict[str, Any] = {
        "ok": True,
        "pid": proc_pid,
        "spawn_method": spawn_method,
        "started_at": started_at,
        "args": forward_args,
        "command": cmd,
        "log_path": str(log_path),
        "bridge": bridge,
    }

    # Clear any stale manual-stop marker: this start is an explicit human action.
    cleared_flag = clear_manual_stop_flag(manual_flag_file)
    write_story_state_file(
        state_file,
        state="running",
        step=0,
        action="start",
        pid=proc_pid,
        source="story_ctl.start",
    )

    if start_hud:
        hud_state = hud_process_lister() if hud_process_lister is not None else None
        if hud_state:  # already running -> keep it
            meta["hud_pid"] = hud_state[0].get("pid")
            meta["hud"] = {"ok": True, "already_running": True, "pid": hud_state[0].get("pid")}
        else:
            # Auto channel: non-interactive session -> schtasks /IT (visible desktop),
            # interactive session -> detached popen (legacy behavior).
            hud_res = ensure_hud_running(
                hud_process_lister=None,
                channel=hud_spawn_channel,
                popen_fn=popen_fn,
                schtasks_fn=schtasks_fn,
                hud_log_file=hud_log_file,
            )
            meta["hud"] = hud_res
            if isinstance(hud_res.get("pid"), int):
                meta["hud_pid"] = int(hud_res["pid"])
    else:
        meta["hud"] = {"ok": None, "skipped": True}

    if start_watchdog:
        wd_state = watchdog_process_lister() if watchdog_process_lister is not None else None
        if wd_state:  # already running -> keep it
            meta["watchdog_pid"] = wd_state[0].get("pid")
            meta["watchdog"] = {"ok": True, "already_running": True, "pid": wd_state[0].get("pid")}
        else:
            try:
                wd_res = start_watchdog_process(
                    popen_fn=popen_fn,
                    pid_file=watchdog_pid_file,
                    log_file=watchdog_log_file,
                    process_lister=watchdog_process_lister,
                )
                meta["watchdog"] = wd_res
                meta["watchdog_pid"] = wd_res.get("pid")
            except Exception as exc:
                meta["watchdog"] = {"ok": False, "error": str(exc)}
    else:
        meta["watchdog"] = {"ok": None, "skipped": True}
    meta["manual_stop_flag_cleared"] = cleared_flag

    _atomic_write_json(pathlib.Path(pid_file), meta)
    return meta


def _collect_tool_pids(
    process_lister: Callable[[], list[dict[str, Any]] | None],
    script_name: str,
) -> dict[int, str]:
    """Collect verified (pid -> name) candidates for one tool script."""
    candidates: dict[int, str] = {}
    if process_lister is None:
        return candidates
    procs = process_lister()
    if procs is None:
        return candidates
    for p in procs:
        pid = p.get("pid")
        name = str(p.get("name") or "")
        cmd = str(p.get("cmdline") or "")
        if isinstance(pid, int) and not _is_protected_name(name) and _is_tool_cmdline(cmd, name, script_name):
            candidates[pid] = name
    return candidates


def stop_auto_story(
    *,
    client: pcb.PCBridgeClient | None = None,
    host: str | None = None,
    port: int | None = None,
    pid_file: pathlib.Path | str = DEFAULT_PID_FILE,
    timeout_s: float = 5.0,
    process_lister: Callable[[], list[dict[str, Any]] | None] = list_auto_story_processes,
    hud_process_lister: Callable[[], list[dict[str, Any]] | None] = list_hud_processes,
    watchdog_process_lister: Callable[[], list[dict[str, Any]] | None] = list_watchdog_processes,
    stopper_fn: Callable[[int, float], bool] = _stop_pid_gracefully,
    manual_flag_file: pathlib.Path | str | None = DEFAULT_MANUAL_FLAG_FILE,
    state_file: pathlib.Path | str | None = DEFAULT_STATE_FILE,
    schtasks_cleanup_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Stop `pc_auto_story.py` (+ HUD / watchdog) and send `neutral`.

    Writes the manual-stop marker first so the watchdog (if it races us) will
    not auto-resume. NEVER kills StarRail.exe or Stelle.exe.
    """
    pid_path = pathlib.Path(pid_file)

    # Mark manual stop BEFORE killing anything: watchdog must not resume.
    if manual_flag_file is not None:
        write_manual_stop_flag(manual_flag_file)
    if state_file is not None:
        write_story_state_file(state_file, state="stopped", action="manual_stop", source="story_ctl.stop")

    candidates: dict[int, str] = _collect_tool_pids(process_lister, "pc_auto_story.py")

    pid_meta = _read_pid_file(pid_path)
    if pid_meta and isinstance(pid_meta.get("pid"), int):
        tracked_pid = int(pid_meta["pid"])
        cmd_list = pid_meta.get("command") or []
        cmd_str = " ".join(str(x) for x in cmd_list) if isinstance(cmd_list, list) else str(cmd_list)
        # Only kill tracked PID if verified in live process list (when inspection works)
        # and never if command looks protected.
        if not _is_protected_name(cmd_str) and "pc_auto_story.py" in cmd_str.lower():
            if process_lister() is None and _pid_alive(tracked_pid):
                candidates[tracked_pid] = "tracked"

    stopped: list[int] = []
    failed: list[int] = []
    for pid in sorted(candidates):
        if stopper_fn(pid, timeout_s):
            stopped.append(pid)
        else:
            failed.append(pid)

    # Watchdog first (so it cannot observe/resume the stop), then HUD.
    watchdog_result = _stop_tool_candidates(_collect_tool_pids(watchdog_process_lister, "story_watchdog.py"), stopper_fn, timeout_s)
    hud_result = _stop_tool_candidates(_collect_tool_pids(hud_process_lister, "story_hud.py"), stopper_fn, timeout_s)
    stopped += watchdog_result["stopped"] + hud_result["stopped"]
    failed += watchdog_result["failed"] + hud_result["failed"]

    # Also end/delete the StoryHUD scheduled task, so the schtasks-spawned
    # instance cannot be relaunched (or left registered) after a stop.
    if schtasks_cleanup_fn is None:
        schtasks_cleanup_fn = cleanup_hud_schtasks
    try:
        hud_schtasks_res = schtasks_cleanup_fn()
    except Exception as exc:
        hud_schtasks_res = {"ok": False, "error": str(exc)[:200]}

    try:
        if pid_path.is_file():
            pid_path.unlink()
    except OSError:
        pass

    neutral_res = send_neutral(client=client, host=host, port=port)
    return {
        "ok": len(failed) == 0,
        "stopped_pids": stopped,
        "failed_pids": failed,
        "stopped_watchdog_pids": watchdog_result["stopped"],
        "stopped_hud_pids": hud_result["stopped"],
        "hud_schtasks": hud_schtasks_res,
        "manual_stop_flag": str(manual_flag_file) if manual_flag_file is not None else None,
        "neutral": neutral_res,
        "timestamp": _now_iso(),
    }


def _stop_tool_candidates(
    candidates: dict[int, str],
    stopper_fn: Callable[[int, float], bool],
    timeout_s: float,
) -> dict[str, list[int]]:
    stopped: list[int] = []
    failed: list[int] = []
    for pid in sorted(candidates):
        if stopper_fn(pid, timeout_s):
            stopped.append(pid)
        else:
            failed.append(pid)
    return {"stopped": stopped, "failed": failed}


def evaluate_watch_trigger(
    status: dict[str, Any],
    *,
    stall_warn_s: float = 90.0,
) -> tuple[str, bool, str] | None:
    """Return (event, ok, detail) if status requires waking the supervisor, else None."""
    auto_story = status.get("auto_story")
    if isinstance(auto_story, dict) and not auto_story.get("running"):
        last_stop = status.get("last_stop") if isinstance(status.get("last_stop"), dict) else None
        clean_ok = bool(last_stop.get("ok")) if last_stop is not None else False
        reason = str(last_stop.get("reason") or "process not running") if last_stop else "process not running"
        return ("auto_story_exited", clean_ok, reason)

    bridge = status.get("bridge") if isinstance(status.get("bridge"), dict) else {}
    if not bridge.get("ok"):
        return ("bridge_disconnected", False, str(bridge.get("error") or "bridge unreachable"))
    if bridge.get("input_enabled") is False:
        return ("bridge_input_disabled", False, "pc_bridge input_enabled is false")

    audit = status.get("audit")
    if isinstance(audit, dict):
        max_gap_s = audit.get("max_gap_s")
        idle_s = audit.get("idle_s")
        if max_gap_s is not None and float(max_gap_s) > float(stall_warn_s):
            return ("audit_stall", False, f"max_gap_s={max_gap_s} > {stall_warn_s}")
        if idle_s is not None and float(idle_s) > float(stall_warn_s):
            return ("audit_stall", False, f"idle_s={idle_s} > {stall_warn_s}")
    return None


def watch_loop(
    *,
    interval_s: float = 15.0,
    stall_warn_s: float = 90.0,
    max_minutes: float = 30.0,
    save_sheet: bool = True,
    sheet_out: pathlib.Path | str = DEFAULT_SHEET_FILE,
    status_fn: Callable[[], dict[str, Any]],
    sheet_fn: Callable[[], dict[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> tuple[int, dict[str, Any]]:
    start_t = monotonic_fn()
    deadline = start_t + max(0.0, float(max_minutes)) * 60.0
    poll_s = max(0.1, float(interval_s))
    checks = 0

    while True:
        checks += 1
        st = status_fn()
        trigger = evaluate_watch_trigger(st, stall_warn_s=stall_warn_s)
        if trigger is not None:
            event, ok, detail = trigger
            sheet_info: dict[str, Any] | None = None
            bridge_ok = bool((st.get("bridge") or {}).get("ok"))
            if save_sheet and bridge_ok and sheet_fn is not None:
                try:
                    sheet_info = sheet_fn()
                except Exception as exc:
                    sheet_info = {"ok": False, "error": str(exc), "path": str(sheet_out)}
            payload = {
                "event": event,
                "ok": ok,
                "detail": detail,
                "checks": checks,
                "elapsed_s": round(max(0.0, monotonic_fn() - start_t), 2),
                "timestamp": _now_iso(),
                "status": st,
            }
            if sheet_info is not None:
                payload["sheet"] = sheet_info
            return (0 if ok else 1), payload

        now_t = monotonic_fn()
        if now_t >= deadline:
            return 0, {
                "event": "max_minutes",
                "ok": True,
                "detail": f"reached max_minutes={max_minutes}",
                "checks": checks,
                "elapsed_s": round(max(0.0, now_t - start_t), 2),
                "timestamp": _now_iso(),
                "status": st,
            }

        sleep_for = min(poll_s, max(0.0, deadline - now_t))
        if sleep_for > 0:
            sleep_fn(sleep_for)


def start_watchdog_process(
    *,
    interval_s: float = 10.0,
    max_resumes: int = 5,
    window_min: float = 30.0,
    resume_max_steps: int = 400,
    resume_max_minutes: float = 40.0,
    pid_file: pathlib.Path | str = DEFAULT_WATCHDOG_PID_FILE,
    log_file: pathlib.Path | str = DEFAULT_WATCHDOG_LOG_FILE,
    process_lister: Callable[[], list[dict[str, Any]] | None] = list_watchdog_processes,
    popen_fn: Callable[..., Any] = subprocess.Popen,
) -> dict[str, Any]:
    procs = process_lister() if process_lister is not None else None
    if procs:
        return {
            "ok": True,
            "already_running": True,
            "pid": procs[0].get("pid"),
            "pid_file": str(pid_file),
        }
    pid_meta = _read_pid_file(pid_file)
    if isinstance(pid_meta, dict) and isinstance(pid_meta.get("pid"), int) and _pid_alive(int(pid_meta["pid"])):
        return {"ok": True, "already_running": True, "pid": int(pid_meta["pid"]), "pid_file": str(pid_file)}

    cmd = [
        sys.executable,
        str(STORY_WATCHDOG_PATH),
        "--interval-s", str(float(interval_s)),
        "--max-resumes", str(int(max_resumes)),
        "--window-min", str(float(window_min)),
        "--resume-max-steps", str(int(resume_max_steps)),
        "--resume-max-minutes", str(float(resume_max_minutes)),
    ]
    log_path = pathlib.Path(log_file)
    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    try:
        wd_pid, spawn_method = _spawn_detached(cmd, log_path=log_path, cwd=ROOT_DIR, popen_fn=popen_fn, env=env)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "command": cmd, "log_path": str(log_path)}
    _atomic_write_json(
        pathlib.Path(pid_file),
        {
            "ok": True,
            "pid": wd_pid,
            "spawn_method": spawn_method,
            "started_at": _now_iso(),
            "command": cmd,
            "log_path": str(log_path),
        },
    )
    return {"ok": True, "pid": wd_pid, "spawn_method": spawn_method, "pid_file": str(pid_file), "log_path": str(log_path)}


def stop_watchdog_process(
    *,
    pid_file: pathlib.Path | str = DEFAULT_WATCHDOG_PID_FILE,
    timeout_s: float = 5.0,
    process_lister: Callable[[], list[dict[str, Any]] | None] = list_watchdog_processes,
    stopper_fn: Callable[[int, float], bool] = _stop_pid_gracefully,
) -> dict[str, Any]:
    candidates = _collect_tool_pids(process_lister, "story_watchdog.py")
    pid_meta = _read_pid_file(pid_file)
    if not candidates and isinstance(pid_meta, dict) and isinstance(pid_meta.get("pid"), int):
        tracked = int(pid_meta["pid"])
        if _pid_alive(tracked) and not _is_protected_name(str(pid_meta.get("command") or "")):
            candidates[tracked] = "tracked"
    result = _stop_tool_candidates(candidates, stopper_fn, timeout_s)
    try:
        p = pathlib.Path(pid_file)
        if p.is_file():
            p.unlink()
    except OSError:
        pass
    return {
        "ok": not result["failed"],
        "stopped_pids": result["stopped"],
        "failed_pids": result["failed"],
        "pid_file": str(pid_file),
        "timestamp": _now_iso(),
    }


def _add_conn_args(parser: argparse.ArgumentParser, *, suppress_default: bool = False) -> None:
    dflt = argparse.SUPPRESS if suppress_default else None
    parser.add_argument("--host", default=dflt, help="pc_bridge host (default: config/127.0.0.1)")
    parser.add_argument("--port", type=int, default=dflt, help="pc_bridge port (default: config/27191)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Lightweight supervisor control CLI for pc_auto_story.py (local-only)"
    )
    _add_conn_args(ap, suppress_default=False)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="Pure JSON status summary (no screenshot)")
    _add_conn_args(p_status, suppress_default=True)
    p_status.add_argument("--audit-dir", default=None, help="Override audit log directory or activity.jsonl path")
    p_status.add_argument("--stop-file", default=None, help="Override last_stop.json path")

    p_sheet = sub.add_parser("sheet", help="Capture/stitch a single 2x2 JPEG contact sheet + compact JSON")
    _add_conn_args(p_sheet, suppress_default=True)
    p_sheet.add_argument("--count", type=int, default=4, help="Frames to capture in live mode (1..4, default 4)")
    p_sheet.add_argument("--interval-s", type=float, default=2.0, help="Delay between live captures (default 2.0)")
    p_sheet.add_argument("--images", nargs="+", default=None, help="Offline mode: stitch local image files")
    p_sheet.add_argument("--out", "--output", dest="out", default=str(DEFAULT_SHEET_FILE), help="Output JPEG path")
    p_sheet.add_argument("--width", type=int, default=SHEET_DEFAULT_SIZE[0], help="Sheet width (default 960)")
    p_sheet.add_argument("--height", type=int, default=SHEET_DEFAULT_SIZE[1], help="Sheet height (default 540)")
    p_sheet.add_argument("--stall-delta", type=float, default=STALL_DELTA_MIN, help="Static threshold (default 2.0)")

    p_start = sub.add_parser("start", help="Launch pc_auto_story.py after bridge/input checks")
    _add_conn_args(p_start, suppress_default=True)
    p_start.add_argument("--max-steps", type=int, default=None)
    p_start.add_argument("--max-minutes", type=float, default=None)
    p_start.add_argument("--interval-s", type=float, default=None)
    p_start.add_argument("--no-skip", action="store_true")
    p_start.add_argument("--no-focus", action="store_true")
    p_start.add_argument("--no-hud", action="store_true", help="Do not launch the HUD overlay process")
    p_start.add_argument("--no-watchdog", action="store_true", help="Do not launch the auto-resume watchdog process")
    p_start.add_argument("--stop-file", default=None)
    p_start.add_argument("--pid-file", default=str(DEFAULT_PID_FILE))
    p_start.add_argument("--log-file", default=str(DEFAULT_LOG_FILE))

    p_stop = sub.add_parser("stop", help="Gracefully stop pc_auto_story.py and send neutral")
    _add_conn_args(p_stop, suppress_default=True)
    p_stop.add_argument("--pid-file", default=str(DEFAULT_PID_FILE))
    p_stop.add_argument("--timeout-s", type=float, default=5.0)

    p_neutral = sub.add_parser("neutral", help="Send neutral via pc_bridge to release keys")
    _add_conn_args(p_neutral, suppress_default=True)

    p_wd = sub.add_parser("watchdog", help="Control the auto-resume watchdog (start/stop/status)")
    p_wd.add_argument("action", choices=["start", "stop", "status"])
    _add_conn_args(p_wd, suppress_default=True)
    p_wd.add_argument("--interval-s", type=float, default=10.0)
    p_wd.add_argument("--max-resumes", type=int, default=5)
    p_wd.add_argument("--window-min", type=float, default=30.0)
    p_wd.add_argument("--resume-max-steps", type=int, default=400)
    p_wd.add_argument("--resume-max-minutes", type=float, default=40.0)
    p_wd.add_argument("--pid-file", default=str(DEFAULT_WATCHDOG_PID_FILE))
    p_wd.add_argument("--log-file", default=str(DEFAULT_WATCHDOG_LOG_FILE))

    p_watch = sub.add_parser("watch", help="Silent poll until exit, disconnect, input off, stall, or timeout")
    _add_conn_args(p_watch, suppress_default=True)
    p_watch.add_argument("--interval-s", type=float, default=15.0)
    p_watch.add_argument("--stall-warn-s", type=float, default=90.0)
    p_watch.add_argument("--max-minutes", type=float, default=30.0)
    p_watch.add_argument("--audit-dir", default=None)
    p_watch.add_argument("--stop-file", default=None)
    p_watch.add_argument("--no-sheet", action="store_true", help="Skip best-effort sheet snapshot on anomaly")
    p_watch.add_argument("--sheet-out", default=str(DEFAULT_SHEET_FILE))
    p_watch.add_argument("--sheet-count", type=int, default=4)
    p_watch.add_argument("--sheet-interval-s", type=float, default=1.0)

    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    host = getattr(args, "host", None)
    port = getattr(args, "port", None)

    if args.cmd == "status":
        payload = collect_status(host=host, port=port, audit_dir=args.audit_dir, stop_file=args.stop_file)
        _emit_json(payload)
        return 0

    if args.cmd == "sheet":
        try:
            if args.images:
                res = build_offline_sheet(
                    args.images,
                    out_path=args.out,
                    width=args.width,
                    height=args.height,
                    stall_delta=args.stall_delta,
                )
            else:
                res = capture_sheet(
                    count=args.count,
                    interval_s=args.interval_s,
                    out_path=args.out,
                    width=args.width,
                    height=args.height,
                    stall_delta=args.stall_delta,
                    host=host,
                    port=port,
                )
            _emit_json(res)
            return 0
        except Exception as exc:
            _emit_json({"ok": False, "error": str(exc)})
            return 1

    if args.cmd == "start":
        res = start_auto_story(
            host=host,
            port=port,
            max_steps=args.max_steps,
            max_minutes=args.max_minutes,
            interval_s=args.interval_s,
            no_skip=args.no_skip,
            no_focus=args.no_focus,
            stop_file=args.stop_file,
            pid_file=args.pid_file,
            log_file=args.log_file,
            start_hud=not args.no_hud,
            start_watchdog=not args.no_watchdog,
        )
        _emit_json(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "stop":
        res = stop_auto_story(
            host=host,
            port=port,
            pid_file=args.pid_file,
            timeout_s=args.timeout_s,
        )
        _emit_json(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "neutral":
        res = send_neutral(host=host, port=port)
        _emit_json(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "watchdog":
        if args.action == "start":
            res = start_watchdog_process(
                interval_s=args.interval_s,
                max_resumes=args.max_resumes,
                window_min=args.window_min,
                resume_max_steps=args.resume_max_steps,
                resume_max_minutes=args.resume_max_minutes,
                pid_file=args.pid_file,
                log_file=args.log_file,
            )
        elif args.action == "stop":
            res = stop_watchdog_process(pid_file=args.pid_file, timeout_s=5.0)
        else:
            res = summarize_watchdog(pid_file=args.pid_file)
        _emit_json(res)
        return 0 if res.get("ok", True) else 1

    if args.cmd == "watch":
        rc, payload = watch_loop(
            interval_s=args.interval_s,
            stall_warn_s=args.stall_warn_s,
            max_minutes=args.max_minutes,
            save_sheet=not args.no_sheet,
            sheet_out=args.sheet_out,
            status_fn=lambda: collect_status(
                host=host,
                port=port,
                audit_dir=args.audit_dir,
                stop_file=args.stop_file,
            ),
            sheet_fn=lambda: capture_sheet(
                count=args.sheet_count,
                interval_s=args.sheet_interval_s,
                out_path=args.sheet_out,
                host=host,
                port=port,
            ),
        )
        _emit_json(payload)
        return rc

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
