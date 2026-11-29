# 国轩图库管理系统 — 图号识别引擎完整函数调用链路审计报告

> **审计说明**：本报告从前端界面点击、命令行批量运行与第三轮直检入口出发，逐层追踪每一个真实执行的函数、精确代码行号与关键断链位置（全量路径均为当前仓库只读核实）。

---

## 一、全链路调用关系总图

```mermaid
sequenceDiagram
    actor User as 用户 / 批处理调度器
    participant UI as ReviewPage (apps/desktop/views/review_page.py)
    participant Pipe as DrawingSplitPipeline (modules/drawing_split_engine.py)
    participant Split as Dwg/Dxf/PdfSplitter
    participant Parse as cad_parser / pdf_parser / ocr_engine
    participant ID as drawing_identity.py
    participant Exp as split_exporter.py
    participant DB as DatabaseManager

    User->>UI: 点击“选择图纸执行沙箱拆分...”
    UI->>Pipe: run_split_files() -> run_batch() [L531-545 / L75-258]
    loop 遍历每个源文件 (.dwg / .dxf / .pdf)
        alt .dwg
            Pipe->>Split: DwgSplitter.split_file() [dwg_splitter.py:L65-335]
            Split->>Parse: AcCoreConsoleRunner.inspect_and_export_dxf() [autocad_bridge.py:L143-221]
            Split->>Parse: detect_frames_in_layout() / detect_frameless_clusters() [cad_parser.py:L190-355]
            Split->>Parse: extract_texts_from_layout() [cad_parser.py:L358-412]
            Split->>Parse: render_dxf_preview() (无文字渲染) [cad_parser.py:L415-521]
            Split->>Split: DwgSplitter._build_unit() [dwg_splitter.py:L337-421]
        else .dxf
            Pipe->>Split: DxfSplitter.split_file() [dxf_splitter.py:L95-265]
            Split->>Parse: detect_frames_in_layout() & extract_texts_from_layout()
            Split->>Split: DxfSplitter._build_unit_from_texts() [dxf_splitter.py:L267-346]
        else .pdf
            Pipe->>Split: PdfSplitter.split_file() [pdf_splitter.py:L70-275]
            Split->>Parse: _extract_vector_text_items() [L277-332]
            Split->>Parse: detect_pdf_vector_frames() / detect_pdf_raster_frames() [pdf_parser.py:L134-203]
            opt 扫描件或无矢量候选
                Split->>Parse: _ocr_region() -> LocalOcrEngine.recognize_image() [pdf_splitter.py:L334-395 / ocr_engine.py:L33-70]
            end
            Split->>Split: _group_multipage_plans() -> _materialize_group() [pdf_splitter.py:L397-571]
        end
        Split->>ID: extract_candidates_from_text_items() & extract_candidate_from_filename()
        Split->>ID: resolve_drawing_identity() [drawing_identity.py:L325-516]
    end
    Pipe->>Exp: finalize_and_export_batch() (跨单元重名降级) [split_exporter.py:L27-190]
    Pipe->>DB: add_drawing_record() & add_audit_issue() [database.py:L170-225]
    UI->>DB: refresh() -> list_drawings() -> Canvas 叠加绘制 [review_page.py:L352-458]
```

---

## 二、十大必答调用链问题逐项追踪（含精确路径与行号）

### 1. 图号识别的入口函数是什么？
系统当前存在 **3 个真实运行入口**，全部汇流向 [`drawing_identity.py`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py)：
1. **桌面端交互入口**：[`ReviewPage._run_split_from_dialog`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/apps/desktop/views/review_page.py#L547-L555) -> [`ReviewPage.run_split_files`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/apps/desktop/views/review_page.py#L531-L545) -> [`DrawingSplitPipeline.run_batch`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_split_engine.py#L75-L258)。
2. **后台/基线批量拆图引擎入口**：[`DrawingSplitPipeline.run_batch`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_split_engine.py#L75-L258)（[`round3_baseline.py#L365-L370`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/round3_baseline.py#L365-L370) 与批量测试脚本均调用此处）。
3. **第三轮单图独立只读核查入口**：[`_inspect_golden_single_drawing`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/round3_baseline.py#L95-L248)（跳过批处理导出 `split_exporter.py`，直接将单份 DWG/PDF 送入 `extract_candidates_from_text_items` 与 `resolve_drawing_identity`）。

---

### 2. 从原始 DWG 到最终图号，中间经过哪些函数？
1. [`DrawingSplitPipeline.run_batch`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_split_engine.py#L123-L129) 识别 `.dwg` 后缀，调用 [`DwgSplitter.split_file`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L65-L335)。
2. [`AcCoreConsoleRunner.inspect_and_export_dxf`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/autocad_bridge.py#L143-L221) 复制原图至纯 ASCII 临时目录，驱动 AutoCAD 2027 执行 `_.DXFOUT` 导出 R2018 缓存 DXF。
3. 使用 `ezdxf.readfile` 解析该 DXF ([`dwg_splitter.py#L121`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L121))：
   - 先收集 PaperSpace Layout，过滤空布局 (`len(lay) == 0`) ([`L130-L142`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L130-L142))。
   - 若无有效 PaperSpace，读取 ModelSpace ([`L193`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L193))，依次调用 [`detect_frames_in_layout`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L190-L273)、[`detect_frameless_clusters`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L276-L355)（无框时）和 [`extract_texts_from_layout`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L358-L412)。
4. 多图框或无框多簇场景下，调用 [`_entity_handles_in_frame`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L43-L55) + [`AcCoreConsoleRunner.split_dwg_by_handle_sets`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/autocad_bridge.py#L223-L274) 通过 `_.-WBLOCK` 拆出独立 `.dwg`。
5. 按图幅坐标框过滤出子图文字列表 `scoped_texts` ([`L219` / `L269`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L219))，同步调用 [`render_dxf_preview`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L415-L521) 输出预览 PNG（此处漏渲染全部文字）。
6. 调用 [`DwgSplitter._build_unit`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L337-L421)：
   - 比对 `roi` 给文本项标记 `in_title_block` ([`L362-L373`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L362-L373))。
   - 调用 [`extract_candidates_from_text_items`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L171-L294) + [`extract_candidate_from_filename`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L297-L311)（仅单页/单框非空）抽取候选。
   - 调用 [`resolve_drawing_identity`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L325-L516) 完成去噪、赋分、作废/冲突判断、AI 辅助与自动确认门禁，构造 `SplitDrawingUnit`。
7. 所有文件拆分后，[`DrawingSplitPipeline.run_batch`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_split_engine.py#L176-L239) 调用 [`finalize_and_export_batch`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/split_exporter.py#L27-L190) 执行跨单元重名查重与文件重命名落盘，再写入 [`DatabaseManager.add_drawing_record`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/database.py#L170-L225)。

---

### 3. 哪些函数负责提取 CAD 文字？
- 唯一核心函数：[`extract_texts_from_layout`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L358-L412)。
  - `TEXT` 分支 ([`L363-L376`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L363-L376))：读 `ent.dxf.text` 与 `pt = ent.dxf.insert`（**未处理 `align_point`**）及 `safe_entity_bbox(ent)`。
  - `MTEXT` 分支 ([`L377-L393`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L377-L393))：调 `ent.plain_text()` 与 `pt = ent.dxf.insert`。
- 上游调用方共有 5 处：`DwgSplitter.split_file` ([`L155`/`L157`/`L201`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L155))、`DxfSplitter.split_file` ([`L156`/`L159`/`L200`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dxf_splitter.py#L156))、[`_inspect_golden_single_drawing`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/round3_baseline.py#L130)。

---

### 4. 哪些函数负责提取属性块？
- 同样内嵌在 [`extract_texts_from_layout`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L394-L411) 的 `elif etype == "INSERT":` 分支：
  - 遍历 `getattr(ent, "attribs", [])`，读取 `attrib.dxf.text` 与 `attrib.dxf.tag`、坐标 `attrib.dxf.insert`，标为 `source_type="cad_attribute"`。
  - 随后的属性标签优先识别位于 [`extract_candidates_from_text_items`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L194-L211) Case A (`LABEL_PATTERNS.search(tag)`)。
- **空白区**：完全不递归读取非属性 `INSERT` 所引用块表定义 `doc.blocks[name]` 内部的 `TEXT`/`MTEXT`/`ATTDEF`。

---

### 5. 哪些函数负责标题栏定位？
系统**没有任何真正的“表格线/表头关键词标题栏识别函数”**，全部依赖几何比例硬切：
- **CAD 图框与标题栏 ROI 定位**：
  - 有图框：[`detect_frames_in_layout`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L190-L273)（辅以 [`_detect_4line_rectangles`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L125-L167) 和 [`_is_approx_rect_points`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L102-L122)）检测外图框后，在第 [L258-L261](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L258-L261) 行硬算 `title_block_roi`（横版 `[x2-0.52w, y1, x2, y1+0.28h]`，竖版 `[x1, y1, x2, y1+0.28h]`）。
  - 无图框多图：[`detect_frameless_clusters`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L339) 硬算底部 35% `[x1, y1, x2, y1+0.35h]`。
  - 无框单图：`roi = None`（`cad_parser` 返回空，所有文字失去 `title_block` 加权机会）。
- **PDF 图框与标题栏 ROI 定位**：
  - 矢量检测：[`detect_pdf_vector_frames`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_parser.py#L134-L179)；光栅扫描检测：[`detect_pdf_raster_frames`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_parser.py#L181-L203)；两者统一汇入 [`_merge_pdf_rects`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_parser.py#L119) 硬算右下角 `roi = [x2 - 0.45w, y2 - 0.28h, x2, y2]`。
  - 若无外框：[`PdfSplitter.split_file`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L192-L197) 兜底取整页右下 `[0.55w, 0.70h, w, h]`。
- **文字是否落入标题栏的归属判定**：[`DwgSplitter._build_unit`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L363-L364)、[`DxfSplitter._build_unit_from_texts`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dxf_splitter.py#L293-L294)、[`_inspect_golden_single_drawing`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/round3_baseline.py#L134-L135)、[`PdfSplitter.split_file`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L211-L213) 仅凭“插入点 / 中心点是否在 `roi` 矩形内”。

---

### 6. 哪些函数负责 OCR？
1. 触发判断：[`PdfSplitter.split_file`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L225-L229)（当 `is_scanned` 为真，或矢量文本跑 `extract_candidates_from_text_items` 结果为空且页内含图像时触发）。
2. 两段式裁剪调度：[`PdfSplitter._ocr_region`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L334-L395)（先 240 DPI 切 `roi` 标为 `in_title_block=True`，若 `extract_candidates_from_text_items` 仍为空，则切整图框或整页 180 DPI 标为 `in_title_block=False`）。
3. 底层识别：[`LocalOcrEngine.recognize_image`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/ocr_engine.py#L33-L70) -> `RapidOCR`。
4. Golden 独立核查路径：[`_inspect_golden_single_drawing`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/round3_baseline.py#L162-L175) 跳过了 ROI 裁剪，直接 180 DPI 整页扫 OCR 并标为 `in_title_block=False`。

---

### 7. 哪些函数负责候选图号筛选？
- [`extract_candidates_from_text_items`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L171-L294)（核心 4 分支 Case A/B/C/D 正则筛选 + 斜杠排除 + 含数字检查 + 语义去重键 `(norm, eff_type, raw_text)`）。
- [`extract_candidate_from_filename`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L297-L311)（原始文件名兜底正则筛选）。
- [`normalize_drawing_no`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L68-L75)（字符清洗、空格修补、破折号统一）。
- [`is_noise_code`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L78-L92)（长度 `<4`、合金牌号、日期、比例、4 位年份、`GB/T`、系统杂词过滤）。

---

### 8. 哪些函数负责置信度评分？
1. **单证据评分**：[`extract_candidates_from_text_items`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L197)（Case A `0.95`、[L222-L224](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L222-L224) Case B、[L252-L257](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L252-L257) Case C 含 `-0.06`/`-0.14` 扣分与 `ocr_conf` 折算、[L278-L279](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L278-L279) Case D）及 [`extract_candidate_from_filename`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L308)（固定 `0.55`）。
2. **多来源聚桶、裸项目前缀抑制与互证加成**：[`resolve_drawing_identity`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L360-L393)（同号最高分 + `min(0.08, 0.03*(k-1))` + 降权展示压低至 `<=0.38`）。

---

### 9. 哪些规则决定最终自动确认或进入人工审核？
由两道连续开关串联决定：
1. **第一道：单图决策门禁** — [`resolve_drawing_identity`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L455-L485)：
   - 0 候选 -> `pending_review`（或有作废词时 `void`），标志 `missing_no`。
   - 存在候选 -> 必须同时满足 `(not is_void) and (not is_frameless) and (not conflict) and (not only_filename) and (top_conf >= 0.80)` 才能输出 `review_status="auto_confirmed"`，否则一律 `confirmed_drawing_no=""`、`review_status="pending_review"`。
   - 若 PDF 检测到可疑重叠边界，`PdfSplitter._materialize_group` ([`pdf_splitter.py#L530-L532`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L530-L532)) 会再次强制覆写为 `pending_review` 与 `""`。
2. **第二道：批次查重与导出门禁** — [`finalize_and_export_batch`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/split_exporter.py#L40-L79)：
   - 跨单元统计同名图号出现次数 `>1` 且非作废 -> 强置 `duplicate_no` 并将所有 `auto_confirmed` 打回 `pending_review`、清空 `confirmed_drawing_no=""`。

---

### 10. 哪些环节可能导致一个真实图号完全消失或无法确认？

| 断链点位置（文件与行号） | 触发机制 | 导致的后果 |
| :--- | :--- | :--- |
| [`cad_parser.py#L361-L411`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L361-L411) | 不递归非属性 `INSERT`、嵌套块、`DIMENSION`、`MULTILEADER`、`ATTDEF`、XREF | **实体未提取**：块内标题栏 0 字输出 |
| [`cad_parser.py#L366`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L366) | 居中/右对齐 `TEXT` 只读 `insert` 不读 `align_point` | **坐标错误**：切框时被移出子图或判出标题栏 |
| [`dwg_splitter.py#L147-L190`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L147-L190) | 存在任何非空 PaperSpace 即跳过整个 ModelSpace 多框分析 | **漏整片 ModelSpace 图纸** |
| [`pdf_parser.py#L119`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_parser.py#L119) & [`pdf_splitter.py#L390`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L390) | 忽略 PDF 页面旋转硬切右下 ROI；失败兜底强制 `in_title_block=False` | **`DK2406` 降分至 `0.58` 无法确认** |
| [`drawing_identity.py#L36-L40`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L36-L40) | `\b` 与汉字 `\w` 冲突 + `^...$` 拒绝中文 | **`DJ2332` 3 图归零 (`[]`)、`CN2337-01型材` 被截断、`国轩-01` 漏失** |
| [`drawing_identity.py#L79-L80`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L79-L80) | `len(code) < 4` 一刀切拦截 | 3 位以下有效短图号被静默过滤 |
| [`drawing_identity.py#L273-L276`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L273-L276) | Case D 按 `items[idx+1]` 取相邻单元（依赖 DXF 句柄顺序） | **`DJ2015` 14/14 全部拿错 `'米重'`** |
| [`drawing_identity.py#L471`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L471) | `not is_frameless` 硬阻塞 | **`Drawing1` 清晰标题栏 (`0.82`) 禁止确认** |
| [`cad_parser.py#L478-L507`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L478-L507) | `_draw_entity_list` 漏绘制文字实体 | GUI 工作台显示无字空表 |
