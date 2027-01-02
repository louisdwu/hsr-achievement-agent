# 寻路升级执行进度跟踪（STATUS）

> 由主控 Bot（银狼）在每阶段工作会话完成并审核后更新。

| 阶段 | 文档 | 会话 / 请求 | 状态 | Commit | 测试结果 | 备注 |
| --- | --- | --- | --- | --- | --- | --- |
| Phase 0 | [01-phase0-hotfix-and-eval.md](01-phase0-hotfix-and-eval.md) | [req-726de7589b12](kettu://request/req-726de7589b12) | done | `944dc34` | `unittest` 383 pass / 10 skip / 0 fail | `nav_eval.py`、禁 `fallback_hdg`、`NavMemory`/frontier、150ms 切片闭环、`→|` 徽标 `(5,1)` 桥接 |
| Phase 1 | [02-phase1-nav-core.md](02-phase1-nav-core.md) | 本会话 | done | 待填（提交后见 `git log`） | `unittest` 405 pass / 10 skip / 0 fail；`replay.py` 5/5 | `scripts/nav/` 纯 CPU 内核、`MinimapFrame` 缓存（core avg 6.63ms / P95 12.25ms）、`nav_eval` 固定 100 帧快照 total avg 41.82→22.06ms、P95 61.57→35.81ms、wall_hit 0；`pc_auto_story` & `chest_hunter` 已接入 |
| Phase 2 | [03-phase2-bigmap-localization.md](03-phase2-bigmap-localization.md) | 待启动 | pending | - | - | 依赖 Phase 1 |
| Phase 3 | [04-phase3-route-engine-and-guides.md](04-phase3-route-engine-and-guides.md) | 待启动 | pending | - | - | 依赖 Phase 2 |
| Phase 4 | [05-phase4-integration-and-docs.md](05-phase4-integration-and-docs.md) | 待启动 | pending | - | - | 依赖 Phase 3 |

## Phase 1 补充说明
- **`detect_minimap_portal_icons` 召回核查**：在固定 100 帧快照（78 世界帧）中，`portal_icon_frames=0` 是因为当前样本无走廊内独立白色 `→|` 入口图标；`37/78`（47.4%）处真实 `→|` 均为附着在边缘钳位金色任务菱形右下的徽标（已由 `detect_minimap_quest_marker` 准确识别）。实查反例确认：`stall_step0019` 亮雾、`stall_step0023` 弧形白边、`stall_step0063 (150,77)` 亮竖条（`dark(<95)=4`）、`stall_step0142 (111,102)` 宽斜角亮边（`bw=24`）均被当前保守阈值（`V>=210, S<=50, dark_px>=10, 7<=bw<=22, 6<=bh<=18`）正确过滤，故保持保守防误报。
- **固定评测快照**：基线与对比统一使用 `cache/nav_eval/phase1_baseline_imgs/`（100 张快照，gitignored），避免后台滚动覆盖导致帧数漂移。
