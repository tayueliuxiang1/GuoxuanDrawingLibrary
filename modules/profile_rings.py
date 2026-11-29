"""Bind native radial annotations to the outer contour of a round profile."""
import math
import re


def circular_contours(contours, arcs):
    """Collect native circles and complete coplanar, concentric ARC loops."""
    def continuous(entity):
        if tuple(entity.dxf.get('extrusion', (0, 0, 1))) != (0, 0, 1):
            return False
        line_type = str(entity.dxf.get('linetype', 'BYLAYER')).upper()
        if line_type == 'BYLAYER':
            line_type = entity.doc.layers.get(entity.dxf.layer).dxf.linetype.upper()
        return line_type == 'CONTINUOUS'

    circles = [
        (box, entity, entity.dxf.center, float(entity.dxf.radius))
        for box, entity in contours
        if entity.dxftype() == 'CIRCLE' and entity.dxf.radius > 0 and continuous(entity)
    ]
    groups = {}
    for arc in arcs:
        if arc.dxf.radius <= 0 or not continuous(arc):
            continue
        center = arc.dxf.center
        key = (*[round(v, 5) for v in center], round(arc.dxf.radius, 5))
        groups.setdefault(key, []).append(arc)
    for group in groups.values():
        if len(group) < 2:
            continue
        ranges = []
        for arc in group:
            start = arc.dxf.start_angle % 360
            end = start + (arc.dxf.end_angle - arc.dxf.start_angle) % 360
            ranges.append((start, min(end, 360)))
            if end > 360:
                ranges.append((0, end - 360))
        covered = 0.0
        for start, end in sorted(ranges):
            if start - covered > 0.001:
                break
            covered = max(covered, end)
        if covered >= 359.999:
            arc = group[0]
            center, radius = arc.dxf.center, arc.dxf.radius
            box = [center.x-radius, center.y-radius, center.x+radius, center.y+radius]
            circles.append((box, arc, center, radius))
    return circles


def outer_ring_dimension(circles, dimensions, subject, nominal, decode_text):
    """Geometric radii establish ownership only; annotation values supply mm."""
    profiles=[]
    for box,entity,center,radius in circles:
        tolerance=max(radius,1.)*1e-5
        if not all(abs(a-b)<=tolerance for a,b in zip(box,subject)):continue
        concentric=[item for item in circles if math.hypot(item[2].x-center.x,item[2].y-center.y)<=tolerance
                    and abs(item[2].z-center.z)<=tolerance]
        radii=[]
        for item in concentric:
            if not any(abs(item[3]-value)<=tolerance for value in radii):radii.append(item[3])
        if len(radii) not in (1, 2) or abs(max(radii)-radius)>tolerance:
            continue
        # A projected inner circle or a hole with a different centre does not
        # establish a solid disc or a concentric ring.
        if any(item not in concentric and (
                math.hypot(item[2].x-center.x,item[2].y-center.y) + min(item[3],radius)
                <= max(item[3],radius) + tolerance) for item in circles):
            continue
        profiles.append((entity,center,radius,tolerance,'ring' if len(radii)==2 else 'solid'))
    if not profiles:return None
    entity,center,radius,tolerance,profile_kind=profiles[0]
    evidence=[];unreadable=[]
    for dim in dimensions:
        kind=int(dim.dxf.dimtype)&7
        if kind not in (3,4):continue
        p1,p2=dim.dxf.get('defpoint'),dim.dxf.get('defpoint4')
        if p1 is None or p2 is None:continue
        if abs(p1.z-center.z)>tolerance or abs(p2.z-center.z)>tolerance:continue
        if kind==3:
            midpoint=(p1+p2)*.5
            owned=(math.hypot(midpoint.x-center.x,midpoint.y-center.y)<=tolerance
                   and all(abs(math.hypot(p.x-center.x,p.y-center.y)-radius)<=tolerance for p in (p1,p2)))
        else:
            owned=(math.hypot(p1.x-center.x,p1.y-center.y)<=tolerance
                   and abs(math.hypot(p2.x-center.x,p2.y-center.y)-radius)<=tolerance)
        if not owned:continue
        text=decode_text(dim.dxf.get('text',''))
        prefix=r'^[⌀ØøΦφ∅]\s*' if kind==3 else r'^[Rr]\s*'
        value=nominal(dim,re.sub(prefix,'',text),radial_kind=kind)
        diameter=value if kind==3 or value is None else value*2
        if diameter is None or not math.isfinite(diameter) or diameter<=0:
            unreadable.append(str(dim.dxf.get('handle','') or ''))
            continue
        evidence.append({'value_mm':diameter,
                         'annotation_value_mm':value,'measurement_kind':'diameter' if kind==3 else 'radius_times_two',
                         'handle':str(dim.dxf.get('handle','') or ''),'layer':str(dim.dxf.layer),
                         'p1':[float(p1.x),float(p1.y)],'p2':[float(p2.x),float(p2.y)],'text':text})
    result={'outer_circle_handle':str(entity.dxf.get('handle','') or ''),
            'profile_kind':profile_kind,
            'center':[float(center.x),float(center.y)],'geometry_radius':radius,
            'unreadable_annotations':unreadable,'annotation':None,'conflict':False}
    if unreadable:return result
    if evidence:
        values=[item['value_mm'] for item in evidence]
        result['conflict']=any(not math.isclose(value,values[0],rel_tol=1e-6,abs_tol=1e-6) for value in values)
        if not result['conflict']:
            result['annotation']=next((item for item in evidence if item['measurement_kind']=='diameter'),evidence[0])
    return result
