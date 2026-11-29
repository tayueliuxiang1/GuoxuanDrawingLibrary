import ezdxf
import pytest

from modules.cad_parser import detect_model_sheet_regions
from modules.pdf_parser import _merge_pdf_rects


def test_raster_title_grid_crossing_outer_border_is_uncertain():
    boxes, uncertain = _merge_pdf_rects([
        (57.58, 25.92, 553.25, 373.92, "opencv_raster_rect"),
        (279.75, 280.32, 562.37, 382.08, "opencv_raster_rect"),
    ], 595, 420, "PDF:P1")
    assert len(boxes) == 2
    assert uncertain


def test_disjoint_raster_sheets_remain_independent():
    boxes, uncertain = _merge_pdf_rects([
        (12, 12, 280, 390, "opencv_raster_rect"),
        (305, 12, 575, 390, "opencv_raster_rect"),
    ], 595, 420, "PDF:P1")
    assert len(boxes) == 2
    assert not uncertain


@pytest.mark.parametrize("with_title", [False, True])
def test_models_with_disjoint_top_level_sheet_inserts(with_title):
    doc = ezdxf.new("R2018")
    for index, offset in enumerate((0, 600)):
        block = doc.blocks.new(f"unit_{index}")
        block.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
        if with_title:
            for i, value in enumerate(("客户图号", "图纸版本", "比例")):
                block.add_text(value, dxfattribs={"insert": (25+i*100, 5), "height": 4})
        block.add_linear_dim(base=(30, 200), p1=(40, 130), p2=(160, 130), angle=0).render()
        doc.modelspace().add_blockref(block.name, (offset, 0))
    frames, clusters = detect_model_sheet_regions(doc.modelspace())
    assert not frames
    if with_title:
        assert [f.detection_method for f in clusters] == ["top_level_sheet_insert"]*2
    else:
        assert not clusters
