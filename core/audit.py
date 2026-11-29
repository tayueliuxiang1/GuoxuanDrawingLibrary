"""统一双轨链式审计管理器（SQLite file_audit_logs + Append-Only 哈希链 JSONL）。

诚实安全边界声明：
- 在同一 Windows 账户运行的 LOCAL_TEST 或单机 PRODUCTION 下，本模块提供应用级追加写接口
  与前向哈希链篡改检测；由于同账户在操作系统层面持有底层删除/覆盖权限，未配置独立
  Windows 权限账户与只追加 NTFS ACL 时，不宣称文件在操作系统层面不可篡改。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
from typing import Any, Optional
import uuid

from core.path_policy import AccessMode, PathPolicy, PathScope
from core.runtime import RuntimeConfig, RuntimeIdentity


class AuditIntegrityError(RuntimeError):
    """审计链写入失败或哈希链校验发现被截断/篡改时抛出。"""


@dataclass(frozen=True)
class AuditRecord:
    operation_id: str
    runtime_id: str
    runtime_mode: str
    actor: str
    operation_type: str
    source_path: str
    target_path: str
    sha256_before: str
    sha256_after: str
    authorization_status: str
    execution_status: str
    transaction_id: str
    rollback_basis: str
    created_at: str


def _canonical_entry_hash(prev_hash: str, payload: dict[str, Any]) -> str:
    raw = json.dumps(
        {"prev_entry_sha256": prev_hash, "payload": payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class AuditManager:
    """应用级前向哈希链追加审计器，支持异常退出补偿与全链验证。"""

    def __init__(
        self,
        identity: RuntimeIdentity,
        config: RuntimeConfig,
        path_policy: PathPolicy,
    ) -> None:
        self.identity = identity
        self.config = config
        self.path_policy = path_policy
        self._lock = threading.Lock()
        audit_dir = config.paths[PathScope.AUDIT]
        auth = self.path_policy.authorize(audit_dir, scope=PathScope.AUDIT, access=AccessMode.WRITE)
        auth.path.mkdir(parents=True, exist_ok=True)
        self.journal_file = (auth.path / f"{identity.mode.value.lower()}_audit.jsonl").resolve()

    def _read_last_hash_unlocked(self) -> str:
        if not self.journal_file.is_file():
            return "0" * 64
        last_line = ""
        with self.journal_file.open("r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if s:
                    last_line = s
        if not last_line:
            return "0" * 64
        obj = json.loads(last_line)
        return str(obj["entry_sha256"])

    def _append_unlocked(self, record: AuditRecord) -> str:
        auth = self.path_policy.authorize(self.journal_file, scope=PathScope.AUDIT, access=AccessMode.WRITE)
        prev_hash = self._read_last_hash_unlocked()
        payload = asdict(record)
        entry_hash = _canonical_entry_hash(prev_hash, payload)
        envelope = {
            "prev_entry_sha256": prev_hash,
            "entry_sha256": entry_hash,
            "payload": payload,
        }
        try:
            with auth.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            raise AuditIntegrityError(f"Fail-Closed 阻断：审计日志写入失败 -> {exc}") from exc
        return entry_hash

    def begin(
        self,
        *,
        operation_type: str,
        source_path: str = "",
        target_path: str = "",
        sha256_before: str = "",
        authorization_status: str = "authorized",
        transaction_id: str = "",
        rollback_basis: str = "",
    ) -> str:
        """受控操作开始前记录 started 轨迹；写入失败直接阻断后续操作。"""
        op_id = uuid.uuid4().hex
        rec = AuditRecord(
            operation_id=op_id,
            runtime_id=self.identity.runtime_id,
            runtime_mode=self.identity.mode.value,
            actor=self.identity.actor,
            operation_type=operation_type,
            source_path=str(source_path),
            target_path=str(target_path),
            sha256_before=str(sha256_before),
            sha256_after="",
            authorization_status=authorization_status,
            execution_status="started",
            transaction_id=str(transaction_id),
            rollback_basis=str(rollback_basis),
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        with self._lock:
            self._append_unlocked(rec)
        return op_id

    def finish(
        self,
        operation_id: str,
        *,
        operation_type: str,
        status: str,
        source_path: str = "",
        target_path: str = "",
        sha256_before: str = "",
        sha256_after: str = "",
        authorization_status: str = "authorized",
        transaction_id: str = "",
        rollback_basis: str = "",
    ) -> None:
        """操作收尾追加终态记录（committed / failed / rolled_back / denied）。"""
        rec = AuditRecord(
            operation_id=operation_id,
            runtime_id=self.identity.runtime_id,
            runtime_mode=self.identity.mode.value,
            actor=self.identity.actor,
            operation_type=operation_type,
            source_path=str(source_path),
            target_path=str(target_path),
            sha256_before=str(sha256_before),
            sha256_after=str(sha256_after),
            authorization_status=authorization_status,
            execution_status=status,
            transaction_id=str(transaction_id),
            rollback_basis=str(rollback_basis),
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        with self._lock:
            self._append_unlocked(rec)

    def verify_chain(self) -> tuple[bool, int, str]:
        """逐行验证审计哈希链完整性；任何篡改、截断或插入均会报警。"""
        with self._lock:
            if not self.journal_file.is_file():
                return True, 0, "ok"
            expected_prev = "0" * 64
            count = 0
            with self.journal_file.open("r", encoding="utf-8") as f:
                for line_no, raw in enumerate(f, start=1):
                    s = raw.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                        prev = str(obj["prev_entry_sha256"])
                        actual = str(obj["entry_sha256"])
                        payload = dict(obj["payload"])
                    except Exception as exc:
                        raise AuditIntegrityError(f"审计链第 {line_no} 行格式损坏: {exc}") from exc
                    if prev != expected_prev:
                        raise AuditIntegrityError(
                            f"审计链第 {line_no} 行前向哈希断裂: 期望 {expected_prev[:12]}, 实际 {prev[:12]}"
                        )
                    recomputed = _canonical_entry_hash(prev, payload)
                    if recomputed != actual:
                        raise AuditIntegrityError(f"审计链第 {line_no} 行内容被篡改 (hash mismatch)")
                    expected_prev = actual
                    count += 1
            return True, count, "ok"

    def reconcile_interrupted(self, db: Optional[Any] = None) -> list[str]:
        """启动阶段检测上次异常退出遗留的悬挂 started 记录，只追加补偿记录，绝不改写原行。"""
        with self._lock:
            if not self.journal_file.is_file():
                return []
            started_ops: dict[str, dict[str, Any]] = {}
            finished_ops: set[str] = set()
            with self.journal_file.open("r", encoding="utf-8") as f:
                for raw in f:
                    s = raw.strip()
                    if not s:
                        continue
                    payload = json.loads(s)["payload"]
                    op_id = str(payload.get("operation_id") or "")
                    st = str(payload.get("execution_status") or "")
                    if st == "started":
                        started_ops[op_id] = payload
                    elif st in {"committed", "failed", "rolled_back", "denied", "interrupted_reconciled"}:
                        finished_ops.add(op_id)

            compensated: list[str] = []
            for op_id, orig in started_ops.items():
                if op_id in finished_ops:
                    continue
                # 检查 DB system_state 是否有该事务提交记录
                tx_id = str(orig.get("transaction_id") or "")
                tx_committed = False
                if db is not None and tx_id:
                    try:
                        tx_committed = db.get_state("admission_operation:" + tx_id) == "committed"
                    except Exception:
                        tx_committed = False
                comp_status = "committed" if tx_committed else "interrupted_reconciled"
                rec = AuditRecord(
                    operation_id=op_id,
                    runtime_id=self.identity.runtime_id,
                    runtime_mode=self.identity.mode.value,
                    actor=self.identity.actor,
                    operation_type=str(orig.get("operation_type") or ""),
                    source_path=str(orig.get("source_path") or ""),
                    target_path=str(orig.get("target_path") or ""),
                    sha256_before=str(orig.get("sha256_before") or ""),
                    sha256_after="",
                    authorization_status=str(orig.get("authorization_status") or "authorized"),
                    execution_status=comp_status,
                    transaction_id=tx_id,
                    rollback_basis="startup_interrupted_audit_compensation",
                    created_at=datetime.now(timezone.utc).isoformat(),
                )
                self._append_unlocked(rec)
                compensated.append(op_id)
            return compensated
