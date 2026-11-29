# 国轩图库管理系统 — 图号识别引擎架构升级方案与预期效果评估报告

> **方案性质**：工程级技术升级蓝图与客观可实施性评审（当前仅出方案，**严格维持只读审计状态**，未修改任何正式代码、Excel 台账或基准数据集）。  
> **上游依据**：[完整架构审计](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/drawing_identity_architecture.md)、[规则与阈值全量清单](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/recognition_rules_inventory.md)、[38 图幅失败剖析](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/recognition_failure_analysis.md)、[函数调用链追踪](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/recognition_call_graph.md)。

---

## 一、方案总览与客观评价原则

基于前 4 份审计报告定位出的 **4 条真实阻断链**（`\b`/`^...$` 杀死 `DJ2332` 混合字符串、PDF 旋转盲打 ROI 导致 `DK2406` 被扣至 `0.58`、无框硬拦截阻断 `Drawing1` 三图及嵌套块 `MTEXT` 盲区、[`render_dxf_preview`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L415-L521) 漏绘文字导致工作台空白），建议将当前 **“先硬切右下 ROI -> 单层平铺正则”** 的串联设计，重构为 **“五层解耦、结构自定位、双轨容错、按需微成本裁决”** 的识别引擎，并同步修复 GUI 渲染盲区。

### 1.1 工程化权衡红线（不做过度设计）

1. **严禁“为提分而猜号”**：遵循 [`config/default_settings.yaml#L56`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/config/default_settings.yaml#L56) `forbid_guess_drawing_no: true`。对于确实未填写模具后缀的图面（如 `DJ2332前横梁型材`），识别引擎只提取可信事实（项目前缀 `DJ2332` + 零件名 `前横梁型材` + 实测断面尺寸），**绝不**在拆图环节臆造 `DJ2332-01/-02/-03`，而是将结构化线索无缝接力给台账尺寸匹配器（对齐 [`拆分文件对照报告.csv`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/golden_dataset/%E6%8B%86%E5%88%86%E6%96%87%E4%BB%B6%E5%AF%B9%E7%85%A7%E6%8A%A5%E5%91%8A.csv#L5-L7)）。
2. **标注尺寸与图号必须物理分池**：提取 `DIMENSION`/`TOLERANCE` 是为了补足“断面尺寸线索”和完整预览，必须标记 `entity_role="dimension"`，禁止直接送入图号正则池（防止 `40±0.3`、`GB/T1804` 或零件尺寸编号污染图号）。
3. **扫描 OCR 算力控制**：全页 200 DPI OCR 实测耗时 **`6.32s~10.52s/页`**，若直接对整页跑 4 方向旋转将暴增至 `25s~40s/页`。因此多方向高分辨率增强**必须先定位缩略候选角点，再仅对局部裁剪区（Title-Block Crop）执行旋转与 280~300 DPI 重识别**。

### 1.2 升级后五层目标架构图

```mermaid
flowchart TD
    In["输入工程文件 (.dwg / .dxf / .pdf)"] --> L1

    subgraph L1["第一层：全量无预设位置限制实体与文本提取层"]
        CadExt["CAD：递归 INSERT(4x4 仿射矩阵) + TEXT(align_point 纠偏) + MTEXT + ATTRIB/ATTDEF + DIMENSION/MLEADER + 图层/可见性标签"]
        PdfVec["PDF 矢量：get_text('dict') + page.rotation 元数据 + page.get_drawings() 线条"]
    end

    L1 --> L3
    L1 --> L4

    subgraph L4["第四层：扫描件角点检测 + 智能裁剪 + 多方向/去红章 OCR (按需)"]
        Corner["90~120 DPI 快速轮廓/线密度扫描四角 + page.rotation 自检"] --> Crop["裁剪疑似标题栏区域 -> 0/90/180/270 方向矫正 -> 280~300 DPI"]
        Crop --> Stamp["红章抑制 (R-channel/HSV) + CLAHE 自适应增强 + 图像质检分"] --> OcrRun["LocalOcrEngine (RapidOCR) -> 局部耗时 ~1.5-2.5s"]
    end

    L4 --> L3

    subgraph L3["第三层：2D 矢量格网重建与空间邻近聚类 (替代句柄 Case D & 硬 ROI)"]
        Grid["基于 LINE / LWPOLYLINE / PDF drawings 重建标题栏单元格表"]
        Pair["方向性近邻配对 (标签右侧 / 正下方最近框 -> 图号 / 图名 / 项目号 / 主材质 + 材质冲突审计)"]
    end

    L3 --> L2

    subgraph L2["第二层：结构化与语义双轨候选提取层"]
        Clean["Unicode 边界修复 (弃用中文敏感 \b) + 全半角/EN-DASH(–) + 连字符空格修补"]
        Clean --> TrackA["Track A：精确独立图号候选 (CN2337-01, XL-DJ2319-02, DK2406-01)"]
        Clean --> TrackB["Track B：半结构混合线索 (DJ2332前横梁型材 -> prefix=DJ2332, part=前横梁型材)"]
    end

    L2 --> L5

    subgraph L5["第五层：多证据融合、分级门禁与低成本 AI 裁决层"]
        Fuse["位置重加权(实测格网内归 title_block) + 结构完整度加成 + 裸前缀抑制"]
        GateAI{"真冲突或半结构疑难?"}
        Fuse --> GateAI
        GateAI -- "是" --> DS["DeepSeekProvider (候选白名单约束，~$0.0003/次)"]
        GateAI -- "否" --> FinalGate
        DS --> FinalGate["智能门禁：允许“高分离度聚类 + 完整标题栏结构”的无框图确认；区分真/假重复副本"]
    end

    L1 -. "同步绘制 TEXT / MTEXT / ATTRIB" .-> Preview["render_dxf_preview 文字投影修复 -> 工作台所见即所得"]
```

---

## 二、逐层改造设计与客观可行性评估

### 2.1 第一层：全量无预设位置限制的文本与实体提取层

| 审计暴露痛点 | 改造方案设计 | 关键细节与防副作用约束 | 复杂度 / 风险 |
| :--- | :--- | :--- | :---: |
| [`extract_texts_from_layout`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L358-L412) 不读取普通 `INSERT` 与嵌套块（`Drawing1` 块内 `23×2` 个 `MTEXT` 盲区） | **递归展开 `doc.blocks`**：对每个 `INSERT` 使用 `ezdxf` `entity.matrix44()` 计算精确 WCS 世界坐标变换；设 `max_depth=8` 与 `visited_block_names` 环路防死锁。 | 块内实体继承实例图层（Layer `"0"` 继承插入层），同时记录 `source_type="cad_block_text"` 与 `block_path`，区分直接图面文本与图块文本。 | 中 / 低 |
| `TEXT` 仅读 `insert` 忽略 `align_point`（`DJ2015-04~06` 偏差 `~14mm`） | 若 `halign != 0 or valign != 0`，且 `align_point` 存在非 `(0,0)` 有效值，优先采用 `align_point`（或与 `safe_entity_bbox` 中心交叉校验），消除居中文字漂移。 | 当 CAD 未同步写入 `group 11` 而回退 `(0,0)` 时，先检查 `abs(x)+abs(y) > 1e-6` 与所在图框距离，避免反跳回原点。 | 低 / 极低 |
| 漏读 `ATTDEF`、`DIMENSION`、`LEADER`、`MULTILEADER`、`TOLERANCE` | 分角色提取：1) `INSERT` 无 `ATTRIB` 但块定义含默认 `ATTDEF` 时抽取常量/默认值；2) `DIMENSION.get_measurement()` + `text`（含 `<>` 替换）与 `MULTILEADER` 文字写入 **`entity_role="dimension"`**；3) `ATTDEF`/`TOLERANCE` 提取文本。 | **关键防污染**：`entity_role="dimension"` **不进入** `extract_candidates_from_text_items`，仅注入 `metadata.dimensions`（供断面尺寸核对 `DJ2332`）与预览渲染层。 | 中 / 低 |
| 图层关闭/冻结/不可见无区分 | 提取时附带 `is_visible = not (layer.is_off() or layer.is_frozen() or getattr(ent.dxf, "invisible", 0))`。 | 不直接丢弃隐藏文字（防企业把旧图号放冻结层），但规定：**隐藏图层文字禁止触发 `void_drawing` 作废一票否决，且候选基础权重降 `-0.20`**。 | 低 / 极低 |
| [`dwg_splitter.py#L147-L190`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L147-L190) PaperSpace/ModelSpace 互斥；[`dxf_splitter.py`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dxf_splitter.py) 缺失无框聚类 | 1) 将 PaperSpace 仅当布局数 `>=1` 且内部含有效图纸图框或非纯注释文字（`>=3` 行文字且有标题栏关键词）时才独占流程，否则同时检查 ModelSpace；2) 将 `detect_frameless_clusters` 下沉至 `DxfSplitter` 对齐行为。 | 消除同一张图存成 `.dwg` 与 `.dxf` 时切分结果不一致的架构割裂。 | 中 / 中 |
| **GUI 同步修复**：[`_draw_entity_list`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L478-L507) 仅画几何线，工作台缩略图/画布标题栏全白 | 升级 `render_dxf_preview`：调用新递归抽取结果，用适配字号、旋转角和 `PIL.ImageFont`（加载系统 `simhei.ttf` / `msyh.ttc` 支持中文 + ASCII）渲染 `TEXT`/`MTEXT`/`ATTRIB`/`DIMENSION` 文字到预览图，并适当提升画布分辨率（如 `1600×1131` 或局部裁剪放大图）。 | 加字符长度与字号下限保护（视口投影 `<5px` 时仅画淡淡文本占位线，聚焦图幅时全清晰渲染），解决“无字空框”核心痛点。 | 低 / 极低 |

---

### 2.2 第二层：结构化与语义双轨候选提取层

1. **彻底修复 Python 3 Unicode `\b` 汉字粘连与字符清洗漏洞**：
   - 将 [`STRICT_DRAWING_NO_RE`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L36-L38) 从 Unicode `\b...\b` 改为 **ASCII 字母数字零宽断言**：
     `(?<![A-Z0-9])([A-Z]{1,6}(?:[-_][A-Z0-9]{1,8}){1,5}|[A-Z]{1,4}\d{2,6}(?:[-_.][A-Z0-9]{1,6})*)(?![A-Z0-9])`
   - 效果（已具备明确正则机理）：
     - `CN2337-01型材` -> 完整提取 **`CN2337-01`**（彻底解决当前误截断成 `CN2337` 的隐患）；
     - `DJ2332前横梁型材` -> 完整分离出 **`DJ2332`** 与中文 **`前横梁型材`**；
     - `图号CN2337-01` -> 即使换用非标准标签 `模具号CN2337-01`，Case C 也能完整提取 `CN2337-01`。
   - 同步修补 Case C 与 `inspect_split_candidates.py` 的预处理链路：统一使用 [`normalize_drawing_no`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L68-L75) 的 **EN DASH (`–` U+2013)** 替换，并新增 **连字符/点号邻接单空格收缩**：`re.sub(r"(?<=[A-Z0-9])\s*([-_.])\s*(?=[A-Z0-9])", r"\1", s)`，使 OCR 常产出的 `CN2337 - 01`、`DK2406 -01` 稳定还原为 `CN2337-01` / `DK2406-01`。
2. **双轨候选提取（Track A 精确图号 vs Track B 语义/项目前缀线索）**：
   - **Track A（精确独立图号）**：满足标准分段图号模式（含 `-` / `_` 分段、或位于独立标签单元格内的完整编码如 `CN2337-01`、`XL-DJ2319-02`、`DK2406-01`、`20260101-01`），可进入 `auto_confirmed` 候选池。
   - **Track B（半结构语义线索）**：专门承接两类历史遗留模式：
     1) **混合拼接词**（如 `DJ2332前横梁型材`）：当图号单元格仅含占位词 `图 号`，而标题栏名称格给出 `^[A-Z]{1,6}\d{2,6}[\u4e00-\u9fff]+` 时，切分为 `project_prefix="DJ2332"`、`extracted_title="前横梁型材"`、`semantic_key="DJ2332前横梁型材"`；
     2) **纯中文+流水尾号**（如 `国轩-01`）：单独增加可选低权重中文字头编码规则 `[\u4e00-\u9fff]{2,6}[-_]\d{1,4}[A-Z]?`，仅当紧邻显式标签单元格且经过滤非国标/技术词时生成 `pending_review` 候选；
     3) **极短编号（`<4` 字符）**：在 [`is_noise_code`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L78-L92) 中对显式标签匹配项（Case A/B/D）放宽长度下限至 `len >= 3`（如 `A-1` 经标签格配对不该被静默丢弃），无标签全文依然维持 `>=4` 防误报。
   - **Track B 的安全输出契约**：Track B **绝不伪造** `-01/-02/-03` 填入 `confirmed_drawing_no`，而是写入 `evidence.semantic_identity`，在审核工作台直接预展示 **`DJ2332前横梁型材 (缺模具尾号，建议按尺寸匹配台账)`**，并直接配合 `library_audit` 完成与外库 `298 / 299 / 628` 行的精准对账。

---

### 2.3 第三层：`图名` / `图号` / `项目号` / `材质` 空间邻近聚类与标题栏结构重建层

这是替换脆弱的 [`extract_candidates_from_text_items`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L273-L292)（`items[idx+1]` 句柄顺序）及硬编码 [`title_block_roi`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L258-L261) 的核心：

1. **2D 矢量表格格网重建（同时服务 CAD DXF 与矢量 PDF）**：
   - 在每张子图的 `LINE`/`LWPOLYLINE`（CAD）或 `page.get_drawings()`（PDF）中，识别密集正交短线段交汇群（典型特征：高密度垂直/水平表格线构成 `>= 4` 个相邻小矩形单元格，包含 `图号`/`名称`/`材质`/`比例`/`制图` 中至少 2 个表头关键词）。
   - **收益 1（自动标题栏自定位）**：无论标题栏在右下角、窄竖条左半边（如 `DJ2015` 截断故障），还是无封闭外框图幅（`Drawing1` 独立拆分后），均能精确围合**真实标题栏外包矩形**，替换僵化的 `0.52w × 0.28h` 比例猜想！
   - **收益 2（替换句柄 Case D 为几何邻格匹配）**：
     - 对每一个锚点标签（如 `图 号`、`图 纸 编 号 名 称`、`名 称`、`材 料`、`材 质`、`项 目`、`比 例`），建立**2D 空间双向寻值规则**：
       - 优先检查**同一闭合矢量格内剩余文字**；
       - 若标签格为空值模板（如 `DJ2015` 的 `'图 纸 编 号 名 称'` 与右/下空值格），按文本朝向搜索 **正右侧最近非噪声单元**（`|Δy| <= 1.2×cell_h, Δx > 0` 且间距 `< cell_w`）与 **正下方最近单元**（`|Δx| <= 1.0×cell_w, Δy < 0` in CAD / `Δy > 0` in PDF，且两者间无第三格横隔）。
     - 在 `DJ2015` 14 张图实测坐标中，`'图 纸 编 号 名 称'` 与值 `'XL-DJ2015-01'` 同格或严格正对（`'米重'` 位于相邻右/下列），几何网格配对将把 **14/14 全部错邻的 Case D 修复为 100% 精确格对格提取**！
2. **多字段冲突感知抽取（解决 `extracted_title=""` 与 `JA-DJ1902A` 双材质问题）**：
   - **图名与合并格识别**：当标题栏使用合并格 `图 纸 编 号 名 称` 且单元格内仅填编码 `XL-DJ2015-01` 时，标注 `title_status="merged_code_only"`（明确区分“确实无文字图名”与“抽取失败”）；当如 `DJ2332` 左侧名称格填 `DJ2332前横梁型材` 时，利用关键词格位直接抽得 `part_name="前横梁型材"`，不再硬性依赖 `endswith(("型材", ...))`。
   - **材质优先级与冲突显式上报**：对 [`extract_drawing_title_and_material`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L118-L157) 改为**全图采集所有合法合金牌号候选**，并按位置分级：
     - 标题栏 `材 料`/`材 质` 格位命中 > 标题栏内部独立牌号 > 技术要求段落文本（如 `6063-T5;`）。
     - 若两者不一致（真实案例如 **`JA-DJ1902A-12` 与 `JA-DJ1902A-13`**：技术要求第 1 条写 `6063-T5`，右下标题栏填 `6063-T6`，与外库 Row 65/66 `6063-T5` 存在工程笔误冲突），保留标题栏值 `6063-T6` 的同时输出 `material_variants=["6063-T6", "6063-T5"]` 与 **`material_conflict` 审计警示**，帮助库管一并清理台账隐患！

---

### 2.4 第四层：智能裁剪 + 自适应分辨率 + 多方向 OCR + 图像质检层

针对 [`DK2406其他型材会签图纸.pdf`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/original_dataset/DK2406%E5%85%B6%E4%BB%96%E5%9E%8B%E6%9D%90%E4%BC%9A%E7%AD%BE%E5%9B%BE%E7%BA%B8.pdf) 实测中暴露的 **`rotation=270` 假 ROI 打空、180 DPI 全页耗时 `6.3~10.5s/页` 且手写/印章干扰**问题，设计高性价比流水线：

1. **旋转感知 + 四角线密度标题栏定位（替换硬编码右下 ROI）**：
   - **第一步（极速版面定位，`<0.25s/页`）**：渲染 `100 DPI` **原始未旋转视图或应用 `page.rotation` 后视图**（注意 PyMuPDF `page.get_pixmap()` 默认会自动应用 `page.rotation`，但 `DK2406` 的扫描底图本身就是横图竖扫导致即使在视觉坐标中标题栏也处于**左下角**！因此必须脱离“右下角”单一方位执念）。用 OpenCV 形态学提取横线/竖线交点密度，在四个边角象限（左下、右下、左上、右上）快速检索密集网格连通域，选定格子数量最多、长宽比最像工程标题栏的矩形作为 `candidate_title_crops`（Top-1~2 个区域）。
2. **局部裁剪多方向矫正（仅对裁出的小图跑方向检测，不碰整页）**：
   - 仅将 `candidate_title_crops`（面积通常仅为整页的 **10%~18%**）渲染为 **`280~300 DPI`** 清晰局部图。
   - **方向判断**：检查外接网格宽高及表头方向，或快速试用 `0°/90°/180°/270°` 四个旋转角中文字投影行高与 RapidOCR 方向分类/首轮高分均值，自动旋转至正向横排（对应实测 `DK2406` 的 **`rot=90`** —— 实测正转后 `DK2406-01/02/03` 置信度达 `0.9999~1.0000`，且 P2 手写日期 `2024.8.8` 稳定读出 `0.9286`，消除未旋正下的 `2029.8.8` 误识）。
   - **性能实测ROI评估**：裁切区域分辨率提升至 `300 DPI` 后像素总量仍不足全页 `180 DPI` 的 **1/3**，单区域识别耗时预计可压降至 **`1.2s ~ 2.2s / 页`**，相比现状“假 ROI 240 DPI + 整页 180 DPI”节省 **60%~75%** 耗时，同时恢复 **`in_title_block = True`** 身份加分！
3. **红色印章抑制与图像增强预处理 + 质检指标**：
   - **红章抑制通道**：在扫描会签件（`会签`、`DK2406` 均有鲜红圆形“技术部”章压边）中，计算 `R - 0.5*(G+B)` 或 HSV 色相筛选纯红像素区，将其柔和填充至背景纸色亮度均值（仅保留黑色碳素墨迹与印刷线条），同时保留一份原图副本防极少数红字图号误擦。可大幅清理实测中出现的 `&e`、`★`、`B安徽国轩象铝科技` 印章残片。
   - **自适应增强**：结合 CLAHE 局部直方图均衡 + 轻微双边去噪，当单元格字符偏小（行高 `<24px`）时触发 `2.0x` 双三次/LANCZOS 超分。
   - **可量化图像质检（Image Quality Score）**：记录模糊度（Laplacian 方差）、二值对比度、印章红色面积占比与偏斜角，低质模糊图直接带 `low_image_quality` 标签入人工复核，不盲目放行。

---

### 2.5 第五层：多证据融合引擎与低成本 AI 裁决层

1. **融合评分公式重构（从“单维度 ROI 一票制”升级为“结构化互证评分”）**：
   - **真实格网内判定 (`in_title_block`)**：由第 3 层矢量表格或第 4 层角点网格裁剪给出，成功赋予基础权重 `0.88`（矢量）或扫描标题栏 `0.78~0.82`（高分高质局部旋转矫正 OCR 基础分从全局 `0.72` 上调，取消不合理的 `-0.14` 惩罚）。
   - **标题栏结构完整度加成 (`+0.04 ~ +0.08`)**：当同一局部区域内同时检测到 **“明确图号标签格邻接” OR “图号 + 有效图名 + 合法合金材质共现”** 时给予结构完整度加成；同时维持最高分封顶 `0.99`。
2. **修复“无框一刀切”与“跨图重复误伤”门禁 BUG**：
   - **修复 1（`Drawing1` 类型无标准外框图幅）**：将 [`resolve_drawing_identity`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L471) 中的 `and not is_frameless` 改造为 **分级门禁**：
     - 若 `is_frameless=True` **且**（边界不明确 OR 未重构出标题栏格网/缺失标题栏标签特征 OR 与邻簇间距不足），继续严厉拦截并标 `frameless_uncertain -> pending_review`；
     - 若经独立空间聚类明确分离（最小聚类间隙 `>= gap_tol`）**且**内部重建出清晰标题栏格网 + 标签/材质互证 + `top_conf >= 0.85`（如 `Drawing1.dwg` 里的 `DJ2319-01`、`XL-DJ2319-02`、`XL-DJ2319-03`），允许通过确认（保留 `is_frameless=True` 审计追溯标签，不再假报待确认）。
   - **修复 2（[`split_exporter.py#L56-L63`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/split_exporter.py#L56-L63) 批次查重语义分层）**：
     - 跨单元出现同名图号（如 `CN2337-09` 一式两份）绝不允许自动覆盖写入同一个 `CN2337-09.dwg`！
     - 改进为：比较两份同名单元的实体计数/几何外包尺寸/内容指纹——若是**完全近似副本**，保留几何或主区更优者为 `duplicate_primary (pending_confirm_default)` 并保持另一份 `duplicate_shadow`，在工作台一键对比呈现差异；同时**保留 `top_candidate_no`** 给审核表单，避免界面简单丢出空号。
3. **低成本 DeepSeek 按需裁决机制（严格预算与白名单双保险）**：
   - **触发窄化（仅花刀刃上的钱）**：仅当满足以下 3 类疑难之一且本地确定性评分不足时触发：
     1) **真实强冲突**：2 个及以上非纯文件名的内部候选分差 `<0.14`（例如图面同时存在 `参考图号` 与 `本图主图号` 且都在表格附近）；
     2) **半结构疑难语义**：出现 Track B（如 `DJ2332前横梁型材`）或含多个候选前缀与中文混排；
     3) **OCR 残缺二选一**：OCR 置信度居中（`0.60~0.79`）且表格行粘连。
   - **已核实单位成本估算**：依据 [`DEFAULT_MODEL_PRICING_PER_1M`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/ai/cost_tracker.py#L14-L17)，`deepseek-chat` 单价为 输入 `$0.27/1M tokens`、输出 `$1.10/1M tokens`。每次发送结构化标题栏网格文本（约 `500~700 input tokens`，输出约 `150 output tokens`），**单次调用成本仅约 `\$0.00033 ~ \$0.00045`（不足人民币 0.35 分）**；按默认月预算 `$10.00` 可支撑超过 **22,000 次**疑难裁决；且本地高确定性图纸 **0 调用**。
   - **修复当前代码 Bug（[`drawing_identity.py#L436-L475`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L436-L475)）**：当前即使 `DeepSeekProvider` 合法选出了候选桶内图号（`ai_pick in buckets`），代码仍未改变 `conflict=True` 标志，导致第 472 行 `and not conflict` 仍将 AI 辛苦裁决的结果死锁为 `pending_review`。改进后：AI 成功裁决且白名单校验通过时，记录 `ai_arbitration_note`（明确推荐 `selected_no` 与理由），并支持配置 `allow_ai_arbitration_autoconfirm` 开关（默认推荐仍需轻核或结合多源一致性放行，严守候选白名单零编造）。

---

## 三、在现有真实基线（38 图幅 / 37 基准文件）上的预期量化效果

> **客观声明**：下表**严格区分实测现状（Measured Baseline）与目标预测（Projected Target）**。所有“预期指标”必须在沙箱完成实现后，基于 `original_dataset/`（38 张）与 `golden_dataset/`（37 份）逐张跑批验证实测校准，绝不提前虚构通过结果。

### 3.1 分数据源改动前后对比矩阵

| 真实数据分组 (图幅数) | 当前实测基线 (Measured Baseline) | 升级后预期目标 (Projected Target) | 直接命中的核心改进层 |
| :--- | :--- | :--- | :--- |
| **`CN2337` 系列 13 框 + `CN2333-01` 1 框** (`14` 框) | 14/14 命中并确认 (`0.82`)；但 GUI 缩略图无文字；`CN2337-01型材` 等连写变体存在截断漏洞 | 14/14 高稳定确认 (`~0.88~0.92`)；GUI 预览完整渲染图号与汉字；Unicode 边界消除粘连截断 | L1 渲染修复 + L2 `\b` 修复 + L3 格网邻接 |
| **`CN2337-09` 同批重复对** (`2` 框：Frame13 + Frame18) | 2/2 正确识出候选 `CN2337-09 (0.82)`，但双双被清空确认态进入 `pending_review` | 依然严守“绝不自动覆盖”红线，但工作台明确标识主/副本几何对比并高亮待删副本 | L5 批次查重语义分层（保持安全阻断，大幅减人审负担） |
| **`DJ2332` 系列 (`3` 框：Frame3/4/8)** | **0 候选 (`[]`, `0.0`, `missing_no`)**；连项目号 `DJ2332` 也被 `\b` 杀掉，且无实体尺寸辅助关联 | **3/3 提取 Track B 语义线索**：`project_prefix="DJ2332"` + `part_name="前横梁型材/后侧吊耳左/右型材"` + `entity_role="dimension"` 截面边界尺寸；遵守不造假红线仍待确认，并**直接自动匹配外库 Row `298/299/628` (`DJ2332-01/02/03`)** | L1 尺寸分池 + L2 双轨正则 (`Track B`) + L3 标题栏名格抽出 |
| **`DJ2015` 奇瑞系列 (`14` 框)** | Case C 兜底 `14/14` 确认 (`0.82`)；**但 Case D 14/14 全部错邻 `'米重'`**；`title=""` 14/14；`-04~-06` `align_point` 偏移 `14mm`；`JA-DJ1902A` 忽略双材质冲突 | Case D 几何网格配对恢复 **`14/14` 精确格网提取** (`~0.90+`)；修复 21 个 `halign=4` TEXT 对齐点坐标；正确标注 `title_status="merged_code_only"`；显式爆出 **`JA-DJ1902A-12/13` 的 `6063-T6 vs 6063-T5` 材质冲突** | L1 `align_point` 纠偏 + L3 2D 表格网格 + 冲突感知材质提取 |
| **`DK2406` 旋转扫描 PDF (`3` 页)** | 全页均识出 `DK2406-01/02/03`，但因 `rotation=270` 假 ROI 打空导致 **`in_title_block=False` 降分 `0.58`** -> **0/3 自动确认**，且单页耗时 `6.3~10.5s` | 四角网格检测精确框中**左下真实竖排标题栏** + **仅对裁剪区转正 `90°` 并 300 DPI + 红章抑制** -> **`in_title_block=True`**，预期分值跃升至 **`~0.85~0.90`**，预期可自动确认（**`3/3`** 预期），且单页耗时压缩约 60%+ | L4 旋转感知四角定位 + 局部 300 DPI 旋正 OCR + 红章抑制 |
| **`Drawing1` 无框 3 图 (`3` 框) & Golden 单图 (`3` 份)** | 顶层漏提匿名块 `A$C551A31D4` 内 **23×2 个 MTEXT + 74 个 DIMENSION**；原图 `0.82` 被 `not is_frameless` 硬拦，Golden 单图跌至 **`0.64`** -> **0/3 自动确认** | 递归展开嵌套块补全 **100% 块内文字**；2D 矢量格网在无框独立图中自定位标题栏并确认网格完整度；`XL-DJ2319-02/03` & `DJ2319-01` 预期从 `0.64~0.82` 升至 **`~0.88~0.92` 并实现高可信自动确认（`3/3` 预期）** | L1 递归块变换 + L3 自定位格网 + L5 分级无框门禁 |

### 3.2 总体 KPI 变化汇总（基于 38 张原始图幅 & 37 份独立标准图）

| 核心评估维度 | 当前实测基线 | 升级后预期目标 | 达成条件说明 |
| :--- | :---: | :---: | :--- |
| **图幅全量拆分命中率** | **38 / 38 (100%)** | **38 / 38 (100%)** | 保持并发扩展对无框 `DXF` 与含 `PaperSpace` 共存图纸的一致性 |
| **精确图号候选第一顺位命中（含可填编号 35 框）** | **35 / 35 (100%)** | **35 / 35 (100%)** | 进一步消除 `CN2337-01型材`、EN-DASH、空格等变体下的截断脆弱性 |
| **无图号半结构图幅线索提取 (`DJ2332` x 3)** | **0 / 3 (0 候选, `missing_no`)** | **3 / 3 提取 `DJ2332` + 零件名 + 实测尺寸** | 严禁瞎猜 `-01/-02/-03`，转为待审结构化线索精准对接台账尺寸库 |
| **全自动确定性确认数量（原始 38 张）** | **27 / 38 (71.1%)** | **预期 33 / 38 (86.8%)**<br>*(其余 5 张：`CN2337-09` x2 为合法重名安全拦截、`DJ2332` x3 为确无图号语义线索)* | 由 `DK2406` (+3) 与 `Drawing1` (+3) 解锁贡献 **+6 张合法清晰图幅** |
| **全自动确定性确认数量（Golden 37 份）** | **28 / 37 (75.7%)** | **预期 34 / 37 (91.9%)**<br>*(其余 3 份为确无内部编号的 `DJ2332` x3)* | 同上，独立单图无框与扫描 PDF 均恢复标题栏格网身份 |
| **CAD 块内文本 & 对齐点覆盖完整性** | **缺 `INSERT` 递归、漏 `DIMENSION`、21 个 `align_point` 偏移** | **100% 递归块展开 + 精确 `align_point` + 尺寸分池** | 不再出现全块封标题栏 0 字符提取风险 |
| **Case D / 材质抽取准确度 (`DJ2015` x 14)** | Case D `0 / 14`；双材质冲突未报 | 2D 网格邻接 `14 / 14`；材质冲突 `100%` 显式告警 | 由句柄顺序迁移为几何格网空间关系 |
| **GUI 工作台标题栏可视可读性** | **全白无文字（仅见空框）** | **完整清晰渲染全部文字与标注 + 真实缩略图** | `ReviewPage` 真正可用作人机高效复核工作台 |

---

## 四、分阶段沙箱实施与回归验证计划（建议路线图）

为保证核心拆分引擎稳定不回退，建议按 **4 个渐进 Milestone** 在 `sandbox/` 与测试集独立验证通过后合入：

1. **Milestone 1：低风险基础排雷（即刻止血，Zero Architecture Risk）**
   - 修复 `STRICT_DRAWING_NO_RE` Unicode `\b` 陷阱、补全 EN DASH (`–`) 与连字符空格收缩、启用 Track B 混合线索解析 (`DJ2332`)；
   - 修复 `TEXT` `align_point` 读取与 `render_dxf_preview` 中文/ASCII 矢量文字渲染（解决工作台白板）；
   - *验收标准*：单元测试覆盖 `18+` 正则变体 100% 通过；`DJ2332` 3 张不再 0 提取；GUI 工作台清晰显示图号文字。
2. **Milestone 2：CAD 深层结构与 2D 矢量格网重建**
   - 实现 `INSERT`（含嵌套块与动态块匿名实例）4x4 仿射变换递归文本提取、`ATTDEF` 兜底、`DIMENSION`/`MULTILEADER` 尺寸分池与图层可见性标记；
   - 上线 2D 矢量格网自定位标题栏与空间邻近双向配对（废除句柄顺序 Case D），同步上线冲突感知多材质抽取；
   - 对齐 `DwgSplitter` 与 `DxfSplitter` 无框聚类及 `PaperSpace/ModelSpace` 共存判定，细化 `is_frameless` 分级门禁。
   - *验收标准*：`Drawing1` 匿名块 46 个块内 `MTEXT` 完整提取，`DJ2015` 14 张图邻格配对率 14/14，`JA-DJ1902A` 材质冲突检出率 100%。
3. **Milestone 3：PDF 旋转感知四角标题栏裁切与红章抑制 OCR**
   - 上线低分缩略图四角线密度网格探测 + `280~300 DPI` 局部裁剪 4 方向旋转自适应 + 红章抑制增强 + 图像质检指标；
   - *验收标准*：`DK2406` 3 页局部定位命中真实左下标题栏（`in_title_block=True`），手写与印章邻接区域误读降低，整页处理平均耗时低于现网 `50%`。
4. **Milestone 4：融合权重精细校准、重复副本对比与 DeepSeek 裁决闭环**
   - 完善 DeepSeek 冲突/半结构疑难提示词与 `conflict` 状态解除闭环（严守候选白名单零编造 + 成本护栏）；
   - 完善 `finalize_and_export_batch` 同号单元指纹差异对比呈现；
   - 全量重跑第三轮基准回归测试（38 原始图幅 + 37 基准图纸 + Golden 对比验收）。

---

## 五、只读暂停门禁（等待用户决策）

本轮 **图号识别引擎深度技术审计（5 份报告）** 已全部完成，且严格履行**零代码改动、零台账写入、零原始与基准数据修改**的只读安全承诺。  
请您审阅全部审计发现与以上五层升级方案后，明确指示下一步操作：
- 若批准实施：可授权**优先在沙箱分支/测试环境下开始实施 Milestone 1–3（可先落地离线规则+解析+OCR，暂不依赖付费 API）**，每阶段交付真实实测回归数据后再决定正式启用与后续 Excel 台账补齐。
