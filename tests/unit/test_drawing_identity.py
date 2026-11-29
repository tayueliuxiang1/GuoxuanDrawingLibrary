"""多来源图号识别、反编造保护与 DeepSeek 冲突辅助记账单元测试。"""

from __future__ import annotations

import json

from core.ai import AIProvider, AIRequest, AIResponse, CostTracker, TokenUsage
from core.database import DatabaseManager
from modules.drawing_identity import (
    extract_candidates_from_text_items,
    normalize_drawing_no,
    resolve_drawing_identity,
)


class _StubConflictAI(AIProvider):
    """测试桩：模拟 AI 辅助裁决及费用统计，并可测试反编造拦截。"""

    provider_name = "stub_deepseek"

    def __init__(self, cost_tracker: CostTracker, reply_no: str) -> None:
        self.cost_tracker = cost_tracker
        self.reply_no = reply_no
        self.called = 0

    def validate_configuration(self):
        return {"provider": self.provider_name, "api_key_configured": True}

    def complete(self, request: AIRequest) -> AIResponse:
        self.called += 1
        cost = self.cost_tracker.estimate_cost("deepseek-chat", 320, 48)
        self.cost_tracker.record_usage(
            task_id=request.task_id,
            provider=self.provider_name,
            model="deepseek-chat",
            request_type="text",
            prompt_tokens=320,
            completion_tokens=48,
            estimated_cost_usd=cost,
            status="success",
        )
        return AIResponse(
            ok=True,
            provider=self.provider_name,
            model="deepseek-chat",
            content=json.dumps({"selected_no": self.reply_no, "reason": "依据标题栏主标签"}),
            usage=TokenUsage(320, 48, cost),
        )


def test_noise_filtering_and_ocr_space_repair() -> None:
    assert normalize_drawing_no(" gx－bat-2026-00 1 ") == "GX-BAT-2026-001"
    cands = extract_candidates_from_text_items(
        [
            {"text": "比例 1:10 材料 Q235B 图幅 A3 日期 2026-11-10", "in_title_block": True},
            {"text": "图号: GX-BAT-2026-001", "in_title_block": True},
        ],
        default_source_type="cad_text",
    )
    norms = [c.normalized_value for c in cands]
    assert norms == ["GX-BAT-2026-001"]


def test_conflict_calls_ai_records_cost_and_blocks_hallucination(test_db: DatabaseManager) -> None:
    tracker = CostTracker(test_db, monthly_budget_usd=10.0)
    cands = extract_candidates_from_text_items(
        [
            {"text": "GX-101-A", "source_type": "cad_attribute", "tag": "图号"},
            {"text": "图号: GX-102-B", "in_title_block": True},
        ],
        default_source_type="cad_text",
    )

    # 1. 合法选中候选之一
    ai_ok = _StubConflictAI(tracker, "GX-101-A")
    dec_ok = resolve_drawing_identity(list(cands), ai_provider=ai_ok)
    assert ai_ok.called == 1
    assert dec_ok.method == "ai_text"
    assert dec_ok.evidence["ai_assist"]["validated_pick"] == "GX-101-A"
    assert tracker.get_monthly_spend() > 0.0

    # 2. 如果 AI 试图编造不在候选里的图号，必须被代码强制拦截！
    ai_bad = _StubConflictAI(tracker, "GX-FAKE-999")
    dec_bad = resolve_drawing_identity(list(cands), ai_provider=ai_bad)
    assert dec_bad.evidence["ai_assist"]["validated_pick"] == "rejected_or_uncertain"
    assert dec_bad.confirmed_drawing_no == ""
    assert dec_bad.review_status == "pending_review"


def test_void_and_missing_no_never_auto_confirm() -> None:
    cands = extract_candidates_from_text_items(
        [{"text": "图号: GX-OLD-001", "in_title_block": True}],
        default_source_type="cad_text",
    )
    dec_void = resolve_drawing_identity(cands, all_texts=["图号: GX-OLD-001", "本图作废 VOID"])
    assert dec_void.review_status == "void"
    assert "void_drawing" in dec_void.anomaly_flags

    dec_missing = resolve_drawing_identity([], all_texts=["没有任何编号的说明"])
    assert dec_missing.confirmed_drawing_no == ""
    assert dec_missing.review_status == "pending_review"
    assert "missing_no" in dec_missing.anomaly_flags



def test_module_beam_title_and_labeled_steel_material():
    from modules.drawing_identity import extract_title_block_metadata,is_noise_code
    items=[{'text':'中间模组梁','in_title_block':True},
           {'text':'材料：DP780','in_title_block':True},
           {'text':'技术要求：型材采用辊压成型，材质工艺：DP780;','in_title_block':False}]
    result=extract_title_block_metadata(items)
    assert result['extracted_title']=='中间模组梁'
    assert result['extracted_material']=='DP780'
    assert result['material_variants']==['DP780'] and not result['material_conflict']
    assert is_noise_code('DP780')
    from core.agent.reviewer import IndependentDrawingReviewer
    observations=IndependentDrawingReviewer._extract_material_observations(items=items,source_file='synthetic.dwg',split_location='Model')
    assert observations and {o.canonical_value for o in observations}=={'DP780'}


def test_unlabeled_steel_text_is_not_blindly_used_as_material():
    from modules.drawing_identity import extract_title_block_metadata
    assert extract_title_block_metadata([{'text':'参考 DP780-X 系列','in_title_block':False}])['extracted_material']==''
