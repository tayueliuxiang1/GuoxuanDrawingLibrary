"""Equivalent fill/outline bounds must not eliminate the physical subject."""
from itertools import permutations

import ezdxf
import pytest

from modules.profile_subject import select_subjects
from modules.profile_dimensions import analyze,for_ledger


def dimensions(model,x=100.,y=100.):
    return [model.add_linear_dim(base=(x,y+30),p1=(x,y+25),p2=(x+20,y+25),angle=0).dimension,
            model.add_linear_dim(base=(x-5,y),p1=(x,y),p2=(x,y+25),angle=90).dimension]


def test_nearly_identical_fill_and_outline_are_one_subject_in_any_order():
    doc=ezdxf.new();dims=dimensions(doc.modelspace())
    boxes=[[100.,100.,120.,125.],[100.-5e-13,100.,120.,125.],[100.,100.,120.+5e-13,125.]]
    for order in permutations(boxes):
        result=select_subjects(order,dims)
        assert len(result)==1
        assert result[0]==pytest.approx([100,100,120,125])


@pytest.mark.parametrize('offset',[.01,100.])
def test_real_separate_subjects_are_not_merged(offset):
    doc=ezdxf.new();model=doc.modelspace()
    dims=dimensions(model)+dimensions(model,x=100+offset)
    boxes=[[100,100,120,125],[100+offset,100,120+offset,125]]
    assert len(select_subjects(boxes,dims))==2


def test_equivalent_unmeasured_regions_do_not_eliminate_each_other():
    boxes=[[100.,100.,120.,125.],[100.-5e-13,100.,120.,125.]]
    assert len(select_subjects(boxes,[]))==1


def test_hatched_20_by_25_profile_uses_outer_dimensions_not_wall_thickness(tmp_path):
    doc=ezdxf.new();model=doc.modelspace()
    outer=[(100,100),(120,100),(120,125),(100,125)]
    inner=[(102,102),(118,102),(118,123),(102,123)]
    for vertices in (outer,inner):
        for a,b in zip(vertices,vertices[1:]+vertices[:1]):model.add_line(a,b)
    hatch=model.add_hatch()
    hatch.paths.add_polyline_path([(x-5e-13,y) for x,y in outer],is_closed=True,flags=1)
    hatch.paths.add_polyline_path(inner,is_closed=True,flags=0)
    model.add_linear_dim(base=(100,135),p1=(100,125),p2=(120,125),angle=0,text='<>%%P0.2').render()
    model.add_linear_dim(base=(90,100),p1=(100,100),p2=(100,125),angle=90,text='<>%%P0.2').render()
    model.add_linear_dim(base=(130,110),p1=(118,110),p2=(120,110),angle=0,text='2').render()
    path=tmp_path/'hollow.dxf';doc.saveas(path)
    result=analyze(path,clip=(0,0,200,200),frame=(0,0,200,200),title=(0,0,200,30))
    assert result['subject_verified']
    assert (result['width_mm'],result['height_mm'])==(20,25)
    assert len(result['subject_candidates'])==1
    assert result['profile_image_verified'] and result['annotation_bbox']
    assert for_ledger({'recognition_evidence':{'profile_dimensions':result}})['width_mm']==20
