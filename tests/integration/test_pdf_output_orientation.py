import math
import shutil

import pymupdf
import pytest

from core.hashing import sha256_file
from modules.pdf_orientation import normalize_output
from modules.split_models import DrawingNoCandidate
from modules.pdf_splitter import PdfSplitter


def plan(code='GX-ORI-001'):
    return {'candidates':[DrawingNoCandidate(code,code,'pdf_text',.99)],'roi':None,'frame':None,'is_scanned':False}


# 验证器新增「公司标题栏须位于阅读方向右下」的口径；不同文字方向下，
# 右下角在原始页面坐标中的位置不同（旋转映射的几何结果）。
_TITLE_ANCHOR = {0: (350, 430), 90: (350, 60), 180: (60, 60), 270: (60, 350)}


def stamped_pdf(path, text_angle, metadata_angle, code='GX-ORI-001'):
    """构造带右下公司标题栏的矢量 PDF，满足方向验证器的完整证据口径。"""
    doc = pymupdf.open(); page = doc.new_page(width=500, height=500)
    page.insert_font(fontname='CN', fontfile='C:/Windows/Fonts/msyh.ttc')
    x, y = _TITLE_ANCHOR[text_angle]
    page.insert_text((x, y), '国轩', fontname='CN', fontsize=12, rotate=text_angle)
    code_y = y - 30 if y > 400 else y + 30
    page.insert_text((x + 30, code_y), code, rotate=text_angle)
    page.set_rotation(metadata_angle)
    doc.save(path); doc.close()


@pytest.mark.parametrize('text_angle',[0,90,180,270])
@pytest.mark.parametrize('metadata_angle',[0,90,180,270])
def test_native_code_is_readable_with_every_text_and_page_rotation(tmp_path,text_angle,metadata_angle):
    source=tmp_path/'original.pdf'
    stamped_pdf(source, text_angle, metadata_angle)
    before=sha256_file(source)
    out=tmp_path/'derived.pdf';shutil.copy2(source,out)
    result=normalize_output(out,[plan()]);assert result[0]['verified']
    with pymupdf.open(out) as doc:
        page=doc[0];line=doc[0].get_text('dict')['blocks'][0]['lines'][0]
        dx,dy=line['dir'];matrix=page.rotation_matrix
        origin=pymupdf.Point(0,0)*matrix;end=pymupdf.Point(dx,dy)*matrix
        assert abs(end.y-origin.y)<1e-5 and end.x>origin.x
        assert 'GX-ORI-001' in page.get_text()
    assert sha256_file(source)==before
    normalized_hash=sha256_file(out)
    normalize_output(out,[plan()])
    assert sha256_file(out)==normalized_hash


# OCR 分支同样核实公司标题栏右下位置；page.rotation=90 时 displayed 坐标
# 为 300x200，不同 ccw 下映射到右下的原始锚点不同。
_OCR_COMPANY_ANCHOR = {0: (170, 130), 90: (30, 130), 180: (10, 10), 270: (170, 50)}


@pytest.mark.parametrize('ccw',[0,90,180,270])
def test_ocr_rotation_is_applied_to_entire_export_page(tmp_path,ccw):
    source=tmp_path/'derived.pdf';doc=pymupdf.open();p=doc.new_page(width=200,height=300);p.set_rotation(90)
    p.draw_rect((20,20,80,100));doc.save(source);doc.close()
    cx,cy=_OCR_COMPANY_ANCHOR[ccw];company=[cx,cy,cx+8,cy+8]
    item={'is_scanned':True,'ocr_meta':{'chosen_roi':[0,0,100,100],'ocr_regions':[
        {'roi':[0,0,100,100],'chosen_rotation':ccw,'ocr_grid_verified':True,
         'orientation_stats':{'code_hits':1,'avg_conf':.99},'company_bboxes':[company]}]}}
    result=normalize_output(source,[item]);assert result[0]['verified']
    with pymupdf.open(source) as doc:assert doc[0].rotation==(90-ccw)%360


def test_conflicting_code_directions_do_not_trigger_a_guessed_rotation(tmp_path):
    source=tmp_path/'derived.pdf';doc=pymupdf.open();p=doc.new_page(width=500,height=500)
    p.insert_text((100,100),'GX-ORI-001');p.insert_text((300,300),'GX-ORI-001',rotate=90)
    doc.save(source);doc.close();before=sha256_file(source)
    result=normalize_output(source,[plan()])
    assert not result[0]['verified'] and sha256_file(source)==before


def test_real_split_export_and_preview_share_the_normalized_direction(tmp_path):
    source=tmp_path/'original.pdf';doc=pymupdf.open();p=doc.new_page(width=500,height=500)
    p.draw_rect((20,20,480,480));p.draw_rect((330,340,475,475))
    p.insert_font(fontname='CN',fontfile='C:/Windows/Fonts/msyh.ttc')
    p.insert_text((350,60),'国轩',fontname='CN',fontsize=12,rotate=90)
    p.insert_text((400,450),'GX-ORI-001',rotate=90)
    doc.save(source);doc.close();before=sha256_file(source)
    units,_=PdfSplitter().split_file(source,tmp_path/'stage')
    assert len(units)==1
    unit=units[0];assert unit.recognition_evidence['output_orientation'][0]['verified']
    with pymupdf.open(unit.output_file_path) as doc:
        page=doc[0];assert page.rotation==90
        # 取图号所在行（页面另有公司标题栏文字，不能假设 blocks[0] 就是图号）。
        lines=[ln for b in page.get_text('dict')['blocks'] for ln in b.get('lines',[])
               if 'GX-ORI-001' in ''.join(s['text'] for s in ln.get('spans', []))]
        assert lines
        line=lines[0]
        assert 'GX-ORI-001' in page.get_text()
        # 文字行方向经页面旋转矩阵变换后应水平正向（与"已旋正"一致）。
        from pymupdf import Point
        d=Point(*line['dir'])*page.rotation_matrix
        assert abs(d.y)<1e-5 and d.x>0
    assert unit.output_sha256==sha256_file(unit.output_file_path)
    assert sha256_file(source)==before


def test_merged_export_decides_each_page_independently(tmp_path):
    source=tmp_path/'merged.pdf';doc=pymupdf.open()
    for angle in (90,0):
        page=doc.new_page(width=500,height=500);page.insert_text((250,250),'GX-ORI-001',rotate=angle)
    doc.save(source);doc.close()
    result=normalize_output(source,[plan(),plan()])
    assert [r['output_rotation'] for r in result]==[90,0]


def test_hidden_text_on_scanned_pdf_uses_visible_title_orientation(tmp_path):
    from tests.integration.test_m3_pdf_ocr_and_gui import _draw_rotated_stamped_title_scan
    source=tmp_path/'hidden-scan.pdf'
    _draw_rotated_stamped_title_scan(source,drawing_no='GX-ROT-301',part_name='底板加强梁型材',material='AL6061-T6')
    with pymupdf.open(source) as doc:
        doc[0].insert_text((100,100),'GX-ROT-301 HIDDEN TEXT',render_mode=3)
        doc.saveIncr()
    before=sha256_file(source)
    units,_=PdfSplitter().split_file(source,tmp_path/'stage')
    assert len(units)==1 and units[0].recognition_evidence['is_scanned']
    assert units[0].recognition_evidence['output_orientation'][0]['verified']
    with pymupdf.open(units[0].output_file_path) as exported:assert exported[0].rotation==270
    assert sha256_file(source)==before



def test_ocr_company_anchor_rejects_hidden_half_turn(tmp_path):
    path=tmp_path/'half-turn.pdf';doc=pymupdf.open();doc.new_page(width=600,height=400);doc.save(path);doc.close()
    item={'is_scanned':True,'ocr_meta':{'chosen_roi':[0,0,260,180],'ocr_regions':[
        {'roi':[0,0,260,180],'chosen_rotation':0,'ocr_grid_verified':True,
         'company_bboxes':[[20,25,200,55]],'orientation_stats':{'code_hits':1,'avg_conf':.99}}]}}
    result=normalize_output(path,[item])[0]
    assert result['verified'] and result['output_rotation']==180
    assert result['half_turn_corrected_by_company']


def test_direction_pass_disables_internal_classifier_and_checks_opposite(monkeypatch):
    import numpy as np
    from modules.ocr_engine import LocalOcrEngine
    calls=[]
    class Engine:
        def __call__(self,array,**kwargs):
            calls.append(kwargs)
            return ([[[[10,10],[150,10],[150,30],[10,30]],'DT2372-01',.99],
                     [[[10,45],[150,45],[150,65],[10,65]],'图号 材料 名称',.99]],None)
    monkeypatch.setattr(LocalOcrEngine,'_get_engine',classmethod(lambda cls:Engine()))
    _,meta=LocalOcrEngine().recognize_crop_multiorientation(np.full((400,900,3),255,dtype=np.uint8),
        prefer_rotation=0,enhance_contrast=False)
    assert all(call.get('use_cls') is False for call in calls)
    assert 0 in meta['rotations_tried'] and 180 in meta['rotations_tried']
    assert meta['angle_classifier_disabled']


@pytest.mark.parametrize('metadata_angle',[0,90,180,270])
def test_real_upside_down_scan_exports_upright_company_at_bottom_right(tmp_path,metadata_angle):
    import io
    from PIL import Image,ImageDraw
    from tests.integration.test_m3_pdf_ocr_and_gui import _load_cn_font
    image=Image.new('RGB',(1800,1200),'white');draw=ImageDraw.Draw(image)
    draw.rectangle((30,30,1770,1170),outline='black',width=4)
    draw.rectangle((980,820,1760,1160),outline='black',width=3)
    for y in (900,980,1060):draw.line((980,y,1760,y),fill='black',width=3)
    for x in (1180,1520):draw.line((x,820,x,1160),fill='black',width=3)
    font=_load_cn_font(29)
    for xy,text in [((1000,840),'图号'),((1200,840),'DT2372-01'),((1000,920),'名称'),
                    ((1200,920),'前边框型材'),((1000,1000),'材料'),((1200,1000),'AL6061-T6'),
                    ((1200,1090),'安徽国轩象铝科技')]:draw.text(xy,text,font=font,fill='black')
    draw.rectangle((350,280,1100,600),outline='black',width=4)
    image=image.rotate(180)
    buf=io.BytesIO();image.save(buf,format='PNG')
    source=tmp_path/'upside-down-source.pdf';doc=pymupdf.open();page=doc.new_page(width=900,height=600)
    page.insert_image(page.rect,stream=buf.getvalue());page.set_rotation(metadata_angle)
    doc.save(source);doc.close();before=sha256_file(source)
    units,_=PdfSplitter().split_file(source,tmp_path/'stage')
    assert len(units)==1;unit=units[0]
    orientation=unit.recognition_evidence['output_orientation'][0]
    assert orientation['verified'] and orientation['output_rotation']==180
    assert unit.title_norm_bbox[0]>.45 and unit.title_norm_bbox[1]>.45
    assert sha256_file(source)==before
    from modules.ocr_engine import LocalOcrEngine
    with pymupdf.open(unit.output_file_path) as doc:
        page=doc[0];pix=page.get_pixmap(matrix=pymupdf.Matrix(2,2),alpha=False)
        rendered=Image.frombytes('RGB',(pix.width,pix.height),pix.samples)
    lines=LocalOcrEngine().recognize_image(rendered.crop((980,820,1760,1160)),use_angle_cls=False)
    assert any('DT2372-01' in line.text for line in lines)
    assert any('国轩' in line.text or '象铝' in line.text for line in lines)
    rendered.save(tmp_path/'verified-upright-preview.png')
