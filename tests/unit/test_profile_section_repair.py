"""矩形薄壁带填充截面的回归定义，全部使用合成临时文件。"""
from types import SimpleNamespace
import ezdxf
from PIL import Image,ImageDraw

from core.hashing import sha256_file
from modules.profile_dimensions import analyze,for_ledger
from modules.section_preview import prepare_ledger_section,crop_cached_cad_preview,main_preview_section


def hollow_profile(tmp_path):
    doc=ezdxf.new();model=doc.modelspace()
    outer=[(50,50),(64,50),(64,70),(50,70)]
    inner=[(51.5,51.5),(62.5,51.5),(62.5,68.5),(51.5,68.5)]
    for contour in (outer,inner):
        for start,end in zip(contour,contour[1:]+contour[:1]):model.add_line(start,end)
    hatch=model.add_hatch()
    hatch.paths.add_polyline_path(outer,is_closed=True,flags=1)
    hatch.paths.add_polyline_path(inner,is_closed=True,flags=0)
    model.add_lwpolyline([(150,140),(180,140),(180,170),(150,170)],close=True)
    for base,p1,p2,angle,text in (
        ((50,78),(50,70),(64,70),0,'14%%p0.1'),
        ((44,50),(50,50),(50,70),90,'20%%p0.1'),
        ((62.5,60),(62.5,60),(64,60),0,'1.5')):
        model.add_linear_dim(base=base,p1=p1,p2=p2,angle=angle,text=text).render()
    path=tmp_path/'hollow.dxf';doc.saveas(path)
    return path


def test_hatched_hollow_profile_uses_14_by_20_not_wall_thickness(tmp_path):
    path=hollow_profile(tmp_path)
    evidence=analyze(path,clip=(0,0,200,200),frame=(0,0,200,200),title=(100,0,200,35))
    assert evidence['subject_verified']
    assert evidence['width_mm']==14 and evidence['height_mm']==20
    assert evidence['profile_image_verified'] and evidence['annotation_bbox']
    fields=for_ledger({'recognition_evidence':{'profile_dimensions':evidence}})
    assert fields['width_mm']==14 and fields['height_mm']==20


def test_two_dimensioned_profiles_still_require_reconciliation(tmp_path):
    path=hollow_profile(tmp_path);doc=ezdxf.readfile(path);model=doc.modelspace()
    model.add_lwpolyline([(100,100),(114,100),(114,120),(100,120)],close=True)
    model.add_linear_dim(base=(100,128),p1=(100,120),p2=(114,120),angle=0,text='14').render()
    model.add_linear_dim(base=(94,100),p1=(100,100),p2=(100,120),angle=90,text='20').render()
    doc.saveas(path)
    evidence=analyze(path,clip=(0,0,200,200),frame=(0,0,200,200),title=(100,0,200,35))
    assert not evidence['subject_verified']
    assert for_ledger({'recognition_evidence':{'profile_dimensions':evidence}})['width_mm'] is None


def test_existing_preview_crop_keeps_original_dimensions_and_checks_version(tmp_path):
    dwg=tmp_path/'part.dwg';dwg.write_bytes(b'SYNTHETIC DWG VERSION')
    preview=tmp_path/'preview.png';image=Image.new('RGB',(400,400),'white')
    draw=ImageDraw.Draw(image)
    draw.rectangle((100,260,128,300),outline='black',width=2)
    draw.rectangle((103,263,125,297),outline='black',width=1)
    draw.text((104,243),'14',fill='black');draw.text((80,271),'20',fill='black')
    image.save(preview)
    row={'id':1,'official_file_path':str(dwg),'derived_sha256':sha256_file(dwg),'section_image_path':str(preview)}
    meta={'frame_bbox':{'x1':0,'y1':0,'x2':200,'y2':200},'frame_norm_bbox':[0,0,1,1],
          'recognition_evidence':{'preview_sha256':sha256_file(preview),'profile_dimensions':{
              'profile_image_verified':True,'annotation_bbox':[38,44,82,86]}}}
    output=tmp_path/'section.png';db=SimpleNamespace(db_path=tmp_path/'database/library.db')
    descriptor=prepare_ledger_section(db,row,meta,output)
    assert descriptor and descriptor['source_sha256']==row['derived_sha256']
    assert descriptor['source_kind']=='cad_preview_crop'
    with Image.open(descriptor['path']) as section:assert section.size==(88,84)
    assert sha256_file(preview)==meta['recognition_evidence']['preview_sha256']
    dwg.write_bytes(b'EXTERNAL CHANGE')
    assert crop_cached_cad_preview(row,meta,tmp_path/'must_not_exist.png') is None


def test_main_preview_section_crops_without_second_cad_render(tmp_path):
    dwg=tmp_path/'part.dwg';dwg.write_bytes(b'SYNTHETIC DWG VERSION')
    preview=tmp_path/'preview.png';image=Image.new('RGB',(400,400),'white')
    draw=ImageDraw.Draw(image)
    draw.rectangle((100,260,128,300),outline='black',width=2)
    draw.rectangle((103,263,125,297),outline='black',width=1)
    draw.text((104,243),'14',fill='black');draw.text((80,271),'20',fill='black')
    image.save(preview)
    evidence={'profile_image_verified':True,'annotation_bbox':[38,44,82,86]}
    output=tmp_path/'section.png'
    descriptor=main_preview_section(evidence,dwg,preview,output,[0,0,200,200],[0,0,1,1])
    assert descriptor and descriptor['verified'] is True
    assert descriptor['source_kind']=='main_preview_crop'
    assert descriptor['source_sha256']==sha256_file(dwg)
    assert descriptor['source_preview_sha256']==sha256_file(preview)
    with Image.open(descriptor['path']) as section:
        assert section.size==(88,84)


def test_main_preview_section_rejects_missing_norm_bbox_for_fallback(tmp_path):
    dwg=tmp_path/'part.dwg';dwg.write_bytes(b'SYNTHETIC DWG VERSION')
    preview=tmp_path/'preview.png';Image.new('RGB',(200,200),'white').save(preview)
    evidence={'profile_image_verified':True,'annotation_bbox':[10,10,50,50]}
    output=tmp_path/'must_not_exist.png'
    result=main_preview_section(evidence,dwg,preview,output,[0,0,100,100],None)
    assert result['verified'] is False
    assert not output.exists()
