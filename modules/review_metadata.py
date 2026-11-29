"""对当前选中记录的旧识别缓存补读；不修改原图，不批量重扫。"""
import json
from functools import lru_cache
from pathlib import Path

from modules.drawing_identity import extract_title_block_metadata


def suggested_attribute_number(row, meta):
    """Show the unique model number as a suggestion without changing status."""
    from modules.cad_parser import ATTRIBUTE_SHEET_METHOD
    frame = meta.get("frame_bbox")
    if (row.get("review_status") != "pending_review" or not isinstance(frame, dict)
            or frame.get("detection_method") != ATTRIBUTE_SHEET_METHOD):
        return ""
    evidence = meta.get("recognition_evidence") or {}
    if evidence.get("conflict") or "duplicate_no" in (meta.get("anomaly_flags") or []):
        return ""
    candidates = {
        candidate.get("normalized_value")
        for candidate in (meta.get("candidates") or [])
        if isinstance(candidate, dict) and candidate.get("source_type") == "cad_attribute"
        and candidate.get("track") == "structured"
        and candidate.get("code_level") == "full_drawing_no"
        and candidate.get("normalized_value")
    }
    top = evidence.get("top_candidate_no")
    return top if top and candidates == {top} else ""


@lru_cache(maxsize=32)
def _dimensions(path, digest, stamp, frame, title, title_is_hint=False, layout="Model"):
    from modules.profile_dimensions import analyze
    return analyze(path,layout_name=layout,frame=frame,clip=frame,title=title,title_is_hint=title_is_hint)


def enrich(row, meta):
    meta=dict(meta);ev=dict(meta.get('recognition_evidence') or {})
    texts=ev.get('raw_native_texts') or ev.get('raw_texts_preserved') or []
    recovered=extract_title_block_metadata(texts)
    for key in ('extracted_title','extracted_material'):
        if not ev.get(key) and recovered.get(key):ev[key]=recovered[key]
    if recovered.get('extracted_material') and not ev.get('material_variants'):
        for key in ('material_variants','material_canonical_variants','material_conflict'):
            ev[key]=recovered[key]
        ev['material_missing']=False
    dimensions = ev.get('profile_dimensions') or {}
    # 旧证据未记录选中的尺寸实体，可能来自整张源总图；仅对当前选中图纸安全补读。
    from modules.profile_dimensions import DIMENSION_RULE
    if (dimensions.get('dimension_rule')!=DIMENSION_RULE or not dimensions.get('subject_verified')) and row.get('file_format') in ('dwg','dxf'):
        frame=meta.get('frame_bbox') or {}
        title=meta.get('title_block_bbox')
        from modules.profile_subject import confirmed_title_grid
        title_is_hint=not confirmed_title_grid(ev.get('title_block_grid'))
        layout=dimensions.get('layout') or 'Model' 
        from core.file_cache import display_sha256
        current=Path(row.get('official_file_path') or row.get('staging_file_path') or row.get('derived_file_path') or '')
        if current.is_file() and row.get('derived_sha256') and display_sha256(current)!=row['derived_sha256']:
            ev['profile_dimensions']={**dimensions,'subject_verified':False,'reason':'当前拆分文件已变化，需重新识别'}
            meta['recognition_evidence']=ev
            return meta
        box=tuple(frame[key] for key in ('x1','y1','x2','y2')) if isinstance(frame,dict) and frame else tuple(frame) if frame else None
        # 优先使用旧识别证据中精确记录并有哈希绑定的 DXF，不依赖批次只能含一张源图。
        exact=Path(str(dimensions.get('source_path') or ''))
        try:
            geometry=None
            if exact.suffix.lower()=='.dxf' and exact.is_file() and display_sha256(exact)==dimensions.get('source_sha256'):
                geometry=exact
            elif row.get('file_format')=='dxf' and current.is_file() and row.get('derived_sha256')==display_sha256(current):
                geometry=current
            if geometry is not None:
                ev['profile_dimensions']=_dimensions(str(geometry),display_sha256(geometry),geometry.stat().st_mtime_ns,
                    box,tuple(title) if title else None,title_is_hint,layout)
                meta['recognition_evidence']=ev
                return meta
        except (OSError,ValueError,KeyError,TypeError):pass
        run=Path(str(meta.get('sandbox_run_dir') or ''))
        # 旧 DWG 缓存没有来源映射：只接受批次内唯一 DWG 源和唯一既有 DXF。
        manifest=run/'recognition_results.json'
        if frame and title and manifest.is_file():
            try:
                units=json.loads(manifest.read_text(encoding='utf-8')).get('units',[])
                sources={u.get('source_sha256') for u in units if u.get('file_format')=='dwg'}
                cache=run/'_staging/dxf_cache'
                paths=list(cache.glob('*.dxf')) if cache.is_dir() else []
                if sources=={row.get('source_sha256')} and len(paths)==1:
                    from core.file_cache import display_sha256
                    source=Path(row['source_file_path'])
                    if source.is_file() and display_sha256(source)==row['source_sha256']:
                        box=tuple(frame[k] for k in ('x1','y1','x2','y2'))
                        ev['profile_dimensions']=_dimensions(str(paths[0]),display_sha256(paths[0]),
                            paths[0].stat().st_mtime_ns,box,tuple(title),title_is_hint,layout)
            except (OSError,ValueError,KeyError,TypeError):
                pass  # 不猜缓存来源，保留待核对原因。
    meta['recognition_evidence']=ev
    return meta
