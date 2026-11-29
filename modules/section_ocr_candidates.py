"""Recognize review-only linear dimension candidates in a frozen section image."""

import math
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from importlib.resources import files

from modules.ocr_engine import map_bbox_from_rot90, map_polygon_from_rot90
from modules.pdf_section_geometry import profile_mask, scan_lines
from modules.profile_dimensions import _ANNOTATION
from modules.section_preview import _normalize_dimension_text


def _nominal(text):
    from modules.profile_dimensions import _dimension_text

    raw = _dimension_text(text)
    # Parse signed stacked tolerances before scan normalization turns a plus
    # followed by a small decimal into a symmetric tolerance.
    for label in (raw, _normalize_dimension_text(raw)):
        if '/' in label and not any(sign in label for sign in '+-'):
            continue
        match = _ANNOTATION.fullmatch(label)
        if match and match['nominal'] != '<>':
            value = float(match['nominal'])
            return value if math.isfinite(value) and value > 0 else None
    return None


def _axis(box, lines, size):
    x1, y1, x2, y2 = box
    center = ((x1 + x2) / 2, (y1 + y2) / 2)
    extent = (max(x2 - x1, 1), max(y2 - y1, 1))
    possible = {}
    for kind, line in lines:
        axis = 0 if kind == 'width_mm' else 1
        cross = 1 - axis
        if extent[axis] < extent[cross] * .8:
            continue
        start, end = sorted((line[axis], line[axis + 2]))
        span = end - start
        if span < max(min(size) * .035, extent[axis] * .9):
            continue
        if not start - span * .12 <= center[axis] <= end + span * .12:
            continue
        distance = abs((line[cross] + line[cross + 2]) / 2 - center[cross])
        if not extent[cross] * .4 <= distance <= max(min(size) * .015, extent[cross] * 1.5):
            continue
        rank = distance / extent[cross]
        possible[kind] = min(possible.get(kind, math.inf), rank)
    ranked = sorted(possible, key=possible.get)
    if ranked and (len(ranked) == 1 or possible[ranked[1]] - possible[ranked[0]] >= .45):
        return ranked[0]
    return None


def recognize_candidates(image, engine, *, evidence=None, image_sha256=None):
    """Return an ordered list, with coordinates in the unrotated crop."""
    import numpy as np
    from modules.ocr_engine import suppress_red_stamps

    mask = profile_mask(image)
    lines = scan_lines(mask)
    rgb, _ = suppress_red_stamps(image)
    candidates = []
    model_version = None
    if evidence is not None:
        from modules.ocr_engine import LocalOcrEngine
        if isinstance(engine, LocalOcrEngine):
            try:
                package = 'rapidocr_onnxruntime'
                config = files(package).joinpath('config.yaml').read_text(encoding='utf-8')
                import yaml
                models = yaml.safe_load(config)
                model_names = [models[key]['model_path'].split('/')[-1] for key in ('Det','Rec')]
                model_version = 'rapidocr-onnxruntime/' + version('rapidocr-onnxruntime') + ':' + '+'.join(model_names)
            except (PackageNotFoundError, OSError, KeyError, TypeError):
                pass
    for rotation in ((0, 90, 180, 270) if evidence is not None else (0, 90, 270)):
        pixels = np.ascontiguousarray(np.rot90(rgb, k=rotation // 90))
        for line in engine.recognize_image(pixels, rotation=rotation, use_angle_cls=False):
            value = _nominal(line.text)
            if evidence is None and (value is None or line.confidence < .55):
                continue
            box = map_bbox_from_rot90(line.bbox, rotation, *image.size)
            polygon = map_polygon_from_rot90(getattr(line, 'polygon', None), rotation, *image.size)
            extra = {}
            if evidence is not None:
                evidence_id = sha256(repr((image_sha256, rotation, line.text, box, polygon)).encode()).hexdigest()
                angle = (math.degrees(math.atan2(polygon[1][1]-polygon[0][1], polygon[1][0]-polygon[0][0]))
                         if polygon and len(polygon) == 4 else None)
                evidence.append(dict(evidence_id=evidence_id, text=line.text, bbox=box,
                                     polygon=polygon, rotation=angle, rotation_pass=rotation,
                                     confidence=line.confidence, image_sha256=image_sha256,
                                     model_version=model_version, preprocess_version='red-stamp-mask-v1'))
                extra = dict(evidence_refs=[evidence_id], polygon=polygon, rotation=angle)
            if value is None or not .55 <= line.confidence <= 1 or box[2] <= box[0] or box[3] <= box[1]:
                continue
            axis = _axis(box, lines, image.size)
            candidates.append(dict(value=value, text=line.text, bbox=box, axis=axis,
                                   confidence=line.confidence, **extra))
    if evidence is not None:
        for item in candidates:
            box = item["bbox"]
            for complete in candidates:
                outer = complete["bbox"]
                if (complete["value"] != item["value"] and len(complete["text"])>len(item["text"])
                        and item["text"].strip() in complete["text"]
                        and (any(sign in complete["text"] for sign in "+±/") or "^" in complete["text"])
                        and all(outer[i]-2<=box[i] for i in (0,1))
                        and all(outer[i]+2>=box[i] for i in (2,3))):
                    item["rejection_reason"] = "PARTIAL_LABEL"
                    break
    # Multiple rotations can read one label. Conflicting reads of the same
    # spot are kept for review, but cannot become the default recommendation.
    result = []
    for item in sorted(candidates, key=lambda item: -item['confidence']):
        box = item['bbox']
        nearby = [other for other in result if _same_label(box, other['bbox'])]
        if any(item['value'] != other['value'] for other in nearby):
            item['axis'] = None
            for other in nearby:
                other['axis'] = None
                if evidence is not None:
                    other.setdefault('rejection_reason', 'CANDIDATE_CONFLICT')
            if evidence is not None:
                item.setdefault('rejection_reason', 'CANDIDATE_CONFLICT')
        duplicate = next((other for other in nearby if item['value'] == other['value']), None)
        if duplicate is None:
            result.append(item)
        elif evidence is not None:
            duplicate['evidence_refs'] += item['evidence_refs']
    return sorted(result, key=lambda item: -item['value'])


def _same_label(first, second):
    intersection = (max(0, min(first[2], second[2]) - max(first[0], second[0]))
                    * max(0, min(first[3], second[3]) - max(first[1], second[1])))
    areas = [(rect[2] - rect[0]) * (rect[3] - rect[1]) for rect in (first, second)]
    return intersection >= .55 * max(areas)
