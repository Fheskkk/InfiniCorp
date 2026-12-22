"""活动日志 - 只追加的项目事件流。

记录用户消息、黑板程序决策、模型执行、任务生命周期、提示词更新与运行状态变化。
actor 取值为 user / program / model / system。
"""

import json
from datetime import datetime
from typing import Optional

from ..db.database import Database, get_db

_FIELDS = (
    "id", "project_id", "occurred_at", "type",
    "action", "result", "task_id", "detail", "actor",
)

ACTIVITY_TYPES = (
    "user_message", "program_decision", "context_read", "program_report",
    "tool_call", "task_output", "task_failure", "budget_event",
    "paused", "resumed", "stopped", "heartbeat", "round_limit",
    "project_completed", "project_reopened", "prompt_updated",
    "service_resumed",
)

ACTIVITY_RESULTS = ("success", "rejected", "failed", "info")
ACTIVITY_ACTORS = ("user", "program", "model", "system")


def _parse_moment(value: str) -> datetime:
    """解析 ISO 时间；带时区的先转本机时区再去掉时区（库里的 occurred_at 是本地 naive）。"""
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is not None:
        moment = moment.astimezone().replace(tzinfo=None)
    return moment


class ActivityLog:
    """活动日志写入器（只追加，不提供更新/删除）"""

    def __init__(self, db: Optional[Database]):
        self.db = db

    async def append(
        self,
        project_id: str,
        type: str,
        *,
        action: str = "",
        result: str = "info",
        task_id: Optional[str] = None,
        detail: Optional[dict] = None,
        actor: str = "system",
    ) -> Optional[int]:
        """追加一条记录，返回自增 id；数据库不可用时静默跳过（不影响业务主流程）。"""
        if self.db is None:
            return None
        occurred_at = datetime.now().isoformat(timespec="microseconds")
        try:
            cursor = await self.db.execute(
                """
                INSERT INTO activity_log
                (project_id, occurred_at, type, action, result, task_id, detail, actor)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    occurred_at,
                    type,
                    action,
                    result,
                    task_id,
                    json.dumps(detail or {}, ensure_ascii=False),
                    actor,
                ),
            )
            await self.db.commit()
            return cursor.lastrowid
        except Exception as e:
            print(f"[活动日志] 写入失败: {e}")
            return None

    @staticmethod
    def _to_item(row: dict) -> dict:
        item = {key: row.get(key) for key in _FIELDS}
        try:
            detail = json.loads(row.get("detail") or "{}")
        except (TypeError, json.JSONDecodeError):
            detail = {}
        item["detail"] = detail if isinstance(detail, dict) else {}
        if item["actor"] is None:
            item["actor"] = "system"
        return item

    async def list_for_project(self, project_id: str) -> list[dict]:
        if self.db is None:
            return []
        rows = await self.db.fetch_all(
            "SELECT * FROM activity_log WHERE project_id = ? "
            "ORDER BY occurred_at ASC, id ASC",
            (project_id,),
        )
        return [self._to_item(row) for row in rows]

    async def query(
        self,
        project_id: str,
        *,
        start: Optional[str] = None,
        end: Optional[str] = None,
        type: Optional[str] = None,
        actor: Optional[str] = None,
        task_id: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        """按条件查询：start 含、end 不含；返回过滤后总数与一页记录。"""
        clauses = ["project_id = ?"]
        params: list = [project_id]
        for column, value in (
            ("type", type),
            ("actor", actor),
            ("task_id", task_id),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        rows = await self.db.fetch_all(
            "SELECT * FROM activity_log WHERE " + " AND ".join(clauses) +
            " ORDER BY occurred_at ASC, id ASC",
            tuple(params),
        )

        start_at = _parse_moment(start) if start else None
        end_at = _parse_moment(end) if end else None
        filtered = []
        for row in rows:
            moment = _parse_moment(row["occurred_at"])
            if start_at is not None and moment < start_at:
                continue
            if end_at is not None and moment >= end_at:
                continue
            filtered.append(self._to_item(row))

        page = filtered[offset:offset + limit]
        return {"items": page, "total": len(filtered)}


async def get_activity_log() -> ActivityLog:
    """全局活动日志实例"""
    db = await get_db()
    return ActivityLog(db)