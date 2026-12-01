"""纯单测与隔离 GUI 测试：验证内置 HTML 图库查询页与 _同步工具格局生成。"""
from __future__ import annotations

import io
import json
import re
from pathlib import Path
from types import SimpleNamespace

import openpyxl
from openpyxl.drawing.image import Image as XLImage
from PIL import Image, ImageDraw
from PySide6.QtWidgets import QApplication

from apps.desktop.views.first_run_dialog import FirstRunDialog
from apps.desktop.views.query_page import QueryPage
from core.database import DatabaseManager
from modules.html_catalog_publisher import publish_html_catalog, resolve_catalog_workspace


def _ensure_qapp():
    return QApplication.instance() or QApplication(["html-catalog-test"])


def _make_sample_png(path: Path) -> Path:
    img = Image.new("RGB", (120, 80), "white")
    ImageDraw.Draw(img).rectangle((10, 10, 110, 70), outline="black", width=3)
    img.save(path, format="PNG")
    return path


def _build_sample_xlsx(xlsx_path: Path, png_path: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "型材库"
    ws.append(["注：型材汇总表"])
    ws.append(["序号", "项目号", "模具编号", "材质", "截面图", "总宽（MM）", "总高（MM）", "型材类型", "备注"])
    ws.append([1, "DJ2413", "AP-DJ2413-01", "AL6061-T6", "", 65.5, 118.0, "空心型材", "测试备注"])
    ws.append([2, "DJ2413", "AP-DJ2413-02", "AL6063-T5", "", 40.0, 22.5, "实心型材", ""])

    xl_img = XLImage(str(png_path))
    ws.add_image(xl_img, "E3")
    wb.save(xlsx_path)


def test_publish_html_catalog_builds_standard_layout(tmp_path: Path) -> None:
    root = tmp_path / "企业型材图库"
    root.mkdir()
    excel_path = root / "公司型材总账.xlsx"
    official_dir = root / "型材图库" / "正式入库"
    official_dir.mkdir(parents=True)

    png_src = _make_sample_png(tmp_path / "sec.png")
    _build_sample_xlsx(excel_path, png_src)

    (official_dir / "AP-DJ2413-01.dwg").write_bytes(b"DWG-DATA")
    (official_dir / "AP-DJ2413-01会签.pdf").write_bytes(b"%PDF-1.4")
    (official_dir / "UNLINKED-999.pdf").write_bytes(b"%PDF-1.4")

    res = publish_html_catalog(official_dir=official_dir, excel_path=excel_path)

    html_path = root / "型材图库查询.html"
    sync_dir = root / "型材图库" / "_同步工具"
    assert html_path.is_file()
    assert (sync_dir / "型材图库数据.js").is_file()
    assert (sync_dir / "同步状态.js").is_file()
    assert (sync_dir / "同步状态.txt").is_file()
    assert res["item_count"] == 2
    assert res["unlinked_count"] == 1
    assert res["image_count"] == 1

    js_text = (sync_dir / "型材图库数据.js").read_text(encoding="utf-8")
    assert js_text.startswith("window.receiveProfileCatalog(") and js_text.endswith(");")
    payload = json.loads(js_text[len("window.receiveProfileCatalog("):-2])
    assert len(payload["items"]) == 2
    first = payload["items"][0]
    assert first["code"] == "AP-DJ2413-01"
    assert first["w"] == 65.5 and first["h"] == 118
    assert first["image"].startswith("./" + "%E5%9E%8B%E6%9D%90%E5%9B%BE%E5%BA%93/%5F".replace("%5F", "_")) or "_截面预览" in first["image"] or "%E6%88%AA%E9%9D%A2" in first["image"]
    assert {f["label"] for f in first["files"]} == {"会签 PDF", "DWG"}
    assert all(f["href"].startswith("./") for f in first["files"])
    assert len(payload["unlinked"]) == 1
    assert payload["unlinked"][0]["path"].endswith("UNLINKED-999.pdf")

    html_text = html_path.read_text(encoding="utf-8")
    assert "GDL_GENERATED_HTML_CATALOG" in html_text
    m = re.search(r'<script id="catalog" type="application/json">(.*?)</script>', html_text)
    assert m and len(json.loads(m.group(1))) == 2


def test_publish_preserves_handcrafted_html_and_supports_external_official_dir(tmp_path: Path) -> None:
    excel_dir = tmp_path / "excel_home"
    excel_dir.mkdir()
    excel_path = excel_dir / "总账.xlsx"
    official_dir = tmp_path / "Desktop" / "正式入库"
    official_dir.mkdir(parents=True)

    png_src = _make_sample_png(tmp_path / "sec.png")
    _build_sample_xlsx(excel_path, png_src)
    (official_dir / "AP-DJ2413-02.dwg").write_bytes(b"DWG2")

    custom_html = excel_dir / "型材图库查询.html"
    custom_html.write_text("<html><body>CUSTOM-HTML</body></html>", encoding="utf-8")

    res = publish_html_catalog(official_dir=official_dir, excel_path=excel_path)
    assert res["item_count"] == 2
    # 未带 GDL_GENERATED_HTML_CATALOG 标记的自有网页文件不被覆盖
    assert custom_html.read_text(encoding="utf-8") == "<html><body>CUSTOM-HTML</body></html>"

    # 但 _同步工具/型材图库数据.js 依然更新，并且外部目录使用 file:// URI
    js_text = (excel_dir / "型材图库" / "_同步工具" / "型材图库数据.js").read_text(encoding="utf-8")
    payload = json.loads(js_text[len("window.receiveProfileCatalog("):-2])
    second = next(item for item in payload["items"] if item["code"] == "AP-DJ2413-02")
    assert second["files"][0]["href"].startswith("file:///")


def test_first_run_dialog_aligns_official_dir_to_selected_excel(tmp_path: Path, monkeypatch) -> None:
    _ensure_qapp()
    dlg = FirstRunDialog(
        default_root=str(tmp_path / "data"),
        default_official_library=str(tmp_path / "Desktop" / "国轩图库_正式入库"),
    )
    excel_target = tmp_path / "型材工作区" / "总账.xls"
    excel_target.parent.mkdir(parents=True)
    excel_target.write_bytes(b"stub")

    monkeypatch.setattr(
        "apps.desktop.views.first_run_dialog.QFileDialog.getOpenFileName",
        lambda *a, **k: (str(excel_target), "Excel"),
    )
    dlg._browse_ledger()
    expected = str((excel_target.parent / "型材图库" / "正式入库").resolve())
    assert Path(dlg.official_edit.text()).resolve() == Path(expected)
    assert dlg.html_catalog_chk.isChecked() is True
    dlg.close()


def test_query_page_open_html_catalog_generates_and_opens(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "q.db")
    db.initialize()
    lib_id = db.create_library("GX", "主库", str(tmp_path))
    excel_path = tmp_path / "work" / "台账.xlsx"
    official_dir = tmp_path / "work" / "型材图库" / "正式入库"
    excel_path.parent.mkdir(parents=True)
    official_dir.mkdir(parents=True)
    png_src = _make_sample_png(tmp_path / "sec.png")
    _build_sample_xlsx(excel_path, png_src)
    (official_dir / "AP-DJ2413-01.dwg").write_bytes(b"DWG")
    db.set_state("last_ledger_excel_path", str(excel_path))

    opened = []
    fake_page = SimpleNamespace(
        ctx=SimpleNamespace(
            db=db,
            active_library_id=lib_id,
            official_library_dir=official_dir,
            is_isolated_db=True,
            emit_event=lambda *a, **k: None,
        ),
        action_feedback_lbl=SimpleNamespace(setText=lambda txt: None),
        open_local_file=lambda p, locate=False: (opened.append((p, locate)) or (True, p)),
    )
    ok, _ = QueryPage.open_html_catalog_query(fake_page)
    assert ok is True
    assert opened and Path(opened[0][0]).name == "型材图库查询.html"
    assert Path(opened[0][0]).is_file()
    assert (excel_path.parent / "型材图库" / "_同步工具" / "型材图库数据.js").is_file()


def test_path_policy_allows_runtime_official_dir_only_in_production(tmp_path: Path) -> None:
    import pytest
    from core.path_policy import AccessMode, PathPolicy, PathScope, PathSecurityError, UnauthorizedPathError

    default_off = tmp_path / "sandbox" / "OfficialLibrary"
    readonly = tmp_path / "original_dataset"
    custom_off = tmp_path / "preset" / "型材图库" / "正式入库"
    default_off.mkdir(parents=True)
    readonly.mkdir(parents=True)
    custom_off.mkdir(parents=True)

    # 测试隔离模式必须严格拒绝运行时扩权
    iso_policy = PathPolicy(
        mode_name="LOCAL_TEST",
        allowed_roots={PathScope.OFFICIAL_LIBRARY: (default_off,)},
        readonly_roots=(readonly,),
    )
    with pytest.raises(PathSecurityError):
        iso_policy.authorize_runtime_scope_root(PathScope.OFFICIAL_LIBRARY, custom_off)

    # 生产模式允许首次引导/设置页变更正式入库目录，但仍拒绝只读保护目录
    prod_policy = PathPolicy(
        mode_name="PRODUCTION",
        allowed_roots={PathScope.OFFICIAL_LIBRARY: (default_off,)},
        readonly_roots=(readonly,),
    )
    with pytest.raises(UnauthorizedPathError):
        prod_policy.authorize_runtime_scope_root(PathScope.OFFICIAL_LIBRARY, readonly)

    prod_policy.authorize_runtime_scope_root(PathScope.OFFICIAL_LIBRARY, custom_off)
    auth = prod_policy.authorize(custom_off / "CN2306-01.dwg", scope=PathScope.OFFICIAL_LIBRARY, access=AccessMode.WRITE)
    assert auth.path == (custom_off / "CN2306-01.dwg").resolve()
