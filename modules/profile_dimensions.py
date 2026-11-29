"""有效的型材宽高证据提取。独立于图号识别、拆分和 CAD 渲染算法。

硬规则：
- 系统中所有尺寸数值统一按 mm 处理，不做 cm/m/in 换算。
- 总宽取图纸中所有有效水平距离的最大值。
- 总高取图纸中所有有效竖直距离的最大值。
- 普通文字数字、隐藏图层、低可信 OCR、图框/标题栏基础信息不参与。
"""
from __future__ import annotations

import math
import re
from typing import TypedDict

DIMENSION_RULE = "scoped_subject_annotations_mm_v14"
LEGACY_DIMENSION_RULES = {"max_subject_annotations_v1", DIMENSION_RULE}

# 保留旧常量以兼容外部引用；当前规则不再使用它做换算。
UNIT_MM = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0}

_UNSIGNED = r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
_DEVIATION = rf"(?:[+-]\s*{_UNSIGNED}|0(?:\.0+)?)"
_TOLERANCE = rf"(?:±\s*{_UNSIGNED}|(?:{_DEVIATION}|{_UNSIGNED})\s*[\^/#]\s*{_DEVIATION})"
_ANNOTATION = re.compile(
    rf"(?P<nominal><>|{_UNSIGNED})\s*(?:{_TOLERANCE})?\s*"
    r"(?:mm|毫米|cm|厘米|m|米|in|英寸)?", re.I,
)


def _dimension_text(raw):
    """Protect the stacking separator from generic MTEXT control-code decoding."""
    from modules.cad_parser import _decode_dxf_special_chars
    raw=str(raw or '')
    marker='\ue000'
    if marker in raw:return ''  # Do not reinterpret a pre-existing marker as notation.
    protected=re.sub(r'\\S([^;]*);',lambda match:'\\S'+match.group(1).replace('^',marker)+';',raw)
    return _decode_dxf_special_chars(protected).replace(marker,'^').strip()


def _annotation_nominal(dim, text, *, radial_kind=None):
    """只取标注公称值；MText 上下偏差不能被误当成距离或普通数字。"""
    match = _ANNOTATION.fullmatch(text or "<>")
    if match is None:
        return None
    if match['nominal'] != '<>':
        return float(match['nominal'])
    try:
        style = dim.override()
        linear_factor = float(style.get('dimlfac', 1))
        if not math.isfinite(linear_factor) or linear_factor <= 0:
            return None
        nominal = float(dim.get_measurement()) * linear_factor
        increment = float(style.get('dimrnd', 0))
        if not math.isfinite(increment):
            return None
        if increment > 0:
            nominal = round(nominal / increment) * increment
        nominal = round(nominal, max(0, min(8, int(style.get('dimdec', 2)))))
        post = str(style.get('dimpost', '') or '').strip()
        if radial_kind in (3,4):
            post=_dimension_text(post)
            post=re.sub(r'^[⌀ØøΦφ∅]\s*' if radial_kind==3 else r'^[Rr]\s*','',post)
        if post and not re.fullmatch(r'<>\s*(?:mm|毫米|cm|厘米|m|米|in|英寸)?', post, re.I):
            return None
        return nominal
    except (TypeError, ValueError, OverflowError, AttributeError):
        return None


def _positive_number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _point_within(point, box, tol):
    return (
        box[0] - tol <= point.x <= box[2] + tol
        and box[1] - tol <= point.y <= box[3] + tol
    )


def select_preview_subject(subjects, dimensions, scope=None):
    """为截面图挑选主体：多候选时按尺寸测量端点覆盖数择优。

    只用于放宽后的出图判据，不改变严格填表链路（subject_verified /
    selected_annotations / 宽高）。端点覆盖相同时保留输入顺序，避免随机。
    返回 (bbox, 选择依据) 或 (None, 原因)。
    """
    boxes = [list(b) for b in (subjects or []) if b and b[2] > b[0] and b[3] > b[1]]
    if not boxes:
        return None, "无主体候选"
    if scope:
        def within_scope(box):
            return (
                box[0] >= scope[0] - 1e-6 and box[1] >= scope[1] - 1e-6
                and box[2] <= scope[2] + 1e-6 and box[3] <= scope[3] + 1e-6
            )
        boxes = [b for b in boxes if within_scope(b)]
        if not boxes:
            return None, "主体候选不在当前图框内"

    def coverage(box):
        tol = max(box[2] - box[0], box[3] - box[1], 1.0) * 1e-5
        hits = 0
        axes = set()
        for dim in dimensions or []:
            if getattr(dim, "dxftype", lambda: "")() != "DIMENSION":
                continue
            kind = int(dim.dxf.dimtype) & 7
            if kind not in (0, 1):
                continue
            p1, p2 = dim.dxf.get("defpoint2"), dim.dxf.get("defpoint3")
            if p1 is None or p2 is None:
                continue
            inside1, inside2 = _point_within(p1, box, tol), _point_within(p2, box, tol)
            if inside1 and inside2:
                hits += 2
                if scope and not (
                    scope[0] - 1e-6 <= p1.x <= scope[2] + 1e-6
                    and scope[0] - 1e-6 <= p2.x <= scope[2] + 1e-6
                    and scope[1] - 1e-6 <= p1.y <= scope[3] + 1e-6
                    and scope[1] - 1e-6 <= p2.y <= scope[3] + 1e-6
                ):
                    continue
                angle = (
                    float(dim.dxf.get("angle", 0)) if kind == 0
                    else math.degrees(math.atan2(p2.y - p1.y, p2.x - p1.x))
                ) % 180
                if min(angle, 180 - angle) < 1e-4:
                    axes.add("width")
                elif abs(angle - 90) < 1e-4:
                    axes.add("height")
        return hits, len(axes)

    scored = [(coverage(b), index, b) for index, b in enumerate(boxes)]
    best = max(scored, key=lambda item: (item[0][0], item[0][1], -item[1]))
    return best[2], ("尺寸端点择主" if len(boxes) > 1 else "唯一主体")


def for_ledger(meta):
    """把识别证据转换成台账宽高；所有数值都已经是 mm。"""
    ev = (meta.get("recognition_evidence") or {}).get("profile_dimensions") or {}
    result = {
        "width_mm": None,
        "height_mm": None,
        "note": "宽高待核对：缺少有效的水平/竖直距离标注",
        "reference_values": {key: ev.get(key) for key in ("width_mm","height_mm")},
    }
    supported_rule=(ev.get('dimension_rule') in {DIMENSION_RULE,'scoped_subject_annotations_mm_v3','scoped_subject_annotations_mm_v4','scoped_subject_annotations_mm_v5','scoped_subject_annotations_mm_v6','scoped_subject_annotations_mm_v7','scoped_subject_annotations_mm_v8','scoped_subject_annotations_mm_v9','scoped_subject_annotations_mm_v10','scoped_subject_annotations_mm_v11','scoped_subject_annotations_mm_v12','scoped_subject_annotations_mm_v13'} or
                    (ev.get('coordinate_space')=='preview_pixels' and ev.get('dimension_rule')=='scoped_subject_annotations_mm_v2'))
    if ev.get('coordinate_space') == 'preview_pixels':
        from modules.section_preview import PDF_SECTION_RULE
        supported_rule = supported_rule and ev.get('pdf_section_rule') == PDF_SECTION_RULE
    if (not supported_rule or not re.fullmatch(r'[0-9a-fA-F]{64}',str(ev.get('source_sha256') or ''))
            or not ev.get('subject_verified') or not ev.get('selected_annotations')):
        if any(_positive_number(ev.get(key)) for key in ('width_mm','height_mm')):
            result['note']=f"宽高待核对；旧参考：{ev.get('width_mm')} × {ev.get('height_mm')} mm；缺少当前子图主体及标注来源证明，不自动填入 Excel"
        else:result['note']='宽高待核对：'+str(ev.get('reason') or '尚未取得主体尺寸来源证明')
        return result
    if ev.get("schema") != 1:
        return result

    for key in ("width_mm", "height_mm"):
        value = _positive_number(ev.get(key))
        annotation=(ev.get('selected_annotations') or {}).get(key) or {}
        if (key not in (ev.get('manual_confirmation_axes') or ()) and value is not None
                and _positive_number(annotation.get('value_mm')) == value):
            result[key] = round(value, 4)

    # 原始最大值只作参考；自动填表必须有对应方向的选中标注。
    raw = ev.get("annotation_maxima") or {}
    _none_cn = lambda v: "无" if v is None else str(v)

    if all(result[key] is not None for key in ("width_mm", "height_mm")):
        source = str(ev.get("source") or "有效水平/竖直距离最大值（mm）")
        result["note"] = "宽高来源：" + source
    else:
        result["note"] = "宽高待核对：" + str(ev.get("reason") or "对应方向没有可靠距离标注")
        if ev.get("manual_confirmation_axes"):
            result["note"] += "；指定方向的候选需人工确认"
        if any(_positive_number(raw.get(key)) is not None for key in ("width_mm", "height_mm")):
            result["note"] += (
                "；已读标注最大值：水平 "
                f"{_none_cn(raw.get('width_mm'))}、竖直 {_none_cn(raw.get('height_mm'))}"
            )
    selected = ev.get("selected_annotations") or {}
    provenance = []
    for key, label in (("width_mm", "总宽"), ("height_mm", "总高")):
        annotation = selected.get(key)
        if annotation:
            # 只说明该方向已按图面标注核实，展示层不输出超长端点坐标。
            method=('外半径 × 2' if annotation.get('measurement_kind')=='radius_times_two' else
                    '外圆直径' if annotation.get('measurement_kind')=='diameter' else '已按图面标注核实')
            provenance.append(f"{label} {annotation['value_mm']} mm（{method}）")
    if provenance:
        result["note"] += "；" + "；".join(provenance)
        if ev.get('title_hint_overridden'):
            result['note']+='；标题参考区与主体重叠，已按完整主体核实各方向标注归属'
    elif "insunits" in ev and (result["width_mm"] is not None or result["height_mm"] is not None):
        result["note"] += "；旧识别结果未记录取值标注位置，来源范围待核对"
    return result


class DimensionEvidence(TypedDict):
    handle: str | None
    dimtype_raw: int | None
    dimtype: int
    layer: str
    layout: str
    owner_block: str | None
    block_path: list[dict]
    instance_status: str
    instance_issues: list[str]
    source_sha256: str
    evidence_id: str
    text: dict
    measurement: dict
    geometry: dict
    style: dict
    units: dict


# Values that govern primary/alternate units, formatting, and tolerances.
_DISPLAY_STYLE_KEYS = (
    "dimlfac", "dimrnd", "dimdec", "dimpost", "dimlunit", "dimdsep", "dimzin",
    "dimfrac", "dimalt", "dimaltf", "dimaltd", "dimapost", "dimaltu", "dimaltrnd",
    "dimaltz", "dimalttd", "dimalttz", "dimtol", "dimlim", "dimtp", "dimtm",
    "dimtfac", "dimtdec", "dimtzin", "dimtolj", "dimadec", "dimaunit", "dimazin",
)


def _evidence_value(value):
    """Encode raw DXF scalars and coordinates without inventing defaults."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (int, float, str, bool)):
        return value
    if isinstance(value, bytes):
        return value.hex()
    return [_evidence_value(item) for item in value]


def _dimension_units(doc):
    present = "$INSUNITS" in doc.header
    raw = doc.header.get("$INSUNITS")
    if not present:
        return dict(variable="$INSUNITS", raw=None, source="MISSING",
                    status="DEFAULT_MM", presence="MISSING")
    statuses = {0: "DEFAULT_MM", 4: "EXPLICIT_MM"}
    return dict(variable="$INSUNITS", raw=raw, source="DXF_HEADER",
                status=statuses.get(raw, "EXPLICIT_OTHER_UNIT"), presence="DECLARED")


def _dimension_style(dim):
    from ezdxf.lldxf.const import DXFValueError

    try:
        tags = dim.get_xdata_list("ACAD", "DSTYLE")
    except DXFValueError:
        tags = []
    raw_tags = [[tag.code, _evidence_value(tag.value)] for tag in tags]
    raw_name = dim.dxf.get("dimstyle")
    try:
        style = dim.override()
        base = style.dimstyle.dxf.all_existing_dxf_attribs()
        overrides = style.dimstyle_attribs
        # XDATA retains its list header and braces. Unknown identifiers and
        # incomplete pairs cannot be resolved safely by counting parsed overrides.
        valid_list = (not raw_tags or (
            raw_tags[:2] == [[1000, "DSTYLE"], [1002, "{"]]
            and raw_tags[-1:] == [[1002, "}"]]
            and len(raw_tags[2:-1]) == 2 * len(overrides)
        ))
        unresolved = not valid_list
    except (LookupError, AttributeError, TypeError, ValueError):
        base, overrides, unresolved = {}, {}, True

    parameters = {}
    for name in _DISPLAY_STYLE_KEYS:
        raw = _evidence_value(base.get(name))
        override = _evidence_value(overrides.get(name))
        overridden = name in overrides
        effective = None if unresolved else override if overridden else raw
        parameters[name.upper()] = dict(
            raw=raw, override=override, effective=effective,
            source=("ENTITY_OVERRIDE" if overridden else "DIMSTYLE" if name in base else "UNKNOWN"),
            has_override=True if overridden else None if unresolved else False,
            status="RESOLVED" if effective is not None else "UNVERIFIABLE",
        )
    return dict(
        name=raw_name, resolved_name=base.get("name"),
        raw_parameters={k: _evidence_value(v) for k, v in base.items()},
        entity_overrides={k: _evidence_value(v) for k, v in overrides.items()},
        raw_dstyle_tags=raw_tags, parameters=parameters,
        status="UNVERIFIABLE" if unresolved else "RESOLVED",
    )


def _entity_visible(entity):
    from ezdxf.lldxf.const import DXFTableEntryError

    try:
        layer = entity.doc.layers.get(entity.dxf.layer)
    except DXFTableEntryError:
        return False
    return not (layer.is_off() or layer.is_frozen() or entity.dxf.get("invisible", 0))


def _contains_unknown_picture_text(block, ancestry=()):
    """Arrow INSERTs can be present in the saved picture without contributing text."""
    if len(ancestry) >= 8 or block.name.casefold() in ancestry or (block.block.dxf.flags & 12):
        return True
    ancestry = (*ancestry, block.name.casefold())
    for insert in block.query("INSERT"):
        nested = insert.block()
        if (nested is None or insert.attribs or nested.query("TEXT MTEXT ATTRIB ATTDEF")
                or _contains_unknown_picture_text(nested, ancestry)):
            return True
    return False


def _dimension_text_evidence(dim, attrs, instance_issues):
    raw = attrs.get("text")
    if raw is None:
        kind = "ABSENT"
    elif raw == "":
        kind = "EMPTY"
    elif raw == " ":
        kind = "SUPPRESSED"
    elif raw == "<>":
        kind = "DEFAULT_MEASUREMENT"
    elif "<>" in raw:
        kind = "MEASUREMENT_TEMPLATE"
    else:
        kind = "EXPLICIT"
    info = dict(override_raw=raw, override_kind=kind, display_text=None,
                display_status="UNVERIFIABLE", display_source=None,
                saved_geometry_texts=[], reason=None)
    block = dim.get_geometry_block()
    all_text_visible = True
    if block is not None:
        for entity in block.query("TEXT MTEXT"):
            value = entity.text if entity.dxftype() == "MTEXT" else entity.dxf.get("text")
            info["saved_geometry_texts"].append(value)
            all_text_visible = all_text_visible and _entity_visible(entity)
    words = info["saved_geometry_texts"]
    if kind == "SUPPRESSED":
        info.update(display_status="SUPPRESSED", reason="single_space_override")
    elif (instance_issues or not _entity_visible(dim) or not all_text_visible
          or block is None or not block.name.upper().startswith("*D")):
        info["reason"] = "saved_dimension_picture_or_visibility_unverified"
    elif len(words) != 1 or not words[0] or "%<" in words[0] or _contains_unknown_picture_text(block):
        info["reason"] = "saved_dimension_picture_text_ambiguous"
    elif kind == "EXPLICIT" and _dimension_text(raw) != _dimension_text(words[0]):
        info["reason"] = "saved_picture_differs_from_explicit_override"
    else:
        info.update(display_text=words[0], display_source="DXF_SAVED_DIMENSION_BLOCK",
                    display_status="OBSERVED_SAVED_BLOCK")
    return info


def _dimension_evidence_record(dim, layout, path, issues, units, source_sha256, placement) -> DimensionEvidence:
    attrs = dim.dxf.all_existing_dxf_attribs()
    stored = _evidence_value(attrs.get("actual_measurement"))
    # These values remain in the entity's native coordinates and units.
    kind = dim.dimtype
    computed = None
    try:
        computed = _evidence_value(dim.get_measurement())
    except (AttributeError, ArithmeticError, TypeError, ValueError):
        pass
    measurement = dict(
        stored=stored, stored_source="DXF_GROUP_42" if stored is not None else None,
        computed=computed, computed_source="EZDXF_GET_MEASUREMENT" if computed is not None else None,
        computed_unit=("DEGREES" if kind in (2, 5) else "DRAWING_UNITS"),
        computed_status="COMPUTED" if computed is not None else "UNVERIFIABLE",
    )
    point_spaces = {"defpoint": "WCS", "defpoint2": "WCS", "defpoint3": "WCS",
                    "defpoint4": "WCS", "defpoint5": "OCS", "text_midpoint": "OCS", "insert": "OCS"}
    geometry = dict(
        native_space="BLOCK_DEFINITION" if path else (
            "MODEL_SPACE" if layout.casefold() == "model" else "PAPER_SPACE"),
        points={k: dict(value=_evidence_value(attrs[k]), coordinate_system=space)
                for k, space in point_spaces.items() if k in attrs},
        line={k: _evidence_value(attrs[k]) for k in (
            "angle", "oblique_angle", "horizontal_direction", "text_rotation",
            "extrusion", "leader_length", "geometry",
        ) if k in attrs},
    )
    from hashlib import sha256
    from ezdxf.math import Vec3

    layout_points = {}
    if placement is not None:
        for key, item in geometry["points"].items():
            point = Vec3(item["value"])
            if item["coordinate_system"] == "OCS":
                point = dim.ocs().to_wcs(point)
            layout_points[key] = _evidence_value(placement.transform(point))
    direction = None
    if placement is not None and kind in (0, 1):
        if kind == 0:
            vector = placement.transform_direction(Vec3.from_deg_angle(dim.dxf.get("angle", 0)))
        elif all(key in layout_points for key in ("defpoint2", "defpoint3")):
            vector = Vec3(layout_points["defpoint3"]) - Vec3(layout_points["defpoint2"])
        else:
            vector = Vec3()
        if vector.magnitude > 1e-12:
            direction = _evidence_value(vector.normalize())
    geometry.update(
        layout_points=layout_points, layout_coordinate_space="LAYOUT_WCS",
        layout_direction=direction,
    )
    identity = (source_sha256, layout, attrs.get("handle"),
                tuple((item["insert_handle"], item.get("array_row"), item.get("array_column"))
                      for item in path))
    return DimensionEvidence(
        evidence_id=sha256(repr(identity).encode("utf-8")).hexdigest(),
        handle=attrs.get("handle"), dimtype_raw=attrs.get("dimtype"), dimtype=kind,
        layer=attrs.get("layer", "0"), layout=layout,
        owner_block=path[-1]["block_name"] if path else None, block_path=list(path),
        instance_status="UNVERIFIABLE" if issues else "RESOLVED", instance_issues=list(issues),
        source_sha256=source_sha256, text=_dimension_text_evidence(dim, attrs, issues),
        measurement=measurement, geometry=geometry, style=_dimension_style(dim), units=units,
    )


def _collect_dimension_evidence(doc, layout, source_sha256, export_provenance=None):
    """Walk native definitions so virtual entities cannot erase original handles."""
    from ezdxf.math import Matrix44

    units = _dimension_units(doc)
    provenance = dict(kind="DIRECT_DXF", dxf_sha256=source_sha256, entity_identity="DXF_HANDLE")
    if export_provenance is not None:
        if (export_provenance.get("kind") != "DWG_EXPORT"
                or export_provenance.get("dxf_sha256") != source_sha256
                or not re.fullmatch(r"[a-f0-9]{64}", export_provenance.get("dwg_sha256", ""))
                or not export_provenance.get("autocad_version")
                or not export_provenance.get("export_parameters_version")):
            raise ValueError("Invalid DWG export provenance")
        provenance = dict(export_provenance, entity_identity="DXF_HANDLE")
    output = dict(schema=1, source_sha256=source_sha256, dxf_version=doc.dxfversion,
                  source=provenance, layout=layout, scope="ENTIRE_LAYOUT", units=units,
                  dimensions=[], diagnostics=[])
    visited = 0
    visited_instances = 0

    def diagnostic(reason, path):
        output["diagnostics"].append(dict(status="UNVERIFIABLE", reason=reason, block_path=list(path)))

    def walk(entities, placement, path=(), issues=()):
        nonlocal visited, visited_instances
        for entity in entities:
            visited += 1
            if visited > 100000:
                diagnostic("entity_limit", path)
                return
            kind = entity.dxftype()
            if kind == "DIMENSION":
                try:
                    row = _dimension_evidence_record(
                        entity, layout, path, issues, units, source_sha256, placement,
                    )
                except Exception as exc:
                    diagnostic("dimension_read_failed:" + type(exc).__name__,
                               (*path, {"dimension_handle": entity.dxf.get("handle")}))
                    continue
                output["dimensions"].append(row)
            elif kind == "INSERT":
                name = entity.dxf.name
                rows, cols = entity.dxf.row_count, entity.dxf.column_count
                item = dict(insert_handle=entity.dxf.get("handle"), block_name=name,
                            declared_array=[rows, cols])
                branch = (*path, item)
                if len(path) >= 16 or any(p["block_name"].casefold() == name.casefold() for p in path):
                    diagnostic("block_depth_or_cycle", branch)
                    continue
                block = doc.blocks.get(name)
                if block is None or (block.block.dxf.flags & 12):
                    diagnostic("missing_or_external_block", branch)
                    continue
                flags = list(issues)
                if entity.has_extension_dict or not _entity_visible(entity):
                    flags.append("insert_visibility_or_constraints_unverified")
                if len({abs(entity.dxf.xscale), abs(entity.dxf.yscale), abs(entity.dxf.zscale)}) > 1:
                    flags.append("non_uniform_scale")
                if rows * cols > 100000:
                    diagnostic("array_limit", branch)
                    continue
                if entity.mcount != rows * cols:
                    flags.append("coincident_array_positions_collapsed")
                    diagnostic(flags[-1], branch)
                instances = entity.multi_insert() if entity.mcount > 1 else (entity,)
                for index, instance in enumerate(instances):
                    visited_instances += 1
                    if visited > 100000 or visited_instances > 10000:
                        diagnostic("instance_or_entity_limit", branch)
                        return
                    declared_array = rows * cols > 1
                    row, col = divmod(index, cols if entity.dxf.column_spacing else 1)
                    position = dict(
                        item, array_index=index if declared_array else None,
                        array_row=row if declared_array else None,
                        array_column=col if declared_array else None,
                    )
                    try:
                        matrix = instance.matrix44()
                        position["block_to_parent_matrix"] = [list(r) for r in matrix.rows()]
                        to_layout = matrix @ placement if placement is not None else None
                    except (AttributeError, ArithmeticError, TypeError, ValueError) as exc:
                        diagnostic("insert_transform_failed:" + type(exc).__name__, (*path, position))
                        walk(block, None, (*path, position), (*flags, "insert_transform_unverified"))
                    else:
                        walk(block, to_layout, (*path, position), tuple(flags))

    try:
        walk(doc.layout(layout), Matrix44())
    except (KeyError, ValueError) as exc:
        diagnostic("layout_unavailable:" + type(exc).__name__, ())
    return output


def analyze(path, layout_name="Model", clip=None, frame=None, title=None, *, title_is_hint=False,
            include_dimension_evidence=False, dimension_export_provenance=None):
    """从 DXF/DWG 导出物中读取所有有效水平/竖直距离最大值，单位 mm。"""
    # 图框识别的整页矩形可能被表格识别器返回为“标题栏”。即使页内
    # 存在材料/标题文字，也不能据此将整张子图作为硬排除区。
    scope = frame or clip
    title_covers_scope = False
    if title and scope:
        tolerance = max(scope[2]-scope[0], scope[3]-scope[1], 1.0)*1e-5
        title_covers_scope = (title[0] <= scope[0]+tolerance and title[1] <= scope[1]+tolerance
                              and title[2] >= scope[2]-tolerance and title[3] >= scope[3]-tolerance)
        if title_covers_scope:
            title_is_hint = True
    result = {
        "schema": 1,
        "dimension_rule": DIMENSION_RULE,
        "width_mm": None,
        "height_mm": None,
        "reason": "尚未核实有效距离标注",
        "title_roi_is_hint": bool(title or title_is_hint),
        "title_policy": "subject_first_no_geometry_mask_v1",
        "title_roi_bbox": list(title) if title else None,
        "title_hint_overridden": False,
        "title_roi_covers_scope": title_covers_scope,
    }
    # 标题文字/表格的检测范围只作为参考。先构建完整几何主体，再用
    # 当前子图内的尺寸测量端点验证归属，禁止先裁掉与标题栏相交的实体。
    try:
        import ezdxf
        from ezdxf import bbox

        from core.hashing import sha256_file
        source_before=sha256_file(path)
        doc = ezdxf.readfile(path)
        result.update(source_sha256=source_before,source_path=str(path),layout=layout_name,subject_verified=False)
        result["insunits"] = int(doc.header.get("$INSUNITS", 0))
        result["unit_policy"] = "all_mm_v1"
        result["scope_bbox"] = list(clip or frame) if (clip or frame) else None
        result["selected_annotations"] = {}
        if include_dimension_evidence:
            try:
                evidence = _collect_dimension_evidence(
                    doc, layout_name, source_before, dimension_export_provenance,
                )
                if sha256_file(path) != source_before:
                    raise ValueError("source changed while reading dimensions")
            except Exception as exc:
                evidence = dict(schema=1, source_sha256=source_before, dimensions=[], diagnostics=[
                    dict(status="UNVERIFIABLE", reason=type(exc).__name__),
                ])
            result["dimension_evidence_v1"] = evidence
        if layout_name.casefold() != "model":
            result["reason"] = "图纸空间视口及主体归属尚未核实"
            return result

        entities = []
        origins = {}
        def expand(items, ancestry=(), depth=0):
            if depth>16:raise ValueError('块嵌套过深，尺寸归属待核对')
            for entity in items:
                layer=doc.layers.get(entity.dxf.layer)
                if layer.is_off() or layer.is_frozen() or entity.dxf.get('invisible',0):continue
                if entity.dxftype()=='INSERT':
                    if (entity.has_extension_dict or not math.isclose(abs(entity.dxf.xscale),abs(entity.dxf.yscale),rel_tol=1e-9)):
                        continue  # 裁剪块及非均匀缩放未经核实时，不猜测其尺寸。
                    instances=entity.multi_insert() if entity.mcount>1 else [entity]
                    for instance in instances:
                        # 单个畸形子实体（如缺 text_midpoint 的 DIMENSION）在 ezdxf
                        # 新版 virtual_entities() 中会抛异常；隔离到单实体级别，
                        # 避免一个坏实体让整个图框的距离证据全部失效。
                        generated=[]
                        try:
                            child_iter=instance.virtual_entities()
                            while True:
                                try:
                                    generated.append(next(child_iter))
                                except StopIteration:
                                    break
                        except (AttributeError, TypeError, ValueError):
                            result.setdefault('expand_skipped_entities',0)
                            result['expand_skipped_entities']+=1
                        if generated:
                            expand(generated,ancestry+(str(entity.dxf.get('handle',''))+':'+entity.dxf.name,),depth+1)
                else:
                    entities.append(entity)
                    origins[id(entity)]=ancestry
                    if len(entities)>100000:raise ValueError('主体实体过多，尺寸归属待核对')
        expand(doc.modelspace())

        def within(box, outer):
            return (
                box[0] >= outer[0] - 1e-6
                and box[1] >= outer[1] - 1e-6
                and box[2] <= outer[2] + 1e-6
                and box[3] <= outer[3] + 1e-6
            )

        def intersects(box, other):
            return not (
                box[2] < other[0]
                or box[0] > other[2]
                or box[3] < other[1]
                or box[1] > other[3]
            )

        def contains_point(outer, point):
            tolerance=max(outer[2]-outer[0],outer[3]-outer[1],1.0)*1e-5
            return (outer[0] - tolerance <= point.x <= outer[2] + tolerance
                    and outer[1] - tolerance <= point.y <= outer[3] + tolerance)

        def on_frame_boundary(point):
            if not frame:
                return False
            return (
                abs(point.x - frame[0]) < 1e-5
                or abs(point.x - frame[2]) < 1e-5
                or abs(point.y - frame[1]) < 1e-5
                or abs(point.y - frame[3]) < 1e-5
            )

        candidates = []
        arcs = []
        contour_entities = []
        dimensions = []
        result['unresolved_geometry_types']={}
        result['excluded_by_title_count']=0
        result['excluded_dimension_scope_count']=0
        for entity in entities:
            layer = doc.layers.get(entity.dxf.layer)
            if layer.is_off() or layer.is_frozen() or entity.dxf.get("invisible", 0):
                continue
            kind = entity.dxftype()
            if kind == "DIMENSION":
                dim_kind=int(entity.dxf.dimtype)&7
                if dim_kind in (0,1):
                    endpoints=(entity.dxf.get('defpoint2'),entity.dxf.get('defpoint3'))
                    if any(point is None or any(not contains_point(scope,point)
                            for scope in (clip,frame) if scope) for point in endpoints):
                        result['excluded_dimension_scope_count']+=1
                        continue
                dimensions.append(entity)
                continue
            if kind == "ARC":
                arcs.append(entity)
            if kind not in {"LWPOLYLINE", "POLYLINE", "CIRCLE", "HATCH"}:
                if kind in {'REGION','SURFACE','3DSOLID','ACAD_PROXY_ENTITY'}:
                    counts=result['unresolved_geometry_types']
                    counts[kind]=counts.get(kind,0)+1
                continue
            ext = bbox.extents([entity], fast=False)
            if not ext.has_data:
                continue
            box = [ext.extmin.x, ext.extmin.y, ext.extmax.x, ext.extmax.y]
            if kind in {"LWPOLYLINE", "POLYLINE"} and not (
                getattr(entity, "closed", False) or getattr(entity, "is_closed", False)
            ):
                # Imported contours may repeat the start vertex without setting
                # the DXF closed flag. Allow only a floating-point-sized gap.
                if kind == "LWPOLYLINE":
                    if len(entity) < 4:
                        continue
                    start, end = entity[0][:2], entity[-1][:2]
                else:
                    if not entity.is_2d_polyline or len(entity.vertices) < 4:
                        continue
                    start, end = entity.vertices[0].dxf.location.xy, entity.vertices[-1].dxf.location.xy
                extent = max(box[2] - box[0], box[3] - box[1], 1.0)
                if math.dist(start, end) > extent * 1e-7:
                    continue
            if any(not within(box,scope) for scope in (clip,frame) if scope):
                continue
            if frame and (within(frame, [box[0] - 1, box[1] - 1, box[2] + 1, box[3] + 1])
                          or (box[2] - box[0] >= (frame[2] - frame[0]) * 0.85
                              and box[3] - box[1] >= (frame[3] - frame[1]) * 0.85)):
                continue
            if box[2] > box[0] and box[3] > box[1]:
                candidates.append(box)
                contour_entities.append((box, entity))

        candidates=[list(item) for item in dict.fromkeys(tuple(item) for item in candidates)]
        outer = [
            box
            for box in candidates
            if not any(box != other and within(box, other) for other in candidates)
        ]
        subjects=list(outer)
        closed_regions=list(candidates)
        if any(entity.dxftype() in {'LINE','ARC'} for entity in entities):
            # 常见型材由 LINE/ARC 拼接而成；只接受唯一连通主体，避免要求必须闭合多段线。
            groups={};parents={};bounds={};counts={};degrees={};line_ends=[]
            scope=clip or frame
            tolerance=max(1.0,max(scope[2]-scope[0],scope[3]-scope[1]) if scope else 1.0)*1e-7
            def find(key):
                parents.setdefault(key,key)
                if parents[key]!=key:parents[key]=find(parents[key])
                return parents[key]
            snap_limit = min(2e-4, max(tolerance * 5.0, 1e-4))
            snap_buckets = {}
            vertex_alias = {}
            def _snap_vertex(point, key):
                cell = (math.floor(point.x / snap_limit), math.floor(point.y / snap_limit))
                for cx in range(cell[0] - 1, cell[0] + 2):
                    for cy in range(cell[1] - 1, cell[1] + 2):
                        for other, other_key in snap_buckets.get((cx, cy), ()):
                            if math.hypot(point.x - other.x, point.y - other.y) <= snap_limit:
                                canon = vertex_alias.get(other_key, other_key)
                                vertex_alias[key] = canon
                                return canon
                snap_buckets.setdefault(cell, []).append((point, key))
                vertex_alias.setdefault(key, key)
                return key
            for entity in entities:
                kind=entity.dxftype()
                if kind=='LINE':first,last=entity.dxf.start,entity.dxf.end
                elif kind=='ARC':first,last=entity.start_point,entity.end_point
                else:continue
                ext=bbox.extents([entity],fast=False)
                if not ext.has_data:continue
                extent=[ext.extmin.x,ext.extmin.y,ext.extmax.x,ext.extmax.y]
                if scope and not within(extent,scope):continue
                if on_frame_boundary(first) and on_frame_boundary(last):continue
                raw_keys=[(round(p.x/tolerance),round(p.y/tolerance)) for p in (first,last)]
                keys=[_snap_vertex(p,k) for p,k in zip((first,last),raw_keys)]
                left,right=find(keys[0]),find(keys[1]);parents[right]=left
                groups[len(groups)]=(keys[0],keys[1],extent)
                if kind=='LINE':
                    dx,dy=last.x-first.x,last.y-first.y
                    length=math.hypot(dx,dy)
                    if length:
                        for point,key in zip((first,last),keys):
                            line_ends.append((point,key,dx/length,dy/length,length,str(entity.dxf.handle)))
            # 只在识别关系中连接近乎共线的微小断口，不修改原始几何。
            # 完整闭合的独立轮廓不参与；垂直偏移（壁厚）和明显断口不连接。
            raw_degrees={}
            for first,last,_ in groups.values():
                for key in (first,last):raw_degrees[key]=raw_degrees.get(key,0)+1
            root_degrees={}
            for key,degree in raw_degrees.items():root_degrees.setdefault(find(key),[]).append(degree)
            closed_roots={root for root,values in root_degrees.items() if all(value>=2 for value in values)}
            maximum_join=tolerance*1000
            buckets={};joins=[]
            for point,key,dx,dy,length,handle in line_ends:
                if find(key) in closed_roots:continue
                cell=(math.floor(point.x/maximum_join),math.floor(point.y/maximum_join))
                for cx in range(cell[0]-1,cell[0]+2):
                    for cy in range(cell[1]-1,cell[1]+2):
                        for other,other_key,ox,oy,other_length,other_handle in buckets.get((cx,cy),()):
                            if key==other_key or find(key)==find(other_key):continue
                            distance=math.hypot(point.x-other.x,point.y-other.y)
                            if distance>min(maximum_join,min(length,other_length)*.002):continue
                            if abs(dx*oy-dy*ox)>1e-5:continue
                            if abs((point.x-other.x)*dy-(point.y-other.y)*dx)>tolerance:continue
                            parents[find(other_key)]=find(key)
                            if len(joins)<32:joins.append({'handles':[other_handle,handle],'distance_drawing_units':distance})
                buckets.setdefault(cell,[]).append((point,key,dx,dy,length,handle))
            result['collinear_gap_joins']=joins
            for key,end,extent in groups.values():
                root=find(key);counts[root]=counts.get(root,0)+1
                bucket=degrees.setdefault(root,{})
                for vertex in (key,end):bucket[vertex]=bucket.get(vertex,0)+1
                if root not in bounds:bounds[root]=list(extent)
                else:
                    value=bounds[root];bounds[root]=[min(value[0],extent[0]),min(value[1],extent[1]),max(value[2],extent[2]),max(value[3],extent[3])]
            frame_w = (frame[2] - frame[0]) if frame else 0.0
            frame_h = (frame[3] - frame[1]) if frame else 0.0
            def _is_inner_border(extent):
                return bool(frame and (within(frame, [extent[0] - 1, extent[1] - 1, extent[2] + 1, extent[3] + 1])
                            or (frame_w > 0 and frame_h > 0
                                and (extent[2] - extent[0]) >= frame_w * 0.85
                                and (extent[3] - extent[1]) >= frame_h * 0.85)))
            subjects.extend(extent for key,extent in bounds.items()
                            if counts[key]>=2 and extent[2]>extent[0] and extent[3]>extent[1]
                            and not _is_inner_border(extent))
            closed_regions.extend(extent for key,extent in bounds.items() if counts[key]>=len(degrees[key])
                and len(degrees[key])>=3 and all(value>=2 for value in degrees[key].values())
                and not _is_inner_border(extent))
        from modules.profile_subject import select_subjects
        filled_profiles = [
            bbox for bbox, entity in contour_entities
            if entity.dxftype() == 'HATCH' and len(entity.paths) > 1
            and sum(bool(path.path_type_flags & 1) for path in entity.paths) == 1
        ]
        from modules.profile_rings import circular_contours, outer_ring_dimension
        circles = circular_contours(contour_entities, arcs)
        for candidate, entity, _, _ in circles:
            if entity.dxftype() == 'ARC' and all(within(candidate, scope) for scope in (frame, clip) if scope):
                candidates.append(candidate)
                closed_regions.append(candidate)
        radial_profiles = {}
        if any((int(dim.dxf.dimtype) & 7) in (3, 4) for dim in dimensions):
            for candidate, entity, _, _ in circles:
                if any(not within(candidate, scope) for scope in (frame, clip) if scope):
                    continue
                # A circle enclosed by a different closed contour may be a hole.
                if any(within(candidate, region) and not within(region, candidate)
                       for region in closed_regions):
                    continue
                radial = outer_ring_dimension(circles, dimensions, candidate,
                                              _annotation_nominal, _dimension_text)
                if radial and (radial['annotation'] or radial['unreadable_annotations'] or radial['conflict']):
                    radial_profiles[tuple(candidate)] = radial
        subjects = select_subjects([*candidates, *subjects], dimensions, filled_profiles=filled_profiles,
                                   radial_profiles=radial_profiles, closed_profiles=closed_regions)
        box=subjects[0] if len(subjects)==1 else None
        result['subject_candidates']=[list(candidate) for candidate in subjects[:32]]
        if box and title and intersects(box,title):
            result['title_hint_overridden']=True
        result['subject_verified']=len(subjects)==1
        result['subject_bbox']=subjects[0] if len(subjects)==1 else None
        if outer:
            result["profile_bbox"] = box

        # 截面图来自原始局部渲染，不再重画轮廓；填充、内孔、圆弧不能作为否决条件。
        result['profile_image_verified']=bool(box and any(
            within(region,box) and within(box,region) for region in closed_regions)
            and (not frame or within(box,frame)))

        annotation_boxes = []
        measured = {"width_mm": [], "height_mm": []}
        raw_measured = {"width_mm": [], "height_mm": []}
        unresolved_overall = {"width_mm": [], "height_mm": []}
        for dim in dimensions:
            kind = int(dim.dxf.dimtype) & 7
            if kind not in {0, 1}:
                if box:
                    try:
                        ext=bbox.extents([dim],fast=False)
                        if ext.has_data:
                            region=[ext.extmin.x,ext.extmin.y,ext.extmax.x,ext.extmax.y]
                            if intersects(region,box) and (not clip or within(region,clip)):
                                annotation_boxes.append(region)
                    except (TypeError,ValueError,AttributeError):pass
                continue
            p1, p2 = dim.dxf.get("defpoint2"), dim.dxf.get("defpoint3")
            if p1 is None or p2 is None:
                continue
            # 尺寸归属由测量端点决定，不能把总图其他子图的最大值带入当前子图。
            if any(not contains_point(scope, point)
                   for scope in (clip, frame) if scope
                   for point in (p1, p2)):
                continue
            # 图框内可能有多个视图；只采信唯一主体附近的测量端点。
            if len(subjects)!=1 or not all(contains_point(subjects[0],point) for point in (p1,p2)):
                continue
            # 图框边界本身不作为有效距离。
            if on_frame_boundary(p1) and on_frame_boundary(p2):
                continue
            try:
                annotation_extent = bbox.extents([dim], fast=False)
                if annotation_extent.has_data:
                    annotation_boxes.append(
                        [
                            annotation_extent.extmin.x,
                            annotation_extent.extmin.y,
                            annotation_extent.extmax.x,
                            annotation_extent.extmax.y,
                        ]
                    )
            except (TypeError, ValueError, AttributeError):
                pass

            angle = (
                float(dim.dxf.get("angle", 0))
                if kind == 0
                else math.degrees(math.atan2(p2.y - p1.y, p2.x - p1.x))
            )
            angle %= 180
            if min(angle, 180 - angle) < 1e-4:
                axis = "width_mm"
            elif abs(angle - 90) < 1e-4:
                axis = "height_mm"
            else:
                continue

            text = _dimension_text(dim.dxf.get("text", ""))
            nominal = _annotation_nominal(dim, text)
            if nominal is None or not math.isfinite(nominal) or nominal <= 0:
                coordinate = 0 if axis == 'width_mm' else 1
                span = abs(p2[coordinate] - p1[coordinate])
                extent = box[coordinate + 2] - box[coordinate]
                if extent > 0 and span >= extent * 0.8:
                    unresolved_overall[axis].append({
                        'handle': str(dim.dxf.get('handle', '') or ''), 'text': text,
                    })
                continue

            if math.isfinite(nominal) and nominal > 0:
                raw_measured[axis].append(nominal)
                measured[axis].append(nominal)
                previous = result["selected_annotations"].get(axis)
                if previous is None or nominal > previous["value_mm"]:
                    result["selected_annotations"][axis] = {
                        "value_mm": nominal,
                        "handle": str(dim.dxf.get("handle", "") or ""),
                        "layer": str(dim.dxf.layer),
                        "p1": [float(p1.x), float(p1.y)],
                        "p2": [float(p2.x), float(p2.y)],
                        "text": text,
                        "block_path": list(origins.get(id(dim),())),
                    }

        ring = next((radial for candidate, radial in radial_profiles.items()
                     if box and within(candidate, box) and within(box, candidate)), None)
        ring_blocked=False
        if ring:
            result['circular_ring']=ring
            annotation=ring['annotation']
            ring_blocked=bool(ring['conflict'] or ring['unreadable_annotations']
                              or (annotation and any(unresolved_overall.values())))
            if annotation and not ring_blocked:
                for axis,index in (('width_mm',0),('height_mm',1)):
                    selected=result['selected_annotations'].get(axis)
                    if selected and abs(selected['p2'][index]-selected['p1'][index])>=(box[index+2]-box[index])*.8:
                        if not math.isclose(selected['value_mm'],annotation['value_mm'],rel_tol=1e-6,abs_tol=1e-6):
                            ring_blocked=True
                if not ring_blocked:
                    for axis in measured:
                        measured[axis]=[annotation['value_mm']]
                        raw_measured[axis]=[annotation['value_mm']]
                        result['selected_annotations'][axis]=dict(annotation)
            if ring_blocked:
                for axis in measured:
                    measured[axis]=[]
                    result['selected_annotations'].pop(axis,None)
            ring['blocked']=ring_blocked

        if annotation_boxes and box:
            regions = [box,*annotation_boxes]
            if regions:
                crop = [
                    min(item[0] for item in regions),
                    min(item[1] for item in regions),
                    max(item[2] for item in regions),
                    max(item[3] for item in regions),
                ]
                pad = max(crop[2] - crop[0], crop[3] - crop[1]) * 0.03
                crop = [crop[0] - pad, crop[1] - pad, crop[2] + pad, crop[3] + pad]
                if (
                    (not frame or within(crop, frame))
                    and (not clip or within(crop, clip))
                ):
                    result["annotation_bbox"] = crop

        for key, values in measured.items():
            result[key] = max(values) if values and not unresolved_overall[key] else None
            if unresolved_overall[key]:
                result['selected_annotations'].pop(key, None)
        result['unresolved_overall_annotations'] = {
            key: values for key, values in unresolved_overall.items() if values
        }
        result["annotation_maxima"] = {
            key: max(values) if values else None for key, values in raw_measured.items()
        }
        result["source"] = "当前子图范围内有效水平/竖直距离最大值（mm）"
        if ring and ring['annotation'] and not ring_blocked:
            result['source']='已核实圆形主体外径，宽高均取外径（mm）'
        if sha256_file(path)!=source_before:
            result.update(subject_verified=False,width_mm=None,height_mm=None,reason='解析期间源文件变化')
            return result
        if all(result[key] is not None for key in ("width_mm", "height_mm")):
            result["reason"] = "有效水平/竖直距离已核实，统一按 mm 记录"
        else:
            result["reason"] = "对应方向没有可靠距离标注，留空待核对"
        if result['unresolved_overall_annotations']:
            result['reason'] = '主体总尺寸标注尚不能可靠解析，不以内部小尺寸代替，留空待核对'
        if ring_blocked:
            result['reason']='圆形主体的外径标注无法解析或与其他总体标注冲突，留空待核对'
        if not result['subject_verified']:
            if not subjects and result['unresolved_geometry_types']:
                kinds='、'.join(sorted(result['unresolved_geometry_types']))
                result['reason']=f'当前子图没有可核实主体；源 DXF 含未展开的 {kinds} 实体，归属未核实，不自动填表'
            else:
                result['reason']='无法唯一确定当前子图主体，尺寸只作参考，不自动填表'

        # 可以展示唯一主体的原图局部，即使轮廓没有闭合。
        # 多个主体尚未区分时，不能从中猜一个截面供审核或入库。
        preview_scope = frame or clip
        preview_box, preview_basis = select_preview_subject([box] if box else [], dimensions, preview_scope)
        result['section_subject_bbox'] = preview_box
        result['section_subject_basis'] = preview_basis
        result['section_preview_ready'] = bool(preview_box and (not frame or within(preview_box, frame)))
        if result['section_preview_ready']:
            crop_preview = list(preview_box)
            if annotation_boxes:
                crop_preview = [
                    min(crop_preview[0], *(b[0] for b in annotation_boxes)),
                    min(crop_preview[1], *(b[1] for b in annotation_boxes)),
                    max(crop_preview[2], *(b[2] for b in annotation_boxes)),
                    max(crop_preview[3], *(b[3] for b in annotation_boxes)),
                ]
            span = max(crop_preview[2] - crop_preview[0], crop_preview[3] - crop_preview[1], 1.0)
            pad_x, pad_y = span * 0.03, span * 0.06
            padded = [crop_preview[0] - pad_x, crop_preview[1] - pad_y,
                      crop_preview[2] + pad_x, crop_preview[3] + pad_y]
            if title and crop_preview[1] >= title[3]:
                padded[1] = max(padded[1], title[3])
            for limit in (frame, clip):
                if limit:
                    padded = [max(padded[0], limit[0]), max(padded[1], limit[1]),
                              min(padded[2], limit[2]), min(padded[3], limit[3])]
            result['section_preview_bbox'] = padded
    except Exception as exc:
        result["reason"] = f"距离证据不可用：{type(exc).__name__}"
    return result


def render_section(meta, output_path):
    """仅嵌入已核实的原图局部缓存，旧纯轮廓重画缓存不再作为台账图片。"""
    from modules.section_preview import copy_verified

    return copy_verified(meta, output_path)
