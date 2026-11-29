"""用当前子图的尺寸端点校验主体区域，不跨子图猜测尺寸。"""
import math


def confirmed_title_grid(grid):
    """A proportional guess or a numeric grid alone is not a confirmed title block."""
    return bool(isinstance(grid, dict) and grid.get('grid_found') and grid.get('grid_bbox')
                and any(grid.get(key) for key in ('has_code_label', 'has_material_label', 'has_title_or_part')))


def supporting_axes(region, dimensions, minimum_span_ratio=0.8):
    """Support comes from dimension extension origins on this geometry, not text location."""
    width, height = region[2]-region[0], region[3]-region[1]
    tolerance = max(width, height, 1.)*1e-5
    axes = set()
    for dim in dimensions:
        kind = int(dim.dxf.dimtype)&7
        if kind not in (0, 1):
            continue
        p1, p2 = dim.dxf.get('defpoint2'), dim.dxf.get('defpoint3')
        if p1 is None or p2 is None or not all(
                region[0]-tolerance <= p.x <= region[2]+tolerance
                and region[1]-tolerance <= p.y <= region[3]+tolerance for p in (p1, p2)):
            continue
        angle = (float(dim.dxf.get('angle', 0)) if kind == 0 else
                 math.degrees(math.atan2(p2.y-p1.y, p2.x-p1.x))) % 180
        if min(angle, 180-angle) < 1e-4 and abs(p2.x-p1.x) > 0 and abs(p2.x-p1.x) >= width*minimum_span_ratio:
            axes.add('width')
        elif abs(angle-90) < 1e-4 and abs(p2.y-p1.y) > 0 and abs(p2.y-p1.y) >= height*minimum_span_ratio:
            axes.add('height')
    return axes


def select_subjects(regions, dimensions, *, filled_profiles=(), radial_profiles=(), closed_profiles=()):
    regions=[list(box) for box in dict.fromkeys(tuple(box) for box in regions)]
    # HATCH and LINE/ARC extents can describe the same subject with last-bit
    # differences. Merge equivalent bounds before containment ranking, so they
    # cannot discard each other. Tolerance is based on subject size, not location.
    unique=[]
    for region in regions:
        for index,existing in enumerate(unique):
            tolerance=max(region[2]-region[0],region[3]-region[1],
                          existing[2]-existing[0],existing[3]-existing[1],1.0)*1e-5
            if all(abs(left-right)<=tolerance for left,right in zip(region,existing)):
                unique[index]=[min(region[0],existing[0]),min(region[1],existing[1]),
                               max(region[2],existing[2]),max(region[3],existing[3])]
                break
        else:unique.append(region)
    regions=unique
    def contains(outer,inner):
        tolerance=max(outer[2]-outer[0],outer[3]-outer[1],1.0)*1e-5
        return all(outer[0]-tolerance<=x<=outer[2]+tolerance and outer[1]-tolerance<=y<=outer[3]+tolerance
                   for x,y in ((inner[0],inner[1]),(inner[2],inner[3])))
    supported=[]
    for region in regions:
        width=region[2]-region[0];height=region[3]-region[1]
        if width<=0 or height<=0:continue
        if any(contains(region, radial) and contains(radial, region) for radial in radial_profiles):
            supported.append((region, (2, 2)))
            continue
        # 先保留跨越主体的标注优先级，避免中心线圆等大包络冒充主体。
        # 同等级时再比较归属方向：完整外轮廓能同时容纳外宽和内孔高度，
        # 不能仅因内孔高度不足外包络的 80% 就丢掉完整主体。
        supported.append((region,(len(supporting_axes(region, dimensions)),
                                 len(supporting_axes(region, dimensions, minimum_span_ratio=0.0)))))
    # Native dimensions reaching both extrema distinguish an enclosing profile
    # from its own dimensioned cells, even in an unhatched drawing.
    envelopes = [
        box for box, _ in supported
        if any(contains(box, closed) and contains(closed, box) for closed in closed_profiles)
        and supporting_axes(box, dimensions, minimum_span_ratio=0.98) == {'width', 'height'}
    ]
    supported = [
        (box, score) for box, score in supported
        if not any(contains(outer, box) and not contains(box, outer) for outer in envelopes)
    ]
    best=max((score for _,score in supported),default=(0,0))
    if best[0] or best[1]:
        measured=[box for box,score in supported if score==best]
        # A hatch with internal loops represents material around those holes.
        # Only prefer its envelope when native dimensions span both outer axes.
        filled = [
            box for box in measured
            if any(contains(box, fill) and contains(fill, box) for fill in filled_profiles)
            and supporting_axes(box, dimensions, minimum_span_ratio=0.98) == {'width', 'height'}
        ]
        measured = [
            box for box in measured
            if not any(contains(outer, box) and not contains(box, outer) for outer in filled)
        ]
        return [box for box in measured if not any(other!=box and contains(box,other)
                and not contains(other,box) for other in measured)]
    # 若子图仅含径向标注（Φ/R）或延长至中心线的局部线性标注（如截断圆件 HN-DT2205-07），
    # 用标注锚点归属区分真主体与无标注的标题栏/符号装饰；仅选最外层唯一归属体。
    def _anchored_dim_count(region):
        tol = max(region[2] - region[0], region[3] - region[1], 1.0) * 1e-5
        def _pt_in(pt):
            return (pt is not None
                    and region[0] - tol <= pt.x <= region[2] + tol
                    and region[1] - tol <= pt.y <= region[3] + tol)
        hits = 0
        for dim in dimensions:
            kind = int(dim.dxf.dimtype) & 7
            if kind in (0, 1):
                if _pt_in(dim.dxf.get('defpoint2')) or _pt_in(dim.dxf.get('defpoint3')):
                    hits += 1
            elif kind in (3, 4):
                p1, p4 = dim.dxf.get('defpoint'), dim.dxf.get('defpoint4')
                if _pt_in(p4) or (p1 is not None and p4 is not None and _pt_in((p1 + p4) * 0.5)):
                    hits += 1
        return hits

    top_regions = [box for box in regions if not any(other!=box and contains(other,box)
                   and not contains(box,other) for other in regions)]
    if len(top_regions) > 1:
        anchor_counts = [(box, _anchored_dim_count(box)) for box in top_regions]
        max_anchor = max((cnt for _, cnt in anchor_counts), default=0)
        if max_anchor > 0:
            winners = [box for box, cnt in anchor_counts if cnt == max_anchor]
            if len(winners) == 1:
                return winners
    return top_regions
