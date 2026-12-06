"""国轩图库 V1.1 人工审核与正式入库机制完整验收测试（覆盖 11 项核心验收标准）。"""

from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import ezdxf
import pytest

from apps.desktop.main import create_application
from core.database import ADMISSION_STATUS_APPROVED, ADMISSION_STATUS_FAILED, ADMISSION_STATUS_VOID
from core.hashing import sha256_file
from modules.void_detector import VOID_STATUS_CONFIRMED, VOID_STATUS_SUSPECTED, VOID_STATUS_VALID

from tests.conftest import pump_until, seed_ledger_import, wait_review_ready

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _make_dxf(
    path: Path,
    *,
    frames: list[dict],
) -> Path:
    """在单个 DXF 模型空间生成 1 个或多个工程图框用于单图/拆图测试。"""
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    for idx, fr in enumerate(frames):
        ox = idx * 600.0
        msp.add_lwpolyline([(ox, 0), (ox + 420, 0), (ox + 420, 297), (ox, 297)], close=True)
        msp.add_lwpolyline([(ox + 240, 0), (ox + 420, 0), (ox + 420, 80), (ox + 240, 80)], close=True)
        msp.add_line((ox + 240, 40), (ox + 420, 40))
        msp.add_line((ox + 320, 0), (ox + 320, 80))
        dno = fr.get("drawing_no", "")
        if dno:
            msp.add_text("图号", dxfattribs={"insert": (ox + 250, 52), "height": 4.5})
            msp.add_text(dno, dxfattribs={"insert": (ox + 330, 52), "height": 4.5})
        title = fr.get("title", "")
        if title:
            msp.add_text("名称", dxfattribs={"insert": (ox + 250, 16), "height": 4.5})
            msp.add_text(title, dxfattribs={"insert": (ox + 330, 16), "height": 4.5})
        mat = fr.get("material", "")
        if mat:
            msp.add_text(f"材料: {mat}", dxfattribs={"insert": (ox + 250, 4), "height": 3.5})
        note_mat = fr.get("note_material", "")
        if note_mat:
            msp.add_text(
                f"技术要求: 材质采用 {note_mat}",
                dxfattribs={"insert": (ox + 40, 220), "height": 4.0},
            )
        if fr.get("slash_void"):
            msp.add_lwpolyline(
                [(ox + 60, 95), (ox + 220, 95), (ox + 220, 210), (ox + 60, 210)],
                close=True,
            )
            msp.add_line((ox + 20, 20), (ox + 395, 275))
    doc.saveas(path)
    return path


def _all_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return sorted(p for p in root.rglob("*") if p.is_file())


def test_v11_end_to_end_admission_gate_pending_official_void_and_failed(
    isolated_workspace: Path, tmp_path: Path, monkeypatch
) -> None:
    """验收项 1~11：原图不动、先入 PendingReview、审前不进查询、过审移动、作废留暂存出待审、失败拦截。"""
    # 规则冲突二次确认在无人值守自动化中改为可编排应答，避免模态对话框阻塞。
    # 现行红灯放行门禁已统一走 confirm_verification（「入库前核对清单」），
    # 因此必须同时接管它，否则弹窗会一直等操作员点击，表现为用例挂死。
    from PySide6.QtWidgets import QMessageBox
    from apps.desktop.views import workflow_actions
    auto_confirm = {'answer': QMessageBox.StandardButton.Yes}
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args, **kwargs: auto_confirm['answer'])
    # 正常场景清单自动确认（True），损坏件误保存场景改为取消（False，见下方 verification）。
    verification = {'answer': True, 'calls': []}

    def _auto_verify(parent, title, summary, checks, **kwargs):
        verification['calls'].append({'title': title, 'checks': list(checks or [])})
        return verification['answer']

    monkeypatch.setattr(workflow_actions, 'confirm_verification', _auto_verify)
    formal_db = REPO_ROOT / "database" / "guoxuan_library.db"
    formal_db_sha_before = sha256_file(formal_db) if formal_db.is_file() else ""

    masters_dir = tmp_path / "original_masters"
    masters_dir.mkdir(parents=True, exist_ok=True)

    # 样本 A：正常图纸
    src_a = _make_dxf(
        masters_dir / "master_a.dxf",
        frames=[{"drawing_no": "GX-V11-A01", "title": "电池包主纵梁", "material": "AL6061-T6"}],
    )
    # 样本 B：一图多框（1 张缺图号+材质冲突 + 1 张含图号）
    src_b = _make_dxf(
        masters_dir / "master_b_multi.dxf",
        frames=[
            {
                "drawing_no": "",
                "title": "缺号端板",
                "material": "6063-T6",
                "note_material": "6063-T5",
            },
            {"drawing_no": "GX-V11-B02", "title": "右侧支架", "material": "6063-T6"},
        ],
    )
    # 样本 C：疑似作废图纸（贯穿斜线）
    src_c = _make_dxf(
        masters_dir / "master_c_void.dxf",
        frames=[
            {
                "drawing_no": "GX-V11-C03",
                "title": "已废止盖板",
                "material": "6063-T5",
                "slash_void": True,
            }
        ],
    )
    # 样本 D：损坏无法解析的异常图纸
    src_d = masters_dir / "master_d_corrupted.dxf"
    src_d.write_bytes(b"CORRUPTED_DXF_CONTENT_V11_FAIL")

    src_hashes_before = {p: sha256_file(p) for p in (src_a, src_b, src_c, src_d)}

    app, win, ctx = create_application(
        project_root=isolated_workspace, db_path=isolated_workspace / "database" / "test_runtime.db",
        skip_first_run_dialog=True,
        argv=["test_v11_flow"],
    )
    try:
        win.show()
        win.navigate_to("import")
        app.processEvents()

        # 满足「未导入当前图库历史 Excel 总账禁止正式入库」守卫；测试库用隔离工作区，
        # 与文件哈希校验用的正式库 database/guoxuan_library.db 相互独立。
        seed_ledger_import(ctx.db, ctx.active_library_id, isolated_workspace)

        # 1. 导入 A/B/C 三份原始总图并执行后台拆分
        rep = win.import_page.run_split_files_blocking([src_a, src_b, src_c])
        app.processEvents()
        assert rep is not None
        run_id = rep.task_id

        # 验收 1：原始总图严格只读未动
        for p, h in src_hashes_before.items():
            assert p.is_file()
            assert sha256_file(p) == h

        # 验收 2：拆分后全部 4 个子图进入 PendingReview/<run_id>，OfficialLibrary 严禁出现任何文件
        rows = ctx.db.list_drawings_by_run(run_id)
        assert len(rows) == 4
        pending_files = _all_files(ctx.pending_review_dir / run_id)
        official_files = _all_files(ctx.official_library_dir)
        assert len(pending_files) == 4
        assert len(official_files) == 0
        for r in rows:
            assert r["admission_status"] != ADMISSION_STATUS_APPROVED
            assert r["official_file_path"] == ""
            assert Path(r["staging_file_path"]).is_file()
            assert Path(r["staging_file_path"]).resolve().is_relative_to(ctx.pending_review_dir)

        # 导入与整理页面不得显示“全部已入库”，未审核禁止批整理
        summary_txt = win.import_page.result_summary_lbl.text()
        assert "全部已入库" not in summary_txt
        assert "已正式入库 0" in summary_txt
        assert "待审核 4" in summary_txt
        assert win.import_page.organize_batch_btn.isEnabled() is False

        # 验收 3：未审核图纸严禁出现在正常 QueryPage 查询结果与工作首页已入库计数中
        win.navigate_to("query")
        app.processEvents()
        assert win.query_page.result_table.rowCount() == 0
        assert len(ctx.db.list_official_drawings(ctx.active_library_id)) == 0
        win.navigate_to("dashboard")
        app.processEvents()
        assert "已入库图纸 0 份" in win.dashboard_page.welcome_label.text()

        # 2. 进入审核工作台处理各子图
        win.navigate_to("import")
        win.import_page.goto_review_btn.click()
        app.processEvents()
        assert win.stack.currentWidget() is win.review_page
        assert win.review_page.drawings_table.rowCount() == 4

        by_key = {
            (Path(r["source_file_path"]).name, str(r.get("drawing_no") or "")): r for r in rows
        }
        rec_a = by_key[("master_a.dxf", "GX-V11-A01")]
        rec_b_miss = by_key[("master_b_multi.dxf", "")]
        rec_b_ok = by_key[("master_b_multi.dxf", "GX-V11-B02")]
        rec_c_void = by_key[("master_c_void.dxf", "GX-V11-C03")]

        # 2a. 先选中缺图号子图 rec_b_miss：测试空图号校验失败不跳转、保留输入、文件留在暂存目录
        row_b_miss = next(
            i for i, it in enumerate(win.review_page._drawings_cache)
            if int(it["id"]) == int(rec_b_miss["id"])
        )
        win.review_page.drawings_table.selectRow(row_b_miss)
        wait_review_ready(win.review_page, app=app)
        orig_stg_b_miss = Path(rec_b_miss["staging_file_path"])
        orig_b_miss_filename = orig_stg_b_miss.name

        win.review_page.drawing_no_edit.setText("")
        win.review_page.drawing_title_edit.setText("人工校对缺号端板")
        win.review_page.material_edit.setText("6063-T5")
        win.review_page.comment_edit.setText("按技术要求修改材质")
        # 异步化后 confirm_and_save 仅表示后台草稿保存任务已启动(True)；
        # 空图号入库闸门在 completed -> submit_review 回调链中拦截，需等待 guidance 落地。
        assert win.review_page.confirm_and_save() is True
        assert pump_until(
            lambda: "图号不能为空" in win.review_page.guidance_banner.text(),
            timeout=15.0, app=app,
        )
        assert win.review_page._current_drawing_id == int(rec_b_miss["id"])
        assert win.review_page.guidance_banner.isVisible() is True
        assert "图号不能为空" in win.review_page.guidance_banner.text()
        assert win.review_page.drawing_title_edit.text() == "人工校对缺号端板"
        assert win.review_page.material_edit.text() == "6063-T5"
        assert orig_stg_b_miss.is_file()
        assert len(_all_files(ctx.official_library_dir)) == 0

        # 2a 的草稿保存已把人工字段写入 DB 并递增 version，但业务面板 state 仍是旧快照。
        # 直接改图号保存触发 drawing_rename 的版本校验「图纸已变化」。刷新重建 state 后再改号。
        win.review_page.refresh(preferred_drawing_id=int(rec_b_miss["id"]))
        assert wait_review_ready(win.review_page, app=app)

        # 2b. 补齐图号后点击「确认并保存」：校验移动 PendingReview -> OfficialLibrary，按最终确认图号命名，保留材质出处，自动跳下一张
        win.review_page.drawing_no_edit.setText("GX-V11-B01-FIX")
        assert win.review_page.confirm_and_save() is True
        # 草稿保存走后台线程：先等它落地（busy 结束）再断言入库结果。
        # 否则保存在线程里失败/未返回时，这里只会得到一个没有信息的 20s 超时。
        assert pump_until(lambda: not win.review_page.business_panel.busy, timeout=20.0, app=app), (
            "草稿保存未在 20s 内结束：notice="
            f"{win.review_page.business_panel.notice.text()!r} "
            f"guidance={win.review_page.guidance_banner.text()!r}"
        )
        # 异步链路：草稿保存 worker -> completed -> submit_review -> approve -> refresh(跳转)。
        # DB approved 先于 UI 跳转落地，需一并等待 _current_drawing_id 变化。
        approved = pump_until(
            lambda: ctx.db.get_drawing(int(rec_b_miss['id']))['admission_status'] == ADMISSION_STATUS_APPROVED
                    and win.review_page._current_drawing_id not in (int(rec_b_miss['id']), None),
            timeout=20.0, app=app,
        )
        if not approved:
            now = ctx.db.get_drawing(int(rec_b_miss['id']))
            pytest.fail(
                f"补齐图号后未完成入库：status={now['admission_status']!r} "
                f"db_version={now['version']} cur_id={win.review_page._current_drawing_id} "
                f"notice={win.review_page.business_panel.notice.text()!r} "
                f"guidance={win.review_page.guidance_banner.text()!r}"
            )

        # 已自动离开 rec_b_miss 并跳入其余待审核图纸
        assert win.review_page._current_drawing_id != int(rec_b_miss["id"])
        assert int(rec_b_miss["id"]) not in [int(x["id"]) for x in win.review_page._drawings_cache]

        rec_b_miss_after = ctx.db.get_drawing(int(rec_b_miss["id"]))
        assert rec_b_miss_after["admission_status"] == ADMISSION_STATUS_APPROVED
        assert rec_b_miss_after["review_status"] == "confirmed"
        assert rec_b_miss_after["drawing_no"] == "GX-V11-B01-FIX"
        assert rec_b_miss_after["drawing_title"] == "人工校对缺号端板"
        off_p_b_miss = Path(rec_b_miss_after["official_file_path"])
        assert off_p_b_miss.is_file()
        assert off_p_b_miss.resolve().is_relative_to(ctx.official_library_dir)
        # 新入库按人工最终确认图号命名，不携带暂存单元 ID
        assert off_p_b_miss.name == "GX-V11-B01-FIX.dxf"
        # 原暂存区该子图已移走
        assert not orig_stg_b_miss.exists()
        # 保留原始识别材质与出处
        meta_b = json.loads(rec_b_miss_after["metadata_json"])
        assert meta_b["manual_confirmed_material"] == "6063-T5"
        assert meta_b["recognition_evidence"]["extracted_material"] == "6063-T6"
        assert len(meta_b["material_observations"]) >= 2

        # 2c. 选中疑似作废 rec_c_void：通过处置下拉选择「已作废」并点「确认并保存」，验证不出库、留暂存、出待审且自动跳下一张
        row_c = next(
            i for i, it in enumerate(win.review_page._drawings_cache)
            if int(it["id"]) == int(rec_c_void["id"])
        )
        win.review_page.drawings_table.selectRow(row_c)
        wait_review_ready(win.review_page, app=app)
        stg_c_path = Path(rec_c_void["staging_file_path"])
        void_combo_idx = win.review_page.void_status_combo.findData(VOID_STATUS_CONFIRMED)
        assert void_combo_idx >= 0
        win.review_page.void_status_combo.setCurrentIndex(void_combo_idx)
        win.review_page.comment_edit.setText("人工确认斜线作废废止")
        # 作废走专用入口 confirm_void()，会弹 confirm_action 二次确认；同步落库后自动跳转。
        from apps.desktop.views import workflow_actions
        monkeypatch.setattr(workflow_actions, "confirm_action", lambda *a, **k: True)
        assert win.review_page.confirm_void() is True
        app.processEvents()

        # 验收 6~9：作废不入正式库、自动退出默认待审核列表、保留暂存文件与作废依据、自动跳下一张
        assert int(rec_c_void["id"]) not in [int(x["id"]) for x in win.review_page._drawings_cache]
        assert win.review_page._current_drawing_id in {int(rec_a["id"]), int(rec_b_ok["id"])}
        rec_c_after = ctx.db.get_drawing(int(rec_c_void["id"]))
        assert rec_c_after["admission_status"] == ADMISSION_STATUS_VOID
        assert rec_c_after["void_status"] == VOID_STATUS_CONFIRMED
        assert rec_c_after["review_status"] == "void"
        assert rec_c_after["official_file_path"] == ""
        assert stg_c_path.is_file()
        assert stg_c_path.resolve().is_relative_to(ctx.pending_review_dir)
        assert not any(stg_c_path.name == p.name for p in _all_files(ctx.official_library_dir))
        v_ev_c = json.loads(rec_c_after["void_evidence_json"])
        assert "贯穿斜线" in " ".join(v_ev_c.get("reasons") or [])
        assert v_ev_c.get("confirm_comment") == "人工确认斜线作废废止"

        # 2d. 连续完成剩余两张有效图纸 (rec_a, rec_b_ok) 正式入库
        # 每次跳转后新图纸异步加载字段，必须先等 ready 再确认，否则 confirm_and_save 守卫拦截。
        remaining_ids = [int(rec_a["id"]), int(rec_b_ok["id"])]
        for _ in remaining_ids:
            assert wait_review_ready(win.review_page, app=app)
            cur_id = win.review_page._current_drawing_id
            assert cur_id in remaining_ids
            assert win.review_page.confirm_and_save() is True
            # 入库顺序由 UI 自动跳转决定，等待当前这张落库即可
            assert pump_until(
                lambda expected=cur_id: ctx.db.get_drawing(expected)['admission_status'] == ADMISSION_STATUS_APPROVED,
                timeout=20.0, app=app,
            )
        assert win.review_page.drawings_table.rowCount() == 0
        assert "全部处理完成" in win.review_page.guidance_banner.text()

        # 验收 4 & 5 & 8：OfficialLibrary 仅含 3 份通过文件，PendingReview 仅保留 1 份已作废文件
        assert len(_all_files(ctx.official_library_dir)) == 3
        assert _all_files(ctx.pending_review_dir / run_id) == [stg_c_path]

        # 验收 10：正常 QueryPage 显示 3 条正式入库 library 记录（入库会同步进历史总账，
        # 故另有 3 条同图号 ledger 记录）；作废图纸仅可在独立作废记录视图查看。
        win.navigate_to("query")
        assert pump_until(
            lambda: not win.query_page._query_pending and win.query_page.result_table.rowCount() > 0,
            timeout=15.0, app=app,
        )
        lib_entries = [e for e in win.query_page._query_entries if e.get('entry_type') == 'library']
        assert len(lib_entries) == 3
        q_nos = {e['drawing_no'] for e in lib_entries}
        assert q_nos == {"GX-V11-A01", "GX-V11-B01-FIX", "GX-V11-B02"}
        assert "作废记录 (1)" in win.query_page.void_records_btn.text()
        v_dlg = win.query_page.build_void_records_dialog()
        assert v_dlg.tbl.rowCount() == 1
        assert v_dlg.tbl.item(0, 1).text() == "GX-V11-C03"       # 列1=图号（列0=勾选框）
        assert "贯穿斜线" in v_dlg.tbl.item(0, 4).text()          # 列4=作废原因
        v_dlg.close()

        # 3. 损坏失败样本 D：进入 failed/review_blocked，严禁通过审核入库、不触发跳转、文件不进 OfficialLibrary
        win.navigate_to("import")
        rep_fail = win.import_page.run_split_files_blocking([src_d])
        app.processEvents()
        assert rep_fail is not None
        assert rep_fail.status == "failed"
        fail_rows = ctx.db.list_drawings_by_run(rep_fail.task_id)
        assert len(fail_rows) == 1
        rec_fail = fail_rows[0]
        assert rec_fail["review_status"] == "review_blocked"
        assert rec_fail["admission_status"] == ADMISSION_STATUS_FAILED
        assert rec_fail["official_file_path"] == ""
        assert len(_all_files(ctx.official_library_dir)) == 3  # 正式目录数量严格不变

        win.navigate_to("review")
        win.review_page.set_batch_scope(
            rep_fail.task_id, target_drawing_id=int(rec_fail["id"]), status_filter="pending_queue"
        )
        # 等待异步选图完成，否则随后到达的选图结果会覆盖人工输入（红灯弹窗已改为非阻塞应答）
        assert wait_review_ready(win.review_page, app=app)
        # 损坏件误保存：显式保持红灯冲突门禁，操作员在「入库前核对清单」选择取消，
        # confirm_and_save 直接返回 False 并保留输入，不触发草稿保存与异步刷新。
        auto_confirm['answer'] = QMessageBox.StandardButton.No
        verification['answer'] = False
        verification['calls'].clear()
        monkeypatch.setattr(win.review_page.rule_card, 'has_errors', lambda: True)
        win.review_page.drawing_no_edit.setText("GX-FAIL-SHOULD-NOT-SAVE")
        win.review_page.comment_edit.setText("尝试误保存损坏件")
        assert win.review_page.confirm_and_save() is False
        app.processEvents()
        # 红灯必须先经核对清单拦截，不能静默放行
        assert verification['calls'], "红灯入库未弹出核对清单，门禁被绕过"
        gated = verification['calls'][-1]['checks']
        assert any('工程规则冲突' == str(item.get('label')) for item in gated)
        assert win.review_page._current_drawing_id == int(rec_fail["id"])
        assert win.review_page.drawing_no_edit.text() == "GX-FAIL-SHOULD-NOT-SAVE"
        assert win.review_page.comment_edit.text() == "尝试误保存损坏件"
        assert win.review_page.guidance_banner.isVisible() is True
        assert ctx.db.get_drawing(int(rec_fail["id"]))["admission_status"] == ADMISSION_STATUS_FAILED

        # 再次校验全部原始输入文件自始至终只读未变
        for p, h in src_hashes_before.items():
            assert sha256_file(p) == h
    finally:
        win.close()
        app.processEvents()

    if formal_db_sha_before:
        assert sha256_file(formal_db) == formal_db_sha_before


def test_v11_atomic_rollback_and_no_duplicate_official_records(
    isolated_workspace: Path, tmp_path: Path
) -> None:
    """验证正式入库原子事务性：DB 异常触发磁盘回滚、防重复正式入库、已入库确认作废撤回暂存区。"""
    from core.database import DatabaseManager

    db = DatabaseManager(isolated_workspace / "database" / "atomic_test.db")
    db.initialize()
    lib_id = db.create_library("ATOMIC-LIB", "原子入库测试库", str(isolated_workspace / "sandbox"))
    seed_ledger_import(db, lib_id, isolated_workspace / "sandbox")

    pending_dir = isolated_workspace / "sandbox" / "PendingReview"
    official_dir = isolated_workspace / "sandbox" / "OfficialLibrary"
    batch_pending = pending_dir / "batch_atomic"
    batch_pending.mkdir(parents=True, exist_ok=True)

    src_master = tmp_path / "atomic_master.dxf"
    _make_dxf(src_master, frames=[{"drawing_no": "GX-ATOM-101", "title": "原子校验图"}])
    staged_file = batch_pending / "split_unit_01.dxf"
    _make_dxf(staged_file, frames=[{"drawing_no": "GX-ATOM-101", "title": "原子校验图"}])

    did = db.add_drawing_record(
        library_id=lib_id,
        agent_run_id="batch_atomic",
        unit_id="u_atomic_1",
        source_file_path=str(src_master),
        source_sha256=sha256_file(src_master),
        source_name="test",
        file_format="dxf",
        layout_or_page="ModelFrame#1",
        drawing_no="GX-ATOM-101",
        drawing_title="原子校验图",
        derived_file_path=str(staged_file),
        derived_sha256=sha256_file(staged_file),
        staging_file_path=str(staged_file),
        review_status="auto_confirmed",
        void_status=VOID_STATUS_VALID,
        admission_status="pending_review",
    )

    # 1. 模拟文件移动后 DB 提交异常：必须触发磁盘逆向回滚，PendingReview 恢复且 DB 仍未入库
    with pytest.raises(Exception, match="simulated db commit failure"):
        db.approve_drawing_admission(
            did,
            new_drawing_no="GX-ATOM-101",
            official_library_dir=official_dir,
            pending_review_dir=pending_dir,
            simulate_db_error_after_move=True,
        )

    assert staged_file.is_file()
    assert not (official_dir / "GX-ATOM-101.dxf").exists()
    rec_after_fail = db.get_drawing(did)
    assert rec_after_fail["admission_status"] == "pending_review"
    assert rec_after_fail["official_file_path"] == ""

    # 2. 正常提交入库：文件从 PendingReview 移入 OfficialLibrary，按最终确认图号命名
    res = db.approve_drawing_admission(
        did,
        new_drawing_no="GX-ATOM-101",
        official_library_dir=official_dir,
        pending_review_dir=pending_dir,
    )
    expected_official = (official_dir / "GX-ATOM-101.dxf").resolve()
    assert Path(res["official_file_path"]).resolve() == expected_official
    assert expected_official.is_file()
    assert not staged_file.exists()
    rec_ok = db.get_drawing(did)
    assert rec_ok["admission_status"] == ADMISSION_STATUS_APPROVED
    assert rec_ok["review_status"] == "confirmed"

    # 3. 重复审校同一记录幂等更新不产生重复；同一拆分单元另行入库严格拦截
    res_again = db.approve_drawing_admission(
        did,
        new_drawing_no="GX-ATOM-101",
        official_library_dir=official_dir,
        pending_review_dir=pending_dir,
        drawing_title="原子校验图-修订",
    )
    assert Path(res_again["official_file_path"]).resolve() == expected_official
    assert len(db.list_official_drawings(lib_id)) == 1

    staged_dup = batch_pending / "split_unit_01_dup.dxf"
    _make_dxf(staged_dup, frames=[{"drawing_no": "GX-ATOM-101", "title": "重复单元"}])
    did_dup = db.add_drawing_record(
        library_id=lib_id,
        agent_run_id="batch_atomic_dup",
        unit_id="u_atomic_1",
        source_file_path=str(src_master),
        source_sha256=sha256_file(src_master),
        source_name="test",
        file_format="dxf",
        layout_or_page="ModelFrame#1",
        drawing_no="GX-ATOM-101",
        drawing_title="重复单元",
        derived_file_path=str(staged_dup),
        derived_sha256=sha256_file(staged_dup),
        staging_file_path=str(staged_dup),
        review_status="auto_confirmed",
        void_status=VOID_STATUS_VALID,
        admission_status="pending_review",
    )
    with pytest.raises(ValueError, match="已存在正式入库记录"):
        db.approve_drawing_admission(
            did_dup,
            new_drawing_no="GX-ATOM-101",
            official_library_dir=official_dir,
            pending_review_dir=pending_dir,
        )
    assert len(db.list_official_drawings(lib_id)) == 1

    # 3b. 安全护栏：严禁把原始总图本身当成拆分件移入 OfficialLibrary
    did_orig = db.add_drawing_record(
        library_id=lib_id,
        agent_run_id="batch_orig_guard",
        unit_id="u_orig_guard",
        source_file_path=str(src_master),
        source_sha256=sha256_file(src_master),
        source_name="test",
        file_format="dxf",
        layout_or_page="Model",
        drawing_no="GX-ATOM-ORIG",
        derived_file_path=str(src_master),
        derived_sha256=sha256_file(src_master),
        staging_file_path="",
        review_status="pending_review",
    )
    with pytest.raises(PermissionError, match="原始工程总图"):
        db.approve_drawing_admission(
            did_orig,
            new_drawing_no="GX-ATOM-ORIG",
            official_library_dir=official_dir,
            pending_review_dir=pending_dir,
        )
    assert src_master.is_file()

    # 4. 已正式入库图纸后续若确认作废：自动从 OfficialLibrary 撤回 PendingReview，清空 official_file_path
    db.confirm_drawing_void(
        did,
        comment="后续核发现为作废旧图",
        pending_review_dir=pending_dir,
        official_library_dir=official_dir,
    )
    rec_void = db.get_drawing(did)
    assert rec_void["admission_status"] == ADMISSION_STATUS_VOID
    assert rec_void["void_status"] == VOID_STATUS_CONFIRMED
    assert rec_void["official_file_path"] == ""
    assert not expected_official.exists()
    assert Path(rec_void["staging_file_path"]).is_file()
    assert Path(rec_void["staging_file_path"]).resolve().is_relative_to(pending_dir)
    assert len(db.list_official_drawings(lib_id)) == 0
