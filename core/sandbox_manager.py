"""自主研发沙箱（Sandbox）与受控发布门禁管理器。

确保：
1. AI 自主研发、失败案例分析与实验改动全部隔离在 sandbox/ 中。
2. 禁止直接修改 production/ 正式发布区。
3. 正式发布前强制校验五项门禁条件，且禁止绕过 Golden Dataset 规则。
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.database import DatabaseManager, utc_now_iso


@dataclass
class ReleaseGateReport:
    experiment_id: str
    passed: bool
    checks: Dict[str, bool]
    blocking_reasons: List[str]


class SandboxManager:
    """沙箱实验、失败样本登记与发布门禁控制器。"""

    def __init__(
        self,
        sandbox_dir: str | Path,
        production_dir: str | Path,
        golden_dir: str | Path,
        db: DatabaseManager,
    ) -> None:
        self.sandbox_dir = Path(sandbox_dir)
        self.production_dir = Path(production_dir)
        self.golden_dir = Path(golden_dir)
        self.db = db

        (self.sandbox_dir / "experiments").mkdir(parents=True, exist_ok=True)
        (self.sandbox_dir / "failure_cases").mkdir(parents=True, exist_ok=True)
        (self.sandbox_dir / "proposals").mkdir(parents=True, exist_ok=True)

    def create_experiment(
        self,
        title: str,
        hypothesis: str,
        target_scope: str = "skill",
    ) -> str:
        """在沙箱中创建一次受控改进实验。"""
        exp_id = f"exp_{uuid.uuid4().hex[:10]}"
        now = utc_now_iso()
        exp_dir = self.sandbox_dir / "experiments" / exp_id
        exp_dir.mkdir(parents=True, exist_ok=True)
        (exp_dir / "meta.json").write_text(
            json.dumps(
                {
                    "id": exp_id,
                    "title": title,
                    "hypothesis": hypothesis,
                    "target_scope": target_scope,
                    "created_at": now,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO sandbox_experiments(
                    id, title, hypothesis, target_scope, status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 'draft', ?, ?)
                """,
                (exp_id, title, hypothesis, target_scope, now, now),
            )
        return exp_id

    def record_failure_case(
        self,
        case_name: str,
        summary: str,
        details: Dict[str, Any],
    ) -> Path:
        """永久登记失败样本，不允许任何 Agent 删除历史失败记录。"""
        case_file = self.sandbox_dir / "failure_cases" / f"{case_name}.json"
        payload = {
            "case_name": case_name,
            "summary": summary,
            "details": details,
            "recorded_at": utc_now_iso(),
        }
        case_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return case_file

    def check_release_readiness(
        self,
        experiment_id: str,
        *,
        original_version_saved: bool,
        automated_tests_passed: bool,
        golden_regression_passed: bool,
        independent_review_passed: bool,
        user_approved: bool,
    ) -> ReleaseGateReport:
        """评估是否满足正式发布五项必要条件（缺一不可）。"""
        contract_file = self.golden_dir / "benchmark_contract.json"
        golden_imported = False
        if contract_file.is_file():
            contract = json.loads(contract_file.read_text(encoding="utf-8"))
            golden_imported = contract.get("status") == "READY_VERIFIED"

        checks = {
            "original_version_saved": original_version_saved,
            "automated_tests_passed": automated_tests_passed,
            "golden_dataset_imported": golden_imported,
            "golden_regression_passed": golden_regression_passed and golden_imported,
            "independent_review_passed": independent_review_passed,
            "user_approved": user_approved,
        }
        blocking: List[str] = []
        if not checks["original_version_saved"]:
            blocking.append("未保存原始版本快照")
        if not checks["automated_tests_passed"]:
            blocking.append("自动化单元测试/集成测试未通过")
        if not checks["golden_dataset_imported"]:
            blocking.append("真实 Golden Dataset 尚未导入并锁定，无法完成生产回归验证")
        elif not checks["golden_regression_passed"]:
            blocking.append("Golden Dataset 回归测试未通过")
        if not checks["independent_review_passed"]:
            blocking.append("未通过独立 Reviewer 审核")
        if not checks["user_approved"]:
            blocking.append("尚未获得用户正式发布授权")

        return ReleaseGateReport(
            experiment_id=experiment_id,
            passed=len(blocking) == 0,
            checks=checks,
            blocking_reasons=blocking,
        )

    def list_experiments(self) -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sandbox_experiments ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]
