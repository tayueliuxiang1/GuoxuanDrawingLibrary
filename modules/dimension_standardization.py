"""Isolated CAD dimension normalization. Production recommendations are unchanged."""
from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from ezdxf import units

from modules.profile_dimensions import _dimension_text

_NUM = r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
_BOUND = rf"(?:[+-]\s*{_NUM}|0(?:\.0+)?)"
_SUFFIXES = {"mm": 4, "毫米": 4, "cm": 5, "厘米": 5, "m": 6, "米": 6,
             "in": 1, "英寸": 1, "ft": 2, "英尺": 2}
_FORMAT = re.compile(
    rf"(?P<value>{_NUM})(?:\s*±\s*(?P<symmetric>{_NUM})"
    rf"|\s*(?P<upper>{_BOUND})\s*[\^/#]\s*(?P<lower>{_BOUND}))?"
    rf"\s*(?P<unit>{'|'.join(_SUFFIXES)})?", re.I,
)


def _scalar(value):
    try:
        val = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def _factor(code):
    # DXF's unit table stores approximations for some customary units.
    exact = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0}
    if code in exact:
        return exact[code]
    try:
        factor = float(units.conversion_factor(code, 4))
    except (KeyError, ValueError, TypeError, IndexError, ZeroDivisionError):
        return None
    return factor if math.isfinite(factor) and factor > 0 else None


def _parsed(text, decimal_separator=None):
    normalized = _dimension_text(text)
    if decimal_separator == 44:
        normalized = re.sub(r"(?<=\d),(?=\d)", ".", normalized)
    match = _FORMAT.fullmatch(normalized.strip())
    if not match:
        return None
    parts = match.groupdict()
    upper = _scalar(parts["upper"].replace(" ", "")) if parts["upper"] else None
    lower = _scalar(parts["lower"].replace(" ", "")) if parts["lower"] else None
    if parts["symmetric"]:
        upper = _scalar(parts["symmetric"])
        lower = -upper if upper is not None else None
    return (_scalar(parts["value"]), _SUFFIXES.get((parts["unit"] or "").lower()), upper, lower)


def _geometry_unit(header, verified_geometry_unit):
    declared = header.get("raw")
    if verified_geometry_unit is not None:
        if declared not in (None, 0, verified_geometry_unit):
            return None, "UNIT_CONFLICT"
        return verified_geometry_unit, "VERIFIED_GEOMETRY_UNIT"
    if declared in (None, 0, 4):
        return 4, "DEFAULT_MM" if declared != 4 else "DECLARED_MM"
    # INSUNITS is an insertion unit. A non-mm code alone cannot prove model scale.
    return None, "UNIT_UNRESOLVED"


def _round_number(value, precision, increment):
    if not isinstance(precision, int) or not 0 <= precision <= 8 or increment < 0:
        return None
    try:
        number = Decimal(str(value))
        step = Decimal(str(increment))
        if step:
            number = (number / step).quantize(Decimal(1), rounding=ROUND_HALF_UP) * step
        field = number.quantize(Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP)
        return float(field), format(field, "f")
    except (InvalidOperation, ValueError, OverflowError):
        return None


def _effective(record):
    return {k: value["effective"] for k, value in record.get("style", {}).get("parameters", {}).items()
            if value.get("status") == "RESOLVED"}


def _effective_number(computed, p):
    if computed is None or p.get("DIMLUNIT") != 2:
        return None
    scale, step = _scalar(p.get("DIMLFAC")), _scalar(p.get("DIMRND"))
    if scale is None or scale <= 0 or step is None:
        return None
    return _round_number(computed * scale, p.get("DIMDEC"), step)


def normalize_dimension(record, *, verified_geometry_unit=None, verified_display_unit=None):
    """Resolve only evidenced semantics and keep source measurements independent."""
    native = record["text"]
    measure = record["measurement"]
    parameters = _effective(record)
    geometry_code, geometry_status = _geometry_unit(record["units"], verified_geometry_unit)
    geometry_factor = _factor(geometry_code)
    is_linear = record["dimtype"] in (0, 1)
    native_measure = _scalar(measure.get("computed")) if is_linear else None
    s = _scalar(measure.get("stored")) if is_linear else None
    # Raw measurements in blocks are local, so do not compare them to an
    # instance's display without confirming the measurement space.
    contextual_measure = native_measure if not record["block_path"] else None
    effective = _effective_number(contextual_measure, parameters)
    result = dict(schema=1, evidence_id=record.get("evidence_id"), status="UNVERIFIABLE",
                  failure_reason=None, cad_actual_text=None,
                  saved_observed_text=native.get("display_text"), reconstructed_text=None,
                  original_override=native.get("override_raw"),
                  geometry_unit=geometry_code, geometry_unit_source=geometry_status,
                  geometry_factor_mm=geometry_factor, original_unit=record["units"],
                  measurement_stored=measure.get("stored"), measurement_computed=measure.get("computed"),
                  measurement_stored_mm=s * geometry_factor if s is not None and geometry_factor else None,
                  geometry_measurement_mm=(native_measure * geometry_factor
                                           if native_measure is not None and geometry_factor else None),
                  styled_measurement=effective[0] if effective else None,
                  display_source=None, display_raw=None, display_unit=None, conversion_factor_mm=None,
                  display_mm=None, tolerance_mm=None, alternate_display=None, conflict=None)
    if not is_linear or native["override_kind"] == "SUPPRESSED" or record.get("instance_issues"):
        return dict(result, failure_reason="INSUFFICIENT_EVIDENCE")

    source = native.get("display_text")
    raw = native.get("override_raw")
    explicit = native["override_kind"] == "EXPLICIT"
    observed = _parsed(source, parameters.get("DIMDSEP")) if source else None
    if observed:
        parsed = observed
        origin = "OBSERVED_DXF_PICTURE"
    elif explicit:
        parsed = _parsed(raw, parameters.get("DIMDSEP"))
        origin = "EXPLICIT_OVERRIDE"
    elif effective:
        post = parameters.get("DIMPOST") or "<>"
        template = raw if native["override_kind"] == "MEASUREMENT_TEMPLATE" else post
        if template.count("<>") != 1:
            return dict(result, failure_reason="INSUFFICIENT_EVIDENCE")
        result["reconstructed_text"] = template.replace("<>", effective[1])
        parsed = _parsed(result["reconstructed_text"])
        origin = "RECONSTRUCTED_STYLE"
        if parameters.get("DIMLIM"):
            return dict(result, failure_reason="TOLERANCE_UNRESOLVED")
        if parameters.get("DIMTOL") and parsed and parsed[2] is None:
            upper, lower = _scalar(parameters.get("DIMTP")), _scalar(parameters.get("DIMTM"))
            if upper is None or lower is None:
                return dict(result, failure_reason="TOLERANCE_UNRESOLVED")
            parsed = (*parsed[:2], upper, -abs(lower))
    else:
        return dict(result, failure_reason="INSUFFICIENT_EVIDENCE")
    if not parsed or parsed[0] is None:
        return dict(result, failure_reason="TOLERANCE_UNRESOLVED")

    nominal, suffix, upper, lower = parsed
    if suffix is not None and verified_display_unit not in (None, suffix):
        return dict(result, failure_reason="UNIT_UNRESOLVED", conflict="DISPLAY_UNIT_CONFLICT")
    display_code = suffix or verified_display_unit
    if display_code is None:
        if explicit:
            display_code = 4
        elif parameters.get("DIMLFAC") == 1:
            display_code = geometry_code
    factor = _factor(display_code)
    if factor is None:
        return dict(result, failure_reason="UNIT_UNRESOLVED", display_raw=nominal,
                    conflict=geometry_status if geometry_status == "UNIT_CONFLICT" else None)
    status = "OBSERVED_DXF_PICTURE" if origin == "OBSERVED_DXF_PICTURE" else "RECONSTRUCTED"
    result.update(status=status, display_source=origin, display_raw=nominal, display_unit=display_code,
                  conversion_factor_mm=factor, display_mm=nominal * factor)
    if upper is not None and lower is not None:
        result["tolerance_mm"] = {"upper": upper * factor, "lower": lower * factor}

    if geometry_status == "UNIT_CONFLICT":
        result.update(conflict="UNIT_CONFLICT", failure_reason="UNIT_UNRESOLVED")
    elif effective and geometry_factor:
        # Apply style before comparing only if display-unit semantics are known.
        styled_code = verified_display_unit
        post = parameters.get("DIMPOST") or ""
        styled_value = _parsed(post.replace("<>", effective[1])) if post else None
        if styled_value and styled_value[1] is not None:
            styled_code = styled_value[1]
        if styled_code is None and parameters.get("DIMLFAC") == 1:
            styled_code = geometry_code
        styled_factor = _factor(styled_code)
        if styled_factor is not None and not math.isclose(nominal * factor,
                effective[0] * styled_factor, rel_tol=1e-9, abs_tol=1e-8):
            result.update(conflict="DISPLAY_MEASUREMENT_CONFLICT", failure_reason="CANDIDATE_CONFLICT")

    if parameters.get("DIMALT"):
        alt_factor = _scalar(parameters.get("DIMALTF"))
        alt_increment = _scalar(parameters.get("DIMALTRND"))
        alternate = (_round_number(effective[0] * alt_factor, parameters.get("DIMALTD"), alt_increment)
                     if effective and alt_factor is not None and alt_factor > 0 and alt_increment is not None
                     and parameters.get("DIMALTU") == 2 else None)
        alt_post = parameters.get("DIMAPOST") or "[<>]"
        result["alternate_display"] = (dict(status="RECONSTRUCTED",
                                             text=alt_post.replace("<>", alternate[1]), raw=alternate[0])
                                       if alternate and alt_post.count("<>") == 1
                                       else dict(status="UNVERIFIABLE"))
    return result

