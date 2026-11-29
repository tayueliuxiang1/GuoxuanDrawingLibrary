# 收口修复与复跑验证报告

日期：2026-11-21　范围：仅 3 项指定收口问题，未改动无关业务逻辑。

## 修复清单

| # | 文件 | 改动 |
|---|---|---|
| 1 | `tests/unit/test_round3_inventory_excel_audit.py:240` | 材质期望值 `'AL6061-T6'` → `'6061-T6'`（与 `modules/drawing_identity.py` 的规范化口径一致） |
| 2 | `tests/gui/test_workbench_revision.py` | 新增模块级 `autouse` fixture，将 `QMessageBox.warning` 接管为自动返回 `Yes`，覆盖红灯门禁模态框及测试间异步回调，避免整包挂死 |
| 2 | `tests/integration/test_v11_review_admission_flow.py` | `QMessageBox.warning` 改为可编排应答：常规场景 `Yes`；损坏件误保存场景切换为 `No` 并显式保持红灯门禁，保留原测试“禁止保存且保留输入”语义；切换图纸后补 `wait_review_ready` 消除异步选图覆盖输入的竞态 |
| 3 | `modules/autocad_bridge.py` | 新增 `_AC_CORE_DEFAULT_TIMEOUT_CAP_SECONDS = 120`；`run_script` 在调用方未显式传超时时取 `min(config.timeout_seconds, 120)` 作为 `communicate()` 超时上限（显式传值保持原样） |

Linter：4 个改动文件均 0 报错；临时诊断脚本已清理。

## 收口复跑结果（JUnit XML 实证）

| 套件 | 用例 | PASS | FAIL | ERROR | SKIP | 耗时 |
|---|---:|---:|---:|---:|---:|---:|
| `tests/unit/`（全部修改生效后最终复跑） | 248 | 248 | 0 | 0 | 0 | 66.6s |
| `tests/gui/`（整包） | 57 | 57 | 0 | 0 | 0 | 423.9s |
| `tests/integration/test_v11_review_admission_flow.py` | 2 | 2 | 0 | 0 | 0 | 43.7s |

证据：`logs/close_unit_final.xml`、`logs/close_gui3.xml`、`logs/close_v11d.xml`。

## 备注

- GUI 整包此前被误判为“挂死”，实测为**慢测**（累计约 424s 才完成）；修复模态接管后 57/57 全绿，无挂死。
- `tests/golden/`、`tests/governance/` 与其余 integration 文件本次未改动、未纳入收口复跑范围；原验收报告中的 OCR 大图慢测与外部 AutoCAD 进程依赖等结论仍有效。
