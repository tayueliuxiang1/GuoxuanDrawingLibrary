"""纯离线确定性工程规则引擎 (EngineeringRuleEngine)

特点：
1. 纯 Python + PyYAML + 标准库，零大模型与网络依赖。
2. 职责清晰：铝合金材质清洗规范化、材质三级冲突判定、表面处理冲突比对、
   文件工程角色识别、同图号配套聚合与版本哈希冲突检测、零件身份分析（模具号/镜像件）。
3. 严格遵循统一返回值规范：包含 severity, rule_ids, observations, reason, recommendation, requires_human_review。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Set, Iterable
import yaml

CLASSIFICATION_MATCH = "MATCH"
CLASSIFICATION_PARTIAL = "PARTIAL"
CLASSIFICATION_MISSING = "MISSING"
CLASSIFICATION_UNCERTAIN = "UNCERTAIN"
CLASSIFICATION_CONFLICT = "CONFLICT"

_EXTRA_ALLOYS = (
    "6005A", "6063A", "6005", "6063", "6061", "6082", "5052", "3003",
    "1060", "7075", "6101", "6060", "2024", "6065", "5083",
)
_EXTRA_STEELS = (
    "B340LA", "B380LA", "B410LA", "DP780", "DP590", "DP980", "DP1180",
    "Q235B", "Q235A", "Q235", "Q345B", "Q345A", "Q345", "Q355B", "Q355",
    "DC01", "DC03", "DC04", "SPCC", "SPHC", "SUS304", "SUS316", "SUS201", "45#",
)
_EXTRA_TEMPERS = (
    "T66", "T651", "T351", "T6", "T5", "T4", "T1", "T3", "T7", "T8",
    "H112", "H14", "H24", "H32", "H34", "H18", "H12", "O", "F",
)


class EngineeringRuleEngine:
    """机械工程离线规则引擎"""

    def __init__(self, rules_path: Optional[str | Path] = None) -> None:
        """初始化规则引擎，加载 yaml 规则文件。

        :param rules_path: 自定义 yaml 规则路径，若为空则默认加载同目录 deterministic_rules.yaml
        """
        if rules_path is None:
            self.rules_path = Path(__file__).resolve().parent / "deterministic_rules.yaml"
        else:
            self.rules_path = Path(rules_path)

        self._load_rules()

    def _load_rules(self) -> None:
        """从 yaml 加载配置或使用可靠内置默认规则"""
        data: Dict[str, Any] = {}
        if self.rules_path.is_file():
            try:
                with open(self.rules_path, "r", encoding="utf-8") as f:
                    data = yaml.safe_load(f) or {}
            except Exception:
                data = {}

        # 1. 材质规则配置
        mat_conf = data.get("material_rules", {})
        self.alloys: List[str] = mat_conf.get(
            "alloys", ["6005A", "6005", "6061", "6063", "6082", "5052", "3003"]
        )
        self.steel_grades: List[str] = mat_conf.get(
            "steel_grades", ["B340LA", "DP780", "Q345", "Q235", "Q235B"]
        )
        self.tempers: List[str] = mat_conf.get(
            "tempers", ["T66", "T4", "T5", "T6", "H112", "H24", "O"]
        )

        # 2. 文件角色规则配置
        role_conf = data.get("file_role_rules", {}).get("roles", {})
        signed_conf = role_conf.get("signed_archive", {})
        self.signed_keywords: List[str] = [
            k.lower() for k in signed_conf.get("keywords", ["会签", "签批", "受控扫描", "signed"])
        ]
        self.signed_extensions: Set[str] = set(
            ext.lower()
            for ext in signed_conf.get(
                "extensions", [".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"]
            )
        )
        self.cad_extensions: Set[str] = set(
            ext.lower()
            for ext in role_conf.get("cad_source", {}).get("extensions", [".dwg", ".dxf"])
        )

        # 3. 表面处理关键词
        surf_conf = data.get("surface_treatment_keywords", {})
        self.surface_keywords: List[str] = surf_conf.get(
            "keywords", ["粉末喷涂", "阳极氧化", "导电氧化", "喷涂", "钝化", "本色", "拉丝", "喷砂"]
        )

    def normalize_material(self, raw: Optional[str]) -> Tuple[str, str, str]:
        """清洗并规范化铝合金材质。

        清洗规则：
        - 去除空格、制表符、下划线、破折号，统一大写
        - 正则匹配牌号及热处理状态，规范化为 `牌号-状态`（如 `6063-T6`）
        - 若无法识别牌号则返回空元组 ("", "", "")

        :param raw: 原始材质字符串，如 "6063 T6", "6063-T6", " 6063 - T66 "
        :return: (规范化全称, 合金牌号, 状态)
        """
        if not raw or not isinstance(raw, str):
            return ("", "", "")

        # 清洗字符：去空格、破折号、下划线、制表符并大写
        clean_str = re.sub(r"[\s_\-\t]+", "", raw).upper()
        if not clean_str:
            return ("", "", "")

        # 匹配合金牌号（长词优先，如 6005A > 6005）
        sorted_alloys = sorted(self.alloys, key=len, reverse=True)
        alloy_pattern = r"(" + "|".join(re.escape(a) for a in sorted_alloys) + r")"
        alloy_match = re.search(alloy_pattern, clean_str)
        if alloy_match:
            alloy = alloy_match.group(1)
            # 在去除牌号后的其余字符串中匹配状态（长词优先，如 T66 > T6）
            rest_str = clean_str[:alloy_match.start()] + clean_str[alloy_match.end():]
            sorted_tempers = sorted(self.tempers, key=len, reverse=True)
            temper_pattern = r"(" + "|".join(re.escape(t) for t in sorted_tempers) + r")"
            temper_match = re.search(temper_pattern, rest_str)

            if temper_match:
                temper = temper_match.group(1)
                canonical = f"{alloy}-{temper}"
                return (canonical, alloy, temper)

            return (alloy, alloy, "")

        # 匹配箱体钢材牌号（无热处理状态后缀，直接比对牌号）
        sorted_steels = sorted(self.steel_grades, key=len, reverse=True)
        steel_pattern = r"(" + "|".join(re.escape(s) for s in sorted_steels) + r")"
        steel_match = re.search(steel_pattern, clean_str)
        if steel_match:
            steel = steel_match.group(1)
            return (steel, steel, "")

        return ("", "", "")

    def check_material_conflict(
        self, drawing_id: str, drawing_mat: Optional[str], ledger_mat: Optional[str]
    ) -> Dict[str, Any]:
        """执行材质三级冲突判定。

        - exact_match_after_norm -> info (MAT-000)
        - same_alloy_diff_temper -> warning (MAT-002)
        - diff_alloy -> error (MAT-001)
        - missing -> unknown (MAT-003, 严禁基于默认值猜测自动补全)

        :param drawing_id: 图号
        :param drawing_mat: 图纸提取材质
        :param ledger_mat: 总账登记材质
        :return: 包含统一字段的诊断字典
        """
        norm_dwg, alloy_dwg, temper_dwg = self.normalize_material(drawing_mat or "")
        norm_led, alloy_led, temper_led = self.normalize_material(ledger_mat or "")

        observations = [
            {
                "source": "drawing",
                "raw": drawing_mat or "",
                "normalized": norm_dwg,
                "alloy": alloy_dwg,
                "temper": temper_dwg,
            },
            {
                "source": "ledger",
                "raw": ledger_mat or "",
                "normalized": norm_led,
                "alloy": alloy_led,
                "temper": temper_led,
            },
        ]

        # 缺少有效材质（严禁自动猜测默认补全）
        raw_dwg_s = (drawing_mat or "").strip()
        raw_led_s = (ledger_mat or "").strip()
        if not norm_dwg or not norm_led:
            is_missing = (not raw_dwg_s) or (not raw_led_s)
            cls = CLASSIFICATION_MISSING if is_missing else CLASSIFICATION_UNCERTAIN
            reason = (
                "图纸或总账缺少有效铝合金材质登记，严禁基于默认值猜测自动补全"
                if is_missing
                else f"材质字符串无法可靠解析（图纸: {raw_dwg_s or '空'} vs 总账: {raw_led_s or '空'}），需人工核对"
            )
            return {
                "drawing_id": drawing_id,
                "classification": cls,
                "severity": "unknown",
                "rule_ids": ["MAT-003"],
                "observations": observations,
                "reason": reason,
                "recommendation": "移入待审工作台由人工复核图面标题栏与技术要求",
                "requires_human_review": True,
            }

        # 规范化后完全一致
        if norm_dwg == norm_led:
            return {
                "drawing_id": drawing_id,
                "classification": CLASSIFICATION_MATCH,
                "severity": "info",
                "rule_ids": ["MAT-000"],
                "observations": observations,
                "reason": "材质规范化后完全一致",
                "recommendation": "自动通过",
                "requires_human_review": False,
            }

        # 同牌号但仅一侧含热处理状态（部分一致，不判定为冲突）
        if alloy_dwg == alloy_led and (bool(temper_dwg) != bool(temper_led)):
            preferred = norm_dwg if temper_dwg else norm_led
            return {
                "drawing_id": drawing_id,
                "classification": CLASSIFICATION_PARTIAL,
                "preferred_value": preferred,
                "severity": "warning",
                "rule_ids": ["MAT-004"],
                "observations": observations,
                "reason": (
                    f"同牌号部分一致（图纸: {norm_dwg} vs 总账/对照: {norm_led}），"
                    "一方缺少热处理状态，不判定为冲突"
                ),
                "recommendation": "保留已有完整材质数据，提示人工核对热处理状态，不阻断审核",
                "requires_human_review": True,
            }

        # 同牌号但双方均有明确状态且不同（热处理状态冲突）
        if alloy_dwg == alloy_led and temper_dwg != temper_led:
            return {
                "drawing_id": drawing_id,
                "classification": CLASSIFICATION_CONFLICT,
                "conflict_kind": "temper_conflict",
                "severity": "warning",
                "rule_ids": ["MAT-002"],
                "observations": observations,
                "reason": f"同牌号热处理状态冲突（图纸: {temper_dwg} vs 总账: {temper_led}），存在强度级别差异",
                "recommendation": "需工艺审核人员确认时效要求与实际交货状态",
                "requires_human_review": True,
            }

        # 牌号不同（本质材质差异，区分铝钢异种材料混配与常规牌号冲突）
        is_dwg_steel = alloy_dwg in self.steel_grades
        is_led_steel = alloy_led in self.steel_grades
        if is_dwg_steel != is_led_steel:
            reason = f"材料体系严重冲突（铝合金与钢材异种材料混配，图纸: {alloy_dwg} vs 总账: {alloy_led}），严禁混用"
        else:
            reason = f"材料牌号不一致（图纸: {alloy_dwg} vs 总账: {alloy_led}），属于本质材料差异，禁止自动通过"

        return {
            "drawing_id": drawing_id,
            "classification": CLASSIFICATION_CONFLICT,
            "conflict_kind": "alloy_conflict",
            "severity": "error",
            "rule_ids": ["MAT-001"],
            "observations": observations,
            "reason": reason,
            "recommendation": "需技术质量部门核对设计变更单或原材料采购标准",
            "requires_human_review": True,
        }

    def _extract_surface_treatments(self, text: Optional[str]) -> List[str]:
        """从给定文本中提取表面处理关键词（长词优先替换，防止子串二次匹配）"""
        if not text or not isinstance(text, str):
            return []

        clean_text = text
        matched: List[str] = []
        # 按长度降序排序（如“粉末喷涂”优先于“喷涂”）
        sorted_kws = sorted(self.surface_keywords, key=len, reverse=True)
        for kw in sorted_kws:
            if kw in clean_text:
                matched.append(kw)
                # 替换已命中的词为空格，避免其子串被后续短词重复提取
                clean_text = clean_text.replace(kw, " ")

        return matched

    def check_surface_treatment_conflict(
        self, drawing_id: str, drawing_notes: Optional[str], ledger_surface: Optional[str]
    ) -> Dict[str, Any]:
        """比对图纸技术要求与总账登记的表面处理工艺。

        :param drawing_id: 图号
        :param drawing_notes: 图纸技术要求原文
        :param ledger_surface: 总账表面处理字段
        :return: 包含统一字段的诊断字典
        """
        dwg_treatments = self._extract_surface_treatments(drawing_notes or "")
        led_treatments = self._extract_surface_treatments(ledger_surface or "")

        dwg_set = set(dwg_treatments)
        led_set = set(led_treatments)

        observations = [
            {
                "source": "drawing_notes",
                "raw": drawing_notes or "",
                "matched_treatments": dwg_treatments,
            },
            {
                "source": "ledger_surface",
                "raw": ledger_surface or "",
                "matched_treatments": led_treatments,
            },
        ]

        # 双方均有表面处理且存在不一致
        if dwg_set and led_set and dwg_set != led_set:
            return {
                "drawing_id": drawing_id,
                "classification": CLASSIFICATION_CONFLICT,
                "severity": "warning",
                "rule_ids": ["SURF-001"],
                "observations": observations,
                "reason": f"图纸技术要求表面处理 ({sorted(list(dwg_set))}) 与总账登记 ({sorted(list(led_set))}) 存在冲突",
                "recommendation": "人工核对最新表面处理工艺规范并同步更新总账",
                "requires_human_review": True,
            }

        # 单侧存在表面处理，另一侧缺失
        if dwg_set != led_set and (not dwg_set or not led_set):
            return {
                "drawing_id": drawing_id,
                "classification": CLASSIFICATION_MISSING,
                "severity": "warning",
                "rule_ids": ["SURF-001"],
                "observations": observations,
                "reason": f"图纸技术要求表面处理 ({sorted(list(dwg_set))}) 与总账登记 ({sorted(list(led_set))}) 不匹配（单侧缺失工艺信息）",
                "recommendation": "人工复核图纸要求并确认是否需在总账中补齐表面处理信息",
                "requires_human_review": True,
            }

        # 双方表面处理一致且非空
        if dwg_set == led_set and dwg_set:
            return {
                "drawing_id": drawing_id,
                "classification": CLASSIFICATION_MATCH,
                "severity": "info",
                "rule_ids": ["SURF-000"],
                "observations": observations,
                "reason": "表面处理要求一致",
                "recommendation": "自动通过",
                "requires_human_review": False,
            }

        # 双方均未标明表面处理
        return {
            "drawing_id": drawing_id,
            "classification": CLASSIFICATION_MISSING,
            "severity": "info",
            "rule_ids": ["SURF-000"],
            "observations": observations,
            "reason": "未检测到特定表面处理关键词要求",
            "recommendation": "自动通过",
            "requires_human_review": False,
        }

    def classify_file_role(self, filename: str) -> str:
        """识别单个文件的工程角色。

        - cad_source: .dwg / .dxf
        - signed_archive: 含会签/签批/受控扫描/signed 关键词的 .pdf / 图片
        - pdf_release: .pdf 且不含会签关键词
        - unknown: 其它格式

        :param filename: 文件名或路径
        :return: 工程角色标识
        """
        p = Path(filename)
        ext = p.suffix.lower()
        lower_name = p.name.lower()

        # 1. 优先识别会签归档件（避免被判定为普通 pdf_release）
        if ext in self.signed_extensions:
            for kw in self.signed_keywords:
                if kw in lower_name:
                    return "signed_archive"

        # 2. 识别 CAD 源文件
        if ext in self.cad_extensions:
            return "cad_source"

        # 3. 识别受控 PDF 下发件
        if ext == ".pdf":
            return "pdf_release"

        return "unknown"

    def aggregate_part_files(self, drawing_id: str, files: List[Dict[str, Any]]) -> Dict[str, Any]:
        """同图号多格式配套聚合与版本哈希冲突检测。

        - 同图号不同角色归为 group_as_package（合法配套，不报 duplicate_no）
        - 同图号同角色但文件哈希不同归为 version_conflict（触发人工核对）

        :param drawing_id: 图号
        :param files: 文件字典列表，每项需包含 filename、file_hash
        :return: 包含统一字段的诊断字典
        """
        role_groups: Dict[str, List[Dict[str, Any]]] = {}
        observations: List[Dict[str, Any]] = []

        for f in files:
            fname = str(f.get("filename", ""))
            fhash = str(f.get("file_hash", ""))
            role = self.classify_file_role(fname)

            item = {
                "filename": fname,
                "file_hash": fhash,
                "role": role,
            }
            observations.append(item)
            role_groups.setdefault(role, []).append(item)

        # 检测同角色下的不同哈希冲突
        conflict_roles: List[Dict[str, Any]] = []
        for role, rfiles in role_groups.items():
            distinct_hashes = {rf["file_hash"] for rf in rfiles if rf.get("file_hash")}
            if len(distinct_hashes) > 1:
                conflict_roles.append(
                    {
                        "role": role,
                        "distinct_hashes": list(distinct_hashes),
                        "files": [rf["filename"] for rf in rfiles],
                    }
                )

        if conflict_roles:
            return {
                "drawing_id": drawing_id,
                "action": "version_conflict",
                "severity": "warning",
                "rule_ids": ["ROLE-002"],
                "observations": observations,
                "role_groups": role_groups,
                "conflict_roles": conflict_roles,
                "reason": "同图号同一工程角色存在多个不同内容（Hash不一致）的文件，存在版本冲突",
                "recommendation": "阻断自动入库，移交人工对比图纸版本及修改历史",
                "requires_human_review": True,
            }

        return {
            "drawing_id": drawing_id,
            "action": "group_as_package",
            "severity": "info",
            "rule_ids": ["ROLE-001"],
            "observations": observations,
            "role_groups": role_groups,
            "conflict_roles": [],
            "reason": "同图号多格式合法工程配套（CAD源文件 + PDF下发件 + 会签归档件）",
            "recommendation": "自动聚合为图组（Package），不标记为重复文件",
            "requires_human_review": False,
        }

    def analyze_part_identity(self, part_no: str) -> Dict[str, Any]:
        """识别模具号、镜像件后缀及防误并提示。

        - 模具号正则: ^HJG-[A-Z0-9-]+$ (die_number)
        - 镜像件正则: -(L|R)$ (mirror_part，严禁自动合并，提示独立建档并建立关联)
        - 常规零件: standard_part

        :param part_no: 零件号/图号
        :return: 包含统一字段的诊断字典
        """
        clean_part = (part_no or "").strip()

        # 1. 厂内挤压模具代号
        if re.match(r"^HJG-[A-Z0-9-]+$", clean_part, re.IGNORECASE):
            return {
                "part_no": clean_part,
                "identity_type": "die_number",
                "severity": "info",
                "rule_ids": ["ID-001"],
                "base_part": clean_part,
                "mirror_side": "",
                "observations": [
                    {
                        "source": "part_no",
                        "raw": part_no,
                        "identity_type": "die_number",
                    }
                ],
                "reason": "识别为厂内挤压模具代号（HJG-前缀），非外部客户产品图号",
                "recommendation": "关联至模具账本，保留模具与型材的对应映射",
                "requires_human_review": False,
            }

        # 2. 空间对称镜像件
        mirror_match = re.search(r"-(L|R)$", clean_part, re.IGNORECASE)
        if mirror_match:
            side = mirror_match.group(1).upper()
            base_part = clean_part[:mirror_match.start()]
            return {
                "part_no": clean_part,
                "identity_type": "mirror_part",
                "severity": "warning",
                "rule_ids": ["ID-002"],
                "base_part": base_part,
                "mirror_side": side,
                "observations": [
                    {
                        "source": "part_no",
                        "raw": part_no,
                        "identity_type": "mirror_part",
                        "base_part": base_part,
                        "mirror_side": side,
                    }
                ],
                "reason": f"识别为对称镜像件后缀（-{side}），属于物理空间对称零件，严禁自动合并",
                "recommendation": "独立建立零件图纸档案，并在系统中建立左右件对称关联",
                "requires_human_review": True,
            }

        # 3. 常规图号
        return {
            "part_no": clean_part,
            "identity_type": "standard_part",
            "classification": CLASSIFICATION_MATCH if clean_part else CLASSIFICATION_MISSING,
            "severity": "info",
            "rule_ids": ["ID-000"],
            "base_part": clean_part,
            "mirror_side": "",
            "observations": [
                {
                    "source": "part_no",
                    "raw": part_no,
                    "identity_type": "standard_part",
                }
            ],
            "reason": "识别为常规零件图号",
            "recommendation": "按标准流程处理",
            "requires_human_review": False,
        }


def _parse_material_structured(
    raw: Optional[str],
    *,
    engine: Optional[EngineeringRuleEngine] = None,
) -> Tuple[str, str, str]:
    """结构化解析材质为 (规范全称, 牌号, 热处理状态)；兼容全部铝合金与钢材牌号。"""
    text = (raw or "").strip()
    if not text:
        return ("", "", "")
    eng = engine or EngineeringRuleEngine()
    norm, alloy, temper = eng.normalize_material(text)
    if norm:
        return (norm, alloy, temper)
    try:
        from modules.drawing_identity import normalize_industrial_material

        ind = normalize_industrial_material(text)
        if ind:
            return ind
    except Exception:
        pass
    return ("", "", "")


def classify_material_pair(
    mat_a: Optional[str],
    mat_b: Optional[str],
    *,
    engine: Optional[EngineeringRuleEngine] = None,
) -> Dict[str, Any]:
    """基于结构化牌号+状态对两份材质执行五态分类（MATCH/PARTIAL/MISSING/UNCERTAIN/CONFLICT）。"""
    raw_a = (mat_a or "").strip()
    raw_b = (mat_b or "").strip()
    norm_a, alloy_a, temper_a = _parse_material_structured(raw_a, engine=engine)
    norm_b, alloy_b, temper_b = _parse_material_structured(raw_b, engine=engine)

    if not raw_a or not raw_b:
        return {
            "classification": CLASSIFICATION_MISSING,
            "conflict_kind": None,
            "has_conflict": False,
            "preferred_value": norm_a or norm_b or raw_a or raw_b,
            "parsed_a": (norm_a, alloy_a, temper_a),
            "parsed_b": (norm_b, alloy_b, temper_b),
        }
    if not norm_a or not norm_b:
        return {
            "classification": CLASSIFICATION_UNCERTAIN,
            "conflict_kind": None,
            "has_conflict": False,
            "preferred_value": norm_a or norm_b or raw_a,
            "parsed_a": (norm_a, alloy_a, temper_a),
            "parsed_b": (norm_b, alloy_b, temper_b),
        }
    if norm_a == norm_b:
        return {
            "classification": CLASSIFICATION_MATCH,
            "conflict_kind": None,
            "has_conflict": False,
            "preferred_value": norm_a,
            "parsed_a": (norm_a, alloy_a, temper_a),
            "parsed_b": (norm_b, alloy_b, temper_b),
        }
    if alloy_a == alloy_b:
        if bool(temper_a) != bool(temper_b):
            return {
                "classification": CLASSIFICATION_PARTIAL,
                "conflict_kind": None,
                "has_conflict": False,
                "preferred_value": norm_a if temper_a else norm_b,
                "parsed_a": (norm_a, alloy_a, temper_a),
                "parsed_b": (norm_b, alloy_b, temper_b),
            }
        return {
            "classification": CLASSIFICATION_CONFLICT,
            "conflict_kind": "temper_conflict",
            "has_conflict": True,
            "preferred_value": norm_a,
            "parsed_a": (norm_a, alloy_a, temper_a),
            "parsed_b": (norm_b, alloy_b, temper_b),
        }
    return {
        "classification": CLASSIFICATION_CONFLICT,
        "conflict_kind": "alloy_conflict",
        "has_conflict": True,
        "preferred_value": norm_a,
        "parsed_a": (norm_a, alloy_a, temper_a),
        "parsed_b": (norm_b, alloy_b, temper_b),
    }


def classify_material_collection(
    variants: Iterable[Optional[str]],
    *,
    engine: Optional[EngineeringRuleEngine] = None,
) -> Dict[str, Any]:
    """对一组材质提取结果执行五态分类（区分部分识别如 6005-T5/6005 与真实冲突）。"""
    raw_list = [str(v).strip() for v in (variants or []) if str(v or "").strip()]
    if not raw_list:
        return {
            "classification": CLASSIFICATION_MISSING,
            "has_conflict": False,
            "conflict_kind": None,
            "preferred_material": "",
            "alloys": [],
            "tempers": [],
            "canonical_variants": [],
        }

    parsed = [_parse_material_structured(v, engine=engine) for v in raw_list]
    valid = [(r, p) for r, p in zip(raw_list, parsed) if p[0]]
    if not valid:
        return {
            "classification": CLASSIFICATION_UNCERTAIN,
            "has_conflict": False,
            "conflict_kind": None,
            "preferred_material": raw_list[0],
            "alloys": [],
            "tempers": [],
            "canonical_variants": [],
        }

    alloys = list(dict.fromkeys(p[1] for _, p in valid))
    tempers = list(dict.fromkeys(p[2] for _, p in valid if p[2]))
    canon_variants = list(dict.fromkeys(p[0] for _, p in valid))
    # 优先选带完整热处理状态的规范值
    preferred = next((p[0] for _, p in valid if p[2]), valid[0][1][0])

    if len(alloys) > 1:
        return {
            "classification": CLASSIFICATION_CONFLICT,
            "has_conflict": True,
            "conflict_kind": "alloy_conflict",
            "preferred_material": preferred,
            "alloys": alloys,
            "tempers": tempers,
            "canonical_variants": canon_variants,
        }
    if len(tempers) > 1:
        return {
            "classification": CLASSIFICATION_CONFLICT,
            "has_conflict": True,
            "conflict_kind": "temper_conflict",
            "preferred_material": preferred,
            "alloys": alloys,
            "tempers": tempers,
            "canonical_variants": canon_variants,
        }
    has_missing_temper = any(not p[2] for _, p in valid)
    has_uncertain_item = len(valid) < len(raw_list)
    if (tempers and has_missing_temper) or has_uncertain_item:
        return {
            "classification": CLASSIFICATION_PARTIAL,
            "has_conflict": False,
            "conflict_kind": None,
            "preferred_material": preferred,
            "alloys": alloys,
            "tempers": tempers,
            "canonical_variants": canon_variants,
        }
    return {
        "classification": CLASSIFICATION_MATCH,
        "has_conflict": False,
        "conflict_kind": None,
        "preferred_material": preferred,
        "alloys": alloys,
        "tempers": tempers,
        "canonical_variants": canon_variants,
    }


def pick_more_complete_material(
    existing: Optional[str],
    candidate: Optional[str],
    *,
    engine: Optional[EngineeringRuleEngine] = None,
) -> str:
    """保留已有更完整的可信材质：避免以部分识别（如 6005）或空值覆盖完整材质（如 6005-T5）。"""
    ex_s = (existing or "").strip()
    ca_s = (candidate or "").strip()
    if not ex_s:
        return ca_s
    if not ca_s:
        return ex_s
    pair = classify_material_pair(ex_s, ca_s, engine=engine)
    if pair["classification"] == CLASSIFICATION_PARTIAL:
        norm_ex, _, temper_ex = pair["parsed_a"]
        norm_ca, _, temper_ca = pair["parsed_b"]
        if temper_ex and not temper_ca:
            return ex_s
        if temper_ca and not temper_ex:
            return ca_s
        return norm_ex or ex_s
    return ex_s
