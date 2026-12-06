"""「导入历史图库（仅更新历史索引）」与「图纸查询」历史总账联动 PySide6 自动化测试。"""

from __future__ import annotations

from pathlib import Path
from typing import List

from PIL import Image

from apps.desktop.main import create_application
from apps.desktop.views.import_page import ImportPage
from apps.desktop.views.query_page import _LedgerAuxDialog
from tests.conftest import pump_until
from tests.unit.test_ledger_linker import (
    _build_synthetic_ledger_workbook,
    _populate_synthetic_drawing_folder,
)


def test_history_folder_prefills_admission_directory_without_saving(isolated_workspace):
    parent = isolated_workspace / "工作文件夹"
    drawing_dir = parent / "型材图库"
    drawing_dir.mkdir(parents=True)
    app, win, ctx = create_application(
        project_root=isolated_workspace, db_path=isolated_workspace / "database" / "test_destination.db",
        skip_first_run_dialog=True, argv=["test_ledger_gui_directory"],
    )
    try:
        ctx._official_library_dir = parent
        page = win.import_page
        page.ledger_excel_edit.setText(str(parent / "总账.xls"))
        page.ledger_dir_edit.setText(str(drawing_dir))
        assert "历史图纸文件夹的上一级" in page.official_destination_lbl.text()
        assert not page.configure_official_btn.isHidden()
        page.configure_official_btn.click()
        assert win.stack.currentWidget() is win.settings_page
        assert win.settings_page.official_library_edit.text() == str(drawing_dir)
        assert ctx.official_library_dir == parent
        assert ctx.db.get_latest_ledger_import() is None
    finally:
        win.close()
        app.processEvents()


def test_historical_ledger_import_and_unified_query_workflow(
    isolated_workspace: Path,
) -> None:
    excel_path = _build_synthetic_ledger_workbook(
        isolated_workspace / "gui_ledger.xlsx",
        isolated_workspace,
    )
    drawing_dir = isolated_workspace / "gui_raw_lib"
    _populate_synthetic_drawing_folder(drawing_dir)

    # 预先写入上次记忆路径，验证启动后记住路径但绝不自动扫描解析
    app, win, ctx = create_application(
        project_root=isolated_workspace, db_path=isolated_workspace / "database" / "test_runtime.db",
        skip_first_run_dialog=True,
        argv=["test_ledger_gui"],
    )
    opened_paths: List[Path] = []
    win.query_page.file_opener = opened_paths.append

    try:
        ctx.db.set_state(ImportPage.STATE_KEY_LEDGER_EXCEL, str(excel_path))
        ctx.db.set_state(ImportPage.STATE_KEY_LEDGER_DIR, str(drawing_dir))

        win.show()
        win.navigate_to("import")
        win.import_page.mode_tabs.setCurrentIndex(1)
        app.processEvents()

        # 验证已记住路径，但尚未点击「更新历史索引」前绝不自动解析入库
        assert win.import_page.ledger_excel_edit.text() == str(excel_path)
        assert win.import_page.ledger_dir_edit.text() == str(drawing_dir)
        assert ctx.db.get_latest_ledger_import() is None
        assert win.import_page.goto_query_ledger_btn.isEnabled() is False

        # 手动点击后执行只读历史索引更新（绝不拆分/修改原文件）
        res = win.import_page.run_import_blocking(excel_path, drawing_dir)
        app.processEvents()
        assert res["stats"]["total_records"] == 6
        assert "总记录 6 条" in win.import_page.ledger_summary_lbl.text()
        assert "已匹配 3 条" in win.import_page.ledger_summary_lbl.text()
        assert win.import_page.goto_query_ledger_btn.isEnabled() is True

        # 点击「前往图纸查询查看历史图库」并验证查询页统一展示
        win.import_page.goto_query_ledger_btn.click()
        app.processEvents()
        assert win.stack.currentWidget() is win.query_page
        assert not hasattr(win.query_page, "source_filter")
        assert win.query_page.batch_banner_lbl.text() == "正在查看当前总账"
        assert pump_until(
            lambda: not win.query_page._query_pending and win.query_page.result_table.rowCount() == 6,
            timeout=15.0, app=app,
        )
        assert win.query_page.result_table.rowCount() == 6
        table = win.query_page.result_table
        assert [table.horizontalHeaderItem(col).text() for col in range(table.columnCount())] == [
            "图号 / 模具编号", "材质", "审核 / 有效状态", "CAD / PDF / 会签情况",
        ]
        assert all("[总账]" not in table.item(row, 0).text() for row in range(table.rowCount()))
        assert win.query_page.unlinked_btn.isVisible() is True
        assert "3" in win.query_page.unlinked_btn.text()
        assert win.query_page.ambiguous_img_btn.isVisible() is True
        assert "1" in win.query_page.ambiguous_img_btn.text()

        # 筛选材质冲突
        mc_idx = win.query_page.status_filter.findData("material_conflict")
        assert mc_idx >= 0
        win.query_page.status_filter.setCurrentIndex(mc_idx)
        assert pump_until(
            lambda: not win.query_page._query_pending and win.query_page.result_table.rowCount() == 1,
            timeout=15.0, app=app,
        )
        assert win.query_page.result_table.rowCount() == 1
        assert "CONF-01" in win.query_page.result_table.item(0, 0).text()

        # 复位筛选并搜索图号 A-01：验证默认仅显示 Excel 截面图、多关联文件展示与静态缓存优先级
        win.query_page.reset_filters()
        win.query_page.search_edit.setText("A-01")
        assert pump_until(
            lambda: not win.query_page._query_pending and win.query_page.result_table.rowCount() == 1,
            timeout=15.0, app=app,
        )
        assert win.query_page.result_table.rowCount() == 1
        # 详情图走后台线程加载，等待 pixmap 就绪
        assert pump_until(
            lambda: win.query_page.detail_image_lbl.pixmap() is not None
                    and not win.query_page.detail_image_lbl.pixmap().isNull(),
            timeout=15.0, app=app,
        )
        assert not win.query_page.detail_image_lbl.pixmap().isNull()
        assert win.query_page.links_table.rowCount() == 5
        assert len(opened_paths) == 0  # 选中行绝不调用 AutoCAD / 文件打开器

        # 从 A-01 的关联文件里找出一份原始 DWG 路径
        det_a01 = ctx.db.get_ledger_record_detail(int(win.query_page._rows_cache[0]["ledger_record_id"]))
        assert det_a01 is not None and det_a01["links"]
        first_link = det_a01["links"][0]
        ok_open, _ = win.query_page.open_local_file(str(first_link["file_path"]), locate=False)
        assert ok_open is True
        assert len(opened_paths) == 1
        assert opened_paths[0].parent == drawing_dir.resolve()

        # 若存在静态 CAD PNG 预览缓存，主动点击关联 CAD 时优先展示缓存，绝不调用 AutoCAD/外部程序。
        # 新版缓存定位要求 drawings 表有记录指向该 CAD 且哈希一致，故临时建一条验证记录，测完清理。
        cad_links = [
            lk for lk in det_a01["links"] if str(lk.get("file_ext") or "").lower() in (".dwg", ".dxf")
        ]
        assert cad_links
        cad_file = Path(str(cad_links[0]["file_path"]))
        from core.file_cache import display_sha256
        cache_dir = ctx.sandbox_dir / "dwg_previews"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_png = cache_dir / f"{cad_file.stem}.png"
        Image.new("RGB", (180, 120), (245, 248, 255)).save(cache_png)
        tmp_did = ctx.db.add_drawing_record(
            library_id=int(ctx.active_library_id), agent_run_id="ledger_cache_probe",
            unit_id="u_probe", source_file_path=str(cad_file),
            source_sha256=display_sha256(cad_file), source_name=cad_file.name,
            file_format="dwg", derived_file_path=str(cad_file),
            derived_sha256=display_sha256(cad_file), official_file_path=str(cad_file),
            layout_or_page="Model", drawing_no="A-01",
        )
        with ctx.db.connect() as conn:
            conn.execute("UPDATE drawings SET section_image_path=? WHERE id=?", (str(cache_png), tmp_did))

        count_before_cached = len(opened_paths)
        ok_cached, msg_cached = win.query_page.activate_linked_file(
            str(cad_file),
            file_ext=str(cad_links[0].get("file_ext") or ".dwg"),
            norm_drawing_no="A-01",
        )
        assert ok_cached is True
        assert "静态缓存" in msg_cached
        assert len(opened_paths) == count_before_cached
        # 清理临时探针记录，保证后续“历史总账不污染主审校表”断言成立
        with ctx.db.connect() as conn:
            conn.execute("DELETE FROM drawings WHERE id=?", (tmp_did,))

        # 重置筛选并验证重号记录人工确认
        win.query_page.search_edit.clear()
        dup_idx = win.query_page.status_filter.findData("duplicate_no")
        assert dup_idx >= 0
        win.query_page.status_filter.setCurrentIndex(dup_idx)
        assert pump_until(
            lambda: not win.query_page._query_pending and win.query_page.result_table.rowCount() == 2,
            timeout=15.0, app=app,
        )
        assert win.query_page.result_table.rowCount() == 2
        assert win.query_page.confirm_dup_btn.isVisible() is True
        win.query_page.confirm_dup_btn.click()
        app.processEvents()

        latest_after = ctx.db.get_latest_ledger_import()
        assert int(latest_after["matched_records"]) == 4
        assert int(latest_after["manual_confirm_records"]) == 1

        # 验证按需弹窗（未关联文件 & 嵌图异常）内容准确
        dlg_unlinked = _LedgerAuxDialog(
            ctx.db, int(latest_after["id"]), initial_mode="unlinked", parent=win.query_page
        )
        assert dlg_unlinked.tbl.rowCount() == 3
        dlg_amb = _LedgerAuxDialog(
            ctx.db, int(latest_after["id"]), initial_mode="images", parent=win.query_page
        )
        assert dlg_amb.tbl.rowCount() == 1
        assert "TwoCellAnchor" in dlg_amb.tbl.item(0, 5).text()
        amb_rows = ctx.db.list_ledger_unmatched_images(int(latest_after["id"]))
        assert len(amb_rows) == 1 and amb_rows[0]["bind_status"] == "ambiguous"

        # 验证轻量卡片视图切换不报错
        win.query_page.reset_filters()
        assert pump_until(lambda: not win.query_page._query_pending, timeout=15.0, app=app)
        win.query_page.view_toggle_btn.click()
        app.processEvents()
        assert win.query_page.list_stack.currentIndex() == 1
        assert win.query_page.card_list.count() == win.query_page.result_table.rowCount()
        win.query_page.view_toggle_btn.click()

        # 验证主审校表 drawings 严格未受历史建索污染
        assert len(ctx.db.list_drawings()) == 0
    finally:
        win.close()
        app.processEvents()

