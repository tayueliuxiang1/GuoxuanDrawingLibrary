"""图号判重按文件角色分组：CAD、普通 PDF、会签 PDF。"""
from pathlib import Path


def drawing_file_role(unit, *, independent=False):
    fmt=Path(unit.source_file).suffix.lower().lstrip('.') or unit.file_format.lower()
    if fmt in {'dwg','dxf'}:
        return 'cad'
    if fmt!='pdf':
        return fmt
    if independent:
        # S2 从已接受完整性/来源校验的拆分文件读取，不信任 M3 的角色声明。
        from modules.drawing_organizer import inspect_pdf_countersign
        signed,_=inspect_pdf_countersign(unit.output_file_path)
    else:
        signed=bool((unit.recognition_evidence or {}).get('is_countersigned'))
    return 'countersign' if signed else 'pdf'
