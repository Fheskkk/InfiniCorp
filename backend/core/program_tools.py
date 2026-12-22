"""协调步骤专属工具定义（不含任何智能体/岗位概念）。"""

from __future__ import annotations

from backend.core.tools import PROMPT_TOOL_SCHEMA, TASK_TOOL_SCHEMA

COORDINATOR_TOOL_SCHEMAS = [
    TASK_TOOL_SCHEMA,
    PROMPT_TOOL_SCHEMA,
    {
        "type": "function",
        "function": {
            "name": "task_list",
            "description": "读取公司黑板上的任务列表（按创建时间升序），可用状态过滤。",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "description": "可选状态，如 ready/claimed/running/delivered/failed/cancelled",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "task_retry",
            "description": "重试一个失败或已取消的任务，重新放回待调度队列。",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "任务 id"},
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_file",
            "description": (
                "把项目工作区里的一个文件发给用户：文件会显示在对话消息里，用户可直接下载。"
                "路径必须是工作区相对路径，越界路径会被拒绝。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "工作区内文件的相对路径，例如 outputs/report.md",
                    },
                    "note": {
                        "type": "string",
                        "description": "随文件发送的说明，可留空",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_run_state",
            "description": (
                "切换公司运行状态。working=继续自主推进；"
                "waiting_user=等待用户补充信息或提高预算（等待期间不触发心跳）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "state": {"type": "string", "enum": ["working", "waiting_user"]},
                    "reason": {"type": "string", "description": "切换原因，用于活动日志"},
                },
                "required": ["state"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "complete_project",
            "description": (
                "只有用户明确要求关闭公司或结束项目、且没有未完成工作时才调用："
                "写出完整完成汇报并把项目置为已完成。交付完一项日常工作不要调用。"
                "汇报必须包含 done / outputs / unfinished / task_stats 四个字段。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "done": {"type": "string", "description": "做了什么"},
                    "outputs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "黑板条目 id 或产物路径列表",
                    },
                    "unfinished": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "未完成项列表，可以为空",
                    },
                    "task_stats": {
                        "type": "object",
                        "description": "任务按状态计数",
                    },
                },
                "required": ["done", "outputs", "unfinished", "task_stats"],
            },
        },
    },
]

COORDINATOR_TOOL_NAMES = {
    "task_publish", "task_list", "task_retry", "send_file", "set_run_state",
    "complete_project", "prompt_update",
}