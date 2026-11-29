# 国轩图库管理系统 — 图号识别全部规则、正则与阈值清单（全量盘点）

> **声明**：本文档**完整逐条列出**当前代码库中所有参与图号识别、图名/材质抽取、噪声过滤、作废判定、重复降级与台账编码归一化的正则表达式、词表、评分公式及门禁阈值，不做省略或举例代替，并附带真实代码行号与边界实测结果。

---

## 一、全部常量、关键词词表与正则表达式（逐字还原）

### 1.1 核心图号识别模块 — [`modules/drawing_identity.py`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py)

| 规则名称 | 代码行号 | 完整定义 / 原文 | 用途与匹配阶段 |
| :--- | :--- | :--- | :--- |
| **`VOID_KEYWORDS`** | [L28](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L28) | `("作废", "取消", "作废图", "OBSOLETE", "VOID", "CANCELLED")` | [`detect_void_markers`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L160-L168) 全文扫描作废图 |
| **`TITLE_KEYWORDS`** | [L29](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L29) | `("图名", "图纸名称", "名称", "TITLE", "NAME")` | 声明但**当前代码中未被任何函数引用**（死常量） |
| **`LABEL_PATTERNS`** | [L30-33](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L30-L33) | `re.compile(r"(?:图\s*号\|图\s*纸\s*编\s*号(?:\s*名\s*称)?\|图\s*样\s*代\s*号\|代\s*号\|DWG[\s._-]*NO\.?\|DRAWING[\s._-]*NO\.?)\s*[:：]?\s*", re.IGNORECASE)` | Case A (`tag`)、Case B (行内值)、Case D (空白后项判定) |
| **`STRICT_DRAWING_NO_RE`** | [L36-38](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L36-L38) | `re.compile(r"\b([A-Z]{1,6}(?:[-_][A-Z0-9]{1,8}){1,5}\|[A-Z]{1,4}\d{2,6}(?:[-_.][A-Z0-9]{1,6})*)\b")` | Case C (无标签图面正文) 与 [`extract_candidate_from_filename`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L297-L311) |
| **`LABELED_DRAWING_NO_RE`** | [L40](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L40) | `re.compile(r"^([A-Z0-9][A-Z0-9._-]{2,28})$")` | Case A/B/D 严格整串校验 |
| **`NOISE_EXACT`**（全量 41 项） | [L42-51](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L42-L51) | `{"A0", "A1", "A2", "A3", "A4", "B4", "B5", "Q235", "Q235B", "Q345", "Q345B", "SUS304", "AL6061", "AL6005", "AL6063", "AL5052", "AL7075", "6061-T6", "6005-T6", "6063-T5", "6063-T6", "AL6061-T6", "AL6005-T6", "AL6063-T5", "AL6063-T6", "ROHS2.0", "ROHS2", "ISO9001", "IATF16949", "REV-A", "REV-B", "V1.0", "V2.0", "GBCBIG", "SIMPLEX", "MODEL", "AUTOCAD", "DWG", "DXF", "PDF", "VOID", "TITLE"}` | [`is_noise_code`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L78-L92) 精确黑名单 |
| **`ALLOY_GRADE_RE`** | [L52](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L52) | `re.compile(r"^(?:AL)?[1-9]\d{3}-(?:T\d+\|H\d+\|O\|F)$")` | 既用于 `is_noise_code` 拦截合金牌号，又用于 [`extract_drawing_title_and_material`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L118-L157) 识别材质 |
| **`DATE_RE`** | [L53](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L53) | `re.compile(r"^\d{4}[-./]\d{1,2}[-./]\d{1,2}$")` | 过滤日期格式 |
| **`SCALE_RE`** | [L54](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L54) | `re.compile(r"^\d+:\d+$")` | 过滤比例格式 |
| **空白/破折号归一化** | [L71-75](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L71-L75) | `.replace("—", "-").replace("－", "-").replace("–", "-")` -> `re.sub(r"(?<=\d)\s+(?=\d)", "", s)` -> `re.sub(r"\s+", "", s).upper()` | [`normalize_drawing_no`](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L68-L75) |
| **4 位年份过滤** | [L88-89](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L88-L89) | `re.fullmatch(r"\d{4}", code)` | `is_noise_code` 拦截 4 位纯数字（如 `2024`、`2026`） |
| **国标号过滤** | [L90-91](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L90-L91) | `re.fullmatch(r"GB(?:/T)?[-_]?\d{3,5}(?:[-.]\d{2,4}[A-Z]?)?", code)` | `is_noise_code` 拦截 `GB/T` 规范号 |
| **短编码长度门槛** | [L79-80](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L79-L80) | `not code or len(code) < 4` | 直接过滤 `<4` 字符的所有编码（含 `A-1`、`B12` 等） |
| **Case B 标签后续提取** | [L218-220](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L218-L220) | `re.match(r"([A-Za-z0-9._\-—－\s]{3,32})", after)` 后 `.split("图名")[0].split("名称")[0]` | 截取标签后的 ASCII/空格段（遇任何中文如 `前横梁` 即截断） |
| **Case C 文本预处理** | [L241](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L241) | `re.sub(r"(?<=\d)\s+(?=\d)", "", raw_text.replace("—", "-").replace("－", "-")).upper()` | **缺陷：漏替换 `–` (U+2013 EN DASH)** |
| **Case C 斜杠标准号前瞻排除** | [L245-248](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L245-L248) | `prefix_tail.endswith("/") or re.search(r"(?:^\|[\s:：《(（,;；、])[A-Z]{1,4}/\s*[A-Z]*$", prefix_tail)` | 防止将 `GB/T1804-2000` 或 `Q/SQRT1-172` 中连字符后段误提取 |
| **Case C 含数字硬约束** | [L250](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L250) | `not any(ch.isdigit() for ch in norm)` | 防止纯英文单词带连字符（如 `SAMPLE-MISS`、`TEST-CODE`）被误吸 |
| **文件名提取数字硬约束** | [L300-303](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L300-L303) | 同上 `STRICT_DRAWING_NO_RE` 且 `any(ch.isdigit() for ch in norm) and not is_noise_code(norm)` | 仅 `.replace("—", "-").replace("－", "-")`（同样漏掉 `–`） |
| **`_TITLE_BOILERPLATE`**（全量 19 项） | [L95-115](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L95-L115) | `("技术要求", "未注", "铝合金", "牌号", "抗拉", "屈服", "伸长率", "硬度", "直线度", "扭拧度", "扭曲度", "平面度", "垂直度", "公差", "盐雾", "禁用物质", "联系技术部", "图 纸 编 号", "图纸编号名称")` | 跳过技术要求段落，防止把含“型材”的技术条文误当图名 |
| **材质抽取规则** | [L127-138](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L127-L138) | `re.search(r"(?:材质\|材料\|铝合金牌号及状态\|牌号)\s*[:：]?\s*([A-Za-z]{0,4}[1-9]\d{3}[-－—]?(?:[TtHh]\d+\|[OoFf])?)", raw or "")`；若未命中则对全串 `ALLOY_GRADE_RE.match(norm_tok)` | `extract_drawing_title_and_material`；发现首个即锁死（若图面先后存在矛盾材质仅保留先出现者） |
| **图名抽取规则** | [L142-155](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L142-L155) | 限长度 `<=28`、不含 `_TITLE_BOILERPLATE`；优先匹配 `re.search(r"(?:图纸名称\|图\s*名\|名\s*称)\s*[:：]\s*([^\s:：]+)$", s_flat)` (`len in [2,24]`)；否则匹配结尾关键词 `re.search(r"(?:型材\|横梁\|纵梁\|边梁\|吊耳\|支架\|盖板\|底板\|面板\|边框\|水嘴\|安装板)$", s_flat)` | **缺陷**：要求显式冒号或特定结尾词，导致不带这些后缀词及空值格模板（如 `DJ2015`）全返回 `""` |

### 1.2 上下游配套模块相关规则（CAD/PDF/导出/盘点/对齐）

| 所在模块与行号 | 规则内容（原文） | 作用 |
| :--- | :--- | :--- |
| [cad_parser.py#L215](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L215) | `bname` 包含 `("FRAME", "BORDER", "TITLE", "TK", "图框", "A0", "A1", "A2", "A3", "A4")` | 判定 `INSERT` 块参照是否为工程图框 |
| [cad_parser.py#L134-L166](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L134-L166), [L232-L237](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L232-L237) | 横竖线阈值 `dx>=60, dy>=50`；最小图框 `cw>=65, ch>=50`；长宽比 `<=5.5/6.0`；最小面积比 `< max_area * 0.015` 丢弃；重合 `IoU > 0.72` 或被包含即合并 | CAD 外图框检测与双线外内框去重 |
| [cad_parser.py#L258-L261](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L258-L261), [L339](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/cad_parser.py#L339) | 有框横版 `ROI = [x2 - 0.52*w, y1, x2, y1 + 0.28*h]`；有框竖版 `ROI = [x1, y1, x2, y1 + 0.28*h]`；无框聚类 `ROI = [x1, y1, x2, y1 + 0.35*h]` | 预设 CAD 标题栏 `in_title_block` 判定框（容差 `±2.0` 见 `dwg_splitter.py#L363`） |
| [pdf_parser.py#L79-L85](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_parser.py#L79-L85), [L119](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_parser.py#L119) | 最小框 `w >= 0.18*pw and h >= 0.18*ph and area >= 0.08*page_area`；`0.25 < IoU <= 0.72` 判 `uncertain_overlap`；默认 `ROI = [x2 - 0.45*w, y2 - 0.28*h, x2, y2]`（无框兜底为 `[0.55w, 0.70h, w, h]` 见 `pdf_splitter.py#L192-L197`） | PDF 边界识别与右下角 ROI（**未考虑 `page.rotation`**） |
| [pdf_splitter.py#L39-L42](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L39-L42) | `CONTINUATION_RE = re.compile(r"(?:共\s*\d+\s*页\s*第\s*\d+\s*页\|第\s*\d+\s*页\s*/?\s*共\s*\d+\s*页\|续\s*前\s*页\|续\s*表\|\(\s*\d+\s*/\s*\d+\s*\))", re.IGNORECASE)` | 多页连续图纸合并依据 |
| [pdf_splitter.py#L54-L60](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L54-L60), [L128](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/pdf_splitter.py#L128) | 扫描件判定 `len(full_text.strip()) < 12 and has_images`；非图纸页关键词 `("图号", "图名", "DWG", "DRAWING", "比例", "SCALE")`；全白标准差 `np.std(arr) < 2.0` | PDF 扫描件判定及空白/非图纸过滤 |
| [ocr_engine.py#L48-L50](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/ocr_engine.py#L48-L50) | `if upscale_if_small and (img.width < 900 or img.height < 400): scale = 2.0` | OCR 小图倍增开关（对 180 DPI 全页 ~`1488x2104` 扫描件不触发放大） |
| [split_exporter.py#L23-L24](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/split_exporter.py#L23-L24) | `re.sub(r'[\\/:*?"<>\|]+', "_", name).strip()` | `_safe_filename` 导出文件安全命名 |
| [library_audit.py#L20-L25](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/library_audit.py#L20-L25) | `re.sub(r"(?:会签版\|会签稿\|会签\|确认版\|终版\|新版)$", "", stem, flags=re.IGNORECASE)` -> `normalize_drawing_no` | `canonicalize_filename_to_code` 台账对账文件后缀剥离 |
| [skills/drawing-split/scripts/inspect_split_candidates.py#L10-L17](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/skills/drawing-split/scripts/inspect_split_candidates.py#L10-L17) | `VOID_KEYWORDS` 同上；`normalize_drawing_no` 同核心剥离规则，但**未包含 U+2013 `–` 与数字间空格修复** | Skill 独立校验工具 |

---

## 二、图号筛选、权重计算与决策判定完整公式

### 2.1 六来源基础权重表 (`SOURCE_BASE_WEIGHTS`，[L56-65](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L56-L65))

| 来源键 (`source_type`) | 基础权重 | 典型触发场景 |
| :--- | :---: | :--- |
| `manual` | `1.00` | 审核工作台人工录入/确认（仅存储层标志，不在抽取阶段产生） |
| `cad_attribute` | `0.92` | `INSERT.attribs` 中的 `ATTRIB` 文字 |
| `title_block` | `0.88` | 插入点落入预设 `roi`（`±2.0` DXF / `±5.0` PDF）且原类型为非 `ocr` |
| `pdf_text` | `0.84` | ROI 外的 PDF 矢量文本 |
| `cad_text` | `0.78` | ROI 外的 `TEXT`/`MTEXT`（或无框时的全部图面文本） |
| `ai_deepseek` | `0.75` | `DeepSeekProvider` 裁决输出插入候选首行时显示分值标为 `0.80` ([L446](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L446)) |
| `ocr` | `0.72` | 经 `LocalOcrEngine` 扫描识别的文本 |
| `filename` | `0.55` | 从原始文件名正则提取（多框/多页时故意置 `None`） |

### 2.2 候选抽取四分支计算公式 ([L193-292](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L193-L292))

1. **Case A（属性块标签匹配，[L194-211](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L194-L211)）**
   - 触发条件：`source_type == "cad_attribute" and LABEL_PATTERNS.search(tag) and LABELED_DRAWING_NO_RE.match(norm) and not is_noise_code(norm)`
   - 分值：`min(0.97, 0.92 + 0.03) = 0.95`
   - *命中后 `continue` 跳过 Case B/C/D*。
2. **Case B（单行文本自带“图号:”标签，[L214-237](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L214-L237)）**
   - 触发条件：`LABEL_PATTERNS.search(raw_text)`，截取后续至多 `32` 个 ASCII/空格字符且仅需 `LABELED_DRAWING_NO_RE` & 非噪声。
   - 有效来源 `eff_type = "title_block" if (in_title and source_type != "ocr") else source_type`
   - 分值：`min(0.95, (base(eff_type) + 0.06) * (0.9 + 0.1 * ocr_conf))`
3. **Case C（无标签严格正则匹配，[L241-270](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L241-L270)）**
   - 触发条件：`STRICT_DRAWING_NO_RE.finditer(repaired_upper)`，通过斜杠前瞻、非噪声、含数字三重过滤。
   - 有效来源 `eff_type = "title_block" if (in_title and source_type not in {"cad_attribute", "ocr"}) else source_type`
   - **关键扣分规则**（`not label_match` 时，[L255-256](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L255-L256)）：
     - 在预设 ROI 内 (`in_title=True`)：**`-0.06`**（故 CAD 标题栏内无冒号纯编号为 `0.88 - 0.06 = 0.82`，而 OCR 在 ROI 内为 `0.72 - 0.06 = 0.66` 乘 `0.85+0.15*ocr_conf`）
     - 不在预设 ROI 内 (`in_title=False`)：**`-0.14`**（故无框单图 `cad_text` 降为 **`0.78 - 0.14 = 0.64`**，全页兜底 `ocr` 降为 **`0.72 - 0.14 = 0.58`**）
   - 最终分值：`max(0.35, min(0.92, base * (0.85 + 0.15 * ocr_conf)))`
4. **Case D（独立标签 + 列表下一相邻项，[L273-292](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L273-L292)）**
   - 触发条件：当前 `raw_text` 在标签后为空，且索引下一项 `items[idx + 1]` 满足 `LABELED_DRAWING_NO_RE` & 非噪声。
   - 分值：`min(0.93, base(eff_type) + 0.04)`（即 CAD 标题栏内理论可得 `0.92`）。
   - **致命隐患**：`items` 的顺序完全取决于 **DXF 文件内实体句柄出现顺序（或 PyMuPDF 文本块顺序）**，与几何坐标毫无关系！

### 2.3 多候选聚分、降权、冲突判定与最终确认门禁 ([L360-493](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L360-L493) & [split_exporter.py#L40-L81](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/split_exporter.py#L40-L81))

1. **裸项目前缀降权 ([L365-380, L487-493](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L365-L380))**：
   - 若桶中某短号 `S` 不含 `-` 与 `_`，且存在另一候选以 `S-` 或 `S_` 开头，则仅当存在未被降权的剩余候选时，从评价桶 `eval_buckets` 中剔除 `S`，并事后将其展示分压低至 `<= 0.38` + `[项目前缀降权]`（例如 `DK2406-01` 抑制 `DK2406`）。
2. **多源互证公式 ([L383-389](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L383-L389))**：
   - `total = min(0.99, round(max_conf + min(0.08, 0.03 * (len(distinct_sources) - 1)), 4))`
3. **冲突判定公式 ([L399-404](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L399-L404))**：
   - 当排序第 2 名 `sec_no` 满足 `sec_internal`（包含非 `filename` 来源），且 **`(top_conf - sec_conf < 0.14) or (sec_conf >= 0.78)`** 时，置 **`conflict = True`**。
4. **AI 辅助安全校验门 ([L410-453](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L410-L453))**：
   - 仅当 `conflict=True and ai_provider is not None` 时才调用大模型。要求返回 JSON 中的 `selected_no` 严格落入已有候选字典 `buckets` 且 `!= "UNCERTAIN"`。注意：**当前代码中 AI 选定仅修改 `method="ai_text"` 与插入首位展示候选，并未把 `conflict` 置回 `False`，因此第 L472 行 `!conflict` 仍会拦截自动确认，交由人工兜底。**
5. **5 重自动确认硬门禁 ([L469-475](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L469-L475))**：
   - `can_auto_confirm = (not is_void) and (not is_frameless) and (not conflict) and (not only_filename) and (top_conf >= 0.80)`
6. **批次导出级重名降级 ([split_exporter.py#L40-L63](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/split_exporter.py#L40-L63))**：
   - 若同批拆分单元中有 `>1` 个单元出现相同主图号（含已确认或高分候选中位非作废单元），将其中所有非作废同号单元全部打上 `duplicate_no`，并将 `auto_confirmed` 强制降级回 **`pending_review`**，清空 `confirmed_drawing_no = ""`。

---

## 三、多场景实测矩阵（9+ 类典型与异常格式输入实测结果）

以下表格全部基于项目 `.venv` 实测调用 `extract_candidates_from_text_items(..., in_title_block=True, default_source_type="cad_text")` 的真实输出结果整理：

| 输入样本 | 场景类别 | `STRICT_DRAWING_NO_RE` | `LABELED_DRAWING_NO_RE` | `is_noise_code` | 无标签直接提取 (`Case C / B`) | 跟在 `图号` 下邻项 (`Case D + C`) | 审计结论（通过/截断/漏识别） |
| :--- | :--- | :---: | :---: | :---: | :--- | :--- | :--- |
| **`CN2337-01`** | 标准前置字母+数字+连字符 | `['CN2337-01']` | `True` | `False` | `('CN2337-01', 0.82)` | `('CN2337-01', 0.92)` | **通过** |
| **`XL-DJ2319-02`** | 双前缀三段编码 | `['XL-DJ2319-02']` | `True` | `False` | `('XL-DJ2319-02', 0.82)` | `('XL-DJ2319-02', 0.92)` | **通过** |
| **`DK2406-01`** | 标准两段编码 | `['DK2406-01']` | `True` | `False` | `('DK2406-01', 0.82)` | `('DK2406-01', 0.92)` | **仅在未旋转 ROI 内高分；扫描全页降至 `0.58`** |
| **`JA-DJ1902A-12`** | 子段末尾含字母后缀 | `['JA-DJ1902A-12']` | `True` | `False` | `('JA-DJ1902A-12', 0.82)` | `('JA-DJ1902A-12', 0.92)` | **通过** |
| **`国轩-01`** | 含中文前缀编码 | `[]` | `False` | `False` | **`[]` (完全漏失)** | **`[]` (完全漏失)** | **彻底失败**：正则全纯英文假设 |
| **`DJ2332前横梁型材`** | 编号后直接粘连中文（真实 `DJ2332` 案例） | **`[]`** | **`False`** | `False` | **`[]` (完全漏失)** | **`[]` (完全漏失)** | **彻底失败**：Python3 `\b` 视汉字为 `\w` |
| **`图号CN2337-01`** | 标签与图号间无空格/冒号 | **`[]`** | `False` | `False` | `('CN2337-01', 0.94)` | `('CN2337-01', 0.94)` | **高度脆弱**：靠 Case B 抢救；换 `型号/零件号` 即 0 命中 |
| **`CN2337-01型材`** | 标准图号后粘连中文后缀 | **`['CN2337']`** | `False` | `False` | **`('CN2337', 0.82)` (被截断)** | **`('CN2337', 0.82)` (被截断)** | **严重误截断**：回溯丢失 `-01`，错成裸项目号 `CN2337` |
| **`20260101-01`** | 纯数字流水号（无标签） | `[]` | `True` | `False` | **`[]` (无标签漏失)** | `('20260101-01', 0.92)` | **依赖句柄相邻**：Case D 若错行（如 `DJ2015`）即全漏 |
| **`图号：20260101-01`** | 纯数字流水号（带标签） | `[]` | `False` | `False` | `('20260101-01', 0.94)` | `('20260101-01', 0.94)` | **通过**（仅限同行有显式标准标签） |
| **`A12-1` / `B-01`** | `>=4` 字符短编码 | `['A12-1']` / `['B-01']` | `True` | `False` | `0.82` | `0.92` | **通过**（仅因刚好凑够 4 个字符） |
| **`A-1` / `B12`** | `<4` 字符极短编码 | 匹配正则 | `True` | **`True`** | **`[]` (被静默过滤)** | **`[]` (被静默过滤)** | **过度过滤**：`len < 4` 无条件丢弃 |
| **`cn2337-01`** | 小写图号 | `['CN2337-01']` | `True` | `False` | `('CN2337-01', 0.82)` | `('CN2337-01', 0.92)` | **通过**（抽取前 `.upper()`） |
| **`CN2337/01`** | 斜杠分隔编码 | **`['CN2337']`** | `False` | `False` | **`('CN2337', 0.82)`** | **`('CN2337', 0.82)`** | **截断错误**：`/01` 丢失且遇斜杠拦截 |
| **`CN2337.01`** | 点号分隔编码 | `['CN2337.01']` | `True` | `False` | `('CN2337.01', 0.82)` | `('CN2337.01', 0.92)` | **半支持**：若点号前无 `2~6` 位数字（如 `GX-A.01`）即被截断 |
| **`CN2337 - 01`** | 连字符左右有空格 | **`['CN2337']`** | `True` | `False` | **`('CN2337', 0.82)` (截断)** | `CN2337-01(0.92)` + 裸`CN2337(0.82)` | **不稳**：OCR 常在 `-` 旁插空格，Case C 直接丢 `-01` |
| **`CN2337–01`** | EN DASH (`U+2013` `–`) | **`['CN2337']`** | `True` | `False` | **`('CN2337', 0.82)` (截断)** | `CN2337-01(0.92)` + 裸`CN2337(0.82)` | **编码不一致 BUG**：`normalize` 修了 `–`，`Case C` 漏修 |
| **`6061-T6` / `GB/T 5237.1-2017`** | 合金牌号与执行标准噪声 | 命中或部分命中 | 仅牌号 True | `True` / 前瞻拦截 | `[]` | `[]` | **通过**：现有抗噪规则对本批标准牌号/国标有效 |

---

## 四、规则级致命缺陷汇总

1. **Unicode `\b` 与汉字粘连吞词灾难**：在 Python `re` 默认规则下，所有汉字皆属 `\w`（Unicode 词字符）。当图号后直接跟汉字（`DJ2332前横梁型材`、`CN2337-01型材`）或前无空格直接接汉字标签时，右侧 `\b` 完全失效——要么匹配整段归零，要么触发正则惰性/分支回溯**把 `CN2337-01型材` 错误切半为 `CN2337`**。
2. **Case D 对话顺序伪假设**：[L273-292](file:///c:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/drawing_identity.py#L273-L292) 仅取数组索引 `items[idx+1]`，在 CAD 实体表和扫描 OCR 输出顺序均不稳定时几乎形同虚设（见下一份失败剖析报告中 `DJ2015` 14 张图 100% 拿错 `'米重'` 的实证）。
3. **规则阈值一刀切导致的假低分拦截**：只要图框未被框选、或 OCR 落在全页兜底通道，没有任何“标题栏结构完整度（图号+图名+材质共现）”的补偿加分，直接锁死在 `<0.80` 或 `is_frameless` 禁区。
