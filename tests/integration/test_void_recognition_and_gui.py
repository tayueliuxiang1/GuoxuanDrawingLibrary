"""图纸作废状态识别全链路集成测试（LocalFirstDrawingAgent + S2 独立审校 + ReviewPage & QueryPage GUI）。"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import ezdxf
import pymupdf
from PIL import Image, ImageDraw, ImageFont
from PySide6.QtCore import Qt

from apps.desktop.main import create_application
from modules.drawing_organizer import organize_library_drawings
from modules.void_detector import (
    VOID_STATUS_CONFIRMED,
    VOID_STATUS_SUSPECTED,
    VOID_STATUS_VALID,
)

from tests.conftest import pump_until, seed_ledger_import, wait_review_ready


def _cn_font(size: int):
    for p in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simsun.ttc", r"C:\Windows\Fonts\arial.ttf"):
        if Path(p).is_file():
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue
    return ImageFont.load_default()


def test_agent_and_gui_void_lifecycle_end_to_end(isolated_workspace: Path, tmp_path: Path, monkeypatch) -> None:
    app, win, ctx = create_application(
        project_root=isolated_workspace, db_path=isolated_workspace / "database" / "test_runtime.db",
        skip_first_run_dialog=True,
        argv=["test_void_gui"],
    )
    try:
        win.show()
        seed_ledger_import(ctx.db, ctx.active_library_id, isolated_workspace)
        win.navigate_to("review")
        app.processEvents()

        # 1) DXF 样本 A：含标准图号 GX-SLASH-201 + 主体贯穿斜线 -> 识别为 疑似作废 (suspected_void)
        d_void = tmp_path / "void_slash.dxf"
        doc1 = ezdxf.new("R2018")
        m1 = doc1.modelspace()
        m1.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
        m1.add_lwpolyline([(240, 0), (420, 0), (420, 80), (240, 80)], close=True)
        m1.add_line((240, 40), (420, 40))
        m1.add_line((320, 0), (320, 80))
        m1.add_text("图号", dxfattribs={"insert": (250, 52), "height": 4.5})
        m1.add_text("GX-SLASH-201", dxfattribs={"insert": (330, 52), "height": 4.5})
        m1.add_text("名称", dxfattribs={"insert": (250, 16), "height": 4.5})
        m1.add_text("斜线划废测试型材", dxfattribs={"insert": (330, 16), "height": 4.5})
        m1.add_text("材料: 6063-T6", dxfattribs={"insert": (250, 4), "height": 3.5})
        # 主体图形及贯穿大斜线
        m1.add_lwpolyline([(70, 90), (230, 90), (230, 210), (70, 210)], close=True)
        m1.add_line((20, 20), (395, 275))
        doc1.saveas(d_void)

        # 2) DXF 样本 B：隐藏图层含「已作废」文字，可见部分为正常有效图纸 GX-VALID-202 -> 有效 (valid)
        d_valid = tmp_path / "valid_hidden_void.dxf"
        doc2 = ezdxf.new("R2018")
        hid_lay = doc2.layers.add("OFF_VOID")
        hid_lay.off()
        m2 = doc2.modelspace()
        m2.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
        m2.add_lwpolyline([(240, 0), (420, 0), (420, 80), (240, 80)], close=True)
        m2.add_line((240, 40), (420, 40))
        m2.add_line((320, 0), (320, 80))
        m2.add_text("图号", dxfattribs={"insert": (250, 52), "height": 4.5})
        m2.add_text("GX-VALID-202", dxfattribs={"insert": (330, 52), "height": 4.5})
        m2.add_text("名称", dxfattribs={"insert": (250, 16), "height": 4.5})
        m2.add_text("正常底板", dxfattribs={"insert": (330, 16), "height": 4.5})
        m2.add_text("材料: 6063-T5", dxfattribs={"insert": (250, 4), "height": 3.5})
        m2.add_text("已作废", dxfattribs={"insert": (140, 150), "height": 12, "layer": "OFF_VOID"})
        doc2.saveas(d_valid)

        # 3) PDF 样本 C：携带红色「已作废」印章 + 矢量图号 GX-STAMP-203 -> 疑似作废（且不被误判为会签件）
        p_void_stamp = tmp_path / "void_stamp.pdf"
        font_big = _cn_font(42)
        bg_img = Image.new("RGB", (842, 595), (255, 255, 255))
        drw = ImageDraw.Draw(bg_img)
        drw.rectangle([420, 230, 680, 360], outline=(215, 25, 25), width=5)
        drw.text((455, 270), "已作废", fill=(215, 25, 25), font=font_big)
        bg_png = tmp_path / "stamp_bg.png"
        bg_img.save(bg_png)
        doc_p = pymupdf.open()
        pg = doc_p.new_page(width=842, height=595)
        pg.insert_image(pg.rect, filename=str(bg_png))
        pg.draw_rect(pymupdf.Rect(30, 30, 812, 565), color=(0, 0, 0), width=1.5)
        pg.insert_text(pymupdf.Point(590, 520), "DWG NO: GX-STAMP-203", fontsize=14, color=(0, 0, 0))
        doc_p.save(str(p_void_stamp))
        doc_p.close()

        # 通过 ImportPage 后台流程执行 S1 + S2 独立审校 + S3/S4。
        # 用 import_page 的 blocking 等待（与 V11 流程一致），避免 review_page.run_split_files
        # 的嵌套 EventLoop 与后台线程 pymupdf 渲染竞争导致卡死。
        win.navigate_to("import")
        app.processEvents()
        report = win.import_page.run_split_files_blocking([str(d_void), str(d_valid), str(p_void_stamp)])
        app.processEvents()
        win.navigate_to("review")
        app.processEvents()
        assert report is not None
        assert report.status in ("completed", "needs_human_review")
        assert report.error_code != "review_blocked"

        rows = ctx.db.list_drawings(ctx.active_library_id)
        by_orig = {r["original_filename"] if "original_filename" in r else Path(r["source_file_path"]).name: r for r in rows}
        r_void = by_orig["void_slash.dxf"]
        r_valid = by_orig["valid_hidden_void.dxf"]
        r_stamp = by_orig["void_stamp.pdf"]

        assert r_void["void_status"] == VOID_STATUS_SUSPECTED
        assert r_void["review_status"] == "void"
        assert r_valid["void_status"] == VOID_STATUS_VALID
        assert r_valid["review_status"] == "auto_confirmed"
        assert r_stamp["void_status"] == VOID_STATUS_SUSPECTED
        assert r_stamp["is_countersigned"] == 0
        assert r_stamp["countersign_source"] == "suppressed_by_void_stamp"

        # 校验 ReviewPage 显示作废状态列与作废依据列 + 状态筛选
        assert win.review_page.drawings_table.rowCount() == 3
        sus_idx = win.review_page.status_filter.findData("suspected_void")
        assert sus_idx >= 0
        win.review_page.status_filter.setCurrentIndex(sus_idx)
        app.processEvents()
        assert win.review_page.drawings_table.rowCount() == 2

        valid_idx = win.review_page.status_filter.findData("void_valid")
        win.review_page.status_filter.setCurrentIndex(valid_idx)
        app.processEvents()
        assert win.review_page.drawings_table.rowCount() == 1

        win.review_page.status_filter.setCurrentIndex(0)
        app.processEvents()

        # 在 ReviewPage 选中 void_slash.dxf：疑似作废禁止直接确认，允许「确认作废」
        row_void = next(
            i for i, item in enumerate(win.review_page._drawings_cache)
            if int(item["id"]) == int(r_void["id"])
        )
        win.review_page.drawings_table.selectRow(row_void)
        wait_review_ready(win.review_page, app=app)
        assert win.review_page.drawings_table.item(row_void, 8).text() == "疑似作废"
        assert "贯穿斜线" in win.review_page.drawings_table.item(row_void, 9).text()
        assert not win.review_page.confirm_btn.isEnabled()
        assert win.review_page.void_btn.isEnabled()
        assert win.review_page.restore_valid_btn.isEnabled()

        win.review_page.comment_edit.setText("现场确认废止版本")
        from apps.desktop.views import workflow_actions
        from PySide6.QtWidgets import QInputDialog
        monkeypatch.setattr(workflow_actions, "confirm_action", lambda *a, **k: True)
        # restore_valid 走 QInputDialog.getText 请求恢复原因，offscreen 下需 mock 避免阻塞
        monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("人工复核恢复有效", True))
        win.review_page.confirm_void()
        app.processEvents()
        rec_void_after = ctx.db.get_drawing(int(r_void["id"]))
        assert rec_void_after["void_status"] == VOID_STATUS_CONFIRMED
        assert rec_void_after["admission_status"] == "void"
        assert rec_void_after["official_file_path"] == ""
        assert Path(rec_void_after["staging_file_path"]).is_file()
        assert Path(rec_void_after["staging_file_path"]).resolve().is_relative_to(ctx.pending_review_dir)
        # 确认作废后自动退出默认待审核列表
        assert int(r_void["id"]) not in [int(x["id"]) for x in win.review_page._drawings_cache]

        # 切换至 QueryPage：正常查询结果绝不包含作废图与未人工确认图，仅可在独立「作废记录」弹窗查看作废明细
        win.navigate_to("query")
        assert pump_until(
            lambda: not win.query_page._query_pending and "作废记录 (1)" in win.query_page.void_records_btn.text(),
            timeout=15.0, app=app,
        )
        assert win.query_page.result_table.rowCount() == 0
        assert "作废记录 (1)" in win.query_page.void_records_btn.text()
        void_dlg = win.query_page.build_void_records_dialog()
        assert void_dlg.tbl.rowCount() == 1
        assert void_dlg.tbl.item(0, 1).text() == "GX-SLASH-201"
        assert "贯穿斜线" in void_dlg.tbl.item(0, 4).text()
        void_dlg.close()

        # 返回 ReviewPage 对疑似作废 r_stamp 执行「恢复有效」+「确认并保存」正式入库，同时正式确认 r_valid
        win.navigate_to("review")
        app.processEvents()
        row_stamp_rev = next(
            i for i, item in enumerate(win.review_page._drawings_cache)
            if int(item["id"]) == int(r_stamp["id"])
        )
        win.review_page.drawings_table.selectRow(row_stamp_rev)
        wait_review_ready(win.review_page, app=app)
        assert win.review_page.restore_valid_btn.isEnabled()
        win.review_page.restore_valid()
        app.processEvents()

        rec_restored = ctx.db.get_drawing(int(r_stamp["id"]))
        assert rec_restored["void_status"] == VOID_STATUS_VALID
        assert rec_restored["is_countersigned"] == 1
        # restore_valid 改了图纸状态与版本，刷新重建业务面板 state 后再入库（避免版本冲突拦截）
        win.review_page.refresh(preferred_drawing_id=int(r_stamp["id"]))
        assert wait_review_ready(win.review_page, app=app)
        assert win.review_page.confirm_and_save() is True
        assert pump_until(
            lambda: ctx.db.get_drawing(int(r_stamp["id"]))['admission_status'] == 'approved'
                    and win.review_page._current_drawing_id == int(r_valid["id"]),
            timeout=20.0, app=app,
        )
        # 自动跳至 r_valid，等新图纸加载完成后再确认入库
        wait_review_ready(win.review_page, app=app)
        assert win.review_page._current_drawing_id == int(r_valid["id"])
        assert win.review_page.confirm_and_save() is True
        assert pump_until(
            lambda: ctx.db.get_drawing(int(r_valid["id"]))['admission_status'] == 'approved',
            timeout=20.0, app=app,
        )

        # QueryPage 仅显示 2 条正式入库有效图（入库会同步总账，另有同图号 ledger 记录），
        # 且 OfficialLibrary 与整理输出均不含作废图 GX-SLASH-201
        win.navigate_to("query")
        assert pump_until(
            lambda: not win.query_page._query_pending and win.query_page.result_table.rowCount() > 0,
            timeout=15.0, app=app,
        )
        lib_entries = [e for e in win.query_page._query_entries if e.get('entry_type') == 'library']
        assert len(lib_entries) == 2
        assert {e['drawing_no'] for e in lib_entries} == {"GX-VALID-202", "GX-STAMP-203"}

        org_out = isolated_workspace / "sandbox" / "整理输出"
        org_summary = organize_library_drawings(
            ctx.db,
            int(ctx.active_library_id),
            org_out,
            safety_guard=ctx.safety_guard,
        )
        assert org_summary["organized_count"] == 2
        assert (org_out / "GX-VALID-202" / "GX-VALID-202.dxf").is_file()
        assert (org_out / "GX-STAMP-203" / "GX-STAMP-203_会签.pdf").is_file()
        assert not (org_out / "GX-SLASH-201").exists()
    finally:
        win.close()
        app.processEvents()
