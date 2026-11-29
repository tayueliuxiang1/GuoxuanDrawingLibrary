"""Geometry checks for sizes on scanned drawing sheets."""
import math
import re


def profile_mask(image):
    import cv2
    import numpy as np

    # 去红章前置：印章压住型材轮廓线/尺寸线时，先做「纯红抹白、交叠黑字转中性灰」
    # 保护，避免红偏色像素被简单丢弃后把连续墨迹咬断成碎片。
    try:
        from modules.ocr_engine import suppress_red_stamps
        rgb, _stamp_stats = suppress_red_stamps(image)
    except Exception:
        rgb = np.asarray(image)
        if rgb.ndim == 2:
            rgb = cv2.cvtColor(rgb, cv2.COLOR_GRAY2RGB)
    red, green, blue = (rgb[:, :, index].astype('int16') for index in range(3))
    grey = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    # 保留原有红偏色剔除作为兜底（suppress_red_stamps 已把交叠黑字转灰，不会被误删）
    return ((grey < 175) & ~((red-green > 28) & (red-blue > 28))).astype('uint8') * 255


def clear_analysis_mask(mask, frame=None, title_roi=None, warnings=None):
    """分析掩码前置清场：屏蔽外图框边缘与标题栏区域，防止网格/图框干扰主体定位。

    - 传入 frame 时按内缩边界切除框外与框线墨迹；否则切除最外缘噪边条带；
    - title_roi 区域（含少量外扩）整体置 0，标题栏格网不再进入 Hough 线与主体分析；
    - 异常 ROI（空/越界/面积过大/覆盖图像中央主体区）一律跳过清场，并把原因写入
      warnings，避免坐标系错配时把型材主体整块抹掉。
    """
    import numpy as np

    if mask is None:
        return None
    out = mask.copy()
    h, w = out.shape[:2]
    unit = min(w, h)
    if frame and len(frame) == 4:
        x1, y1, x2, y2 = (float(v) for v in frame)
        inset = max(2.0, unit * 0.004)
        ix1, iy1 = int(x1 + inset), int(y1 + inset)
        ix2, iy2 = int(x2 - inset), int(y2 - inset)
        if ix2 - ix1 > unit * 0.2 and iy2 - iy1 > unit * 0.2:
            out[:max(0, iy1), :] = 0
            out[min(h, iy2):, :] = 0
            out[:, :max(0, ix1)] = 0
            out[:, min(w, ix2):] = 0
    else:
        band = max(3, int(unit * 0.012))
        out[:band, :] = 0
        out[h-band:, :] = 0
        out[:, :band] = 0
        out[:, w-band:] = 0
    if title_roi and len(title_roi) == 4:
        try:
            x0, y0, x1, y1 = (float(v) for v in title_roi)
        except (TypeError, ValueError):
            if warnings is not None:
                warnings.append('title_roi_values_not_numeric')
        else:
            if x0 > x1:
                x0, x1 = x1, x0
            if y0 > y1:
                y0, y1 = y1, y0
            roi_area = (x1 - x0) * (y1 - y0)
            image_area = float(w * h)
            center_x, center_y = w / 2.0, h / 2.0
            anomaly = None
            if roi_area <= 0:
                anomaly = 'title_roi_empty'
            elif x1 <= 0 or y1 <= 0 or x0 >= w or y0 >= h:
                anomaly = 'title_roi_out_of_image'
            elif roi_area > 0.5 * image_area:
                anomaly = 'title_roi_too_large'
            elif (x0 <= center_x <= x1 and y0 <= center_y <= y1
                  and roi_area > 0.08 * image_area):
                anomaly = 'title_roi_covers_subject_center'
            if anomaly:
                if warnings is not None:
                    warnings.append(anomaly)
            else:
                pad = max(3, int(unit * 0.006))
                tx1, ty1 = max(0, int(x0-pad)), max(0, int(y0-pad))
                tx2, ty2 = min(w, int(x1+pad)), min(h, int(y1+pad))
                if tx2 > tx1 and ty2 > ty1:
                    out[ty1:ty2, tx1:tx2] = 0
    return out


def _extract_thick_body_from_components(
    src_mask,
    w: int,
    h: int,
    unit: int,
    *,
    min_area_ratio: float,
    min_max_dim_ratio: float,
    min_box_area_ratio: float,
    canvas_only: bool,
    max_width_ratio: float = 0.74,
    max_height_ratio: float = 0.72,
    max_aspect: float = 12.0,
    min_thickness_px: int = 0,
):
    import cv2

    count, _, stats, _ = cv2.connectedComponentsWithStats(src_mask)
    boxes = []
    for index in range(1, count):
        x, y, bw, bh, area = stats[index]
        if bw > max_width_ratio * w or bh > max_height_ratio * h:
            continue
        if area < unit * unit * min_area_ratio:
            continue
        if max(bw, bh) < unit * min_max_dim_ratio:
            continue
        if min_thickness_px > 0 and min(bw, bh) < min_thickness_px:
            continue
        # 排除长宽比极端的细长文字/引线残留
        comp_aspect = max(16.0, max_aspect)
        if bw / max(bh, 1) > comp_aspect or bh / max(bw, 1) > comp_aspect:
            continue
        cx, cy = x + bw / 2.0, y + bh / 2.0
        # 跳过右下角/底部标题栏徽标或表格边角碎片
        if cy > 0.78 * h and max(bw, bh) < 0.14 * unit:
            continue
        if canvas_only and not (0.12 * w <= cx <= 0.88 * w and 0.10 * h <= cy <= 0.72 * h):
            continue
        boxes.append([int(x), int(y), int(x + bw), int(y + bh)])
    if not boxes:
        return None

    # 邻近集群合并（间距 <= 2.5% unit）：多腔型材的粗轮廓断口归并为同一主体
    gap = unit * 0.025
    merged = True
    while merged and len(boxes) > 1:
        merged = False
        main = boxes[0]
        rest = []
        for box in boxes[1:]:
            if (box[0] - main[2] <= gap and main[0] - box[2] <= gap
                    and box[1] - main[3] <= gap and main[1] - box[3] <= gap):
                main[0] = min(main[0], box[0])
                main[1] = min(main[1], box[1])
                main[2] = max(main[2], box[2])
                main[3] = max(main[3], box[3])
                merged = True
            else:
                rest.append(box)
        boxes = [main] + rest

    body = boxes[0]
    bw, bh = body[2] - body[0], body[3] - body[1]
    if bw * bh < min_box_area_ratio * w * h or max(bw, bh) < unit * min_max_dim_ratio:
        return None
    if min_thickness_px > 0 and min(bw, bh) < min_thickness_px:
        return None
    if bw / max(bh, 1) > max_aspect or bh / max(bw, 1) > max_aspect:
        return None
    # 近整页包围盒大概率是外图框而非截面主体：拒绝兜底，保持原有失败语义
    if bw > max_width_ratio * w or bh > max_height_ratio * h:
        return None
    return body


def thick_line_profile(mask):
    """粗细线形态学分离兜底：三条高精度路径失败后，用粗实线主连通集群定位单一大截面。

    1. 先在微闭运算（7×7）的粗线图上寻找大型多腔/阶梯截面（可桥接细线壁断口，覆盖如 L 形/凹槽型材）；
    2. 再在原粗线图上寻找画幅中央的紧凑型单实体截面（如小尺寸封条/C 槽，不吞并尺寸数字）。
    只产出 body/crop（无标注），尺寸数值由调用方沿 body 四周条带补扫；置信不足返回 None。
    """
    import cv2
    import numpy as np

    if mask is None:
        return None
    h, w = mask.shape[:2]
    unit = min(w, h)
    if float(np.count_nonzero(mask)) / (w * h) < 0.0015:
        return None

    # 线宽估计：距离变换 95 分位 ≈ 粗实线半宽；开运算核略小于粗线宽，仅剔除细线
    dist = cv2.distanceTransform((mask > 0).astype('uint8'), cv2.DIST_L2, 3)
    ink_dists = dist[dist > 0.5]
    if ink_dists.size == 0:
        return None
    stroke = float(np.percentile(ink_dists, 95)) * 2.0
    k = max(3, int(stroke * 0.6))
    if k % 2 == 0:
        k += 1
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    thick = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
    if not np.any(thick):
        return None

    # 层级 1：大截面（先轻微闭运算桥接多腔断口）
    thick_closed = cv2.morphologyEx(
        thick, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    )
    large_body = _extract_thick_body_from_components(
        thick_closed,
        w,
        h,
        unit,
        min_area_ratio=0.0015,
        min_max_dim_ratio=0.30,
        min_box_area_ratio=0.03,
        canvas_only=False,
    )
    if large_body is not None:
        return large_body, list(large_body), {}, 'verified_thick_line_fallback'

    # 层级 2：画幅中央小型实体/开口截面（不做闭运算，避免粘连外部尺寸线与数字）
    compact_body = _extract_thick_body_from_components(
        thick,
        w,
        h,
        unit,
        min_area_ratio=0.0005,
        min_max_dim_ratio=0.10,
        min_box_area_ratio=0.004,
        canvas_only=True,
    )
    if compact_body is not None:
        return compact_body, list(compact_body), {}, 'verified_thick_line_fallback'

    # 层级 3：超宽薄壁底板型材（细线宽扫描件如 DT2413-03，宽幅可达 85% 但高度仅数厘米）
    # 要求厚度>=1.5% unit（剔除 4px 图框边框）且质心位于中央画幅区。
    plate_open = cv2.morphologyEx(mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (4, 4)))
    if np.any(plate_open):
        plate_closed = cv2.morphologyEx(
            plate_open, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
        )
        wide_plate = _extract_thick_body_from_components(
            plate_closed,
            w,
            h,
            unit,
            min_area_ratio=0.0018,
            min_max_dim_ratio=0.50,
            min_box_area_ratio=0.015,
            canvas_only=True,
            max_width_ratio=0.86,
            max_height_ratio=0.45,
            max_aspect=55.0,
            min_thickness_px=max(24, int(unit * 0.015)),
        )
        if wide_plate is not None:
            return wide_plate, list(wide_plate), {}, 'verified_thick_line_fallback'
    return None


def scan_lines(mask):
    import cv2
    import numpy as np

    unit = min(mask.shape)
    segments = cv2.HoughLinesP(mask, 1, math.pi/360, threshold=max(22, int(unit*.025)),
                              minLineLength=max(22, int(unit*.025)), maxLineGap=max(5, int(unit*.008)))
    lines = []
    for a,b,c,d in np.asarray(segments).reshape(-1,4) if segments is not None else ():
        dx,dy = abs(c-a),abs(d-b)
        if dy <= max(2, dx*.052):
            lines.append(('width_mm', (float(a),float(b),float(c),float(d))))
        elif dx <= max(2, dy*.052):
            lines.append(('height_mm', (float(a),float(b),float(c),float(d))))
    merged = []
    for kind, line in lines:
        a,b,c,d = line if kind == 'width_mm' else (line[1],line[0],line[3],line[2])
        if a > c:
            a,b,c,d = c,d,a,b
        slope = (d-b) / (c-a)
        for group in merged:
            axis,lo,hi,base,angle = group
            anchor = (max(a,lo)+min(c,hi))/2
            if (axis != kind or min(c,hi)+unit*.005 < max(a,lo)
                    or abs(slope-angle) > .025
                    or abs(b+slope*(anchor-a)-base-angle*(anchor-lo)) > 4):
                continue
            if a < lo:
                group[1],group[3] = a,base+angle*(a-lo)
            group[2] = max(c,hi)
            break
        else:
            merged.append([kind,a,c,b,slope])
    for kind,lo,hi,base,slope in merged:
        end = base+slope*(hi-lo)
        line = (lo,base,hi,end) if kind == 'width_mm' else (base,lo,end,hi)
        if (kind,line) not in lines:
            lines.append((kind,line))
    return lines


def collect_dimension_matches(mask, entries, lines, number, normalize):
    """Associate trusted dimension labels with nearby lines (shared by callers)."""
    h, w = mask.shape
    unit = min(w, h)
    matches = {'width_mm': [], 'height_mm': []}
    for entry in entries:
        if not (entry.get('trusted') or entry.get('locatable')):
            continue
        text = normalize(entry['text'])
        match = number.fullmatch(text)
        if not match or float(match[1]) <= 0:
            continue
        box = entry['bbox']
        cx, cy = (box[0]+box[2])/2, (box[1]+box[3])/2
        if not (.08*w < cx < .92*w and .08*h < cy < .80*h):
            continue
        for kind, line in lines:
            horizontal = kind == 'width_mm'
            a, b, c, d = line if horizontal else (line[1], line[0], line[3], line[2])
            lo, hi = sorted((a, c))
            along, across = (cx, cy) if horizontal else (cy, cx)
            span = hi-lo
            axis_len = w if horizontal else h
            if not (.035*unit < span < .76*axis_len and lo-span*.13 <= along <= hi+span*.13):
                continue
            cross_size = box[3]-box[1] if horizontal else box[2]-box[0]
            cross = (b+d)/2
            distance = abs(cross-across)
            if distance > max(unit*.012, cross_size*.85) or distance < cross_size*.17:
                continue
            bw, bh = box[2]-box[0], box[3]-box[1]
            # 横尺寸的数字必须横排，竖尺寸的数字必须竖排；单字符/短公差不强制。
            # 否则竖排 19.2 会绑到下方 131 的尺寸线上，整件宽度被改成 19.2。
            if horizontal and len(text) > 1 and bw < bh*.9:
                continue
            if not horizontal and len(text) > 1 and bh < bw*1.2:
                continue
            matches[kind].append((lo, hi, cross, distance, entry, line, float(match[1])))
    return matches


def dimension_line_spans(mask, entries, lines, number, normalize):
    """Spans of dimension lines that actually carry a trusted label.

    A selected reading whose line is much shorter than every other labelled
    line on the same axis is a local segment, not the overall size.
    """
    matches = collect_dimension_matches(mask, entries, lines, number, normalize)
    return {kind: [item[1]-item[0] for item in group] for kind, group in matches.items()}


def overall_scan_profile(mask, entries, lines, number, normalize):
    """Infer four outer edges from dimensions and confirm them in the actual raster."""
    import cv2
    import numpy as np

    h,w = mask.shape
    unit = min(w,h)
    matches = collect_dimension_matches(mask, entries, lines, number, normalize)

    expanded = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE,
                          (max(9,int(unit*.018)//2*2+1),)*2))

    def edge(a,b,c,d):
        xx = np.linspace(a,c,41)[3:-3].astype(int)
        yy = np.linspace(b,d,41)[3:-3].astype(int)
        return np.count_nonzero(expanded[yy,xx])/len(xx)

    candidates = []
    for horizontal in matches['width_mm']:
        x1,x2,y,ex,*_ = horizontal
        for vertical in matches['height_mm']:
            y1,y2,x,ey,*_ = vertical
            hbox, vbox = horizontal[4]['bbox'], vertical[4]['bbox']
            if horizontal[4] is vertical[4]:
                continue
            if horizontal[6] < 1.0 or vertical[6] < 1.0:
                continue
            span_w, span_h = x2 - x1, y2 - y1
            if span_w > 0 and span_h > 0:
                if span_w / horizontal[6] > 75.0 or span_h / vertical[6] > 75.0:
                    continue
                pixel_ratio = span_h / span_w
                val_ratio = vertical[6] / horizontal[6]
                if max(pixel_ratio / val_ratio, val_ratio / pixel_ratio) > 3.8:
                    continue
            if hbox[3] > y1 + unit*.008 and hbox[1] < y2 - unit*.008:
                continue
            if vbox[2] > x1 + unit*.008 and vbox[0] < x2 - unit*.008:
                continue
            if not (y < y1+unit*.008 or y > y2-unit*.008):
                continue
            if not (x < x1+unit*.008 or x > x2-unit*.008):
                continue
            if min(abs(y-y1),abs(y-y2),unit) > .14*unit or min(abs(x-x1),abs(x-x2)) > .14*unit:
                continue
            if not (1 <= x1 < x2 < w-1 and 1 <= y1 < y2 < h-1):
                continue
            if (x2-x1)*(y2-y1) < .003*w*h:
                continue
            # Noise from a label or one dimension line cannot form four profile edges.
            sides = [edge(x1,y1,x2,y1),edge(x1,y2,x2,y2),edge(x1,y1,x1,y2),edge(x2,y1,x2,y2)]
            # 0.61 对完整矩形足够，但扫描型材常有圆角、缺口和标注压线；
            # AP-DJ2409-08 的真实 75×67.6 外框顶边只有 0.57 覆盖。
            # 稍放宽到 0.55，仍要求四边都有连续墨迹，并继续由面积/冲突规则挑选。
            if min(sides) < .55:
                continue
            body = [x1,y1,x2,y2]
            annotations = {}
            crop = body.copy()
            for kind, item in zip(('width_mm','height_mm'), (horizontal,vertical)):
                _,_,_,_,entry,line,value = item
                a,b,c,d = line
                bx,by,br,bb = entry['bbox']
                crop = [min(crop[0],a,c,bx),min(crop[1],b,d,by),max(crop[2],a,c,br),max(crop[3],b,d,bb)]
                annotations[kind] = descriptor(entry, line, value)
                annotations[kind]['trusted'] = bool(entry['trusted'])
            candidates.append((body,crop,annotations, (x2-x1)*(y2-y1), ex+ey))

    if not candidates:
        return None
    largest = max(candidate[3] for candidate in candidates)
    ranked = sorted((candidate for candidate in candidates if candidate[3] > largest*.90), key=lambda c:c[-1])
    body,crop,annotations,*_ = ranked[0]
    def _covered_by_larger_thick_profile(candidate_body):
        thick_scan = thick_line_profile(mask)
        if thick_scan is None:
            return None
        tbody = thick_scan[0]
        bw_cur, bh_cur = candidate_body[2] - candidate_body[0], candidate_body[3] - candidate_body[1]
        bw_thk, bh_thk = tbody[2] - tbody[0], tbody[3] - tbody[1]
        pad = unit * 0.02
        ix1 = max(candidate_body[0], tbody[0] - pad)
        iy1 = max(candidate_body[1], tbody[1] - pad)
        ix2 = min(candidate_body[2], tbody[2] + pad)
        iy2 = min(candidate_body[3], tbody[3] + pad)
        overlap_area = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
        cur_area = max(1.0, bw_cur * bh_cur)
        if overlap_area >= 0.80 * cur_area and (bw_thk > bw_cur * 1.45 or bh_thk > bh_cur * 1.45):
            return thick_scan
        return None

    open_scan = open_profile_from_matches(mask,matches,expanded)
    if open_scan:
        max_value = {kind: max((item[6] for item in group
                                 if item[4].get('trusted') or item[4].get('locatable')), default=0.0)
                     for kind, group in matches.items()}
        # 矩形候选只抓到极小局部厚度/肋宽时，才改用最大标注线组成的开口外框。
        # DK2406-01 的 11.9 与最大 45 是同一量级的尺寸链，仍按原逻辑留空。
        if any(annotations.get(axis,{}).get('value_mm',0) < max_value[axis]*.20
               for axis in ('width_mm','height_mm') if max_value[axis]):
            return _covered_by_larger_thick_profile(open_scan[0]) or open_scan
    # 局部小腔防截胡守卫：若粗线连通集群明显更大且实质包住当前局部矩形，说明
    # 四边检验仅命中了多腔/异形截面的单个子腔（如凹槽/L 型），改由粗线全身路径接管。
    thick_override = _covered_by_larger_thick_profile(body)
    if thick_override is not None:
        return thick_override
    for other, _, competing, *_ in ranked[1:]:
        if max(abs(a-b) for a,b in zip(body,other)) > unit*.05:
            return None
        for axis, selected in annotations.items():
            rival = competing[axis]
            # Compare readings of the same overall dimension line; a separate
            # parallel baseline or a less reliable label cannot cancel it.
            across = 1 if axis == 'width_mm' else 0
            if (rival['trusted'] and abs(selected['p1'][across]-rival['p1'][across]) <= 8
                    and abs(selected['p2'][across]-rival['p2'][across]) <= 8
                    and selected['value_mm'] != rival['value_mm']):
                selected['trusted'] = False
    return body,crop,annotations,'verified_scan_outline'


def descriptor(entry,line,value,kind=None):
    a,b,c,d = line
    value_dict = {'value_mm':value,'p1':[a,b],'p2':[c,d],'text':entry['text'],
                  'bbox':list(entry['bbox']),'handle':'PDF标注'}
    if kind:
        value_dict['measurement_kind'] = kind
    return value_dict


def open_profile_from_matches(mask, matches, expanded=None):
    """Open/L sections: use the strongest labelled span on each axis.

    A four-edge rectangle check cannot describe an L profile whose bounding box
    deliberately misses one continuous side. Only accept when the largest
    labelled dimension lines form a body with at least three inked sides.
    """
    import cv2
    import numpy as np

    h, w = mask.shape
    unit = min(w, h)
    if expanded is None:
        expanded = cv2.dilate(mask, cv2.getStructuringElement(
            cv2.MORPH_ELLIPSE, (max(9, int(unit*.018)//2*2+1),)*2))

    def edge(a,b,c,d):
        xx = np.linspace(a,c,41)[3:-3].astype(int)
        yy = np.linspace(b,d,41)[3:-3].astype(int)
        return np.count_nonzero(expanded[yy,xx])/len(xx)

    max_value = {kind: max((item[6] for item in group
                             if item[4].get('trusted') or item[4].get('locatable')), default=0.0)
                 for kind, group in matches.items()}
    if not max_value['width_mm'] or not max_value['height_mm']:
        return None
    candidates = []
    for horizontal in matches['width_mm']:
        if horizontal[6] < max_value['width_mm'] * .98:
            continue
        for vertical in matches['height_mm']:
            if vertical[6] < max_value['height_mm'] * .98:
                continue
            if horizontal[4] is vertical[4]:
                continue
            x1, x2 = horizontal[0], horizontal[1]
            y1, y2 = vertical[0], vertical[1]
            if horizontal[6] < 1.0 or vertical[6] < 1.0:
                continue
            span_w, span_h = x2 - x1, y2 - y1
            if span_w > 0 and span_h > 0:
                if span_w / horizontal[6] > 75.0 or span_h / vertical[6] > 75.0:
                    continue
                pixel_ratio = span_h / span_w
                val_ratio = vertical[6] / horizontal[6]
                if max(pixel_ratio / val_ratio, val_ratio / pixel_ratio) > 3.8:
                    continue
            if not (1 <= x1 < x2 < w-1 and 1 <= y1 < y2 < h-1):
                continue
            if min(x2-x1, y2-y1) < .08*unit:
                continue
            sides = [edge(x1,y1,x2,y1), edge(x1,y2,x2,y2),
                     edge(x1,y1,x1,y2), edge(x2,y1,x2,y2)]
            if sum(side >= .55 for side in sides) < 3:
                continue
            body = [x1, y1, x2, y2]
            crop = body.copy()
            annotations = {}
            for kind, item in (('width_mm', horizontal), ('height_mm', vertical)):
                _,_,_,_,entry,line,value = item
                bx,by,br,bb = entry['bbox']
                crop = [min(crop[0],line[0],line[2],bx), min(crop[1],line[1],line[3],by),
                        max(crop[2],line[0],line[2],br), max(crop[3],line[1],line[3],bb)]
                annotations[kind] = descriptor(entry,line,value)
                annotations[kind]['trusted'] = bool(entry.get('trusted') or entry.get('locatable'))
            candidates.append((body,crop,annotations,(x2-x1)*(y2-y1),sum(sides)))
    if not candidates:
        return None
    body,crop,annotations,*_ = max(candidates,key=lambda item:(item[3],item[4]))
    return body,crop,annotations,'verified_open_outline'


def explicit_pair_profile(mask, entries, lines, number, normalize):
    """Fallback for open sections whose outline lacks four continuous ink edges.

    Accepts only when each axis has ONE distinct high-confidence labeled value,
    its dimension line is unambiguous, and the implied rectangle sits inside
    the sheet. Called only after four-edge verification failed, so ordinary
    profiles are unaffected.
    """
    h, w = mask.shape
    matches = collect_dimension_matches(mask, entries, lines, number, normalize)
    chosen = {}
    for kind in ('width_mm', 'height_mm'):
        trusted = [item for item in matches[kind] if item[4].get('trusted')]
        values = {item[6] for item in trusted}
        # OCR may split a tolerance (22±0.3) into a stray "0.3" label. Such a
        # sub-millimetre reading cannot be the overall size when a larger one exists.
        if len(values) > 1:
            larger = [v for v in values if v >= 1.0]
            if len(larger) == 1 and all(v < 1.0 for v in values if v != larger[0]):
                values = set(larger)
        if len(values) != 1:
            return None
        nominal = next(iter(values))
        candidates = [item for item in trusted if item[6] == nominal]
        # Prefer the longest dimension line carrying this single value.
        chosen[kind] = max(candidates, key=lambda item: item[1]-item[0])
    horizontal, vertical = chosen['width_mm'], chosen['height_mm']
    if horizontal[4] is vertical[4]:
        return None
    x1, x2 = horizontal[0], horizontal[1]
    y1, y2 = vertical[0], vertical[1]
    if not (1 <= x1 < x2 < w-1 and 1 <= y1 < y2 < h-1):
        return None
    if (x2-x1)*(y2-y1) < .001*w*h:
        return None

    # 同一截面的两条尺寸线应在其共同包围盒附近。
    if (min(abs(vertical[2]-x1), abs(vertical[2]-x2)) > x2-x1
            or min(abs(horizontal[2]-y1), abs(horizontal[2]-y2)) > y2-y1):
        return None

    # 物理比例一致性守卫：同一等比截面的总宽/总高，其尺寸标注线的像素跨度比
    # 应与标注数值比一致。DK2406-02 曾把局部壁厚 "3" 与宽度 "22" 拼成 22×3：
    # 像素比约 3.17 而数值比 0.136，偏差超 20 倍，且裁剪框右截断。此类标注不属于
    # 同一矩形截面，直接拒绝，交由后续路径处理或留空待人工核对（宁缺毋滥）。
    span_w, span_h = x2-x1, y2-y1
    val_w, val_h = horizontal[6], vertical[6]
    if span_w > 0 and span_h > 0 and val_w > 0 and val_h > 0:
        pixel_ratio = span_h / span_w
        val_ratio = val_h / val_w
        skew = max(pixel_ratio / val_ratio, val_ratio / pixel_ratio)
        if skew > 2.2:
            return None

    body = [x1, y1, x2, y2]
    crop = body.copy()
    annotations = {}
    for kind, item in (('width_mm', horizontal), ('height_mm', vertical)):
        _,_,_,_,entry,line,value = item
        bx,by,br,bb = entry['bbox']
        crop = [min(crop[0],line[0],line[2],bx), min(crop[1],line[1],line[3],by),
                max(crop[2],line[0],line[2],br), max(crop[3],line[1],line[3],bb)]
        annotations[kind] = descriptor(entry, line, value)
        annotations[kind]['trusted'] = True
    return body, crop, annotations, 'verified_explicit_pair'


def round_scan_profile(mask, entries, *, cropped=False):
    """Find a complete real ring/disc and bind explicit radial notation to it."""
    import cv2
    import numpy as np

    radial = []
    for entry in entries:
        if not (entry.get('trusted') or entry.get('locatable')):
            continue
        match = re.fullmatch(r'\s*([Φφ⌀∅ØøRr])\s*(\d+(?:\.\d+)?)\s*([+±_\-].*)?', entry['text'].strip())
        if match and float(match[2])>0:
            radial.append((entry, match[1], float(match[2])))
    if not radial:
        return None

    h,w = mask.shape
    scale = min(1, 950/max(w,h))
    scaled = cv2.resize(mask, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    blurred = cv2.GaussianBlur(scaled, (5,5), 1.15)
    circles = cv2.HoughCircles(blurred, cv2.HOUGH_GRADIENT, dp=1.2, minDist=10, param1=80,
                              param2=22, minRadius=max(9,int(min(scaled.shape)*.023)),
                              maxRadius=int(min(scaled.shape)*(.48 if cropped else .21)))
    if circles is None:
        return None
    expanded = cv2.dilate(scaled, cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(7,7)))
    angles = np.linspace(0,2*math.pi,180,endpoint=False)
    candidates = []
    for x,y,r in circles[0][:35]:
        if cropped:
            inside = (3 < x-r < x+r < w*scale-3 and 3 < y-r < y+r < h*scale-3)
        else:
            inside = (.10*w*scale < x-r < x+r < .90*w*scale and .08*h*scale < y-r < y+r < .74*h*scale)
        if not inside:
            continue
        co,si = np.cos(angles),np.sin(angles)
        def coverage(cx,cy,radius):
            xx = np.clip((cx+co*radius).astype(int),0,scaled.shape[1]-1)
            yy = np.clip((cy+si*radius).astype(int),0,scaled.shape[0]-1)
            return float(np.mean(expanded[yy,xx] > 45))
        def quality(cx,cy,radius):
            return coverage(cx,cy,radius) - .6*coverage(cx,cy,radius+max(6,radius*.12))
        start=(x,y,r)
        for step in (4,2):
            cx,cy,rr = start
            start = max(((cx+dx,cy+dy,rr+dr) for dx in (-step,0,step)
                         for dy in (-step,0,step) for dr in (-step,0,step)),
                        key=lambda sample:quality(*sample))
        x,y,r=start
        if coverage(x,y,r) < (.90 if cropped else .83) or quality(x,y,r) < .58:
            continue
        candidates.append((float(x/scale),float(y/scale),float(r/scale)))
    winners = []
    for x,y,r in candidates:
        assigned = []
        for entry, prefix, nominal in radial:
            bx,by,br,bb = entry['bbox']
            ex,ey = (bx+br)/2,(by+bb)/2
            distance = math.hypot(ex-x,ey-y)
            if not (r*1.23 < distance < r*2.85):
                continue
            # Verify that ink follows a diameter/radius ray from the rim towards this label.
            theta = math.atan2(ey-y,ex-x)
            length = min(distance-r, r*.85)
            if length < max(8,r*.18):
                continue
            distances = np.linspace(r*.99,r+length,28) * scale
            def ray(angle):
                xx = np.clip((x*scale+math.cos(angle)*distances).astype(int),0,scaled.shape[1]-1)
                yy = np.clip((y*scale+math.sin(angle)*distances).astype(int),0,scaled.shape[0]-1)
                return np.mean(expanded[yy,xx]>45)
            angles_near_label = [theta+offset for offset in np.linspace(-.26,.26,17)
                                 if ray(theta+offset)>=.53]
            if not angles_near_label:
                continue
            if cropped and prefix.lower()!="r":
                # A diameter shaft must cross the center and reach both rims.
                shaft = np.linspace(-r*.97,r*.97,47)*scale
                def crosses_circle(angle):
                    xx = (x*scale+math.cos(angle)*shaft).astype(int)
                    yy = (y*scale+math.sin(angle)*shaft).astype(int)
                    return np.mean(expanded[yy,xx]>45)>=.74
                if not any(crosses_circle(angle) for angle in angles_near_label):
                    continue
            assigned.append((entry,prefix,nominal,ex,ey))
        # A collection of small corner radii is not a diameter measurement.
        # If several unrelated leaders match a candidate, prefer explicit diameter text.
        diameters = [item for item in assigned if item[1].lower() != 'r']
        if diameters or len(assigned) == 1:
            winners.append((x,y,r,diameters or assigned))
    if not winners:
        return None
    x,y,r,labels = max(winners,key=lambda item:(any(label[1].lower()!='r' for label in item[3]),item[2]))
    if any(math.hypot(ax-x,ay-y) > max(ar,r)*.35 for ax,ay,ar,_ in winners):
        return None
    if cropped:
        if any((ar>=.72*r and math.hypot(ax-x,ay-y)>.25*max(ar,r)) or ar>r*1.09
               for ax,ay,ar in candidates):
            return None
        # Inner-only dimensions are ambiguous on a ring. Two displayed
        # diameters must agree with the relative radii before taking the outer.
        inner = [ar for ax,ay,ar in candidates if math.hypot(ax-x,ay-y)<.12*r and ar<.85*r]
        # Hough suppression may return only one of two concentric rings.
        # Check for another continuous circumference directly at this center.
        cx, cy = x*scale, y*scale
        for radius in np.arange(max(6,r*scale*.18),r*scale*.85,1.5):
            if coverage(cx,cy,radius)>=.89 and quality(cx,cy,radius)>.53:
                inner.append(float(radius/scale))
        diameters = sorted({label[2]*(2 if label[1].lower()=="r" else 1) for label in labels})
        if inner and (len(diameters)!=2 or not any(
                math.isclose(diameters[0]/diameters[1],ri/r,abs_tol=.09) for ri in inner)):
            return None
        if not inner and len(diameters)>1:
            return None
    body = [x-r,y-r,x+r,y+r]
    crop = body.copy()
    labels.sort(key=lambda item:item[2]*(2 if item[1].lower()=='r' else 1),reverse=True)
    # When both inner and outer annotations are visible, the largest nominal radial size is the outer one.
    entry,prefix,nominal,ex,ey = labels[0]
    for item,*_ in labels:
        bx,by,br,bb = item['bbox']
        crop = [min(crop[0],bx),min(crop[1],by),max(crop[2],br),max(crop[3],bb)]
    values = {}
    if entry.get('trusted'):
        is_radius = prefix.lower()=='r'
        label = descriptor(entry,(x,y,ex,ey),nominal*2 if is_radius else nominal,
                           'radius_times_two' if is_radius else 'diameter')
        values = {'width_mm':label,'height_mm':dict(label)}
    return body,crop,values,'verified_scan_circle'

