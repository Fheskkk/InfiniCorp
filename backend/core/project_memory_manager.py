"""
项目记忆管理器 - 管理项目特定的记忆和候选技能
"""
import json
import uuid
from typing import Optional
from pathlib import Path

from ..db.database import get_project_memory_dir
from ..models.knowledge import (
    ProjectMemory,
    Decision,
    CandidateSkill,
    SkillCategory,
)


class ProjectMemoryManager:
    """项目记忆管理器"""

    def __init__(self, project_id: str, memory_dir: Optional[Path] = None):
        self.project_id = project_id
        self.memory_dir = Path(memory_dir) if memory_dir is not None else get_project_memory_dir(project_id)
        self.memory_dir.mkdir(parents=True, exist_ok=True)

    def _get_agent_memory_path(self, agent_id: str) -> Path:
        """获取智能体的项目记忆文件路径"""
        return self.memory_dir / f"{agent_id}.json"

    async def load_memory(self, agent_id: str) -> ProjectMemory:
        """加载智能体的项目记忆"""
        path = self._get_agent_memory_path(agent_id)

        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return ProjectMemory.from_dict(data)
            except (json.JSONDecodeError, KeyError) as e:
                print(f"[项目记忆] 加载失败: {e}")

        # 返回空记忆
        return ProjectMemory(
            project_id=self.project_id,
            agent_id=agent_id,
        )

    async def save_memory(self, memory: ProjectMemory) -> bool:
        """保存智能体的项目记忆"""
        path = self._get_agent_memory_path(memory.agent_id)

        try:
            data = memory.to_dict()
            path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            return True
        except Exception as e:
            print(f"[项目记忆] 保存失败: {e}")
            return False

    async def add_decision(
        self,
        agent_id: str,
        description: str,
        rationale: str,
    ) -> Decision:
        """添加决策记录"""
        memory = await self.load_memory(agent_id)

        decision = Decision(
            id=str(uuid.uuid4())[:8],
            description=description,
            rationale=rationale,
        )

        memory.decisions.append(decision)
        await self.save_memory(memory)

        return decision

    async def add_candidate_skill(
        self,
        agent_id: str,
        name: str,
        description: str,
        content: str,
        category: SkillCategory = SkillCategory.OTHER,
        evidence: str = "",
    ) -> CandidateSkill:
        """添加候选技能"""
        memory = await self.load_memory(agent_id)

        candidate = CandidateSkill(
            name=name,
            description=description,
            content=content,
            category=category,
            evidence=evidence,
        )

        memory.candidate_skills.append(candidate)
        await self.save_memory(memory)

        return candidate

    async def add_note(self, agent_id: str, note: str) -> bool:
        """添加备注"""
        memory = await self.load_memory(agent_id)
        memory.notes.append(note)
        return await self.save_memory(memory)

    async def update_context(self, agent_id: str, context: str) -> bool:
        """更新项目上下文"""
        memory = await self.load_memory(agent_id)
        memory.context = context
        return await self.save_memory(memory)

    async def get_all_memories(self) -> dict[str, ProjectMemory]:
        """获取所有智能体的项目记忆"""
        memories = {}

        for path in self.memory_dir.glob("*.json"):
            agent_id = path.stem
            try:
                memory = await self.load_memory(agent_id)
                memories[agent_id] = memory
            except Exception as e:
                print(f"[项目记忆] 加载 {agent_id} 失败: {e}")

        return memories

    async def get_candidate_skills(self, agent_id: str) -> list[CandidateSkill]:
        """获取智能体的候选技能"""
        memory = await self.load_memory(agent_id)
        return memory.candidate_skills

    async def get_all_candidate_skills(self) -> dict[str, list[CandidateSkill]]:
        """获取所有智能体的候选技能"""
        result = {}
        memories = await self.get_all_memories()

        for agent_id, memory in memories.items():
            if memory.candidate_skills:
                result[agent_id] = memory.candidate_skills

        return result

    async def clear_memory(self, agent_id: str) -> bool:
        """清空智能体的项目记忆"""
        empty_memory = ProjectMemory(
            project_id=self.project_id,
            agent_id=agent_id,
        )
        return await self.save_memory(empty_memory)
