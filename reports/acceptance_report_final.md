# 国轩图库 — 全项目最终收口验收与全量回归报告

验收时间：2026-11-21　工作区：`c:\Users\Administrator\Desktop\GuoxuanDrawingLibrary`
约束：**严格只读**，未修改任何业务源码、测试断言或数据库文件；所有产物仅写入 `logs/`（诊断日志/JUnit XML）。

---

## 阶段 1：工作区洁净度与 Preflight

### 1.1 `git status --short`（exit=0）
- 无 Git 提交历史；工作区有 **23 个顶层未跟踪条目**：`.agents/ .gitignore AGENTS.md README.md apps/ backups/ config/ core/ database/ docs/ golden_dataset/ governance/ logs/ modules/ original_dataset/ production/ pyproject.toml reports/ requirements.txt sandbox/ skills/ tests/ tools/`
- 临时调试脚本：**源码/测试/工具/治理目录中无 `debug_*.py`、`*_probe.py` 残留**（`modules/env_probe.py` 为基线内既有模块）
- 日志目录残留本次诊断日志（仅日志，未删除）：`logs/debug_chain*.log`、`debug_clear*.log`、`debug_rot*.log`、`debug_strip.log`、`m2_debug_run.log`、`accept_*.log/xml`
- `sandbox/` 既有验证产物规模：**26,034 文件 / 21,875 目录**（大量历史 `verify-*` 目录、`_db_snapshots/`、`_rejected-cleanup/`、`__pycache__/` 等；按约束仅列出未删除）

### 1.2 Preflight（治理预检入口 `tools/governance/preflight.py`）
命令：`.venv\Scripts\python.exe tools\governance\preflight.py --workspace . --output logs\accept_preflight.json`

| 项目 | 结果 |
|---|---|
| 退出码 | **0（OK）** |
| 工作区快照 SHA-256 | `4ec9ae8bf82d939c6d639ddfd3d976f8a02a82ba80e8207adcfcb17d1bf1bdab` |
| 策略 SHA-256 | `6c5fa1b0e97410187f7d89f2aec2b45e32b2a5b8814ca92fb390cf902be10073` |
| 基线更新时间 | `2026-11-20T17:28:21.135876+08:00` |
| 受保护资产漂移 | 0 |
| 规则/策略漂移 | 0 |
| 规则-技能兼容性 | compatible=true |
| 基线漂移文件数 | 35（含 `modules/drawing_identity.py`、`modules/autocad_bridge.py`、`apps/desktop/...` 等本验收之前的既有变更） |
| 环境 | Python 3.14.6 / pytest 9.2.0 / PyYAML 可用 |

---

## 阶段 2：四套件独立全量回归

| 套件 | 结果 | 用例统计 | 耗时 | 备注 |
|---|---|---|---|---|
| `tests/unit/` | **FAIL** | 248 用例：247 PASS / **1 FAIL** / 0 SKIP | 94.9s（JUnit 90.585s） | 本轮未复现 autocad_bridge 超时 |
| `tests/gui/` | **TIMEOUT/HANG** | 整包未产出报告；逐文件 57 例全部 PASS | 420s 首轮被杀；verbose 复跑 300s 再被杀 | 仅整包联跑复现，详见挂死定位 |
| `tests/golden/` | **PASS** | 1 用例：1 PASS / 0 FAIL / 0 SKIP | 1.2s | — |
| `tests/governance/` | **PASS** | 11 用例：11 PASS / 0 FAIL / 0 SKIP | 49.0s | — |

### 2.1 单元测试真实回归（非环境、非污染）
- 失败：`tests/unit/test_round3_inventory_excel_audit.py::test_identity_filters_standards_alloys_and_bare_project_prefix`（断言 L240）
- 现象：`assert '6061-T6' == 'AL6061-T6'`
- 单独复跑 1 次：**仍失败** → 真实回归（测试污染/环境偶发已排除）
- 根因：`modules/drawing_identity.py` L194-195 已将铝合金材质规范化为 `牌号-状态`（自动去掉 `AL` 前缀），测试期望仍为 `AL6061-T6`，属规格/断言漂移。该文件在 preflight 的 35 个既有漂移文件之列，非本次验收造成。

### 2.2 GUI 套件挂死
- 整包在 55 个用例后无输出；verbose 复跑最后停在 `tests/gui/test_workbench_revision.py::test_confirm_persists_full_form_before_admission_callback`（L247）
- 栈帧：`apps/desktop/views/review_page.py:2381` `QMessageBox.warning(...)`（模态对话框等待人工点击，无 Python 后续帧，faulthandler 无转储）
- 逐文件隔离：10 个文件均独立通过（合计 57 例），仅整包顺序执行时复现 → 套件级状态/模态交互问题

---

## 阶段 3：`tests/integration/` 挂死精准定位

方法：19 个文件逐一执行 `.venv\Scripts\python -m pytest tests/integration/<file>.py -v -s -o faulthandler_timeout=45`，外层 90~120s 硬超时保护；`pyproject.toml` 的 `-q` 会覆盖 `-v`，故复用 `-o addopts=` 强制 verbose。

### 3.1 真实挂死点（5 处，均附 faulthandler 栈帧）

| # | 挂死用例（测试文件:行） | 挂死执行点（应用代码:行） | 性质 |
|---|---|---|---|
| 1 | `tests/integration/test_dk2406_real_scan_regression.py:63`（`test_dk2406_real_scans_keep_truthful_sizes`，定义 L58） | `modules/section_preview.py:696` pdf_section → `:496` `_rotated_dimension_entries` → `modules/ocr_engine.py:305` `engine(...)` → onnxruntime `capi/onnxruntime_inference_collection.py:395 run` | 真实扫描大图 90°/270° OCR 推理 CPU 极慢（非死循环） |
| 2 | `tests/integration/test_dwg_autocad2027_split.py:127`（`test_real_autocad2027_dwg_split_all_scenarios`，定义 L42） | `modules/autocad_bridge.py:203` `proc.communicate(timeout=timeout)` ← `:271` `inspect_and_export_dxf`（测试 L145/L154 未传 `timeout_seconds`，走默认配置） ← `dwg_splitter.py:329` ← `drawing_split_engine.py:127` | 真实 `AcCoreConsole` 外部进程等待（本机无 AutoCAD 2027，环境性） |
| 3 | `tests/integration/test_m3_pdf_ocr_and_gui.py:172`（`test_m3_real_dk2406_3pages_rotated_pdf_fast_and_accurate`，定义 L164） | `pdf_splitter.py:844` → `section_preview.py:657` 全图 OCR → `ocr_engine.py:305` → onnxruntime `run` | 同 #1：大图 OCR 推理阻塞 |
| 4 | `tests/integration/test_stage1_local_first_agent.py:732`（`test_stage1_source_coverage_missing_page_bogus_filter_wrong_crop_and_valid_blank`，定义 L688） | `orchestrator.py:338` → `broker.py:305` → `pdf_splitter.py:308/733` → `void_detector.py:1335` `recognize_image` → `ocr_engine.py:305` → onnxruntime `run` | 同 #1：作废标记全图 OCR 推理阻塞 |
| 5 | `tests/integration/test_v11_review_admission_flow.py:202`（`test_v11_end_to_end_admission_gate_pending_official_void_and_failed`，定义 L71） | `apps/desktop/views/review_page.py:2381` `QMessageBox.warning(...)` | Qt 模态确认框等待人工点击（与 GUI 套件挂死同源） |

共性：`ocr_engine.py:305` 调用 RapidOCR/ONNXRuntime 同步推理，真实扫描件（DK2406 3 页）在 CPU 上单次数十分钟级；模态 `QMessageBox` 与真实 AutoCAD 子进程为另外两类阻塞源。

### 3.2 慢测（非挂死）
- `tests/integration/test_group_admission_recovery.py`：首轮 90s 硬超时被杀（26/28 完成）；`-o addopts=` verbose 重跑 **91.71s，28/28 PASS** → 慢测，非挂死。

### 3.3 逐文件执行明细（19 文件）

| 文件 | 状态 | 用例/耗时 |
|---|---|---|
| test_cad_excel_pdf_adapters.py | DONE | 3 例 / 1 FAIL（环境：KeyError 'AutoCAD 2027'）/ 4.6s |
| test_confirmed_filename_admission.py | DONE | 15 例全过 / 51.3s |
| test_dk2406_real_scan_regression.py | **KILLED** | 收集 5 例，前 2 例 FAIL，第 3 例挂死（#1）/ 90s |
| test_drawing_replacement.py | DONE | 7 例全过 / 5.4s |
| test_dwg_autocad2027_split.py | **KILLED** | 收集 1 例，挂死（#2）/ 90s |
| test_dxf_and_pdf_split.py | DONE | 1 例全过 / 34.1s |
| test_e2e_business_loop.py | DONE | 1 例全过 / 49.3s |
| test_group_admission_recovery.py | DONE（复跑） | 28 例全过 / 91.7s |
| test_ledger_admission.py | DONE | 20 例 / 1 FAIL（`assert [None,None]==[27,76]`）/ 26.4s |
| test_ledger_editor_boundaries.py | DONE | 19 例 / 1 FAIL（confirm_and_save 返回 False）/ 56.2s |
| test_ledger_editor.py | DONE | 6 例 / 1 FAIL（confirm_and_save 返回 False）/ 90.7s |
| test_m3_pdf_ocr_and_gui.py | **KILLED** | 收集 4 例，第 1 例 PASS，第 2 例挂死（#3）/ 120s |
| test_pdf_output_orientation.py | DONE | 30 例全过 / 116.3s |
| test_rejected_cleanup.py | DONE | 41 例全过 / 25.0s |
| test_section_preview.py | DONE | 18 例全过 / 26.5s |
| test_skills_loader.py | DONE | 3 例全过 / 3.2s |
| test_stage1_local_first_agent.py | **KILLED** | 前 3 例 FAIL，第 4 例挂死（#4）/ 120s |
| test_v11_review_admission_flow.py | **KILLED** | 收集 2 例，第 1 例挂死（#5）/ 120s |
| test_void_recognition_and_gui.py | DONE | 1 例全过 / 39.4s |

完成文件合计：14 文件 / 193 例（189 PASS / 4 FAIL / 0 SKIP）；挂死文件 5 个，部分已执行另有 2 FAIL（dk2406）、3 FAIL（stage1）、1 PASS（m3），其余 **NOT RUN**。

---

## 最终状态分列

- **PASS**：preflight（exit 0）；`tests/golden/` 1/1；`tests/governance/` 11/11；GUI 逐文件 57/57；integration 完成文件 189/193
- **FAIL**：unit 1 例（材质规范化漂移，真实回归）；integration 4 例（环境 1 + 业务 1 + GUI 确认 2）+ 挂死文件中已执行 5 例失败
- **TIMEOUT/HANG**：GUI 整包 1 处（Qt 模态）；integration 5 处（OCR 3、AutoCAD 子进程 1、Qt 模态 1）
- **SKIPPED**：0（各套件）
- **NOT RUN**：5 个挂死文件剩余用例；整包 `tests/integration/` 未按原样裸跑（按指示逐文件隔离）

结论：**不具备“全项目全绿收口”条件**。阻断项为 1 个单测真实回归、GUI 模态对话框整包挂死、以及 integration 中 OCR 大图推理与外部 AutoCAD 依赖导致的 5 处挂死。本次验收严格只读，未做任何修复。
