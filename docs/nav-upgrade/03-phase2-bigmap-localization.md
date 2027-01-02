# Phase 2：按需 `M` 大地图拓扑与北朝上定位

> **必读总规范**：[00-README-architecture.md](00-README-architecture.md)  
> **前置依赖**：Phase 1（`scripts/nav/`）已合并推送至 `origin/main`。  
> **执行位置**：`louis@192.168.27.3` 上 **`D:\Documents\hsr-agent`**（通过 SSH 操作）。

---

## 1. 目标

赋予 HSR-AGENT **真正的地图级全局寻路能力**：无需预先打包维护全游戏几十张版权大地图，而是在首次进入某 `(planet, submap, floor)` 时**按需抓取 `M` 大地图并缓存**，利用星铁小地图**北朝上不旋转**的优势做毫秒级双通道定位，实现 **100m+ 跨房间全局 A\* 拆中间路标**、**失败锚点黑名单切换**、**无图封闭场景优雅降级**。

## 2. 具体交付清单

### 2.1 `scripts/nav/map_cache.py`
复用 `scripts/tools/teleport.py` 现有能力（`ensure_map_open`、`read_map_header`、`detect_floors`、`detect_current_floor`、`detect_player_marker`、`detect_solid_white_anchors`、`_find_gold_quest_candidates`、`detect_map_chests`），不要重复造轮子：

- **缓存键与存储**：
  - 路径：`cache/nav_maps/<safe_key>/`（确认被 `.gitignore` 或 `.git/info/exclude` 忽略，**严禁提交进 git**！）。
  - 键：`(planet, submap, floor)` 归一化字符串 + SHA1 短哈希。
  - 内容：`canvas_meta.json`（抓图分辨率、画布 ROI、缩放档位/指纹、时间戳、检测到的锚点/入口/宝箱归一化坐标）+ `walkable.png`（二值通行掩码）+ `edges.png`（墙体/道路边缘图，供定位器匹配）+ `version` 字段（结构变化自动失效重建）。
- **大地图掩码提取 `extract_bigmap_walkable(full_im, canvas_roi)`**：
  - 遮掉大地图 UI 控件（顶部标题、左上宝箱计数、右侧子图/详情面板、左下楼层栏、底部缩放条）以及高亮图标本身（玩家箭头、锚点、金菱形、宝箱、蓝图标），再用局部暗灰/对比度 + 闭运算提取**主可通行区域与 Crisp 墙体边缘**。
  - 严禁把半透明外层背景或装饰底纹当成可通行地板；提供启发式质量评分 `quality_score`，质量过低时自动标记 `usable=False` 并降级为 `local_only`。
- **全局 A\* 与路标切分 `plan_bigmap_route(map_entry, start_xy, goal_xy, *, failed_edges=None, waypoint_spacing_px=...)`**：
  - 叠加失败边惩罚后跑全局距离场加权 A\*（在降采样网格如 `~400–600px` 宽上执行，耗时目标 **`< 40 ms`**！）。
  - 视线拉直后重采样为间距相当于 **小地图内圈半径 ~55–70%（约 `15~25m`）** 的全局路标队列 `list[tuple[float, float]]`（归一化大地图坐标 `[0,1]`）。
  - 当起点与终点在当前楼层不连通时，返回明确原因 `UNREACHABLE_SAME_FLOOR`（触发上层检查跨楼层 `▲/▼`、寻找 `→|` 电梯/传送门或调用 `teleport_via_quest_goto`）。
- **锚点注册与黑名单切换 `AnchorBlacklist`**：
  - 记录 `(submap, floor, anchor_xy)` → 失败次数、最近失败时间戳、冷却时间（例如默认 300s 内连续 2 次出发失败则标记冷却）。
  - `pick_next_anchor(visible_anchors, goal_xy, blacklist)`：优先选择「离目标最近且不在冷却中」的实心白锚点，所有锚点都冷却时才返回 `None` 交由兜底策略决定。
  - **关键护栏**：严守 `teleport.py` 现有修复（`ensure_map_open` 双帧校验、边缘金菱首击居中/二击出卡、2.5s 轮询面板、右侧子域面板排除）。

### 2.2 `scripts/nav/localizer.py`
针对 **星铁北朝上不旋转小地图** 设计的双通道纯 CPU 定位器：

- **Channel A — 快轨增量跟踪（目标 `< 5 ms/帧`）**：
  - 复用高通环形掩码相位相关测得帧间位移 `(dx, dy)`，配合指令速度先验更新预测位姿 `(px, py)`。
  - 在预测位姿周围小窗口（如 `±24px`）用 `edges.png` 做局部 masked `cv2.matchTemplate` 纠正累积漂移，更新置信度 `confidence`。
- **Channel B — 全局重定位（启动/传送后/漂移 `conf < 0.45`，目标 `30~80 ms`）**：
  - **SP 地标吸附**（OneDragon `sp_result` 思路）：若小地图与大地图同时检出 ≥2 个特征图标（如实心锚点/入口/宝箱），优先用相对偏移快速锚定搜索中心；单点则缩小候选窗口。
  - **多尺度边缘模板匹配**：只在小地图**不旋转**的 1 个朝向下，于合理缩放候选表（或已标定 `scale` 附近 `±15%`）对 `edges.png` 执行 `cv2.TM_CCOEFF_NORMED`（mask 屏蔽玩家箭头、外环、FOV 扇形），取峰值与次峰值比（peak-to-sidelobe ratio）判定唯一性与置信度，避免对称圆盘房间误锁！
- **比例自标定 `ScaleCalibrator`**：
  - 至少记录 2 组高置信配对点 `(mm_xy, bigmap_xy)` 或连续位移比率，稳健估计（中位数）`minimap_px_per_bigmap_px`，兼容 `1920×1080` / `2560×1440` / `3840×2160` 及不同子图缩放档位，并持久化至该子图 `canvas_meta.json`。
- **无 `M` 地图优雅降级**：
  - 若 `ensure_map_open` 失败、处于禁用地图的剧情副本/模拟宇宙，或 `quality_score` 低于阈值：自动切换 `mode="local_only"` 并进入冷却（如 30~60 步内不再反复按 `M` 打断流程），无缝退回 Phase 1 的 `LocalCostmap` + 滚动拼接。

### 2.3 业务接入（`pc_auto_story.py` & `chest_hunter.py`）
- **`pc_auto_story.py`**：
  - 新增 `--no-bigmap` 回退开关（默认启用）。
  - 遇到远距离目标（`is_rim_clamped=True` 或 `dist_m >= 35`）且未在 `local_only` 冷却时：按需开一次 `M` 提取/加载缓存、定位玩家与任务菱形、生成中间路标队列并关闭地图；随后全程在小地图闭环跟踪路标队列，**彻底解决 167 米钳位绕路问题**！
  - `need_teleport` 时查询 `AnchorBlacklist`：若 `quest_goto` 连续把玩家传回同一冷却锚点，则自动尝试 `pick_next_anchor` 切到次近锚点，或转干净停机交接（避免无限循环）。
  - 同步确保失焦/手机菜单/解谜暂停/`pc-freeze-guard` 均不受按 `M` 开图影响（开图前后校验状态）。
- **`chest_hunter.py`**：
  - 新增 `--bigmap-plan` 模式：按 `M` 扫描 `detect_map_chests` 全图宝箱 → 缓存掩码 → 用全局 A\* 排序出最短访问路线（含最近锚点分组）→ 逐站驱使 `LocalNavController` 跑图并 `[F]` 开箱（遇到跨层宝箱明确标记并切楼层/汇报）。

## 3. 测试与验收标准

1. 新增离线单测（纯合成大地图 + 裁切带噪/遮挡小地图，零实机依赖）：
   - `tests/test_nav_map_cache.py`：
     - 复杂多房 U 型走廊大地图掩码提取、全局 A\* 绕路、视线拉直与路标切分；
     - 起点终点断开返回 `UNREACHABLE_SAME_FLOOR`；
     - `AnchorBlacklist` 冷却与次近锚点切换；
     - 缓存读写、版本号失效、目录忽略规则。
   - `tests/test_nav_localizer.py`：
     - 北朝上小地图（含模拟 FOV 扇形、蓝箭头、外环、噪点、缩放差）重定位误差 **`< 3 px`**（大地图参考系）；
     - 连续 50 步增量跟踪累计误差收敛、对称房间低 peak-to-sidelobe ratio 拒绝误锁；
     - `ScaleCalibrator` 误差 **`< 5%`**；
     - 无 `M` 地图自动降级 `local_only` 且不再高频按 `M`。
2. 性能检查（主力机 `.venv` 纯 CPU）：
   - Channel A 增量跟踪 `< 5 ms/帧`；
   - Channel B 重定位 `< 80 ms`（典型 `500×500` 边缘图）；
   - 全局 A\* `< 40 ms`。
3. 检查 `.gitignore` / `.git/info/exclude` 确保 `cache/nav_maps/` 不会误入 git。
4. 全量 `unittest` 全绿，commit 并 SSH URL `git push` 至 `origin/main`。

## 4. 严禁事项

- 严禁抓取/下载/提交第三方网站版权地图包或游戏解包文件。
- 严禁在 `teleport.py` 中破坏已有的边缘金菱二击居中与双帧开图复核逻辑。
- 本阶段不写路线录制/回放 CLI（留给 Phase 3），不改 Android `auto_story.py`（留给 Phase 4）。
