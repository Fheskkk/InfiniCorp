"""数据模型定义"""

from pydantic import BaseModel
from typing import Optional
from datetime import datetime


class BlackboardEntry(BaseModel):
    """黑板条目（append-only 条目流，对齐 blackboard_entries 表）。"""
    id: int
    project_id: str
    block: str
    key: str
    summary: str
    detail: str = ""
    status: str = "active"
    superseded_by: Optional[int] = None
    source: str = ""
    created_at: str


class ChatMessage(BaseModel):
    """聊天消息"""
    id: str
    role: str  # user, assistant, system
    content: str
    chat_type: str = "group"
    meta: Optional[dict] = None
    attachments: Optional[list[dict]] = None
    timestamp: datetime


class UserInput(BaseModel):
    """用户输入"""
    content: str = ""
    attachments: list[dict] = []
    client_message_id: Optional[str] = None


class WSMessage(BaseModel):
    """WebSocket 消息"""
    type: str
    data: dict