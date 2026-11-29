# M4-R1 全量回归报告

## 1. 执行环境

- 解释器：`C:\Users\Administrator\Desktop\GuoxuanDrawingLibrary\.venv\Scripts\python.exe`（Python 3.14.6）
- 关键版本：`rapidocr-onnxruntime 1.4.4`、`onnxruntime 1.31.1`、`ezdxf 1.4.5`、`PySide6 6.12.0`、`pytest 9.2.0`
- OCR 模型：PP-OCRv4，三份哈希与 M3 `ocr_runtime.json` 完全一致
- 命令：分四批 `python -m pytest --rootdir=. -ra -q --junitxml=<file> tests/unit` / `tests/gui` / `tests/integration` / `tests/golden tests/governance`

## 2. 最终结果（680 项，全部通过）

| 批次 | 用例数 | 通过 | 失败 | 错误 | 跳过 | 证据 |
|---|---|---|---|---|---|---|
| tests/unit | 358 | 358 | 0 | 0 | 0 | `.governance_runs/m4_r1_unit.xml` |
| tests/gui | 73 | 73 | 0 | 0 | 0 | `.governance_runs/m4_r1_gui.xml` |
| tests/integration | 237 | 237 | 0 | 0 | 0 | `.governance_runs/m4_r1_integration_final.xml` |
| tests/golden + tests/governance | 12 | 12 | 0 | 0 | 0 | `.governance_runs/m4_r1_golden_gov.xml` |
| **合计** | **680** | **680** | **0** | **0** | **0** | |

原 M4 的 677 项全部保留；新增 3 项纯单元测试（`tests/unit/test_env_probe.py`），总计 680。未删除或弱化任何历史用例断言；对 4 处陈旧/隔离缺陷的修复见第 4 节。

## 3. M4 原 21 项失败逐项处置

| 原失败类别 | 数量 | 处置 | 当前结果 |
|---|---|---|---|
| OCR 置信度相关（unit 2 + integration 17） | 19 | 切换到 `.venv`（M3 真实环境：RapidOCR 1.4.4 / PP-OCRv4），未改阈值、未改断言 | 全部 PASS |
| 环境探针 `test_environment_probe_collects_host_facts` | 1 | 测试修复：分离纯单元测试与主机测试，断言改为依据真实配置/文件系统，不硬编码 `"AutoCAD 2027"` | PASS |
| stage1 陈旧 UI 文案断言 + 异步等待 + 总账前置数据缺失 | 3 | 测试修复：等待异步加载落地（`wait_review_ready`/`pump_until`）、对齐自 M1 起稳定的 UI 中文文案、用 `seed_ledger_import` 补足隔离库前置数据；安全门未改 | 全部 PASS |

细分 19 项 OCR 类：红章 2、DK2406 4、dxf_pdf_split 1、M3 PDF/OCR/GUI 3、PDF 方向 5、stage1 中 4（其中 2 项随环境恢复通过，另 2 项属上一行文案/隔离修复）。

## 4. 测试文件修改记录（仅测试，无业务源码）

| 文件 | 修改前 SHA-256 | 修改后 SHA-256 | 原因 |
|---|---|---|---|
| `tests/unit/test_env_probe.py` | 不存在 | `e5e94785e2f28f7c64f64ee696cde8dec34b3b31e74995fd922aa1bb81897b6d` | 新增 3 项可控模拟环境的探针纯单元测试 |
| `tests/integration/test_cad_excel_pdf_adapters.py` | `c025080c0eed5cda14d4deee16b60988d3007963c511e1b612c4ff839413dbec` | `4435070c5999cc8fa87cd4b6e0a713e585f5294a3641ebbeee7d98aa06e2a9d1` | 主机测试断言改为依据真实配置与文件系统判断，不再硬编码版本标签 |
| `tests/integration/test_stage1_local_first_agent.py` | `12ebbb1f646900a154563d7db2a64dba8e6e9bca57d33bc3615c38824664a678` | `7ba176611d3f7dd091fca82b43a475b18674ca15dcfdf6dabed1802461e38949` | 等待异步加载、对齐稳定 UI 文案（`"已通过独立审校"`、`"独立审校阻断"`、中文化材质出处）、补足隔离库总账前置数据 |
| `requirements.txt` | `4172dec6543baedd4b0253ca467ead28d5c52cb18cbc27dcb2b9ffd27afaabf6` | `1164b5efbc783d5fd97a71970ef0e1582e44d640b195132450c2fccf898cfc83` | 增加 3 行安装说明注释，无版本变更 |
| `requirements.lock.txt` | 不存在 | `9b25d9a8fe96a75454e32beddfbcf10eeabf64558132ab7172f1025a49ab0304` | 新增依赖锁定文件 |

`pyproject.toml`、`governance/policy.yaml`、`governance/baseline_state.json` 未修改。

## 5. 重点验证项

- **27 × 76 mm 入库**：`test_admission_writes_verified_overall_annotations_as_mm` PASS，证据链进入隔离 Excel 与入库回执。
- **CAD 原生证据**：169 条冷/热一致；DWG/DXF/尺寸样式专项全通过。
- **PDF 识别 / 材质**：三页真实 PDF、DK2406 扫描、旋转/方向、材质 `6061-T6` 断言全通过。
- **GUI 73 项**：全通过；此前两处模态框夹具修复仍保留且通过。
- **Excel 写入与入库回执**：集成批次全通过；所有入库使用隔离库与 Excel 副本。
- **缓存失效 / OCR 重复推理**：专项单元测试通过；性能脚本实测 OCR 推理 1→0→0。

## 6. 治理异常（重要）

核查发现生产库 `database/guoxuan_library.db` 发生结构指纹漂移：

- 基线锚点 `schema-v1:a3742510…`，当前 `schema-v1:14a56438…`；原始字节 SHA-256 由 M4 起点的 `5ef4a133…` 变为 `b45f6a85…`（mtime 2026-11-25 11:45:59）。
- M4-05 于 2026-11-24 23:39 核查时 75/75 锚点匹配；该变化发生在其后。
- 业务数据表计数与最新写入时间（drawings 267，最新 2026-11-23）未见新增业务记录，判断为 schema 层面的变化（现有 36 个对象），但**具体触发测试尚未定位**。
- 未对生产库执行任何写入/恢复操作；此处仅如实报告。按零容忍规则，该项在定位并处置前阻断正式封版。

## 7. 判定

**M4-R1 全量回归：通过（680/680）**。功能与测试层面已消除 M4 的 21 项失败；但第 6 节的生产库结构漂移属治理异常，需独立处置，不因测试全绿而豁免。
