"""
知识数据结构 - 定义技能、记忆、项目记忆等数据模型
"""
from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field
from enum import Enum


class SkillCategory(str, Enum):
    """技能分类"""
    CODING = "coding"
    TESTING = "testing"
    DESIGN = "design"
    ARCHITECTURE = "architecture"
    DOCUMENTATION = "documentation"
    OTHER = "other"


class MemoryCategory(str, Enum):
    """记忆分类"""
    USER_PREFERENCE = "user_preference"
    LESSON = "lesson"
    PATTERN = "pattern"
    FACT = "fact"
    OTHER = "other"


class Skill(BaseModel):
    """全局技能"""
    id: str
    agent_id: str
    project_id: Optional[str] = None   # 内部作用域：None = 人才库基线
    name: str
    description: str
    content: str
    category: SkillCategory = SkillCategory.OTHER
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    source_projects: list[str] = Field(default_factory=list)
    usage_count: int = 0
    success_count: int = 0
    version: int = 1
    source_execution_id: str = ""
    base_version: int = 0
    status: str = "active"
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)

    @property
    def success_rate(self) -> float:
        """成功率"""
        return self.success_count / max(1, self.usage_count)

    def to_dict(self) -> dict:
        """转换为字典"""
        return {
            "id": self.id,
            "agent_id": self.agent_id,
            "name": self.name,
            "description": self.description,
            "content": self.content,
            "category": self.category.value,
            "confidence": self.confidence,
            "source_projects": self.source_projects,
            "usage_count": self.usage_count,
            "success_count": self.success_count,
            "success_rate": self.success_rate,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


class Memory(BaseModel):
    """智能体记忆"""
    id: str
    agent_id: str
    project_id: Optional[str] = None   # 内部作用域：None = 人才库基线
    category: MemoryCategory = MemoryCategory.OTHER
    content: str
    importance: float = Field(default=0.5, ge=0.0, le=1.0)
    access_count: int = 0
    source: str = "global"  # "global" 或 project_id
    created_at: datetime = Field(default_factory=datetime.now)
    last_accessed: datetime = Field(default_factory=datetime.now)

    def to_dict(self) -> dict:
        """转换为字典"""
        return {
            "id": self.id,
            "agent_id": self.agent_id,
            "category": self.category.value,
            "content": self.content,
            "importance": self.importance,
            "access_count": self.access_count,
            "source": self.source,
            "created_at": self.created_at.isoformat(),
            "last_accessed": self.last_accessed.isoformat(),
        }


class Decision(BaseModel):
    """决策记录"""
    id: str
    description: str
    rationale: str
    timestamp: datetime = Field(default_factory=datetime.now)

    def to_dict(self) -> dict:
        """转换为字典"""
        return {
            "id": self.id,
            "description": self.description,
            "rationale": self.rationale,
            "timestamp": self.timestamp.isoformat(),
        }


class CandidateSkill(BaseModel):
    """候选技能（待验证）"""
    name: str
    description: str
    content: str
    category: SkillCategory = SkillCategory.OTHER
    confidence: float = Field(default=0.3, ge=0.0, le=1.0)
    evidence: str = ""

    def to_dict(self) -> dict:
        """转换为字典"""
        return {
            "name": self.name,
            "description": self.description,
            "content": self.content,
            "category": self.category.value,
            "confidence": self.confidence,
            "evidence": self.evidence,
        }


class ProjectMemory(BaseModel):
    """项目特定记忆"""
    project_id: str
    agent_id: str
    context: str = ""
    decisions: list[Decision] = Field(default_factory=list)
    candidate_skills: list[CandidateSkill] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    def to_dict(self) -> dict:
        """转换为字典"""
        return {
            "project_id": self.project_id,
            "agent_id": self.agent_id,
            "context": self.context,
            "decisions": [d.to_dict() for d in self.decisions],
            "candidate_skills": [s.to_dict() for s in self.candidate_skills],
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ProjectMemory":
        """从字典创建"""
        decisions = [Decision(**d) for d in data.get("decisions", [])]
        candidate_skills = [CandidateSkill(**s) for s in data.get("candidate_skills", [])]
        return cls(
            project_id=data["project_id"],
            agent_id=data["agent_id"],
            context=data.get("context", ""),
            decisions=decisions,
            candidate_skills=candidate_skills,
            notes=data.get("notes", []),
        )
