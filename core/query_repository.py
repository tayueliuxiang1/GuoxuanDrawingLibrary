"""查询列表投影：列表只读业务摘要，完整识别证据在选中后加载。"""
import json
import math
import re
from typing import Any, Dict, List, Optional, Tuple


def parse_dimension_value(val: Any) -> Optional[float]:
    """将尺寸值解析为浮点数 mm，支持数值、'125.5', '125±0.3', '125mm' 等。"""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val) if not math.isnan(val) else None
    s = str(val).strip()
    if not s:
        return None
    m = re.search(r"^\s*([0-9]+(?:\.[0-9]+)?)", s)
    if m:
        try:
            return float(m.group(1))
        except (ValueError, TypeError):
            pass
    return None


def extract_record_dimensions(item: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    """从图纸或总账记录中提取 (width_mm, height_mm)。未识别返回 (None, None)。"""
    w, h = None, None
    # 1. 顶层直接字段 (如 ledger_records 的 width_mm, height_mm)
    w_raw = item.get("width_mm") or item.get("width")
    h_raw = item.get("height_mm") or item.get("height")
    for cand in (w_raw, item.get("dimensions"), item.get("size")):
        if cand and isinstance(cand, str):
            m_cross = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*[×*X*x]\s*([0-9]+(?:\.[0-9]+)?)", cand)
            if m_cross:
                return (float(m_cross.group(1)), float(m_cross.group(2)))
    w = parse_dimension_value(w_raw)
    h = parse_dimension_value(h_raw)
    if w is not None and h is not None:
        return (w, h)

    # 2. 从 metadata_json 中提取
    meta = item.get("metadata_json")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            meta = {}
    if isinstance(meta, dict):
        # 优先读取人工确认尺寸
        man_dim = meta.get("manual_confirmed_dimensions") or {}
        if isinstance(man_dim, dict):
            mw = parse_dimension_value(man_dim.get("width_mm") or man_dim.get("width"))
            mh = parse_dimension_value(man_dim.get("height_mm") or man_dim.get("height"))
            if mw is not None or mh is not None:
                w = mw if mw is not None else w
                h = mh if mh is not None else h
        # 其次读取识别的截面几何尺寸
        p_dim = (
            meta.get("profile_dimensions")
            or meta.get("recognition_evidence", {}).get("profile_dimensions")
            or meta.get("recognition_evidence", {}).get("annotation_maxima")
            or {}
        )
        if isinstance(p_dim, dict):
            pw = parse_dimension_value(p_dim.get("width_mm") or p_dim.get("width"))
            ph = parse_dimension_value(p_dim.get("height_mm") or p_dim.get("height"))
            if pw is not None and w is None:
                w = pw
            if ph is not None and h is None:
                h = ph

    # 3. 从 raw_fields_json 中提取 (当前总账)
    raw_fields = item.get("raw_fields_json")
    if isinstance(raw_fields, str) and (w is None or h is None):
        try:
            rf = json.loads(raw_fields)
            if isinstance(rf, dict):
                for k, v in rf.items():
                    if isinstance(v, str):
                        m_cross = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*[×*X*x]\s*([0-9]+(?:\.[0-9]+)?)", v)
                        if m_cross and (w is None or h is None):
                            cw = float(m_cross.group(1))
                            ch = float(m_cross.group(2))
                            w = cw if w is None else w
                            h = ch if h is None else h
                for kw_w in ("总宽（mm）", "总宽(mm)", "总宽", "宽度"):
                    if kw_w in rf and w is None:
                        w = parse_dimension_value(rf[kw_w])
                for kw_h in ("总高（mm）", "总高(mm)", "总高", "高度"):
                    if kw_h in rf and h is None:
                        h = parse_dimension_value(rf[kw_h])
        except Exception:
            pass

    return (w, h)


def matches_dimension_filter(
    item: Dict[str, Any],
    width_min: Optional[float] = None,
    width_max: Optional[float] = None,
    height_min: Optional[float] = None,
    height_max: Optional[float] = None,
) -> bool:
    """判定记录是否符合宽高尺寸区间约束。当任一区间边界非空时，缺失尺寸的记录判定为 False。"""
    has_filter = (
        width_min is not None
        or width_max is not None
        or height_min is not None
        or height_max is not None
    )
    if not has_filter:
        return True
    w, h = extract_record_dimensions(item)
    if width_min is not None and (w is None or w < width_min):
        return False
    if width_max is not None and (w is None or w > width_max):
        return False
    if height_min is not None and (h is None or h < height_min):
        return False
    if height_max is not None and (h is None or h > height_max):
        return False
    return True


def drawing_overviews(
    db,
    library_id,
    keyword='',
    deep=False,
    width_min: Optional[float] = None,
    width_max: Optional[float] = None,
    height_min: Optional[float] = None,
    height_max: Optional[float] = None,
):
    safe="CASE WHEN json_valid(metadata_json) THEN metadata_json ELSE '{}' END"
    fields=['id','library_id','agent_run_id','unit_id','version','drawing_no','drawing_title','revision','source_name',
            'source_file_path','derived_file_path','staging_file_path','official_file_path','organized_path','organized_status',
            'file_format','review_status','admission_status','void_status','is_countersigned','section_image_path']
    keys=(
        'admission_group','ledger_admission','extracted_material','material_conflict','material_variants',
        'material_observations','anomaly_flags','integrity_ok','profile_dimensions','manual_confirmed_dimensions'
    )
    pairs=','.join(f"'{key}',json_extract({safe},'$.{key}')" for key in keys)
    evidence=','.join(f"'{key}',json_extract({safe},'$.recognition_evidence.{key}')" for key in
                      ('extracted_material','extracted_title','material_conflict','material_variants','profile_dimensions'))
    projection=f"json_object({pairs},'recognition_evidence',json_object({evidence}))"
    projection=f"json_patch({projection},CASE WHEN COALESCE(json_type({safe},'$.manual_confirmed_material'),'null')!='null' "\
        f"THEN json_object('manual_confirmed_material',json_extract({safe},'$.manual_confirmed_material')) ELSE '{{}}' END)"
    clauses=["library_id=?","admission_status='approved'","void_status='valid'"];params=[library_id]
    if keyword.strip():
        columns=['drawing_no','drawing_title','source_name','source_file_path',
                 f"COALESCE(json_extract({safe},'$.manual_confirmed_material'),json_extract({safe},'$.recognition_evidence.extracted_material'),'')"]
        if deep:columns.append('metadata_json')
        clauses.append('('+' OR '.join(column+' LIKE ?' for column in columns)+')')
        params.extend(['%'+keyword.strip()+'%']*len(columns))
    with db.connect() as conn:
        rows = [dict(row) for row in conn.execute('SELECT '+','.join(fields)+','+projection+
            " AS metadata_json,'{}' AS void_evidence_json FROM drawings WHERE "+' AND '.join(clauses)+' ORDER BY id DESC',params)]

    has_dim_filter = (
        width_min is not None or width_max is not None
        or height_min is not None or height_max is not None
    )
    if has_dim_filter:
        rows = [
            r for r in rows
            if matches_dimension_filter(r, width_min, width_max, height_min, height_max)
        ]
    return rows


def ledger_overviews(
    db,
    import_id,
    material='all',
    deep=False,
    width_min: Optional[float] = None,
    width_max: Optional[float] = None,
    height_min: Optional[float] = None,
    height_max: Optional[float] = None,
):
    fields=['id','import_id','sheet_name','row_index','seq_no','project_no','raw_drawing_no','normalized_drawing_no','drawing_title','material',
            'width_mm','height_mm','profile_type','match_status','has_duplicate_no','has_material_conflict','material_conflict_detail',
            'matched_file_types','section_image_path']
    clauses=['import_id=?'];params=[import_id]
    if material!='all':clauses.append('material=?');params.append(material)
    if deep:fields.append('raw_fields_json')
    with db.connect() as conn:
        rows = [dict(row) for row in conn.execute('SELECT '+','.join(fields)+' FROM ledger_records WHERE '+
            ' AND '.join(clauses)+' ORDER BY row_index,id',params)]

    has_dim_filter = (
        width_min is not None or width_max is not None
        or height_min is not None or height_max is not None
    )
    if has_dim_filter:
        rows = [
            r for r in rows
            if matches_dimension_filter(r, width_min, width_max, height_min, height_max)
        ]
    return rows
