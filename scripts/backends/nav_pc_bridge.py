"""PC Bridge command dispatcher for `scripts/nav_ctrl.py`.

Called whenever `config_loader.get_backend() == "pc_bridge"`.
Routes hsr-agent's navigation, OCR-braking, closed-loop heading turns, clicks,
drags, and scrolls through Lumine2-9070GRE's session-bound `pc_bridge.py`,
with zero win32 / ctypes dependency and automatic audit-log notes.
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import observe as obs_mod  # noqa: E402
from backends import pc_bridge as pcb  # noqa: E402

CAL_PATH = os.path.join(SCRIPT_DIR, "calibration.json")
DEFAULT_PX_PER_DEG = 10.0
# Single-flick linear zone (scripts/calibration.json): dx=360 -> ~24.1deg but dx=720
# already yields ~52.5deg, so flicks beyond ~360px overshoot (mouse acceleration).
TURN_FLICK_MAX_PX = 360
TURN_FLICK_GAP_S = 0.06


class PCBridgeNavError(RuntimeError):
    pass


def load_px_per_deg() -> float:
    if os.path.exists(CAL_PATH):
        try:
            with open(CAL_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            val = float(data.get("px_per_deg", DEFAULT_PX_PER_DEG))
            if 0.5 <= val <= 100.0:
                return val
        except Exception:
            pass
    return DEFAULT_PX_PER_DEG


def _parse_filter_spec(spec: str, default_excludes: list[str] | None = None) -> tuple[list[str], list[str]]:
    targets_raw = spec
    excludes = list(default_excludes or [])
    if "|exclude:" in spec:
        targets_raw, ex_raw = spec.split("|exclude:", 1)
        excludes.extend([x.strip() for x in ex_raw.split("/") if x.strip()])
    targets = [x.strip() for x in targets_raw.split("/") if x.strip()]
    if not targets:
        targets = ["*"]
    return targets, excludes


def _match_text_filter(text: str | None, targets: list[str], excludes: list[str]) -> tuple[bool, bool]:
    t = str(text or "").strip()
    if any(ex in t for ex in excludes):
        return False, True
    if "*" in targets:
        return True, False
    return any(tg in t for tg in targets), False


def _angle_diff_deg(current: float, target: float) -> float:
    return ((target - current + 540.0) % 360.0) - 180.0


def _read_angle(client: pcb.PCBridgeClient, im=None) -> tuple[float, float, str]:
    if im is None:
        im = client.capture_pil_image()
    hdg, iou = obs_mod.detect_minimap_heading(im)
    cam, snr = obs_mod.detect_minimap_camera(im) if iou >= 0.45 else (-1.0, 0.0)
    if cam >= 0 and snr >= 4.0:
        return cam, iou, "camera"
    if hdg >= 0 and iou >= 0.45:
        return hdg, iou, "heading"
    return -1.0, iou, "none"


def _split_flick_dx(dx: int, max_px: int = TURN_FLICK_MAX_PX) -> list[int]:
    """Split a large flick dx into <=max_px segments, preserving sign and total.

    Mouse acceleration makes single flicks beyond the calibrated linear zone
    (~360px) overshoot, so large turns are sent as several smaller relative moves.
    """
    dx = int(dx)
    if dx == 0:
        return []
    sign = 1 if dx > 0 else -1
    total = abs(dx)
    if total <= max_px:
        return [dx]
    segments = [sign * max_px] * (total // max_px)
    if total % max_px:
        segments.append(sign * (total % max_px))
    return segments


def _turn_deg(client: pcb.PCBridgeClient, deg: float, px_per_deg: float) -> dict[str, Any]:
    dx = int(round(float(deg) * float(px_per_deg)))
    segments = _split_flick_dx(dx)
    for idx, seg_dx in enumerate(segments):
        if idx:
            time.sleep(TURN_FLICK_GAP_S)
        client.mouse_rel(dx=seg_dx, post_ms=80)
    return {"deg": round(float(deg), 1), "dx": dx, "px_per_deg": px_per_deg, "segments": len(segments)}


def _turn_to_heading(
    client: pcb.PCBridgeClient,
    target_deg: float,
    tol_deg: float,
    px_per_deg: float,
    max_iters: int = 8,
) -> dict[str, Any]:
    target = float(target_deg) % 360.0
    history = []
    cur = -1.0
    src = "none"
    for _ in range(max_iters):
        cur, iou, src = _read_angle(client)
        if cur < 0:
            raise PCBridgeNavError(f"ERR:MINIMAP_NOT_DETECTED(iou={iou})")
        err = _angle_diff_deg(cur, target)
        history.append({"angle": round(cur, 1), "err": round(err, 1), "src": src})
        if abs(err) <= tol_deg:
            return {"target": target, "final": round(cur, 1), "err": round(err, 1), "iters": len(history), "src": src, "history": history}
        gain = 0.75 if abs(err) > 25.0 else 0.65
        step_deg = max(-170.0, min(170.0, err * gain))
        _turn_deg(client, step_deg, px_per_deg)
    cur, _, src = _read_angle(client)
    err = _angle_diff_deg(cur, target) if cur >= 0 else 999.0
    return {"target": target, "final": round(cur, 1), "err": round(err, 1), "iters": len(history), "src": src, "history": history}


def _move_loop(
    client: pcb.PCBridgeClient,
    combo: str,
    max_ms: int,
    *,
    stop_on_f: bool = False,
    f_targets: list[str] | None = None,
    f_excludes: list[str] | None = None,
    stop_on_stall: bool = False,
    stall_check_interval_ms: int = 250,
    stall_min_px: float = 1.5,
    stall_patience: int = 2,
    f_check_fn: Any | None = None,
    motion_fn: Any | None = None,
    is_blocked_f_fn: Any | None = None,
    anchor_im: Any | None = None,
    call_neutral: bool = True,
) -> dict[str, Any]:
    """Send batched movement actions with optional early-brake on `[F]` or stall.

    When `stop_on_stall=True`, `motion_fn(prev_im, cur_im)` is expected to return
    either `moved_px` (float), `(moved_px, response)`, or `None` when unreadable.
    Crucially, `None` does NOT count toward stall (preserving pc-freeze-guard
    semantics where unreadable frames are handled separately from 0px terrain).
    When `is_blocked_f_fn(text)` returns `(True, keyword)`, the loop halts
    immediately with `stopped="F_BLOCKED"` before any further action.
    """
    keys = pcb.parse_combo(combo)
    t0 = time.monotonic()
    clamped_ms = max(0, int(max_ms))
    deadline = t0 + clamped_ms / 1000.0
    # Bound iterations by batch duration (~150ms per 6-slot batch) so mocked/fast
    # clients never spin millions of times before monotonic() advances.
    max_batches = max(1, (clamped_ms + 149) // 150) if clamped_ms > 0 else 0
    check_every_batches = max(1, (max(0, int(stall_check_interval_ms)) + 149) // 150) if stall_check_interval_ms > 0 else 1
    need_capture = bool(stop_on_f or (stop_on_stall and motion_fn is not None))
    stopped = "TIME_UP"
    f_text: str | None = None
    blocked_keyword: str | None = None
    last_frame: Any | None = anchor_im
    stall_anchor_im: Any | None = anchor_im
    last_check_at = t0
    last_check_batch = 0
    low_motion_count = 0
    mm_unreadable_checks = 0
    total_moved_px = 0.0
    saw_valid_motion = False
    batches = 0
    try:
        while batches < max_batches and time.monotonic() < deadline:
            client.send_action(pcb.make_action([list(keys) for _ in range(pcb.BATCH_SLOTS)]))
            batches += 1
            if not need_capture:
                continue
            im = client.capture_pil_image()
            last_frame = im

            if stop_on_f:
                if callable(f_check_fn):
                    f_res = f_check_fn(im)
                    if isinstance(f_res, (tuple, list)):
                        has_f = bool(f_res[0])
                        txt = str(f_res[1] or "") if len(f_res) > 1 else ""
                    else:
                        has_f = bool(f_res)
                        txt = ""
                else:
                    has_f, _ = obs_mod.detect_f_prompt(im)
                    txt = (obs_mod.ocr_f_prompt_text(im) or "") if (has_f and hasattr(obs_mod, "ocr_f_prompt_text")) else ""
                if has_f:
                    if callable(is_blocked_f_fn):
                        blocked, kw = is_blocked_f_fn(txt)
                        if blocked:
                            stopped = "F_BLOCKED"
                            f_text = txt
                            blocked_keyword = str(kw) if kw is not None else ""
                            break
                    ok, _ = _match_text_filter(txt, f_targets or ["*"], f_excludes or [])
                    if ok:
                        stopped = "F_PROMPT"
                        f_text = txt
                        break

            if stop_on_stall and callable(motion_fn):
                if stall_anchor_im is None:
                    stall_anchor_im = im
                    last_check_at = time.monotonic()
                    last_check_batch = batches
                else:
                    now = time.monotonic()
                    due_time = (now - last_check_at) * 1000.0 >= max(0, int(stall_check_interval_ms))
                    due_batch = (batches - last_check_batch) >= check_every_batches
                    if due_time or due_batch:
                        last_check_at = now
                        last_check_batch = batches
                        mm = motion_fn(stall_anchor_im, im)
                        if mm is None:
                            # Unreadable minimap != wall hit (preserve capture-freeze semantics).
                            mm_unreadable_checks += 1
                        else:
                            moved_px = float(mm[0] if isinstance(mm, (tuple, list)) else mm)
                            saw_valid_motion = True
                            if moved_px < float(stall_min_px):
                                low_motion_count += 1
                                if low_motion_count >= max(1, int(stall_patience)):
                                    stopped = "STALL_EARLY"
                                    break
                            else:
                                low_motion_count = 0
                                total_moved_px += moved_px
                                stall_anchor_im = im
    finally:
        if call_neutral:
            try:
                client.neutral()
            except Exception:
                pass
    return {
        "combo": combo,
        "batches": batches,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "stopped": stopped,
        "f_text": f_text,
        "blocked_keyword": blocked_keyword,
        "last_frame": last_frame,
        "moved_px": round(total_moved_px, 2) if saw_valid_motion else None,
        "low_motion_count": low_motion_count,
        "mm_unreadable_checks": mm_unreadable_checks,
    }


def _build_observe(client: pcb.PCBridgeClient) -> dict[str, Any]:
    im = client.capture_pil_image()
    hdg, iou = obs_mod.detect_minimap_heading(im)
    cam, snr = obs_mod.detect_minimap_camera(im) if iou >= 0.45 else (-1.0, 0.0)
    has_f, f_ratio = obs_mod.detect_f_prompt(im)
    return {
        "backend": "pc_bridge",
        "size": list(im.size),
        "heading_deg": round(hdg, 1),
        "heading_iou": round(iou, 3),
        "camera_deg": round(cam, 1),
        "camera_snr": round(snr, 2),
        "has_f": bool(has_f),
        "f_ratio": round(f_ratio, 3),
        "frame_meta": client.last_capture_meta,
    }


def dispatch(args, client: pcb.PCBridgeClient | None = None) -> int:
    cli = client or pcb.get_client()
    px_per_deg = load_px_per_deg()
    default_move_key = "w" if getattr(args, "no_sprint", False) else "w+shift"
    default_excludes = [e.strip() for e in str(getattr(args, "exclude", "") or "").split("/") if e.strip()]
    results: list[dict[str, Any]] = []

    try:
        for raw_cmd in list(getattr(args, "commands", []) or []):
            cmd = str(raw_cmd).strip()
            if not cmd:
                continue
            head, _, tail = cmd.partition(":")
            op = head.lower()

            if op == "preflight":
                st = cli.status()
                im = cli.capture_pil_image()
                hdg, iou = obs_mod.detect_minimap_heading(im)
                results.append({
                    "cmd": "preflight",
                    "ok": bool(st.get("input_enabled")),
                    "backend": "pc_bridge",
                    "endpoint": f"{cli.host}:{cli.port}",
                    "input_enabled": bool(st.get("input_enabled")),
                    "size": list(im.size),
                    "heading_deg": round(hdg, 1),
                    "heading_iou": round(iou, 3),
                })
                continue

            if op in ("neutral", "release"):
                results.append({"cmd": op, "result": cli.neutral()})
                continue

            cli.ensure_can_control()
            if op == "turn_deg":
                res = _turn_deg(cli, float(tail), px_per_deg)
                cli.note(f"turn_deg {res['deg']}", reason="nav_ctrl pc_bridge")
                results.append({"cmd": op, **res})
            elif op == "turn_to":
                parts = [p.strip() for p in tail.split(",") if p.strip()]
                tgt = float(parts[0])
                tol = float(parts[1]) if len(parts) > 1 else 6.0
                res = _turn_to_heading(cli, tgt, tol, px_per_deg)
                cli.note(f"turn_to {tgt:.1f} -> {res['final']:.1f}", reason=f"err={res['err']}")
                results.append({"cmd": op, **res})
            elif op in ("sprint", "walk"):
                ms = int(tail or 1000)
                combo = "w+shift" if op == "sprint" else "w"
                res = _move_loop(cli, combo, ms)
                cli.note(f"{op} {ms}ms", reason=f"stopped={res['stopped']} batches={res['batches']}")
                results.append({"cmd": op, **res})
            elif op == "walk_until":
                parts = [p.strip() for p in tail.split(",")]
                combo = parts[0] or default_move_key
                ms = int(parts[1]) if len(parts) > 1 and parts[1] else 3000
                res = _move_loop(cli, combo, ms, stop_on_f=True, f_excludes=default_excludes)
                cli.note(f"walk_until {combo} {ms}ms", reason=f"stopped={res['stopped']}")
                results.append({"cmd": op, **res})
            elif op == "walk_until_text":
                spec, _, ms_s = tail.rpartition(",")
                targets, excludes = _parse_filter_spec(spec or "*", default_excludes)
                ms = int(ms_s or 4000)
                res = _move_loop(cli, default_move_key, ms, stop_on_f=True, f_targets=targets, f_excludes=excludes)
                cli.note(f"walk_until_text {spec} {ms}ms", reason=f"stopped={res['stopped']} f={res['f_text']}")
                results.append({"cmd": op, **res})
            elif op == "key":
                parts = [p.strip() for p in tail.split(",")]
                combo = parts[0]
                hold_ms = int(parts[1]) if len(parts) > 1 and parts[1] else 80
                cli.key_hold(combo, hold_ms=hold_ms, post_ms=80)
                cli.note(f"key {combo} {hold_ms}ms", reason="nav_ctrl pc_bridge")
                results.append({"cmd": op, "combo": combo, "hold_ms": hold_ms})
            elif op == "click":
                xs, ys = [int(p.strip()) for p in tail.split(",")[:2]]
                res = cli.click_at(xs, ys, post_ms=120)
                cli.note(f"click ({xs},{ys})", reason="nav_ctrl pc_bridge")
                results.append({"cmd": op, **res})
            elif op == "drag":
                vals = [int(p.strip()) for p in tail.split(",")]
                dur = vals[4] if len(vals) > 4 else 320
                res = cli.drag(vals[0], vals[1], vals[2], vals[3], dur_ms=dur, post_ms=120)
                cli.note(f"drag ({vals[0]},{vals[1]})->({vals[2]},{vals[3]})", reason=f"dur={dur}ms")
                results.append({"cmd": op, **res})
            elif op == "scroll":
                vals = [int(p.strip()) for p in tail.split(",")]
                reps = vals[3] if len(vals) > 3 else 1
                res = cli.scroll_at(vals[0], vals[1], vals[2], repeats=reps)
                cli.note(f"scroll ({vals[0]},{vals[1]}) delta={vals[2]}", reason=f"repeats={reps}")
                results.append({"cmd": op, **res})
            elif op == "sleep":
                ms = max(0, int(tail or 0))
                time.sleep(ms / 1000.0)
                results.append({"cmd": op, "ms": ms})
            else:
                raise PCBridgeNavError(f"unsupported pc_bridge nav command: {raw_cmd!r}")

        payload: dict[str, Any] = {"ok": True, "backend": "pc_bridge", "results": results}
        if getattr(args, "observe", False):
            payload["observe"] = _build_observe(cli)
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    except Exception as exc:
        try:
            cli.neutral()
        except Exception:
            pass
        print(json.dumps({"ok": False, "backend": "pc_bridge", "error": str(exc), "results": results}, ensure_ascii=False))
        return 1
