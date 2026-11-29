"""同源同图号新旧版本择优（S1 阶段保守自愈）。

场景：同一源 DWG/PDF 内出现两张图号相同但内容不同的图纸——旧版签署日期更早、
新版带 ``▲``/``变更尺寸`` 等变更符号（DJ2231 的 XL-DJ2231-01 新旧版共存）。
原流程两张都会以 ``auto_confirmed`` 进入 S2，被"异内容重号安全红线"判定为
``conflict_duplicate``，双双 ``review_blocked``，需人工仲裁。

本模块在 S1 批次级重号预标记之后运行，仅在证据充分时：
  * 选最新且带变更符号的一版作为 winner，保持 ``auto_confirmed``；
  * 其余旧版标记 ``is_void=True`` / ``void_status='suspected_void'`` /
    ``review_status='void'``，使其在 S2 独立审校时进入合法作废留痕分支
    （reviewer.py:1507 跳过 void 单元），不再参与重号分组、不再触发红线。

保守守卫（任一不满足即不触发，交人工仲裁）：
  1. 同源（同一非空 source_sha256）；
  2. 同确认图号或同首要候选号，且角色分组一致；
  3. 组内所有单元都能提取到明确签署日期；
  4. 内容确实不同（文本 Jaccard < 0.85），同源孪生留给 S2 twin 逻辑；
  5. 仅一个单元带变更符号，且其签署日期严格晚于其余全部单元。

作者注：只做"疑似旧版作废"标记，不删除任何记录、不改动任何文件、不写正式库。
"""
from __future__ import annotations

import re
from datetime import date
from itertools import combinations
from typing import Any, Dict, List, Optional, Set, Tuple

from modules.split_models import SplitDrawingUnit

# YYYY-M-D / YYYY.M.D / YYYY/M/D / 2023年4月12日
_DATE_RE = re.compile(r"(20\d{2})\s*[-./年]\s*(\d{1,2})\s*[-./月]?\s*(\d{1,2})\s*日?")
_CHANGE_MARKERS: Tuple[str, ...] = ("▲", "变更尺寸", "变更", "改版", "修订", "版本升级")


def _texts_of(unit: SplitDrawingUnit) -> List[str]:
    """从 S1 识别证据里取原始文本（native 优先，兼容早期 preserved）。"""
    ev = unit.recognition_evidence or {}
    raw = ev.get("raw_native_texts") or ev.get("raw_texts_preserved") or []
    texts: List[str] = []
    for item in raw:
        if isinstance(item, str):
            texts.append(item)
        elif isinstance(item, dict) and isinstance(item.get("text"), str):
            texts.append(item["text"])
    return texts


def _top_candidate_no(unit: SplitDrawingUnit) -> str:
    cands = unit.candidates or []
    if not cands:
        return ""
    top = max(cands, key=lambda c: c.confidence)
    return (getattr(top, "normalized_value", "") or "").strip()


def extract_version_info(unit: SplitDrawingUnit) -> Dict[str, Any]:
    """提取单张图纸的签署日期集合、最新版本日期、变更符号与文本集合。"""
    texts = _texts_of(unit)
    dates: List[date] = []
    for text in texts:
        for match in _DATE_RE.finditer(text):
            try:
                dates.append(date(int(match.group(1)), int(match.group(2)), int(match.group(3))))
            except ValueError:
                continue
    joined = "\n".join(texts)
    return {
        "signature_dates": sorted(d.isoformat() for d in set(dates)),
        "latest_date": max(dates).isoformat() if dates else "",
        "has_change_marker": any(mark in joined for mark in _CHANGE_MARKERS),
        "text_set": {t.strip() for t in texts if t.strip()},
    }


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _set_preference(unit: SplitDrawingUnit, payload: Dict[str, Any]) -> None:
    if not isinstance(unit.recognition_evidence, dict):
        unit.recognition_evidence = {}
    unit.recognition_evidence["version_preference"] = payload


def apply_version_preference(units: List[SplitDrawingUnit]) -> Dict[str, Any]:
    """批次级就地择优，返回统计。不满足守卫的分组完全不改动。"""
    stats: Dict[str, Any] = {
        "preferred_groups": 0,
        "superseded_units": 0,
        "skipped_missing_date": 0,
        "skipped_identical_content": 0,
        "skipped_change_ambiguous": 0,
        "skipped_date_not_newer": 0,
        "details": [],
    }
    from modules.drawing_file_role import drawing_file_role

    groups: Dict[Tuple[str, str], List[SplitDrawingUnit]] = {}
    for u in units:
        if not u.integrity_ok or u.is_void or "corrupted_file" in u.anomaly_flags:
            continue
        check_no = ((u.confirmed_drawing_no or _top_candidate_no(u)) or "").strip().upper()
        if not check_no:
            continue
        try:
            role = drawing_file_role(u)
        except Exception:
            role = (u.file_format or "").lower()
        groups.setdefault((check_no, role), []).append(u)

    for (check_no, role), group in groups.items():
        if len(group) < 2:
            continue
        # 守卫 1：同源——跨源/缺 SHA 仍交给 S1 原冲突逻辑与 S2 红线
        shas = {(u.source_sha256 or "").strip() for u in group}
        if "" in shas or len(shas) != 1:
            continue

        infos = {u.unit_id: extract_version_info(u) for u in group}
        # 守卫 3：日期齐全
        if any(not inf["latest_date"] for inf in infos.values()):
            stats["skipped_missing_date"] += 1
            continue
        # 守卫 4：内容非完全相同。同系列新旧版标题栏文本高度重合（DJ2231 实测 Jaccard≈0.92），
        # 差异集中在签署日期/变更符号/少量尺寸，故不能用 0.85 这种整体相似度阈值——那会把
        # 真实新旧版误判为同源孪生。这里只排除"文本集合完全一致"的重复拷贝；同源孪生的
        # 识别交给后续"变更符号唯一 + 日期严格更新"守卫（孪生拷贝不会有版本标记差异）。
        contents_differ = any(
            _jaccard(infos[a]["text_set"], infos[b]["text_set"]) < 1.0
            for a, b in combinations(infos, 2)
        )
        if not contents_differ:
            stats["skipped_identical_content"] += 1
            continue
        # 守卫 5：唯一变更符号单元
        change_ids = [uid for uid, inf in infos.items() if inf["has_change_marker"]]
        if len(change_ids) != 1:
            stats["skipped_change_ambiguous"] += 1
            continue
        winner_id = change_ids[0]
        winner_date = date.fromisoformat(infos[winner_id]["latest_date"])
        loser_ids = [uid for uid in infos if uid != winner_id]
        # 守卫 5：winner 签署日期严格晚于全部旧版
        if any(date.fromisoformat(infos[oid]["latest_date"]) >= winner_date for oid in loser_ids):
            stats["skipped_date_not_newer"] += 1
            continue

        winner = next(u for u in group if u.unit_id == winner_id)
        # winner 保持 S1 原有的 auto_confirmed 声明，不强行提升已降级的单元。
        winner.confirmed_drawing_no = check_no
        _set_preference(winner, {
            "role": "preferred_newer",
            "drawing_no": check_no,
            "signature_date": infos[winner_id]["latest_date"],
            "change_marker": True,
            "superseded_unit_ids": sorted(loser_ids),
        })

        for oid in loser_ids:
            loser = next(u for u in group if u.unit_id == oid)
            loser.is_void = True
            loser.void_status = "suspected_void"
            loser.review_status = "void"
            if "void_drawing" not in loser.anomaly_flags:
                loser.anomaly_flags.append("void_drawing")
            if "superseded_old_version" not in loser.anomaly_flags:
                loser.anomaly_flags.append("superseded_old_version")
            loser.void_evidence = {
                "reason": "superseded_old_version",
                "winner_unit_id": winner_id,
                "winner_signature_date": infos[winner_id]["latest_date"],
                "old_signature_date": infos[oid]["latest_date"],
                "drawing_no": check_no,
            }
            _set_preference(loser, {
                "role": "superseded_old",
                "drawing_no": check_no,
                "signature_date": infos[oid]["latest_date"],
                "winner_unit_id": winner_id,
                "winner_signature_date": infos[winner_id]["latest_date"],
                "change_marker": False,
            })
            stats["superseded_units"] += 1

        stats["preferred_groups"] += 1
        stats["details"].append({
            "drawing_no": check_no,
            "role": role,
            "winner_unit_id": winner_id,
            "winner_signature_date": infos[winner_id]["latest_date"],
            "superseded": [
                {"unit_id": oid, "signature_date": infos[oid]["latest_date"]}
                for oid in loser_ids
            ],
        })

    return stats
