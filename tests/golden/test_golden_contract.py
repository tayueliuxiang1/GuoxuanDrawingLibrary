"""Golden Dataset 不可变基准保护校验测试。"""

from __future__ import annotations

from pathlib import Path

from modules.golden_validator import GoldenDatasetValidator

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def test_golden_benchmark_contract_intact_and_verified() -> None:
    validator = GoldenDatasetValidator(REPO_ROOT / "golden_dataset")
    st = validator.check_status()
    assert st.contract_valid is True
    assert st.errors == []
    assert st.is_real_dataset_imported is True
    assert st.status == "READY_VERIFIED"
    constraints = st.contract["immutable_constraints"]
    assert constraints["expected_drawings_count"] == 38
    assert constraints["expected_sources_count"] == 4
    assert constraints["expected_excel_records_count"] == 630
    assert constraints["expected_mismatch_tolerance"] == 0
