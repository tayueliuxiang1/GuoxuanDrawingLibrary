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

import hashlib
import re
import sys
from pathlib import Path

from PyInstaller.config import CONF
from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
)

ROOT = Path(SPECPATH).parent.parent  # tools/packaging -> 项目根
ENTRY = ROOT / "tools" / "packaging" / "entry_point.py"

# 每次打包重新生成合规空库模板，保证与当前 schema.sql / manifest 同步
sys.path.insert(0, str(ROOT))
from core import __version__ as APP_VERSION  # noqa: E402
from tools.packaging.make_template_db import build_template_db  # noqa: E402

TEMPLATE_DB = build_template_db(Path(CONF["workpath"]) / "template" / "guoxuan_library.db")


def _write_windows_version_file(version_str: str, target: Path) -> str:
    nums = [int(x) for x in re.findall(r"\d+", version_str)[:4]]
    while len(nums) < 4:
        nums.append(0)
    ver_tuple = tuple(nums[:4])
    ver_dotted = ".".join(str(x) for x in ver_tuple)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={ver_tuple},
    prodvers={ver_tuple},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '080404b0',
        [
          StringStruct('CompanyName', '安徽国轩象铝科技有限公司'),
          StringStruct('FileDescription', '国轩图库管理系统'),
          StringStruct('FileVersion', '{ver_dotted}'),
          StringStruct('InternalName', 'GuoxuanDrawingLibrary'),
          StringStruct('OriginalFilename', 'GuoxuanDrawingLibrary.exe'),
          StringStruct('ProductName', '国轩图库管理系统'),
          StringStruct('ProductVersion', '{version_str}'),
        ]
      )
    ]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
""",
        encoding="utf-8",
    )
    return str(target)


VERSION_FILE = _write_windows_version_file(APP_VERSION, Path(CONF["workpath"]) / "version_info.txt")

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

binaries = []

# 界面静态资源（左侧导航 SVG、应用图标、启动画面）。
# 代码里用 `Path(__file__).parents[1] / "assets"` 定位，冻结后即
# `<_MEIPASS>/apps/desktop/assets`，因此目标目录必须保持同样结构。
# v0.1.4 漏了这一条，装好的程序里导航图标全是空的。
datas += [(str(ROOT / "apps" / "desktop" / "assets"), "apps/desktop/assets")]

# 安装版自检（--self-check）要拆真实图纸：把 PDF 扫描固件与 DWG 整图样本一并打进包，
# 否则现场跑自检会因为 _internal 下缺文件而失败（v0.1.46 首次实测即此原因）。
datas += [
    (str(ROOT / "tests" / "fixtures"), "tests/fixtures"),
    (str(ROOT / "golden_dataset"), "golden_dataset"),
]

# PySide6 / pypdfium2 的数据文件（PDF 渲染依赖 pypdfium2 自带的 pdfium.dll）
datas += collect_data_files("pypdfium2")


def _collect_ocr_assets():
    """收集 OCR 引擎必需的配置与模型文件。

    rapidocr_onnxruntime 在模块顶层用 `Path(__file__).resolve().parent` 定位
    config.yaml，再从 `<pkg>/models/` 加载 3 个 onnx 模型。冻结后 `__file__`
    解析为 `<sys._MEIPASS>/rapidocr_onnxruntime/`，因此这两类数据文件必须以
    同名目录结构落到 `_internal/rapidocr_onnxruntime/` 下。

    v0.1.4 漏了这一步：纯 Python 模块进了 PYZ 所以 import 能过，但数据文件没进包，
    构造函数读 config.yaml 直接 FileNotFoundError，导致 S2 独立审校把**所有 PDF**
    阻断（实测 16/16 PDF 阻断、16/16 DWG 正常，分界 100% 按格式切）。
    """
    try:
        import rapidocr_onnxruntime  # noqa: F401
    except Exception as exc:  # pragma: no cover - 构建环境缺包时明确报错
        raise RuntimeError(
            "打包环境缺少 rapidocr_onnxruntime，OCR 数据文件无法收集；"
            "请先在构建用 venv 中安装依赖后再打包"
        ) from exc

    assets = collect_data_files("rapidocr_onnxruntime")
    collected = {Path(dst) / Path(src).name: Path(src) for src, dst in assets}
    package = Path("rapidocr_onnxruntime")
    config_path = collected.get(package / "config.yaml")
    if config_path is None or not config_path.is_file():
        raise RuntimeError("打包缺少 RapidOCR config.yaml")

    import yaml

    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    locked_hashes = dict(re.findall(
        r"^# (\S+\.onnx)\s+sha256:([a-f0-9]{64})\s*$",
        (ROOT / "requirements.lock.txt").read_text(encoding="utf-8"),
        flags=re.MULTILINE,
    ))
    for role in ("Det", "Cls", "Rec"):
        relative_path = Path(config[role]["model_path"])
        model = collected.get(package / relative_path)
        if model is None or not model.is_file():
            raise RuntimeError(f"打包缺少 RapidOCR {role} 模型：{relative_path}")
        if hashlib.sha256(model.read_bytes()).hexdigest() != locked_hashes.get(relative_path.name):
            raise RuntimeError(f"RapidOCR {role} 模型 SHA-256 不符合锁定清单：{relative_path}")
    return assets


# OCR 引擎：config.yaml + 3 个 onnx 模型（det/rec/cls，约 16MB），缺失即全部 PDF 阻断
datas += _collect_ocr_assets()

# onnxruntime 原生 DLL（onnxruntime.dll / providers_shared / pybind11_state.pyd）。
# _pyinstaller_hooks_contrib 通常已覆盖，这里显式再收一次，避免 hook 变更后静默退化。
binaries += collect_dynamic_libs("onnxruntime")

hiddenimports = []
hiddenimports += collect_submodules("core")
hiddenimports += collect_submodules("modules")
hiddenimports += collect_submodules("rapidocr_onnxruntime")
hiddenimports += [
    # 安装版自检入口（--self-check）：把这些脚本及其依赖一并打进包，
    # 使装机现场能对安装后的 exe 跑真实链路，不依赖源码 venv。
    "tools.functional_check",
    "tools.edit_impact_check",
    "tools.env_check",
    "tools.e2e_real_drawings_verify",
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
    binaries=binaries,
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
    version=VERSION_FILE,
    icon=str(ROOT / "apps" / "desktop" / "assets" / "app.ico"),  # exe 图标（资源管理器/任务栏）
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
    name="GuoxuanDrawingLibrary_v220",
)
