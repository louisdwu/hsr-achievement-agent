# HSR-AGENT 寻路系统升级总览与架构规范

> **状态**：设计完成，按阶段分 5 个工作会话顺序执行。进度跟踪见 [STATUS.md](STATUS.md)。  
> **适用仓库**：`louis@192.168.27.3` 上的 **`D:\Documents\hsr-agent`**（单一事实源，严禁在开发机重建副本）。  
> **镜像路径**：阶段 0 会话将本目录纯文本文档同步至 `D:\Documents\hsr-agent\docs\nav-upgrade\` 并推送至 `origin/main`（SSH URL）。

---

## 1. 背景与现状诊断（基于代码与实机证据）

### 1.1 定量现状
- `guides/achievement/index.json` 共 **157** 张成就卡片：`nav=65`、`hybrid=16`、`script=51`、`combat=21`、`manual=4`。**超过一半（81/157 ≈ 51.6%）依赖寻路**，另加 `guides/chests/` 跨星球战利品路线。
- 现有核心模块：
  - `scripts/tools/minimap_planner.py`（~1111 行）：单帧 `200×200` 小地图（`MM_INNER_RADIUS=74`）提取暗灰地板 + 中心线加权 A\* + RDP 简化 + 宝箱图标检测（`detect_chest_icons` / `detect_map_chests`）。
  - `scripts/tools/pc_auto_story.py`（~1653 行，**local-only 严禁提上游 PR**）：PC 子桌面自动剧情主循环，接入 `minimap_planner`、`detect_screen_quest_diamond`、`teleport_via_quest_goto`、`pc_bridge`。
  - `scripts/tools/auto_story.py`（~1456 行）：Android 手柄版自动剧情主循环，重复实现了状态机、图标检测、转向与脱困逻辑。
  - `scripts/tools/chest_hunter.py`（~558 行）：仅追逐同层小地图可见宝箱，遇 `CHEST_OTHER_FLOOR` 或障碍即停。
  - `scripts/tools/teleport.py`（~2299 行）：跨星/跨子图/跨层传送，已有 `ensure_map_open`、`detect_floors`、`detect_current_floor`、`detect_player_marker`、`detect_solid_white_anchors`、`teleport_via_quest_goto`（含边缘金菱二击居中与 2.5s 轮询修复）。
  - `scripts/backends/nav_pc_bridge.py`（~311 行）：分段转角（`TURN_FLICK_MAX_PX=360`）、`_move_loop`（仅支持 `stop_on_f`，无位移防卡顿）。
  - `scripts/calibration.json`：`1920×1080`，`px_per_deg=14.3`（线性区 `<=360px`）。

### 1.2 实机卡死案例（2027-01-02 `谧林啊，思者缘何失语`）
- 证据：`D:\Documents\hsr-agent\cache\pc_bridge\last_stop.json`、`last_stop.jpg`、`pc_auto_story.log`。
- 现象：`「呓语密林」神悟树庭`，玩家卡在树根/窄台边缘，右上角小地图边缘与主画面均钳着带 **`→|` 入口标志** 的金色任务菱形（`167米`），小地图底部也有白色 `→|` 图标，真实弯路在西北方向（`~320°`）。
- 死循环轨迹：`step 26/67` 两次 `teleport_quest_goto_ok` → `fallback_hdg=30.6..35.4` 盲冲树干 → 短暂算出 `astar_hdg=320.2/328.4` → 又退回 `astar_hdg=24.2` → `recoveries=3` / `stall-limit` 停机。
- 根因：
  1. **A\* 失败时直冲 `fallback_hdg`**：`pc_auto_story.py` 在 `segs` 为空时退回 `atan2(ox, -oy)`，对边缘钳位目标必撞墙。
  2. **无记忆单帧规划**：不记录已访问死胡同、撞过的 3D 障碍物（树根/栏杆/花盆在 2D 小地图不可见），也不记录已失败的传送锚点。
  3. **冲刺段开环盲跑**：`cli.key_hold("w+shift", hold_ms=800, post_ms=150)` 中途不看 `[F]` 刹车、不测位移。
  4. **图标语义粗糙 & 双端重复**：`detect_minimap_gold_target` 只按 HSV 选最大轮廓，不区分钳位、`▲/▼` 跨层、`→|` 过门；PC 与 Android 各写一套导航状态机。

---

## 2. 总体架构：三层混合导航内核（`scripts/nav/`）

### 2.1 方案选型理由
| 方案 | 优点 | 缺点 | 结论 |
| --- | --- | --- | --- |
| 纯局部小地图 A\*（现状） | 零资产、快 | 近视、无记忆、无法复用于成就 | 仅作降级模式 |
| 全量预制大地图包（传统 `world_patrol`） | 全局定位准 | 6 周一版本维护昂贵、涉及地图版权资产 | 不采用 |
| **按需 `M` 大地图拓扑 + 北朝上小地图定位 + 持久局部代价图 + 声明式路线** | **零版权资产、零显存、跨房跨层可规划、可录制复用成就路线** | 需实现缓存与双通道定位 | **采用** |

> **关键红利**：《崩坏：星穹铁道》小地图**北朝上、不随镜头旋转**（只有中心蓝箭头与浅蓝视野扇形会转），因此常规跟踪与重定位无需重型旋转不变 SIFT，纯 CPU 用 **边缘/道路掩码 + 相位相关 + 多尺度 masked `matchTemplate`** 即可高速稳定运行。

```mermaid
flowchart TD
    subgraph Goal["目标输入层"]
        G1["自动剧情\n任务菱形 / →|入口 / ▲▼楼层 / V指引"]
        G2["成就 & 宝箱\n声明式路线 JSON（大地图归一化坐标）"]
    end

    subgraph Core["统一纯 CPU 导航内核 scripts/nav/"]
        M["全局地图层 map_cache.py\n按需抓取 M 图并本地缓存\n全局 A* / 锚点拓扑 / 失败锚点黑名单"]
        L["定位与图标层 localizer.py + markers.py\n北朝上 road_mask 匹配 + 相位相关\n视野锥/箭头滤波 + 图标语义分类"]
        P["局部战术层 costmap.py + planner.py\n多帧融合通行栅格 + 动态障碍盘\n访问热力图 / 前沿 BFS（禁盲冲）"]
        C["闭环执行层 controller.py\nPure Pursuit + 100~150ms 切片\n实时 F 刹车 / 边走边转 / 记忆脱困链"]
    end

    subgraph Out["执行与兜底"]
        A["NavAdapter\npc_bridge / win32 / android_scrcpy / fake"]
        R["分级脱困链\n切向滑行 → 面包屑回溯 → 换锚点传送 → 按需 Lumine2 VLA"]
    end

    G1 --> M
    G2 --> M
    M -->|"中间路标队列 (15~25m)"| P
    L -->|"Pose2D (x,y,floor,yaw,conf)"| P
    L -->|"实时位移 / F / 图标"| C
    P -->|"平滑折线"| C
    C --> A
    C -->|"局部阻塞/失位"| R
    R -.->|"黑名单/重定位"| M
    R -.->|"动态障碍盘"| P
```

---

## 3. 目标目录布局（`D:\Documents\hsr-agent\`）

```text
scripts/nav/
  __init__.py        # 统一导出
  types.py           # 数据结构（dataclass）
  markers.py         # 小地图/主画面图标语义识别
  costmap.py         # 多帧融合局部代价图、动态障碍盘、热力图、面包屑栈
  planner.py         # 距离场 A*、视线拉直/RDP 平滑、前沿 BFS、航向/镜头滤波
  adapter.py         # NavAdapter 协议及 pc_bridge/win32/android/fake 实现
  controller.py      # Pure Pursuit 闭环控制器与记忆脱困状态机
  map_cache.py       # 按需 M 大地图抓取、掩码提取、缓存与全局 A*（阶段 2）
  localizer.py       # 北朝上双通道定位与比例自标定（阶段 2）
  route.py           # 声明式路线 Schema v1 解析与安全校验（阶段 3）
  recorder.py        # 路线录制与 RDP 压缩导出（阶段 3）
  runner.py          # 路线回放 CLI 与结构化战报（阶段 3）
  telemetry.py       # 可选调试轨迹记录（不含敏感信息）
  replay.py          # 离线回放与 2D 仿真迷宫压测工具
scripts/tools/
  nav_eval.py        # 离线语料基准评测 CLI（阶段 0）
routes/
  README.md
  schema.v1.json
  <planet>/<map>/<id>.json
cache/nav_maps/      # gitignored：按需缓存的 M 大地图提取结果
cache/nav_traces/    # gitignored：可选录制轨迹
tests/
  test_nav_*.py      # 全套离线单元测试与仿真基准
docs/nav-upgrade/    # 本套设计文档镜像
```

---

## 4. 统一数据契约（`scripts/nav/types.py`）

- **`Pose2D`**：`x: float`, `y: float`, `space: Literal["local", "bigmap_norm"]`, `floor: str | None`, `heading_deg: float`（`-1` 未知）, `camera_deg: float`（`-1` 未知）, `camera_snr: float`, `confidence: float`, `source: str`（`"phase"|"sp"|"template"|"local_only"`）。
- **`NavMarker`**：`kind: Literal["quest", "portal", "chest", "anchor", "enemy"]`, `x: float`, `y: float`（归一化 `200×200` 或大地图 `[0,1]`）, `dist_px: float`, `is_rim_clamped: bool`, `elevation: Literal["same", "up", "down", "unknown"]`, `has_portal_badge: bool`, `confidence: float`, `distance_m: int | None`。
- **`ObstacleDisk`**：`x: float`, `y: float`, `radius: float`, `weight: float`, `created_step: int`, `ttl_steps: int`, `reason: str`（`"stall_hit"|"edge_fail"`）。
- **`NavGoal`**：`kind: Literal["point", "heading", "frontier", "portal", "route_wp"]`, `target_xy: tuple[float, float] | None`, `heading_deg: float | None`, `radius: float`, `floor: str | None`, `f_targets: tuple[str, ...]`, `f_excludes: tuple[str, ...]`。
- **`NavStepResult`**：`status: Literal["moving","arrived","f_match","blocked","need_teleport","no_geometry","freeze_suspected","stopped"]`, `action: str`, `moved_px: float`, `elapsed_ms: int`, `f_text: str | None`, `heading_deg: float | None`, `debug: dict`。
- **`RouteSpec`**：见 [04-phase3-route-engine-and-guides.md](04-phase3-route-engine-and-guides.md)。

---

## 5. 硬性工程约束与红线（所有阶段会话必读）

1. **纯 CPU、零显存、零内存读取**：严禁读游戏内存、解包或修改游戏文件；严禁常驻 GPU 推理（RX 9070 GRE 真实显存 `11.94 GiB`，留给游戏与按需 `Lumine2` VLA）。常规单帧规划耗时目标 **`< 50 ms`**（不含 OCR）。
2. **远程单一事实源与测试环境**：
   - 所有源码、`.venv`、git 在 **`louis@192.168.27.3` 的 `D:\Documents\hsr-agent`**。
   - **`.venv` 无 pytest**，统一用：`cd /d D:\Documents\hsr-agent && .venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"`。
   - 工作区换行混合（`pc_auto_story.py`/`story_hud.py` 为 LF，`nav_pc_bridge.py`/`story_ctl.py` 为 CRLF）；编辑时保留原文件行尾。
   - 推送使用 SSH URL（如 `git@github.com:louisdwu/hsr-agent.git`），HTTPS 凭据在非交互 SSH 下不可用；`upstream`（`RobertLou/hsr-agent`）保持 `no_push`；**提交后直接推送到 `origin/main`**。
   - 仓内常有用户未提交文件（如 `progress/README.md`、`tmp_*.py`），只 `git add` 自己改的文件。
3. **安全与隐私红线**：
   - 严禁绕过 `config/ui_layout.json` 的 `safety_hard_block_texts` 与 `pc_auto_story.py` 的 `blocked-f-prompt` 校验。
   - 严禁把包含未涂黑 UID 的截图、`cache/`、`local/` 或未授权个人数据提交进 git。
   - `pc_auto_story.py`、`story_ctl.py`、`story_hud.py` 标为 local-only，严禁指引其混入上游 PR；通用模块 `scripts/nav/` 保持独立可复用。
   - 严禁在 SSH Session 0 内抓图、启停游戏/后端，也严禁在另一会话正在操控游戏时抢占窗口。
   - **严禁记录 `Stelle.exe` 文件大小**。
4. **向后兼容红线**：
   - 不破坏 `minimap_planner.py` 既有公开函数签名；
   - 不破坏 `pc_auto_story.py` 的 `pc-freeze-guard`（`mm=None` vs `0px`、`freeze_turn_seen` 复位条件）、`F_LOOP_MAX_PRESSES`/`F_LOOP_COOLDOWN_STEPS`、瞬态黑屏重试、`photo_success` 弹窗、`last_stop.json` 交接格式；
   - 不破坏 `teleport.py` 的「边缘金菱首击居中、二击出卡、2.5s 轮询、开图双帧复核」修复；
   - 不破坏 `nav_pc_bridge.py` 的 `TURN_FLICK_MAX_PX=360` 分段转角与 `_InputRetryClient`。
5. **诚实标注规则**：未经实机跑通的路线 JSON 一律标记 `"verified": false` / `"status": "draft"`，严禁编造假坐标标为已验证。

---

## 6. 阶段拆分与会话依赖

| 阶段 | 文档 | 核心交付 | 依赖 |
| --- | --- | --- | --- |
| **Phase 0** | [01-phase0-hotfix-and-eval.md](01-phase0-hotfix-and-eval.md) | 离线评测基准 + 禁 `fallback_hdg` + 动态障碍盘 + `→|` 钳位语义 + 150ms 切片闭环 + 锚点冷却 + 文档入仓 | 等 `cf1640d9` 结束后基于最新 `HEAD` |
| **Phase 1** | [02-phase1-nav-core.md](02-phase1-nav-core.md) | `scripts/nav/` 统一内核（`types`/`markers`/`costmap`/`planner`/`controller`/`adapter`/`telemetry`/`replay`）+ 2D 仿真基准 + 接入 `pc_auto_story` & `chest_hunter` | Phase 0 完成 |
| **Phase 2** | [03-phase2-bigmap-localization.md](03-phase2-bigmap-localization.md) | `map_cache.py` + `localizer.py`：按需 `M` 图全局 A\*、北朝上双通道定位、比例自标定、锚点黑名单切换、无图降级 | Phase 1 完成 |
| **Phase 3** | [04-phase3-route-engine-and-guides.md](04-phase3-route-engine-and-guides.md) | `route.py` + `recorder.py` + `runner.py` + `routes/schema.v1.json` + 试点草案路线 + `validate_guides.py` 集成 | Phase 2 完成 |
| **Phase 4** | [05-phase4-integration-and-docs.md](05-phase4-integration-and-docs.md) | `auto_story.py`（Android）对齐 `AndroidNavAdapter` + 全量回归/基准/安全审查 + `FINAL-REPORT.md` 收口 | Phase 3 完成 |

---

## 7. 会话交付标准（每阶段结束必回传）

1. 本阶段修改/新增文件清单与 git commit SHA（已 push 到 `origin/main`）；
2. `unittest` 全量运行结果（总测试数 / pass / skip / fail，禁止留红）；
3. 离线基准前后对比数据（规划成功率、盲冲率、重复撞墙次数、单帧平均/P95 耗时 ms）；
4. 明确区分「离线/仿真已验证」与「待实机空闲时验证」的项（附一键命令）；
5. 是否有接口微调或遗留风险需要下一阶段继承（供主控 Bot 校验后更新 `STATUS.md`）。
