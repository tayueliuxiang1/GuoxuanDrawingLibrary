from types import SimpleNamespace

from core.config import AutoCADConfig, Settings
from core import runtime_capabilities
from modules import env_probe
from apps.desktop.views import workflow_actions


def test_installer_probe_labels_detected_nonstandard_cad_without_baseline(tmp_path, monkeypatch):
    cad_dir = tmp_path / "AutoCAD 2025"
    cad_dir.mkdir()
    for name in ("acad.exe", "accoreconsole.exe"):
        (cad_dir / name).touch()
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "empty"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "empty"))
    monkeypatch.setattr(runtime_capabilities, "_registry_console_candidates",
                        lambda: [cad_dir / "accoreconsole.exe"])
    monkeypatch.setattr(env_probe, "_check_com_progid", lambda _: "excel-clsid")
    sources = {}
    config = runtime_capabilities.discover_autocad(AutoCADConfig(), source_out=sources)
    summary, details = "\n".join(env_probe.installer_probe_lines(Settings(autocad=config), sources)).split(
        "\nPROBE_DETAILS\n", 1
    )
    assert "AutoCAD 2025" in summary
    assert "尚未验证" in summary
    assert "2027" not in summary + details
    assert str(cad_dir) not in summary
    assert str(cad_dir) in details
    assert "根据 Windows 注册表定位" in details


def test_admission_single_group_summarizes_pair_without_default_filename_list(monkeypatch):
    result = {
        "groups": [{"drawing_no": "AP-DJ2413-01", "files": ["ap-dj2413-01.dwg", "ap-dj2413-01会签.pdf"]}],
        "ready": [1, 2], "blocked": [], "checks": ["提交时再次检查"],
    }
    monkeypatch.setattr(workflow_actions, "admission_check", lambda *a, **k: result)
    received = SimpleNamespace()

    def confirm(_parent, title, summary, details, action, *, details_label):
        received.summary = summary
        assert "ap-dj2413-01.dwg" in details
        assert details_label == "查看明细"
        return True

    monkeypatch.setattr(workflow_actions, "confirm_action", confirm)
    assert workflow_actions.confirm_admission(None, None, [1, 2]) is result
    assert "DWG + 会签 PDF · 共 2 份文件" in received.summary
    assert ".dwg" not in received.summary


def test_admission_large_batch_caps_blocked_preview_and_preserves_ready_ids(monkeypatch):
    result = {
        "groups": [{"drawing_no": f"DJ{i}", "files": [f"dj{i}.dwg"]} for i in range(20)],
        "ready": list(range(20)), "blocked": [f"错误项目{i}" for i in range(5)],
        "checks": [],
    }
    monkeypatch.setattr(workflow_actions, "admission_check", lambda *a, **k: result)

    def confirm(_parent, title, summary, details, action, **kwargs):
        assert "25 组图纸" in summary
        assert "错误项目2" in summary and "错误项目3" not in summary
        assert "错误项目4" in details
        assert "dj19.dwg" in details
        assert action == "确认入库 20 组"
        return True

    monkeypatch.setattr(workflow_actions, "confirm_action", confirm)
    assert workflow_actions.confirm_admission(None, None, result["ready"]) is result


def test_void_dialog_displays_specific_business_error(monkeypatch):
    from PySide6.QtWidgets import QApplication, QLabel, QLineEdit
    from apps.desktop.views.review_page import ReviewPage

    app = QApplication.instance() or QApplication([])
    messages = []
    events = []
    reason = "总账行已移动或编号不一致，请重新关联"

    def fail(*args, **kwargs):
        raise ValueError(reason)

    page = SimpleNamespace(
        _is_processing=False, _selection_loading=False,
        _current_drawing_id=1, _current_review_status="confirmed",
        _current_drawing_version=2, _current_group_versions={1: 2},
        _current_void_status="valid",
        void_status_combo=SimpleNamespace(currentData=lambda: "valid"),
        _set_review_actions_enabled=lambda *args, **kwargs: None,
        ctx=SimpleNamespace(
            db=SimpleNamespace(
                get_drawing_group=lambda _: [
                    {"id": drawing_id, "drawing_no": "AP-DJ2413-01", "admission_status": "approved"}
                    for drawing_id in (1, 2)
                ],
                confirm_drawing_void=fail,
            ),
            pending_review_dir=None, official_library_dir=None, safety_guard=None,
            emit_event=lambda event, message, **kwargs: events.append((event, kwargs)),
        ),
        _drawings_cache=[], drawings_table=SimpleNamespace(currentRow=lambda: 0),
        status_banner=QLabel(), comment_edit=QLineEdit("保留备注"),
        _show_guidance=lambda text, level: messages.append(text),
    )
    monkeypatch.setattr(workflow_actions, "confirm_action", lambda *a, **k: True)
    assert ReviewPage.confirm_void(page) is False
    assert reason in messages[0] and reason in page.status_banner.text()
    assert page.comment_edit.text() == "保留备注"
    assert len(events) == 1
    event, entry = events[0]
    assert event == "VOID_FAILED" and entry["level"] == "ERROR"
    assert entry["extra"]["member_ids"] == [1, 2]
    assert entry["extra"]["error_type"] == "ValueError"
    assert entry["extra"]["error_message"] == reason
    assert reason in entry["extra"]["traceback"]
