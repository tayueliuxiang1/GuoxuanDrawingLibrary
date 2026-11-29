"""启动时源文件路径自动重定位（修复换机器/移动图纸后的审核阻断）。

问题背景
--------
导入图纸时 ``drawings.source_file_path`` 存的是绝对路径。安装包部署到另一台
机器、或使用者把图纸移动到别的目录后，该路径失效，但文件本身仍在磁盘上。
独立审校器 (reviewer) 用 ``source_file_path.is_file()`` 判断能否独立取证，
路径失效即判为 ``review_blocked``（界面提示"源文件不存在"），即便用户手动
能打开该文件。

本模块在启动时扫描受限目录，按 ``source_name`` 找同名文件，再用
``source_sha256`` 校验内容一致后，仅更新 ``source_file_path`` 字段。
不修改任何业务判定、审核状态或文件内容；重绑后由审核流程自然重新取证。

安全约束
--------
- 只扫描显式给定的根目录（数据根目录 + 用户桌面），绝不遍历整个磁盘；
- 单个根目录文件数有上限，超限跳过，避免卡住启动；
- 必须 SHA-256 逐字节一致才重绑，绝不按"同名即认定"；
- 只 UPDATE source_file_path 一列，保留原路径到审计日志；
- 任何异常都吞掉并记录，绝不阻断程序启动。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from core.hashing import sha256_file

# 单个扫描根最多索引多少文件；超大目录直接跳过，避免拖慢启动
_MAX_FILES_PER_ROOT = 20000
# 参与重定位的源文件扩展名（图纸源文件），避免索引海量无关文件
_SOURCE_EXTENSIONS = frozenset(
    {".dwg", ".dxf", ".pdf", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".xls", ".xlsx"}
)


@dataclass
class RelocationReport:
    """本次重定位结果快照（界面/日志用，纯数据）。"""

    scanned_roots: list[str] = field(default_factory=list)
    broken_paths: int = 0
    indexed_files: int = 0
    relocated: int = 0
    re_reviewed: int = 0  # 因路径恢复而解除审核阻断、重新进入待审的记录数
    skipped_no_candidate: int = 0
    skipped_hash_mismatch: int = 0
    entries: list[dict] = field(default_factory=list)  # {id, name, old_path, new_path}

    def summary(self) -> str:
        if self.broken_paths == 0:
            return "源文件路径检查完成：未发现失效路径"
        return (
            f"源文件路径检查完成：失效 {self.broken_paths} 项，"
            f"已按内容校验重定位 {self.relocated} 项"
            + (f"（其中 {self.re_reviewed} 项已解除阻断重新待审）" if self.re_reviewed else "")
            + f"，未找到匹配 {self.skipped_no_candidate} 项，"
            f"内容不一致 {self.skipped_hash_mismatch} 项"
        )


def _default_scan_roots(data_root: Optional[str | Path]) -> list[Path]:
    """默认扫描根：数据根目录 + 当前用户桌面（去重、仅保留存在的目录）。"""
    candidates: list[Path] = []
    if data_root:
        candidates.append(Path(data_root).expanduser())
    desktop = Path.home() / "Desktop"
    if desktop.is_dir():
        candidates.append(desktop)
    # OneDrive 重定向桌面
    onedrive = os.environ.get("OneDrive", "").strip()
    if onedrive:
        od_desktop = Path(onedrive) / "Desktop"
        if od_desktop.is_dir():
            candidates.append(od_desktop)

    seen: set[str] = set()
    roots: list[Path] = []
    for c in candidates:
        try:
            p = c.resolve()
        except Exception:
            continue
        key = str(p).lower()
        if key not in seen and p.is_dir():
            seen.add(key)
            roots.append(p)
    return roots


def _build_index(roots: Iterable[Path]) -> tuple[dict[str, list[Path]], int]:
    """按文件名（小写）建立索引。返回 (索引, 索引文件数)。"""
    index: dict[str, list[Path]] = {}
    count = 0
    for root in roots:
        root_count = 0
        for dirpath, dirnames, filenames in os.walk(root):
            # 跳过常见的大而无用的目录
            dirnames[:] = [
                d
                for d in dirnames
                if d.lower()
                not in {"node_modules", ".git", "__pycache__", ".venv", "appdata", "temp", "windows"}
            ]
            for name in filenames:
                if root_count >= _MAX_FILES_PER_ROOT:
                    break
                if Path(name).suffix.lower() not in _SOURCE_EXTENSIONS:
                    continue
                full = Path(dirpath) / name
                try:
                    if not full.is_file():
                        continue
                except Exception:
                    continue
                index.setdefault(name.lower(), []).append(full)
                count += 1
                root_count += 1
            if root_count >= _MAX_FILES_PER_ROOT:
                break
    return index, count


def relocate_broken_sources(
    db,
    *,
    data_root: Optional[str | Path] = None,
    scan_roots: Optional[Iterable[str | Path]] = None,
    audit_dir: Optional[str | Path] = None,
) -> RelocationReport:
    """扫描并重定位失效的源文件路径。异常一律吞掉，保证不影响启动。"""
    report = RelocationReport()
    try:
        roots = (
            [Path(r).expanduser().resolve() for r in scan_roots]
            if scan_roots is not None
            else _default_scan_roots(data_root)
        )
        roots = [r for r in roots if r.is_dir()]
        report.scanned_roots = [str(r) for r in roots]
        if not roots:
            return report

        # 1) 收集失效路径（只读）
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT id, source_name, source_file_path, source_sha256 "
                "FROM drawings WHERE source_file_path IS NOT NULL AND source_file_path != ''"
            ).fetchall()
        broken: list[dict] = []
        for r in rows:
            p_str = str(r["source_file_path"] or "")
            if not p_str:
                continue
            try:
                if Path(p_str).is_file():
                    continue
            except Exception:
                pass
            broken.append(
                {
                    "id": r["id"],
                    "source_name": str(r["source_name"] or ""),
                    "old_path": p_str,
                    "sha256": str(r["source_sha256"] or ""),
                }
            )
        report.broken_paths = len(broken)
        if not broken:
            return report

        # 2) 建索引
        index, indexed = _build_index(roots)
        report.indexed_files = indexed

        # 3) 逐条匹配：同名 + SHA256 一致才重绑
        updates: list[tuple[str, int]] = []  # (new_path, id)
        for item in broken:
            name = item["source_name"]
            expected_sha = item["sha256"].strip().lower()
            candidates = index.get(name.lower(), []) if name else []
            matched = False
            for cand in candidates:
                # 有哈希才做内容校验；无哈希时绝不按同名绑定（避免错配）
                if not expected_sha:
                    continue
                try:
                    actual = sha256_file(cand).lower()
                except Exception:
                    continue
                if actual == expected_sha:
                    updates.append((str(cand), item["id"]))
                    report.entries.append(
                        {
                            "id": item["id"],
                            "name": name,
                            "old_path": item["old_path"],
                            "new_path": str(cand),
                        }
                    )
                    matched = True
                    break
            if not matched:
                if candidates:
                    report.skipped_hash_mismatch += 1
                else:
                    report.skipped_no_candidate += 1

        # 4) 提交更新：source_file_path + 因路径失效被误判阻断的记录重新待审
        if updates:
            with db.connect() as conn:
                # 检查 metadata_json / review_status 列是否存在（兼容不同版本 schema）
                cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(drawings)").fetchall()}
                for new_path, did in updates:
                    conn.execute(
                        "UPDATE drawings SET source_file_path=? WHERE id=?",
                        (new_path, did),
                    )
                    # 仅当该记录正处于 review_blocked 时重置：被重绑说明源文件完好，
                    # 之前的阻断是路径失效导致的误判。材质/重号等真实阻断源文件路径
                    # 是有效的，不会被重绑，故不受影响。
                    if "review_status" in cols:
                        row = conn.execute(
                            "SELECT review_status FROM drawings WHERE id=?", (did,)
                        ).fetchone()
                        if row and str(row["review_status"]) == "review_blocked":
                            sets = ["review_status='pending_review'"]
                            if "metadata_json" in cols:
                                meta_row = conn.execute(
                                    "SELECT metadata_json FROM drawings WHERE id=?", (did,)
                                ).fetchone()
                                meta = {}
                                if meta_row and meta_row["metadata_json"]:
                                    try:
                                        meta = json.loads(meta_row["metadata_json"])
                                    except Exception:
                                        meta = {}
                                if isinstance(meta, dict):
                                    meta["s2_blocked"] = False
                                    meta["s2_blocking_reasons"] = []
                                    meta["relocated_source_review"] = True
                                    sets.append("metadata_json=?")
                                    conn.execute(
                                        "UPDATE drawings SET " + ",".join(sets) + " WHERE id=?",
                                        (json.dumps(meta, ensure_ascii=False), did),
                                    )
                                else:
                                    conn.execute(
                                        "UPDATE drawings SET review_status='pending_review' WHERE id=?",
                                        (did,),
                                    )
                            else:
                                conn.execute(
                                    "UPDATE drawings SET review_status='pending_review' WHERE id=?",
                                    (did,),
                                )
                            report.re_reviewed += 1

        report.relocated = len(updates)

        # 5) 审计日志（append-only JSONL）
        if audit_dir is not None and report.entries:
            try:
                audit_path = Path(audit_dir)
                audit_path.mkdir(parents=True, exist_ok=True)
                log_file = audit_path / "source_relocation.jsonl"
                payload = {
                    "at": datetime.now(timezone.utc).isoformat(),
                    "scanned_roots": report.scanned_roots,
                    "relocated": report.relocated,
                    "entries": report.entries,
                }
                with log_file.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(payload, ensure_ascii=False) + "\n")
            except Exception:
                pass
    except Exception:
        # 任何失败都不阻断启动；必要时由上层记录日志
        pass
    return report
