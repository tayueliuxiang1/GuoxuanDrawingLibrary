# 国轩图库自动审核判断逻辑优化交付报告

- 日期：2026-11-26
- 范围：全局自动审核判断逻辑；未改拆分算法、数据库结构与正式数据
- 风险等级：L3（独立审校/Reviewer 裁决逻辑），未执行正式发布

## 1. 修改文件清单

| 文件 | 变更 |
|---|---|
| `core/agent/reviewer.py` | 五态材质分类、声明差异分级、阻断条件收敛 |
| `core/agent/contracts.py` | `IndependentUnitObservation` 增加材质分类/冲突类型审计字段 |
| `modules/ledger_linker.py` | Excel 总账材质比对从“规范值不等即冲突”改为五态判定 |
| `tests/unit/test_review_recognition_classification.py` | 新增 14 项专项测试 |

未修改：`business_panel.py`、`review_evaluator.py`、`engineering_admission_gate.py`、`core/admission.py`、`core/sandbox_manager.py`、`database/schema.sql`、原始图纸、黄金数据集、正式图库。

## 2. 阻断逻辑修改前后差异

| 路径 | 修改前 | 修改后 |
|---|---|---|
| S2 材质声明比对 | M3 与独立提取规范集合不等即写 discrepancy，`auto_confirmed` 时阻断 | 先做五态分类；`6005-T5` 与 `6005` 为 PARTIAL 仅提示；MISSING/UNCERTAIN 不判冲突；材质差异不再单独阻断 S2 |
| S2 多处材质证据 | `len(canon_mats)>1` 即冲突，部分识别混同 | `classify_material_collection` 仅合金/热处理明确冲突记冲突，并记录分类与冲突类型 |
| S2 声明差异阻断 | 任一 discrepancy 且 `auto_confirmed` 即阻断 | 仅图号声明、候选列表/集合不一致阻断；材质热处理差异人工确认，保留“图号充分时 auto_confirmed + 材质告警”契约 |
| Excel 总账材质规则 B | Excel 规范值不在图纸集合或 Excel 空即冲突 | `classify_material_pair/collection`；仅牌号/双方均有时热处理冲突记冲突 |
| 审核页面三色 | 已按 error/warning/ok 映射红/黄/绿 | UI 未改；规则层不再把缺失/部分识别输出为 error |

保留：作废 `VER-001`、同号多内容 `ROLE-002`、牌号冲突 `MAT-001`、明确图号差异 `ID-004`、图号/候选篡改、证据链缺失、损坏单元、SHA-256 漂移、多图框漏拆/边界不确定、正式入库图号必备条件、人工决定绑定、事务恢复。

## 3. 字段审核规则对照

| 字段 | MATCH | PARTIAL | MISSING | UNCERTAIN | CONFLICT | 阻断 |
|---|---|---|---|---|---|---|
| 材质 | 规范化一致 | 6005-T5 与 6005 | 一侧缺失 | 无法解析 | MAT-001 牌号 / MAT-002 热处理 | MAT-001 error；MAT-002 warning；其余不阻断 |
| 图号 | 规范化一致 | 语义前缀/低置信 | ID-003 | 仅文件名证据 | ID-004 / ID-005 | 缺失等 warning；ID-004 error；ID-005 人工确认 |
| 图名 | 完整 | TITLE-002 | TITLE-001 | - | - | 不阻断 |
| 宽/高 | 一致 | 单侧识别 | DIM-001 | DIM-002 | DIM-003 | 差异 warning |
| 截面图 | 可用 | - | SEC-001 | SEC-001 | - | 不阻断 |
| 版本 | 一致 | VER-003 | VER-003 | VER-003 | VER-001 / ROLE-002 | 不完整 warning；真实冲突 error |
| 镜像/边界/清晰度 | - | - | - | ID-002 / FRAME-001 / IMG-001 | - | warning，不自动放行 |

## 4. 专项测试结果

证据：`.governance_runs/junit_specialized.xml`，14 tests，0 failures，0 errors。

| 要求 | 结果 |
|---|---|
| 6005-T5 与 6005 不阻断 | PASS，MAT-004 warning/PARTIAL |
| 6005-T5 与 6005-T5 通过 | PASS，PASS-000 ok/MATCH |
| 6005-T5 与 6063-T5 真实冲突 | PASS，MAT-001 error |
| 6005-T5 与 6005-T6 热处理冲突 | PASS，MAT-002 warning |
| 图号/图名/宽高/截面缺失或失败 | PASS，均 warning，无 error |
| 版本不确定 | PASS，VER-003 warning |
| 原有高风险阻断 | PASS，VER-001/ROLE-002 仍 error |
| 独立审校与总账关联五态 | PASS |

## 5. 保护规则回归结果

| 批次 | 证据 | 结果 |
|---|---|---|
| 定向规则/页面/总账/专项 | `junit_targeted_unit_gui.xml` | 48 PASS |
| 入库与独立审校集成 | `junit_targeted_integration.xml` | 33 PASS |
| L3 安全/契约/图号/拆分 | `junit_l3_mandatory.xml` | 11 PASS |
| 全量单元测试 | `junit_full_unit.xml` | 389 tests，388 PASS，1 SKIPPED（Windows 符号链接权限），0 FAIL |
| GUI 第一批 | `junit_full_gui_a.xml` | 19 PASS |
| 审核卡片三色/红灯入库防呆 | `junit_targeted_unit_gui.xml` | 12 PASS |
| 仪表盘告警 GUI | `junit_gui_dashboard.xml` | 4 PASS |

已实际覆盖：重复检查、多图框漏拆、真实版本冲突、正式入库门禁与事务回滚、草稿保存边界、原始文件保护、路径安全、黄金契约。

## 6. 未解决问题及风险

1. **治理验收未闭环**：`preflight_final.json` 虽记录 OK，但 `verify_changes.py` 返回 `PREFLIGHT_STALE`，说明快照已过期；`select_tests.py --stage-end` 因初始 preflight 曾 BLOCKED（`database/guoxuan_library.db` 修改锚点）拒绝运行。未更新 `baseline_state.json`，不得宣布正式发布通过。
2. **全量回归为分批执行**：`tests/gui/test_review_workbench.py`、`test_section_dimensions_review.py`、`test_section_ocr_draft.py`、`test_ux_improvements.py`、`test_workbench_revision.py` 的整批命令被用户转入后台且未产出 JUnit，标记为 NOT RUN。与本次直接相关的 `test_review_rule_engine_panel.py` 已 PASS。
3. **L3 人工审批**：本次是用户直接授权的代码修改，但正式合入/生产发布仍需独立人工审批；CLI 参数不构成审批。
4. **ID-004 保留为高风险 error**：仅当图号与已关联总账明确不一致时触发；缺失/部分识别不进入该分支。若后续要求“图号与总账不一致也仅人工确认”，需单独变更并重新评估保护边界。
5. **生产数据库**：本次未写入正式库；测试会话中前后 SHA-256 校验通过。初始 preflight 的 DB 漂移是修改前已存在状态，非本轮代码编辑造成。
