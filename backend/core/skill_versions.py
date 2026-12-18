"""项目内 Agent 技能版本与按任务恢复快照。"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime

from backend.core.knowledge_store import KnowledgeStore
from backend.models.knowledge import SkillCategory


class SkillVersionStore:
    """技能正文版本化保存；冲突候选不进入后续执行。"""

    def __init__(self, runtime):
        self.runtime = runtime
        self.db = runtime.project_manager.db
        self.project_id = runtime.project_id
        self.knowledge = KnowledgeStore(self.db)
        self._lock = asyncio.Lock()

    async def active(self, agent_id: str, name: str) -> dict | None:
        return await self.db.fetch_one(
            "SELECT * FROM skills WHERE project_id = ? AND agent_id = ? AND name = ? "
            "AND status = 'active' ORDER BY version DESC, updated_at DESC LIMIT 1",
            (self.project_id, agent_id, name),
        )

    async def update(
        self, *, agent_id: str, name: str, content: str, description: str = "",
        category: str = "other", source_execution_id: str,
        base_version: int | None = None,
    ) -> dict:
        name = (name or "").strip() or "未命名技能"
        content = (content or "").strip()
        if not content:
            return {"success": False, "error": "技能正文不能为空"}
        try:
            category = SkillCategory(category).value
        except ValueError:
            category = SkillCategory.OTHER.value
        async with self._lock:
            current = await self.active(agent_id, name)
            current_version = int(current["version"]) if current else 0
            expected = current_version if base_version is None else int(base_version)
            version = current_version + 1
            status = "active" if expected == current_version else "conflicted"
            skill_id = uuid.uuid4().hex
            now = datetime.now().isoformat(timespec="microseconds")
            await self.db.execute(
                "INSERT INTO skills "
                "(id, agent_id, project_id, name, description, content, category, confidence, "
                "source_projects, usage_count, success_count, created_at, updated_at, "
                "version, source_execution_id, base_version, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0.5, ?, 0, 0, ?, ?, ?, ?, ?, ?)",
                (
                    skill_id, agent_id, self.project_id, name, description or "", content,
                    category, json.dumps([self.project_id]), now, now,
                    version, source_execution_id or "unknown", expected, status,
                ),
            )
            if status == "active" and current is not None:
                await self.db.execute(
                    "UPDATE skills SET status = 'superseded' WHERE id = ?",
                    (current["id"],),
                )
            await self.db.commit()
            if status == "conflicted":
                return {
                    "success": False, "error": "技能基础版本已变化，候选已保存但未激活",
                    "status": status, "version": version, "id": skill_id,
                }
            return {"success": True, "status": status, "version": version, "id": skill_id}

    @staticmethod
    def _score(skill, task: str) -> int:
        if not task:
            return 1
        task = task.lower()
        haystack = f"{skill.name} {skill.description} {skill.content}".lower()
        terms = [term.lower() for term in task.split() if term.strip()]
        score = sum(1 for term in terms if term in haystack)
        name = (skill.name or "").strip().lower()
        if name and name in task:
            score += 3
        # 中文没有分词时，用技能名的稳定二元片段做反向词面匹配。
        if len(name) >= 2:
            score += sum(1 for index in range(len(name) - 1) if name[index:index + 2] in task)
        return score

    async def snapshot(self, agent_id: str, task: str, project_id: str | None = None) -> list:
        """读取一次执行的不可变技能对象集合；只带相关正文，不带冲突候选。"""
        scope = project_id or self.project_id
        rows = await self.db.fetch_all(
            "SELECT * FROM skills WHERE agent_id = ? AND (project_id IS NULL OR project_id = ?) "
            "AND status = 'active' ORDER BY name ASC, version DESC, updated_at DESC",
            (agent_id, scope),
        )
        latest_by_name = {}
        for row in rows:
            # 项目版本优先于同名全局基线；同作用域只取最新有效版本。
            key = (row["name"], row["project_id"] is not None)
            if key not in latest_by_name:
                latest_by_name[key] = row
        project_names = {name for name, is_project in latest_by_name if is_project}
        skills = [
            self.knowledge._row_to_skill(row).model_copy(deep=True)
            for (name, is_project), row in latest_by_name.items()
            if is_project or name not in project_names
        ]
        scored = [(self._score(skill, task or ""), skill) for skill in skills]
        selected = [skill for score, skill in scored if score > 0]
        selected.sort(key=lambda skill: (-self._score(skill, task or ""), skill.name, skill.id))
        return selected[:5]
