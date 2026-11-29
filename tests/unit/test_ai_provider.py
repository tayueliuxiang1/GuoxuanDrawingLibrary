"""DeepSeek AI Provider 接口结构、降级与预算控制测试（不声称真实 API 连通）。"""

from __future__ import annotations

from core.ai import AIRequest, CostTracker, DeepSeekProvider
from core.config import AIConfig
from core.database import DatabaseManager


def test_deepseek_provider_without_api_key_degrades_safely(test_db: DatabaseManager) -> None:
    cfg = AIConfig(monthly_budget_usd=10.0)
    tracker = CostTracker(test_db, monthly_budget_usd=10.0)
    provider = DeepSeekProvider(cfg, api_key="", cost_tracker=tracker)

    check = provider.validate_configuration()
    assert check["provider"] == "deepseek"
    assert check["api_key_configured"] is False
    assert check["live_connectivity_verified"] is False
    assert check["monthly_budget_usd"] == 10.0

    req = AIRequest(
        prompt="辅助判断模糊图号",
        structured_context={"candidates": ["GX-A101", "GX-A10I"]},
    )
    payload = provider.build_payload(req)
    assert payload["model"] == "deepseek-chat"
    assert "GX-A101" in payload["messages"][-1]["content"]

    resp = provider.complete(req)
    assert resp.ok is False
    assert resp.status == "not_configured"
    assert resp.requires_human_review is True


def test_deepseek_provider_budget_guard(test_db: DatabaseManager) -> None:
    cfg = AIConfig(monthly_budget_usd=10.0)
    tracker = CostTracker(test_db, monthly_budget_usd=10.0)
    # 模拟本月已消耗 10.00 美元
    tracker.record_usage(
        task_id=None,
        provider="deepseek",
        model="deepseek-chat",
        request_type="text",
        prompt_tokens=1000,
        completion_tokens=1000,
        estimated_cost_usd=10.0,
        status="success",
    )
    provider = DeepSeekProvider(cfg, api_key="sk-dummy-test-key", cost_tracker=tracker)
    resp = provider.complete(AIRequest(prompt="test"))
    assert resp.ok is False
    assert resp.status == "budget_blocked"
    assert resp.requires_human_review is True
