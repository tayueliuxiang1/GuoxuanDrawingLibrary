import pytest

from modules.dimension_standardization import normalize_dimension


def evidence(text="<>", kind="DEFAULT_MEASUREMENT", units=0, measurement=50,
             observed=None, **overrides):
    style = dict(DIMLFAC=1, DIMRND=0, DIMDEC=2, DIMLUNIT=2, DIMPOST="", DIMALT=0)
    style.update(overrides)
    return dict(
        evidence_id="native-evidence", dimtype=0, block_path=[], instance_issues=[],
        units={"raw": units},
        text={"override_raw": text, "override_kind": kind, "display_text": observed},
        measurement={"stored": measurement, "computed": measurement},
        style={"parameters": {k: {"effective": v, "status": "RESOLVED"} for k, v in style.items()}},
    )


@pytest.mark.parametrize(("raw", "expected"), [(0, "DEFAULT_MM"), (None, "DEFAULT_MM"), (4, "DECLARED_MM")])
def test_mm_and_default_geometry_units(raw, expected):
    normalized = normalize_dimension(evidence(units=raw))
    assert normalized["geometry_unit_source"] == expected
    assert normalized["status"] == "RECONSTRUCTED"
    assert normalized["display_mm"] == normalized["geometry_measurement_mm"] == 50


def test_verified_inches_and_explicit_mm_override_are_converted_once():
    rec = evidence(text="25.4 mm", kind="EXPLICIT", units=1, measurement=1)
    n = normalize_dimension(rec, verified_geometry_unit=1)
    assert n["display_mm"] == n["geometry_measurement_mm"] == pytest.approx(25.4)
    assert n["conversion_factor_mm"] == 1
    assert n["conflict"] is None
    assert normalize_dimension(evidence(units=1, measurement=1))["failure_reason"] == "UNIT_UNRESOLVED"
    n = normalize_dimension(evidence(units=1, measurement=1), verified_geometry_unit=1)
    assert n["display_mm"] == pytest.approx(25.4)


def test_geometry_claim_and_display_suffix_conflict():
    rec = evidence(text="50mm", kind="EXPLICIT", units=1)
    n = normalize_dimension(rec, verified_geometry_unit=4)
    assert n["display_mm"] == 50 and n["conflict"] == "UNIT_CONFLICT"
    assert n["failure_reason"] == "UNIT_UNRESOLVED"
    assert normalize_dimension(rec, verified_display_unit=1)["conflict"] == "DISPLAY_UNIT_CONFLICT"


@pytest.mark.parametrize(("text", "kind"), [("<>", "DEFAULT_MEASUREMENT"), ("", "EMPTY"), (None, "ABSENT")])
def test_effective_dimlfac_and_rounding_are_independent_of_physical_units(text, kind):
    n = normalize_dimension(evidence(text, kind, measurement=12.24, DIMLFAC=2, DIMRND=.5,
                                     DIMDEC=1, DIMPOST="<> mm"))
    assert n["reconstructed_text"] == "24.5 mm"
    assert n["geometry_measurement_mm"] == 12.24
    assert n["styled_measurement"] == n["display_mm"] == 24.5 and n["conflict"] is None
    bad = normalize_dimension(evidence(DIMLFAC=2))
    assert bad["display_mm"] is None and bad["failure_reason"] == "UNIT_UNRESOLVED"


def test_nominal_and_stacked_tolerances_are_separate():
    n = normalize_dimension(evidence(r'<>{\H0.7x;\S+0.4^-0.2;}', "MEASUREMENT_TEMPLATE"))
    assert n["display_mm"] == 50
    assert n["tolerance_mm"] == {"upper": .4, "lower": -.2}
    bad = normalize_dimension(evidence(r'<>\S+0.4^未知;', "MEASUREMENT_TEMPLATE"))
    assert bad["display_mm"] is None and bad["failure_reason"] == "TOLERANCE_UNRESOLVED"


def test_explicit_override_wins_in_coherent_conflict_without_calling_it_cad_verified():
    n = normalize_dimension(evidence("51 mm", "EXPLICIT", observed="51 mm"))
    assert n["display_mm"] == 51
    assert n["conflict"] == "DISPLAY_MEASUREMENT_CONFLICT"
    assert n["styled_measurement"] == 50
    assert n["status"] == "OBSERVED_DXF_PICTURE" and n["cad_actual_text"] is None


def test_alternate_dimension_is_not_a_second_primary_candidate():
    n = normalize_dimension(evidence(DIMALT=1, DIMALTF=1/25.4, DIMALTD=2, DIMALTRND=0,
                                     DIMALTU=2, DIMAPOST="[<> in]"))
    assert n["display_mm"] == 50
    assert n["alternate_display"] == {"status": "RECONSTRUCTED", "text": "[1.97 in]", "raw": 1.97}


def test_uncertain_block_and_unsupported_style_keep_values_unverifiable():
    rec = evidence()
    rec["instance_issues"].append("non_uniform_scale")
    assert normalize_dimension(rec)["failure_reason"] == "INSUFFICIENT_EVIDENCE"
    assert normalize_dimension(evidence(DIMLUNIT=4))["display_mm"] is None

