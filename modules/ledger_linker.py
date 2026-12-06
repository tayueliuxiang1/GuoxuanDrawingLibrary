"""Excel 当前总账只读解析、单元格锚点嵌图提取与图库文件关联引擎。

核心原则（只读不改）：
1. 绝不修改、写回、重命名或移动原始 Excel 总账及原始图库中的 CAD / PDF 文件。
2. 仅依据单元格精确锚点（`DISPIMG` ImageID、BIFF8 `OfficeArtClientAnchor`、DrawingML `OneCellAnchor`/`TwoCellAnchor`）
   绑定截面缩略图；任何跨多行或重叠冲突的图片绝不按提取顺序猜测，而是标记为 `ambiguous` 并保留异常明细。
3. 文件关联仅应用基础规则（`<图号>.dwg/.dxf/.pdf`）与两条明确后缀规则（`<图号>(1).pdf` 副本、`<图号>_会签.pdf` / `<图号>会签.pdf`），
   不做其他版本词尾或语义猜图号。
4. 材质冲突遵循规则 B：保留所有原始材质来源与冲突提示，不静默覆盖任何一方材质字段。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import struct
import uuid
import zipfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import openpyxl
import pymupdf
import xlrd

from core.database import DatabaseManager, utc_now_iso
from core.hashing import sha256_file
from core.rules.engineering_rule_engine import (
    CLASSIFICATION_CONFLICT,
    classify_material_collection,
    classify_material_pair,
)
from core.security import SafetyGuard
from modules.drawing_identity import (
    _canonical_material_key,
    extract_title_block_metadata,
    normalize_drawing_no,
)
from modules.drawing_organizer import format_group_type_display
from modules.excel_catalog import CATALOG_HEADER_ALIASES, detect_catalog_headers

SUPPORTED_DRAWING_EXTS = {".dwg", ".dxf", ".pdf"}
_DISPIMG_RE = re.compile(r'^=DISPIMG\(\s*"([^"]+)"', re.IGNORECASE)
_SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\s]+')


def _safe_token(text: str, default: str = "item") -> str:
    cleaned = _SAFE_NAME_RE.sub("_", (text or "").strip()).strip("._")
    return cleaned[:48] or default


def _format_cell_display(val: Any, *, is_numeric: bool = False, prefer_int: bool = False) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return str(val)
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if val.is_integer():
            return str(int(val))
        return f"{val:g}"
    s = str(val).strip()
    if prefer_int and s.endswith(".0") and s[:-2].isdigit():
        return s[:-2]
    return s


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# OLE2 / BIFF8 / OOXML 只读嵌图提取（绝不改写原 Excel）
# ---------------------------------------------------------------------------

def _read_ole2_streams(path: Path) -> Dict[str, bytes]:
    """纯 Python 只读解析 OLE2 Compound Binary File（.xls），返回流名 -> 字节字典。"""
    data = path.read_bytes()
    if len(data) < 512 or data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ValueError(f"非标准 OLE2 .xls 文件: {path}")

    sector_shift = struct.unpack_from("<H", data, 0x1E)[0]
    mini_sector_shift = struct.unpack_from("<H", data, 0x20)[0]
    sector_size = 1 << sector_shift
    mini_sector_size = 1 << mini_sector_shift

    num_fat_sectors = struct.unpack_from("<I", data, 0x2C)[0]
    first_dir_sector = struct.unpack_from("<i", data, 0x30)[0]
    mini_cutoff = struct.unpack_from("<I", data, 0x38)[0]
    first_minifat_sector = struct.unpack_from("<i", data, 0x3C)[0]
    num_minifat_sectors = struct.unpack_from("<I", data, 0x40)[0]
    first_difat_sector = struct.unpack_from("<i", data, 0x44)[0]
    num_difat_sectors = struct.unpack_from("<I", data, 0x48)[0]

    def sector_offset(sec_id: int) -> int:
        return (sec_id + 1) * sector_size

    fat_sec_ids = list(struct.unpack_from("<109i", data, 0x4C))
    difat_sec = first_difat_sector
    entries_per_difat = (sector_size // 4) - 1
    seen_difat: set[int] = set()
    for _ in range(num_difat_sectors):
        if difat_sec < 0 or difat_sec in seen_difat:
            break
        seen_difat.add(difat_sec)
        off = sector_offset(difat_sec)
        if off + sector_size > len(data):
            break
        fat_sec_ids.extend(struct.unpack_from(f"<{entries_per_difat}i", data, off))
        difat_sec = struct.unpack_from("<i", data, off + entries_per_difat * 4)[0]
    fat_sec_ids = [s for s in fat_sec_ids[:num_fat_sectors] if s >= 0]

    fat: List[int] = []
    entries_per_sec = sector_size // 4
    for s in fat_sec_ids:
        off = sector_offset(s)
        if off + sector_size <= len(data):
            fat.extend(struct.unpack_from(f"<{entries_per_sec}i", data, off))

    def read_chain(start_sec: int, size: Optional[int] = None) -> bytes:
        out = bytearray()
        sec = start_sec
        seen: set[int] = set()
        while sec >= 0 and sec not in seen:
            seen.add(sec)
            off = sector_offset(sec)
            if off + sector_size > len(data):
                break
            out.extend(data[off : off + sector_size])
            sec = fat[sec] if sec < len(fat) else -2
        return bytes(out[:size]) if size is not None else bytes(out)

    minifat: List[int] = []
    if first_minifat_sector >= 0 and num_minifat_sectors > 0:
        mf_bytes = read_chain(first_minifat_sector)
        cnt = len(mf_bytes) // 4
        if cnt > 0:
            minifat = list(struct.unpack_from(f"<{cnt}i", mf_bytes, 0))

    dir_bytes = read_chain(first_dir_sector)
    dir_entries: List[Tuple[str, int, int, int]] = []
    for pos in range(0, len(dir_bytes), 128):
        entry = dir_bytes[pos : pos + 128]
        if len(entry) < 128:
            break
        name_len = struct.unpack_from("<H", entry, 0x40)[0]
        obj_type = entry[0x42]
        name = (
            entry[: max(0, name_len - 2)].decode("utf-16le", errors="ignore")
            if name_len >= 2
            else ""
        )
        start_sec = struct.unpack_from("<i", entry, 0x74)[0]
        stream_size = struct.unpack_from("<Q", entry, 0x78)[0] & 0xFFFFFFFF
        dir_entries.append((name, obj_type, start_sec, stream_size))

    root_ministream = b""
    if dir_entries and dir_entries[0][1] == 5 and dir_entries[0][2] >= 0:
        root_ministream = read_chain(dir_entries[0][2], dir_entries[0][3])

    def read_mini_chain(start_sec: int, size: int) -> bytes:
        out = bytearray()
        sec = start_sec
        seen: set[int] = set()
        while sec >= 0 and sec not in seen and len(out) < size:
            seen.add(sec)
            off = sec * mini_sector_size
            out.extend(root_ministream[off : off + mini_sector_size])
            sec = minifat[sec] if sec < len(minifat) else -2
        return bytes(out[:size])

    streams: Dict[str, bytes] = {}
    for name, obj_type, start_sec, size in dir_entries:
        if obj_type == 2 and name:
            if size < mini_cutoff and start_sec >= 0:
                streams[name] = read_mini_chain(start_sec, size)
            elif start_sec >= 0:
                streams[name] = read_chain(start_sec, size)
            else:
                streams[name] = b""
    return streams


def _extract_wps_cellimages_zip(source: bytes | zipfile.ZipFile) -> Dict[str, Tuple[str, bytes]]:
    """从 WPS ETCellImageData 或 .xlsx Zip 中按 ID_... 键读取精确嵌图字典 {img_id: (ext, bytes)}。"""
    if not source:
        return {}

    own_zf = False
    if isinstance(source, zipfile.ZipFile):
        zf = source
    else:
        try:
            zf = zipfile.ZipFile(io.BytesIO(source))
            own_zf = True
        except Exception:
            return {}

    id_to_image: Dict[str, Tuple[str, bytes]] = {}
    try:
        names = set(zf.namelist())
        rels_path = None
        ci_path = None
        for cand in ("xl/_rels/cellImages.xml.rels", "xl/_rels/cellimages.xml.rels"):
            if cand in names:
                rels_path = cand
                break
        for cand in ("xl/cellImages.xml", "xl/cellimages.xml"):
            if cand in names:
                ci_path = cand
                break
        if not ci_path or not rels_path:
            return {}

        rid_to_member: Dict[str, str] = {}
        rels_root = ET.fromstring(zf.read(rels_path))
        for rel in rels_root:
            rid = rel.attrib.get("Id", "")
            target = rel.attrib.get("Target", "").lstrip("/")
            if rid and target:
                member = target if target.startswith("xl/") else f"xl/{target}"
                rid_to_member[rid] = member

        ci_root = ET.fromstring(zf.read(ci_path))
        r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        for elem in ci_root.iter():
            tag_local = elem.tag.rsplit("}", 1)[-1]
            if tag_local != "cellImage":
                continue
            img_id = ""
            rid = ""
            for sub in elem.iter():
                sub_local = sub.tag.rsplit("}", 1)[-1]
                if sub_local == "cNvPr" and sub.attrib.get("name"):
                    img_id = str(sub.attrib["name"]).strip()
                elif sub_local == "blip":
                    rid = str(sub.attrib.get(f"{{{r_ns}}}embed", "") or "")
            member = rid_to_member.get(rid, "")
            if img_id and member and member in names:
                ext = Path(member).suffix.lower() or ".png"
                id_to_image[img_id] = (ext, zf.read(member))
    finally:
        if own_zf:
            zf.close()
    return id_to_image


def embedded_picture_manifest(path: str | Path) -> list[tuple[str, str, str]]:
    """只读汇总 XLS 真实内嵌图片：来源、精确单元格锚点、图片内容摘要。

    这是总账私有流闸门的语义层：WPS 保存时可能重写 ETCellImageData / ETExtData
    的内部字节，但只要每张实际图片仍在原单元格且内容不变，就不应拦写回。
    """
    source = Path(path)
    streams = _read_ole2_streams(source)
    book = xlrd.open_workbook(str(source))
    try:
        sheet_names = list(book.sheet_names())
        dispimg_cells: list[tuple[str, int, int, str]] = []
        for name in sheet_names:
            sheet = book.sheet_by_name(name)
            for row in range(sheet.nrows):
                for col in range(sheet.ncols):
                    value = sheet.cell_value(row, col)
                    if isinstance(value, str) and value.strip().startswith("=DISPIMG("):
                        matched = _DISPIMG_RE.match(value.strip())
                        if matched:
                            dispimg_cells.append((name, row, col, matched.group(1)))
    finally:
        book.release_resources()

    result: list[tuple[str, str, str]] = []
    wps_images = _extract_wps_cellimages_zip(streams.get("ETCellImageData", b""))
    used_ids: set[str] = set()
    for name, row, col, image_id in sorted(dispimg_cells):
        entry = wps_images.get(image_id)
        anchor = f"{name}:R{row + 1}C{col + 1}"
        if entry is None:
            result.append(("dispimg-unmatched", anchor, image_id))
            continue
        used_ids.add(image_id)
        result.append(("dispimg", anchor, _sha256_bytes(entry[1])))
    for image_id, (_ext, image_bytes) in sorted(wps_images.items()):
        if image_id not in used_ids:
            result.append(("dispimg-orphan", image_id, _sha256_bytes(image_bytes)))

    if "Workbook" in streams:
        blips, drawings = _parse_biff8_embedded_drawings(streams["Workbook"], sheet_names)
        for name, shapes in drawings.items():
            for shape in shapes:
                pib = shape.get("pib")
                anchor = shape.get("anchor")
                if not pib or not anchor or not 1 <= int(pib) <= len(blips):
                    continue
                digest = _sha256_bytes(blips[int(pib) - 1][1])
                result.append(("floating", f"{name}:{json.dumps(anchor, sort_keys=True)}", digest))
    return sorted(result)


def compare_embedded_picture_manifests(before, after) -> dict:
    """对比真实内嵌图片清单，返回适合回执/错误提示的差异摘要。"""
    missing = sorted(set(before) - set(after))
    added = sorted(set(after) - set(before))
    return {
        "before_count": len(before),
        "after_count": len(after),
        "missing": [f"{source}:{anchor}:{digest[:12]}" for source, anchor, digest in missing],
        "added": [f"{source}:{anchor}:{digest[:12]}" for source, anchor, digest in added],
        "same": not missing and not added,
    }


def _decode_officeart_blip(b_type: int, b_inst: int, payload: bytes) -> Tuple[str, bytes]:
    """解包 OfficeArtBlip 记录（PNG/JPEG/TIFF/DIB），返回 (文件后缀, 图片字节)。"""
    # 2-UID variants: PNG 0x6E1, JPEG 0x46B/0x6E3, DIB 0x7A9, TIFF 0x6E5
    double_uid_insts = {0x6E1, 0x46B, 0x6E3, 0x7A9, 0x6E5}
    skip = 33 if b_inst in double_uid_insts else 17
    if len(payload) <= skip:
        return "", b""
    raw = payload[skip:]
    ext_map = {
        0xF01D: ".jpg",
        0xF01E: ".png",
        0xF01F: ".bmp",
        0xF029: ".tif",
        0xF02A: ".jpg",
    }
    ext = ext_map.get(b_type, ".bin")
    if b_type == 0xF01F and not raw.startswith(b"BM"):
        # DIB lacks BITMAPFILEHEADER; convert via PIL if possible or return empty
        try:
            from PIL import Image

            # Prepend 14-byte BITMAPFILEHEADER
            bi_size = struct.unpack_from("<I", raw, 0)[0]
            bf_size = 14 + len(raw)
            header = struct.pack("<2sIHHI", b"BM", bf_size, 0, 0, 14 + bi_size)
            im = Image.open(io.BytesIO(header + raw))
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return ".png", buf.getvalue()
        except Exception:
            return "", b""
    return ext, raw


def _parse_biff8_embedded_drawings(
    wb_bytes: bytes, sheet_names: List[str]
) -> Tuple[List[Tuple[str, bytes]], Dict[str, List[Dict[str, Any]]]]:
    """从 BIFF8 Workbook 字节流只读解析全局 BLIP 图片库及各工作表浮动形状锚点。"""
    pos = 0
    recs: List[Tuple[int, bytes]] = []
    while pos + 4 <= len(wb_bytes):
        rec_id, rec_len = struct.unpack_from("<HH", wb_bytes, pos)
        payload = wb_bytes[pos + 4 : pos + 4 + rec_len]
        recs.append((rec_id, payload))
        pos += 4 + rec_len

    # 提取 Globals MSODRAWINGGROUP (0x00EB + CONTINUE 0x003C)
    dgg_buf = bytearray()
    in_dgg = False
    cur_bof_type: Optional[int] = None
    sheet_draw_bufs: List[bytearray] = []
    last_ec_or_cont = False
    previous_id = None

    for rec_id, payload in recs:
        if rec_id == 0x0809:  # BOF
            bof_type = struct.unpack_from("<H", payload, 2)[0] if len(payload) >= 4 else 0
            cur_bof_type = bof_type
            in_dgg = False
            last_ec_or_cont = False
            if bof_type == 0x0010:
                sheet_draw_bufs.append(bytearray())
        elif rec_id == 0x00EB and cur_bof_type == 0x0005:
            dgg_buf.extend(payload)
            in_dgg = True
        elif rec_id == 0x003C and in_dgg:
            dgg_buf.extend(payload)
        else:
            in_dgg = False

        if cur_bof_type == 0x0010 and sheet_draw_bufs:
            if rec_id == 0x00EC:
                sheet_draw_bufs[-1].extend(payload)
                last_ec_or_cont = True
            elif rec_id == 0x003C and last_ec_or_cont:
                sheet_draw_bufs[-1].extend(payload)
            elif rec_id == 0x003C and previous_id == 0x005D and len(payload) >= 8:
                # Excel sometimes stores a complete OfficeArt shape in a
                # CONTINUE after OBJ instead of another MSODRAWING record.
                flags, kind, length = struct.unpack_from("<HHI", payload)
                last_ec_or_cont = flags & 0xF == 0xF and kind == 0xF004 and length == len(payload) - 8
                if last_ec_or_cont:
                    sheet_draw_bufs[-1].extend(payload)
            else:
                last_ec_or_cont = False
        previous_id = rec_id

    # 解码 OfficeArtFBSE (0xF007) -> 1-based BLIP 列表
    blips: List[Tuple[str, bytes]] = []

    def walk_dgg(buf: bytes, start: int, end: int) -> None:
        cur = start
        while cur + 8 <= end:
            ver_inst, rtype, rlen = struct.unpack_from("<HHI", buf, cur)
            ver = ver_inst & 0x0F
            b0 = cur + 8
            b1 = min(end, b0 + rlen)
            if ver == 0xF:
                walk_dgg(buf, b0, b1)
            elif rtype == 0xF007 and b0 + 36 <= b1:
                cb_name = buf[b0 + 33]
                emb_off = b0 + 36 + cb_name
                if emb_off + 8 <= b1:
                    bvi, bt, bl = struct.unpack_from("<HHI", buf, emb_off)
                    binst = (bvi >> 4) & 0xFFF
                    ext, img_bytes = _decode_officeart_blip(
                        bt, binst, buf[emb_off + 8 : min(b1, emb_off + 8 + bl)]
                    )
                    blips.append((ext, img_bytes))
                else:
                    blips.append(("", b""))
            cur = b1

    walk_dgg(bytes(dgg_buf), 0, len(dgg_buf))

    shapes_by_sheet: Dict[str, List[Dict[str, Any]]] = {}
    for idx, draw_buf in enumerate(sheet_draw_bufs):
        sname = sheet_names[idx] if idx < len(sheet_names) else f"Sheet{idx+1}"
        found: List[Dict[str, Any]] = []
        raw_bytes = bytes(draw_buf)

        def walk_dg(buf: bytes, start: int, end: int) -> None:
            cur = start
            while cur + 8 <= end:
                ver_inst, rtype, rlen = struct.unpack_from("<HHI", buf, cur)
                ver = ver_inst & 0x0F
                b0 = cur + 8
                b1 = min(end, b0 + rlen)
                if rtype == 0xF004:  # SpContainer
                    c_cur = b0
                    spid = None
                    pib = None
                    name = ""
                    anchor = None
                    while c_cur + 8 <= b1:
                        cv, ct, cl = struct.unpack_from("<HHI", buf, c_cur)
                        cb0 = c_cur + 8
                        cb1 = min(b1, cb0 + cl)
                        if ct == 0xF00A and cl >= 8:
                            spid = struct.unpack_from("<I", buf, cb0)[0]
                        elif ct == 0xF00B:
                            n_props = (cv >> 4) & 0xFFF
                            c_off = cb0 + n_props * 6
                            for pi in range(n_props):
                                if cb0 + (pi + 1) * 6 > cb1:
                                    break
                                pid_flags, pval = struct.unpack_from("<HI", buf, cb0 + pi * 6)
                                pid = pid_flags & 0x3FFF
                                if pid_flags & 0x8000:
                                    cdata = buf[c_off : c_off + pval]
                                    c_off += pval
                                    if pid == 0x0380:
                                        name = cdata.decode("utf-16le", errors="ignore").rstrip("\x00")
                                elif pid == 0x0104:
                                    pib = int(pval)
                        elif ct == 0xF010 and cl >= 18:
                            flag, c1, dx1, r1, dy1, c2, dx2, r2, dy2 = struct.unpack_from(
                                "<HHHHHHHHH", buf, cb0
                            )
                            anchor = {
                                "flag": flag,
                                "col1": c1 + 1,
                                "dx1": dx1,
                                "row1": r1 + 1,
                                "dy1": dy1,
                                "col2": c2 + 1,
                                "dx2": dx2,
                                "row2": r2 + 1,
                                "dy2": dy2,
                            }
                        c_cur = cb1
                    if pib is not None or anchor is not None:
                        found.append(
                            {"spid": spid, "pib": pib, "name": name, "anchor": anchor}
                        )
                elif ver == 0xF:
                    walk_dg(buf, b0, b1)
                cur = b1

        walk_dg(raw_bytes, 0, len(raw_bytes))
        shapes_by_sheet[sname] = found

    return blips, shapes_by_sheet


def _resolve_biff8_shape_row(anchor: Optional[Dict[str, int]]) -> Tuple[int, int, str, str]:
    """根据 BIFF8 ClientAnchor 判断唯一绑定行号；跨多行或重叠不明时拒绝猜测。"""
    if not anchor:
        return 0, 0, "unmatched", "缺少 ClientAnchor 坐标"
    r1 = int(anchor["row1"])
    r2 = int(anchor["row2"])
    dy1 = int(anchor["dy1"])
    dy2 = int(anchor["dy2"])
    c1 = int(anchor["col1"])
    if r1 == r2:
        return r1, c1, "matched", f"单元格精确锚定 (第 {r1} 行)"
    if r2 == r1 + 1:
        span1 = max(0, 256 - dy1)
        span2 = max(0, dy2)
        if span2 > span1 * 2 and span1 <= 24:
            return r2, c1, "matched", f"主面积锚定至第 {r2} 行 (上沿越界 {span1}/256)"
        if span1 > span2 * 2 and span2 <= 24:
            return r1, c1, "matched", f"主面积锚定至第 {r1} 行 (下沿越界 {span2}/256)"
    return 0, c1, "ambiguous", f"图片跨越第 {r1}~{r2} 行，无法唯一归属单行记录"


def _resolve_xlsx_image_row(img: Any) -> Tuple[int, int, str, str]:
    """根据 openpyxl TwoCellAnchor / OneCellAnchor 解析 .xlsx 图片唯一行号。"""
    anchor = getattr(img, "anchor", None)
    if anchor is None:
        return 0, 0, "unmatched", "缺少 DrawingML Anchor 锚点"
    frm = getattr(anchor, "_from", None)
    if frm is None or not hasattr(frm, "row"):
        return 0, 0, "unmatched", "DrawingML Anchor 缺少起始单元格坐标"
    r1 = int(frm.row) + 1
    c1 = int(getattr(frm, "col", 0) or 0) + 1
    to = getattr(anchor, "to", None)
    if to is None or not hasattr(to, "row"):
        return r1, c1, "matched", f"OneCellAnchor 精确锚定 (第 {r1} 行)"
    r2 = int(to.row) + 1
    to_row_off = int(getattr(to, "rowOff", 0) or 0)
    if r1 == r2:
        return r1, c1, "matched", f"TwoCellAnchor 精确锚定 (第 {r1} 行)"
    if r2 == r1 + 1 and to_row_off <= 20000:
        return r1, c1, "matched", f"TwoCellAnchor 精确锚定 (第 {r1} 行，底边贴格线)"
    return 0, c1, "ambiguous", f"TwoCellAnchor 跨越第 {r1}~{r2} 行，无法唯一归属单行记录"


# ---------------------------------------------------------------------------
# 数据结构与 Excel 总账读取
# ---------------------------------------------------------------------------

@dataclass
class LedgerWorkbookData:
    workbook_path: str
    workbook_sha256: str
    file_format: str
    sheet_names: List[str]
    records: List[Dict[str, Any]]
    images: List[Dict[str, Any]]
    ambiguous_images_count: int = 0


def _save_image_asset(
    assets_dir: Path,
    *,
    sheet_name: str,
    row_index: int,
    raw_drawing_no: str,
    suffix_tag: str,
    ext: str,
    data: bytes,
) -> Tuple[str, str]:
    sha = _sha256_bytes(data)
    ext_norm = ext if ext.startswith(".") else f".{ext}"
    if ext_norm == ".bin" or not ext_norm:
        ext_norm = ".png" if data.startswith(b"\x89PNG\r\n\x1a\n") else ".bin"
    s_tag = _safe_token(sheet_name, "sheet")
    d_tag = _safe_token(raw_drawing_no, "unmatched")
    fname = f"{s_tag}_r{row_index:04d}_{d_tag}_{suffix_tag}_{sha[:10]}{ext_norm}"
    target = assets_dir / fname
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink() or not target.resolve().is_relative_to(assets_dir.resolve()):
        raise ValueError("截面图缓存路径不安全")
    if not target.is_file() or sha256_file(target) != sha:
        temporary = target.with_name(target.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            with temporary.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    return str(target.resolve()), sha


def read_excel_ledger_readonly(
    excel_path: str | Path,
    *,
    assets_dir: str | Path,
    safety_guard: Optional[SafetyGuard] = None,
) -> LedgerWorkbookData:
    """严格只读读取 .xls / .xlsx 总账记录与单元格锚点截面图，并将图片写入专用资产目录。"""
    p = Path(excel_path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Excel 总账文件不存在: {p}")
    ext = p.suffix.lower()
    if ext not in {".xls", ".xlsx", ".xlsm"}:
        raise ValueError(f"不支持的 Excel 总账格式: {ext}")

    out_assets = Path(assets_dir).expanduser().resolve()
    if safety_guard is not None:
        safety_guard.assert_writable(out_assets, operation="save_ledger_assets")
    out_assets.mkdir(parents=True, exist_ok=True)

    wb_sha = sha256_file(p)
    scoped_assets_dir = (out_assets / wb_sha[:12]).resolve()
    if safety_guard is not None:
        safety_guard.assert_writable(scoped_assets_dir, operation="save_ledger_assets")
    scoped_assets_dir.mkdir(parents=True, exist_ok=True)

    records: List[Dict[str, Any]] = []
    images: List[Dict[str, Any]] = []
    sheet_names: List[str] = []

    if ext == ".xls":
        streams = _read_ole2_streams(p)
        wps_id_map = _extract_wps_cellimages_zip(streams.get("ETCellImageData", b""))

        wb = xlrd.open_workbook(str(p))
        try:
            sheet_names = list(wb.sheet_names())
            blips, biff_shapes_by_sheet = _parse_biff8_embedded_drawings(
                streams.get("Workbook", b""), sheet_names
            )

            for sname in sheet_names:
                ws = wb.sheet_by_name(sname)
                grid: List[List[str]] = []
                raw_formulas: Dict[Tuple[int, int], str] = {}
                for r0 in range(ws.nrows):
                    row_vals: List[str] = []
                    for c0 in range(ws.ncols):
                        val = ws.cell_value(r0, c0)
                        ct = ws.cell_type(r0, c0)
                        sval = _format_cell_display(
                            val, is_numeric=(ct == xlrd.XL_CELL_NUMBER), prefer_int=True
                        )
                        if isinstance(val, str) and val.strip().startswith("=DISPIMG("):
                            raw_formulas[(r0 + 1, c0 + 1)] = val.strip()
                        row_vals.append(sval)
                    grid.append(row_vals)

                header_idx, col_map, raw_headers = detect_catalog_headers(grid)
                if header_idx < 0 or "drawing_no" not in col_map:
                    continue

                # 解析该 sheet 的数据行（1-based row_index）
                sheet_row_map: Dict[int, Dict[str, Any]] = {}
                for r0 in range(header_idx + 1, len(grid)):
                    row_vals = grid[r0]
                    row_index = r0 + 1
                    rec = _build_row_record(
                        sheet_name=sname,
                        row_index=row_index,
                        row_vals=row_vals,
                        col_map=col_map,
                        raw_headers=raw_headers,
                    )
                    if rec is None:
                        continue
                    records.append(rec)
                    sheet_row_map[row_index] = rec

                # 绑定 1：单元格 =DISPIMG("ID_...", 1)
                used_wps_ids: set[str] = set()
                img_col_idx = (col_map.get("section_image", -1) + 1)
                row_image_candidates: Dict[int, List[Dict[str, Any]]] = defaultdict(list)

                for (r1, c1), formula in sorted(raw_formulas.items()):
                    m = _DISPIMG_RE.match(formula)
                    if not m:
                        continue
                    img_id = m.group(1)
                    used_wps_ids.add(img_id)
                    if img_id not in wps_id_map:
                        entry = {
                            "sheet_name": sname,
                            "image_source": "dispimg",
                            "shape_name": img_id,
                            "anchor_row": r1 if r1 in sheet_row_map else 0,
                            "anchor_col": c1,
                            "row_span": f"{r1}:{c1}",
                            "asset_path": "",
                            "image_sha256": "",
                            "bind_status": "unmatched",
                            "bind_note": f"单元格 DISPIMG ID 未在 ETCellImageData 中找到: {img_id}",
                        }
                        images.append(entry)
                        if r1 in sheet_row_map:
                            sheet_row_map[r1]["image_bind_status"] = "missing"
                            sheet_row_map[r1]["image_note"] = entry["bind_note"]
                        continue

                    img_ext, img_bytes = wps_id_map[img_id]
                    dno_hint = sheet_row_map[r1]["raw_drawing_no"] if r1 in sheet_row_map else "row_out"
                    asset_path, img_sha = _save_image_asset(
                        scoped_assets_dir,
                        sheet_name=sname,
                        row_index=r1,
                        raw_drawing_no=dno_hint,
                        suffix_tag="dispimg",
                        ext=img_ext,
                        data=img_bytes,
                    )
                    is_data_row = r1 in sheet_row_map and (img_col_idx <= 0 or c1 == img_col_idx)
                    entry = {
                        "sheet_name": sname,
                        "image_source": "dispimg",
                        "shape_name": img_id,
                        "anchor_row": r1,
                        "anchor_col": c1,
                        "row_span": f"R{r1}C{c1}",
                        "asset_path": asset_path,
                        "image_sha256": img_sha,
                        "bind_status": "matched" if is_data_row else "unmatched",
                        "bind_note": (
                            f"DISPIMG ID 精确绑定 (第 {r1} 行)"
                            if is_data_row
                            else f"DISPIMG 位于非数据行或非截面图列 (R{r1}C{c1})"
                        ),
                    }
                    images.append(entry)
                    if is_data_row:
                        row_image_candidates[r1].append(entry)

                # 检查 ETCellImageData 中是否有未被任何 DISPIMG 引用的游离图片
                for img_id, (img_ext, img_bytes) in sorted(wps_id_map.items()):
                    if img_id in used_wps_ids:
                        continue
                    asset_path, img_sha = _save_image_asset(
                        scoped_assets_dir,
                        sheet_name=sname,
                        row_index=0,
                        raw_drawing_no="orphan_dispimg",
                        suffix_tag=img_id[-8:],
                        ext=img_ext,
                        data=img_bytes,
                    )
                    images.append(
                        {
                            "sheet_name": sname,
                            "image_source": "dispimg",
                            "shape_name": img_id,
                            "anchor_row": 0,
                            "anchor_col": 0,
                            "row_span": "",
                            "asset_path": asset_path,
                            "image_sha256": img_sha,
                            "bind_status": "unmatched",
                            "bind_note": f"ETCellImageData 中存在未被单元格引用的图片: {img_id}",
                        }
                    )

                # 绑定 2：BIFF8 浮动 Picture Shapes (MSODRAWING)
                for s_idx, shp in enumerate(biff_shapes_by_sheet.get(sname, []), start=1):
                    pib = shp.get("pib")
                    shp_name = str(shp.get("name") or f"SHAPE_{s_idx}")
                    anchor = shp.get("anchor")
                    target_row, target_col, status, note = _resolve_biff8_shape_row(anchor)

                    asset_path = ""
                    img_sha = ""
                    if pib and 1 <= int(pib) <= len(blips):
                        b_ext, b_bytes = blips[int(pib) - 1]
                        if b_bytes:
                            dno_hint = (
                                sheet_row_map[target_row]["raw_drawing_no"]
                                if target_row in sheet_row_map
                                else "unanchored"
                            )
                            asset_path, img_sha = _save_image_asset(
                                scoped_assets_dir,
                                sheet_name=sname,
                                row_index=max(0, target_row),
                                raw_drawing_no=dno_hint,
                                suffix_tag=f"shp{s_idx}",
                                ext=b_ext or ".png",
                                data=b_bytes,
                            )

                    if status == "matched" and target_row not in sheet_row_map:
                        status = "unmatched"
                        note = f"图片锚点行 {target_row} 非有效数据行"

                    span_txt = (
                        f"R{anchor['row1']}~R{anchor['row2']}C{anchor['col1']}"
                        if anchor
                        else ""
                    )
                    entry = {
                        "sheet_name": sname,
                        "image_source": "biff8_shape",
                        "shape_name": shp_name,
                        "anchor_row": target_row,
                        "anchor_col": target_col,
                        "row_span": span_txt,
                        "asset_path": asset_path,
                        "image_sha256": img_sha,
                        "bind_status": status if asset_path else "unmatched",
                        "bind_note": note if asset_path else f"{note} (未解码出图片字节)",
                    }
                    images.append(entry)
                    if entry["bind_status"] == "matched" and target_row in sheet_row_map:
                        row_image_candidates[target_row].append(entry)

                _finalize_row_image_bindings(sheet_row_map, row_image_candidates)
        finally:
            wb.release_resources()
    else:
        # .xlsx / .xlsm
        with zipfile.ZipFile(p, "r") as zf:
            wps_id_map = _extract_wps_cellimages_zip(zf)

        # 若包内存在 WPS cellImages，另以 data_only=False 读取公式字符串以捕获 =DISPIMG(...)
        formulas_by_sheet: Dict[str, Dict[Tuple[int, int], str]] = {}
        if wps_id_map:
            wb_formula = openpyxl.load_workbook(p, read_only=True, data_only=False)
            try:
                for sname in wb_formula.sheetnames:
                    ws_f = wb_formula[sname]
                    s_formulas: Dict[Tuple[int, int], str] = {}
                    for r1, row in enumerate(ws_f.iter_rows(values_only=True), start=1):
                        for c1, val in enumerate(row, start=1):
                            if isinstance(val, str) and val.strip().upper().startswith("=DISPIMG("):
                                s_formulas[(r1, c1)] = val.strip()
                    formulas_by_sheet[sname] = s_formulas
            finally:
                wb_formula.close()

        wb = openpyxl.load_workbook(p, read_only=False, data_only=True)
        try:
            sheet_names = list(wb.sheetnames)
            for sname in sheet_names:
                ws = wb[sname]
                max_r = ws.max_row or 0
                max_c = ws.max_column or 0
                grid = []
                raw_formulas = dict(formulas_by_sheet.get(sname, {}))
                for r1 in range(1, max_r + 1):
                    row_vals = []
                    for c1 in range(1, max_c + 1):
                        val = ws.cell(r1, c1).value
                        if isinstance(val, str) and val.strip().upper().startswith("=DISPIMG("):
                            raw_formulas.setdefault((r1, c1), val.strip())
                        row_vals.append(_format_cell_display(val, prefer_int=True))
                    grid.append(row_vals)

                header_idx, col_map, raw_headers = detect_catalog_headers(grid)
                if header_idx < 0 or "drawing_no" not in col_map:
                    continue

                sheet_row_map = {}
                for r0 in range(header_idx + 1, len(grid)):
                    row_vals = grid[r0]
                    row_index = r0 + 1
                    rec = _build_row_record(
                        sheet_name=sname,
                        row_index=row_index,
                        row_vals=row_vals,
                        col_map=col_map,
                        raw_headers=raw_headers,
                    )
                    if rec is None:
                        continue
                    records.append(rec)
                    sheet_row_map[row_index] = rec

                used_wps_ids: set[str] = set()
                img_col_idx = col_map.get("section_image", -1) + 1
                row_image_candidates = defaultdict(list)

                for (r1, c1), formula in sorted(raw_formulas.items()):
                    m = _DISPIMG_RE.match(formula)
                    if not m:
                        continue
                    img_id = m.group(1)
                    used_wps_ids.add(img_id)
                    if img_id not in wps_id_map:
                        entry = {
                            "sheet_name": sname,
                            "image_source": "dispimg",
                            "shape_name": img_id,
                            "anchor_row": r1 if r1 in sheet_row_map else 0,
                            "anchor_col": c1,
                            "row_span": f"{r1}:{c1}",
                            "asset_path": "",
                            "image_sha256": "",
                            "bind_status": "unmatched",
                            "bind_note": f"单元格 DISPIMG ID 未在 cellImages 中找到: {img_id}",
                        }
                        images.append(entry)
                        if r1 in sheet_row_map:
                            sheet_row_map[r1]["image_bind_status"] = "missing"
                            sheet_row_map[r1]["image_note"] = entry["bind_note"]
                        continue

                    img_ext, img_bytes = wps_id_map[img_id]
                    dno_hint = sheet_row_map[r1]["raw_drawing_no"] if r1 in sheet_row_map else "row_out"
                    asset_path, img_sha = _save_image_asset(
                        scoped_assets_dir,
                        sheet_name=sname,
                        row_index=r1,
                        raw_drawing_no=dno_hint,
                        suffix_tag="dispimg",
                        ext=img_ext,
                        data=img_bytes,
                    )
                    is_data_row = r1 in sheet_row_map and (img_col_idx <= 0 or c1 == img_col_idx)
                    entry = {
                        "sheet_name": sname,
                        "image_source": "dispimg",
                        "shape_name": img_id,
                        "anchor_row": r1 if is_data_row else 0,
                        "anchor_col": c1,
                        "row_span": f"R{r1}C{c1}",
                        "asset_path": asset_path,
                        "image_sha256": img_sha,
                        "bind_status": "matched" if is_data_row else "unmatched",
                        "bind_note": (
                            f"DISPIMG ID 精确绑定 (第 {r1} 行)"
                            if is_data_row
                            else f"DISPIMG 位于非数据行或非截面图列 (R{r1}C{c1})"
                        ),
                    }
                    images.append(entry)
                    if is_data_row:
                        row_image_candidates[r1].append(entry)

                for img_id, (img_ext, img_bytes) in sorted(wps_id_map.items()):
                    if img_id in used_wps_ids:
                        continue
                    asset_path, img_sha = _save_image_asset(
                        scoped_assets_dir,
                        sheet_name=sname,
                        row_index=0,
                        raw_drawing_no="orphan_dispimg",
                        suffix_tag=img_id[-8:],
                        ext=img_ext,
                        data=img_bytes,
                    )
                    images.append(
                        {
                            "sheet_name": sname,
                            "image_source": "dispimg",
                            "shape_name": img_id,
                            "anchor_row": 0,
                            "anchor_col": 0,
                            "row_span": "",
                            "asset_path": asset_path,
                            "image_sha256": img_sha,
                            "bind_status": "unmatched",
                            "bind_note": f"cellImages 中存在未被单元格引用的图片: {img_id}",
                        }
                    )

                for idx_img, img in enumerate(getattr(ws, "_images", []), start=1):
                    target_row, target_col, status, note = _resolve_xlsx_image_row(img)
                    try:
                        img_bytes = img._data()
                    except Exception:
                        img_bytes = b""
                    img_fmt = str(getattr(img, "format", "png") or "png").lower()
                    dno_hint = (
                        sheet_row_map[target_row]["raw_drawing_no"]
                        if target_row in sheet_row_map
                        else "unanchored"
                    )
                    asset_path, img_sha = (
                        _save_image_asset(
                            scoped_assets_dir,
                            sheet_name=sname,
                            row_index=max(0, target_row),
                            raw_drawing_no=dno_hint,
                            suffix_tag=f"dml{idx_img}",
                            ext=f".{img_fmt}",
                            data=img_bytes,
                        )
                        if img_bytes
                        else ("", "")
                    )
                    if status == "matched" and target_row not in sheet_row_map:
                        status = "unmatched"
                        note = f"DrawingML 图片锚点行 {target_row} 非有效数据行"

                    entry = {
                        "sheet_name": sname,
                        "image_source": "xlsx_drawingml",
                        "shape_name": f"image_{idx_img}",
                        "anchor_row": target_row,
                        "anchor_col": target_col,
                        "row_span": f"R{target_row}C{target_col}" if target_row else "",
                        "asset_path": asset_path,
                        "image_sha256": img_sha,
                        "bind_status": status if asset_path else "unmatched",
                        "bind_note": note,
                    }
                    images.append(entry)
                    if entry["bind_status"] == "matched" and target_row in sheet_row_map:
                        row_image_candidates[target_row].append(entry)

                _finalize_row_image_bindings(sheet_row_map, row_image_candidates)
        finally:
            wb.close()

    ambiguous_cnt = sum(1 for im in images if im.get("bind_status") != "matched")
    return LedgerWorkbookData(
        workbook_path=str(p),
        workbook_sha256=wb_sha,
        file_format=ext,
        sheet_names=sheet_names,
        records=records,
        images=images,
        ambiguous_images_count=ambiguous_cnt,
    )


def _finalize_row_image_bindings(
    sheet_row_map: Dict[int, Dict[str, Any]],
    row_image_candidates: Dict[int, List[Dict[str, Any]]],
) -> None:
    """严格检验每行仅有一张唯一确定锚点图片；同格多图碰撞时标记 ambiguous 绝不猜测。"""
    for r_idx, cands in row_image_candidates.items():
        rec = sheet_row_map.get(r_idx)
        if not rec:
            continue
        if len(cands) == 1:
            rec["section_image_path"] = cands[0]["asset_path"]
            rec["image_bind_status"] = "matched"
            rec["image_note"] = cands[0]["bind_note"]
        elif len(cands) > 1:
            for c in cands:
                c["bind_status"] = "ambiguous"
                c["bind_note"] = f"同一行 (第 {r_idx} 行) 检测到 {len(cands)} 张冲突图片，拒绝猜测"
            rec["section_image_path"] = ""
            rec["image_bind_status"] = "ambiguous"
            rec["image_note"] = f"第 {r_idx} 行锚定了 {len(cands)} 张图片，无法唯一匹配"


def _build_row_record(
    *,
    sheet_name: str,
    row_index: int,
    row_vals: List[str],
    col_map: Dict[str, int],
    raw_headers: List[str],
) -> Optional[Dict[str, Any]]:
    def get_col(key: str) -> str:
        idx = col_map.get(key)
        if idx is None or idx >= len(row_vals):
            return ""
        val = row_vals[idx]
        if val.startswith("=DISPIMG("):
            return ""
        return val

    dno = get_col("drawing_no")
    pno = get_col("project_no")
    title = get_col("drawing_title")
    mat = get_col("material")
    ptype = get_col("profile_type")
    if not any(bool(v) for v in (dno, pno, title, mat, ptype, get_col("width_mm"), get_col("height_mm"))):
        return None
    if not dno:
        return None

    raw_fields: Dict[str, str] = {}
    for c_idx, val in enumerate(row_vals):
        if not val or val.startswith("=DISPIMG("):
            continue
        hdr = raw_headers[c_idx] if c_idx < len(raw_headers) and raw_headers[c_idx] else f"列{c_idx+1}"
        raw_fields[hdr] = val

    effective_title = title or ptype or ""
    return {
        "sheet_name": sheet_name,
        "row_index": row_index,
        "seq_no": get_col("seq_no"),
        "project_no": pno,
        "raw_drawing_no": dno,
        "normalized_drawing_no": normalize_drawing_no(dno),
        "drawing_title": effective_title,
        "material": mat,
        "width_mm": get_col("width_mm"),
        "height_mm": get_col("height_mm"),
        "profile_type": ptype,
        "category_hint": get_col("drawing_category"),
        "section_image_path": "",
        "image_bind_status": "none",
        "image_note": "",
        "raw_fields_json": json.dumps(raw_fields, ensure_ascii=False),
    }


# ---------------------------------------------------------------------------
# 文件名严格解析与材质规则 B 轻量化核查
# ---------------------------------------------------------------------------

def classify_drawing_filename(file_path: str | Path) -> Optional[Dict[str, Any]]:
    """仅依据基础图号及 `(1).pdf` / `_会签.pdf` / `会签.pdf` 两条特殊规则解析文件图号。"""
    p = Path(file_path)
    ext = p.suffix.lower()
    if ext not in SUPPORTED_DRAWING_EXTS:
        return None

    stem = p.stem.strip()
    is_dup_copy = False
    is_countersigned = False
    role = "cad" if ext in {".dwg", ".dxf"} else "pdf"
    base_stem = stem

    if ext == ".pdf":
        if stem.endswith("(1)"):
            is_dup_copy = True
            base_stem = stem[:-3].strip()
        elif stem.endswith("_会签"):
            is_countersigned = True
            role = "countersign"
            base_stem = stem[:-3].strip()
        elif stem.endswith("会签"):
            is_countersigned = True
            role = "countersign"
            base_stem = stem[:-2].strip()

    norm_no = normalize_drawing_no(base_stem)
    return {
        "file_name": p.name,
        "file_path": str(p.resolve()),
        "file_ext": ext,
        "file_role": role,
        "is_duplicate_copy": is_dup_copy,
        "is_countersigned": is_countersigned,
        "detected_drawing_no": norm_no,
        "file_size": p.stat().st_size if p.is_file() else 0,
    }


def extract_file_material_lightweight(file_path: str | Path) -> Dict[str, Any]:
    """只读轻量化抽取图纸材质（仅矢量 PDF 文字层 / DXF 文本，不触发 OCR 与 AutoCAD）。"""
    p = Path(file_path)
    ext = p.suffix.lower()
    texts: List[str] = []

    if ext == ".pdf":
        try:
            doc = pymupdf.open(str(p))
            try:
                for page in doc[:2]:
                    txt = page.get_text("text") or ""
                    if txt.strip():
                        texts.extend(ln.strip() for ln in txt.splitlines() if ln.strip())
            finally:
                doc.close()
        except Exception:
            return {"extracted_material": "", "material_variants": [], "internal_conflict": False}
    elif ext == ".dxf":
        try:
            from modules.dxf_splitter import extract_dxf_text_items

            items = extract_dxf_text_items(p)
            texts = [str(it.get("text") or "").strip() for it in items if str(it.get("text") or "").strip()]
        except Exception:
            return {"extracted_material": "", "material_variants": [], "internal_conflict": False}
    else:
        return {"extracted_material": "", "material_variants": [], "internal_conflict": False}

    if not texts:
        return {"extracted_material": "", "material_variants": [], "internal_conflict": False}

    meta = extract_title_block_metadata(texts)
    return {
        "extracted_material": str(meta.get("extracted_material") or ""),
        "material_variants": list(meta.get("material_variants") or []),
        "internal_conflict": bool(meta.get("material_conflict")),
    }


def _evaluate_material_conflict(excel_material: str, mat_info: Dict[str, Any]) -> Tuple[bool, str]:
    """规则 B：按五态比对 Excel 与图纸材质；仅明确牌号/热处理冲突才记为冲突。

    信息缺失、部分识别（如 6005-T5 与 6005）、无法解析一律不判为冲突，保留两侧原值供人工核对。
    """
    ex_raw = (excel_material or "").strip()
    f_primary = str(mat_info.get("extracted_material") or "").strip()
    f_vars = [str(v).strip() for v in (mat_info.get("material_variants") or []) if str(v).strip()]

    internal = classify_material_collection(f_vars or ([f_primary] if f_primary else []))
    pair = classify_material_pair(ex_raw, f_primary) if ex_raw and f_primary else None
    reasons: List[str] = []

    if internal["classification"] == CLASSIFICATION_CONFLICT:
        reasons.append(f"图纸内部存在多处不同材质记录 ({', '.join(f_vars or [f_primary])})")
    if pair and pair["classification"] == CLASSIFICATION_CONFLICT:
        kind_cn = "牌号冲突" if pair.get("conflict_kind") == "alloy_conflict" else "热处理状态冲突"
        reasons.append(f"Excel「{ex_raw}」与图纸「{f_primary}」存在材质{kind_cn}")

    return bool(reasons), "；".join(reasons)


def match_ledger_records_to_folder(
    records: List[Dict[str, Any]],
    drawing_dir: str | Path,
    *,
    inspect_material: bool = True,
    material_extractor: Optional[Callable[[Path], Dict[str, Any]]] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """将 Excel 总账记录与图库原始文件夹建立只读一对多关联，返回 (updated_records, unlinked_files)。"""
    folder = Path(drawing_dir).expanduser().resolve()
    if not folder.is_dir():
        raise NotADirectoryError(f"图纸目录不存在: {folder}")

    extractor = material_extractor or extract_file_material_lightweight

    # 1. 按标准化图号对 Excel 行分组（用于识别重号）
    rows_by_no: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for rec in records:
        norm_no = str(rec.get("normalized_drawing_no") or "")
        if norm_no:
            rows_by_no[norm_no].append(rec)

    # 2. 只读扫描图库目录下的直接图纸文件（跳过 _同步工具 等子目录与 .bak 备份）
    classified_files: List[Dict[str, Any]] = []
    for child in sorted(folder.iterdir(), key=lambda x: x.name.lower()):
        if not child.is_file():
            continue
        info = classify_drawing_filename(child)
        if info is not None:
            classified_files.append(info)

    files_by_no: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    unlinked_files: List[Dict[str, Any]] = []

    total_files = max(1, len(classified_files))
    for idx, finfo in enumerate(classified_files):
        if progress_cb and idx % 50 == 0:
            pct = 40 + int(50 * (idx / total_files))
            progress_cb(pct, f"正在扫描与核对图库文件 ({idx + 1}/{len(classified_files)})...")

        det_no = finfo["detected_drawing_no"]
        mat_info = (
            extractor(Path(finfo["file_path"]))
            if inspect_material and finfo["file_ext"] in {".pdf", ".dxf"}
            else {"extracted_material": "", "material_variants": [], "internal_conflict": False}
        )
        finfo["_mat_info"] = mat_info

        if det_no in rows_by_no:
            files_by_no[det_no].append(finfo)
        else:
            unlinked_files.append(
                {
                    "file_name": finfo["file_name"],
                    "file_path": finfo["file_path"],
                    "file_ext": finfo["file_ext"],
                    "file_role": finfo["file_role"],
                    "detected_drawing_no": det_no,
                    "extracted_material": str(mat_info.get("extracted_material") or ""),
                    "reason": "总账中无对应图号 (未按其他后缀/语义做模糊猜测)",
                }
            )

    # 3. 回填每条 Excel 记录的关联状态、文件类型与材质冲突提示
    enriched_records: List[Dict[str, Any]] = []
    for rec in records:
        norm_no = str(rec.get("normalized_drawing_no") or "")
        is_dup = len(rows_by_no.get(norm_no, [])) > 1
        matched_files = files_by_no.get(norm_no, [])

        has_cad = any(f["file_role"] == "cad" for f in matched_files)
        has_pdf = any(f["file_role"] == "pdf" for f in matched_files)
        has_cs = any(f["file_role"] == "countersign" for f in matched_files)
        types_display = format_group_type_display(
            has_cad=has_cad, has_pdf=has_pdf, has_countersign=has_cs
        )

        if not matched_files:
            match_status = "未找到对应图纸"
        elif is_dup:
            # 总账中存在重复图号时，严禁自动指定到某一条，必须标记「待人工确认」
            match_status = "待人工确认"
        else:
            match_status = "已匹配"

        row_conflict = False
        row_conflict_msgs: List[str] = []
        links_payload: List[Dict[str, Any]] = []
        observed_file_mats: Dict[str, str] = {}

        for f in matched_files:
            mat_info = f.get("_mat_info") or {}
            is_conf, conf_msg = _evaluate_material_conflict(rec.get("material", ""), mat_info)
            if is_conf:
                row_conflict = True
                row_conflict_msgs.append(f"{f['file_name']}: {conf_msg}")
            ext_mat = str(mat_info.get("extracted_material") or "")
            if ext_mat:
                ck = _canonical_material_key(ext_mat)
                if ck:
                    observed_file_mats.setdefault(ck, ext_mat)

            links_payload.append(
                {
                    "file_name": f["file_name"],
                    "file_path": f["file_path"],
                    "file_ext": f["file_ext"],
                    "file_role": f["file_role"],
                    "is_duplicate_copy": f["is_duplicate_copy"],
                    "is_countersigned": f["is_countersigned"],
                    "detected_drawing_no": f["detected_drawing_no"],
                    "extracted_material": ext_mat,
                    "material_variants_json": json.dumps(
                        mat_info.get("material_variants") or [], ensure_ascii=False
                    ),
                    "material_conflict": is_conf,
                    "conflict_detail": conf_msg,
                    "file_size": f["file_size"],
                    "is_confirmed": 1 if match_status == "已匹配" else 0,
                }
            )

        if len(observed_file_mats) > 1:
            row_conflict = True
            row_conflict_msgs.append(
                f"同一图号下多份图纸内部材质写法冲突 ({', '.join(observed_file_mats.values())})"
            )

        rec_copy = dict(rec)
        rec_copy.update(
            {
                "matched_file_types": types_display,
                "matched_file_count": len(links_payload),
                "match_status": match_status,
                "has_duplicate_no": is_dup,
                "has_material_conflict": row_conflict,
                "material_conflict_detail": " | ".join(row_conflict_msgs),
                "links": links_payload,
            }
        )
        enriched_records.append(rec_copy)

    return enriched_records, unlinked_files


def _import_and_link_ledger_uncached(
    db: DatabaseManager,
    excel_path: str | Path,
    drawing_dir: str | Path,
    *,
    assets_dir: str | Path,
    library_id: Optional[int] = None,
    safety_guard: Optional[SafetyGuard] = None,
    inspect_material: bool = True,
    material_extractor: Optional[Callable[[Path], Dict[str, Any]]] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
    _cache_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """一键只读读取 Excel 总账、提取锚点截面图、关联原始图库目录并幂等落库。"""
    if progress_cb:
        progress_cb(10, "正在只读解析 Excel 总账与提取单元格锚点截面图...")
    wb_data = read_excel_ledger_readonly(
        excel_path,
        assets_dir=assets_dir,
        safety_guard=safety_guard,
    )

    if progress_cb:
        progress_cb(38, f"已读取 {len(wb_data.records)} 条总账记录，开始关联图库目录...")
    enriched_records, unlinked_files = match_ledger_records_to_folder(
        wb_data.records,
        drawing_dir,
        inspect_material=inspect_material,
        material_extractor=material_extractor,
        progress_cb=progress_cb,
    )

    if progress_cb:
        progress_cb(92, "正在持久化当前总账索引至 SQLite 数据库...")

    norm_drawing_dir = str(Path(drawing_dir).expanduser().resolve())
    summary_meta = {
        "sheet_names": wb_data.sheet_names,
        "file_format": wb_data.file_format,
        "ambiguous_images_count": wb_data.ambiguous_images_count,
        "imported_at": utc_now_iso(),
    }
    if _cache_context is not None:
        from modules.ledger_index_cache import assert_inputs_unchanged, context_key

        if wb_data.workbook_sha256 != _cache_context["workbook_sha256"]:
            raise ValueError("导入过程中源总账发生变化，请重新导入")
        assert_inputs_unchanged(_cache_context)
        summary_meta["index_cache_key"] = context_key(_cache_context)
        summary_meta["drawing_dir_signature"] = _cache_context["drawing_dir_signature"]
    import_id = db.save_ledger_import(
        library_id=library_id,
        workbook_path=wb_data.workbook_path,
        workbook_sha256=wb_data.workbook_sha256,
        drawing_dir_path=norm_drawing_dir,
        records=enriched_records,
        images=wb_data.images,
        unlinked_files=unlinked_files,
        summary_json=json.dumps(summary_meta, ensure_ascii=False),
    )
    stats = db.get_ledger_stats(import_id)
    if progress_cb:
        progress_cb(100, "当前总账只读关联完成")

    return {
        "import_id": import_id,
        "workbook_path": wb_data.workbook_path,
        "workbook_sha256": wb_data.workbook_sha256,
        "drawing_dir_path": norm_drawing_dir,
        "sheet_names": wb_data.sheet_names,
        "stats": stats,
    }


def import_and_link_ledger(
    db: DatabaseManager,
    excel_path: str | Path,
    drawing_dir: str | Path,
    *,
    assets_dir: str | Path,
    library_id: Optional[int] = None,
    safety_guard: Optional[SafetyGuard] = None,
    inspect_material: bool = True,
    material_extractor: Optional[Callable[[Path], Dict[str, Any]]] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """复用有效总账索引；来源或资源变化时沿用原只读解析、关联流程。"""
    from modules.ledger_index_cache import cached_import

    return cached_import(
        db, excel_path, drawing_dir, assets_dir=assets_dir, library_id=library_id,
        safety_guard=safety_guard, inspect_material=inspect_material,
        material_extractor=material_extractor, progress_cb=progress_cb,
        build=_import_and_link_ledger_uncached, use_cache=use_cache,
    )
