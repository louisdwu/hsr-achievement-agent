# Phase 0：止血补丁与离线回放基准

> **必读总规范**：[00-README-architecture.md](00-README-architecture.md)  
> **执行位置**：`louis@192.168.27.3` 上 **`D:\Documents\hsr-agent`**（通过 SSH 操作，勿在开发机建副本）。

---

## 1. 目标

以最小且高质量的改动立刻根治 `谧林啊，思者缘何失语`（`last_stop.jpg`）暴露的**「传送 → 盲冲 `fallback_hdg` → 撞树根 → 再传回原点」**死循环，同时搭好可重复的**离线回放评测脚本**，为 Phase 1~4 提供量化基线。

## 2. 开工前协调检查（必做）

1. `git status --short`、`git log -n 10 --oneline` 确认当前 `HEAD`。
2. **特别注意并行会话**：此前有会话 `cf1640d9`（「可靠性升级：失焦等待/手机菜单/解谜暂停/倒退脱困」）可能刚刚或正在修改 `pc_auto_story.py`。
   - 先核对 `git log` 中是否已有其提交；**绝不要覆盖、回滚或冲突修改**失焦等待、手机菜单识别、解谜暂停、`S+Shift` 倒退脱困、`CANNOT_OPEN_MAP` 修复等改动。
   - 若发现工作区有 `pc_auto_story.py` 未提交修改且不属于你，立即停下上报，不得强行覆盖。
3. 严禁启停正在运行的游戏或 `story_ctl` 进程，严禁在 SSH Session 0 内抓图。

## 3. 具体交付清单

### 3.1 镜像文档入仓
- 将本地 `/home/louis/.local/share/kettu/bots/bot-1cbd94b53cc9/workspace/notes/nav-upgrade/*.md` 复制到 `D:\Documents\hsr-agent\docs\nav-upgrade\`（纯 Markdown，无 UID 截图、无密钥）。

### 3.2 离线回放评测脚手架
- 新增 `scripts/tools/nav_eval.py`：
  - 支持 `--dir <img_dir>`（默认可选指向本地 `cache/pc_bridge/stalls` 与 `cache/pc_bridge/last_stop.jpg`，仅作本地评测输入，不提交图片进 git）。
  - 逐帧统计：小地图几何提取耗时（avg/P95 ms）、`walkable_px`、任务图标检测命中率、`is_rim_clamped` 比例、`has_portal_badge` 比例、A\* 直达成功率、**盲冲（straight-line fallback into wall）次数**、推荐航向分布、输出简洁 JSON 摘要（`--json-out` 可选）。
  - 提供 `--compare <baseline.json>` 打印前后差异。
  - **隐私保护**：若输出拼图调试图，只输出到 `cache/nav_eval/` 且不进 git。
- 在改动前先跑一次基线并记下数值（放入报告）。

### 3.3 任务图标结构化识别（升级 `detect_minimap_gold_target`）
- 在 `pc_auto_story.py`（或抽到小辅助函数）新增 `detect_minimap_quest_marker(im) -> dict | None`：
  - 保留 `detect_minimap_gold_target(im) -> tuple[int, int] | None` 兼容包装，避免现有单测与调用断掉。
  - 返回字段：
    - `xy`: `(cx, cy)`（归一化 `200×200`）
    - `dist_px`: 到 `(100, 100)` 的欧氏距离
    - `is_rim_clamped`: `dist_px >= 66.0`（或贴外环内侧）
    - `elevation`: `"same" | "up" | "down"`（复用 `minimap_planner._classify_icon_elevation` 思路检测图标上下亮白三角）
    - `has_portal_badge`: 检测金色菱形中心/旁侧白色 `→|` 或高对比度横向箭头特征（做保守判定并加合成单测，避免把普通任务菱形误判成入口）
    - `area`: 轮廓面积
  - 同时新增 `detect_minimap_portal_icons(im, walkable) -> list[dict]`：识别可通行区域附近/边缘的白色 `→|` 入口图标（注意排除外圈 UI 与玩家箭头），仅当置信度高时供前沿/入口导航使用。

### 3.4 彻底禁用盲冲 `fallback_hdg` + 动态临时障碍盘 + 前沿探索
- 在 `pc_auto_story.py` 世界导航分支：
  - 维护会话内轻量临时状态（可封装成小 dataclass/class，方便单测）：
    - `blocked_headings`: 近期连续卡顿方向的惩罚窗（方向角 + 剩余衰减步数 + 原因）
    - `local_obstacles`: 基于相对位移累计的**临时障碍盘列表** `[(ox, oy, r, ttl)]`（每次真实移动时随 `-dx, -dy` 平移，超出范围丢弃；每次判定卡顿/无位移时在前方 `camera_yaw` 处注入半径 `6~8px` 阻挡盘，TTL 约 `12~16` 步）。
    - `anchor_cooldown`: 记录刚执行过 `teleport_via_quest_goto` 的次数与时间戳/冷却步数，若同一周期刚传送回来又在短步数内再次原地卡住，优先走**前沿探索/大角脱离/切向滑行**而不是立刻重传回同一个锚点。
  - 规划时将 `local_obstacles` 叠加到 `walkable` / 惩罚图（不改 `minimap_planner.extract_walkable_mask` 默认行为，通过可选参数传入）：
    1. 目标在可走区域内且 A\* 有解 → 正常走 A\*；
    2. 目标不可直达（典型如 `is_rim_clamped=True`、`last_stop.jpg`）：**严禁直接返回 `atan2(ox, -oy)` 直冲**！改用 **geodesic BFS 前沿可达打分函数 `pick_frontier_heading(...)`**：
       - 在 `walkable` 减去动态障碍盘后，评估所有距玩家 `>= 12px` 且 `dist_map >= 1.5px` 的可达边界点（或可走通道末端）；
       - 综合打分：`geodesic_progress` + `bearing_reduction`（与目标方位夹角越小越好）+ `clearance_bonus`（远离墙） - `blocked_heading_penalty`（大幅惩罚近期撞过墙的方向角，如 `24°~35°`）；
       - 当所有候选都受阻或 `has_geometry=False` 时，再退回保守转向（`→|` 入口图标 / 主画面任务菱形 / `V` 指引）或触发脱困动作，绝不原地反复顶墙。
  - 保留并兼容 `cf1640d9` 的 `S+Shift` 倒退脱困与现有 `peel` 逻辑（两者互补：先防撞 + 动态绕行，真卡死时再倒退/大角脱困）。

### 3.5 冲刺段切片闭环（实时 `[F]` 刹车 + 位移快断）
- 升级 `scripts/backends/nav_pc_bridge.py` 的 `_move_loop`（保持向后兼容默认参数）：
  - 新增可选参数：`stop_on_stall: bool = False`, `stall_check_interval_ms: int = 250`, `stall_min_px: float = 1.5`, `f_check_fn`, `motion_fn`, `is_blocked_f_fn`。
  - 在 `w+shift` 冲刺期间以 ~`120~150 ms`（30Hz `BATCH_SLOTS` 切片）推进，每次间隔抓帧：
    - 若检测到 `[F]`：先跑 `blocked-f-prompt` / `safety_hard_block_texts` 校验；**安全且未在 F 冷却期**则立刻 `neutral()` 刹车返回 `stopped="F_PROMPT"`，不跑过头！
    - 若连续 2 个检测窗口小地图位移 `< stall_min_px`（且 `motion_fn` 返回有效数值，**注意 `None` 不误判为撞墙，保留 `pc-freeze-guard` 语义！**）：立刻 `neutral()` 截断切片并返回 `stopped="STALL_EARLY"`，主循环马上写入动态障碍盘并在下一拍绕行。
- 在 `pc_auto_story.py` 中用此闭环切片替代裸 `cli.key_hold("w+shift", hold_ms=800, post_ms=150)`（加 CLI 开关如 `--legacy-blind-sprint` 便于应急回退，默认启用闭环切片）。
- 保证 `pc_auto_story.py` 的以下语义 **100% 不退化**：
  - `pc-freeze-guard`（`freeze_streak` 只在 `mm=None` 累加；`freeze_turn_seen` 只在真实位移或 `delta>=STALL_DELTA_MIN` 复位）；
  - `F_LOOP_MAX_PRESSES=3` / `F_LOOP_COOLDOWN_STEPS=6`；
  - 瞬态黑/平帧抓图重试；
  - `photo_success` 弹窗；
  - `last_stop.json` / `story_state.json` / `stalls/` 写入格式。

## 4. 测试与验收标准

1. 新增 `tests/test_nav_eval.py` 与补充 `tests/test_pc_auto_story.py`、`tests/test_pc_bridge_backend.py`：
   - 合成「U 型墙 + 右上钳位金菱 + 西北走廊」用例：验证新版 **不输出直冲东北墙的 `fallback_hdg`**，而是输出指向西北弯路的 `frontier` 航向；
   - 合成「前方 2D 可走但连续两次无位移」用例：验证动态障碍盘注入后下一拍自动避开原方向；
   - 合成「冲刺中途出现 `[F]` 提示」与「命中 `safety_hard_block_texts`」用例：验证立刻刹车及安全拦截优先；
   - 合成「冲刺中途 `motion_fn` 返回 `0.0px` vs `None`」用例：验证 `0.0px` 快断而 `None` 不误判撞墙（保住冻结守卫）；
   - `detect_minimap_quest_marker` 合成图验证 `is_rim_clamped`、`elevation`、`has_portal_badge` 及旧函数兼容。
2. 若主力机 `cache/pc_bridge/stalls/` 和 `last_stop.jpg` 存在，跑 `nav_eval.py` 对比基线与改动后（**特别核查 `last_stop.jpg` 不再输出朝树干 `~30°` 的盲冲方向！**）。
3. 跑全量 `unittest`（零失败，注意跳过的用例数不异常增加）。
4. 保留原文件行尾（`pc_auto_story.py` LF，`nav_pc_bridge.py` CRLF），只 `git add` 本阶段文件，commit 并通过 SSH URL `git push` 至 `origin/main`。

## 5. 严禁事项

- 严禁修改 `auto_story.py`（留给 Phase 4）或提前重写 `scripts/nav/`（留给 Phase 1）。
- 严禁提交 `cache/`、`stalls/`、`last_stop.jpg` 或任何含未涂黑 UID 的图片。
- 严禁碰触运行中的 `StarRail.exe` / `story_ctl` 进程或做未授权实机操作。
