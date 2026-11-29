"""Opt-in DIMENSION evidence and legacy compatibility."""
import json
import shutil
from pathlib import Path

import ezdxf
import pytest
from ezdxf.math import Matrix44, Vec3

from core.hashing import sha256_file
from modules.profile_dimensions import _dimension_units, analyze, for_ledger


def _record(layout, *, text, render=False, style="Standard", override=None):
    dimension = layout.add_linear_dim(
        base=(0, -8), p1=(0, 0), p2=(50, 0), angle=0,
        dimstyle=style, text=text, override=override,
    )
    if render:
        dimension.render()
    dimension.commit()
    return dimension.dimension


def _capture(doc, tmp_path, layout="Model", *, empty_override_handle=None):
    path = tmp_path / "evidence.dxf"
    doc.saveas(path)
    if empty_override_handle:
        # ezdxf omits the optional empty code 1 on export. Emit it explicitly
        # to distinguish an authored empty override from an absent DXF tag.
        lines = path.read_text(encoding="utf-8").splitlines()
        tags = [(int(lines[i]), lines[i + 1]) for i in range(0, len(lines), 2)]
        index = tags.index((5, empty_override_handle))
        assert tags[index - 1] == (0, "DIMENSION")
        end = next(i for i in range(index + 1, len(tags)) if tags[i][0] == 0)
        assert all(code != 1 for code, _ in tags[index:end])
        text_slot = next(i + 1 for i in range(index, end) if tags[i][0] == 70)
        tags.insert(text_slot, (1, ""))
        path.write_text("".join(f"{code:>3}\n{value}\n" for code, value in tags), encoding="utf-8")
    original_hash = sha256_file(path)
    observed = analyze(path, layout, include_dimension_evidence=True)
    evidence = observed.pop("dimension_evidence_v1")
    assert observed == analyze(path, layout)
    assert "dimension_evidence_v1" not in analyze(path, layout)
    assert evidence["source_sha256"] == sha256_file(path) == original_hash
    json.dumps(evidence, allow_nan=False)
    return evidence, observed


@pytest.mark.parametrize(("override_text", "kind", "display_status"), [
    ("<>", "DEFAULT_MEASUREMENT", "OBSERVED_SAVED_BLOCK"),
    ("", "EMPTY", "OBSERVED_SAVED_BLOCK"),
    (" ", "SUPPRESSED", "SUPPRESSED"),
    ("77", "EXPLICIT", "OBSERVED_SAVED_BLOCK"),
    (r"<>{\H0.7x;\S+0.4^+0.2;}", "MEASUREMENT_TEMPLATE", "UNVERIFIABLE"),
    (None, "ABSENT", "UNVERIFIABLE"),
])
def test_text_preserves_native_and_observed_values(tmp_path, override_text, kind, display_status):
    doc = ezdxf.new()
    msp = doc.modelspace()
    entity = _record(msp, text=override_text or "",
                     render=display_status == "OBSERVED_SAVED_BLOCK")
    if override_text is None:
        entity.dxf.discard("text")
    entity.dxf.actual_measurement = 49.8
    evidence, _ = _capture(doc, tmp_path, empty_override_handle=entity.dxf.handle if override_text == "" else None)
    assert not evidence["diagnostics"], evidence
    record, = evidence["dimensions"]
    assert record["handle"] == entity.dxf.handle
    assert record["dimtype"] == 0
    assert record["dimtype_raw"] == entity.dxf.dimtype
    assert (record["layout"], record["layer"]) == ("Model", "0")
    assert record["source_sha256"] == evidence["source_sha256"]
    assert record["geometry"]["points"]["defpoint3"] == {
        "value": [50, 0, 0], "coordinate_system": "WCS",
    }
    assert record["geometry"]["line"]["angle"] == 0
    assert record["measurement"]["stored"] == 49.8
    assert record["measurement"]["computed"] == 50
    text = record["text"]
    assert (text["override_raw"], text["override_kind"]) == (override_text, kind)
    assert text["display_status"] == display_status
    if override_text == "77":
        assert text["display_text"] == "77"
    if display_status != "OBSERVED_SAVED_BLOCK":
        assert text["display_text"] is None


def test_style_and_actual_measurement_sources(tmp_path):
    # ezdxf's R2007+ DIMSTYLE exporter omits DIMPOST. Use a format that
    # persists the real base-style tag as well as the entity's DSTYLE.
    doc = ezdxf.new("R2004")
    base = {"dimlfac": 2, "dimrnd": .5, "dimdec": 3, "dimpost": "<> mm", "dimzin": 8}
    doc.dimstyles.new("EvidenceStyle", dxfattribs=dict(base))
    entity = _record(doc.modelspace(), text="<>", style="EvidenceStyle",
                     override={"dimlfac": 4, "dimdec": 1})
    entity.dxf.discard("actual_measurement")
    evidence, _ = _capture(doc, tmp_path)
    item, = evidence["dimensions"]
    style = item["style"]
    assert style["name"] == style["resolved_name"] == "EvidenceStyle"
    assert style["entity_overrides"] == {"dimlfac": 4.0, "dimdec": 1}
    assert style["raw_dstyle_tags"]
    assert item["measurement"]["stored"] is None
    assert item["measurement"]["computed"] == 50
    for key, original in base.items():
        param = style["parameters"][key.upper()]
        has_override = key in style["entity_overrides"]
        assert param["raw"] == original
        assert param["effective"] == style["entity_overrides"].get(key, original)
        assert param["has_override"] == has_override
        assert param["source"] == ("ENTITY_OVERRIDE" if has_override else "DIMSTYLE")
        assert param["status"] == "RESOLVED"


@pytest.mark.parametrize(("raw", "expected", "presence"), [
    (None, "DEFAULT_MM", "MISSING"), (0, "DEFAULT_MM", "DECLARED"),
    (4, "EXPLICIT_MM", "DECLARED"), (1, "EXPLICIT_OTHER_UNIT", "DECLARED"),
])
def test_unit_header_provenance(raw, expected, presence):
    doc = ezdxf.new()
    if raw is None:
        del doc.header["$INSUNITS"]
    else:
        doc.header["$INSUNITS"] = raw
    record = _dimension_units(doc)
    assert (record["raw"], record["status"], record["presence"]) == (raw, expected, presence)
    assert record["source"] == ("MISSING" if raw is None else "DXF_HEADER")


def test_nested_blocks_and_minsert_are_separate_native_instances(tmp_path):
    doc = ezdxf.new()
    inner = doc.blocks.new("INNER")
    dimension = _record(inner, text="77", render=True)
    outer = doc.blocks.new("OUTER")
    child = outer.add_blockref("INNER", (4, 5), dxfattribs={"rotation": 90})
    array = doc.modelspace().add_blockref("OUTER", (100, 10))
    array.grid(size=(2, 2), spacing=(30, 60))
    evidence, _ = _capture(doc, tmp_path)
    instances = evidence["dimensions"]
    assert not evidence["diagnostics"]
    assert len(instances) == 4
    positions = set()
    for index, row in enumerate(instances):
        assert row["handle"] == dimension.dxf.handle
        assert row["owner_block"] == "INNER"
        assert row["geometry"]["native_space"] == "BLOCK_DEFINITION"
        parent, nested = row["block_path"]
        assert parent["insert_handle"] == array.dxf.handle
        assert parent["declared_array"] == [2, 2]
        assert parent["array_index"] == index
        assert (parent["array_row"], parent["array_column"]) == divmod(index, 2)
        assert nested["insert_handle"] == child.dxf.handle
        assert nested["block_name"] == "INNER"
        transform = Matrix44([cell for line in parent["block_to_parent_matrix"] for cell in line])
        positions.add(tuple(transform.transform(Vec3())))
    assert positions == {(100, 10, 0), (100, 40, 0), (160, 10, 0), (160, 40, 0)}
    assert len({record["evidence_id"] for record in instances}) == 4
    first = instances[0]["geometry"]
    assert first["layout_points"]["defpoint2"] == pytest.approx([104, 15, 0])
    assert first["layout_points"]["defpoint3"] == pytest.approx([104, 65, 0])
    assert first["layout_direction"] == pytest.approx([0, 1, 0])


def test_unsupported_block_keeps_partial_raw_evidence(tmp_path):
    doc = ezdxf.new()
    frame = doc.blocks.new("FRAME")
    _record(frame, text="77", render=True)
    doc.modelspace().add_blockref("FRAME", (0, 0), dxfattribs={"xscale": 2})
    missing = doc.modelspace().add_blockref("ABSENT", (0, 0))
    evidence, _ = _capture(doc, tmp_path)
    item, = evidence["dimensions"]
    assert item["instance_status"] == "UNVERIFIABLE"
    assert "non_uniform_scale" in item["instance_issues"]
    assert item["text"]["display_status"] == "UNVERIFIABLE"
    assert item["text"]["override_raw"] == "77"
    assert any(d["reason"] == "missing_or_external_block" and
               d["block_path"][-1]["insert_handle"] == missing.dxf.handle
               for d in evidence["diagnostics"])


def test_paper_space_collects_raw_evidence_without_recommendation(tmp_path):
    doc = ezdxf.new()
    paper = doc.layout("Layout1")
    _record(paper, text="50")
    evidence, old = _capture(doc, tmp_path, "Layout1")
    assert len(evidence["dimensions"]) == 1
    assert evidence["dimensions"][0]["geometry"]["native_space"] == "PAPER_SPACE"
    assert (old["width_mm"], old["height_mm"]) == (None, None)


def test_legacy_dimension_contract_is_unchanged_for_direct_dxf(tmp_path):
    doc = ezdxf.new()
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (50, 0), (50, 40), (0, 40)], close=True)
    _record(msp, text="50")
    msp.add_linear_dim(base=(-8, 0), p1=(0, 0), p2=(0, 40), angle=90, text="40")
    evidence, legacy = _capture(doc, tmp_path)
    assert len(evidence["dimensions"]) == 2
    assert (legacy["width_mm"], legacy["height_mm"]) == (50, 40)
    original = {"recognition_evidence": {"profile_dimensions": legacy}}
    extended = {"recognition_evidence": {
        "profile_dimensions": legacy, "dimension_evidence_v1": evidence,
    }}
    assert for_ledger(extended) == for_ledger(original)


def test_real_dwg_derived_dxf_read_only(tmp_path):
    root = Path(__file__).resolve().parents[2]
    cached = sorted((root / "sandbox/r3_baseline/dxf_cache").glob("*.dwg.dxf"))
    if not cached:
        pytest.skip("Historical AutoCAD-exported DXF fixture unavailable")
    path = tmp_path / cached[0].name
    shutil.copyfile(cached[0], path)
    expected_hash = sha256_file(path)
    original = analyze(path)
    extended = analyze(path, include_dimension_evidence=True)
    evidence = extended.pop("dimension_evidence_v1")
    assert extended == original
    assert evidence["dimensions"]
    assert all(item["source_sha256"] == expected_hash for item in evidence["dimensions"])
    assert sha256_file(path) == expected_hash == sha256_file(cached[0])


def test_hidden_and_stale_saved_display_are_unverifiable(tmp_path):
    doc = ezdxf.new()
    doc.layers.new("HIDDEN").off()
    hidden = _record(doc.modelspace(), text="30", render=True)
    hidden.dxf.layer = "HIDDEN"
    stale = _record(doc.modelspace(), text="40", render=True)
    stale.dxf.text = "45"
    evidence, _ = _capture(doc, tmp_path)
    by_handle = {row["handle"]: row["text"] for row in evidence["dimensions"]}
    assert by_handle[hidden.dxf.handle]["saved_geometry_texts"] == ["30"]
    assert by_handle[hidden.dxf.handle]["display_status"] == "UNVERIFIABLE"
    text = by_handle[stale.dxf.handle]
    assert (text["override_raw"], text["saved_geometry_texts"]) == ("45", ["40"])
    assert text["display_status"] == "UNVERIFIABLE"
    assert text["reason"] == "saved_picture_differs_from_explicit_override"


def test_unrecognized_dstyle_tag_is_retained_without_inventing_effective_values(tmp_path):
    doc = ezdxf.new()
    dimension = _record(doc.modelspace(), text="<>", override={"dimlfac": 2})
    dimension.set_xdata_list("ACAD", "DSTYLE", [(1070, 8888), (1040, 123)])
    evidence, _ = _capture(doc, tmp_path)
    style = evidence["dimensions"][0]["style"]
    assert style["status"] == "UNVERIFIABLE"
    assert [1070, 8888] in style["raw_dstyle_tags"]
    assert style["parameters"]["DIMLFAC"]["effective"] is None
    assert style["parameters"]["DIMLFAC"]["has_override"] is None
