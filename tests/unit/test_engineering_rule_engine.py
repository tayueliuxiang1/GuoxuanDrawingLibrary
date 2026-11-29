"""离线工程规则引擎单元测试

覆盖用例：
1. 材质清洗与规范化: 6063 T6, 6063-T6, 6005A-T6, T66 等
2. 材质冲突三级判定:
   - 6063 T6 vs 6063-T6 -> info (MAT-000, requires_human_review=False)
   - 6063-T5 vs 6063-T6 -> warning (MAT-002, requires_human_review=True)
   - 6063-T6 vs 6061-T6 -> error (MAT-001, requires_human_review=True)
   - 空材质 vs 6063-T6 -> unknown (MAT-003, 严禁自动补全)
3. 表面处理比对:
   - 阳极氧化 vs 导电氧化 -> warning (SURF-001)
   - 阳极氧化 vs 阳极氧化 -> info (SURF-000)
4. 文件角色与配套聚合:
   - JA-DT1910-01.dwg + JA-DT1910-01.pdf + JA-DT1910-01_会签.pdf -> group_as_package (不报重复)
   - 同图号两份不同哈希的 .dwg -> version_conflict (warning)
5. 零件身份分析:
   - DJ2500-01-L / DJ2500-01-R -> mirror_part (warning, 不自动合并)
   - HJG-2026-01 -> die_number (info)
   - 普通图号 -> standard_part (info)
6. 结构规范校验:
   - 确保所有诊断字典严格包含统一六元组:
     severity, rule_ids, observations, reason, recommendation, requires_human_review
"""

import pytest
from core.rules import EngineeringRuleEngine


@pytest.fixture
def engine():
    return EngineeringRuleEngine()


def _assert_uniform_schema(result: dict):
    """校验返回字典是否包含统一必备字段"""
    required_keys = {
        "severity",
        "rule_ids",
        "observations",
        "reason",
        "recommendation",
        "requires_human_review",
    }
    assert required_keys.issubset(result.keys()), f"Missing keys: {required_keys - set(result.keys())}"
    assert isinstance(result["rule_ids"], list)
    assert isinstance(result["observations"], list)
    assert isinstance(result["requires_human_review"], bool)
    assert result["severity"] in {"info", "warning", "error", "unknown"}


class TestMaterialRules:
    """材质规范化与冲突比对测试"""

    def test_normalize_material_variations(self, engine):
        assert engine.normalize_material("6063 T6") == ("6063-T6", "6063", "T6")
        assert engine.normalize_material("6063-T6") == ("6063-T6", "6063", "T6")
        assert engine.normalize_material(" 6063 - T66 ") == ("6063-T66", "6063", "T66")
        assert engine.normalize_material("6005A_T6") == ("6005A-T6", "6005A", "T6")
        assert engine.normalize_material("6005-T6") == ("6005-T6", "6005", "T6")
        assert engine.normalize_material("AL6005-T5") == ("6005-T5", "6005", "T5")
        assert engine.normalize_material("B340LA") == ("B340LA", "B340LA", "")
        assert engine.normalize_material("DP780") == ("DP780", "DP780", "")
        assert engine.normalize_material("Q235B") == ("Q235B", "Q235B", "")
        assert engine.normalize_material("AL6063-T5") == ("6063-T5", "6063", "T5")
        assert engine.normalize_material("6063") == ("6063", "6063", "")
        assert engine.normalize_material("") == ("", "", "")
        assert engine.normalize_material(None) == ("", "", "")
        assert engine.normalize_material("UNKNOWN_MAT_XYZ") == ("", "", "")

    def test_material_6005_support(self, engine):
        """测试 6005-T6 铝合金型材支持与规范化比对"""
        res = engine.check_material_conflict("DWG-6005", "AL6005-T6", "6005-T6")
        _assert_uniform_schema(res)
        assert res["severity"] == "info"
        assert "MAT-000" in res["rule_ids"]
        assert res["requires_human_review"] is False

    def test_steel_grade_b340la_support(self, engine):
        """测试箱体钢材牌号 B340LA 规范化与比对"""
        res_match = engine.check_material_conflict("DWG-STEEL-1", "B340LA", "B340LA")
        _assert_uniform_schema(res_match)
        assert res_match["severity"] == "info"
        assert "MAT-000" in res_match["rule_ids"]
        assert res_match["requires_human_review"] is False

        # 钢材内部牌号冲突
        res_conflict = engine.check_material_conflict("DWG-STEEL-2", "B340LA", "DP780")
        _assert_uniform_schema(res_conflict)
        assert res_conflict["severity"] == "error"
        assert "MAT-001" in res_conflict["rule_ids"]
        assert res_conflict["requires_human_review"] is True

    def test_aluminum_steel_material_conflict(self, engine):
        """测试铝合金与钢材异种材料混配硬冲突 (error / MAT-001)"""
        res = engine.check_material_conflict("DWG-AL-STEEL", "6061-T6", "B340LA")
        _assert_uniform_schema(res)
        assert res["severity"] == "error"
        assert "MAT-001" in res["rule_ids"]
        assert res["requires_human_review"] is True
        assert "铝合金与钢材异种材料混配" in res["reason"]

    def test_material_exact_match(self, engine):
        # 6063 T6 vs 6063-T6 -> info (requires_human_review=False)
        res = engine.check_material_conflict("DWG-001", "6063 T6", "6063-T6")
        _assert_uniform_schema(res)
        assert res["severity"] == "info"
        assert "MAT-000" in res["rule_ids"]
        assert res["requires_human_review"] is False

    def test_material_same_alloy_diff_temper(self, engine):
        # 6063-T5 vs 6063-T6 -> warning (MAT-002)
        res = engine.check_material_conflict("DWG-002", "6063-T5", "6063-T6")
        _assert_uniform_schema(res)
        assert res["severity"] == "warning"
        assert "MAT-002" in res["rule_ids"]
        assert res["requires_human_review"] is True

    def test_material_diff_alloy(self, engine):
        # 6063-T6 vs 6061-T6 -> error (MAT-001)
        res = engine.check_material_conflict("DWG-003", "6063-T6", "6061-T6")
        _assert_uniform_schema(res)
        assert res["severity"] == "error"
        assert "MAT-001" in res["rule_ids"]
        assert res["requires_human_review"] is True

    def test_material_missing_unknown(self, engine):
        # 空材质 -> unknown (严禁自动补全)
        res_empty_drawing = engine.check_material_conflict("DWG-004", "", "6063-T6")
        _assert_uniform_schema(res_empty_drawing)
        assert res_empty_drawing["severity"] == "unknown"
        assert "MAT-003" in res_empty_drawing["rule_ids"]
        assert res_empty_drawing["requires_human_review"] is True

        res_empty_both = engine.check_material_conflict("DWG-005", None, "")
        _assert_uniform_schema(res_empty_both)
        assert res_empty_both["severity"] == "unknown"
        assert "MAT-003" in res_empty_both["rule_ids"]
        assert res_empty_both["requires_human_review"] is True


class TestSurfaceTreatment:
    """表面处理比对测试"""

    def test_surface_conflict(self, engine):
        # 阳极氧化 vs 导电氧化 -> warning (SURF-001)
        res = engine.check_surface_treatment_conflict(
            "DWG-010",
            drawing_notes="零件表面进行阳极氧化处理，膜厚>=10um",
            ledger_surface="导电氧化",
        )
        _assert_uniform_schema(res)
        assert res["severity"] == "warning"
        assert "SURF-001" in res["rule_ids"]
        assert res["requires_human_review"] is True

    def test_surface_match(self, engine):
        res = engine.check_surface_treatment_conflict(
            "DWG-011",
            drawing_notes="技术要求：1. 表面阳极氧化；2. 未注倒角C0.5",
            ledger_surface="阳极氧化",
        )
        _assert_uniform_schema(res)
        assert res["severity"] == "info"
        assert "SURF-000" in res["rule_ids"]
        assert res["requires_human_review"] is False

    def test_surface_empty(self, engine):
        res = engine.check_surface_treatment_conflict(
            "DWG-012",
            drawing_notes="未注公差按GB/T 1804-m",
            ledger_surface="",
        )
        _assert_uniform_schema(res)
        assert res["severity"] == "info"
        assert res["requires_human_review"] is False


class TestFileRoleAndAggregation:
    """文件角色与配套聚合测试"""

    def test_classify_file_roles(self, engine):
        assert engine.classify_file_role("part.dwg") == "cad_source"
        assert engine.classify_file_role("part.DXF") == "cad_source"
        assert engine.classify_file_role("part.pdf") == "pdf_release"
        assert engine.classify_file_role("part_会签.pdf") == "signed_archive"
        assert engine.classify_file_role("part_签批.PDF") == "signed_archive"
        assert engine.classify_file_role("part_受控扫描.png") == "signed_archive"
        assert engine.classify_file_role("part_signed.jpg") == "signed_archive"
        assert engine.classify_file_role("part.docx") == "unknown"

    def test_package_aggregation_legal(self, engine):
        # 同图号 JA-DT1910-01.dwg + JA-DT1910-01.pdf + JA-DT1910-01_会签.pdf -> 合法配套组
        files = [
            {"filename": "JA-DT1910-01.dwg", "file_hash": "hash_cad_001"},
            {"filename": "JA-DT1910-01.pdf", "file_hash": "hash_pdf_001"},
            {"filename": "JA-DT1910-01_会签.pdf", "file_hash": "hash_signed_001"},
        ]
        res = engine.aggregate_part_files("JA-DT1910-01", files)
        _assert_uniform_schema(res)
        assert res["action"] == "group_as_package"
        assert res["severity"] == "info"
        assert "ROLE-001" in res["rule_ids"]
        assert res["requires_human_review"] is False
        assert len(res["role_groups"]) == 3
        assert "cad_source" in res["role_groups"]
        assert "pdf_release" in res["role_groups"]
        assert "signed_archive" in res["role_groups"]

    def test_version_conflict_different_hash(self, engine):
        # 同图号两份不同哈希的 .dwg -> version_conflict
        files = [
            {"filename": "JA-DT1910-01_v1.dwg", "file_hash": "hash_dwg_v1"},
            {"filename": "JA-DT1910-01_v2.dwg", "file_hash": "hash_dwg_v2"},
            {"filename": "JA-DT1910-01.pdf", "file_hash": "hash_pdf_001"},
        ]
        res = engine.aggregate_part_files("JA-DT1910-01", files)
        _assert_uniform_schema(res)
        assert res["action"] == "version_conflict"
        assert res["severity"] == "warning"
        assert "ROLE-002" in res["rule_ids"]
        assert res["requires_human_review"] is True
        assert len(res["conflict_roles"]) == 1
        assert res["conflict_roles"][0]["role"] == "cad_source"


class TestPartIdentityAnalysis:
    """零件身份与防误并规则测试"""

    def test_mirror_parts_prevent_merge(self, engine):
        # DJ2500-01-L 与 DJ2500-01-R -> 标记镜像件、不自动合并
        res_l = engine.analyze_part_identity("DJ2500-01-L")
        _assert_uniform_schema(res_l)
        assert res_l["identity_type"] == "mirror_part"
        assert res_l["mirror_side"] == "L"
        assert res_l["base_part"] == "DJ2500-01"
        assert res_l["severity"] == "warning"
        assert "ID-002" in res_l["rule_ids"]
        assert res_l["requires_human_review"] is True

        res_r = engine.analyze_part_identity("DJ2500-01-R")
        _assert_uniform_schema(res_r)
        assert res_r["identity_type"] == "mirror_part"
        assert res_r["mirror_side"] == "R"
        assert res_r["base_part"] == "DJ2500-01"
        assert res_r["severity"] == "warning"
        assert "ID-002" in res_r["rule_ids"]
        assert res_r["requires_human_review"] is True

    def test_die_number_recognition(self, engine):
        # HJG-2026-01 -> 标记厂内模具号
        res = engine.analyze_part_identity("HJG-2026-01")
        _assert_uniform_schema(res)
        assert res["identity_type"] == "die_number"
        assert res["severity"] == "info"
        assert "ID-001" in res["rule_ids"]
        assert res["requires_human_review"] is False

    def test_standard_part(self, engine):
        res = engine.analyze_part_identity("GX-BATTERY-PACK-001")
        _assert_uniform_schema(res)
        assert res["identity_type"] == "standard_part"
        assert res["severity"] == "info"
        assert "ID-000" in res["rule_ids"]
        assert res["requires_human_review"] is False
