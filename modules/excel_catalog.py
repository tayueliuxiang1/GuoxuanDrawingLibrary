"""Excel 图纸台账只读解析、表头映射与嵌图清点模块（支持 .xlsx / .xlsm / .xls）。

严格遵守 excel-file-match 只读规范：
- 绝不修改、保存或覆盖原始工作簿。
- 支持前 15 行自动探测表头、扩展国轩真实库字段（项目号/模具编号/材质/总宽/总高/物料编码/图纸类别/截面图）。
- 支持同时盘点标准 DrawingML 锚定图片 (ws._images) 与 WPS Office 单元格嵌图 (xl/cellimages.xml)。
"""

from __future__ import annotations

import unicodedata
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import openpyxl

from core.hashing import sha256_file
from modules.drawing_identity import normalize_drawing_no

CATALOG_HEADER_ALIASES: Dict[str, List[str]] = {
    "seq_no": ["序号"],
    "project_no": ["项目号", "项目编号", "PROJECT"],
    "drawing_no": ["模具编号", "图号", "图纸编号", "图样代号", "代号", "DWG NO", "DRAWING NO"],
    "drawing_title": ["图名", "图纸名称", "型材名称", "名称", "TITLE", "DRAWING NAME"],
    "material": ["材质", "材料", "铝合金牌号", "MATERIAL"],
    "section_image": ["截面图", "缩略图", "示意图", "截面", "PREVIEW", "THUMBNAIL"],
    "width_mm": ["总宽（MM）", "总宽(MM)", "总宽", "WIDTH"],
    "height_mm": ["总高（MM）", "总高(MM)", "总高", "HEIGHT"],
    "cut_length_mm": ["型材定尺MM", "型材定尺", "定尺"],
    "material_code": ["型材物料编码", "物料编码"],
    "drawing_category": ["图纸类别"],
    "mold_usable": ["模具是否可以正常使用", "模具是否可以"],
    "mold_location": ["模具存放地"],
    "press_compatible": ["模具设计是否兼容挤压机通用化", "通用化"],
    "profile_type": ["型材类型"],
    "revision": ["版本", "版次", "REV", "REVISION"],
    "remarks": ["备注", "说明", "REMARKS"],
}


def _clean_cell(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s.startswith("=DISPIMG("):
        return "[WPS_DISPIMG]"
    return s


def _normalize_header_token(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(text or "")).upper()
    return "".join(ch for ch in normalized if not ch.isspace())


def detect_catalog_headers(rows: List[List[str]]) -> Tuple[int, Dict[str, int], List[str]]:
    """从前 15 行中自动定位最可能的表头行及标准字段列索引（0-based）。"""
    best_row = -1
    best_map: Dict[str, int] = {}
    best_headers: List[str] = []

    for r_idx, row in enumerate(rows[:15]):
        current: Dict[str, int] = {}
        for c_idx, raw_val in enumerate(row):
            cell_norm = _normalize_header_token(raw_val)
            if not cell_norm:
                continue
            for field_name, aliases in CATALOG_HEADER_ALIASES.items():
                if field_name in current:
                    continue
                for alias in aliases:
                    anorm = _normalize_header_token(alias)
                    if cell_norm == anorm or anorm in cell_norm:
                        current[field_name] = c_idx
                        break
        if len(current) > len(best_map):
            best_map = current
            best_row = r_idx
            best_headers = [c.replace("\n", " ").strip() for c in row]

    return best_row, best_map, best_headers


@dataclass
class ExcelCatalogRecord:
    row_number: int  # 1-based Excel row index
    seq_no: str = ""
    project_no: str = ""
    drawing_no: str = ""
    normalized_drawing_no: str = ""
    drawing_title: str = ""
    material: str = ""
    width_mm: str = ""
    height_mm: str = ""
    material_code: str = ""
    drawing_category: str = ""
    revision: str = ""
    remarks: str = ""
    has_section_image: bool = False
    raw_cells: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "row_number": self.row_number,
            "seq_no": self.seq_no,
            "project_no": self.project_no,
            "drawing_no": self.drawing_no,
            "normalized_drawing_no": self.normalized_drawing_no,
            "drawing_title": self.drawing_title,
            "material": self.material,
            "width_mm": self.width_mm,
            "height_mm": self.height_mm,
            "material_code": self.material_code,
            "drawing_category": self.drawing_category,
            "revision": self.revision,
            "remarks": self.remarks,
            "has_section_image": self.has_section_image,
        }


@dataclass
class ParsedWorkbookResult:
    file_path: str
    file_format: str
    sha256: str
    sheet_names: List[str]
    primary_sheet: str
    title_banner: str
    header_row_number: int  # 1-based
    raw_headers: List[str]
    column_mapping: Dict[str, int]
    total_grid_rows: int
    total_grid_cols: int
    empty_template_rows: int
    data_records_count: int
    drawingml_images_count: int
    zip_media_files: List[str]
    has_wps_cellimages: bool
    image_anchored_rows: List[int]
    records: List[ExcelCatalogRecord] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "file_path": self.file_path,
            "file_format": self.file_format,
            "sha256": self.sha256,
            "sheet_names": self.sheet_names,
            "primary_sheet": self.primary_sheet,
            "title_banner": self.title_banner,
            "header_row_number": self.header_row_number,
            "raw_headers": self.raw_headers,
            "column_mapping": self.column_mapping,
            "total_grid_rows": self.total_grid_rows,
            "total_grid_cols": self.total_grid_cols,
            "empty_template_rows": self.empty_template_rows,
            "data_records_count": self.data_records_count,
            "drawingml_images_count": self.drawingml_images_count,
            "zip_media_files_count": len(self.zip_media_files),
            "zip_media_files": self.zip_media_files,
            "has_wps_cellimages": self.has_wps_cellimages,
            "image_anchored_rows_count": len(self.image_anchored_rows),
            "records": [r.to_dict() for r in self.records],
        }


def _extract_image_anchor_rows(ws) -> List[int]:
    """提取标准 DrawingML 图片所在的 1-based Excel 行号列表。"""
    rows: List[int] = []
    for img in getattr(ws, "_images", []):
        anchor = getattr(img, "anchor", None)
        if anchor is None:
            continue
        # TwoCellAnchor / OneCellAnchor
        frm = getattr(anchor, "_from", None)
        if frm is not None and hasattr(frm, "row"):
            rows.append(int(frm.row) + 1)  # openpyxl anchor row 是 0-based
    return sorted(rows)


def parse_excel_catalog(file_path: str | Path, *, sheet_name: Optional[str] = None) -> ParsedWorkbookResult:
    """只读解析 .xlsx / .xls 图库目录工作簿，返回结构化记录及嵌图分布。"""
    p = Path(file_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Excel 文件不存在: {p}")

    ext = p.suffix.lower()
    sha = sha256_file(p)

    if ext == ".xls":
        import xlrd

        wb = xlrd.open_workbook(str(p))
        try:
            snames = list(wb.sheet_names())
            target_name = sheet_name if sheet_name in snames else snames[0]
            ws = wb.sheet_by_name(target_name)
            grid: List[List[str]] = []
            for r in range(ws.nrows):
                grid.append([_clean_cell(ws.cell_value(r, c)) for c in range(ws.ncols)])
        finally:
            wb.release_resources()

        header_idx, col_map, raw_headers = detect_catalog_headers(grid)
        title_banner = " ".join(c for c in (grid[0] if header_idx > 0 else []) if c).strip()
        records, empty_cnt = _parse_data_rows(
            grid=grid,
            header_idx=header_idx,
            col_map=col_map,
            raw_headers=raw_headers,
            anchored_rows=set(),
        )
        return ParsedWorkbookResult(
            file_path=str(p),
            file_format=ext,
            sha256=sha,
            sheet_names=snames,
            primary_sheet=target_name,
            title_banner=title_banner,
            header_row_number=header_idx + 1 if header_idx >= 0 else 0,
            raw_headers=raw_headers,
            column_mapping=col_map,
            total_grid_rows=len(grid),
            total_grid_cols=len(grid[0]) if grid else 0,
            empty_template_rows=empty_cnt,
            data_records_count=len(records),
            drawingml_images_count=0,
            zip_media_files=[],
            has_wps_cellimages=False,
            image_anchored_rows=[],
            records=records,
        )

    if ext not in {".xlsx", ".xlsm"}:
        raise ValueError(f"不支持的 Excel 格式: {ext}")

    zip_media: List[str] = []
    has_wps = False
    with zipfile.ZipFile(p, "r") as zf:
        names = zf.namelist()
        zip_media = sorted(n for n in names if n.startswith("xl/media/") and not n.endswith("/"))
        has_wps = "xl/cellimages.xml" in names

    wb = openpyxl.load_workbook(p, read_only=False, data_only=True)
    try:
        snames = list(wb.sheetnames)
        target_name = sheet_name if sheet_name in snames else snames[0]
        ws = wb[target_name]
        max_r = ws.max_row or 0
        max_c = ws.max_column or 0
        grid = []
        for r in range(1, max_r + 1):
            grid.append([_clean_cell(ws.cell(r, c).value) for c in range(1, max_c + 1)])
        anchored_rows_list = _extract_image_anchor_rows(ws)
        images_count = len(getattr(ws, "_images", []))
    finally:
        wb.close()

    header_idx, col_map, raw_headers = detect_catalog_headers(grid)
    title_banner = " ".join(c for c in (grid[0] if header_idx > 0 else []) if c).strip()
    records, empty_cnt = _parse_data_rows(
        grid=grid,
        header_idx=header_idx,
        col_map=col_map,
        raw_headers=raw_headers,
        anchored_rows=set(anchored_rows_list),
    )

    return ParsedWorkbookResult(
        file_path=str(p),
        file_format=ext,
        sha256=sha,
        sheet_names=snames,
        primary_sheet=target_name,
        title_banner=title_banner,
        header_row_number=header_idx + 1 if header_idx >= 0 else 0,
        raw_headers=raw_headers,
        column_mapping=col_map,
        total_grid_rows=max_r,
        total_grid_cols=max_c,
        empty_template_rows=empty_cnt,
        data_records_count=len(records),
        drawingml_images_count=images_count,
        zip_media_files=zip_media,
        has_wps_cellimages=has_wps,
        image_anchored_rows=anchored_rows_list,
        records=records,
    )


def _parse_data_rows(
    *,
    grid: List[List[str]],
    header_idx: int,
    col_map: Dict[str, int],
    raw_headers: List[str],
    anchored_rows: set[int],
) -> Tuple[List[ExcelCatalogRecord], int]:
    if header_idx < 0:
        return [], len(grid)

    records: List[ExcelCatalogRecord] = []
    empty_rows = 0

    def get_col(row_vals: List[str], key: str) -> str:
        idx = col_map.get(key)
        if idx is None or idx >= len(row_vals):
            return ""
        return row_vals[idx]

    for r0 in range(header_idx + 1, len(grid)):
        row_vals = grid[r0]
        excel_row_num = r0 + 1
        has_any_text = any(bool(v.strip()) for v in row_vals)
        if not has_any_text:
            empty_rows += 1
            continue

        dno = get_col(row_vals, "drawing_no")
        pno = get_col(row_vals, "project_no")
        title = get_col(row_vals, "drawing_title")
        # 若只有序号而其他关键列均为空，视为空白占位模板行
        meaningful = any(
            bool(get_col(row_vals, k))
            for k in ("drawing_no", "project_no", "drawing_title", "material", "width_mm", "height_mm", "material_code")
        )
        if not meaningful:
            empty_rows += 1
            continue

        raw_dict = {
            (raw_headers[c] if c < len(raw_headers) and raw_headers[c] else f"col_{c+1}"): row_vals[c]
            for c in range(len(row_vals))
            if row_vals[c]
        }
        img_cell = get_col(row_vals, "section_image")
        has_img = (excel_row_num in anchored_rows) or (img_cell == "[WPS_DISPIMG]")
        records.append(
            ExcelCatalogRecord(
                row_number=excel_row_num,
                seq_no=get_col(row_vals, "seq_no"),
                project_no=pno,
                drawing_no=dno,
                normalized_drawing_no=normalize_drawing_no(dno),
                drawing_title=title,
                material=get_col(row_vals, "material"),
                width_mm=get_col(row_vals, "width_mm"),
                height_mm=get_col(row_vals, "height_mm"),
                material_code=get_col(row_vals, "material_code"),
                drawing_category=get_col(row_vals, "drawing_category"),
                revision=get_col(row_vals, "revision"),
                remarks=get_col(row_vals, "remarks"),
                has_section_image=has_img,
                raw_cells=raw_dict,
            )
        )
    return records, empty_rows
