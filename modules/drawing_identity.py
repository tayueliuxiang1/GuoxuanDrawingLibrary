"""多来源图号识别与证据融合引擎（Milestone 3 沙箱版本）。

Milestone 3 增强要点：
1. 全面支持经过正交格网定位+方向校正+红章抑制裁剪后的高清 OCR 结果，按 `ocr_grid_verified` 与清晰度评估
   分级加权确认（解决 DK2406 竖排扫描+红章叠加等场景误退审，同时保留模糊低质扫描件 `low_image_quality` 阻断门禁）。
2. 完整持久化 `ocr_regions` 与 `image_quality` 至 `recognition_evidence`，供审核工作台七维检查呈现。
3. 完整继承 Milestone 1/2 双轨提取、2D SpatialTextIndex、标题栏格网重建与无框分水岭策略。
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.ai.base import AIProvider, AIRequest
from modules.spatial_index import SpatialTextIndex
from modules.split_models import DrawingNoCandidate

VOID_KEYWORDS = ("作废", "取消", "作废图", "OBSOLETE", "VOID", "CANCELLED")
TITLE_KEYWORDS = ("图名", "图纸名称", "名称", "TITLE", "NAME")

LABEL_PATTERNS = re.compile(
    r"(?:图\s*号|图\s*纸\s*编\s*号(?:\s*名\s*称)?|图\s*样\s*代\s*号|代\s*号|DWG[\s._-]*NO\.?|DRAWING[\s._-]*NO\.?)\s*[:：]?\s*",
    re.IGNORECASE,
)
REFERENCE_CONTEXT_RE = re.compile(
    r"(?:参考图号|参考代号|借用件?(?:图号)?|旧底图总?号|替代图号|配套件?(?:图号)?|REF[\s._-]*DWG)",
    re.IGNORECASE,
)

# 废弃 Unicode \b（汉字属于 \w 会黏连边界），改用纯 ASCII 字母数字/斜杠/连字符左边界与 ASCII 字母数字右边界
STRICT_DRAWING_NO_RE = re.compile(
    r"(?<![A-Z0-9/\-])([A-Z]{1,6}(?:[-_][A-Z0-9]{1,8}){1,5}|[A-Z]{1,4}\d{2,6}(?:[-_.][A-Z0-9]{1,6})*)(?![A-Z0-9])"
)
TITLE_PROJECT_REVISION_NO_RE = re.compile(r'(?<![A-Z0-9/-])([A-Z]{1,4}\d{2,6}[A-Z][-_.]\d{1,6}[A-Z]?)(?![A-Z0-9])')
# 带显式标签后方允许更宽松编码（含 3 字符短号如 A-1、B12）
LABELED_DRAWING_NO_RE = re.compile(r"^([A-Z0-9][A-Z0-9._-]{1,28}[A-Z0-9])$")

# Track B 语义混合规则 1：裸项目前缀 + 中文零件名称（如 DJ2332前横梁型材）
MIXED_PREFIX_PART_RE = re.compile(
    r"(?<![A-Z0-9/\-])([A-Z]{1,6}\d{2,6})([\u4e00-\u9fff]{2,18})(?![A-Z0-9])"
)
# Track B 语义混合规则 2：中文前缀 + 连字符 + 数字编码（如 国轩-01、国轩A-01）
CN_PREFIX_DRAWING_NO_RE = re.compile(
    r"(?<![A-Z0-9\u4e00-\u9fff])([\u4e00-\u9fff]{2,6}[A-Z]{0,3}[-_]\d{1,5}[A-Z]?)(?![A-Z0-9])"
)

NOISE_EXACT = {
    "A0", "A1", "A2", "A3", "A4", "B4", "B5",
    "Q235", "Q235B", "Q345", "Q345B", "Q355", "Q355B", "SUS304",
    "B340LA", "DP780", "SPCC", "DC01", "45#",
    "AL6061", "AL6005", "AL6005A", "AL6063", "AL5052", "AL7075",
    "6061-T6", "6005-T6", "6005A-T6", "6063-T5", "6063-T6",
    "AL6061-T6", "AL6005-T6", "AL6005A-T6", "AL6063-T5", "AL6063-T6",
    "ROHS2.0", "ROHS2", "ISO9001", "IATF16949",
    "REV-A", "REV-B", "V1.0", "V2.0", "GBCBIG", "SIMPLEX", "MODEL",
    "AUTOCAD", "DWG", "DXF", "PDF", "VOID", "TITLE",
}
ALLOY_GRADES: Tuple[str, ...] = (
    "6005A", "6063A", "6005", "6063", "6061", "6082", "5052", "3003", "1060",
    "7075", "6101", "6060", "2024", "6065", "5083"
)
TEMPER_STATES: Tuple[str, ...] = (
    "T66", "T651", "T351", "T6", "T5", "T4", "T1", "T3", "T7", "T8",
    "H112", "H14", "H24", "H32", "H34", "H18", "H12", "O", "F"
)
STEEL_GRADES: Tuple[str, ...] = (
    "B340LA", "B380LA", "B410LA", "DP780", "DP590", "DP980", "DP1180",
    "Q235B", "Q235A", "Q235", "Q345B", "Q345A", "Q345", "Q355B", "Q355",
    "DC01", "DC03", "DC04", "SPCC", "SPHC", "SUS304", "SUS316", "SUS201", "45#"
)
MATERIAL_LABEL_PATTERNS = re.compile(
    r"(?:材料(?:牌号|名称)?|材质(?:牌号|工艺|规格)?|牌号|合金(?:牌号)?|规格[\s/／、-]*材质|材质[\s/／、-]*规格|铝合金牌号(?:及状态)?|Material|Mat|Alloy)\s*[:：=]?\s*",
    re.IGNORECASE,
)
ALLOY_GRADE_RE = re.compile(r"^(?:AL)?[1-9]\d{3}[A-Z]?-(?:T\d+|H\d+|O|F)$")
STEEL_GRADE_RE = re.compile(r"(?:B\d{3}LA|DP\d{3,4}|Q\d{3}[A-E]?|SUS\d{3}[A-Z]?|DC\d{2}|SPCC|SPHC|45#)", re.I)
LABELED_STEEL_RE = re.compile(r"(?:材质(?:工艺)?|材料|牌号|合金)\s*[:：]?\s*(B\d{3}LA|DP\d{3,4}|Q\d{3}[A-E]?|SUS\d{3}[A-Z]?|DC\d{2}|SPCC|SPHC|45#)(?![A-Z0-9])", re.I)
ALLOY_EXTRACT_RE = re.compile(
    r"(?<![A-Z0-9/\-])((?:AL)?[1-9]\d{3}[A-Z]?[-－—–]?(?:[TtHh]\d+|[OoFf]))(?![A-Z0-9])"
)
DATE_RE = re.compile(r"^\d{4}[-./]\d{1,2}[-./]\d{1,2}$")
# 与年份重合的铝合金牌号（2020~2029）。2024 既是合法铝合金牌号，也常被 OCR 从
# 手写签名日期（2024.8.8 / 2024-08-08 / 2024年）读出，需上下文约束防误判。
YEAR_LIKE_GRADES: frozenset = frozenset(str(year) for year in range(2020, 2030))
# 日期上下文：牌号数字紧邻日期分隔符（. - / 年）并跟随月/日数字。
_DATE_CONTEXT_RE = re.compile(r"^[\s]*[.\-/年][\s]*\d{1,2}")
SCALE_RE = re.compile(r"^\d+:\d+$")
UNLABELED_CALLOUT_RE = re.compile(r"^(?:R\d+(?:\.\d+)?|M\d+(?:X\d+(?:\.\d+)?)?|HW\d+|HRC\d+|GB\d+)$")

_MIXED_TAIL_STOPWORDS = (
    "表执行",
    "标准要求",
    "精度",
    "高精度",
    "公差",
    "执行",
    "材料",
    "材质",
    "状态",
    "化学成分",
    "型材直线",
    "型材平面",
    "型材垂直",
    "型材抗拉",
    "型材屈服",
)
_CN_PREFIX_STOPWORDS = (
    "公差", "精度", "技术", "比例", "尺寸", "壁厚", "日期", "重量", "数量",
    "页码", "材料", "材质", "编号", "图号", "名称", "阶段", "标准", "要求",
)
_CASE_D_LABEL_STOPWORDS = (
    "米重", "重量", "面积", "比例", "日期", "设计", "制图", "校对", "批准", "审定",
    "审核", "签名", "签字", "材料", "材质", "数量", "阶段标记", "版次", "周长",
    "图号", "图纸编号名称", "执行标准", "表面处理", "精度等级", "出材壁厚", "单位",
    "备注信息", "装饰面", "未注壁厚", "未注圆角", "客户签字", "厂长签字", "外接圆",
)

SOURCE_BASE_WEIGHTS = {
    "cad_attribute": 0.92,
    "cad_attdef": 0.80,
    "title_block": 0.88,
    "pdf_text": 0.84,
    "cad_text": 0.78,
    "cad_block_text": 0.78,
    "cad_mleader": 0.74,
    "ocr": 0.72,
    "filename": 0.55,
    "ai_deepseek": 0.75,
    "manual": 1.0,
}


def _clean_horizontal_code_spaces(text: str) -> str:
    """仅在同一行内部替换破折号并修复 OCR 遗留的单空格（绝不跨换行符拼接）。"""
    s = (text or "").replace("—", "-").replace("－", "-").replace("–", "-")
    s = re.sub(r"(?<=\d)[ \t]+(?=\d)", "", s)
    s = re.sub(r"(?<=[A-Za-z0-9])[ \t]*([-_.])[ \t]*(?=[A-Za-z0-9])", r"\1", s)
    return s


def normalize_drawing_no(raw: str) -> str:
    """标准化工程图号：统一破折号（含 EN-DASH `–`）、修复 OCR 空格、转大写。"""
    s = _clean_horizontal_code_spaces((raw or "").strip())
    s = re.sub(r"\s+", "", s)
    return s.upper()


def is_noise_code(code: str, *, allow_short_labeled: bool = False, has_explicit_label: bool = False) -> bool:
    min_len = 3 if allow_short_labeled else 4
    if not code or len(code) < min_len:
        return True
    if code in NOISE_EXACT:
        return True
    if ALLOY_GRADE_RE.match(code) or STEEL_GRADE_RE.fullmatch(code):
        return True
    if DATE_RE.match(code) or SCALE_RE.match(code):
        return True
    if re.fullmatch(r"\d{4}", code):
        return True
    if re.fullmatch(r"GB(?:/T)?[-_]?\d{3,5}(?:[-.]\d{2,4}[A-Z]?)?", code):
        return True
    if not has_explicit_label and UNLABELED_CALLOUT_RE.match(code):
        return True
    return False


_TITLE_BOILERPLATE = (
    "技术要求",
    "未注",
    "铝合金",
    "牌号",
    "抗拉",
    "屈服",
    "伸长率",
    "硬度",
    "直线度",
    "扭拧度",
    "扭曲度",
    "平面度",
    "垂直度",
    "公差",
    "盐雾",
    "禁用物质",
    "联系技术部",
    "图 纸 编 号",
    "图纸编号名称",
)


def normalize_industrial_material(raw: Optional[str]) -> Optional[Tuple[str, str, str]]:
    """工业材料牌号清洗、归一化与定向 OCR 纠偏。

    返回 (canonical_full, alloy_or_steel, temper)，未命中有效牌号返回 None。
    规则：
    1. 铝合金规范化为 `牌号-状态`（如 6063-T6），无状态则为 `牌号`（如 6063）；
       自动归一化前缀（AL/Al/EN AW-/铝等）、空格、短横线、斜杠；
    2. 混用钢件牌号直接比对并归一化为标准钢号（如 B340LA, DP780, Q235B, 45#）；
    3. 定向 OCR 纠偏：仅在命中牌号模式时，将数字段中的 O/o->0、l/I/L->1（如 6O63-T5 -> 6063-T5, 606l-T5 -> 6061-T5），
       严禁全局误替换普通英文。
    """
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None

    # 包含参考、借用等上下文时，绝不能当作图纸材质
    if REFERENCE_CONTEXT_RE.search(s):
        return None

    # 去除开头的表头同义词标签（如 "材料: AL6063-T6" -> "AL6063-T6"）
    has_explicit_tag = bool(MATERIAL_LABEL_PATTERNS.match(s))
    m_tag = MATERIAL_LABEL_PATTERNS.match(s)
    if m_tag:
        s = s[m_tag.end():].strip()
    if not s:
        return None

    # 去除常见铝前缀：EN AW-, ENAW-, AW-, AL, Al, 铝, 铝合金
    # 记录是否命中前缀：年份重合牌号的合法性守卫依赖此标志（前缀已在下方剥离）。
    _AL_PREFIX_RE = r"^(?:(?:EN[\s_\-]*)?AW[-_\s]?|AL(?:LOY)?|铝合金?)\s*"
    has_al_prefix_flag = bool(re.match(_AL_PREFIX_RE, s, flags=re.IGNORECASE))
    s_no_prefix = re.sub(_AL_PREFIX_RE, "", s, flags=re.IGNORECASE).strip()
    if not s_no_prefix:
        s_no_prefix = s

    # 1. 尝试匹配铝合金牌号（长词优先，如 6005A 优先于 6005）
    # 模式：疑似 4~5 位牌号（允许 0-9, O, o, l, I, L，末尾可选字母）+ 可选状态段
    # 支持的分隔符包括空格、横杠、下划线、斜杠等
    m_alloy = re.search(
        r"(?:^|(?<=[^A-Za-z0-9]))([0-9OolIL]{4}[A-Za-z]?)(?:[\s_\-/－—–]+([TtHh][0-9OolIL]{1,3}|[OoFf]))?(?![A-Za-z0-9])",
        s_no_prefix,
    )
    if m_alloy:
        raw_code = m_alloy.group(1)
        raw_temper = m_alloy.group(2)

        # 定向 OCR 纠偏：仅在候选词结构符合牌号时，将数字段中的 O/o->0, l/I/L->1
        if len(raw_code) == 5 and raw_code[-1].isalpha() and raw_code[-1].upper() in ("A", "B", "C", "D"):
            base_digits = raw_code[:-1]
            suffix_letter = raw_code[-1].upper()
        else:
            base_digits = raw_code
            suffix_letter = ""

        fixed_digits = (
            base_digits.replace("O", "0")
            .replace("o", "0")
            .replace("l", "1")
            .replace("I", "1")
            .replace("L", "1")
        )
        cand_alloy = (fixed_digits + suffix_letter).upper()

        # 年份重合牌号（2020~2029）上下文守卫：
        # OCR 常把签名日期（2024.8.8 / 2024-08-08 / 2024/8/8 / 2024年）读成 "2024"，
        # 该数字恰好是合法铝合金牌号，需严格约束，避免混入 material_variants 造成假冲突。
        if cand_alloy in YEAR_LIKE_GRADES:
            match_end = m_alloy.end()
            tail = s_no_prefix[match_end:]
            # ① 日期上下文：紧跟 . - / 年 + 月/日数字
            if _DATE_CONTEXT_RE.match(tail):
                return None
            # ② 显式材料标签、AL 前缀或热处理状态后缀任一存在即视为合法牌号；
            #    三者皆无的孤立 4 位数字（如签名年份）一律拒绝。
            has_temper_suffix = bool(raw_temper)
            if not (has_explicit_tag or has_al_prefix_flag or has_temper_suffix):
                return None

        if cand_alloy in ALLOY_GRADES:
            cand_temper = ""
            if raw_temper:
                t_lead = raw_temper[0].upper()
                t_rest = (
                    raw_temper[1:]
                    .replace("O", "0")
                    .replace("o", "0")
                    .replace("l", "1")
                    .replace("I", "1")
                    .replace("L", "1")
                )
                cand_temper = (t_lead + t_rest).upper()
                if cand_temper not in TEMPER_STATES:
                    cand_temper = ""
            canonical = f"{cand_alloy}-{cand_temper}" if cand_temper else cand_alloy
            return (canonical, cand_alloy, cand_temper)

    # 2. 尝试匹配钢件牌号（B340LA, DP780, Q235B, 45# 等）
    s_upper = s.upper()
    s_compact = re.sub(r"[\s_\-]+", "", s_upper)

    if re.fullmatch(r"(?:45#|45号(?:钢)?)", s_compact):
        return ("45#", "45#", "")
    if has_explicit_tag and re.search(r"(?:^|[^A-Z0-9])(?:45#|45号(?:钢)?)(?![A-Z0-9])", s_upper):
        return ("45#", "45#", "")

    for grade in STEEL_GRADES:
        g_clean = grade.replace("-", "").replace("_", "")
        if has_explicit_tag:
            if re.search(rf"(?:^|(?<=[^A-Z0-9]))({re.escape(grade)})(?![A-Z0-9])", s_upper):
                return (grade, grade, "")
            if re.search(rf"(?:^|(?<=[^A-Z0-9]))({re.escape(g_clean)})(?![A-Z0-9])", s_compact):
                return (grade, grade, "")
        else:
            # 无显式标签时要求纯牌号单元格全匹配，严禁在任意长句中误命中
            if s_upper == grade or s_compact == g_clean:
                return (grade, grade, "")

    return None


def _canonical_material_key(mat: str) -> str:
    """用于对比材质是否本质冲突（AL6005-T6 与 6005-T6 同源，6063-T5 与 6063-T6 实质不同）。"""
    res = normalize_industrial_material(mat)
    if res:
        return res[0]
    m = normalize_drawing_no(mat)
    if m.startswith("AL") and len(m) > 2 and m[2].isdigit():
        return m[2:]
    return m


def _normalize_label_compact(s: str) -> str:
    return re.sub(r"[\s:：]+", "", s or "")


def cad_attribute_title(items) -> str:
    """Read an unambiguous name from visible CAD block attributes."""
    names = {
        str(item.get("text") or "").strip()
        for item in items
        if isinstance(item, dict) and item.get("source_type") == "cad_attribute"
        and item.get("is_visible") is True
        and _normalize_label_compact(str(item.get("tag") or "")) in {"图纸名称", "图名", "产品名称", "零件名称"}
    }
    names = {name for name in names if 2 <= len(name) <= 36 and any(c.isalpha() for c in name)}
    return next(iter(names)) if len(names) == 1 else ""


def extract_title_block_metadata(items_or_texts: List[Any]) -> Dict[str, Any]:
    """抽取标题栏主图名、标题状态、合并格字段以及含冲突审计的多来源材质列表。"""
    norm_items: List[Dict[str, Any]] = []
    for it in items_or_texts:
        if isinstance(it, dict):
            if str(it.get("entity_role", "annotation")).lower() == "dimension":
                continue
            txt = str(it.get("text", "")).strip()
            if txt:
                norm_items.append(it)
        else:
            txt = str(it or "").strip()
            if txt:
                norm_items.append({"text": txt, "in_title_block": True, "is_visible": True})

    # 1. 全量材质采集与位置分级（标题栏 > 显式材料标签 > 技术要求）
    # Tuple[priority, formatted_val, origin, raw_text]
    material_hits: List[Tuple[int, str, str, str]] = []
    tech_note_lines: List[str] = []

    for it in norm_items:
        raw = str(it.get("text", "")).strip()
        if not raw:
            continue
        in_title = bool(it.get("in_title_block", False))
        is_vis = bool(it.get("is_visible", True))
        if not is_vis:
            continue
        tag = str(it.get("tag", "")).strip()
        is_tech_note = any(
            k in raw for k in ("技术要求", "技术说明", "技术条件", "说明", "NOTES", "NOTE", "要求", "化学成分")
        )
        if is_tech_note or re.match(r"^\d+[\.、\s]", raw) or not in_title:
            tech_note_lines.append(raw)

        if in_title and not is_tech_note:
            # 标题栏内：支持显式表头与纯牌号单元格
            has_label = bool(MATERIAL_LABEL_PATTERNS.search(raw) or MATERIAL_LABEL_PATTERNS.search(tag))
            norm_res = normalize_industrial_material(raw)
            if norm_res:
                prio = 5 if has_label else 4
                origin = "title_block_labeled" if has_label else "title_block_cell"
                material_hits.append((prio, norm_res[0], origin, raw))
            else:
                for match in LABELED_STEEL_RE.finditer(raw):
                    steel_res = normalize_industrial_material(match.group(1))
                    val = steel_res[0] if steel_res else normalize_drawing_no(match.group(1))
                    material_hits.append((5, val, "title_block_labeled", raw))
                for m_all in ALLOY_EXTRACT_RE.finditer(raw.upper()):
                    alloy_res = normalize_industrial_material(m_all.group(1))
                    if alloy_res:
                        material_hits.append((4, alloy_res[0], "title_block_cell", raw))

    primary_material = ""
    primary_source = ""
    material_variants: List[str] = []
    material_canon_set: List[str] = []

    # 优先选标题栏来源（priority >= 4）
    if material_hits:
        material_hits.sort(key=lambda x: x[0], reverse=True)
        primary_material = material_hits[0][1]
        primary_source = material_hits[0][2]

    # 任务 3：技术要求区兜底扫描（当标题栏未提取出材质时触发）
    ctx_re = re.compile(
        r"(?:型材)?(?:材质(?:采用|选用|为)?|材料(?:采用|选用|为)?|采用|选用|牌号(?:为)?|用材)\s*[:：]?\s*([A-Za-z0-9#\-_ /／]+)",
        re.IGNORECASE,
    )
    found_note_mat = False
    for line in tech_note_lines:
        m_ctx = ctx_re.search(line)
        if m_ctx:
            cand_segment = m_ctx.group(1)[:25]
            parsed = normalize_industrial_material(cand_segment)
            if parsed:
                material_hits.append((2, parsed[0], "technical_notes_fallback", line))
                if not primary_material:
                    primary_material = parsed[0]
                    primary_source = "technical_notes_fallback"
                found_note_mat = True
                break

    if not found_note_mat:
        for line in tech_note_lines:
            for chunk in re.split(r"[\s,，;；。]+", line):
                parsed = normalize_industrial_material(chunk)
                if parsed:
                    material_hits.append((2, parsed[0], "technical_notes_fallback", line))
                    if not primary_material:
                        primary_material = parsed[0]
                        primary_source = "technical_notes_fallback"
                    found_note_mat = True
                    break
            if found_note_mat:
                break

    for _, val, _, _ in material_hits:
        if val not in material_variants:
            material_variants.append(val)
        ckey = _canonical_material_key(val)
        if ckey and ckey not in material_canon_set:
            material_canon_set.append(ckey)

    material_conflict = len(material_canon_set) > 1

    # 2. 图名与标题栏结构特征识别
    title = cad_attribute_title(norm_items)
    part_name = ""
    has_merged_code_name_cell = False
    title_block_labels: List[str] = []

    for it in norm_items:
        raw = str(it.get("text", ""))
        compact = _normalize_label_compact(raw)
        if compact in {"图纸编号名称", "图号名称", "图纸编号", "图号", "材料", "材质", "比例", "重量", "版次"}:
            if compact not in title_block_labels:
                title_block_labels.append(compact)
        if "图纸编号名称" in compact or "图号名称" in compact:
            has_merged_code_name_cell = True

        if not title:
            s_flat = re.sub(r"[\r\n\t]+", "", raw.strip())
            if not s_flat or len(s_flat) > 36:
                continue
            if any(bp in s_flat for bp in _TITLE_BOILERPLATE):
                continue
            if REFERENCE_CONTEXT_RE.search(s_flat):
                continue
            m_lbl = re.search(r"(?:图纸名称|图\s*名|名\s*称)\s*[:：]\s*([^\s:：]+)$", s_flat)
            if m_lbl:
                cand_t = m_lbl.group(1).strip()
                if 2 <= len(cand_t) <= 24 and not is_noise_code(normalize_drawing_no(cand_t), allow_short_labeled=True):
                    title = cand_t
                    continue
            # 同行“图号 + 中文零件名称”拆分（如 XL-DJ2319-02 左边框型材 / 图号:GX-201 固定支架）
            m_same_row = re.match(
                r"^(?:图\s*号|DWG\s*NO\.?)?\s*[:：]?\s*[A-Z0-9._-]{3,24}\s+([\u4e00-\u9fff]{2,18}(?:[\u4e00-\u9fff()（）]{0,6}))$",
                s_flat,
                re.IGNORECASE,
            )
            if m_same_row:
                cand_part = m_same_row.group(1).strip()
                if not any(cand_part.endswith(sw) for sw in _CN_PREFIX_STOPWORDS):
                    title = cand_part
                    continue
            if re.search(r"(?:型材|模组梁|横梁|纵梁|边梁|吊耳|支架|盖板|底板|面板|边框|水嘴|安装板|定位销)(?:\d+|\s*改)?$", s_flat):
                clean_title = re.sub(r"^(?:图纸名称|图\s*名|名\s*称)\s*[:：]?\s*", "", s_flat).strip()
                if 2 <= len(clean_title) <= 24:
                    title = clean_title

    # 若提取到的 title 是 "DJ2332前横梁型材" 这类混合字符串，拆出纯中文部分作为 part_name
    title_status = "empty"
    if title:
        m_mix = MIXED_PREFIX_PART_RE.match(title.strip().upper())
        if m_mix:
            part_name = m_mix.group(2)
            title_status = "project_plus_part_name"
        else:
            part_name = title
            title_status = "explicit_title"
    elif has_merged_code_name_cell:
        title_status = "merged_code_only"

    return {
        "extracted_title": title,
        "part_name": part_name,
        "title_status": title_status,
        "extracted_material": primary_material,
        "material_source": primary_source,
        "material_variants": material_variants,
        "material_canonical_variants": material_canon_set,
        "material_conflict": material_conflict,
        "title_block_labels_seen": title_block_labels,
    }


def ocr_fallback_title_block(
    thumb_png: Path | str,
    *,
    frame: Any = None,
    clip_bbox: Optional[Tuple[float, float, float, float]] = None,
    native_texts: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """对预览图右下角标题栏 ROI 区域执行局部 OCR 兜底提取材质与图名。

    已有原生文本同时给出有效材质与图号，或已明确无标题栏区域时，跳过 OCR。
    否则复用进程级共享 OCR 引擎，避免每张图重复初始化与重复推理。
    """
    png_path = Path(thumb_png)
    if not png_path.is_file():
        return {}
    if native_texts:
        try:
            native_meta = extract_title_block_metadata([str(t) for t in native_texts])
            has_no = bool(
                STRICT_DRAWING_NO_RE.search(" ".join(str(t) for t in native_texts).upper())
            )
            if native_meta.get("extracted_material") and has_no:
                return {"attempted": False, "skipped": "native_texts_sufficient"}
        except Exception:
            pass
    try:
        from PIL import Image

        with Image.open(png_path) as im:
            img_w, img_h = im.size
            if img_w < 50 or img_h < 50:
                return {}

            crop_box = None
            tb_roi = getattr(frame, "title_block_roi", None) if frame else None
            if tb_roi and clip_bbox:
                x1, y1, x2, y2 = clip_bbox
                tx1, ty1, tx2, ty2 = tb_roi
                bw = max(1.0, x2 - x1)
                bh = max(1.0, y2 - y1)
                # CAD Y轴向上，图像像素Y轴向下
                cx1 = max(0, int((tx1 - x1) / bw * img_w))
                cx2 = min(img_w, int((tx2 - x1) / bw * img_w))
                cy1 = max(0, int((y2 - ty2) / bh * img_h))
                cy2 = min(img_h, int((y2 - ty1) / bh * img_h))
                if cx2 - cx1 >= 40 and cy2 - cy1 >= 30:
                    crop_box = (cx1, cy1, cx2, cy2)

            if crop_box is None:
                # 默认裁切右下角：右 50%，下 32%
                crop_box = (int(img_w * 0.50), int(img_h * 0.68), img_w, img_h)

            roi_img = im.crop(crop_box)

        from modules.ocr_engine import get_shared_ocr_engine

        engine = get_shared_ocr_engine()
        lines = engine.recognize_image(roi_img)
        ocr_texts = [ln.text.strip() for ln in lines if getattr(ln, "text", "").strip()]
        if not ocr_texts:
            return {
                "attempted": True,
                "ocr_texts": [],
                "extracted_material": "",
                "extracted_title": "",
                "material_source": "",
            }

        tb_meta = extract_title_block_metadata(ocr_texts)
        return {
            "attempted": True,
            "ocr_texts": ocr_texts,
            "extracted_material": tb_meta.get("extracted_material", ""),
            "extracted_title": tb_meta.get("extracted_title", ""),
            "material_source": "cad_title_block_ocr_fallback" if tb_meta.get("extracted_material") else "",
        }
    except Exception as exc:
        return {"attempted": True, "error": str(exc)}


def extract_drawing_title_and_material(texts: List[str]) -> Tuple[str, str]:
    """向后兼容包装：从图纸文本集合抽取主图纸名称与首选材质牌号。"""
    meta = extract_title_block_metadata(texts)
    return str(meta["extracted_title"]), str(meta["extracted_material"])


def detect_void_markers(texts: List[str]) -> List[str]:
    """返回命中的作废标识词列表。"""
    hits: List[str] = []
    blob = "\n".join(texts)
    upper_blob = blob.upper()
    for kw in VOID_KEYWORDS:
        if kw in blob or kw in upper_blob:
            hits.append(kw)
    return sorted(set(hits))


def _item_center(item: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    if "x" in item and "y" in item and item["x"] is not None and item["y"] is not None:
        return (float(item["x"]), float(item["y"]))
    bb = item.get("bbox")
    if isinstance(bb, (list, tuple)) and len(bb) == 4:
        return ((float(bb[0]) + float(bb[2])) / 2.0, (float(bb[1]) + float(bb[3])) / 2.0)
    return None


def _is_case_d_placeholder(txt: str) -> bool:
    comp = _normalize_label_compact(txt)
    if not comp:
        return True
    if comp in _CASE_D_LABEL_STOPWORDS:
        return True
    if LABEL_PATTERNS.fullmatch(txt.strip()):
        return True
    return False


def _find_case_d_spatial_neighbors(
    items: List[Dict[str, Any]],
    label_idx: int,
    label_item: Dict[str, Any],
    *,
    spatial_idx: Optional[SpatialTextIndex] = None,
) -> List[Tuple[Dict[str, Any], str]]:
    """基于 2D SpatialTextIndex 的空间邻近搜索：彻底替代句柄顺序 `items[idx + 1]`，保留无坐标单元测试回退。"""
    lpt = _item_center(label_item)
    any_has_coords = (spatial_idx is not None and spatial_idx.is_populated) or any(
        _item_center(it) is not None for it in items
    )

    # 1. 纯合成列表测试无坐标信息时，兼容回退到紧邻下一项
    if lpt is None or not any_has_coords:
        if label_idx + 1 < len(items):
            return [(items[label_idx + 1], "顺序邻接单元格")]
        return []

    lx, ly = lpt
    pool: List[Tuple[int, Dict[str, Any], Tuple[float, float]]] = []
    if spatial_idx is not None and spatial_idx.is_populated:
        for orig_idx, cand, cpt, _ in spatial_idx.query_radius(lx, ly, 160.0, 60.0):
            pool.append((orig_idx, cand, cpt))
    else:
        for j, cand in enumerate(items):
            cpt = _item_center(cand)
            if cpt is not None:
                pool.append((j, cand, cpt))

    scored_neighbors: List[Tuple[float, Dict[str, Any], str]] = []
    for j, cand, cpt in pool:
        if j == label_idx:
            continue
        if str(cand.get("entity_role", "annotation")).lower() == "dimension":
            continue
        ctext = str(cand.get("text", "")).strip()
        if not ctext or _is_case_d_placeholder(ctext):
            continue
        cx, cy = cpt
        dx = cx - lx
        dy = cy - ly
        dist = math.hypot(dx, dy)
        if dist > 160.0 or dist < 1e-4:
            continue

        # 方向 1：标签正右侧同排（dx > -5, |dy| <= 18）
        if dx >= -5.0 and abs(dy) <= 18.0 and dx <= 150.0:
            dir_score = dist * 0.85
            scored_neighbors.append((dir_score, cand, f"空间右侧邻格(dx={dx:.1f},dy={dy:.1f})"))
            continue

        # 方向 2：标签正下方/正上方格位（兼容 CAD Y 向上与 PDF Y 向下）
        if abs(dx) <= 55.0 and 1.0 <= abs(dy) <= 45.0:
            dir_score = dist + (10.0 if dx < -20.0 else 0.0)
            scored_neighbors.append((dir_score, cand, f"空间上下邻格(dx={dx:.1f},dy={dy:.1f})"))

    if not scored_neighbors:
        return []

    scored_neighbors.sort(key=lambda t: t[0])
    return [(scored_neighbors[0][1], scored_neighbors[0][2])]


def _detect_trailing_part_suffix(after_text: str) -> str:
    m = re.match(r"^([\u4e00-\u9fff]{2,14})", (after_text or "").strip())
    if not m:
        return ""
    seg = m.group(1)
    if any(seg.startswith(sw) or sw in seg for sw in _MIXED_TAIL_STOPWORDS):
        return ""
    return seg


def extract_candidates_from_text_items(
    items: List[Dict[str, Any]],
    *,
    default_source_type: str,
    title_block_grid: Optional[Dict[str, Any]] = None,
    attribute_sheet: bool = False,
) -> List[DrawingNoCandidate]:
    """从带有坐标、图层可见性及实体角色的文本项集合中执行双轨候选提取。

    Track A (`structured`): 标准图号规则提取。
    Track B (`semantic`): 中文+图号混合、项目号与零件名称组合、中文字头编码等语义保留提取。
    """
    candidates: List[DrawingNoCandidate] = []
    seen_keys: set[Tuple[str, str, str, str]] = set()
    spatial_idx = SpatialTextIndex(items) if items else None
    grid_item_indices = set((title_block_grid or {}).get("in_grid_item_indices", []) or [])
    grid_resolved_labels: set[int] = set()

    # 0. 若已完成 2D 矢量标题栏格网重建，优先注入拓扑单元格配对候选（无需猜测，彻底免疫句柄顺序错乱）
    for gp in (title_block_grid or {}).get("cell_pairs", []) or []:
        lbl_idx = int(gp.get("label_idx", -1))
        val_raw = str(gp.get("value", "")).strip()
        if not val_raw:
            continue
        cleaned_val = _clean_horizontal_code_spaces(val_raw)
        val_upper = cleaned_val.upper()
        rel = str(gp.get("relation", "grid_cell"))
        val_bbox = gp.get("value_bbox") or gp.get("cell_bbox")
        val_vis = True
        if 0 <= int(gp.get("value_idx", -1)) < len(items):
            val_vis = bool(items[int(gp["value_idx"])].get("is_visible", True))
        lbl_vis = True
        if 0 <= lbl_idx < len(items):
            lbl_vis = bool(items[lbl_idx].get("is_visible", True))

        vis_adj = 0.0 if (val_vis and lbl_vis) else -0.20
        vis_note = "" if (val_vis and lbl_vis) else " [隐藏/冻结图层降权]"

        # 先尝试提取单元格内带中文或同行分列的编码
        matched_grid_code = ""
        part_from_grid = ""
        m_full = TITLE_PROJECT_REVISION_NO_RE.search(val_upper) or STRICT_DRAWING_NO_RE.search(val_upper)
        if m_full and not MIXED_PREFIX_PART_RE.match(val_upper):
            cand_norm = normalize_drawing_no(m_full.group(1))
            if (any(ch.isdigit() for ch in cand_norm) or "-" in cand_norm or "_" in cand_norm) and not is_noise_code(
                cand_norm, allow_short_labeled=True, has_explicit_label=True
            ):
                matched_grid_code = cand_norm
                part_from_grid = _detect_trailing_part_suffix(cleaned_val[m_full.end() :])
        else:
            whole_norm = normalize_drawing_no(val_raw)
            has_shape = (any(ch.isdigit() for ch in whole_norm) or "-" in whole_norm or "_" in whole_norm) and (
                any(ch.isalpha() for ch in whole_norm) or "-" in whole_norm or "_" in whole_norm or len(whole_norm) >= 5
            )
            if LABELED_DRAWING_NO_RE.match(whole_norm) and has_shape and not is_noise_code(
                whole_norm, allow_short_labeled=True, has_explicit_label=True
            ):
                matched_grid_code = whole_norm

        if matched_grid_code:
            conf_g = max(0.25, min(0.95, SOURCE_BASE_WEIGHTS["title_block"] + 0.04 + vis_adj))
            kg = (matched_grid_code, "title_block", val_raw, "structured_grid")
            if kg not in seen_keys:
                seen_keys.add(kg)
                candidates.append(
                    DrawingNoCandidate(
                        raw_value=val_raw,
                        normalized_value=matched_grid_code,
                        source_type="title_block",
                        confidence=round(conf_g, 4),
                        evidence_text=f"空间格网邻格({rel})[{gp.get('label', '')} -> {val_raw}]{vis_note}",
                        bbox=val_bbox,
                        track="structured",
                        code_level="full_drawing_no",
                        part_name=part_from_grid,
                    )
                )
            if lbl_idx >= 0:
                grid_resolved_labels.add(lbl_idx)

    for idx, item in enumerate(items):
        # 严格隔离尺寸标注实体：绝不把公差/尺寸测量数字当成图号候选
        if str(item.get("entity_role", "annotation")).lower() == "dimension":
            continue

        raw_text = str(item.get("text", "")).strip()
        if not raw_text:
            continue

        source_type = str(item.get("source_type") or default_source_type)
        tag = str(item.get("tag", "")).strip()
        in_title = bool(item.get("in_title_block", False)) or (idx in grid_item_indices)
        bbox = item.get("bbox")
        ocr_conf = float(item.get("ocr_conf", 1.0))
        ocr_grid_verified = bool(item.get("ocr_grid_verified", False))
        low_img_quality = bool(item.get("low_image_quality", False))
        ocr_rot = int(item.get("ocr_rotation", 0) or 0)
        is_visible = bool(item.get("is_visible", True))
        vis_penalty = 0.0 if is_visible else -0.20
        vis_note = "" if is_visible else " [隐藏/冻结图层降权]"
        low_q_note = " [低质扫描降权]" if (source_type == "ocr" and low_img_quality) else ""
        is_ref_context = bool(REFERENCE_CONTEXT_RE.search(raw_text))
        ref_penalty = -0.38 if is_ref_context else 0.0
        ref_note = " [参考/借用降权]" if is_ref_context else ""

        # 情况 A：CAD 属性块（ATTRIB/ATTDEF）本身带有图号相关 Tag
        if attribute_sheet and source_type in {"cad_attribute", "cad_attdef"} and tag == "客户型号":
            continue
        if source_type in {"cad_attribute", "cad_attdef"} and tag and (
            LABEL_PATTERNS.search(tag)
            or (attribute_sheet and source_type == "cad_attribute" and tag in {"产品型号", "模具编号"})
        ):
            is_ref_a = is_ref_context or bool(REFERENCE_CONTEXT_RE.search(tag))
            eff_pen = -0.38 if is_ref_a else 0.0
            eff_note = " [参考/借用降权]" if is_ref_a else ""
            cleaned_a = _clean_horizontal_code_spaces(raw_text)
            part_a = ""
            m_a_part = re.match(r"^([A-Za-z0-9._-]+)\s*([\u4e00-\u9fff]{2,14}.*)?$", cleaned_a)
            norm = normalize_drawing_no(m_a_part.group(1) if m_a_part else raw_text)
            if m_a_part and m_a_part.group(2):
                part_a = _detect_trailing_part_suffix(m_a_part.group(2))
            if LABELED_DRAWING_NO_RE.match(norm) and not is_noise_code(
                norm, allow_short_labeled=True, has_explicit_label=True
            ):
                base_w = SOURCE_BASE_WEIGHTS.get(source_type, 0.90) + 0.03
                conf = max(0.20, min(0.97, base_w + vis_penalty + eff_pen))
                if is_ref_a:
                    conf = min(conf, 0.45)
                key = (norm, source_type, raw_text, "structured")
                if key not in seen_keys:
                    seen_keys.add(key)
                    candidates.append(
                        DrawingNoCandidate(
                            raw_value=raw_text,
                            normalized_value=norm,
                            source_type=source_type,
                            confidence=round(conf, 4),
                            evidence_text=f"属性块[{tag}]={raw_text}{vis_note}{eff_note}",
                            bbox=bbox,
                            track="structured",
                            code_level="full_drawing_no",
                            part_name=part_a,
                        )
                    )
                continue

        # 情况 B：文本内部含“图号/图纸编号/DWG NO”等标签（支持同行“图号 + 零件名称”拆分与参考图号降权）
        label_match = LABEL_PATTERNS.search(raw_text)
        if label_match:
            after = raw_text[label_match.end() :].strip()
            after_clean = _clean_horizontal_code_spaces(after)
            m_clean = re.match(r"([A-Za-z0-9._\-\s]{2,32})", after_clean)
            if m_clean:
                token_raw = m_clean.group(1).split("图名")[0].split("名称")[0]
                token = normalize_drawing_no(token_raw)
                part_b = _detect_trailing_part_suffix(after_clean[m_clean.end() :])
                has_digit_or_sep = any(ch.isdigit() for ch in token) or "-" in token or "_" in token
                if (
                    LABELED_DRAWING_NO_RE.match(token)
                    and has_digit_or_sep
                    and not is_noise_code(token, allow_short_labeled=True, has_explicit_label=True)
                ):
                    eff_type = "title_block" if in_title and source_type not in {"ocr", "cad_attribute", "cad_attdef"} else source_type
                    if source_type == "ocr" and in_title and ocr_grid_verified and not low_img_quality and ocr_conf >= 0.85:
                        base = 0.88
                    else:
                        base = SOURCE_BASE_WEIGHTS.get(eff_type, 0.78) + 0.06
                    conf = max(0.20, min(0.95, base * (0.9 + 0.1 * ocr_conf) + vis_penalty + ref_penalty))
                    if source_type == "ocr" and low_img_quality:
                        conf = min(conf, 0.68)
                    if is_ref_context:
                        conf = min(conf, 0.45)
                    ev_b = (
                        f"标题栏旋转裁剪OCR标签(rot={ocr_rot}°, conf={ocr_conf:.3f}): {raw_text[:80]}{vis_note}{ref_note}{low_q_note}"
                        if source_type == "ocr" and in_title
                        else f"标签邻近匹配: {raw_text[:80]}{vis_note}{ref_note}{low_q_note}"
                    )
                    key = (token, eff_type, raw_text, "structured")
                    if key not in seen_keys:
                        seen_keys.add(key)
                        candidates.append(
                            DrawingNoCandidate(
                                raw_value=raw_text,
                                normalized_value=token,
                                source_type=eff_type,
                                confidence=round(conf, 4),
                                evidence_text=ev_b,
                                bbox=bbox,
                                track="structured",
                                code_level="full_drawing_no",
                                part_name=part_b,
                            )
                        )

        # 对整段文本先做同一行内字符与连字符清洗（绝不跨换行拼字）
        repaired_text = _clean_horizontal_code_spaces(raw_text)
        repaired_upper = repaired_text.upper()

        # 情况 Track B-1：混合词 "裸项目号 + 中文零件名"（如 DJ2332前横梁型材），先判语义结构，不放进 Track A 误充完整图号
        mixed_project_spans: List[Tuple[int, int]] = []
        for m_mix in MIXED_PREFIX_PART_RE.finditer(repaired_upper):
            proj_code = m_mix.group(1)
            part_cn = m_mix.group(2)
            prefix_tail = repaired_upper[: m_mix.start()]
            if prefix_tail.endswith("/") or re.search(r"(?:^|[\s:：《(（,;；、])[A-Z]{1,4}/\s*[A-Z]*$", prefix_tail):
                continue
            if is_noise_code(proj_code, allow_short_labeled=False, has_explicit_label=False):
                continue
            if any(part_cn.startswith(sw) or sw in part_cn for sw in _MIXED_TAIL_STOPWORDS):
                continue

            mixed_project_spans.append((m_mix.start(1), m_mix.end(1)))
            full_semantic = f"{proj_code}{part_cn}"
            eff_type = "title_block" if in_title and source_type not in {"cad_attribute", "cad_attdef", "ocr"} else source_type

            # 1) Track B 主语义组合候选（项目号 + 零件名）
            base_sem = min(0.76, max(0.58, SOURCE_BASE_WEIGHTS.get(eff_type, 0.72) - 0.14))
            conf_sem = max(0.20, base_sem * (0.88 + 0.12 * ocr_conf) + vis_penalty + ref_penalty)
            if is_ref_context:
                conf_sem = min(conf_sem, 0.45)
            k_sem = (full_semantic, eff_type, raw_text, "semantic")
            if k_sem not in seen_keys:
                seen_keys.add(k_sem)
                candidates.append(
                    DrawingNoCandidate(
                        raw_value=raw_text if len(raw_text) <= 40 else m_mix.group(0),
                        normalized_value=full_semantic,
                        source_type=eff_type,
                        confidence=round(conf_sem, 4),
                        evidence_text=f"Track B 语义混合提取(项目={proj_code}, 零件={part_cn}): {raw_text[:60]}{vis_note}{ref_note}",
                        bbox=bbox,
                        track="semantic",
                        code_level="project_plus_part_name",
                        project_code=proj_code,
                        part_name=part_cn,
                    )
                )

            # 2) Track B 裸项目前缀线索（显式标明缺模具尾号）
            k_proj = (proj_code, eff_type, raw_text, "semantic_prefix")
            if k_proj not in seen_keys:
                seen_keys.add(k_proj)
                candidates.append(
                    DrawingNoCandidate(
                        raw_value=proj_code,
                        normalized_value=proj_code,
                        source_type=eff_type,
                        confidence=round(max(0.18, 0.38 + vis_penalty + (0.0 if not is_ref_context else -0.15)), 4),
                        evidence_text=f"Track B 项目号前缀(缺模具尾号，来源:{full_semantic}){vis_note}{ref_note}",
                        bbox=bbox,
                        track="semantic",
                        code_level="project_prefix_only",
                        project_code=proj_code,
                        part_name=part_cn,
                    )
                )

        # 情况 Track A (Case C)：标准工程图号正则提取（支持 CN2337-01型材、前横梁DJ2332-01、图号CN2337-01、参考图号降权）
        title_codes = list(TITLE_PROJECT_REVISION_NO_RE.finditer(repaired_upper)) if in_title or label_match else []
        for m in [*title_codes, *STRICT_DRAWING_NO_RE.finditer(repaired_upper)]:
            # 若此 span 正好是 "DJ2332前横梁型材" 中已按 Track B 拆分出的裸项目号，不重复作为 Track A 完整图号
            if any(m.start() == sp[0] and m.end() == sp[1] for sp in mixed_project_spans):
                continue

            prefix_tail = repaired_upper[: m.start()]
            if prefix_tail.endswith("/") or re.search(
                r"(?:^|[\s:：《(（,;；、])[A-Z]{1,4}/\s*[A-Z]*$", prefix_tail
            ):
                continue

            norm = normalize_drawing_no(m.group(1))
            if (
                is_noise_code(norm, allow_short_labeled=False, has_explicit_label=bool(label_match))
                or not any(ch.isdigit() for ch in norm)
            ):
                continue

            # 捕捉贴附在图号前后的零件名称线索（仅作属性标注，不改变 Track A 标准图号）
            part_hint = _detect_trailing_part_suffix(repaired_text[m.end() :])
            if not part_hint:
                m_lead_cn = re.search(r"([\u4e00-\u9fff]{2,12})$", repaired_text[: m.start()].strip())
                if m_lead_cn and not LABEL_PATTERNS.search(m_lead_cn.group(1)):
                    cand_lead = m_lead_cn.group(1)
                    if not any(cand_lead.endswith(sw) for sw in _CN_PREFIX_STOPWORDS):
                        part_hint = cand_lead

            eff_type = "title_block" if in_title and source_type not in {"cad_attribute", "cad_attdef", "ocr"} else source_type
            code_level = "full_drawing_no" if ("-" in norm or "_" in norm or "." in norm) else "project_prefix_only"
            if (
                source_type == "ocr"
                and in_title
                and ocr_grid_verified
                and not low_img_quality
                and ocr_conf >= 0.90
                and ("-" in norm or "_" in norm)
            ):
                base = 0.85
                conf = max(0.80, min(0.89, round(base * (0.94 + 0.06 * ocr_conf) + vis_penalty + ref_penalty, 4)))
                ev_c = f"标题栏旋转裁剪OCR(rot={ocr_rot}°, conf={ocr_conf:.3f}): {raw_text[:80]}{vis_note}{ref_note}"
            else:
                base = SOURCE_BASE_WEIGHTS.get(eff_type, 0.72)
                if not label_match:
                    base -= 0.06 if in_title else 0.14
                conf = max(0.20, min(0.92, base * (0.85 + 0.15 * ocr_conf) + vis_penalty + ref_penalty))
                if source_type == "ocr" and low_img_quality:
                    conf = min(conf, 0.68)
                ev_c = f"{'标题栏区域' if in_title else '图面'}正则提取: {raw_text[:80]}{vis_note}{ref_note}{low_q_note}"
            if is_ref_context:
                conf = min(conf, 0.45)

            key = (norm, eff_type, raw_text, "structured")
            if key not in seen_keys:
                seen_keys.add(key)
                candidates.append(
                    DrawingNoCandidate(
                        raw_value=m.group(1),
                        normalized_value=norm,
                        source_type=eff_type,
                        confidence=round(conf, 4),
                        evidence_text=ev_c,
                        bbox=bbox,
                        track="structured",
                        code_level=code_level,
                        part_name=part_hint,
                    )
                )

        # 情况 Track B-2：中文前缀+连字符编号（如 国轩-01、国轩A-01），仅在标题栏内或含显式标签时提取为语义候选
        if in_title or label_match:
            for m_cn in CN_PREFIX_DRAWING_NO_RE.finditer(repaired_upper):
                cn_code = normalize_drawing_no(m_cn.group(1))
                prefix_cn = re.match(r"^([\u4e00-\u9fff]+)", cn_code)
                if prefix_cn and any(sw in prefix_cn.group(1) for sw in _CN_PREFIX_STOPWORDS):
                    continue
                if len(cn_code) < 4:
                    continue
                eff_type = "title_block" if in_title and source_type not in {"cad_attribute", "cad_attdef", "ocr"} else source_type
                conf_cn = max(0.20, min(0.76, 0.74 + vis_penalty + ref_penalty))
                if is_ref_context:
                    conf_cn = min(conf_cn, 0.45)
                key_cn = (cn_code, eff_type, raw_text, "semantic_cn")
                if key_cn not in seen_keys:
                    seen_keys.add(key_cn)
                    candidates.append(
                        DrawingNoCandidate(
                            raw_value=m_cn.group(1),
                            normalized_value=cn_code,
                            source_type=eff_type,
                            confidence=round(conf_cn, 4),
                            evidence_text=f"Track B 中文前缀编码提取: {raw_text[:60]}{vis_note}{ref_note}",
                            bbox=bbox,
                            track="semantic",
                            code_level="chinese_prefix_code",
                        )
                    )

        # 情况 D：本项仅是标签（如“图号：”或“图 纸 编 号 名 称”），执行 2D 空间邻近格配对（完全脱离句柄下标依赖）
        label_remainder = raw_text[label_match.end() :].strip() if label_match else ""
        if label_match and not label_remainder and idx not in grid_resolved_labels:
            neighbors = _find_case_d_spatial_neighbors(items, idx, item, spatial_idx=spatial_idx)
            for nxt, rel_desc in neighbors:
                nxt_txt = str(nxt.get("text", "")).strip()
                cleaned_nxt = _clean_horizontal_code_spaces(nxt_txt)
                nxt_vis = bool(nxt.get("is_visible", True))
                eff_vis_ok = is_visible and nxt_vis
                eff_type = "title_block" if (in_title or nxt.get("in_title_block")) else source_type

                part_d = ""
                matched_d = ""
                m_strict_d = STRICT_DRAWING_NO_RE.search(cleaned_nxt.upper())
                if m_strict_d and not MIXED_PREFIX_PART_RE.match(cleaned_nxt.upper()):
                    cand_d = normalize_drawing_no(m_strict_d.group(1))
                    if (any(ch.isdigit() for ch in cand_d) or "-" in cand_d or "_" in cand_d) and not is_noise_code(
                        cand_d, allow_short_labeled=True, has_explicit_label=True
                    ):
                        matched_d = cand_d
                        part_d = _detect_trailing_part_suffix(cleaned_nxt[m_strict_d.end() :])
                else:
                    norm = normalize_drawing_no(nxt_txt)
                    has_code_shape = (
                        any(ch.isdigit() for ch in norm) or "-" in norm or "_" in norm
                    ) and (any(ch.isalpha() for ch in norm) or "-" in norm or "_" in norm or len(norm) >= 5)
                    if (
                        LABELED_DRAWING_NO_RE.match(norm)
                        and has_code_shape
                        and not is_noise_code(norm, allow_short_labeled=True, has_explicit_label=True)
                    ):
                        matched_d = norm

                if matched_d:
                    base_d = SOURCE_BASE_WEIGHTS.get(eff_type, 0.80) + 0.04 + ref_penalty
                    if source_type == "ocr" and in_title and ocr_grid_verified and not low_img_quality and ocr_conf >= 0.85:
                        base_d = max(base_d, 0.86)
                    if not eff_vis_ok:
                        base_d -= 0.20
                    conf_d = max(0.20, min(0.93, base_d))
                    if source_type == "ocr" and low_img_quality:
                        conf_d = min(conf_d, 0.68)
                    if is_ref_context:
                        conf_d = min(conf_d, 0.45)
                    key_d = (matched_d, eff_type, nxt_txt, "structured_d")
                    if key_d not in seen_keys:
                        seen_keys.add(key_d)
                        candidates.append(
                            DrawingNoCandidate(
                                raw_value=nxt_txt,
                                normalized_value=matched_d,
                                source_type=eff_type,
                                confidence=round(conf_d, 4),
                                evidence_text=f"{rel_desc}[{raw_text} -> {nxt_txt}]{ref_note}",
                                bbox=nxt.get("bbox") or bbox,
                                track="structured",
                                code_level="full_drawing_no",
                                part_name=part_d,
                            )
                        )
                elif CN_PREFIX_DRAWING_NO_RE.fullmatch(normalize_drawing_no(nxt_txt)):
                    norm_cn = normalize_drawing_no(nxt_txt)
                    prefix_cn = re.match(r"^([\u4e00-\u9fff]+)", norm_cn)
                    if not (prefix_cn and any(sw in prefix_cn.group(1) for sw in _CN_PREFIX_STOPWORDS)):
                        conf_cn_d = max(0.20, 0.74 + (0.0 if eff_vis_ok else -0.20) + ref_penalty)
                        if is_ref_context:
                            conf_cn_d = min(conf_cn_d, 0.45)
                        key_cn_d = (norm_cn, eff_type, nxt_txt, "semantic_cn_d")
                        if key_cn_d not in seen_keys:
                            seen_keys.add(key_cn_d)
                            candidates.append(
                                DrawingNoCandidate(
                                    raw_value=nxt_txt,
                                    normalized_value=norm_cn,
                                    source_type=eff_type,
                                    confidence=round(conf_cn_d, 4),
                                    evidence_text=f"{rel_desc}中文前缀邻格[{raw_text} -> {nxt_txt}]{ref_note}",
                                    bbox=nxt.get("bbox") or bbox,
                                    track="semantic",
                                    code_level="chinese_prefix_code",
                                )
                            )

    return candidates


def extract_candidate_from_filename(file_path: str | Path) -> Optional[DrawingNoCandidate]:
    """从原始文件名提取图号候选（低权重辅助证据）。"""
    stem = _clean_horizontal_code_spaces(Path(file_path).stem).upper()
    for m in STRICT_DRAWING_NO_RE.finditer(stem):
        norm = normalize_drawing_no(m.group(1))
        if any(ch.isdigit() for ch in norm) and not is_noise_code(norm):
            return DrawingNoCandidate(
                raw_value=m.group(1),
                normalized_value=norm,
                source_type="filename",
                confidence=SOURCE_BASE_WEIGHTS["filename"],
                evidence_text=f"原始文件名提取: {Path(file_path).name}",
                track="structured",
                code_level="full_drawing_no" if ("-" in norm or "_" in norm) else "project_prefix_only",
            )
    return None


@dataclass
class IdentityDecision:
    confirmed_drawing_no: str
    confidence: float
    method: str
    review_status: str  # auto_confirmed | pending_review | void
    candidates: List[DrawingNoCandidate]
    anomaly_flags: List[str]
    evidence: Dict[str, Any]


def resolve_drawing_identity(
    candidates: List[DrawingNoCandidate],
    *,
    all_texts: Optional[List[str]] = None,
    visible_texts: Optional[List[str]] = None,
    text_items: Optional[List[Dict[str, Any]]] = None,
    dimension_texts: Optional[List[str]] = None,
    is_frameless: bool = False,
    title_block_grid: Optional[Dict[str, Any]] = None,
    frameless_cluster_gap_ok: bool = True,
    image_quality: Optional[Dict[str, Any]] = None,
    ocr_regions: Optional[List[Dict[str, Any]]] = None,
    ai_provider: Optional[AIProvider] = None,
    task_id: Optional[str] = None,
) -> IdentityDecision:
    """融合多来源双轨候选图号；保留全部原始文字；基于 2D 标题栏格网与 OCR 质量评估分级确认。"""
    preserved_texts = [str(t) for t in (all_texts or []) if str(t).strip()]
    void_check_pool = [str(t) for t in (visible_texts if visible_texts is not None else preserved_texts)]
    void_hits = detect_void_markers(void_check_pool)
    is_void = len(void_hits) > 0

    meta_source = text_items if text_items is not None else preserved_texts
    tb_meta = extract_title_block_metadata(meta_source)
    extracted_title = str(tb_meta["extracted_title"])
    extracted_material = str(tb_meta["extracted_material"])
    material_conflict = bool(tb_meta["material_conflict"])
    is_low_img_quality = bool((image_quality or {}).get("is_low_quality", False))

    grid_info = dict(title_block_grid or {})
    grid_found = bool(grid_info.get("grid_found", False))
    grid_cells = int(grid_info.get("estimated_cells", 0) or 0)
    has_grid_evidence = bool(
        grid_info.get("has_code_label")
        or grid_info.get("has_material_label")
        or grid_info.get("has_title_or_part")
        or extracted_title
        or extracted_material
    )
    frameless_grid_verified = bool(
        is_frameless
        and grid_found
        and grid_cells >= 4
        and has_grid_evidence
        and frameless_cluster_gap_ok
    )

    if not candidates:
        flags = ["missing_no"]
        if is_frameless:
            flags.append("frameless")
            if not frameless_cluster_gap_ok:
                flags.append("frameless_uncertain")
        if is_void:
            flags.append("void_drawing")
        if material_conflict:
            flags.append("material_conflict")
        if is_low_img_quality:
            flags.append("low_image_quality")
        return IdentityDecision(
            confirmed_drawing_no="",
            confidence=0.0,
            method="deterministic",
            review_status="void" if is_void else "pending_review",
            candidates=[],
            anomaly_flags=flags,
            evidence={
                "void_hits": void_hits,
                "reason": "未在任何来源识别到有效图号候选",
                "raw_texts_preserved": preserved_texts,
                "dimension_texts": list(dimension_texts or []),
                "title_block_grid": grid_info or None,
                "frameless_grid_verified": False,
                "frameless_cluster_gap_ok": frameless_cluster_gap_ok,
                "image_quality": image_quality,
                "ocr_regions": list(ocr_regions or []),
                **tb_meta,
            },
        )

    # 聚合候选到图号桶
    buckets: Dict[str, List[DrawingNoCandidate]] = {}
    for c in candidates:
        buckets.setdefault(c.normalized_value, []).append(c)

    # 识别被子图号或混合语义标识覆盖的裸项目前缀（如 DK2406 之于 DK2406-01，或 DJ2332 之于 DJ2332前横梁型材）
    all_norms = set(buckets.keys())
    suppressed_prefixes: set[str] = set()
    for short_no in all_norms:
        short_cands = buckets[short_no]
        is_prefix_only = "-" not in short_no and "_" not in short_no
        has_longer_child = any(
            other != short_no
            and (
                other.startswith(short_no + "-")
                or other.startswith(short_no + "_")
                or (
                    other.startswith(short_no)
                    and any(c.code_level == "project_plus_part_name" for c in buckets[other])
                )
            )
            for other in all_norms
        )
        if (is_prefix_only and has_longer_child) or (
            any(c.code_level == "project_prefix_only" for c in short_cands) and len(all_norms) > 1
        ):
            suppressed_prefixes.add(short_no)

    eval_buckets = (
        {k: v for k, v in buckets.items() if k not in suppressed_prefixes}
        if suppressed_prefixes and len(buckets) > len(suppressed_prefixes)
        else buckets
    )

    scored: List[Tuple[str, float, List[DrawingNoCandidate]]] = []
    for norm, c_list in eval_buckets.items():
        max_conf = max(c.confidence for c in c_list)
        distinct_sources = {c.source_type for c in c_list}
        bonus = min(0.08, 0.03 * (len(distinct_sources) - 1))
        total = min(0.99, round(max_conf + bonus, 4))
        scored.append((norm, total, c_list))

    scored.sort(key=lambda x: x[1], reverse=True)
    top_no, top_conf, top_list = scored[0]
    top_sources = {c.source_type for c in top_list}
    ordered_candidates = sorted(candidates, key=lambda c: c.confidence, reverse=True)

    # 判断冲突（同级内部多图号分差小）
    conflict = False
    if len(scored) >= 2:
        _, sec_conf, sec_list = scored[1]
        sec_internal = any(c.source_type != "filename" for c in sec_list)
        if sec_internal and (top_conf - sec_conf < 0.14 or sec_conf >= 0.78):
            conflict = True

    ai_note: Dict[str, Any] = {}
    method = "deterministic"

    if conflict and ai_provider is not None:
        ctx = {
            "candidates": [c.to_dict() for c in candidates],
            "void_markers": void_hits,
            "instruction": "只能从 candidates 列表中选出最符合标题栏主图号的 normalized_value，如无法确定必须返回 uncertain。严禁编造新图号。",
        }
        ai_req = AIRequest(
            prompt='分析冲突的工程图号候选证据，返回 JSON：{"selected_no": "图号或uncertain", "reason": "依据"}',
            system_prompt="你是工程图纸图号核对专家，只能依据已有候选判断，绝不允许编造图号。",
            request_type="text",
            structured_context=ctx,
            task_id=task_id,
        )
        ai_resp = ai_provider.complete(ai_req)
        ai_note = {
            "status": ai_resp.status,
            "model": ai_resp.model,
            "error": ai_resp.error_message,
            "raw_content": ai_resp.content,
        }
        if ai_resp.ok and ai_resp.content:
            try:
                m_json = re.search(r"\{.*\}", ai_resp.content, re.DOTALL)
                parsed = json.loads(m_json.group(0) if m_json else ai_resp.content)
                ai_pick = normalize_drawing_no(str(parsed.get("selected_no", "")))
                if ai_pick in buckets and ai_pick != "UNCERTAIN":
                    method = "ai_text"
                    ai_note["validated_pick"] = ai_pick
                    ai_note["reason"] = parsed.get("reason", "")
                    ordered_candidates.insert(
                        0,
                        DrawingNoCandidate(
                            raw_value=ai_pick,
                            normalized_value=ai_pick,
                            source_type="ai_deepseek",
                            confidence=0.80,
                            evidence_text=f"DeepSeek 冲突辅助: {parsed.get('reason', '')}",
                            track="structured",
                            code_level="full_drawing_no",
                        ),
                    )
                else:
                    ai_note["validated_pick"] = "rejected_or_uncertain"
            except Exception as exc:
                ai_note["parse_error"] = str(exc)

    # 判断首选候选是否具备完整结构化图号资格（Track B 语义线索/裸前缀禁止直接自动确认）
    top_is_structured_full = any(
        c.track == "structured" and c.code_level == "full_drawing_no" for c in top_list
    )
    only_filename = top_sources == {"filename"}
    req_conf = 0.82 if is_frameless else 0.80
    frameless_confirmed = bool(is_frameless and frameless_grid_verified and top_conf >= req_conf)

    flags: List[str] = []
    if is_frameless and not frameless_confirmed:
        flags.append("frameless")
    if is_frameless and not frameless_cluster_gap_ok:
        flags.append("frameless_uncertain")
    if is_void:
        flags.append("void_drawing")
    if conflict:
        flags.append("conflict_candidates")
    if material_conflict:
        flags.append("material_conflict")
    if is_low_img_quality:
        flags.append("low_image_quality")

    if not top_is_structured_full:
        flags.append("semantic_incomplete_no")
    elif only_filename:
        flags.append("only_filename_evidence")
    elif not is_void and top_conf < req_conf:
        flags.append("low_confidence")

    can_auto_confirm = (
        not is_void
        and (not is_frameless or frameless_confirmed)
        and not conflict
        and not only_filename
        and not is_low_img_quality
        and top_is_structured_full
        and top_conf >= req_conf
    )

    if is_void:
        review_status = "void"
        confirmed = top_no if (not conflict and top_is_structured_full) else ""
    elif can_auto_confirm:
        review_status = "auto_confirmed"
        confirmed = top_no
    else:
        review_status = "pending_review"
        confirmed = ""

    if suppressed_prefixes and eval_buckets is not buckets:
        for c in ordered_candidates:
            if c.normalized_value in suppressed_prefixes:
                c.confidence = round(min(c.confidence, 0.38), 4)
                if "[项目前缀降权]" not in c.evidence_text:
                    c.evidence_text = f"{c.evidence_text} [项目前缀降权]"
        ordered_candidates.sort(key=lambda c: c.confidence, reverse=True)

    semantic_identity = None
    for c in ordered_candidates:
        if c.track == "semantic":
            semantic_identity = {
                "normalized_value": c.normalized_value,
                "code_level": c.code_level,
                "project_code": c.project_code,
                "part_name": c.part_name,
            }
            break

    return IdentityDecision(
        confirmed_drawing_no=confirmed,
        confidence=top_conf,
        method=method,
        review_status=review_status,
        candidates=ordered_candidates,
        anomaly_flags=flags,
        evidence={
            "void_hits": void_hits,
            "conflict": conflict,
            "only_filename_evidence": only_filename,
            "top_candidate_no": top_no,
            "top_is_structured_full": top_is_structured_full,
            "semantic_identity": semantic_identity,
            "suppressed_project_prefixes": sorted(suppressed_prefixes),
            "raw_texts_preserved": preserved_texts,
            "dimension_texts": list(dimension_texts or []),
            "title_block_grid": grid_info or None,
            "frameless_grid_verified": frameless_grid_verified,
            "frameless_cluster_gap_ok": frameless_cluster_gap_ok,
            "image_quality": image_quality,
            "ocr_regions": list(ocr_regions or []),
            **tb_meta,
            "score_ranking": [
                {
                    "drawing_no": n,
                    "score": s,
                    "tracks": sorted({c.track for c in cl}),
                    "sources": sorted({c.source_type for c in cl}),
                }
                for n, s, cl in scored
            ],
            "ai_assist": ai_note,
        },
    )
