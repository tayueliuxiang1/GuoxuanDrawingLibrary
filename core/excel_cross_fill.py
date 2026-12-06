"""跨表补数与自动核对纯业务引擎（无 UI 依赖，可在 CI 中离线运行）。

对外入口：
- :func:`list_sheets` / :func:`detect_headers`：桌面端配置文件选择辅助。
- :func:`build_lookup_dict`：外部表格多页签独立配置 → 对照字典。
- :func:`build_lookup_from_library`：当前国轩图库只读记录 → 对照字典。
- :func:`resolve_value`：三种主键匹配模式下的单键取值。
- :func:`run_csv_engine` / :func:`run_excel_engine`：双引擎无损写入与全量核对。
- :func:`execute_cross_fill`：按目标文件后缀自动分派。
- :func:`export_audit_excel`：导出 6 页签完整核对报告。

设计约束：
1. 不导入 PySide6，不修改源表；Excel 引擎只在输出副本上写回。
2. ``xlwings`` / ``pythoncom`` 全部延迟导入，无 Excel 的机器仍可跑 CSV 与单测。
3. 不依赖 pandas（项目 .venv 未声明 pandas），读取使用 openpyxl / xlrd / csv 标准库。
"""

from __future__ import annotations

import csv
import ctypes
import json
import math
import os
import re
import shutil
import stat
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from core.com_teardown import release_com_app, safe_uninitialize

MATCH_EXACT = "exact"
MATCH_IGNORE_CASE_SYMBOL = "ignore_case_symbol"
MATCH_CONTAINS = "contains"
MATCH_MODES = (MATCH_EXACT, MATCH_IGNORE_CASE_SYMBOL, MATCH_CONTAINS)

WRITE_INSERT_RIGHT = "insert_right"
WRITE_FILL_EXISTING = "fill_existing"

CSV_SHEET = "__CSV__"
DEFAULT_NUMBER_PATTERN = r"[-+]?\d+(?:\.\d+)?"
FORMULA_ERROR_TOKENS = ("#REF!", "#VALUE!", "#DIV/0!", "#NAME?", "#N/A", "#NULL!", "#NUM!", "#SPILL!", "#CALC!")

ProgressCb = Optional[Callable[[str], None]]


def _progress(cb: ProgressCb, message: str) -> None:
    if cb:
        cb(str(message))


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        if math.isnan(value):
            return ""
        if value.is_integer():
            return str(int(value))
    return str(value).strip()


def _header_key(value: Any) -> str:
    text = _cell_text(value).replace("（", "(").replace("）", ")")
    return re.sub(r"[\s_\-()（）]+", "", text).lower()


def _dict_of(row: Any) -> Dict[str, Any]:
    return dict(row) if hasattr(row, "keys") else dict(row or {})


def _rows_of(value: Any) -> List[List[Any]]:
    """将 openpyxl/xlwings 的 tuple-of-tuple 结果统一为 list-of-list。"""
    if value is None:
        return []
    if isinstance(value, (tuple, list)):
        return [list(r) if isinstance(r, (tuple, list)) else [r] for r in value]
    return [[value]]


def _padding(rows: List[List[Any]], width: int) -> List[List[Any]]:
    return [list(r) + [None] * max(0, width - len(r)) for r in rows]


def _read_csv_rows(path: Path) -> List[List[str]]:
    last_error: Optional[Exception] = None
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            with path.open("r", encoding=encoding, newline="") as handle:
                return [list(r) for r in csv.reader(handle)]
        except UnicodeDecodeError as exc:
            last_error = exc
    raise ValueError(f"CSV 编码无法识别（已尝试 utf-8-sig/utf-8/gb18030/gbk）: {last_error}")


def list_sheets(src_path: str | Path) -> List[str]:
    """列出源表可选页签；CSV 返回单一逻辑页签 :data:`CSV_SHEET`。"""
    path = Path(src_path).expanduser().resolve()
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return [CSV_SHEET]
    if suffix == ".xls":
        import xlrd  # 延迟导入：仅在真正读取旧格式时加载

        book = xlrd.open_workbook(str(path))
        return list(book.sheet_names())
    if suffix in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook

        book = load_workbook(path, read_only=True, data_only=True)
        try:
            return list(book.sheetnames)
        finally:
            book.close()
    raise ValueError(f"不支持的表格格式: {path.suffix}")


def read_table_rows(src_path: str | Path, sheet: str = "") -> List[List[Any]]:
    """按原始行序读取表格全部单元格值（1:1 保留行列，不做表头推断）。"""
    path = Path(src_path).expanduser().resolve()
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return _read_csv_rows(path)
    if suffix == ".xls":
        import xlrd

        book = xlrd.open_workbook(str(path))
        target = book.sheet_by_name(sheet) if sheet and sheet in book.sheet_names() else book.sheet_by_index(0)
        return [[target.cell_value(r, c) for c in range(target.ncols)] for r in range(target.nrows)]
    if suffix in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook

        book = load_workbook(path, read_only=True, data_only=True)
        try:
            names = list(book.sheetnames)
            target = book[sheet] if sheet in names else book[names[0]]
            rows = [list(r) for r in target.iter_rows(values_only=True)]
            width = max((len(r) for r in rows), default=0)
            return _padding(rows, width)
        finally:
            book.close()
    raise ValueError(f"不支持的表格格式: {path.suffix}")


def detect_headers(src_path: str | Path, sheet: str = "", header_row: int = 1) -> List[str]:
    """返回指定表头行的列名，供桌面端下拉/预填使用。"""
    rows = read_table_rows(src_path, sheet)
    idx = max(1, int(header_row)) - 1
    if idx >= len(rows):
        return []
    return [_cell_text(v) for v in rows[idx]]


_HEADER_ALIASES: Dict[str, Tuple[str, ...]] = {
    "key": ("图号", "图纸编号", "图样代号", "代号", "编号", "drawingno", "dwgno", "no"),
    "value": ("材质", "材料", "总宽", "总高", "宽度", "高度", "图纸名称", "图名", "material", "width", "height", "title"),
    "priority": ("状态", "优先级", "阶段", "priority", "status"),
}


def _make_writable(path: Path) -> None:
    """清除目标副本上的只读位，避免 Excel COM 以只读打开导致保存静默失效。"""
    if not path.exists():
        return
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    if os.name == "nt":
        try:
            attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
            if attrs != -1 and (attrs & 0x1):
                ctypes.windll.kernel32.SetFileAttributesW(str(path), attrs & ~0x1)
        except Exception:
            pass


def resolve_column(
    header: Sequence[Any],
    spec: Any,
    role: str,
    *,
    allow_alias: bool = True,
    allow_fuzzy: bool = True,
) -> Optional[int]:
    """按「列号 / 列名 / 同义词」把用户配置解析成 1-based 实际列号。"""
    if spec is None or spec == "":
        return None
    headers = [_cell_text(v) for v in header]
    if isinstance(spec, int):
        return spec if 1 <= spec <= len(headers) else None
    text = _cell_text(spec)
    if text.isdigit():
        idx = int(text)
        return idx if 1 <= idx <= len(headers) else None
    norm = _header_key(text)
    for i, name in enumerate(headers, 1):
        if _header_key(name) == norm:
            return i
    aliases = _HEADER_ALIASES.get(role, ())
    alias_norms = {_header_key(alias) for alias in aliases}
    if allow_alias and norm in alias_norms:
        for alias in aliases:
            for i, name in enumerate(headers, 1):
                if _header_key(name) == _header_key(alias):
                    return i
    if allow_fuzzy:
        hits = [
            i
            for i, name in enumerate(headers, 1)
            if norm and (norm in _header_key(name) or _header_key(name) in norm)
        ]
        return hits[0] if len(hits) == 1 else None
    return None


def _normalize_key(value: Any, mode: str) -> str:
    text = _cell_text(value)
    if not text:
        return ""
    if mode == MATCH_EXACT:
        return text
    # 忽略大小写与符号：保留中英文和数字，丢弃标点、空白与下划线（下划线也属于 \\w）
    return re.sub(r"[^\w\u4e00-\u9fff]|_", "", text, flags=re.UNICODE).lower()


def _priority_rank(status: Any, priority_order: Sequence[Any] | None) -> int:
    order = [_header_key(p) for p in (priority_order or [])]
    current = _header_key(status)
    for idx, item in enumerate(order):
        if current and current == item:
            return idx
    return len(order)


def _error_positions(grid: Sequence[Sequence[Any]]) -> set:
    found = set()
    for r, row in enumerate(grid, 1):
        for c, value in enumerate(row, 1):
            text = _cell_text(value).upper()
            if any(token in text for token in FORMULA_ERROR_TOKENS):
                found.add((r, c, text))
    return found


def _new_audit(engine: str, output_path: str | Path) -> Dict[str, Any]:
    return {
        "engine": engine,
        "output_path": str(output_path),
        "verdict": "FAIL",
        "metrics": {
            "compared_cells": 0,
            "diff_count": 0,
            "new_formula_errors": 0,
            "lookup_entries": 0,
            "unmatched_rows": 0,
        },
        "sheet_closure": [],
        "data_diffs": [],
        "new_formula_error_list": [],
        "unmatched": [],
        "conflicts": [],
        "anomalies": [],
        "header_errors": [],
        "intentional_writes": 0,
        "warnings": [],
    }


def _finish_audit(audit: Dict[str, Any]) -> Dict[str, Any]:
    metrics = audit["metrics"]
    metrics["diff_count"] = len(audit["data_diffs"])
    metrics["new_formula_errors"] = len(audit["new_formula_error_list"])
    metrics["unmatched_rows"] = len(audit["unmatched"])
    row_ok = bool(audit["sheet_closure"]) and all(bool(s.get("ok")) for s in audit["sheet_closure"])
    processed = [s for s in audit["sheet_closure"] if s.get("processed")]
    passed = (
        row_ok
        and bool(processed)
        and metrics["diff_count"] == 0
        and metrics["new_formula_errors"] == 0
    )
    audit["verdict"] = "PASS" if passed else "FAIL"
    if audit["header_errors"]:
        audit["warnings"].append(f"{len(audit['header_errors'])} 个页签因表头校验未通过被跳过保护")
    return audit


def _add_entry(result: Dict[str, Any], key: Any, value: Any, status: Any, priority_order: Sequence[Any] | None, meta: Dict[str, Any]) -> None:
    norm = _normalize_key(key, result["match_mode"])
    text = _cell_text(value)
    if not norm or not text:
        if norm and not text:
            result["anomalies"].append({"type": "source_empty_value", "key": _cell_text(key), **meta})
        return
    result["source_rows"] += 1
    result["entries"].append(
        {
            "key": norm,
            "display_key": _cell_text(key),
            "value": text,
            "rank": _priority_rank(status, priority_order),
            "status": _cell_text(status),
            "meta": meta,
        }
    )


def _finalize_lookup(result: Dict[str, Any]) -> Dict[str, Any]:
    best: Dict[str, Dict[str, Any]] = {}
    for entry in result["entries"]:
        prior = best.get(entry["key"])
        if prior is None:
            best[entry["key"]] = dict(entry)
            continue
        if prior["value"] == entry["value"]:
            if entry["rank"] < prior["rank"]:
                best[entry["key"]] = dict(entry)
            continue
        conflict = {
            "key": entry["display_key"],
            "normalized_key": entry["key"],
            "candidates": [
                {
                    "value": prior["value"],
                    "status": prior["status"],
                    "source": prior["meta"],
                    "priority_rank": prior["rank"],
                },
                {
                    "value": entry["value"],
                    "status": entry["status"],
                    "source": entry["meta"],
                    "priority_rank": entry["rank"],
                },
            ],
        }
        if entry["rank"] < prior["rank"]:
            conflict["resolved_by"] = "priority"
            conflict["winner"] = entry["value"]
            best[entry["key"]] = dict(entry)
        else:
            conflict["resolved_by"] = "first_seen"
            conflict["winner"] = prior["value"]
        result["conflicts"].append(conflict)
    result["lookup"] = {key: entry["value"] for key, entry in best.items()}
    result["entries"] = [best[key] for key in result["lookup"]]
    result["valid_entries"] = len(result["lookup"])
    return result


def _new_lookup_result(match_mode: str) -> Dict[str, Any]:
    if match_mode not in MATCH_MODES:
        raise ValueError(f"不支持的主键匹配模式: {match_mode}")
    return {
        "match_mode": match_mode,
        "lookup": {},
        "entries": [],
        "conflicts": [],
        "anomalies": [],
        "valid_entries": 0,
        "source_rows": 0,
    }


def build_lookup_dict(
    src_path: str | Path,
    src_configs: Sequence[Dict[str, Any]],
    match_mode: str = MATCH_EXACT,
    priority_order: Optional[Sequence[str]] = None,
    progress_cb: ProgressCb = None,
) -> Dict[str, Any]:
    """外部表格多页签独立配置 → 对照字典。

    ``src_configs`` 每项支持：``sheet``、``header_row``（1-based）、``key_col``、
    ``value_col``、``priority_col``（列名或列号）、``split_multiline``（按 ``\\n``
    逐行配对）、``regex_extract_number``、``number_pattern``。
    """
    path = Path(src_path).expanduser().resolve()
    result = _new_lookup_result(match_mode)
    available = list_sheets(path)
    configs = [dict(c) for c in src_configs if dict(c).get("sheet") in available]
    if not configs:
        result["anomalies"].append({"type": "no_source_sheet", "available": available})
        return _finalize_lookup(result)

    for cfg in configs:
        sheet = str(cfg.get("sheet"))
        header_row = max(1, int(cfg.get("header_row") or 1))
        split = bool(cfg.get("split_multiline", False))
        use_regex = bool(cfg.get("regex_extract_number", False))
        pattern = str(cfg.get("number_pattern") or DEFAULT_NUMBER_PATTERN)
        rows = read_table_rows(path, sheet)
        header = rows[header_row - 1] if header_row <= len(rows) else []
        key_col = resolve_column(header, cfg.get("key_col"), "key")
        val_col = resolve_column(header, cfg.get("value_col"), "value")
        pri_col = resolve_column(header, cfg.get("priority_col"), "priority")
        if key_col is None or val_col is None:
            result["anomalies"].append(
                {
                    "type": "source_header_missing",
                    "sheet": sheet,
                    "key_col": cfg.get("key_col"),
                    "value_col": cfg.get("value_col"),
                }
            )
            _progress(progress_cb, f"源表页签 {sheet} 表头缺少主键列或取值列，已跳过")
            continue
        for offset, row in enumerate(rows[header_row:], header_row + 1):
            padded = _padding([row], max(key_col, val_col, pri_col or 0))[0]
            key_raw, val_raw = padded[key_col - 1], padded[val_col - 1]
            status = padded[pri_col - 1] if pri_col else ""
            if not _cell_text(key_raw) and not _cell_text(val_raw):
                continue
            key_parts, val_parts = [_cell_text(key_raw)], [_cell_text(val_raw)]
            if split:
                key_parts = [p.strip() for p in re.split(r"\r?\n", _cell_text(key_raw))]
                val_parts = [p.strip() for p in re.split(r"\r?\n", _cell_text(val_raw))]
                if len(key_parts) != len(val_parts):
                    result["anomalies"].append(
                        {
                            "type": "multiline_count_mismatch",
                            "sheet": sheet,
                            "row": offset,
                            "key_parts": len(key_parts),
                            "value_parts": len(val_parts),
                            "key": _cell_text(key_raw),
                        }
                    )
                if len(key_parts) != len(val_parts):
                    extra = key_parts[len(val_parts):] if len(key_parts) > len(val_parts) else val_parts[len(key_parts):]
                    for item in extra:
                        result["anomalies"].append(
                            {"type": "multiline_unpaired", "sheet": sheet, "row": offset, "segment": item}
                        )
            for k_text, v_text in zip(key_parts, val_parts):
                if not k_text or not v_text:
                    if split:
                        result["anomalies"].append(
                            {"type": "multiline_empty_segment", "sheet": sheet, "row": offset, "key": k_text, "value": v_text}
                        )
                    continue
                if use_regex:
                    matched = re.search(pattern, v_text)
                    if matched:
                        v_text = matched.group(0)
                    else:
                        result["anomalies"].append(
                            {"type": "regex_no_number", "sheet": sheet, "row": offset, "key": k_text, "raw_value": v_text}
                        )
                _add_entry(
                    result,
                    k_text,
                    v_text,
                    status,
                    priority_order,
                    {"sheet": sheet, "row": offset},
                )
        _progress(progress_cb, f"源表页签 {sheet} 构建完成，累计候选 {result['source_rows']} 条")
    return _finalize_lookup(result)


def _library_value(record: Dict[str, Any], field: str) -> str:
    """从图库记录提取材质/宽高/截面规格/图名，复用只读查询仓库的尺寸解析。"""
    from core import query_repository as qr  # 延迟导入，保持本模块纯业务且可离线测试

    norm = _header_key(field)
    aliases = {
        "material": ("manual_confirmed_material", "extracted_material", "material", "材质", "材料"),
        "widthmm": ("width_mm", "width", "总宽", "宽度"),
        "heightmm": ("height_mm", "height", "总高", "高度"),
        "sectionspec": ("section_spec", "截面规格", "宽×高", "宽高"),
        "drawingtitle": ("drawing_title", "extracted_title", "title", "图名", "图纸名称"),
    }
    meta = record.get("metadata_json")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta or "{}")
        except Exception:
            meta = {}
    meta = meta if isinstance(meta, dict) else {}

    def direct(container: Dict[str, Any], names: Sequence[str]) -> Any:
        for name in names:
            if name in container and _cell_text(container[name]):
                return container[name]
        normalized = {_header_key(k): v for k, v in container.items()}
        for name in names:
            val = normalized.get(_header_key(name))
            if val not in (None, "") and _cell_text(val):
                return val
        return None

    evidence = meta.get("recognition_evidence") if isinstance(meta.get("recognition_evidence"), dict) else {}
    if norm in ("material", "widthmm", "heightmm", "sectionspec"):
        width, height = qr.extract_record_dimensions(record)
        if norm == "widthmm":
            value = direct(record, aliases["widthmm"]) or width
            return _cell_text(value)
        if norm == "heightmm":
            value = direct(record, aliases["heightmm"]) or height
            return _cell_text(value)
        if norm == "sectionspec":
            if width is not None and height is not None:
                return f"{_cell_text(width)}×{_cell_text(height)}"
            return _cell_text(direct(record, aliases["sectionspec"]))
        return _cell_text(
            direct(record, aliases["material"])
            or direct(meta, aliases["material"])
            or direct(evidence, aliases["material"])
        )
    return _cell_text(direct(record, aliases["drawingtitle"]) or direct(meta, aliases["drawingtitle"]) or direct(evidence, aliases["drawingtitle"]))


def build_lookup_from_library(
    records: Sequence[Dict[str, Any]],
    key_field: str = "drawing_no",
    val_field: str = "material",
    match_mode: str = MATCH_EXACT,
    priority_order: Optional[Sequence[str]] = None,
    progress_cb: ProgressCb = None,
) -> Dict[str, Any]:
    """当前国轩图库只读记录 → 对照字典（自动排除非入库/作废记录）。

    ``val_field`` 支持 ``material`` / ``width_mm`` / ``height_mm`` /
    ``section_spec`` / ``drawing_title``；尺寸解析复用 ``core/query_repository.py``。
    """
    result = _new_lookup_result(match_mode)
    usable = []
    for raw in records:
        rec = _dict_of(raw)
        if rec.get("admission_status") not in (None, "", "approved"):
            continue
        if _header_key(rec.get("void_status")) in (_header_key("valid"), ""):
            pass
        elif _header_key(rec.get("void_status")) != _header_key("valid"):
            continue
        if _header_key(rec.get("review_status")) == _header_key("rejected"):
            continue
        usable.append(rec)
    _progress(progress_cb, f"图库可用记录 {len(usable)} 条")
    for idx, rec in enumerate(usable, 1):
        key = rec.get(key_field)
        if key in (None, "") and _header_key(key_field) == _header_key("drawing_no"):
            key = rec.get("drawing_no") or rec.get("normalized_drawing_no")
        value = _library_value(rec, val_field)
        status = rec.get("status") or rec.get("review_status") or ""
        _add_entry(
            result,
            key,
            value,
            status,
            priority_order,
            {"source": "library", "row": idx, "field": val_field},
        )
    return _finalize_lookup(result)


def resolve_value(result: Dict[str, Any], target_key: Any) -> Tuple[Optional[str], str, Dict[str, Any]]:
    """返回 ``(值, 状态, 详情)``；状态为 matched/unmatched/ambiguous/empty_key。"""
    norm = _normalize_key(target_key, result.get("match_mode", MATCH_EXACT))
    detail: Dict[str, Any] = {"normalized_key": norm}
    if not norm:
        return None, "empty_key", detail
    lookup = result.get("lookup") or {}
    if norm in lookup:
        return lookup[norm], "matched", detail
    if result.get("match_mode") != MATCH_CONTAINS:
        return None, "unmatched", detail
    candidates = [
        entry
        for entry in result.get("entries", [])
        if (len(entry["key"]) >= 2 and entry["key"] in norm)
        or (len(norm) >= 2 and norm in entry["key"])
    ]
    values = {entry["value"] for entry in candidates}
    detail["candidates"] = [entry["display_key"] for entry in candidates]
    if not candidates:
        return None, "unmatched", detail
    if len(values) > 1:
        return None, "ambiguous", detail
    return candidates[0]["value"], "matched", detail


def _ensure_lookup(
    lookup_result: Optional[Dict[str, Any]],
    *,
    source_mode: str,
    source_path: Optional[str | Path],
    source_configs: Optional[Sequence[Dict[str, Any]]],
    library_records: Optional[Sequence[Dict[str, Any]]],
    key_field: str,
    val_field: str,
    match_mode: str,
    priority_order: Optional[Sequence[str]],
    progress_cb: ProgressCb,
) -> Dict[str, Any]:
    if lookup_result is not None:
        return lookup_result
    if source_mode == "library":
        return build_lookup_from_library(
            list(library_records or []), key_field, val_field, match_mode, priority_order, progress_cb
        )
    if not source_path:
        raise ValueError("外部表格模式必须提供 source_path")
    return build_lookup_dict(
        source_path, list(source_configs or []), match_mode, priority_order, progress_cb
    )


def _target_config(target_sheets: Optional[Sequence[Dict[str, Any]]], defaults: Dict[str, Any]) -> Dict[str, Any]:
    cfg = dict(defaults)
    if target_sheets:
        cfg.update(dict(target_sheets[0]))
    return cfg


def run_csv_engine(
    target_path: str | Path,
    output_path: str | Path,
    *,
    lookup_result: Optional[Dict[str, Any]] = None,
    source_mode: str = "external",
    source_path: Optional[str | Path] = None,
    source_configs: Optional[Sequence[Dict[str, Any]]] = None,
    library_records: Optional[Sequence[Dict[str, Any]]] = None,
    key_field: str = "drawing_no",
    val_field: str = "material",
    match_mode: str = MATCH_EXACT,
    priority_order: Optional[Sequence[str]] = None,
    target_sheets: Optional[Sequence[Dict[str, Any]]] = None,
    header_row: int = 1,
    key_col: Any = "图号",
    anchor_col: Any = None,
    value_col: Any = None,
    write_mode: str = WRITE_INSERT_RIGHT,
    new_column_name: str = "补数",
    only_fill_empty: bool = True,
    progress_cb: ProgressCb = None,
    safety_guard: Optional[Any] = None,
) -> Dict[str, Any]:
    """CSV 引擎：插列或填已有列，写出新文件并做全量原数据 Diff。"""
    src = Path(target_path).expanduser().resolve()
    dst = Path(output_path).expanduser().resolve()
    if safety_guard is not None:
        safety_guard.assert_writable(dst, operation="cross_fill_csv")
    dst.parent.mkdir(parents=True, exist_ok=True)
    _make_writable(dst)
    cfg = _target_config(
        target_sheets,
        {
            "sheet": CSV_SHEET,
            "header_row": header_row,
            "key_col": key_col,
            "anchor_col": anchor_col,
            "value_col": value_col,
            "write_mode": write_mode,
            "new_column_name": new_column_name,
            "only_fill_empty": only_fill_empty,
        },
    )
    lookup = _ensure_lookup(
        lookup_result,
        source_mode=source_mode,
        source_path=source_path,
        source_configs=source_configs,
        library_records=library_records,
        key_field=key_field,
        val_field=val_field,
        match_mode=match_mode,
        priority_order=priority_order,
        progress_cb=progress_cb,
    )
    audit = _new_audit("csv", dst)
    audit["conflicts"] = list(lookup.get("conflicts") or [])
    audit["anomalies"] = list(lookup.get("anomalies") or [])
    audit["metrics"]["lookup_entries"] = int(lookup.get("valid_entries") or 0)

    old_rows = _read_csv_rows(src)
    h_row = max(1, int(cfg.get("header_row") or 1))
    header = old_rows[h_row - 1] if h_row <= len(old_rows) else []
    key_idx = resolve_column(header, cfg.get("key_col", key_col), "key")
    mode = cfg.get("write_mode", write_mode)
    insert_at: Optional[int] = None
    target_idx: Optional[int] = None
    if mode == WRITE_FILL_EXISTING:
        target_idx = resolve_column(header, cfg.get("value_col") or cfg.get("new_column_name") or value_col, "value")
        if target_idx is None:
            audit["header_errors"].append({"sheet": CSV_SHEET, "missing": "value_col", "config": cfg.get("value_col")})
    else:
        anchor = resolve_column(header, cfg.get("anchor_col") or cfg.get("key_col") or key_col, "key")
        if anchor is None:
            audit["header_errors"].append({"sheet": CSV_SHEET, "missing": "anchor_col", "config": cfg.get("anchor_col")})
        else:
            insert_at = anchor  # 0-based：插在 anchor 列之后
    if key_idx is None:
        audit["header_errors"].append({"sheet": CSV_SHEET, "missing": "key_col", "config": cfg.get("key_col")})
    if audit["header_errors"]:
        with dst.open("w", encoding="utf-8-sig", newline="") as handle:
            csv.writer(handle).writerows(old_rows)
        audit["sheet_closure"].append(
            {"sheet": CSV_SHEET, "old_rows": len(old_rows), "new_rows": len(old_rows), "processed": False, "ok": False}
        )
        return _finish_audit(audit)

    new_rows: List[List[Any]] = [list(r) for r in old_rows]
    for offset, row in enumerate(old_rows):
        excel_row = offset + 1
        padded = _padding([row], max(key_idx, target_idx or 0, (insert_at or 0) + 1))[0]
        key_text = _cell_text(padded[key_idx - 1])
        if not key_text:
            # 跳过写值但仍要在插入位补空格，否则整行列序错位，Diff 会误报。
            if insert_at is not None:
                new_rows[offset] = _padding([row], insert_at)[0][:insert_at] + [""] + list(row)[insert_at:]
            continue
        if excel_row == h_row:
            if insert_at is not None:
                new_rows[offset] = _padding([row], insert_at)[0][:insert_at] + [str(cfg.get("new_column_name") or new_column_name)] + list(row)[insert_at:]
            continue
        value, status, detail = resolve_value(lookup, key_text)
        if status != "matched" or value is None:
            audit["unmatched"].append(
                {"sheet": CSV_SHEET, "row": excel_row, "key": key_text, "reason": status, "detail": detail}
            )
            if insert_at is not None:
                new_rows[offset] = _padding([row], insert_at)[0][:insert_at] + [""] + list(row)[insert_at:]
            continue
        if insert_at is not None:
            new_rows[offset] = _padding([row], insert_at)[0][:insert_at] + [value] + list(row)[insert_at:]
        else:
            assert target_idx is not None
            padded_new = _padding([new_rows[offset]], target_idx)[0]
            if only_fill_empty and _cell_text(padded_new[target_idx - 1]):
                continue
            padded_new[target_idx - 1] = value
            new_rows[offset] = padded_new
            audit["intentional_writes"] += 1
    width = max((len(r) for r in new_rows), default=0)
    new_rows = _padding(new_rows, width)
    with dst.open("w", encoding="utf-8-sig", newline="") as handle:
        csv.writer(handle).writerows(new_rows)

    old_grid = _padding(old_rows, max((len(r) for r in old_rows), default=0))
    compared = 0
    for r, (old_row, new_row) in enumerate(zip(old_grid, new_rows), 1):
        for c, old_value in enumerate(old_row, 1):
            if target_idx is not None and c == target_idx:
                continue
            new_value = new_row[c - 1] if insert_at is None else new_row[c - 1 if c <= insert_at else c]
            compared += 1
            if _cell_text(old_value) != _cell_text(new_value):
                audit["data_diffs"].append(
                    {
                        "sheet": CSV_SHEET,
                        "row": r,
                        "col": c,
                        "old": _cell_text(old_value),
                        "new": _cell_text(new_value),
                    }
                )
    audit["metrics"]["compared_cells"] = compared
    audit["sheet_closure"].append(
        {
            "sheet": CSV_SHEET,
            "old_rows": len(old_grid),
            "new_rows": len(new_rows),
            "old_cols": len(old_grid[0]) if old_grid else 0,
            "new_cols": len(new_rows[0]) if new_rows else 0,
            "processed": True,
            "ok": len(old_grid) == len(new_rows),
        }
    )
    _progress(progress_cb, f"CSV 写入完成，比对 {compared} 格，未匹配 {len(audit['unmatched'])} 行")
    return _finish_audit(audit)


def _load_excel_runtime() -> Tuple[Any, Any]:
    try:
        import pythoncom
        import xlwings as xw
    except ImportError as exc:  # pragma: no cover - 仅在缺 Excel 依赖的环境触发
        raise RuntimeError(
            "Excel 引擎需要 pywin32(pythoncom) 与 xlwings；请在工作机安装后重试，CSV 模式不受影响"
        ) from exc
    return pythoncom, xw


def _col_letter(column: int) -> str:
    letters = ""
    while column > 0:
        column, rem = divmod(column - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _sheet_grid(sheet: Any) -> Tuple[List[List[Any]], List[List[Any]], int, int]:
    """读取工作表全量值与公式；行列下标统一对齐到 Excel 绝对 1-based 坐标。"""
    try:
        used = sheet.used_range
    except Exception:
        used = None
    if used is None:
        return [], [], 0, 0
    start_r, start_c = int(used.row), int(used.column)
    values = _rows_of(used.value)
    try:
        formulas = _rows_of(used.formula)
    except Exception:
        formulas = [list(r) for r in values]
    height = max(len(values), len(formulas))
    width = max((len(r) for r in values + formulas), default=0)

    def place(source: List[List[Any]]) -> List[List[Any]]:
        grid: List[List[Any]] = [[None] * (start_c - 1 + width) for _ in range(start_r - 1)]
        for r, row in enumerate(source, start_r):
            while len(grid) < r:
                grid.append([None] * (start_c - 1 + width))
            padded = list(row) + [None] * (width - len(row))
            grid[r - 1] = ([None] * (start_c - 1)) + padded
        return grid

    return place(values), place(formulas), start_r - 1 + height, start_c - 1 + width


def run_excel_engine(
    target_path: str | Path,
    output_path: str | Path,
    *,
    lookup_result: Optional[Dict[str, Any]] = None,
    source_mode: str = "external",
    source_path: Optional[str | Path] = None,
    source_configs: Optional[Sequence[Dict[str, Any]]] = None,
    library_records: Optional[Sequence[Dict[str, Any]]] = None,
    key_field: str = "drawing_no",
    val_field: str = "material",
    match_mode: str = MATCH_EXACT,
    priority_order: Optional[Sequence[str]] = None,
    target_sheets: Optional[Sequence[Dict[str, Any]]] = None,
    progress_cb: ProgressCb = None,
    safety_guard: Optional[Any] = None,
) -> Dict[str, Any]:
    """Excel 无损引擎：输出副本写回、逐页动态校验表头、保存后全量 Diff/公式基线核对。

    COM 初始化采用引用计数判定：调用方（后台线程）先初始化时本函数不重复释放；
    独立调用时由本函数负责 ``CoUninitialize()``。无论成功失败都执行 ``app.quit()``。
    """
    src = Path(target_path).expanduser().resolve()
    dst = Path(output_path).expanduser().resolve()
    if safety_guard is not None:
        safety_guard.assert_writable(dst, operation="cross_fill_excel")
    dst.parent.mkdir(parents=True, exist_ok=True)
    _make_writable(dst)
    # 使用 copyfile 而非 copy2：避免把源文件的只读属性和 Windows Zone/同步附加流带入输出副本。
    shutil.copyfile(src, dst)
    _make_writable(dst)

    lookup = _ensure_lookup(
        lookup_result,
        source_mode=source_mode,
        source_path=source_path,
        source_configs=source_configs,
        library_records=library_records,
        key_field=key_field,
        val_field=val_field,
        match_mode=match_mode,
        priority_order=priority_order,
        progress_cb=progress_cb,
    )
    audit = _new_audit("excel", dst)
    audit["conflicts"] = list(lookup.get("conflicts") or [])
    audit["anomalies"] = list(lookup.get("anomalies") or [])
    audit["metrics"]["lookup_entries"] = int(lookup.get("valid_entries") or 0)

    pythoncom, xw = _load_excel_runtime()
    owns_com = False
    app = None
    book = None
    snapshots: List[Dict[str, Any]] = []
    try:
        init_result = pythoncom.CoInitialize()
        owns_com = init_result is None
        app = xw.App(visible=False, add_book=False)
        app.display_alerts = False
        app.screen_updating = False
        try:
            book = app.books.open(str(dst), read_only=False, ignore_read_only_recommended=True)
        except TypeError:
            book = app.books.open(str(dst))
        book_api = getattr(book, "api", None)
        if book_api is not None and bool(getattr(book_api, "ReadOnly", False)):
            raise RuntimeError("目标报表副本被 Excel 以只读方式打开，无法写回数据（请检查文件权限或是否处于受保护视图）")
        configs = list(target_sheets or [])
        if not configs:
            audit["header_errors"].append({"sheet": "", "missing": "target_sheets"})
        for cfg in configs:
            name = str(cfg.get("sheet") or "")
            try:
                sheet = book.sheets[name]
            except Exception:
                audit["header_errors"].append({"sheet": name, "missing": "sheet"})
                _progress(progress_cb, f"目标表不存在页签 {name}，已跳过保护")
                continue
            old_values, old_formulas, _old_rows, _old_cols = _sheet_grid(sheet)
            h_row = max(1, int(cfg.get("header_row") or 1))
            header = old_values[h_row - 1] if h_row <= len(old_values) else []
            key_col = resolve_column(header, cfg.get("key_col"), "key")
            mode = cfg.get("write_mode", WRITE_INSERT_RIGHT)
            insert_col: Optional[int] = None
            target_col: Optional[int] = None
            if mode == WRITE_FILL_EXISTING:
                target_col = resolve_column(header, cfg.get("value_col") or cfg.get("new_column_name"), "value")
                if target_col is None:
                    audit["header_errors"].append({"sheet": name, "missing": "value_col", "config": cfg.get("value_col")})
            else:
                anchor = resolve_column(header, cfg.get("anchor_col") or cfg.get("key_col"), "key")
                if anchor is None:
                    audit["header_errors"].append({"sheet": name, "missing": "anchor_col", "config": cfg.get("anchor_col")})
                else:
                    insert_col = anchor + 1
                    new_name = str(cfg.get("new_column_name") or "补数")
                    existing = resolve_column(header, new_name, "value", allow_alias=False, allow_fuzzy=False)
                    if existing is not None:
                        mode, target_col, insert_col = WRITE_FILL_EXISTING, existing, None
                        audit["warnings"].append(f"页签 {name} 已存在列「{new_name}」，改为填写该列")
            if key_col is None or (target_col is None and insert_col is None):
                audit["header_errors"].append({"sheet": name, "missing": "key_or_target_col"})
                _progress(progress_cb, f"页签 {name} 动态表头校验未通过，已跳过保护")
                continue

            if insert_col is not None:
                new_letter = _col_letter(insert_col)
                anchor_letter = _col_letter(insert_col - 1)
                sheet.range(f"{new_letter}:{new_letter}").api.EntireColumn.Insert(-4121)
                sheet.range(f"{anchor_letter}:{anchor_letter}").api.Copy()
                sheet.range(f"{new_letter}:{new_letter}").api.PasteSpecial(Paste=-4122)
                app.api.CutCopyMode = False
                sheet.range(f"{new_letter}:{new_letter}").column_width = sheet.range(
                    f"{anchor_letter}:{anchor_letter}"
                ).column_width
                sheet.cells(h_row, insert_col).value = str(cfg.get("new_column_name") or "补数")

            write_col = insert_col or target_col
            assert write_col is not None
            for row_idx in range(h_row + 1, len(old_values) + 1):
                key_text = _cell_text(old_values[row_idx - 1][key_col - 1] if key_col <= len(old_values[row_idx - 1]) else None)
                if not key_text:
                    continue
                value, status, detail = resolve_value(lookup, key_text)
                if status != "matched" or value is None:
                    sheet.cells(row_idx, write_col).color = (255, 199, 206)
                    audit["unmatched"].append(
                        {"sheet": name, "row": row_idx, "key": key_text, "reason": status, "detail": detail}
                    )
                    continue
                if mode == WRITE_FILL_EXISTING and bool(cfg.get("only_fill_empty", True)):
                    current = old_values[row_idx - 1][target_col - 1] if target_col and target_col <= len(old_values[row_idx - 1]) else None
                    if _cell_text(current):
                        continue
                sheet.cells(row_idx, write_col).value = value
                audit["intentional_writes"] += 1
            snapshots.append(
                {
                    "sheet": name,
                    "old_values": old_values,
                    "old_formulas": old_formulas,
                    "header_row": h_row,
                    "key_col": key_col,
                    "insert_col": insert_col,
                    "target_col": target_col,
                    "processed": True,
                }
            )
            _progress(progress_cb, f"页签 {name} 写入完成，正在核对")
        book.save()
        if book_api is not None and not bool(getattr(book_api, "Saved", True)):
            raise RuntimeError("Excel 保存目标报表副本失败，回填数据未写入磁盘")

        for snap in snapshots:
            name = snap["sheet"]
            sheet = book.sheets[name]
            new_values, new_formulas, new_rows, new_cols = _sheet_grid(sheet)
            old_values: List[List[Any]] = snap["old_values"]
            insert_col: Optional[int] = snap["insert_col"]
            target_col: Optional[int] = snap["target_col"]
            old_rows = len(old_values)
            compared = 0
            for r in range(1, old_rows + 1):
                old_row = old_values[r - 1]
                for c in range(1, len(old_row) + 1):
                    if target_col is not None and c == target_col:
                        continue
                    new_c = c if insert_col is None or c < insert_col else c + 1
                    new_value = new_values[r - 1][new_c - 1] if r <= len(new_values) and new_c <= len(new_values[r - 1]) else None
                    compared += 1
                    if _cell_text(old_row[c - 1]) != _cell_text(new_value):
                        audit["data_diffs"].append(
                            {
                                "sheet": name,
                                "row": r,
                                "col": c,
                                "old": _cell_text(old_row[c - 1]),
                                "new": _cell_text(new_value),
                            }
                        )
            audit["metrics"]["compared_cells"] += compared
            old_errors = {
                (r, c + 1 if insert_col is not None and c >= insert_col else c, text)
                for r, c, text in _error_positions(snap["old_formulas"] or old_values)
            }
            new_errors = _error_positions(new_formulas or new_values)
            for item in sorted(new_errors - old_errors):
                audit["new_formula_error_list"].append(
                    {"sheet": name, "row": item[0], "col": item[1], "error": item[2]}
                )
            audit["sheet_closure"].append(
                {
                    "sheet": name,
                    "old_rows": old_rows,
                    "new_rows": new_rows,
                    "old_cols": max((len(r) for r in old_values), default=0),
                    "new_cols": new_cols,
                    "processed": True,
                    "ok": old_rows == new_rows,
                }
            )
    finally:
        try:
            if book is not None:
                book.close()
        except Exception:
            pass
        try:
            if app is not None:
                release_com_app(app)
        except Exception:
            pass
        try:
            if owns_com:
                safe_uninitialize(pythoncom)
        except Exception:
            pass
    for err in audit["header_errors"]:
        audit["sheet_closure"].append(
            {"sheet": err.get("sheet", ""), "old_rows": 0, "new_rows": 0, "processed": False, "ok": False}
        )
    _progress(progress_cb, f"Excel 核对完成，比对 {audit['metrics']['compared_cells']} 格")
    return _finish_audit(audit)


def execute_cross_fill(params: Dict[str, Any], progress_cb: ProgressCb = None) -> Dict[str, Any]:
    """按目标文件后缀分派 CSV / Excel 引擎；参数见两个 ``run_*_engine``。"""
    target = Path(params["target_path"]).expanduser().resolve()
    output = Path(params.get("output_path") or target).expanduser().resolve()
    common = {
        "lookup_result": params.get("lookup_result"),
        "source_mode": params.get("source_mode", "external"),
        "source_path": params.get("source_path"),
        "source_configs": params.get("source_configs"),
        "library_records": params.get("library_records"),
        "key_field": params.get("key_field", "drawing_no"),
        "val_field": params.get("val_field", "material"),
        "match_mode": params.get("match_mode", MATCH_EXACT),
        "priority_order": params.get("priority_order"),
        "target_sheets": params.get("target_sheets"),
        "progress_cb": progress_cb,
        "safety_guard": params.get("safety_guard"),
    }
    if target.suffix.lower() == ".csv":
        return run_csv_engine(
            target,
            output,
            header_row=int(params.get("header_row", 1)),
            key_col=params.get("key_col", "图号"),
            anchor_col=params.get("anchor_col"),
            value_col=params.get("value_col"),
            write_mode=params.get("write_mode", WRITE_INSERT_RIGHT),
            new_column_name=params.get("new_column_name", "补数"),
            only_fill_empty=bool(params.get("only_fill_empty", True)),
            **common,
        )
    if target.suffix.lower() in (".xls", ".xlsx", ".xlsm"):
        return run_excel_engine(target, output, **common)
    raise ValueError(f"不支持的目标报表格式: {target.suffix}")


def export_audit_excel(
    audit: Dict[str, Any],
    conflicts: Optional[Sequence[Dict[str, Any]]] = None,
    anomalies: Optional[Sequence[Dict[str, Any]]] = None,
    save_path: str | Path = "cross_fill_audit.xlsx",
    safety_guard: Optional[Any] = None,
) -> str:
    """导出 6 页签核对报告；纯 openpyxl 实现，不依赖 Excel。"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    out = Path(save_path).expanduser().resolve()
    if safety_guard is not None:
        safety_guard.assert_writable(out, operation="cross_fill_audit_export")
    out.parent.mkdir(parents=True, exist_ok=True)
    book = Workbook()
    book.remove(book.active)

    def table(name: str, columns: Sequence[str], rows: Iterable[Dict[str, Any]], keys: Sequence[str]) -> None:
        ws = book.create_sheet(name)
        ws.append(list(columns))
        for row in rows:
            ws.append([_cell_text(row.get(k, "")) for k in keys])
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F4E79")
            cell.alignment = Alignment(vertical="center")
        ws.freeze_panes = "A2"
        if ws.max_row > 1:
            ws.auto_filter.ref = f"A1:{_col_letter(ws.max_column)}{ws.max_row}"
        for idx, column in enumerate(columns, 1):
            longest = max([len(str(column))] + [len(str(ws.cell(r, idx).value or "")) for r in range(2, min(ws.max_row, 200) + 1)])
            ws.column_dimensions[_col_letter(idx)].width = min(48, max(12, longest + 2))

    rows = list(conflicts if conflicts is not None else audit.get("conflicts") or [])
    conflict_rows = []
    for conflict in rows:
        for candidate in conflict.get("candidates", []):
            conflict_rows.append(
                {
                    "key": conflict.get("key", ""),
                    "value": candidate.get("value", ""),
                    "status": candidate.get("status", ""),
                    "source": json.dumps(candidate.get("source", {}), ensure_ascii=False),
                    "priority_rank": candidate.get("priority_rank", ""),
                    "resolved_by": conflict.get("resolved_by", ""),
                    "winner": conflict.get("winner", ""),
                }
            )

    table(
        "页签闭环统计",
        ("页签", "原行数", "新行数", "原列数", "新列数", "已处理", "闭环"),
        audit.get("sheet_closure") or [],
        ("sheet", "old_rows", "new_rows", "old_cols", "new_cols", "processed", "ok"),
    )
    table(
        "原数据差异明细",
        ("页签", "行号", "列号", "原值", "新值"),
        audit.get("data_diffs") or [],
        ("sheet", "row", "col", "old", "new"),
    )
    table(
        "新增公式错误",
        ("页签", "行号", "列号", "错误类型"),
        audit.get("new_formula_error_list") or [],
        ("sheet", "row", "col", "error"),
    )
    table(
        "未匹配清单",
        ("页签", "行号", "主键", "原因", "详情"),
        [{**r, "detail": json.dumps(r.get("detail", {}), ensure_ascii=False)} for r in audit.get("unmatched") or []],
        ("sheet", "row", "key", "reason", "detail"),
    )
    table(
        "重复冲突裁决",
        ("主键", "候选值", "状态", "来源", "优先级序", "裁决方式", "最终值"),
        conflict_rows,
        ("key", "value", "status", "source", "priority_rank", "resolved_by", "winner"),
    )
    table(
        "拆分异常记录",
        ("类型", "页签", "行号", "说明"),
        [
            {
                "type": a.get("type", ""),
                "sheet": a.get("sheet", a.get("source", "")),
                "row": a.get("row", ""),
                "detail": json.dumps({k: v for k, v in a.items() if k not in ("type", "sheet", "row")}, ensure_ascii=False),
            }
            for a in (anomalies if anomalies is not None else audit.get("anomalies") or [])
        ],
        ("type", "sheet", "row", "detail"),
    )
    book.save(str(out))
    return str(out)
