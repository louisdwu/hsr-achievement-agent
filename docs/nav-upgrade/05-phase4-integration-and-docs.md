# Phase 4：Android 对齐迁移、总回归验收与文档收口

> **必读总规范**：[00-README-architecture.md](00-README-architecture.md)  
> **前置依赖**：Phase 3（`route.py`/`recorder.py`/`runner.py`）已合并推送至 `origin/main`。  
> **执行位置**：`louis@192.168.27.3` 上 **`D:\Documents\hsr-agent`**（通过 SSH 操作）。

---

## 1. 目标

完成 **PC 与 Android 双端统一**，跑通全量单元测试、离线回放与仿真矩阵验收，清理任何临时痕迹与文档断链，并输出一份诚实、量化的最终验收报告（含用户空闲时一键实机验收清单）。

## 2. 具体交付清单

### 2.1 `AndroidNavAdapter` 与 `auto_story.py` 对齐迁移
- 在 `scripts/nav/adapter.py` 补齐 `AndroidNavAdapter`（懒加载 `android_scrcpy`，确保 PC/Linux 无 Android 环境 import 不报错）：
  - **严格保留既有 Android 踩坑规则**（见 `docs/lessons-learned.md` 第 6 节）：
    - 登录页严禁 `tap`，仅发 `pad_btn a 200`；
    - 开导航地图优先 `tap 92 101`（手柄模式小地图中心）；
    - 启动时 `steer_probe.py` 自动探测右摇杆有效性（`right_stick` vs `left_stick` 横推）；
    - 贴空气墙先左摇杆后退脱墙再转向；
    - 镜头重读双帧一致 `stable_minimap_camera`（可与 `HeadingFilter` 协同）；
    - 熔断后键位护栏 `POST_FUSE_KEY_GUARD` 绝不误按 `A`。
- 将 `scripts/tools/auto_story.py` 中可共享的纯算法逐步委托至 `scripts/nav/`（`markers`、`costmap`、`planner`、`HeadingFilter`），**不做破坏性推倒重写**，确保 `tests/test_auto_story.py`、`tests/test_amphoreus_nav.py`、`tests/test_quest_goto.py`、`tests/test_android_backend.py`、`tests/test_teleport_backends.py` 零回归！
- 若某处迁移风险高于收益，保持薄适配封装并在最终报告中如实说明边界。

### 2.2 全量离线验收与审查矩阵
在主力机 `.venv` 下依次执行并记录真实输出：
1. **全量单元测试**：`.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"`（零失败，列出总测试数/pass/skip）。
2. **攻略与路线校验**：`.venv\Scripts\python.exe scripts\validate_guides.py`（零错误）。
3. **离线语料评测（若本地存在 `stalls/` / `last_stop.jpg`）**：跑 `scripts/tools/nav_eval.py` 对比 Phase 0 基线与 Phase 4 最终值（平均/P95 ms、直达/前沿率、盲冲次数）。
4. **仿真场景矩阵**：跑 `scripts/nav/replay.py` 全部 5 个 2D 仿真场景 + 路线回放仿真用例，记录通过率与步数。
5. **安全与隐私静态审查**：
   - 确认 git 跟踪文件中**无** `cache/`、`local/`、`routes` 伪造 `verified: true`、UID 截图、密钥、`Stelle.exe` 字节数；
   - 确认 `git remote -v` 中 `upstream` 仍为 `no_push`，`pc_auto_story.py` 等 local-only 边界文档清晰；
   - 确认 `git status --short` 只含本阶段预期改动（保留用户原有未跟踪文件）。

### 2.3 实机验证清单（严禁抢占运行中进程！）
- **先检查**是否有正在运行的 `story_ctl` / `pc_auto_story` 或用户在操控游戏。
- **因为 SSH 处于 Session 0 且游戏可能正被其他会话使用**：默认**不**擅自启停游戏/抢占窗口/发键鼠；改而在报告中提供清晰的一键实机验收命令（含 P0 `谧林` 场景复跑、`runner.py --dry-run`、录制一条真实成就/宝箱路线、`chest_hunter --bigmap-plan` 试用步骤与回退开关 `--legacy-blind-sprint` / `--no-bigmap`）。

### 2.4 文档收口
- 新增 `D:\Documents\hsr-agent\docs\nav-upgrade\FINAL-REPORT.md`：
  - 各阶段 commit SHA 与交付总览；
  - 关键量化指标前后对比表（Phase 0 → Phase 4）；
  - 双端兼容性矩阵（`pc_bridge` / `win32` / `android_scrcpy`）；
  - 诚实列出「已离线/仿真验证」vs「待实机验收」与已知限制（如 `→|` 复杂剧情机关、`ROTATE` 2D 投影、无大地图副本、需实机录制坐标的草案路线）；
  - 用户空闲时的快速验收与回滚指南。
- 检查 `docs/nav-upgrade/00-README-architecture.md`、`docs/architecture.md`、`scripts/README.md` 与 `routes/README.md` 之间无断链。
- 全部 commit 并通过 SSH URL `git push` 至 `origin/main`。

## 3. 验收标准

- 所有离线测试、校验、仿真矩阵 100% 通过；
- `FINAL-REPORT.md` 完整且数据全部来自真实命令输出；
- 无未提交本阶段文件、无多余临时垃圾文件；
- `origin/main` 已推送最新提交。
