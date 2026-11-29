"""台账局部图：保留原始线条/尺寸，不以像素推算工程尺寸。"""
from pathlib import Path
import math
import re
import shutil
import uuid
import os

from core.hashing import sha256_file

RULE='annotated_section_v1'
PDF_SECTION_RULE='bounded_pdf_profile_v2'
# 双尺度（1.0x/1.3x）文本一致且位置重合时可放宽；单尺度仍维持原 0.98 高门槛。
DUAL_SCALE_TRUSTED_CONFIDENCE = 0.88
DUAL_SCALE_RADIAL_CONFIDENCE = 0.80
UNITS={'mm':1.,'毫米':1.,'cm':10.,'厘米':10.,'m':1000.,'米':1000.,'in':25.4,'英寸':25.4}
NUMBER=re.compile(r'([0-9]+(?:\.[0-9]+)?)(?:\s*±\s*[0-9]+(?:\.[0-9]+)?)?\s*(mm|毫米|cm|厘米|m|米|in|英寸)?',re.I)


def _normalize_dimension_text(text):
    """修正扫描 OCR 对 ± 与小数公差的常见误读，仅用于尺寸标注识别。"""
    value=str(text or '').strip()
    value=value.replace('＋','+').replace('—','-').replace('–','-')
    value=value.replace('土','±').replace('士','±')
    # Range values such as 120-400 are common in the tolerance table.
    # An unsigned range dash is never evidence of a dimension tolerance.
    value=re.sub(r'(?<=\d)\s*\+\s*(?=0\.)','±',value)
    # 竖排扫描里 ± 可能丢失，20±0.2 被读成 "200. 2" 或 "20 0.2"。必须在下一行
    # 删除小数点后空格之前识别粘连形态，否则 "200. 2"->"200.2" 会被当成总长 200.2。
    # 只在原始文本的小数点后确有空格（"200. 2"）时修正；真实的 200.2（无空格）不受影响。
    glued=re.fullmatch(r'(\d{1,3})0\.\s+(\d{1,2})',value)
    if glued:
        value=f'{glued.group(1)}±0.{glued.group(2)}'
    # 274.50.3 / 274. 50. 3：主值小数与公差 "0.3" 粘连（± 被扫描丢失）。
    # 必须在删除小数点后空格之前识别；单段小数 274.5/274. 5 不受影响。
    glued_pair=re.fullmatch(r'(\d{1,4})\.\s*(\d{1,2})\s*0\.\s*(\d{1,2})',value)
    if glued_pair:
        value=f'{glued_pair.group(1)}.{glued_pair.group(2)}±0.{glued_pair.group(3)}'
    value=re.sub(r'(?<=\.)\s+(?=\d)','',value)
    # 单侧负偏差（如 78-0.4、11-0.3）：公差表范围（0-3、120-400）不会在破折号后出现 0.x，可安全转为 ±0.x。
    value=re.sub(r'(\b[1-9]\d*(?:\.\d+)?)\s*-\s*(?=0\.\d)','\\1±',value)
    if ' ' in value:
        match=re.fullmatch(r'(\d{1,3})\s*0\.\s*(\d{1,2})',value)
        if match:
            value=f'{match.group(1)}±0.{match.group(2)}'
    return re.sub(r'\s+','',value)


def asset(path,source):
    return {'rule':RULE,'verified':True,'path':str(Path(path).resolve()),
            'sha256':sha256_file(path),'source_sha256':sha256_file(source)}


def copy_verified(meta,output):
    evidence = meta.get('recognition_evidence') or {}
    item = evidence.get('section_preview') or {}
    if item.get('rule')!=RULE or item.get('verified') is not True:return None
    if not section_matches_dimensions(item, evidence.get('profile_dimensions')):return None
    source=Path(str(item.get('path') or ''))
    if not source.is_file() or sha256_file(source)!=item.get('sha256'):return None
    from PIL import Image
    try:
        with Image.open(source) as im:
            im.verify()
        shutil.copy2(source,output)
        return str(output)
    except (OSError,ValueError):return None


def _section_crop_evidence(dimensions):
    """优先用宽松出图判据；旧数据无新字段时回退严格判据。"""
    if not isinstance(dimensions, dict):
        return None, None
    if dimensions.get("section_preview_ready") is True:
        crop = dimensions.get("section_preview_bbox")
        if crop and len(crop) == 4:
            return list(crop), "section_preview_bbox"
    if dimensions.get("profile_image_verified") is True:
        crop = dimensions.get("annotation_bbox")
        if crop and len(crop) == 4:
            return list(crop), "annotation_bbox"
    return None, None


def section_matches_dimensions(section, dimensions):
    """Reject a saved crop when current CAD evidence no longer supports its bounds."""
    dimensions = dimensions or {}
    if section.get('source_kind') in ('pdf_vector', 'pdf_scan') or dimensions.get('coordinate_space') == 'preview_pixels':
        return (dimensions.get('pdf_section_rule') == PDF_SECTION_RULE
                and dimensions.get('subject_verified') is True
                and section.get('pdf_section_rule') == PDF_SECTION_RULE
                and section.get('crop_bbox') == dimensions.get('section_preview_bbox')
                and section.get('source_sha256') == dimensions.get('source_sha256'))
    if not dimensions.get('dimension_rule'):
        return True
    if not dimensions.get('subject_verified'):
        return False
    expected, _ = _section_crop_evidence(dimensions)
    actual = section.get('crop_bbox')
    if not expected or not actual or len(actual) != 4:
        return False
    return all(math.isclose(a, b, abs_tol=0.005) for a, b in zip(actual, expected))


def frame_preview_bounds(meta, image_size):
    """Recover the plot transform for old frameless previews with a saved ROI."""
    normalized = meta.get("frame_norm_bbox")
    if normalized:
        return normalized
    from modules.cad_parser import ATTRIBUTE_SHEET_METHOD
    frame = meta.get("frame_bbox")
    if not isinstance(frame, dict) or frame.get("detection_method") != ATTRIBUTE_SHEET_METHOD:
        return None
    try:
        x1, y1, x2, y2 = (float(frame[key]) for key in ("x1", "y1", "x2", "y2"))
        tx1, ty1, tx2, ty2 = map(float, meta["title_block_bbox"])
        nx1, ny1, nx2, ny2 = map(float, meta["title_norm_bbox"])
        width, height = image_size
        if not (x1 <= tx1 < tx2 <= x2 and y1 <= ty1 < ty2 <= y2
                and 0 < nx1 < nx2 < 1 and 0 < ny1 < ny2 < 1 and width > 0 and height > 0):
            return None
        sx = (nx2 - nx1) / (tx2 - tx1)
        sy = (ny2 - ny1) / (ty2 - ty1)
        if not math.isclose(sx * width, sy * height, rel_tol=0.005):
            return None
        bounds = (nx1 + (x1 - tx1) * sx, ny1 - (y2 - ty2) * sy,
                  nx2 + (x2 - tx2) * sx, ny2 - (y1 - ty1) * sy)
        return bounds if min(bounds) >= 0 and max(bounds) <= 1 else None
    except (KeyError, TypeError, ValueError):
        return None


def read_cached_cad_section(row,meta):
    """从已绑定当前文件版本的原始 PNG 裁主体和尺寸；不启动 CAD、不截取界面。"""
    from PIL import Image
    evidence=meta.get('recognition_evidence') or {}
    dimensions=evidence.get('profile_dimensions') or {}
    crop,crop_source=_section_crop_evidence(dimensions)
    frame=meta.get('frame_bbox')
    source=Path(row.get('official_file_path') or row.get('staging_file_path') or row.get('derived_file_path') or '')
    preview=Path(row.get('section_image_path') or '')
    if (not crop or not frame
            or not source.is_file() or not preview.is_file() or not row.get('derived_sha256')
            or not evidence.get('preview_sha256')):return None
    if sha256_file(source)!=row['derived_sha256'] or sha256_file(preview)!=evidence['preview_sha256']:return None
    try:
        if isinstance(frame,dict):frame=[frame[key] for key in ('x1','y1','x2','y2')]
        with Image.open(preview) as image:
            normalized = frame_preview_bounds(meta, image.size)
            if not normalized:
                return None
            width,height=image.size;fx1,fy1,fx2,fy2=frame;nx1,ny1,nx2,ny2=normalized
            if fx2<=fx1 or fy2<=fy1:return None
            rectangle=[(nx1+(crop[0]-fx1)/(fx2-fx1)*(nx2-nx1))*width,
                       (ny2-(crop[3]-fy1)/(fy2-fy1)*(ny2-ny1))*height,
                       (nx1+(crop[2]-fx1)/(fx2-fx1)*(nx2-nx1))*width,
                       (ny2-(crop[1]-fy1)/(fy2-fy1)*(ny2-ny1))*height]
            if not (0<=rectangle[0]<rectangle[2]<=width and 0<=rectangle[1]<rectangle[3]<=height):return None
            rectangle=[math.floor(rectangle[0]),math.floor(rectangle[1]),math.ceil(rectangle[2]),math.ceil(rectangle[3])]
            if rectangle[2]-rectangle[0]<12 or rectangle[3]-rectangle[1]<12:return None
            section=image.crop(rectangle).convert('RGB')
            import numpy as np
            if float(np.asarray(section.convert('L')).std())<2:return None
        if sha256_file(source)!=row['derived_sha256'] or sha256_file(preview)!=evidence['preview_sha256']:
            return None
        sx=(nx2-nx1)/(fx2-fx1)
        sy=(ny2-ny1)/(fy2-fy1)
        projection={'crop_space':'CAD_WCS','status':'RESOLVED',
                    'crop_pixel_bounds':rectangle,'transforms':[
            {'from':'CAD_WCS','to':'PREVIEW_NORMALIZED','matrix':[
                [sx,0,nx1-fx1*sx],[0,-sy,ny2+fy1*sy],[0,0,1]]},
            {'from':'PREVIEW_NORMALIZED','to':'PREVIEW_PIXELS','matrix':[
                [width,0,0],[0,height,0],[0,0,1]]},
            {'from':'PREVIEW_PIXELS','to':'CROP_PIXELS','matrix':[
                [1,0,-rectangle[0]],[0,1,-rectangle[1]],[0,0,1]]},
        ]}
        return section, dict(source_kind='cad_preview_crop', crop_bbox=crop,
            source_preview_sha256=evidence['preview_sha256'], crop_source=crop_source,
            region_projection=projection)
    except (OSError,ValueError,TypeError,KeyError):return None


def crop_cached_cad_preview(row,meta,output):
    crop = read_cached_cad_section(row, meta)
    if crop is None:
        return None
    section, descriptor = crop
    try:
        section.save(output, 'PNG')
        return dict(rule=RULE, verified=True, path=str(Path(output).resolve()),
                    sha256=sha256_file(output), source_sha256=row['derived_sha256'], **descriptor)
    except (OSError, ValueError):
        return None


def main_preview_section(profile_evidence,source,preview_png,output,frame_bbox,frame_norm_bbox):
    """从本次拆分已生成的主预览图裁剪台账局部图，不再次启动 AutoCAD。

    仅做图片裁剪；尺寸证据仍来自 profile_dimensions 对 DXF 原生文字/几何的分析。
    任一前提不满足时返回 verified=False，由调用方回退到原有二次 CAD 渲染。
    """
    crop,crop_source=_section_crop_evidence(profile_evidence)
    if not crop:
        return {'verified':False,'reason':'主体或原尺寸范围尚未核实'}
    frame=list(frame_bbox) if frame_bbox else None
    if not frame or len(frame)!=4 or not frame_norm_bbox or len(frame_norm_bbox)!=4:
        return {'verified':False,'reason':'主预览裁剪缺少图框归一化范围'}
    source=Path(source);preview=Path(preview_png)
    if not source.is_file() or not preview.is_file():
        return {'verified':False,'reason':'主预览或拆分件不存在'}
    row={
        'official_file_path':str(source.resolve()),
        'derived_sha256':sha256_file(source),
        'section_image_path':str(preview.resolve()),
    }
    meta={
        'frame_bbox':list(frame_bbox),
        'frame_norm_bbox':list(frame_norm_bbox),
        'recognition_evidence':{
            'preview_sha256':sha256_file(preview),
            'profile_dimensions':profile_evidence,
        },
    }
    from modules.section_regions import publish_section_image

    target=Path(output)
    temporary=target.with_name(target.stem+'.'+uuid.uuid4().hex+'.png')
    try:
        descriptor=crop_cached_cad_preview(row,meta,temporary)
        if not descriptor:
            return {'verified':False,'reason':'主预览裁剪不可用'}
        path=publish_section_image(temporary,target)
        descriptor['path']=str(path.resolve())
    except OSError:
        return {'verified':False,'reason':'主预览截面图发布失败'}
    finally:
        temporary.unlink(missing_ok=True)
    descriptor.update(source_kind='main_preview_crop',source_preview_path=str(preview.resolve()),crop_source=crop_source)
    return descriptor


def prepare_ledger_section(db,row,meta,output,guard=None):
    """保存时修复缺失的截面缓存；永久资源放数据库旁的受管缓存，不污染源总账目录。"""
    output=Path(output)
    current=Path(row.get('official_file_path') or row.get('staging_file_path') or row.get('derived_file_path') or '')
    if not current.is_file() or not row.get('derived_sha256') or sha256_file(current)!=row['derived_sha256']:return None
    cached=(meta.get('recognition_evidence') or {}).get('section_preview') or {}
    copied=copy_verified(meta,output) if cached.get('source_sha256')==row['derived_sha256'] else None
    descriptor=dict(cached) if copied else crop_cached_cad_preview(row,meta,output)
    if not descriptor:return None
    directory=db.db_path.resolve().parent/(db.db_path.name+'.section-cache')
    if guard:guard.assert_writable(directory,operation='section_cache')
    directory.mkdir(parents=True,exist_ok=True)
    digest=sha256_file(output);target=directory/f"drawing_{row['id']}_{digest}.png"
    if target.is_symlink() or target.resolve().parent!=directory:raise ValueError('截面缓存路径越界')
    temporary=directory/(uuid.uuid4().hex+'.tmp')
    try:
        shutil.copyfile(output,temporary)
        with temporary.open('r+b') as stream:os.fsync(stream.fileno())
        os.replace(temporary,target)
    finally:temporary.unlink(missing_ok=True)
    descriptor.update(path=str(target),sha256=digest)
    return descriptor


def cad_section(evidence,source,output,renderer,layout='Model',*,render_options=None):
    """复用调用方已有 CAD 渲染器，只改变本次局部渲染窗口。"""
    box=evidence.get('annotation_bbox')
    if not evidence.get('profile_image_verified') or not box:return {'verified':False,'reason':'主体或原尺寸范围尚未核实'}
    from modules.section_regions import publish_section_image

    output=Path(output);temporary=output.with_name(output.stem+'.'+uuid.uuid4().hex+'.png')
    try:
        before=sha256_file(source)
        renderer(source,temporary,layout_name=layout,clip_bbox=tuple(box),title_roi=None,**(render_options or {}))
        from PIL import Image
        with Image.open(temporary) as image:image.verify()
        import numpy as np
        with Image.open(temporary) as image:
            gray=np.asarray(image.convert('L'))
            if float(gray.std())<2 or float(np.mean(gray<200))<=.00005:
                raise ValueError('局部渲染为空白或无法辨认')
        if sha256_file(source)!=before:raise ValueError('局部渲染期间源文件已变化')
        output=publish_section_image(temporary,output)
        result=asset(output,source);result['crop_bbox']=box
        result['region_projection']={'crop_space':'CAD_WCS','status':'UNVERIFIABLE','transforms':[]}
        return result
    except Exception as exc:
        temporary.unlink(missing_ok=True)
        return {'verified':False,'reason':'局部渲染未完成：'+type(exc).__name__}


def _body(binary,title=None):
    import cv2
    mask=binary.copy();h,w=mask.shape
    pad=max(3,int(min(w,h)*.02));mask[:pad]=0;mask[-pad:]=0;mask[:,:pad]=0;mask[:,-pad:]=0
    if title:
        x1,y1,x2,y2=map(int,title);mask[max(0,y1):min(h,y2+1),max(0,x1):min(w,x2+1)]=0
    contours,hierarchy=cv2.findContours(mask,cv2.RETR_TREE,cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:return None
    import numpy as np
    hierarchy=np.asarray(hierarchy).reshape(-1,4)
    candidates=[]
    for index,contour in enumerate(contours):
        depth=0;parent=int(hierarchy[index][3])
        while parent>=0:depth+=1;parent=int(hierarchy[parent][3])
        child=int(hierarchy[index][2])
        # 扫描图只接受有内孔证据的主体白区；标注延长线形成的空格不当型材。
        if depth%2!=1 or child<0 or abs(cv2.contourArea(contours[child]))<.003*w*h:continue
        x,y,bw,bh=cv2.boundingRect(contour);area=abs(cv2.contourArea(contour))
        if min(bw,bh)<max(20,min(w,h)*.04) or not (.006*w*h<area<.55*w*h):continue
        if area<.2*bw*bh or x<=pad or y<=pad or x+bw>=w-pad or y+bh>=h-pad:continue
        rect=(x,y,x+bw,y+bh)
        if title and not(rect[2]<title[0] or rect[0]>title[2] or rect[3]<title[1] or rect[1]>title[3]):continue
        candidates.append(rect)
    outer=[]
    for b in sorted(set(candidates)):
        if any(a!=b and a[0]<=b[0] and a[1]<=b[1] and a[2]>=b[2] and a[3]>=b[3] for a in candidates):continue
        outer.append(b)
    return outer[0] if len(outer)==1 else None


def _vector_bodies(page,sx,sy,title):
    import pymupdf
    candidates=[];area=page.rect.width*sx*page.rect.height*sy
    for path in page.get_drawings():
        if not path.get('closePath') and not any(item[0]=='re' for item in path['items']):continue
        r=pymupdf.Rect(path['rect'])*page.rotation_matrix
        b=(r.x0*sx,r.y0*sy,r.x1*sx,r.y1*sy)
        if not .006*area<(b[2]-b[0])*(b[3]-b[1])<.55*area:continue
        if title and not(b[2]<title[0] or b[0]>title[2] or b[3]<title[1] or b[1]>title[3]):continue
        candidates.append(b)
    return [b for b in sorted(set(candidates)) if not any(a!=b and a[0]<=b[0] and a[1]<=b[1] and a[2]>=b[2] and a[3]>=b[3] for a in candidates)]


def _dimension_lines(binary,body):
    import cv2
    import numpy as np
    raw=cv2.HoughLinesP(binary,1,math.pi/180,threshold=8,minLineLength=5,maxLineGap=3)
    segments=[tuple(map(float,l)) for l in np.asarray(raw).reshape(-1,4)] if raw is not None else []
    x1,y1,x2,y2=body;size=min(x2-x1,y2-y1);lines=[]
    def arrow(x,y,kind):
        radius=int(max(14,min(40,size*.12)));ix,iy=int(x),int(y)
        left,top=max(0,ix-radius),max(0,iy-radius)
        points=np.argwhere(binary[top:min(binary.shape[0],iy+radius+1),left:min(binary.shape[1],ix+radius+1)]>0)
        if not len(points):return False
        dy=points[:,0]+top-y;dx=points[:,1]+left-x
        diagonal=(abs(dx)>3)&(abs(dy)>3)&(dx*dx+dy*dy<radius*radius)
        side=dy if kind=='width_mm' else dx
        return int(np.count_nonzero(diagonal&(side>3)))>=4 and int(np.count_nonzero(diagonal&(side< -3)))>=4
    for a,b,c,d in segments:
        if abs(d-b)<=2 and abs(c-a)>size*.2 and (b<y1-3 or b>y2+3):
            if min(a,c)<x1-size*.1 or max(a,c)>x2+size*.1:continue
            kind='width_mm'
        elif abs(c-a)<=2 and abs(d-b)>size*.2 and (a<x1-3 or a>x2+3):
            if min(b,d)<y1-size*.1 or max(b,d)>y2+size*.1:continue
            kind='height_mm'
        else:continue
        if arrow(a,b,kind) and arrow(c,d,kind):lines.append((kind,(a,b,c,d)))
    return lines


def _chain_on_selected_baseline(entries, selected, kind, *, tolerance=8):
    """判断选中标注所在尺寸线上是否聚集了多个不同的分段值。

    新几何架构先用四条真实轮廓边确定主体，再用某条尺寸线上的一个标注给出
    宽/高；但 DK2406-01 的水平基线上同时有 40.5/36/18/25/38/45 等分段值，
    选中 11.9 只是其中一段。按「不臆测、不按未识别链段求和」硬规则，
    发现同基线多值即判该方向不可作总尺寸，留空待核对（出图不受影响）。

    返回链证据 dict 或 None。只认 trusted 标注；容差、表格范围不算尺寸值。
    """
    label = selected.get('p1') or []
    if len(label) < 2:
        return None
    a, b = label[0], label[1]
    horizontal = kind == 'width_mm'
    baseline = b if horizontal else a
    values = set()
    for entry in entries:
        if not entry.get('trusted'):
            continue
        x1, y1, x2, y2 = entry['bbox']
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        if abs((cy if horizontal else cx) - baseline) > tolerance:
            continue
        match = NUMBER.fullmatch(_normalize_dimension_text(entry['text']))
        if not match or float(match[1]) <= 0:
            continue
        values.add(round(float(match[1]), 4))
        if len(values) >= 2:
            break
    if len(values) < 2:
        return None
    return {'baseline': baseline, 'values': sorted(values), 'selected': selected.get('value_mm')}


def _detect_dimension_chains(associated):
    """检测扫描件的分段尺寸链：同一条尺寸线上出现多个不同的 trusted 标注。

    细长型材的总尺寸常被拆成相邻分段（如 DK2406-01 的 25 / 38 / 45 共用一条
    基线，真值总宽是各段之和 + 翼板宽）；此时任一单值都不代表总宽/总高。
    按项目硬规则「不臆测、不按未识别的链段求和」，返回被链占据的方向，
    由调用方把该方向留空待核对。只认 trusted 标注，低置信定位值不参与，
    且不改变主体定位与宽松出图。

    返回 {kind: chain_evidence}，chain_evidence 含 line / values / axis_range，
    仅作审计留痕，不参与求和。
    """
    groups = []
    for item in associated:
        if not item.get('trusted'):
            continue
        a, b, c, d = item['line']
        kind = item['kind']
        if kind == 'width_mm':
            baseline, lo, hi = (b + d) / 2.0, min(a, c), max(a, c)
        else:
            baseline, lo, hi = (a + c) / 2.0, min(b, d), max(b, d)
        placed = False
        for group in groups:
            if (group['kind'] == kind and abs(group['baseline'] - baseline) <= 6
                    and min(hi, group['hi']) - max(lo, group['lo']) > 0):
                group['items'].append(item)
                group['lo'] = min(group['lo'], lo)
                group['hi'] = max(group['hi'], hi)
                placed = True
                break
        if not placed:
            groups.append({'kind': kind, 'baseline': baseline,
                           'lo': lo, 'hi': hi, 'items': [item]})
    chains = {}
    for group in groups:
        items = group['items']
        distinct = {round(float(item['value_mm']), 4) for item in items}
        if len(distinct) < 2:
            continue
        # 标注投影中心需沿主轴分散，排除「主尺寸 + 公差小数」被拆读成两条的情况。
        axis = 0 if group['kind'] == 'width_mm' else 1
        centers = sorted(((item['bbox'][0] + item['bbox'][2]) / 2.0 if axis == 0
                          else (item['bbox'][1] + item['bbox'][3]) / 2.0) for item in items)
        text_span = max((item['bbox'][2] - item['bbox'][0]) if axis == 0
                        else (item['bbox'][3] - item['bbox'][1]) for item in items)
        if centers[-1] - centers[0] < max(30.0, text_span * 0.8):
            continue
        kind = group['kind']
        evidence = {'line': list(items[0]['line']), 'values': sorted(distinct),
                    'axis_range': [group['lo'], group['hi']]}
        previous = chains.get(kind)
        if previous is None or len(evidence['values']) > len(previous['values']):
            chains[kind] = evidence
    return chains


def _read_overall_dimension_strip(image, body, annotation, engine, axis, *, open_profile=False, side_override=None, line_margin=None):
    """Read a geometrically verified dimension on its own, upright."""
    from PIL import Image
    unit = min(image.size)
    p1,p2 = annotation['p1'], annotation['p2']
    bx,by,br,bb = annotation['bbox']
    gap = unit*(.002 if open_profile else .003)
    margin = int(line_margin) if line_margin is not None else 0
    if axis == 'height_mm':
        x = (p1[0]+p2[0])/2
        y1,y2 = sorted((p1[1],p2[1]))
        reach = max(unit*.045,(br-bx)*1.6)
        left_side = (x < (body[0]+body[2])/2) if side_override is None else bool(side_override)
        left = int(max(0, x-reach if left_side else x+gap-margin))
        right = int(min(image.width, x-gap+margin if left_side else x+reach))
        top,bottom = int(max(0,y1)),int(min(image.height,y2))
    else:
        y = (p1[1]+p2[1])/2
        x1,x2 = sorted((p1[0],p2[0]))
        reach = max(unit*(.06 if open_profile else .045),(bb-by)*1.6)
        above = (y < (body[1]+body[3])/2) if side_override is None else bool(side_override)
        left,right = int(max(0,x1)),int(min(image.width,x2))
        top = (round if open_profile else int)(max(0, y-reach if above else y+gap-margin))
        bottom = int(min(image.height, y-gap+margin if above else y+reach))
    if min(right-left,bottom-top) < 6:
        return None
    region = image.crop((left,top,right,bottom))
    if axis == 'height_mm':
        region = region.transpose(Image.Transpose.ROTATE_270)
    candidates = []
    for scale in (1,1.35):
        data = engine.recognize_image(region if scale==1 else region.resize(
            (round(region.width*scale),round(region.height*scale)), Image.Resampling.LANCZOS))
        valid = {}
        signs = [line for line in data if line.text.strip() in ('+', '±', '土', '士')
                 and line.confidence >= .6]
        for line in data:
            tx1,ty1,tx2,ty2 = (value/scale for value in line.bbox)
            if not (0 <= tx1 < tx2 <= region.width and 0 <= ty1 < ty2 <= region.height):
                continue
            text = _normalize_dimension_text(line.text)
            match = NUMBER.fullmatch(text)
            if not match and open_profile:
                # A signed fractional deviation in a verified dimension strip.
                match = re.fullmatch(r'(\d+(?:\.\d+)?)[+-]0\.\d+', text)
            minimum_confidence = .90 if open_profile else .93
            if not match or float(match[1]) <= 0 or line.confidence < minimum_confidence:
                continue
            # In a fragmented 52 + 0.3 the number immediately before the
            # tolerance sign is nominal. Ignore separate tokens after it.
            same_row_signs = [mark.bbox for mark in signs
                              if min(ty2*scale,mark.bbox[3])-max(ty1*scale,mark.bbox[1])
                              > (ty2-ty1)*scale*.5]
            if same_row_signs and not any(
                    abs(tx2*scale-mark[0]) < (ty2-ty1)*scale*.7 for mark in same_row_signs):
                continue
            box = ([left+ty1,bottom-tx2,left+ty2,bottom-tx1] if axis=='height_mm'
                   else [left+tx1,top+ty1,left+tx2,top+ty2])
            valid[float(match[1])] = (text,box)
        candidates.append(valid)
    common = candidates[0].keys() & candidates[1].keys()
    if len(common) != 1:
        return None
    value = next(iter(common))
    text, box = candidates[0][value]
    _, other_box = candidates[1][value]
    if max(abs(a-b) for a,b in zip(box,other_box)) > max(12,unit*.012):
        return None
    return {**annotation,'text':text,'bbox':box,'value_mm':value,'trusted':True}


def _rotated_dimension_entries(image,ocr_engine):
    """补读竖排尺寸数字；坐标反映射回原始预览图像素。"""
    import numpy as np
    from PIL import Image
    from modules.ocr_engine import map_bbox_from_rot90
    result=[]
    for k in (1,3):
        angle=(90*k)%360
        rotated=Image.fromarray(np.rot90(np.asarray(image),k=k))
        enlarged=rotated.resize((int(rotated.width*1.3),int(rotated.height*1.3)))
        first=ocr_engine.recognize_image(rotated)
        second=ocr_engine.recognize_image(enlarged)
        mapped_second=[]
        for other in second:
            normalized=_normalize_dimension_text(other.text)
            if NUMBER.fullmatch(normalized):
                # 第二遍是在“旋转后放大”的图上识别，反映射要传未旋转的放大尺寸。
                mapped=map_bbox_from_rot90(other.bbox,angle,
                                           int(image.width*1.3),int(image.height*1.3))
                mapped_second.append((other,[v/1.3 for v in mapped]))
        for item in first:
            normalized=_normalize_dimension_text(item.text)
            if not NUMBER.fullmatch(normalized):
                continue
            box=map_bbox_from_rot90(item.bbox,angle,image.width,image.height)
            trusted=False;locatable=False
            for other,other_box in mapped_second:
                if item.text.strip()!=other.text.strip():continue
                inter_w=max(0.0,min(box[2],other_box[2])-max(box[0],other_box[0]))
                inter_h=max(0.0,min(box[3],other_box[3])-max(box[1],other_box[1]))
                inter=inter_w*inter_h
                union=max(1.0,(box[2]-box[0])*(box[3]-box[1])+(other_box[2]-other_box[0])*(other_box[3]-other_box[1])-inter)
                near=(max(abs(a-b) for a,b in zip(box,other_box))<max(8,(box[3]-box[1])*.3)
                      or (inter/union)>=0.65)
                if not near:continue
                confidence=min(item.confidence,other.confidence)
                if confidence>=DUAL_SCALE_TRUSTED_CONFIDENCE:
                    trusted=True;locatable=True;break
                if confidence>=.65:locatable=True
            result.append({'text':item.text.strip(),'bbox':box,'trusted':trusted,'locatable':locatable})
    return result


def _match_trusted_entry_on_line(entries, line, axis, unit):
    """从整页双尺度已核信标注中匹配紧贴指定尺寸线的唯一高可信数字。"""
    if not entries:
        return None
    horizontal = axis == 'width_mm'
    a, b, c, d = line if horizontal else (line[1], line[0], line[3], line[2])
    lo, hi = sorted((a, c))
    span = hi - lo
    across = (b + d) / 2.0
    hits = []
    for entry in entries:
        if not entry.get('trusted'):
            continue
        text = _normalize_dimension_text(entry.get('text', ''))
        match = NUMBER.fullmatch(text)
        if not match or float(match[1]) < 1.0:
            continue
        box = entry.get('bbox') or ()
        if len(box) != 4:
            continue
        bw, bh = box[2] - box[0], box[3] - box[1]
        if horizontal and len(text) > 1 and bw < bh * 0.9:
            continue
        if not horizontal and len(text) > 1 and bh < bw * 1.2:
            continue
        cx, cy = (box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0
        text_along, text_across = (cx, cy) if horizontal else (cy, cx)
        cross_size = bh if horizontal else bw
        if not (lo - span * 0.13 <= text_along <= hi + span * 0.13):
            continue
        distance = abs(across - text_across)
        if distance > max(unit * 0.012, cross_size * 0.85) or distance < cross_size * 0.17:
            continue
        hits.append((distance, float(match[1]), text, list(box)))
    if not hits:
        return None
    multi_char = [item for item in hits if len(item[2]) > 1]
    if multi_char:
        hits = multi_char
    distinct = {round(item[1], 4) for item in hits}
    if len(distinct) != 1:
        return None
    _, value, text, box = min(hits, key=lambda item: item[0])
    return {
        'value_mm': value,
        'p1': [line[0], line[1]],
        'p2': [line[2], line[3]],
        'text': text,
        'bbox': box,
        'handle': 'PDF标注',
        'trusted': True,
    }


def _is_covered_by_thick(body, thick_body, *, min_overlap: float = 0.80, min_area_ratio: float = 1.45) -> bool:
    """判断现有主体是否仅是大得多的粗实线全截面中的局部区域。"""
    if not body or not thick_body:
        return False
    b_area = max(1, (body[2] - body[0]) * (body[3] - body[1]))
    t_area = (thick_body[2] - thick_body[0]) * (thick_body[3] - thick_body[1])
    if t_area <= b_area * min_area_ratio:
        return False
    ix = max(0, min(body[2], thick_body[2]) - max(body[0], thick_body[0]))
    iy = max(0, min(body[3], thick_body[3]) - max(body[1], thick_body[1]))
    return (ix * iy) / b_area >= min_overlap


def _read_thick_line_dimensions(image, body, lines, engine, *, entries=None, has_rotated_entries=False):
    """粗线兜底路径补扫：沿主体四周足够长且与主体对齐的外部尺寸线条带重读宽/高标注。

    只接受位于主体外侧合理间距内、覆盖主体 55% 以上且与主体投影重叠 >= 50% 的尺寸线；
    若最长线被多标注干扰，依次尝试同方向次长候选基线；条带重读要求两次尺度一致且高置信，
    否则留空待核对（宁缺毋滥）。
    """
    unit = min(image.size)
    img_w, img_h = image.size
    results = {}
    rotated_cache = None if not has_rotated_entries else ()
    for kind in ('width_mm', 'height_mm'):
        axis = 0 if kind == 'width_mm' else 1
        blo, bhi = (body[1], body[3]) if axis == 0 else (body[0], body[2])
        body_lo, body_hi = (body[0], body[2]) if axis == 0 else (body[1], body[3])
        extent = body_hi - body_lo
        if extent <= 0:
            continue
        reach = unit * 0.12
        cross_dim = img_h if axis == 0 else img_w
        border_margin = cross_dim * 0.048
        near_values = []
        for entry in (entries or ()):
            etext = _normalize_dimension_text(entry.get('text', ''))
            ematch = NUMBER.fullmatch(etext)
            ebox = entry.get('bbox') or ()
            if not ematch or len(ebox) != 4 or not (entry.get('trusted') or entry.get('locatable')):
                continue
            ecx, ecy = (ebox[0] + ebox[2]) / 2.0, (ebox[1] + ebox[3]) / 2.0
            e_along, e_across = (ecx, ecy) if axis == 0 else (ecy, ecx)
            if body_lo - extent * 0.1 <= e_along <= body_hi + extent * 0.1 and blo - reach <= e_across <= bhi + reach:
                near_values.append(float(ematch[1]))
        max_near_value = max(near_values, default=0.0)
        candidates = []
        for line_kind, (a, b, c, d) in lines:
            if line_kind != kind:
                continue
            lo, hi = ((min(a, c), max(a, c)) if axis == 0 else (min(b, d), max(b, d)))
            span = hi - lo
            if span < extent * 0.55:
                continue
            overlap = min(hi, body_hi) - max(lo, body_lo)
            if overlap < extent * 0.50 or overlap < span * 0.45:
                continue
            if span > extent * 1.15 and overlap < span * 0.60:
                continue
            across = (b + d) / 2.0 if axis == 0 else (a + c) / 2.0
            if across < border_margin or across > cross_dim - border_margin:
                continue
            # 尺寸线应画在主体外侧合理间距内；外轮廓整边（>=80% 跨度）严禁内缩（避免误把自身
            # 粗边界当标注线），仅对 <80% 跨度的缺口内缘线允许 <=6px 贴边容差（如 T 形脚底尺寸线）。
            edge_inset = 6.0 if overlap < extent * 0.80 else 0.0
            if blo - reach <= across <= bhi + reach and not (blo + edge_inset <= across <= bhi - edge_inset):
                dist_to_body = max(0.0, (blo - across) if across < blo else (across - bhi))
                candidates.append((overlap, -dist_to_body, span, across, (a, b, c, d)))
        if not candidates:
            continue
        candidates.sort(reverse=True)
        tried_baselines: list[float] = []
        for _, _, _, across, (a, b, c, d) in candidates:
            if any(abs(across - seen) <= 6.0 for seen in tried_baselines):
                continue
            tried_baselines.append(across)
            pseudo = {'p1': [a, b], 'p2': [c, d],
                      'bbox': [min(a, c), min(b, d), max(a, c), max(b, d)],
                      'text': '', 'value_mm': 0}
            updated = None
            trusted_hit = _match_trusted_entry_on_line(entries, (a, b, c, d), kind, unit)
            if trusted_hit and len(trusted_hit.get('text', '').strip()) > 1 and extent / trusted_hit['value_mm'] <= 75.0:
                updated = trusted_hit
            if updated is None and kind == 'height_mm' and engine is not None and not has_rotated_entries:
                if rotated_cache is None:
                    rotated_cache = _rotated_dimension_entries(image, engine)
                rot_hit = _match_trusted_entry_on_line(rotated_cache, (a, b, c, d), kind, unit)
                if rot_hit and extent / rot_hit['value_mm'] <= 75.0:
                    updated = rot_hit
            if updated is None and engine is not None:
                # 仅在整页双尺度未命中时按默认外侧(3px容差)及对称侧(6px容差)各重读一次条带，
                # 并校验重读标注确实紧贴当前候选尺寸线，避免跨缝拾取更小局部台肩尺寸。
                mid_body = (blo + bhi) / 2.0
                default_side = across < mid_body
                for side, margin in ((default_side, 3), (not default_side, 6)):
                    cand = _read_overall_dimension_strip(
                        image, body, pseudo, engine, kind, side_override=side, line_margin=margin
                    )
                    if not cand or cand.get('value_mm', 0) < 1.0 or extent / cand['value_mm'] > 75.0:
                        continue
                    cbox = cand.get('bbox') or ()
                    if len(cbox) == 4:
                        c_across = ((cbox[1] + cbox[3]) / 2.0) if axis == 0 else ((cbox[0] + cbox[2]) / 2.0)
                        c_size = (cbox[3] - cbox[1]) if axis == 0 else (cbox[2] - cbox[0])
                        if abs(across - c_across) > max(unit * 0.015, c_size * 0.95):
                            continue
                    updated = cand
                    break
            if updated is None and trusted_hit and extent / trusted_hit['value_mm'] <= 75.0:
                updated = trusted_hit
            if updated and max_near_value > 0 and updated['value_mm'] < max_near_value * 0.65:
                updated = None
            if updated:
                results[kind] = updated
                break
            if len(tried_baselines) >= 3:
                break
    if 'width_mm' in results and 'height_mm' in results:
        bw = body[2] - body[0]
        bh = body[3] - body[1]
        vw = results['width_mm'].get('value_mm') or 0
        vh = results['height_mm'].get('value_mm') or 0
        if bw > 0 and bh > 0 and vw > 0 and vh > 0:
            pixel_ratio = bh / bw
            val_ratio = vh / vw
            if max(pixel_ratio / val_ratio, val_ratio / pixel_ratio) > 4.0:
                results.clear()
    return results


def _recover_height_from_rotated(image, binary, entries, all_lines, body, engine, guarded):
    """竖排高独立触发补全：0° 已核实宽度但缺有效竖排高时，用 90°/270° 竖排标注恢复。

    仅接受线跨覆盖主体高度 62% 以上、且未被局部尺寸守护降级为已知的局部值
    的候选；恢复值必须再经条带重读确认（两次尺度一致、高置信）才算有效。
    """
    from modules.pdf_section_geometry import collect_dimension_matches, descriptor
    rotated = _rotated_dimension_entries(image, engine)
    if not rotated:
        return None
    try:
        matches = collect_dimension_matches(
            binary, list(entries) + rotated, all_lines, NUMBER, _normalize_dimension_text)
    except Exception:
        return None
    extent = body[3] - body[1]
    height_group = matches['height_mm']
    max_span_h = max((item[1] - item[0] for item in height_group), default=0.0)
    max_value_h = max((item[6] for item in height_group
                       if item[4].get('trusted') or item[4].get('locatable')), default=0.0)
    guarded_values = set()
    if guarded:
        info = guarded.get('height_mm') or {}
        value = info.get('value_mm')
        if value:
            guarded_values.add(round(float(value), 3))
    best = None
    for lo, hi, cross, distance, entry, line, value in height_group:
        line_span = hi - lo
        if line_span < extent * 0.62:
            continue
        if max_span_h > 0 and line_span < max_span_h * 0.55:
            continue
        if max_value_h > 0 and value < max_value_h * 0.55:
            continue
        if round(float(value), 3) in guarded_values:
            continue
        if value < 1.0 or (line_span > 0 and line_span / value > 75.0):
            continue
        if best is None or value > best[0]:
            best = (value, entry, line)
    if best is None:
        return None
    value, entry, line = best
    pseudo = descriptor(entry, line, value)
    updated = _read_overall_dimension_strip(image, body, pseudo, engine, 'height_mm')
    if (not updated or updated.get('value_mm', 0) < 1.0
            or (max_value_h > 0 and updated['value_mm'] < max_value_h * 0.55)
            or (extent > 0 and extent / updated['value_mm'] > 75.0)):
        return None
    return updated


def _recover_open_profile_width(image, mask, entries, lines, engine):
    """Read a missing width only when two adjoining outline edges support the span."""
    from modules.pdf_section_geometry import collect_dimension_matches, descriptor

    unit = min(image.size)
    tolerance = max(3, unit * .004)
    matches = collect_dimension_matches(mask, entries, lines, NUMBER, _normalize_dimension_text)
    heights = [item for item in matches['height_mm'] if item[4].get('trusted')]

    def covers_edge(line, axis, edge, lo, hi):
        return (abs((line[1-axis]+line[3-axis])/2-edge) <= tolerance
                and min(line[axis], line[axis+2]) <= lo+tolerance
                and max(line[axis], line[axis+2]) >= hi-tolerance)

    candidates = []
    for height in heights:
        y1, y2, vx = height[:3]
        for kind, line in lines:
            if kind != 'width_mm':
                continue
            a, b, c, d = line
            x1, x2 = sorted((a, c))
            span = x2-x1
            y = (b+d)/2
            if min(span, y2-y1) < unit*.08 or x1 < vx < x2 or y1 <= y <= y2:
                continue
            if not (tolerance < min(abs(y-y1), abs(y-y2)) <= (y2-y1)*.5
                    and tolerance < min(abs(vx-x1), abs(vx-x2)) <= span*.5):
                continue
            if not any(k == 'width_mm' and any(covers_edge(l, 0, e, x1, x2) for e in (y1,y2))
                       for k,l in lines):
                continue
            if not any(k == 'height_mm' and any(covers_edge(l, 1, e, y1, y2) for e in (x1,x2))
                       for k,l in lines):
                continue
            edge_y = y1 if y < y1 else y2
            top, bottom = sorted((round(y), round(edge_y)))
            # Reject a broken Hough fragment whose endpoint has no extension
            # joining the actual outline.
            if any((mask[top:bottom, max(0, round(x-tolerance)):round(x+tolerance)+1]
                    .any(axis=1).mean()) < .7 for x in (x1,x2)):
                continue
            candidates.append((span*(y2-y1), [x1,y1,x2,y2], height, line))

    recovered = None
    attempted = []
    for _, body, height, line in sorted(candidates, key=lambda item: item[0], reverse=True):
        if any(max(abs(a-b) for a,b in zip(body, previous_body)) <= 2*tolerance
               and abs((line[1]+line[3])/2-previous_y) <= tolerance
               and height[6] == previous_height for previous_body, previous_y, previous_height in attempted):
            continue
        attempted.append((body, (line[1]+line[3])/2, height[6]))
        a,b,c,d = line
        guess = {'p1':[a,b], 'p2':[c,d], 'bbox':[a,b,c,d], 'handle':'PDF标注'}
        width = _read_overall_dimension_strip(image, body, guess, engine, 'width_mm', open_profile=True)
        if not width:
            continue
        x1,y1,x2,y2 = body
        ratio = (width['value_mm']/height[6]) / ((x2-x1)/(y2-y1))
        if not .8 <= ratio <= 1.25:
            continue
        if recovered is not None:
            if (max(abs(a-b) for a,b in zip(body,recovered[0])) > 2*tolerance
                    or width['value_mm'] != recovered[2]['width_mm']['value_mm']
                    or height[6] != recovered[2]['height_mm']['value_mm']):
                return None
            continue
        vertical = descriptor(height[4],height[5],height[6])
        crop = body.copy()
        for item in (width, vertical):
            xs = [item['bbox'][0],item['bbox'][2],item['p1'][0],item['p2'][0]]
            ys = [item['bbox'][1],item['bbox'][3],item['p1'][1],item['p2'][1]]
            crop = [min(crop[0],*xs),min(crop[1],*ys),max(crop[2],*xs),max(crop[3],*ys)]
        recovered = (body, crop, {'width_mm':width,'height_mm':vertical}, 'verified_open_profile_strip')
    return recovered


def pdf_section(source,output,*,title_roi=None,title_roi_space='source',ocr_engine=None):
    """单张 PDF 的原图局部截取。扫描尺寸要求两次高可信 OCR 一致。"""
    import pymupdf
    import cv2
    import numpy as np
    from PIL import Image
    from modules.profile_dimensions import DIMENSION_RULE
    dimensions={'schema':1,'dimension_rule':DIMENSION_RULE,'pdf_section_rule':PDF_SECTION_RULE,'width_mm':None,'height_mm':None,
                'subject_verified':False,'selected_annotations':{},
                'source':'PDF有效水平/竖直距离最大值（mm）','reason':'未核实有效距离标注，留空待核对'}
    failure={'verified':False,'reason':'无法唯一确定主体及原尺寸截取范围'}
    try:
        source_before=sha256_file(source)
        with pymupdf.open(source) as doc:
            if len(doc)!=1:return failure,dimensions
            page=doc[0]
            zoom=min(240/72,4200/max(page.rect.width,page.rect.height),
                     math.sqrt(12000000/(page.rect.width*page.rect.height)))
            pix=page.get_pixmap(matrix=pymupdf.Matrix(zoom,zoom),alpha=False)
            image=Image.frombytes('RGB',(pix.width,pix.height),pix.samples)
            # 统一去红章：分析掩码与全部 OCR 识别使用干净图；最终截图仍从原始
            # image 裁剪，受控印章信息完整保留在 _section.png 中。
            try:
                from modules.ocr_engine import suppress_red_stamps
                _clean_np,_stamp_stats=suppress_red_stamps(image)
            except Exception:
                _clean_np,_stamp_stats=np.asarray(image).copy(),{}
            clean_image=Image.fromarray(_clean_np)
            if _stamp_stats.get('stamp_detected'):
                dimensions['red_stamp_suppression']={
                    'red_area_ratio':_stamp_stats.get('red_area_ratio'),
                    'stamp_detected':True,
                }
            sx,sy=pix.width/page.rect.width,pix.height/page.rect.height
            title=None
            title_roi_px=None
            mask_warnings=[]
            if title_roi:
                rect=pymupdf.Rect(title_roi)
                # pdf_splitter 已把旋正后的 ROI 作为 display 坐标传入；其它调用方
                # 偶尔也把显示坐标放进默认 source 槽位。这类 ROI 会明显越出页面框，
                # 再乘一次 rotation_matrix 会把它投到截面主体上，清场直接抹掉轮廓
                # 与尺寸标注。识别到越界后按显示坐标处理并留下告警。
                if title_roi_space != 'display':
                    # 用未旋转的 mediabox 判断越界：旋转页 source 坐标本来就可能
                    # 超出旋转后的 page.rect，不能因此误判成 display 坐标。
                    overshoot=max(0.0,rect.x1-page.mediabox.x1,rect.y1-page.mediabox.y1,
                                  page.mediabox.x0-rect.x0,page.mediabox.y0-rect.y0)
                    if overshoot > 0.08*max(page.mediabox.width,page.mediabox.height):
                        mask_warnings.append('title_roi_display_coords_in_source_slot')
                    else:
                        rect=rect*page.rotation_matrix
                # title 保留原始映射语义（供 _vector_bodies/裁图重叠判断使用）；
                # 仅清场用的像素 ROI 必须 clamp 到实际渲染范围，避免把清场区投到主体上。
                title=(rect.x0*sx,rect.y0*sy,rect.x1*sx,rect.y1*sy)
                clamped=(min(max(0.0,title[0]),float(pix.width)),
                         min(max(0.0,title[1]),float(pix.height)),
                         min(max(0.0,title[2]),float(pix.width)),
                         min(max(0.0,title[3]),float(pix.height)))
                if clamped[2]>clamped[0] and clamped[3]>clamped[1]:
                    title_roi_px=clamped
                else:
                    title_roi_px=None
                    mask_warnings.append('title_roi_invalid_after_clamp')
            binary=(cv2.cvtColor(np.array(clean_image),cv2.COLOR_RGB2GRAY)<160).astype('uint8')*255
            # 先汇集文字证据：矢量文字层 + （扫描件）双尺度高可信 OCR。
            # 扫描件主体回退定位需要这些标注，故提取顺序前移到主体检测之前。
            entries=[]
            for block in page.get_text('dict')['blocks']:
                for line in block.get('lines',[]):
                    text=''.join(span['text'] for span in line.get('spans',[])).strip()
                    rect=pymupdf.Rect(line['bbox'])*page.rotation_matrix
                    entries.append({'text':text,'bbox':(rect.x0*sx,rect.y0*sy,rect.x1*sx,rect.y1*sy),'trusted':True})
            raster_backed=any(pymupdf.Rect(item['bbox']).get_area()>.5*page.rect.get_area() for item in page.get_image_info())
            native=bool(entries) and not raster_backed
            if raster_backed:entries=[]  # 扫描件的隐藏文字层不作为可信矢量尺寸证据。
            if not native and ocr_engine is not None:
                first=ocr_engine.recognize_image(clean_image)
                enlarged=clean_image.resize((int(clean_image.width*1.3),int(clean_image.height*1.3)))
                second=ocr_engine.recognize_image(enlarged)
                for item in first:
                    rect=item.bbox;trusted=False;locatable=False
                    for other in second:
                        radial_nominal = r'^\s*([Φφ⌀∅ØøRr])\s*(\d+(?:\.\d+)?)\s*(?:[+±_\-]|$)'
                        radial_a = re.match(radial_nominal,item.text)
                        radial_b = re.match(radial_nominal,other.text)
                        same_radial = bool(radial_a and radial_b and radial_a[2]==radial_b[2]
                                           and (radial_a[1].lower()=='r')==(radial_b[1].lower()=='r'))
                        if item.text.strip()!=other.text.strip() and not same_radial:
                            continue
                        mapped=[v/1.3 for v in other.bbox]
                        inter_w=max(0.0,min(rect[2],mapped[2])-max(rect[0],mapped[0]))
                        inter_h=max(0.0,min(rect[3],mapped[3])-max(rect[1],mapped[1]))
                        inter=inter_w*inter_h
                        union=max(1.0,(rect[2]-rect[0])*(rect[3]-rect[1])+(mapped[2]-mapped[0])*(mapped[3]-mapped[1])-inter)
                        near=(max(abs(a-b) for a,b in zip(rect,mapped))<max(8,(rect[3]-rect[1])*.3)
                              or (inter/union)>=0.65)
                        if not near:
                            continue
                        confidence=min(item.confidence,other.confidence)
                        if (confidence>=DUAL_SCALE_TRUSTED_CONFIDENCE
                                or (same_radial and confidence>=DUAL_SCALE_RADIAL_CONFIDENCE)):
                            trusted=True;locatable=True;break
                        if confidence>=.65:
                            locatable=True
                    entries.append({'text':item.text.strip(),'bbox':rect,'trusted':trusted,'locatable':locatable})

            vector_bodies=_vector_bodies(page,sx,sy,title)
            if len(vector_bodies)>1:return failure,dimensions
            scan = None
            all_lines = []
            has_rotated_entries = False
            if not native:
                from modules.pdf_section_geometry import (profile_mask, scan_lines,
                    overall_scan_profile, round_scan_profile, explicit_pair_profile,
                    clear_analysis_mask, thick_line_profile, descriptor)
                # 前置清场：屏蔽外图框边缘噪边与标题栏区域，防止网格/图框干扰主体定位
                binary = clear_analysis_mask(profile_mask(clean_image), title_roi=title_roi_px,
                                             warnings=mask_warnings)
                if mask_warnings:
                    dimensions['analysis_mask_warnings'] = list(mask_warnings)
                all_lines = scan_lines(binary)
                scan = overall_scan_profile(binary, entries, all_lines, NUMBER, _normalize_dimension_text)
                if scan is None:
                    scan = explicit_pair_profile(binary, entries, all_lines, NUMBER, _normalize_dimension_text)
                if scan is None and ocr_engine:
                    # 横扫文本找不到主体时，补读竖排标注（如 128.5±0.3），
                    # 否则 L 形/竖向标注为主的型材会整件留空。
                    entries.extend(_rotated_dimension_entries(clean_image,ocr_engine))
                    has_rotated_entries = True
                    scan = overall_scan_profile(binary, entries, all_lines, NUMBER, _normalize_dimension_text)
                    if scan is None:
                        scan = explicit_pair_profile(binary, entries, all_lines, NUMBER, _normalize_dimension_text)
                if scan is None:
                    scan = round_scan_profile(binary,entries)
                if scan is None and ocr_engine:
                    scan = _recover_open_profile_width(clean_image, binary, entries, all_lines, ocr_engine)
                    if scan is not None:
                        thick_candidate = thick_line_profile(binary)
                        if thick_candidate is not None and _is_covered_by_thick(scan[0], thick_candidate[0]):
                            scan = thick_candidate
                if scan is None:
                    # 粗细线形态学分离兜底：四边/开口/圆形三条路径均未定位时，
                    # 用粗实线主连通集群定位单一大截面（宁缺毋滥，仅产 body/crop）。
                    scan = thick_line_profile(binary)
            body_source = 'contour'
            crop = None
            measured = {'width_mm': [], 'height_mm': []}
            annotation_count = 0
            if scan:
                body, crop, chosen, body_source = scan
                if body_source == 'verified_scan_outline' and ocr_engine:
                    for axis,item in chosen.items():
                        if item['trusted'] and not re.fullmatch(r'\d',item['text'].strip()):
                            continue
                        item['trusted'] = False
                        updated = _read_overall_dimension_strip(clean_image,body,item,ocr_engine,axis)
                        if updated:
                            chosen[axis] = updated
                            bx,by,br,bb = updated['bbox']
                            crop = [min(crop[0],bx),min(crop[1],by),max(crop[2],br),max(crop[3],bb)]
                # 局部尺寸守护：轮廓已由栅格验证，但选中的宽/高标注若对应一条
                # 明显短于同方向其它尺寸线的线段，它只是局部肋宽/分段，不能当总尺寸。
                # DK2406-01 的 11.9 线跨 ~190px，同方向 274.5/41 的线跨 800~1500px，
                # 图上没有单一总宽标注；按「不臆测、不按未识别链段求和」留空待核对。
                if body_source in ('verified_scan_outline', 'verified_open_outline') and not native:
                    guarded = {}
                    try:
                        from modules.pdf_section_geometry import collect_dimension_matches
                        matches = collect_dimension_matches(binary, entries, all_lines, NUMBER, _normalize_dimension_text)
                        max_span = {k: max((m[1]-m[0] for m in group), default=0.0)
                                    for k, group in matches.items()}
                        max_value = {k: max((m[6] for m in group
                                             if m[4].get('trusted') or m[4].get('locatable')), default=0.0)
                                     for k, group in matches.items()}
                    except Exception:
                        max_span = {'width_mm': 0.0, 'height_mm': 0.0}
                        max_value = {'width_mm': 0.0, 'height_mm': 0.0}
                    guarded = {}
                    for key, item in chosen.items():
                        if not item.get('trusted') or len(item.get('p1') or []) < 2:
                            continue
                        p1, p2 = item['p1'], item['p2']
                        horizontal = key == 'width_mm'
                        line_span = abs(p2[0]-p1[0]) if horizontal else abs(p2[1]-p1[1])
                        info = None
                        if max_span[key] > 0 and line_span < max_span[key] * .55:
                            info = {'line_span': round(line_span, 1),
                                    'max_line_span': round(max_span[key], 1),
                                    'value_mm': item.get('value_mm')}
                        value = item.get('value_mm')
                        # AP-DJ2409-08：5 的标注线碰巧与 30 的竖线组成墨迹矩形，
                        # 四边验证会误收；但同方向还有 75 的真实总尺寸线。
                        # 数量级明显偏小的标注只能是局部厚度/肋宽，不能填台账。
                        if (value and max_value[key] > 0 and value < max_value[key] * .55):
                            info = info or {'value_mm': value}
                            info.update({'value_guard': True,
                                         'max_value_mm': round(max_value[key], 3)})
                        if info:
                            guarded[key] = info
                    if guarded:
                        dimensions['dimension_chains'] = guarded
                        for key in guarded:
                            chosen[key]['trusted'] = False
                        dimensions['reason'] = ('检测到局部尺寸标注（' +
                                                '、'.join('总宽' if k=='width_mm' else '总高' for k in guarded) +
                                                '），图上无对应总尺寸，留空待核对')
                # 竖排高独立触发：0° 已核实宽度但缺失有效竖排高（缺失/被守护降级/同基线
                # 冲突取消）时，同样必须补读 90°/270° 竖排标注，不再仅限「0° 完全失败」。
                height_item = chosen.get('height_mm')
                if (body_source in ('verified_scan_outline', 'verified_open_outline')
                        and not native and ocr_engine
                        and not (height_item and height_item.get('trusted'))):
                    recovered = _recover_height_from_rotated(
                        clean_image, binary, entries, all_lines, body, ocr_engine, guarded)
                    if recovered:
                        chosen['height_mm'] = recovered
                        bx,by,br,bb = recovered['bbox']
                        crop = [min(crop[0],bx),min(crop[1],by),max(crop[2],br),max(crop[3],bb)]
                        dimensions['rotated_height_recovery'] = True
                if (body_source in ('verified_scan_outline', 'verified_open_outline', 'verified_open_profile_strip')
                        and not native and not any(item.get('trusted', True) for item in chosen.values())):
                    thick_candidate = thick_line_profile(binary)
                    if thick_candidate is not None and _is_covered_by_thick(
                            body, thick_candidate[0], min_overlap=0.45):
                        body, crop, chosen, body_source = thick_candidate
                        dimensions.pop('dimension_chains', None)
                if body_source == 'verified_thick_line_fallback' and ocr_engine:
                    # 粗线兜底只给出主体包围盒：沿 body 四周足够长尺寸线
                    # 补扫宽高标注并扩展裁剪框包含尺寸文字；读不到就留空待核对，绝不臆测。
                    chosen.update(_read_thick_line_dimensions(
                        clean_image, body, all_lines, ocr_engine,
                        entries=entries, has_rotated_entries=has_rotated_entries))
                    if not chosen and not native:
                        classic_body = _body(binary, title)
                        if (classic_body is not None
                                and (body[2] - body[0]) <= (classic_body[2] - classic_body[0]) * 1.45
                                and (body[3] - body[1]) <= (classic_body[3] - classic_body[1]) * 1.45):
                            body = classic_body
                            body_source = 'contour'
                            crop = None
                    for item in chosen.values():
                        bx, by, br, bb = item['bbox']
                        p1 = item.get('p1') or [bx, by]
                        p2 = item.get('p2') or [br, bb]
                        crop = [
                            min(crop[0], bx, p1[0], p2[0]),
                            min(crop[1], by, p1[1], p2[1]),
                            max(crop[2], br, p1[0], p2[0]),
                            max(crop[3], bb, p1[1], p2[1]),
                        ]
                for key,item in chosen.items():
                    if item.get('trusted', True):
                        dimensions['selected_annotations'][key] = item
                        measured[key].append(item['value_mm'])
                annotation_count = 1
                title = None
            else:
                body = vector_bodies[0] if vector_bodies else _body(binary,title)
            if not body:return failure,dimensions
            dimensions.update(subject_verified=True,subject_bbox=list(body),source_sha256=source_before,
                              source_path=str(source),scope_bbox=[0,0,pix.width,pix.height],
                              coordinate_space='preview_pixels',subject_basis=body_source,
                              unit_policy='all_mm_v1',assumed_mm_axes=[])
            if crop is None:
                crop = list(body)
                lines = _dimension_lines(binary,body)
                for entry in entries:
                    normalized = _normalize_dimension_text(entry['text'])
                    match = NUMBER.fullmatch(normalized)
                    if not match or float(match[1]) <= 0:continue
                    tx1,ty1,tx2,ty2 = entry['bbox']
                    cx,cy = (tx1+tx2)/2,(ty1+ty2)/2
                    if title and not(tx2<title[0] or tx1>title[2] or ty2<title[1] or ty1>title[3]):continue
                    choices = []
                    tolerance = max(18,min(tx2-tx1,ty2-ty1)*2.5)
                    for kind,(a,b,c,d) in lines:
                        axis = 0 if kind=='width_mm' else 1
                        span = abs(c-a) if axis==0 else abs(d-b)
                        if span < .84*(body[axis+2]-body[axis]):continue
                        distance = abs(cy-b) if axis==0 else abs(cx-a)
                        projected = min(a,c)<=cx<=max(a,c) if axis==0 else min(b,d)<=cy<=max(b,d)
                        if projected and distance<tolerance:choices.append((distance,kind,(a,b,c,d)))
                    if not choices:continue
                    choices.sort()
                    if len(choices)>1 and choices[0][1]!=choices[1][1] and choices[1][0]<choices[0][0]+5:continue
                    _,kind,(a,b,c,d) = choices[0]
                    annotation_count += 1
                    crop = [min(crop[0],a,c,tx1),min(crop[1],b,d,ty1),max(crop[2],a,c,tx2),max(crop[3],b,d,ty2)]
                    if entry['trusted']:
                        value = float(match[1])
                        measured[kind].append(value)
                        previous = dimensions['selected_annotations'].get(kind)
                        if previous is None or value > previous['value_mm']:
                            dimensions['selected_annotations'][kind] = {'value_mm':value,'p1':[a,b],'p2':[c,d],
                                'text':normalized,'bbox':list(entry['bbox']),'handle':'PDF标注'}
            for key,values in measured.items():dimensions[key]=max(values) if values else None
            if all(dimensions[key] is not None for key in measured):dimensions['reason']='有效水平/竖直距离已核实，统一按 mm 记录'
            if not annotation_count:return failure,dimensions
            margin=max(12,min(body[2]-body[0],body[3]-body[1])*.06)
            crop=[max(0,int(crop[0]-margin)),max(0,int(crop[1]-margin)),min(image.width,int(crop[2]+margin)),min(image.height,int(crop[3]+margin))]
            if title and not(crop[2]<title[0] or crop[0]>title[2] or crop[3]<title[1] or crop[1]>title[3]):return failure,dimensions
            wide_plate = (body_source == 'verified_thick_line_fallback'
                          and (crop[3] - crop[1]) < 0.45 * image.height)
            max_crop_w = (.88 if wide_plate else (.84 if (body_source == 'verified_thick_line_fallback' and chosen) else .78)) * image.width
            max_crop_h = (.84 if (body_source == 'verified_thick_line_fallback' and chosen) else .78) * image.height
            if (crop[2]-crop[0]) > max_crop_w or (crop[3]-crop[1]) > max_crop_h:
                dimensions.update(subject_verified=False,width_mm=None,height_mm=None,selected_annotations={})
                return failure,dimensions
            from modules.section_regions import publish_section_image

            dimensions['section_preview_bbox']=crop
            target=Path(output)
            temp_image=target.with_name(target.stem+'.'+uuid.uuid4().hex+'.png')
            try:
                image.crop(crop).save(temp_image,'PNG')
                output=publish_section_image(temp_image,target)
            finally:
                temp_image.unlink(missing_ok=True)
            matrix=page.rotation_matrix * pymupdf.Matrix(zoom,zoom)
            projection={'crop_space':'PREVIEW_PIXELS','status':'RESOLVED','pdf_rotation':page.rotation,
                        'transforms':[
                {'from':'PDF_PAGE_UNROTATED','to':'PREVIEW_PIXELS','matrix':[
                    [matrix.a,matrix.c,matrix.e-pix.x],[matrix.b,matrix.d,matrix.f-pix.y],[0,0,1]]},
                {'from':'PREVIEW_PIXELS','to':'CROP_PIXELS','matrix':[
                    [1,0,-crop[0]],[0,1,-crop[1]],[0,0,1]]},
            ]}
            result=asset(output,source);result.update(crop_bbox=crop,pdf_section_rule=PDF_SECTION_RULE,
                source_kind='pdf_vector' if native else 'pdf_scan',region_projection=projection)
            if result['source_sha256']!=source_before:
                dimensions.update(subject_verified=False,width_mm=None,height_mm=None)
                Path(output).unlink(missing_ok=True)
                return {'verified':False,'reason':'PDF处理期间源文件发生变化'},dimensions
            return result,dimensions
    except Exception as exc:
        return {'verified':False,'reason':'PDF局部图不可用：'+type(exc).__name__+': '+str(exc)},dimensions
