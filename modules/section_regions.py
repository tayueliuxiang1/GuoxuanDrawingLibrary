"""Versioned section regions and read-only adapters for legacy metadata."""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from core.admission import move_no_replace

KEY = "section_regions_v1"


def publish_section_image(temporary, requested):
    """Install this image without replacing an existing published asset."""
    target = Path(requested)
    try:
        move_no_replace(Path(temporary), target)
    except FileExistsError:
        target = target.with_name(f"{target.stem}.{uuid4().hex}{target.suffix}")
        move_no_replace(Path(temporary), target)
    return target


def coordinate_box(coords, space):
    return {"bounds": list(coords), "space": space} if coords is not None and len(coords) == 4 else None


def _fingerprint(*parts):
    data = json.dumps(parts, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _legacy_region(origin, row, descriptor, dimensions, view_path, view_digest):
    crop_path = descriptor.get("path") or (view_path if origin != "AUTO" else None)
    crop_sha = descriptor.get("sha256") or (view_digest if origin != "AUTO" else None)
    if not crop_path and not view_path:
        return None
    kind = descriptor.get("source_kind")
    projection = descriptor.get("region_projection") or {}
    subject_space = "PREVIEW_PIXELS" if kind in ("pdf_scan", "pdf_vector") else "CAD_WCS"
    crop_space = "DISPLAY_SOURCE_PIXELS" if origin != "AUTO" else subject_space
    pixels = projection.get("crop_pixel_bounds")
    crop = (coordinate_box(pixels, "PREVIEW_PIXELS") if pixels else
            coordinate_box(descriptor.get("crop_bbox"), projection.get("crop_space", crop_space)))
    subject = coordinate_box(dimensions.get("subject_bbox") or dimensions.get("section_subject_bbox"),
                             subject_space)
    context = coordinate_box(dimensions.get("scope_bbox"), subject_space)
    fingerprint = _fingerprint(row.get("source_sha256"), origin, crop, crop_sha, str(crop_path or view_path))
    return dict(region_id="legacy-" + fingerprint, region_fingerprint=fingerprint, region_version=0,
                created_at=None, origin=origin, status="LEGACY",
                subject_bbox=subject, context_bbox=context, crop_bbox=crop,
                source_sha256=row.get("source_sha256"), derived_sha256=row.get("derived_sha256"),
                parent_region_id=None, crop_sha256=crop_sha, crop_path=crop_path,
                preview_sha256=descriptor.get("source_preview_sha256"), display_sha256=None,
                legacy_view_path=view_path, legacy_view_digest=view_digest,
                transforms=projection.get("transforms") or [], pdf_rotation=projection.get("pdf_rotation"),
                transform_status=projection.get("status", "UNVERIFIABLE"))


def read_regions(meta, row):
    """The versioned region state is authoritative when present."""
    current = meta.get(KEY)
    if current is not None:
        if current.get("schema_version") != 1:
            raise ValueError("不支持的截面区域版本")
        return copy.deepcopy(current)

    scanned = meta.get("recognition_evidence") or {}
    backup = meta.get("manual_section_backup") or {}
    automatic = backup if meta.get("manual_section_crop") else {
        "section_preview": scanned.get("section_preview"),
        "profile_dimensions": scanned.get("profile_dimensions"),
        "section_image_path": row.get("section_image_path"),
        "preview_sha256": scanned.get("preview_sha256"),
    }
    auto = _legacy_region("AUTO", row, automatic.get("section_preview") or {},
                          automatic.get("profile_dimensions") or {},
                          automatic.get("section_image_path"), automatic.get("preview_sha256"))
    manual = (_legacy_region("MANUAL", row, scanned.get("section_preview") or {},
                             scanned.get("profile_dimensions") or {}, row.get("section_image_path"),
                             scanned.get("preview_sha256"))
              if meta.get("manual_section_crop") else None)
    return dict(schema_version=1, regions=[r for r in (auto, manual) if r],
                active_region_id=(manual or auto or {}).get("region_id"))


def active_region(meta, row):
    try:
        state = read_regions(meta, row)
    except (AttributeError, KeyError, ValueError):
        return None
    return next((region for region in state["regions"] if region["region_id"] == state["active_region_id"]), None)


def cad_crop_transform(region):
    """Compose only a continuous chain from CAD WCS to the stored crop."""
    if not region:
        return None
    import numpy as np

    space = "CAD_WCS"
    matrix = np.eye(3)
    for entry in region.get("transforms") or ():
        if entry.get("from") != space:
            continue
        try:
            step = np.asarray(entry["matrix"], dtype=float)
        except (KeyError, TypeError, ValueError):
            return None
        if (step.shape != (3, 3) or not np.isfinite(step).all()
                or not np.allclose(step[2], (0,0,1)) or abs(np.linalg.det(step)) <= 1e-12):
            return None
        matrix = step @ matrix
        space = entry["to"]
        if space == "CROP_PIXELS":
            return matrix.tolist()
    return None


def cad_display_transform(meta, image_size):
    import math
    from modules.section_preview import frame_preview_bounds

    frame = meta.get("frame_bbox")
    normalized = frame_preview_bounds(meta, image_size)
    if not frame or not normalized:
        return None
    try:
        x1,y1,x2,y2 = [frame[key] for key in ("x1","y1","x2","y2")] if isinstance(frame,dict) else frame
        l,t,r,b = normalized
        width,height = image_size
        if not (x1 < x2 and y1 < y2 and 0 <= l < r <= 1 and 0 <= t < b <= 1):
            return None
        sx, sy = width*(r-l)/(x2-x1), height*(b-t)/(y2-y1)
        if not (math.isfinite(sx) and math.isfinite(sy) and math.isclose(sx,sy,rel_tol=.005)):
            return None
        return [[sx,0,width*l-x1*sx],[0,-sy,height*b+y1*sy],[0,0,1]]
    except (KeyError, TypeError, ValueError):
        return None


def append_crop(state, row, *, bounds, path, crop_sha256, displayed_path=None, display_sha256=None,
                origin=None, subject_bbox=None, context_bbox=None, displayed_file_sha256=None,
                cad_to_display=None):
    """Create one immutable image reference in the current source-image basis."""
    regions = state["regions"]
    active = next((r for r in regions if r["region_id"] == state["active_region_id"]), None)
    parent = next((r for r in reversed(regions) if displayed_path and str(displayed_path) in (
        r.get("crop_path"), r.get("legacy_view_path"),
    )), None)
    if origin is None:
        origin = "CORRECTED" if active and active["origin"] in ("MANUAL", "CORRECTED") else "MANUAL"
    if origin not in ("MANUAL", "CORRECTED", "SUPPLEMENTARY"):
        raise ValueError("人工截面区域来源无效")
    crop_bbox = coordinate_box(bounds, "DISPLAY_SOURCE_PIXELS")
    left, top, _, _ = bounds
    transform = {
        "from": "DISPLAY_SOURCE_PIXELS", "to": "CROP_PIXELS",
        "matrix": [[1, 0, -left], [0, 1, -top], [0, 0, 1]],
    }
    if parent and displayed_file_sha256 and parent.get("crop_sha256") == displayed_file_sha256:
        cad_to_display = cad_crop_transform(parent)
    transforms = ([{"from":"CAD_WCS","to":"DISPLAY_SOURCE_PIXELS","matrix":cad_to_display}]
                  if cad_to_display else [])
    transforms.append(transform)
    region = dict(
        region_id=uuid4().hex,
        region_fingerprint=_fingerprint(row.get("derived_sha256"), crop_bbox, crop_sha256,
                                        display_sha256, subject_bbox, context_bbox),
        region_version=max((r["region_version"] for r in regions), default=0) + 1,
        origin=origin, created_at=datetime.now(timezone.utc).isoformat(), status="VERIFIED_CROP",
        parent_region_id=parent["region_id"] if parent else None,
        subject_bbox=subject_bbox, context_bbox=context_bbox, crop_bbox=crop_bbox,
        source_sha256=row.get("source_sha256"), derived_sha256=row.get("derived_sha256"),
        preview_sha256=(parent.get("preview_sha256") if parent else None),
        crop_sha256=crop_sha256, crop_path=str(path), display_sha256=display_sha256,
        transforms=transforms, transform_status="RESOLVED" if cad_to_display else "LOCAL_PIXELS_ONLY",
    )
    regions.append(region)
    if origin != "SUPPLEMENTARY":
        state["active_region_id"] = region["region_id"]
    return region


def restore_automatic_region(state):
    auto = next((region for region in reversed(state["regions"]) if region["origin"] == "AUTO"), None)
    if auto is None:
        raise ValueError("缺少可核实的自动截面区域")
    state["active_region_id"] = auto["region_id"]
    return auto

