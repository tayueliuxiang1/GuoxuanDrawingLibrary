"""AI 月度预算与成本审计管理器。

按月统计 ai_usage_logs 中的累计费用，确保不突破月度上限（默认 $10.00）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, Optional

from core.database import DatabaseManager, utc_now_iso

# 保守估算参考单价（USD / 1M tokens），用于离线及在线实时预算风控
DEFAULT_MODEL_PRICING_PER_1M: Dict[str, tuple[float, float]] = {
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
}


class CostTracker:
    """AI API 月度预算守卫与记账器。"""

    def __init__(self, db: DatabaseManager, monthly_budget_usd: float = 10.0) -> None:
        self.db = db
        self.monthly_budget_usd = float(monthly_budget_usd)

    @staticmethod
    def current_month_prefix() -> str:
        return datetime.now(timezone.utc).astimezone().strftime("%Y-%m")

    @staticmethod
    def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
        in_price, out_price = DEFAULT_MODEL_PRICING_PER_1M.get(model, (0.55, 2.19))
        return round(
            (prompt_tokens / 1_000_000.0) * in_price
            + (completion_tokens / 1_000_000.0) * out_price,
            6,
        )

    def get_monthly_spend(self, month_prefix: Optional[str] = None) -> float:
        prefix = month_prefix or self.current_month_prefix()
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(estimated_cost_usd), 0.0) AS total
                FROM ai_usage_logs
                WHERE created_at LIKE ? AND status = 'success'
                """,
                (f"{prefix}%",),
            ).fetchone()
            return float(row["total"]) if row else 0.0

    def can_spend(self, additional_estimated_usd: float = 0.01) -> bool:
        return (self.get_monthly_spend() + additional_estimated_usd) <= self.monthly_budget_usd

    def remaining_budget(self) -> float:
        return max(0.0, round(self.monthly_budget_usd - self.get_monthly_spend(), 6))

    def record_usage(
        self,
        *,
        task_id: Optional[str],
        provider: str,
        model: str,
        request_type: str,
        prompt_tokens: int,
        completion_tokens: int,
        estimated_cost_usd: float,
        status: str,
        error_message: str = "",
    ) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO ai_usage_logs(
                    task_id, provider, model, request_type,
                    prompt_tokens, completion_tokens, estimated_cost_usd,
                    status, error_message, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    provider,
                    model,
                    request_type,
                    prompt_tokens,
                    completion_tokens,
                    estimated_cost_usd,
                    status,
                    error_message,
                    utc_now_iso(),
                ),
            )
