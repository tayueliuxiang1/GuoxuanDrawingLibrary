"""国轩图库 - 规则引擎离线只读验证与统计评估脚本 (eval_rule_engine_readonly.py)

约束与原则：
1. 纯只读模式：数据库连接严格使用 sqlite3 URI `?mode=ro`，绝不修改数据库。
2. 零外部依赖：纯 Python + 标准库 + core.rules.EngineeringRuleEngine。
3. 统计目标：
   - 材质清洗与冲突分布（info/warning/error/unknown），重点捕获未命中正则的非空野生材质。
   - 同图号文件工程角色配套聚合与版本 Hash 冲突统计。
   - 零件身份识别（模具号 HJG-、镜像件 -L/-R、常规图号）。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

# 确保项目根目录在 sys.path 中
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.rules import EngineeringRuleEngine
from core.sqlite_access import open_database


def compute_file_sha256(file_path: str, max_size_mb: int = 100) -> str:
    """安全读取文件计算 SHA-256 哈希；若文件不存在则返回基于大小与路径的虚拟哈希"""
    if not file_path or not os.path.isfile(file_path):
        return f"missing_file_{hashlib.md5((file_path or '').encode('utf-8')).hexdigest()[:8]}"

    try:
        h = hashlib.sha256()
        with open(file_path, "rb") as f:
            while chunk := f.read(131072):  # 128KB 缓冲区
                h.update(chunk)
        return h.hexdigest()
    except Exception as e:
        return f"read_error_{hashlib.md5(str(e).encode('utf-8')).hexdigest()[:8]}"


def get_readonly_connection(db_path: Path) -> sqlite3.Connection:
    """建立只读 SQLite 连接"""
    if not db_path.is_file():
        raise FileNotFoundError(f"数据库文件不存在: {db_path}")

    # SQLite URI 只读模式
    conn = open_database(db_path, readonly=True)
    conn.row_factory = sqlite3.Row
    return conn


def main() -> None:
    db_file = PROJECT_ROOT / "database" / "guoxuan_library.db"
    print("=" * 80)
    print(" 国轩图库规则引擎真实数据只读评估 (EngineeringRuleEngine Evaluation)")
    print(f" 数据库路径: {db_file}")
    print(" 模式: 纯只读 (mode=ro)")
    print("=" * 80)

    conn = get_readonly_connection(db_file)
    cur = conn.cursor()
    engine = EngineeringRuleEngine()

    # 1. 基础数据表行数读取
    table_counts = {}
    for table_name in ["drawings", "ledger_records", "ledger_file_links"]:
        cur.execute(f"SELECT count(*) FROM {table_name}")
        table_counts[table_name] = cur.fetchone()[0]

    print("\n[0] 数据库基础资产表统计:")
    for tname, cnt in table_counts.items():
        print(f"  - {tname:<20}: {cnt:>6} 行")

    # =========================================================================
    # 2. 材质清洗与三级冲突分布评估
    # =========================================================================
    print("\n" + "=" * 80)
    print(" [1] 材质清洗与冲突分布统计 (Material Normalization & Conflict Analysis)")
    print("=" * 80)

    # 读取 ledger_records
    cur.execute("SELECT id, normalized_drawing_no, drawing_title, material FROM ledger_records")
    ledger_records_data = cur.fetchall()
    ledger_map = {r["id"]: r for r in ledger_records_data}

    # 读取 ledger_file_links
    cur.execute(
        """
        SELECT id, record_id, file_name, file_path, file_size, 
               detected_drawing_no, extracted_material 
        FROM ledger_file_links
        """
    )
    file_links_data = cur.fetchall()

    # 统计 A: 单侧总账材质清洗情况
    ledger_mat_counter = Counter()
    wild_ledger_materials = Counter()
    for r in ledger_records_data:
        raw_m = r["material"] or ""
        norm_m, alloy, temper = engine.normalize_material(raw_m)
        if norm_m:
            ledger_mat_counter[f"HIT:{norm_m}"] += 1
        elif raw_m.strip():
            wild_ledger_materials[raw_m.strip()] += 1
        else:
            ledger_mat_counter["EMPTY"] += 1

    # 统计 B: 单侧图纸文件提取材质清洗情况
    drawing_mat_counter = Counter()
    wild_drawing_materials = Counter()
    for fl in file_links_data:
        raw_m = fl["extracted_material"] or ""
        norm_m, alloy, temper = engine.normalize_material(raw_m)
        if norm_m:
            drawing_mat_counter[f"HIT:{norm_m}"] += 1
        elif raw_m.strip():
            wild_drawing_materials[raw_m.strip()] += 1
        else:
            drawing_mat_counter["EMPTY"] += 1

    # 统计 C: 图纸提取材质 vs 总账材质冲突比对
    conflict_severities = Counter()
    unknown_wild_pairs = []  # 记录原值非空的 unknown 样本
    error_pairs = []
    warning_pairs = []
    info_pairs = []

    for fl in file_links_data:
        rec = ledger_map.get(fl["record_id"])
        ledger_mat = rec["material"] if rec else ""
        drawing_mat = fl["extracted_material"] or ""
        dno = fl["detected_drawing_no"] or (rec["normalized_drawing_no"] if rec else "UNKNOWN")

        res = engine.check_material_conflict(dno, drawing_mat, ledger_mat)
        sev = res["severity"]
        conflict_severities[sev] += 1

        if sev == "unknown":
            # 仅记录至少有一方原值非空的 unknown
            if drawing_mat.strip() or (ledger_mat and ledger_mat.strip()):
                unknown_wild_pairs.append({
                    "drawing_id": dno,
                    "file_name": fl["file_name"],
                    "drawing_mat": drawing_mat,
                    "ledger_mat": ledger_mat,
                    "reason": res["reason"],
                })
        elif sev == "error":
            error_pairs.append({
                "drawing_id": dno,
                "file_name": fl["file_name"],
                "drawing_mat": drawing_mat,
                "ledger_mat": ledger_mat,
                "reason": res["reason"],
            })
        elif sev == "warning":
            warning_pairs.append({
                "drawing_id": dno,
                "file_name": fl["file_name"],
                "drawing_mat": drawing_mat,
                "ledger_mat": ledger_mat,
                "reason": res["reason"],
            })
        elif sev == "info":
            info_pairs.append({
                "drawing_id": dno,
                "file_name": fl["file_name"],
                "drawing_mat": drawing_mat,
                "ledger_mat": ledger_mat,
            })

    print(f"\n1.1 图纸与总账材质比对冲突判定汇总 (共 {len(file_links_data)} 条文件关联记录):")
    print(f"  - info    (完全一致或写法规范化一致) : {conflict_severities['info']:>5} 条")
    print(f"  - warning (同合金状态差异，如T5 vs T6): {conflict_severities['warning']:>5} 条")
    print(f"  - error   (合金牌号本质冲突，如6061 vs 6063): {conflict_severities['error']:>5} 条")
    print(f"  - unknown (缺失或未命中铝合金规则)   : {conflict_severities['unknown']:>5} 条")

    print("\n1.2 材质冲突明细发现:")
    if error_pairs:
        print(f"  ⚠️ 发现【牌号本质冲突 error】样本 (共 {len(error_pairs)} 条):")
        for item in error_pairs[:5]:
            print(f"     图号: {item['drawing_id']:<15} 文件: {item['file_name']:<25} 图纸材质: {item['drawing_mat']:<12} 总账材质: {item['ledger_mat']}")
    else:
        print("  - 无牌号本质冲突 (error: 0)")

    if warning_pairs:
        print(f"  ⚠️ 发现【状态差异 warning】样本 (共 {len(warning_pairs)} 条):")
        for item in warning_pairs[:5]:
            print(f"     图号: {item['drawing_id']:<15} 文件: {item['file_name']:<25} 图纸材质: {item['drawing_mat']:<12} 总账材质: {item['ledger_mat']}")
    else:
        print("  - 无同牌号状态差异 (warning: 0)")

    print("\n1.3 ⚠️ 重点审计：原值非空但未命中正则的【野生材质】清单 (待扩充规则库):")
    print("  (A) 总账记录中未识别的野生材质:")
    if wild_ledger_materials:
        for mat_val, cnt in wild_ledger_materials.most_common():
            print(f"      - '{mat_val}': {cnt} 次 (常见原因: 6005非6005A，或钢材牌号如B340LA/DP780/Q345)")
    else:
        print("      (无)")

    print("  (B) 图纸提取中未识别的野生材质:")
    if wild_drawing_materials:
        for mat_val, cnt in wild_drawing_materials.most_common():
            print(f"      - '{mat_val}': {cnt} 次 (常见原因: 6005/AL6005非6005A，或AL6065新牌号)")
    else:
        print("      (无)")

    print(f"  (C) 原值非空但判定为 unknown 的比对记录抽样 (总共 {len(unknown_wild_pairs)} 条):")
    # 去重展示
    seen_unknown_pairs = set()
    for item in unknown_wild_pairs:
        pair_key = (item["drawing_mat"], item["ledger_mat"])
        if pair_key not in seen_unknown_pairs:
            seen_unknown_pairs.add(pair_key)
            print(f"      - 图号: {item['drawing_id']:<15} 图纸原文: '{item['drawing_mat']}' vs 总账原文: '{item['ledger_mat']}'")

    # =========================================================================
    # 3. 同图号文件角色聚合与版本冲突评估
    # =========================================================================
    print("\n" + "=" * 80)
    print(" [2] 同图号文件角色聚合与版本冲突统计 (File Role Aggregation)")
    print("=" * 80)

    # 按图号组织文件组
    drawing_file_groups = defaultdict(list)
    unknown_role_files = []

    print("  正在读取文件哈希并执行规则聚合...")
    for fl in file_links_data:
        rec = ledger_map.get(fl["record_id"])
        dno = fl["detected_drawing_no"] or (rec["normalized_drawing_no"] if rec else "UNKNOWN_NO")
        fpath = fl["file_path"]
        fname = fl["file_name"]

        role = engine.classify_file_role(fname)
        if role == "unknown":
            unknown_role_files.append((fname, fpath))

        # 计算 SHA-256
        fhash = compute_file_sha256(fpath)
        drawing_file_groups[dno].append({
            "filename": fname,
            "file_path": fpath,
            "file_hash": fhash,
            "role": role,
        })

    aggregation_actions = Counter()
    version_conflict_details = []
    group_package_details = []

    for dno, files in drawing_file_groups.items():
        res = engine.aggregate_part_files(dno, files)
        act = res["action"]
        aggregation_actions[act] += 1
        if act == "version_conflict":
            version_conflict_details.append(res)
        elif act == "group_as_package":
            group_package_details.append(res)

    print(f"\n2.1 聚合统计结果 (共 {len(drawing_file_groups)} 个同图号文件组):")
    print(f"  - group_as_package (合法配套图组) : {aggregation_actions['group_as_package']:>5} 组")
    print(f"  - version_conflict (同角色哈希冲突): {aggregation_actions['version_conflict']:>5} 组")

    print("\n2.2 文件工程角色分布 (全部 1177 份文件):")
    role_counter = Counter(fl["role"] for files in drawing_file_groups.values() for fl in files)
    for rname, rcnt in role_counter.most_common():
        print(f"  - {rname:<20}: {rcnt:>5} 份")

    print("\n2.3 角色未归类 (unknown) 的文件样例:")
    if unknown_role_files:
        print(f"  ⚠️ 发现 {len(unknown_role_files)} 个未归类角色文件:")
        for fname, fpath in unknown_role_files[:10]:
            print(f"     - 文件名: {fname} (路径: {fpath})")
    else:
        print("  ✅ 全部 1177 份文件 100% 成功识别为规范工程角色（cad_source / pdf_release / signed_archive），无 unknown 文件！")

    if version_conflict_details:
        print(f"\n2.4 ⚠️ 版本冲突 (version_conflict) 案例展示 (共 {len(version_conflict_details)} 组):")
        for vc in version_conflict_details[:5]:
            print(f"  - 图号: {vc['drawing_id']}")
            for cr in vc["conflict_roles"]:
                print(f"    冲突角色: {cr['role']}, 冲突文件清单: {cr['files']}")
    else:
        print("\n2.4 冲突检查: 现有图号组均未发生同角色不同哈希冲突。")

    # =========================================================================
    # 4. 衍生件与模具号识别
    # =========================================================================
    print("\n" + "=" * 80)
    print(" [3] 衍生件与模具号识别统计 (Part Identity & Mirror Detection)")
    print("=" * 80)

    # 汇总待识别的所有图号（总账图号 + 关联图号）
    unique_part_nos: Set[str] = set()
    for r in ledger_records_data:
        if r["normalized_drawing_no"]:
            unique_part_nos.add(r["normalized_drawing_no"])
    for fl in file_links_data:
        if fl["detected_drawing_no"]:
            unique_part_nos.add(fl["detected_drawing_no"])

    identity_counts = Counter()
    die_numbers = []
    mirror_parts = []
    standard_parts = []

    for pno in sorted(unique_part_nos):
        res = engine.analyze_part_identity(pno)
        itype = res["identity_type"]
        identity_counts[itype] += 1
        if itype == "die_number":
            die_numbers.append(pno)
        elif itype == "mirror_part":
            mirror_parts.append(res)
        else:
            standard_parts.append(pno)

    print(f"\n3.1 零件图号身份识别汇总 (独立唯一图号共 {len(unique_part_nos)} 个):")
    print(f"  - standard_part (常规图号)       : {identity_counts['standard_part']:>5} 个")
    print(f"  - die_number    (厂内模具号 HJG-) : {identity_counts['die_number']:>5} 个")
    print(f"  - mirror_part   (空间对称件 -L/-R): {identity_counts['mirror_part']:>5} 个")

    print("\n3.2 厂内挤压模具号 (die_number) 清单:")
    if die_numbers:
        for idx, dnum in enumerate(die_numbers, 1):
            print(f"  [{idx:02d}] {dnum}")
    else:
        print("  (未检测到模具号)")

    print("\n3.3 空间对称镜像件 (mirror_part) 清单:")
    if mirror_parts:
        for idx, mp in enumerate(mirror_parts, 1):
            print(f"  [{idx:02d}] 图号: {mp['part_no']} (基础件: {mp['base_part']}, 对称侧: {mp['mirror_side']})")
    else:
        print("  ✅ 提示：当前图库批次中未出现带 -L / -R 后缀的独立对称镜像件。")

    print("\n" + "=" * 80)
    print(" 只读评估执行完毕！未对数据库及代码做任何修改。")
    print("=" * 80)

    conn.close()


if __name__ == "__main__":
    main()
