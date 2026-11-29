"""工程规则引擎模块 (Deterministic Engineering Rule Engine)

提供离线、可解释、零大模型依赖的机械工程图规则校验与聚合能力。
"""

from core.rules.engineering_rule_engine import (
    CLASSIFICATION_CONFLICT,
    CLASSIFICATION_MATCH,
    CLASSIFICATION_MISSING,
    CLASSIFICATION_PARTIAL,
    CLASSIFICATION_UNCERTAIN,
    EngineeringRuleEngine,
    classify_material_collection,
    classify_material_pair,
    pick_more_complete_material,
)
from core.rules.review_evaluator import evaluate_review_item

__all__ = [
    "CLASSIFICATION_CONFLICT",
    "CLASSIFICATION_MATCH",
    "CLASSIFICATION_MISSING",
    "CLASSIFICATION_PARTIAL",
    "CLASSIFICATION_UNCERTAIN",
    "EngineeringRuleEngine",
    "classify_material_collection",
    "classify_material_pair",
    "evaluate_review_item",
    "pick_more_complete_material",
]
