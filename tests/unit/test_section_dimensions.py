from pathlib import Path

import ezdxf
import numpy as np
from PIL import Image, ImageDraw
import pytest

from modules.ocr_engine import OcrLine
from modules.profile_dimensions import _collect_dimension_evidence
from modules.section_dimensions import analyze_section, build_pair, manual_candidate, read_native_dimensions
from modules.section_regions import active_region, append_crop, cad_crop_transform


class CropOcr:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def recognize_image(self, image, *, rotation, **_):
        return [line for r, line in self.rows if r == rotation]


def rectangle_fixture(*, two=False, conflict=False):
    image = Image.new("RGB", (1000 if two else 600, 400), "white")
    draw = ImageDraw.Draw(image)
    lines = []
    for offset, width_text, height_text in [(0, "220+0.3/-0.2", "160.5")] + ([(450, "175", "95")] if two else []):
        left, top, right, bottom = 170+offset, 130, 390+offset, 290
        draw.rectangle((left, top, right, bottom), outline="black", width=3)
        draw.rectangle((left+10, top+10, right-10, bottom-10), outline="black", width=2)
        for coords in [(left,83,right,83),(left,83,left,124),(right,83,right,124),
                       (left-50,top,left-50,bottom),(left-50,top,left-6,top),(left-50,bottom,left-6,bottom),
                       (left+10,top+22,left+45,top+22)]:
            draw.line(coords, fill="black", width=2)
        def line(text, rect, rotation=0):
            l,t,r,b=rect
            lines.append((rotation,OcrLine(text,.97,list(rect),rotation,[[l,t],[r,t],[r,b],[l,b]])))
        line(width_text,(248+offset,64,328+offset,79))
        line(height_text,(184,image.width-(left-54),233,image.width-(left-66)),90)
        line("3",(left+19,top+8,left+30,top+20))
        line("R14",(right-17,top+21,right+12,top+36))
    if conflict:
        line("223",(248,64,328,79),0)
    return image, CropOcr(lines)


def analysis(image, engine, **extra):
    return analyze_section(image, engine, {"region_id":"section-1","crop_sha256":"image-1", **extra},
                           image_sha256="image-1")


def test_overall_geometry_rejects_wall_and_filters_radius():
    image, engine = rectangle_fixture()
    result = analysis(image, engine)
    pair, = result["pairs"]
    assert result["default_pair_id"] == pair["pair_id"]
    assert (pair["width_mm"], pair["height_mm"]) == (220, 160.5)
    assert pair["width_candidate_id"] != pair["height_candidate_id"]
    assert all(c["candidate_id"] not in c["evidence_refs"] for c in result["candidates"])
    radius, = [ev for ev in result["ocr_evidence"] if ev["text"] == "R14"]
    assert radius["polygon"] and radius["region_id"] == "section-1"
    height, = [ev for ev in result["ocr_evidence"] if ev["text"] == "160.5"]
    assert height["bbox"] == [104,184,116,233]
    assert height["rotation_pass"] == 90
    wall, = [c for c in result["candidates"] if c["text"] == "3"]
    assert wall["qualification_status"] == "REJECTED"


def test_same_region_multiple_subjects_keep_distinct_complete_pairs():
    image, engine = rectangle_fixture(two=True)
    result = analysis(image, engine)
    assert len(result["subjects"]) == 2
    assert {(pair["width_mm"], pair["height_mm"]) for pair in result["pairs"]} == {(220,160.5),(175,95)}
    assert result["failure_reason"] == "AMBIGUOUS_SUBJECT"
    assert result["default_pair_id"] is None
    candidates = {c["candidate_id"]:c for c in result["candidates"]}
    width, height = candidates[result["pairs"][0]["width_candidate_id"]], candidates[result["pairs"][1]["height_candidate_id"]]
    assert build_pair(width,height) == (None,"CROSS_SUBJECT_PAIR")
    assert build_pair(width,dict(height, region_id="second")) == (None,"CROSS_REGION_PAIR")
    assert build_pair(width,dict(height, subject_id=width["subject_id"], qualification_status="REJECTED")) == (
        None,"INSUFFICIENT_EVIDENCE")


def test_reading_conflict_cannot_preset_either_value():
    image, engine = rectangle_fixture(conflict=True)
    result = analysis(image, engine)
    assert result["failure_reason"] == "CANDIDATE_CONFLICT"
    assert len([c for c in result["candidates"] if c["rejection_reason"] == "CANDIDATE_CONFLICT"]) == 2
    assert result["pairs"] == []


def native_file(tmp_path):
    path = tmp_path / "source.dxf"
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 4
    msp=doc.modelspace()
    msp.add_linear_dim(base=(170,-83),p1=(170,-130),p2=(390,-130),angle=0,text="220",
                       override={"dimlfac":1,"dimrnd":0,"dimdec":2}).render()
    msp.add_linear_dim(base=(120,-290),p1=(170,-290),p2=(170,-130),angle=90,text="160",
                       override={"dimlfac":1,"dimrnd":0,"dimdec":2}).render()
    doc.saveas(path)
    return path,doc


def test_native_display_is_checked_against_same_annotation_and_keeps_both_evidence_ids(tmp_path):
    from core.hashing import sha256_file
    path, doc = native_file(tmp_path)
    image, engine = rectangle_fixture()
    source_digest=sha256_file(path)
    records = _collect_dimension_evidence(doc, "Model", source_digest)["dimensions"]
    assert len(records) == 2
    # Real CAD default text positioning is configurable. This fixture controls
    # the location of both OCR quadrilaterals and matching CAD text insertion.
    records[0]["geometry"]["layout_points"]["text_midpoint"] = [288,-72,0]
    records[1]["geometry"]["layout_points"]["text_midpoint"] = [110,-209,0]
    region={"region_id":"cad","crop_sha256":"image-1","cad_to_crop":[[1,0,0],[0,-1,0],[0,0,1]]}
    result=analyze_section(image,engine,region,native=records,image_sha256="image-1")
    assert result["failure_reason"] == "CANDIDATE_CONFLICT"
    widths=[c for c in result["candidates"] if c["axis"] == "width_mm" and c["qualification_status"] == "QUALIFIED"]
    assert len(widths) == 1
    assert widths[0]["source_type"] == "CAD_DISPLAY"
    assert widths[0]["value_mm"] == 220 and widths[0]["measurement"] == 220
    assert len(widths[0]["evidence_refs"]) == 2
    assert {c["value_mm"] for c in result["candidates"] if c["rejection_reason"] == "CANDIDATE_CONFLICT"} == {160,160.5}
    assert result["default_pair_id"] is None


def test_direct_dxf_source_digest_and_display_transform(tmp_path):
    from core.hashing import sha256_file
    path, _ = native_file(tmp_path)
    value=sha256_file(path)
    row={"file_format":"dxf","source_file_path":str(path),"source_sha256":value,"layout_or_page":"ModelSpace#Frame2"}
    base={"cad_to_crop":[[1,0,0],[0,-1,0],[0,0,1]], "source_sha256":value}
    native, issue=read_native_dimensions(row,base,None,None,None)
    assert issue is None and len(native)==2 and native[0]["provenance"]["kind"]=="DIRECT_DXF"
    path.write_bytes(path.read_bytes()+b" ")
    assert read_native_dimensions(row,base,None,None,None) == ([], "STALE_EVIDENCE")
    state=dict(schema_version=1, regions=[], active_region_id=None)
    first=append_crop(state,row,bounds=[20,30,130,130],path="first.png",crop_sha256="sha-1",
                      cad_to_display=[[2,0,200],[0,-2,200],[0,0,1]])
    recrop=append_crop(state,row,bounds=[12,18,30,50],path="second.png",crop_sha256="sha-2",
                      displayed_path="first.png",displayed_file_sha256="sha-1")
    assert active_region({"section_regions_v1":state},row)==recrop
    assert np.allclose(cad_crop_transform(recrop),[[2,0,168],[0,-2,152],[0,0,1]])
    assert np.allclose(cad_crop_transform(first),[[2,0,180],[0,-2,170],[0,0,1]])
    assert cad_crop_transform(append_crop(state,row,bounds=[1,2,3,4],path="third.png",crop_sha256="sha-3",
                                           displayed_path="second.png",displayed_file_sha256="incorrect")) is None


@pytest.mark.parametrize(("region", "image", "expected"),[
    (None, None, "NO_REGION"), ({"region_id":"a"}, None,"IMAGE_UNREADABLE"),
    ({"region_id":"a","crop_sha256":"different"}, Image.new("RGB",(50,50),"white"),"STALE_EVIDENCE"),
    ({"region_id":"a"},Image.new("RGB",(50,50),"white"),"IMAGE_UNREADABLE"),
])
def test_exposes_reason_without_guessing(region, image, expected):
    report=analyze_section(image,CropOcr(),region,image_sha256="image")
    assert not report["pairs"] and report["failure_reason"] == expected


def test_manual_value_has_own_audit_identity():
    item=manual_candidate("r","s","width_mm",34.5)
    assert item["source_type"]=="MANUAL" and item["manual_confirmed"]
    assert item["candidate_id"] != item["evidence_refs"][0]
    with pytest.raises(ValueError):
        manual_candidate("r","s","width_mm",float("nan"))



def test_axes_follow_the_profile_when_sheet_is_skewed():
    import math
    from modules.ocr_engine import map_polygon_from_rot90

    image, original = rectangle_fixture()
    angle = 17
    sin, cos = math.sin(math.radians(angle)), math.cos(math.radians(angle))
    cx, cy = image.width/2, image.height/2
    rows=[]
    for rotation,line in original.rows:
        original_pixels=map_polygon_from_rot90(line.polygon,rotation,*image.size)
        points=[]
        for x,y in original_pixels:
            u = cos*(x-cx)+sin*(y-cy)+cx
            v = -sin*(x-cx)+cos*(y-cy)+cy
            points.append([v,image.width-u] if rotation == 90 else [u,v])
        xs,ys=zip(*points)
        rows.append((rotation,OcrLine(line.text,line.confidence,[min(xs),min(ys),max(xs),max(ys)],rotation,points)))
    result=analysis(image.rotate(angle,fillcolor="white"),CropOcr(rows))
    assert len(result["subjects"]) == 1
    assert math.degrees(result["subjects"][0]["angle"]) == pytest.approx(-angle,abs=2)
    assert [(p["width_mm"],p["height_mm"]) for p in result["pairs"]] == [(220,160.5)]


def test_explicit_ocr_units_are_converted_once():
    image, engine = rectangle_fixture()
    engine.rows[0][1].text = "22cm"
    result=analysis(image,engine)
    pair,=result["pairs"]
    assert pair["width_mm"]==220
    assert next(c for c in result["candidates"] if c["text"]=="22cm")["value_raw"]==22



def test_pdf_joined_extensions_recover_outer_pair_and_leave_local_dimension_rejected():
    from modules.section_dimensions import _scan_outline_pair
    from modules.section_ocr_candidates import recognize_candidates
    from modules.pdf_section_geometry import profile_mask

    image, engine = rectangle_fixture()
    draw = ImageDraw.Draw(image)
    for segment in [(170,124,170,133),(390,124,390,133),(164,130,172,130),(164,290,172,290)]:
        draw.line(segment,fill="black",width=2)
    labels = recognize_candidates(image,engine,evidence=[],image_sha256="scan")
    subject, wide, tall = _scan_outline_pair(profile_mask(image),labels,"section")
    assert subject["method"] == "PDF_VERIFIED_RAILS"
    assert (wide["value"],tall["value"]) == (220,160.5)
    result = analyze_section(image,engine,{"region_id":"section"},source_format="pdf")
    pair, = result["pairs"]
    assert (pair["width_mm"],pair["height_mm"]) == (220,160.5)
    assert next(item for item in result["candidates"] if item["text"]=="3")["qualification_status"] == "REJECTED"


def test_pdf_rail_recovery_rejects_disjoint_competing_rectangles():
    from modules.section_dimensions import _scan_outline_pair
    from modules.section_ocr_candidates import recognize_candidates
    from modules.pdf_section_geometry import profile_mask

    image, engine = rectangle_fixture(two=True)
    # Both subjects must have plausible scales before testing disjoint outlines.
    for _, line in engine.rows:
        if line.text in ("175", "95"):
            line.text = {"175":"214", "95":"157"}[line.text]
    labels = recognize_candidates(image,engine,evidence=[],image_sha256="scan")
    assert _scan_outline_pair(profile_mask(image), labels, "section") is None



@pytest.mark.parametrize(("label","kind"),[
    ("\u00d822","diameter"),("R11","radius_times_two"),
])
def test_pdf_round_profile_uses_confirmed_outer_size_on_both_axes(label,kind):
    image = Image.new("RGB",(380,285),"white")
    draw = ImageDraw.Draw(image)
    draw.ellipse((150,85,260,195),outline="black",width=2)
    draw.line((90,140,150 if label.startswith("R") else 264,140),fill="black",width=2)
    engine = CropOcr([(0,OcrLine(label,.99,[68,123,109,140]))])
    result = analyze_section(image,engine,{"region_id":"round"},source_format="pdf")
    pair, = result["pairs"]
    assert (pair["width_mm"],pair["height_mm"]) == (22,22)
    assert pair["width_candidate_id"] != pair["height_candidate_id"]
    assert {item["measurement_kind"] for item in result["candidates"]} == {kind}


def test_pdf_inner_diameter_alone_does_not_fill_ring_overall_size():
    image = Image.new("RGB",(380,285),"white")
    draw = ImageDraw.Draw(image)
    draw.ellipse((150,85,260,195),outline="black",width=2)
    draw.ellipse((180,115,230,165),outline="black",width=2)
    draw.line((90,140,264,140),fill="black",width=2)
    engine = CropOcr([(0,OcrLine("\u00d810",.99,[68,123,109,140]))])
    result = analyze_section(image,engine,{"region_id":"ring"},source_format="pdf")
    assert not result["pairs"] and result["default_pair_id"] is None
