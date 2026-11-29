"""上下偏差只修饰公称尺寸；总尺寸不明时禁止降级为内部尺寸。"""
import ezdxf
import pytest

from modules.profile_dimensions import analyze, for_ledger


def profile(tmp_path, width_text, height_text='<>'):
    doc = ezdxf.new()
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (54.956954458, 0), (54.956954458, 40), (0, 40)], close=True)
    model.add_linear_dim(base=(0, -8), p1=(0, 0), p2=(54.956954458, 0), angle=0,
                         text=width_text, override={'dimdec': 1}).commit()
    model.add_linear_dim(base=(-8, 0), p1=(0, 0), p2=(0, 40), angle=90,
                         text=height_text, override={'dimdec': 1}).commit()
    model.add_linear_dim(base=(0, 10), p1=(0, 5), p2=(7.5, 5), angle=0, text='7.5')
    model.add_linear_dim(base=(10, 0), p1=(5, 0), p2=(5, 20), angle=90, text='20')
    path = tmp_path / 'profile.dxf'
    doc.saveas(path)
    return path


@pytest.mark.parametrize('text', [
    r'<>{\H0.7x;\S+0.4^ +0.2;}',
    r'<>{\H0.7x;\S+0.2^  0;}',
    r'<>{\H0.7x;\S-0.1^ -0.3;}',
    r'55{\H0.7x;\S+0.4^ +0.2;}mm',
    '<>+0.2/0', '<>+0.2#0', '<>±.3',
])
def test_stacked_tolerance_uses_nominal_and_native_precision(tmp_path, text):
    ev = analyze(profile(tmp_path, text, r'<>{\H0.7x;\S+0.2^  0;}'))
    assert (ev['width_mm'], ev['height_mm']) == (55, 40)
    assert ev['subject_verified']
    assert not ev['unresolved_overall_annotations']
    ledger = for_ledger({'recognition_evidence': {'profile_dimensions': ev}})
    assert (ledger['width_mm'], ledger['height_mm']) == (55, 40)


@pytest.mark.parametrize('text', ['不明确55', '<>+0.4^未知', '<>+0.4^20'])
def test_unknown_overall_annotation_cannot_use_smaller_internal_dimension(tmp_path, text):
    ev = analyze(profile(tmp_path, text))
    assert ev['width_mm'] is None
    assert ev['height_mm'] == 40
    assert ev['annotation_maxima']['width_mm'] == 7.5
    assert 'width_mm' not in ev['selected_annotations']
    assert ev['unresolved_overall_annotations']['width_mm'][0]['text']
    ledger = for_ledger({'recognition_evidence': {'profile_dimensions': ev}})
    assert ledger['width_mm'] is None
    assert '不以内部小尺寸代替' in ledger['note']


def test_unknown_small_annotation_does_not_block_valid_overall(tmp_path):
    path = profile(tmp_path, '<>')
    doc = ezdxf.readfile(path)
    doc.modelspace().add_linear_dim(base=(0, 10), p1=(0, 5), p2=(3, 5), angle=0,
                                    text='未知局部尺寸')
    doc.saveas(path)
    ev = analyze(path)
    assert (ev['width_mm'], ev['height_mm']) == (55, 40)
