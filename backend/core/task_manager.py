"""项目任务清单与执行尝试

任务由 Leader 根据用户目标创建和更新；用户只读，不能手工增删改。
状态限定为 pending / in_progress / done / failed / cancelled。
每次派发或重试产生一条独立的执行尝试，产出单独保存、互不覆盖。

注意：类里有 `list` 方法，模块内使用 `list[...]` 类型注解时必须靠
`from __future__ import annotations` 延迟求值。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

TASK_STATUSES = ("pending", "in_progress", "done", "failed", "cancelled")
ATTEMPT_STATUSES = ("running", "success", "failed", "cancelled")

_TASK_FIELDS = (
    "id", "title", "description", "status", "assignee_id_card",
    "created_at", "updated_at", "attempt_count",
)
_ATTEMPT_FIELDS = (
    "task_id", "attempt_id", "agent_id", "attempt", "started_at",
    "finished_at", "status", "output", "error", "failure_count",
)


def _now() -> str:
    return datetime.now().isoformat(timespec="microseconds")


class TaskManager:
    """单个项目的任务清单与执行尝试存储（隔离边界 = project_id）。"""

    def __init__(self, db, project_id: str):
        self.db = db
        self.project_id = project_id

    def _row_to_task(self, row: dict, attempt_count: int = 0) -> dict:
        task = {key: row[key] for key in _TASK_FIELDS if key != "attempt_count"}
        task["attempt_count"] = attempt_count
        return task

    def _row_to_attempt(self, row: dict) -> dict:
        return {key: row[key] for key in _ATTEMPT_FIELDS}

    # ─── 任务 ─────────────────────────────────────────────

    async def create(
        self,
        title: str,
        description: str = "",
        assignee_id_card: Optional[str] = None,
        status: str = "pending",
        position_id: Optional[str] = None,
    ) -> dict:
        if status not in TASK_STATUSES:
            raise ValueError(f"非法任务状态: {status!r}")
        task_id = uuid.uuid4().hex[:12]
        now = _now()
        await self.db.execute(
            """
            INSERT INTO tasks
            (id, project_id, title, description, status, assignee_id_card,
             position_id, failure_count, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (task_id, self.project_id, title, description or "", status,
             assignee_id_card, position_id, now, now),
        )
        await self.db.commit()
        return await self.get(task_id)

    async def get(self, task_id: str) -> Optional[dict]:
        row = await self.db.fetch_one(
            "SELECT * FROM tasks WHERE id = ? AND project_id = ?",
            (task_id, self.project_id),
        )
        if not row:
            return None
        count = await self.attempt_count(task_id)
        return self._row_to_task(row, count)

    async def update(self, task_id: str, **fields) -> Optional[dict]:
        allowed = {"title", "description", "status", "assignee_id_card", "position_id"}
        updates = []
        params = []
        for key in allowed:
            if key not in fields:
                continue
            value = fields[key]
            if key == "status" and value not in TASK_STATUSES:
                raise ValueError(f"非法任务状态: {value!r}")
            updates.append(f"{key} = ?")
            params.append(value)
        if not updates:
            return await self.get(task_id)
        updates.append("updated_at = ?")
        params.append(_now())
        params.extend([task_id, self.project_id])
        result = await self.db.execute(
            f"UPDATE tasks SET {', '.join(updates)} "
            "WHERE id = ? AND project_id = ?",
            tuple(params),
        )
        await self.db.commit()
        if result.rowcount == 0:
            return None
        return await self.get(task_id)

    async def list(self) -> list[dict]:
        rows = await self.db.fetch_all(
            "SELECT * FROM tasks WHERE project_id = ? "
            "ORDER BY created_at ASC, id ASC",
            (self.project_id,),
        )
        counts = await self._attempt_counts([r["id"] for r in rows])
        return [self._row_to_task(row, counts.get(row["id"], 0)) for row in rows]

    async def counts(self) -> dict:
        counts = {status: 0 for status in TASK_STATUSES}
        rows = await self.db.fetch_all(
            "SELECT status, COUNT(*) AS n FROM tasks WHERE project_id = ? "
            "GROUP BY status",
            (self.project_id,),
        )
        for row in rows:
            if row["status"] in counts:
                counts[row["status"]] = int(row["n"])
        return counts

    async def count(self) -> int:
        row = await self.db.fetch_one(
            "SELECT COUNT(*) AS n FROM tasks WHERE project_id = ?",
            (self.project_id,),
        )
        return int(row["n"]) if row else 0

    # ─── 执行尝试────────────────────────────────

    async def _attempt_counts(self, task_ids: list[str]) -> dict[str, int]:
        if not task_ids:
            return {}
        placeholders = ",".join("?" for _ in task_ids)
        rows = await self.db.fetch_all(
            f"SELECT task_id, COUNT(*) AS n FROM task_attempts "
            f"WHERE project_id = ? AND task_id IN ({placeholders}) GROUP BY task_id",
            (self.project_id, *task_ids),
        )
        return {row["task_id"]: int(row["n"]) for row in rows}

    async def attempt_count(self, task_id: str) -> int:
        row = await self.db.fetch_one(
            "SELECT COUNT(*) AS n FROM task_attempts "
            "WHERE project_id = ? AND task_id = ?",
            (self.project_id, task_id),
        )
        return int(row["n"]) if row else 0

    async def start_attempt(self, task_id: str, agent_id: str) -> dict:
        """为任务创建一次新的执行尝试（attempt 从 1 递增）。"""
        row = await self.db.fetch_one(
            "SELECT MAX(attempt) AS m FROM task_attempts "
            "WHERE project_id = ? AND task_id = ?",
            (self.project_id, task_id),
        )
        attempt_no = (int(row["m"]) + 1) if row and row["m"] is not None else 1
        attempt_id = uuid.uuid4().hex
        now = _now()
        await self.db.execute(
            """
            INSERT INTO task_attempts
            (attempt_id, task_id, project_id, agent_id, attempt, status,
             started_at, finished_at, output, error, failure_count)
            VALUES (?, ?, ?, ?, ?, 'running', ?, NULL, '', NULL, 0)
            """,
            (attempt_id, task_id, self.project_id, agent_id, attempt_no, now),
        )
        await self.db.execute(
            "UPDATE tasks SET status = 'in_progress', updated_at = ? "
            "WHERE id = ? AND project_id = ?",
            (now, task_id, self.project_id),
        )
        await self.db.commit()
        return await self.get_attempt(attempt_id)

    async def get_attempt(self, attempt_id: str) -> Optional[dict]:
        row = await self.db.fetch_one(
            "SELECT * FROM task_attempts WHERE attempt_id = ? AND project_id = ?",
            (attempt_id, self.project_id),
        )
        return self._row_to_attempt(row) if row else None

    async def finish_attempt(
        self,
        attempt_id: str,
        status: str,
        output: str = "",
        error: Optional[str] = None,
        failure_count: Optional[int] = None,
    ) -> Optional[dict]:
        if status not in ATTEMPT_STATUSES:
            raise ValueError(f"非法尝试状态: {status!r}")
        fields = ["status = ?", "finished_at = ?", "output = ?", "error = ?"]
        params: list = [status, _now(), output or "", error]
        if failure_count is not None:
            fields.append("failure_count = ?")
            params.append(int(failure_count))
        params.extend([attempt_id, self.project_id])
        await self.db.execute(
            f"UPDATE task_attempts SET {', '.join(fields)} "
            "WHERE attempt_id = ? AND project_id = ?",
            tuple(params),
        )
        await self.db.commit()
        return await self.get_attempt(attempt_id)

    async def list_attempts(self, task_id: str) -> list[dict]:
        rows = await self.db.fetch_all(
            "SELECT * FROM task_attempts WHERE project_id = ? AND task_id = ? "
            "ORDER BY attempt ASC, started_at ASC",
            (self.project_id, task_id),
        )
        return [self._row_to_attempt(row) for row in rows]

    async def running_count(self, agent_id: str) -> int:
        row = await self.db.fetch_one(
            "SELECT COUNT(*) AS n FROM task_attempts "
            "WHERE project_id = ? AND agent_id = ? AND status = 'running'",
            (self.project_id, agent_id),
        )
        return int(row["n"]) if row else 0

    async def cancel_running_attempts(self, error: str = "服务重启，执行尝试被取消") -> int:
        """服务重启或容器中断时把遗留的 running 尝试收尾（不会自动重试）。"""
        rows = await self.db.fetch_all(
            "SELECT attempt_id FROM task_attempts "
            "WHERE project_id = ? AND status = 'running'",
            (self.project_id,),
        )
        for row in rows:
            await self.finish_attempt(
                row["attempt_id"], "cancelled", output="", error=error,
            )
        return len(rows)

    async def record_failure(self, task_id: str) -> int:
        """连续失败计数 +1，返回新计数。"""
        await self.db.execute(
            "UPDATE tasks SET failure_count = failure_count + 1, updated_at = ? "
            "WHERE id = ? AND project_id = ?",
            (_now(), task_id, self.project_id),
        )
        await self.db.commit()
        row = await self.db.fetch_one(
            "SELECT failure_count FROM tasks WHERE id = ? AND project_id = ?",
            (task_id, self.project_id),
        )
        return int(row["failure_count"]) if row else 0

    async def reset_failure(self, task_id: str) -> None:
        await self.db.execute(
            "UPDATE tasks SET failure_count = 0, updated_at = ? "
            "WHERE id = ? AND project_id = ?",
            (_now(), task_id, self.project_id),
        )
        await self.db.commit()

    async def failure_count(self, task_id: str) -> int:
        row = await self.db.fetch_one(
            "SELECT failure_count FROM tasks WHERE id = ? AND project_id = ?",
            (task_id, self.project_id),
        )
        return int(row["failure_count"]) if row else 0