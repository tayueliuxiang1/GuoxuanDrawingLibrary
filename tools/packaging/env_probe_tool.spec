# -*- mode: python ; coding: utf-8 -*-
r"""安装向导专用：环境探测命令行工具（console=True，快速退出）。

与主程序分开打包的原因：主程序是 GUI（console=False），安装向导调用时
stdio 处理会导致挂起；探测工具是纯 CLI，只做只读探测+写文件，秒退。
"""

from pathlib import Path

ROOT = Path(SPECPATH).parent.parent
ENTRY = ROOT / "tools" / "packaging" / "env_probe_cli.py"

# 探测链很轻：core.config + core.runtime_capabilities + modules.env_probe，
# 只用 yaml/pydantic，不碰 Qt/DWG/PDF。精确列出，避免把整个 modules 包拉进来。
hiddenimports = [
    "yaml",
    "core.config",
    "core.runtime_capabilities",
    "modules.env_probe",
]

a = Analysis(
    [str(ENTRY)],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(ROOT / "config" / "default_settings.yaml"), "config"),
        (str(ROOT / "core" / "rules" / "deterministic_rules.yaml"), "core/rules"),
    ],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "matplotlib", "IPython", "jupyter", "tkinter"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=None,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=None)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="env_probe_tool",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,  # CLI 工具，正常 stdio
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
    name="env_probe_tool_rel5",
)
