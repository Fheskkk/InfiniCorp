"""执行进度跟踪与实时广播。

记录一次 Agent 执行的当前阶段、工具步骤与流式回复草稿，并通过项目广播通道
推送给前端；所有方法只做内存状态更新与广播，不接触数据库。
"""

from __future__ import annotations

import copy
import json
import re
import time
from datetime import datetime
from typing import Optional


TOOL_LABELS = {
    "capability_request": "申请能力",
    "file_read": "读取文件",
    "file_write": "写入文件",
    "file_list": "查看文件列表",
    "file_delete": "删除文件",
    "shell_exec": "执行命令",
    "product_service": "管理产品服务",
    "send_file": "发送文件",
    "task_create": "创建任务",
    "task_update": "更新任务",
    "task_list": "查看任务",
    "task_dispatch": "派发任务",
    "task_correct": "调整任务",
    "complete_project": "完成项目",
    "set_leader_state": "更新 Leader 状态",
    "talent_list": "查看人才库",
    "creator_request": "请求创造者",
    "position_create": "创建岗位",
    "position_delete": "删除岗位",
    "position_list": "查看岗位",
    "member_hire": "招聘成员",
    "member_fire": "解雇成员",
    "member_replace": "替换成员",
    "knowledge_search": "检索知识",
    "learn_skill": "学习技能",
    "remember": "记录记忆",
    "prompt_update": "更新提示词",
    "bb_read": "读取黑板",
    "bb_write": "写入黑板",
}

# 各工具用于生成简短摘要的参数优先级；未列出的工具走通用字段。
_TOOL_SUMMARY_FIELDS = {
    "file_read": ("path",),
    "file_write": ("path",),
    "file_list": ("path",),
    "file_delete": ("path",),
    "shell_exec": ("command",),
    "product_service": ("action",),
    "send_file": ("path", "note"),
    "task_create": ("title",),
    "task_update": ("task_id", "title", "status"),
    "task_dispatch": ("title", "task_id", "position_id"),
    "task_correct": ("task_id",),
    "task_list": ("status",),
    "complete_project": ("done",),
    "set_leader_state": ("state",),
    "talent_list": ("query", "ability"),
    "creator_request": ("name", "responsibility", "capabilities"),
    "position_create": ("title",),
    "position_delete": ("position_id",),
    "member_hire": ("position_id", "id_card"),
    "member_fire": ("position_id",),
    "member_replace": ("position_id", "id_card"),
    "knowledge_search": ("query",),
    "learn_skill": ("name",),
    "remember": ("content",),
    "prompt_update": ("reason",),
    "bb_read": ("block", "key"),
    "bb_write": ("block", "key"),
    "capability_request": ("capabilities", "query"),
}

_GENERIC_SUMMARY_FIELDS = (
    "path", "file_path", "command", "title", "query", "position_id",
    "capabilities", "task_id", "block", "key", "name", "state", "action",
)

_META_MARKER_RE = re.compile(r"```\s*leader-meta")

_STATUS_STAGE = {
    "queued": ("queued", "已收到，排队等待处理"),
    "running": ("thinking", "正在思考"),
    "succeeded": ("done", "已完成"),
    "failed": ("failed", "处理失败"),
    "cancelled": ("cancelled", "已取消"),
}


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def _duration_ms(started_at: Optional[str], finished_at: Optional[str] = None) -> int:
    if not started_at:
        return 0
    try:
        start = datetime.fromisoformat(started_at)
        end = datetime.fromisoformat(finished_at) if finished_at else datetime.now()
        return max(0, int(round((end - start).total_seconds() * 1000)))
    except (TypeError, ValueError):
        return 0


def tool_label(name: str) -> str:
    """工具名映射为可直接展示的中文动词短语，未知工具回退原名。"""
    return TOOL_LABELS.get(name, name)


def _format_summary_value(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple, set)):
        parts = [_format_summary_value(item) for item in value]
        return "、".join(part for part in parts if part)
    if isinstance(value, dict):
        try:
            return json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(value)
    return " ".join(str(value).split())


def tool_summary(name: str, arguments) -> str:
    """提取工具参数的简短中文摘要；不把文件正文等大段内容带出来。"""
    if not isinstance(arguments, dict):
        return ""
    fields = _TOOL_SUMMARY_FIELDS.get(name, _GENERIC_SUMMARY_FIELDS)
    parts: list[str] = []
    seen: set[str] = set()
    for field in fields:
        if field not in arguments:
            continue
        rendered = _format_summary_value(arguments.get(field)).strip()
        if not rendered or rendered in seen:
            continue
        seen.add(rendered)
        parts.append(rendered)
        if len(parts) >= 3:
            break
    if not parts:
        return ""
    return _truncate("，".join(parts), 80)


def tool_detail(arguments) -> str:
    """工具参数完整内容（截断），用于展开查看。"""
    try:
        text = json.dumps(arguments, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(arguments)
    return _truncate(text or "", 800)


def _stringify_result(result) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, bytes):
        try:
            return result.decode("utf-8", errors="replace")
        except Exception:
            return str(result)
    try:
        return json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(result)


def tool_output_summary(result) -> str:
    """工具结果摘要：优先取 JSON 里的关键字段，否则取第一行。"""
    text = _stringify_result(result)
    if not text.strip():
        return ""
    data = None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        data = None
    if isinstance(data, dict):
        for key in ("error", "message", "summary", "loaded", "output", "result", "stdout", "stderr"):
            if key not in data:
                continue
            value = data[key]
            if value in (None, "", [], {}):
                continue
            return _truncate(_format_summary_value(value), 160)
    for line in text.splitlines():
        if line.strip():
            return _truncate(line.strip(), 160)
    return ""


def tool_output_detail(result) -> str:
    """工具结果详情（截断），用于展开查看。"""
    return _truncate(_stringify_result(result), 800)


def visible_reply_draft(text: Optional[str]) -> str:
    """去掉 leader-meta 代码块（含流式输出中未闭合的标记前缀）后的可见回复草稿。"""
    raw = text or ""
    match = _META_MARKER_RE.search(raw)
    if match:
        raw = raw[: match.start()]
    # 流式输出可能停在三个反引号或 “leader-m” 这类前缀上，先隐藏掉未完成标记。
    marker = "leader-meta"
    search_from = 0
    while True:
        index = raw.find("```", search_from)
        if index < 0:
            break
        tail = raw[index + 3:].lstrip()
        if tail.startswith(marker) or marker.startswith(tail):
            raw = raw[:index]
            break
        search_from = index + 3
    return raw.rstrip()


def result_failed(result) -> bool:
    """工具结果是否失败：兼容 error、success=false 与 shell 非零退出码。"""
    if isinstance(result, str):
        try:
            data = json.loads(result)
        except (TypeError, ValueError):
            return False
    elif isinstance(result, dict):
        data = result
    else:
        return False
    if not isinstance(data, dict):
        return False
    if data.get("error"):
        return True
    if data.get("success") is False:
        return True
    exit_code = data.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
        return True
    return False


# 兼容模块内旧引用名
_result_failed = result_failed


class ExecutionProgress:
    """一个项目内所有执行的进度状态与广播入口。"""

    MAX_FINISHED_SNAPSHOTS = 100
    MAX_STEPS = 100
    DELTA_INTERVAL_SECONDS = 0.12
    DELTA_CHAR_THRESHOLD = 40

    def __init__(self, runtime):
        self.runtime = runtime
        # 每个 execution_id 一份独立快照；所有可变容器都在创建时新建。
        self._states: dict[str, dict] = {}
        self._delta_state: dict[str, tuple[float, int]] = {}
        self._finished_order: list[str] = []

    # ─── 快照构造与广播 ─────────────────────────────

    def _profile_info(self, agent_id: str) -> tuple[str, Optional[str]]:
        profiles = getattr(self.runtime, "agent_profiles", None) or {}
        profile = profiles.get(agent_id) if isinstance(profiles, dict) else None
        if profile is None:
            return agent_id, None
        if isinstance(profile, dict):
            return profile.get("name") or agent_id, profile.get("avatar")
        return getattr(profile, "name", None) or agent_id, getattr(profile, "avatar", None)

    def _build_snapshot(self, record: dict, metadata: Optional[dict]) -> dict:
        meta = metadata if isinstance(metadata, dict) else {}
        agent_id = str(record.get("agent_id") or "")
        agent_name, agent_avatar = self._profile_info(agent_id)
        trigger_type = record.get("trigger_type") or ""
        status = record.get("status") or "queued"
        stage, stage_text = _STATUS_STAGE.get(status, ("queued", "已收到，排队等待处理"))
        error = record.get("error")
        content = ""
        if status == "succeeded":
            content = record.get("output_text") or record.get("content") or ""
        return {
            "execution_id": str(record.get("execution_id") or ""),
            "agent_id": agent_id,
            "agent_name": agent_name,
            "agent_avatar": agent_avatar,
            "trigger_type": trigger_type,
            "message_id": meta.get("message_id"),
            "client_message_id": meta.get("client_message_id"),
            "task_id": meta.get("task_id"),
            "status": status,
            "stage": stage,
            "stage_text": stage_text,
            "current_tool": None,
            "steps": [],
            "draft": "",
            "content": content,
            "error": error,
            "retryable": (
                status == "failed"
                and trigger_type == "user_message"
                and "预算" not in (error or "")
            ),
            "created_at": record.get("created_at") or _now_iso(),
            "started_at": record.get("started_at"),
            "finished_at": record.get("finished_at"),
        }

    async def _broadcast_update(self, execution_id: str) -> None:
        state = self._states.get(execution_id)
        if state is None:
            return
        try:
            await self.runtime.broadcast("execution_update", copy.deepcopy(state))
        except Exception as exc:
            print(f"[执行进度] 广播执行进度失败: {exc}")

    @classmethod
    def _new_step(
        cls, state: dict, *, kind: str, label: str, name: Optional[str] = None,
        summary: str = "", detail: Optional[str] = None,
    ) -> int:
        last_id = state["steps"][-1]["id"] if state["steps"] else 0
        step = {
            "id": last_id + 1,
            "kind": kind,
            "name": name,
            "label": label,
            "status": "running",
            "started_at": _now_iso(),
            "finished_at": None,
            "duration_ms": None,
            "summary": summary,
            "detail": detail,
            "success": None,
        }
        state["steps"].append(step)
        if len(state["steps"]) > cls.MAX_STEPS:
            del state["steps"][: len(state["steps"]) - cls.MAX_STEPS]
        return step["id"]

    def _clear_draft(self, execution_id: str, state: dict) -> None:
        state["draft"] = ""
        self._delta_state.pop(execution_id, None)

    @staticmethod
    def _find_step(state: dict, step_id: Optional[int]) -> Optional[dict]:
        if step_id is None:
            return None
        for step in state["steps"]:
            if step["id"] == step_id:
                return step
        return None

    # ─── 生命周期 ─────────────────────────────

    async def register_queued(self, record: dict, metadata: Optional[dict]) -> None:
        snapshot = self._build_snapshot({**record, "status": "queued"}, metadata)
        execution_id = snapshot["execution_id"]
        if not execution_id:
            return
        if execution_id in self._finished_order:
            self._finished_order.remove(execution_id)
        self._states[execution_id] = snapshot
        self._delta_state.pop(execution_id, None)
        await self._broadcast_update(execution_id)

    def ensure_state(self, record: dict, metadata: Optional[dict] = None) -> dict:
        """按持久化记录补齐进度状态（服务重启后恢复队列时使用）。"""
        execution_id = str(record.get("execution_id") or "")
        state = self._states.get(execution_id)
        if state is None:
            state = self._build_snapshot(record, metadata or {})
            self._states[execution_id] = state
        return state

    async def start_running(self, execution_id: str) -> int:
        state = self._states.get(execution_id)
        if state is None:
            return 0
        now = _now_iso()
        state["status"] = "running"
        state["started_at"] = now
        state["stage"] = "thinking"
        state["stage_text"] = "正在思考"
        state["current_tool"] = None
        self._clear_draft(execution_id, state)
        label = "理解需求" if state.get("trigger_type") == "user_message" else "检查当前进展"
        step_id = self._new_step(state, kind="thinking", label=label)
        await self._broadcast_update(execution_id)
        return step_id

    async def begin_thinking(self, execution_id: str, label: str) -> int:
        state = self._states.get(execution_id)
        if state is None:
            return 0
        state["stage"] = "thinking"
        state["stage_text"] = "正在思考"
        state["current_tool"] = None
        self._clear_draft(execution_id, state)
        step_id = self._new_step(state, kind="thinking", label=label)
        await self._broadcast_update(execution_id)
        return step_id

    async def clear_draft(self, execution_id: str) -> None:
        """新一轮模型调用开始前清空上一轮残留的回复草稿。"""
        state = self._states.get(execution_id)
        if state is None:
            return
        had_draft = bool(state.get("draft"))
        self._clear_draft(execution_id, state)
        if had_draft:
            await self._broadcast_update(execution_id)

    async def finish_step(
        self, execution_id: str, step_id: int, status: str = "done",
        summary: Optional[str] = None, detail: Optional[str] = None,
        success: Optional[bool] = None,
    ) -> None:
        state = self._states.get(execution_id)
        if state is None:
            return
        step = self._find_step(state, step_id)
        if step is None:
            return
        now = _now_iso()
        step["status"] = status
        step["finished_at"] = now
        step["duration_ms"] = _duration_ms(step.get("started_at"), now)
        if summary is not None:
            step["summary"] = summary
        if detail is not None:
            step["detail"] = detail
        if success is not None:
            step["success"] = success
        await self._broadcast_update(execution_id)

    async def begin_tool(self, execution_id: str, name: str, arguments) -> int:
        state = self._states.get(execution_id)
        if state is None:
            return 0
        label = tool_label(name)
        summary = tool_summary(name, arguments)
        detail = tool_detail(arguments)
        state["stage"] = "tool"
        state["current_tool"] = name
        self._clear_draft(execution_id, state)
        stage_text = f"正在{label}"
        if summary:
            stage_text += f"：{_truncate(summary, 30)}"
        state["stage_text"] = stage_text
        step_id = self._new_step(
            state, kind="tool", label=label, name=name,
            summary=summary, detail=detail,
        )
        await self._broadcast_update(execution_id)
        return step_id

    async def finish_tool(
        self, execution_id: str, step_id: int, result, failed: Optional[bool] = None,
    ) -> None:
        if failed is None:
            failed = result_failed(result)
        state = self._states.get(execution_id)
        step = self._find_step(state, step_id) if state is not None else None
        existing_summary = (step or {}).get("summary") or ""
        existing_detail = (step or {}).get("detail") or ""
        output_summary = tool_output_summary(result)
        output_detail = tool_output_detail(result)
        summary = existing_summary or output_summary
        detail = existing_detail
        if output_detail:
            if existing_detail:
                detail = _truncate(f"{existing_detail}\n结果：\n{output_detail}", 1200)
            else:
                detail = output_detail
        await self.finish_step(
            execution_id, step_id,
            status="failed" if failed else "done",
            summary=summary or None,
            detail=detail or None,
            success=not failed,
        )

    async def begin_respond(self, execution_id: str, label: str = "整理回复") -> int:
        state = self._states.get(execution_id)
        if state is None:
            return 0
        state["stage"] = "responding"
        state["stage_text"] = "正在整理回复"
        state["current_tool"] = None
        self._clear_draft(execution_id, state)
        step_id = self._new_step(state, kind="respond", label=label)
        await self._broadcast_update(execution_id)
        return step_id

    async def set_stage(
        self, execution_id: str, stage: str, stage_text: str,
        current_tool: Optional[str] = None,
    ) -> None:
        state = self._states.get(execution_id)
        if state is None:
            return
        state["stage"] = stage
        state["stage_text"] = stage_text
        state["current_tool"] = current_tool
        await self._broadcast_update(execution_id)

    async def update_draft(self, execution_id: str, visible_text: str) -> None:
        state = self._states.get(execution_id)
        if state is None:
            return
        text = visible_text or ""
        state["draft"] = text
        now = time.monotonic()
        last = self._delta_state.get(execution_id)
        if (
            last is None
            or now - last[0] >= self.DELTA_INTERVAL_SECONDS
            or len(text) - last[1] >= self.DELTA_CHAR_THRESHOLD
        ):
            self._delta_state[execution_id] = (now, len(text))
            try:
                await self.runtime.broadcast(
                    "execution_delta",
                    {"execution_id": execution_id, "draft": text},
                )
            except Exception:
                pass

    async def finish_execution(
        self, execution_id: str, status: str, content: str = "",
        error: Optional[str] = None,
    ) -> None:
        state = self._states.get(execution_id)
        if state is None:
            return
        now = _now_iso()
        target_step_status = {
            "succeeded": "done", "failed": "failed", "cancelled": "cancelled",
        }.get(status, "failed")
        for step in state["steps"]:
            if step["status"] != "running":
                continue
            step["status"] = target_step_status
            step["finished_at"] = now
            step["duration_ms"] = _duration_ms(step.get("started_at"), now)
            if step.get("kind") == "tool":
                if target_step_status == "done":
                    step["success"] = True
                elif target_step_status == "failed":
                    step["success"] = False
                else:
                    step["success"] = None
        state["status"] = status
        if status == "succeeded":
            state["stage"] = "done"
            state["stage_text"] = "已完成"
        elif status == "failed":
            state["stage"] = "failed"
            state["stage_text"] = "处理失败"
        else:
            state["stage"] = "cancelled"
            state["stage_text"] = "已取消"
        state["current_tool"] = None
        state["finished_at"] = now
        state["draft"] = ""
        state["content"] = content if status == "succeeded" else ""
        state["error"] = error
        state["retryable"] = (
            status == "failed"
            and state.get("trigger_type") == "user_message"
            and "预算" not in (error or "")
        )
        self._delta_state.pop(execution_id, None)
        await self._broadcast_update(execution_id)
        self._remember_finished(execution_id)

    def _remember_finished(self, execution_id: str) -> None:
        if execution_id in self._finished_order:
            self._finished_order.remove(execution_id)
        self._finished_order.append(execution_id)
        while len(self._finished_order) > self.MAX_FINISHED_SNAPSHOTS:
            stale = self._finished_order.pop(0)
            self._states.pop(stale, None)
            self._delta_state.pop(stale, None)

    def get_snapshot(self, execution_id: str) -> Optional[dict]:
        state = self._states.get(execution_id)
        if state is None:
            return None
        return copy.deepcopy(state)

    def build_initial_snapshot(self, record: dict, metadata: Optional[dict] = None) -> dict:
        """服务重启后内存没有进度时，按持久化执行记录构造初始快照。"""
        return self._build_snapshot(record, metadata or {})