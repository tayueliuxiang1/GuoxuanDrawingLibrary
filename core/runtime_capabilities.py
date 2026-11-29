"""只读发现 CAD 安装，不启动外部软件、不写注册表。"""
import os
from pathlib import Path


def discover_autocad(config):
    updates={}
    candidates=[]
    for variable in ('ProgramFiles','ProgramFiles(x86)'):
        root=Path(os.environ.get(variable,'C:/Program Files'))/'Autodesk'
        try:
            if root.is_dir():candidates.extend(root.glob('AutoCAD */accoreconsole.exe'))
        except OSError:continue
    candidates=sorted(candidates,key=lambda path:path.parent.name,reverse=True)
    console=Path(config.accoreconsole_path) if config.accoreconsole_path else None
    if (console is None or not console.is_file()) and candidates:
        console=candidates[0];updates['accoreconsole_path']=str(console)
    if console and console.is_file() and not Path(config.acad_exe_path).is_file():
        acad=console.parent/'acad.exe'
        if acad.is_file():updates['acad_exe_path']=str(acad)
    try:
        import winreg
        def registered(progid):
            try:
                with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT,progid+'\\CLSID'):return True
            except OSError:return False
        if not registered(config.com_prog_id):
            versions=[]
            for number in range(40,17,-1):
                for suffix in ('','.4','.3','.2','.1','.0'):
                    progid=f'AutoCAD.Application.{number}'+suffix
                    if registered(progid):versions.append(progid)
            updates['com_prog_id']=versions[0] if versions else 'AutoCAD.Application'
    except ImportError:pass
    return config.model_copy(update=updates)
