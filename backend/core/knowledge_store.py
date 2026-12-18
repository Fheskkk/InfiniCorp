"""
知识存储 - 管理全局技能和记忆
"""
import json
from datetime import datetime
from typing import Optional

from ..db.database import Database, get_db
from ..models.knowledge import (
    Skill,
    Memory,
    SkillCategory,
    MemoryCategory,
)


class KnowledgeStore:
    """知识存储 - 管理全局技能和记忆"""

    def __init__(self, db: Database):
        self.db = db

    # ─── 技能管理 ─────────────────────────────────────────

    async def save_skill(self, skill: Skill, project_id: Optional[str] = None) -> str:
        """
        保存技能。

        project_id: 省略/None 时沿用 skill.project_id；显式传值覆盖写入作用域。
        """
        await self.db.execute(
            """
            INSERT OR REPLACE INTO skills
            (id, agent_id, project_id, name, description, content, category, confidence,
             source_projects, usage_count, success_count, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                skill.id,
                skill.agent_id,
                project_id if project_id is not None else skill.project_id,
                skill.name,
                skill.description,
                skill.content,
                skill.category.value,
                skill.confidence,
                json.dumps(skill.source_projects),
                skill.usage_count,
                skill.success_count,
                skill.created_at.isoformat(),
                skill.updated_at.isoformat(),
            ),
        )
        await self.db.commit()
        return skill.id

    async def get_skill(self, skill_id: str) -> Optional[Skill]:
        """获取技能"""
        row = await self.db.fetch_one(
            "SELECT * FROM skills WHERE id = ?", (skill_id,)
        )
        if not row:
            return None
        return self._row_to_skill(row)

    async def get_skills_for_agent(
        self, agent_id: str, category: Optional[str] = None, limit: int = 100, project_id: Optional[str] = None
    ) -> list[Skill]:
        """获取智能体的技能列表"""
        if category:
            rows = await self.db.fetch_all(
                """
                SELECT * FROM skills
                WHERE agent_id = ? AND category = ? AND (project_id IS NULL OR project_id = ?)
                ORDER BY confidence DESC, usage_count DESC
                LIMIT ?
                """,
                (agent_id, category, project_id, limit),
            )
        else:
            rows = await self.db.fetch_all(
                """
                SELECT * FROM skills
                WHERE agent_id = ? AND (project_id IS NULL OR project_id = ?)
                ORDER BY confidence DESC, usage_count DESC
                LIMIT ?
                """,
                (agent_id, project_id, limit),
            )
        return [self._row_to_skill(row) for row in rows]

    async def get_relevant_skills(
        self, agent_id: str, task: str, top_k: int = 5, project_id: Optional[str] = None
    ) -> list[Skill]:
        """
 获取与任务相关的技能：词面命中过滤 + 置信度复合键排序，取前 top_k。

 project_id 为 None 时只看基线；非 None 时同时包含该项目内成长的技能。
 task 为空 ⇒ 不过滤（最常用/最重要的前 top_k 条）；
 非空 ⇒ 只保留词面命中的技能，零命中返回空列表。规则（此处不重复）。
 """
        if project_id:
            rows = await self.db.fetch_all(
                """
                SELECT * FROM skills
                WHERE agent_id = ? AND (project_id IS NULL OR project_id = ?) AND status = 'active'
                ORDER BY confidence * (usage_count + 1) DESC
                """,
                (agent_id, project_id),
            )
        else:
            rows = await self.db.fetch_all(
                """
                SELECT * FROM skills
                WHERE agent_id = ? AND project_id IS NULL
                ORDER BY confidence * (usage_count + 1) DESC
                """,
                (agent_id,),
            )
        hits = _filter_by_task([self._row_to_skill(r) for r in rows], task, _skill_text)
        return hits[:max(0, top_k)]

    async def list_skills(
        self, agent_id: str, project_id: Optional[str] = None, limit: int = 200
    ) -> list[Skill]:
        """
        列出该 agent 可见的全部技能，供 Context Builder 生成稳定的知识菜单。

        与 get_relevant_skills 不同：不做相关性/置信度检索，返回全量，排序交给调用方
        （Context Builder 按名称排序以保证前缀逐字节稳定）。

        project_id 为 None 时只看基线；非 None 时同时包含该项目内成长的技能。
        """
        if project_id:
            rows = await self.db.fetch_all(
                """
                SELECT * FROM skills
                WHERE agent_id = ? AND (project_id IS NULL OR project_id = ?) AND status = 'active'
                LIMIT ?
                """,
                (agent_id, project_id, limit),
            )
        else:
            rows = await self.db.fetch_all(
                """
                SELECT * FROM skills
                WHERE agent_id = ? AND project_id IS NULL
                LIMIT ?
                """,
                (agent_id, limit),
            )
        return [self._row_to_skill(row) for row in rows]

    async def update_skill_usage(
        self, skill_id: str, success: bool = True
    ) -> bool:
        """更新技能使用统计"""
        skill = await self.get_skill(skill_id)
        if not skill:
            return False

        skill.usage_count += 1
        if success:
            skill.success_count += 1
        skill.updated_at = datetime.now()

        await self.db.execute(
            """
            UPDATE skills
            SET usage_count = ?, success_count = ?, updated_at = ?
            WHERE id = ?
            """,
            (skill.usage_count, skill.success_count, skill.updated_at.isoformat(), skill_id),
        )
        await self.db.commit()
        return True

    async def update_skill_confidence(
        self, skill_id: str, new_confidence: float
    ) -> bool:
        """更新技能置信度"""
        skill = await self.get_skill(skill_id)
        if not skill:
            return False

        skill.confidence = max(0.0, min(1.0, new_confidence))
        skill.updated_at = datetime.now()

        await self.db.execute(
            "UPDATE skills SET confidence = ?, updated_at = ? WHERE id = ?",
            (skill.confidence, skill.updated_at.isoformat(), skill_id),
        )
        await self.db.commit()
        return True

    async def add_source_project(self, skill_id: str, project_id: str) -> bool:
        """添加来源项目"""
        skill = await self.get_skill(skill_id)
        if not skill:
            return False

        if project_id not in skill.source_projects:
            skill.source_projects.append(project_id)
            skill.updated_at = datetime.now()

            await self.db.execute(
                "UPDATE skills SET source_projects = ?, updated_at = ? WHERE id = ?",
                (json.dumps(skill.source_projects), skill.updated_at.isoformat(), skill_id),
            )
            await self.db.commit()
        return True

    def _row_to_skill(self, row: dict) -> Skill:
        """将数据库行转换为 Skill 对象"""
        return Skill(
            id=row["id"],
            agent_id=row["agent_id"],
            name=row["name"],
            description=row["description"] or "",
            content=row["content"],
            category=SkillCategory(row["category"]) if row["category"] else SkillCategory.OTHER,
            confidence=row["confidence"],
            source_projects=json.loads(row["source_projects"]) if row["source_projects"] else [],
            project_id=row["project_id"],
            usage_count=row["usage_count"], success_count=row["success_count"],
            version=int(row.get("version", 1) or 1),
            source_execution_id=row.get("source_execution_id") or "",
            base_version=int(row.get("base_version", 0) or 0),
            status=row.get("status") or "active",
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    # ─── 记忆管理 ─────────────────────────────────────────

    async def save_memory(self, memory: Memory, project_id: Optional[str] = None) -> str:
        """
        保存记忆。

        project_id: 省略/None 时沿用 memory.project_id；显式传值覆盖写入作用域。
        """
        await self.db.execute(
            """
            INSERT OR REPLACE INTO memories
            (id, agent_id, project_id, category, content, importance, access_count, source,
             created_at, last_accessed)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                memory.id,
                memory.agent_id,
                project_id if project_id is not None else memory.project_id,
                memory.category.value,
                memory.content,
                memory.importance,
                memory.access_count,
                memory.source,
                memory.created_at.isoformat(),
                memory.last_accessed.isoformat(),
            ),
        )
        await self.db.commit()
        return memory.id

    async def get_memory(self, memory_id: str) -> Optional[Memory]:
        """获取记忆"""
        row = await self.db.fetch_one(
            "SELECT * FROM memories WHERE id = ?", (memory_id,)
        )
        if not row:
            return None
        return self._row_to_memory(row)

    async def get_memories_for_agent(
        self,
        agent_id: str,
        category: Optional[str] = None,
        limit: int = 100, project_id: Optional[str] = None,
    ) -> list[Memory]:
        """获取智能体的记忆列表"""
        if category:
            rows = await self.db.fetch_all(
                """
                SELECT * FROM memories
                WHERE agent_id = ? AND category = ? AND (project_id IS NULL OR project_id = ?)
                ORDER BY importance DESC, last_accessed DESC
                LIMIT ?
                """,
                (agent_id, category, project_id, limit),
            )
        else:
            rows = await self.db.fetch_all(
                """
                SELECT * FROM memories
                WHERE agent_id = ? AND (project_id IS NULL OR project_id = ?)
                ORDER BY importance DESC, last_accessed DESC
                LIMIT ?
                """,
                (agent_id, project_id, limit),
            )
        return [self._row_to_memory(row) for row in rows]

    async def get_relevant_memories(
        self, agent_id: str, context: str, top_k: int = 10, project_id: Optional[str] = None
    ) -> list[Memory]:
        """
        获取与上下文相关的记忆：词面命中过滤 + 重要性复合键排序，取前 top_k。

        project_id 为 None 时只看基线；非 None 时同时包含该项目内成长的记忆。
        context 为空 ⇒ 不过滤（最重要的前 top_k 条）；
        非空 ⇒ 只在 content 上做词面匹配（category/source 不参与），零命中返回空列表。
        """
        if project_id:
            rows = await self.db.fetch_all(
                """
                SELECT * FROM memories
                WHERE agent_id = ? AND (project_id IS NULL OR project_id = ?)
                ORDER BY importance * (access_count + 1) DESC
                """,
                (agent_id, project_id),
            )
        else:
            rows = await self.db.fetch_all(
                """
                SELECT * FROM memories
                WHERE agent_id = ? AND project_id IS NULL
                ORDER BY importance * (access_count + 1) DESC
                """,
                (agent_id,),
            )
        hits = _filter_by_task([self._row_to_memory(r) for r in rows], context, _memory_text)
        return hits[:max(0, top_k)]

    async def update_memory_access(self, memory_id: str) -> bool:
        """更新记忆访问时间"""
        memory = await self.get_memory(memory_id)
        if not memory:
            return False

        memory.access_count += 1
        memory.last_accessed = datetime.now()

        await self.db.execute(
            "UPDATE memories SET access_count = ?, last_accessed = ? WHERE id = ?",
            (memory.access_count, memory.last_accessed.isoformat(), memory_id),
        )
        await self.db.commit()
        return True

    async def delete_memory(self, memory_id: str) -> bool:
        """删除记忆"""
        result = await self.db.execute(
            "DELETE FROM memories WHERE id = ?", (memory_id,)
        )
        await self.db.commit()
        return result.rowcount > 0

    def _row_to_memory(self, row: dict) -> Memory:
        """将数据库行转换为 Memory 对象"""
        return Memory(
            id=row["id"],
            agent_id=row["agent_id"],
            category=MemoryCategory(row["category"]) if row["category"] else MemoryCategory.OTHER,
            content=row["content"],
            importance=row["importance"],
            project_id=row["project_id"],
            access_count=row["access_count"], source=row["source"] or "global",
            created_at=datetime.fromisoformat(row["created_at"]),
            last_accessed=datetime.fromisoformat(row["last_accessed"]),
        )


# 全局知识存储实例
_knowledge_store: Optional[KnowledgeStore] = None


async def get_knowledge_store() -> KnowledgeStore:
    """获取全局知识存储实例"""
    global _knowledge_store
    if _knowledge_store is None:
        db = await get_db()
        _knowledge_store = KnowledgeStore(db)
    return _knowledge_store


# ─── 词面检索 ───────────────────────────────────────────

def _task_terms(task: str) -> list[str]:
    """检索串 → term 序列：按空白分词、逐项小写。空串/None/全空白 ⇒ 空列表（= 不过滤）。"""
    if not task:
        return []
    return [term.lower() for term in task.split()]


def _skill_text(skill: Skill) -> str:
    """技能的匹配面：名称 + 简介 + 正文。"""
    return f"{skill.name} {skill.description} {skill.content}"


def _memory_text(memory: Memory) -> str:
    """记忆的匹配面：只有内容（category / source 不参与匹配）。"""
    return memory.content


def _filter_by_task(items: list, task: str, text_of) -> list:
    """按词面命中过滤，命中数降序；task 为空 ⇒ 原样返回。

    排序只 key 在命中数上，Python 的 sort 是稳定的 ⇒ 命中数相同的候选保持调用方
    带回来的 SQL 序（技能 confidence*(usage_count+1)、记忆 importance*(access_count+1)）。
    子串匹配没有中文分词也没有语义，限度见代码注释。
    """
    terms = _task_terms(task)
    if not terms:
        return list(items)
    scored = []
    for item in items:
        haystack = text_of(item).lower()
        hits = sum(1 for term in terms if term in haystack)
        if hits:
            scored.append((hits, item))
    scored.sort(key=lambda pair: -pair[0])
    return [item for _, item in scored]
