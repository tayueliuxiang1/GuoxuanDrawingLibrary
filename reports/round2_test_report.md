# 第二轮测试、AutoCAD 2027 实测、API 成本统计与下一轮规划报告（Round 2 Report）

- **报告日期**：2026-11-10
- **执行环境**：Windows 11 专业版 (`10.0.26200`) / Python `3.14.6` (`.venv`) / AutoCAD 2027 中文版 (`R26.0.118.0.0`, `accoreconsole.exe`) / PySide6 `6.12.0` / PyMuPDF `2.1` / RapidOCR `1.4.4` / OpenCV `5.0.0.93` / ezdxf `1.4.5`
- **真实性边界声明**：
  1. DWG 测试采用 **本机真实 AutoCAD 2027 (`accoreconsole.exe`) 现场生成并现场拆分**；DXF / PDF / GUI 测试均采用明确构造的工程特征合成样本；所有测试均在 `pytest` 临时隔离工作区和 Sandbox 中运行。
  2. 真实生产基准数据集（38 张图纸 / 4 个来源 / 630 条记录 / 0 错配）目前尚未导入工作区（`golden_dataset/benchmark_contract.json` 状态为 `AWAITING_REAL_DATASET_IMPORT`），故**本报告不声明已通过真实生产案例验收**。
  3. 本机环境变量 `DEEPSEEK_API_KEY` 未设置（`live_connectivity_verified = False`），冲突裁决的 AI 记账与反编造拦截由隔离测试桩验证。

---

## 一、本轮实际交付清单

| 交付项 | 核心实现文件 | 关键能力 |
| :--- | :--- | :--- |
| **DWG 拆分引擎** | `modules/autocad_bridge.py`<br>`modules/dwg_splitter.py` | Layout 识别与过滤空白 Layout、多 Layout `_.LAYOUT _D` + `_.SAVEAS` 无损拆分、ModelSpace 单/多图框句柄级 `_.-WBLOCK` 实体拆分、无图框保护保留、标题栏 ROI 识别、XREF/文字样式检测、特殊中文路径 ASCII 中转隔离、损坏 DWG 文件头/打开异常诊断 |
| **DXF 拆分引擎** | `modules/cad_parser.py`<br>`modules/dxf_splitter.py` | 基于 `ezdxf` 识别 PaperSpace 布局与 ModelSpace 图框（`LWPOLYLINE`、`POLYLINE`、图框 `INSERT`、4 线段围合与双线套框合并）、抽取 `ATTRIB`/`TEXT`/`MTEXT`、无损过滤导出并保留原图层/标注与样式、向量投影高清预览渲染 |
| **PDF 拆分引擎** | `modules/pdf_parser.py`<br>`modules/pdf_splitter.py`<br>`modules/ocr_engine.py` | `PyMuPDF` + `pdfplumber` + `RapidOCR` + `OpenCV`：一页一图、一页多图框无损矢量裁剪 (`show_pdf_page`)、多页连续图纸跨页归并 (`insert_pdf`)、无文本层扫描件轮廓识别与标题栏 ROI 优先 OCR、空白/纯文字非图纸页过滤、边界重叠不确定转交人工审核 |
| **多来源图号识别与证据追踪** | `modules/drawing_identity.py`<br>`modules/split_models.py` | 融合 CAD 属性块、CAD 文字、标题栏 ROI、PDF 文本层、OCR 与文件名六类来源；记录候选值、来源、置信度、证据说明、拆分位置与 SHA-256；噪声/图幅/比例/材料号过滤与 OCR 尾数空格修复；仅冲突时调用 DeepSeek 并代码强制反编造校验；缺失/低可信/无框/作废绝不猜号入库 |
| **标准化输出与安全流水线** | `modules/split_exporter.py`<br>`modules/drawing_split_engine.py`<br>`database/schema.sql` | 全部运行隔离在 `sandbox/runs/<task_id>/`；仅确认图号写入 `confirmed/` 且纯以图号命名；重复图号标记 `duplicate_no` 并分流至 `pending/`（绝不覆盖）；导出 `split_manifest.csv`、`recognition_results.json`、`anomaly_report.json`、`sha256_manifest.json`；失败样本落盘 `sandbox/failure_cases/`；SQLite 升级 `review_history` 表 |
| **PySide6 审核工作台** | `apps/desktop/views/review_page.py`<br>`apps/desktop/views/main_window.py` | 左侧缩略图清单与状态/异常分类筛选（含 `anomalies` 专属筛选与复选框）；中间 `DrawingCanvasView` 滚轮缩放、拖拽平移、适应窗口及可开关图框边界（绿框）/标题栏 ROI（蓝虚框）叠加；右侧候选列表双击采纳、人工改号/确认/作废/驳回、安全批量确认、审核历史追踪及一键沙箱拆图触发 |

---

## 二、真实 AutoCAD 2027 测试专项报告

- **被测引擎**：`C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe`（简体中文版 `ACADVER=26.0`, `DWGCODEPAGE=ANSI_936`）
- **实测测试套件**：`tests/integration/test_dwg_autocad2027_split.py::test_real_autocad2027_dwg_split_all_scenarios`

### 1. 本轮发现并攻克的 AutoCAD 2027 关键兼容问题

| 问题现象 | 根因分析 | 最终工程解决方案 |
| :--- | :--- | :--- |
| `(layoutlist)` 在无界面控制台报 `no function definition: LAYOUTLIST` | `accoreconsole.exe` 不自动加载 GUI 专用的 `acad2027doc.lsp`，且 ActiveX `vla-get-ActiveDocument` 探测为空 | 改用 AutoCAD 内置核心函数 `(dictsearch (namedobjdict) "ACAD_LAYOUT")` 提取组码 `3` 枚举全部布局 |
| ModelSpace 无头环境下 `ssget "_C"` 返回 0 实体 (`SS1=0`) | 无界面未设置有效视口 `ZOOM` 窗口时窗口拾取失效 | 先用 `_.DXFOUT` 导出精确 DXF，由 Python `ezdxf` 计算各图框内实体的不可变句柄 (Handle 组码 5)，再通过 `(handent "<h>")` + `(ssadd)` 构造选择集并单会话批量执行 `_.-WBLOCK` |
| 中文括号/空格路径导致 `.scr` 脚本读取异常或污染工程根目录 | 默认代码页 `ANSI_936` 与命令行工作目录默认路径问题 | 强制 `cwd=tmp_dir`、`stdin=DEVNULL`、`_.QUIT _Y`；含中文/特殊符号的源文件只读拷贝为纯 ASCII 短文件名 `staged_in.dwg` 后处理，脚本以 `mbcs` 编码写入以兼容中文布局名 |

### 2. 五类真实 AutoCAD 2027 测试场景与实测结论

| 测试样本（均在含中文括号空格路径 `中文目录（AutoCAD实测）#2027/` 下） | 实测动作与断言验证 | 状态 |
| :--- | :--- | :--- |
| `单图 样本（中文路径）.dwg` | 正确识别 `GX_TITLE` 自定义图层及标题栏 `DWG NO: GX-CAD-001`，通过 ASCII 中转执行未篡改源文件 | **PASSED** |
| `多图框总装.dwg`（ModelSpace 含 2 个图框） | 准确聚类 2 个独立图框并单次会话 `_.-WBLOCK` 拆出 2 张 DWG（`GX-CAD-101`、`GX-CAD-102`）；**对拆分产物 `GX-CAD-101.dwg` 再次调用 AutoCAD 2027 `_.DXFOUT` 复查**：确认保留原始 `GX_FRAME` 图层及完整图框/文字实体（`>= 2` 实体） | **PASSED** |
| `多布局图纸.dwg`（含 `Lay_A`, `Lay_B`, 空白 `Empty_Lay`） | 自动过滤 `Empty_Lay`（标记 `blank_layout`）；调用 `_.LAYOUT _D` + `_.SAVEAS` 拆出 `GX-LAY-201` 与 `GX-LAY-202`；**二次 `_.DXFOUT` 复查 `GX-LAY-201.dwg`** 验证仅保留 `Lay_A` 与 `Model`，已彻底剔除 `Lay_B` 与 `Empty_Lay` | **PASSED** |
| `无框草图.dwg`（仅有散落线段与文字） | 识别为 `frameless`，触发保护机制不硬切且不自动确认（`review_status == "pending_review"`） | **PASSED** |
| `损坏图纸.dwg`（损坏二进制头部） | 快速诊断拒绝打开，标记 `corrupted_file`、`integrity_ok=False` 并保留异常报告与失败样本 | **PASSED** |

---

## 三、全量自动化回归测试结果（最终代码修改后实跑）

执行命令：`.venv\Scripts\python.exe -m pytest -v`  
**实测结果**：**24 passed in 102.01s (0:01:42)**（通过率 **100%**）

| 测试文件 | 用例数 | 结果 | 覆盖内容说明 |
| :--- | :--- | :--- | :--- |
| `tests/unit/test_drawing_identity.py` | 3 | **PASSED** | 噪声词/比例/日期过滤、OCR 尾部数字空格修复、仅文本冲突时调用 AI 并记录费用、**反编造强制拦截** (`GX-FAKE-999` 被拒并转 `pending_review`)、作废与缺失图号永不自动确认 |
| `tests/integration/test_dxf_and_pdf_split.py` | 1 | **PASSED** | 含中文括号空格路径批处理：DXF 属性块+多图框无损拆分与 `FRAME_BORDER`/`DIMS` 图层保留、作废识别、空白 Layout 过滤；PDF 单页一图、封面非图纸过滤、跨页连续图纸 `(1/2)+(2/2)` 矢量合并、单页双图框矢量裁切、无文本扫描件 RapidOCR 识别 (`GX-SCAN-8801`)、重复图号 (`GX-DUP-999`) 防覆盖进 `pending/`、缺失图号转人工审核、损坏 PDF 捕获进 `sandbox/failure_cases/`、5 类标准导出清单校验 |
| `tests/integration/test_dwg_autocad2027_split.py` | 1 | **PASSED** | 真实 AutoCAD 2027 五大场景与特殊中文路径实测及二次 `_.DXFOUT` 产物完整性验收 |
| `tests/gui/test_review_workbench.py` | 1 | **PASSED** | PySide6 `ReviewPage`：触发沙箱拆分、缩略图展示、放大缩小、图框/ROI 叠加开关、异常分类筛选 (`anomalies`)、人工修改图号 (`GX-MANUAL-999`) 提交并生成审核历史、全选批量安全确认 |
| 第一轮既有基线套件（Unit + Integration + GUI + Golden） | 18 | **PASSED** | 配置哈希、SQLite、只读备份回滚、Sandbox 五项门禁、DeepSeek 预算控制、5 个核心 Skills CLI 验证、环境探针、主窗口启动与 Golden 38/4/630/0 契约保护校验 |

补充独立验证（最终编辑后执行）：
- **真实库结构升级检查**：真实 `database/guoxuan_library.db` 成功平滑升级，全部 11 张表就绪（新增 `review_history` 表与 `idx_review_history_drawing` 索引）。
- **桌面 GUI 真窗口冒烟启动**：`.venv\Scripts\python.exe -m apps.desktop.main --skip-wizard --smoke-ms 1200` 退出码 `0`。
- **仓库工作区整洁度检查**：`git status --short` 确认根目录无残留 `ErrorReports/` 或临时调试文件。

---

## 四、API 成本统计报告

| 统计维度 | 实测值 / 配置值 | 说明 |
| :--- | :--- | :--- |
| **服务商与预算守卫** | DeepSeek API / 月度上限 **$10.00 USD** | 详见 `config/default_settings.yaml` 与 `core/ai/cost_tracker.py` |
| **真实环境 API Key 状态** | `DEEPSEEK_API_KEY` **未配置** (`live_connectivity_verified = False`) | `DeepSeekProvider` 返回可控降级状态 `not_configured`，本地确定性任务与人工审核闭环无阻塞继续执行 |
| **生产本地库本月真实累计消费** | **$0.000000 USD**（剩余额度 **$10.000000 USD**） | 查核真实 `database/guoxuan_library.db` 表 `ai_usage_logs`：0 条扣费成功记录 |
| **单元测试离线桩模拟记账审计** | **$0.000278 USD**（2 次模拟冲突裁决，每次 `320` prompt + `48` completion tokens ≈ **$0.000139 USD**） | 在 `tests/unit/test_drawing_identity.py` 临时库中验证了按 `deepseek-chat` ($0.27/$1.10 per 1M tokens) 精确入账 `ai_usage_logs` 及 $10.00 超额硬阻断 |
| **默认本地成本优势** | 确定性规则、Local RapidOCR 均 **0 API 费用** | 仅当多个强来源图号冲突且接入真实 API Key 时按需发送精简 JSON 上下文 |

---

## 五、已知问题（Known Issues）

1. **真实生产数据集仍未导入**：`original_dataset/` 与 `golden_dataset/` 仍处于等待状态（38 图纸 / 4 来源 / 630 记录尚未到位），当前所有端到端拆图准确率均来自 AutoCAD 2027 实测合成样本与人工构造的边界案例。
2. **`DEEPSEEK_API_KEY` 尚未配置**：在线联网冲突裁决（含 `deepseek-chat` / `deepseek-reasoner` 真实 HTTP 往返）尚未实盘调用。
3. **极端非标准图框与纯旋转文字**：对于未闭合折线+散落斜线构成的非标图框、或严重倾斜 90°/180° 扫描件标题栏，目前主要依赖整页/全图框保护退回人工审核与全图 OCR 兜底，尚待真实图纸样本微调旋转矫正和局部标题栏切块精度。
4. **`accoreconsole.exe` 单图纸 DXF 导出开销**：每个 DWG 文件冷启动 AutoCAD 控制台约需 5~8 秒（本轮多图框 `_.-WBLOCK` 已优化为单会话批量输出）；后续面对大批量 DWG 时可在 `AcCoreConsoleRunner` 中加入多 DWG 单会话批处理或增量缓存。
5. **同图号多张共享图纸的业务语义区分**：当前跨单元查重策略将同批出现的相同图号统一标为 `duplicate_no` 并分流 `pending/` 交人工审核以杜绝覆盖；后续在 `ReviewPage` 与第三轮 `library-audit` 中可增加“标记为合法多页共享图号 vs 重复冗余版本”的一键分类按钮。

---

## 六、下一轮（第三轮）研发计划

1. **真实 Golden Dataset 导入与锁库**：将真实 38 张工程图纸、4 个来源、630 条目录与人工确认基准写入受保护只读区并锁定 SHA-256。
2. **图库完整性交叉核对引擎（`library-audit`）**：实现 Excel 目录、拆分图纸内容与实际文件夹三方比对，识别缺失图纸、孤立文件、重复图号与错配项，生成分步自动修复计划并支持修复后二次核对。
3. **Excel COM 保真写回引擎（`excel-file-match`）**：针对 `.xls` 与 `.xlsx` 多模板识别表头字段，实现图号精准匹配、新增缺失记录以及截面缩略图锚定插入，100% 保留原有公式、样式、合并单元格与既有图片。
4. **38/4/630 全链路独立回归与验收**：围绕真实生产资料进行端到端拆图、审核、核对与写回闭环调优，达成**零错配**最终验收目标。
