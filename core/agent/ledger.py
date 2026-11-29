"""Local-First Agent 持久化 DAG 账本、幂等去重、租约与 unknown 阻断状态机（阶段 1 加固版）。

支持：
- 无环 DAG 拓扑校验与输入清单 SHA-256 哈希
- 步骤提交同步核对租约代次 (lease_epoch) 与合法前态 (status == 'leased')，迟到提交绝不覆盖 UNKNOWN 状态
- 显式对账解除 UNKNOWN 状态 (reconcile_unknown_step)
- 幂等重放全链路产物磁盘复算校验（产物缺失或哈希变化时旧报告仅作历史记录，绝不充当当前通过结论）
- 写盘后/入库前崩溃中断的幂等、可重试对账恢复 (recover_interrupted_run)
"""

from __future__ import annotations

from collections import deque
import hashlib
import json
from pathlib import Path
import uuid
from typing import Any, Dict, List, Optional, Tuple

from core.agent.contracts import (
    AgentStepStatus,
    AgentTaskMode,
    AgentTaskStatus,
    EffectCommitStatus,
    PlanStepSpec,
)
from core.database import DatabaseManager, utc_now_iso
from core.hashing import sha256_file


class AgentLedgerError(RuntimeError):
    """Agent 账本或状态机校验异常。"""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.details = details or {}


def canonical_json_hash(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def validate_acyclic_dag(steps: List[PlanStepSpec]) -> List[PlanStepSpec]:
    """校验步骤依赖构成无环 DAG 并返回拓扑序。"""
    if not steps:
        raise AgentLedgerError("VALIDATION_ERROR", "执行计划至少需要包含一个步骤")

    by_key: Dict[str, PlanStepSpec] = {}
    for st in steps:
        if st.step_key in by_key:
            raise AgentLedgerError("VALIDATION_ERROR", f"重复的步骤键: {st.step_key}")
        by_key[st.step_key] = st

    in_degree: Dict[str, int] = {k: 0 for k in by_key}
    children: Dict[str, List[str]] = {k: [] for k in by_key}
    for st in steps:
        for dep in st.depends_on:
            if dep not in by_key:
                raise AgentLedgerError(
                    "VALIDATION_ERROR", f"步骤 {st.step_key} 依赖不存在的前置步骤: {dep}"
                )
            in_degree[st.step_key] += 1
            children[dep].append(st.step_key)

    q = deque([k for k, deg in in_degree.items() if deg == 0])
    ordered: List[PlanStepSpec] = []
    while q:
        cur = q.popleft()
        ordered.append(by_key[cur])
        for nxt in children[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                q.append(nxt)

    if len(ordered) != len(steps):
        raise AgentLedgerError("VALIDATION_ERROR", "执行计划 DAG 存在循环依赖")
    return ordered


def compute_input_manifest_hash(input_files: List[Dict[str, Any]]) -> str:
    pairs: List[Tuple[str, str]] = [
        (str(item.get("path", "")), str(item.get("sha256", ""))) for item in input_files
    ]
    return canonical_json_hash(sorted(pairs, key=lambda x: x[0]))


AGENT_LEDGER_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_tasks (
    id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    library_id INTEGER NOT NULL,
    source_name TEXT NOT NULL,
    intent TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    actor TEXT NOT NULL,
    input_manifest_hash TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    report_json TEXT DEFAULT '{}',
    report_path TEXT DEFAULT '',
    report_sha256 TEXT DEFAULT '',
    error_code TEXT DEFAULT '',
    error_message TEXT DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_steps (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES agent_tasks(id) ON DELETE CASCADE,
    step_order INTEGER NOT NULL,
    step_key TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    tool_version TEXT NOT NULL,
    depends_on_json TEXT NOT NULL,
    input_json TEXT NOT NULL,
    output_json TEXT DEFAULT '{}',
    idempotency_key TEXT NOT NULL,
    lease_owner TEXT DEFAULT '',
    lease_epoch INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    error_code TEXT DEFAULT '',
    error_message TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_effects (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES agent_tasks(id) ON DELETE CASCADE,
    step_id TEXT NOT NULL REFERENCES agent_steps(id) ON DELETE CASCADE,
    effect_type TEXT NOT NULL,
    target_path TEXT NOT NULL,
    before_hash TEXT DEFAULT '',
    expected_hash TEXT DEFAULT '',
    after_hash TEXT DEFAULT '',
    commit_status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    result TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class LocalFirstAgentLedger:
    """持久化 Agent 任务状态机与审计追踪账本。"""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.initialize()

    def initialize(self) -> None:
        required = {"agent_tasks", "agent_steps", "agent_effects", "agent_events"}
        with self.db.connect() as conn:
            existing = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('agent_tasks','agent_steps','agent_effects','agent_events')"
                )
            }
            if required.issubset(existing):
                return
            if not getattr(self.db, "allow_auto_schema_init", True):
                from core.database import DatabaseSchemaUpgradeRequired

                missing = ", ".join(sorted(required - existing))
                raise DatabaseSchemaUpgradeRequired(
                    f"生产只读保护：缺失 Agent 表 ({missing})，禁止隐式自动建表"
                )
            conn.executescript(AGENT_LEDGER_SCHEMA_SQL)

    def find_by_idempotency_key(self, idempotency_key: str) -> Optional[Dict[str, Any]]:
        if not idempotency_key:
            return None
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_tasks WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return dict(row) if row else None

    def validate_idempotent_replay(
        self,
        existing_row: Dict[str, Any],
        *,
        current_manifest_hash: str,
    ) -> Tuple[bool, List[str]]:
        """校验命中幂等键的历史任务是否具备有效当前通过结论（验证状态、副作用产物与磁盘 SHA-256）。"""
        reasons: List[str] = []
        if str(existing_row.get("input_manifest_hash") or "") != current_manifest_hash:
            raise AgentLedgerError(
                "INPUT_CHANGED",
                f"幂等键 {existing_row.get('idempotency_key')} 对应的输入文件哈希已发生变化，拒绝回放历史任务 {existing_row['id']}",
            )

        status = str(existing_row.get("status") or "")
        if status not in (AgentTaskStatus.COMPLETED.value, AgentTaskStatus.NEEDS_HUMAN_REVIEW.value):
            reasons.append(f"历史任务状态为 {status}，不可作为当前通过结论重放")
            return False, reasons

        task_id = str(existing_row["id"])
        has_unk, unk_reasons = self.has_unknown_state(task_id)
        if has_unk:
            reasons.extend(unk_reasons)
            return False, reasons

        report_path = str(existing_row.get("report_path") or "")
        report_sha = str(existing_row.get("report_sha256") or "")
        if not report_path or not Path(report_path).is_file():
            reasons.append("历史执行报告文件缺失，重放校验失败")
            return False, reasons
        if not report_sha or sha256_file(Path(report_path)) != report_sha:
            reasons.append("历史执行报告磁盘 SHA-256 与账本记录不一致，重放校验失败")
            return False, reasons

        full_task = self.get_task(task_id)
        effects = full_task.get("effects") or []
        if not effects:
            reasons.append("历史任务缺少 committed 副作用记录")
            return False, reasons

        for eff in effects:
            if eff.get("commit_status") != EffectCommitStatus.COMMITTED.value:
                reasons.append(f"副作用 {eff['id']} 状态为 {eff.get('commit_status')} 非 committed")
                return False, reasons
            tp = Path(str(eff.get("target_path") or ""))
            exp_h = str(eff.get("after_hash") or eff.get("expected_hash") or "")
            if not tp.is_file():
                reasons.append(f"关键产物文件已丢失: {tp}")
                return False, reasons
            if not exp_h or sha256_file(tp) != exp_h:
                reasons.append(f"关键产物文件磁盘哈希已变化: {tp}")
                return False, reasons

        # 校验报告中记录的拆分单元输出文件是否全部完好
        saved_rep = full_task.get("report") or {}
        for u in (saved_rep.get("m3_batch_summary") or {}).get("units", []):
            out_p = str(u.get("output_file_path") or "")
            out_h = str(u.get("output_sha256") or "")
            if out_p:
                op = Path(out_p)
                if not op.is_file():
                    reasons.append(f"拆分输出图纸已丢失: {op}")
                    return False, reasons
                if out_h and sha256_file(op) != out_h:
                    reasons.append(f"拆分输出图纸哈希已变化: {op}")
                    return False, reasons

        return True, []

    def archive_stale_idempotency_key(self, task_id: str) -> str:
        """当历史幂等任务因产物缺失/变化失效时，将其旧幂等键归档释放以便重新执行并保留历史溯源。"""
        now = utc_now_iso()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT idempotency_key, trace_id, actor FROM agent_tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if not row:
                raise AgentLedgerError("NOT_FOUND", f"任务不存在: {task_id}")
            archived_key = f"{row['idempotency_key']}::stale::{uuid.uuid4().hex[:8]}"
            conn.execute(
                "UPDATE agent_tasks SET idempotency_key = ?, updated_at = ? WHERE id = ?",
                (archived_key, now, task_id),
            )
            self._append_event_tx(
                conn,
                task_id=task_id,
                trace_id=str(row["trace_id"]),
                actor=str(row["actor"]),
                action="agent_task.replay_invalidated",
                result="historical_only",
                payload={"archived_idempotency_key": archived_key},
                now=now,
            )
            return archived_key

    def create_task(
        self,
        *,
        idempotency_key: str,
        library_id: int,
        source_name: str,
        intent: str,
        mode: AgentTaskMode,
        actor: str,
        input_manifest_hash: str,
        plan_dict: Dict[str, Any],
        steps: List[PlanStepSpec],
    ) -> Dict[str, Any]:
        ordered_steps = validate_acyclic_dag(steps)
        task_id = f"agt_{uuid.uuid4().hex[:12]}"
        trace_id = f"trc_{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()

        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_tasks (
                    id, trace_id, idempotency_key, library_id, source_name, intent, mode,
                    status, actor, input_manifest_hash, plan_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    trace_id,
                    idempotency_key,
                    library_id,
                    source_name,
                    intent,
                    mode.value,
                    AgentTaskStatus.READY.value,
                    actor,
                    input_manifest_hash,
                    json.dumps(plan_dict, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            for idx, st in enumerate(ordered_steps, start=1):
                step_id = f"stp_{uuid.uuid4().hex[:12]}"
                step_idem = canonical_json_hash(
                    {
                        "task_id": task_id,
                        "step_key": st.step_key,
                        "tool": f"{st.tool_name}@{st.tool_version}",
                        "manifest_hash": input_manifest_hash,
                    }
                )
                conn.execute(
                    """
                    INSERT INTO agent_steps (
                        id, task_id, step_order, step_key, tool_name, tool_version,
                        depends_on_json, input_json, idempotency_key, lease_epoch,
                        status, attempt_count, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 0, ?)
                    """,
                    (
                        step_id,
                        task_id,
                        idx,
                        st.step_key,
                        st.tool_name,
                        st.tool_version,
                        json.dumps(st.depends_on, ensure_ascii=False),
                        json.dumps(st.input_params, ensure_ascii=False),
                        step_idem,
                        AgentStepStatus.PENDING.value,
                        now,
                    ),
                )
            self._append_event_tx(
                conn,
                task_id=task_id,
                trace_id=trace_id,
                actor=actor,
                action="agent_task.create",
                result=AgentTaskStatus.READY.value,
                payload={"idempotency_key": idempotency_key, "manifest_hash": input_manifest_hash},
                now=now,
            )
        return self.get_task(task_id)

    def _append_event_tx(
        self,
        conn,
        *,
        task_id: str,
        trace_id: str,
        actor: str,
        action: str,
        result: str,
        payload: Dict[str, Any],
        now: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO agent_events (task_id, trace_id, actor, action, result, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (task_id, trace_id, actor, action, result, json.dumps(payload, ensure_ascii=False), now),
        )

    def record_event(self, task_id: str, action: str, result: str, payload: Dict[str, Any]) -> None:
        now = utc_now_iso()
        with self.db.connect() as conn:
            row = conn.execute("SELECT trace_id, actor FROM agent_tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                return
            self._append_event_tx(
                conn,
                task_id=task_id,
                trace_id=str(row["trace_id"]),
                actor=str(row["actor"]),
                action=action,
                result=result,
                payload=payload,
                now=now,
            )

    def lease_step(self, step_id: str, owner: str) -> int:
        now = utc_now_iso()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT status, lease_epoch FROM agent_steps WHERE id = ?",
                (step_id,),
            ).fetchone()
            if not row:
                raise AgentLedgerError("NOT_FOUND", f"Agent 步骤不存在: {step_id}")
            if row["status"] == AgentStepStatus.UNKNOWN.value:
                raise AgentLedgerError(
                    "UNKNOWN_STATE_LOCKED",
                    f"步骤 {step_id} 处于 UNKNOWN 状态，必须先经显式对账解除后才能重新租约",
                )
            if row["status"] not in (AgentStepStatus.PENDING.value, AgentStepStatus.LEASED.value):
                raise AgentLedgerError(
                    "RECONCILE_REQUIRED", f"步骤当前状态为 {row['status']}，拒绝重复租约"
                )
            new_epoch = int(row["lease_epoch"]) + 1
            conn.execute(
                """
                UPDATE agent_steps
                SET status = ?, lease_owner = ?, lease_epoch = ?,
                    attempt_count = attempt_count + 1, updated_at = ?
                WHERE id = ?
                """,
                (AgentStepStatus.LEASED.value, owner, new_epoch, now, step_id),
            )
            return new_epoch

    def commit_step(self, step_id: str, lease_epoch: int, output_data: Dict[str, Any]) -> None:
        """同时核验租约代次与合法前态 (status == 'leased')；严禁迟到提交把 UNKNOWN 改成 COMMITTED。"""
        now = utc_now_iso()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT status, lease_epoch FROM agent_steps WHERE id = ?",
                (step_id,),
            ).fetchone()
            if not row:
                raise AgentLedgerError("NOT_FOUND", f"Agent 步骤不存在: {step_id}")
            cur_status = str(row["status"])
            cur_epoch = int(row["lease_epoch"])
            if cur_status == AgentStepStatus.UNKNOWN.value:
                raise AgentLedgerError(
                    "UNKNOWN_STATE_LOCKED",
                    f"步骤 {step_id} 已标记为 UNKNOWN，同一租约迟到提交被拒绝；必须经显式对账解除",
                )
            if cur_status != AgentStepStatus.LEASED.value:
                raise AgentLedgerError(
                    "INVALID_STEP_TRANSITION",
                    f"步骤 {step_id} 当前状态为 {cur_status}（非 leased），拒绝提交",
                )
            if cur_epoch != int(lease_epoch):
                raise AgentLedgerError(
                    "RECONCILE_REQUIRED",
                    f"步骤 {step_id} 租约代次不匹配: expected={lease_epoch}, actual={cur_epoch}",
                )

            res = conn.execute(
                """
                UPDATE agent_steps
                SET status = ?, output_json = ?, updated_at = ?
                WHERE id = ? AND lease_epoch = ? AND status = ?
                """,
                (
                    AgentStepStatus.COMMITTED.value,
                    json.dumps(output_data, ensure_ascii=False),
                    now,
                    step_id,
                    lease_epoch,
                    AgentStepStatus.LEASED.value,
                ),
            )
            if res.rowcount != 1:
                raise AgentLedgerError("RECONCILE_REQUIRED", f"步骤 {step_id} 并发状态冲突，提交失败")

    def fail_step(self, step_id: str, error_code: str, error_message: str) -> None:
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE agent_steps
                SET status = ?, error_code = ?, error_message = ?, updated_at = ?
                WHERE id = ? AND status != ?
                """,
                (
                    AgentStepStatus.FAILED.value,
                    error_code,
                    error_message,
                    now,
                    step_id,
                    AgentStepStatus.UNKNOWN.value,
                ),
            )

    def mark_step_unknown(self, step_id: str, reason: str) -> None:
        """显式登记 unknown 步骤状态（绝不允许当作成功处理，且锁定迟到提交）。"""
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE agent_steps
                SET status = ?, error_code = 'UNKNOWN_EXECUTION_STATE', error_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (AgentStepStatus.UNKNOWN.value, reason, now, step_id),
            )

    def reconcile_unknown_step(
        self,
        step_id: str,
        *,
        operator: str,
        resolution_note: str,
        reset_to_pending: bool = False,
    ) -> Dict[str, Any]:
        """显式人工/对账程序解除 UNKNOWN 状态（默认转为 FAILED；仅显式请求重试时重置为 PENDING）。"""
        now = utc_now_iso()
        target_status = AgentStepStatus.PENDING.value if reset_to_pending else AgentStepStatus.FAILED.value
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT task_id, step_key, status, lease_epoch FROM agent_steps WHERE id = ?",
                (step_id,),
            ).fetchone()
            if not row:
                raise AgentLedgerError("NOT_FOUND", f"Agent 步骤不存在: {step_id}")
            if str(row["status"]) != AgentStepStatus.UNKNOWN.value:
                raise AgentLedgerError(
                    "INVALID_STEP_TRANSITION",
                    f"步骤 {step_id} 当前状态为 {row['status']}，无需执行 UNKNOWN 对账解除",
                )
            next_epoch = int(row["lease_epoch"]) + 1
            conn.execute(
                """
                UPDATE agent_steps
                SET status = ?,
                    lease_epoch = ?,
                    error_code = 'RECONCILED_FROM_UNKNOWN',
                    error_message = ?,
                    updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    target_status,
                    next_epoch,
                    f"已由 {operator} 对账解除: {resolution_note}",
                    now,
                    step_id,
                    AgentStepStatus.UNKNOWN.value,
                ),
            )
            t = conn.execute(
                "SELECT trace_id FROM agent_tasks WHERE id = ?",
                (row["task_id"],),
            ).fetchone()
            if t:
                self._append_event_tx(
                    conn,
                    task_id=str(row["task_id"]),
                    trace_id=str(t["trace_id"]),
                    actor=operator,
                    action="agent_step.reconcile_unknown",
                    result=target_status,
                    payload={
                        "step_id": step_id,
                        "step_key": row["step_key"],
                        "resolution_note": resolution_note,
                        "new_lease_epoch": next_epoch,
                    },
                    now=now,
                )
        return self.get_task(str(row["task_id"]))

    def record_effect(
        self,
        *,
        task_id: str,
        step_id: str,
        effect_type: str,
        target_path: str,
        before_hash: str,
        expected_hash: str,
        after_hash: str,
        commit_status: EffectCommitStatus,
    ) -> str:
        eff_id = f"eff_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_effects (
                    id, task_id, step_id, effect_type, target_path,
                    before_hash, expected_hash, after_hash, commit_status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eff_id,
                    task_id,
                    step_id,
                    effect_type,
                    target_path,
                    before_hash,
                    expected_hash,
                    after_hash,
                    commit_status.value,
                    now,
                    now,
                ),
            )
        return eff_id

    def commit_staged_effects(self, task_id: str) -> int:
        """将任务下所有处于 STAGED 状态的暂存副作用统一晋升为 COMMITTED。"""
        now = utc_now_iso()
        with self.db.connect() as conn:
            cur = conn.execute(
                """
                UPDATE agent_effects
                SET commit_status = ?, updated_at = ?
                WHERE task_id = ? AND commit_status = ?
                """,
                (
                    EffectCommitStatus.COMMITTED.value,
                    now,
                    task_id,
                    EffectCommitStatus.STAGED.value,
                ),
            )
            return int(cur.rowcount)

    def update_task_status(
        self,
        task_id: str,
        status: AgentTaskStatus,
        *,
        report_dict: Optional[Dict[str, Any]] = None,
        report_path: str = "",
        report_sha256: str = "",
        error_code: str = "",
        error_message: str = "",
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        with self.db.connect() as conn:
            row = conn.execute("SELECT trace_id, actor FROM agent_tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise AgentLedgerError("NOT_FOUND", f"Agent 任务不存在: {task_id}")
            conn.execute(
                """
                UPDATE agent_tasks
                SET status = ?,
                    report_json = COALESCE(?, report_json),
                    report_path = CASE WHEN ? != '' THEN ? ELSE report_path END,
                    report_sha256 = CASE WHEN ? != '' THEN ? ELSE report_sha256 END,
                    error_code = ?,
                    error_message = ?,
                    revision = revision + 1,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    status.value,
                    json.dumps(report_dict, ensure_ascii=False) if report_dict is not None else None,
                    report_path,
                    report_path,
                    report_sha256,
                    report_sha256,
                    error_code,
                    error_message,
                    now,
                    task_id,
                ),
            )
            self._append_event_tx(
                conn,
                task_id=task_id,
                trace_id=str(row["trace_id"]),
                actor=str(row["actor"]),
                action="agent_task.status",
                result=status.value,
                payload={"error_code": error_code, "error_message": error_message},
                now=now,
            )
        return self.get_task(task_id)

    def has_unknown_state(self, task_id: str) -> Tuple[bool, List[str]]:
        """检查任务是否存在任何 unknown 步骤或 unknown 副作用，绝不将未知状态视为成功。"""
        reasons: List[str] = []
        with self.db.connect() as conn:
            unk_steps = conn.execute(
                "SELECT step_key, error_message FROM agent_steps WHERE task_id = ? AND status = ?",
                (task_id, AgentStepStatus.UNKNOWN.value),
            ).fetchall()
            for s in unk_steps:
                reasons.append(f"步骤 {s['step_key']} 处于 UNKNOWN 状态: {s['error_message']}")

            unk_effs = conn.execute(
                "SELECT id, target_path FROM agent_effects WHERE task_id = ? AND commit_status = ?",
                (task_id, EffectCommitStatus.UNKNOWN.value),
            ).fetchall()
            for e in unk_effs:
                reasons.append(f"副作用 {e['id']} ({e['target_path']}) 处于 UNKNOWN 提交状态")
        return bool(reasons), reasons

    def recover_interrupted_run(
        self,
        *,
        task_id: str,
        run_dir: Path,
    ) -> Dict[str, Any]:
        """崩溃恢复对账：当文件落盘后、数据库提交前中断时，按运行 ID/步骤状态/磁盘哈希恢复（可重试、幂等、绝不伪造已确认）。"""
        task = self.get_task(task_id)
        staging_manifest = run_dir / "_staging" / "s1_staged_units.json"
        final_manifest = run_dir / "recognition_results.json"
        s2_verdict_file = run_dir / "_staging" / "s2_verdict_checkpoint.json"

        source_manifest = final_manifest if final_manifest.is_file() else staging_manifest
        if not source_manifest.is_file():
            self.update_task_status(
                task_id,
                AgentTaskStatus.NEEDS_RECONCILE,
                error_code="RECOVERY_MANIFEST_MISSING",
                error_message=f"运行目录 {run_dir} 缺少暂存或最终识别清单，无法安全恢复",
            )
            return self.get_task(task_id)

        payload = json.loads(source_manifest.read_text(encoding="utf-8"))
        units_data: List[Dict[str, Any]] = payload.get("units") or []
        s2_checkpoint: Optional[Dict[str, Any]] = None
        if s2_verdict_file.is_file():
            s2_checkpoint = json.loads(s2_verdict_file.read_text(encoding="utf-8"))

        unit_verdicts = (s2_checkpoint or {}).get("unit_verdicts") or {}
        s2_passed = bool((s2_checkpoint or {}).get("passed", False))
        s2_outcome = str((s2_checkpoint or {}).get("outcome") or "")
        s2_reviewer = str((s2_checkpoint or {}).get("reviewer_id") or "")
        s2_blocking = list((s2_checkpoint or {}).get("blocking_reasons") or [])
        allow_unit_verdicts = bool(s2_checkpoint and (s2_passed or s2_outcome == "partial_blocked"))

        recovered_ids: List[int] = []
        any_disk_mismatch = False
        for u in units_data:
            uid = str(u.get("unit_id") or "")
            if not uid:
                continue
            out_path_str = str(u.get("output_file_path") or "")
            out_sha = str(u.get("output_sha256") or "")
            disk_ok = False
            actual_disk_sha = ""
            if out_path_str and Path(out_path_str).is_file():
                actual_disk_sha = sha256_file(Path(out_path_str))
                disk_ok = (not out_sha) or (actual_disk_sha == out_sha)
            if not disk_ok:
                any_disk_mismatch = True

            uv = unit_verdicts.get(uid)
            s2_blocked_flag = False
            u_blocking: List[str] = []
            # 只有 S2 检查点明确通过或部分放行且磁盘哈希一致时才允许按单元放行；阻断单元保持 review_blocked
            if s2_checkpoint and uv and uv.get("final_status") in ("review_blocked", "needs_reconcile"):
                target_status = str(uv.get("final_status"))
                target_no = ""
                s2_reviewed_flag = False
                s2_blocked_flag = target_status == "review_blocked"
                u_blocking = list(uv.get("blocking_reasons") or []) or s2_blocking
            elif allow_unit_verdicts and disk_ok and uv and uv.get("final_status") == "auto_confirmed":
                target_status = "auto_confirmed"
                target_no = str(uv.get("confirmed_drawing_no") or "")
                s2_reviewed_flag = True
            elif allow_unit_verdicts and disk_ok and uv:
                target_status = str(uv.get("final_status") or "pending_review")
                if target_status not in ("pending_review", "void"):
                    target_status = "pending_review"
                target_no = str(uv.get("confirmed_drawing_no") or "") if target_status == "void" else ""
                s2_reviewed_flag = True
            elif s2_checkpoint and uv:
                if not disk_ok:
                    target_status = "needs_reconcile"
                    s2_reviewed_flag = False
                    u_blocking = ["崩溃恢复核对失败：输出文件缺失或磁盘 SHA-256 不一致"]
                else:
                    target_status = "needs_reconcile" if s2_outcome == "needs_reconcile" else "review_blocked"
                    s2_reviewed_flag = False
                    s2_blocked_flag = target_status == "review_blocked"
                    u_blocking = list(uv.get("blocking_reasons") or []) or s2_blocking
                target_no = ""
            else:
                target_status = "reviewing" if disk_ok else "needs_reconcile"
                target_no = ""
                s2_reviewed_flag = False

            existing_row = self.db.find_drawing_by_run_unit(task_id, uid)
            if existing_row is None:
                meta = {
                    "unit_id": uid,
                    "agent_run_id": task_id,
                    "original_filename": u.get("original_filename", ""),
                    "candidates": u.get("candidates", []),
                    "recognition_evidence": u.get("recognition_evidence", {}),
                    "frame_bbox": u.get("frame_bbox"),
                    "title_block_bbox": u.get("title_block_bbox"),
                    "preview_size": u.get("preview_size"),
                    "frame_norm_bbox": u.get("frame_norm_bbox"),
                    "title_norm_bbox": u.get("title_norm_bbox"),
                    "anomaly_flags": u.get("anomaly_flags", []),
                    "is_void": bool(u.get("is_void", False)),
                    "is_frameless": bool(u.get("is_frameless", False)),
                    "is_duplicate": bool(u.get("is_duplicate", False)),
                    "integrity_ok": bool(u.get("integrity_ok", True)) and disk_ok,
                    "error_message": u.get("error_message", ""),
                    "sandbox_run_dir": str(run_dir),
                    "s2_reviewed": s2_reviewed_flag,
                    "s2_blocked": s2_blocked_flag,
                    "s2_blocking_reasons": u_blocking,
                    "s2_outcome": s2_outcome,
                    "s2_reviewer_id": s2_reviewer if s2_reviewed_flag or s2_blocked_flag else "",
                    "recovered_from_crash": True,
                }
                did = self.db.add_drawing_record(
                    library_id=int(task["library_id"]),
                    agent_run_id=task_id,
                    unit_id=uid,
                    source_name=str(task["source_name"]),
                    source_file_path=str(u.get("source_file", "")),
                    source_sha256=str(u.get("source_sha256", "")),
                    derived_file_path=out_path_str,
                    derived_sha256=actual_disk_sha or out_sha,
                    file_format=str(u.get("file_format", "")),
                    layout_or_page=str(u.get("split_location", "")),
                    drawing_no=target_no,
                    drawing_title=str(u.get("drawing_title", "")),
                    revision=str(u.get("revision", "")),
                    recognition_confidence=float(u.get("confidence", 0.0) or 0.0),
                    recognition_method=str(u.get("recognition_method", "deterministic")),
                    review_status=target_status,
                    section_image_path=str(u.get("thumbnail_path", "")),
                    metadata_json=json.dumps(meta, ensure_ascii=False),
                )
                recovered_ids.append(did)
            else:
                recovered_ids.append(int(existing_row["id"]))
                if str(existing_row["review_status"]) == "reviewing" and s2_checkpoint:
                    self.db.transition_drawing_s2_verdict(
                        int(existing_row["id"]),
                        expected_version=int(existing_row["version"]),
                        new_status=target_status,
                        confirmed_drawing_no=target_no,
                        derived_file_path=out_path_str,
                        derived_sha256=actual_disk_sha or out_sha,
                        metadata_updates={
                            "s2_reviewed": s2_reviewed_flag,
                            "s2_blocked": s2_blocked_flag,
                            "s2_blocking_reasons": u_blocking,
                            "s2_outcome": s2_outcome,
                            "s2_reviewer_id": s2_reviewer,
                            "recovered_from_crash": True,
                        },
                        reviewer=s2_reviewer or "crash-recovery-reconciler",
                        comment="崩溃重启后按磁盘哈希与 S2 检查点对账恢复",
                    )

        if s2_checkpoint and s2_passed and not any_disk_mismatch and s2_outcome == "completed":
            final_task_status = AgentTaskStatus.COMPLETED
            rec_err_code = ""
            rec_err_msg = ""
        elif s2_checkpoint and s2_passed and not any_disk_mismatch:
            final_task_status = AgentTaskStatus.NEEDS_HUMAN_REVIEW
            rec_err_code = ""
            rec_err_msg = ""
        elif s2_checkpoint and s2_outcome == "partial_blocked" and not any_disk_mismatch:
            final_task_status = AgentTaskStatus.PARTIAL_BLOCKED
            rec_err_code = "PARTIAL_BLOCKED_BY_REVIEWER"
            rec_err_msg = "; ".join(s2_blocking)
        else:
            final_task_status = AgentTaskStatus.NEEDS_RECONCILE
            rec_err_code = "" if (s2_checkpoint and not any_disk_mismatch) else "RECOVERED_WITHOUT_S2_CHECKPOINT"
            rec_err_msg = (
                ""
                if (s2_checkpoint and not any_disk_mismatch)
                else "已从暂存区对账恢复数据库记录，尚待 S2 独立审校或磁盘一致性核对完成后方可确认"
            )

        self.record_event(
            task_id,
            "agent_task.crash_recovered",
            final_task_status.value,
            {"recovered_drawing_ids": recovered_ids, "has_s2_checkpoint": bool(s2_checkpoint)},
        )
        return self.update_task_status(
            task_id,
            final_task_status,
            error_code=rec_err_code,
            error_message=rec_err_msg,
        )

    def get_task(self, task_id: str) -> Dict[str, Any]:
        with self.db.connect() as conn:
            t = conn.execute("SELECT * FROM agent_tasks WHERE id = ?", (task_id,)).fetchone()
            if not t:
                raise AgentLedgerError("NOT_FOUND", f"Agent 任务不存在: {task_id}")
            steps = conn.execute(
                "SELECT * FROM agent_steps WHERE task_id = ? ORDER BY step_order ASC",
                (task_id,),
            ).fetchall()
            effects = conn.execute(
                "SELECT * FROM agent_effects WHERE task_id = ? ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()
            events = conn.execute(
                "SELECT * FROM agent_events WHERE task_id = ? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
        data = dict(t)
        data["plan"] = json.loads(data.get("plan_json") or "{}")
        data["report"] = json.loads(data.get("report_json") or "{}")
        data["steps"] = [
            {
                **dict(s),
                "depends_on": json.loads(s["depends_on_json"] or "[]"),
                "input": json.loads(s["input_json"] or "{}"),
                "output": json.loads(s["output_json"] or "{}"),
            }
            for s in steps
        ]
        data["effects"] = [dict(e) for e in effects]
        data["events"] = [
            {**dict(ev), "payload": json.loads(ev["payload_json"] or "{}")} for ev in events
        ]
        return data
