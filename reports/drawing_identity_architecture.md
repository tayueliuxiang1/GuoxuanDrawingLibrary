# 国轩图库管理系统 — 图号识别引擎完整架构审计报告

> **审计性质**：只读深度技术审计（零正式代码改动、零数据集篡改、零正式台账写回）。  
> **审计范围**：[drawing_identity.py](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py)、[cad_parser.py](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py)、[dwg_splitter.py](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py)、[dxf_splitter.py](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dxf_splitter.py)、[pdf_parser.py](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_parser.py)、[pdf_splitter.py](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py)、[ocr_engine.py](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/ocr_engine.py)、[drawing_split_engine.py](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_split_engine.py)、[autocad_bridge.py](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/autocad_bridge.py)、[split_exporter.py](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/split_exporter.py)、[review_page.py](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/apps/desktop/views/review_page.py)、[skills/drawing-split/](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/skills/drawing-split/SKILL.md)。

---

## 一、总体架构与设计定位

当前系统的图号识别能力**并非独立模块**，而是深度耦合在 **“智能拆图流水线（`DrawingSplitPipeline`）”** 与 **“第三轮只读核验器（`round3_baseline`）”** 之内。整个引擎采用 **“版面物理切割前置 -> 固定右下角 ROI 划区 -> 单层文本正则提取 -> 确定性权重打分 -> 冲突时可选 DeepSeek 文本裁决 -> 批次级重名降级 -> 人工审核兜底”** 的串联架构。

### 1.1 系统识别总架构图

```mermaid
flowchart TD
    UI["桌面工作台 ReviewPage / 批处理脚本"] --> Engine["DrawingSplitPipeline.run_batch"]
    Engine --> Ext{"文件后缀路由"}

    Ext -- ".dwg" --> DwgBridge["AcCoreConsoleRunner.inspect_and_export_dxf (AutoCAD 2027 DXFOUT)"]
    DwgBridge --> DxfRead1["ezdxf.readfile 缓存 DXF"]
    Ext -- ".dxf" --> DxfRead2["ezdxf.readfile 直接读取"]

    DxfRead1 --> CadLayout{"存在非空 PaperSpace?"}
    DxfRead2 --> CadLayout
    CadLayout -- "是" --> CadText1["extract_texts_from_layout (仅顶层 TEXT/MTEXT/ATTRIB)"]
    CadLayout -- "否 (ModelSpace)" --> CadFrame["detect_frames_in_layout / detect_frameless_clusters (仅 DWG 启用聚类)"]
    CadFrame --> CadRoi["硬编码预设右下角/底部 ROI"]
    CadText1 --> CadScoreTag["按插入点是否在 ROI 内标记 in_title_block"]
    CadRoi --> CadScoreTag

    Ext -- ".pdf" --> PdfVecTxt["PyMuPDF get_text('dict') / pdfplumber 回退"]
    PdfVecTxt --> PdfFrame["detect_pdf_vector_frames / detect_pdf_raster_frames"]
    PdfFrame --> PdfRoi["硬编码预设右下角 ROI (未感知页面旋转)"]
    PdfRoi --> PdfNeedOcr{"扫描件 或 矢量未出候选?"}
    PdfNeedOcr -- "是" --> OcrRoi["截取 ROI 240 DPI -> LocalOcrEngine.recognize_image"]
    OcrRoi --> OcrEmpty{"ROI 是否命中标准图号候选?"}
    OcrEmpty -- "否" --> OcrFull["整图/整页 180 DPI 兜底 OCR (强制 in_title_block=False)"]
    PdfNeedOcr -- "否" --> CandExtract
    OcrEmpty -- "是" --> CandExtract
    OcrFull --> CandExtract

    CadScoreTag --> CandExtract["extract_candidates_from_text_items (Case A/B/C/D)"]
    FileFn["extract_candidate_from_filename (仅单图/单页)"] --> Resolve["resolve_drawing_identity"]
    CandExtract --> Resolve

    Resolve --> VoidMat["detect_void_markers + extract_drawing_title_and_material"]
    VoidMat --> PrefixSuppress["裸项目前缀降权 (如 DK2406)"]
    PrefixSuppress --> ScoreSort["多源累加上限 0.99 排序"]
    ScoreSort --> ConflictChk{"次高分内部证据冲突?"}
    ConflictChk -- "是且配置 AIProvider" --> DeepSeek["DeepSeekProvider.complete (仅从已有候选挑选)"]
    ConflictChk -- "否" --> Gate
    DeepSeek --> Gate{"5 重自动确认门禁 (非作废/非无框/非冲突/非仅文件名/score >= 0.80)"}

    Gate --> BatchDup["finalize_and_export_batch 跨单元查重"]
    BatchDup --> DBPersist["SQLite drawings / audit_issues + 5 类沙箱导出"]
    CadFrame -. "无文字渲染 (_draw_entity_list)" .-> Preview["render_dxf_preview 生成空白标题栏缩略图"]
    Preview --> UI
```

---

## 二、七大核心分层职责剖析

| 架构层次 | 负责模块与核心函数 | 当前实现机制 | 本轮审计暴露的结构性缺陷 |
| :--- | :--- | :--- | :--- |
| **L1：接入与路由层** | [`DrawingSplitPipeline.run_batch`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_split_engine.py#L75-L258) | 按 `.dwg`/`.dxf`/`.pdf` 路由到对应 Splitter，统一落盘 5 类导出件与 SQLite。 | `DwgSplitter` 与 `DxfSplitter` 对无框聚类、`filename` 证据条件、文本抽取范围实现不完全对称；[`_inspect_golden_single_drawing`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/round3_baseline.py#L95-L248) 硬编码 `source_4_Drawing1_DJ2319` 无框标志。 |
| **L2：格式转换与图幅切分层** | [`AcCoreConsoleRunner`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/autocad_bridge.py#L63-L309)、[`detect_frames_in_layout`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L190-L273)、[`detect_frameless_clusters`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L276-L355)、[`detect_pdf_vector_frames`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_parser.py#L134-L179)、[`detect_pdf_raster_frames`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_parser.py#L181-L203) | CAD 先经 AutoCAD 2027 静默导出 R2018 DXF，再用 `LWPOLYLINE`/`POLYLINE`/`INSERT`(关键词)/四边独立 `LINE` 检测外图框；PDF 用矢量绘图指令或 Canny+轮廓检测外框；无框 CAD 由 DwgSplitter 做包围盒并查集聚类。 | **“先硬切框再抽文”且“硬编码标题栏 ROI 位置”**：1) 预设横向图框标题栏仅在右下角 (`[x2-0.52w, y1, x2, y1+0.28h]`)，对 `DJ2015` 截断左半表格、对旋转 `270°` 的 `DK2406` PDF 完全打偏；2) `DxfSplitter` 完全缺失 `detect_frameless_clusters` 逻辑；3) `Drawing1` 无框拆分后，单图独立分析再也检测不到外框。 |
| **L3：底层文本与版面提取层** | [`extract_texts_from_layout`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L358-L412)、[`_extract_vector_text_items`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L277-L332) | CAD 仅一层遍历 `layout` 中的 `TEXT`/`MTEXT`/`INSERT.attribs`；PDF 优先读取 `PyMuPDF get_text("dict")` 并按横向间隙 `split_thresh` 拼接 span，失败回退 `pdfplumber.extract_words()`。 | **CAD 提取严重残缺**：1) 不递归读取普通 `INSERT` / 嵌套匿名块（如 `Drawing1.dwg` 每图 23 个块内 `MTEXT` 完全不可见）；2) 不读取 `DIMENSION`/`LEADER`/`MULTILEADER`/`TOLERANCE`/`ATTDEF`；3) `TEXT` 当 `halign!=0` 时仅读 `ent.dxf.insert` 而忽略 `ent.dxf.align_point`（`DJ2015-04~06` 偏差约 `14mm`）。 |
| **L4：视觉渲染与 OCR 提取层** | [`PdfSplitter._ocr_region`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L334-L395)、[`LocalOcrEngine.recognize_image`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/ocr_engine.py#L33-L70)、[`render_dxf_preview`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L415-L521) | PDF 仅在 `is_scanned` 或矢量不出候选时：先以 240 DPI 裁剪预设 ROI OCR，若无候选则整图 180 DPI 兜底 OCR（强行标为 `in_title_block=False`）。CAD 用 PIL 绘制 `LINE`/`LWPOLYLINE`/`CIRCLE`/`INSERT` 生成缩略图。 | 1) **OCR 无方向自适应与版面检测**：`page.rotation=270` 导致 ROI 全空，全页 180 DPI 兜底直接掉入 `in_title_block=False` 惩罚；2) 放大条件 `w<900 or h<400` 无法覆盖高分辨率整页扫描件；3) **UI 缩略图无文字**：[`_draw_entity_list`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L478-L507) 不绘制任何 `TEXT`/`MTEXT`/`ATTRIB`，导致工作台看到全部 CAD 标题栏均为空白！ |
| **L5：正则解析与候选抽取层** | [`extract_candidates_from_text_items`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L171-L295)、[`extract_drawing_title_and_material`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L118-L157) | Case A 属性标签匹配、Case B 行内标签正则、Case C 严格正则 `STRICT_DRAWING_NO_RE`、Case D `items[idx+1]` 邻近单元格匹配；图名与材质采用全文顺序首命中截断。 | 1) `\b` 单词边界在 Python 3 Unicode 下视汉字为 `\w`，直接杀死或截断“编号+汉字”（如 **`DJ2332前横梁型材` 0 候选**，**`CN2337-01型材` 误截断为 `CN2337`**）；2) Case D 依赖脆弱的 **DXF 句柄顺序 `items[idx+1]`**（在 `DJ2015` 14 张图中全部误取 `'米重'`）；3) 缺少空间邻近键值配对（`图名` 靠后缀词硬猜，无法识别合并单元格或 `DJ2015` 类型空标题）；4) `JA-DJ1902A` 技术要求与表格含冲突材质时只取先出现的文本顺序。 |
| **L6：融合评分、AI 裁决与门禁层** | [`resolve_drawing_identity`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L325-L516)、[`finalize_and_export_batch`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/split_exporter.py#L27-L190) | 同标准号跨源最高分 + 多源互证加成（最高 `+0.08`），裸项目前缀降权；分差 `<0.14` 且次高非仅文件名时判冲突并可选调 [`DeepSeekProvider`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/ai/deepseek_provider.py#L25-L241)；最后过 5 重门禁与批次重名降级。 | 1) **一刀切风控误伤清晰图纸**：`not is_frameless` 无条件拦截 `Drawing1` 等已有清晰标题栏与图号的高分图纸；`ocr + in_title_block=False` 受 `0.72-0.14=0.58` 惩罚导致已高置信度识出的 `DK2406-01~03` 全部无法确认；2) 批次内同图号（如 `CN2337-09` 一式两份）无区分哈希直接双双打回 `pending_review`。 |
| **L7：落盘展示与人工闭环层** | [`DatabaseManager.add_drawing_record`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/database.py#L170-L225)、[`ReviewPage`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/apps/desktop/views/review_page.py#L155-L555) | 将 `confirmed_drawing_no`（未确认写空串 `""`）、候选项 JSON、归一化框和缩略图写入 SQLite，在三栏工作台提供人工改号/确认/驳回。 | 在左侧列表中，`confirmed_drawing_no=""` 直接展示为 `(待确认)`，叠加中间画布无 CAD 文字渲染，用户无法直观看见图纸本身已有的图号与识别失败的真实位置，只能凭文件名或打开外部 CAD 软件复核。 |

---

## 三、架构设计核心耦合问题诊断（Architect's View）

1. **关注点耦合过重：“物理切割边界”强行绑定“标题栏语义置信度”**
   - 正常认知链应是 **“全图文本实体提取 -> 标题栏结构化格网自定位 -> 多源语义提取与空间邻近融合”**。
   - 当前架构把 **“外图框比例切出的右下角矩形框 (`title_block_roi`)”** 当成了**唯一决定 `source_type` 能否升权为 `title_block (0.88)` 的裁判**。只要图框旋转（如 `DK2406`）、版式变宽（如 `DJ2015`）或缺失封闭外框（如 `Drawing1` 单图复用），真图号即便一字不差地站在图纸上，也会被制度性降分到 `0.58` 或 `0.64`，从而卡死在 `0.80` 确认门槛之下。
2. **“文本提取层”对工程 CAD/PDF 结构表达力严重不足**
   - CAD 的核心资产是块参照（`INSERT`）、属性定义（`ATTRIB`/`ATTDEF`）、对齐点（`align_point`）及尺寸标注（`DIMENSION`/`MULTILEADER`），当前 [`extract_texts_from_layout`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L358-L412) 的覆盖率仅停留在最简顶层平铺图元。
   - OCR 引擎完全假设扫图“正向朝上、标题栏固定右下角、字号足够大”，不具备旋转方向自适应（`0°/90°/180°/270°`）与印章/线条预处理能力。
3. **规则系统对“半结构化混合字符”缺乏鲁棒性**
   - `DJ2332前横梁型材` 一类常见国内工程图纸命名习惯（“项目编号+零件中文名称”混写，且邻近占位文字 `图 号` 未删）在当前正则与规则下没有任何结构化或半结构化容错出口。
4. **可视化可解释性缺失掩盖真实表现**
   - [`DrawingSplitPipeline`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_split_engine.py#L30-L258) 能够输出详细的 `candidates`、`score_ranking` JSON，但预览图生成器 [`render_dxf_preview`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L415-L521) 漏绘文字实体，使工作台界面呈现“无字空框”，客观上削弱了人机核对效率。
