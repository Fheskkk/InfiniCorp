"""数据模型定义"""

from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from enum import Enum


class AgentStatus(str, Enum):
    """智能体状态"""
    IDLE = "idle"
    THINKING = "thinking"
    WORKING = "working"
    WAITING = "waiting"
    ERROR = "error"


class TaskStatus(str, Enum):
    """任务状态"""
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AgentInfo(BaseModel):
    """智能体信息"""
    id: str
    name: str
    role: str
    description: str
    avatar: str = ""  # emoji 头像
    status: AgentStatus = AgentStatus.IDLE
    can_read: list[str] = []   # 可读的黑板分区
    can_write: list[str] = []  # 可写的黑板分区


class BlackboardEntry(BaseModel):
    """
    黑板条目（黑板中心架构：append-only 条目流，对齐 blackboard_entries 表）。

    只进不出：更新 = 插入新行 + 把旧行 status 标记为 superseded。
    """
    id: int
    project_id: str
    block: str                       # tasks|facts|artifacts|failures|claims|delivery
    key: str                         # 条目主题键
    summary: str                     # 一句话摘要
    detail: str = ""                 # 全文细节（列表接口默认不带）
    status: str = "active"           # active | superseded
    superseded_by: Optional[int] = None
    source: str = ""                 # 写入者标识
    created_at: str


class ChatMessage(BaseModel):
    """聊天消息"""
    id: str
    role: str  # user, assistant, system
    content: str
    agent_id: Optional[str] = None
    agent_name: Optional[str] = None
    avatar: Optional[str] = None
    chat_type: str = "direct"  # direct, group
    meta: Optional[dict] = None  # Leader 结构化回复
    attachments: Optional[list[dict]] = None  # 对话附件
    timestamp: datetime


class TaskInfo(BaseModel):
    """任务信息"""
    id: str
    title: str
    description: str
    status: TaskStatus = TaskStatus.PENDING
    assigned_agent: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


class UserInput(BaseModel):
    """用户输入"""
    content: str = ""
    attachments: list[dict] = []
    client_message_id: Optional[str] = None


class WSMessage(BaseModel):
    """WebSocket 消息"""
    type: str  # chat, blackboard_update, agent_status, task_update
    data: dict
