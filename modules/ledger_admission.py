"""新入库追加历史 XLS；仅在副本中调用独立 Excel，绝不重算旧总账。"""
from __future__ import annotations

import gc
import json
import os
import re
import shutil
import hashlib
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from time import sleep

from core.user_facing_error import UserFacingError
from core.com_teardown import (
    release_com_app,
    safe_gc_collect as _safe_gc_collect,
    safe_uninitialize,
)
from core.hashing import sha256_file
from modules.ledger_linker import (
    _read_ole2_streams,
    compare_embedded_picture_manifests,
    embedded_picture_manifest,
)

HEADERS = ["序号", "项目号", "模具编号", "材质", "截面图", "总宽（MM）", "总高（MM）",
           "型材定尺MM", "型材物料编码", "图纸类别cad/pdf/会签版", "模具是否可以正常使用",
           "模具存放地", "模具设计是否兼容挤压机通用化", "型材类型", "备注"]

HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "序号": ("序号", "NO", "NO.", "行序"),
    "项目号": ("项目号", "项目编号", "项目名称", "项目"),
    "模具编号": ("模具编号", "图号", "模具图号", "模号", "图纸编号"),
    "材质": ("材质", "材料", "牌号", "合金牌号"),
    "截面图": ("截面图", "断面图", "型材截面图", "截面示意图", "图纸截面图"),
    "总宽（MM）": ("总宽（MM）", "总宽(MM)", "总宽", "宽度（MM）", "宽度(MM)", "宽度", "外形宽（MM）", "外形宽(MM)", "宽(MM)"),
    "总高（MM）": ("总高（MM）", "总高(MM)", "总高", "高度（MM）", "高度(MM)", "高度", "外形高（MM）", "外形高(MM)", "高(MM)"),
    "型材定尺MM": ("型材定尺MM", "型材定尺（MM）", "型材定尺(MM)", "定尺MM", "定尺（MM）", "定尺(MM)", "定尺长度", "定尺", "型材定尺"),
    "型材物料编码": ("型材物料编码", "物料编码", "料号", "ERP编码"),
    "图纸类别cad/pdf/会签版": ("图纸类别CAD/PDF/会签版", "图纸类别", "图纸类型", "文件类别", "图纸格式"),
    "模具是否可以正常使用": ("模具是否可以正常使用", "模具使用情况", "是否可以正常使用", "是否正常使用", "模具状态", "使用状态"),
    "模具存放地": ("模具存放地", "存放地", "存放位置", "模具位置"),
    "模具设计是否兼容挤压机通用化": ("模具设计是否兼容挤压机通用化", "挤压机兼容性", "是否兼容挤压机通用化", "挤压机通用化"),
    "型材类型": ("型材类型", "截面类型"),
    "备注": ("备注", "说明"),
}


def _normal(value):
    text = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", "", text).upper()


def _accepted_header_tokens(custom_mapping=None):
    """构建标准 15 列各自允许的归一化表头集合，支持 NFKC、显式别名与人工映射。"""
    canonical_norm = [_normal(h) for h in HEADERS]
    canonical_to_idx = {norm: idx for idx, norm in enumerate(canonical_norm)}
    accepted = []
    for col_idx, canonical in enumerate(HEADERS):
        tokens = {_normal(canonical)}
        for alias in HEADER_ALIASES.get(canonical, ()):
            norm_alias = _normal(alias)
            if norm_alias:
                tokens.add(norm_alias)
        accepted.append(tokens)

    if custom_mapping:
        for key, value in dict(custom_mapping).items():
            # 支持 {列索引/标准列名: 自定义表头或列表} 与 {实际表头: 标准列名} 两种方向
            target_idx = None
            if isinstance(key, int) and 0 <= key < len(HEADERS):
                target_idx = key
            elif _normal(key) in canonical_to_idx:
                target_idx = canonical_to_idx[_normal(key)]

            if target_idx is not None:
                items = value if isinstance(value, (list, tuple, set)) else [value]
                for item in items:
                    norm_item = _normal(item)
                    if norm_item:
                        accepted[target_idx].add(norm_item)
            elif _normal(value) in canonical_to_idx:
                norm_key = _normal(key)
                if norm_key:
                    accepted[canonical_to_idx[_normal(value)]].add(norm_key)
    return accepted


def match_ledger_headers(sheets, custom_mapping=None):
    """匹配总账工作表中的唯一表头行，返回 (sheet_name, header_row, cells)。"""
    accepted = _accepted_header_tokens(custom_mapping)
    matches = []
    best_partial = None

    for name, cells, _ in sheets:
        rows = sorted({r for r, _ in cells})
        for r in rows:
            mismatches = []
            matched_count = 0
            for c, canonical in enumerate(HEADERS):
                raw_val = cells.get((r, c), (0, ""))[1]
                norm_val = _normal(raw_val)
                if norm_val in accepted[c]:
                    matched_count += 1
                else:
                    mismatches.append((c, canonical, str(raw_val or "").strip()))
            if not mismatches:
                matches.append((name, r, cells))
            elif matched_count >= 8:
                if best_partial is None or matched_count > best_partial[0]:
                    best_partial = (matched_count, name, r, mismatches)

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise UserFacingError("总账表头不唯一或不匹配，停止入库，不猜测列位置")
    if best_partial is not None:
        _, b_name, b_row, b_mismatches = best_partial
        diff_text = "；".join(
            f"第{c + 1}列期望「{exp}」实际「{act or '空'}」"
            for c, exp, act in b_mismatches[:5]
        )
        raise UserFacingError(
            f"总账表头不唯一或不匹配（{b_name} 第 {b_row + 1} 行存在列差异：{diff_text}），请补充人工表头映射后重试"
        )
    raise UserFacingError("总账表头不唯一或不匹配，停止入库，不猜测列位置")


def file_roles(value):
    mapping={'cad':'cad','dwg':'cad','dxf':'cad','pdf':'pdf','会签':'countersign',
             '会签版':'countersign','会签pdf':'countersign','countersign':'countersign'}
    roles=set()
    for word in re.split(r'[+/,，、;；\s]+',str(value or '').lower().strip()):
        if not word:continue
        if word not in mapping:raise UserFacingError('原文件类别无法可靠识别，请先核对')
        roles.add(mapping[word])
    return roles


def roles_text(roles):
    return '+'.join(label for role,label in (('cad','cad'),('pdf','pdf'),('countersign','会签版')) if role in roles)


def commit_section_index(conn,import_id,record_id,receipt,descriptor):
    if not descriptor or not receipt.get('section_inserted'):return
    conn.execute('UPDATE ledger_records SET section_image_path=?,image_bind_status=?,image_note=? WHERE id=?',
        (descriptor['path'],'matched','当前文件版本的原始截面及尺寸标注',record_id))
    conn.execute('INSERT INTO ledger_images(import_id,sheet_name,image_source,shape_name,anchor_row,anchor_col,asset_path,image_sha256,bind_status,bind_note) '
        'VALUES (?,?,?,?,?,?,?,?,?,?)',(import_id,receipt['sheet'],'verified_section_preview',
        receipt.get('section_shape_name') or 'GX_SECTION_'+str(receipt['row']),receipt['row'],5,descriptor['path'],descriptor['sha256'],'matched','保存时同步截面图'))


def section_signature(path,sheet_name,row,*,reference_row=None):
    """只计算目标截面图的内容和锚点指纹，不因其他行编辑而失效。"""
    from modules.ledger_linker import _read_ole2_streams,_parse_biff8_embedded_drawings
    import xlrd
    streams=_read_ole2_streams(Path(path))
    if 'Workbook' not in streams:raise UserFacingError('此工作簿缺少可核实的 BIFF8 图片信息，不能自动恢复截面图')
    book=xlrd.open_workbook(str(path))
    try:
        names=book.sheet_names()
        sheet=book.sheet_by_name(sheet_name)
        value=sheet.cell_value(row-1,4) if row<=sheet.nrows and sheet.ncols>4 else None
    finally:book.release_resources()
    blips,shapes=_parse_biff8_embedded_drawings(streams.get('Workbook',b''),names)
    selected=[]
    for shape in shapes.get(sheet_name,[]):
        anchor=shape.get('anchor')
        if not anchor:continue
        if anchor['row1']<=row<=anchor['row2'] and anchor['col1']<=5<=anchor['col2']:
            pib=shape.get('pib')
            if not pib or not 1<=int(pib)<=len(blips):raise UserFacingError('截面图图片内容无法核实')
            anchor=dict(anchor)
            if reference_row is not None:
                for key in ('row1','row2'):anchor[key]-=row-reference_row
            selected.append({'anchor':anchor,'sha256':hashlib.sha256(blips[int(pib)-1][1]).hexdigest()})
    selected.sort(key=lambda item:json.dumps(item,sort_keys=True))
    return hashlib.sha256(json.dumps({'value':value,'pictures':selected},sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def apply_draft_fields(values, fields, explicit_fields=()):
    """保留人工宽高及明确清空；旧草稿自动产生的空宽高不覆盖新识别值。"""
    result=list(values)
    for header,value in fields.items():
        if header not in HEADERS or header==HEADERS[4]:
            continue
        if header in (HEADERS[5],HEADERS[6]) and header not in explicit_fields:
            continue
        result[HEADERS.index(header)]=value
    return result


def snapshot(path):
    """不通过 Office 读回缓存值及 WPS 私有图片流，防止重算破坏。"""
    import xlrd
    book = xlrd.open_workbook(str(path), formatting_info=True)
    try:
        sheets = []
        for sheet in book.sheets():
            def style(cell):
                xf = book.xf_list[cell.xf_index]
                font = book.font_list[xf.font_index]
                # WPS 的 weight=700/bold=0 会被 Excel 规范化为 bold=1，显示相同。
                return [vars(xf.alignment), vars(xf.border), vars(xf.background), vars(xf.protection),
                        {k: v for k, v in vars(font).items() if k not in {"font_index", "bold"}},
                        bool(font.bold or font.weight >= 700), book.format_map[xf.format_key].format_str]
            # 包括业务区以外的所有非空单元格，不忽略历史备注/公式缓存。
            cells = {(r, c): (cell.ctype, cell.value, style(cell)) for r in range(sheet.nrows)
                     for c in range(sheet.ncols) if (cell := sheet.cell(r, c)).ctype != 0}
            sheets.append((sheet.name, cells, list(sheet.merged_cells)))
        return sheets, {k: v for k, v in _read_ole2_streams(Path(path)).items()
                        if k in {"ETCellImageData", "ETExtData"}}
    finally:
        book.release_resources()


def classify_stream_change(before_streams, after_streams, picture_touched, picture_manifest_diff=None):
    """判定总账私有图片流（ETCellImageData/ETExtData）的变化能否接受。

    返回 (是否放行, 差异)。规则：
      * 流没变化 → 放行；
      * 原有流消失 → 拒绝，这通常是真的丢了 WPS 内嵌图；
      * WPS 重写字节但真实图片清单（锚点 + 内容 SHA-256）不变 → 放行并留痕；
      * 本次插图/删图导致新增或改写私有流 → 放行并留痕；
      * 真实图片清单发生未说明的增删 → 拒绝。
    """
    if before_streams == after_streams:
        return True, {}
    lost = sorted(set(before_streams) - set(after_streams))
    added = sorted(set(after_streams) - set(before_streams))
    rewritten = sorted(k for k in set(before_streams) & set(after_streams)
                       if before_streams[k] != after_streams[k])
    detail = ("旧 " + ("、".join(f"{k}={len(before_streams[k])}B" for k in sorted(before_streams)) or "无")
              + "；新 " + ("、".join(f"{k}={len(after_streams[k])}B" for k in sorted(after_streams)) or "无"))
    diff = {"lost": lost, "added": added, "rewritten": rewritten, "detail": detail}
    if lost:
        return False, diff
    manifest_same = bool(picture_manifest_diff and picture_manifest_diff.get("same"))
    if picture_touched or manifest_same:
        if picture_manifest_diff:
            diff["picture_manifest"] = picture_manifest_diff
        return True, diff
    return False, diff


def _cell_business_value(cell):
    """把保存前后的单元格归一到业务值，忽略 WPS 的空白/数字/样式规范化。"""
    if cell is None:
        return (0, None)
    ctype, value = cell[0], cell[1]
    if ctype == 6 or value is None or value == "":
        return (0, None)
    if isinstance(value, bool):
        return (3, bool(value))
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value.is_integer():
            return (2, int(value))
        return (2, float(value))
    if isinstance(value, str):
        text = value.strip()
        # WPS 每次保存都会重写 =DISPIMG 的内部图片 ID；图片内容是否变化由
        # embedded_picture_manifest 按锚点 + 内容摘要独立判定，这里只归一公式形态。
        if text.upper().startswith("=DISPIMG("):
            return (1, "=DISPIMG(...)")
        # 图号/料号里的前导零有意义（"001" != 1），字符串不参与数值归一化。
        return (1, text)
    return (ctype, value)


def _cell_business_equal(before, after) -> bool:
    return _cell_business_value(before) == _cell_business_value(after)


def _cell_change_allowed_for_guard(column, before, after) -> bool:
    """总账保存前后单元格变化是否可放行。

    第 5 列是截面图列：WPS/Excel 保存后会把 =DISPIMG 公式读回数字缓存值，
    这里不把公式形态变化当业务改动；图片是否真的变化由
    embedded_picture_manifest（锚点 + 内容 SHA-256）独立校验。
    """
    if column == 4:
        return True
    return _cell_business_equal(before, after)


def next_append_row(cells, header, merges=()):
    """定位业务数据块后的第一个可用行，返回 Excel 的一基行号。"""
    content = {(r, c) for (r, c), (kind, value, *_) in cells.items()
               if kind not in (0, 6) and value not in (None, "")}
    last_business = max((r for r, c in content if r > header and c in (0, 1, 2)
                         and str(cells[r, c][1]).strip()), default=header)
    occupied = {r for r, c in content if c < len(HEADERS)}
    for low, high, left, _right in merges:
        if left < len(HEADERS):
            occupied.update(range(low, high))
    row = last_business + 1
    while row in occupied:
        row += 1
    return row + 1


def supplement_existing(sheets, values, *, custom_mapping=None):
    """同编号不同文件类型只补空白字段，不覆盖历史业务内容和图片。"""
    name, header, cells = match_ledger_headers(sheets, custom_mapping=custom_mapping)
    matches = sorted({r for (r,c),cell in cells.items() if r > header and c == 2
                      and _normal(cell[1]) == _normal(values[2])})
    if not matches:
        return list(values), {}
    if len(matches) != 1:
        raise UserFacingError("总账有多行同模具编号，需人工核对，禁止重复追加")
    r = matches[0]
    previous = [cells.get((r,c),(0,None))[1] for c in range(15)]
    def roles(text):
        result = set()
        for token in re.split(r'[+/,，、;；\s]+', str(text or '').lower().strip()):
            if not token:
                continue
            role = {'cad':'cad','dwg':'cad','dxf':'cad','pdf':'pdf',
                    '会签':'会签版','会签版':'会签版','会签pdf':'会签版',
                    'countersign':'会签版'}.get(token)
            if role is None:
                raise UserFacingError("总账原文件类别无法可靠识别，请先核对类别")
            result.add(role)
        return result
    old_roles, new_roles = roles(previous[9]), roles(values[9])
    if not old_roles:
        raise UserFacingError("同编号总账缺少原文件类别，不能判定是否重复，请先核对类别")
    if old_roles & new_roles:
        raise UserFacingError("总账同编号已存在相同文件类别，禁止重复入库")
    merged, columns = list(previous), {9}
    for c in set(range(15)) - {0,2,4,9}:
        old, new = previous[c], values[c]
        if new in (None, ''):
            continue
        if old in (None, ''):
            merged[c] = new
            columns.add(c)
        elif _normal(old) != _normal(new):
            # Excel 常把 100 存为 100.0；数值相同不算冲突。
            try:
                equal = float(old) == float(new)
            except (ValueError, TypeError):
                equal = False
            if not equal:
                raise UserFacingError(f"总账同编号的{HEADERS[c]}与本次信息不一致，请先核对")
    merged[9] = '+'.join(role for role in ('cad','pdf','会签版') if role in old_roles | new_roles)
    return merged, {'edit_sheet':name, 'edit_row':r+1, 'edit_columns':columns}


def replacement_values(sheets, values, *, custom_mapping=None):
    """明确替换时只更新识别字段；人工字段、空缺新值保留原行。"""
    name, header, cells = match_ledger_headers(sheets, custom_mapping=custom_mapping)
    matches = sorted({r for (r,c),cell in cells.items() if r>header and c==2
                      and _normal(cell[1])==_normal(values[2])})
    if len(matches) != 1:
        raise UserFacingError('替换需要唯一同模具编号的原总账行，不追加或猜测目标')
    index = matches[0]
    old = [cells.get((index,c),(0,None))[1] for c in range(15)]
    merged = list(old)
    missing = []
    for c in (3,5,6):
        if values[c] not in (None,''):
            merged[c] = values[c]
        else:
            missing.append(HEADERS[c])
    # 替换不会移除其他类别；类别最终根据保留及新增的关联文件计算。
    merged[9] = values[9]
    return merged, {'edit_sheet':name,'edit_row':index+1,'edit_columns':{3,5,6,9}}, old, missing


# 释放失败的 COM 代理统一由 core.com_teardown 收尾：只装 WPS 的机器在 Quit 后
# 代理会立即断开，释放最后一个引用会抛 0x80010108，进而把已成功的写回判成失败。


EXCEL_PROGIDS = ("Excel.Application", "KET.Application", "Ket.Application")
# 实测 WPS 12.1 的 KET.Application 能完成追加/带图/删行，但只有 Excel.Application
# 被注册时才走得到；只装 WPS 且未开「兼容 MS Office 接口」的机器会抛
# Invalid class string，因此必须按序回退，不能写死一个 ProgID。
_excel_progid_used = ""


def excel_progid_used() -> str:
    """返回本次进程实际使用的 Excel/WPS ProgID，供日志与回执展示。"""
    return _excel_progid_used


def _excel_progid_order() -> tuple[str, ...]:
    """GDL_FORCE_EXCEL_PROGID 可强制首选（现场验证 WPS 链路用），其余按回退顺序补齐。"""
    forced = os.environ.get("GDL_FORCE_EXCEL_PROGID", "").strip()
    if forced:
        return (forced, *[progid for progid in EXCEL_PROGIDS if progid != forced])
    return EXCEL_PROGIDS


def _start_excel_application():
    """按序尝试 Excel 与 WPS 的 COM 服务，跳过未注册的 ProgID。

    只装 WPS 的机器上可能根本没有 Excel.Application：写死它会让总账写回、
    版本替换、删行全部失败。这里逐个尝试并在成功后记录实际用的 ProgID。
    """
    import win32com.client
    from pywintypes import com_error

    global _excel_progid_used
    errors: list[str] = []
    for progid in _excel_progid_order():
        for attempt in (1, 2):
            try:
                app = win32com.client.DispatchEx(progid)
            except com_error as exc:
                # 仅对「服务启动失败」重试一次；未注册（Invalid class string）直接换下一个。
                if exc.hresult == -2146959355 and attempt == 1:  # CO_E_SERVER_EXEC_FAILURE
                    sleep(0.5)
                    continue
                errors.append(f"{progid}: {exc}")
                break
            _excel_progid_used = progid
            if progid != "Excel.Application":
                print(f"[excel] 未找到 Microsoft Excel，改用 WPS 兼容接口 {progid}", flush=True)
            return app
    raise RuntimeError("本机既没有可用的 Microsoft Excel，也没有可接管的 WPS 表格：" + "；".join(errors))


def _unique_shape_name(sheet, base):
    """返回工作表中未被占用的图形名。

    Excel 允许给新图形赋一个已存在的名字而不报错，但之后 `Shapes.Item(name)`
    只会返回**原来那个**图形。于是"保存后按名字回读锚点"校验到的是别的行，
    报「新增截面图锚点验证失败」——实际图片已经插对了位置。
    总账经过多轮增删行后，行号会被复用，这种重名必然发生。
    """
    taken = {str(sheet.Shapes.Item(i).Name) for i in range(1, sheet.Shapes.Count + 1)}
    if base not in taken:
        return base
    suffix = 2
    while f"{base}_{suffix}" in taken:
        suffix += 1
    return f"{base}_{suffix}"


def _shape_anchor(book, sheet_name, shape_name, expected_row):
    """读回图形的锚点单元格；图形不存在时抛 ValueError（而不是静默放过）。"""
    try:
        shape = book.Worksheets(sheet_name).Shapes.Item(shape_name)
    except Exception:
        raise UserFacingError(f"新增截面图锚点验证失败：保存后找不到图形 {shape_name}")
    try:
        return int(shape.TopLeftCell.Row), int(shape.TopLeftCell.Column)
    finally:
        shape = None


def _reposition_section_image(app, path, sheet_name, shape_name, target_row, tries=3):
    """把跑偏的截面图按当前坐标挪回目标单元格。

    现场证据：插入瞬间 shape.Top 与目标格 Top 完全一致，但保存重开后 Excel
    把图重新锚到了上方第 15 行（偏移 283.6pt）。这种偏移在只读复核里无法修正，
    所以这里重新以可写方式打开、按"目标格 Top - 图形 Top"的差值平移再存一次。
    """
    for _ in range(max(1, tries)):
        book = app.Workbooks.Open(str(Path(path).resolve()), UpdateLinks=0, ReadOnly=False,
                                  IgnoreReadOnlyRecommended=True, AddToMru=False)
        try:
            sheet = book.Worksheets(sheet_name)
            try:
                shape = sheet.Shapes.Item(shape_name)
            except Exception:
                return False
            if int(shape.TopLeftCell.Row) == target_row and int(shape.TopLeftCell.Column) == 5:
                return True
            target_top = float(sheet.Cells(target_row, 5).Top) + 2
            delta = target_top - float(shape.Top)
            if abs(delta) < 0.5:
                return False
            shape.Top = float(shape.Top) + delta
            book.CheckCompatibility = False
            book.Save()
            shape = sheet = None
        finally:
            book.Close(False)
            book = None
        # 重新只读复核一次，确认真的落在目标单元格
        verify = app.Workbooks.Open(str(Path(path).resolve()), UpdateLinks=0, ReadOnly=True,
                                    IgnoreReadOnlyRecommended=True, AddToMru=False)
        try:
            row, col = _shape_anchor(verify, sheet_name, shape_name, target_row)
            if row == target_row and col == 5:
                return True
        finally:
            verify.Close(False)
            verify = None
    return False


def append_native_xls(path, values, section_image=None, *, edit_sheet=None, edit_row=None, edit_columns=None,
                      supplement=False, replace_section=False, section_from_workbook=None,fill_missing_section=False,section_from_row=None, custom_mapping=None):
    """只编辑调用者提供的事务副本；缺少 Excel 或保真失败即报错。"""
    import pythoncom
    before, streams = snapshot(path)
    before_picture_manifest = embedded_picture_manifest(path)
    supplement_values = None
    if supplement and edit_row is None:
        values, edits = supplement_existing(before, values, custom_mapping=custom_mapping)
        if edits:
            edit_sheet, edit_row, edit_columns = edits['edit_sheet'], edits['edit_row'], edits['edit_columns']
            section_image = None  # 原行截面图原样保留，不覆盖或叠加。
            supplement_values = values
    name, header, _ = match_ledger_headers(before, custom_mapping=custom_mapping)
    if edit_sheet is not None and name != edit_sheet:
        raise UserFacingError("总账工作表与编辑目标不一致")
    cells, target_merges = next((cells, merges) for sheet, cells, merges in before if sheet == name)
    if (edit_row is None or edit_columns is None or 2 in edit_columns) and any(
        _normal(cell[1]) == _normal(values[2]) for (r, c), cell in cells.items()
        if r > header and c == 2 and r+1 != edit_row):
        raise UserFacingError(f"总账已存在模具编号 {values[2]}，禁止覆盖或重复追加")
    next_row = edit_row if edit_row is not None else next_append_row(cells, header, target_merges)
    if not isinstance(next_row, int) or next_row <= header+1:
        raise UserFacingError("不能编辑总账表头")
    columns = set(edit_columns if edit_row is not None and edit_columns is not None else set(range(15))-{4})
    if not columns.issubset(set(range(15)) - {4}):
        if edit_row is not None:
            raise UserFacingError("截面图列不可编辑")
        columns.discard(4)
    if next_row > 65536:
        raise UserFacingError("XLS 已达到行数上限，停止入库")
    seqs = [cell[1] for (r, c), cell in cells.items() if r > header and c == 0
            and isinstance(cell[1], (float, int)) and cell[1] >= 0 and float(cell[1]).is_integer()]
    values = list(values)
    if edit_row is None and values[0] in (None, ''):
        values[0] = int(max(seqs, default=0)) + 1
    pythoncom.CoInitialize()
    app = book = scratch = sheet = None
    try:
        app = _start_excel_application()
        app.Visible = False
        app.DisplayAlerts = False
        app.EnableEvents = False
        app.AskToUpdateLinks = False
        app.AutomationSecurity = 3
        scratch = app.Workbooks.Add()  # 必须先有工作簿，才能设置手动计算。
        app.Calculation = -4135
        app.CalculateBeforeSave = False
        scratch.Close(SaveChanges=False)
        scratch = None
        book = app.Workbooks.Open(str(Path(path).resolve()), UpdateLinks=0, ReadOnly=False,
                                  IgnoreReadOnlyRecommended=True, AddToMru=False)
        if book.ReadOnly:
            raise PermissionError("Excel 副本为只读，停止入库")
        sheet = book.Worksheets(name)
        if fill_missing_section and section_image and edit_row is not None:
            occupied=bool(sheet.Cells(next_row,5).HasFormula or sheet.Cells(next_row,5).Value2 not in (None,''))
            for picture in sheet.Shapes:
                if (picture.TopLeftCell.Row<=next_row<=picture.BottomRightCell.Row
                        and picture.TopLeftCell.Column<=5<=picture.BottomRightCell.Column):occupied=True
            picture=None
            if occupied:section_image=None  # 原图、公式及跨单元格对象都不覆盖、不叠加。
        old_formulas = {str(s.Name): (s.UsedRange.Row, s.UsedRange.Column, s.UsedRange.Formula)
                        for s in book.Worksheets}
        # 复制格式，不复制历史记录内容、公式或图片。
        if edit_row is None:
            target_range = sheet.Range(f"A{next_row}:O{next_row}")
            if target_range.HasFormula is not False:
                raise UserFacingError("总账追加目标行包含公式，禁止覆盖")
            for shape in sheet.Shapes:
                if (int(shape.TopLeftCell.Row) <= next_row <= int(shape.BottomRightCell.Row)
                        and int(shape.TopLeftCell.Column) <= len(HEADERS)):
                    raise UserFacingError("总账追加目标行已有图片或其他图形，禁止覆盖")
            shape = None
            target_range = None
            sheet.Range(f"A{next_row-1}:O{next_row-1}").Copy()
            sheet.Range(f"A{next_row}:O{next_row}").PasteSpecial(Paste=-4122)
            app.CutCopyMode = False
            sheet.Rows(next_row).RowHeight = sheet.Rows(next_row-1).RowHeight
        target_range = None
        for c, value in enumerate(values, 1):
            if c-1 in columns and (edit_row is not None or value not in (None, "")):
                cell = sheet.Cells(next_row, c)
                if isinstance(value, str):
                    cell.NumberFormat = "@"  # 阻止 =、+、@ 前缀被解释成公式。
                cell.Value2 = value
                cell = None
        image_name = None
        anchor_corrected = False
        picture_stream_change = None
        replaced_section_cell = None
        if replace_section and (section_image or section_from_workbook):
            # 仅处理目标行 E 列锚定的普通图片，跨行/跨列及 WPS 私有图像不猜测替换。
            if edit_row is None:
                raise UserFacingError('替换截面图必须指定原总账行')
            target_section_cell = sheet.Cells(next_row, 5)
            if target_section_cell.HasFormula or target_section_cell.Value2 not in (None, ''):
                # 现场总账几乎每行本来就带截面图：替换的语义是「把这一行的图换掉」，
                # 不是「往空位里再叠一张」。旧版在这里一律拒绝，导致所有带图行都替换
                # 不进总账（现场表现为「输入内容格式不正确」）。改为先清空单元格旧内容
                # 再插图；旧 DISPIMG 图片仍留在 WPS 私有流里，字节不丢，只是不再被
                # 单元格引用，会由「嵌图锚点异常」页留痕，不影响本次写回判定。
                replaced_section_cell = str(
                    target_section_cell.Formula if target_section_cell.HasFormula
                    else target_section_cell.Value2)
                target_section_cell.ClearContents()
            target_section_cell = None
            for shape_index in range(sheet.Shapes.Count,0,-1):
                picture = sheet.Shapes.Item(shape_index)
                overlaps=(picture.TopLeftCell.Row <= next_row <= picture.BottomRightCell.Row
                          and picture.TopLeftCell.Column <= 5 <= picture.BottomRightCell.Column)
                if overlaps:
                    if picture.TopLeftCell.Row != next_row or picture.TopLeftCell.Column != 5:
                        raise UserFacingError('其他图形覆盖截面图单元格，禁止自动替换')
                    if picture.Type not in (11,13):
                        raise UserFacingError('原截面图不是普通图片对象，不能安全自动替换')
                    if picture.BottomRightCell.Row != next_row or picture.BottomRightCell.Column != 5:
                        raise UserFacingError('原截面图跨越单元格，不能安全自动替换')
                    picture.Delete()
                picture = None
            if section_from_workbook:
                source_book = app.Workbooks.Open(str(Path(section_from_workbook).resolve()),
                                                UpdateLinks=0,ReadOnly=True,AddToMru=False)
                try:
                    source_sheet = source_book.Worksheets(name)
                    source_row = int(section_from_row or next_row)
                    if source_sheet.Cells(source_row,5).HasFormula or source_sheet.Cells(source_row,5).Value2 not in (None,''):
                        raise UserFacingError('旧版截面图不是可安全恢复的普通图片')
                    for picture in source_sheet.Shapes:
                        if picture.TopLeftCell.Row == source_row and picture.TopLeftCell.Column == 5:
                            if picture.Type not in (11,13):
                                raise UserFacingError('旧版截面图不是普通图片对象，不能自动恢复')
                            if picture.BottomRightCell.Row != source_row or picture.BottomRightCell.Column != 5:
                                raise UserFacingError('旧版截面图跨越单元格，不能自动恢复')
                            picture.Copy()
                            sheet.Activate()
                            sheet.Paste()
                            restored = sheet.Shapes.Item(sheet.Shapes.Count)
                            restored.Left = picture.Left
                            restored.Top = sheet.Cells(next_row,5).Top + picture.Top - source_sheet.Cells(source_row,5).Top
                            restored.Width,restored.Height = picture.Width,picture.Height
                            restored.Placement = picture.Placement
                            restored = None
                    source_sheet = picture = None
                finally:
                    source_book.Close(False)
                    source_book = None
        if section_image:
            from PIL import Image
            with Image.open(section_image) as image:
                iw, ih = image.size
            sheet.Rows(next_row).RowHeight = max(72, sheet.Rows(next_row).RowHeight)
            if sheet.Rows(next_row).Hidden:
                # 追加行落在被隐藏的空行块里时，行高设了也不可见；
                # 且隐藏行高度为 0，会让截面图的 Y 坐标塌陷到上面某一行。
                sheet.Rows(next_row).Hidden = False
            anchor = sheet.Cells(next_row, 5)
            anchor_top, anchor_left = float(anchor.Top), float(anchor.Left)
            factor = min((anchor.Width-4)/iw, (anchor.Height-4)/ih)
            if factor <= 0:
                raise UserFacingError("截面图单元格不可见，停止入库")
            shape = sheet.Shapes.AddPicture(str(Path(section_image).resolve()), False, True,
                anchor.Left+2, anchor.Top+2, iw*factor, ih*factor)
            image_name = _unique_shape_name(sheet, f"GX_SECTION_{next_row}")
            shape.Name = image_name
            shape.Placement = 1
            shape = anchor = None
        book.CheckCompatibility = False
        book.Save()
        book.Close(SaveChanges=False)
        sheet = None
        book = app.Workbooks.Open(str(Path(path).resolve()), UpdateLinks=0, ReadOnly=True,
                                  IgnoreReadOnlyRecommended=True, AddToMru=False)
        if image_name:
            actual_row, actual_col = _shape_anchor(book, name, image_name, next_row)
            if actual_row != next_row or actual_col != 5:
                # 现场证据：插入瞬间 shape.Top 与目标格 Top 一致，但保存重开后
                # Excel 把这个图重新锚到了上方的行（实测偏移 283.6pt，正好跨 15 行）。
                # 与其整批入库失败，不如按当前坐标把图挪回目标单元格再存一次。
                book.Close(SaveChanges=False)
                book = None
                if _reposition_section_image(app, path, name, image_name, next_row):
                    anchor_corrected = True
                book = app.Workbooks.Open(str(Path(path).resolve()), UpdateLinks=0, ReadOnly=True,
                                          IgnoreReadOnlyRecommended=True, AddToMru=False)
                actual_row, actual_col = _shape_anchor(book, name, image_name, next_row)
                if actual_row != next_row or actual_col != 5:
                    raise UserFacingError(
                        f"新增截面图锚点验证失败：{Path(path).name} 第 {next_row} 行，图形 {image_name} "
                        f"实际锚在 R{actual_row}C{actual_col}，期望 R{next_row}C5"
                        f"（目标格 Top={anchor_top:.1f}，已自动纠位仍未生效；"
                        f"请检查该行截面图列是否被合并，或总账里是否有同名图形）")
            inserted = None
        for oldname, _, _ in before:
            # 使用原范围，避免新行改变 UsedRange 的尺寸。
            start_row, start_col, previous = old_formulas[oldname]
            if isinstance(previous, tuple):
                rows, cols = len(previous), len(previous[0])
                current = book.Worksheets(oldname).Range(
                    book.Worksheets(oldname).Cells(start_row, start_col),
                    book.Worksheets(oldname).Cells(start_row+rows-1, start_col+cols-1)).Formula
                if any(not _cell_change_allowed_for_guard(start_col+c-1, (1, value), (1, current[r][c]))
                       for r, row in enumerate(previous) for c, value in enumerate(row)
                       if not (oldname == name and start_row+r == next_row and start_col+c-1 in columns)):
                    raise UserFacingError("总账历史公式变化，禁止写回")
        sheet = None
        book.Close(SaveChanges=False)
        book = None
    finally:
        # 必须先释放子级 COM 代理并 gc.collect()，再调用 app.Quit()，否则退出阶段触发 0x80010108
        shape = picture = inserted = cell = target_range = sheet = None
        if book is not None:
            try:
                book.Close(SaveChanges=False)
            except Exception:
                pass
            book = None
        if scratch is not None:
            try:
                scratch.Close(SaveChanges=False)
            except Exception:
                pass
            scratch = None
        _safe_gc_collect()
        if app is not None:
            release_com_app(app)
        _safe_gc_collect()
        safe_uninitialize(pythoncom)
    after, after_streams = snapshot(path)
    after_picture_manifest = embedded_picture_manifest(path)
    picture_manifest_diff = compare_embedded_picture_manifests(before_picture_manifest, after_picture_manifest)
    sheet_before = [s[0] for s in before]
    sheet_after = [s[0] for s in after]
    if sheet_before != sheet_after:
        raise UserFacingError(
            f"总账工作表名单变化，禁止写回（原 {sheet_before} → 现 {sheet_after}）")
    if streams != after_streams:
        # 现场证据（2026-11-30，测试机只装 WPS、无 Excel）：向一张本来没有图片的总账插入
        # 第一张截面图后，WPS 会新建/改写自己的私有图片流，键值对随之变化。本闸门初衷是
        # 拦"旧图片被抹掉"，新增流并不是数据丢失；原有流消失或本次没动过图片才拒绝。
        allowed, diff = classify_stream_change(
            streams, after_streams, bool(image_name or replace_section),
            picture_manifest_diff=picture_manifest_diff)
        if not allowed:
            extra = ''
            if picture_manifest_diff and not picture_manifest_diff['same']:
                extra = (f"；真实图片缺失 {picture_manifest_diff['missing']}"
                         f"，新增 {picture_manifest_diff['added']}")
            raise UserFacingError(f"总账私有图片流变化，禁止写回（{diff['detail']}{extra}）")
        picture_stream_change = diff
    cell_problems = []
    for (oldname, oldcells, merges), (_, newcells, newmerges) in zip(before, after):
        if {tuple(item) for item in merges} != {tuple(item) for item in newmerges}:
            cell_problems.append(f"{oldname}: 合并单元格区域变化")
        for key, value in oldcells.items():
            if (oldname == name and key[0] + 1 == next_row and (
                    (edit_row is not None and key[1] in columns)
                    or (edit_row is None and key[1] < len(HEADERS) and value[0] in (0, 6)))):
                continue  # 本次允许改写的目标行
            actual = newcells.get(key)
            if not _cell_change_allowed_for_guard(key[1], value, actual):
                cell_problems.append(
                    f"{oldname}!R{key[0]+1}C{key[1]+1}: "
                    f"{value[1]!r} → {actual[1] if actual else None!r}")
    if cell_problems:
        preview = "；".join(cell_problems[:8])
        more = f"；另有 {len(cell_problems)-8} 项" if len(cell_problems) > 8 else ""
        raise UserFacingError(f"总账旧单元格内容变化，禁止写回（{preview}{more}）")
    actual = next(c for n, c, _ in after if n == name)
    for c, value in enumerate(values):
        if c in columns and value not in (None, "") and actual.get((next_row-1, c), (0, None))[1] != value:
            raise UserFacingError("总账追加行验证失败")
        if edit_row is not None and c in columns and value in (None, "") and actual.get((next_row-1,c),(0,""))[1] not in (None, ""):
            raise UserFacingError("总账清空字段验证失败")
    receipt = {"sheet": name, "row": next_row, "mould_number": values[2], "seq_no": values[0]}
    if _excel_progid_used:
        # 只装 WPS 的机器回写后需要核对原表格式，把实际服务名留在回执里便于追溯。
        receipt['excel_progid'] = _excel_progid_used
    receipt['section_inserted']=bool(image_name)
    if replaced_section_cell:
        # 被替换掉的旧截面图内容（DISPIMG 公式或旧值）留痕：旧图片字节仍在私有流里，
        # 但已无单元格引用，排查「嵌图锚点异常」时按这条回执对账。
        receipt['replaced_section_cell'] = replaced_section_cell[:160]
    if image_name:
        # 同名图形会被 Excel 顶掉名字，实际写入的名字可能就是带后缀的那个，必须回传真实值。
        receipt['section_shape_name'] = image_name
    if anchor_corrected:
        # 保存后 Excel 把图重新锚到了别的行，已按坐标纠回目标单元格。
        receipt['section_anchor_corrected'] = True
    if picture_stream_change:
        # WPS 保存时重写私有流属正常，但必须留痕：事后能判断它有没有吞掉旧的内嵌图。
        receipt['section_stream_change'] = picture_stream_change
    if picture_manifest_diff and not picture_manifest_diff['same']:
        receipt['embedded_picture_change'] = picture_manifest_diff
    if supplement_values is not None:
        receipt['values'] = list(values)
    return receipt


@contextmanager
def workbook_lock(path):
    """禁止其他写入者；允许本事务重命名。Office 占用时立即失败。"""
    if os.name != "nt":
        raise OSError("历史 XLS 安全写入仅支持 Windows Excel")
    import win32con
    import win32file
    handle = win32file.CreateFile(str(path), win32con.GENERIC_READ,
        win32con.FILE_SHARE_READ | win32con.FILE_SHARE_DELETE, None, win32con.OPEN_EXISTING, 0, None)
    try:
        yield
    finally:
        handle.Close()


@contextmanager
def ledger_mutex(path):
    """同一总账即使由不同数据库发起，也只能有一个应用写入者。"""
    import win32con
    import win32file
    handle = win32file.CreateFile(str(path) + ".guoxuan.lock",
        win32con.GENERIC_READ | win32con.GENERIC_WRITE | win32con.DELETE,
        0, None, win32con.OPEN_ALWAYS, win32con.FILE_FLAG_DELETE_ON_CLOSE, None)
    try:
        yield
    finally:
        handle.Close()


def cleanup_unprepared(plan, target):
    """尚未写入操作日志时只丢弃本次新建的工作副本；不触碰源表。"""
    database=Path(plan['database'])
    journal=database.parent/(database.name+'.admission-journal')/(plan['id']+'.json')
    if plan.get('state')!='prepared' or journal.exists():
        return
    base=Path(target).resolve().parent/('.guoxuan-ledger-'+plan['id'])
    try:
        if not base.is_dir() or base.is_symlink() or base.resolve()!=base:
            return
        for name in ('before.xls','prepared.xls','section.png'):
            path=base/name
            if path.is_file() and not path.is_symlink():
                path.unlink()
        if not any(base.iterdir()):base.rmdir()
    except OSError:
        pass  # 文件占用不掩盖原始失败；下次清理可重试。


def prepare(db, plan, rows, options, resources, guard=None):
    if plan['kind']=='void':
        from core.void_ledger import prepare as prepare_void
        return prepare_void(db,plan,rows,resources,guard,options)
    if plan["kind"] != "approve" or all(r["admission_status"] == "approved" for r in rows):
        return
    imported = db.get_latest_ledger_import()
    if not imported:
        raise UserFacingError('请先导入当前图库的历史 Excel 总账，未配置总账不能正式入库')
    if imported["library_id"] != rows[0]["library_id"]:
        raise UserFacingError("最近当前总账属于其他图库，请先导入当前图库的目标总账")
    from core.admission import check_admission_directory
    check_admission_directory(plan.get('official_root'), imported, rows[0]['library_id'])
    target = Path(imported["workbook_path"]).resolve()
    if plan.get('replacement') and (str(target)!=plan['replacement']['workbook']
            or imported['id']!=plan['replacement']['import_id']):
        raise UserFacingError('最近导入总账已切换，请重新查看替换差异')
    if target.suffix.lower() != ".xls":
        raise UserFacingError("自动追加当前仅支持经过保真验证的 XLS 总账")
    if guard:
        guard.assert_writable(target, operation="ledger_admission")
    resources.enter_context(ledger_mutex(target))
    resources.enter_context(workbook_lock(target))
    base = target.parent / (".guoxuan-ledger-" + plan["id"])
    base.mkdir(exist_ok=False)
    resources.callback(cleanup_unprepared,plan,target)
    backup, prepared = base / "before.xls", base / "prepared.xls"
    shutil.copy2(target, backup)
    shutil.copy2(backup, prepared)
    before = sha256_file(target)
    if sha256_file(backup) != before:
        raise OSError("总账备份哈希不匹配")
    row = next((r for r in rows if r["file_format"] in {"dwg", "dxf"}), rows[0])
    from modules.profile_dimensions import render_section
    section_image=None
    ordered=sorted(rows,key=lambda r:r['file_format'] not in {'dwg','dxf'})
    for candidate in ordered:
        candidate_meta=json.loads(candidate.get('metadata_json') or '{}')
        from modules.review_metadata import enrich
        from modules.section_preview import prepare_ledger_section
        candidate_meta=enrich(candidate,candidate_meta)
        descriptor=prepare_ledger_section(db,candidate,candidate_meta,base/'section.png',guard)
        if descriptor:
            section_image=str(base/'section.png')
            plan['section_descriptor']=descriptor;plan['section_source_id']=candidate['id']
            break
    meta = json.loads(row.get("metadata_json") or "{}")
    from modules.review_metadata import enrich
    meta=enrich(row,meta)
    plan['dimension_updates']={row['id']:(meta.get('recognition_evidence') or {}).get('profile_dimensions')}
    from modules.profile_dimensions import for_ledger
    dims = for_ledger(meta)
    number = options["new_drawing_no"]
    project = re.sub(r"-\d+$", "", number)
    material = options.get("manual_confirmed_material")
    if material is None:
        material = meta.get("manual_confirmed_material",meta.get("extracted_material") or
                            (meta.get('recognition_evidence') or {}).get('extracted_material') or "")
    roles = ["cad" if r["file_format"] in {"dwg", "dxf"} else
             "会签版" if (options.get("is_countersigned") if r["id"] == options.get("primary_id")
                          and options.get("is_countersigned") is not None else r["is_countersigned"]) else "pdf"
             for r in rows]
    values = [None, project, number, material, None, dims["width_mm"], dims["height_mm"],
              None, None, "+".join(roles), None, None, None, None, None]
    values=apply_draft_fields(values,meta.get('ledger_draft_fields') or {},meta.get('ledger_explicit_fields') or ())
    values[2],values[3]=number,material
    try:
        if plan.get('replacement'):
            replacement = plan['replacement']
            if replacement.get('restore_source'):
                section_image = None
            elif not replacement['image_changed']:
                section_image = None
            elif section_image is None:
                raise UserFacingError('新版截面图未通过来源校验，请重新核对替换差异')
            if before != replacement['workbook_sha256']:
                raise UserFacingError('确认后源总账已变化，请重新查看替换差异')
            if replacement.get('restore_values') is not None:
                values = replacement['restore_values']
                edits = replacement['edits']
            else:
                values, edits, _, _ = replacement_values(snapshot(prepared)[0], replacement['values'])
            if values != replacement['values']:
                raise UserFacingError('替换字段差异已变化，请重新确认')
            receipt = append_native_xls(prepared,values,section_image if not replacement.get('restore_source') else None,
                **edits,replace_section=True,section_from_workbook=replacement.get('restore_source'),
                section_from_row=replacement.get('restore_source_row'))
            receipt['values'] = values
        else:
            void_bindings=[json.loads(r.get('metadata_json') or '{}').get('ledger_void') for r in rows]
            if any(void_bindings):
                if not all(void_bindings) or any(binding!=void_bindings[0] for binding in void_bindings):
                    raise UserFacingError('原作废记录关联不完整，禁止部分重新入库')
                binding=void_bindings[0]
                if Path(binding['workbook']).resolve()!=target or db.get_state('admission_operation:'+binding['operation_id'])!='committed':
                    raise UserFacingError('原作废事务或总账来源无法核实')
                if 'row_deleted' in binding:
                    # New voiding removes empty rows, or only removes outgoing roles.
                    # Re-admission finds the current row by number instead of reusing a stale row number.
                    receipt=append_native_xls(prepared,values,section_image,supplement=True)
                else:
                    merged,edits,previous,_=replacement_values(snapshot(prepared)[0],values)
                    if (edits['edit_sheet'],edits['edit_row'])!=(binding['sheet'],binding['row']):
                        raise UserFacingError('原作废总账行已变化')
                    if previous[10] not in ('作废','部分作废'):raise UserFacingError('总账使用状态已被外部修改，需先核对')
                    merged[9]=roles_text(file_roles(previous[9])|file_roles(values[9]))
                    merged[10]=binding.get('previous_usage_status')
                    edits['edit_columns'].add(10)
                    receipt=append_native_xls(prepared,merged,**edits)
                    receipt['values']=merged
            else:
                receipt = append_native_xls(prepared, values, section_image, supplement=True)
    except Exception:
        cleanup_finished({'id':plan['id'], 'state':'rolled_back', 'ledger':{
            'target':str(target),'backup':str(backup),'prepared':str(prepared),
            'before':before,'after':sha256_file(prepared)}})
        raise
    values = receipt.pop('values', values)
    # 两个副本必须先落盘，日志写好后才能替换目标。
    for path in (backup, prepared):
        with path.open("r+b") as stream:
            stream.flush()
            os.fsync(stream.fileno())
    plan["ledger"] = {"target": str(target), "before": before, "after": sha256_file(prepared),
                      "backup": str(backup), "prepared": str(prepared), "import_id": imported["id"],
                      "receipt": receipt, "dimensions": dims,
                      "values": [receipt.get('seq_no',values[0]),*values[1:]]}
    plan['cleanup_ledger_temp'] = True


def commit_index(db, conn, plan, rows, now):
    """Excel 与正式记录同次提交索引，补充类型后界面立即可见。"""
    part = plan.get('ledger')
    if not part or 'values' not in part:
        return
    from modules.drawing_identity import normalize_drawing_no
    from core.admission import metadata, AdmissionService
    from core.ledger_editor import LedgerEditorService
    values, receipt = part['values'], part['receipt']
    args = (part['import_id'],receipt['sheet'],receipt['row'])
    indexed = conn.execute('SELECT * FROM ledger_records WHERE import_id=? AND sheet_name=? AND row_index=?',args).fetchall()
    if len(indexed)>1:
        raise UserFacingError('同一总账行存在多个索引，需人工核对')
    if not indexed:
        conn.execute('INSERT INTO ledger_records(import_id,sheet_name,row_index,raw_drawing_no,normalized_drawing_no,updated_at) VALUES (?,?,?,?,?,?)',
                     (*args,str(values[2]),normalize_drawing_no(str(values[2])),now))
    record = conn.execute('SELECT * FROM ledger_records WHERE import_id=? AND sheet_name=? AND row_index=?',args).fetchone()
    commit_section_index(conn,part['import_id'],record['id'],receipt,plan.get('section_descriptor'))
    if plan.get('replacement'):
        replacement=plan['replacement']
        conn.execute('UPDATE ledger_records SET drawing_title=? WHERE id=?',(replacement['title'],record['id']))
        if replacement['image_changed']:
            section_asset=replacement.get('section_asset') or ''
            conn.execute('UPDATE ledger_records SET section_image_path=?,image_bind_status=?,image_note=? WHERE id=?',
                (section_asset,'bound' if section_asset else 'none','版本替换或恢复同步',record['id']))
    raw=json.loads(record['raw_fields_json'] or '{}')
    raw.update({h:v for h,v in zip(HEADERS,values) if h!=HEADERS[4]})
    conn.execute('UPDATE ledger_records SET seq_no=?,project_no=?,raw_drawing_no=?,normalized_drawing_no=?,material=?,width_mm=?,height_mm=?,profile_type=?,category_hint=?,raw_fields_json=?,updated_at=? WHERE id=?',
        (*[str(values[i] if values[i] is not None else '') for i in (0,1,2)],normalize_drawing_no(str(values[2])),
         *[str(values[i] if values[i] is not None else '') for i in (3,5,6,13,9)],json.dumps(raw,ensure_ascii=False),now,record['id']))
    for old in rows:
        row=dict(conn.execute('SELECT * FROM drawings WHERE id=?',(old['id'],)).fetchone())
        path=row['official_file_path']
        role='cad' if row['file_format'] in ('dwg','dxf') else ('countersign' if row['is_countersigned'] else 'pdf')
        if not conn.execute('SELECT 1 FROM ledger_file_links WHERE record_id=? AND file_path=?',(record['id'],path)).fetchone():
            evidence=metadata(row).get('recognition_evidence') or {}
            conn.execute('INSERT INTO ledger_file_links(import_id,record_id,file_name,file_path,file_ext,file_role,is_countersigned,detected_drawing_no,extracted_material,material_variants_json) VALUES (?,?,?,?,?,?,?,?,?,?)',
                (part['import_id'],record['id'],Path(path).name,path,'.'+row['file_format'],role,row['is_countersigned'],str(values[2]),
                 str(evidence.get('extracted_material') or ''),json.dumps(evidence.get('material_variants') or [],ensure_ascii=False)))
    # 同一台账行的已入库成员共享图组，后续编辑仍按完整图组操作。
    linked=[]
    paths={r[0] for r in conn.execute('SELECT file_path FROM ledger_file_links WHERE record_id=?',(record['id'],))}
    for r in conn.execute("SELECT * FROM drawings WHERE library_id=? AND admission_status='approved'",(rows[0]['library_id'],)):
        if r['official_file_path'] in paths:
            linked.append(dict(r))
    if len(linked)>1:
        if any(normalize_drawing_no(r['drawing_no'])!=normalize_drawing_no(str(values[2])) for r in linked):
            raise UserFacingError('总账原关联文件的模具编号不一致，禁止自动合并图组')
        AdmissionService._roles(linked)
        ids=sorted(r['id'] for r in linked)
        for row in linked:
            group=metadata(row).get('admission_group') or {}
            if any(did not in ids for did in group.get('member_ids',[])):
                raise UserFacingError('原图组关联其他总账行，禁止部分合并')
        group={'id':plan['id'],'member_ids':ids}
        for row in linked:
            meta=metadata(row);meta['admission_group']=group
            conn.execute('UPDATE drawings SET metadata_json=?,version=version+1,updated_at=? WHERE id=?',
                         (json.dumps(meta,ensure_ascii=False),now,row['id']))
    LedgerEditorService._refresh_index(conn,record['id'])
    conn.execute('UPDATE ledger_imports SET workbook_sha256=?,updated_at=? WHERE id=?',(part['after'],now,part['import_id']))
    db._recompute_ledger_import_counts(conn,part['import_id'])


def validate(db, plan, guard=None):
    part = plan["ledger"]
    imported = db.get_ledger_import(part["import_id"])
    target = Path(part["target"])
    if not imported or Path(imported["workbook_path"]).resolve() != target.resolve():
        raise UserFacingError("恢复总账与导入来源不匹配")
    if guard:
        guard.assert_writable(target, operation="ledger_recovery")
    base = target.parent / (".guoxuan-ledger-" + plan["id"])
    if any(Path(part[k]).resolve() != (base / name).resolve()
           for k, name in (("backup", "before.xls"), ("prepared", "prepared.xls"))):
        raise UserFacingError("总账事务副本路径不匹配")
    return target


def install(plan, resources):
    part = plan.get("ledger")
    if not part:
        return
    target = Path(part["target"])
    if sha256_file(target) != part["before"] or sha256_file(part["prepared"]) != part["after"]:
        raise UserFacingError("总账或事务副本在提交前发生变化")
    from core.admission import move_no_replace
    # Windows 不能用 replace 覆盖仍持有防写句柄的目标。先保留旧文件再安装，
    # 两步均有事前日志，恢复支持目标暂时不存在的中断点；全程不覆盖外来文件。
    move_no_replace(target, Path(part["backup"]).parent / "displaced.xls")
    move_no_replace(Path(part["prepared"]), target)
    resources.enter_context(workbook_lock(target))
    verify(plan)


def verify(plan):
    part = plan.get("ledger")
    if part and sha256_file(part["target"]) != part["after"]:
        raise UserFacingError("总账内容与已提交事务不匹配，需人工核对")


def cleanup_finished(plan):
    """只清理本次已结束事务的明确临时产物，不遍历或整理历史目录。"""
    part = plan.get('ledger')
    if not part or plan.get('state') not in {'committed','rolled_back'}:
        return
    target = Path(part['target']).resolve()
    base = target.parent / ('.guoxuan-ledger-' + plan['id'])
    if (Path(part['backup']).resolve() != base/'before.xls'
            or Path(part['prepared']).resolve() != base/'prepared.xls'):
        raise UserFacingError('临时文件目录不匹配，拒绝清理')
    expected = part['after'] if plan['state']=='committed' else part['before']
    if not target.is_file() or sha256_file(target) != expected:
        return  # 外部修改不触碰；恢复或人工核对优先。
    if not base.exists():
        return
    if base.is_symlink() or base.resolve() != base:
        raise UserFacingError('临时目录已变化，拒绝清理')
    allowed = {'before.xls':part['before'], 'displaced.xls':part['before'],
               'prepared.xls':part['after'], 'uncommitted.xls':part['after'],
               'restore.xls':part['before']}
    for name,digest in allowed.items():
        path=base/name
        if path.is_file() and not path.is_symlink() and sha256_file(path)==digest:
            path.unlink()
    image=base/'section.png'
    if image.is_file() and not image.is_symlink():
        image.unlink()
    if not any(base.iterdir()):
        base.rmdir()


def rollback(plan):
    part = plan.get("ledger")
    if not part:
        return
    target, backup = Path(part["target"]), Path(part["backup"])
    from core.admission import move_no_replace
    digest = sha256_file(target) if target.is_file() else None
    if digest == part["before"]:
        return
    if digest not in (None, part["after"]) or sha256_file(backup) != part["before"]:
        raise UserFacingError("总账已被外部修改或备份损坏，禁止覆盖，请人工核对")
    if target.exists():
        move_no_replace(target, backup.parent / "uncommitted.xls")
    restore = backup.parent / "restore.xls"
    shutil.copy2(backup, restore)
    with restore.open("r+b") as stream:
        os.fsync(stream.fileno())
    move_no_replace(restore, target)
    if sha256_file(target) != part["before"]:
        raise OSError("总账回滚校验失败")
