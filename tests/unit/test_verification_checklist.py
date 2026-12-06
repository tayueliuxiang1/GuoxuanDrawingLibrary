"""入库前统一核对清单测试。"""
from apps.desktop.views import workflow_actions


def test_confirm_verification_groups_all_checks(monkeypatch):
    seen = {}

    def fake_list(parent, title, summary, details, *, execute_text=None, details_label=None):
        seen.update(title=title, summary=summary, details=details,
                    execute_text=execute_text, details_label=details_label)
        return True

    monkeypatch.setattr(workflow_actions, "_show_action_list", fake_list)
    ok = workflow_actions.confirm_verification(
        None, "入库前核对清单", "图号：GX-01",
        [
            {"label": "工程规则冲突", "severity": "阻断需确认", "detail": "材质不一致"},
            {"label": "总账重号归属", "severity": "需人工核对", "detail": "同图号 2 行"},
        ],
    )
    assert ok
    assert "[阻断需确认] 工程规则冲突" in seen["details"]
    assert "[需人工核对] 总账重号归属" in seen["details"]
    assert "材质不一致" in seen["details"]
    assert "同图号 2 行" in seen["details"]
