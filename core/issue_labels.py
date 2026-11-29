"""异常码中文标签与展示文案格式化。

把审计/识别引擎内部的英文枚举统一翻译成中文，供桌面端提醒与报告使用。
内部存储仍保留原始枚举值，严禁因展示需要改写 `anomaly_flags`、
`audit_issues.issue_type` 或 evidence_json，避免破坏既有测试契约与证据链。
"""

from __future__ import annotations

import re
from typing import Any, Dict

# audit_issues.issue_type 与合成单元 anomaly_flags 共用的异常码中文标签
ISSUE_TYPE_CN: Dict[str, str] = {
    # 图库交叉核对
    "missing_file": "有账无图（台账登记但找不到图纸文件）",
    "orphan_file": "有图无账（图纸文件未在台账登记）",
    "duplicate_no": "图号重复",
    "duplicate_twin_present": "存在重复孪生文件",
    "mismatch": "图面内容与图号不符",
    "uncertain_no": "图号待确认",
    # 图号识别与审核门禁
    "missing_no": "未识别到图号",
    "semantic_incomplete_no": "图号语义不完整（仅凭线索未取得完整图号）",
    "only_filename_evidence": "仅有文件名作为图号证据",
    "conflict_candidates": "多个候选图号相互冲突",
    "low_confidence": "识别置信度偏低",
    "frameless": "无图框",
    "frameless_uncertain": "无图框归属待确认",
    # 材质 / 作废
    "material_conflict": "材质冲突（图面出现不同材质牌号）",
    "void_drawing": "疑似作废图纸",
    # 文件与解析
    "corrupted_file": "源文件损坏",
    "corrupted_output": "输出文件损坏",
    "autocad_unavailable": "AutoCAD 不可用",
    "uncertain_split_boundary": "拆分边界不确定",
    "orientation_uncertain": "图纸方向不确定",
    "low_image_quality": "扫描图像清晰度不足",
    # 独立审校
    "s2_review_blocked": "独立审校阻断",
    "s2_review_failed": "独立审校失败",
}

# 兼容别名：anomaly_flags 与 issue_type 叫法不同但含义一致
ANOMALY_CN: Dict[str, str] = dict(ISSUE_TYPE_CN)

_UNKNOWN_LABEL = "未归类异常"


def issue_type_cn(code: str) -> str:
    """把 issue_type / anomaly_flag 翻译成中文；未知码保留原值并标注。"""
    key = str(code or "").strip()
    if not key:
        return "异常"
    label = ISSUE_TYPE_CN.get(key)
    return label if label else f"{key}（{_UNKNOWN_LABEL}）"


def anomaly_cn(code: str) -> str:
    """ anomaly_flag 中文标签，与 issue_type_cn 同源。"""
    return issue_type_cn(code)


_SPLIT_LOC_RE = re.compile(
    r"^(?P<space>ModelSpace|PaperSpace)#(?P<frame>Frame\d+)"
    r"\[(?P<x1>-?\d+),(?P<y1>-?\d+),(?P<x2>-?\d+),(?P<y2>-?\d+)\]$"
)


def format_split_location(location: str) -> str:
    """把 `[ModelSpace#Frame14[x1,y1,x2,y2]]` 的英文定位串翻成中文。"""
    raw = str(location or "").strip()
    if not raw:
        return ""
    m = _SPLIT_LOC_RE.match(raw)
    if not m:
        return raw
    space_cn = "模型空间" if m.group("space") == "ModelSpace" else "图纸空间"
    return (
        f"{space_cn} 图框{m.group('frame')[5:]} "
        f"坐标({m.group('x1')},{m.group('y1')})-({m.group('x2')},{m.group('y2')})"
    )


# 材质识别出处英文枚举 → 中文展示标签
ORIGIN_ZONE_CN: Dict[str, str] = {
    "title_block": "标题栏",
    "technical_notes": "技术要求区",
    "body_text": "图面正文",
    "attribute": "属性文字",
    "cad_attribute": "CAD 属性",
    "cad_text": "CAD 文字",
    "cad_block_text": "CAD 块内文字",
    "block_text": "CAD 块内文字",
    "technical": "技术要求区",
    "filename": "文件名",
    "manual": "人工录入",
}


def origin_zone_cn(zone: str) -> str:
    """材质出处枚举中文化；未知值原样保留，避免丢失证据。"""
    key = str(zone or "").strip()
    if not key:
        return "出处未标注"
    return ORIGIN_ZONE_CN.get(key, key)


def split_location_brief(location: str) -> str:
    """材质出处用的简洁位置：只保留中文图框名，去掉冗长的图框坐标。"""
    raw = str(location or "").strip()
    if not raw:
        return ""
    m = _SPLIT_LOC_RE.match(raw)
    if not m:
        # 非标准格式：去掉中括号内的坐标块，其余保留
        return re.sub(r"\[[^\]]*\]$", "", raw).strip() or raw
    space_cn = "模型空间" if m.group("space") == "ModelSpace" else "图纸空间"
    return f"{space_cn} 图框{m.group('frame')[5:]}"


# 形如：图纸 xxx.dwg [ModelSpace#Frame14[1,2,3,4]] 触发异常: flag_a, flag_b
_DESCRIPTION_RE = re.compile(
    r"^图纸\s*(?P<file>.+?)\s*\[(?P<loc>.*)\]\s*触发异常[:：]\s*(?P<flags>.+)$"
)
_FLAG_SPLIT_RE = re.compile(r"[,，]\s*")


def format_issue_description(description: str) -> str:
    """把引擎生成的英文异常描述整句翻成中文，保留图纸名与图框坐标信息。"""
    raw = str(description or "").strip()
    if not raw:
        return ""
    m = _DESCRIPTION_RE.match(raw)
    if not m:
        # 非标准格式：逐码替换英文枚举，其余原样保留，不丢失信息
        for code in sorted(ISSUE_TYPE_CN, key=len, reverse=True):
            raw = re.sub(rf"\b{re.escape(code)}\b", ISSUE_TYPE_CN[code], raw)
        return raw
    file_name = m.group("file").strip()
    loc_cn = format_split_location(m.group("loc"))
    flags = [f.strip() for f in _FLAG_SPLIT_RE.split(m.group("flags")) if f.strip()]
    flags_cn = "、".join(anomaly_cn(flag) for flag in flags)
    loc_part = f" [{loc_cn}]" if loc_cn else ""
    return f"图纸《{file_name}》{loc_part} 触发：{flags_cn}"


def format_alert_line(issue: Dict[str, Any]) -> str:
    """首页异常提醒整行中文：类型 + 图号 + 中文描述。"""
    issue_type = str(issue.get("issue_type") or "")
    drawing_no = str(issue.get("drawing_no") or "").strip() or "未编图号"
    description = format_issue_description(str(issue.get("description") or ""))
    return f"[{issue_type_cn(issue_type)}] {drawing_no}：{description}"
