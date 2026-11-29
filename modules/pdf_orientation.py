"""依据图号阅读方向旋正派生 PDF，不改原始资料，不栅格化矢量页面。"""
import math
import os
from pathlib import Path
import uuid

import pymupdf

from modules.drawing_identity import normalize_drawing_no


def _title_position(page, boxes, rotation, *, displayed=False, clipped=False, frame=None):
    """将公司文字或已定位标题栏映射到最终显示坐标，含多图框裁剪。"""
    if not boxes:return None
    rect=page.rect if displayed else page.rect*page.derotation_matrix
    matrix=pymupdf.Matrix(1,1).prerotate(rotation)
    bounds=pymupdf.Rect(0,0,rect.width,rect.height)*matrix
    corners=set()
    for box in boxes:
        r=pymupdf.Rect(box)
        if displayed and clipped and frame:
            r=pymupdf.Rect(r.x0-frame.x1,r.y0-frame.y1,r.x1-frame.x1,r.y1-frame.y1)
        center=pymupdf.Point((r.x0+r.x1)/2,(r.y0+r.y1)/2)*matrix
        x=(center.x-bounds.x0)/max(bounds.width,1)
        y=(center.y-bounds.y0)/max(bounds.height,1)
        if .5<x<=1 and .5<y<=1:corners.add('right_bottom')
        elif 0<=x<.5 and 0<=y<.5:corners.add('left_top')
        else:corners.add('other')
    return next(iter(corners)) if len(corners)==1 else 'conflict'


def decide(page,plan,*,clipped=False):
    old=int(page.rotation)%360
    result={'verified':False,'original_rotation':old,'output_rotation':old,
            'reason':'未取得一致、可靠的图号阅读方向'}
    codes={candidate.normalized_value for candidate in plan.get('candidates',[])
           if candidate.code_level=='full_drawing_no' and candidate.source_type!='filename'}
    raster_backed=any(pymupdf.Rect(item['bbox']).get_area()>.5*page.rect.get_area() for item in page.get_image_info())
    if not plan.get('is_scanned') and not raster_backed and codes:
        roi=plan.get('roi')
        frame=plan.get('frame')
        if clipped and roi and frame:
            roi=[roi[0]-frame.x1,roi[1]-frame.y1,roi[2]-frame.x1,roi[3]-frame.y1]
        votes=[];title_votes=[];company_boxes=[]
        for block in page.get_text('dict')['blocks']:
            for line in block.get('lines',[]):
                text=normalize_drawing_no(''.join(span['text'] for span in line.get('spans',[])))
                if any(word in text for word in ('国轩','象铝')):
                    company=pymupdf.Rect(line['bbox'])
                    if not frame or clipped or pymupdf.Rect(frame.x1,frame.y1,frame.x2,frame.y2).intersects(company):
                        company_boxes.append(list(company))
                if not any(normalize_drawing_no(code) in text for code in codes):continue
                rect=pymupdf.Rect(line['bbox'])
                center=((rect.x0+rect.x1)/2,(rect.y0+rect.y1)/2)
                if frame and not clipped and not pymupdf.Rect(frame.x1,frame.y1,frame.x2,frame.y2).contains(center):continue
                dx,dy=line.get('dir',(1,0));angle=math.degrees(math.atan2(dy,dx))%360
                quarter=round(angle/90)*90%360
                if abs((angle-quarter+180)%360-180)>2:continue
                rotation=(-quarter)%360;votes.append(rotation)
                if roi and pymupdf.Rect(roi).intersects(rect):title_votes.append(rotation)
        selected=title_votes or votes
        if selected and len(set(selected))==1:
            position=_title_position(page,company_boxes or ([roi] if roi else []),selected[0])
            result.update(verified=position=='right_bottom',output_rotation=selected[0],basis='vector_drawing_number',
                          title_position=position,reason='图号正向且标题栏位于右下角' if position=='right_bottom'
                          else '图号方向已核实，但公司标题栏右下位置尚未核实')
            return result
    meta=plan.get('ocr_meta') or {}
    regions=[r for r in meta.get('ocr_regions',[]) if r.get('roi')==meta.get('chosen_roi')]
    rotations={int(r['chosen_rotation'])%360 for r in regions
        if r.get('orientation_stats',{}).get('code_hits',0)>=1
        and r.get('orientation_stats',{}).get('avg_conf',0)>=.90
        and r.get('ocr_grid_verified') and int(r.get('chosen_rotation',-1)) in (0,90,180,270)}
    if len(rotations)==1:
        ccw=rotations.pop()
        anchors=[box for r in regions for box in r.get('company_bboxes',[]) if len(box)==4]
        boxes=anchors or ([meta.get('chosen_roi')] if meta.get('chosen_roi') else [])
        if boxes:
            # OCR 识别行能读对不代表整页正向；品牌标题栏应落在右下，排除 180° 反向。
            position=_title_position(page,boxes,(-ccw)%360,displayed=True,clipped=clipped,frame=plan.get('frame'))
            if position=='left_top' and anchors:
                ccw=(ccw+180)%360
                result['half_turn_corrected_by_company']=True
            elif position!='right_bottom':
                result['reason']='公司标题栏位置与文字方向不一致，需核对'
                return result
        else:
            result['reason']='未定位到可核实的公司标题栏，需核对'
            return result
        result.update(verified=True,output_rotation=(old-ccw)%360,basis='title_block_ocr',
                      correction_ccw=ccw,reason='标题栏图号的OCR阅读方向已核实')
    return result


def normalize_output(path,plans,*,clipped=False):
    """仅在全部方向检查后写派生副本；每一页独立决定，未知方向保持并记录。"""
    path=Path(path);temporary=path.with_name(path.stem+'.'+uuid.uuid4().hex+'.pdf')
    try:
        with pymupdf.open(path) as doc:
            if len(doc)!=len(plans):raise ValueError('导出页数与方向计划不一致')
            decisions=[decide(page,plan,clipped=clipped) for page,plan in zip(doc,plans)]
            if any(r['output_rotation']!=r['original_rotation'] for r in decisions):
                for page,result in zip(doc,decisions):page.set_rotation(result['output_rotation'])
                doc.save(temporary)
        if temporary.is_file():os.replace(temporary,path)
        return decisions
    finally:
        temporary.unlink(missing_ok=True)
