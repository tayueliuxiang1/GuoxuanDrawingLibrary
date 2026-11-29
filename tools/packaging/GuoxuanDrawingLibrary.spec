# -*- mode: python ; coding: utf-8 -*-
r"""PyInstaller onedir 打包配置：国轩图库管理系统桌面端。

用法（在项目根目录执行）：
    .venv/Scripts/python.exe -m PyInstaller --noconfirm --clean \
        tools/packaging/GuoxuanDrawingLibrary.spec

产物：dist/GuoxuanDrawingLibrary/  （onedir 目录，供 Inno Setup 打包）
说明：
- 只读资源（config 默认值、database schema、rules）按源码相对路径打入 _MEIPASS，
  对齐 core.config.get_project_root() 在 frozen 下的返回值。
- local_settings.yaml 与真实数据库不打入（含个人数据），冻结环境由
  ConfigManager 的 sys.frozen 分支指向 ProgramData\GuoxuanDrawingLibrary。
"""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).parent.parent  # tools/packaging -> 项目根
ENTRY = ROOT / "tools" / "packaging" / "entry_point.py"

# 每次打包重新生成合规空库模板，保证与当前 schema.sql / manifest 同步
sys.path.insert(0, str(ROOT))
from tools.packaging.make_template_db import build_template_db  # noqa: E402

TEMPLATE_DB = build_template_db(ROOT / "tools" / "packaging" / "template" / "guoxuan_library.db")

# 只读资源：保持与源码一致的相对目录结构
datas = [
    (str(ROOT / "config" / "default_settings.yaml"), "config"),
    (str(ROOT / "core" / "rules" / "deterministic_rules.yaml"), "core/rules"),
    (str(ROOT / "database" / "schema.sql"), "database"),
    (str(ROOT / "database" / "schema_manifest.json"), "database"),
    # 合规空库：PRODUCTION 模式下 get_project_root() 在 frozen 时返回 _internal，
    # 程序实际读取的正式库是 _internal/database/guoxuan_library.db（见 core.config / core.runtime）。
    # 因此必须随包直接放入该位置，安装即就位，避免落到不可写的安装目录外路径。
    (str(TEMPLATE_DB), "database"),
]

# PySide6 / pypdfium2 的数据文件与子模块
datas += collect_data_files("pypdfium2")

hiddenimports = []
hiddenimports += collect_submodules("core")
hiddenimports += collect_submodules("modules")
hiddenimports += [
    "win32com.client",
    "win32com.server",
    "pythoncom",
    "pywintypes",
    "pypdfium2",
    "yaml",
    "ezdxf",
]

block_cipher = None

a = Analysis(
    [str(ENTRY)],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "pytest",
        "matplotlib",
        "IPython",
        "jupyter",
        "notebook",
        "tkinter",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="GuoxuanDrawingLibrary",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # GUI 程序，不弹控制台黑框
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="GuoxuanDrawingLibrary_v113",
)
