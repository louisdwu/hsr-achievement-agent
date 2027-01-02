# Phase 1：统一纯 CPU 导航内核（`scripts/nav/`）与 2D 仿真基准

> **必读总规范**：[00-README-architecture.md](00-README-architecture.md)  
> **前置依赖**：Phase 0 已合并推送至 `origin/main`。  
> **执行位置**：`louis@192.168.27.3` 上 **`D:\Documents\hsr-agent`**（通过 SSH 操作）。

---

## 1. 目标

将散落在 `pc_auto_story.py`、`minimap_planner.py`、`chest_hunter.py` 中的局部导航、图标识别、动态代价图、航向滤波、Pure Pursuit 闭环控制与脱困状态机，统一沉淀为**后端无关、可离线仿真压测的 `scripts/nav/` 内核**，并让 `pc_auto_story.py` 与 `chest_hunter.py` 首批接入，为 Phase 2（大地图定位）和 Phase 3（成就路线回放）打好地基。

## 2. 具体交付清单

### 2.1 `scripts/nav/` 核心模块
全部使用纯 Python + NumPy + OpenCV + Pillow，**零 Win32/ctypes 强依赖、零 GPU 显存**。

1. **`scripts/nav/__init__.py` & `scripts/nav/types.py`**
   - 按 [00-README-architecture.md](00-README-architecture.md) 第 4 节定义强类型 dataclass：`Pose2D`、`NavMarker`、`ObstacleDisk`、`NavGoal`、`NavStepResult`、`Waypoint`、`PlannerConfig`、`ControllerConfig`。

2. **`scripts/nav/markers.py`**
   - 统一封装小地图图标与主画面任务标记识别（复用 `minimap_planner.py` 的 `crop_minimap_rgb`、`detect_chest_icons`、`detect_map_chests`、`_classify_icon_elevation`，不要复制粘贴大段代码）：
     - `detect_minimap_quest_marker(im)`（从 Phase 0 迁移为共享实现，旧处保留转发）
     - `detect_minimap_portal_icons(im, walkable)`
     - `detect_minimap_chests(im, walkable)`
     - `detect_minimap_enemies(mm_rgb)`（保守检测小地图红点/三角敌怪，供未来避怪或冲刺预警，默认低权重）
     - `detect_screen_quest_marker(im, *, ocr_distance=False)`（复用 `pc_auto_story.py` 的几何空心菱形 Dice + 内环对比度算法，扩展可选 `has_portal_badge` 标志与距离 OCR 缓存）

3. **`scripts/nav/costmap.py`**
   - `LocalCostmap`（以玩家为中心或绑定跟踪位姿的固定尺寸滚动栅格，默认 `240×240` 或 `256×256` 对齐 `200×200` 小地图尺度）：
     - **多帧融合通行概率**（log-odds 或指数滑动投票）：有效减轻单帧半透明上层网格（如 `last_stop.jpg` 右上角阴影网格）、玩家箭头遮挡、图标噪点对墙体分割的抖动。
     - **平移对齐 (`shift(dx, dy)`)**：接收 `minimap_motion_px` 实测位移平滑平移历史栅格、障碍盘、访问热力图与面包屑栈。
     - **动态碰撞障碍盘 (`add_obstacle_disk`)**：支持 TTL 步数衰减与合并去重，区分 `stall_hit`（撞 3D 障物）和 `edge_fail`（航段反复失败）。
     - **已访问/死胡同热力图 (`mark_visited`, `visited_penalty_map`)**：记录近期经过区域与折返死路，抑制往复徘徊。
     - **面包屑栈 (`BreadcrumbStack`)**：记录可靠位移的历史节点，支持原路退回最近分岔口。
     - `reset()`：传送/切换场景时一键清空。

4. **`scripts/nav/planner.py`**
   - `HeadingFilter`：基于指令预测的航向/镜头先验滤波（`prior = prev_cam + commanded_delta`），当单帧观测跳变超阈值且 `camera_snr` 低时自动拒绝离群值（根治 `182→31→184` 晃动），保留 `camera` 与 `heading` 双源追踪与置信度。
   - `plan_local_path(costmap, goal, *, blocked_headings=None, config=...) -> PathPlan`：
     - 复用距离场中心线加权 A\*（叠加 `costmap` 动态障碍盘 + 已访问热力惩罚）。
     - **视线拉直（Line-of-Sight string-pulling）+ RDP 简化**：消除 8 邻域阶梯锯齿与频繁微小转角。
     - **前沿探索选择器**：当目标被钳位在边缘或不可直达时，用 geodesic BFS 在可达边界上评分挑选最优前沿点（严禁退回直线穿墙 `fallback_hdg`）。
     - **入口偏好**：当目标带 `has_portal_badge=True` 且视野内存在高置信 `portal` 图标在可走区域附近时，给予合理的入口节点加分。
   - `compute_pure_pursuit_heading(path, pos, lookahead_px=14.0)`：沿平滑折线取前视点计算目标航向，解决追 `segs[0]` 近距抖动问题。
   - `compute_wall_tangent_peel(dist_map, pos, prefer_dir)`：计算距离场梯度的左右切向方向，使脱困滑行顺着走廊方向而不是盲转 90° 顶墙。

5. **`scripts/nav/adapter.py`**
   - `NavAdapter`（`Protocol`）：统一 `capture()`, `screen_size()`, `focus()`, `neutral()`, `note(...)`, `key_hold(...)`, `move_slice(...)`, `turn_deg(...)`, `click_at(...)`, `drag(...)`, `scroll_at(...)`, `detect_f(...)`, `is_blocked_f(...)`, `teleport_quest_goto(...)`, `teleport_nearest_anchor(...)`。
   - `PCBridgeNavAdapter`：封装 `pc_bridge` + `_InputRetryClient` + `nav_pc_bridge`（**严格保留 `TURN_FLICK_MAX_PX=360` 分段转角与 `_verify_turn_overshoot` 自适应 `px_per_deg`**）。
   - `Win32NavAdapter`：薄封装 `scripts/nav_ctrl.py`（懒加载 Win32，在 Linux/无桌面环境下 import 不报错）。
   - `FakeNavAdapter`：纯内存仿真适配器（绑定 2D 栅格地图），供离线压测。

6. **`scripts/nav/controller.py`**
   - `LocalNavController(adapter, config)`：
     - **单步 `step(goal)` 与有界循环 `navigate_to(goal, max_steps=..., max_s=...)`**。
     - **大角原地转 / 小角边走边微调**（默认 `|err| > 35°` 停下转，`10° < |err| <= 35°` 边走边轻转或短脉冲修正，`<= 10°` 死区直行），结合 `HeadingFilter` 防震荡。
     - **100~150ms 闭环切片移动**：实时 `[F]` 刹车（强制 `safety_hard_block_texts` 校验）+ 实时位移快断（保留 `mm=None` 与 `0px` 语义区分）。
     - **分级记忆脱困状态机**：
       1. 撞障注入动态障碍盘 + 惩罚当前方向并立刻重规划；
       2. 局部连续卡顿 → 沿距离场切向滑行（L/R 交替，结合 `S+Shift` 短退）；
       3. 仍卡住 → 沿面包屑栈回退到上一个高自由度分岔口并封锁该死胡同边；
       4. 耗尽局部手段 → 返回 `status="need_teleport"`（由上层决定换锚点/quest_goto/VLA 兜底/停机）。

7. **`scripts/nav/telemetry.py` & `scripts/nav/replay.py`**
   - `telemetry.py`：默认关闭，开启时写轻量 JSONL 步级指标（不含未脱敏 UID 原图，可选只存 `200×200` 小地图裁剪条带），供排查和后续离线回归。
   - `replay.py`：内置 **2D 合成仿真测试集**（5 个典型障碍场景）：
     1. **树庭弯路场景**（复刻 `last_stop.jpg`：目标 NE 钳位、中间挡墙、真路绕 NW）；
     2. **不可见 3D 障碍场景**（小地图显示可走但仿真物理层藏有树根/栏杆，测试动态障碍盘绕行）；
     3. **U 型死胡同场景**（测试访问热力图 + 面包屑回退退出死胡同）；
     4. **窄门廊场景**（测试视线拉直 + Pure Pursuit 不刮墙、不抖动）；
     5. **途经 `[F]` 交互点场景**（测试高速冲刺中准确在 `[F]` 处刹车且不触发硬拦截词）。

### 2.2 首批业务接入（保留全部既有行为与 CLI）
- **`scripts/tools/pc_auto_story.py`**：世界导航分支委托给 `scripts/nav/`（`PCBridgeNavAdapter` + `LocalNavController`），保留 `pc-freeze-guard`、`F_LOOP` 冷却、瞬态黑屏重试、`photo_success`、失焦等待/手机菜单/解谜暂停（`cf1640d9` 改动）、`last_stop.json` 交接与 `--no-screen-diamond` / `--legacy-blind-sprint` 开关。
- **`scripts/tools/chest_hunter.py`**：`cmd_chase` 接入 `LocalNavController`（先保留原 CLI 参数与返回 JSON 结构，增强遇小障碍自动注入障碍盘绕行而不是 2-Strike 立即放弃）。
- `minimap_planner.py` 保持 100% 公开 API 兼容。

## 3. 测试与验收标准

1. 新增完整单测（零 Win32/网络依赖）：
   - `tests/test_nav_types_markers.py`
   - `tests/test_nav_costmap.py`
   - `tests/test_nav_planner.py`
   - `tests/test_nav_controller_sim.py`（跑通 `replay.py` 全部 5 个 2D 仿真场景，**5/5 达成目标/正确绕出死胡同/正确刹车，零盲冲循环**）
2. 性能基准：在主力机 `.venv` 纯 CPU 测量 `markers + costmap.update + planner.plan` 单帧耗时：**平均 `< 30 ms`，P95 `< 50 ms`**（不含 OCR）。
3. `nav_eval.py` 对比 Phase 0 基线：不退化且规划平滑度/抗抖动提升。
4. 全量 `unittest` 全绿（特别确认 `test_pc_auto_story.py`、`test_pc_bridge_backend.py`、`test_amphoreus_nav.py`、`test_quest_goto.py`、`test_story_ctl.py`、`test_story_hud.py` 全过）。
5. 保留文件原有行尾，只提交本阶段文件，commit 并 SSH URL `git push` 至 `origin/main`。
6. 同步更新 `docs/nav-upgrade/` 状态说明（如有接口变动）。

## 4. 严禁事项

- 本阶段不抓/不解析 `M` 大地图缓存（留给 Phase 2）。
- 本阶段不迁移 Android `auto_story.py`（留给 Phase 4）。
- 严禁破坏 `pc_auto_story.py` 的安全护栏或引入 GPU/Torch 依赖。
