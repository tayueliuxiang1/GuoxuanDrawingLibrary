"""Synthetic DXF regression for a guessed title ROI crossing a measured profile."""
import ezdxf
import pytest

from core.hashing import sha256_file
from modules.profile_dimensions import analyze, for_ledger, DIMENSION_RULE
from modules.profile_subject import confirmed_title_grid
from modules.review_metadata import enrich, _dimensions


FRAME = (12408., 916., 12705., 1126.)
TITLE_HINT = (12550.56, 916., 12705., 974.8)


def add_profile(model, x=12570., y=966.5, width=35., height=36.2, *, vertical=True, polyline=False):
    vertices = [(x,y),(x+width,y),(x+width,y+height),(x,y+height)]
    if polyline:
        model.add_lwpolyline(vertices, close=True)
    else:
        for start, end in zip(vertices, vertices[1:]+vertices[:1]):
            model.add_line(start, end)
    model.add_linear_dim(base=(x,y+height+8),p1=(x,y+height),p2=(x+width,y+height),
                         angle=0,text=f'{width:g}%%p0.3').render()
    if vertical:
        model.add_linear_dim(base=(x+width+9,y),p1=(x+width,y),p2=(x+width,y+height),
                             angle=90,text=f'{height:g}%%p0.3').render()


def sample(tmp_path, **kwargs):
    doc = ezdxf.new()
    doc.header['$INSUNITS'] = 0  # Agreed policy: annotation values are mm.
    model = doc.modelspace()
    model.add_lwpolyline([(FRAME[0],FRAME[1]),(FRAME[2],FRAME[1]),
                         (FRAME[2],FRAME[3]),(FRAME[0],FRAME[3])],close=True)
    add_profile(model, **kwargs)
    path = tmp_path/'sample.dxf'
    doc.saveas(path)
    return path


@pytest.mark.parametrize('polyline', [False, True])
def test_guessed_title_mask_reproduces_blank_then_recovers_35_by_36_2(tmp_path, polyline):
    path = sample(tmp_path, polyline=polyline)
    confirmed = analyze(path,clip=FRAME,frame=FRAME,title=TITLE_HINT)
    assert confirmed['subject_verified'] and confirmed['title_roi_is_hint']
    assert (confirmed['width_mm'], confirmed['height_mm']) == (35,36.2)
    assert confirmed['excluded_by_title_count'] == 0
    result = analyze(path,clip=FRAME,frame=FRAME,title=TITLE_HINT,title_is_hint=True)
    assert result['subject_verified'] and result['title_hint_overridden']
    assert result['width_mm'] == 35 and result['height_mm'] == 36.2
    assert result['profile_image_verified'] and result['annotation_bbox']
    assert result['selected_annotations']['width_mm']['p1'] == [12570.,1002.7]
    assert result['selected_annotations']['height_mm']['p1'] == [12605.,966.5]
    values = for_ledger({'recognition_evidence':{'profile_dimensions':result}})
    assert (values['width_mm'], values['height_mm']) == (35,36.2)


def test_title_overlap_can_use_one_verified_axis_without_inventing_the_other(tmp_path):
    path = sample(tmp_path, vertical=False)
    result = analyze(path,clip=FRAME,frame=FRAME,title=TITLE_HINT,title_is_hint=True)
    assert result['subject_verified'] and result['title_hint_overridden']
    assert result['width_mm'] == 35 and result['height_mm'] is None
    ledger = for_ledger({'recognition_evidence':{'profile_dimensions':result}})
    assert ledger['height_mm'] is None
    assert '各方向标注归属' in ledger['note'] and '双向标注核对' not in ledger['note']


def test_single_axis_outside_title_hint_still_does_not_invent_height(tmp_path):
    result = analyze(sample(tmp_path,y=1020.,vertical=False),clip=FRAME,frame=FRAME,
                     title=TITLE_HINT,title_is_hint=True)
    assert result['width_mm'] == 35 and result['height_mm'] is None


def test_dimensions_cannot_leak_from_another_frame(tmp_path):
    path = sample(tmp_path)
    doc = ezdxf.readfile(path)
    add_profile(doc.modelspace(),x=13050.,y=966.5,width=135.,height=136.2)
    doc.saveas(path)
    first = analyze(path,clip=FRAME,frame=FRAME,title=TITLE_HINT,title_is_hint=True)
    second_frame = (12908.,916.,13205.,1126.)
    second = analyze(path,clip=second_frame,frame=second_frame,title=None,title_is_hint=True)
    assert (first['width_mm'],first['height_mm']) == (35,36.2)
    assert (second['width_mm'],second['height_mm']) == (135,136.2)
    assert first['excluded_dimension_scope_count'] >= 2
    assert second['selected_annotations']['width_mm']['p1'][0] == 13050.


def test_two_measured_profiles_in_one_frame_are_not_resolved_by_hiding_one(tmp_path):
    path = sample(tmp_path)
    doc = ezdxf.readfile(path)
    add_profile(doc.modelspace(),x=12640.,y=1035.,width=15.,height=15.)
    doc.saveas(path)
    result = analyze(path,clip=FRAME,frame=FRAME,title=TITLE_HINT,title_is_hint=True)
    assert not result['subject_verified']
    assert len(result['subject_candidates']) == 2
    assert result['width_mm'] is None and result['height_mm'] is None


@pytest.mark.parametrize('polyline', [False, True])
@pytest.mark.parametrize('top', [966.5, 970., 1000., 1010.])
def test_confirmed_title_bounds_never_cut_complete_profile(tmp_path, polyline, top):
    path = sample(tmp_path, polyline=polyline)
    result = analyze(path, clip=FRAME, frame=FRAME, title=(12560., 950., 12615., top))
    assert result['subject_verified']
    assert result['subject_bbox'] == [12570., 966.5, 12605., 1002.7]
    assert result['width_mm'] == 35 and result['height_mm'] == 36.2
    assert result['profile_image_verified'] and result['annotation_bbox']
    assert result['excluded_by_title_count'] == 0


def test_confirmed_title_cannot_hide_a_second_measured_subject(tmp_path):
    path = sample(tmp_path)
    doc = ezdxf.readfile(path)
    add_profile(doc.modelspace(), x=12640., y=935., width=15., height=15.)
    doc.saveas(path)
    result = analyze(path, clip=FRAME, frame=FRAME, title=(12620., 916., 12705., 974.8))
    assert not result['subject_verified'] and len(result['subject_candidates']) == 2
    assert for_ledger({'recognition_evidence':{'profile_dimensions':result}})['width_mm'] is None


def test_title_table_cells_and_plain_numbers_do_not_replace_dimensioned_subject(tmp_path):
    path = sample(tmp_path)
    doc = ezdxf.readfile(path)
    model = doc.modelspace()
    for x in (12620., 12640., 12660.):
        model.add_lwpolyline([(x,925),(x+20,925),(x+20,940),(x,940)], close=True)
        model.add_text('9999', dxfattribs={'insert':(x+1,930), 'height':1})
    doc.saveas(path)
    result = analyze(path, clip=FRAME, frame=FRAME, title=FRAME)
    assert result['subject_verified']
    assert (result['width_mm'],result['height_mm']) == (35,36.2)


def test_dimensions_in_title_do_not_create_a_missing_subject(tmp_path):
    path = sample(tmp_path)
    doc = ezdxf.readfile(path)
    model = doc.modelspace()
    for entity in list(model.query('LINE LWPOLYLINE')):
        model.delete_entity(entity)
    doc.saveas(path)
    result = analyze(path, clip=FRAME, frame=FRAME, title=FRAME)
    assert not result['subject_verified']
    assert result['width_mm'] is None and result['height_mm'] is None


def test_only_semantically_identified_grid_is_a_hard_title_exclusion():
    numeric_grid = dict(grid_found=True,grid_bbox=list(TITLE_HINT))
    assert not confirmed_title_grid(numeric_grid)
    assert confirmed_title_grid({**numeric_grid,'has_code_label':True})
    assert not confirmed_title_grid({**numeric_grid,'grid_found':False,'has_material_label':True})


@pytest.mark.parametrize('rounding', [0., 0.0004])
def test_whole_frame_mistaken_for_title_is_only_a_hint(tmp_path, rounding):
    path = sample(tmp_path)
    title = [FRAME[0]+rounding, FRAME[1]+rounding, FRAME[2]-rounding, FRAME[3]-rounding]
    result = analyze(path, clip=FRAME, frame=FRAME, title=title)
    assert result['title_roi_covers_scope'] and result['title_roi_is_hint']
    assert result['title_hint_overridden'] and result['subject_verified']
    assert (result['width_mm'], result['height_mm']) == (35, 36.2)
    assert result['profile_image_verified'] and result['annotation_bbox']


def test_whole_frame_title_hint_keeps_single_axis_ownership(tmp_path):
    result = analyze(sample(tmp_path, vertical=False), clip=FRAME, frame=FRAME, title=FRAME)
    assert result['title_roi_is_hint'] and result['subject_verified']
    assert result['width_mm'] == 35 and result['height_mm'] is None


def test_semantic_full_frame_title_is_rechecked_as_hint(tmp_path):
    path = sample(tmp_path)
    original = metadata(path, grid=dict(grid_found=True, grid_bbox=list(FRAME), has_material_label=True))
    original['title_block_bbox'] = list(FRAME)
    result = enrich(row(path), original)['recognition_evidence']['profile_dimensions']
    assert result['title_roi_is_hint'] and result['subject_verified']
    assert (result['width_mm'], result['height_mm']) == (35, 36.2)


def metadata(path, *, grid=None, layout='Model'):
    return {'frame_bbox':dict(zip(('x1','y1','x2','y2'),FRAME)), 'title_block_bbox':list(TITLE_HINT),
            'recognition_evidence':{'title_block_grid':grid or {'grid_found':False},
                'profile_dimensions':{'dimension_rule':'scoped_subject_annotations_mm_v3',
                    'subject_verified':False,'source_path':str(path),'source_sha256':sha256_file(path),
                    'layout':layout}}}


def row(path):
    return dict(file_format='dxf',derived_file_path=str(path),derived_sha256=sha256_file(path))


def test_existing_selected_record_is_rechecked_without_writing_it(tmp_path):
    path = sample(tmp_path)
    original = metadata(path)
    updated = enrich(row(path), original)
    result = updated['recognition_evidence']['profile_dimensions']
    assert result['dimension_rule'] == DIMENSION_RULE
    assert (result['width_mm'],result['height_mm']) == (35,36.2)
    assert original['recognition_evidence']['profile_dimensions']['dimension_rule'].endswith('_v3')


def test_confirmed_title_grid_does_not_erase_subject_during_recheck(tmp_path):
    path = sample(tmp_path)
    original = metadata(path,grid=dict(grid_found=True,grid_bbox=list(TITLE_HINT),has_code_label=True))
    result = enrich(row(path),original)['recognition_evidence']['profile_dimensions']
    assert result['width_mm'] == 35 and result['height_mm'] == 36.2
    assert result['title_roi_is_hint'] and result['title_hint_overridden']


def test_recheck_does_not_change_paperspace_to_modelspace(tmp_path):
    path = sample(tmp_path)
    result = enrich(row(path),metadata(path,layout='Layout1'))['recognition_evidence']['profile_dimensions']
    assert result['width_mm'] is None and '视口' in result['reason']


def test_cache_key_includes_each_frame_and_title_policy(tmp_path):
    path = sample(tmp_path)
    _dimensions.cache_clear()
    digest, stamp = sha256_file(path), path.stat().st_mtime_ns
    confirmed = _dimensions(str(path),digest,stamp,FRAME,TITLE_HINT,False)
    soft = _dimensions(str(path),digest,stamp,FRAME,TITLE_HINT,True)
    unrelated = _dimensions(str(path),digest,stamp,(0,0,200,200),None,True)
    assert confirmed['width_mm'] == soft['width_mm'] == 35
    assert unrelated['width_mm'] is None


def test_unsupported_region_is_reported_instead_of_blame_on_title_mask(tmp_path):
    path=sample(tmp_path)
    doc=ezdxf.readfile(path)
    model=doc.modelspace()
    for entity in list(model.query('LINE LWPOLYLINE')):
        model.delete_entity(entity)
    from ezdxf.acis.api import export_dxf,body_from_mesh
    from ezdxf.render import MeshBuilder
    mesh=MeshBuilder()
    mesh.add_face([(12570,966.5,0),(12605,966.5,0),(12605,1002.7,0),(12570,1002.7,0)])
    export_dxf(model.add_region(),[body_from_mesh(mesh)])
    doc.saveas(path)
    result=analyze(path,clip=FRAME,frame=FRAME,title=TITLE_HINT,title_is_hint=True)
    assert result['width_mm'] is None and not result['subject_verified']
    assert result['unresolved_geometry_types']=={'REGION':1}
    assert 'REGION' in result['reason'] and '归属未核实' in result['reason']


def test_dxf_split_pipeline_passes_title_hint_policy(tmp_path,monkeypatch):
    from modules import dxf_splitter
    from PIL import Image,ImageDraw
    path=sample(tmp_path)
    def preview(source,output,**options):
        image=Image.new('RGB',(200,160),'white')
        ImageDraw.Draw(image).rectangle((60,40,140,120),outline='black',width=3)
        image.save(output)
        return dict(preview_size=[200,160],frame_norm_bbox=[0,0,1,1],title_norm_bbox=[.48,.72,1,1])
    monkeypatch.setattr(dxf_splitter,'render_dxf_preview',preview)
    units,_=dxf_splitter.DxfSplitter().split_file(path,tmp_path/'staging')
    assert len(units)==1
    result=units[0].recognition_evidence['profile_dimensions']
    assert result['title_roi_is_hint'] and result['title_hint_overridden']
    assert (result['width_mm'],result['height_mm'])==(35,36.2)
