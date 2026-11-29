import ezdxf
from modules.cad_parser import detect_model_sheet_regions
from modules.dwg_splitter import _model_entity_ownership
from modules.split_models import FrameBox
from modules.drawing_identity import extract_candidates_from_text_items, extract_title_block_metadata


def test_intact_frames_survive_neighbouring_borders():
    model = ezdxf.new().modelspace()
    for left in (0, 224):
        corners = [(left, 0), (left + 212, 0), (left + 212, 302), (left, 302)]
        for start, end in zip(corners, corners[1:] + corners[:1]):
            model.add_line(start, end)
    frames, clusters = detect_model_sheet_regions(model)
    assert not clusters
    assert [(frame.x1, frame.x2) for frame in frames] == [(0, 212), (224, 436)]


def test_shared_frame_lines_require_a_title_in_both_sheets():
    model = ezdxf.new().modelspace()
    for start, end in [((0, 0), (420, 0)), ((0, 300), (420, 300)),
                       ((0, 0), (0, 300)), ((210, 0), (210, 300)), ((420, 0), (420, 300))]:
        model.add_line(start, end)
    model.add_text("DJ2307-01", dxfattribs={"insert": (160, 25), "height": 5})
    assert len(detect_model_sheet_regions(model)[0]) == 1
    model.add_text("DJ2307-02", dxfattribs={"insert": (380, 25), "height": 5})
    frames, clusters = detect_model_sheet_regions(model)
    assert not clusters
    assert [(frame.x1, frame.x2) for frame in frames] == [(0, 210), (210, 420)]


def test_only_shared_border_is_exported_to_both_and_crossing_entity_is_reported():
    model = ezdxf.new().modelspace()
    left, right = FrameBox(0, 0, 100, 100), FrameBox(100, 0, 200, 100)
    shared = model.add_line((100, 0), (100, 100)).dxf.handle
    crossing = model.add_line((70, 20), (130, 40)).dxf.handle
    inside = model.add_circle((60, 30), 4).dxf.handle
    owned, conflicts, _ = _model_entity_ownership(model, [left, right])
    assert owned[id(left)] == {shared, inside}
    assert owned[id(right)] == {shared}
    assert conflicts[id(left)] == conflicts[id(right)] == [crossing]


def test_diagonal_void_line_bbox_does_not_claim_a_neighbour():
    model = ezdxf.new().modelspace()
    left, right = FrameBox(0, 0, 100, 100), FrameBox(115, 0, 215, 170)
    handle = model.add_line((90, 165), (220, -5)).dxf.handle
    owned, conflicts, _ = _model_entity_ownership(model, [left, right])
    assert owned[id(right)] == {handle}
    assert not owned[id(left)] and not conflicts[id(right)]


def test_detached_caption_is_owned_only_by_its_column():
    model = ezdxf.new().modelspace()
    left, right = FrameBox(0, 0, 100, 300), FrameBox(115, 0, 215, 300)
    pin = model.add_text("定位销", dxfattribs={"insert": (24, 327), "height": 5}).dxf.handle
    bracket = model.add_text("BMS支架", dxfattribs={"insert": (145, 330), "height": 5}).dxf.handle
    owned, _, _ = _model_entity_ownership(model, [left, right])
    assert owned == {id(left): {pin}, id(right): {bracket}}
    edit = model.add_text('横梁 改', dxfattribs={'insert': (18, 325), 'height': 5}).dxf.handle
    owned, _, _ = _model_entity_ownership(model, [left, right])
    assert owned[id(left)] == {pin, edit}


def test_revision_letter_requires_title_context():
    item = {"text": "DJ2319B-01", "in_title_block": True, "is_visible": True}
    values = extract_candidates_from_text_items([item], default_source_type="cad_text")
    assert any(value.normalized_value == item["text"] for value in values)
    item["in_title_block"] = False
    assert not any(value.normalized_value == item["text"]
                   for value in extract_candidates_from_text_items([item], default_source_type="cad_text"))


def test_title_variants_with_local_part_suffix():
    for title in ("纵梁2", "定位销", "横梁改", "横梁 改"):
        assert extract_title_block_metadata([title])["extracted_title"] == title



def test_s2_preserves_manual_review_for_ambiguous_entities(isolated_workspace, test_db, tmp_path):
    from core.agent import AgentTaskRequest
    from tests.integration.test_stage1_local_first_agent import _build_multipage_scanned_pdf, _make_agent

    agent, library_id = _make_agent(isolated_workspace, test_db)
    source = _build_multipage_scanned_pdf(
        tmp_path / "ambiguous_sheet.pdf",
        [{"drawing_no": "GX-MP-101", "part_name": "边框型材", "blur": False}],
    )

    def mark_ambiguous(batch, task_id):
        assert len(batch.units) == 1
        batch.units[0].anomaly_flags.append("ambiguous_sheet_entities")

    report = agent.run(
        AgentTaskRequest(intent="校验归属不明不自动确认", input_paths=[str(source)], library_id=library_id),
        test_hooks={"after_s1_stage": mark_ambiguous},
    )
    assert report.status == "needs_human_review"
    verdicts = list(report.review_verdict["unit_verdicts"].values())
    assert len(verdicts) == 1
    assert verdicts[0]["final_status"] == "pending_review"
    assert not verdicts[0]["confirmed_drawing_no"]
    assert "ambiguous_sheet_entities" in verdicts[0]["anomaly_flags"]
