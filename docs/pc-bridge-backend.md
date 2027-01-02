# `pc_bridge` 后端（接入 Lumine2-9070GRE 子会话）

`pc_bridge` 是 `hsr-agent` 的第三种后端（与 `win32`、`android_scrcpy` 并列），通过 TCP RPC 连接到 `Lumine2-9070GRE` 的 `standalone/windows-rocm-dev5/pc_bridge.py`（默认 `127.0.0.1:27191`）。

接入后，`hsr-agent` 的 **A\* 小地图寻路（`minimap_planner.py`）、`teleport.py` 全图传送、`nav_ctrl.py` 导航与全部任务/小游戏脚本** 都可以直接控制 DeskClone 子会话中的低配《崩坏：星穹铁道》，不会抢占主桌面焦点，且动作与决策自动汇入 `Lumine2-9070GRE` 的统一审计日志 `audit_log.py`。

## 1. 启动前提

1. 在主力机 DeskClone 子会话桌面启动 `D:\Documents\Lumine2-9070GRE\Stelle.exe`（自动拉起低配 `StarRail.exe`、WGC 自检与 `pc_bridge.py`）。
2. 若 `hsr-agent` 跑在 **Linux 开发机**，开一条 SSH 端口转发（仅本地回环）：
   ```bash
   ssh -N -L 27191:127.0.0.1:27191 louis@<主力机>
   ```
   *(若直接在主力机 Windows 上运行 `hsr-agent`，无需转发。)*

## 2. 配置方式

环境变量优先级最高，也可写入 `config.local.json`（已 gitignore）：

```json
{
  "backend": "pc_bridge",
  "pc_bridge_host": "127.0.0.1",
  "pc_bridge_port": 27191,
  "pc_bridge_caller": "hsr-agent"
}
```

对应环境变量：`HSR_BACKEND=pc_bridge`、`HSR_PC_BRIDGE_HOST`、`HSR_PC_BRIDGE_PORT`、`HSR_PC_BRIDGE_CALLER`。

镜头校准读取本地 `scripts/calibration.json`（已忽略）。1080p 实测 `dx=-360 → -24.1°`、`dx=-720 → -52.5°`，采用 `px_per_deg=14.3`；可复制 `scripts/calibration.pc_bridge.example.json` 为本地配置，灵敏度或分辨率变化后重新校准。

自动剧情首次寻路先按一次 `V`，随后使用既有地图任务传送与 A*。脱墙动作后的第一帧仅重建小地图基准，保留 `stall_streak` 和 peel 标记；后续正常前进才复位，持续撞墙会升级传送并在恢复次数耗尽后以 `stall-limit` 停机。

## 3. 常用命令

```bash
# 查看桥状态 / 抓一帧 / 释放按键 / 写入审计说明
HSR_BACKEND=pc_bridge python3 scripts/backends/pc_bridge.py status
HSR_BACKEND=pc_bridge python3 scripts/backends/pc_bridge.py snap cache/pc_bridge/snap.jpg
HSR_BACKEND=pc_bridge python3 scripts/backends/pc_bridge.py neutral
HSR_BACKEND=pc_bridge python3 scripts/backends/pc_bridge.py note --decision "teleport to anchor" --reason "stuck at edge"

# nav_ctrl.py 自动路由到 scripts/backends/nav_pc_bridge.py
HSR_BACKEND=pc_bridge python3 scripts/nav_ctrl.py preflight
HSR_BACKEND=pc_bridge python3 scripts/nav_ctrl.py turn_to:90 sprint:1500 --observe
HSR_BACKEND=pc_bridge python3 scripts/nav_ctrl.py click:960,540

# 全图传送直接走 pc_bridge
python3 scripts/tools/teleport.py --backend pc_bridge --anchor "奥帝购物中心"
```

## 4. 一键启动器（Windows 子桌面双击推剧情，仅限本地 / 勿提上游 PR）

双击仓库根目录的 **`Start-HSR-Agent-Story.cmd`**（调用 `scripts/Start-HSR-Agent-Story.ps1`）：

1. 若 `127.0.0.1:27191` 未监听，自动启动 `D:\Documents\Lumine2-9070GRE\Stelle.exe` 并等待最多 `90s` 拉起低配 `StarRail.exe` 与 `pc_bridge.py`；
2. 校验 `input_enabled=true` 并打印当前游戏分辨率；
3. 启动 **`scripts/tools/pc_auto_story.py`**（使用 `minimap_planner.py` A\* 避障寻路、PC 对话跳过/确认、战斗自动倍速、卡住优先 `teleport_via_quest_goto` 传送脱困，并将全部动作与决策写入 `audit_log.py`）；
4. 关闭窗口或 `Ctrl+C` 时发送 `neutral` 释放按键，绝不强杀 `StarRail.exe`。

> **分辨率说明**：`hsr-agent` 原生参考空间为 **`2560×1440`（16:9）**，`ui_coords.py` / `observe.py` / `teleport.py` / `pc_auto_story.py` 会按抓图实际尺寸自动等比缩放到任意 16:9 分辨率（包括子桌面低配 `1920×1080`）。原有的 `scripts/tools/auto_story.py` 仅适配 Android 手柄 `1280×720`，PC 子桌面请使用 `pc_auto_story.py` 或一键启动器。
> **监工分工规范**：`pc_auto_story.py` 常驻主跑、`Lumine2-9070GRE` 按需脱困与在线监工交接契约（`last_stop.json`）见 [story-supervisor-spec.md](story-supervisor-spec.md)。

### 轻量监工控制接口（`scripts/tools/story_ctl.py`，仅限本地 / 勿提上游 PR）

减少在线监工反复 `snap` 截图与 Token 消耗：

```powershell
# 纯 JSON 状态汇总（bridge / auto_story / last_stop / audit，不抓图）
python scripts/tools/story_ctl.py status [--audit-dir PATH]

# 仅在需要视觉判断绕圈/解谜时，拼 1 张 960x540 的 2x2 对比图并输出紧凑 JSON
python scripts/tools/story_ctl.py sheet [--count 4 --interval-s 2.0]
python scripts/tools/story_ctl.py sheet --images f1.jpg f2.jpg f3.jpg f4.jpg --out cache/pc_bridge/watchdog_sheet.jpg

# 安全启停与按键复位（绝不杀 StarRail.exe / Stelle.exe）
python scripts/tools/story_ctl.py start [--max-steps 300 --max-minutes 30 --no-skip --no-focus]
python scripts/tools/story_ctl.py stop
python scripts/tools/story_ctl.py neutral

# 静默巡检：仅在退出 / 失联 / input_enabled=false / audit 停顿超时 / 到达 max-minutes 时输出 1 条 JSON 并退出
python scripts/tools/story_ctl.py watch --interval-s 15 --stall-warn-s 90 --max-minutes 30
```

## 5. 协议与安全边界

- **6 片 30 Hz 固定契约**：每个动作 batch 为 `200 ms`；`dx/dy ∈ [-10000, 10000]`、`wheel ∈ [-120, 120]`（`pc_bridge.py` 在 `plan_action` 中会将滚轮格数乘以 `120`，适配器已自动将 Win32 `±120` 单位归一为格数）。
- **允许按键**：`W/A/S/D/SHIFT/F/E/Q/M/V/ESC/ENTER/TAB/1-4` 与 `LMB/RMB/MMB`；`SPACE/ALT/CTRL/WIN` 等受限键会被显式拒绝。
- **坐标空间**：保持 PC 16:9 布局与 `f_template.json`（与 `win32` 相同，`TeleportRunner` 按 `2560×1440` 参考系等比缩放到当前 `1920×1080` 客户端）。
- **统一审计**：`nav_pc_bridge.py` 执行的高层动作会尽力通过 `note` RPC 写入 `Lumine2-9070GRE/standalone/windows-rocm-dev5/results/logs/audit/activity.log`（旧版桥不支持 `note` 时静默降级）。
- **不做绕过**：适配器不绕过 UAC、Session 0 隔离或 `pc_bridge.py` 的 PID/HWND/会话校验。
