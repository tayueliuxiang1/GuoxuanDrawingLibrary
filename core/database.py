"""SQLite 数据库管理模块（阶段 1 独立审校与业务闭环融合版）。

负责连接生命周期、Schema 自动初始化与字段升级、多图库维护、审校中拦截门禁、
乐观锁版本控制、已有材质防覆盖保护、图库检索与仪表盘汇总指标持久化。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from core.hashing import sha256_file
from core.sqlite_access import open_database, same_database

LOCKED_REVIEW_STATUSES = frozenset({"reviewing", "review_blocked", "needs_reconcile"})

# 数据库结构版本（PRAGMA user_version）。
# 0 = V1 原始建库（历史存量库默认值，缺省未写 user_version）
# 1 = 引入 user_version 显式版本化 + 冷备机制后的稳态结构
SCHEMA_USER_VERSION = 1

# 表结构升级前自动冷备，按时间保留最近 N 份
DB_COLD_BACKUP_KEEP = 7

ADMISSION_STATUS_PENDING = "pending_review"
ADMISSION_STATUS_APPROVED = "approved"
ADMISSION_STATUS_VOID = "void"
ADMISSION_STATUS_FAILED = "failed"


class DatabaseSchemaUpgradeRequired(RuntimeError):
    """The selected production database requires an explicit schema operation."""


def utc_now_iso() -> str:
    """生成带时区的标准 ISO-8601 时间字符串。"""
    return datetime.now(timezone.utc).astimezone().isoformat()


class DatabaseManager:
    """国轩图库管理系统 SQLite 数据访问层。"""

    def __init__(
        self,
        db_path: str | Path,
        schema_path: Optional[str | Path] = None,
        *,
        backup_dir: Optional[str | Path] = None,
        allow_auto_schema_init: bool = True,
        schema_manifest_path: Optional[str | Path] = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.allow_auto_schema_init = bool(allow_auto_schema_init)
        if self.allow_auto_schema_init:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.schema_path = (
            Path(schema_path)
            if schema_path
            else Path(__file__).resolve().parent.parent / "database" / "schema.sql"
        )
        self.schema_manifest_path = (
            Path(schema_manifest_path)
            if schema_manifest_path
            else Path(__file__).resolve().parent.parent / "database" / "schema_manifest.json"
        )
        # 冷备目录：优先使用显式注入路径（隔离环境下绝不按父目录猜测硬编码）；
        # 仅当调用方未传且使用传统两级结构时回退，保持向后兼容。
        if backup_dir is not None:
            self.backup_dir = Path(backup_dir)
        else:
            self.backup_dir = self.db_path.parent.parent / "sandbox" / "_db_snapshots"

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """创建线程安全短连接，开启外键约束并自动提交或回滚。"""
        conn = open_database(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _migrate_drawings_columns(conn: sqlite3.Connection) -> None:
        cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(drawings)").fetchall()
        }
        if not cols:
            return
        if "agent_run_id" not in cols:
            conn.execute("ALTER TABLE drawings ADD COLUMN agent_run_id TEXT DEFAULT ''")
        if "unit_id" not in cols:
            conn.execute("ALTER TABLE drawings ADD COLUMN unit_id TEXT DEFAULT ''")
        if "version" not in cols:
            conn.execute("ALTER TABLE drawings ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
        if "is_countersigned" not in cols:
            conn.execute("ALTER TABLE drawings ADD COLUMN is_countersigned INTEGER NOT NULL DEFAULT 0")
        if "countersign_source" not in cols:
            conn.execute("ALTER TABLE drawings ADD COLUMN countersign_source TEXT DEFAULT ''")
        if "organized_path" not in cols:
            conn.execute("ALTER TABLE drawings ADD COLUMN organized_path TEXT DEFAULT ''")
        if "organized_status" not in cols:
            conn.execute(
                "ALTER TABLE drawings ADD COLUMN organized_status TEXT NOT NULL DEFAULT 'unorganized'"
            )
        if "void_status" not in cols:
            conn.execute(
                "ALTER TABLE drawings ADD COLUMN void_status TEXT NOT NULL DEFAULT 'valid'"
            )
            # 对存量历史数据库中旧 review_status='void' 记录平稳补全三态初始状态
            conn.execute(
                """
                UPDATE drawings
                SET void_status = CASE
                    WHEN EXISTS (
                        SELECT 1 FROM review_history rh
                        WHERE rh.drawing_id = drawings.id AND rh.action IN ('mark_void', 'confirm_void')
                    ) THEN 'void'
                    ELSE 'suspected_void'
                END
                WHERE review_status = 'void'
                """
            )
        if "void_evidence_json" not in cols:
            conn.execute("ALTER TABLE drawings ADD COLUMN void_evidence_json TEXT DEFAULT '{}'")
        if "admission_status" not in cols:
            conn.execute(
                "ALTER TABLE drawings ADD COLUMN admission_status TEXT NOT NULL DEFAULT 'pending_review'"
            )
            conn.execute(
                """
                UPDATE drawings
                SET admission_status = CASE
                    WHEN COALESCE(void_status, 'valid') = 'void' OR review_status = 'void' THEN 'void'
                    WHEN review_status IN ('review_blocked', 'needs_reconcile', 'rejected') THEN 'failed'
                    WHEN review_status = 'confirmed' AND COALESCE(organized_path, '') != '' THEN 'approved'
                    ELSE 'pending_review'
                END
                """
            )
        if "staging_file_path" not in cols:
            conn.execute("ALTER TABLE drawings ADD COLUMN staging_file_path TEXT DEFAULT ''")
        if "official_file_path" not in cols:
            conn.execute("ALTER TABLE drawings ADD COLUMN official_file_path TEXT DEFAULT ''")
            conn.execute(
                """
                UPDATE drawings
                SET official_file_path = organized_path
                WHERE admission_status = 'approved' AND COALESCE(organized_path, '') != ''
                """
            )
        if "approved_at" not in cols:
            conn.execute("ALTER TABLE drawings ADD COLUMN approved_at TEXT DEFAULT ''")
        if "approved_by" not in cols:
            conn.execute("ALTER TABLE drawings ADD COLUMN approved_by TEXT DEFAULT ''")

    def _read_user_version(self) -> int:
        """读取 PRAGMA user_version；库不可读时按 0 处理。"""
        try:
            with self.connect() as conn:
                row = conn.execute("PRAGMA user_version").fetchone()
            return int(row[0]) if row is not None else 0
        except Exception:
            return 0

    def _cold_backup(self, *, reason: str) -> Optional[Path]:
        """表结构升级前对当前库做一致性冷备；失败不阻断启动（返回 None 并由调用方记录）。"""
        try:
            if not self.db_path.is_file() or self.db_path.stat().st_size == 0:
                return None
            bdir = Path(self.backup_dir)
            bdir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            target = bdir / f"{self.db_path.stem}_{stamp}.db"
            seq = 1
            while target.exists():
                target = bdir / f"{self.db_path.stem}_{stamp}_{seq}.db"
                seq += 1
            # 用 SQLite 在线备份 API 取一致性快照：WAL 模式下直接复制文件可能拿到半写状态
            src_conn = open_database(self.db_path, readonly=True, timeout=30.0)
            try:
                dst_conn = open_database(target)
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
            finally:
                src_conn.close()
            self._prune_cold_backups(bdir)
            return target
        except Exception:
            return None

    @staticmethod
    def _prune_cold_backups(bdir: Path, keep: int = DB_COLD_BACKUP_KEEP) -> None:
        """按修改时间保留最近 keep 份冷备，其余删除。"""
        try:
            files = sorted(
                (p for p in bdir.glob("*.db") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for stale in files[keep:]:
                try:
                    stale.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def initialize(self, *, production: bool = False) -> None:
        """执行 schema.sql 初始化所有数据表与索引，并安全迁移缺失列。

        启动加固：
        1. 校验 PRAGMA user_version，判断是否需要结构升级；
        2. 存在既有数据表且版本落后时，先自动冷备当前 .db 至 sandbox/_db_snapshots/（保留最近 7 份）；
        3. 升级完成后回写目标 user_version，避免每次启动重复冷备。
        """
        formal = Path(__file__).resolve().parent.parent / "database" / "guoxuan_library.db"
        if production or not self.allow_auto_schema_init or same_database(self.db_path, formal):
            self.check_production_schema()
            return
        if not self.schema_path.is_file():
            raise FileNotFoundError(f"数据库 Schema 文件不存在: {self.schema_path}")
        sql = self.schema_path.read_text(encoding="utf-8")

        with self.connect() as conn:
            has_drawings = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='drawings'"
            ).fetchone()
        current_version = self._read_user_version()

        # 仅对"已有业务表的存量库"做升级前冷备；空库首次建库无需备份
        needs_upgrade = bool(has_drawings) and current_version < SCHEMA_USER_VERSION
        if needs_upgrade:
            self._cold_backup(
                reason=f"schema_upgrade_v{current_version}_to_v{SCHEMA_USER_VERSION}"
            )

        with self.connect() as conn:
            if has_drawings:
                self._migrate_drawings_columns(conn)
            conn.executescript(sql)
            self._migrate_drawings_columns(conn)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_drawings_run_unit ON drawings(agent_run_id, unit_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_drawings_admission ON drawings(admission_status, void_status, review_status)"
            )
            self._init_ledger_tables(conn)
            self._init_review_decisions(conn)
            from core.agent.ledger import AGENT_LEDGER_SCHEMA_SQL

            conn.executescript(AGENT_LEDGER_SCHEMA_SQL)
            if current_version < SCHEMA_USER_VERSION:
                conn.execute(f"PRAGMA user_version = {int(SCHEMA_USER_VERSION)}")

    def verify_schema_manifest(self, conn: sqlite3.Connection) -> None:
        """依据 database/schema_manifest.json 逐表、逐列、逐索引全量核对数据库结构。"""
        if not self.schema_manifest_path.is_file():
            raise DatabaseSchemaUpgradeRequired(f"缺少权威 Schema 清单文件: {self.schema_manifest_path}")
        manifest = json.loads(self.schema_manifest_path.read_text(encoding="utf-8"))
        expected_version = int(manifest.get("schema_user_version", SCHEMA_USER_VERSION))
        actual_version = conn.execute("PRAGMA user_version").fetchone()[0]
        if actual_version != expected_version:
            raise DatabaseSchemaUpgradeRequired(
                f"结构版本不匹配：预期 user_version={expected_version}，实际={actual_version}"
            )

        actual_tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        }
        expected_tables = dict(manifest.get("tables") or {})
        missing_tables = sorted(set(expected_tables) - actual_tables)
        if missing_tables:
            raise DatabaseSchemaUpgradeRequired(f"数据库缺少必要数据表: {', '.join(missing_tables)}")

        for tbl_name, tbl_spec in expected_tables.items():
            actual_cols = {
                str(r[1]): {
                    "type": str(r[2] or "").upper(),
                    "notnull": bool(r[3]),
                    "pk": int(r[5]),
                }
                for r in conn.execute(f"PRAGMA table_info({tbl_name})")
            }
            for col in tbl_spec.get("columns") or []:
                c_name = str(col["name"])
                if c_name not in actual_cols:
                    raise DatabaseSchemaUpgradeRequired(f"表 {tbl_name} 缺少字段 {c_name}")
                if actual_cols[c_name]["type"] != str(col.get("type") or "").upper():
                    raise DatabaseSchemaUpgradeRequired(
                        f"表 {tbl_name}.{c_name} 字段类型漂移: {actual_cols[c_name]['type']} != {col.get('type')}"
                    )

        actual_indexes = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'")
        }
        expected_indexes = set((manifest.get("indexes") or {}).keys())
        missing_indexes = sorted(expected_indexes - actual_indexes)
        if missing_indexes:
            raise DatabaseSchemaUpgradeRequired(f"数据库缺少必要索引: {', '.join(missing_indexes)}")

    def check_production_schema(self) -> None:
        """Validate an existing library at startup without executing initialization DDL."""
        from contextlib import closing

        if not self.db_path.is_file():
            raise DatabaseSchemaUpgradeRequired("正式库不存在，需要通过受控流程创建。")
        with closing(open_database(self.db_path, readonly=True)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version != SCHEMA_USER_VERSION:
                raise DatabaseSchemaUpgradeRequired("正式库结构版本不匹配，需要授权后迁移。")
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='drawings'").fetchone():
                raise DatabaseSchemaUpgradeRequired("正式库缺少图纸表，需要人工核查。")
            with closing(sqlite3.connect(":memory:")) as expected:
                self._init_review_decisions(expected)
                query = "SELECT type, name, sql FROM sqlite_master WHERE tbl_name = 'review_decisions'"
                if set(conn.execute(query)) != set(expected.execute(query)):
                    raise DatabaseSchemaUpgradeRequired("正式库审校决策结构不匹配，需要授权后迁移。")
            if self.schema_manifest_path.is_file():
                self.verify_schema_manifest(conn)

    @staticmethod
    def _init_ledger_tables(conn: sqlite3.Connection) -> None:
        """在现有 SQLite 库上安全创建只读当前总账关联索引表（不改动受保护 L3 schema.sql）。"""
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS ledger_imports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                library_id INTEGER REFERENCES libraries(id) ON DELETE SET NULL,
                workbook_path TEXT NOT NULL,
                workbook_sha256 TEXT NOT NULL,
                drawing_dir_path TEXT NOT NULL,
                total_records INTEGER NOT NULL DEFAULT 0,
                matched_records INTEGER NOT NULL DEFAULT 0,
                unmatched_records INTEGER NOT NULL DEFAULT 0,
                manual_confirm_records INTEGER NOT NULL DEFAULT 0,
                duplicate_no_records INTEGER NOT NULL DEFAULT 0,
                material_conflict_records INTEGER NOT NULL DEFAULT 0,
                unlinked_files_count INTEGER NOT NULL DEFAULT 0,
                images_extracted_count INTEGER NOT NULL DEFAULT 0,
                ambiguous_images_count INTEGER NOT NULL DEFAULT 0,
                summary_json TEXT DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(workbook_path, drawing_dir_path)
            );

            CREATE TABLE IF NOT EXISTS ledger_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                import_id INTEGER NOT NULL REFERENCES ledger_imports(id) ON DELETE CASCADE,
                sheet_name TEXT NOT NULL,
                row_index INTEGER NOT NULL,
                seq_no TEXT DEFAULT '',
                project_no TEXT DEFAULT '',
                raw_drawing_no TEXT NOT NULL,
                normalized_drawing_no TEXT NOT NULL,
                drawing_title TEXT DEFAULT '',
                material TEXT DEFAULT '',
                width_mm TEXT DEFAULT '',
                height_mm TEXT DEFAULT '',
                profile_type TEXT DEFAULT '',
                category_hint TEXT DEFAULT '',
                section_image_path TEXT DEFAULT '',
                image_bind_status TEXT NOT NULL DEFAULT 'none',
                image_note TEXT DEFAULT '',
                matched_file_types TEXT NOT NULL DEFAULT '-',
                matched_file_count INTEGER NOT NULL DEFAULT 0,
                match_status TEXT NOT NULL DEFAULT '未找到对应图纸',
                has_duplicate_no INTEGER NOT NULL DEFAULT 0,
                has_material_conflict INTEGER NOT NULL DEFAULT 0,
                material_conflict_detail TEXT DEFAULT '',
                raw_fields_json TEXT DEFAULT '{}',
                manual_note TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ledger_images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                import_id INTEGER NOT NULL REFERENCES ledger_imports(id) ON DELETE CASCADE,
                sheet_name TEXT NOT NULL,
                image_source TEXT NOT NULL,
                shape_name TEXT DEFAULT '',
                anchor_row INTEGER DEFAULT 0,
                anchor_col INTEGER DEFAULT 0,
                row_span TEXT DEFAULT '',
                asset_path TEXT DEFAULT '',
                image_sha256 TEXT DEFAULT '',
                bind_status TEXT NOT NULL,
                bind_note TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS ledger_file_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                import_id INTEGER NOT NULL REFERENCES ledger_imports(id) ON DELETE CASCADE,
                record_id INTEGER NOT NULL REFERENCES ledger_records(id) ON DELETE CASCADE,
                file_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                file_ext TEXT NOT NULL,
                file_role TEXT NOT NULL,
                is_duplicate_copy INTEGER NOT NULL DEFAULT 0,
                is_countersigned INTEGER NOT NULL DEFAULT 0,
                detected_drawing_no TEXT NOT NULL,
                extracted_material TEXT DEFAULT '',
                material_variants_json TEXT DEFAULT '[]',
                material_conflict INTEGER NOT NULL DEFAULT 0,
                conflict_detail TEXT DEFAULT '',
                file_size INTEGER NOT NULL DEFAULT 0,
                is_confirmed INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS ledger_unlinked_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                import_id INTEGER NOT NULL REFERENCES ledger_imports(id) ON DELETE CASCADE,
                file_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                file_ext TEXT NOT NULL,
                file_role TEXT NOT NULL,
                detected_drawing_no TEXT DEFAULT '',
                extracted_material TEXT DEFAULT '',
                reason TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_ledger_rec_import_no
                ON ledger_records(import_id, normalized_drawing_no);
            CREATE INDEX IF NOT EXISTS idx_ledger_rec_import_status
                ON ledger_records(import_id, match_status, has_duplicate_no, has_material_conflict);
            CREATE INDEX IF NOT EXISTS idx_ledger_links_record
                ON ledger_file_links(record_id);
            CREATE INDEX IF NOT EXISTS idx_ledger_unlinked_import
                ON ledger_unlinked_files(import_id);
            CREATE INDEX IF NOT EXISTS idx_ledger_images_import
                ON ledger_images(import_id, bind_status);
            CREATE INDEX IF NOT EXISTS idx_drawings_library_admission_number
                ON drawings(library_id,admission_status,void_status,drawing_no);
            CREATE INDEX IF NOT EXISTS idx_ledger_import_material_number
                ON ledger_records(import_id,material,normalized_drawing_no);
            """
        )

    @staticmethod
    def _init_review_decisions(conn: sqlite3.Connection) -> None:
        """创建工程冲突人工决定表（不改动受保护 L3 schema.sql，沿用 ledger 索引表迁移先例）。

        review_history 属于入库过程操作历史，不能作为入库前审批凭据；本表独立记录
        "先决定、后入库"的人工决定，并与图纸版本/哈希、总账指纹、规则指纹及政策版本绑定。
        凭据匹配只由 Core 依据受控数据库记录完成，不信任调用方传入的 reviewer/comment/布尔参数。
        """
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS review_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                drawing_id INTEGER NOT NULL REFERENCES drawings(id) ON DELETE CASCADE,
                drawing_version INTEGER NOT NULL,
                derived_sha256 TEXT NOT NULL DEFAULT '',
                ledger_record_id INTEGER,
                ledger_fingerprint TEXT NOT NULL DEFAULT '',
                rule_fingerprint TEXT NOT NULL,
                rule_policy_version TEXT NOT NULL,
                decision TEXT NOT NULL CHECK(decision IN ('approve','reject')),
                reason TEXT NOT NULL DEFAULT '',
                operator TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                consumed_operation_id TEXT DEFAULT '',
                consumed_at TEXT DEFAULT '',
                UNIQUE(drawing_id, drawing_version, rule_fingerprint, ledger_fingerprint, rule_policy_version, decision)
            );
            CREATE INDEX IF NOT EXISTS idx_review_decisions_match
                ON review_decisions(drawing_id, drawing_version, rule_fingerprint, decision, consumed_operation_id);
            """
        )

    def list_tables(self) -> List[str]:
        """返回当前数据库中的所有用户表名。"""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            return [r["name"] for r in rows]

    # --- 系统键值状态 ---
    def get_state(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM system_state WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO system_state(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, value, now),
            )

    # --- 多图库管理 ---
    def create_library(
        self,
        code: str,
        name: str,
        root_path: str,
        *,
        excel_catalog_path: str = "",
        description: str = "",
    ) -> int:
        now = utc_now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO libraries(code, name, root_path, excel_catalog_path, description, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (code, name, root_path, excel_catalog_path, description, now, now),
            )
            return int(cur.lastrowid)

    def rename_library(self, library_id: int, name: str, *, expected_code: str | None = None) -> bool:
        """重命名图库；返回是否实际改写。可用于现场旧库的无损升级改名。"""
        clean = str(name or "").strip()
        if not clean:
            raise ValueError("图库名称不能为空")
        now = utc_now_iso()
        with self.connect() as conn:
            row = conn.execute("SELECT code, name FROM libraries WHERE id = ?", (library_id,)).fetchone()
            if not row:
                raise ValueError(f"图库记录不存在: id={library_id}")
            if expected_code is not None and str(row["code"]) != expected_code:
                raise ValueError(f"图库编码不匹配: 预期 {expected_code}，实际 {row['code']}")
            if str(row["name"]) == clean:
                return False
            conn.execute("UPDATE libraries SET name = ?, updated_at = ? WHERE id = ?",
                         (clean, now, library_id))
            return True

    def list_libraries(self, active_only: bool = False) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM libraries"
        if active_only:
            sql += " WHERE status = 'active'"
        sql += " ORDER BY id ASC"
        with self.connect() as conn:
            rows = conn.execute(sql).fetchall()
            return [dict(r) for r in rows]

    def get_library(self, library_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM libraries WHERE id = ?", (library_id,)).fetchone()
            return dict(row) if row else None

    # --- Dashboard 聚合指标 ---
    def get_dashboard_stats(self, library_id: Optional[int] = None) -> Dict[str, Any]:
        """汇总图库总览、正式入库数、Excel 记录数、待审核与作废/失败数。"""
        with self.connect() as conn:
            lib_count = conn.execute("SELECT COUNT(*) FROM libraries WHERE status='active'").fetchone()[0]

            # 有效 open issue：状态为 open，且若带 unit_id，其对应图纸仍存在。
            # 图纸被清理/覆盖后遗留的 issue 视为“僵尸”，不再计入首页提醒；
            # 无 unit_id 的 task 级 issue（如 s2_review_failed）保留，兼容老数据。
            active_open_cond = (
                "status = 'open' AND ("
                "json_extract(evidence_json, '$.unit_id') IS NULL OR "
                "json_extract(evidence_json, '$.unit_id') = '' OR "
                "json_extract(evidence_json, '$.unit_id') IN "
                "(SELECT unit_id FROM drawings WHERE unit_id IS NOT NULL AND unit_id != '')"
                ")"
            )

            if library_id is not None:
                total_drawings = conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE library_id = ?", (library_id,)
                ).fetchone()[0]
                official_drawings = conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE library_id = ? AND admission_status = 'approved' AND COALESCE(void_status, 'valid') = 'valid'",
                    (library_id,),
                ).fetchone()[0]
                excel_count = conn.execute(
                    "SELECT COUNT(*) FROM excel_records WHERE library_id = ?", (library_id,)
                ).fetchone()[0]
                pending_reviews = conn.execute(
                    """
                    SELECT COUNT(*) FROM drawings
                    WHERE library_id = ?
                      AND COALESCE(admission_status, 'pending_review') != 'approved'
                      AND COALESCE(void_status, 'valid') != 'void'
                      AND review_status NOT IN ('rejected','superseded')
                    """,
                    (library_id,),
                ).fetchone()[0]
                failed_drawings = conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE library_id = ? AND admission_status = 'failed'",
                    (library_id,),
                ).fetchone()[0]
                open_issues = conn.execute(
                    f"SELECT COUNT(*) FROM audit_issues WHERE library_id = ? AND {active_open_cond}",
                    (library_id,),
                ).fetchone()[0]
                suspected_voids = conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE library_id = ? AND void_status = 'suspected_void'",
                    (library_id,),
                ).fetchone()[0]
                confirmed_voids = conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE library_id = ? AND void_status = 'void'",
                    (library_id,),
                ).fetchone()[0]
            else:
                total_drawings = conn.execute("SELECT COUNT(*) FROM drawings").fetchone()[0]
                official_drawings = conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE admission_status = 'approved' AND COALESCE(void_status, 'valid') = 'valid'"
                ).fetchone()[0]
                excel_count = conn.execute("SELECT COUNT(*) FROM excel_records").fetchone()[0]
                pending_reviews = conn.execute(
                    """
                    SELECT COUNT(*) FROM drawings
                    WHERE COALESCE(admission_status, 'pending_review') != 'approved'
                      AND COALESCE(void_status, 'valid') != 'void'
                      AND review_status NOT IN ('rejected','superseded')
                    """
                ).fetchone()[0]
                failed_drawings = conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE admission_status = 'failed'"
                ).fetchone()[0]
                open_issues = conn.execute(
                    f"SELECT COUNT(*) FROM audit_issues WHERE {active_open_cond}"
                ).fetchone()[0]
                suspected_voids = conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE void_status = 'suspected_void'"
                ).fetchone()[0]
                confirmed_voids = conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE void_status = 'void'"
                ).fetchone()[0]

            recent_tasks = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM tasks ORDER BY created_at DESC LIMIT 10"
                ).fetchall()
            ]
            recent_issues = [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM audit_issues WHERE {active_open_cond} "
                    "ORDER BY created_at DESC LIMIT 10"
                ).fetchall()
            ]

        return {
            "libraries_count": lib_count,
            "drawings_count": official_drawings,
            "official_drawings_count": official_drawings,
            "total_drawings_count": total_drawings,
            "excel_records_count": excel_count,
            "pending_reviews_count": pending_reviews,
            "failed_drawings_count": failed_drawings,
            "open_issues_count": open_issues,
            "suspected_void_count": suspected_voids,
            "confirmed_void_count": confirmed_voids,
            "recent_tasks": recent_tasks,
            "recent_issues": recent_issues,
        }

    @staticmethod
    def _extract_countersign_from_meta(meta_obj: Dict[str, Any], file_format: str) -> tuple[int, str]:
        if str(file_format or "").strip().lower() != "pdf":
            return 0, ""
        if "is_countersigned" in meta_obj:
            flag = 1 if bool(meta_obj.get("is_countersigned")) else 0
            return flag, str(meta_obj.get("countersign_source") or "")
        ev = meta_obj.get("recognition_evidence")
        if isinstance(ev, dict):
            if "is_countersigned" in ev:
                flag = 1 if bool(ev.get("is_countersigned")) else 0
                return flag, str(ev.get("countersign_source") or "")
            vd = ev.get("void_detection")
            if isinstance(vd, dict) and bool(vd.get("void_stamp_exclusive")):
                return 0, str(ev.get("countersign_source") or "")
            for reg in ev.get("ocr_regions") or []:
                if isinstance(reg, dict) and bool(reg.get("stamp_detected")):
                    return 1, "auto_red_stamp_ocr"
            iq = ev.get("image_quality")
            if isinstance(iq, dict) and bool(iq.get("stamp_detected")):
                return 1, "auto_red_stamp_quality"
        return 0, ""

    @staticmethod
    def _resolve_void_state_from_payload(
        *,
        review_status: str,
        meta_obj: Dict[str, Any],
        explicit_status: Optional[str] = None,
        explicit_evidence_json: Optional[str] = None,
    ) -> tuple[str, Dict[str, Any]]:
        """从元数据/识别证据推导三态作废状态（自动检出一律为 suspected_void 疑似作废）。"""
        ev_dict: Dict[str, Any] = {}
        if explicit_evidence_json:
            try:
                parsed = json.loads(explicit_evidence_json)
                if isinstance(parsed, dict):
                    ev_dict = dict(parsed)
            except Exception:
                ev_dict = {}
        rec_ev = meta_obj.get("recognition_evidence")
        vd_meta = meta_obj.get("void_evidence") or (
            rec_ev.get("void_detection") if isinstance(rec_ev, dict) else None
        )
        if not ev_dict and isinstance(vd_meta, dict):
            ev_dict = dict(vd_meta)

        reasons: List[str] = []
        seen_r: set[str] = set()
        for r in ev_dict.get("reasons") or []:
            rs = str(r or "").strip()
            if rs and rs not in seen_r:
                seen_r.add(rs)
                reasons.append(rs)

        matches: List[Dict[str, Any]] = [
            dict(m) for m in (ev_dict.get("matches") or []) if isinstance(m, dict)
        ]
        keywords: List[str] = [
            str(k).strip() for k in (ev_dict.get("keywords") or []) if str(k or "").strip()
        ]
        seen_kw = set(keywords)

        # 融合老版 void_hits 与 S2 独立 obs.void_markers（保持完整作废依据）
        candidate_hits: List[str] = []
        if isinstance(rec_ev, dict):
            candidate_hits.extend(str(x).strip() for x in (rec_ev.get("void_hits") or []) if str(x).strip())
            s2_obs = rec_ev.get("independent_observation")
            if isinstance(s2_obs, dict):
                candidate_hits.extend(str(x).strip() for x in (s2_obs.get("void_markers") or []) if str(x).strip())
        if candidate_hits:
            if "作废文字" not in seen_r and not any(r in seen_r for r in ("作废文字", "作废印章")):
                seen_r.add("作废文字")
                reasons.append("作废文字")
            for hit in candidate_hits:
                if hit not in seen_kw:
                    seen_kw.add(hit)
                    keywords.append(hit)
                if not any(m.get("keyword") == hit for m in matches):
                    matches.append(
                        {"reason": "作废文字", "keyword": hit, "source": "text_marker"}
                    )

        flags = meta_obj.get("anomaly_flags") or []
        auto_detected = bool(
            ev_dict.get("detected")
            or reasons
            or meta_obj.get("is_void")
            or ("void_drawing" in flags)
            or (review_status == "void")
        )

        # 只要是手动明确传入 void（confirmed）才直接落为 'void'；自动检出一律只落为 'suspected_void'
        exp_norm = str(explicit_status or "").strip().lower()
        if exp_norm == "void" and str(ev_dict.get("source") or "") == "manual_confirmed":
            void_status = "void"
        elif auto_detected or exp_norm in ("suspected_void", "void"):
            void_status = "suspected_void"
            if not reasons:
                reasons.append("作废规则命中")
        else:
            void_status = "valid"

        if void_status == "valid":
            return "valid", {}

        out_ev = dict(ev_dict)
        out_ev["detected"] = True
        out_ev["void_status"] = void_status
        out_ev["reasons"] = reasons
        out_ev["keywords"] = keywords
        out_ev["matches"] = matches
        out_ev["source"] = str(out_ev.get("source") or "auto")
        return void_status, out_ev

    @staticmethod
    def _derive_admission_status(
        *,
        review_status: str,
        void_status: str,
        meta_obj: Dict[str, Any],
        current_admission: str = "",
    ) -> str:
        """根据审核与作废状态推导正式入库门禁状态（自动阶段绝不直接设为 approved）。"""
        if current_admission == 'superseded':
            return 'superseded'
        if (
            current_admission == ADMISSION_STATUS_APPROVED
            and void_status == "valid"
            and review_status == "confirmed"
        ):
            return ADMISSION_STATUS_APPROVED
        if void_status == "void":
            return ADMISSION_STATUS_VOID
        if review_status in ("review_blocked", "needs_reconcile", "rejected"):
            return ADMISSION_STATUS_FAILED
        flags = [str(f) for f in (meta_obj.get("anomaly_flags") or [])]
        if meta_obj.get("integrity_ok") is False or "corrupted_file" in flags:
            return ADMISSION_STATUS_FAILED
        return ADMISSION_STATUS_PENDING

    # --- 图纸拆分资产登记与审核管理 ---
    def add_drawing_record(
        self,
        *,
        library_id: int,
        source_name: str,
        source_file_path: str,
        source_sha256: str,
        derived_file_path: str,
        derived_sha256: str,
        file_format: str,
        layout_or_page: str,
        drawing_no: str,
        drawing_title: str = "",
        revision: str = "",
        recognition_confidence: float = 0.0,
        recognition_method: str = "deterministic",
        review_status: str = "pending_review",
        section_image_path: str = "",
        metadata_json: str = "{}",
        agent_run_id: str = "",
        unit_id: str = "",
        is_countersigned: Optional[bool] = None,
        countersign_source: str = "",
        void_status: Optional[str] = None,
        void_evidence_json: Optional[str] = None,
        admission_status: Optional[str] = None,
        staging_file_path: str = "",
        official_file_path: str = "",
    ) -> int:
        now = utc_now_iso()
        meta_obj: Dict[str, Any] = {}
        try:
            parsed = json.loads(metadata_json or "{}")
            if isinstance(parsed, dict):
                meta_obj = parsed
        except Exception:
            meta_obj = {}

        eff_unit_id = unit_id or str(meta_obj.get("unit_id", "") or "")
        eff_run_id = agent_run_id or str(meta_obj.get("agent_run_id", "") or "")
        if eff_unit_id and "unit_id" not in meta_obj:
            meta_obj["unit_id"] = eff_unit_id
        if eff_run_id and "agent_run_id" not in meta_obj:
            meta_obj["agent_run_id"] = eff_run_id

        if is_countersigned is not None and str(file_format or "").strip().lower() == "pdf":
            cs_val = 1 if bool(is_countersigned) else 0
            cs_src = countersign_source or ("manual_on" if cs_val else "manual_off")
        else:
            cs_val, cs_src = self._extract_countersign_from_meta(meta_obj, file_format)
            if countersign_source:
                cs_src = countersign_source
        meta_obj["is_countersigned"] = bool(cs_val)
        if cs_src:
            meta_obj["countersign_source"] = cs_src

        eff_void_status, eff_void_ev = self._resolve_void_state_from_payload(
            review_status=review_status,
            meta_obj=meta_obj,
            explicit_status=void_status,
            explicit_evidence_json=void_evidence_json,
        )
        eff_void_ev_str = json.dumps(eff_void_ev, ensure_ascii=False) if eff_void_ev else "{}"
        meta_obj["void_status"] = eff_void_status
        if eff_void_ev:
            meta_obj["void_evidence"] = eff_void_ev

        eff_admission = (
            str(admission_status).strip()
            if admission_status
            else self._derive_admission_status(
                review_status=review_status,
                void_status=eff_void_status,
                meta_obj=meta_obj,
            )
        )
        meta_obj["admission_status"] = eff_admission

        # 审校中记录在 S2 完成前严禁直接写入已确认图号
        persisted_no = "" if review_status in LOCKED_REVIEW_STATUSES else drawing_no
        final_meta_str = json.dumps(meta_obj, ensure_ascii=False)

        with self.connect() as conn:
            if eff_run_id and eff_unit_id:
                from core.rejected_cleanup import removed_unit_key
                removed = conn.execute("SELECT 1 FROM system_state WHERE key=?",
                                       (removed_unit_key(eff_run_id, eff_unit_id),)).fetchone()
                if removed:
                    raise ValueError("该拆分单元已由用户清除，禁止通过旧任务恢复或重放重新生成记录")
                existing = conn.execute(
                    "SELECT id FROM drawings WHERE agent_run_id = ? AND unit_id = ?",
                    (eff_run_id, eff_unit_id),
                ).fetchone()
                if existing:
                    return int(existing["id"])

            cur = conn.execute(
                """
                INSERT INTO drawings(
                    library_id, agent_run_id, unit_id, version, source_name,
                    source_file_path, source_sha256, derived_file_path, derived_sha256,
                    file_format, layout_or_page, drawing_no, drawing_title, revision,
                    recognition_confidence, recognition_method, review_status,
                    section_image_path, metadata_json, is_countersigned, countersign_source,
                    organized_path, organized_status, void_status, void_evidence_json,
                    admission_status, staging_file_path, official_file_path,
                    approved_at, approved_by,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'unorganized', ?, ?, ?, ?, ?, '', '', ?, ?)
                """,
                (
                    library_id,
                    eff_run_id,
                    eff_unit_id,
                    source_name,
                    source_file_path,
                    source_sha256,
                    derived_file_path,
                    derived_sha256,
                    file_format,
                    layout_or_page,
                    persisted_no,
                    drawing_title,
                    revision,
                    recognition_confidence,
                    recognition_method,
                    review_status,
                    section_image_path,
                    final_meta_str,
                    cs_val,
                    cs_src,
                    eff_void_status,
                    eff_void_ev_str,
                    eff_admission,
                    staging_file_path,
                    official_file_path,
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def stage_run_units_to_pending_review(
        self,
        agent_run_id: str,
        pending_review_dir: str | Path,
        *,
        safety_guard: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """幂等地将拆分子图纸产物放入 PendingReview 暂存区（绝不修改/移动原图，且跳过已正式入库记录）。"""
        staging_root = Path(pending_review_dir).expanduser().resolve()
        if safety_guard is not None:
            safety_guard.assert_writable(staging_root, operation="stage_pending_review")

        run_key = str(agent_run_id or "").strip() or "manual_batch"
        from core.admission import filename_key
        filename_key(run_key)
        batch_dir = (staging_root / run_key).resolve()
        batch_dir.mkdir(parents=True, exist_ok=True)
        now = utc_now_iso()

        staged_count = 0
        skipped_approved = 0
        missing_output = 0

        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM drawings WHERE agent_run_id = ? ORDER BY id ASC",
                (agent_run_id,),
            ).fetchall()

            claimed: set[Path] = set()
            for r in rows:
                sp = str(r["staging_file_path"] or "").strip()
                if sp:
                    rp = Path(sp).resolve()
                    if rp.is_file() and rp.is_relative_to(batch_dir):
                        claimed.add(rp)

            # 批次预检全部新暂存文件名；禁止通过后缀悄悄改变拆分产物原名。
            reserved_names = {p.name.rstrip(" .").casefold() for p in batch_dir.iterdir()}
            for candidate in rows:
                if candidate["admission_status"] == ADMISSION_STATUS_APPROVED:
                    continue
                staged = str(candidate["staging_file_path"] or "")
                if staged and Path(staged).is_file() and Path(staged).resolve().is_relative_to(batch_dir):
                    continue
                derived = str(candidate["derived_file_path"] or "")
                source = str(candidate["source_file_path"] or "")
                if not derived or not Path(derived).is_file() or (source and Path(derived).resolve() == Path(source).resolve()):
                    continue
                key = filename_key(Path(derived).name)
                if key in reserved_names:
                    raise FileExistsError(f"暂存文件名冲突，停止批次且不自动重命名: {Path(derived).name}")
                reserved_names.add(key)

            for r in rows:
                did = int(r["id"])
                cur_adm = str(r["admission_status"] or ADMISSION_STATUS_PENDING)
                cur_off = str(r["official_file_path"] or "").strip()
                if cur_adm == ADMISSION_STATUS_APPROVED and cur_off:
                    skipped_approved += 1
                    continue

                try:
                    meta = json.loads(r["metadata_json"] or "{}")
                    if not isinstance(meta, dict):
                        meta = {}
                except Exception:
                    meta = {}

                rev_st = str(r["review_status"] or "pending_review")
                v_st = str(r["void_status"] or "valid")
                eff_adm = self._derive_admission_status(
                    review_status=rev_st,
                    void_status=v_st,
                    meta_obj=meta,
                    current_admission=cur_adm,
                )

                cur_stg = str(r["staging_file_path"] or "").strip()
                if cur_stg and Path(cur_stg).is_file() and Path(cur_stg).resolve().is_relative_to(batch_dir):
                    staged_path = Path(cur_stg).resolve()
                    if cur_adm != eff_adm:
                        meta["admission_status"] = eff_adm
                        conn.execute(
                            """
                            UPDATE drawings
                            SET admission_status = ?, metadata_json = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (eff_adm, json.dumps(meta, ensure_ascii=False), now, did),
                        )
                    staged_count += 1
                    continue

                der_raw = str(r["derived_file_path"] or "").strip()
                src_raw = str(r["source_file_path"] or "").strip()
                der_p = Path(der_raw).resolve() if der_raw and Path(der_raw).is_file() else None
                src_p = Path(src_raw).resolve() if src_raw else None

                # 仅复制真实拆分子图纸产物；绝不触碰或搬运原始总图
                if der_p is None or (src_p is not None and der_p == src_p):
                    missing_output += 1
                    if cur_adm != eff_adm:
                        meta["admission_status"] = eff_adm
                        conn.execute(
                            """
                            UPDATE drawings
                            SET admission_status = ?, metadata_json = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (eff_adm, json.dumps(meta, ensure_ascii=False), now, did),
                        )
                    continue

                stem = der_p.stem or f"unit_{did}"
                ext = der_p.suffix
                cand = (batch_dir / f"{stem}{ext}").resolve()
                if cand in claimed or cand.exists():
                    raise FileExistsError(f"暂存文件名冲突，禁止覆盖或重命名: {cand.name}")
                claimed.add(cand)

                # 独占创建，防止预检之后出现目标文件时被 copy2 覆盖。
                with cand.open("xb") as target, der_p.open("rb") as source_stream:
                    shutil.copyfileobj(source_stream, target)
                staged_sha = sha256_file(cand)
                if "original_run_derived_path" not in meta:
                    meta["original_run_derived_path"] = str(der_p)
                meta["staging_file_path"] = str(cand)
                meta["admission_status"] = eff_adm

                conn.execute(
                    """
                    UPDATE drawings
                    SET admission_status = ?,
                        staging_file_path = ?,
                        derived_file_path = ?,
                        derived_sha256 = ?,
                        metadata_json = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        eff_adm,
                        str(cand),
                        str(cand),
                        staged_sha,
                        json.dumps(meta, ensure_ascii=False),
                        now,
                        did,
                    ),
                )
                staged_count += 1

        return {
            "agent_run_id": agent_run_id,
            "batch_dir": str(batch_dir),
            "staged_count": staged_count,
            "skipped_approved": skipped_approved,
            "missing_output": missing_output,
        }

    def find_drawing_by_run_unit(self, agent_run_id: str, unit_id: str) -> Optional[Dict[str, Any]]:
        if not agent_run_id or not unit_id:
            return None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM drawings WHERE agent_run_id = ? AND unit_id = ?",
                (agent_run_id, unit_id),
            ).fetchone()
            return dict(row) if row else None

    def list_drawings_by_run(self, agent_run_id: str) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM drawings WHERE agent_run_id = ? ORDER BY id ASC",
                (agent_run_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _build_void_filter_clause(void_status: Optional[str]) -> Optional[str]:
        v = str(void_status or "").strip().lower()
        if not v or v == "all":
            return None
        if v == "valid":
            return "COALESCE(void_status, 'valid') = 'valid'"
        if v == "suspected_void":
            return "void_status = 'suspected_void'"
        if v == "void":
            return "void_status = 'void'"
        if v in ("void_any", "suspected_or_void"):
            return "void_status IN ('suspected_void', 'void')"
        return None

    @staticmethod
    def _build_admission_filter_clause(admission_status: Optional[str]) -> Optional[str]:
        a = str(admission_status or "").strip().lower()
        if not a or a == "all":
            return None
        if a == "approved":
            return "admission_status = 'approved'"
        if a == "pending_queue":
            return (
                "COALESCE(admission_status, 'pending_review') != 'approved' "
                "AND COALESCE(void_status, 'valid') != 'void' "
                "AND review_status NOT IN ('rejected','superseded')"
            )
        if a == "not_approved":
            return "COALESCE(admission_status, 'pending_review') != 'approved'"
        if a in ("pending_review", "void", "failed"):
            return f"admission_status = '{a}'"
        return None

    def list_drawings(
        self,
        library_id: Optional[int] = None,
        *,
        review_status: Optional[str] = None,
        void_status: Optional[str] = None,
        admission_status: Optional[str] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if library_id is not None:
            clauses.append("library_id = ?")
            params.append(library_id)
        if review_status and review_status != "all":
            clauses.append("review_status = ?")
            params.append(review_status)
        v_clause = self._build_void_filter_clause(void_status)
        if v_clause:
            clauses.append(v_clause)
        a_clause = self._build_admission_filter_clause(admission_status)
        if a_clause:
            clauses.append(a_clause)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM drawings {where_sql} ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [dict(r) for r in rows]

    def search_drawings(
        self,
        library_id: Optional[int] = None,
        *,
        keyword: str = "",
        review_status: Optional[str] = None,
        statuses: Optional[List[str]] = None,
        void_status: Optional[str] = None,
        admission_status: Optional[str] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """按图库、状态（或状态集合）、作废状态、入库状态与关键字检索图纸记录。"""
        clauses: List[str] = []
        params: List[Any] = []
        if library_id is not None:
            clauses.append("library_id = ?")
            params.append(library_id)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"review_status IN ({placeholders})")
            params.extend(statuses)
        elif review_status and review_status != "all":
            clauses.append("review_status = ?")
            params.append(review_status)
        v_clause = self._build_void_filter_clause(void_status)
        if v_clause:
            clauses.append(v_clause)
        a_clause = self._build_admission_filter_clause(admission_status)
        if a_clause:
            clauses.append(a_clause)
        kw = (keyword or "").strip()
        if kw:
            like = f"%{kw}%"
            clauses.append(
                "("
                "drawing_no LIKE ? OR drawing_title LIKE ? OR source_name LIKE ? "
                "OR layout_or_page LIKE ? OR source_file_path LIKE ? "
                "OR derived_file_path LIKE ? OR official_file_path LIKE ? "
                "OR staging_file_path LIKE ? OR organized_path LIKE ? "
                "OR metadata_json LIKE ? OR void_evidence_json LIKE ?"
                ")"
            )
            params.extend([like] * 11)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM drawings {where_sql} ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [dict(r) for r in rows]

    def list_official_drawings(
        self, library_id: Optional[int] = None, *, limit: int = 500
    ) -> List[Dict[str, Any]]:
        """仅返回已人工审核正式入库（approved）且有效的图纸。"""
        return self.list_drawings(
            library_id,
            void_status="valid",
            admission_status=ADMISSION_STATUS_APPROVED,
            limit=limit,
        )

    def search_official_drawings(
        self,
        library_id: Optional[int] = None,
        *,
        keyword: str = "",
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """仅检索已人工审核正式入库（approved）且有效的图纸。"""
        return self.search_drawings(
            library_id,
            keyword=keyword,
            void_status="valid",
            admission_status=ADMISSION_STATUS_APPROVED,
            limit=limit,
        )

    def list_void_drawings(
        self,
        library_id: Optional[int] = None,
        *,
        include_suspected: bool = False,
        keyword: str = "",
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """单独检索作废记录（默认只返回已人工确认作废，不混入正式有效库）。"""
        v_filter = "void_any" if include_suspected else "void"
        if keyword.strip():
            return self.search_drawings(
                library_id, keyword=keyword, void_status=v_filter, limit=limit
            )
        return self.list_drawings(library_id, void_status=v_filter, limit=limit)

    def list_pending_review_drawings(
        self,
        library_id: Optional[int] = None,
        *,
        keyword: str = "",
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """返回待人工审核列表（未正式入库、非已确认作废、非已驳回）。"""
        if keyword.strip():
            return self.search_drawings(
                library_id, keyword=keyword, admission_status="pending_queue", limit=limit
            )
        return self.list_drawings(library_id, admission_status="pending_queue", limit=limit)

    def get_drawing(self, drawing_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM drawings WHERE id = ?", (drawing_id,)).fetchone()
            return dict(row) if row else None

    def transition_drawing_s2_verdict(
        self,
        drawing_id: int,
        *,
        expected_version: int,
        new_status: str,
        confirmed_drawing_no: str = "",
        derived_file_path: str = "",
        derived_sha256: str = "",
        metadata_updates: Optional[Dict[str, Any]] = None,
        reviewer: str = "independent-drawing-reviewer@1.1.0",
        comment: str = "",
        manual_release_audit_comment: Optional[str] = None,
    ) -> int:
        """由 S2 独立审校或恢复流程调用的原子状态跃迁接口（校验版本并写入独立审校凭据）。"""
        now = utc_now_iso()
        updates = metadata_updates or {}
        with self.connect() as conn:
            old = conn.execute(
                """
                SELECT id, version, file_format, drawing_no, review_status, derived_file_path,
                       derived_sha256, metadata_json, is_countersigned, countersign_source,
                       void_status, void_evidence_json, admission_status
                FROM drawings WHERE id = ?
                """,
                (drawing_id,),
            ).fetchone()
            if not old:
                raise ValueError(f"图纸记录不存在: id={drawing_id}")
            if int(old["version"]) != int(expected_version):
                raise ValueError(
                    f"S2 状态提交版本冲突: id={drawing_id}, expected={expected_version}, actual={old['version']}"
                )

            try:
                meta = json.loads(old["metadata_json"] or "{}")
                if not isinstance(meta, dict):
                    meta = {}
            except Exception:
                meta = {}

            # 保留既有材质观察与原始文本证据，绝不覆盖历史材质记录
            existing_mat_obs = meta.get("material_observations")
            existing_mat_vars = meta.get("material_variants")
            existing_mat_primary = meta.get("extracted_material")
            meta.update(updates)
            if existing_mat_obs and not updates.get("material_observations"):
                meta["material_observations"] = existing_mat_obs
            if existing_mat_vars and not updates.get("material_variants"):
                meta["material_variants"] = existing_mat_vars
            if existing_mat_primary and not updates.get("extracted_material"):
                meta["extracted_material"] = existing_mat_primary

            if str(old["countersign_source"] or "").startswith("manual_"):
                cs_val = int(old["is_countersigned"] or 0)
                cs_src = str(old["countersign_source"] or "")
            else:
                cs_val, cs_src = self._extract_countersign_from_meta(meta, str(old["file_format"] or ""))
            meta["is_countersigned"] = bool(cs_val)
            if cs_src:
                meta["countersign_source"] = cs_src

            eff_void_status, eff_void_ev = self._resolve_void_state_from_payload(
                review_status=new_status,
                meta_obj=meta,
                explicit_status=None,
                explicit_evidence_json=str(old["void_evidence_json"] or "") if not meta.get("recognition_evidence", {}).get("void_detection") else None,
            )
            eff_void_ev_str = json.dumps(eff_void_ev, ensure_ascii=False) if eff_void_ev else "{}"
            meta["void_status"] = eff_void_status
            if eff_void_ev:
                meta["void_evidence"] = eff_void_ev

            eff_admission = self._derive_admission_status(
                review_status=new_status,
                void_status=eff_void_status,
                meta_obj=meta,
                current_admission=str(old["admission_status"] or ""),
            )
            meta["admission_status"] = eff_admission

            final_no = confirmed_drawing_no if new_status in ("auto_confirmed", "void") else ""
            final_derived_path = derived_file_path if derived_file_path else str(old["derived_file_path"] or "")
            final_derived_sha = derived_sha256 if derived_sha256 else str(old["derived_sha256"] or "")
            new_ver = int(old["version"]) + 1
            res = conn.execute(
                """
                UPDATE drawings
                SET drawing_no = ?,
                    review_status = ?,
                    derived_file_path = ?,
                    derived_sha256 = ?,
                    metadata_json = ?,
                    is_countersigned = ?,
                    countersign_source = ?,
                    void_status = ?,
                    void_evidence_json = ?,
                    admission_status = ?,
                    version = ?,
                    updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (
                    final_no,
                    new_status,
                    final_derived_path,
                    final_derived_sha,
                    json.dumps(meta, ensure_ascii=False),
                    cs_val,
                    cs_src,
                    eff_void_status,
                    eff_void_ev_str,
                    eff_admission,
                    new_ver,
                    now,
                    drawing_id,
                    expected_version,
                ),
            )
            if res.rowcount != 1:
                raise ValueError(f"S2 状态并发写入冲突: id={drawing_id}")

            conn.execute(
                """
                INSERT INTO review_history(
                    drawing_id, action, old_drawing_no, new_drawing_no,
                    old_status, new_status, comment, reviewer, created_at
                )
                VALUES (?, 's2_independent_verdict', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    drawing_id,
                    old["drawing_no"],
                    final_no,
                    old["review_status"],
                    new_status,
                    comment or f"S2独立审校裁决 -> {new_status}",
                    reviewer,
                    now,
                ),
            )
            if manual_release_audit_comment is not None:
                conn.execute(
                    """
                    INSERT INTO review_history(
                        drawing_id, action, old_drawing_no, new_drawing_no,
                        old_status, new_status, comment, reviewer, created_at
                    )
                    VALUES (?, 'manual_release_s2', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        drawing_id, old["drawing_no"], final_no, old["review_status"],
                        new_status, manual_release_audit_comment, reviewer, now,
                    ),
                )
            return new_ver

    @staticmethod
    def _close_non_material_issues_for_unit(
        conn: sqlite3.Connection,
        *,
        library_id: int,
        unit_id: str,
        resolved_no: str,
        now: str,
    ) -> None:
        """人工审核（确认/作废/驳回）后关闭该单元的全部未处理异常。

        历史实现曾跳过 material_conflict，导致材质冲突经人工采用后仍反复提醒；
        现统一关闭，但仅关闭同一 unit_id 的异常，不影响其它图纸或历史审计记录。
        方法名保留兼容，调用方无需改动。
        """
        if not unit_id:
            return
        open_rows = conn.execute(
            "SELECT id, issue_type, drawing_no, evidence_json FROM audit_issues WHERE library_id = ? AND status = 'open'",
            (library_id,),
        ).fetchall()
        for issue_row in open_rows:
            try:
                ev_obj = json.loads(issue_row["evidence_json"] or "{}")
            except Exception:
                ev_obj = {}
            if isinstance(ev_obj, dict) and str(ev_obj.get("unit_id") or "") == unit_id:
                eff_no = resolved_no or str(issue_row["drawing_no"] or "")
                conn.execute(
                    "UPDATE audit_issues SET status = 'fixed', drawing_no = ?, resolved_at = ? WHERE id = ?",
                    (eff_no, now, int(issue_row["id"])),
                )

    def ignore_audit_issue(self, issue_id: int) -> bool:
        """人工关闭单条异常提醒：open -> ignored，写 resolved_at。返回是否确实关闭了一条。"""
        now = utc_now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE audit_issues SET status = 'ignored', resolved_at = ? "
                "WHERE id = ? AND status = 'open'",
                (now, int(issue_id)),
            )
            return cur.rowcount > 0

    def ignore_all_open_issues(self, library_id: Optional[int] = None) -> int:
        """批量关闭异常提醒（可按图库限定）：open -> ignored，返回关闭条数。

        仅改 audit_issues 状态，不触碰图纸、文件与审计日志；重复的既有 ignored/fixed 不受影响。
        """
        now = utc_now_iso()
        with self.connect() as conn:
            if library_id is None:
                cur = conn.execute(
                    "UPDATE audit_issues SET status = 'ignored', resolved_at = ? WHERE status = 'open'",
                    (now,),
                )
            else:
                cur = conn.execute(
                    "UPDATE audit_issues SET status = 'ignored', resolved_at = ? "
                    "WHERE status = 'open' AND library_id = ?",
                    (now, int(library_id)),
                )
            return int(cur.rowcount)

    def restore_audit_issue(self, issue_id: int) -> bool:
        """撤销忽略：ignored -> open，清空 resolved_at。返回是否确实恢复了一条。"""
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE audit_issues SET status = 'open', resolved_at = NULL "
                "WHERE id = ? AND status = 'ignored'",
                (int(issue_id),),
            )
            return cur.rowcount > 0

    def restore_all_ignored_issues(self, library_id: Optional[int] = None) -> int:
        """撤销全部忽略（可按图库限定）：ignored -> open，返回恢复条数。"""
        with self.connect() as conn:
            if library_id is None:
                cur = conn.execute(
                    "UPDATE audit_issues SET status = 'open', resolved_at = NULL WHERE status = 'ignored'"
                )
            else:
                cur = conn.execute(
                    "UPDATE audit_issues SET status = 'open', resolved_at = NULL "
                    "WHERE status = 'ignored' AND library_id = ?",
                    (int(library_id),),
                )
            return int(cur.rowcount)

    def list_ignored_issues(self, library_id: Optional[int] = None, limit: int = 50) -> List[Dict[str, Any]]:
        """列出被忽略的提醒，供“恢复”入口展示。"""
        with self.connect() as conn:
            if library_id is None:
                rows = conn.execute(
                    "SELECT * FROM audit_issues WHERE status='ignored' ORDER BY resolved_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM audit_issues WHERE status='ignored' AND library_id=? "
                    "ORDER BY resolved_at DESC LIMIT ?",
                    (int(library_id), int(limit)),
                ).fetchall()
            return [dict(r) for r in rows]

    def confirm_drawing_void(
        self, drawing_id: int, *, comment: str = "", reviewer: str = "local_user",
        expected_version: Optional[int] = None, pending_review_dir=None,
        official_library_dir=None, safety_guard=None, expected_group_versions=None,
        allow_cross_volume: bool = False,
        allow_missing_ledger_row: bool = False,
        require_missing: bool = False,
    ) -> str:
        """整组作废；待审件留在原位，已入库件通过可恢复日志撤回。"""
        from core.admission import AdmissionService
        AdmissionService(self, safety_guard).execute(
            "void", drawing_id, pending=pending_review_dir, official=official_library_dir,
            comment=comment, reviewer=reviewer, expected_version=expected_version,
            expected_group_versions=expected_group_versions,
            allow_cross_volume=allow_cross_volume,
            allow_missing_ledger_row=allow_missing_ledger_row, require_missing=require_missing,
        )
        return "void"

    def restore_drawing_valid(
        self,
        drawing_id: int,
        *,
        target_review_status: Optional[str] = None,
        comment: str = "",
        reviewer: str = "local_user",
        expected_version: Optional[int] = None,
        expected_group_versions=None,
    ) -> str:
        """Restore a confirmed void group together; suspected void is an individual decision."""
        from core.admission import AdmissionService

        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            members = AdmissionService(self).group(drawing_id, conn)
            primary = next(row for row in members if row['id'] == drawing_id)
            targets = [primary]
            if primary['review_status'] == 'void' and len(members) > 1:
                if any(row['review_status'] != 'void' or row['void_status'] != 'void' for row in members):
                    raise ValueError('图组含未确认作废的成员，请先核对')
                if expected_group_versions is not None and expected_group_versions != {
                        row['id']: row['version'] for row in members}:
                    raise ValueError('图组版本已变化，请刷新后重试')
                targets = members
            statuses = {row['id']: self._restore_drawing_valid(conn, row['id'],
                        target_review_status=target_review_status, comment=comment, reviewer=reviewer,
                        expected_version=expected_version if row['id'] == drawing_id else row['version'])
                        for row in targets}
        return statuses[drawing_id]

    def _restore_drawing_valid(
        self, conn, drawing_id, *, target_review_status, comment, reviewer, expected_version,
    ) -> str:
        now = utc_now_iso()
        old = conn.execute(
            """
            SELECT library_id, unit_id, file_format, drawing_no, review_status, version,
                   metadata_json, void_status, void_evidence_json,
                   is_countersigned, countersign_source
            FROM drawings WHERE id = ?
            """,
            (drawing_id,),
        ).fetchone()
        if not old:
            raise ValueError(f"图纸记录不存在: id={drawing_id}")
        cur_status = str(old["review_status"] or "")
        if cur_status=='superseded':
            raise PermissionError('归档版本不能直接审核或驳回，请通过当前正式图纸恢复版本')
        if cur_status in LOCKED_REVIEW_STATUSES:
            raise PermissionError(
                f"图纸 id={drawing_id} 当前处于锁定状态 ({cur_status})，独立审校完成前禁止操作"
            )
        cur_ver = int(old["version"])
        if expected_version is not None and cur_ver != int(expected_version):
            raise ValueError(
                f"记录版本已变化（乐观锁拦截）：页面版本={expected_version}，数据库当前版本={cur_ver}"
            )

        try:
            meta = json.loads(old["metadata_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except Exception:
            meta = {}
        try:
            void_ev = json.loads(old["void_evidence_json"] or "{}")
            if not isinstance(void_ev, dict):
                void_ev = {}
        except Exception:
            void_ev = {}

        dno = str(old["drawing_no"] or "").strip()
        prev_st = str(void_ev.get("previous_review_status") or "").strip()
        if target_review_status:
            next_review_status = str(target_review_status).strip()
        elif prev_st in ("confirmed", "auto_confirmed") and dno:
            next_review_status = prev_st
        elif prev_st == "pending_review":
            next_review_status = "pending_review"
        elif cur_status == "void":
            next_review_status = "pending_review"
        else:
            next_review_status = cur_status or "pending_review"

        prev_reasons = list(void_ev.get("reasons") or [])
        prev_matches = list(void_ev.get("matches") or [])
        restored_ev: Dict[str, Any] = {
            "detected": False,
            "void_status": "valid",
            "reasons": [],
            "matches": [],
            "false_positive_restored": True,
            "restored_from_status": str(old["void_status"] or "suspected_void"),
            "restored_from_reasons": prev_reasons,
            "restored_from_matches": prev_matches,
            "restored_at": now,
            "restored_by": reviewer,
        }
        if comment:
            restored_ev["restore_comment"] = comment

        meta["is_void"] = False
        meta["void_status"] = "valid"
        meta["void_evidence"] = restored_ev
        meta["admission_status"] = ADMISSION_STATUS_PENDING
        meta["anomaly_flags"] = [
            f for f in (meta.get("anomaly_flags") or []) if f != "void_drawing"
        ]

        cs_val = int(old["is_countersigned"] or 0)
        cs_src = str(old["countersign_source"] or "")
        if (
            str(old["file_format"] or "").strip().lower() == "pdf"
            and cs_src == "suppressed_by_void_stamp"
        ):
            cs_val = 1
            cs_src = "auto_red_stamp_restored"
            meta["is_countersigned"] = True
            meta["countersign_source"] = cs_src

        next_ver = cur_ver + 1
        res = conn.execute(
            """
            UPDATE drawings
            SET review_status = ?,
                void_status = 'valid',
                admission_status = ?,
                official_file_path = '',
                void_evidence_json = ?,
                metadata_json = ?,
                is_countersigned = ?,
                countersign_source = ?,
                version = ?,
                updated_at = ?
            WHERE id = ? AND version = ?
            """,
            (
                next_review_status,
                ADMISSION_STATUS_PENDING,
                json.dumps(restored_ev, ensure_ascii=False),
                json.dumps(meta, ensure_ascii=False),
                cs_val,
                cs_src,
                next_ver,
                now,
                drawing_id,
                cur_ver,
            ),
        )
        if res.rowcount != 1:
            raise ValueError(f"并发版本冲突：图纸 id={drawing_id} 已被其他进程更新")

        conn.execute(
            """
            INSERT INTO review_history(
                drawing_id, action, old_drawing_no, new_drawing_no,
                old_status, new_status, comment, reviewer, created_at
            )
            VALUES (?, 'restore_valid', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                drawing_id,
                old["drawing_no"],
                old["drawing_no"],
                cur_status,
                next_review_status,
                comment or f"人工恢复为有效（原依据: {'; '.join(prev_reasons) or '无'}）",
                reviewer,
                now,
            ),
        )
        return next_review_status

    def update_drawing_review(
        self,
        drawing_id: int,
        *,
        new_drawing_no: str,
        new_status: str,
        action: str,
        comment: str = "",
        reviewer: str = "local_user",
        expected_version: Optional[int] = None,
    ) -> None:
        """人工审核提交接口：严格拦截「审校中/审校阻断/待对账」状态，校验乐观锁版本，且绝不覆盖已有材质数据。"""
        if new_status == "void" and action in ("mark_void", "confirm_void"):
            self.confirm_drawing_void(
                drawing_id,
                comment=comment,
                reviewer=reviewer,
                expected_version=expected_version,
            )
            return

        now = utc_now_iso()
        with self.connect() as conn:
            old = conn.execute(
                """
                SELECT library_id, unit_id, drawing_no, review_status, void_status, version,
                       metadata_json, organized_path, organized_status
                FROM drawings WHERE id = ?
                """,
                (drawing_id,),
            ).fetchone()
            if not old:
                raise ValueError(f"图纸记录不存在: id={drawing_id}")

            cur_status = str(old["review_status"] or "")
            cur_void_status = str(old["void_status"] or "valid")
            if cur_status=='superseded':
                raise PermissionError('归档版本不能直接审核或驳回，请通过当前正式图纸恢复版本')
            if cur_status in LOCKED_REVIEW_STATUSES:
                raise PermissionError(
                    f"图纸 id={drawing_id} 当前处于锁定状态 ({cur_status})，独立审校完成并通过前禁止确认、采纳候选或修改入账"
                )
            if new_status == "confirmed" and cur_void_status in ("suspected_void", "void"):
                raise PermissionError(
                    f"图纸 id={drawing_id} 当前处于作废状态 ({cur_void_status})，请先点击「恢复有效」确认非作废后再确认入账"
                )

            cur_ver = int(old["version"])
            if expected_version is not None and cur_ver != int(expected_version):
                raise ValueError(
                    f"记录版本已变化（乐观锁拦截）：页面版本={expected_version}，数据库当前版本={cur_ver}，请先刷新页面"
                )

            # 确认图号时完整保留已有材质证据（extracted_material / material_variants / material_observations）
            try:
                meta = json.loads(old["metadata_json"] or "{}")
                if not isinstance(meta, dict):
                    meta = {}
            except Exception:
                meta = {}
            next_org_status = str(old["organized_status"] or "unorganized")
            if str(old["organized_path"] or "").strip() and new_drawing_no != str(old["drawing_no"] or ""):
                next_org_status = "needs_reorganize"
                meta["organized_status"] = next_org_status
            meta_str = json.dumps(meta, ensure_ascii=False)

            next_ver = cur_ver + 1
            extra_adm = ", admission_status = 'failed'" if new_status == "rejected" else ""
            if new_status == "rejected":
                meta["admission_status"] = ADMISSION_STATUS_FAILED
                meta_str = json.dumps(meta, ensure_ascii=False)
            res = conn.execute(
                f"""
                UPDATE drawings
                SET drawing_no = ?,
                    review_status = ?,
                    recognition_method = CASE WHEN ? != drawing_no THEN 'manual' ELSE recognition_method END,
                    metadata_json = ?,
                    organized_status = ?,
                    version = ?,
                    updated_at = ?{extra_adm}
                WHERE id = ? AND version = ?
                """,
                (new_drawing_no, new_status, new_drawing_no, meta_str, next_org_status, next_ver, now, drawing_id, cur_ver),
            )
            if res.rowcount != 1:
                raise ValueError(f"并发版本冲突：图纸 id={drawing_id} 已被其他进程更新")

            # 人工完成确认/作废/驳回后，关闭该单元的全部待审异常（含材质冲突，
            # 人工已核对采用材质后不再重复提醒）；仅按 unit_id 精确匹配。
            uid = str(old["unit_id"] or meta.get("unit_id") or "").strip()
            if uid and new_status in ("confirmed", "void", "rejected"):
                self._close_non_material_issues_for_unit(
                    conn,
                    library_id=int(old["library_id"]),
                    unit_id=uid,
                    resolved_no=new_drawing_no,
                    now=now,
                )

            conn.execute(
                """
                INSERT INTO review_history(
                    drawing_id, action, old_drawing_no, new_drawing_no,
                    old_status, new_status, comment, reviewer, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    drawing_id,
                    action,
                    old["drawing_no"],
                    new_drawing_no,
                    cur_status,
                    new_status,
                    comment,
                    reviewer,
                    now,
                ),
            )

    def set_drawing_countersign(
        self,
        drawing_id: int,
        is_countersigned: bool,
        *,
        source: str = "",
        comment: str = "",
        reviewer: str = "local_user",
    ) -> None:
        """手动设置或取消图纸会签标记，并保留原有材质与审校状态。"""
        now = utc_now_iso()
        flag_int = 1 if bool(is_countersigned) else 0
        eff_source = source or ("manual_on" if flag_int else "manual_off")
        with self.connect() as conn:
            old = conn.execute(
                """
                SELECT id, drawing_no, review_status, version, metadata_json,
                       is_countersigned, organized_path, organized_status
                FROM drawings WHERE id = ?
                """,
                (drawing_id,),
            ).fetchone()
            if not old:
                raise ValueError(f"图纸记录不存在: id={drawing_id}")
            cur_status = str(old["review_status"] or "")
            if cur_status=='superseded':
                raise PermissionError('归档版本不能修改会签类别，请先受控恢复版本')
            if cur_status in LOCKED_REVIEW_STATUSES:
                raise PermissionError(
                    f"图纸 id={drawing_id} 当前处于锁定状态 ({cur_status})，禁止修改会签标识"
                )
            try:
                meta = json.loads(old["metadata_json"] or "{}")
                if not isinstance(meta, dict):
                    meta = {}
            except Exception:
                meta = {}

            meta["is_countersigned"] = bool(flag_int)
            meta["countersign_source"] = eff_source
            next_org_status = str(old["organized_status"] or "unorganized")
            if str(old["organized_path"] or "").strip() and int(old["is_countersigned"] or 0) != flag_int:
                next_org_status = "needs_reorganize"
                meta["organized_status"] = next_org_status

            cur_ver = int(old["version"])
            next_ver = cur_ver + 1
            res = conn.execute(
                """
                UPDATE drawings
                SET is_countersigned = ?,
                    countersign_source = ?,
                    organized_status = ?,
                    metadata_json = ?,
                    version = ?,
                    updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (
                    flag_int,
                    eff_source,
                    next_org_status,
                    json.dumps(meta, ensure_ascii=False),
                    next_ver,
                    now,
                    drawing_id,
                    cur_ver,
                ),
            )
            if res.rowcount != 1:
                raise ValueError(f"并发版本冲突：图纸 id={drawing_id} 已被其他进程更新")

            conn.execute(
                """
                INSERT INTO review_history(
                    drawing_id, action, old_drawing_no, new_drawing_no,
                    old_status, new_status, comment, reviewer, created_at
                )
                VALUES (?, 'toggle_countersign', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    drawing_id,
                    old["drawing_no"],
                    old["drawing_no"],
                    cur_status,
                    cur_status,
                    comment or ("标记为会签图纸" if flag_int else "取消会签标记"),
                    reviewer,
                    now,
                ),
            )

    def update_drawing_organization(
        self,
        drawing_id: int,
        *,
        organized_path: str,
        organized_status: str,
    ) -> None:
        """更新图纸整理后的归档路径与整理状态（不修改原始审核状态）。"""
        now = utc_now_iso()
        with self.connect() as conn:
            old = conn.execute(
                "SELECT metadata_json FROM drawings WHERE id = ?",
                (drawing_id,),
            ).fetchone()
            if not old:
                raise ValueError(f"图纸记录不存在: id={drawing_id}")
            try:
                meta = json.loads(old["metadata_json"] or "{}")
                if not isinstance(meta, dict):
                    meta = {}
            except Exception:
                meta = {}
            meta["organized_path"] = organized_path
            meta["organized_status"] = organized_status
            conn.execute(
                """
                UPDATE drawings
                SET organized_path = ?,
                    organized_status = ?,
                    metadata_json = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    organized_path,
                    organized_status,
                    json.dumps(meta, ensure_ascii=False),
                    now,
                    drawing_id,
                ),
            )

    def get_drawing_group(self, drawing_id: int) -> List[Dict[str, Any]]:
        """读取稳定图组清单；未关联的历史记录保持独立，不按图号猜测成员。"""
        from core.admission import AdmissionService
        return AdmissionService(self).group(drawing_id)

    def link_drawing_group(self, drawing_ids: List[int], *, expected_versions: Dict[int, int]) -> str:
        """人工确认关联 CAD、普通 PDF 和会签 PDF；仅更新现有 metadata_json。"""
        from core.admission import AdmissionService
        return AdmissionService(self).link(drawing_ids, expected_versions)

    def recover_admission_operations(self, *, official_library_dir, pending_review_dir, safety_guard=None):
        from core.admission import AdmissionService
        return AdmissionService(self, safety_guard).recover(official_library_dir, pending_review_dir)

    def approve_drawing_admission(
        self, drawing_id: int, *, new_drawing_no: str, official_library_dir,
        pending_review_dir=None, safety_guard=None, drawing_title=None,
        manual_confirmed_material=None, is_countersigned=None, allow_restore_valid=False,
        action: str = "confirm", comment: str = "", reviewer: str = "local_user",
        expected_version: Optional[int] = None, simulate_db_error_after_move: bool = False,
        expected_group_versions=None, allow_cross_volume: bool = False,
        allow_ambiguous_ledger: bool = False,
    ) -> Dict[str, Any]:
        """整组预检、平铺不覆盖移动、单事务提交，失败按持久日志恢复。"""
        from core.admission import AdmissionService
        return AdmissionService(self, safety_guard).execute(
            "approve", drawing_id, new_drawing_no=new_drawing_no,
            official=official_library_dir, pending=pending_review_dir,
            drawing_title=drawing_title, manual_confirmed_material=manual_confirmed_material,
            is_countersigned=is_countersigned, allow_restore_valid=allow_restore_valid,
            action=action, comment=comment, reviewer=reviewer, expected_version=expected_version,
            simulate_db_error_after_move=simulate_db_error_after_move,
            expected_group_versions=expected_group_versions,
            allow_cross_volume=allow_cross_volume,
            allow_ambiguous_ledger=allow_ambiguous_ledger,
        )

    def promote_auto_confirmed(
        self, library_id: Optional[int] = None, *, reviewer: str = "local_user",
        comment: str = "一键保存预确认图号入库",
        official_library_dir: Optional[str | Path] = None,
        pending_review_dir: Optional[str | Path] = None,
        safety_guard: Optional[Any] = None,
        failures: Optional[List[str]] = None,
        candidate_ids: Optional[List[int]] = None,
        expected_versions: Optional[Dict[int, int]] = None,
        allow_cross_volume: bool = False,
    ) -> List[int]:
        """逐组提交预确认图纸；一组失败不阻止其余组，保留失败原因。"""
        with self.connect() as conn:
            candidates = [dict(r) for r in conn.execute(
                "SELECT * FROM drawings WHERE " + ("review_status='auto_confirmed' " if candidate_ids is None else "1=1 ")
                + ("AND library_id=? " if library_id is not None else "") + "ORDER BY id",
                (library_id,) if library_id is not None else ())]
        if candidate_ids is not None:
            selected={int(did) for did in candidate_ids}
            candidates=[row for row in candidates if row['id'] in selected]
            missing=selected-{row['id'] for row in candidates}
            if missing:
                message='确认的记录已删除或不属于当前图库：'+','.join(map(str,sorted(missing)))
                if failures is None:raise ValueError(message)
                failures.append(message)
        promoted_ids, seen = [], set()
        for candidate in candidates:
            did = int(candidate['id'])
            if did in seen:
                continue
            try:
                row = self.get_drawing(did)
                if not row:
                    raise ValueError("记录已被删除，请刷新")
                if row['admission_status'] == ADMISSION_STATUS_APPROVED:
                    continue
                members = self.get_drawing_group(did)
                seen.update(int(m['id']) for m in members)
                if expected_versions is not None and any(
                        m['id'] not in expected_versions or m['version']!=expected_versions[m['id']] for m in members):
                    raise ValueError('图组已在确认后发生变化，请重新检查')
                dno = str(row.get('drawing_no') or '').strip()
                if not dno:
                    raise ValueError("缺少图号")
                for m in members:
                    meta = json.loads(m.get('metadata_json') or '{}')
                    if (m['review_status'] != 'auto_confirmed' or m['void_status'] != 'valid'
                            or str(m['drawing_no']).strip().upper() != dno.upper()
                            or not meta.get('integrity_ok', True)
                            or 'duplicate_no' in (meta.get('anomaly_flags') or [])):
                        raise ValueError("图组含非预确认、作废、图号不一致或异常成员，需单独核对")
                if official_library_dir is not None:
                    self.approve_drawing_admission(
                        did, new_drawing_no=dno, official_library_dir=official_library_dir,
                        pending_review_dir=pending_review_dir, safety_guard=safety_guard,
                        action='batch_confirm', comment=comment, reviewer=reviewer,
                        expected_version=int(row.get('version') or 1),
                        expected_group_versions={int(m['id']):int(m['version']) for m in members},
                        allow_cross_volume=allow_cross_volume)
                    promoted_ids.extend(int(m['id']) for m in members)
                else:
                    self.update_drawing_review(did, new_drawing_no=dno, new_status='confirmed',
                        action='batch_confirm', comment=comment, reviewer=reviewer,
                        expected_version=int(row.get('version') or 1))
                    promoted_ids.append(did)
            except Exception as exc:
                from core.admission import AdmissionRecoveryError
                if isinstance(exc, AdmissionRecoveryError):
                    exc.promoted_ids=list(promoted_ids)
                    raise
                if failures is None:
                    raise
                failures.append(f"#{did} {candidate.get('drawing_no') or ''}: {exc}")
        return promoted_ids

    def get_review_history(self, drawing_id: int) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM review_history WHERE drawing_id = ? ORDER BY id DESC",
                (drawing_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def record_review_decision(
        self,
        *,
        drawing_id: int,
        drawing_version: int,
        derived_sha256: str,
        ledger_record_id: Optional[int],
        ledger_fingerprint: str,
        rule_fingerprint: str,
        rule_policy_version: str,
        decision: str,
        reason: str = "",
        operator: str = "",
    ) -> int:
        """独立记录一次工程冲突人工决定（入库前，不移动文件、不改正式状态）。"""
        if decision not in ("approve", "reject"):
            raise ValueError("决定只能是 approve 或 reject")
        if not rule_fingerprint or not rule_policy_version:
            raise ValueError("决定必须绑定规则指纹与政策版本")
        now = utc_now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """INSERT INTO review_decisions(
                    drawing_id, drawing_version, derived_sha256, ledger_record_id,
                    ledger_fingerprint, rule_fingerprint, rule_policy_version,
                    decision, reason, operator, created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (int(drawing_id), int(drawing_version), str(derived_sha256 or ""),
                 ledger_record_id, str(ledger_fingerprint or ""), str(rule_fingerprint),
                 str(rule_policy_version), decision, str(reason or ""), str(operator or ""), now),
            )
            return int(cur.lastrowid)

    def find_valid_decision(
        self,
        *,
        drawing_id: int,
        drawing_version: int,
        derived_sha256: str,
        ledger_fingerprint: str,
        rule_fingerprint: str,
        rule_policy_version: str,
    ) -> Optional[Dict[str, Any]]:
        """查找未消费、且绑定当前版本/哈希/总账/规则/政策的 approve 决定。"""
        with self.connect() as conn:
            row = conn.execute(
                """SELECT * FROM review_decisions
                   WHERE drawing_id=? AND drawing_version=? AND derived_sha256=?
                     AND ledger_fingerprint=? AND rule_fingerprint=? AND rule_policy_version=?
                     AND decision='approve' AND (consumed_operation_id IS NULL OR consumed_operation_id='')
                   ORDER BY id DESC LIMIT 1""",
                (int(drawing_id), int(drawing_version), str(derived_sha256 or ""),
                 str(ledger_fingerprint or ""), str(rule_fingerprint), str(rule_policy_version)),
            ).fetchone()
            return dict(row) if row else None

    def consume_review_decisions(self, decision_ids: List[int], operation_id: str, conn=None) -> None:
        """在入库事务内把决定标记为已消费，防止重复放行。"""
        if not decision_ids:
            return
        now = utc_now_iso()
        placeholders = ",".join("?" for _ in decision_ids)
        sql = (f"UPDATE review_decisions SET consumed_operation_id=?, consumed_at=? "
               f"WHERE id IN ({placeholders}) AND (consumed_operation_id IS NULL OR consumed_operation_id='')")
        params = [str(operation_id), now, *[int(i) for i in decision_ids]]
        if conn is not None:
            conn.execute(sql, params)
        else:
            with self.connect() as own:
                own.execute(sql, params)

    def add_audit_issue(
        self,
        *,
        library_id: int,
        task_id: Optional[str],
        issue_type: str,
        severity: str,
        drawing_no: str,
        description: str,
        evidence_json: str = "{}",
    ) -> int:
        now = utc_now_iso()
        norm_no = str(drawing_no or "").strip().upper()
        norm_desc = str(description or "").strip()
        with self.connect() as conn:
            # 去重：同库 + 同类型 + 同图号 + 同描述，且对应图纸仍存在（非僵尸）、
            # 状态为 open/ignored 的记录已存在则复用，避免同一图重复导入刷出一堆相同提醒。
            # 与 get_dashboard_stats 的僵尸判定保持一致：unit_id 缺失或仍能匹配现存图纸才算活跃。
            existing = conn.execute(
                """
                SELECT id FROM audit_issues
                WHERE library_id = ? AND issue_type = ?
                  AND UPPER(TRIM(COALESCE(drawing_no,''))) = ?
                  AND TRIM(COALESCE(description,'')) = ?
                  AND status IN ('open','ignored')
                  AND (
                    json_extract(evidence_json,'$.unit_id') IS NULL
                    OR json_extract(evidence_json,'$.unit_id') = ''
                    OR json_extract(evidence_json,'$.unit_id') IN
                       (SELECT unit_id FROM drawings WHERE unit_id IS NOT NULL AND unit_id != '')
                  )
                ORDER BY id LIMIT 1
                """,
                (library_id, issue_type, norm_no, norm_desc),
            ).fetchone()
            if existing is not None:
                return int(existing["id"])
            cur = conn.execute(
                """
                INSERT INTO audit_issues(
                    library_id, task_id, issue_type, severity,
                    drawing_no, description, evidence_json, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?)
                """,
                (library_id, task_id, issue_type, severity, drawing_no, description, evidence_json, now),
            )
            return int(cur.lastrowid)

    # --- 当前总账只读索引与图库关联管理 ---
    @staticmethod
    def _recompute_ledger_import_counts(conn: sqlite3.Connection, import_id: int) -> Dict[str, int]:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_records,
                COALESCE(SUM(CASE WHEN match_status = '已匹配' THEN 1 ELSE 0 END), 0) AS matched_records,
                COALESCE(SUM(CASE WHEN match_status = '未找到对应图纸' THEN 1 ELSE 0 END), 0) AS unmatched_records,
                COALESCE(SUM(CASE WHEN match_status = '待人工确认' THEN 1 ELSE 0 END), 0) AS manual_confirm_records,
                COALESCE(SUM(CASE WHEN has_duplicate_no = 1 THEN 1 ELSE 0 END), 0) AS duplicate_no_records,
                COALESCE(SUM(CASE WHEN has_material_conflict = 1 THEN 1 ELSE 0 END), 0) AS material_conflict_records
            FROM ledger_records
            WHERE import_id = ?
            """,
            (import_id,),
        ).fetchone()
        unlinked_cnt = conn.execute(
            "SELECT COUNT(*) FROM ledger_unlinked_files WHERE import_id = ?",
            (import_id,),
        ).fetchone()[0]
        img_cnt = conn.execute(
            "SELECT COUNT(*) FROM ledger_images WHERE import_id = ? AND asset_path != ''",
            (import_id,),
        ).fetchone()[0]
        amb_img_cnt = conn.execute(
            "SELECT COUNT(*) FROM ledger_images WHERE import_id = ? AND bind_status != 'matched'",
            (import_id,),
        ).fetchone()[0]
        counts = {
            "total_records": int(row["total_records"] or 0),
            "matched_records": int(row["matched_records"] or 0),
            "unmatched_records": int(row["unmatched_records"] or 0),
            "manual_confirm_records": int(row["manual_confirm_records"] or 0),
            "duplicate_no_records": int(row["duplicate_no_records"] or 0),
            "material_conflict_records": int(row["material_conflict_records"] or 0),
            "unlinked_files_count": int(unlinked_cnt or 0),
            "images_extracted_count": int(img_cnt or 0),
            "ambiguous_images_count": int(amb_img_cnt or 0),
        }
        conn.execute(
            """
            UPDATE ledger_imports
            SET total_records = ?,
                matched_records = ?,
                unmatched_records = ?,
                manual_confirm_records = ?,
                duplicate_no_records = ?,
                material_conflict_records = ?,
                unlinked_files_count = ?,
                images_extracted_count = ?,
                ambiguous_images_count = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                counts["total_records"],
                counts["matched_records"],
                counts["unmatched_records"],
                counts["manual_confirm_records"],
                counts["duplicate_no_records"],
                counts["material_conflict_records"],
                counts["unlinked_files_count"],
                counts["images_extracted_count"],
                counts["ambiguous_images_count"],
                utc_now_iso(),
                import_id,
            ),
        )
        return counts

    def save_ledger_import(
        self,
        *,
        library_id: Optional[int],
        workbook_path: str,
        workbook_sha256: str,
        drawing_dir_path: str,
        records: List[Dict[str, Any]],
        images: List[Dict[str, Any]],
        unlinked_files: List[Dict[str, Any]],
        summary_json: str = "{}",
    ) -> int:
        """幂等保存或更新同一 (workbook_path, drawing_dir_path) 的当前总账索引及关联文件。"""
        now = utc_now_iso()
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT id, workbook_sha256 FROM ledger_imports WHERE workbook_path = ? AND drawing_dir_path = ?",
                (workbook_path, drawing_dir_path),
            ).fetchone()

            preserved_manual: Dict[tuple[str, int, str], str] = {}
            if existing is not None:
                import_id = int(existing["id"])
                if str(existing["workbook_sha256"] or "") == workbook_sha256:
                    prev_rows = conn.execute(
                        """
                        SELECT sheet_name, row_index, normalized_drawing_no, match_status, manual_note
                        FROM ledger_records
                        WHERE import_id = ? AND has_duplicate_no = 1 AND match_status = '已匹配'
                        """,
                        (import_id,),
                    ).fetchall()
                    for pr in prev_rows:
                        preserved_manual[
                            (str(pr["sheet_name"]), int(pr["row_index"]), str(pr["normalized_drawing_no"]))
                        ] = str(pr["manual_note"] or "")

                conn.execute(
                    """
                    UPDATE ledger_imports
                    SET library_id = ?, workbook_sha256 = ?, summary_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (library_id, workbook_sha256, summary_json, now, import_id),
                )
                conn.execute("DELETE FROM ledger_file_links WHERE import_id = ?", (import_id,))
                conn.execute("DELETE FROM ledger_records WHERE import_id = ?", (import_id,))
                conn.execute("DELETE FROM ledger_images WHERE import_id = ?", (import_id,))
                conn.execute("DELETE FROM ledger_unlinked_files WHERE import_id = ?", (import_id,))
            else:
                cur = conn.execute(
                    """
                    INSERT INTO ledger_imports(
                        library_id, workbook_path, workbook_sha256, drawing_dir_path,
                        summary_json, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (library_id, workbook_path, workbook_sha256, drawing_dir_path, summary_json, now, now),
                )
                import_id = int(cur.lastrowid)

            for rec in records:
                sheet_name = str(rec.get("sheet_name") or "")
                row_index = int(rec.get("row_index") or 0)
                norm_no = str(rec.get("normalized_drawing_no") or "")
                match_status = str(rec.get("match_status") or "未找到对应图纸")
                manual_note = str(rec.get("manual_note") or "")
                links = list(rec.get("links") or [])

                mkey = (sheet_name, row_index, norm_no)
                if mkey in preserved_manual and links and int(rec.get("has_duplicate_no") or 0) == 1:
                    match_status = "已匹配"
                    manual_note = preserved_manual[mkey]

                cur_rec = conn.execute(
                    """
                    INSERT INTO ledger_records(
                        import_id, sheet_name, row_index, seq_no, project_no,
                        raw_drawing_no, normalized_drawing_no, drawing_title, material,
                        width_mm, height_mm, profile_type, category_hint,
                        section_image_path, image_bind_status, image_note,
                        matched_file_types, matched_file_count, match_status,
                        has_duplicate_no, has_material_conflict, material_conflict_detail,
                        raw_fields_json, manual_note, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        import_id,
                        sheet_name,
                        row_index,
                        str(rec.get("seq_no") or ""),
                        str(rec.get("project_no") or ""),
                        str(rec.get("raw_drawing_no") or ""),
                        norm_no,
                        str(rec.get("drawing_title") or ""),
                        str(rec.get("material") or ""),
                        str(rec.get("width_mm") or ""),
                        str(rec.get("height_mm") or ""),
                        str(rec.get("profile_type") or ""),
                        str(rec.get("category_hint") or ""),
                        str(rec.get("section_image_path") or ""),
                        str(rec.get("image_bind_status") or "none"),
                        str(rec.get("image_note") or ""),
                        str(rec.get("matched_file_types") or "-"),
                        int(rec.get("matched_file_count") or 0),
                        match_status,
                        1 if rec.get("has_duplicate_no") else 0,
                        1 if rec.get("has_material_conflict") else 0,
                        str(rec.get("material_conflict_detail") or ""),
                        str(rec.get("raw_fields_json") or "{}"),
                        manual_note,
                        now,
                    ),
                )
                record_id = int(cur_rec.lastrowid)
                for lk in links:
                    is_conf = 1 if (match_status == "已匹配") else int(lk.get("is_confirmed", 0))
                    conn.execute(
                        """
                        INSERT INTO ledger_file_links(
                            import_id, record_id, file_name, file_path, file_ext, file_role,
                            is_duplicate_copy, is_countersigned, detected_drawing_no,
                            extracted_material, material_variants_json, material_conflict,
                            conflict_detail, file_size, is_confirmed
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            import_id,
                            record_id,
                            str(lk.get("file_name") or ""),
                            str(lk.get("file_path") or ""),
                            str(lk.get("file_ext") or ""),
                            str(lk.get("file_role") or ""),
                            1 if lk.get("is_duplicate_copy") else 0,
                            1 if lk.get("is_countersigned") else 0,
                            str(lk.get("detected_drawing_no") or ""),
                            str(lk.get("extracted_material") or ""),
                            str(lk.get("material_variants_json") or "[]"),
                            1 if lk.get("material_conflict") else 0,
                            str(lk.get("conflict_detail") or ""),
                            int(lk.get("file_size") or 0),
                            is_conf,
                        ),
                    )

            for img in images:
                conn.execute(
                    """
                    INSERT INTO ledger_images(
                        import_id, sheet_name, image_source, shape_name,
                        anchor_row, anchor_col, row_span, asset_path,
                        image_sha256, bind_status, bind_note
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        import_id,
                        str(img.get("sheet_name") or ""),
                        str(img.get("image_source") or ""),
                        str(img.get("shape_name") or ""),
                        int(img.get("anchor_row") or 0),
                        int(img.get("anchor_col") or 0),
                        str(img.get("row_span") or ""),
                        str(img.get("asset_path") or ""),
                        str(img.get("image_sha256") or ""),
                        str(img.get("bind_status") or "unmatched"),
                        str(img.get("bind_note") or ""),
                    ),
                )

            for uf in unlinked_files:
                conn.execute(
                    """
                    INSERT INTO ledger_unlinked_files(
                        import_id, file_name, file_path, file_ext, file_role,
                        detected_drawing_no, extracted_material, reason
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        import_id,
                        str(uf.get("file_name") or ""),
                        str(uf.get("file_path") or ""),
                        str(uf.get("file_ext") or ""),
                        str(uf.get("file_role") or ""),
                        str(uf.get("detected_drawing_no") or ""),
                        str(uf.get("extracted_material") or ""),
                        str(uf.get("reason") or "总账中无对应图号"),
                    ),
                )

            self._recompute_ledger_import_counts(conn, import_id)
            return import_id

    def list_ledger_imports(self) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                # 「当前总账」按导入创建时间判断，不能用 updated_at：
                # 替换/作废旧总账行会刷新旧批次的 updated_at，导致查询页和 HTML
                # 发布器误把旧批次当成当前总账，截面图随之显示为空。
                "SELECT * FROM ledger_imports ORDER BY created_at DESC, id DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_ledger_import(self, import_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM ledger_imports WHERE id = ?", (import_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_current_ledger_import(
        self, library_id: Optional[int], official_dir: str | Path | None = None,
    ) -> Optional[Dict[str, Any]]:
        """按创建时间选当前图库的总账，优先匹配正式库目录。"""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM ledger_imports WHERE library_id IS ? "
                "ORDER BY created_at DESC, id DESC",
                (library_id,),
            ).fetchall()
        if not rows:
            return None
        if official_dir:
            official = Path(official_dir).resolve()
            for row in rows:
                drawing_dir = row["drawing_dir_path"]
                workbook = row["workbook_path"]
                if ((drawing_dir and Path(drawing_dir).resolve() == official)
                        or (workbook and Path(workbook).resolve().parent == official)):
                    return dict(row)
        return dict(rows[0])

    def get_latest_ledger_import(self) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM ledger_imports ORDER BY updated_at DESC, id DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    def get_ledger_stats(self, import_id: int) -> Dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM ledger_imports WHERE id = ?", (import_id,)
            ).fetchone()
            if not row:
                return {
                    "total_records": 0,
                    "matched_records": 0,
                    "unmatched_records": 0,
                    "manual_confirm_records": 0,
                    "duplicate_no_records": 0,
                    "material_conflict_records": 0,
                    "unlinked_files_count": 0,
                    "images_extracted_count": 0,
                    "ambiguous_images_count": 0,
                }
            return dict(row)

    def list_ledger_materials(self, import_id: int) -> List[str]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT material
                FROM ledger_records
                WHERE import_id = ? AND TRIM(material) != ''
                ORDER BY material ASC
                """,
                (import_id,),
            ).fetchall()
            return [str(r["material"]) for r in rows]

    def search_ledger_records(
        self,
        import_id: int,
        *,
        drawing_no_query: str = "",
        title_query: str = "",
        material: str = "all",
        status_filter: str = "all",
        limit: int = 2000,
    ) -> List[Dict[str, Any]]:
        clauses = ["import_id = ?"]
        params: List[Any] = [import_id]

        dno_kw = (drawing_no_query or "").strip()
        if dno_kw:
            like = f"%{dno_kw}%"
            clauses.append("(raw_drawing_no LIKE ? OR normalized_drawing_no LIKE ?)")
            params.extend([like, like])

        title_kw = (title_query or "").strip()
        if title_kw:
            like = f"%{title_kw}%"
            clauses.append("(drawing_title LIKE ? OR profile_type LIKE ? OR project_no LIKE ? OR raw_fields_json LIKE ?)")
            params.extend([like, like, like, like])

        mat = (material or "").strip()
        if mat and mat != "all":
            clauses.append("material = ?")
            params.append(mat)

        st = (status_filter or "").strip()
        if st and st != "all":
            if st == "重复编号":
                clauses.append("has_duplicate_no = 1")
            elif st == "材质冲突":
                clauses.append("has_material_conflict = 1")
            else:
                clauses.append("match_status = ?")
                params.append(st)

        sql = (
            f"SELECT * FROM ledger_records WHERE {' AND '.join(clauses)} "
            f"ORDER BY row_index ASC, id ASC LIMIT ?"
        )
        params.append(int(limit))
        with self.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [dict(r) for r in rows]

    def get_ledger_record_detail(self, record_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM ledger_records WHERE id = ?", (record_id,)
            ).fetchone()
            if not row:
                return None
            rec = dict(row)
            links = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM ledger_file_links WHERE record_id = ? ORDER BY id ASC",
                    (record_id,),
                ).fetchall()
            ]
            siblings: List[Dict[str, Any]] = []
            if rec.get("has_duplicate_no") and rec.get("normalized_drawing_no"):
                siblings = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT id, sheet_name, row_index, seq_no, project_no, raw_drawing_no,
                               material, profile_type, match_status, manual_note
                        FROM ledger_records
                        WHERE import_id = ? AND normalized_drawing_no = ?
                        ORDER BY row_index ASC, id ASC
                        """,
                        (int(rec["import_id"]), str(rec["normalized_drawing_no"])),
                    ).fetchall()
                ]
            images = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT * FROM ledger_images
                    WHERE import_id = ? AND sheet_name = ? AND anchor_row = ?
                    ORDER BY id ASC
                    """,
                    (int(rec["import_id"]), str(rec["sheet_name"]), int(rec["row_index"])),
                ).fetchall()
            ]
            rec["links"] = links
            rec["duplicate_siblings"] = siblings
            rec["images"] = images
            return rec

    def list_ledger_unlinked_files(
        self, import_id: int, *, keyword: str = "", limit: int = 2000
    ) -> List[Dict[str, Any]]:
        clauses = ["import_id = ?"]
        params: List[Any] = [import_id]
        kw = (keyword or "").strip()
        if kw:
            like = f"%{kw}%"
            clauses.append("(file_name LIKE ? OR detected_drawing_no LIKE ? OR reason LIKE ?)")
            params.extend([like, like, like])
        sql = (
            f"SELECT * FROM ledger_unlinked_files WHERE {' AND '.join(clauses)} "
            f"ORDER BY file_name ASC, id ASC LIMIT ?"
        )
        params.append(int(limit))
        with self.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [dict(r) for r in rows]

    def list_ledger_unmatched_images(self, import_id: int) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM ledger_images
                WHERE import_id = ? AND bind_status != 'matched'
                ORDER BY id ASC
                """,
                (import_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def confirm_ledger_duplicate_record(
        self,
        record_id: int,
        *,
        comment: str = "人工核实确认该总账行与图纸文件的关联归属",
    ) -> None:
        """仅在 SQLite 中确认重号台账行的匹配状态（保留重复编号标记，不修改任何 Excel 或原文件）。"""
        now = utc_now_iso()
        with self.connect() as conn:
            old = conn.execute(
                "SELECT id, import_id, matched_file_count, match_status FROM ledger_records WHERE id = ?",
                (record_id,),
            ).fetchone()
            if not old:
                raise ValueError(f"当前总账记录不存在: id={record_id}")
            if int(old["matched_file_count"] or 0) <= 0:
                raise ValueError("该记录尚未关联任何图纸文件，无法直接确认匹配")
            conn.execute(
                """
                UPDATE ledger_records
                SET match_status = '已匹配',
                    manual_note = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (comment, now, record_id),
            )
            conn.execute(
                "UPDATE ledger_file_links SET is_confirmed = 1 WHERE record_id = ?",
                (record_id,),
            )
            self._recompute_ledger_import_counts(conn, int(old["import_id"]))
