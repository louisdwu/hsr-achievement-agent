#!/usr/bin/env python3
"""Steering capability probe + pure turn math for the `android_scrcpy` UHID backend.

⚠️ 仅限本地使用，不允许提交上游 PR（local-only; DO NOT include in upstream PRs）。

背景（实测，2026-12-31，`android_scrcpy` 虚拟屏 1280x720/240 + UHID Xbox 手柄）：
  * **右摇杆 rx 完全转不动镜头**：按住 rx 400ms 后 3D 画面逐像素均值差仅 0.35（等于没动），
    触屏 swipe 拖拽同样无效。→ 右摇杆不是本后端的转向通道。
  * **左摇杆横推是唯一有效转向**：`pad_stick(-32000, 0, 0, 0, 900)` 后
    镜头方位 221° → 168°（约 -53°），角色朝向 207° → 117°，镜头随后自动跟随角色。
  * 符号约定（本文件内统一，勿混用）：
        lx < 0  → 方位角减小（逆时针 / 朝西转）
        lx > 0  → 方位角增大（顺时针 / 朝东转）
    与 `auto_story.angle_diff_deg` 的「正 = 顺时针（世界方位角增大）」完全一致，
    因此 `compute_stick_turn(delta_deg>0)` 一律输出 `+magnitude`。

本模块提供：
  * **纯函数**（可离线单测，不碰真机）：
      - `compute_stick_turn(delta_deg, cal, mode)` → `(axis, magnitude, ms)`
      - `resolve_steer_mode(cal, probe_result)` → `right_stick` | `left_stick`
      - `analyze_pair(before_img, after_img)` → 两张截图之间的方位角变化
  * **离线回放**：`--image` / `--pair` 用历史截图复算转向速率与「右摇杆是否有效」。
  * **实机探测**：`--live`（本次改造**未执行**，需要放开手机后由用户实跑）。

Usage:
  # 离线：量一张截图的镜头方位角
  python scripts/tools/steer_probe.py --image cache/android/now_back.jpg

  # 离线：回放一对「转向前 / 转向后」截图，按已知按住时长算 deg/s
  python scripts/tools/steer_probe.py --pair cache/android/turned_ne.jpg cache/android/turned_ne2.jpg --hold-ms 900

  # 实机：探测右摇杆是否真的能转镜头，并回写标定文件
  python scripts/tools/steer_probe.py --live --write-calibration
"""
from __future__ import annotations

import argparse
import json
import math
import pathlib
import sys
import time
from typing import Any, NamedTuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_DIR = SCRIPT_DIR.parent
ROOT_DIR = SCRIPTS_DIR.parent
for _p in (str(SCRIPTS_DIR), str(SCRIPT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import observe as obs_mod  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

CAL_PATH = SCRIPTS_DIR / "calibration.android.json"
CAL_EXAMPLE_PATH = SCRIPTS_DIR / "calibration.android.example.json"

# 转向模式
STEER_MODE_RIGHT = "right_stick"
STEER_MODE_LEFT = "left_stick"
STEER_MODES = (STEER_MODE_RIGHT, STEER_MODE_LEFT)

# 角度阈值：小于该角度不动摇杆，避免抖动 / 原地磨蹭
MIN_TURN_DEG = 6.0
# 左摇杆转向时长钳位（毫秒）
LEFT_TURN_MS_MIN = 80
LEFT_TURN_MS_MAX = 1200
# 右摇杆（历史阻尼控制器）时长钳位（毫秒）
RIGHT_TURN_MS_MIN = 60
RIGHT_TURN_MS_MAX = 420
# 判定「摇杆真的转动了镜头」的最小方位角变化（度）
STEER_EFFECT_MIN_DEG = 3.0
# 实机探测时按住摇杆的时长（毫秒）
PROBE_HOLD_MS = 400


class StickTurn(NamedTuple):
    """一次摇杆转向指令。

    axis:      "lx" / "rx" / "none"
    magnitude: 有符号摇杆量（正 = 顺时针 / 方位角增大）
    ms:        按住时长（毫秒）
    """

    axis: str
    magnitude: int
    ms: int


# ---------------------------------------------------------------------------
# 纯函数：转向数学
# ---------------------------------------------------------------------------
def compute_stick_turn(
    delta_deg: float,
    cal: dict[str, Any] | None = None,
    mode: str = STEER_MODE_RIGHT,
) -> StickTurn:
    """把「需要转多少度」换算成一次摇杆指令（纯函数，可离线单测）。

    Args:
        delta_deg: 带符号的角度误差。正 = 顺时针（世界方位角增大，0=N/90=E）。
        cal:       标定字典（`left_stick_deg_per_sec` / `deg_per_sec_cw` 等）。
        mode:      `right_stick`（历史阻尼控制器）或 `left_stick`（本后端唯一可用通道）。

    Returns:
        `StickTurn(axis, magnitude, ms)`；角度小于阈值时返回 `("none", 0, 0)`（不动）。
    """
    cal = cal or {}
    d = float(delta_deg)
    min_deg = float(cal.get("min_turn_deg") or MIN_TURN_DEG)
    if abs(d) < min_deg:
        return StickTurn("none", 0, 0)

    if mode == STEER_MODE_LEFT:
        rate = float(cal.get("left_stick_deg_per_sec") or 60.0)
        ms = int(round(abs(d) / max(1e-6, rate) * 1000.0))
        ms = max(LEFT_TURN_MS_MIN, min(LEFT_TURN_MS_MAX, ms))
        mag = int(cal.get("left_stick_magnitude") or 32000)
        # lx>0 → 方位角增大（顺时针），与 delta_deg 同号
        return StickTurn("lx", mag if d > 0 else -mag, ms)

    if mode != STEER_MODE_RIGHT:
        raise ValueError(f"unknown steer mode: {mode!r}")

    # 历史右摇杆阻尼控制器：增益抑制过冲、速率放大抵消 scrcpy 帧延迟
    base_rate = float(
        cal.get("deg_per_sec_cw" if d >= 0 else "deg_per_sec_ccw")
        or cal.get("deg_per_sec")
        or 150.0
    )
    eff_rate = max(base_rate * 1.9, 290.0)
    gain = 0.68 if abs(d) > 40.0 else 0.58
    step = max(-165.0, min(165.0, d * gain))
    ms = max(RIGHT_TURN_MS_MIN, min(RIGHT_TURN_MS_MAX, int(round(abs(step) / eff_rate * 1000.0))))
    mag = int(cal.get("right_stick_magnitude") or 32000)
    return StickTurn("rx", mag if step >= 0 else -mag, ms)


def resolve_steer_mode(
    cal: dict[str, Any] | None = None,
    probe_result: dict[str, Any] | None = None,
) -> str:
    """决定本次运行使用哪个转向通道。

    优先级：
      1. 标定里显式写了 `steer_mode`（`right_stick` / `left_stick`）→ 直接采用。
      2. 否则看探测结果：右摇杆能转镜头 → `right_stick`，否则 → `left_stick`。
      3. 没有任何探测信息 → 保守默认 `right_stick`（保持历史行为不变）。
    """
    cal = cal or {}
    explicit = str(cal.get("steer_mode") or "").strip().lower()
    if explicit in STEER_MODES:
        return explicit
    if probe_result is None:
        return STEER_MODE_RIGHT
    return STEER_MODE_RIGHT if probe_result.get("right_stick_effective") else STEER_MODE_LEFT


def measure_bearing(im) -> tuple[float, float]:
    """取一张截图的镜头方位角（度）与置信度 SNR；没有镜头锥时退回角色朝向。"""
    cam, snr = obs_mod.detect_minimap_camera(im)
    if cam >= 0 and snr >= 3.0:
        return float(cam), float(snr)
    hdg, iou = obs_mod.detect_minimap_heading(im)
    return (float(hdg), float(iou)) if hdg >= 0 else (-1.0, 0.0)


def angle_delta(a: float, b: float) -> float:
    """从 a 到 b 的带符号角度差（正 = 顺时针 / 方位角增大）。"""
    if a < 0 or b < 0:
        return 0.0
    return ((b - a + 540.0) % 360.0) - 180.0


def analyze_pair(before_im, after_im) -> dict[str, Any]:
    """复算两张截图之间的方位角变化（离线回放的核心）。"""
    a, a_snr = measure_bearing(before_im)
    b, b_snr = measure_bearing(after_im)
    return {
        "before_deg": round(a, 1),
        "before_snr": round(a_snr, 2),
        "after_deg": round(b, 1),
        "after_snr": round(b_snr, 2),
        "delta_deg": round(angle_delta(a, b), 1),
    }


# ---------------------------------------------------------------------------
# 标定文件读写
# ---------------------------------------------------------------------------
def load_calibration() -> dict[str, Any]:
    """读取 android 标定（示例文件 + 本地文件，后者覆盖前者）。"""
    data: dict[str, Any] = {}
    for p in (CAL_EXAMPLE_PATH, CAL_PATH):
        if not p.exists():
            continue
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(loaded, dict):
            data.update(loaded)
    return data


def write_calibration(values: dict[str, Any], path: pathlib.Path | None = None) -> str:
    """把标定值写回 `scripts/calibration.android.json`（保留其它既有键）。"""
    target = pathlib.Path(path) if path is not None else CAL_PATH
    data: dict[str, Any] = {}
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}
    data.update(values)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return str(target)


# ---------------------------------------------------------------------------
# 实机探测（本次未执行；需要用户放开手机）
# ---------------------------------------------------------------------------
def probe_steer_mode(and_b, hold_ms: int = PROBE_HOLD_MS) -> dict[str, Any]:
    """实机探测：右摇杆按住 `hold_ms` 后镜头是否真的转动。

    返回 `{"right_stick_effective": bool, "camera_delta_deg": float, ...}`。
    注意：探测本身会轻微移动角色，探测后应重新读一次画面。
    """
    cal = load_calibration()
    mag = int(cal.get("right_stick_magnitude") or 32000)
    before = and_b.capture_pil_image()
    a, _ = measure_bearing(before)
    and_b.pad_stick(0, 0, mag, 0, hold_ms)
    time.sleep(0.35)
    after = and_b.capture_pil_image()
    b, _ = measure_bearing(after)
    delta = angle_delta(a, b)
    return {
        "right_stick_effective": abs(delta) >= STEER_EFFECT_MIN_DEG,
        "camera_delta_deg": round(delta, 1),
        "before_deg": round(a, 1),
        "after_deg": round(b, 1),
        "hold_ms": hold_ms,
    }


def probe_left_stick_rate(and_b, hold_ms: int = 900) -> dict[str, Any]:
    """实机探测：左摇杆横推的实际转向速率（deg/s），用于回写标定。"""
    cal = load_calibration()
    mag = int(cal.get("left_stick_magnitude") or 32000)
    before = and_b.capture_pil_image()
    a, _ = measure_bearing(before)
    and_b.pad_stick(-mag, 0, 0, 0, hold_ms)
    time.sleep(0.45)
    after = and_b.capture_pil_image()
    b, _ = measure_bearing(after)
    delta = angle_delta(a, b)
    return {
        "delta_deg": round(delta, 1),
        "hold_ms": hold_ms,
        "deg_per_sec": round(abs(delta) / max(1e-6, hold_ms / 1000.0), 2),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _open_image(path: str):
    from PIL import Image

    return Image.open(path).convert("RGB")


def main() -> int:
    ap = argparse.ArgumentParser(description="Probe / replay steering behaviour (android_scrcpy backend).")
    ap.add_argument("--image", type=str, default=None, help="Offline: measure the camera bearing of one screenshot.")
    ap.add_argument("--pair", type=str, nargs=2, metavar=("BEFORE", "AFTER"), default=None,
                    help="Offline: replay two screenshots and report the bearing delta.")
    ap.add_argument("--hold-ms", type=int, default=0, help="Hold duration that produced the --pair (ms).")
    ap.add_argument("--live", action="store_true", help="Live probe on the real device (NOT run during this refactor).")
    ap.add_argument("--left-probe", action="store_true", help="Live: also measure the left-stick turn rate.")
    ap.add_argument("--write-calibration", action="store_true", help="Persist the probed values into calibration.android.json.")
    args = ap.parse_args()

    result: dict[str, Any] = {"ok": True}

    if args.image:
        im = _open_image(args.image)
        deg, snr = measure_bearing(im)
        result["image"] = args.image
        result["bearing_deg"] = round(deg, 1)
        result["snr"] = round(snr, 2)

    if args.pair:
        before = _open_image(args.pair[0])
        after = _open_image(args.pair[1])
        info = analyze_pair(before, after)
        if args.hold_ms > 0:
            info["deg_per_sec"] = round(abs(info["delta_deg"]) / max(1e-6, args.hold_ms / 1000.0), 2)
        result["pair"] = list(args.pair)
        result.update(info)

    if args.live:
        from backends import android_scrcpy as and_b

        alive, status = and_b.is_daemon_alive()
        if not alive:
            print(json.dumps({"ok": False, "error": "android_scrcpy daemon not running", "status": status}, ensure_ascii=False))
            return 1
        result["probe"] = probe_steer_mode(and_b)
        if args.left_probe:
            result["left_stick"] = probe_left_stick_rate(and_b)
        result["steer_mode"] = resolve_steer_mode(load_calibration(), result.get("probe"))
        if args.write_calibration:
            values: dict[str, Any] = {"steer_mode": result["steer_mode"]}
            if result.get("left_stick"):
                values["left_stick_deg_per_sec"] = result["left_stick"]["deg_per_sec"]
                values["left_stick_magnitude"] = int(load_calibration().get("left_stick_magnitude") or 32000)
            result["calibration_written"] = write_calibration(values)

    if not args.image and not args.pair and not args.live:
        ap.error("Provide --image, --pair or --live")

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
