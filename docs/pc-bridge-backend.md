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

## 4. 协议与安全边界

- **6 片 30 Hz 固定契约**：每个动作 batch 为 `200 ms`；`dx/dy ∈ [-10000, 10000]`、`wheel ∈ [-120, 120]`（`pc_bridge.py` 在 `plan_action` 中会将滚轮格数乘以 `120`，适配器已自动将 Win32 `±120` 单位归一为格数）。
- **允许按键**：`W/A/S/D/SHIFT/F/E/Q/M/ESC/ENTER/TAB/1-4` 与 `LMB/RMB/MMB`；`SPACE/ALT/CTRL/WIN` 等受限键会被显式拒绝。
- **坐标空间**：保持 PC 16:9 布局与 `f_template.json`（与 `win32` 相同，`TeleportRunner` 按 `2560×1440` 参考系等比缩放到当前 `1920×1080` 客户端）。
- **统一审计**：`nav_pc_bridge.py` 执行的高层动作会尽力通过 `note` RPC 写入 `Lumine2-9070GRE/standalone/windows-rocm-dev5/results/logs/audit/activity.log`（旧版桥不支持 `note` 时静默降级）。
- **不做绕过**：适配器不绕过 UAC、Session 0 隔离或 `pc_bridge.py` 的 PID/HWND/会话校验。
