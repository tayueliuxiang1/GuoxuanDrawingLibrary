"""面向用户的错误信息与状态文案格式化。

原则：
- 完整技术原文仍写入日志、审计报告与 `deletion_manifest` 等排查材料，不丢失证据；
- 只在这层把界面上展示的异常、内部批次号、模块名、英文状态、选测标记等翻译成用户能看懂的中文；
- 不修改底层异常对象，不改变任何业务判定逻辑或数据库历史记录。
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any, Optional

# 内部批次 / 单元 / 任务标识：界面不展示，直接抹除
_INTERNAL_ID_RE = re.compile(r"\b(?:agt|u|task)_[0-9a-fA-F]{4,}\b")

# Python Traceback 与文件行号定位（仅用于界面脱敏，后台日志保留完整原文）
_TRACEBACK_HEAD_RE = re.compile(r"Traceback\s*\(most recent call last\):[\s\S]*", re.IGNORECASE)
_FILE_LINE_RE = re.compile(r'File\s+"[^"]+",\s*line\s+\d+(?:,\s*in\s+[^\n]+)?')
_MODULE_PATH_RE = re.compile(r"\b(?:apps|core|modules|tests)\.[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\b")

# Windows / POSIX 绝对路径：只保留文件名
_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s;；，。]+|/(?:Users|home|tmp|var|opt)/[^\s;；，。]+")

# 方括号形态的内部标记 / 错误码
_INTERNAL_TAG_RE = re.compile(
    r"\[(?:[A-Z][A-Z0-9_]{2,}|corrupted_output|corrupted_file|missing_no)\]"
)
_INTERNAL_ERROR_CODE_RE = re.compile(
    r"\b(?:REVIEWER_EXCEPTION|UNKNOWN_EXECUTION_STATE|COMMIT_HASH_MISMATCH|DB_RECORD_MISSING|"
    r"SIMULATED_CRASH_BEFORE_DB_COMMIT|SOURCE_PARSE_FAILED|OCR_UNAVAILABLE|NO_CANDIDATE|"
    r"AMBIGUOUS_SUBJECT|CANDIDATE_CONFLICT|IMAGE_UNREADABLE|STALE_EVIDENCE|"
    r"[A-Z][A-Z0-9]*_[A-Z0-9_]*(?:FAILED|ERROR|EXCEPTION|BLOCKED|MISMATCH|TIMEOUT))\b"
)

# 异常语句：类型名（可带模块前缀）+ 冒号后的全部细节，整体替换，避免残留半截英文。
# 业务层已经用 UserFacingError 标注「消息可直接展示」，走 friendly_exception 直通；
# 这里只负责把真正的技术性异常压成中文提示。
_EXC_LINE_RE = re.compile(
    r"(?<![\w])"
    r"((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?:Error|Exception|Expired|Warning))"
    r"(?:\s*:\s*[^\n;；]*)?"
)

_EXC_MESSAGE_MAP = {
    "NameError": "内部处理模块未正确加载，请重启程序后重新导入",
    "AttributeError": "内部处理模块未正确加载，请重启程序后重新导入",
    "TimeoutExpired": "处理超时，请检查源文件后重试",
    "FileNotFoundError": "找不到所需文件，请检查文件是否已被移动或删除",
    "PermissionError": "没有文件访问权限，请检查目录权限或以管理员身份运行",
    "OperationalError": "数据库操作失败，请稍后重试",
    "UnicodeDecodeError": "文件内容编码无法识别，请确认文件未损坏",
    "ValueError": "输入内容格式不正确，请检查后重试",
    "TypeError": "输入内容类型不正确，请检查后重试",
    "KeyError": "缺少必要的数据字段，请检查源文件",
    "IndexError": "数据内容不完整，请检查源文件",
    "RuntimeError": "处理过程中发生错误，请重试",
    "OSError": "文件读写失败，请检查文件是否被占用",
    "Exception": "处理失败，请重试",
    "Warning": "处理时出现提示，请检查结果",
}

# 业务错误文案：整体替换括号内或句中的技术原因
_BUSINESS_PATTERNS = (
    (re.compile(r"拆分后\s*DWG\s*完整性校验失败", re.IGNORECASE), "图纸拆分未生成有效的独立图纸文件"),
    (re.compile(r"AutoCAD\s*2027\s*无法正常打开或导出\s*DXF.*", re.IGNORECASE), "源文件无法被 CAD 打开，可能已损坏"),
    (re.compile(r"database is locked", re.IGNORECASE), "数据库正被其它程序占用，请稍后重试"),
    (re.compile(r"codec can't decode|拼写检查失败", re.IGNORECASE), "文件内容编码无法识别，请确认文件未损坏"),
    (
        re.compile(r"M3\s*声明与独立审校不一致[^:：]*[:：]\s*.*?(?:材质|牌号|热处理)[^\n;；]*", re.IGNORECASE),
        "自动识别结果与独立校验结果不一致，请核对图纸材质",
    ),
    (
        re.compile(r"M3\s*声明与独立审校不一致[^:：]*[:：]\s*.*?(?:图号|候选)[^\n;；]*", re.IGNORECASE),
        "自动识别结果与独立校验结果不一致，请核对图纸图号",
    ),
    (
        re.compile(r"M3\s*声明与独立审校不一致[^\n;；]*", re.IGNORECASE),
        "自动识别结果与独立校验结果不一致，请人工核对",
    ),
    (
        re.compile(r"M3\s*声明图号[^\n;；]*未在原件结构化提取[^\n;；]*", re.IGNORECASE),
        "自动识别图号与图纸原文提取结果不一致，请核对图纸图号",
    ),
    (
        re.compile(r"M3\s*声明图号[^\n;；]*与独立首选图号[^\n;；]*不一致[^\n;；]*", re.IGNORECASE),
        "自动识别图号与独立校验结果不一致，请核对图纸图号",
    ),
    (
        re.compile(r"Fail-closed\s*[:：]\s*", re.IGNORECASE),
        "校验未通过：",
    ),
    (
        re.compile(r"Agent\s*阶段1拆分识别\s*(?:[（(]\s*(?:gui_import_page|gui_review_import)\s*[）)])?", re.IGNORECASE),
        "图纸拆分与识别",
    ),
    (
        re.compile(r"[（(]\s*(?:gui_import_page|gui_review_import)\s*[）)]", re.IGNORECASE),
        "",
    ),
    (
        re.compile(r"M3\s*声明", re.IGNORECASE),
        "自动识别结果",
    ),
    (
        re.compile(r"S2\s*独立只读审校|S2\s*独立审校|S2\s*Reviewer|IndependentDrawingReviewer", re.IGNORECASE),
        "独立校验",
    ),
    (
        re.compile(r"独立只读审校员\s*\(Reviewer\)|LocalFirstDrawingAgent", re.IGNORECASE),
        "智能处理",
    ),
)

# 内部标记 / 英文状态词 → 中文（使用严格边界，避免误伤图号 GX-FAIL-01 或型号 6061-T6）
_TOKEN_MAP = {
    "corrupted_output": "拆分产物异常",
    "corrupted_file": "源文件异常",
    "missing_no": "图号未识别",
    "frameless": "无图框图纸",
    "frameless_uncertain": "无图框定位不确定",
    "FramelessCluster": "无图框图纸聚类",
    "ModelSpace": "模型空间",
    "PaperSpace": "图纸空间",
    "material_variants": "材质变体",
    "PIPELINE_ERROR": "处理流程异常",
    "FILE_OPEN": "文件打开失败",
    "ENV_CHECK": "环境检查未通过",
    "pending_review": "待审核",
    "review_blocked": "审校阻断",
    "needs_reconcile": "待人工核对",
    "auto_confirmed": "自动预确认",
    "partial_blocked": "部分阻断",
    "needs_human_review": "待人工审核",
    "NOT TESTED": "未验证",
    "NOT_TESTED": "未验证",
    "NOT_INSTALLED": "未安装",
    "UNCONFIRMED": "待确认",
    "__UNCONFIRMED__": "待确认",
    "SKIPPED": "已跳过",
    "UNKNOWN": "未知",
    "PENDING": "待处理",
    "BLOCKED": "阻断",
    "FAILED": "失败",
    "FAIL": "失败",
    "PASS": "通过",
    "READY_VERIFIED": "已验证就绪",
    "MISSING_CONTRACT": "缺少基准契约",
}

_STATUS_MAP = {
    "pass": "通过",
    "fail": "失败",
    "failed": "失败",
    "blocked": "阻断",
    "pending": "待处理",
    "pending_review": "待审核",
    "unconfirmed": "待确认",
    "__unconfirmed__": "待确认",
    "unknown": "未知",
    "skipped": "已跳过",
    "not tested": "未验证",
    "not_tested": "未验证",
    "needs_reconcile": "待人工核对",
    "review_blocked": "审校阻断",
    "reviewing": "校验中",
    "auto_confirmed": "自动预确认",
    "confirmed": "已确认",
    "approved": "已正式入库",
    "rejected": "已驳回",
    "void": "已作废",
    "suspected_void": "疑似作废",
    "valid": "有效",
    "superseded": "旧版归档",
    "completed": "已完成",
    "running": "处理中",
    "cancelled": "已取消",
    "canceled": "已取消",
    "needs_human_review": "待人工审核",
    "partial_blocked": "部分阻断",
    "active": "可用",
    "inactive": "停用",
    "archived": "已归档",
    "success": "成功",
    "fallback": "已降级本地",
    "budget_blocked": "已达预算上限",
    "not_configured": "未配置",
    "not_installed": "未安装",
    "ready_verified": "已验证就绪",
    "missing_contract": "缺少基准契约",
    "open": "待处理",
    "ignored": "已忽略",
    "fixed": "已处理",
}


def friendly_status(status: Any, *, default: str = "-") -> str:
    """将数据库/任务/校验英文状态码转换为中文展示文案（仅用于显示层）。"""
    raw = str(status or "").strip()
    if not raw:
        return default
    norm = raw.lower()
    return _STATUS_MAP.get(norm, raw)


def friendly_task_title(title: Any) -> str:
    """将任务标题中的内部模块/来源标识转换为简洁中文。"""
    raw = str(title or "").strip()
    if not raw:
        return "图纸处理任务"
    text = raw
    text = re.sub(
        r"Agent\s*阶段1拆分识别\s*(?:[（(]\s*(?:gui_import_page|gui_review_import)\s*[）)])?",
        "图纸拆分与识别",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"[（(]\s*(?:gui_import_page|gui_review_import)\s*[）)]", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^\s*Agent\s+", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s{2,}", " ", text).strip(" \t:：")
    return text or "图纸处理任务"


def friendly_task_stage(stage: Any) -> str:
    """将任务阶段文本中的 S1/S2/S3/英文状态转换为中文。"""
    raw = str(stage or "").strip()
    if not raw:
        return "-"
    exact = {
        "已完成": "已完成",
        "等待处理": "等待中",
        "待处理": "待处理",
        "S1 暂存区拆分与多源图号识别": "正在拆分与识别图纸",
        "S1 暂存完成，等待 S2 独立只读审校": "拆分暂存完成，等待独立校验",
        "已创建后台拆分与识别任务": "已创建后台拆分与识别任务",
    }
    if raw in exact:
        return exact[raw]
    text = raw
    text = re.sub(r"^S1\s*正在拆分\s*", "正在拆分 ", text)
    text = re.sub(r"S2\s*独立只读审校|S2\s*独立审校", "独立校验", text)
    text = re.sub(r"\bS[0-4]\b\s*", "", text)
    return friendly_error(text, max_len=120) or raw


def friendly_task_summary(summary: Any) -> str:
    """将历史任务摘要中的内部术语转为清晰中文展示（不修改底层数据库）。"""
    raw = str(summary or "").strip()
    if not raw:
        return "-"
    m_done = re.match(
        r"^拆分与独立审校完成[:：]\s*(\d+)\s*份图纸[，,]\s*异常/待审\s*(\d+)\s*项$",
        raw,
    )
    if m_done:
        return f"{m_done.group(1)} 幅图纸｜异常及待审核：{m_done.group(2)} 项"

    m_part = re.match(
        r"^拆分与独立审校部分完成[:：]\s*通过待审\s*(\d+)\s*份[，,]\s*阻断\s*(\d+)\s*份",
        raw,
    )
    if m_part:
        return f"通过待审 {m_part.group(1)} 幅｜阻断 {m_part.group(2)} 幅"

    m_s1 = re.match(r"^S1\s*暂存拆分\s*(\d+)\s*份单元", raw)
    if m_s1:
        return f"已暂存拆分 {m_s1.group(1)} 幅图纸，等待独立校验"

    m_s3_all = re.match(r"^S3\s*完成落盘.*?（共\s*(\d+)\s*份）$", raw)
    if m_s3_all:
        return f"已完成结果保存与核验（共 {m_s3_all.group(1)} 幅）"

    m_s3_part = re.match(r"^S3\s*部分完成落盘.*?（通过待审\s*(\d+)\s*份[，,]\s*阻断\s*(\d+)\s*份）$", raw)
    if m_s3_part:
        return f"部分完成结果保存与核验（通过待审 {m_s3_part.group(1)} 幅，阻断 {m_s3_part.group(2)} 幅）"

    text = raw
    text = text.replace("PendingReview", "待审核暂存区")
    text = re.sub(r"（已分别路由至\s*待审核暂存区\s*与\s*blocked）", "（已转入待审核与异常隔离区）", text)
    text = re.sub(r"S2\s*独立审校裁决[:：]\s*", "独立校验结果：", text)
    text = re.sub(r"S2\s*独立审校阻断[^:：]*[:：]\s*", "独立校验未通过：", text)
    text = re.sub(r"S2\s*阻断落盘[，,]\s*", "独立校验阻断，", text)
    return friendly_error(text, max_len=200) or raw


def _mask_path(text: str) -> str:
    def repl(m: re.Match[str]) -> str:
        raw = m.group(0)
        try:
            name = Path(raw.replace("//", "/")).name
        except Exception:
            name = ""
        return name or "相关文件"

    return _PATH_RE.sub(repl, text)


def friendly_error(value: Any, *, max_len: int = 240) -> str:
    """把任意错误对象/文本转成用户可读中文；返回空串表示没有错误。"""
    if value is None:
        return ""
    text = str(value).strip()
    if not text or text.lower() in ("none", "null", "unknown"):
        return ""

    # 0) 审校阻断语句统一走专用格式化，避免技术位置标记外泄
    if "拆分失败单元拦截" in text:
        return friendly_reason(text, max_len=max_len)

    # 0.5) 剥离 Python 堆栈跟踪，避免向普通用户展示堆栈和源码路径
    if "Traceback (most recent call last):" in text:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        # 优先取最后一行异常摘要交给 _EXC_LINE_RE 翻译，找不到则给通用提示
        last_line = lines[-1] if lines else ""
        text = _TRACEBACK_HEAD_RE.sub("", text).strip()
        if not text:
            text = last_line or "处理过程中发生内部错误，请重试"
    text = _FILE_LINE_RE.sub("", text)

    # 1) 业务文案整体替换（先于异常类名，避免英文原因残留）
    for pattern, replacement in _BUSINESS_PATTERNS:
        text = pattern.sub(replacement, text)

    # 2) 异常语句整体替换：类名 + 细节 → 纯中文，不留半截异常名
    def _exc_repl(m: re.Match[str]) -> str:
        qualified = m.group(1)
        simple = qualified.rsplit(".", 1)[-1]
        return _EXC_MESSAGE_MAP.get(qualified) or _EXC_MESSAGE_MAP.get(simple) or "处理失败，请重试"

    text = _EXC_LINE_RE.sub(_exc_repl, text)

    # 3) 脱敏内部标识、模块路径、路径、技术标记、内部错误码
    text = _INTERNAL_ID_RE.sub("", text)
    text = _MODULE_PATH_RE.sub("内部处理模块", text)
    text = _mask_path(text)
    text = _INTERNAL_TAG_RE.sub("处理流程异常", text)
    text = _INTERNAL_ERROR_CODE_RE.sub("处理异常", text)

    # 4) 内部标记与状态词中文化（不误伤带连字符的图号或材质牌号）
    for token in sorted(_TOKEN_MAP, key=len, reverse=True):
        cn = _TOKEN_MAP[token]
        text = re.sub(
            rf"(?<![A-Za-z0-9_-]){re.escape(token)}(?![A-Za-z0-9_-])",
            cn,
            text,
        )

    # 5) 合并重复表述
    text = re.sub(r"独立校验(?:\s*独立校验)+", "独立校验", text)
    text = re.sub(r"独立审校(?:\s*独立审校)+", "独立审校", text)
    text = re.sub(r"\s*\b(?:gui_import_page|gui_review_import)\b\s*", "", text, flags=re.IGNORECASE)

    # 6) 兜底清理：残留英文异常头与空括号碎片
    text = re.sub(r"\b(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?:Error|Exception|Expired)\s*:\s*", "处理失败：", text)
    text = re.sub(r"（\s*）|\(\s*\)|\[\s*\]", "", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" \t:：;；,，[]")

    if max_len > 0 and len(text) > max_len:
        text = text[:max_len].rstrip() + "…"
    return text


def friendly_reason(value: Any, *, max_len: int = 160) -> str:
    """格式化审校阻断原因：保留文件名与中文原因，折叠技术位置标记。"""
    raw = str(value or "").strip()
    if not raw:
        return ""

    # 标准格式：损坏/拆分失败单元拦截: <文件名> [<技术位置>] (<中文原因>)
    if "拆分失败单元拦截" in raw:
        body = re.sub(r"^.*?拆分失败单元拦截\s*[:：]\s*", "", raw, count=1)

        detail = ""
        lp = max(body.rfind("("), body.rfind("（"))
        rp = max(body.rfind(")"), body.rfind("）"))
        if lp >= 0 and rp > lp:
            detail = body[lp + 1:rp].strip()
            body = body[:lp].strip()

        # 去掉方括号位置标记（只取标记前的文件名）
        lb = body.find("[")
        if lb >= 0:
            body = body[:lb].strip()

        name = body.strip(" \t:：，,")
        detail_cn = friendly_error(detail, max_len=0)
        if name and detail_cn:
            text = f"{name}：{detail_cn}"
        elif name:
            text = f"{name}：拆分未通过"
        else:
            text = detail_cn or "拆分未通过"
    else:
        text = friendly_error(raw, max_len=0)

    if max_len > 0 and len(text) > max_len:
        text = text[:max_len].rstrip() + "…"
    return text


def friendly_reasons(values: Any, *, max_len: int = 240) -> str:
    if isinstance(values, (list, tuple, set)):
        parts = [friendly_reason(v, max_len=90) for v in values]
    else:
        parts = [friendly_reason(values, max_len=max_len)]
    return "；".join(p for p in parts if p)


def friendly_run_id(run_id: Optional[str]) -> str:
    """界面上不再暴露 agt_xxx 内部批次号。"""
    rid = str(run_id or "").strip()
    return "当前批次" if rid else ""


def explain_failure(reason: str, *, next_step: str = "") -> str:
    """把一条失败原因整理成「发生了什么 / 原因 / 下一步」纯文本三段式。

    技术细节仍由日志与审计保留，这里只展示操作员能直接行动的信息。
    """
    raw = html.unescape(str(reason or "")).strip()
    if not raw:
        return ""
    # DISPIMG 的内部 ID 和单元格坐标属于排查细节，摘要里换成业务语义。
    raw = re.sub(r"=?DISPIMG\(\s*['\"][^'\"]+['\"]\s*,\s*\d+\s*\)",
                 "DISPIMG(截面图)", raw)
    raw = re.sub(r"Sheet\d*![A-Z]+\d+", "截面图单元格", raw)
    lowered = raw.lower()
    if any(token in raw for token in ("没有同类别旧版本", "新增角色")):
        cause = "当前文件类别在库里没有可替换的旧版本。"
        step = next_step or "这类文件应按「新增角色」走普通入库，不要点替换。"
    elif "没有可恢复的旧版本记录" in raw:
        cause = "这次替换只把库里没有记录的同名旧图移进了归档，没有生成可回退的旧版本。"
        step = next_step or "到「已替换文档」按归档文件名手工取回；之后再替换就会留下可恢复的旧版本。"
    elif any(token in raw for token in ("替换需要唯一同模具编号", "不追加或猜测目标")):
        cause = "总账里这个模具编号不是唯一一行（0 行或多行），替换无法确定该改哪一行。"
        step = next_step or "到「当前总账」按模具编号查找：没有就重新导入索引；多行先核对归属再重试。"
    elif any(token in raw for token in ("多条同图号", "多条记录", "总账重号", "重号归属", "ambiguous")):
        cause = "同一图号在总账中存在多行，程序无法判断哪一行属于当前图纸。"
        step = next_step or "到「当前总账」核对归属后，回到本页重试。"
    elif any(token in raw for token in ("旧单元格内容变化", "禁止写回")):
        cause = "当前 Excel 与建索引时记录的内容不一致，程序按安全规则拒绝覆盖。"
        step = next_step or "关闭 Excel 后重新导入当前总账，确认是最新版再重试。"
    elif any(token in raw for token in ("规则冲突", "工程规则", "MAT-", "ID-", "VOID-", "ROLE-")):
        cause = "图纸信息与总账或工程规则不一致，继续入库会写错总账。"
        step = next_step or "核对右侧冲突项，确认无误后按提示放行。"
    elif any(token in raw for token in ("缺失", "找不到", "文件不存在", "not found")):
        cause = "关联的文件位置发生变化或文件已被移走。"
        step = next_step or "检查正式库/暂存目录中的对应文件后重试。"
    elif any(token in raw for token in ("占用", "权限", "拒绝访问", "locked", "permission")):
        cause = "文件正被 Excel/CAD 等程序占用，或当前账号没有写入权限。"
        step = next_step or "关闭占用该文件的程序后重试。"
    elif any(token in raw for token in ("总账", "excel", "xls", "写回")):
        cause = "原 Excel 总账无法在当前状态下安全写回。"
        step = next_step or "确认总账未被其他程序打开，再重试。"
    elif lowered.startswith("inconclusive") or "无法判断" in raw:
        cause = "证据不足，程序按安全规则拒绝自动放行。"
        step = next_step or "补充人工核对后再提交。"
    else:
        cause = "当前操作未满足安全或业务规则。"
        step = next_step or "按下方提示修正输入后重试；技术详情已写入日志。"

    # 界面层按纯文本展示，不做 HTML 转义，避免把 ' / " 显示成 &#x27; / &quot;。
    return (
        f"发生了什么：{raw}\n"
        f"原因：{cause}\n"
        f"下一步：{step}"
    )


def friendly_exception(exc: BaseException | None) -> str:
    """带异常类型名时优先按类型给出可读提示。

    业务层主动抛出的 UserFacingError 消息已是清晰中文，直接透传正文
    （仍经一次纯文本脱敏，防止夹带路径/内部标识）；其余异常按类型映射。
    """
    if exc is None:
        return ""
    from core.user_facing_error import UserFacingError

    if isinstance(exc, UserFacingError):
        # 不加 "ValueError:" 类型前缀，避免 _EXC_LINE_RE 把它替换成通用提示；
        # friendly_error 对纯中文幂等，只清理可能混入的技术串。
        return friendly_error(str(exc))
    return friendly_error(f"{type(exc).__name__}: {exc}")
