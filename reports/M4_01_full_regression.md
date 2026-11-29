# M4-01 完整回归测试报告

## 1. 测试命令与环境

| 项目 | 值 |
|---|---|
| 工作区 | `C:\Users\Administrator\Desktop\GuoxuanDrawingLibrary` |
| Python | 3.14.6（`C:\Users\Administrator\AppData\Local\Programs\Python\Python314\python.exe`） |
| pytest | 9.2.0 |
| OS | Windows 11 10.0.26200 |
| 收集命令 | `python -m pytest --collect-only -q --rootdir=.` → **677 项** |
| 执行命令 | 分四批（避免单进程内存累积与模态框阻塞）：`python -m pytest --rootdir=. -ra -q --junitxml=<file> tests/unit` / `tests/gui` / `tests/integration` / `tests/golden tests/governance` |
| 证据 | `.governance_runs/m4_full_unit.xml`、`m4_full_gui.xml`、`m4_full_integration.xml`、`m4_full_golden_gov.xml` 及对应 stdout/stderr 日志 |

关键依赖实测：`PySide6 6.12.0`、`ezdxf 1.4.4`、`pymupdf 2.1`、`rapidocr-onnxruntime 1.2.3`、`onnxruntime 1.32.0`。后两项与 M3 记录（1.4.4 / 1.31.1）及项目声明（`>=1.4.4`）不一致，已确认为本轮失败主因。

## 2. 统计结果

| 批次 | 用例数 | 通过 | 失败 | 错误 | 跳过 |
|---|---|---|---|---|---|
| tests/unit | 355 | 353 | 2 | 0 | 0 |
| tests/gui | 73 | 73 | 0 | 0 | 0 |
| tests/integration | 237 | 218 | 19 | 0 | 0 |
| tests/golden + tests/governance | 12 | 12 | 0 | 0 | 0 |
| **合计** | **677** | **656** | **21** | **0** | **0** |

## 3. 失败用例与归因

### A. 环境漂移（OCR 包/模型变化）— 20 项，归类 `env_failure`

| # | 用例 | 失败要点 |
|---|---|---|
| 1 | `test_red_stamp_section_and_ocr::test_pdf_section_stamp_overlap_rotated_height_and_stamp_kept` | `width_mm=None`（期望 120） |
| 2 | `test_red_stamp_section_and_ocr::test_recover_height_from_rotated_recovers_and_respects_guard` | 竖排高恢复返回 None（期望 80） |
| 3–6 | `test_dk2406_real_scan_regression`（4 项） | `verified=False`，主体及原尺寸截取范围未确定 |
| 7 | `test_dxf_and_pdf_split::test_dxf_pdf_all_scenarios_and_chinese_paths` | 场景断言 False |
| 8–10 | `test_m3_pdf_ocr_and_gui`（3 项，含三页真实 PDF） | 自动确认变 `pending_review`，OCR 置信度 0.6461 / 0.6491；三页材质断言已修为 `6061-T6`，但仍因置信度失败 |
| 11–15 | `test_pdf_output_orientation`（5 项） | 扫描页方向识别失败 |
| 16–20 | `test_stage1_local_first_agent`（5 项） | `needs_human_review` / `pending_review`，OCR 置信驱动的自动确认链未达成；其中一项继而触发「未导入历史总账」业务门 |

**根因证据：**
- 当前 `rapidocr-onnxruntime=1.2.3`、`onnxruntime=1.32.0`；M3 `ocr_runtime.json` 记录为 1.4.4 / 1.31.1。
- OCR 模型由 PP-OCRv4（det `d2a7720d…` / rec `48fc40f2…`）变为 PP-OCRv3（det `3439588c…` / rec `897a3ede…`）。
- 默认 pip 源可获取最高版本仅 1.2.3，`pyproject.toml` 声明的 `>=1.4.4` 不可满足。
- 失败用例在 M3 sandbox 同源码副本（`sandbox/m3unitsfinal`）单独运行同样失败（红章用例已实测），排除 M4 源码回归。
- 直接原因：OCR 置信度低于 `DUAL_SCALE_TRUSTED_CONFIDENCE=0.88`，宁缺毋滥留空。**未修改任何识别阈值或断言**。

### B. 历史预期冲突 — 1 项，归类 `baseline_failure`

| # | 用例 | 失败要点 |
|---|---|---|
| 21 | `test_cad_excel_pdf_adapters::test_environment_probe_collects_host_facts` | `KeyError: 'AutoCAD 2027'`；测试硬编码组件标签，当前探针输出为 `accoreconsole.exe` 等标签 |

M3 `sandbox/section_upgrade_m3/before_env_probe.xml` 已记录该用例在 M3 前源码同样失败，属历史预期冲突，非 M4 回归。单独复测稳定复现。

## 4. 修复记录（仅测试夹具，不涉业务源码或断言）

全量首次执行在两个 GUI 集成用例上无限阻塞于 `QMessageBox.warning("规则冲突确认")`（M3 已记录同类问题）。采用最小夹具修复：在既有 `act_on_modal` 模式基础上，为 `confirm_and_save()` 增加异步点击真实 Yes 按钮；业务断言、安全门与源码均未改动。

| 文件 | 修改前 SHA-256 | 修改后 SHA-256 | 影响范围 |
|---|---|---|---|
| `tests/integration/test_group_admission_recovery.py` | `e8934f165fed5ede9f8661a80ea2b74f89bed6f2bf48f8032d618c19d547e8f2` | `e01e2b71cdad6d22c4178c1fc92a9edbc4c6f502958bebd674eff9f24f41d77a` | 1 个用例的对话框驱动 |
| `tests/integration/test_ledger_editor_boundaries.py` | `0218173c4c31f065b4ad940d31544307ad910c22aa86ea908088f86789acdeb4` | `64c10672aea20592914d0e390ff46883b5447fd514c9748d1a3ac93a44bce189` | 1 个用例的对话框驱动 |

专项复测：两个用例单独运行均 PASS；最终全量集成批次中 `test_review_ui_links_and_approves_checked_group`、`test_workbench_confirm_renumber_admits_selected_only_despite_old_search_filter` 均 PASS。全量回归已在这两个修复之上重新执行完毕。

## 5. 关键业务链保留确认

- `test_admission_writes_verified_overall_annotations_as_mm`（**27 × 76 mm**）在最终集成批次中 **PASS**：原有断言保留，真实证据链同步进入隔离 Excel 与入库回执。
- M2/M3 已完成架构未重写；CAD 原始证据、PDF 材质断言（`6061-T6`）、审核页与入库流程测试代码未削弱。
- L3 必选安全/反例/契约测试（security、golden、drawing_identity、stage1）已纳入全量批次；其中 stage1 的 5 项失败归因于 OCR 环境漂移，非安全门被绕过。

## 6. 复测与全量结果

- 失败用例单独复测：红章 2 项连续 3 次稳定失败；环境探针 1 项稳定失败；均归因明确，未修改断言掩盖。
- 修复后全量重跑：GUI 73/73、golden+governance 12/12 通过；unit 与 integration 的失败集合与上表一致，无新增失败。
- 未执行 `select_tests.py --stage-end` 合并单一 XML：因单进程全程运行曾在模态框阻塞且内存持续增长，改用分目录真实 pytest 执行与四份 JUnit XML，覆盖同样的 677 项收集集合。

## 7. 判定

**M4-01 状态：未通过（21 项失败）**。失败性质为 20 项 `env_failure` + 1 项 `baseline_failure`，**无 `current_regression` 证据**：所有失败均可在 M3 同源码/旧报告中找到根因或先例，且源码与业务断言未被改动。但在当前声明环境下全量回归确实不绿，按治理规则不得判定通过。解除条件：固定可获取的 OCR 包与模型版本（或更新声明并重新验证）后重跑全量；环境探针历史断言按治理流程单独处理（需审批，本次未改）。
