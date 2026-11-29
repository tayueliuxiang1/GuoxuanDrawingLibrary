import json
from pathlib import Path

from PySide6.QtCore import QRect, QTimer
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QPushButton

from modules.section_dimensions import analyze_section
from tests.conftest import pump_until, wait_review_ready
from tests.unit.test_section_dimensions import rectangle_fixture


def _dialog_controller(button, inspect, errors):
    def react():
        dialog = QApplication.activeModalWidget()
        if dialog is None or dialog.windowTitle() != "截面宽高候选":
            QTimer.singleShot(20, react)
            return
        try:
            inspect(dialog)
            next(ctrl for ctrl in dialog.findChildren(QPushButton) if ctrl.text() == button).click()
        except Exception as exc:
            errors.append(exc)
            dialog.reject()
    return react


def test_multi_subject_dialog_requires_choice_and_preserves_existing_value(tmp_path):
    from apps.desktop.views.section_ocr_dialog import review_candidates

    app = QApplication.instance() or QApplication([])
    image, engine = rectangle_fixture(two=True)
    path = tmp_path / "section.png"
    image.save(path)
    analysis = analyze_section(image, engine, {"region_id":"region"}, image_sha256="sha")
    errors = []

    def inspect(dialog):
        subject, width, height = dialog.findChildren(QComboBox)
        boxes = dialog.findChildren(QCheckBox)
        assert subject.currentData() is None
        assert all(not field.isChecked() for field in boxes)
        subject.setCurrentIndex(2)
        assert width.currentText() == "175" and height.currentText() == "95"
        assert not boxes[0].isChecked() and boxes[1].isChecked()
        for combo in (width,height):
            for i in range(1,combo.count()):
                candidate = combo.itemData(i)
                assert candidate["subject_id"] in (None,subject.currentData()["subject_id"])

    QTimer.singleShot(50,_dialog_controller("确认并回填",inspect,errors))
    values,retry=review_candidates(None,path.read_bytes(),analysis,{"width_mm":"500","height_mm":""})
    assert not errors
    assert values == {"height_mm":"95.0"} and not retry


def test_review_worker_uses_crop_to_suggest_and_explicitly_fill_draft(isolated_workspace, tmp_path, monkeypatch):
    from apps.desktop.main import create_application
    from apps.desktop.views import section_ocr_dialog
    from core.hashing import sha256_file
    from modules import ocr_engine
    from modules.ledger_admission import HEADERS

    image,engine=rectangle_fixture()
    path=tmp_path/"preview.png"
    image.save(path)
    digest=sha256_file(path)
    monkeypatch.setattr(ocr_engine,"get_shared_ocr_engine",lambda:engine)
    app,win,ctx=create_application(project_root=isolated_workspace, db_path=isolated_workspace / "database" / "test_runtime.db",skip_first_run_dialog=True)
    page=win.review_page
    errors=[]
    original=section_ocr_dialog.review_candidates
    confirmed={}

    def open_dialog(parent,png,analysis,existing):
        assert analysis["pairs"] and analysis["region_id"]==page._section_ocr_key().region_id
        def inspect(dialog):
            subject,width,height=dialog.findChildren(QComboBox)
            assert subject.currentData() and (width.currentText(),height.currentText())==("220","160.5")
            assert not parent._section_fields["width_mm"].text()
            assert not parent._section_fields["height_mm"].text()
        QTimer.singleShot(30,_dialog_controller("确认并回填",inspect,errors))
        result=original(parent,png,analysis,existing)
        confirmed.update(analysis.get("confirmed_pair") or {})
        return result

    monkeypatch.setattr(section_ocr_dialog,"review_candidates",open_dialog)
    try:
        did=ctx.db.add_drawing_record(
            library_id=ctx.active_library_id,source_name=path.name,source_file_path=str(path),
            source_sha256=digest,derived_file_path=str(path),derived_sha256=digest,file_format="pdf",
            layout_or_page="Page 1",drawing_no="PAIR-01",unit_id="pair-01",section_image_path=str(path),
            review_status="pending_review",metadata_json=json.dumps({"recognition_evidence":{"preview_sha256":digest}}))
        page.refresh(preferred_drawing_id=did)
        assert wait_review_ready(page,app=app)
        page._on_crop_rect_selected(QRect(0,0,*image.size))
        verified=ctx.db.get_drawing(did)
        assert Path(verified["section_image_path"]).is_file()
        assert page._section_ocr_key() and page.section_ocr_btn.isEnabled()
        page._start_section_ocr()
        assert pump_until(lambda: page._section_fields["height_mm"].text()=="160.5",timeout=8,app=app)
        assert not errors and confirmed["manual_confirmed"]
        assert page._section_fields["width_mm"].text()=="220.0"
        assert ctx.db.get_drawing(did)["metadata_json"]==verified["metadata_json"]
        assert page.save_information()
        assert pump_until(lambda: "ledger_draft_fields" in ctx.db.get_drawing(did)["metadata_json"],app=app)
        stored=json.loads(ctx.db.get_drawing(did)["metadata_json"])["ledger_draft_fields"]
        assert stored[next(name for name in HEADERS if name.startswith("总宽"))]==220
        assert stored[next(name for name in HEADERS if name.startswith("总高"))]==160.5
        assert ctx.db.get_drawing(did)["admission_status"]=="pending_review"
    finally:
        win.close()

