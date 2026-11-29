"""Golden Dataset 导入校验与基准保护器。

严格锁定不可篡改的验收基准：
- 38 张工程图纸
- 4 个图纸来源
- 630 条现有图库记录
- 0 错配
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List


EXPECTED_DRAWINGS_COUNT = 38
EXPECTED_SOURCES_COUNT = 4
EXPECTED_EXCEL_RECORDS_COUNT = 630
EXPECTED_MISMATCH_TOLERANCE = 0


@dataclass
class GoldenDatasetStatus:
    status: str
    is_real_dataset_imported: bool
    contract_valid: bool
    errors: List[str]
    contract: Dict[str, Any]


class GoldenDatasetValidator:
    """校验 Golden Dataset 契约未被篡改，并检查真实基准数据集导入状态。"""

    def __init__(self, golden_dir: str | Path) -> None:
        self.golden_dir = Path(golden_dir)
        self.contract_path = self.golden_dir / "benchmark_contract.json"

    def check_status(self) -> GoldenDatasetStatus:
        errors: List[str] = []
        if not self.contract_path.is_file():
            return GoldenDatasetStatus(
                status="MISSING_CONTRACT",
                is_real_dataset_imported=False,
                contract_valid=False,
                errors=["缺少 golden_dataset/benchmark_contract.json"],
                contract={},
            )

        contract = json.loads(self.contract_path.read_text(encoding="utf-8"))
        constraints = contract.get("immutable_constraints", {})
        if constraints.get("expected_drawings_count") != EXPECTED_DRAWINGS_COUNT:
            errors.append("expected_drawings_count 遭到篡改，必须为 38")
        if constraints.get("expected_sources_count") != EXPECTED_SOURCES_COUNT:
            errors.append("expected_sources_count 遭到篡改，必须为 4")
        if constraints.get("expected_excel_records_count") != EXPECTED_EXCEL_RECORDS_COUNT:
            errors.append("expected_excel_records_count 遭到篡改，必须为 630")
        if constraints.get("expected_mismatch_tolerance") != EXPECTED_MISMATCH_TOLERANCE:
            errors.append("expected_mismatch_tolerance 遭到篡改，必须为 0")

        policy = contract.get("protection_policy", {})
        if policy.get("agent_can_modify_answers") is not False:
            errors.append("protection_policy.agent_can_modify_answers 必须为 false")

        status_str = contract.get("status", "UNKNOWN")
        is_imported = status_str == "READY_VERIFIED"

        return GoldenDatasetStatus(
            status=status_str,
            is_real_dataset_imported=is_imported,
            contract_valid=len(errors) == 0,
            errors=errors,
            contract=contract,
        )
