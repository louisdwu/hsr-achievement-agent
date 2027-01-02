# 三层过剧情监工分工规范

本文件定义 PC 子会话（`HSR_BACKEND=pc_bridge`）自动推剧情的三层分工、停机交接包契约与脱困熔断规则，与 [subagent-executor-spec.md](subagent-executor-spec.md)（`hsr-executor-v2`）和 [pc-bridge-backend.md](pc-bridge-backend.md) 配套使用。

---

## 1. 三层分工

| 层级 | 组件 | 运行模式与资源 | 职责边界 |
| --- | --- | --- | --- |
| 第 1 层（常驻主跑） | `scripts/tools/pc_auto_story.py` | 零 Token 本地闭环（A\* 小地图寻路、PC 跳过/确认、战斗自动倍速、`teleport_via_quest_goto`） | 常规跑图、对话推进与常规战斗；退出时在 `finally` 中仅发一次 `neutral` 并原子写出 `cache/pc_bridge/last_stop.json` + `last_stop.jpg` |
| 第 2 层（视觉脱困） | `Lumine2-9070GRE`（`live_host.py --pc` 等 VLA 推理） | **按需拉起、用完即退**，平时绝不常驻占显存（1080p 峰值约 **`10.55 / 11.94 GiB`**） | 仅在 A\* 无法处理的三维短距视觉脱困（如窄门、障碍绕行、复杂视角对准）时临时启动；脱困完成立刻退出释放 RX 9070 GRE 显存 |
| 第 3 层（监工决策） | 在线大模型监工 | **事件驱动**，禁止逐帧轮询 | 仅在 `pc_auto_story.py` 退出后读取 `last_stop.json` + `last_stop.jpg` + `audit_log`；按停机原因查攻略、执行小步接管或熔断上报 |

> 正常暂停（`max-steps` / `max-minutes`）且 `ok=true` 时可直接续跑；其余退出（`ok=false`）才唤醒第 3 层监工处理。

---

## 2. 交接包契约（`cache/pc_bridge/last_stop.json`）

`pc_auto_story.py` 支持 `--stop-file` 覆盖默认路径（`--dry-run` 默认不覆盖真实停点文件，显式传 `--stop-file` 时才写入）。字段如下：

- `timestamp`：ISO-8601 退出时间
- `reason`：停机原因字符串
- `ok`：`max-steps` / `max-minutes` 为 `true`，其余异常/安全拦截/未捕获异常为 `false`
- `last_state` / `last_action`：最后识别状态与最后实际执行的动作
- `steps_run` / `skip_clicks` / `recoveries` / `stall_streak` / `ui_stuck`：运行计数
- `last_frame_path`：同目录下 `last_stop.jpg` 路径（无帧或保存失败为 `null`）
- `quest_title`：仅在退出时做一次 best-effort 左上角任务栏 OCR（依赖缺失或失败静默置 `null`）
- `audit_log_hint`：`Lumine2-9070GRE` `audit_log.py` / `pc_bridge` `note` RPC 线索

---

## 3. 停机原因分类处理表

| `reason` | `ok` | 监工处理动作 |
| --- | :---: | --- |
| `max-steps` / `max-minutes` | `true` | 正常阶段暂停；如无异常且目标未完成，直接续跑下一轮 `pc_auto_story.py` |
| `stall-limit` | `false` | 查 `last_stop.jpg` 与 `audit_log` 确认卡点（墙角/异层/解谜门/需切换角色或机关）；必要时查攻略，小步接管或按需拉起 `Lumine2` 脱困，恢复金点追踪后交回主跑 |
| `ui-stuck-limit` | `false` | 识别弹窗/剧情选项/教程引导/小游戏/登录页；若为教程/分支选项/小游戏则查攻略后小步操作；若为**登录弹窗/账号验证**则立刻停机上报用户 |
| `blocked-f-prompt:*` | `false` | 命中 `ui_coords.py` 安全红线词表（`领取全部`、`消耗星琼`、`跃迁`、`分解` 等）；**严禁代为确认**，核对 `last_stop.jpg` 后直接停机上报用户 |
| `max-skip-clicks` | `false` | 检查是否陷入反复弹窗或异常对话框死循环；若确为超长剧情且画面正常推进可确认后分段续跑，否则查攻略/人工确认 |
| `exception:*` / `interrupted:*` / 比例异常 | `false` | 先检查 `pc_bridge` 连接、进程与 `audit_log` 状态；不得盲目重启或强杀 `StarRail.exe` / `Stelle.exe`，定位修复后才可恢复 |

---

## 4. 查攻略顺序与小步接管

### 查攻略优先级
1. 本地 `guides/` 目录（已有卡片优先复用）；
2. `node scripts/bili-guide.mjs "<任务名>"`（必要时配合 `bili_clip_frames.py` 高帧率抽帧）；
3. 网页搜索补充机制或前置条件。

### 小步接管与交还规则
- 所有接管操作统一走 `HSR_BACKEND=pc_bridge` 的 `scripts/nav_ctrl.py` / `scripts/tools/teleport.py`；
- 步数预算直接复用 [subagent-executor-spec.md](subagent-executor-spec.md) 的 `hsr-executor-v2` 分级预算与弹性收尾规则；
- **交还条件**：一旦画面回到常规对话推进或大世界金点追踪状态，立即退出 `Lumine2`（若曾拉起）释放显存，交回 `pc_auto_story.py` 继续零 Token 主跑。

---

## 5. 防死循环熔断

- **同一卡点/任务最多尝试 2 种不同策略**（例如先传送重锚，再按攻略走位/按需拉起 `Lumine2`）。
- 2 种策略仍失败，或任意时刻命中安全红线（`blocked-f-prompt:*`、消费/抽取/分解确认）或登录/风控弹窗，**立即停机**，携带 `last_stop.json` 与 `last_stop.jpg`（以及必要 `audit_log` 摘要）上报用户，禁止原地无限重试。

---

## 6. 已知注意点

- `Lumine2-9070GRE` 的 `standalone/windows-rocm-dev5/pc_bridge.py` 存在 `import audit_log` 顺序问题（早于 `sys.path.insert(0, str(ROOT))`），在 `Stelle.exe` 以 `-I` 隔离模式启动时可能导致 `note` RPC 返回 `recorded: false` 且未写入 `activity.jsonl`。监工排障时若发现 `note` 未落盘，可改用 `audit_log.py`（如 `tail` / `note` 子命令）直接读写日志；本规范不改动 `Lumine2-9070GRE` 仓库。
