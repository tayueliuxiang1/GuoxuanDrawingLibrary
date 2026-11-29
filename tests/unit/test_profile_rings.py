"""Native circular profile annotations; isolated DXF data only."""
import ezdxf
import pytest

from core.hashing import sha256_file
from modules.profile_dimensions import analyze,for_ledger


def sample(tmp_path,kind='diameter',text='<>',radius=15,inner=10,override=None):
    doc=ezdxf.new();m=doc.modelspace()
    m.add_circle((50,50),radius);m.add_circle((50,50),inner)
    if kind:
        add=m.add_diameter_dim if kind=='diameter' else m.add_radius_dim
        add(center=(50,50),radius=radius,angle=35,text=text,override=override or {}).render()
    path=tmp_path/'ring.dxf';doc.saveas(path)
    return path


@pytest.mark.parametrize('kind,text,expected',[
    ('diameter','<>',30),('diameter','%%c30',30),('diameter','Φ30±0.2',30),
    ('diameter',r'Φ30{\H0.7x;\S+0.2^0;}',30),
    ('radius','<>',30),('radius','R15±0.1',30),
    ('diameter','Φ60',60), # Displayed annotation, not unverified CAD-unit diameter.
])
def test_outer_annotation_sets_both_axes(tmp_path,kind,text,expected):
    path=sample(tmp_path,kind,text);before=sha256_file(path)
    ev=analyze(path,frame=(0,0,100,100))
    assert (ev['width_mm'],ev['height_mm'])==(expected,expected),ev
    assert ev['circular_ring']['annotation']['measurement_kind']==('diameter' if kind=='diameter' else 'radius_times_two')
    assert ev['profile_image_verified'] and ev['annotation_bbox']
    values=for_ledger({'recognition_evidence':{'profile_dimensions':ev}})
    assert (values['width_mm'],values['height_mm'])==(expected,expected)
    assert '外圆直径' in values['note'] if kind=='diameter' else '外半径 × 2' in values['note']
    assert sha256_file(path)==before


def test_inner_diameter_and_wall_thickness_cannot_override_outer_diameter(tmp_path):
    path=sample(tmp_path);doc=ezdxf.readfile(path);m=doc.modelspace()
    m.add_diameter_dim(center=(50,50),radius=10,angle=75,text='200').render()
    m.add_linear_dim(base=(60,50),p1=(60,50),p2=(65,50),angle=0,text='5').render()
    doc.saveas(path)
    ev=analyze(path,frame=(0,0,100,100))
    assert (ev['width_mm'],ev['height_mm'])==(30,30),ev


def test_inner_annotation_without_outer_does_not_supply_outer_size(tmp_path):
    path=sample(tmp_path,kind=None);doc=ezdxf.readfile(path)
    doc.modelspace().add_diameter_dim(center=(50,50),radius=10,angle=30,text='20').render()
    doc.saveas(path)
    ev=analyze(path,frame=(0,0,100,100))
    assert ev['width_mm'] is None and ev['height_mm'] is None


@pytest.mark.parametrize('kind,text,override',[
    ('diameter','<>',{'dimlfac':2,'dimpost':'%%c<>'}),
    ('radius','<>',{'dimlfac':2,'dimpost':'R<>'}),
])
def test_native_display_scale_and_radial_prefix_are_respected(tmp_path,kind,text,override):
    ev=analyze(sample(tmp_path,kind,text,override=override),frame=(0,0,100,100))
    assert (ev['width_mm'],ev['height_mm'])==(60,60),ev


@pytest.mark.parametrize('other_text',['Φ32','外径待定'])
def test_conflicting_or_unreadable_outer_annotation_blocks_both_axes(tmp_path,other_text):
    path=sample(tmp_path);doc=ezdxf.readfile(path)
    doc.modelspace().add_diameter_dim(center=(50,50),radius=15,angle=75,text=other_text).render()
    doc.saveas(path)
    ev=analyze(path,frame=(0,0,100,100))
    assert ev['width_mm'] is None and ev['height_mm'] is None
    assert ev['circular_ring']['blocked']
    assert '外径标注' in ev['reason']


@pytest.mark.parametrize('text',['40','总体尺寸待核对'])
def test_linear_overall_conflict_is_not_silently_overwritten(tmp_path,text):
    path=sample(tmp_path);doc=ezdxf.readfile(path)
    doc.modelspace().add_linear_dim(base=(35,20),p1=(35,50),p2=(65,50),angle=0,text=text).render()
    doc.saveas(path)
    ev=analyze(path,frame=(0,0,100,100))
    assert ev['width_mm'] is None and ev['height_mm'] is None


def test_other_frame_cannot_supply_radial_annotation(tmp_path):
    path=sample(tmp_path,kind=None);doc=ezdxf.readfile(path);m=doc.modelspace()
    m.add_circle((250,50),30);m.add_circle((250,50),20)
    m.add_diameter_dim(center=(250,50),radius=30,angle=0).render();doc.saveas(path)
    first=analyze(path,frame=(0,0,100,100),clip=(0,0,100,100))
    second=analyze(path,frame=(200,0,300,100),clip=(200,0,300,100))
    assert first['width_mm'] is None and first['height_mm'] is None
    assert (second['width_mm'],second['height_mm'])==(60,60)


def test_two_rings_in_one_frame_remain_ambiguous(tmp_path):
    path=sample(tmp_path);doc=ezdxf.readfile(path);m=doc.modelspace()
    m.add_circle((90,50),12);m.add_circle((90,50),8)
    m.add_diameter_dim(center=(90,50),radius=12,angle=0).render();doc.saveas(path)
    ev=analyze(path,frame=(0,0,120,100))
    assert not ev['subject_verified']
    assert ev['width_mm'] is None and ev['height_mm'] is None


@pytest.mark.parametrize('inner,diameter', [(None, 22), (6, 45)])
def test_outer_diameter_selects_round_profile_over_title_grid(tmp_path, inner, diameter):
    doc = ezdxf.new()
    model = doc.modelspace()
    model.add_lwpolyline([(5, 5), (95, 5), (95, 18), (5, 18)], close=True)
    model.add_line((40, 5), (40, 18))
    model.add_circle((50, 55), diameter / 2)
    model.add_diameter_dim(center=(50, 55), radius=diameter / 2, angle=35,
                           text=r'<>{\H0.7x;\S0^-0.3;}').render()
    if inner:
        model.add_circle((50, 55), inner)
        model.add_diameter_dim(center=(50, 55), radius=inner, angle=125).render()
    path = tmp_path / 'round.dxf'
    doc.saveas(path)

    result = analyze(path, frame=(0, 0, 100, 100))
    assert (result['width_mm'], result['height_mm']) == (diameter, diameter), result
    assert result['circular_ring']['profile_kind'] == ('ring' if inner else 'solid')
    assert result['profile_image_verified'] and result['annotation_bbox']


def test_annotated_hole_in_rectangular_profile_is_not_an_outer_diameter(tmp_path):
    doc = ezdxf.new()
    model = doc.modelspace()
    model.add_lwpolyline([(25, 25), (75, 25), (75, 75), (25, 75)], close=True)
    model.add_circle((50, 50), 10)
    model.add_diameter_dim(center=(50, 50), radius=10, angle=35).render()
    path = tmp_path / 'hole.dxf'
    doc.saveas(path)

    result = analyze(path, frame=(0, 0, 100, 100))
    assert not result.get('circular_ring')
    assert result['width_mm'] is None and result['height_mm'] is None


@pytest.mark.parametrize('variant',['ellipse','eccentric','construction','different_plane'])
def test_non_circular_profile_or_construction_does_not_trigger_rule(tmp_path,variant):
    path=sample(tmp_path);doc=ezdxf.readfile(path);m=doc.modelspace();circles=list(m.query('CIRCLE'))
    if variant=='ellipse':
        for circle in circles:m.delete_entity(circle)
        m.add_ellipse((50,50),major_axis=(15,0),ratio=.5)
    elif variant=='eccentric':circles[1].dxf.center=(52,50)
    elif variant=='different_plane':circles[1].dxf.center=(50,50,5)
    else:
        doc.linetypes.new('REFERENCE',dxfattribs={'description':'construction','pattern':[1,.5,-.5]})
        circles[0].dxf.linetype='REFERENCE'
    doc.saveas(path)
    ev=analyze(path,frame=(0,0,100,100))
    assert not ev.get('circular_ring')
    assert ev['width_mm'] is None and ev['height_mm'] is None

def test_complete_arc_boundary_owns_outer_diameter(tmp_path):
    path = sample(tmp_path, kind=None, inner=2.5)
    doc = ezdxf.readfile(path)
    model = doc.modelspace()
    model.delete_entity(max(model.query('CIRCLE'), key=lambda circle: circle.dxf.radius))
    model.add_arc((50, 50), 15, 12, 348)
    model.add_arc((50, 50), 15, 348, 12)
    model.add_diameter_dim(center=(50, 50), radius=15, angle=35,
                           text=r'<> {\H0.7x;\S0.2^0;}').render()
    model.add_diameter_dim(center=(50, 50), radius=2.5, angle=75).render()
    doc.saveas(path)

    evidence = analyze(path, frame=(0, 0, 100, 100))
    assert (evidence['width_mm'], evidence['height_mm']) == (30, 30), evidence
    assert evidence['subject_bbox'] == [35, 35, 65, 65]
    assert evidence['profile_image_verified']
