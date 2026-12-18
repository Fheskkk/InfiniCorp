"""
智能体档案数据模型 - 身份、简历、名片正面、名片背面

一个智能体 = 一个独立的数字员工，拥有：
- 身份信息：身份证号(唯一)、姓名、头像、系统提示词、推荐模型
- 简历(Resume)：创建时间、能力清单、项目经历
- 名片正面(CardFront)：给智能体看的简介，用于大批量筛选时降低上下文压力
- 名片背面(CardBack)：给用户看的信息，智能体看不到（如"需要视觉能力，建议多模态模型"）
"""

from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field


class ProjectExperience(BaseModel):
    """项目经历（简历的一部分）"""
    project_id: str
    project_name: str
    role: str = ""                    # 在该项目担任的岗位
    summary: str = ""                 # 工作概述
    skills_gained: list[str] = Field(default_factory=list)  # 该项目习得的技能名
    joined_at: str = ""               # 加入时间(ISO)
    completed_at: Optional[str] = None


class Resume(BaseModel):
    """简历"""
    created_at: str = ""              # 智能体创建时间(ISO)
    abilities: list[str] = Field(default_factory=list)      # 能力标签
    experiences: list[ProjectExperience] = Field(default_factory=list)  # 项目经历


class CardFront(BaseModel):
    """名片正面（给智能体看，简要信息，用于筛选降上下文）"""
    title: str = ""                   # 一句话头衔，如"资深后端开发"
    summary: str = ""                 # 简介
    tags: list[str] = Field(default_factory=list)  # 能力标签，便于快速筛选


class CardBack(BaseModel):
    """名片背面（给用户看，智能体不可见）"""
    notes: str = ""                   # 使用建议，如"该智能体需视觉能力，建议多模态模型"
    recommended_model: str = ""       # 推荐模型
    requires_vision: bool = False     # 是否需要视觉能力
    requires_tools: list[str] = Field(default_factory=list)  # 建议开放的工具


class AgentProfile(BaseModel):
    """智能体完整档案（对应 agents 表一行）"""
    id_card: str                      # 身份证号（唯一标识）
    name: str
    name_lang: str = "zh"
    avatar: str = "🤖"
    system_prompt: str = ""
    recommended_model: str = ""
    card_front: CardFront = Field(default_factory=CardFront)
    card_back: CardBack = Field(default_factory=CardBack)
    resume: Resume = Field(default_factory=Resume)
    origin: str = "template"          # 'template' 或 'cloned:{源身份证号}'
    responsibilities: list[str] = Field(default_factory=list)  # 职责标签（查重用）
    is_leader: bool = False           # 项目 Leader 标识
    is_creator: bool = False          # 全局创造者标识
    is_creator_generated: bool = False  # 由创造者生成
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    def to_summary(self) -> dict:
        """列表视图用的精简信息（名片正面 + 身份 + 三类标识）"""
        return {
            "id_card": self.id_card,
            "name": self.name,
            "avatar": self.avatar,
            "title": self.card_front.title,
            "summary": self.card_front.summary,
            "tags": self.card_front.tags,
            "origin": self.origin,
            "is_leader": self.is_leader,
            "is_creator": self.is_creator,
            "is_creator_generated": self.is_creator_generated,
        }
