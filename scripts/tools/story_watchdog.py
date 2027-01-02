#!/usr/bin/env python3
"""Auto-check / auto-resume watchdog for `pc_auto_story.py`.

⚠️ 仅限本地使用，不允许提交上游 PR（local-only; DO NOT include in upstream PRs）。

Runs as a detached process (spawned via `story_ctl start` or
`story_ctl watchdog start`, pid file `cache/pc_bridge/story_watchdog.pid`).
Every `--interval-s` seconds it checks whether `pc_auto_story.py` is running:

  - Auto stop detected (no manual-stop marker):
      a. append `{"kind":"watchdog","event":"auto_stop_detected",...}` to
         `cache/pc_bridge/pc_auto_story.log` with the stop reason;
      b. notify the LLM timeline via `pc_bridge note` RPC
         (caller="hsr-agent/story_watchdog", decision="auto_story stopped")
         and write `cache/pc_bridge/agent_notify.json`;
      c. auto-resume `pc_auto_story` via `story_ctl.start_auto_story`
         (--max-steps 400 --max-minutes 40) and log
         `{"kind":"watchdog","event":"auto_resume","resume_count":N}`.
  - Manual stop (`cache/pc_bridge/manual_stop.flag` exists): do NOT resume,
    keep the marker until an explicit start clears it, and log
    `{"kind":"watchdog","event":"manual_stop"}` once per marker.
  - Fuse: at most `--max-resumes` auto-resumes within `--window-min` minutes;
    beyond that log + note "resume limit reached, needs human".

Usage:
  HSR_BACKEND=pc_bridge python3 scripts/tools/story_watchdog.py
  python3 scripts/tools/story_watchdog.py --interval-s 10 --max-resumes 5 --window-min 30
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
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
from backends import pc_bridge as pcb  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

CALLER = "hsr-agent/story_watchdog"
DEFAULT_LOG_FILE = ROOT_DIR / "cache" / "pc_bridge" / "pc_auto_story.log"
DEFAULT_PID_FILE = ROOT_DIR / "cache" / "pc_bridge" / "story_watchdog.pid"
DEFAULT_MANUAL_FLAG_FILE = ROOT_DIR / "cache" / "pc_bridge" / "manual_stop.flag"
DEFAULT_NOTIFY_FILE = ROOT_DIR / "cache" / "pc_bridge" / "agent_notify.json"
DEFAULT_STOP_FILE = ROOT_DIR / "cache" / "pc_bridge" / "last_stop.json"


_FOREGROUND_STOP_MARKERS = (
    "not foreground",
    "refused explicit target focus",
    "foreground-timeout",
)
_HUMAN_NEEDED_STOP_PREFIXES = ("needs-human-puzzle",)


def is_foreground_stop_reason(reason: str | None) -> bool:
    """Return True when the stop was caused by window focus loss (not a stall/crash)."""
    low = (reason or "").lower()
    return any(marker in low for marker in _FOREGROUND_STOP_MARKERS)


def is_human_needed_stop_reason(reason: str | None) -> bool:
    """Return True when pc_auto_story paused intentionally for human intervention."""
    low = (reason or "").strip().lower()
    return any(low.startswith(prefix) for prefix in _HUMAN_NEEDED_STOP_PREFIXES)


def decide_watchdog_action(
    *,
    running: bool,
    manual_flag: bool,
    resume_times: list[float],
    now: float,
    max_resumes: int,
    window_s: float,
) -> str:
    """Pure decision logic: 'running' | 'manual_stop' | 'resume' | 'limit_reached'.

    Manual stop wins over everything (never fight a human). Only resumes inside
    the sliding window budget.
    """
    if manual_flag:
        return "manual_stop"
    if running:
        return "running"
    recent = [t for t in resume_times if 0.0 <= now - float(t) <= window_s]
    if len(recent) >= max(1, int(max_resumes)):
        return "limit_reached"
    return "resume"


def episode_key(stop_payload: dict[str, Any] | None) -> str:
    """Identity of one auto-stop episode so detection logs/notes fire once."""
    if not isinstance(stop_payload, dict):
        return "none"
    return str(stop_payload.get("timestamp") or stop_payload.get("reason") or "unknown")


def send_agent_note(
    client: Any,
    *,
    decision: str,
    reason: str,
    extra: dict[str, Any] | None = None,
    notify_file: pathlib.Path | str = DEFAULT_NOTIFY_FILE,
) -> dict[str, Any]:
    """Best-effort `pc_bridge note` RPC + local `agent_notify.json` write."""
    payload: dict[str, Any] = {
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "caller": CALLER,
        "decision": decision,
        "reason": reason,
    }
    if isinstance(extra, dict) and extra:
        payload["extra"] = extra
    try:
        res = client.note(decision, reason=reason, extra=extra)
        payload["note_ok"] = res is not None
    except Exception as exc:
        payload["note_ok"] = False
        payload["note_error"] = str(exc)[:200]
    try:
        ctl._atomic_write_json(pathlib.Path(notify_file), payload)
    except Exception:
        pass
    return payload


def run_watchdog(
    args,
    *,
    process_lister: Callable[[], list[dict[str, Any]] | None] = ctl.list_auto_story_processes,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.time,
    client: Any = None,
    stop_file: pathlib.Path | str = DEFAULT_STOP_FILE,
    log_file: pathlib.Path | str = DEFAULT_LOG_FILE,
    manual_flag_file: pathlib.Path | str = DEFAULT_MANUAL_FLAG_FILE,
    pid_file: pathlib.Path | str = DEFAULT_PID_FILE,
    notify_file: pathlib.Path | str = DEFAULT_NOTIFY_FILE,
    pid_writer: Callable[[dict[str, Any]], None] | None = None,
    ensure_hud_fn: Callable[[], dict[str, Any]] | None = None,
) -> int:
    window_s = max(60.0, float(args.window_min)) * 60.0
    interval_s = max(1.0, float(args.interval_s))
    max_resumes = max(1, int(args.max_resumes))
    fg_retry_interval_s = max(interval_s, float(getattr(args, "foreground_retry_s", 30.0)))

    pid_meta = {
        "ok": True,
        "pid": os.getpid(),
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "args": list(getattr(args, "_argv", []) or []),
    }
    try:
        if pid_writer is not None:
            pid_writer(pid_meta)
        else:
            ctl._atomic_write_json(pathlib.Path(pid_file), pid_meta)
    except Exception:
        pass

    cli = client if client is not None else pcb.PCBridgeClient(caller=CALLER)
    resume_times: list[float] = []
    handled_episode: str | None = None
    handled_manual_flag: str | None = None
    fg_notified_episode: str | None = None
    last_fg_resume_at = -1e9

    try:
        while True:
            now = now_fn()
            try:
                auto_state = ctl.summarize_auto_story(process_lister=process_lister)
            except Exception:
                auto_state = None
            running = bool(auto_state and auto_state.get("running"))
            manual_payload = ctl.read_manual_stop_flag(manual_flag_file)
            manual = manual_payload is not None

            action = decide_watchdog_action(
                running=running,
                manual_flag=manual,
                resume_times=resume_times,
                now=now,
                max_resumes=max_resumes,
                window_s=window_s,
            )

            if action != "manual_stop":
                handled_manual_flag = None

            if action == "manual_stop":
                handled_episode = None
                # Never clear the marker here: a second watchdog or the next
                # iteration must not treat the human stop as an auto-stop. Only
                # an explicit start (story_ctl.start_auto_story) clears it.
                flag_key = json.dumps(manual_payload, sort_keys=True, ensure_ascii=False)
                if flag_key != handled_manual_flag:
                    handled_manual_flag = flag_key
                    ctl.append_watchdog_log(
                        log_file,
                        {
                            "kind": "watchdog",
                            "event": "manual_stop",
                            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                        },
                    )
            elif action in ("resume", "limit_reached"):
                stop_payload = ctl.read_last_stop(stop_file)
                if not isinstance(stop_payload, dict):
                    # pc_auto_story never wrote a stop handoff (e.g. it never ran) ->
                    # nothing to react to; keep monitoring without resuming.
                    pass
                else:
                    key = episode_key(stop_payload)
                    if key != handled_episode:
                        reason = str((stop_payload or {}).get("reason") or "process not running")
                        steps_run = (stop_payload or {}).get("steps_run")
                        if is_human_needed_stop_reason(reason):
                            handled_episode = key
                            ctl.append_watchdog_log(
                                log_file,
                                {
                                    "kind": "watchdog",
                                    "event": "auto_stop_detected",
                                    "reason": reason,
                                    "steps_run": steps_run,
                                    "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                                },
                            )
                            send_agent_note(
                                cli,
                                decision="auto_story paused: needs human",
                                reason=reason,
                                extra={"event": "needs_human_stop", "steps_run": steps_run},
                                notify_file=notify_file,
                            )
                            ctl.append_watchdog_log(
                                log_file,
                                {
                                    "kind": "watchdog",
                                    "event": "needs_human_skip_resume",
                                    "reason": reason,
                                    "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                                },
                            )
                        elif is_foreground_stop_reason(reason):
                            # Focus loss must NOT consume the max_resumes fuse quota.
                            # Use an independent backoff interval before retrying.
                            if key != fg_notified_episode:
                                fg_notified_episode = key
                                ctl.append_watchdog_log(
                                    log_file,
                                    {
                                        "kind": "watchdog",
                                        "event": "auto_stop_detected",
                                        "reason": reason,
                                        "steps_run": steps_run,
                                        "counts_toward_fuse": False,
                                        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                                    },
                                )
                                send_agent_note(
                                    cli,
                                    decision="auto_story stopped (foreground lost)",
                                    reason=reason,
                                    extra={"event": "foreground_stop_detected", "steps_run": steps_run},
                                    notify_file=notify_file,
                                )
                            if action == "limit_reached":
                                handled_episode = key
                            elif (now - last_fg_resume_at) >= fg_retry_interval_s:
                                handled_episode = key
                                last_fg_resume_at = now
                                res = ctl.start_auto_story(
                                    max_steps=int(args.resume_max_steps),
                                    max_minutes=float(args.resume_max_minutes),
                                    start_hud=False,
                                    start_watchdog=False,
                                )
                                hud_res: dict[str, Any] | None = None
                                try:
                                    hud_res = ensure_hud_fn() if ensure_hud_fn is not None else ctl.ensure_hud_running()
                                except Exception as exc:
                                    hud_res = {"ok": False, "error": str(exc)[:200]}
                                ctl.append_watchdog_log(
                                    log_file,
                                    {
                                        "kind": "watchdog",
                                        "event": "auto_resume",
                                        "resume_count": len(resume_times),
                                        "counts_toward_fuse": False,
                                        "ok": bool(res.get("ok")),
                                        "error": None if res.get("ok") else str(res.get("error"))[:200],
                                        "hud": hud_res,
                                        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                                    },
                                )
                            else:
                                ctl.append_watchdog_log(
                                    log_file,
                                    {
                                        "kind": "watchdog",
                                        "event": "foreground_backoff_skip",
                                        "reason": reason,
                                        "retry_after_s": round(max(0.0, fg_retry_interval_s - (now - last_fg_resume_at)), 1),
                                        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                                    },
                                )
                        else:
                            handled_episode = key
                            ctl.append_watchdog_log(
                                log_file,
                                {
                                    "kind": "watchdog",
                                    "event": "auto_stop_detected",
                                    "reason": reason,
                                    "steps_run": steps_run,
                                    "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                                },
                            )
                            send_agent_note(
                                cli,
                                decision="auto_story stopped",
                                reason=reason,
                                extra={"event": "auto_stop_detected", "steps_run": steps_run},
                                notify_file=notify_file,
                            )
                            if action == "resume":
                                resume_times.append(now)
                                res = ctl.start_auto_story(
                                    max_steps=int(args.resume_max_steps),
                                    max_minutes=float(args.resume_max_minutes),
                                    start_hud=False,
                                    start_watchdog=False,
                                )
                                # The watchdog itself usually sits in a non-interactive
                                # session: re-ensure the HUD via the session-aware spawn
                                # channel, but only when no HUD process is alive.
                                hud_res = None
                                try:
                                    hud_res = ensure_hud_fn() if ensure_hud_fn is not None else ctl.ensure_hud_running()
                                except Exception as exc:
                                    hud_res = {"ok": False, "error": str(exc)[:200]}
                                ctl.append_watchdog_log(
                                    log_file,
                                    {
                                        "kind": "watchdog",
                                        "event": "auto_resume",
                                        "resume_count": len(resume_times),
                                        "ok": bool(res.get("ok")),
                                        "error": None if res.get("ok") else str(res.get("error"))[:200],
                                        "hud": hud_res,
                                        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                                    },
                                )
                            else:
                                ctl.append_watchdog_log(
                                    log_file,
                                    {
                                        "kind": "watchdog",
                                        "event": "resume_limit_reached",
                                        "max_resumes": max_resumes,
                                        "window_min": float(args.window_min),
                                        "reason": "resume limit reached, needs human",
                                        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                                    },
                                )
                                send_agent_note(
                                    cli,
                                    decision="auto_story resume limit reached",
                                    reason="resume limit reached, needs human",
                                    extra={"event": "resume_limit_reached", "max_resumes": max_resumes, "window_min": float(args.window_min)},
                                    notify_file=notify_file,
                                )
            elif action == "running":
                handled_episode = None

            sleep_fn(interval_s)
    except KeyboardInterrupt:
        return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Auto-check/auto-resume watchdog for pc_auto_story.py (local-only)")
    ap.add_argument("--interval-s", type=float, default=10.0, help="Check interval seconds (default 10)")
    ap.add_argument("--max-resumes", type=int, default=5, help="Max auto-resumes inside the sliding window (default 5)")
    ap.add_argument("--window-min", type=float, default=30.0, help="Sliding fuse window minutes (default 30)")
    ap.add_argument("--resume-max-steps", type=int, default=400, help="--max-steps used for auto-resume (default 400)")
    ap.add_argument("--resume-max-minutes", type=float, default=40.0, help="--max-minutes used for auto-resume (default 40)")
    ap.add_argument("--foreground-retry-s", type=float, default=30.0, help="Min backoff seconds between foreground-loss auto-resumes (default 30)")
    ap.add_argument("--pid-file", default=str(DEFAULT_PID_FILE))
    return ap


def main(argv: list[str] | None = None) -> int:
    argv_list = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(argv_list)
    setattr(args, "_argv", argv_list)
    try:
        run_watchdog(args)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
