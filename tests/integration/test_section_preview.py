from pathlib import Path
import io

import ezdxf
import pymupdf
import pytest
from PIL import Image

from modules.section_preview import pdf_section,cad_section,copy_verified,_detect_dimension_chains
from modules.ocr_engine import OcrLine
from modules.profile_dimensions import analyze
from modules.cad_parser import render_dxf_preview


def drawing_pdf(path,two=False,units=True):
    doc=pymupdf.open();p=doc.new_page(width=420,height=300)
    p.draw_rect((10,10,410,290));p.draw_rect((100,70,270,170));p.draw_rect((120,95,250,145))
    if two:p.draw_rect((320,80,380,155))
    p.draw_rect((300,230,400,280));p.insert_text((310,255),'TITLE 99999')
    p.draw_line((100,40),(270,40));p.draw_line((300,70),(300,170))
    for a,b,c in [((100,40),(108,36),(108,44)),((270,40),(262,36),(262,44)),
                  ((300,70),(296,78),(304,78)),((300,170),(296,162),(304,162))]:
        p.draw_line(a,b);p.draw_line(a,c)
    p.draw_line((100,40),(100,70));p.draw_line((270,40),(270,70))
    p.draw_line((270,70),(300,70));p.draw_line((270,170),(300,170))
    p.insert_text((165,35),'200mm' if units else '200',fontsize=10)
    p.insert_text((305,125),'100mm' if units else '100',fontsize=10)
    doc.save(path);doc.close();return path


def test_vector_pdf_original_annotated_crop_and_dimensions(tmp_path):
    p=drawing_pdf(tmp_path/'vector.pdf');out=tmp_path/'section.png'
    image,dims=pdf_section(p,out,title_roi=[300,230,400,280])
    assert image['verified'],image
    assert (dims['width_mm'],dims['height_mm'])==(200,100),dims
    with Image.open(out) as im:
        assert im.width<1400 and im.height<1000
    assert copy_verified({'recognition_evidence':{'section_preview':image,'profile_dimensions':dims}},tmp_path/'embedded.png')
    out.write_bytes(b'corrupt')
    assert copy_verified({'recognition_evidence':{'section_preview':image,'profile_dimensions':dims}},tmp_path/'stale.png') is None


def test_pdf_unmarked_units_are_still_recorded_as_mm(tmp_path):
    image,dims=pdf_section(drawing_pdf(tmp_path/'unknown.pdf',units=False),tmp_path/'section.png',title_roi=[300,230,400,280])
    assert image['verified']
    assert dims['width_mm']==200 and dims['height_mm']==100
    assert dims.get('unit_policy')=='all_mm_v1'
    assert not dims.get('assumed_mm_axes')


def test_ambiguous_pdf_does_not_choose_a_subject(tmp_path):
    image,dims=pdf_section(drawing_pdf(tmp_path/'two.pdf',two=True),tmp_path/'section.png',title_roi=[300,230,400,280])
    assert not image['verified'] and dims['width_mm'] is None


def test_scan_hidden_text_layer_is_not_trusted_as_native_dimensions(tmp_path):
    native=drawing_pdf(tmp_path/'native.pdf',units=False)
    with pymupdf.open(native) as doc:png=doc[0].get_pixmap(dpi=240,alpha=False).tobytes('png')
    doc=pymupdf.open();page=doc.new_page(width=420,height=300);page.insert_image(page.rect,stream=png)
    page.insert_text((165,35),'99999mm',render_mode=3)
    source=tmp_path/'hidden.pdf';doc.save(source);doc.close()
    image,dims=pdf_section(source,tmp_path/'section.png',title_roi=[300,230,400,280])
    assert dims['width_mm'] is None and dims['height_mm'] is None


def test_stale_cad_output_is_not_relabelled_after_renderer_failure(tmp_path):
    source=tmp_path/'source.dwg';source.write_bytes(b'DWG fixture')
    output=tmp_path/'section.png';Image.new('RGB',(50,50),'white').save(output)
    result=cad_section({'profile_image_verified':True,'annotation_bbox':[0,0,10,10]},
        source,output,lambda *a,**k:None)
    assert not result['verified'] and 'sha256' not in result


@pytest.mark.parametrize('confidence',[.99,.8])
def test_scan_ocr_requires_high_confidence_two_scale_agreement(tmp_path,confidence):
    native=drawing_pdf(tmp_path/'vector.pdf')
    with pymupdf.open(native) as doc:
        p=doc[0];pix=p.get_pixmap(dpi=240,alpha=False);width=pix.width
        entries=[]
        for block in p.get_text('dict')['blocks']:
            for line in block.get('lines',[]):
                entries.append((''.join(span['text'] for span in line['spans']),[v*240/72 for v in line['bbox']]))
        png=pix.tobytes('png')
    scanned=pymupdf.open();p=scanned.new_page(width=420,height=300);p.insert_image(p.rect,stream=png)
    source=tmp_path/'scan.pdf';scanned.save(source);scanned.close()
    class OCR:
        def recognize_image(self,image):
            scale=image.width/width
            return [OcrLine(text,confidence,[v*scale for v in box]) for text,box in entries]
    image,dims=pdf_section(source,tmp_path/'scan-section.png',title_roi=[300,230,400,280],ocr_engine=OCR())
    assert image['verified'],image
    if confidence>.98:assert dims['width_mm']==200 and dims['height_mm']==100
    else:assert dims['width_mm'] is None and dims['height_mm'] is None


def _chain_item(value, line, bbox, kind='width_mm', trusted=True):
    return {'value_mm':value,'text':str(value),'kind':kind,'line':line,
            'bbox':bbox,'trusted':trusted}


def test_dimension_chain_detects_segments_on_one_shared_line():
    """同一基线上的 25/38/45 是分段链，不能当作总宽。"""
    items=[_chain_item(v,(1408,794,2196,794),(x,754,x+46,795))
           for v,x in ((25.,1593),(38.,1776),(45.,2038))]
    items.append(_chain_item(40.,(2057,744,2057,584),(2015,557,2061,690),'height_mm'))
    chains=_detect_dimension_chains(items)
    assert 'width_mm' in chains and 'height_mm' not in chains
    assert chains['width_mm']['values']==[25.,38.,45.]
    assert chains['width_mm']['axis_range']==[1408,2196]


def test_dimension_chain_ignores_values_on_separate_lines_and_low_confidence():
    """不同基线的多值、低置信定位值、同值重复均不构成链。"""
    separate=[_chain_item(22.,(1722,228,1800,227),(1707,187,1833,225)),
              _chain_item(0.3,(1244,263,1387,263),(1297,225,1344,255)),
              _chain_item(0.,(1538,1205,1678,1205),(1552,1179,1571,1199))]
    assert _detect_dimension_chains(separate)=={}
    low=[_chain_item(v,(1408,794,2196,794),(x,754,x+46,795),trusted=False)
         for v,x in ((25.,1593),(38.,1776),(45.,2038))]
    assert _detect_dimension_chains(low)=={}
    same=[_chain_item(20.,(1,1,100,1),(10,0,40,20)),
          _chain_item(20.,(1,1,100,1),(60,0,90,20))]
    assert _detect_dimension_chains(same)=={}


def test_scan_dimension_chain_without_a_profile_does_not_produce_dimensions_or_crop(tmp_path,monkeypatch):
    """A set of numbers and lines alone is not an observed profile outline."""
    import modules.section_preview as sp
    base_doc=pymupdf.open();base_page=base_doc.new_page(width=420,height=300)
    base_page.draw_rect((10,10,410,290))
    base_page.draw_line((120,40),(260,40))    # 水平尺寸线，供 25/38/45 共享
    base_page.draw_line((230,60),(230,120))   # 竖直尺寸线，供 40 关联
    native=tmp_path/'vector.pdf';base_doc.save(native);base_doc.close()
    with pymupdf.open(native) as doc:
        png=doc[0].get_pixmap(dpi=240,alpha=False).tobytes('png')
    scanned=pymupdf.open();page=scanned.new_page(width=420,height=300)
    page.insert_image(page.rect,stream=png)
    source=tmp_path/'chain-scan.pdf';scanned.save(source);scanned.close()
    with pymupdf.open(source) as doc:
        pix=doc[0].get_pixmap(dpi=240,alpha=False);base=pix.width
    # 240dpi 下：水平线 y≈132，竖直线 x≈767；三个分段值共享水平线。
    entries=[('25',(430,100,460,115)),('38',(520,100,550,115)),
             ('45',(610,100,640,115)),('40',(770,240,800,260))]
    class OCR:
        def recognize_image(self,image):
            scale=image.width/base
            return [OcrLine(text,.99,[v*scale for v in box]) for text,box in entries]
    monkeypatch.setattr(sp,'_body',lambda *a,**k:None)
    image,dims=pdf_section(source,tmp_path/'chain-section.png',title_roi=[300,230,400,280],ocr_engine=OCR())
    assert not image['verified']
    assert dims['width_mm'] is None and dims['height_mm'] is None
    assert not dims['subject_verified']


def test_cad_reuses_original_renderer_and_keeps_dimension_extent(tmp_path):
    doc=ezdxf.new();doc.header['$INSUNITS']=4;m=doc.modelspace()
    m.add_lwpolyline([(0,0),(100,0),(100,50),(0,50)],close=True)
    m.add_circle((50,25),10)
    m.add_linear_dim(base=(0,-15),p1=(0,0),p2=(100,0),angle=0,text='200mm').render()
    m.add_linear_dim(base=(-15,0),p1=(0,0),p2=(0,50),angle=90,text='100mm').render()
    source=tmp_path/'sample.dxf';doc.saveas(source)
    evidence=analyze(source,frame=[-40,-40,180,140],title=[130,90,170,130])
    assert evidence.get('annotation_bbox'),evidence
    result=cad_section(evidence,source,tmp_path/'cad-section.png',render_dxf_preview)
    assert result['verified'],result
    assert evidence['annotation_bbox'][0]<0 and evidence['annotation_bbox'][1]<0


def test_rotated_pdf_keeps_displayed_axes_and_annotations(tmp_path):
    p=drawing_pdf(tmp_path/'rotate.pdf')
    with pymupdf.open(p) as doc:
        doc[0].set_rotation(90);doc.save(tmp_path/'rotated.pdf')
    image,dims=pdf_section(tmp_path/'rotated.pdf',tmp_path/'rotated.png',title_roi=[300,230,400,280])
    assert image['verified']
    assert dims['width_mm']==100 and dims['height_mm']==200


def test_failed_cad_renderer_cannot_rebrand_an_old_png(tmp_path):
    source=tmp_path/'source.dwg';source.write_bytes(b'new-version')
    out=tmp_path/'old.png';Image.new('RGB',(40,40),'white').save(out)
    result=cad_section({'profile_image_verified':True,'annotation_bbox':[0,0,100,50]},source,out,lambda *a,**k:None)
    assert not result['verified']


@pytest.mark.parametrize('already_approved',[False,True])
def test_pdf_section_is_embedded_with_sizes_in_a_temporary_native_ledger(tmp_path,already_approved):
    from tests.integration.test_ledger_editor import native_workbook
    from core.database import DatabaseManager
    from core.hashing import sha256_file
    import json,shutil,xlrd
    source=drawing_pdf(tmp_path/'original.pdf');png=tmp_path/'section.png'
    section,dims=pdf_section(source,png,title_roi=[300,230,400,280]);assert section['verified']
    db=DatabaseManager(tmp_path/'test.db');db.initialize();lib=db.create_library('SECTION','局部图',str(tmp_path))
    workbook=tmp_path/'ledger.xls';native_workbook(workbook)
    db.save_ledger_import(library_id=lib,workbook_path=str(workbook),workbook_sha256=sha256_file(workbook),drawing_dir_path=str(tmp_path),records=[],images=[],unlinked_files=[])
    pending=tmp_path/'PendingReview';official=tmp_path/'OfficialLibrary';pending.mkdir();official.mkdir()
    derived=(official if already_approved else pending)/'unit.pdf';shutil.copy2(source,derived)
    did=db.add_drawing_record(library_id=lib,source_name='test',source_file_path=str(source),source_sha256=sha256_file(source),
        derived_file_path=str(derived),derived_sha256=sha256_file(derived),staging_file_path='' if already_approved else str(derived),
        official_file_path=str(derived) if already_approved else '',file_format='pdf',layout_or_page='PDF:P1',
        drawing_no='GX-SECTION-002',review_status='confirmed' if already_approved else 'pending_review',
        admission_status='approved' if already_approved else 'pending_review',
        metadata_json=json.dumps({'recognition_evidence':{'section_preview':section,'profile_dimensions':dims}}))
    if already_approved:
        from core.ledger_editor import LedgerEditorService
        service=LedgerEditorService(db);state=service.load(drawing_id=did);service.save(state,state['values'])
    else:
        db.approve_drawing_admission(did,new_drawing_no='GX-SECTION-002',official_library_dir=official,pending_review_dir=pending)
    receipt=json.loads(db.get_drawing(did)['metadata_json'])['ledger_admission']
    book=xlrd.open_workbook(str(workbook));sheet=book.sheet_by_name(receipt['sheet'])
    assert sheet.cell_value(receipt['row']-1,5)==200 and sheet.cell_value(receipt['row']-1,6)==100
    assert sheet.cell_value(receipt['row']-1,14)==''
    book.release_resources();assert source.exists() and derived.exists()==already_approved

def test_old_unbounded_pdf_evidence_does_not_supply_ledger_values_or_thumbnail(tmp_path):
    from modules.profile_dimensions import for_ledger
    from modules.section_preview import section_matches_dimensions

    descriptor, dims = pdf_section(drawing_pdf(tmp_path/'clean.pdf'), tmp_path/'section.png',
                                   title_roi=[300,230,400,280])
    assert descriptor['verified']
    dims.pop('pdf_section_rule')
    assert not section_matches_dimensions(descriptor, dims)
    fields = for_ledger({'recognition_evidence':{'profile_dimensions':dims}})
    assert fields['width_mm'] is None and fields['height_mm'] is None


def test_tolerance_table_ranges_are_distinct_from_nominal_dimensions():
    from modules.section_preview import NUMBER, _normalize_dimension_text

    for table_value in ('120-400', '30–120', '6-30', '0.5-6'):
        assert not NUMBER.fullmatch(_normalize_dimension_text(table_value))
    assert NUMBER.fullmatch(_normalize_dimension_text('64.5±0. 2'))[1] == '64.5'


def test_signed_scan_uses_outer_circle_label_and_omits_stamp():
    from PIL import ImageDraw
    from modules.pdf_section_geometry import profile_mask, round_scan_profile

    picture = Image.new('RGB', (1000, 720), 'white')
    draw = ImageDraw.Draw(picture)
    draw.ellipse((385, 185, 555, 355), outline='black', width=3)
    draw.ellipse((435, 235, 505, 305), outline='black', width=2)
    draw.line((302, 144, 603, 367), fill='black', width=2)
    draw.line((449, 295, 606, 173), fill='black', width=2)
    draw.ellipse((627, 370, 789, 535), outline=(150, 10, 20), width=10)
    entries = [
        {'text':'Φ36+0.3','bbox':(269,120,326,162),'trusted':True},
        {'text':'Φ14','bbox':(587,147,648,177),'trusted':True},
        {'text':'120-400','bbox':(590,570,700,585),'trusted':True},
    ]
    body, crop, axes, basis = round_scan_profile(profile_mask(picture),entries)
    assert basis == 'verified_scan_circle'
    assert max(abs(actual-expected) for actual,expected in zip(body,(385,185,555,355))) < 13
    assert axes['width_mm']['value_mm'] == axes['height_mm']['value_mm'] == 36
    assert crop[3] < 370
