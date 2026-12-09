r"""品牌资源与版本一致性回归。

覆盖三件容易反复出错、又不容易被功能测试发现的事：
1. 图标/启动画面资源存在且尺寸、格式正确；
2. spec 把 `apps/desktop/assets` 打进包并给 exe 设了图标
   （v0.1.4 漏了资源目录，装好的程序导航图标全是空的）；
3. `core.__version__` 与安装脚本 `MyAppVersion` 一致（两者分别用于窗口标题与安装包版本）。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSETS = REPO_ROOT / "apps" / "desktop" / "assets"
SPEC = REPO_ROOT / "tools" / "packaging" / "GuoxuanDrawingLibrary.spec"
ISS = REPO_ROOT / "tools" / "packaging" / "setup.iss"


def test_icon_exists_with_all_sizes() -> None:
    from PIL import Image

    ico = ASSETS / "app.ico"
    assert ico.is_file(), "缺少应用图标 apps/desktop/assets/app.ico"

    im = Image.open(ico)
    assert im.format == "ICO"
    sizes = set(im.info.get("sizes", []))
    # Windows 需要小尺寸（任务栏/资源管理器）与大尺寸（大图标视图）
    for need in ((16, 16), (32, 32), (48, 48), (256, 256)):
        assert need in sizes, f"图标缺少 {need[0]}px 尺寸：{sorted(sizes)}"


def test_splash_image_exists_and_has_footer() -> None:
    from PIL import Image

    png = ASSETS / "splash.png"
    assert png.is_file(), "缺少启动画面 apps/desktop/assets/splash.png"

    im = Image.open(png)
    assert im.format == "PNG"
    w, h = im.size
    assert w == 960, f"启动画面宽度应为 960，实际 {w}"
    # 16:9 底图 + 页脚 → 高必须大于 540，否则进度文字没有落脚处
    assert h > 540 + 30, f"启动画面缺页脚，高度 {h} 过小"


def test_splash_module_degrades_without_assets(monkeypatch) -> None:
    """资源缺失必须静默退化为"没有启动画面"，绝不能抛异常阻断启动。"""
    import apps.desktop.splash as splash_mod

    monkeypatch.setattr(splash_mod, "SPLASH_IMAGE_PATH", Path("Z:/definitely/missing/splash.png"))
    monkeypatch.setattr(splash_mod, "APP_ICON_PATH", Path("Z:/definitely/missing/app.ico"))

    assert splash_mod.show_startup_splash(object()) is None
    assert splash_mod.apply_window_icon(object()) is False

    # 进度回调在 splash 为 None 时必须可安全调用
    reporter = splash_mod.make_progress_reporter(None)
    reporter("正在加载配置…")


def test_spec_bundles_assets_and_sets_icon() -> None:
    text = SPEC.read_text(encoding="utf-8")
    assert '"apps" / "desktop" / "assets"' in text, "spec 未把 assets 目录打进包"
    assert '"apps/desktop/assets"' in text, "spec 中 assets 的目标目录结构不对"
    assert 'icon=str(ROOT / "apps" / "desktop" / "assets" / "app.ico")' in text, "spec 未给 exe 设置图标"


def test_splash_does_not_stay_on_top() -> None:
    """启动画面不能置顶，否则会盖住首次启动的模态向导。

    实测事故：用户看到的顺序变成"先出启动画面、后选目录"，向导被压在下面。
    """
    src = (REPO_ROOT / "apps" / "desktop" / "splash.py").read_text(encoding="utf-8")
    body = src.split("def show_startup_splash")[1].split("def make_progress_reporter")[0]
    # 只检查代码，不检查注释——注释里正解释"为什么不要置顶"
    code = "\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith("#"))
    assert "WindowStaysOnTopHint" not in code, "show_startup_splash 又重新给启动画面加了置顶标志"
    assert "Qt.FramelessWindowHint" in code


def test_create_application_exposes_before_modal_hook() -> None:
    """必须保留 before_modal 钩子：弹模态向导前要先让启动画面退场。"""
    import inspect

    from apps.desktop.main import create_application

    params = inspect.signature(create_application).parameters
    assert "before_modal" in params
    assert "progress" in params


def test_setup_iss_uses_brand_icon() -> None:
    text = ISS.read_text(encoding="utf-8-sig")
    m = re.search(r"^SetupIconFile=(.+)$", text, re.MULTILINE)
    assert m and m.group(1).strip(), "setup.iss 的 SetupIconFile 为空，安装包会显示 Inno 默认图标"

    icon_ref = m.group(1).strip()
    # 允许写成 `{#BrandIcon}` 宏，按宏定义解析出真实路径
    macro = re.fullmatch(r"\{#(\w+)\}", icon_ref)
    if macro:
        found = re.search(rf'^#define\s+{macro.group(1)}\s+"([^"]+)"', text, re.MULTILINE)
        assert found, f"setup.iss 引用了未定义的宏 {icon_ref}"
        icon_ref = found.group(1)

    resolved = (ISS.parent / icon_ref).resolve()
    assert resolved.is_file(), f"SetupIconFile 指向的文件不存在：{resolved}"


def test_version_consistent_between_code_and_installer() -> None:
    from core import __version__

    text = ISS.read_text(encoding="utf-8-sig")
    m = re.search(r'#define MyAppVersion "([^"]+)"', text)
    assert m, "setup.iss 缺少 MyAppVersion"
    assert m.group(1) == __version__, (
        f"版本不一致：core.__version__={__version__}，安装脚本 MyAppVersion={m.group(1)}"
    )


def test_installer_sources_match_both_collect_directories() -> None:
    installer = ISS.read_text(encoding="utf-8-sig")
    for macro, spec_path in (
        ("SourceDir", SPEC),
        ("ProbeSourceDir", SPEC.with_name("env_probe_tool.spec")),
    ):
        source = re.search(rf'#define\s+{macro}\s+"([^"]+)"', installer)
        collect = re.search(r'\bCOLLECT\(.*?\bname="([^"]+)"', spec_path.read_text(encoding="utf-8"), re.S)
        assert source and collect, (macro, spec_path)
        assert source.group(1).replace("\\", "/").split("/")[-1] == collect.group(1)


def test_exe_spec_configures_windows_version_resource() -> None:
    spec_text = SPEC.read_text(encoding="utf-8")
    exe_match = re.search(r"\bexe\s*=\s*EXE\((.*?)\)", spec_text, re.S)
    assert exe_match, "spec 中未找到 EXE(...) 配置"
    assert re.search(r"\bversion\s*=", exe_match.group(1)), "GuoxuanDrawingLibrary.spec 的 EXE(...) 未配置 version= 版本资源"


def test_exe_spec_formats_both_windows_versions_with_four_parts(tmp_path) -> None:
    import ast

    spec = ast.parse(SPEC.read_text(encoding="utf-8"))
    writer = next(node for node in spec.body
                  if isinstance(node, ast.FunctionDef) and node.name == "_write_windows_version_file")
    env = {"Path": Path, "re": re}
    exec(compile(ast.Module(body=[writer], type_ignores=[]), str(SPEC), "exec"), env)
    resource = Path(env["_write_windows_version_file"]("2.3", tmp_path / "version.txt"))
    value = resource.read_text(encoding="utf-8")
    assert "StringStruct('FileVersion', '2.3.0.0')" in value
    assert "StringStruct('ProductVersion', '2.3.0.0')" in value


def test_setup_iss_supports_clean_upgrade_and_uninstall() -> None:
    text = ISS.read_text(encoding="utf-8-sig")
    assert "CloseApplications=force" in text
    assert "[InstallDelete]" in text
    assert "CurUninstallStepChanged" in text
    assert "ForceStopRunningApp" in text
