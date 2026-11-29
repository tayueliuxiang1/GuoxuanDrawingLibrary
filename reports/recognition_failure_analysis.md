# 国轩图库管理系统 — 真实失败案例与机制根因深度分析报告

> **核心结论直答（为什么肉眼清晰可见的图号，系统却“看不见”或“无法确认”？）**  
> 本轮基于 **4 个原始生产文件（38 张实图幅）+ 37 份独立基准图纸** 及界面实机运行样本 (`sandbox/runs/task_09b20dea3fdb`) 的逐图只读追踪证明：问题并非单一故障，而是由 **4 类真实阻断链** 共同导致：
> 1. **彻底漏识别（0 候选，`candidates=[]`）**：如 `CN2337型材图.dwg` 中的 **`DJ2332` 系列 3 张图**（图面标题栏清晰写有 **`DJ2332前横梁型材` / `DJ2332后侧吊耳左型材` / `DJ2332后侧吊耳右型材`**，右侧 `图 号` 格保留模板占位符）。[`extract_texts_from_layout`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L358-L412) 已 100% 提取该文字，但因 Python 3 Unicode `\b` 视汉字为 `\w` 以及 `LABELED_DRAWING_NO_RE` (`^...$`) 拒绝中文，连项目编号 **`DJ2332`** 都在正则阶段被直接杀死，导致候选列表为空 (`confirmed=""`, `confidence=0.0`)。同原理还导致“编号+中文”如 **`CN2337-01型材`** 被截断丢号为 `CN2337`，**`国轩-01`** 全盲。
> 2. **已识出真图号但被架构误杀，拒绝确认（`confirmed_drawing_no=""`，界面显示 `(待确认)`）**（共 **8/38 张**，覆盖 3 组真实样本）：
>    - **`DK2406` 扫描 PDF（3/38）**：页面自带 `rotation=270`，真实标题栏横卧于页面**左下侧**；[`detect_pdf_raster_frames`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_parser.py#L181-L203) 预设右下角 ROI 完全打空（只抓到 `40±0.3` / `其余` / `3` / `2`），触发整页 180 DPI 兜底 OCR 时被强制标为 **`in_title_block=False`**（[`_ocr_region`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L390)），分数从 `0.72` 被扣至 **`0.58 < 0.80`** 而永久卡在 `pending_review`。
>    - **`Drawing1.dwg`（3/38）**：`DJ2319-01`、`XL-DJ2319-02`、`XL-DJ2319-03` 均在标题栏内以 `0.82` 高分精确命中，却被 [`resolve_drawing_identity`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L471) 一刀切条件 `and not is_frameless` 硬性禁止确认；独立拆出单图再检时因无封闭外框且失去 `roi`，置信度进一步跌至 **`0.64`**。
>    - **`CN2337-09`（2/38）**：母图主排布区与新增区各有一份图号同为 `CN2337-09` 的图幅（[`拆分清单.csv`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/golden_dataset/%E6%8B%86%E5%88%86%E7%BB%93%E6%9E%9C/%E6%8B%86%E5%88%86%E6%B8%85%E5%8D%95.csv#L4) 已说明前者系人工待删副本），[`finalize_and_export_batch`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/split_exporter.py#L56-L63) 无区分将两张均从 `auto_confirmed` 降级并清空 `confirmed_drawing_no=""`。
> 3. **“表象成功、内核失灵”的脆弱路径**：[`DJ2015型材（奇瑞）.dwg`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/original_dataset/DJ2015%E5%9E%8B%E6%9D%90%EF%BC%88%E5%A5%87%E7%91%9E%EF%BC%89.dwg) 全部 **14/14 张图** 的标签相邻规则（Case D）因 DXF 句柄顺序错位而 **100% 失败**（`图 纸 编 号 名 称` 下一项是 `'米重'` 而非图号），全靠 Case C 正则侥幸兜底；且 14 张图 `extracted_title` **全部为空**，其中 `-04/-05/-06` 每张含 **7 个 `halign=4` 居中文字**出现约 **`14mm` 坐标失真**。
> 4. **GUI 审核工作台“无字白板”放大故障感知**：[`render_dxf_preview`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L478-L507) 的 `_draw_entity_list` **完全跳过 `TEXT` / `MTEXT` / `ATTRIB` / `DIMENSION` 渲染**！用户实机运行 [`task_09b20dea3fdb`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/runs/task_09b20dea3fdb/recognition_results.json) 打开工作台时，右侧全部图纸缩略图与画布内的标题栏表格**肉眼可见一片空白**，客观加剧了“软件既没认出来、画布上也看不见图号”的极差体验。

---

## 一、全量 38 张原始图幅逐图诊断表（4 个真实源文件）

> 说明：以下每一行均基于 `DrawingSplitPipeline` 真实输出（[`real_drawings_recognition.json`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/real_drawings_recognition.json) / [`recognition_results.json`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/r3_baseline/pipeline_sandbox/runs/task_7f1a56749c93/recognition_results.json)）与 DXF/PDF 底层实体逐帧探针实测数据整理。

### 1.1 来源 1：[`CN2337型材图.dwg`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/original_dataset/CN2337%E5%9E%8B%E6%9D%90%E5%9B%BE.dwg)（ModelSpace 共 18 个封闭图框 + 2 个空白布局被过滤）

| # | 位置 (`split_location`) | 人工确认/标准图号 | CAD 是否提取到文字 | 是否提取到图号文字 | 是否被正则识别 | 是否被过滤 | 是否进入候选 | 最终结果 (`confirmed` / `top` / `conf`) | 失败/隐患函数与精确原因 |
| :-: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- | :--- |
| 1 | `Frame1 [1754,-231,2249,119]` | `CN2337-03` | 是（55 条） | 是 (`CN2337-03`) | 是 (Case C) | 否 | 是 | `CN2337-03` / `CN2337-03` (`0.82`) | 通过；但模板右下 `DXFOUT` 不渲染预览文字导致 GUI 空白 |
| 2 | `Frame2 [3011,-46,3209,94]` | `CN2333-01` | 是（39 条） | 是 (`CN2333-01`) | 是 (Case C) | 否 | 是 | `CN2333-01` / `CN2333-01` (`0.82`) | 通过（同文件跨项目前缀图幅） |
| 3 | **`Frame3 [4583,-428,5177,-8]`** | **`DJ2332-02` / `DJ2332后侧吊耳左型材`** | **是（39 条）** | **部分有**（标题栏左格有 `DJ2332后侧吊耳左型材`，右格仍是占位词 `图 号`） | **否**（`DJ2332` 被 `\b` 与 `^...$` 杀死） | **未过正则，0 提取** | **否 (`[]`)** | **`""` / `""` (`0.0`, `missing_no`)** | **`STRICT_DRAWING_NO_RE` (`\b`) 与汉字 `\w` 冲突 + `LABELED_DRAWING_NO_RE` (`^...$`) 拒绝中文 + 图号格未填** |
| 4 | **`Frame4 [5525,-458,6119,-38]`** | **`DJ2332-03` / `DJ2332后侧吊耳右型材`** | **是（39 条）** | **部分有**（左格 `DJ2332后侧吊耳右型材`，右格占位词 `图 号`） | **否** | **未过正则** | **否 (`[]`)** | **`""` / `""` (`0.0`, `missing_no`)** | 同上（外库 Row 299 经尺寸 `108.5×121.2` 匹配 `DJ2332-03`） |
| 5 | `Frame5 [1132,-231,1396,-45]` | `CN2337-01` | 是（39 条） | 是 (`CN2337-01`) | 是 (Case C) | 否 | 是 | `CN2337-01` / `CN2337-01` (`0.82`) | 通过 |
| 6 | `Frame6 [1429,-231,1693,-45]` | `CN2337-02` | 是（39 条） | 是 (`CN2337-02`) | 是 (Case C) | 否 | 是 | `CN2337-02` / `CN2337-02` (`0.82`) | 通过 |
| 7 | `Frame7 [2294,-231,2558,-45]` | `CN2337-04` | 是（40 条） | 是 (`CN2337-04`) | 是 (Case C) | 否 | 是 | `CN2337-04` / `CN2337-04` (`0.82`) | 通过 |
| 8 | **`Frame8 [4263,-300,4560,-90]`** | **`DJ2332-01` / `DJ2332前横梁型材`** | **是（39 条）** | **部分有**（左格 `DJ2332前横梁型材`，右格占位词 `图 号`） | **否** | **未过正则** | **否 (`[]`)** | **`""` / `""` (`0.0`, `missing_no`)** | 同 Frame3/4；[`extract_candidates_from_text_items`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L243-L292) 未提取 `DJ2332` |
| 9 | `Frame9 [2582,-231,2780,-91]` | `CN2337-05` | 是（39 条） | 是 (`CN2337-05`) | 是 (Case C) | 否 | 是 | `CN2337-05` / `CN2337-05` (`0.82`) | 通过 |
| 10 | `Frame10 [2799,-231,2997,-91]` | `CN2337-06` | 是（39 条） | 是 (`CN2337-06`) | 是 (Case C) | 否 | 是 | `CN2337-06` / `CN2337-06` (`0.82`) | 通过 |
| 11 | `Frame11 [3016,-231,3214,-91]` | `CN2337-07` | 是（39 条） | 是 (`CN2337-07`) | 是 (Case C) | 否 | 是 | `CN2337-07` / `CN2337-07` (`0.82`) | 通过 |
| 12 | `Frame12 [3232,-231,3331,-161]` | `CN2337-08` | 是（39 条） | 是 (`CN2337-08`) | 是 (Case C) | 否 | 是 | `CN2337-08` / `CN2337-08` (`0.82`) | 通过 |
| 13 | **`Frame13 [3345,-231,3444,-161]`** | `CN2337-09`（待删副本） | 是（39 条） | 是 (`CN2337-09`) | 是 (Case C) | 否 | 是 | **`""` / `CN2337-09` (`0.82`, `duplicate_no`)** | [`finalize_and_export_batch`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/split_exporter.py#L56-L63) 批次查重将重复号双端降级 |
| 14 | `Frame14 [3460,-231,3559,-161]` | `CN2337-10` | 是（39 条） | 是 (`CN2337-10`) | 是 (Case C) | 否 | 是 | `CN2337-10` / `CN2337-10` (`0.82`) | 通过 |
| 15 | `Frame15 [3565,-231,3664,-161]` | `CN2337-11` | 是（39 条） | 是 (`CN2337-11`) | 是 (Case C) | 否 | 是 | `CN2337-11` / `CN2337-11` (`0.82`) | 通过 |
| 16 | `Frame16 [3032,-490,3230,-350]` | `CN2337-12` | 是（39 条） | 是 (`CN2337-12`) | 是 (Case C) | 否 | 是 | `CN2337-12` / `CN2337-12` (`0.82`) | 通过 |
| 17 | `Frame17 [3270,-490,3468,-350]` | `CN2337-13` | 是（39 条） | 是 (`CN2337-13`) | 是 (Case C) | 否 | 是 | `CN2337-13` / `CN2337-13` (`0.82`) | 通过 |
| 18 | **`Frame18 [3537,-460,3636,-390]`** | `CN2337-09`（保留版） | 是（39 条） | 是 (`CN2337-09`) | 是 (Case C) | 否 | 是 | **`""` / `CN2337-09` (`0.82`, `duplicate_no`)** | 同 Frame13；即使与 Frame13 同图号且一为主排布、一为新增区，系统不区分实体特征与主副版本直接全部标待审 |

> **视觉实证**：对照 `CN2337-01`（`cn2337_01_titleblock.png`）与 `DJ2332前横梁型材`（`dj2332_front_titleblock.png`）的带文字高清投影可见：`CN2337` 系列与 `DJ2332` 系列共用完全相同的标题栏框格模板；`CN2337-01` 右上宽格填写 `CN2337-01`、左上格填 `前边框型材`；而 3 张 `DJ2332` 图则在左上格填入 **`DJ2332前横梁型材` / `DJ2332后侧吊耳左型材` / `DJ2332后侧吊耳右型材`**，右上格原封不动留着模板文字 **`图       号`**！而在 GUI 实际界面（如 [`u_98daa3b278.png`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/runs/task_09b20dea3fdb/_staging/thumbnails/u_98daa3b278.png) 和 [`u_7a77c34763.png`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/runs/task_09b20dea3fdb/_staging/thumbnails/u_7a77c34763.png)）中，由于 `render_dxf_preview` 不绘制任何文字，连表格里的所有文字视觉上也全部消失。

### 1.2 来源 2：[`DJ2015型材（奇瑞）.dwg`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/original_dataset/DJ2015%E5%9E%8B%E6%9D%90%EF%BC%88%E5%A5%87%E7%91%9E%EF%BC%89.dwg)（ModelSpace 共 14 个图框 + 2 个空白布局被过滤）

| # | 位置 (`split_location`) | 人工标准图号 | CAD 提取文字数 | 是否提图号文字 | Case D / Case C 状态 | 是否被过滤 | 最终结果 (`confirmed` / `top` / `conf`) | 隐藏缺陷与具体函数定位 |
| :-: | :--- | :--- | :---: | :---: | :--- | :---: | :--- | :--- |
| 19 | `Frame1 [8774,2002,9019,2349]` | `XL-DJ2015-02` | 81 | 是 | **Case D 失效**(`'米重'` 错邻)，Case C 兜底 | 否 | `XL-DJ2015-02` (`0.82`, `title=""`) | Case D (`L273-292`) 句柄相邻错取 `'米重'`；标题栏为合并单元格`图 纸 编 号 名 称`故 `drawing_title=""` |
| 20 | `Frame2 [9043,2002,9287,2349]` | `XL-DJ2015-03` | 81 | 是 | **Case D 失效**，Case C 兜底 | 否 | `XL-DJ2015-03` (`0.82`, `title=""`) | 同上 |
| 21 | `Frame3 [8537,2044,8749,2346]` | `XL-DJ2015-01` | 81 | 是 | **Case D 失效**(`idx=27->28:'米重'`) | 否 | `XL-DJ2015-01` (`0.82`, `title=""`) | 同上；外加 [`detect_frames_in_layout`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L261) ROI 虚框向上直插公差表，未真正框准标题栏 |
| 22 | `Frame4 [9311,1996,9779,2327]` | `XL-DJ2015-04` | 88 | 是 | **Case D 失效**，Case C 兜底 | 否 | `XL-DJ2015-04` (`0.82`, `title=""`) | **并发实体坐标 BUG**：含 **7 个 `halign=4` TEXT** 的 `insert` 与真 `align_point` 相差约 `14.3mm`（[`cad_parser.py#L366`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L366)） |
| 23 | `Frame5 [9814,1995,10282,2325]` | `XL-DJ2015-05` | 88 | 是 | **Case D 失效**，Case C 兜底 | 否 | `XL-DJ2015-05` (`0.82`, `title=""`) | 同上，含 7 个 `halign=4` 对齐点错位实体 |
| 24 | `Frame6 [10308,1995,10775,2325]` | `XL-DJ2015-06` | 88 | 是 | **Case D 失效**，Case C 兜底 | 否 | `XL-DJ2015-06` (`0.82`, `title=""`) | 同上，含 7 个 `halign=4` 对齐点错位实体 |
| 25 | `Frame7 [12002,1995,12215,2297]` | `JA-DJ1902A-12` | 81 | 是 | **Case D 失效**(`idx=27->28:'米重'`) | 否 | `JA-DJ1902A-12` (`0.82`, `title=""`, `mat=6063-T6`) | **同图材质双版本**：技术要求写 `6063-T5`、右下材料格写 `6063-T6`（与外库 Row65 `6063-T5` 差异） |
| 26 | `Frame8 [12252,1994,12464,2296]` | `JA-DJ1902A-13` | 81 | 是 | **Case D 失效**，Case C 兜底 | 否 | `JA-DJ1902A-13` (`0.82`, `title=""`, `mat=6063-T6`) | 同上（与外库 Row66 `6063-T5` 差异） |
| 27 | `Frame9 [10801,1993,11014,2295]` | `XL-DJ2015-07` | 81 | 是 | **Case D 失效**，Case C 兜底 | 否 | `XL-DJ2015-07` (`0.82`, `title=""`) | 同 Frame1 |
| 28 | `Frame10 [11042,1993,11254,2295]` | `XL-DJ2015-08` | 81 | 是 | **Case D 失效**，Case C 兜底 | 否 | `XL-DJ2015-08` (`0.82`, `title=""`) | 同 Frame1 |
| 29 | `Frame11 [11270,1993,11483,2295]` | `XL-DJ2015-10` | 81 | 是 | **Case D 失效**，Case C 兜底 | 否 | `XL-DJ2015-10` (`0.82`, `title=""`) | 同 Frame1 |
| 30 | `Frame12 [11504,1993,11717,2295]` | `XL-DJ2015-11` | 81 | 是 | **Case D 失效**，Case C 兜底 | 否 | `XL-DJ2015-11` (`0.82`, `title=""`) | 同 Frame1 |
| 31 | `Frame13 [11745,1993,11957,2295]` | `XL-DJ2015-12` | 81 | 是 | **Case D 失效**，Case C 兜底 | 否 | `XL-DJ2015-12` (`0.82`, `title=""`) | 同 Frame1 |
| 32 | `Frame14 [12504,1993,12717,2295]` | `XL-DJ2015-09` | 81 | 是 | **Case D 失效**，Case C 兜底 | 否 | `XL-DJ2015-09` (`0.82`, `title=""`) | 同 Frame1 |

### 1.3 来源 3：[`DK2406其他型材会签图纸.pdf`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/original_dataset/DK2406%E5%85%B6%E4%BB%96%E5%9E%8B%E6%9D%90%E4%BC%9A%E7%AD%BE%E5%9B%BE%E7%BA%B8.pdf)（全 3 页纯图像扫描会签 PDF）

| # | 页码与空间特征 | 人工标准图号 | 是否提取文字(OCR) | 是否提图号文字 | 正则识别情况 | 是否过滤 | 进入候选列表 | 最终结果 (`confirmed` / `top` / `conf`) | 失败函数与精确原因 |
| :-: | :--- | :--- | :---: | :---: | :--- | :---: | :---: | :--- | :--- |
| 33 | `PDF:P1` (`rect=[0,0,595.2,841.7]`, `rotation=270`) | `DK2406-01` | ROI 仅 23 行（全数字/公差）<br>全页 180 DPI 123 行 | ROI **否**；全页兜底 **是** (`conf=0.9999`) | 是（`DK2406-01`, `DK2406`） | `DK2406` 被前瞻前缀降权到 `0.38` | 是 (`0.58`, `0.38`) | **`""` / `DK2406-01` (`0.58`, `pending_review`, `low_confidence`)** | [`_merge_pdf_rects`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_parser.py#L119) 硬编码右下 ROI `[322.8,602.4,580.4,831.3]` 错过左下竖排标题栏 -> [`_ocr_region`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L369-L394) 全页兜底标 `in_title_block=False` -> [`drawing_identity.py`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L256) 扣 `-0.14` 得 `0.58 < 0.80` |
| 34 | `PDF:P2` (`rect=[0,0,595.2,841.7]`, `rotation=270`) | `DK2406-03` | ROI 仅 2 行 (`其余`, `3`)<br>全页 180 DPI 92 行 | ROI **否**；全页 **是** (`conf=0.9999`) | 是（`DK2406-03`, `DK2406`） | `DK2406` 降权 `0.38` | 是 (`0.58`, `0.38`) | **`""` / `DK2406-03` (`0.58`, `pending_review`, `low_confidence`)** | 同 P1；另发现 P2 红章下方手写日期 `2024.8.8` 在 180 DPI 未旋正下被误识为 `2029.8.8` |
| 35 | `PDF:P3` (`rect=[0,0,595.2,841.7]`, `rotation=270`) | `DK2406-02` | ROI 仅 3 行 (`其余`, `3`, `2`)<br>全页 180 DPI 100 行 | ROI **否**；全页 **是** (`conf=0.9999`) | 是（`DK2406-02`, `DK2406`） | `DK2406` 降权 `0.38` | 是 (`0.58`, `0.38`) | **`""` / `DK2406-02` (`0.58`, `pending_review`, `low_confidence`)** | 同 P1 |

### 1.4 来源 4：[`Drawing1.dwg`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/original_dataset/Drawing1.dwg)（ModelSpace 无封闭外图框，空间聚类 3 簇 + 2 个空白布局被过滤）

| # | 聚类位置 & 实体数 | 人工标准图号 | CAD 提取文字数(漏提数) | 是否提图号文字 | 正则识别 | 是否过滤 | 进入候选 | 原图拆分结果 / **Golden 独立文件再检结果** | 失败函数与精确原因 |
| :-: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- | :--- |
| 36 | `Cluster1 [2035,1727,2596,2067]` (302 句柄) | `XL-DJ2319-02` | **顶层 26 条<br>(漏提块内 23 MTEXT + 35 DIM)** | 是 | 是 (Case C) | 否 | 是 | 原图：**`""` / `XL-DJ2319-02` (`0.82`, `frameless`)**<br>Golden 单图：**`""` / `0.64` (`frameless`, `low_confidence`)** | 1) [`resolve_drawing_identity`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L471) `not is_frameless` 无条件拦截确认；<br>2) 单图无外框时无 `roi` 导致降级为 `cad_text` (`0.78-0.14=0.64`)；<br>3) 匿名块 `A$C551A31D4` 内部 23 个 MTEXT 完全不可见 |
| 37 | `Cluster2 [2742,1753,3024,1961]` (260 句柄) | `XL-DJ2319-03` | **顶层 28 条<br>(漏提块内 23 MTEXT + 21 DIM)** | 是 | 是 (Case C) | 否 | 是 | 原图：**`""` / `0.82` (`frameless`)**<br>Golden 单图：**`""` / `0.64`** | 同上 |
| 38 | `Cluster3 [1678,1729,1961,1937]` (250 句柄) | `DJ2319-01` | **顶层 51 条<br>(漏提块内 23 MTEXT + 18 DIM)** | 是 | 是 (Case C) | 否 | 是 | 原图：**`""` / `0.82` (`frameless`)**<br>Golden 单图：**`""` / `0.64`** | 同上（Cluster3 实为未建块直接炸开的公差表，但 Cluster1/2 完整包在一个匿名块中） |

---

## 二、CAD 图号提取机制 12 项专项深度审计

以下严格按照 **（1）实体根本没有被提取 vs（2）实体提取了但解析失败 vs（3）文字成功提取但被规则过滤** 三类定性分类：

| 审计项目 | 现状判定 | 真实分类 | 代码依据与真实图纸实证数据 |
| :--- | :---: | :---: | :--- |
| **1. 是否遍历 ModelSpace 全部实体？** | 遍历顶层实体，但只取 3 种文字类型 | **部分(1)实体未提取** | [`cad_parser.py#L361-L411`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L361-L411) 遍历 `for ent in layout`，但仅保留 `TEXT`、`MTEXT`、`INSERT.attribs`；所有标注、引线、公差框与非属性块全部跳过。 |
| **2. 是否遍历所有 PaperSpace Layout？** | `DwgSplitter`/`DxfSplitter` 互斥跳过 | **逻辑互斥漏洞** | [`dwg_splitter.py#L147-L190`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L147-L190) 一旦存在**任何**非空 PaperSpace Layout（哪怕只是注释），会**提前 `return` 完全跳过 ModelSpace 多图框拆分**！仅当 Layout 文字为空时才兜底读取全量 ModelSpace 文字（不切框）。 |
| **3. 是否读取 BLOCK 内部的文字实体？** | **完全不读取**（除 `ATTRIB` 外） | **(1) 实体根本没有被提取** | 仅读 `ent.attribs`。`Drawing1.dwg` 中 **`XL-DJ2319-02` 与 `XL-DJ2319-03` 各自有 23 个 `MTEXT` 位于匿名块 `A$C551A31D4` 内部**，当前提取器数量为 **0**（若将来来料把标题栏整体做成无属性图块 `BLOCK`，整图将提取 0 字符！）。 |
| **4. 是否递归读取嵌套 BLOCK？** | **完全不递归** | **(1) 实体根本没有被提取** | 仅见 [`render_dxf_preview`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L499-L503) 会递归进入 `doc.blocks.get(ent.dxf.name)` 画几何线，而文字提取函数 [`extract_texts_from_layout`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L394-L411) 一行未写 `doc.blocks` 递归！ |
| **5. 是否读取 ATTRIB 和 ATTDEF？** | 仅读 `ATTRIB`，**完全漏读 `ATTDEF`** | **(1) 实体根本没有被提取 (`ATTDEF`)** | `INSERT` 只读取依附于块参照实例的 `attrib`；若图框未创建成实例或块内使用预设默认 `ATTDEF` 文字占位，则 100% 漏失。 |
| **6. 是否处理 TEXT/MTEXT/MULTILEADER？** | 读顶层 `TEXT`/`MTEXT`，**完全忽略 `DIMENSION`/`LEADER`/`MULTILEADER`/`TOLERANCE`** | **(1) 实体未提取 + (2) 局部格式解析缺陷** | 1) `CN2337-03` 含 `17 DIMENSION + 4 MULTILEADER`，`Drawing1` 三图含 `18~35 DIMENSION`，均未提取；<br>2) `MTEXT.plain_text()` 已剥除 `\A1;` 等格式码，但若内部含特殊堆叠/多行 `\P` 换行断词，Case B/C 可能断裂；<br>3) `MULTILEADER` 根本未实现解析。 |
| **7. 是否处理动态块？** | 部分间接受益于 `AcCoreConsole DXFOUT` | **匿名实例化依赖块提取** | AutoCAD 2027 导出 R2018 DXF 时会将动态块派生出 `*Uxxx` 匿名块实体；正因系统完全不遍历普通匿名块内部文字（第 3/4 项），动态块内部非属性文字**同样 0 提取**。 |
| **8. 是否处理 XREF 外部参照？** | **仅诊断存在性，完全不提取内部文字** | **(1) 实体根本没有被提取** | [`inspect_and_export_dxf`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/autocad_bridge.py#L169-L170) 只向 `diag.xrefs` 写入名称与路径检查，未绑定、未打开任何外部参照 DWG 提取图框或标题栏文字（本批 4 个文件 `xrefs=[]`，但外协常将标准图框设为 XREF）。 |
| **9. 是否处理代理实体？** | **未专门处理** | **(1) 实体根本没有被提取** | AutoCAD 未安装对应 ObjectARX 插件导出 DXF 后，代理对象可能退化为 `ACAD_PROXY_ENTITY` 或匿名块，[`extract_texts_from_layout`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L361-L412) 直接跳过 `ACAD_PROXY_ENTITY`。 |
| **10. 图层关闭/冻结/不可见文字如何处理？** | **不做图层过滤（全部提取）** | **不漏但可能误吸隐藏草稿** | 当前既不检查 `layer.is_off()`/`is_frozen()`，也不检查 `ent.dxf.invisible`；因此不会因图层关闭漏掉图号，但若图纸藏有冻结作废文字，可能直接误判作废图。 |
| **11. 图号位于图框外侧或预设 ROI 外侧是否遗漏？** | 会严重降权或裁切丢失 | **(2) 切片丢失 / (3) 扣分被拦** | 1) 多图框 `_entity_handles_in_frame` 严格按中心点落入 `fbox±3.0` 筛选，真位于外图框外部的注释图号会被**物理切除**；<br>2) 若位于图框内但不在预设 `roi`（如右侧标题栏偏高/左侧表），[`dwg_splitter.py#L363`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/dwg_splitter.py#L363) 判 `in_title=False`，触发 [`drawing_identity.py#L256`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L256) **`-0.14` 扣分降至 `0.64`** 被门禁拦截！ |
| **12. 实体坐标、对齐点 (`align_point`)、旋转、比例影响？** | **存在真实活跃坐标 BUG** | **(2) 实体已提取但坐标解析错误** | **严重实测 BUG**：[`cad_parser.py#L366`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L366) 对 `TEXT` 无条件读取 `pt = ent.dxf.insert`。按 DXF 规范，当 `halign!=0`（居中/右对齐等）或 `valign!=0` 时，真实定位点在 **`ent.dxf.align_point`**，`insert` 经常为 `(0,0)` 或偏移点！实测 `XL-DJ2015-04/05/06` 每张图有 **7 个 `halign=4` TEXT 实体 `insert` 与 `align_point` 相差约 `14.3mm`**（如 `旧底图总号` `insert=[9317.1, 2079.26]` vs `align=[9331.15, 2082.01]`）。一旦标题栏居中图号未填组码 10 (`(0,0)`), 切片阶段 `scoped_texts` 会**直接将其从图框中丢弃**！此外斜体/竖排旋转文字在 `in_title` 仅测一点而忽略外包盒整体落区。 |

---

## 三、PDF / 扫描件 OCR 专项 10 项深度审计

以真实文件 [`DK2406其他型材会签图纸.pdf`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/original_dataset/DK2406%E5%85%B6%E4%BB%96%E5%9E%8B%E6%9D%90%E4%BC%9A%E7%AD%BE%E5%9B%BE%E7%BA%B8.pdf)（共 3 页）的逐页实测与渲染对比图（`dk2406_p1/p2/p3_roi_vs_actual.png`）为证：

| 审计项目 | 代码路径与实测发现 |
| :--- | :--- |
| **1. 当前使用 OCR 引擎** | 离线 [`LocalOcrEngine`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/ocr_engine.py#L20-L70)，底层封装 `rapidocr_onnxruntime.RapidOCR`（PaddleOCR ONNX 权重，线程安全懒加载单例 `_shared_ocr`）。 |
| **2. 图像 DPI 与清晰度配置** | 1) 轮廓检测首渲 `180 DPI` ([`pdf_splitter.py#L137`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L137))；2) 局部标题栏 ROI OCR 固定 `240 DPI` ([L342](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L342))；3) 兜底全页 OCR 固定 `180 DPI` ([L375](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L375))；4) 仅当图像 `width<900 or height<400` 才做 2x 双倍 LANCZOS 放大 ([`ocr_engine.py#L48-L50`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/ocr_engine.py#L48-L50))——**A3/A4 全页在 180 DPI 下尺寸约 `1488×2104`（不满足触发条件），小字号完全得不到超分增强**。 |
| **3. 页面旋转角度与真实标题栏定位错误** | `DK2406` P1/P2/P3 元数据均有 **`page.rotation = 270`**，`page.rect = [0.0, 0.0, 595.2, 841.68]`（视觉上图纸是横向宽幅图横转成竖排放置）。[`_merge_pdf_rects`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_parser.py#L119) 不检测页面旋转、不检索表格线密度，死锁右下角 `[322.8, 602.4, 580.4, 831.3]`。视觉核验证明：**蓝色预设 ROI 框全部套在了空白轮廓角与尺寸 `40±0.3`/`其余 3.2` 上，100% 错过位于左下侧竖排的真实标题栏（`DK2406-01/03/02`）！** |
| **4. 是否做多方向（0/90/180/270°）旋转自适应？** | **否**。实测 200 DPI 四方向全页扫描发现：虽然 RapidOCR 检测框具备一定方向鲁棒性，但在正确横正方向 **`rot=90`** 时置信度更高（P1/P3 `DK2406` 达 `1.0000`/`0.9999`，P2 手写签注 `2024.8.8` 为 `0.9286`），而在未旋正 `rot=0/180` 180 DPI 下 P2 手写时间出现误识别为 **`2029.8.8 (0.9618)`**！且不先纠偏裁准标题栏，导致根本走不到高 DPI 精裁通道。 |
| **5. 倾斜 / 透视 / 二值化 / 去噪 / 对比度增强** | **全部未实现**。[`recognize_image`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/ocr_engine.py#L40-L54) 仅做 `.convert("RGB")` 直接喂入推理，无透视纠偏、无锐化、无自适应阈值或 CLAHE 对比度增强。 |
| **6. 红色印章与手写签名干扰** | **未做红章滤除**。`DK2406` 三页左下标题栏正上方紧邻 **红色圆形技术部印章（“安徽国轩象铝科技有限公司 技术部”）与黑色手写签名/日期**。当前 P1/P3 因印章略偏右侧，全页 OCR 侥幸保留了 `DK2406-01/02/03 (0.9999)`，但周边出现 `&e (0.6428)`、`★ (0.9780)`、`B安徽国轩象铝科技 (0.9416)` 等印章碎片噪声；一旦后续印章稍下移盖住图号单元格，缺少红色通道分离（Red-channel suppression）将导致图号断字失真。 |
| **7. 表格线与极细字体切割影响** | `240 DPI` 仅作用于打偏的假 ROI。全页回退仅 `180 DPI` 时，字符易与紧贴边框线粘连（实测 P1 将 `GB/T 14846-2014` 与 `外周长` 粘连成单行，将 `产品级别 超高精级 截面积` 粘连为一行）。 |
| **8. 局部 ROI 失效连锁灾难** | ROI 本应承担两项关键使命：① 裁小图保证高清晰度和高速（~1s）；② 给入框文字赋予“标题栏身份”避免 `-0.14` 扣分。因 [`_ocr_region`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L369-L390) 硬编码假 ROI 失败后将兜底 OCR **一律强设 `in_title_block=False`**，导致三份清晰的 `DK2406-01/02/03` 全部停留在 `0.58`，无法自动确认。 |
| **9. 性能耗时实测** | 200 DPI 全页识别耗时实测为 **`6.32s ~ 10.52s / 页`**，且目前每页先跑 1 次失败的 240 DPI ROI OCR + 再跑 1 次整页 180 DPI OCR，白白浪费一次检测耗时且精度下降。 |
| **10. 图号局部空格与破折号断裂** | [`normalize_drawing_no`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L73) 仅修复纯数字间空格 `(?<=\d)\s+(?=\d)`，若 OCR 在连字符旁插入空格（实测 P3 有 `24.` / `&e`，其他图常见 `DK2406 - 01`），Case C 正则仍会被空格切断为 `DK2406`。 |
