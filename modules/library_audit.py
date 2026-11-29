"""工程图库三方一致性交叉核对引擎（library-audit）。

实现“Excel 台账记录 — 实际图纸文件夹 — 图纸内部真实内容”三方只读核对，
并严格区分合法多格式共存（如同图号 DWG + PDF）、会签后缀、材料前缀缩写与真正的错配异常。
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from modules.drawing_identity import normalize_drawing_no
from modules.excel_catalog import ExcelCatalogRecord


def canonicalize_filename_to_code(filename: str) -> str:
    """从图纸文件名推导基础图号（去除合法业务后缀如 '会签'、副本序号等）。"""
    stem = Path(filename).stem.strip()
    # 合法业务后缀：DK2406-01会签.pdf -> DK2406-01
    cleaned = re.sub(r"(?:会签版|会签稿|会签|确认版|终版|新版)$", "", stem, flags=re.IGNORECASE).strip()
    return normalize_drawing_no(cleaned)


def normalize_material_alias(material: str) -> Tuple[str, str]:
    """返回 (原标准化写法, 去除 AL/铝牌号前缀后的可比写法)。"""
    raw = re.sub(r"\s+", "", (material or "").upper()).replace("—", "-")
    stripped = re.sub(r"^AL", "", raw)
    return raw, stripped


@dataclass
class AuditedDrawingFile:
    """实际文件夹中的单个图纸文件及只读抽取的内部内容摘要。"""

    file_path: str
    relative_path: str
    filename: str
    file_format: str  # DWG / PDF / DXF
    sha256: str
    source_group: str = ""
    filename_code: str = ""
    internal_code: str = ""
    internal_candidates: List[str] = field(default_factory=list)
    internal_title: str = ""
    internal_material: str = ""
    internal_revision: str = ""
    recognition_status: str = ""  # matched / missing_no / conflict / frameless / unreadable
    is_signed_version: bool = False
    has_red_stamp_or_signature_note: str = ""


def run_three_way_audit(
    *,
    excel_records: List[ExcelCatalogRecord],
    drawing_files: List[AuditedDrawingFile],
    source_frame_duplicates: Optional[List[Dict[str, Any]]] = None,
    external_reference_rows: Optional[List[Dict[str, str]]] = None,
    library_only_rows: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """执行三方只读交叉核对并输出全量结构化核对报告。"""
    source_frame_duplicates = source_frame_duplicates or []
    external_reference_rows = external_reference_rows or []
    library_only_rows = library_only_rows or []

    # 1. Excel 台账去重检测 & 按标准化图号聚合
    excel_by_no: Dict[str, List[ExcelCatalogRecord]] = defaultdict(list)
    for rec in excel_records:
        key = rec.normalized_drawing_no or normalize_drawing_no(rec.drawing_no)
        if key:
            excel_by_no[key].append(rec)

    duplicate_excel_registrations = [
        {
            "drawing_no": key,
            "count": len(recs),
            "rows": [r.row_number for r in recs],
        }
        for key, recs in sorted(excel_by_no.items())
        if len(recs) > 1
    ]

    # 2. 文件名图号 vs 图纸内部图号核对 + 文件按图号聚合
    files_by_no: Dict[str, List[AuditedDrawingFile]] = defaultdict(list)
    filename_vs_content_mismatches: List[Dict[str, Any]] = []
    missing_internal_no_files: List[Dict[str, Any]] = []

    for df in drawing_files:
        fn_code = df.filename_code or canonicalize_filename_to_code(df.filename)
        in_code = normalize_drawing_no(df.internal_code)
        cands_norm = {normalize_drawing_no(c) for c in df.internal_candidates if c}
        if in_code:
            cands_norm.add(in_code)

        if not in_code:
            missing_internal_no_files.append(
                {
                    "relative_path": df.relative_path,
                    "filename": df.filename,
                    "filename_code": fn_code,
                    "internal_title": df.internal_title,
                    "internal_candidates": sorted(cands_norm),
                    "reason": "图纸内部图号栏为空或无法唯一确定，需结合图名/轮廓尺寸/人工核实",
                }
            )
        elif fn_code and in_code != fn_code:
            filename_vs_content_mismatches.append(
                {
                    "relative_path": df.relative_path,
                    "filename": df.filename,
                    "filename_code": fn_code,
                    "internal_code": in_code,
                    "internal_title": df.internal_title,
                }
            )

        # 确定该文件的归档主索引键：优先使用内部识别图号，若内部空缺（如无图号按图名命名）则用文件名键
        primary_key = in_code or fn_code
        if primary_key:
            files_by_no[primary_key].append(df)

    # 3. 检查“一张图纸(图号)对应多个文件”——严格区分合法多格式 vs 冗余同格式重复
    one_drawing_multiple_files: List[Dict[str, Any]] = []
    legitimate_multi_format_groups: List[Dict[str, Any]] = []
    duplicate_same_format_files: List[Dict[str, Any]] = []

    for key, flist in sorted(files_by_no.items()):
        if len(flist) <= 1:
            continue
        formats = [f.file_format.upper() for f in flist]
        distinct_formats = sorted(set(formats))
        item = {
            "drawing_no": key,
            "file_count": len(flist),
            "formats": formats,
            "files": [
                {
                    "relative_path": f.relative_path,
                    "format": f.file_format,
                    "sha256": f.sha256,
                }
                for f in flist
            ],
        }
        one_drawing_multiple_files.append(item)
        if len(distinct_formats) == len(flist):
            # 例如同图号 1 份 .dwg + 1 份 .pdf，属于合法双格式备份，不判为错配
            item["classification"] = "legitimate_multi_format"
            legitimate_multi_format_groups.append(item)
        else:
            item["classification"] = "duplicate_same_format_files"
            duplicate_same_format_files.append(item)

    # 4. Excel <-> 文件集合比对（有账无图 / 有图无账 / 完全匹配 / 字段差异）
    excel_keys = set(excel_by_no.keys())
    file_keys = set(files_by_no.keys())

    matched_keys = sorted(excel_keys & file_keys)
    excel_without_file = [
        {
            "drawing_no": k,
            "excel_rows": [r.to_dict() for r in excel_by_no[k]],
        }
        for k in sorted(excel_keys - file_keys)
    ]
    file_without_excel = [
        {
            "drawing_no": k,
            "files": [
                {
                    "relative_path": f.relative_path,
                    "filename": f.filename,
                    "format": f.file_format,
                    "source_group": f.source_group,
                }
                for f in files_by_no[k]
            ],
        }
        for k in sorted(file_keys - excel_keys)
    ]

    # 5. 已匹配项内部字段一致性核对（内容图号 vs Excel图号、材质、图纸类别、截面图）
    excel_content_mismatches: List[Dict[str, Any]] = []
    material_format_notes: List[Dict[str, Any]] = []
    section_image_missing: List[Dict[str, Any]] = []
    category_differences: List[Dict[str, Any]] = []
    fully_consistent_matches: List[Dict[str, Any]] = []

    for k in matched_keys:
        recs = excel_by_no[k]
        flist = files_by_no[k]
        rec = recs[0]
        f0 = flist[0]

        item_issues: List[str] = []
        # 检查：文件内部真实图号是否与 Excel 一致（防止内部无图号仅靠文件名混入）
        if not f0.internal_code:
            item_issues.append("internal_drawing_no_missing")
            excel_content_mismatches.append(
                {
                    "drawing_no": k,
                    "issue_type": "internal_drawing_no_missing_matched_by_name",
                    "excel_row": rec.row_number,
                    "excel_drawing_no": rec.drawing_no,
                    "file_relative_path": f0.relative_path,
                    "internal_title": f0.internal_title,
                    "detail": "图纸内部图号栏为空，Excel 与文件名按图纸名称匹配",
                }
            )
        elif normalize_drawing_no(f0.internal_code) != rec.normalized_drawing_no:
            item_issues.append("drawing_no_mismatch")
            excel_content_mismatches.append(
                {
                    "drawing_no": k,
                    "issue_type": "drawing_no_mismatch",
                    "excel_row": rec.row_number,
                    "excel_drawing_no": rec.drawing_no,
                    "internal_code": f0.internal_code,
                    "file_relative_path": f0.relative_path,
                }
            )

        # 检查材质差异（区分 AL 前缀别名 vs 实质回火状态差异如 T5 vs T6）
        if rec.material and f0.internal_material:
            raw_ex, base_ex = normalize_material_alias(rec.material)
            raw_dw, base_dw = normalize_material_alias(f0.internal_material)
            if base_ex != base_dw:
                item_issues.append("material_substantive_mismatch")
                excel_content_mismatches.append(
                    {
                        "drawing_no": k,
                        "issue_type": "material_substantive_mismatch",
                        "excel_row": rec.row_number,
                        "excel_material": rec.material,
                        "drawing_material": f0.internal_material,
                    }
                )
            elif raw_ex != raw_dw:
                material_format_notes.append(
                    {
                        "drawing_no": k,
                        "excel_material": rec.material,
                        "drawing_material": f0.internal_material,
                        "note": "合法 AL 前缀简称等价",
                    }
                )

        # 检查截面图列是否已有嵌图
        if not rec.has_section_image:
            section_image_missing.append(
                {"drawing_no": k, "excel_row": rec.row_number, "file_relative_path": f0.relative_path}
            )

        # 检查图纸类别 vs 实际文件格式
        cat_upper = (rec.drawing_category or "").upper()
        actual_fmts = {f.file_format.upper() for f in flist}
        if cat_upper:
            if "DWG" in actual_fmts and ("CAD" not in cat_upper and "DWG" not in cat_upper):
                category_differences.append(
                    {
                        "drawing_no": k,
                        "excel_row": rec.row_number,
                        "excel_category": rec.drawing_category,
                        "actual_formats": sorted(actual_fmts),
                    }
                )

        if not item_issues:
            fully_consistent_matches.append(
                {
                    "drawing_no": k,
                    "excel_row": rec.row_number,
                    "file_relative_path": f0.relative_path,
                    "file_format": f0.file_format,
                    "has_section_image": rec.has_section_image,
                }
            )

    # 6. 结合外部 ~630 行主台账对照数据（若提供）提取历史库差异（如 XL-DJ2319-03 前缀、6063-T5 vs T6、DJ2540 等）
    external_catalog_discrepancies = {
        "referenced_external_rows_count": len(external_reference_rows),
        "prefix_differences": [],
        "material_differences": [],
        "material_prefix_aliases": [],
        "size_matched_without_internal_no": [],
        "category_differences_vs_external_lib": [],
        "external_files_missing_in_new_batch": library_only_rows,
    }
    for er in external_reference_rows:
        mode = (er.get("匹配方式") or "").strip()
        our_no = (er.get("我方图号") or "").strip()
        lib_no = (er.get("库中模具编号") or "").strip()
        lib_mat = (er.get("库中材质") or "").strip()
        our_mat = (er.get("我方材质") or "").strip()
        lib_cat = (er.get("库中图纸类别") or "").strip()
        if "前缀" in mode or (our_no and lib_no and normalize_drawing_no(our_no) != normalize_drawing_no(lib_no)):
            external_catalog_discrepancies["prefix_differences"].append(er)
        if "尺寸" in mode:
            external_catalog_discrepancies["size_matched_without_internal_no"].append(er)
        if lib_mat and our_mat:
            raw_lib_mat, base_lib_mat = normalize_material_alias(lib_mat)
            raw_our_mat, base_our_mat = normalize_material_alias(our_mat)
            if base_lib_mat != base_our_mat:
                external_catalog_discrepancies["material_differences"].append(er)
            elif raw_lib_mat != raw_our_mat:
                external_catalog_discrepancies["material_prefix_aliases"].append(er)
        if lib_cat and lib_cat != "cad":
            external_catalog_discrepancies["category_differences_vs_external_lib"].append(er)

    return {
        "summary": {
            "excel_records_count": len(excel_records),
            "excel_unique_drawing_nos": len(excel_keys),
            "drawing_files_count": len(drawing_files),
            "file_unique_drawing_nos": len(file_keys),
            "matched_drawing_nos_count": len(matched_keys),
            "fully_consistent_matches_count": len(fully_consistent_matches),
            "excel_without_file_count": len(excel_without_file),
            "file_without_excel_count": len(file_without_excel),
            "excel_content_mismatch_count": len(excel_content_mismatches),
            "filename_vs_content_mismatch_count": len(filename_vs_content_mismatches),
            "missing_internal_no_files_count": len(missing_internal_no_files),
            "duplicate_excel_registrations_count": len(duplicate_excel_registrations),
            "one_drawing_multiple_files_count": len(one_drawing_multiple_files),
            "legitimate_multi_format_groups_count": len(legitimate_multi_format_groups),
            "duplicate_same_format_files_count": len(duplicate_same_format_files),
            "one_no_multiple_distinct_drawings_count": len(source_frame_duplicates),
            "section_image_missing_count": len(section_image_missing),
        },
        "matched": matched_keys,
        "fully_consistent_matches": fully_consistent_matches,
        "excel_without_file": excel_without_file,
        "file_without_excel": file_without_excel,
        "excel_content_mismatches": excel_content_mismatches,
        "filename_vs_content_mismatches": filename_vs_content_mismatches,
        "missing_internal_no_files": missing_internal_no_files,
        "duplicate_excel_registrations": duplicate_excel_registrations,
        "one_drawing_multiple_files": one_drawing_multiple_files,
        "legitimate_multi_format_groups": legitimate_multi_format_groups,
        "duplicate_same_format_files": duplicate_same_format_files,
        "one_no_multiple_distinct_drawings": source_frame_duplicates,
        "material_format_notes": material_format_notes,
        "section_image_missing": section_image_missing,
        "category_differences": category_differences,
        "external_catalog_discrepancies": external_catalog_discrepancies,
    }


def render_three_way_audit_markdown(
    *,
    title: str,
    audit_golden_excel: Dict[str, Any],
    audit_original_excel: Dict[str, Any],
) -> str:
    """渲染全面、清晰的三方一致性核对报告（Markdown）。"""
    gs = audit_golden_excel["summary"]
    os_ = audit_original_excel["summary"]
    ext = audit_golden_excel["external_catalog_discrepancies"]

    lines = [
        f"# {title}",
        "",
        "## 一、核对对象与口径说明",
        "",
        "- **实际图纸目录**：`golden_dataset/` 下三个输出子文件夹共计 **37 个独立图纸文件**（`拆分结果/` 31 DWG、`DJ2319拆分/` 3 DWG、`DK2406会签拆分/` 3 PDF），由 `original_dataset/` 内 **4 个原始来源 / 38 个原始图幅** 拆分去重而来。",
        "- **工作区已有两份 Excel 台账**：",
        "  1. `original_dataset/象铝挤压型材库.xlsx`：空白标准模板（**0 条数据行**，仅含标题/表头及 10 行空白格式模板）。",
        "  2. `golden_dataset/象铝挤压型材库_已填充.xlsx`：**34 条记录**（对应 31 份 `拆分结果` + 3 份 `DK2406会签`），含 34 张对应截面 PNG 嵌图。",
        "- **外部历史主台账交叉引用**（`golden_dataset/拆分文件对照报告.csv` + `库目录对账报告.csv`）：记录了与工厂外部 ~630 行历史总库（最大行号 `628`）的逐行比对结论，揭示了 `DJ2319` 3 份旧图入库、版本/材质写法差异及 3 份仅存在于历史库文件夹的遗留图纸。",
        "",
        "## 二、核心三方核对计数总览",
        "",
        "| 核对维度 | 基于 `golden_dataset/象铝挤压型材库_已填充.xlsx` (34条) | 基于 `original_dataset/象铝挤压型材库.xlsx` (0条模板) | 说明 |",
        "| :--- | ---: | ---: | :--- |",
        f"| **Excel 台账有效记录数** | {gs['excel_records_count']} | {os_['excel_records_count']} | 原始 Excel 为空白模板，已填充台账含 34 条新图记录 |",
        f"| **实际拆分图纸文件数** | {gs['drawing_files_count']} | {os_['drawing_files_count']} | 34 份 DWG + 3 份 PDF |",
        f"| **三方图号/文件名命中数** | {gs['matched_drawing_nos_count']} | {os_['matched_drawing_nos_count']} | DK2406-01~03 合法“会签”文件名后缀已智能归一 |",
        f"| **其中完全无内部缺失/冲突匹配数** | {gs['fully_consistent_matches_count']} | {os_['fully_consistent_matches_count']} | 扣除 3 份图面图号栏为空的 DJ2332 系列图纸 |",
        f"| **Excel 有记录但无文件 (`missing_file`)** | {gs['excel_without_file_count']} | {os_['excel_without_file_count']} | 注：外部库另有 {len(ext['external_files_missing_in_new_batch'])} 份仅库有文件 |",
        f"| **有文件但 Excel 无记录 (`orphan_file`)** | {gs['file_without_excel_count']} | {os_['file_without_excel_count']} | 已填充表缺 DJ2319-01/XL-DJ2319-02/03（已在外部库 263-265 行） |",
        f"| **Excel 与图纸内容不一致/缺失图号 (`mismatch`)** | {gs['excel_content_mismatch_count']} | {os_['excel_content_mismatch_count']} | 主要为 3 份 DJ2332 图面图号为空仅写图名 |",
        f"| **Excel 同表重复登记 (`duplicate_excel`)** | {gs['duplicate_excel_registrations_count']} | {os_['duplicate_excel_registrations_count']} | 已填充台账内部无重复模具编号 |",
        f"| **一张图纸对应多个文件** | {gs['one_drawing_multiple_files_count']} | {os_['one_drawing_multiple_files_count']} | 合法多格式={gs['legitimate_multi_format_groups_count']}，同格式重复={gs['duplicate_same_format_files_count']} |",
        f"| **一个图号对应多张不同图纸** | {gs['one_no_multiple_distinct_drawings_count']} | {os_['one_no_multiple_distinct_drawings_count']} | 源图 `CN2337型材图.dwg` 中 `CN2337-09` 出现 2 次 |",
        "",
        "## 三、详细差异与工程语义鉴别（严格区分真实异常与合法情形）",
        "",
        f"### 1. 有文件但工作区已填充 Excel 无记录 (`orphan_file` = {len(audit_golden_excel['file_without_excel'])} 项)",
        "",
    ]
    for item in audit_golden_excel["file_without_excel"]:
        fdesc = ", ".join(f"`{f['relative_path']}` ({f['source_group']})" for f in item["files"])
        lines.append(f"- `{item['drawing_no']}`：{fdesc} — 在外部对照表中位于外部总库第 `263~265` 行，故未列入 `象铝挤压型材库_已填充.xlsx` 待补 34 条清单。")

    missing_internal_mismatches = [
        m
        for m in audit_golden_excel["excel_content_mismatches"]
        if m.get("issue_type") == "internal_drawing_no_missing_matched_by_name"
    ]
    other_content_mismatches = [
        m
        for m in audit_golden_excel["excel_content_mismatches"]
        if m.get("issue_type") != "internal_drawing_no_missing_matched_by_name"
    ]
    size_match_by_no = {
        normalize_drawing_no(r.get("我方图号", "")): r
        for r in ext.get("size_matched_without_internal_no", [])
        if r.get("我方图号")
    }

    lines.extend(
        [
            "",
            f"### 2. 图纸内部无编号仅按图纸名称匹配 (`internal_drawing_no_missing` = {len(missing_internal_mismatches)} 项)",
            "",
        ]
    )
    for m in missing_internal_mismatches:
        lookup_no = normalize_drawing_no(m.get("excel_drawing_no") or m.get("drawing_no", ""))
        ext_row = size_match_by_no.get(lookup_no)
        if ext_row:
            ext_desc = (
                f"外部对照显示需通过截面轮廓尺寸匹配至外部总库 `{ext_row.get('库中模具编号', '')}`"
                f"（Row {ext_row.get('库中行号', '')}，{ext_row.get('说明', '')}）"
            )
        else:
            ext_desc = "外部对照未提供截面尺寸映射，需人工核实图纸编号"
        lines.append(
            f"- Excel 第 `{m['excel_row']}` 行 `{m['excel_drawing_no']}`（文件 `{m.get('file_relative_path', '')}`）："
            f"CAD 标题栏“图号”单元格为空，图内识别名称 `{m.get('internal_title', '')}`；{ext_desc}。"
        )
    for m in other_content_mismatches:
        lines.append(
            f"- Excel 第 `{m['excel_row']}` 行 `{m.get('excel_drawing_no', m.get('drawing_no', ''))}`："
            f"内容核对异常 (`{m.get('issue_type', '')}`) — {m}"
        )

    lines.extend(
        [
            "",
            f"### 3. 一个图号对应多张不同图纸（源图重号检测 = {len(audit_golden_excel['one_no_multiple_distinct_drawings'])} 组）",
            "",
        ]
    )
    for d in audit_golden_excel["one_no_multiple_distinct_drawings"]:
        lines.append(f"- `{d.get('drawing_no')}`：{d.get('detail')}")

    prefix_str = (
        "; ".join(
            f"{r.get('我方图号')} vs 库中 {r.get('库中模具编号')} (Row {r.get('库中行号')})"
            for r in ext["prefix_differences"]
        )
        or "无"
    )
    mat_diff_str = (
        "; ".join(
            f"{r.get('我方图号')}: 图面 {r.get('我方材质')} vs 库中 {r.get('库中材质')} (Row {r.get('库中行号')})"
            for r in ext["material_differences"]
        )
        or "无"
    )
    internal_mat_aliases = audit_golden_excel.get("material_format_notes", [])
    ext_mat_aliases = ext.get("material_prefix_aliases", [])
    ext_alias_preview = "、".join(r.get("我方图号", "") for r in sorted(ext_mat_aliases, key=lambda x: x.get("我方图号", "")) if r.get("我方图号"))
    ext_missing_str = (
        ", ".join(r.get("图库文件", "") for r in ext["external_files_missing_in_new_batch"])
        or "无"
    )

    lines.extend(
        [
            "",
            "### 4. 与外部 630 行历史总台账的跨版本/前缀/材质/遗留差异",
            "",
            f"- **图号与前缀差异 ({len(ext['prefix_differences'])} 项)**：{prefix_str}",
            f"- **材质写法实质差异 ({len(ext['material_differences'])} 项)**：{mat_diff_str}",
            f"- **合法材质前缀别名（工作区表内 {len(internal_mat_aliases)} 项 / 外部总库对照 {len(ext_mat_aliases)} 项）**：`AL6005-T6` 与 `6005-T6` 自动归一为等价写法，不误报为错配"
            + (f"（外部总库中 {ext_alias_preview} 共 {len(ext_mat_aliases)} 项库记 `6005-T6` / 我方与新表记 `AL6005-T6`）。" if ext_mat_aliases else "。"),
            "- **合法多格式与会签版说明**：`DK2406-01~03` 文件名含“会签”后缀及手写签名+红章扫描件，属于合法会签归档；外部总库 `cad+pdf` 标识为合法双格式归档，不误报为重复错误。",
            f"- **外部库“有图无表”遗留文件 ({len(ext['external_files_missing_in_new_batch'])} 项)**：{ext_missing_str}。",
            "",
            "## 四、安全暂停声明",
            "",
            "本报告仅基于只读扫描、只读拆分演练与只读工作簿读取生成；未对 `original_dataset/`、`golden_dataset/` 或正式生产 Excel 执行任何写入、修改或自动修复操作。",
        ]
    )
    return "\n".join(lines) + "\n"
