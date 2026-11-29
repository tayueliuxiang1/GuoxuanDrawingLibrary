"""Small collinear drafting gaps affect ownership, never alter source geometry."""
import ezdxf
import pytest

from core.hashing import sha256_file
from modules.profile_dimensions import analyze, for_ledger


def fragmented_profile(tmp_path, gap=.004, offset=0.):
    doc=ezdxf.new()
    m=doc.modelspace()
    # Two halves of one outer contour; the inner contour is a separate loop.
    for x in (0.,22.):
        m.add_line((x,0),(x,15.5))
        m.add_line((x+offset,15.5+gap),(x+offset,31))
    m.add_line((0,0),(22,0))
    m.add_line((offset,31),(22+offset,31))
    inner=[(5,5),(20,5),(20,26),(5,26)]
    for a,b in zip(inner,inner[1:]+inner[:1]):m.add_line(a,b)
    m.add_linear_dim(base=(0,-5),p1=(0,15),p2=(22,15),angle=0,text='22%%p0.3').render()
    m.add_linear_dim(base=(27,0),p1=(12,5),p2=(12,26),angle=90,text='21%%p0.3').render()
    # Center-mark circles must not win because they happen to contain endpoints.
    m.add_circle((12.5,12.5),16.5)
    m.add_circle((12.5,18.5),16.5)
    path=tmp_path/'fragmented.dxf'
    doc.saveas(path)
    return path


@pytest.mark.parametrize('gap',[.004,.014])
def test_small_collinear_gap_preserves_outer_width_and_inner_height(tmp_path,gap):
    path=fragmented_profile(tmp_path,gap)
    before=sha256_file(path)
    result=analyze(path,frame=(-50,-50,100,100),clip=(-50,-50,100,100))
    assert result['subject_verified']
    assert result['subject_bbox']==pytest.approx([0,0,22,31])
    assert (result['width_mm'],result['height_mm'])==(22,21)
    assert result['collinear_gap_joins']
    assert not result['profile_image_verified']  # Never pretend the real gap is closed.
    assert sha256_file(path)==before
    fields=for_ledger({'recognition_evidence':{'profile_dimensions':result}})
    assert (fields['width_mm'],fields['height_mm'])==(22,21)


@pytest.mark.parametrize('gap,offset',[(.1,0.),(.004,.001)])
def test_large_gap_or_parallel_offset_is_not_joined(tmp_path,gap,offset):
    result=analyze(fragmented_profile(tmp_path,gap,offset),frame=(-50,-50,100,100))
    assert not result['collinear_gap_joins']
    assert not result['subject_verified']
    assert for_ledger({'recognition_evidence':{'profile_dimensions':result}})['width_mm'] is None


def test_separate_closed_profiles_are_not_joined_even_if_very_close(tmp_path):
    doc=ezdxf.new();m=doc.modelspace()
    for x in (0.,22.004):
        vertices=[(x,0),(x+22,0),(x+22,31),(x,31)]
        for a,b in zip(vertices,vertices[1:]+vertices[:1]):m.add_line(a,b)
        m.add_linear_dim(base=(x,-5),p1=(x,0),p2=(x+22,0),angle=0,text='22').render()
        m.add_linear_dim(base=(x-5,0),p1=(x,0),p2=(x,31),angle=90,text='31').render()
    path=tmp_path/'separate.dxf';doc.saveas(path)
    result=analyze(path,frame=(-50,-50,100,100))
    assert not result['collinear_gap_joins']
    assert len(result['subject_candidates'])==2
    assert not result['subject_verified']
