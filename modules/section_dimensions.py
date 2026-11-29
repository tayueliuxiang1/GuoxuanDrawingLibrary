"""Review-only section subjects, overall-dimension candidates and same-subject pairs."""
from __future__ import annotations

from hashlib import sha256
import json
import math

from modules.dimension_standardization import _factor, _parsed, normalize_dimension
from modules.pdf_section_geometry import profile_mask, scan_lines
from modules.section_ocr_candidates import _same_label, recognize_candidates
from modules.section_preview import _normalize_dimension_text
from modules.profile_dimensions import _dimension_text

SCHEMA = 1
ALGORITHM = "section-overall-v1.2"
AXES = ("width_mm", "height_mm")
FAILURES = {
    "NO_REGION": "没有可核实的截面区域",
    "NO_CANDIDATE": "没有识别到可用尺寸",
    "UNIT_UNRESOLVED": "尺寸单位待核实",
    "TOLERANCE_UNRESOLVED": "名义尺寸或公差待核实",
    "CANDIDATE_CONFLICT": "存在冲突或竞争标注",
    "CROSS_REGION_PAIR": "候选属于不同截面区域",
    "CROSS_SUBJECT_PAIR": "候选属于不同主体",
    "IMAGE_UNREADABLE": "截面图无可用线条或无法读取",
    "INSUFFICIENT_EVIDENCE": "缺少能覆盖外轮廓的成对尺寸证据",
    "AMBIGUOUS_SUBJECT": "无法唯一确定标注所属主体",
    "LOCAL_OR_UNBOUND": "未核实覆盖主体两侧，可能是局部尺寸",
    "NON_OVERALL_ANNOTATION": "半径、孔径、公差、角度、螺纹等非总体线性标注",
    "PARTIAL_LABEL": "与完整尺寸重叠的单独公差或残缺数字",
    "SOURCE_PARSE_FAILED": "原生图纸无法解析",
    "OCR_UNAVAILABLE": "OCR 暂不可用",
    "BLOCK_INSTANCE_UNRESOLVED": "块实例变换待核实",
    "STALE_EVIDENCE": "尺寸证据与当前图纸或裁图版本不一致",
}


def identity(*values):
    return sha256(json.dumps(values, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _point(matrix, p):
    x, y = p[:2]
    return (matrix[0][0]*x + matrix[0][1]*y + matrix[0][2],
            matrix[1][0]*x + matrix[1][1]*y + matrix[1][2])


def _bbox(points):
    return [min(p[0] for p in points), min(p[1] for p in points),
            max(p[0] for p in points), max(p[1] for p in points)]


def _local(p, angle):
    cos, sin = math.cos(angle), math.sin(angle)
    return p[0]*cos + p[1]*sin, -p[0]*sin + p[1]*cos


def locate_subjects(mask, region_id):
    """Keep separate closed outer profiles and give each its own local frame."""
    import cv2
    import numpy as np

    height, width = mask.shape
    unit = min(width, height)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    outlines = []
    for contour in contours:
        if len(contour) < 4:
            continue
        x, y, w, h = cv2.boundingRect(contour)
        if (min(w, h) < max(8, unit*.035) or max(w, h) < unit*.15
                or min(x, y, width-x-w, height-y-h) < 2
                or (w >= width*.94 and h >= height*.94)
                or cv2.contourArea(contour) < max(unit*unit*.004, w*h*.20)):
            continue
        points = contour.reshape(-1, 2)
        approximation = cv2.approxPolyDP(contour, max(1.2, max(w,h)*.006), True).reshape(-1,2)
        edges = np.roll(approximation, -1, axis=0)-approximation
        directions = []
        for dx,dy in edges:
            length = math.hypot(dx,dy)
            if length >= max(w,h)*.08:
                theta = (math.atan2(dy,dx)+math.pi/4)%(math.pi/2)-math.pi/4
                directions.append((theta,length))
        # A diagonal chamfer must not rotate the coordinate frame of an
        # asymmetric profile when the long outline faces agree on its axes.
        step = math.radians(5)
        angle = max((theta for theta,_ in directions),
                    key=lambda theta: (sum(length for other,length in directions if abs(other-theta)<=step),
                                       -abs(theta)), default=0.0)
        if abs(angle) < math.radians(3):
            angle = 0.0
        local_box = list(map(float, _bbox([_local(p, angle) for p in points])))
        bbox = [x, y, x+w-1, y+h-1]
        outlines.append(dict(subject_id=identity(region_id, bbox, round(angle, 5)),
                             region_id=region_id, bbox=bbox, angle=angle,
                             local_bbox=local_box, context_bbox=list(bbox),
                             coordinate_space="CROP_PIXELS", method="CLOSED_OUTLINE"))
    return sorted(outlines, key=lambda subject: (subject["bbox"][1], subject["bbox"][0]))


def _recover_connected_hollow_subjects(mask, outlines, region_id):
    """Resolve a profile whose thin extension lines merged into the outer contour."""
    import cv2
    from modules.section_preview import _body

    h,w = mask.shape
    proposed = []
    body = _body(mask)
    if body:
        proposed.append(list(body))
    contours,hierarchy = cv2.findContours(mask,cv2.RETR_TREE,cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is not None:
        links = hierarchy[0]
        for index,contour in enumerate(contours):
            x,y,width,height = cv2.boundingRect(contour)
            if min(width,height)<max(12,min(w,h)*.055) or min(x,y,w-x-width,h-y-height)<3:
                continue
            depth, parent = 0, int(links[index][3])
            while parent>=0:
                depth += 1
                parent = int(links[parent][3])
            if depth%2 != 1:
                continue
            cavities = []
            # Scan attachment can make the cavities siblings of the
            # perimeter contour, even though their pixels lie inside it.
            parent = int(links[index][3])
            sibling = int(links[parent][2])
            while sibling>=0:
                cx,cy,cw,ch = cv2.boundingRect(contours[sibling])
                area = cv2.contourArea(contours[sibling])
                if (sibling!=index and x<=cx and y<=cy and cx+cw<=x+width and cy+ch<=y+height
                        and .065*width*height <= area <= .7*width*height and area>.55*cw*ch):
                    cavities.append(area)
                sibling = int(links[sibling][0])
            if len(cavities)>=2 and sum(cavities)>=.28*width*height:
                proposed.append([x-1,y-1,x+width,y+height])

    def area(box):
        return (box[2]-box[0])*(box[3]-box[1])

    def contains(outer,inner):
        return (outer[0]-2<=inner[0] and outer[1]-2<=inner[1]
                and outer[2]+2>=inner[2] and outer[3]+2>=inner[3])

    replacements = []
    for box in sorted(proposed,key=area,reverse=True):
        if any(contains(already,box) for already in replacements):
            continue
        if any(contains(subject["bbox"],box) and area(box)>.75*area(subject["bbox"])
               for subject in outlines):
            continue
        replacements.append(box)

    # Several disjoint cavity proposals in one joined ink component
    # cannot be promoted to separate physical profiles.
    compound = [subject["bbox"] for subject in outlines
                if sum(contains(subject["bbox"],box) for box in replacements)>1]
    for box in replacements:
        if any(contains(parent,box) for parent in compound):
            continue
        if any(contains(other,box) and not contains(box,other) for other in replacements):
            continue
        outlines = [subject for subject in outlines if not (
            contains(subject["bbox"],box) and area(box)<.75*area(subject["bbox"]))]
        outlines.append(dict(subject_id=identity(region_id,box,"nested"),region_id=region_id,bbox=box,
                             angle=0.,local_bbox=list(box),context_bbox=list(box),
                             coordinate_space="CROP_PIXELS",method="NESTED_CAVITY_OUTLINE"))
    return sorted(outlines,key=lambda subject:(subject["bbox"][1],subject["bbox"][0]))


def _segments(mask, tilted):
    lines = [((values[0], values[1]), (values[2], values[3])) for _, values in scan_lines(mask)]
    if tilted:
        import cv2
        import numpy as np

        unit = min(mask.shape)
        raw = cv2.HoughLinesP(mask, 1, math.pi/360, threshold=max(18, int(unit*.025)),
                             minLineLength=max(18, int(unit*.035)), maxLineGap=max(4, int(unit*.008)))
        lines += [((a, b), (c, d)) for a, b, c, d in np.asarray(raw).reshape(-1, 4)] if raw is not None else []
    return lines


def _line_axis(line):
    dx, dy = (abs(line[1][i]-line[0][i]) for i in (0, 1))
    ratio = .075
    if dx > 0 and dy <= max(2, dx*ratio):
        return 0
    if dy > 0 and dx <= max(2, dy*ratio):
        return 1
    return None


def _attachment(subject, line, measured, axis, size):
    """Require endpoints at both outer extrema and a separate nearby baseline."""
    cross = 1-axis
    box = subject["local_bbox"]
    low, high = box[axis], box[axis+2]
    low_cross, high_cross = box[cross], box[cross+2]
    span = high-low
    start, end = sorted(p[axis] for p in measured)
    if span <= 0:
        return None
    tolerance = max(3.0, min(span*.06, min(size)*.023))
    error = max(abs(start-low), abs(end-high))
    along = (line[0][cross]+line[1][cross])/2
    outside = max(low_cross-along, along-high_cross)
    if error > tolerance or not 2 < outside <= max(span*.8, min(size)*.22):
        return None
    if any(not low_cross-tolerance <= p[cross] <= high_cross+tolerance for p in measured):
        return None
    return round(max(0., 1-error/span), 3), along


def _extensions(segments, line, axis, subject, baseline, tolerance):
    cross = 1-axis
    box = subject["local_bbox"]
    edge = box[cross] if baseline < box[cross] else box[cross+2]
    needed = abs(baseline-edge)
    attached = []
    for endpoint in line:
        for segment in segments:
            if _line_axis(segment) != cross:
                continue
            center = (segment[0][axis]+segment[1][axis])/2
            near, far = sorted(p[cross] for p in segment)
            overlap = min(far, max(edge, baseline)) - max(near, min(edge, baseline))
            if abs(center-endpoint[axis]) <= tolerance and overlap >= .62*needed and near-tolerance <= edge <= far+tolerance:
                attached.append(center)
                break
    return attached


def _stroke_support(mask, first, second, angle):
    """Sample raster ink along an expected rail or extension, away from endpoints."""
    import numpy as np

    h,w = mask.shape
    points = np.linspace(first,second,35)[2:-2]
    angle = -angle
    cos,sin = math.cos(angle), math.sin(angle)
    x = np.clip(np.round(points[:,0]*cos + points[:,1]*sin).astype(int),0,w-1)
    y = np.clip(np.round(-points[:,0]*sin + points[:,1]*cos).astype(int),0,h-1)
    return float(np.count_nonzero(mask[y,x]))/len(x)


def _ocr_matches(item, subjects, segments_by_subject, size, stroke=None):
    l, t, r, b = item["bbox"]
    center = ((l+r)/2, (t+b)/2)
    matches = []
    for subject in subjects:
        angle = subject["angle"]
        segments = segments_by_subject[subject["subject_id"]]
        text_at = _local(center, angle)
        text_box = _bbox([_local(p, angle) for p in (item["polygon"] or [(l,t),(r,t),(r,b),(l,b)])])
        for line in segments:
            axis = _line_axis(line)
            if axis is None:
                continue
            cross = 1-axis
            baseline = (line[0][cross]+line[1][cross])/2
            edge = min((subject["local_bbox"][cross], subject["local_bbox"][cross+2]), key=lambda e: abs(baseline-e))
            # OCR has no definition points. An outside baseline and both extension lines
            # must independently connect its measured span to the outer profile.
            points = [(p[0], edge) if axis == 0 else (edge, p[1]) for p in line]
            geometry = _attachment(subject, line, points, axis, size)
            span = abs(line[1][axis]-line[0][axis])
            along = sorted(p[axis] for p in line)
            gap = abs(text_at[cross]-baseline)
            thickness = max(1., text_box[cross+2]-text_box[cross])
            if not along[0]-span*.13 <= text_at[axis] <= along[1]+span*.13:
                continue
            if not .30*thickness <= gap <= max(min(size)*.025, thickness*1.65):
                continue
            if (text_at[cross]-baseline)*(baseline-edge) < -thickness*abs(baseline-edge):
                continue
            if geometry and len(_extensions(segments,line,axis,subject,baseline,max(3.,min(size)*.020)))==2:
                matches.append((subject,axis,geometry[0],round(1/(1+gap/thickness),3)))
            elif stroke is not None and subject["method"] == "NESTED_CAVITY_OUTLINE":
                bounds = subject["local_bbox"]
                extrema = (bounds[axis],bounds[axis+2])
                coverage = min(along[1],extrema[1])-max(along[0],extrema[0])
                if coverage < .65*(extrema[1]-extrema[0]):
                    continue
                rail = [(p,baseline) if axis==0 else (baseline,p) for p in extrema]
                anchors = [(p,edge) if axis==0 else (edge,p) for p in extrema]
                geometry = _attachment(subject,rail,anchors,axis,size)
                if not geometry or _stroke_support(stroke,*rail,angle)<.85:
                    continue
                if any(_stroke_support(stroke,a,b,angle)<.75 for a,b in zip(rail,anchors)):
                    continue
                matches.append((subject,axis,.85,round(1/(1+gap/thickness),3)))
    return matches


def _scan_connected_profile(mask, box, tolerance):
    """Verify one ink component reaches all four extrema of an open outline."""
    import cv2

    x1,y1,x2,y2 = box
    # Close small raster breaks inside the dimension extents without adding exterior ink.
    crop = mask[y1:y2+1,x1:x2+1]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(3,3))
    material = cv2.morphologyEx(crop,cv2.MORPH_CLOSE,kernel)
    _, _, stats, _ = cv2.connectedComponentsWithStats(material,connectivity=8)
    width,height = x2-x1+1,y2-y1+1
    for x,y,w,h,area in stats[1:]:
        if (x<=tolerance and y<=tolerance
                and x+w>=width-tolerance and y+h>=height-tolerance
                and area>=max(width,height)*2.5):
            return True
    return False


def _join_scan_rails(mask, tolerance):
    segments = scan_lines(mask)
    # Preserve broken long spans when the Hough detector produces several
    # overlapping views of a slightly skewed baseline.
    if len(segments)>350:
        return segments
    joined = list(segments)
    for index,(kind,first) in enumerate(segments):
        axis, cross = (0,1) if kind=="width_mm" else (1,0)
        left,right = sorted((first[:2],first[2:]),key=lambda point:point[axis])
        a,b = left[axis],right[axis]
        if b-a<2*tolerance:
            continue
        slope = (right[cross]-left[cross])/(b-a)
        for other_kind,second in segments[index+1:]:
            if kind != other_kind:
                continue
            p,q = sorted((second[:2],second[2:]),key=lambda point:point[axis])
            lo,hi = p[axis],q[axis]
            overlap = min(b,hi)-max(a,lo)
            if overlap<tolerance or hi-lo<2*tolerance:
                continue
            other_slope = (q[cross]-p[cross])/(hi-lo)
            middle = (max(a,lo)+min(b,hi))/2
            if abs(slope-other_slope)>.017 or abs(
                    left[cross]+slope*(middle-a)-p[cross]-other_slope*(middle-lo))>max(2,tolerance*.4):
                continue
            combined = min(left,p,key=lambda point:point[axis])+max(right,q,key=lambda point:point[axis])
            if combined not in (first,second):
                joined.append((kind,combined))
    return list(dict.fromkeys(joined))


def _scan_outline_pair(mask, labels, region_id):
    """Recover overall extents from dimension rails and independent profile ink."""
    import cv2

    height, width = mask.shape
    unit = min(width, height)
    tolerance = max(3, round(unit*.018))
    ink = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5,5)))
    lines = [[], []]
    trusted_labels = []
    for label in labels:
        if label.get("rejection_reason") == "CANDIDATE_CONFLICT" and label["confidence"] >= .95:
            # A partial tolerance or a low-confidence inverted read must not
            # defeat an otherwise reliable complete label at the same point.
            rivals = [other for other in labels if other["value"]!=label["value"]
                      and _same_label(other["bbox"],label["bbox"])
                      and other["confidence"]>=.78 and other.get("rejection_reason")!="PARTIAL_LABEL"]
            if not rivals:
                trusted_labels.append(label)
        elif not label.get("rejection_reason") and label["confidence"]>=.78:
            trusted_labels.append(label)
    for kind, segment in _join_scan_rails(mask,tolerance):
        axis = int(kind == "height_mm")
        cross = 1-axis
        start, end = sorted((segment[:2],segment[2:]), key=lambda point: point[axis])
        span = end[axis]-start[axis]
        if span < max(20,unit*.10):
            continue
        slope = (end[cross]-start[cross])/span
        baseline = (start[cross]+end[cross])/2

        def extend(point, direction):
            at = round(point[axis])
            last = at
            while 0 <= at < mask.shape[cross] and abs(at-last) <= tolerance:
                other = round(point[cross]+slope*(at-point[axis]))
                x,y = (at,other) if axis==0 else (other,at)
                if 0<=x<width and 0<=y<height and ink[y,x]:
                    last = at
                at += direction
            return last

        low, high = extend(start,-1),extend(end,1)
        for label in trusted_labels:
            box = label["bbox"]
            center = [(box[i]+box[i+2])/2 for i in (0,1)]
            thickness = max(1,box[cross+2]-box[cross])
            gap = abs(center[cross]-baseline)
            if (box[axis+2]-box[axis] < thickness*.95 or not low <= center[axis] <= high
                    or not 2 < gap <= max(14,thickness*1.15)):
                continue
            lines[axis].append((low,high,baseline,label,gap))
    if len(lines[0])*len(lines[1]) > 16000:
        return None
    contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    cavities = [cv2.boundingRect(c) for c in contours if cv2.contourArea(c) >= unit*unit*.009]
    options = []
    for x1,x2,y,w_label,dx in lines[0]:
        for y1,y2,x,h_label,dy in lines[1]:
            if w_label is h_label or min(x2-x1,y2-y1)<unit*.10:
                continue
            if not (2<x1<x2<width-2 and 2<y1<y2<height-2):
                continue
            if not (y < y1-tolerance or y > y2+tolerance) or not (x < x1-tolerance or x > x2+tolerance):
                continue
            w_unit = _parsed(w_label["text"]) or _parsed(_normalize_dimension_text(w_label["text"]))
            h_unit = _parsed(h_label["text"]) or _parsed(_normalize_dimension_text(h_label["text"]))
            nominal_w = w_label["value"]*_factor((w_unit[1] if w_unit else None) or 4)
            nominal_h = h_label["value"]*_factor((h_unit[1] if h_unit else None) or 4)
            ratio = ((x2-x1)/(y2-y1))/(nominal_w/nominal_h)
            if not .84 <= ratio <= 1.19:
                continue
            has_cavity = any(x1+3<u<u+w<x2-2 and y1+3<v<v+h<y2-2 for u,v,w,h in cavities)
            corners = [(x1,y1),(x2,y1),(x2,y2),(x1,y2)]
            def band_support(a,b,perpendicular):
                scores = []
                for offset in range(-tolerance,tolerance+1):
                    delta = (0,offset) if perpendicular==1 else (offset,0)
                    scores.append(_stroke_support(ink,(a[0]+delta[0],a[1]+delta[1]),
                                                  (b[0]+delta[0],b[1]+delta[1]),0))
                return max(scores)

            edges = [band_support(a,b,1-i%2) for i,(a,b) in enumerate(zip(corners,corners[1:]+corners[:1]))]
            rectangular = has_cavity and min(edges)>=.68 and sum(edges)>=3.05
            if not rectangular and (max(edges)<.55 or not _scan_connected_profile(mask,(x1,y1,x2,y2),tolerance)):
                continue
            y_edge = y1 if y<y1 else y2
            x_edge = x1 if x<x1 else x2
            extensions = [((i,y),(i,y_edge)) for i in (x1,x2)]+[((x,j),(x_edge,j)) for j in (y1,y2)]
            if min(band_support(a,b,int(i>=2)) for i,(a,b) in enumerate(extensions))<.55:
                continue
            options.append(([x1,y1,x2,y2],w_label,h_label,sum(edges),dx+dy,rectangular))
    if not options:
        return None
    def contains_larger(candidate, other):
        a,b = candidate[0],other[0]
        contains = (a[0]-tolerance<=b[0] and a[1]-tolerance<=b[1]
                    and a[2]+tolerance>=b[2] and a[3]+tolerance>=b[3])
        area = lambda box:(box[2]-box[0])*(box[3]-box[1])
        return contains and area(a)>1.18*area(b)

    # Only suppress a local rectangle when another verified outline spatially
    # contains it. Disjoint or competing outlines stay ambiguous.
    larger_first = sorted(options,key=lambda item: -(item[0][2]-item[0][0])*(item[0][3]-item[0][1]))
    options = []
    for candidate in larger_first:
        if not any(contains_larger(other,candidate) for other in options):
            options.append(candidate)
    options.sort(key=lambda item:(-item[3],item[4]))
    box,wide,tall,_,_,rectangular = options[0]
    # A closed pocket can look rectangular inside a larger, open profile.
    # A longer labelled envelope on both axes invalidates that local pair;
    # its numerical values do not become an automatic recommendation.
    wider = any(lo<=box[0]+tolerance and hi>=box[2]-tolerance and hi-lo>(box[2]-box[0])*1.20
                and (baseline<box[1]-tolerance or baseline>box[3]+tolerance)
                for lo,hi,baseline,_,_ in lines[0])
    taller = any(lo<=box[1]+tolerance and hi>=box[3]-tolerance and hi-lo>(box[3]-box[1])*1.20
                 and (baseline<box[0]-tolerance or baseline>box[2]+tolerance)
                 for lo,hi,baseline,_,_ in lines[1])
    if (wider and taller) or (not rectangular and (wider or taller)):
        return None
    for alternative,other_w,other_h,*_ in options[1:]:
        if (max(abs(a-b) for a,b in zip(box,alternative))>2*tolerance
                or (wide["value"],tall["value"]) != (other_w["value"],other_h["value"])):
            return None
    subject = dict(subject_id=identity(region_id,box,"pdf"),region_id=region_id,bbox=box,
                   angle=0.,local_bbox=list(box),context_bbox=list(box),coordinate_space="CROP_PIXELS",
                   method="PDF_VERIFIED_RAILS")
    return subject, wide, tall


def _native_matches(record, subjects, matrix, size):
    geometry = record["geometry"]
    points = geometry.get("layout_points", {})
    direction = geometry.get("layout_direction")
    if not matrix or not direction or not all(k in points for k in ("defpoint", "defpoint2", "defpoint3")):
        return [], None
    a, b, base = [_point(matrix, points[k]) for k in ("defpoint2", "defpoint3", "defpoint")]
    dx = matrix[0][0]*direction[0]+matrix[0][1]*direction[1]
    dy = matrix[1][0]*direction[0]+matrix[1][1]*direction[1]
    at = _point(matrix, points["text_midpoint"]) if "text_midpoint" in points else base
    matches = []
    for subject in subjects:
        angle = subject["angle"]
        local_direction = _local((dx, dy), angle)
        magnitude = math.hypot(*local_direction)
        if magnitude <= 1e-12 or min(abs(v) for v in local_direction) > magnitude*.075:
            continue
        axis = 0 if abs(local_direction[0]) > abs(local_direction[1]) else 1
        p, q, align = (_local(point, angle) for point in (a, b, base))
        cross = align[1-axis]
        line = [(point[0], cross) if axis == 0 else (cross, point[1]) for point in (p,q)]
        measure = _attachment(subject, line, [p,q], axis, size)
        if measure:
            matches.append((subject, axis, measure[0], 1.0))
    return matches, at


def _candidate(region_id, source, value, text, refs, *, raw=None, bbox=None, polygon=None, rotation=None,
               confidence=None, failure=None, matches=(), measurement=None):
    groups = {(subject["subject_id"], axis) for subject, axis, _, _ in matches}
    match = max(matches, key=lambda p: (p[2],p[3])) if len(groups) == 1 else None
    if not failure and not match and source != "MANUAL":
        failure = "AMBIGUOUS_SUBJECT" if groups else "LOCAL_OR_UNBOUND"
    subject, direction, coverage, placement = match or (None, None, 0., 0.)
    return dict(candidate_id=identity(region_id, source, refs, value), region_id=region_id,
                subject_id=subject["subject_id"] if subject else None, evidence_refs=list(refs),
                source_type=source, value_raw=raw if raw is not None else value, value_mm=value, text=text,
                bbox=bbox, polygon=polygon, rotation=rotation, axis=AXES[direction] if direction is not None else None,
                confidence=confidence, qualification_status="REJECTED" if failure else "QUALIFIED",
                rejection_reason=failure, measurement=measurement,
                score=[0, int(source.startswith("CAD_")), coverage, placement, round(confidence or 0, 3)])


def manual_candidate(region_id, subject_id, axis, value):
    if axis not in AXES or not math.isfinite(value) or value <= 0:
        raise ValueError("invalid dimension")
    item = _candidate(region_id, "MANUAL", value, str(value), [identity(region_id, subject_id, axis, value)])
    item.update(subject_id=subject_id, axis=axis, manual_confirmed=True)
    return item


def _fusion(candidates, size):
    """Fuse measurements only when they bind to the same local annotation."""
    native = [item for item in candidates if item["source_type"].startswith("CAD_") and item["bbox"]]
    pruned = set()
    for ocr in (item for item in candidates if item["source_type"] == "OCR" and item["bbox"]):
        if ocr["subject_id"] is None:
            continue
        l,t,r,b = ocr["bbox"]
        distance = max(min(size)*.012, min(r-l,b-t)*.75)
        hits = [cad for cad in native if cad["subject_id"] == ocr["subject_id"] and cad["axis"] == ocr["axis"]
                and l-distance <= cad["bbox"][0] <= r+distance and t-distance <= cad["bbox"][1] <= b+distance]
        if len(hits) != 1:
            continue
        cad = hits[0]
        if cad["value_mm"] is None:
            continue
        if math.isclose(ocr["value_mm"], cad["value_mm"], abs_tol=.0001, rel_tol=1e-6):
            cad["evidence_refs"] = list(dict.fromkeys(cad["evidence_refs"] + ocr["evidence_refs"]))
            if cad["qualification_status"] == "QUALIFIED":
                cad["score"][0] = 1
            pruned.add(ocr["candidate_id"])
        else:
            for item in (cad, ocr):
                item.update(qualification_status="REJECTED", rejection_reason="CANDIDATE_CONFLICT")
    return [item for item in candidates if item["candidate_id"] not in pruned]


def build_pair(width, height, competitors=()):
    """Construct a pair only after enforcing both identity and eligibility."""
    region = width["region_id"]
    subject = width["subject_id"]
    if region != height["region_id"]:
        return None, "CROSS_REGION_PAIR"
    if not subject or subject != height["subject_id"]:
        return None, "CROSS_SUBJECT_PAIR"
    if ((width["axis"],height["axis"]) != AXES
            or any(item["qualification_status"] != "QUALIFIED" for item in (width,height))):
        return None, "INSUFFICIENT_EVIDENCE"
    ids = [width["candidate_id"],height["candidate_id"]]
    scores = sorted([width["score"],height["score"]])
    return dict(pair_id=identity(region,subject,ids),region_id=region,subject_id=subject,
                width_candidate_id=ids[0],height_candidate_id=ids[1],width_mm=width["value_mm"],
                height_mm=height["value_mm"],width_score=width["score"],height_score=height["score"],
                pair_score=scores,confidence_level="待人工核对", conflict_status="NONE", failure_reason=None,
                evidence_refs=list(dict.fromkeys(width["evidence_refs"]+height["evidence_refs"])),
                competing_candidates=list(competitors), manual_confirmed=False),None


def _rank(candidates, subjects):
    pairs = []
    conflict = any(item["rejection_reason"] == "CANDIDATE_CONFLICT" and item["subject_id"] for item in candidates)
    for subject in subjects:
        options = [[item for item in candidates if item["subject_id"] == subject["subject_id"]
                    and item["axis"] == axis and item["qualification_status"] == "QUALIFIED"] for axis in AXES]
        for entries in options:
            entries.sort(key=lambda item: item["score"], reverse=True)
        if not all(options):
            continue
        subject_conflict = any(item["subject_id"] == subject["subject_id"]
                               and item["rejection_reason"] == "CANDIDATE_CONFLICT" for item in candidates)
        # A change in value with equally authoritative evidence stays a competition,
        # even when a few raster pixels would have broken the ranking tie.
        competing = [item["candidate_id"] for entries in options for item in entries[1:]
                     if not math.isclose(item["value_mm"], entries[0]["value_mm"], abs_tol=1e-4)
                     and item["score"][:2] == entries[0]["score"][:2]]
        if competing or subject_conflict:
            conflict = True
            continue
        width,height = (group[0] for group in options)
        if subject["method"] == "NESTED_CAVITY_OUTLINE" and width["source_type"] == height["source_type"] == "OCR":
            l,t,r,b = subject["local_bbox"]
            ratio = ((r-l)/(b-t))/(width["value_mm"]/height["value_mm"])
            if not .78 <= ratio <= 1.28:
                conflict = True
                continue
        pair, _ = build_pair(width,height,
                             [item["candidate_id"] for entries in options for item in entries[1:]])
        if pair:
            pairs.append(pair)
    return pairs, conflict


def _diameter_glyph(image):
    """A slash through the initial oval separates its two enclosed strokes."""
    import cv2
    import numpy as np

    grey = np.asarray(image.convert("L"))
    for threshold in (175,200):
        ink = (grey<threshold).astype("uint8")*255
        contours, tree = cv2.findContours(ink,cv2.RETR_CCOMP,cv2.CHAIN_APPROX_SIMPLE)
        if tree is None:
            continue
        glyphs = []
        for i,contour in enumerate(contours):
            x,y,w,h = cv2.boundingRect(contour)
            if tree[0][i][3]<0 and 4<=w<=image.width*.23 and 6<=h<=image.height*.42:
                glyphs.append((x,y,w,h,i))
        if not glyphs:
            continue
        x,y,w,h,i = min(glyphs)
        if x>image.width*.28 or not .55<=w/h<=1.35 or not .22*image.height<=y<=.64*image.height:
            continue
        holes = []
        child = int(tree[0][i][2])
        while child>=0:
            if cv2.contourArea(contours[child])>=w*h*.06:
                bx,by,bw,bh=cv2.boundingRect(contours[child])
                holes.append((bx+bw/2,by+bh/2))
            child = int(tree[0][child][0])
        if len(holes)==2 and abs(holes[0][0]-holes[1][0])>=w*.14:
            return True
    return False


def _scan_radial_candidates(image, engine, mask, result):
    """Resolve a complete outer circle, including angled dimension lettering."""
    import re

    from modules.pdf_section_geometry import round_scan_profile

    prefix = r"^[Φφ⌀∅ØøRr]"
    observations = result["ocr_evidence"]
    region_id = result["region_id"]
    labels = []
    for item in list(observations):
        text = _normalize_dimension_text(item["text"])
        if item["confidence"] >= .78 and re.match(prefix,text):
            labels.append(dict(item,text=text,trusted=True))
    if not labels:
        # OCR may mistake an angled diameter sign for a digit. Read the same
        # pixels upright and require an explicit sign in the new observation.
        patches = []
        for item in sorted(observations,key=lambda item:-item["confidence"]):
            angle = ((item.get("rotation") or 0)+90)%180-90
            box = item["bbox"]
            if (item["confidence"]<.78 or not 8<=abs(angle)<=52 or not
                    re.match(r"^[0OβΦφ⌀∅ØøRr][0-9].*(?:[+±])",item["text"])):
                continue
            if any(_same_label(box,previous) for previous in patches):
                continue
            patches.append(box)
            l,t,r,b = map(round,box)
            label_image = image.crop((max(0,l-5),max(0,t-5),min(image.width,r+5),min(image.height,b+5)))
            upright = label_image.rotate(angle,expand=True,fillcolor="white")
            for line in engine.recognize_image(upright,rotation=0,use_angle_cls=False):
                text = _normalize_dimension_text(line.text)
                if line.confidence>=.78 and re.match(prefix,text):
                    observed = dict(item,text=line.text,confidence=line.confidence,
                                    evidence_id=identity(item["evidence_id"],"deskew",line.text),
                                    preprocess_version=item["preprocess_version"]+"+radial-deskew")
                    observations.append(observed)
                    labels.append(dict(observed,text=text,trusted=True))
            if not labels:
                first = re.match(r"^[0Oβ]([0-9]+(?:[.][0-9]+)?)[+±]",_normalize_dimension_text(item["text"]))
                corroboration = next((other for other in observations
                    if other is not item and other["rotation_pass"]!=item["rotation_pass"]
                    and other["confidence"]>=.80 and _same_label(box,other["bbox"])
                    and (match:=re.match(r"^[0Oβ]([0-9]+(?:[.][0-9]+)?)[+±]",
                                           _normalize_dimension_text(other["text"])))
                    and first and match[1]==first[1] and other["text"][0]!=item["text"][0]),None)
                if corroboration and _diameter_glyph(upright):
                    labels.append(dict(item,text="Ø"+first[1],trusted=True,
                                       diameter_glyph_verified=True,
                                       corroboration_id=corroboration["evidence_id"]))
            if len(patches)>=3:
                break
    recovered = round_scan_profile(mask,labels,cropped=True)
    if not recovered or not recovered[2]:
        return None
    box,context,values,_ = recovered
    selected = values[AXES[0]]
    label = next(item for item in labels if item["bbox"]==selected["bbox"] and item["text"]==selected["text"])
    subject = dict(region_id=region_id,subject_id=identity(region_id,box,"circle"),bbox=box,
                   context_bbox=context,local_bbox=list(box),angle=0.,
                   coordinate_space="CROP_PIXELS",method="PDF_OUTER_CIRCLE")
    items = []
    for index,axis in enumerate(AXES):
        refs = [label["evidence_id"]]
        if label.get("corroboration_id"):
            refs.append(label["corroboration_id"])
        raw = selected["value_mm"]/2 if selected["measurement_kind"]=="radius_times_two" else selected["value_mm"]
        candidate = _candidate(region_id,"OCR",selected["value_mm"],label["text"],refs,
                               raw=raw,bbox=label["bbox"],polygon=label["polygon"],rotation=label["rotation"],
                               confidence=label["confidence"],matches=[(subject,index,.9,1.)])
        candidate.update(candidate_id=identity(candidate["candidate_id"],axis),
                         measurement_kind=selected["measurement_kind"],unit_source="DEFAULT_MM")
        items.append(candidate)
    return subject,items


def analyze_section(image, engine, region, *, native=(), image_sha256=None, source_format=None):
    region_id = (region or {}).get("region_id")
    native = list(native)
    result = dict(schema=SCHEMA, algorithm=ALGORITHM, region_id=region_id, image_sha256=image_sha256,
                  subjects=[], candidates=[], pairs=[], default_pair_id=None, ocr_evidence=[],
                  native_evidence=native, failure_reason=None)
    if not region_id:
        return dict(result, failure_reason="NO_REGION")
    if image is None or min(image.size) < 8:
        return dict(result, failure_reason="IMAGE_UNREADABLE")
    if region.get("crop_sha256") and region["crop_sha256"] != image_sha256:
        return dict(result, failure_reason="STALE_EVIDENCE")
    mask = profile_mask(image)
    subjects = locate_subjects(mask, region_id)
    result["subjects"] = subjects
    segments = _segments(mask, any(s["angle"] for s in subjects)) if subjects else []
    local_segments = {s["subject_id"]: [tuple(_local(p,s["angle"]) for p in line) for line in segments]
                      for s in subjects}
    try:
        ocr = recognize_candidates(image, engine, evidence=result["ocr_evidence"], image_sha256=image_sha256)
    except (RuntimeError, OSError, ImportError):
        result["ocr_failure_reason"] = "OCR_UNAVAILABLE"
        ocr = []
    for observation in result["ocr_evidence"]:
        observation["region_id"] = region_id
    candidates = _collect_candidates(image, region, native, subjects, local_segments, ocr)
    pairs, _ = _rank(candidates, subjects)
    if ocr and not pairs:
        recovered = _recover_connected_hollow_subjects(mask, subjects, region_id)
        if recovered != subjects:
            subjects = recovered
            result["subjects"] = subjects
            segments = _segments(mask, any(s["angle"] for s in subjects)) if subjects else []
            local_segments = {s["subject_id"]:[tuple(_local(p,s["angle"]) for p in line)
                                                 for line in segments] for s in subjects}
            import cv2
            size = max(5, int(min(image.size)*.013)//2*2+1)
            stroke = cv2.dilate(mask,cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(size,size)))
            candidates = _collect_candidates(image,region,native,subjects,local_segments,ocr,stroke=stroke)

    if source_format == "pdf" and not native and ocr and len(subjects) <= 1 and not _rank(candidates,subjects)[0]:
        recovered_pair = _scan_outline_pair(mask,ocr,region_id)
        if recovered_pair:
            subject, wide, tall = recovered_pair
            subjects = [subject]
            result["subjects"] = subjects
            for item in candidates:
                for label,axis in ((wide,AXES[0]),(tall,AXES[1])):
                    if item["evidence_refs"] == label["evidence_refs"]:
                        item.update(subject_id=subject["subject_id"],axis=axis,
                                    qualification_status="QUALIFIED",rejection_reason=None)
                        item["score"][2] = .85
                if item["subject_id"] != subject["subject_id"]:
                    item.update(subject_id=None,axis=None,qualification_status="REJECTED",
                                rejection_reason=item["rejection_reason"] or "LOCAL_OR_UNBOUND")
    if source_format == "pdf" and not native and len(subjects)<=1 and not _rank(candidates,subjects)[0]:
        try:
            circular = _scan_radial_candidates(image,engine,mask,result)
        except (RuntimeError,OSError,ImportError):
            result["ocr_failure_reason"] = "OCR_UNAVAILABLE"
            circular = None
        if circular:
            subject, radial = circular
            subjects = [subject]
            result["subjects"] = subjects
            for item in candidates:
                item.update(subject_id=None,axis=None,qualification_status="REJECTED",
                            rejection_reason=item["rejection_reason"] or "LOCAL_OR_UNBOUND")
            candidates.extend(radial)
    candidates = _fusion(candidates, image.size)
    for subject in subjects:
        boxes = [item["bbox"] for item in candidates if item["subject_id"] == subject["subject_id"] and item["bbox"]]
        if boxes:
            subject["context_bbox"] = _bbox([(box[i],box[i+1]) for box in [subject["bbox"],*boxes] for i in (0,2)])
    pairs, conflict = _rank(candidates, subjects)
    result.update(candidates=candidates,pairs=pairs)
    if len(subjects) == 1 and pairs and not conflict:
        result["default_pair_id"] = pairs[0]["pair_id"]
    if conflict:
        result["failure_reason"] = "CANDIDATE_CONFLICT"
    elif len(subjects) > 1:
        result["failure_reason"] = "AMBIGUOUS_SUBJECT"
    elif not mask.any():
        result["failure_reason"] = "IMAGE_UNREADABLE"
    elif not candidates:
        result["failure_reason"] = "NO_CANDIDATE"
    elif not pairs:
        reasons = {item["rejection_reason"] for item in candidates}
        result["failure_reason"] = next((reason for reason in ("UNIT_UNRESOLVED","TOLERANCE_UNRESOLVED")
                                         if reason in reasons), "INSUFFICIENT_EVIDENCE")
    return result


def _collect_candidates(image, region, native, subjects, local_segments, ocr, *, stroke=None):
    region_id = region["region_id"]
    candidates = []
    for item in ocr:
        matches = _ocr_matches(item, subjects, local_segments, image.size, stroke)
        parsed = _parsed(item["text"]) or _parsed(_normalize_dimension_text(item["text"]))
        unit = (parsed[1] if parsed else None) or 4
        raw = item["value"]
        candidate = _candidate(region_id,"OCR",raw*_factor(unit),item["text"],item["evidence_refs"],
                               raw=raw,bbox=list(item["bbox"]),polygon=item["polygon"],
                               rotation=item["rotation"],confidence=item["confidence"],
                               matches=matches,failure=item.get("rejection_reason"))
        candidate["unit_source"] = "EXPLICIT_TEXT_UNIT" if parsed and parsed[1] else "DEFAULT_MM"
        candidates.append(candidate)
    matrix = region.get("cad_to_crop")
    for record in native:
        if record.get("dimtype") not in (0,1):
            continue
        norm = normalize_dimension(record)
        match, at = _native_matches(record, subjects, matrix, image.size)
        # On a verified outline, an observed, unitless saved display that
        # independently agrees with the native measurement supports default
        # millimetres even when the exporter omitted the effective DIMLFAC.
        shown = norm["display_raw"]
        measured = norm["geometry_measurement_mm"]
        if (match and norm["failure_reason"] == "UNIT_UNRESOLVED"
                and record["units"].get("raw") in (None,0,4)
                and record["text"].get("display_status") == "OBSERVED_SAVED_BLOCK"
                and shown is not None and measured is not None
                and math.isclose(shown, measured, rel_tol=2e-5, abs_tol=1e-4)):
            norm = normalize_dimension(record, verified_display_unit=4)
            norm["unit_evidence"] = "SAVED_DISPLAY_MATCHES_NATIVE_MEASUREMENT"
        if at is not None and not (-2 <= at[0] <= image.width+2 and -2 <= at[1] <= image.height+2):
            continue
        if at is None and not match:
            continue
        kind = record["text"]["override_kind"]
        origin = "CAD_DISPLAY" if kind == "EXPLICIT" else "CAD_DEFAULT_DISPLAY"
        text = norm.get("saved_observed_text") or norm.get("reconstructed_text") or norm.get("original_override")
        reasons = norm.get("failure_reason")
        if record.get("instance_issues"):
            reasons = "BLOCK_INSTANCE_UNRESOLVED"
        label = [at[0], at[1], at[0], at[1]] if at is not None else None
        candidate = _candidate(region_id,origin,norm["display_mm"],_dimension_text(text),
                               [record["evidence_id"]],raw=norm["display_raw"],matches=match,
                               bbox=label,failure=reasons,measurement=norm["measurement_computed"])
        candidate["standardized"] = norm
        candidates.append(candidate)
    return candidates


def read_native_dimensions(row, region, cad_config, sandbox_dir, guard):
    """Read matching source evidence off the UI thread without opening the original DWG in CAD."""
    from pathlib import Path

    import ezdxf
    from core.hashing import sha256_file
    from modules.profile_dimensions import _collect_dimension_evidence
    from modules.section_dxf_cache import can_reuse_native_document, read_native_dwg

    if row.get("file_format") not in ("dxf", "dwg"):
        return [], None
    if not region.get("cad_to_crop"):
        return [], "INSUFFICIENT_EVIDENCE"
    expected = row.get("source_sha256")
    if not expected or region.get("source_sha256") != expected:
        return [], "STALE_EVIDENCE"
    src = Path(row.get("source_file_path") or "")
    if src.suffix.lower() not in (".dxf", ".dwg"):
        return [], "SOURCE_PARSE_FAILED"

    def collect(dxf, digest, provenance=None):
        doc = ezdxf.readfile(dxf)
        location = str(row.get("layout_or_page") or "Model")
        if location.upper() == "MODEL" or location.startswith("ModelSpace"):
            layout = "Model"
        else:
            layouts = [entry.name for entry in doc.layouts if location == f"Layout:{entry.name}"
                       or location.startswith(f"Layout:{entry.name}#")]
            if len(layouts) != 1:
                return ([], "SOURCE_PARSE_FAILED"), False
            layout = layouts[0]
        envelope = _collect_dimension_evidence(doc, layout, digest, provenance)
        if sha256_file(dxf) != digest:
            return ([], "STALE_EVIDENCE"), False
        records = [dict(record, provenance=envelope["source"]) for record in envelope["dimensions"]]
        return (records, None), bool(provenance and can_reuse_native_document(doc))

    try:
        if sha256_file(src) != expected:
            return [], "STALE_EVIDENCE"
        if src.suffix.lower() == ".dxf":
            return collect(src, expected)[0]

        from modules.autocad_bridge import AcCoreConsoleRunner

        runner = AcCoreConsoleRunner(cad_config)
        if not runner.is_available():
            return [], "SOURCE_PARSE_FAILED"
        root = Path(sandbox_dir).resolve()
        guard.assert_writable(root, operation="section_dimension_export")
        return read_native_dwg(
            src, expected, runner, root, guard,
            lambda dxf, provenance: collect(dxf, provenance["dxf_sha256"], provenance),
        )
    except (OSError, RuntimeError, KeyError, ValueError, ezdxf.DXFError):
        return [], "SOURCE_PARSE_FAILED"

