# Phase 3：声明式路线引擎、录制回放与成就/宝箱集成

> **必读总规范**：[00-README-architecture.md](00-README-architecture.md)  
> **前置依赖**：Phase 2（`map_cache.py`、`localizer.py`）已合并推送至 `origin/main`。  
> **执行位置**：`louis@192.168.27.3` 上 **`D:\Documents\hsr-agent`**（通过 SSH 操作）。

---

## 1. 目标

让 HSR-AGENT 的 **81 张 `nav/hybrid` 成就卡** 与 **`guides/chests/` 宝箱路线** 彻底摆脱「LLM 回合制走路（停→截图→想→走 2 秒）」：建立**基于大地图归一化坐标的声明式路线 Schema v1**、**一键路线录制器**、**零 LLM 回放执行器**，并接通 `scripts/validate_guides.py` 校验链路。

## 2. 声明式路线 Schema v1（`routes/schema.v1.json`）

核心原则：**存空间坐标与语义动作，严禁存易漂移的屏幕像素坐标或「按住 W 3.2 秒」死计时。**

```json
{
  "schema_version": 1,
  "id": "4044305",
  "kind": "achievement",
  "title": "虫鸣秘闻：虹彩尽头",
  "planet": "翁法罗斯",
  "submap": "「云端遗堡」晨昏之眼",
  "floor": "2层",
  "start_anchor": null,
  "verified": false,
  "status": "draft",
  "notes": "示例结构；实际归一化坐标需通过 recorder.py 实机录制后方可设为 verified=true",
  "waypoints": [
    {
      "x": 0.62,
      "y": 0.71,
      "floor": "2层",
      "mode": "sprint",
      "radius": 0.015,
      "facing_deg": null,
      "action": "none",
      "f_targets": [],
      "f_excludes": [],
      "note": "锚点出发沿外圈弧路"
    }
  ]
}
```

支持的 `action` 枚举：
- `none`：经过即过（用于中间路径点）
- `interact_f`：到点后检测 `[F]` 文本命中 `f_targets`（排除 `f_excludes`）才按 `F`
- `interact_scroll_f`：多个交互选项重叠时，滚轮下滚逐项 OCR 找到 `f_targets` 再按 `F`（对应 `lessons-learned.md` 的三选项宝箱痛点）
- `press_key`：仅允许白名单非高危移动/交互键（如 `v`、`e`、`space`、`f`），严禁无约束任意按键
- `wait_ms`：有上限短等待（如 `<= 5000ms`）
- `handoff_puzzle`：抵达解谜/机关点位后干净暂停并回传 JSON + 紧凑现场图（交给上层专项脚本或 LLM 处理唯一解谜！）

**硬性安全约束**：
- 校验时强制扫描所有 `f_targets` / `note` 与交互词是否命中 `ui_coords.get_hard_block_texts()`（如星琼/分解/一键领取/补充开拓力等），命中则拒绝加载或报错。
- 严禁把 `verified: true` 写进未实机验证的示例/草案路线！

## 3. 具体交付清单

### 3.1 `scripts/nav/route.py`
- `RouteSpec`、`RouteWaypoint` 数据结构 + `load_route(path)`、`save_route(spec, path)`、`validate_route(spec) -> list[str]`。
- 校验项：Schema 版本、坐标范围 `[0,1]`、`radius` 合理区间、楼层格式、`action` 枚举、安全硬拦截词、禁止空航点（除非纯 `handoff_puzzle`）、`verified=true` 时需有 `verified_at` 或来源备注。
- 导出 JSON Schema 文件：`routes/schema.v1.json`。

### 3.2 `scripts/nav/recorder.py`
- 轻量 CLI：`python scripts/nav/recorder.py --out routes/...json --planet ... --submap ... --floor ... --id ... [--backend pc_bridge|win32] [--poll-ms 400] [--offline-trace <dir>]`
- 工作流：
  - 基于 `map_cache` + `localizer` 持续记录大地图归一化位姿 `(x, y, floor)` 与 `[F]` 文本事件（只读抓屏，不抢用户按键）；
  - 结束时自动做**路径 RDP 简化**（保留关键拐点、楼层变化点、`[F]` 交互点）；
  - 导出合法 Schema v1 JSON（默认 `status="draft"`, `verified=false`）；
  - 若某帧无法定位到 `M` 图，标记 `unlocalized` 警示而不写入脏 `(0,0)` 坐标；
  - 支持 `--offline-trace` / `--from-jsonl` 以便离线单测和从 `telemetry.py` 轨迹一键转路线。

### 3.3 `scripts/nav/runner.py`
- CLI 入口：`python scripts/nav/runner.py --route routes/...json [--backend pc_bridge|win32] [--dry-run] [--skip-teleport] [--max-minutes 10] [--json-out ...]`
- 执行流水线：
  1. `validate_route` 安全校验（不通过立即退出非 0）；
  2. `--dry-run`：仅输出解析后的航点计划、全局拓扑校验与安全检查报告，不发键鼠；
  3. 非 `skip-teleport` 且 `start_anchor` 非空：调用 `teleport.py` 传送至起始锚点/楼层；
  4. 加载/抓取 `map_cache`，通过 `localizer` 定位起点；
  5. 逐航点驱动 `LocalNavController`（远距先由 `map_cache` 全局 A\* 拆中间路标，近距由 `LocalCostmap` + Pure Pursuit 精准靠拢）；
  6. 执行航点动作（`interact_f` / `interact_scroll_f` 必查 `safety_hard_block_texts`；遇 `handoff_puzzle` 立即干净暂停并输出结构化交接 JSON + 停点路径）；
  7. 输出简洁 JSON 战报：`{ok, route_id, status, waypoints_done, total_waypoints, elapsed_s, teleport_used, blocked_reason, last_pose, diag}`。
- **并发与窗口安全**：复用 `ensure_can_control()` 与 `neutral()` `finally` 释放。

### 3.4 与攻略库、校验器、文档的集成
- **`routes/README.md`**：说明目录结构、Schema 字段、`录制 → 校验 → dry-run → 实机试跑 → 转正 verified=true` 标准 SOP。
- **新增 3 条草案模板路线**（选取现有 `guides/achievement/` 或 `guides/chests/` 的高价值目标，例如 1 条翁法罗斯 `nav` 成就 + 2 条宝箱/众秘探奇代表卡片），**全部严格标注 `"verified": false, "status": "draft"`，坐标仅用占位/示意并注明需 `recorder.py` 实机录制替换**；也可提供纯离线仿真用的完整测试路线放到 `tests/fixtures/`。
- **`scripts/validate_guides.py`**：新增可选校验支持——若成就或宝箱卡片 frontmatter 存在 `route` 字段（不强迫现有 157 张卡片改格式），校验对应文件存在且通过 `nav.route.validate_route()`；确保现有 `validate_guides.py` 默认运行 100% 通过零回归。
- 更新 `docs/architecture.md`（阶段 3 状态说明）与 `scripts/README.md`（补 `nav/`、`recorder.py`、`runner.py` 入口）。

## 4. 测试与验收标准

1. 新增单测（全离线，零实机依赖）：
   - `tests/test_nav_route.py`：Schema 合法/非法用例、安全硬拦截词拦截、`verified=true` 约束、坐标越界拦截。
   - `tests/test_nav_recorder.py`：模拟轨迹 JSONL → RDP 简化 + 保留 `[F]` 与换层关键点 + 丢弃 `unlocalized` 帧 → 导出后直接通过 `validate_route`。
   - `tests/test_nav_runner_sim.py`：配合 `FakeNavAdapter` 端到端回放多航点路线：
     - 正常多弯道 + `[F]` 精确交互命中；
     - `interact_scroll_f` 模拟三选项滚轮选中「普通战利品」；
     - `handoff_puzzle` 正确停下并输出交接 JSON；
     - 途中遇临时 3D 障物绕行后仍到达下一航点；
     - 安全词拦截立即中止且未按下 `F`。
2. 运行 `python scripts/validate_guides.py` 全绿。
3. 运行全量 `unittest` 全绿。
4. 只提交本阶段文件，commit 并 SSH URL `git push` 至 `origin/main`。

## 5. 严禁事项

- 严禁把未经实机跑通的草案路线标成 `verified: true`。
- 严禁在路线文件中写入 `2560×1440` 或 `1920×1080` 硬编码屏幕像素点击或固定秒数 `hold W`。
- 严禁绕过 `safety_hard_block_texts`。
