"""Delete one verified ledger row in a transaction copy, preserving other rows."""
import gc
import hashlib
import json
from collections import Counter
from itertools import groupby
from pathlib import Path

from core.com_teardown import release_com_app, safe_gc_collect, safe_uninitialize
from modules.ledger_linker import compare_embedded_picture_manifests, embedded_picture_manifest


def shifted_snapshot(sheets, sheet_name, row):
    """Snapshot coordinates are zero based; ledger receipts are one based."""
    removed = row - 1
    result = []
    for name, cells, merges in sheets:
        if name != sheet_name:
            result.append((name, cells, merges))
            continue
        shifted = {(r - int(r > removed), c): value
                   for (r, c), value in cells.items() if r != removed}
        new_merges = []
        for low, high, left, right in merges:
            if low <= removed < high:
                if high - low != 1:
                    raise ValueError('目标行包含跨行合并单元格，不能安全自动移除')
                continue
            offset = int(low > removed)
            new_merges.append((low-offset, high-offset, left, right))
        result.append((name, shifted, new_merges))
    return result


def _renumber_sequences(cells, header, removed):
    """Map new one-based Excel row numbers to changed column-A values."""
    rows = sorted(row for (row, col), cell in cells.items()
                  if row > header and col == 2 and str(cell[1]).strip())
    following = [row for row in rows if row > removed]
    if not following:
        return {}
    previous = max((row for row in rows if row < removed), default=None)
    seq = cells.get((previous, 0), (0, None))[1] if previous is not None else 0
    if not isinstance(seq, (int, float)) or not float(seq).is_integer() or seq < 0:
        raise ValueError('上方序号无法核实，不能自动重新编号')
    updates = {}
    for row, number in zip(following, range(int(seq) + 1, int(seq) + 1 + len(following))):
        cell = cells.get((row, 0))
        if not cell or cell[0] != 2:
            raise ValueError('后续序号不是数值，不能自动重新编号')
        if cell[1] != number:
            updates[row] = number  # original zero-based row becomes one-based after deletion
    return updates


def _pictures(path, deleted_sheet=None, deleted_row=None):
    """Compare embedded raster contents and anchors, not just Excel object names."""
    import xlrd
    from modules.ledger_linker import _read_ole2_streams, _parse_biff8_embedded_drawings
    streams = _read_ole2_streams(Path(path))
    book = xlrd.open_workbook(str(path))
    try:
        names = book.sheet_names()
    finally:
        book.release_resources()
    if 'Workbook' not in streams:
        raise ValueError('缺少可核实的 XLS 图片信息，作废未提交')
    blips, drawings = _parse_biff8_embedded_drawings(streams['Workbook'], names)
    result = []
    removed = 0
    for name, shapes in drawings.items():
        for shape in shapes:
            pib = shape.get('pib')
            if not pib:
                continue
            anchor = dict(shape.get('anchor') or {})
            if not anchor or not 1 <= int(pib) <= len(blips):
                raise ValueError('无法核实历史图片内容或锚点，作废未提交')
            if name == deleted_sheet:
                if anchor['row1'] <= deleted_row <= anchor['row2']:
                    if anchor['row1'] != deleted_row or anchor['row2'] != deleted_row:
                        raise ValueError('历史图片跨越目标行，不能自动移除')
                    removed += 1
                    continue
                for key in ('row1', 'row2'):
                    anchor[key] -= int(anchor[key] > deleted_row)
            result.append((name, json.dumps(anchor, sort_keys=True),
                           hashlib.sha256(blips[int(pib)-1][1]).hexdigest()))
    return sorted(result), removed


def _same_pictures(expected, actual):
    """Allow Excel to normalize legacy over-limit bottom offsets on save."""
    missing = Counter(expected) - Counter(actual)
    extra = Counter(actual) - Counter(expected)
    for sheet, raw, digest in missing.elements():
        anchor = json.loads(raw)
        if anchor['dy2'] < 256:
            return False
        anchor['row2'] += 1
        anchor['dy2'] = 0
        original_right_edge = anchor['dx2']
        for delta in (0, -1, 1):
            anchor['dx2'] = original_right_edge + delta
            candidate = (sheet, json.dumps(anchor, sort_keys=True), digest)
            if extra[candidate]:
                extra[candidate] -= 1
                break
        else:
            return False
    return not +extra


def _verify_saved_workbook_structure(expected, after, before_streams, after_streams, *, removed_pictures=0,
                                     picture_manifest_diff=None):
    expected_names = [name for name, _, _ in expected]
    actual_names = [name for name, _, _ in after]
    problems = []
    if expected_names != actual_names:
        problems.append(f"工作表清单变化（预期 {expected_names}，保存后 {actual_names}）")
    allowed_change = None
    for name in sorted(before_streams.keys() | after_streams.keys()):
        if name not in after_streams:
            problems.append(f"总账私有流 {name} 消失（原 {len(before_streams[name])} 字节）")
        elif name not in before_streams:
            if picture_manifest_diff and picture_manifest_diff.get('same'):
                # WPS may add a private stream while rewriting metadata; real pictures are unchanged.
                allowed_change = {"stream": name, "before_bytes": 0,
                                  "after_bytes": len(after_streams[name]),
                                  "reason": "embedded pictures unchanged"}
            else:
                problems.append(f"总账新增私有流 {name}（{len(after_streams[name])} 字节）")
        elif before_streams[name] != after_streams[name]:
            before_size, after_size = len(before_streams[name]), len(after_streams[name])
            if (name == "ETExtData" and removed_pictures == 1 and 0 < after_size < before_size
                    and "ETCellImageData" not in before_streams and "ETCellImageData" not in after_streams):
                # WPS can shrink this stream after removing a regular row picture.
                # The caller still verifies all surviving pictures and cells.
                allowed_change = {"stream": name, "before_bytes": before_size, "after_bytes": after_size}
            elif picture_manifest_diff and picture_manifest_diff.get('same'):
                # WPS rewrote private stream bytes without changing any real embedded picture.
                allowed_change = {"stream": name, "before_bytes": before_size, "after_bytes": after_size,
                                  "reason": "embedded pictures unchanged"}
            else:
                problems.append(f"总账私有流 {name} 内容变化（{before_size} → {after_size} 字节）")
    if problems:
        raise ValueError("；".join(problems) + "，作废未提交")
    return allowed_change


def delete_native_xls_row(path, sheet_name, row, number):
    from modules import ledger_admission as ledger
    import pythoncom
    import win32com.client

    before, streams = ledger.snapshot(path)
    before_picture_manifest = embedded_picture_manifest(path)
    probe = [None] * 15
    probe[2] = number
    _, edits, values, _ = ledger.replacement_values(before, probe)
    if (edits['edit_sheet'], edits['edit_row']) != (sheet_name, row):
        raise ValueError('总账目标行或模具编号已变化，禁止移除')
    expected = shifted_snapshot(before, sheet_name, row)
    target_sheet = [item for item in before if item[0] == sheet_name]
    _, header, cells = ledger.match_ledger_headers(target_sheet)
    sequences = _renumber_sequences(cells, header, row - 1)
    expected_cells = next(cells for name, cells, _ in expected if name == sheet_name)
    for new_row, sequence in sequences.items():
        cell = expected_cells[(new_row - 1, 0)]
        expected_cells[(new_row - 1, 0)] = (cell[0], sequence, cell[2])
    expected_pictures, removed_pictures = _pictures(path, sheet_name, row)
    pythoncom.CoInitialize()
    app = book = scratch = sheet = picture = None
    try:
        app = win32com.client.DispatchEx('Excel.Application')
        app.Visible = False
        app.DisplayAlerts = False
        app.EnableEvents = False
        app.AskToUpdateLinks = False
        app.AutomationSecurity = 3
        scratch = app.Workbooks.Add()
        app.Calculation = -4135
        app.CalculateBeforeSave = False
        book = app.Workbooks.Open(str(Path(path).resolve()), UpdateLinks=0,
            ReadOnly=False, IgnoreReadOnlyRecommended=True, AddToMru=False)
        if book.ReadOnly:
            raise PermissionError('总账事务副本只读，作废未提交')
        sheet = book.Worksheets(sheet_name)
        height = float(sheet.Rows(row).Height)
        formulas = []
        shapes = []
        for ws in book.Worksheets:
            used = ws.UsedRange
            data = used.Formula
            matrix = data if isinstance(data, tuple) else ((data,),)
            for r, line in enumerate(matrix):
                for c, value in enumerate(line):
                    if not isinstance(value, str) or not value.startswith('='):
                        continue
                    rr, cc = int(used.Row)+r, int(used.Column)+c
                    if ws.Name == sheet_name and rr == row:
                        continue
                    if ws.Name == sheet_name and cc == 1 and rr > row and rr - 1 in sequences:
                        raise ValueError('后续序号包含公式，不能自动覆盖，请先核对')
                    formulas.append((str(ws.Name), rr-int(ws.Name == sheet_name and rr > row), cc, value))
            for picture in ws.Shapes:
                top_row, bottom_row = int(picture.TopLeftCell.Row), int(picture.BottomRightCell.Row)
                if ws.Name == sheet_name and top_row <= row <= bottom_row:
                    if top_row != row or bottom_row != row or picture.Type not in (11, 13):
                        raise ValueError('目标行被跨行图片或其他对象覆盖，不能安全移除')
                    continue
                shifted = ws.Name == sheet_name and top_row > row
                shapes.append((str(ws.Name), str(picture.Name), int(picture.Type),
                    float(picture.Left), float(picture.Top)-(height if shifted else 0),
                    float(picture.Width), float(picture.Height), int(picture.Placement), shifted))
        ws = used = picture = None
        for index in range(sheet.Shapes.Count, 0, -1):
            picture = sheet.Shapes.Item(index)
            if int(picture.TopLeftCell.Row) == row:
                picture.Delete()
        picture = None
        sheet.Rows(row).Delete()
        for _, group in groupby(enumerate(sequences.items()), key=lambda item: item[1][0] - item[0]):
            run = [item for _, item in group]
            sheet.Range(f"A{run[0][0]}:A{run[-1][0]}").Value2 = tuple((number,) for _, number in run)
        # Explicitly relocate only shifted anchored objects; do not perturb untouched objects.
        for name, shape_name, kind, left, top, width, height, placement, shifted in shapes:
            if not shifted:
                continue
            picture = book.Worksheets(name).Shapes.Item(shape_name)
            picture.Left, picture.Top = left, top
            picture.Width, picture.Height = width, height
            picture.Placement = placement
        picture = None
        # Bulk verify formulas using UsedRange.Formula in 1 call instead of 600+ individual COM calls.
        for ws in book.Worksheets:
            used = ws.UsedRange
            post_data = used.Formula
            post_matrix = post_data if isinstance(post_data, tuple) else ((post_data,),)
            base_r, base_c = int(used.Row), int(used.Column)
            for ws_name, rr, cc, exp_val in formulas:
                if ws_name != ws.Name:
                    continue
                r_idx = rr - base_r
                c_idx = cc - base_c
                if not (0 <= r_idx < len(post_matrix) and 0 <= c_idx < len(post_matrix[r_idx])):
                    raise ValueError('移除行会改变其他历史公式范围，作废未提交')
                if post_matrix[r_idx][c_idx] != exp_val:
                    raise ValueError('移除行会改变其他历史公式，作废未提交，需先人工核对')
        expected_names = {(name, shape_name) for name, shape_name, *_ in shapes}
        actual_names = {(str(ws.Name), str(shape.Name)) for ws in book.Worksheets for shape in ws.Shapes}
        if actual_names != expected_names:
            raise ValueError('其他历史图片对象发生变化，作废未提交')
        book.CheckCompatibility = False
        book.Save()
        book.Close(False)
        book = None
    finally:
        # 必须先释放子级 COM 代理并 gc.collect()，再调用 app.Quit()，否则退出阶段触发 0x80010108
        picture = sheet = None
        if book is not None:
            try:
                book.Close(False)
            except Exception:
                pass
            book = None
        if scratch is not None:
            try:
                scratch.Close(False)
            except Exception:
                pass
            scratch = None
        safe_gc_collect()
        if app is not None:
            release_com_app(app)
        safe_gc_collect()
        safe_uninitialize(pythoncom)
    after, new_streams = ledger.snapshot(path)
    picture_manifest_diff = compare_embedded_picture_manifests(
        before_picture_manifest, embedded_picture_manifest(path))
    stream_change = _verify_saved_workbook_structure(
        expected, after, streams, new_streams, removed_pictures=removed_pictures,
        picture_manifest_diff=picture_manifest_diff,
    )
    actual_pictures, _ = _pictures(path)
    if not _same_pictures(expected_pictures, actual_pictures):
        raise ValueError('其他历史图片内容或锚点发生变化，作废未提交')
    # 只比业务内容（类型+值）与合并区域：WPS 保存时会重写字体族/字符集等格式属性，
    # 那是它自己的规范化行为，不是「历史单元格被改动」。格式漂移单独计数留痕。
    format_drift = 0
    for (name, cells, merges), (new_name, new_cells, new_merges) in zip(expected, after):
        if name != new_name or sorted(merges) != sorted(new_merges):
            raise ValueError('其他历史单元格或合并区域发生变化，作废未提交')
        keys = set(cells) | set(new_cells)
        for key in keys:
            old_cell, new_cell = cells.get(key), new_cells.get(key)
            if (old_cell or (None, None))[:2] != (new_cell or (None, None))[:2]:
                raise ValueError('其他历史单元格内容发生变化，作废未提交')
            if old_cell is not None and new_cell is not None and old_cell != new_cell:
                format_drift += 1
    receipt = dict(sheet=sheet_name, row=row, mould_number=values[2], row_deleted=True,
                   sequence_updates=sequences)
    if format_drift:
        receipt["cell_format_drift"] = format_drift
    if stream_change is not None:
        receipt["private_stream_change"] = stream_change
    if picture_manifest_diff and not picture_manifest_diff['same']:
        receipt['embedded_picture_change'] = picture_manifest_diff
    return receipt
