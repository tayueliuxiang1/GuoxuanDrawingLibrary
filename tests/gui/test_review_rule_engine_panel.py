"""审核工作台离线工程规则引擎卡片与防呆门禁测试 (test_review_rule_engine_panel.py)

验证范围：
1. evaluate_review_item 纯函数轻量校验：
   - 材质冲突 (MAT-001) -> error
   - 热处理状态差异 (MAT-002) -> warning
   - 材质缺失 (MAT-003) -> warning
   - 材质规范化一致 (MAT-000) -> ok
   - 目标总账作废 (VER-001) -> error
   - 图纸已作废 (VOID-001) -> warning
   - 镜像对称件 (ID-002) -> warning
   - 中度重叠图框存疑 (FRAME-001) -> warning
2. RuleValidationCard 视觉形态：
   - 红灯形态 (error): 浅红底+红竖条, 标题含 ⛔, 对照展示差异
   - 黄灯形态 (warning): 浅琥珀底+琥珀竖条, 标题含 ⚠, 提示待核对事项
   - 绿灯形态 (ok): 浅绿底+绿竖条, 单行紧凑 ✔
3. 入库防呆门禁：
   - 存在红灯冲突时，confirm_and_save 触发二次拦截；用户取消时阻止入库
   - 绿灯或黄灯时，不触发红灯拦截
4. 输入框实时联动：
   - 修改材质从冲突值改为一致值，红灯实时转为绿灯
"""

from __future__ import annotations

import os
from pathlib import Path
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from apps.desktop.main import create_application
from apps.desktop.views.business_panel import RuleValidationCard
from core.rules import evaluate_review_item


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture
def test_ctx(tmp_path):
    """构建用于 GUI 测试的隔离 AppContext 与 MainWindow"""
    os.environ["GUOXUAN_DESKTOP_AUTOLOAD"] = "0"
    app, window, ctx = create_application(project_root=tmp_path / "app_root", db_path=(tmp_path / 'app_root') / "database" / "test_runtime.db", skip_first_run_dialog=True)
    window.show()
    yield window
    window.close()


class TestEvaluateReviewItemFunction:
    """任务 2：轻量纯函数 evaluate_review_item 定向测试"""

    def test_material_conflict_error(self):
        """材质牌号冲突 (6063-T6 vs 6005-T5) -> error"""
        dwg = {"drawing_no": "TEST-001", "material": "6063-T6"}
        led = {"drawing_no": "TEST-001", "material": "6005-T5"}
        res = evaluate_review_item(dwg, led)
        assert len(res) >= 1
        assert res[0]["level"] == "error"
        assert res[0]["rule_name"] == "材质冲突"
        assert "6063-T6" in res[0]["summary"]
        assert "6005-T5" in res[0]["summary"]

    def test_material_temper_warning(self):
        """同牌号热处理状态差异 (6063-T5 vs 6063-T6) -> warning"""
        dwg = {"drawing_no": "TEST-001", "material": "6063-T5"}
        led = {"drawing_no": "TEST-001", "material": "6063-T6"}
        res = evaluate_review_item(dwg, led)
        assert len(res) == 1
        assert res[0]["level"] == "warning"
        assert res[0]["rule_name"] == "热处理状态差异"

    def test_material_missing_warning(self):
        """图纸材质未提取 -> warning"""
        dwg = {"drawing_no": "TEST-001", "material": ""}
        led = {"drawing_no": "TEST-001", "material": "6063-T6"}
        res = evaluate_review_item(dwg, led)
        assert any(r["level"] == "warning" and "图纸未提取出材质" in r["summary"] for r in res)

    def test_material_exact_match_ok(self):
        """材质清洗规范化后一致 -> ok 绿灯单行"""
        dwg = {"drawing_no": "TEST-001", "material": " 6063 - t6 "}
        led = {"drawing_no": "TEST-001", "material": "6063 T6"}
        res = evaluate_review_item(dwg, led)
        assert len(res) == 1
        assert res[0]["level"] == "ok"
        assert res[0]["rule_name"] == "规则校验通过"
        assert "规则校验通过" in res[0]["summary"]

    def test_ledger_void_error(self):
        """目标总账记录已作废 -> error"""
        dwg = {"drawing_no": "TEST-001", "material": "6063-T6"}
        led = {"drawing_no": "TEST-001", "material": "6063-T6", "status": "void"}
        res = evaluate_review_item(dwg, led)
        assert any(r["level"] == "error" and r["rule_name"] == "版本冲突" and "目标记录已作废" in r["summary"] for r in res)

    def test_mirror_part_warning(self):
        """镜像对称件 (-L) -> warning"""
        dwg = {"drawing_no": "TEST-001-L", "material": "6063-T6"}
        led = {"drawing_no": "TEST-001-L", "material": "6063-T6"}
        res = evaluate_review_item(dwg, led)
        assert any(r["level"] == "warning" and r["rule_name"] == "镜像对称件" for r in res)

    def test_uncertain_boundary_warning(self):
        """重叠图框标志 -> warning"""
        dwg = {"drawing_no": "TEST-001", "material": "6063-T6", "anomaly_flags": ["uncertain_split_boundary"]}
        led = {"drawing_no": "TEST-001", "material": "6063-T6"}
        res = evaluate_review_item(dwg, led)
        assert any(r["level"] == "warning" and r["rule_name"] == "图框边界存疑" for r in res)


class TestRuleValidationCardVisualStates:
    """任务 3：RuleValidationCard 控件视觉与三色状态"""

    def test_card_green_light(self, qapp):
        """绿灯无冲突：紧凑单行展示，隐藏详情容器"""
        card = RuleValidationCard()
        card.show()
        results = [{"level": "ok", "rule_name": "规则校验通过", "summary": "规则校验通过 · 无材质/版本冲突"}]
        card.set_results(results)

        assert card.current_status == "ok"
        assert not card.has_errors()
        assert "规则校验通过" in card.header_lbl.text()
        assert card.items_container.isHidden() is True
        card.close()

    def test_card_amber_light(self, qapp):
        """黄灯提示：浅琥珀底、展开列表"""
        card = RuleValidationCard()
        card.show()
        results = [
            {"level": "warning", "rule_name": "图纸材质缺失", "summary": "图纸未提取出材质，总账登记为 [6063-T6]"},
            {"level": "warning", "rule_name": "图框边界存疑", "summary": "存在中度重叠图框"},
        ]
        card.set_results(results)

        assert card.current_status == "warning"
        assert not card.has_errors()
        assert "待核对事项" in card.header_lbl.text()
        assert card.items_container.isHidden() is False
        assert card.items_layout.count() == 2
        card.close()

    def test_card_red_light(self, qapp):
        """红灯严重冲突：浅红底、标题醒目、对照展示差异"""
        card = RuleValidationCard()
        card.show()
        results = [
            {"level": "error", "rule_name": "材质冲突", "summary": "材质冲突：图纸 [6063-T6] ≠ 总账 [6005-T5]"},
            {"level": "warning", "rule_name": "图框边界存疑", "summary": "存在中度重叠图框"},
        ]
        card.set_results(results)

        assert card.current_status == "error"
        assert card.has_errors() is True
        assert len(card.get_errors()) == 1
        assert "严重规则冲突" in card.header_lbl.text()
        assert card.items_container.isHidden() is False
        card.close()


class TestReviewPageRuleIntegrationAndGate:
    """任务 3：审核工作台右侧栏规则卡片接入与入库防呆门禁"""

    def test_rule_card_present_in_review_page(self, test_ctx):
        """验证 ReviewPage 与 BusinessFieldsPanel 均挂载了 rule_card"""
        review_page = test_ctx.review_page
        business_panel = review_page.business_panel
        assert hasattr(review_page, "rule_card")
        assert hasattr(business_panel, "rule_card")
        assert review_page.rule_card is business_panel.rule_card
        assert isinstance(review_page.rule_card, RuleValidationCard)

    def test_admission_gate_intercepts_red_light(self, test_ctx, monkeypatch):
        """红灯冲突拦截：当存在 error 时，confirm_and_save 弹出确认提示，用户点 No 时拦截入库"""
        from apps.desktop.views.business_panel import BusinessFieldsPanel
        review_page = test_ctx.review_page
        # 模拟通过前置面板与图纸状态检查
        monkeypatch.setattr(BusinessFieldsPanel, "ready", property(lambda self: True))
        monkeypatch.setattr(review_page, "_selection_loading", False)
        monkeypatch.setattr(review_page, "_is_processing", False)
        monkeypatch.setattr(review_page.void_status_combo, "currentData", lambda: "valid")

        # 模拟设定当前规则卡片为材质冲突红灯状态
        err_res = [{"level": "error", "rule_name": "材质冲突", "summary": "材质冲突：图纸 [6063-T6] ≠ 总账 [6005-T5]"}]
        review_page.rule_card.set_results(err_res)
        assert review_page.rule_card.has_errors() is True

        # Mock 用户在弹出弹窗时点击 No (拒绝强行入库)
        called = {"box_shown": False}
        def mock_verification(*args, **kwargs):
            called["box_shown"] = True
            return False

        monkeypatch.setattr(
            "apps.desktop.views.workflow_actions.confirm_verification", mock_verification
        )

        # 触发确认入库
        ret = review_page.confirm_and_save()

        # 验证门禁生效：弹出了二次确认，且返回 False 阻断了入库
        assert called["box_shown"] is True
        assert ret is False

    def test_admission_gate_allows_when_user_confirms_override(self, test_ctx, monkeypatch):
        """红灯冲突拦截：若用户明确点 Yes 确认强行入库，门禁放行至后续流程"""
        from apps.desktop.views.business_panel import BusinessFieldsPanel
        review_page = test_ctx.review_page
        # 模拟通过前置面板与图纸状态检测
        monkeypatch.setattr(BusinessFieldsPanel, "ready", property(lambda self: True))
        monkeypatch.setattr(review_page, "_selection_loading", False)
        monkeypatch.setattr(review_page, "_is_processing", False)
        monkeypatch.setattr(review_page.void_status_combo, "currentData", lambda: "valid")

        err_res = [{"level": "error", "rule_name": "材质冲突", "summary": "材质冲突：图纸 [6063-T6] ≠ 总账 [6005-T5]"}]
        review_page.rule_card.set_results(err_res)

        called = {"box_shown": False}
        def mock_verification(*args, **kwargs):
            called["box_shown"] = True
            return True

        monkeypatch.setattr(
            "apps.desktop.views.workflow_actions.confirm_verification", mock_verification
        )

        save_called = {"called": False}
        monkeypatch.setattr(review_page, "save_information", lambda *a, **k: save_called.update({"called": True}) or True)

        ret = review_page.confirm_and_save()
        assert called["box_shown"] is True
        assert save_called["called"] is True
        assert ret is True

    def test_live_input_re_evaluates_from_red_to_green(self, test_ctx):
        """输入框实时联动：当用户修改材质从冲突改为一致时，卡片从红灯转为绿灯"""
        review_page = test_ctx.review_page
        bp = review_page.business_panel

        # 模拟当前总账状态为 6063-T6
        bp.state = {
            "drawing": {"drawing_no": "TEST-001", "material": "6005-T5"},
            "record": {"raw_drawing_no": "TEST-001", "material": "6063-T6"},
            "values": [1, "P", "TEST-001", "6063-T6", "", 0, 0, 0, "", "", "", "", "", "", ""],
        }

        # 初始评估：图纸 6005-T5 vs 总账 6063-T6 -> 红灯 error
        review_page.drawing_no_edit.setText("TEST-001")
        review_page.material_edit.setText("6005-T5")
        bp.re_evaluate()
        assert bp.rule_card.current_status == "error"

        # 用户手动把采用材质修改为 6063-T6
        review_page.material_edit.setText("6063-T6")
        bp.re_evaluate()

        # 验证卡片已实时响应并转为绿灯
        assert bp.rule_card.current_status == "ok"
        assert not bp.rule_card.has_errors()
        assert "规则校验通过" in bp.rule_card.header_lbl.text()
