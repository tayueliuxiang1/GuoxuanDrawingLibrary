"""数据安全守护、只读区拦截、备份与回滚管理模块。

贯彻系统安全十条原则：
- 禁止覆盖 original_dataset 与 golden_dataset
- 正式修改前必须先备份并记录 SHA-256
- 支持回滚与一致性校验
"""

from __future__ import annotations

import os
import shutil
import stat
from datetime import datetime
from pathlib import Path
from typing import Optional

from core.database import DatabaseManager, utc_now_iso
from core.hashing import sha256_file


class ProtectedPathError(PermissionError):
    """试图修改只读保护区（original_dataset / golden_dataset）时抛出。"""


class SafetyGuard:
    """路径与写入操作安全守卫（兼容外观，支持委托 PathPolicy）。"""

    def __init__(self, protected_roots: list[Path], *, path_policy=None) -> None:
        self.protected_roots = [Path(p).resolve() for p in protected_roots]
        self.path_policy = path_policy

    def is_protected(self, target_path: str | Path) -> bool:
        target = Path(target_path).resolve()
        for root in self.protected_roots:
            if target == root or root in target.parents:
                return True
        if self.path_policy is not None:
            for root in self.path_policy.denied_roots:
                if target == root or root in target.parents:
                    return True
        return False

    def assert_writable(self, target_path: str | Path, operation: str = "write") -> None:
        """若目标位于受保护目录或存在重解析点穿透，立即阻断写入操作。"""
        from core.path_policy import PathPolicy

        PathPolicy.assert_no_reparse_ancestors(Path(target_path))
        if self.is_protected(target_path):
            raise ProtectedPathError(
                f"安全拦截：禁止对受保护只读路径执行 [{operation}] 操作 -> {target_path}"
            )

    @staticmethod
    def set_readonly(path: str | Path, readonly: bool = True) -> None:
        """设置或解除文件只读属性（Windows 兼容）。"""
        p = Path(path)
        if not p.exists():
            return
        mode = p.stat().st_mode
        if readonly:
            os.chmod(p, mode & ~stat.S_IWRITE)
        else:
            os.chmod(p, mode | stat.S_IWRITE)


class BackupManager:
    """修改前备份与 SHA-256 审计回滚管理器。"""

    def __init__(
        self,
        backups_dir: str | Path,
        db: DatabaseManager,
        safety_guard: Optional[SafetyGuard] = None,
    ) -> None:
        self.backups_dir = Path(backups_dir)
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        self.db = db
        self.safety_guard = safety_guard

    def create_backup(
        self,
        target_path: str | Path,
        *,
        task_id: Optional[str] = None,
        approved_by_user: bool = False,
    ) -> Path:
        """备份目标文件并在数据库记录 SHA-256 审计轨迹。"""
        src = Path(target_path).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"备份失败，源文件不存在: {src}")

        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup_name = f"{ts}__{src.name}"
        backup_path = (self.backups_dir / backup_name).resolve()
        shutil.copy2(src, backup_path)

        before_hash = sha256_file(src)
        backup_hash = sha256_file(backup_path)
        if before_hash != backup_hash:
            raise RuntimeError(f"备份完整性校验失败: {src} -> {backup_path}")

        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO file_audit_logs(
                    task_id, operation, target_path, backup_path,
                    sha256_before, sha256_after, approved_by_user, created_at
                )
                VALUES (?, 'backup', ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    str(src),
                    str(backup_path),
                    before_hash,
                    backup_hash,
                    1 if approved_by_user else 0,
                    utc_now_iso(),
                ),
            )
        return backup_path

    def restore_backup(
        self,
        backup_path: str | Path,
        target_path: str | Path,
        *,
        task_id: Optional[str] = None,
    ) -> str:
        """从备份文件回滚恢复目标文件，并校验恢复后 SHA-256。"""
        if self.safety_guard is not None:
            self.safety_guard.assert_writable(target_path, operation="restore")

        bak = Path(backup_path).resolve()
        dst = Path(target_path).resolve()
        if not bak.is_file():
            raise FileNotFoundError(f"回滚失败，备份文件不存在: {bak}")

        before_hash = sha256_file(dst) if dst.is_file() else ""
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(bak, dst)
        after_hash = sha256_file(dst)
        expected_hash = sha256_file(bak)
        if after_hash != expected_hash:
            raise RuntimeError("回滚后文件哈希与备份不一致")

        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO file_audit_logs(
                    task_id, operation, target_path, backup_path,
                    sha256_before, sha256_after, approved_by_user, created_at
                )
                VALUES (?, 'restore', ?, ?, ?, ?, 1, ?)
                """,
                (task_id, str(dst), str(bak), before_hash, after_hash, utc_now_iso()),
            )
        return after_hash
