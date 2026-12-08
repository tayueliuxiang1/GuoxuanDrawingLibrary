"""端到端首个可用业务闭环集成测试：
导入图纸 → 自动处理(Agent S0~S4) → 提取信息 → 独立审核 → 人工处理异常 → 保存图库 → 检索查看。

重点验证：
1. 独立隔离 DB (`--db-path` / `db_path=`) 与沙箱目录隔离启动，绝不污染正式库与受保护资产
2. 好图纸(正常/等价材质/规则 B 材质冲突) + 缺图号 + 低质模糊 PDF 通过 ReviewPage 调用 LocalFirstDrawingAgent 全链路处理
3. 同批图纸重复导入走幂等重放且不重复入库，原件 SHA-256 严格只读不变
4. 人工补录异常图号、一键保存全部预确认入库、TasksPage 可见多阶段步骤与故障状态
5. 材质规则 B 确认后不丢失多处材质出处，ReviewPage 与 QueryPage 按图号/关键字检索及打开/定位本地文件
6. 损坏图纸 (`review_blocked`) 与不支持格式 (`.txt`) 安全拦截且界面不崩溃
"""

from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import ezdxf
import numpy as np
import pymupdf
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from apps.desktop.main import create_application
from core.hashing import sha256_file
from tests.conftest import pump_until, seed_ledger_import, wait_review_ready

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _load_cn_font(size: int):
    for p in (
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
    ):
        if Path(p).is_file():
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _build_dxf(
    out_path: Path,
    *,
    drawing_no: str,
    title: str,
    material: str = "",
    note_material: str = "",
) -> Path:
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    msp.add_lwpolyline([(240, 0), (420, 0), (420, 80), (240, 80)], close=True)
    msp.add_line((240, 40), (420, 40))
    msp.add_line((320, 0), (320, 80))

    if drawing_no:
        msp.add_text("图号", dxfattribs={"insert": (250, 52), "height": 4.5})
        msp.add_text(drawing_no, dxfattribs={"insert": (330, 52), "height": 4.5})
    msp.add_text("名称", dxfattribs={"insert": (250, 16), "height": 4.5})
    msp.add_text(title, dxfattribs={"insert": (330, 16), "height": 4.5})
    if material:
        msp.add_text(f"材料: {material}", dxfattribs={"insert": (250, 4), "height": 3.5})
    if note_material:
        msp.add_text(
            f"技术要求: 材质采用 {note_material}",
            dxfattribs={"insert": (40, 220), "height": 4.0},
        )
    doc.saveas(out_path)
    return out_path


def _build_blur_pdf(out_pdf: Path, *, drawing_no: str, part_name: str) -> Path:
    tb = Image.new("RGB", (820, 340), (255, 255, 255))
    td = ImageDraw.Draw(tb)
    td.rectangle([4, 4, 815, 335], outline=(0, 0, 0), width=4)
    for y in (90, 175, 255):
        td.line([(4, y), (815, y)], fill=(0, 0, 0), width=3)
    for x in (220, 510):
        td.line([(x, 4), (x, 335)], fill=(0, 0, 0), width=3)
    f_lg = _load_cn_font(30)
    f_md = _load_cn_font(24)
    td.text((22, 30), "图  号:", fill=(10, 10, 10), font=f_md)
    td.text((238, 26), drawing_no, fill=(10, 10, 10), font=f_lg)
    td.text((22, 118), "名  称:", fill=(10, 10, 10), font=f_md)
    td.text((238, 114), part_name, fill=(10, 10, 10), font=f_md)
    td.text((22, 200), "材  料:", fill=(10, 10, 10), font=f_md)
    td.text((238, 198), "AL6061-T6", fill=(10, 10, 10), font=f_md)

    tb_rot = tb.rotate(-90, expand=True)
    sheet = Image.new("RGB", (1400, 1980), (252, 252, 252))
    sd = ImageDraw.Draw(sheet)
    sd.rectangle([48, 48, 1352, 1932], outline=(0, 0, 0), width=5)
    sheet.paste(tb_rot, (54, 1926 - tb_rot.height))

    sheet = sheet.filter(ImageFilter.GaussianBlur(radius=7.5))
    arr = np.array(sheet, dtype=np.float32)
    arr = np.clip(142.0 + (arr - 128.0) * 0.34, 0, 255).astype(np.uint8)
    sheet = Image.fromarray(arr)

    tmp_png = out_pdf.with_suffix(".png")
    sheet.save(tmp_png, "PNG")
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(page.rect, filename=str(tmp_png))
    doc.save(str(out_pdf))
    doc.close()
    tmp_png.unlink(missing_ok=True)
    return out_pdf


def test_e2e_business_loop_isolated_db_import_review_save_search(tmp_path: Path, monkeypatch, isolated_workspace) -> None:
    """完整闭环：隔离 DB 启动 → 混合批量导入 → Agent S0-S4 → 异常处理 → 入库 → 检索与文件定位。"""
    formal_db = REPO_ROOT / "database" / "guoxuan_library.db"

    protected = [Path(str(formal_db) + suffix) for suffix in ("", "-wal", "-shm")]
    def protected_hashes():
        return [sha256_file(path) if path.is_file() else None for path in protected]

    formal_before = protected_hashes()

    isolated_db = tmp_path / "isolated_runtime" / "e2e_test.db"
    isolated_sbx = tmp_path / "isolated_runtime" / "sandbox"
    opened_paths: list[Path] = []

    app, win, ctx = create_application(
        project_root=isolated_workspace,
        db_path=isolated_db,
        sandbox_dir=isolated_sbx,
        skip_first_run_dialog=True,
        argv=["test_e2e_loop"],
    )
    try:
        # db_path 隔离模式不会自动隔离 official/pending 目录（它们来自配置，
        # 默认值可能指向真实生产图库）。显式重定向到 tmp_path，避免跨运行残留
        # 造成文件名冲突，也避免污染正式库与受保护资产。
        ctx.pending_review_dir = isolated_sbx / "PendingReview"
        ctx.official_library_dir = isolated_sbx / "OfficialLibrary"

        # 注入无副作用文件打开回调，验证桌面端打开拆分件/定位原件流程
        win.review_page.file_opener = opened_paths.append
        win.query_page.file_opener = opened_paths.append

        assert ctx.is_isolated_db is True
        assert ctx.db_path == isolated_db.resolve()
        assert ctx.sandbox_dir == isolated_sbx.resolve()
        # 隔离库标识在状态栏独立的 database_label（db_mode），status_pill 固定显示“本地就绪”
        from PySide6.QtWidgets import QLabel
        db_label_texts = [
            w.text() for w in win.statusBar().findChildren(QLabel)
        ]
        assert any("隔离库:" in t for t in db_label_texts), db_label_texts

        # 满足「未导入当前图库历史 Excel 总账禁止正式入库」守卫；
        # 使用隔离沙箱目录，与文件哈希校验用的正式库相互独立。
        seed_ledger_import(ctx.db, ctx.active_library_id, ctx.sandbox_dir)

        # 构造真实样本批次：正常图号、规则B材质冲突、缺失图号、模糊PDF
        inputs_dir = tmp_path / "inputs"
        inputs_dir.mkdir(parents=True, exist_ok=True)
        d_good = _build_dxf(
            inputs_dir / "good.dxf",
            drawing_no="GX-LOOP-101",
            title="电池包纵梁加强件",
            material="AL6061-T6",
        )
        d_mat = _build_dxf(
            inputs_dir / "mat_conflict.dxf",
            drawing_no="GX-LOOP-102",
            title="前防撞梁型材",
            material="6063-T6",
            note_material="6063-T5",
        )
        d_miss = _build_dxf(
            inputs_dir / "missing_no.dxf",
            drawing_no="",
            title="待补录横梁总成",
            material="AL6061-T6",
        )
        p_blur = _build_blur_pdf(
            inputs_dir / "blur_scan.pdf",
            drawing_no="GX-BLUR-404",
            part_name="模糊防撞梁",
        )
        batch_paths = [str(d_good), str(d_mat), str(d_miss), str(p_blur)]
        source_hashes_before = {p: sha256_file(Path(p)) for p in batch_paths}

        win.show()
        win.navigate_to("review")
        app.processEvents()

        # 1. 导入图纸并自动执行 Agent S0-S4
        rep1 = win.review_page.run_split_files(batch_paths)
        app.processEvents()
        assert rep1 is not None
        assert rep1.llm_used is False
        assert rep1.status == "needs_human_review"
        assert rep1.review_verdict["passed"] is True
        assert win.review_page.drawings_table.rowCount() == 4
        assert "预确认 2 / 待审 2" in win.review_page.status_banner.text()

        # 验证源文件零篡改（严格只读）
        for p, h in source_hashes_before.items():
            assert sha256_file(Path(p)) == h

        # 验证 TasksPage 记录 S1/S2/S3 完整步骤
        win.navigate_to("tasks")
        app.processEvents()
        assert win.tasks_page.tasks_table.rowCount() >= 1
        assert win.tasks_page.steps_table.rowCount() == 3

        # 2. 同批图纸重复导入触发幂等重放且零重复入库
        win.navigate_to("review")
        rep_replay = win.review_page.run_split_files(batch_paths)
        app.processEvents()
        assert rep_replay is not None
        assert rep_replay.replayed_from_idempotency is True
        assert "幂等重放" in win.review_page.status_banner.text()
        assert len(ctx.db.list_drawings(ctx.active_library_id)) == 4

        # 3. 人工筛选 pending_review 并逐一处理异常图号
        pend_idx = win.review_page.status_filter.findData("pending_review")
        assert pend_idx >= 0
        win.review_page.status_filter.setCurrentIndex(pend_idx)
        app.processEvents()
        assert win.review_page.drawings_table.rowCount() == 2

        for fix_no in ("GX-MANUAL-801", "GX-BLUR-FIXED-802"):
            win.review_page.drawings_table.selectRow(0)
            # 选行触发 LatestRead 异步加载；未加载完成时 submit_review 会被
            # _selection_loading 守卫静默拒绝，必须先等待业务字段就绪。
            assert wait_review_ready(win.review_page, app=app)
            win.review_page.drawing_no_edit.setText(fix_no)
            win.review_page.comment_edit.setText("闭环测试人工核实补录")
            ok_submit = win.review_page.submit_review("confirmed", "confirm")
            assert ok_submit is True, (
                f"submit_review 拒绝: banner={win.review_page.status_banner.text()!r}, "
                f"guidance={win.review_page.guidance_banner.text()!r}, "
                f"drawing_id={win.review_page._current_drawing_id}, "
                f"review_status={win.review_page._current_review_status!r}, "
                f"void_status={win.review_page._current_void_status!r}, "
                f"new_no={fix_no!r}"
            )
            app.processEvents()

        # pending_review 待审项需等刷新落地后清零
        assert pump_until(
            lambda: win.review_page.drawings_table.rowCount() == 0,
            timeout=10.0, app=app,
        ), win.review_page.drawings_table.rowCount()

        # 回到默认待审列表并一键保存全部 auto_confirmed 入库
        win.review_page.status_filter.setCurrentIndex(0)
        assert wait_review_ready(win.review_page, app=app)
        # 批量入库走 confirm_admission -> confirm_action 二次确认；offscreen 下需 mock
        from apps.desktop.views import workflow_actions
        monkeypatch.setattr(workflow_actions, "confirm_action", lambda *a, **k: True)
        promoted = win.review_page.confirm_all_auto_confirmed()
        app.processEvents()
        assert promoted == 2

        all_rows = ctx.db.list_drawings(ctx.active_library_id)
        assert all(r["review_status"] == "confirmed" for r in all_rows)
        assert all(r["admission_status"] == "approved" for r in all_rows)
        assert all(Path(r["official_file_path"]).is_file() for r in all_rows)

        # 验证规则 B 材质出处在确认入库后完整保留
        mat_rec = ctx.db.search_drawings(ctx.active_library_id, keyword="GX-LOOP-102")[0]
        mat_meta = json.loads(mat_rec["metadata_json"])
        assert mat_meta["extracted_material"] == "6063-T6"
        assert len(mat_meta["material_observations"]) >= 2

        # 4. 全部入库后待审核队列已清空；切换至「已正式入库」在审核工作台检索并打开正式入库文件/定位源文件
        assert win.review_page.drawings_table.rowCount() == 0
        approved_idx = win.review_page.status_filter.findData("approved")
        assert approved_idx >= 0
        win.review_page.status_filter.setCurrentIndex(approved_idx)
        app.processEvents()
        win.review_page.drawing_search_edit.setText("GX-MANUAL-801")
        # 搜索框 250ms 防抖定时器触发 refresh，需等待过滤结果落地
        assert pump_until(
            lambda: win.review_page.drawings_table.rowCount() == 1,
            timeout=5.0, app=app,
        ), win.review_page.drawings_table.rowCount()
        win.review_page.drawings_table.selectRow(0)
        assert wait_review_ready(win.review_page, app=app)
        ok_der, _ = win.review_page.open_selected_derived_file()
        ok_src, _ = win.review_page.locate_selected_source_file()
        assert ok_der and ok_src
        win.review_page.drawing_search_edit.clear()
        app.processEvents()

        # 5. 切入统一图纸查询页：按图号/图名搜索、验证 CAD 静态缓存零 AutoCAD 拉起、查看与定位文件
        win.navigate_to("query")
        app.processEvents()
        win.query_page.search_edit.setText("GX-LOOP-102")
        # 查询页 250ms 防抖 + 后台查询，需等待结果落地。
        # 入库会同步进历史总账，故同图号同时存在 library 与 ledger 两类记录；
        # 本测试聚焦正式入库的 library 记录（含可打开的正式文件）。
        assert pump_until(
            lambda: not win.query_page._query_pending
            and win.query_page.result_table.rowCount() > 0,
            timeout=10.0, app=app,
        ), win.query_page.result_table.rowCount()
        lib_row = next(
            (r for r, e in enumerate(win.query_page._rows_cache)
             if e.get("entry_type") == "library"
             and str(e.get("drawing_no") or "").strip().upper() == "GX-LOOP-102"),
            None,
        )
        assert lib_row is not None, [e.get("entry_type") for e in win.query_page._rows_cache]
        win.query_page.result_table.selectRow(lib_row)
        app.processEvents()
        assert win.query_page.result_table.item(lib_row, 0).text() == "GX-LOOP-102"
        assert "6063-T6" in win.query_page.result_table.item(lib_row, 1).text()
        assert "已确认" in win.query_page.result_table.item(lib_row, 2).text()

        q_files = win.query_page._selected_entry["files"]
        assert q_files
        cnt_before_q = len(opened_paths)
        ok_q_cache, _ = win.query_page.activate_linked_file(
            str(q_files[0]["file_path"]),
            file_ext=f".{q_files[0]['file_format']}",
            preview_png=str(q_files[0].get("preview_png") or ""),
            norm_drawing_no="GX-LOOP-102",
        )
        assert ok_q_cache is True
        assert len(opened_paths) == cnt_before_q  # 命中静态缓存时绝不拉起 AutoCAD

        ok_lib_der, _ = win.query_page.open_local_file(str(q_files[0]["file_path"]), locate=False)
        ok_lib_src, _ = win.query_page.open_local_file(str(q_files[0]["source_path"]), locate=True)
        assert ok_lib_der and ok_lib_src
        assert len(opened_paths) == 4
        assert all(p.exists() for p in opened_paths)

        # 6. 验证工作首页真实统计数据同步更新
        win.navigate_to("dashboard")
        app.processEvents()
        assert "已入库图纸 4 份" in win.dashboard_page.welcome_label.text()
        assert win.dashboard_page.pending_value_lbl.text() in {"0 张", "1 张", "2 张"}

        # 7. 损坏文件与不支持格式安全拦截（不得崩溃，状态正确阻断）
        win.navigate_to("review")
        # 前序批量入库/重放可能残留处理标志；等待审核页完全空闲再导入，
        # 否则 start_split_files_async 会因 _is_processing 守卫直接拒绝。
        assert pump_until(
            lambda: not win.review_page.is_processing(),
            timeout=10.0, app=app,
        ), win.review_page.is_processing()
        bad_dxf = inputs_dir / "corrupted_bad.dxf"
        bad_dxf.write_bytes(b"NOT_A_VALID_DXF_BINARY_STREAM_12345")
        rep_bad = win.review_page.run_split_files([str(bad_dxf)])
        app.processEvents()
        assert rep_bad is not None
        assert rep_bad.status == "failed"
        assert "审校阻断" in win.review_page.status_banner.text() or "BLOCKED" in win.review_page.status_banner.text()
        blocked_rows = ctx.db.list_drawings(ctx.active_library_id, review_status="review_blocked")
        assert len(blocked_rows) == 1

        txt_file = inputs_dir / "not_a_drawing.txt"
        txt_file.write_text("hello", encoding="utf-8")
        rep_txt = win.review_page.run_split_files([str(txt_file)])
        app.processEvents()
        assert rep_txt is None
        assert "导入处理异常" in win.review_page.status_banner.text()
    finally:
        win.close()
        app.processEvents()

    assert protected_hashes() == formal_before
