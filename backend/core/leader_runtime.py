"""项目 Leader 运行时 - 唯一直接面向用户对话的智能体

职责边界：本文件只实现 Leader 身份、对话与结构化回复；
自主循环、心跳、预算、工具动作归。
"""

import json
import os
import re
from typing import Optional

from backend.core.activity_log import ActivityLog
from backend.core.blackboard import Blackboard
from backend.core.host_bridge import HostBridgeError
from backend.core.leader_budget import BudgetExhaustedError
from backend.core.runtime_agent import RuntimeAgent
from backend.llm.client import LLMClient
from backend.models.agent_profile import AgentProfile

_META_BLOCK_RE = re.compile(r"```leader-meta\s*(\{.*?\})\s*```", re.S)
_LABELS = ("理解", "下一步", "已安排", "需要你决定")
_LABEL_RE = re.compile(
    r"^[ \t]*(?:[*#]+)?[ \t]*(理解|下一步|已安排|需要你决定)[ \t]*(?:[*#]+)?[ \t]*"
    r"[：:][ \t]*(.*)$",
    re.M,
)

# 每轮最多 10000 个动作（工具调用或面向用户的汇报）
LEADER_ROUND_ACTION_LIMIT = 10000

REQUIRED_COMPLETION_FIELDS = ("done", "outputs", "unfinished", "team", "task_stats")

LEADER_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "task_create",
            "description": "在项目任务清单里新建一个任务。任务清单是 Leader 维护的执行计划，用户只读。",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "任务标题"},
                    "description": {"type": "string", "description": "任务说明"},
                    "assignee_id_card": {"type": "string", "description": "负责人的身份证号，可留空"},
                    "status": {
                        "type": "string",
                        "enum": ["pending", "in_progress", "done", "failed", "cancelled"],
                        "description": "初始状态，默认 pending",
                    },
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "task_update",
            "description": "更新任务清单里的一个任务（状态、标题、说明或负责人）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "任务 id"},
                    "status": {
                        "type": "string",
                        "enum": ["pending", "in_progress", "done", "failed", "cancelled"],
                    },
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "assignee_id_card": {"type": "string"},
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "task_dispatch",
            "description": (
                "把任务派给一名成员执行，并创建一次执行尝试。"
                "同一智能体最多同时执行 5 个任务。传 task_id 表示重试已有任务；"
                "不传 task_id 时按 title + assignee_id_card 新建任务。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "重试已有任务时传任务 id"},
                    "title": {"type": "string", "description": "新任务标题"},
                    "description": {"type": "string", "description": "新任务说明"},
                    "assignee_id_card": {"type": "string", "description": "执行者身份证号"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "task_correct",
            "description": (
                "Leader 自己修正任务产出：把修正结果保存为一条新的成功尝试，"
                "不覆盖此前失败的尝试，并把任务置为完成。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "任务 id"},
                    "output": {"type": "string", "description": "Leader 修正后的产出"},
                },
                "required": ["task_id", "output"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "task_list",
            "description": "读取项目任务清单（按创建时间升序）。可用状态过滤。",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["pending", "in_progress", "done", "failed", "cancelled"],
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "position_create",
            "description": (
                "在项目里创建一个岗位。必须同时给出非空的岗位名称和责任描述；"
                "同名或同职责的岗位会被系统拒绝。每个成员代表不同职责，同职责只招一个。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "岗位名称"},
                    "responsibility": {"type": "string", "description": "该岗位的责任描述"},
                },
                "required": ["title", "responsibility"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "position_delete",
            "description": "删除自己创建岗位；岗位仍有成员时先自动解雇该成员。",
            "parameters": {
                "type": "object",
                "properties": {
                    "position_id": {"type": "string", "description": "岗位 id"},
                },
                "required": ["position_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "position_list",
            "description": "读取本项目全部岗位与绑定情况（Leader 岗位在最前）。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "member_hire",
            "description": (
                "从全局人才库招聘一名智能体到指定岗位。一个岗位只能有一名成员；"
                "普通成员不能同时被其他项目招聘；项目成员上限 10 名（不含 Leader）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "position_id": {"type": "string", "description": "目标岗位 id"},
                    "id_card": {"type": "string", "description": "候选人身份证号"},
                },
                "required": ["position_id", "id_card"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "member_fire",
            "description": "解雇岗位上的成员：只解除绑定，保留它在本项目内积累的技能与记忆。",
            "parameters": {
                "type": "object",
                "properties": {
                    "position_id": {"type": "string", "description": "岗位 id"},
                },
                "required": ["position_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "member_replace",
            "description": "一次动作替换岗位成员：解除旧成员并绑定新成员。",
            "parameters": {
                "type": "object",
                "properties": {
                    "position_id": {"type": "string", "description": "岗位 id"},
                    "id_card": {"type": "string", "description": "新成员身份证号"},
                },
                "required": ["position_id", "id_card"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "creator_request",
            "description": (
                "人才库没有合适候选时，向全局创造者提交创建请求。必须给出非空职责与至少一项能力；"
                "创造者创建的新智能体先进入人才库，再由你用 member_hire 招聘。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "responsibility": {"type": "string", "description": "需要的职责"},
                    "capabilities": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "需要的能力清单，至少一项",
                    },
                    "name": {"type": "string", "description": "建议姓名，可留空"},
                },
                "required": ["responsibility", "capabilities"],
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
                "汇报必须包含 done / outputs / unfinished / team / task_stats 五个字段。"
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
                    "team": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "position": {"type": "string"},
                                "id_card": {"type": "string"},
                                "task_count": {"type": "integer"},
                            },
                        },
                        "description": "每个岗位对应的智能体身份证号与任务计数",
                    },
                    "task_stats": {
                        "type": "object",
                        "description": "任务按状态计数",
                    },
                },
                "required": ["done", "outputs", "unfinished", "team", "task_stats"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "talent_list",
            "description": "查看全局人才库里当前可招聘的候选人（未在岗的普通成员、全部 Leader 与创造者）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "可选。按姓名 / 岗位 / 简介做词面过滤。",
                    },
                },
                "required": [],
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
                        "description": "工作区内文件的相对路径，例如 uploads/report.md",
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
            "name": "set_leader_state",
            "description": (
                "切换 Leader 自己的运行状态。working=继续自主推进；"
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
]

LEADER_TOOL_NAMES = {
    "task_create", "task_update", "task_list", "task_dispatch", "task_correct",
    "complete_project", "set_leader_state", "talent_list", "creator_request",
    "send_file",
    "position_create", "position_delete", "position_list",
    "member_hire", "member_fire", "member_replace",
}


def llm_disabled() -> bool:
    """离线开关（唯一读取点）：不发起真实模型请求，直接走可读兜底。"""
    return os.getenv("INFINICORP_DISABLE_LLM", "").lower() in (
        "1", "true", "yes", "on",
    )


def validate_completion_report(report) -> Optional[str]:
    """完成汇报缺字段时返回错误文案；合法时返回 None。"""
    if not isinstance(report, dict):
        return "完成汇报必须是一个对象"
    missing = [key for key in REQUIRED_COMPLETION_FIELDS if key not in report]
    if missing:
        return "完成汇报缺少字段: " + ", ".join(missing)
    return None


def render_completion_report(report: dict) -> str:
    """把完成汇报渲染成用户可读的消息。"""
    outputs = report.get("outputs") or []
    unfinished = report.get("unfinished") or []
    team = report.get("team") or []
    stats = report.get("task_stats") or {}

    def _items(value):
        if isinstance(value, (list, tuple)):
            return "；".join(str(x) for x in value) if value else "无"
        return str(value) if value else "无"

    team_text = "无"
    if isinstance(team, list) and team:
        parts = []
        for item in team:
            if isinstance(item, dict):
                parts.append(
                    f"{item.get('position') or '岗位'} "
                    f"{item.get('id_card') or ''}：{item.get('task_count', 0)} 个任务".strip()
                )
            else:
                parts.append(str(item))
        team_text = "；".join(parts)
    if isinstance(stats, dict):
        stats_text = "；".join(f"{k}={v}" for k, v in stats.items()) or "无"
    else:
        stats_text = str(stats) if stats else "无"

    return (
        "完成汇报：\n"
        f"做了什么：{report.get('done') or '无'}\n"
        f"产出：{_items(outputs)}\n"
        f"未完成：{_items(unfinished)}\n"
        f"团队：{team_text}\n"
        f"任务统计：{stats_text}"
    )


def _as_list(value) -> list:
    """把模型可能给出的字符串 / null / 列表统一成列表"""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text or text == "无":
            return []
        return [text]
    return [value]


def _render_meta(meta: dict) -> str:
    """把结构化信息渲染成用户可读的四段文本"""
    next_steps = meta.get("next_steps") or []
    assignments = meta.get("assignments") or []
    decisions = meta.get("decisions_needed") or []

    parts = [f"理解：{meta.get('understanding') or '无'}"]
    if next_steps:
        parts.append("下一步：" + "；".join(str(x) for x in next_steps))
    else:
        parts.append("下一步：无")
    if assignments:
        rendered = []
        for item in assignments:
            if isinstance(item, dict):
                position = item.get("position") or item.get("岗位") or ""
                card = item.get("id_card") or item.get("agent_id") or ""
                task = item.get("task") or item.get("任务") or ""
                rendered.append(f"{position} {card}：{task}".strip())
            else:
                rendered.append(str(item))
        parts.append("已安排：" + "；".join(rendered))
    else:
        parts.append("已安排：无")
    if decisions:
        parts.append("需要你决定：" + "；".join(str(x) for x in decisions))
    else:
        parts.append("需要你决定：无")
    return "\n".join(parts)


def parse_leader_reply(raw: str) -> tuple[str, dict]:
    """从 Leader 的 LLM 原始回复中拆出可见文本与四键 meta。

    优先读取 ```leader-meta JSON 代码块；缺失或非法时退回按四段标签解析。
    任何情况下返回的 meta 都包含 understanding / next_steps / assignments /
    decisions_needed 四个键，可见文本也一定读得出这四项。
    """
    text = raw or ""
    meta: dict = {}

    matches = list(_META_BLOCK_RE.finditer(text))
    if matches:
        block = matches[-1]
        try:
            parsed = json.loads(block.group(1))
            if isinstance(parsed, dict):
                meta = parsed
        except json.JSONDecodeError:
            pass
        text = (text[: block.start()] + text[block.end():]).strip()

    # 按标签解析可见文本（JSON 里没有的项用标签值补齐）
    labels: dict[str, str] = {}
    for match in _LABEL_RE.finditer(text):
        label, value = match.group(1), match.group(2).strip()
        if label not in labels:
            labels[label] = value

    understanding = meta.get("understanding")
    if not isinstance(understanding, str) or not understanding.strip():
        understanding = labels.get("理解", "").strip()
    next_steps = meta.get("next_steps")
    if next_steps is None:
        next_steps = labels.get("下一步", "")
    assignments = meta.get("assignments")
    if assignments is None:
        assignments = labels.get("已安排", "")
    decisions = meta.get("decisions_needed")
    if decisions is None:
        decisions = labels.get("需要你决定", "")

    normalized = {
        "understanding": understanding.strip() if isinstance(understanding, str) else (str(understanding) if understanding else "无"),
        "next_steps": [str(x) for x in _as_list(next_steps)],
        "assignments": _as_list(assignments),
        "decisions_needed": [str(x) for x in _as_list(decisions)],
    }
    normalized["understanding"] = normalized["understanding"] or "无"

    # 可见文本必须能读出四项；模型只给了 JSON 或四段不全时补一段可读摘要
    missing = [label for label in _LABELS if label not in labels]
    if missing or not text.strip():
        rendered = _render_meta(normalized)
        text = f"{text}\n\n{rendered}".strip() if text.strip() else rendered

    return text, normalized


class LeaderRuntime(RuntimeAgent):
    """项目 Leader：保留 RuntimeAgent 的工具/知识接线，另加结构化对话与状态动作。"""

    def __init__(
        self,
        profile: AgentProfile,
        project_id: str,
        blackboard: Blackboard,
        llm: LLMClient,
        position_title: Optional[str] = None,
        project_manager=None,
        knowledge_store=None,
        project_memory_manager=None,
        tool_registry=None,
    ):
        super().__init__(
            profile=profile,
            position_title="项目 Leader",
            blackboard=blackboard,
            llm=llm,
            project_id=project_id,
            knowledge_store=knowledge_store,
            project_memory_manager=project_memory_manager,
            project_manager=project_manager,
            tool_registry=tool_registry,
        )
        self.activity_log = ActivityLog(
            project_manager.db if project_manager is not None else None
        )
        # 由 ProjectRuntime 注入：Leader 维护的项目任务清单
        self.task_manager = None
        # 由 ProjectRuntime 注入：项目运行时（团队变更后同步成员）与岗位管理器
        self.project_runtime = None
        self.position_manager = None
        # 容器项目通过宿主受控接口访问全局人才库；宿主项目为 None，走本地路径
        self.host_bridge = None

    async def _apply_leader_status(self, state: str) -> None:
        """统一更新 Leader 运行状态；有项目运行时时同步广播给前端。"""
        if self.project_runtime is not None and hasattr(
            self.project_runtime, "set_leader_status"
        ):
            await self.project_runtime.set_leader_status(state)
        elif self.project_manager is not None:
            await self.project_manager.update_leader_status(self.project_id, state)

    async def _ask_llm(self, prompt: str) -> str:
        """调用模型；失败时返回空串，由调用方走可读的兜底回复。

        预算到顶不是普通失败：必须向上抛，由轮次调度器把项目切到 budget_exhausted。
        """
        if llm_disabled():
            return ""
        try:
            messages = await self.context_builder.build(prompt, self._conversation_history)
            response = await self.llm.chat(messages)
            response = response or ""
            self._conversation_history.append({"role": "user", "content": prompt})
            self._conversation_history.append({"role": "assistant", "content": response})
            return response
        except BudgetExhaustedError:
            raise
        except Exception as e:
            print(f"[Leader] 模型调用失败，使用兜底回复: {e}")
            return ""

    async def respond_to_user(self, content: str, prompt: Optional[str] = None) -> dict:
        """处理一次用户输入（或系统触发的轮次），返回 {content, meta}。"""
        raw = await self._ask_llm(prompt or content)
        if not raw.strip():
            raw = (
                f"理解：{content}\n"
                "下一步：无\n"
                "已安排：无\n"
                "需要你决定：无"
            )
        visible, meta = parse_leader_reply(raw)
        return {"content": visible, "meta": meta}

    async def resume_completed_project(self) -> dict:
        """Leader 决定继续推进已完成的项目：状态置回 active、运行状态 working。"""
        if self.project_manager is not None:
            await self.project_manager.update_project_status(self.project_id, "active")
            await self._apply_leader_status("working")
        await self.activity_log.append(
            self.project_id,
            "leader_decision",
            action="恢复已完成项目",
            result="success",
            agent_id=self.id,
            detail={"action": "resume_completed_project"},
        )
        return {"success": True}

    async def complete_project(self, report: dict) -> dict:
        """Leader 自评完成：写完成汇报、项目置 completed、运行状态 completed。

        调用方必须先通过 validate_completion_report 校验；缺失字段的汇报不会走到这里。
        """
        if self.project_manager is not None:
            await self.project_manager.update_project_status(self.project_id, "completed")
            await self._apply_leader_status("completed")
        content = render_completion_report(report)
        await self.activity_log.append(
            self.project_id,
            "project_completed",
            action="项目完成",
            result="success",
            agent_id=self.id,
            detail={**report, "message": content},
        )
        return {"success": True, "content": content}

    async def set_leader_state(self, state: str, reason: str = "") -> dict:
        """Leader 自己选择运行状态：working / waiting_user。"""
        if state not in ("working", "waiting_user"):
            return {"success": False, "error": f"不支持的状态: {state}"}
        if self.project_manager is not None:
            await self._apply_leader_status(state)
        await self.activity_log.append(
            self.project_id,
            "leader_decision",
            action="切换运行状态",
            result="success",
            agent_id=self.id,
            detail={"action": "set_leader_state", "state": state, "reason": reason},
        )
        return {"success": True, "state": state}

    async def _position_manager(self):
        """本项目的岗位管理器（ProjectRuntime 注入优先，测试可单独注入）。"""
        if self.position_manager is None:
            from backend.core.position_manager import get_position_manager
            self.position_manager = await get_position_manager()
        return self.position_manager

    async def _assigned_position_id(self, id_card: str) -> Optional[str]:
        """智能体在本项目占用的岗位 id；不在任何岗位上返回 None。"""
        if self.project_manager is None or not id_card:
            return None
        row = await self.project_manager.db.fetch_one(
            "SELECT id FROM project_positions "
            "WHERE project_id = ? AND assigned_agent_card = ? LIMIT 1",
            (self.project_id, id_card),
        )
        return row["id"] if row else None

    async def _validate_assignee(self, id_card: Optional[str]) -> Optional[str]:
        """任务执行者必须在本项目任职（Leader 本人或已绑定成员）。"""
        if not id_card or id_card == self.id:
            return None
        if await self._assigned_position_id(id_card):
            return None
        return "执行者不在本项目"

    async def _ensure_member_snapshot(self, id_card: str) -> Optional[str]:
        """容器项目招聘/替换前，从宿主人才库取档案并写入项目库快照。

        返回错误文案表示不能继续；返回 None 表示快照已就绪（或本来就走本地路径）。
        """
        if self.host_bridge is None:
            return None
        if not id_card:
            return "缺少成员身份证号"
        try:
            profile = await self.host_bridge.get_talent(id_card)
        except HostBridgeError as e:
            return str(e)
        if profile is None:
            return "人才库中不存在该智能体"
        if profile.get("is_creator"):
            return "创造者不能被招聘为普通成员"
        from backend.core.project_store import save_agent_snapshot

        await save_agent_snapshot(
            self.project_manager.db, AgentProfile(**profile)
        )
        return None

    async def _team_tool(self, tool_name: str, arguments: dict) -> Optional[dict]:
        """执行团队相关工具；不是团队工具时返回 None。"""
        team_tools = {
            "position_create", "position_delete", "position_list",
            "member_hire", "member_fire", "member_replace",
        }
        if tool_name not in team_tools:
            return None
        if tool_name in ("member_hire", "member_replace"):
            # 容器项目先从宿主人才库取档案并写入项目快照，招聘规则仍由项目库校验
            error = await self._ensure_member_snapshot(arguments.get("id_card", ""))
            if error:
                return {"success": False, "error": error}
        pos_mgr = await self._position_manager()

        if tool_name == "position_create":
            return await pos_mgr.create_position(
                self.project_id,
                arguments.get("title", ""),
                arguments.get("responsibility", ""),
                actor="leader",
            )
        if tool_name == "position_delete":
            return await pos_mgr.delete_position(
                self.project_id, arguments.get("position_id", ""), actor="leader"
            )
        if tool_name == "position_list":
            positions = await pos_mgr.list_positions(self.project_id)
            return {"success": True, "positions": positions}
        if tool_name == "member_hire":
            return await pos_mgr.hire_member(
                self.project_id,
                arguments.get("position_id", ""),
                arguments.get("id_card", ""),
                actor="leader",
            )
        if tool_name == "member_fire":
            return await pos_mgr.fire_member(
                self.project_id, arguments.get("position_id", ""), actor="leader"
            )
        return await pos_mgr.replace_member(
            self.project_id,
            arguments.get("position_id", ""),
            arguments.get("id_card", ""),
            actor="leader",
        )

    async def _after_team_change(self, result: dict) -> None:
        """团队变更后立即同步运行时成员并转达需要用户知道的信息。"""
        if result.get("success") and self.project_runtime is not None:
            await self.project_runtime.sync_members_from_positions()
        notice = result.get("notify_user")
        if notice and self.project_runtime is not None:
            await self.project_runtime._emit_system_msg(notice)

    async def handle_leader_tool(self, tool_name: str, arguments: dict) -> tuple[str, Optional[str]]:
        """执行 Leader 专属工具，返回 (JSON 文本结果, 副作用标记)。

        副作用标记：`completed` 表示项目刚被 Leader 自评完成，轮次应马上结束。
        """
        if tool_name not in LEADER_TOOL_NAMES:
            return json.dumps({"error": f"未知 Leader 工具: {tool_name}"}, ensure_ascii=False), None

        try:
            team_result = await self._team_tool(tool_name, arguments)
            if team_result is not None:
                await self._after_team_change(team_result)
                if not team_result.get("success"):
                    return json.dumps(
                        {"error": team_result["error"]}, ensure_ascii=False
                    ), None
                return json.dumps(team_result, ensure_ascii=False), None

            if tool_name not in (
                "task_create", "task_update", "task_list", "task_dispatch", "task_correct",
                "complete_project", "talent_list", "creator_request", "set_leader_state",
                "send_file",
            ):
                return json.dumps(
                    {"error": f"未知 Leader 工具: {tool_name}"}, ensure_ascii=False
                ), None

            if tool_name == "send_file":
                if self.project_runtime is None:
                    return json.dumps(
                        {"error": "项目运行时未就绪"}, ensure_ascii=False
                    ), None
                result = await self.project_runtime.send_file_to_user(
                    self,
                    arguments.get("path", "") or "",
                    arguments.get("note", "") or "",
                )
                if not result.get("success"):
                    return json.dumps(
                        {"error": result.get("error")}, ensure_ascii=False
                    ), None
                return json.dumps(result, ensure_ascii=False), None

            if self.task_manager is None:
                return json.dumps({"error": "任务清单未就绪"}, ensure_ascii=False), None

            if tool_name == "task_create":
                if self.project_runtime is not None and self.project_runtime.execution_engine is not None:
                    return json.dumps({
                        "error": "请使用 task_publish 向黑板发布可执行任务"
                    }, ensure_ascii=False), None
                assignee = arguments.get("assignee_id_card")
                error = await self._validate_assignee(assignee)
                if error:
                    return json.dumps({"error": error}, ensure_ascii=False), None
                task = await self.task_manager.create(
                    title=arguments.get("title", ""),
                    description=arguments.get("description", "") or "",
                    assignee_id_card=assignee,
                    status=arguments.get("status") or "pending",
                    position_id=await self._assigned_position_id(assignee) if assignee else None,
                )
                return json.dumps({"success": True, "task": task}, ensure_ascii=False), None

            if tool_name == "task_update":
                task_id = arguments.get("task_id")
                if not task_id:
                    return json.dumps({"error": "task_update 需要 task_id"}, ensure_ascii=False), None
                if "assignee_id_card" in arguments:
                    error = await self._validate_assignee(
                        arguments.get("assignee_id_card")
                    )
                    if error:
                        return json.dumps({"error": error}, ensure_ascii=False), None
                fields = {
                    key: arguments[key]
                    for key in ("title", "description", "status", "assignee_id_card")
                    if key in arguments
                }
                task = await self.task_manager.update(task_id, **fields)
                if task is None:
                    return json.dumps({"error": f"任务不存在: {task_id}"}, ensure_ascii=False), None
                return json.dumps({"success": True, "task": task}, ensure_ascii=False), None

            if tool_name == "task_list":
                if self.project_runtime is not None and self.project_runtime.execution_engine is not None:
                    tasks = await self.project_runtime.execution_engine.blackboard_tasks.list()
                else:
                    tasks = await self.task_manager.list()
                status = arguments.get("status")
                if status:
                    tasks = [t for t in tasks if t["status"] == status]
                return json.dumps({"tasks": tasks}, ensure_ascii=False), None

            if tool_name == "task_dispatch":
                if self.project_runtime is None:
                    return json.dumps(
                        {"error": "项目运行时未就绪"}, ensure_ascii=False
                    ), None
                if self.project_runtime.execution_engine is not None:
                    tasks = self.project_runtime.execution_engine.blackboard_tasks
                    if arguments.get("task_id"):
                        result = await tasks.retry(arguments["task_id"], self.id)
                    else:
                        result = await tasks.publish(
                            title=arguments.get("title", "") or "",
                            description=arguments.get("description", "") or "",
                            assignee_id_card=arguments.get("assignee_id_card"),
                            source=self.id,
                        )
                else:
                    result = await self.project_runtime.dispatch_task(
                        title=arguments.get("title", "") or "",
                        description=arguments.get("description", "") or "",
                        assignee_id_card=arguments.get("assignee_id_card"),
                        task_id=arguments.get("task_id"),
                    )
                if not result.get("success"):
                    return json.dumps(
                        {"error": result["error"]}, ensure_ascii=False
                    ), None
                return json.dumps(result, ensure_ascii=False), None

            if tool_name == "task_correct":
                if self.project_runtime is None:
                    return json.dumps(
                        {"error": "项目运行时未就绪"}, ensure_ascii=False
                    ), None
                result = await self.project_runtime.correct_task(
                    arguments.get("task_id", ""), arguments.get("output", "") or ""
                )
                if not result.get("success"):
                    return json.dumps(
                        {"error": result["error"]}, ensure_ascii=False
                    ), None
                return json.dumps(result, ensure_ascii=False), None

            if tool_name == "complete_project":
                profile = None
                if self.project_runtime is not None and hasattr(
                    self.project_runtime, "get_company_profile"
                ):
                    try:
                        profile = await self.project_runtime.get_company_profile()
                    except Exception:
                        profile = None
                if isinstance(profile, dict) and profile.get("template") not in (None, "", "custom"):
                    return json.dumps({
                        "error": (
                            "公司完成一项工作后应保持运行、等待下一项工作，不能结束项目；"
                            "只有用户明确要求关闭公司或结束项目时才调用 complete_project。"
                        )
                    }, ensure_ascii=False), None
                error = validate_completion_report(arguments)
                if error:
                    return json.dumps({"error": error}, ensure_ascii=False), None
                result = await self.complete_project(arguments)
                return json.dumps({"success": True}, ensure_ascii=False), "completed"

            if tool_name == "talent_list":
                keyword = (arguments.get("keyword") or "").strip().lower()
                if self.host_bridge is not None:
                    try:
                        agents = await self.host_bridge.list_talent(keyword)
                    except HostBridgeError as e:
                        return json.dumps({"error": str(e)}, ensure_ascii=False), None
                    return json.dumps({"agents": agents}, ensure_ascii=False), None
                from backend.core.talent_pool import TalentPool
                pool = TalentPool(self.project_manager.db)
                profiles = await pool.list_available()
                agents = []
                for profile in profiles:
                    if profile.is_creator:
                        # 招聘候选列表排除创造者（人才库列表仍包含它）
                        continue
                    summary = profile.to_summary()
                    haystack = " ".join(str(x) for x in (
                        summary.get("name"), summary.get("title"),
                        summary.get("summary"), " ".join(summary.get("tags") or []),
                    )).lower()
                    if keyword and keyword not in haystack:
                        continue
                    agents.append(summary)
                return json.dumps({"agents": agents}, ensure_ascii=False), None

            if tool_name == "creator_request":
                if self.host_bridge is not None:
                    try:
                        result = await self.host_bridge.creator_request(
                            arguments.get("responsibility", "") or "",
                            arguments.get("capabilities") or [],
                            name=arguments.get("name"),
                        )
                    except HostBridgeError as e:
                        return json.dumps({"error": str(e)}, ensure_ascii=False), None
                    return json.dumps(result, ensure_ascii=False), None
                from backend.core.creator import get_creator_service

                service = await get_creator_service()
                result = await service.create_agent(
                    self.project_id,
                    arguments.get("responsibility", "") or "",
                    arguments.get("capabilities") or [],
                    name=arguments.get("name"),
                    actor="leader",
                )
                if not result.get("success"):
                    return json.dumps(
                        {"error": result["error"]}, ensure_ascii=False
                    ), None
                return json.dumps(result, ensure_ascii=False), None

            if tool_name == "set_leader_state":
                result = await self.set_leader_state(
                    arguments.get("state", ""), arguments.get("reason", "") or ""
                )
                if not result.get("success"):
                    return json.dumps(result, ensure_ascii=False), None
                return json.dumps(result, ensure_ascii=False), None

        except ValueError as e:
            return json.dumps({"error": str(e)}, ensure_ascii=False), None
        except Exception as e:
            return json.dumps({"error": f"Leader 工具执行失败: {e}"}, ensure_ascii=False), None

        return json.dumps({"error": f"未知 Leader 工具: {tool_name}"}, ensure_ascii=False), None