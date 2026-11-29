"""任务生命周期与阶段追踪管理器。

支持任务创建、启动、暂停、恢复、完成、失败、取消，以及 Agent 分工与工具调用证据记录。
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Callable, Dict, List, Optional

from core.database import DatabaseManager, utc_now_iso


class TaskManager:
    """持久化任务状态机与执行追踪器。"""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self._listeners: List[Callable[[str, Dict[str, Any]], None]] = []

    def add_listener(self, callback: Callable[[str, Dict[str, Any]], None]) -> None:
        self._listeners.append(callback)

    def _notify(self, event: str, payload: Dict[str, Any]) -> None:
        for cb in self._listeners:
            try:
                cb(event, payload)
            except Exception:
                # 观察者回调失败不得中断核心任务记录
                pass

    def create_task(
        self,
        title: str,
        task_type: str,
        *,
        library_id: Optional[int] = None,
        user_prompt: str = "",
    ) -> str:
        task_id = f"task_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks(
                    id, library_id, title, task_type, status, progress,
                    current_stage, user_prompt, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 'pending', 0.0, '已创建', ?, ?, ?)
                """,
                (task_id, library_id, title, task_type, user_prompt, now, now),
            )
        self._notify("task_created", {"task_id": task_id, "title": title})
        return task_id

    def start_task(self, task_id: str, stage: str = "执行中") -> None:
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status='running', current_stage=?, started_at=COALESCE(started_at, ?), updated_at=?
                WHERE id=?
                """,
                (stage, now, now, task_id),
            )
        self._notify("task_updated", {"task_id": task_id, "status": "running", "stage": stage})

    def pause_task(self, task_id: str, stage: str = "已暂停") -> None:
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE tasks SET status='paused', current_stage=?, updated_at=? WHERE id=?",
                (stage, now, task_id),
            )
        self._notify("task_updated", {"task_id": task_id, "status": "paused", "stage": stage})

    def resume_task(self, task_id: str, stage: str = "恢复执行") -> None:
        self.start_task(task_id, stage=stage)

    def update_progress(self, task_id: str, progress: float, stage: str) -> None:
        clamped = max(0.0, min(100.0, float(progress)))
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE tasks SET progress=?, current_stage=?, updated_at=? WHERE id=?",
                (clamped, stage, now, task_id),
            )
        self._notify(
            "task_progress",
            {"task_id": task_id, "progress": clamped, "stage": stage},
        )

    def complete_task(self, task_id: str, result_summary: str = "已完成") -> None:
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status='completed', progress=100.0, current_stage='已完成',
                    result_summary=?, finished_at=?, updated_at=?
                WHERE id=?
                """,
                (result_summary, now, now, task_id),
            )
        self._notify("task_completed", {"task_id": task_id, "summary": result_summary})

    def fail_task(self, task_id: str, error_message: str) -> None:
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status='failed', current_stage='执行失败',
                    error_message=?, finished_at=?, updated_at=?
                WHERE id=?
                """,
                (error_message, now, now, task_id),
            )
        self._notify("task_failed", {"task_id": task_id, "error": error_message})

    def add_step(
        self,
        task_id: str,
        step_order: int,
        agent_role: str,
        *,
        skill_name: str = "",
        tool_name: str = "",
        status: str = "running",
        evidence: Optional[Dict[str, Any]] = None,
        output_summary: str = "",
    ) -> int:
        now = utc_now_iso()
        ev_str = json.dumps(evidence or {}, ensure_ascii=False)
        finished_at = now if status in {"completed", "failed", "skipped"} else None
        with self.db.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO task_steps(
                    task_id, step_order, agent_role, skill_name, tool_name,
                    status, evidence_json, output_summary, started_at, finished_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    step_order,
                    agent_role,
                    skill_name,
                    tool_name,
                    status,
                    ev_str,
                    output_summary,
                    now,
                    finished_at,
                ),
            )
            step_id = int(cur.lastrowid)
        self._notify(
            "step_added",
            {"task_id": task_id, "step_id": step_id, "agent_role": agent_role},
        )
        return step_id

    def list_tasks(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_task_detail(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                return None
            task = dict(row)
            steps = [
                dict(s)
                for s in conn.execute(
                    "SELECT * FROM task_steps WHERE task_id = ? ORDER BY step_order ASC, id ASC",
                    (task_id,),
                ).fetchall()
            ]
            task["steps"] = steps
            return task
