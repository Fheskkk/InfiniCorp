"""项目内 Agent 个人提示词版本与成长写入。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime


class PromptVersionStore:
    """完整保存个人提示词版本；激活采用 base_version 检查，避免并行覆盖。"""

    def __init__(self, runtime):
        self.runtime = runtime
        self.db = runtime.project_manager.db
        self.project_id = runtime.project_id
        self._lock = asyncio.Lock()

    async def active(self, agent_id: str) -> dict | None:
        return await self.db.fetch_one(
            "SELECT * FROM agent_prompt_versions WHERE project_id = ? AND agent_id = ? "
            "AND status = 'active' ORDER BY version DESC LIMIT 1",
            (self.project_id, agent_id),
        )

    async def update(
        self, *, agent_id: str, content: str, reason: str,
        source_execution_id: str, base_version: int | None = None,
    ) -> dict:
        text = (content or "").strip()
        if not text:
            return {"success": False, "error": "提示词内容不能为空"}
        if not (reason or "").strip():
            return {"success": False, "error": "提示词修改原因不能为空"}
        async with self._lock:
            current = await self.active(agent_id)
            current_version = int(current["version"]) if current else 0
            expected = current_version if base_version is None else int(base_version)
            next_version = current_version + 1
            status = "active" if expected == current_version else "conflicted"
            version_id = uuid.uuid4().hex
            now = datetime.now().isoformat(timespec="microseconds")
            await self.db.execute(
                "INSERT INTO agent_prompt_versions "
                "(id, project_id, agent_id, version, content, reason, "
                "source_execution_id, base_version, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    version_id, self.project_id, agent_id, next_version, text,
                    reason.strip(), source_execution_id or "unknown", expected,
                    status, now,
                ),
            )
            if status == "active" and current is not None:
                await self.db.execute(
                    "UPDATE agent_prompt_versions SET status = 'superseded' WHERE id = ?",
                    (current["id"],),
                )
            await self.db.commit()
            if status == "conflicted":
                return {
                    "success": False,
                    "error": "提示词基础版本已变化，候选版本已保存但未激活",
                    "status": status,
                    "version": next_version,
                    "id": version_id,
                }
            profile = self.runtime.agent_profiles.get(agent_id)
            if profile is not None:
                self.runtime.agent_profiles[agent_id] = profile.model_copy(
                    update={"system_prompt": text}
                )
            return {
                "success": True, "status": status,
                "version": next_version, "id": version_id,
            }
