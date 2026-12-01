"""内置「型材图库查询.html」与「_同步工具」发布器（纯 Python，不依赖外部 python.exe 或 COM）。

给定「正式入库文件夹」与「总账 Excel」后，在目标工作区自动形成标准格局：
  <publish_root>/
    ├── 型材图库/
    │     ├── 正式入库/          （official_dir，可位于此目录内或外部路径）
    │     └── _同步工具/
    │           ├── _截面预览/
    │           ├── 型材图库数据.js
    │           ├── 同步状态.js
    │           └── 同步状态.txt
    ├── <总账>.xls[x]
    └── 型材图库查询.html
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import struct
import unicodedata
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

import openpyxl
import xlrd
from PIL import Image

from core.config import get_project_root
from modules import ledger_admission
from modules.ledger_linker import _extract_wps_cellimages_zip, _read_ole2_streams

_COUNTERSIGN_STEM_RE = re.compile(
    r"(?:[\s_-]*(?:签字版)?会签)(?:[\s_-]*[（(]副本[）)])?$"
)
_IMAGE_ID_RE = re.compile(r"ID_[A-Fa-f0-9]{32}")
_EXCLUDED_TOP_DIRS = {"_同步工具", "VersionArchive", "VoidLibrary", "VoidArchive"}
_DRAWING_EXTS = {".dwg", ".dxf", ".pdf", ".png"}
_GENERATED_HTML_MARKER = "<!-- GDL_GENERATED_HTML_CATALOG -->"


def _catalog_key(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).upper()
    return "".join(ch for ch in text if ch.isalnum())


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _default_template_path() -> Path:
    candidates = [
        Path(__file__).resolve().parents[1] / "apps" / "desktop" / "assets" / "profile_catalog_query.html",
        get_project_root() / "apps" / "desktop" / "assets" / "profile_catalog_query.html",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[0]


def resolve_catalog_workspace(
    official_dir: str | Path | None,
    excel_path: str | Path | None,
) -> Dict[str, Path]:
    """根据已选中的正式入库目录与总账 Excel 计算标准输出格局路径。"""
    resolved_excel = Path(excel_path).expanduser().resolve() if excel_path else None
    resolved_official = Path(official_dir).expanduser().resolve() if official_dir else None

    if resolved_excel is not None:
        publish_root = resolved_excel.parent
    elif resolved_official is not None:
        if resolved_official.parent.name == "型材图库":
            publish_root = resolved_official.parent.parent
        else:
            publish_root = resolved_official.parent
    else:
        raise ValueError("需要至少指定正式入库目录或总账 Excel")

    catalog_dir = publish_root / "型材图库"
    if resolved_official is None:
        resolved_official = catalog_dir / "正式入库"
    sync_dir = catalog_dir / "_同步工具"
    preview_dir = sync_dir / "_截面预览"
    return {
        "publish_root": publish_root,
        "catalog_dir": catalog_dir,
        "official_dir": resolved_official,
        "sync_dir": sync_dir,
        "preview_dir": preview_dir,
        "catalog_js": sync_dir / "型材图库数据.js",
        "status_js": sync_dir / "同步状态.js",
        "status_txt": sync_dir / "同步状态.txt",
        "html_path": publish_root / "型材图库查询.html",
    }


def _biff_records(data: bytes, header: str, length_index: int) -> Iterable[Tuple[Tuple[int, ...], bytes]]:
    pos = 0
    size = struct.calcsize(header)
    while pos + size <= len(data):
        fields = struct.unpack_from(header, data, pos)
        end = pos + size + fields[length_index]
        if end > len(data):
            break
        yield fields[:-1], data[pos + size:end]
        pos = end


def _drawing_records(data: bytes) -> Iterable[Tuple[Tuple[int, ...], bytes]]:
    return _biff_records(data, "<HHI", 2)


def _continues_sheet_drawing(kind: int, data: bytes, previous_kind: Optional[int], continuing: bool) -> bool:
    if kind == 0xEC:
        return True
    if kind != 0x3C:
        return False
    if continuing:
        return True
    if previous_kind != 0x5D or len(data) < 8:
        return False
    flags, tag, length = struct.unpack_from("<HHI", data)
    return flags & 0xF == 0xF and tag == 0xF004 and length == len(data) - 8


def _extract_biff8_floating_images(workbook_stream: bytes, section_col_idx: int = 4) -> Dict[int, bytes]:
    entries = list(_biff_records(workbook_stream, "<HH", 1))
    try:
        sheet_offset = struct.unpack_from("<I", next(d for (t,), d in entries if t == 0x85))[0]
    except StopIteration:
        return {}

    def children(data: bytes, target_tag: int) -> List[bytes]:
        return [body for (_, tag), body in _drawing_records(data) if tag == target_tag]

    global_drawing = bytearray()
    continuing = False
    for (kind,), data in entries:
        if kind == 0x0A:
            break
        continuing = kind == 0xEB or (kind == 0x3C and continuing)
        if continuing:
            global_drawing.extend(data)

    stores = [
        store
        for group in children(bytes(global_drawing), 0xF000)
        for store in children(group, 0xF001)
    ]
    pictures = [entry for store in stores for entry in children(store, 0xF007)]

    sheet_drawing = bytearray()
    continuing = False
    previous_kind = None
    for (kind,), data in _biff_records(workbook_stream[sheet_offset:], "<HH", 1):
        if kind == 0x0A:
            break
        continuing = _continues_sheet_drawing(kind, data, previous_kind, continuing)
        if continuing:
            sheet_drawing.extend(data)
        previous_kind = kind

    def shapes(data: bytes) -> Iterable[bytes]:
        for (flags, tag), body in _drawing_records(data):
            if tag == 0xF004:
                yield body
            elif flags & 15 == 15:
                yield from shapes(body)

    single_uid = {0xF01D: 0x46A, 0xF01E: 0x6E0, 0xF01F: 0x7A8}
    result: Dict[int, bytes] = {}
    for shape in shapes(bytes(sheet_drawing)):
        anchor = next(iter(children(shape, 0xF010)), None)
        if anchor is None or len(anchor) != 18:
            continue
        _, column, _, row, top, _, _, end_row, bottom = struct.unpack("<9H", anchor)
        if end_row == row + 1 and bottom > 256 - top:
            row = end_row
        if column != section_col_idx or row < 2:
            continue
        for (flags, tag), body in _drawing_records(shape):
            if tag != 0xF00B:
                continue
            props = struct.iter_unpack("<HI", body[:(flags >> 4) * 6])
            index = next((value for prop, value in props if prop == 0x4104), 0)
            if not index or index > len(pictures):
                continue
            entry = pictures[index - 1]
            if len(entry) <= 36:
                continue
            blip_offset = 36 + entry[33]
            if blip_offset >= len(entry):
                continue
            try:
                (blip_flags, blip_tag), blip = next(_drawing_records(entry[blip_offset:]))
            except StopIteration:
                continue
            if blip_tag not in single_uid:
                continue
            offset = 17 if (blip_flags >> 4) == single_uid[blip_tag] else 33
            row_1based = row + 1
            if row_1based not in result and len(blip) > offset:
                result[row_1based] = blip[offset:]
    return result


def _iter_cell_images_zip(archive: zipfile.ZipFile) -> Iterable[Tuple[str, bytes]]:
    if "xl/cellImages.xml" not in archive.namelist() or "xl/_rels/cellImages.xml.rels" not in archive.namelist():
        return
    ns = {
        "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
        "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    }
    rel = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
    rels = ET.fromstring(archive.read("xl/_rels/cellImages.xml.rels"))
    targets = {entry.attrib["Id"]: entry.attrib["Target"] for entry in rels}
    root = ET.fromstring(archive.read("xl/cellImages.xml"))
    for pic in root.findall(".//xdr:pic", ns):
        c_nv_pr = pic.find("xdr:nvPicPr/xdr:cNvPr", ns)
        blip = pic.find(".//a:blip", ns)
        if c_nv_pr is None or blip is None or rel not in blip.attrib:
            continue
        ident = c_nv_pr.attrib.get("name", "")
        target = targets.get(blip.attrib[rel], "")
        if ident and target:
            member = posixpath.normpath(posixpath.join("xl", target)).lstrip("/")
            if member in archive.namelist():
                yield ident, archive.read(member)


def _store_preview_image(raw_bytes: bytes, preview_dir: Path) -> str:
    preview_dir.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(raw_bytes).hexdigest() + ".png"
    dest = preview_dir / name
    if not dest.exists():
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.thumbnail((700, 700))
            converted = img.convert("RGBA" if "A" in img.getbands() else "RGB")
            tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            try:
                converted.save(tmp, format="PNG")
                os.replace(tmp, dest)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
    return name


def _extract_section_images(
    excel_path: Path,
    raw_bytes: bytes,
    preview_dir: Path,
    section_col_idx: int,
) -> Dict[str, Dict[str, str]]:
    floating: Dict[str, str] = {}
    inline: Dict[str, str] = {}
    ext = excel_path.suffix.lower()

    if ext == ".xls":
        try:
            streams = _read_ole2_streams(excel_path)
            wb_stream = streams.get("Workbook") or streams.get("Book") or b""
            if wb_stream:
                for row_no, img_bytes in _extract_biff8_floating_images(
                    wb_stream, section_col_idx=section_col_idx
                ).items():
                    try:
                        floating[str(row_no)] = _store_preview_image(img_bytes, preview_dir)
                    except Exception:
                        continue
            for ident, (_img_ext, img_bytes) in _extract_wps_cellimages_zip(
                streams.get("ETCellImageData", b"")
            ).items():
                try:
                    inline[ident] = _store_preview_image(img_bytes, preview_dir)
                except Exception:
                    continue
        except Exception:
            pass
    elif ext in {".xlsx", ".xlsm"}:
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as archive:
                for ident, (_img_ext, img_bytes) in _extract_wps_cellimages_zip(archive).items():
                    try:
                        inline[ident] = _store_preview_image(img_bytes, preview_dir)
                    except Exception:
                        continue
        except Exception:
            pass
        try:
            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=False, data_only=True)
            try:
                ws = wb.worksheets[0]
                for img in getattr(ws, "_images", []) or []:
                    anchor = getattr(img, "anchor", None)
                    marker = getattr(anchor, "_from", None)
                    if marker is None:
                        continue
                    row_no = int(getattr(marker, "row", -1)) + 1
                    col_no = int(getattr(marker, "col", -1))
                    if col_no != section_col_idx or row_no < 2:
                        continue
                    data_fn = getattr(img, "_data", None)
                    if callable(data_fn):
                        img_bytes = data_fn()
                        if img_bytes and str(row_no) not in floating:
                            try:
                                floating[str(row_no)] = _store_preview_image(img_bytes, preview_dir)
                            except Exception:
                                continue
            finally:
                wb.close()
        except Exception:
            pass

    return {"floating": floating, "inline": inline}


def _clean_cell_value(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, float) and val.is_integer():
        return int(val)
    if isinstance(val, str):
        stripped = val.strip()
        return stripped if stripped else None
    return val


def _detect_column_map(rows: List[List[Any]]) -> Tuple[int, Dict[str, int]]:
    """探测表头行（0-based）与标准字段列映射。"""
    alias_lookup: Dict[str, Tuple[str, ...]] = {
        "seq": ("序号", "NO", "NO."),
        "project": ("项目号", "项目编号", "项目名称", "项目"),
        "code": ("模具编号", "图号", "模具图号", "模号", "图纸编号"),
        "material": ("材质", "材料", "牌号", "合金牌号"),
        "section": ("截面图", "断面图", "型材截面图", "截面示意图", "图纸截面图"),
        "width": ("总宽（MM）", "总宽(MM)", "总宽", "宽度（MM）", "宽度(MM)", "宽度"),
        "height": ("总高（MM）", "总高(MM)", "总高", "高度（MM）", "高度(MM)", "高度"),
    }
    norm_aliases = {
        key: {ledger_admission._normal(tok) for tok in tokens}
        for key, tokens in alias_lookup.items()
    }

    best_row = -1
    best_map: Dict[str, int] = {}
    for r_idx, row in enumerate(rows[:15]):
        found: Dict[str, int] = {}
        for c_idx, cell_val in enumerate(row):
            norm_tok = ledger_admission._normal(cell_val)
            if not norm_tok:
                continue
            for key, allowed in norm_aliases.items():
                if key not in found and norm_tok in allowed:
                    found[key] = c_idx
        if "code" in found and len(found) > len(best_map):
            best_row = r_idx
            best_map = found

    if best_row >= 0 and "code" in best_map:
        return best_row, best_map

    # 回退到标准 15 列第 2 行或第 1 行假设
    fallback_row = 1 if len(rows) > 2 else 0
    return fallback_row, {
        "seq": 0,
        "project": 1,
        "code": 2,
        "material": 3,
        "section": 4,
        "width": 5,
        "height": 6,
    }


def _read_workbook_rows(excel_path: Path, raw_bytes: bytes) -> Tuple[int, Dict[str, int], List[List[Any]], Dict[int, str]]:
    """读取工作表文本矩阵与截面公式映射（{0-based row: image_id}），不改动原文件。"""
    ext = excel_path.suffix.lower()
    rows: List[List[Any]] = []
    image_ids: Dict[int, str] = {}

    if ext == ".xls":
        book = xlrd.open_workbook(file_contents=raw_bytes)
        try:
            sheet = book.sheet_by_index(0)
            for r in range(sheet.nrows):
                rows.append([sheet.cell_value(r, c) for c in range(sheet.ncols)])
        finally:
            book.release_resources()
    elif ext in {".xlsx", ".xlsm"}:
        wb_vals = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
        try:
            ws_vals = wb_vals.worksheets[0]
            for row in ws_vals.iter_rows(values_only=True):
                rows.append(list(row))
        finally:
            wb_vals.close()
        try:
            wb_f = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=False)
            try:
                ws_f = wb_f.worksheets[0]
                header_row, col_map = _detect_column_map(rows)
                sec_col = col_map.get("section", 4)
                for r_idx, row in enumerate(ws_f.iter_rows(values_only=True)):
                    if r_idx > header_row and sec_col < len(row):
                        m = _IMAGE_ID_RE.search(str(row[sec_col] or ""))
                        if m:
                            image_ids[r_idx] = m.group(0)
            finally:
                wb_f.close()
        except Exception:
            pass
    else:
        raise ValueError(f"不支持的 Excel 格式: {excel_path.suffix}")

    header_row, col_map = _detect_column_map(rows)
    sec_col = col_map.get("section", 4)
    if ext == ".xls":
        for r_idx in range(header_row + 1, len(rows)):
            if sec_col < len(rows[r_idx]):
                m = _IMAGE_ID_RE.search(str(rows[r_idx][sec_col] or ""))
                if m:
                    image_ids[r_idx] = m.group(0)
    return header_row, col_map, rows, image_ids


def _format_file_href(file_path: Path, publish_root: Path) -> str:
    resolved_file = file_path.resolve()
    resolved_root = publish_root.resolve()
    try:
        rel = resolved_file.relative_to(resolved_root)
        return "./" + "/".join(quote(part) for part in rel.parts)
    except ValueError:
        return resolved_file.as_uri()


def _scan_drawing_files(
    *,
    catalog_dir: Path,
    official_dir: Path,
    publish_root: Path,
) -> Tuple[Dict[str, List[Dict[str, Any]]], List[Tuple[Path, str]]]:
    """扫描标准图库目录与正式入库目录，建立标准化编码 -> 文件列表索引。"""
    seen: set[str] = set()
    all_files: List[Tuple[Path, str]] = []
    resolved_official = official_dir.resolve()
    resolved_catalog = catalog_dir.resolve()

    def _add_file(fp: Path, rel_base: Optional[Path], prefix: str = "") -> None:
        key = str(fp.resolve()).casefold()
        if key in seen:
            return
        seen.add(key)
        if rel_base is not None:
            rel_str = str(fp.resolve().relative_to(rel_base))
        else:
            rel_str = f"{prefix}{fp.name}" if prefix else fp.name
        all_files.append((fp.resolve(), rel_str))

    if resolved_catalog.is_dir():
        for fp in sorted(resolved_catalog.rglob("*")):
            if not fp.is_file() or fp.suffix.lower() not in _DRAWING_EXTS:
                continue
            rel = fp.resolve().relative_to(resolved_catalog)
            if rel.parts and rel.parts[0] in _EXCLUDED_TOP_DIRS:
                continue
            _add_file(fp, resolved_catalog)

    if resolved_official.is_dir():
        is_inside_catalog = False
        try:
            resolved_official.relative_to(resolved_catalog)
            is_inside_catalog = True
        except ValueError:
            is_inside_catalog = False
        if not is_inside_catalog:
            for fp in sorted(resolved_official.rglob("*")):
                if not fp.is_file() or fp.suffix.lower() not in _DRAWING_EXTS:
                    continue
                _add_file(fp, None, prefix=f"{resolved_official.name}\\")

    by_key: Dict[str, List[Dict[str, Any]]] = {}
    for fp, rel_str in all_files:
        stem = fp.stem
        ext_low = fp.suffix.lower()
        is_countersigned = ext_low == ".pdf" and ("会签" in stem)
        if is_countersigned:
            stem = _COUNTERSIGN_STEM_RE.sub("", stem)
        norm_key = _catalog_key(stem)
        if not norm_key:
            continue
        label = "会签 PDF" if is_countersigned else ext_low.lstrip(".").upper()
        by_key.setdefault(norm_key, []).append(
            {
                "name": fp.name,
                "href": _format_file_href(fp, publish_root),
                "label": label,
                "official": fp.parent == resolved_official,
                "rel_str": rel_str,
            }
        )
    return by_key, all_files


def _build_html_from_template(template_path: Path, items: List[Dict[str, Any]]) -> str:
    tpl = template_path.read_text(encoding="utf-8")
    payload = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    rendered = re.sub(
        r'<script id="catalog" type="application/json">[\s\S]*?</script>',
        lambda _: f'<script id="catalog" type="application/json">{payload}</script>',
        tpl,
        count=1,
    )
    if _GENERATED_HTML_MARKER not in rendered:
        rendered = rendered.replace("</body>", f"{_GENERATED_HTML_MARKER}\n</body>")
    return rendered


def publish_html_catalog(
    *,
    official_dir: str | Path | None,
    excel_path: str | Path,
    template_path: str | Path | None = None,
    safety_guard: Any = None,
) -> Dict[str, Any]:
    """根据正式入库目录与 Excel 总账生成/更新「型材图库查询.html」与「_同步工具」。"""
    excel_file = Path(excel_path).expanduser().resolve()
    if not excel_file.is_file():
        raise FileNotFoundError(f"总账 Excel 不存在：{excel_file}")

    paths = resolve_catalog_workspace(official_dir, excel_file)
    for key in ("sync_dir", "preview_dir", "catalog_js", "status_js", "status_txt", "html_path"):
        if safety_guard is not None:
            safety_guard.assert_writable(paths[key], operation="html_catalog_publish")

    paths["official_dir"].mkdir(parents=True, exist_ok=True)
    paths["catalog_dir"].mkdir(parents=True, exist_ok=True)
    paths["sync_dir"].mkdir(parents=True, exist_ok=True)
    paths["preview_dir"].mkdir(parents=True, exist_ok=True)

    raw_bytes = excel_file.read_bytes()
    header_row, col_map, rows, image_ids = _read_workbook_rows(excel_file, raw_bytes)
    sec_col = col_map.get("section", 4)
    pictures = _extract_section_images(excel_file, raw_bytes, paths["preview_dir"], sec_col)

    by_key, all_files = _scan_drawing_files(
        catalog_dir=paths["catalog_dir"],
        official_dir=paths["official_dir"],
        publish_root=paths["publish_root"],
    )

    headers = rows[header_row] if 0 <= header_row < len(rows) else []
    code_col = col_map.get("code", 2)
    project_col = col_map.get("project", 1)
    material_col = col_map.get("material", 3)
    width_col = col_map.get("width", 5)
    height_col = col_map.get("height", 6)

    linked_rel_paths: set[str] = set()
    items: List[Dict[str, Any]] = []
    for r_idx in range(header_row + 1, len(rows)):
        row = rows[r_idx]
        raw_code = _clean_cell_value(row[code_col] if code_col < len(row) else None)
        if raw_code is None:
            continue
        code = str(raw_code)
        code_key = _catalog_key(code)
        if not code_key:
            continue

        fields: List[List[Any]] = []
        for c_idx, raw_title in enumerate(headers):
            if c_idx == sec_col:
                continue
            title_val = _clean_cell_value(raw_title)
            if not title_val:
                continue
            title_str = re.sub(r"\s*\r?\n\s*", " ", str(title_val))
            cell_val = _clean_cell_value(row[c_idx] if c_idx < len(row) else None)
            fields.append([title_str, cell_val])

        matches_for_code = by_key.get(code_key, [])
        for link in matches_for_code:
            linked_rel_paths.add(link["rel_str"])

        file_links: List[Dict[str, str]] = []
        for role in ("PDF", "会签 PDF", "DWG", "DXF", "PNG"):
            variants = [entry for entry in matches_for_code if entry["label"] == role]
            official_variants = [entry for entry in variants if entry["official"]]
            chosen = official_variants or variants
            for entry in chosen:
                file_links.append({
                    "name": entry["name"],
                    "href": entry["href"],
                    "label": entry["label"],
                })

        img_id = image_ids.get(r_idx, "")
        img_name = ""
        if img_id:
            img_name = pictures["inline"].get(img_id, "")
        if not img_name:
            img_name = pictures["floating"].get(str(r_idx + 1), "")
        img_href = (
            "./" + "/".join(quote(part) for part in ("型材图库", "_同步工具", "_截面预览", img_name))
            if img_name
            else None
        )

        items.append(
            {
                "code": code,
                "project": _clean_cell_value(row[project_col] if project_col < len(row) else None),
                "material": _clean_cell_value(row[material_col] if material_col < len(row) else None),
                "w": _clean_cell_value(row[width_col] if width_col < len(row) else None),
                "h": _clean_cell_value(row[height_col] if height_col < len(row) else None),
                "fields": fields,
                "imageId": img_id,
                "files": file_links,
                "image": img_href,
            }
        )

    unlinked: List[Dict[str, str]] = []
    for fp, rel_str in all_files:
        if rel_str in linked_rel_paths:
            continue
        kind = "供应商参考" if fp.name.startswith("华建标准") else "待核对"
        unlinked.append({
            "path": rel_str,
            "href": _format_file_href(fp, paths["publish_root"]),
            "kind": kind,
        })

    now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    payload_dict = {
        "version": uuid.uuid4().hex,
        "updated": now_text,
        "items": items,
        "unlinked": unlinked,
    }
    json_text = json.dumps(payload_dict, ensure_ascii=False, separators=(",", ":"))
    json_text = json_text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    _atomic_write_text(paths["catalog_js"], f"window.receiveProfileCatalog({json_text});")

    status_msg = f"已同步 {now_text}，共 {len(items)} 条"
    status_json = json.dumps({"message": status_msg, "failed": False}, ensure_ascii=False, separators=(",", ":"))
    _atomic_write_text(paths["status_js"], f"window.receiveProfileSyncStatus({status_json});")
    _atomic_write_text(paths["status_txt"], status_msg)

    tpl_path = Path(template_path) if template_path else _default_template_path()
    html_path = paths["html_path"]
    should_write_html = (
        not html_path.exists()
        or _GENERATED_HTML_MARKER in html_path.read_text(encoding="utf-8", errors="ignore")
    )
    if should_write_html and tpl_path.is_file():
        _atomic_write_text(html_path, _build_html_from_template(tpl_path, items))

    return {
        "publish_root": str(paths["publish_root"]),
        "html_path": str(html_path),
        "catalog_dir": str(paths["catalog_dir"]),
        "official_dir": str(paths["official_dir"]),
        "sync_dir": str(paths["sync_dir"]),
        "item_count": len(items),
        "unlinked_count": len(unlinked),
        "image_count": sum(1 for item in items if item.get("image")),
    }
