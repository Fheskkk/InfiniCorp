"""黑板程序：统一模型循环与任务调度。

每次模型执行的最小循环：
1. 黑板程序决定下一步（调度队列、认领任务、选择步骤类型）；
2. PromptAssembler 从黑板读取提示词片段、上下文和本轮输出历史，拼成结构化提示词；
3. 调用项目共享的 LLM 资源；
4. LLM 输出立即写入黑板 outputs 分区（工具结果与程序补充指令也按序落黑板）；
5. 程序根据输出与黑板状态决定：执行工具并继续下一轮 / 交付出结果 / 触发下一事件 / 收尾报错。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime
from typing import Optional

from backend.core.blackboard_tasks import BlackboardTaskService
from backend.core.execution_progress import (
    ExecutionProgress,
    result_failed,
    visible_reply_draft,
)
from backend.core.llm_resource import llm_disabled
from backend.core.model_budget import BudgetExhaustedError
from backend.core.prompt_assembler import AssembledPrompt, PromptAssembler
from backend.core.reply_format import (
    parse_company_reply,
    render_completion_report,
    validate_completion_report,
)
from backend.core.tool_broker import ExecutionToolBroker
from backend.llm.client import LLMClient


TERMINAL_EXECUTION_STATUSES = ("succeeded", "failed", "cancelled")


def _now() -> str:
    return datetime.now().isoformat(timespec="microseconds")


def _failed(result: str) -> bool:
    return result_failed(result)


def _preview(text: str, limit: int = 120) -> str:
    compact = " ".join((text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


def failure_presentation(error: Optional[str]) -> tuple[str, str, str]:
    """把失败原因转成用户看得懂的原因、处理建议和机器码。"""
    detail = (error or "未知错误").strip()[:300] or "未知错误"
    lowered = detail.lower()
    if "输出达到上限被截断" in detail or "输出被截断" in detail:
        return (
            "model_output_truncated",
            f"这次没有生成回复：{detail}。可以把需求拆小一些再发送，或切换模型后重试。",
            "模型这次思考内容太长，把输出额度用完了。可以把需求拆小一些再发送，"
            "或者切换到其他模型后重试。",
        )
    if detail == "模型本次没有返回内容":
        return (
            "model_empty",
            "这次没有生成回复：模型本次没有返回内容（可能是模型服务暂时不稳定）。"
            "可以点击重试；连续失败时请稍后再试，或切换模型。",
            "可能是模型服务暂时不稳定。可以先点击重试；连续失败时稍后再试，或切换模型。",
        )
    if "timeout" in lowered or "timed out" in lowered or "超时" in detail:
        return (
            "model_timeout",
            "这次没有生成回复：模型服务响应超时，请稍后再点击重试。",
            "模型服务响应超时，稍微等一下再点击重试。",
        )
    return (
        "execution_failed",
        f"这次处理没有完成：{detail}。可以点击重试；如果多次失败，请稍后再试或切换模型。",
        "可以点击重试；如果多次失败，请稍后再试，或切换模型。",
    )


class BlackboardProgram:
    """项目内统一的黑板调度与模型循环。"""

    ACTION_LIMIT = 10000
    MAX_TASK_RUNS = 5

    def __init__(self, runtime):
        self.runtime = runtime
        self.db = runtime.project_manager.db
        self.project_id = runtime.project_id
        self.blackboard = runtime.blackboard
        self.activity_log = runtime.activity_log
        self._running: dict[str, asyncio.Task] = {}
        self._running_kinds: dict[str, str] = {}
        self._waiters: dict[str, asyncio.Future] = {}
        self._lease_heartbeats: dict[str, asyncio.Task] = {}
        self._cancel_reasons: dict[str, str] = {}
        self._output_seq: dict[str, int] = {}
        self._pump_lock = asyncio.Lock()
        self._lease_task: Optional[asyncio.Task] = None
        self.started = True
        self.progress = ExecutionProgress(runtime)
        self.tool_broker = ExecutionToolBroker(runtime)
        self.assembler = PromptAssembler(runtime)
        self.tasks = BlackboardTaskService(runtime, self)

    # ─── 并发与调度 ─────────────────────────────────────────

    def running_count(self) -> int:
        return len(self._running)

    def running_task_count(self) -> int:
        return sum(1 for kind in self._running_kinds.values() if kind == "task")

    def running_coordinator_count(self) -> int:
        return sum(1 for kind in self._running_kinds.values() if kind == "coordinator")

    async def start(self) -> None:
        interrupted = await self.db.fetch_all(
            "SELECT * FROM work_executions WHERE project_id = ? AND status = 'running'",
            (self.project_id,),
        )
        for record in interrupted:
            await self._finish(record, "cancelled", error="容器中断，执行被取消")
        await self.tasks.schedule_ready()
        await self._pump()
        self._lease_task = asyncio.create_task(self._lease_loop())

    async def _lease_loop(self) -> None:
        while self.started:
            await asyncio.sleep(max(0.05, min(1.0, self.tasks.lease_seconds / 3)))
            try:
                await self.tasks.recover_expired()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[黑板程序] 租约恢复失败: {exc}")

    async def _lease_heartbeat(self, metadata: dict, execution_id: str) -> None:
        while self.started:
            await asyncio.sleep(max(0.05, min(30.0, self.tasks.lease_seconds / 3)))
            if not await self.tasks.renew(metadata, execution_id):
                return

    async def invoke(
        self,
        trigger_type: str,
        prompt: str = "",
        *,
        metadata: Optional[dict] = None,
        wait: bool = True,
    ) -> dict:
        """持久化事件与排队执行，再按统一并发规则启动。"""
        if not self.started:
            return {"queued": False, "content": "", "error": "项目执行调度已停止"}
        event_id = uuid.uuid4().hex
        execution_id = uuid.uuid4().hex
        kind = "task" if trigger_type == "task_ready" else "coordinator"
        meta = dict(metadata or {})
        task_id = meta.get("task_id")
        now = _now()
        payload = {
            "prompt": prompt,
            "metadata": meta,
        }
        await self.db.execute(
            "INSERT INTO runtime_events "
            "(event_id, project_id, type, payload, status, attempt_count, "
            "last_error, created_at, updated_at, processed_at) "
            "VALUES (?, ?, ?, ?, 'pending', 0, NULL, ?, ?, NULL)",
            (
                event_id, self.project_id, trigger_type,
                json.dumps(payload, ensure_ascii=False), now, now,
            ),
        )
        await self.db.execute(
            "INSERT INTO work_executions "
            "(execution_id, project_id, kind, trigger_type, trigger_event_id, task_id, "
            "status, input_text, output_text, error, created_at, started_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, '', NULL, ?, NULL, NULL)",
            (
                execution_id, self.project_id, kind, trigger_type, event_id, task_id,
                prompt, now,
            ),
        )
        await self.db.commit()
        self._output_seq[execution_id] = 0
        try:
            self.runtime.note_activity()
        except Exception:
            pass
        await self.progress.register_queued(
            {
                "execution_id": execution_id,
                "project_id": self.project_id,
                "kind": kind,
                "trigger_type": trigger_type,
                "task_id": task_id,
                "status": "queued",
                "created_at": now,
                "started_at": None,
                "finished_at": None,
            },
            meta,
        )
        if wait:
            self._waiters[execution_id] = asyncio.get_running_loop().create_future()
        await self._pump()
        if not wait:
            return {"queued": True, "execution_id": execution_id, "event_id": event_id}
        return await self._waiters[execution_id]

    async def get_execution(self, execution_id: str) -> Optional[dict]:
        return await self.db.fetch_one(
            "SELECT * FROM work_executions WHERE execution_id = ? AND project_id = ?",
            (execution_id, self.project_id),
        )

    async def active_snapshots(self) -> list[dict]:
        rows = await self.db.fetch_all(
            "SELECT * FROM work_executions WHERE project_id = ? "
            "AND status IN ('queued', 'running') ORDER BY created_at ASC",
            (self.project_id,),
        )
        snapshots: list[dict] = []
        for record in rows:
            execution_id = record["execution_id"]
            if self.progress.get_snapshot(execution_id) is None:
                payload = await self._event_payload(record["trigger_event_id"])
                metadata = payload.get("metadata") or {}
                self.progress.ensure_state(record, metadata)
            snapshot = self.progress.get_snapshot(execution_id)
            if snapshot is not None:
                snapshots.append(snapshot)
        return snapshots

    async def retry(self, execution_id: str) -> dict:
        """重试一次失败或已取消的用户消息执行，复用原输入，不重复写用户消息。"""
        record = await self.get_execution(execution_id)
        if not record:
            return {"error": "执行不存在", "status_code": 404}
        if record["trigger_type"] != "user_message":
            return {"error": "只有用户消息的执行可以重试", "status_code": 400}
        if record["status"] != "failed":
            return {"error": "只有失败的执行可以重试", "status_code": 400}
        if not self.started:
            return {"error": "项目执行调度已停止", "status_code": 400}
        project = await self.runtime.project_manager.get_project(self.project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("status") not in ("active", "completed"):
            return {"error": "项目当前不可处理消息", "status_code": 400}
        run_state = project.get("run_state")
        if run_state == "paused":
            return {"error": "项目已暂停，继续项目后才能重试", "status_code": 400}
        if run_state == "budget_exhausted":
            return {"error": "今日模型调用预算已到顶，请先提高上限", "status_code": 400}
        if run_state == "stopped":
            return {"error": "项目已停止，不能重试", "status_code": 400}
        payload = await self._event_payload(record["trigger_event_id"])
        metadata = dict(payload.get("metadata") or {})
        message_id = metadata.get("message_id")
        if message_id:
            related_rows = await self.db.fetch_all(
                "SELECT * FROM work_executions WHERE project_id = ? "
                "AND status IN ('queued', 'running', 'succeeded') "
                "ORDER BY created_at ASC",
                (self.project_id,),
            )
            for row in related_rows:
                related_payload = await self._event_payload(row["trigger_event_id"])
                if (related_payload.get("metadata") or {}).get("message_id") != message_id:
                    continue
                if row["status"] in ("queued", "running"):
                    return {
                        "success": True,
                        "execution_id": row["execution_id"],
                        "queued": row["status"] == "queued",
                        "already_active": True,
                    }
                return {
                    "error": "这条消息已经处理成功，无需重试",
                    "status_code": 400,
                }
        result = await self.invoke(
            record["trigger_type"], record["input_text"],
            metadata=metadata, wait=False,
        )
        if not result.get("queued"):
            return {
                "error": result.get("error") or "重试失败",
                "status_code": result.get("status_code", 400),
            }
        return {
            "success": True,
            "execution_id": result["execution_id"],
            "queued": True,
        }

    async def _project_allows(self, record: dict) -> bool:
        project = await self.runtime.project_manager.get_project(self.project_id)
        if not project or project.get("status") not in ("active", "completed"):
            return False
        if project.get("status") == "completed":
            return record["trigger_type"] == "user_message"
        run_state = project.get("run_state")
        if run_state not in ("working", "waiting_user"):
            return False
        if run_state == "waiting_user":
            return record["trigger_type"] == "user_message"
        return True

    async def _pump(self) -> None:
        """启动当前可运行的排队执行；协调步骤串行，任务步骤最多并行 5 个。"""
        if not self.started:
            return
        async with self._pump_lock:
            rows = await self.db.fetch_all(
                "SELECT * FROM work_executions WHERE project_id = ? AND status = 'queued' "
                "ORDER BY created_at ASC, execution_id ASC",
                (self.project_id,),
            )
            for record in rows:
                if record["execution_id"] in self._running:
                    continue
                if not self.started:
                    break
                kind = record.get("kind") or (
                    "task" if record["trigger_type"] == "task_ready" else "coordinator"
                )
                if kind == "coordinator":
                    if self.running_coordinator_count() >= 1:
                        continue
                elif self.running_task_count() >= self.MAX_TASK_RUNS:
                    continue
                if not await self._project_allows(record):
                    continue
                task = asyncio.create_task(self._run_wrapper(record))
                self._running[record["execution_id"]] = task
                self._running_kinds[record["execution_id"]] = kind

    async def _event_payload(self, event_id: str) -> dict:
        row = await self.db.fetch_one(
            "SELECT payload FROM runtime_events WHERE event_id = ? AND project_id = ?",
            (event_id, self.project_id),
        )
        try:
            return json.loads(row["payload"]) if row else {}
        except (TypeError, ValueError):
            return {}

    async def cancel_execution(self, execution_id: str, error: str) -> None:
        """取消一次排队或运行中的执行（租约过期等程序决定）。"""
        task = self._running.get(execution_id)
        if task is not None:
            self._cancel_reasons[execution_id] = error
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return
        record = await self.get_execution(execution_id)
        if record is not None and record["status"] in ("queued", "running"):
            await self._finish(record, "cancelled", error=error)

    async def _run_wrapper(self, record: dict) -> None:
        execution_id = record["execution_id"]
        result = {"execution_id": execution_id, "content": "", "error": None}
        try:
            result = await self._run(record)
        except asyncio.CancelledError:
            reason = self._cancel_reasons.pop(execution_id, "项目停止，执行被取消")
            await self._finish(record, "cancelled", error=reason)
            result = {"execution_id": execution_id, "content": "", "error": reason}
        except Exception as exc:
            payload = await self._event_payload(record["trigger_event_id"])
            metadata = payload.get("metadata") or {}
            if metadata.get("task_id"):
                await self.tasks.fail(
                    metadata, execution_id, str(exc), source="program",
                )
            await self._finish(record, "failed", error=str(exc))
            result = {"execution_id": execution_id, "content": "", "error": str(exc)}
        finally:
            self._running.pop(execution_id, None)
            self._running_kinds.pop(execution_id, None)
            self._output_seq.pop(execution_id, None)
            self._cancel_reasons.pop(execution_id, None)
            try:
                self.runtime.note_activity()
            except Exception:
                pass
            heartbeat = self._lease_heartbeats.pop(execution_id, None)
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            self.tool_broker.finish_execution(execution_id)
            waiter = self._waiters.pop(execution_id, None)
            if waiter is not None and not waiter.done():
                waiter.set_result(result)
            await self.tasks.schedule_ready()
            await self._pump()

    async def _set_running(self, record: dict) -> None:
        now = _now()
        await self.db.execute(
            "UPDATE work_executions SET status = 'running', started_at = ? "
            "WHERE execution_id = ? AND status = 'queued'",
            (now, record["execution_id"]),
        )
        await self.db.execute(
            "UPDATE runtime_events SET status = 'running', attempt_count = attempt_count + 1, "
            "updated_at = ? WHERE event_id = ?",
            (now, record["trigger_event_id"]),
        )
        await self.db.commit()
        try:
            self.runtime.note_activity()
        except Exception:
            pass
        payload = await self._event_payload(record["trigger_event_id"])
        metadata = payload.get("metadata") or {}
        if metadata.get("task_id"):
            await self.tasks.mark_running(metadata, record["execution_id"])

    # ─── 最小循环：模型输出落黑板 → 程序判断下一步 ──────────

    @staticmethod
    def decide_next(response, *, empty_retried: bool = False) -> str:
        """程序根据模型输出决定下一步动作。"""
        if isinstance(response, dict) and response.get("tool_calls"):
            return "tool_calls"
        candidate = (
            response.get("content", "") if isinstance(response, dict)
            else str(response or "")
        )
        if not (candidate or "").strip():
            return "fail" if empty_retried else "retry_empty"
        return "answer"

    @staticmethod
    def _response_text(response) -> str:
        if isinstance(response, dict):
            return response.get("content") or ""
        return str(response or "")

    @staticmethod
    def _parse_tool_arguments(call: dict) -> dict:
        raw = call.get("function", {}).get("arguments", {})
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw or "{}")
            except (json.JSONDecodeError, TypeError):
                parsed = LLMClient._parse_tool_arguments(raw)
            return parsed if isinstance(parsed, dict) else {}
        return raw if isinstance(raw, dict) else {}

    async def _call_model(
        self, assembled: AssembledPrompt, execution_id: str,
    ):
        await self.progress.clear_draft(execution_id)
        stream_text = ""

        async def on_delta(delta: str):
            nonlocal stream_text
            if not delta:
                return
            stream_text += delta
            await self.progress.update_draft(
                execution_id, visible_reply_draft(stream_text),
            )

        return await self.runtime.llm_resource.call_with_tools(
            assembled.messages, assembled.tool_schemas, on_text_delta=on_delta,
        )

    def _next_output_key(self, execution_id: str) -> str:
        self._output_seq[execution_id] = self._output_seq.get(execution_id, 0) + 1
        return f"output:{execution_id}:{self._output_seq[execution_id]:04d}"

    async def _write_llm_output(
        self,
        execution_id: str,
        step_index: int,
        record: dict,
        assembled: AssembledPrompt,
        response,
    ) -> None:
        """LLM 输出立即落到黑板 outputs 分区，下一步由程序判断。"""
        if isinstance(response, dict) and response.get("tool_calls"):
            calls = response["tool_calls"]
            tool_calls = [
                {
                    "id": call.get("id") or "",
                    "name": call.get("function", {}).get("name") or "",
                    "arguments": self._parse_tool_arguments(call),
                    "raw_arguments": call.get("function", {}).get(
                        "_raw_arguments",
                        json.dumps(
                            call.get("function", {}).get("arguments", {}),
                            ensure_ascii=False,
                        ),
                    ),
                }
                for call in calls
            ]
            content = response.get("content") or ""
            summary = "模型输出：调用工具 " + "、".join(
                item["name"] for item in tool_calls
            )
        else:
            content = self._response_text(response)
            tool_calls = []
            summary = "模型输出：" + _preview(content or "（空）")
        detail = {
            "kind": "llm",
            "execution_id": execution_id,
            "step_index": step_index,
            "trigger_type": record["trigger_type"],
            "content": content,
            "tool_calls": tool_calls,
            "prompt_entry_ids": assembled.prompt_entry_ids,
            "prompt_keys": assembled.prompt_keys,
            "model": getattr(self.runtime.llm_resource, "model", None),
            "created_at": _now(),
        }
        await self.blackboard.write(
            "outputs",
            self._next_output_key(execution_id),
            summary,
            detail=json.dumps(detail, ensure_ascii=False),
            source="model",
        )

    async def _write_tool_output(
        self,
        execution_id: str,
        step_index: int,
        call_id: str,
        name: str,
        arguments: dict,
        result: str,
    ) -> None:
        failed = _failed(result)
        detail = {
            "kind": "tool",
            "execution_id": execution_id,
            "step_index": step_index,
            "tool_call_id": call_id,
            "tool": name,
            "arguments": arguments,
            "result": (result or "")[:20000],
            "failed": failed,
            "created_at": _now(),
        }
        await self.blackboard.write(
            "outputs",
            self._next_output_key(execution_id),
            f"工具 {name} {'失败' if failed else '结果'}",
            detail=json.dumps(detail, ensure_ascii=False),
            source="program",
        )

    async def _write_program_output(
        self, execution_id: str, step_index: int, content: str,
    ) -> None:
        detail = {
            "kind": "program",
            "execution_id": execution_id,
            "step_index": step_index,
            "content": content,
            "created_at": _now(),
        }
        await self.blackboard.write(
            "outputs",
            self._next_output_key(execution_id),
            f"程序指令：{_preview(content)}",
            detail=json.dumps(detail, ensure_ascii=False),
            source="program",
        )

    # ─── 执行主体 ───────────────────────────────────────────

    async def _run(self, record: dict) -> dict:
        await self._set_running(record)
        execution_id = record["execution_id"]
        kind = record.get("kind") or (
            "task" if record["trigger_type"] == "task_ready" else "coordinator"
        )
        payload = await self._event_payload(record["trigger_event_id"])
        metadata = dict(payload.get("metadata") or {})
        self.progress.ensure_state(record, metadata)
        current_step_id = await self.progress.start_running(execution_id)
        await self.activity_log.append(
            self.project_id, "context_read", action="读取黑板上下文", result="success",
            actor="program",
            detail={
                "execution_id": execution_id,
                "trigger": record["trigger_type"],
                "kind": kind,
                "blackboard_count": await self.runtime._blackboard_entry_count(),
            },
        )
        if kind == "coordinator":
            await self.activity_log.append(
                self.project_id, "program_decision", action="协调步骤执行",
                result="info", actor="program",
                detail={"execution_id": execution_id, "trigger": record["trigger_type"]},
            )
        task: Optional[dict] = None
        if kind == "task":
            task = await self.tasks.get(metadata.get("task_id", ""))
            if task is None:
                raise RuntimeError("context_unavailable: 当前任务不存在")
            metadata.setdefault("task_type", task.get("task_type", "general"))
            metadata.setdefault("task_title", task.get("title", ""))
            await self.progress.update_title(execution_id, task.get("title", ""))
        if kind == "coordinator" and record["trigger_type"] == "user_message":
            project = await self.runtime.project_manager.get_project(self.project_id)
            if project and project.get("status") == "completed":
                await self.runtime.project_manager.update_project_status(
                    self.project_id, "active",
                )
                await self.runtime.set_run_state("working")
                await self.activity_log.append(
                    self.project_id, "program_decision", action="恢复已完成项目",
                    result="success", actor="program",
                    detail={
                        "execution_id": execution_id,
                        "action": "resume_completed_project",
                    },
                )
        extra_tools = await self.assembler.fragment_tools(kind, task)
        await self.tool_broker.start_execution(
            execution_id, kind, metadata, extra_tools=extra_tools,
        )
        if task is not None:
            self._lease_heartbeats[execution_id] = asyncio.create_task(
                self._lease_heartbeat(metadata, execution_id)
            )
        content = ""
        error: Optional[str] = None
        budget_error = False
        empty_retried = False
        completion = False
        sent_file = False
        if not llm_disabled() and self.runtime.llm_resource is not None:
            self.runtime.llm_resource.reset_client()
        try:
            if llm_disabled():
                content = (
                    f"理解：{record['input_text']}\n"
                    "下一步：无\n已安排：无\n需要你决定：无"
                )
            else:
                for action_index in range(1, self.ACTION_LIMIT + 1):
                    if not self.runtime.started or not self.started:
                        raise asyncio.CancelledError
                    schemas = self.tool_broker.schemas(execution_id)
                    assembled = await self.assembler.assemble(
                        execution_id=execution_id,
                        kind=kind,
                        trigger=record["trigger_type"],
                        input_text=record["input_text"],
                        metadata=metadata,
                        task=task,
                        tool_schemas=schemas,
                    )
                    response = await self._call_model(assembled, execution_id)
                    decision = self.decide_next(response, empty_retried=empty_retried)
                    # 1) LLM 输出先落到黑板
                    await self._write_llm_output(
                        execution_id, action_index, record, assembled, response,
                    )
                    # 2) 程序按决定执行下一步
                    if decision == "tool_calls":
                        await self.progress.finish_step(
                            execution_id, current_step_id, status="done",
                        )
                        calls = response["tool_calls"]
                        for call in calls:
                            name = call.get("function", {}).get("name") or ""
                            arguments = self._parse_tool_arguments(call)
                            call_id = call.get("id") or f"call_{action_index}"
                            tool_step_id = await self.progress.begin_tool(
                                execution_id, name, arguments,
                            )
                            result, effect = await self._execute_action(
                                kind, name, arguments, execution_id, metadata,
                            )
                            await self.progress.finish_tool(
                                execution_id, tool_step_id, result,
                            )
                            await self._write_tool_output(
                                execution_id, action_index, call_id, name,
                                arguments, result,
                            )
                            await self.activity_log.append(
                                self.project_id, "tool_call", action=name,
                                result="failed" if _failed(result) else "success",
                                actor="model",
                                detail={
                                    "execution_id": execution_id,
                                    "action_index": action_index,
                                    "tool": name,
                                    "arguments": arguments,
                                    "output": result[:2000],
                                },
                            )
                            if name == "send_file" and not _failed(result):
                                sent_file = True
                            if effect == "completed":
                                content = render_completion_report(arguments)
                                completion = True
                                break
                        if completion:
                            respond_step_id = await self.progress.begin_respond(execution_id)
                            await self.progress.finish_step(
                                execution_id, respond_step_id, status="done",
                                summary=_preview(visible_reply_draft(content)),
                            )
                            break
                        if action_index < self.ACTION_LIMIT:
                            current_step_id = await self.progress.begin_thinking(
                                execution_id, "分析执行结果",
                            )
                    elif decision == "retry_empty":
                        await self.progress.finish_step(
                            execution_id, current_step_id,
                            status="done", summary="模型返回为空",
                        )
                        empty_retried = True
                        await self._write_program_output(
                            execution_id, action_index,
                            "请给出本次执行的明确结果，不要返回空内容。",
                        )
                        current_step_id = await self.progress.begin_thinking(
                            execution_id, "重新生成回复",
                        )
                    elif decision == "fail":
                        await self.progress.finish_step(
                            execution_id, current_step_id,
                            status="failed", summary="模型返回为空",
                        )
                        raise RuntimeError("模型本次没有返回内容")
                    else:
                        await self.progress.finish_step(
                            execution_id, current_step_id, status="done",
                        )
                        respond_step_id = await self.progress.begin_respond(execution_id)
                        content = self._response_text(response)
                        await self.progress.finish_step(
                            execution_id, respond_step_id, status="done",
                            summary=_preview(visible_reply_draft(content)),
                        )
                        break
                else:
                    await self.activity_log.append(
                        self.project_id, "round_limit", action="轮次动作上限",
                        result="info", actor="program",
                        detail={
                            "execution_id": execution_id,
                            "round_id": execution_id,
                            "action_limit": self.ACTION_LIMIT,
                            "trigger": record["trigger_type"],
                        },
                    )
                    raise RuntimeError("本次执行动作已达上限")
        except BudgetExhaustedError:
            budget_error = True
            error = "今日模型调用预算已到顶"
            await self.runtime._handle_budget_exhausted(execution_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = str(exc)

        if error is None and kind == "coordinator":
            if completion:
                visible = content
                reply_meta = {
                    "understanding": "用户明确要求结束项目",
                    "next_steps": [],
                    "assignments": [],
                    "decisions_needed": [],
                }
            else:
                visible, meta = parse_company_reply(content)
                reply_meta = dict(meta)
            content = visible
            if metadata.get("message_id"):
                reply_meta["message_id"] = metadata["message_id"]
                reply_meta["execution_id"] = execution_id
            if metadata.get("client_message_id"):
                reply_meta["client_message_id"] = metadata["client_message_id"]
            trigger_type = record["trigger_type"]
            internal_trigger = trigger_type in (
                "heartbeat", "task_delivered", "task_failed", "recovery",
            )
            if trigger_type not in ("heartbeat", "recovery"):
                await self.activity_log.append(
                    self.project_id, "program_report", action="公司回复",
                    result="success", actor="program",
                    detail={
                        "execution_id": execution_id,
                        "trigger": trigger_type,
                        "content": visible,
                        "meta": reply_meta,
                    },
                )
            if trigger_type in ("heartbeat", "recovery"):
                await self.activity_log.append(
                    self.project_id, "program_decision",
                    action="内部巡检" if trigger_type == "heartbeat" else "重建恢复",
                    result="info", actor="program",
                    detail={
                        "execution_id": execution_id,
                        "content": visible,
                        "meta": reply_meta,
                    },
                )
            elif internal_trigger and sent_file:
                await self.activity_log.append(
                    self.project_id, "program_decision",
                    action="任务跟进", result="info", actor="program",
                    detail={
                        "execution_id": execution_id,
                        "content": visible,
                        "meta": reply_meta,
                    },
                )
            else:
                await self.runtime.emit_company_message(visible, meta=reply_meta)
        if kind == "task" and task is not None:
            is_product_slice = task.get("task_type") == "product_slice"
            if is_product_slice and error is None:
                product = self.runtime.product.info()
                if product["status"] != "running":
                    error = "首个产品尚未通过运行与访问检查，不能只凭计划或文本标记交付"
            if is_product_slice and error is not None:
                await self.runtime.emit_system_message(
                    f"首个产品尚未交付：{error}\n已保留当前产物与失败记录，请根据阻塞继续处理。"
                )
            if error is None:
                await self.tasks.deliver(
                    metadata, execution_id, content, source="model",
                )
                if is_product_slice:
                    product = self.runtime.product.info()
                    await self.runtime.emit_company_message(
                        f"产品已可访问（版本 {product['version']}），"
                        f"请在项目工作区顶部打开。\n本次已实现：{content}"
                    )
            else:
                await self.tasks.fail(
                    metadata, execution_id, error, source="model",
                )
        if (
            error is None
            and not llm_disabled()
            and await self.runtime.budget.is_at_limit()
        ):
            await self.runtime._handle_budget_exhausted(execution_id)
        await self._finish(
            record, "failed" if error else "succeeded", content, error,
            notify_failure=not budget_error,
        )
        return {"execution_id": execution_id, "content": content, "error": error}

    # ─── 工具分发 ───────────────────────────────────────────

    async def _execute_action(
        self, kind: str, name: str, arguments: dict,
        execution_id: str, metadata: dict,
    ) -> tuple[str, Optional[str]]:
        if isinstance(arguments, dict) and "_parse_error" in arguments:
            return json.dumps({
                "error": "工具参数解析失败，未执行工具",
                "raw_arguments": arguments.get("_parse_error"),
            }, ensure_ascii=False), None
        denied = self.tool_broker.call_error(execution_id, name)
        if denied:
            return json.dumps({"error": denied}, ensure_ascii=False), None
        if name == "capability_request":
            result = self.tool_broker.request(
                execution_id,
                arguments.get("capabilities") or [],
                arguments.get("query") or "",
            )
            return json.dumps(result, ensure_ascii=False), None
        if kind == "coordinator" and name in (
            "task_list", "task_retry", "send_file", "set_run_state", "complete_project",
        ):
            return await self._coordinator_tool(name, arguments)
        registry = self.runtime.tool_registry
        if registry is None:
            return json.dumps({"error": "工具未就绪"}, ensure_ascii=False), None
        try:
            if hasattr(registry, "sandbox"):
                result = await registry.execute(
                    name, arguments, source="model", execution_id=execution_id,
                )
            else:
                result = await registry.execute(
                    name, arguments, self.runtime._local_sandbox_path,
                    source="model", execution_id=execution_id,
                )
        except Exception as exc:
            result = json.dumps({"error": f"工具执行失败: {exc}"}, ensure_ascii=False)
        return result, None

    async def _coordinator_tool(
        self, name: str, arguments: dict,
    ) -> tuple[str, Optional[str]]:
        try:
            if name == "task_list":
                tasks = await self.tasks.list()
                status = arguments.get("status")
                if status:
                    tasks = [task for task in tasks if task["status"] == status]
                return json.dumps({"tasks": tasks}, ensure_ascii=False), None
            if name == "task_retry":
                task_id = arguments.get("task_id", "")
                result = await self.tasks.retry(task_id, source="model")
                if not result.get("success"):
                    return json.dumps({"error": result.get("error")}, ensure_ascii=False), None
                return json.dumps(result, ensure_ascii=False), None
            if name == "send_file":
                result = await self.runtime.send_file_to_user(
                    arguments.get("path", "") or "",
                    arguments.get("note", "") or "",
                )
                if not result.get("success"):
                    return json.dumps(
                        {"error": result.get("error")}, ensure_ascii=False
                    ), None
                return json.dumps(result, ensure_ascii=False), None
            if name == "set_run_state":
                state = arguments.get("state", "")
                if state not in ("working", "waiting_user"):
                    return json.dumps(
                        {"error": f"不支持的状态: {state}"}, ensure_ascii=False
                    ), None
                await self.runtime.set_run_state(state)
                await self.activity_log.append(
                    self.project_id, "program_decision", action="切换运行状态",
                    result="success", actor="program",
                    detail={
                        "action": "set_run_state",
                        "state": state,
                        "reason": arguments.get("reason", "") or "",
                    },
                )
                return json.dumps({"success": True, "state": state}, ensure_ascii=False), None
            if name == "complete_project":
                profile = None
                try:
                    profile = await self.runtime.get_company_profile()
                except Exception:
                    profile = None
                if (
                    isinstance(profile, dict)
                    and profile.get("template") not in (None, "", "custom")
                ):
                    return json.dumps({
                        "error": (
                            "公司完成一项工作后应保持运行、等待下一项工作，不能结束项目；"
                            "只有用户明确要求关闭公司或结束项目时才调用 complete_project。"
                        )
                    }, ensure_ascii=False), None
                validation = validate_completion_report(arguments)
                if validation:
                    return json.dumps({"error": validation}, ensure_ascii=False), None
                await self._complete_project(arguments)
                return json.dumps({"success": True}, ensure_ascii=False), "completed"
        except Exception as exc:
            return json.dumps(
                {"error": f"工具执行失败: {exc}"}, ensure_ascii=False
            ), None
        return json.dumps({"error": f"未知工具: {name}"}, ensure_ascii=False), None

    async def _complete_project(self, report: dict) -> None:
        await self.runtime.project_manager.update_project_status(
            self.project_id, "completed",
        )
        await self.runtime.set_run_state("completed")
        content = render_completion_report(report)
        await self.activity_log.append(
            self.project_id, "project_completed", action="项目完成",
            result="success", actor="program",
            detail={**report, "message": content},
        )

    # ─── 收尾与状态 ─────────────────────────────────────────

    async def _finish(
        self, record: dict, status: str, output: str = "", error: Optional[str] = None,
        *, notify_failure: bool = True,
    ) -> None:
        execution_id = record["execution_id"]
        current = await self.get_execution(execution_id)
        if current and current["status"] in TERMINAL_EXECUTION_STATUSES:
            await self._finish_progress_if_pending(current)
            return
        now = _now()
        payload = await self._event_payload(record["trigger_event_id"])
        metadata = payload.get("metadata") or {}
        cursor = await self.db.execute(
            "UPDATE work_executions SET status = ?, output_text = ?, error = ?, "
            "finished_at = ? WHERE execution_id = ? AND status IN ('queued', 'running')",
            (status, output or "", error, now, execution_id),
        )
        if getattr(cursor, "rowcount", 0) == 0:
            current = await self.get_execution(execution_id)
            if current is not None:
                await self._finish_progress_if_pending(current)
            return
        await self.db.execute(
            "UPDATE runtime_events SET status = ?, last_error = ?, updated_at = ?, "
            "processed_at = ? WHERE event_id = ?",
            ("failed" if status == "failed" else "done", error, now, now,
             record["trigger_event_id"]),
        )
        await self.db.commit()
        detail = {
            "execution_id": execution_id,
            "kind": record.get("kind") or "coordinator",
            "task_id": record.get("task_id"),
            "trigger_type": record["trigger_type"],
            "status": status,
            "error": error,
            "output": output,
        }
        try:
            await self.blackboard.write(
                "facts", f"execution:{execution_id}",
                f"执行 {status}：{record['trigger_type']}",
                detail=json.dumps(detail, ensure_ascii=False), source="system",
                visibility="platform",
            )
        except Exception as exc:
            print(f"[黑板程序] 写入执行事实失败: {exc}")
        if status == "failed" and notify_failure and record["trigger_type"] == "user_message":
            error_code, failure_text, failure_hint = failure_presentation(error)
            failure_meta = {
                "kind": "execution_failure",
                "execution_id": execution_id,
                "error": error or "未知错误",
                "error_code": error_code,
                "hint": failure_hint,
                "retryable": True,
                "message_id": metadata.get("message_id"),
                "client_message_id": metadata.get("client_message_id"),
            }
            try:
                await self.runtime.emit_system_message(
                    failure_text, meta=failure_meta,
                    chat_type=metadata.get("chat_type", "group"),
                )
            except Exception as exc:
                print(f"[黑板程序] 发送失败提示失败: {exc}")
        await self.progress.finish_execution(
            execution_id, status, output if status == "succeeded" else "", error,
        )
        if status == "cancelled" and metadata.get("task_id"):
            await self.tasks.cancel(
                metadata, execution_id, error or "执行取消",
            )

    async def _finish_progress_if_pending(self, current: dict) -> None:
        execution_id = current["execution_id"]
        snapshot = self.progress.get_snapshot(execution_id)
        if snapshot is None or snapshot.get("status") in TERMINAL_EXECUTION_STATUSES:
            return
        status = current["status"]
        await self.progress.finish_execution(
            execution_id, status,
            (current.get("output_text") or "") if status == "succeeded" else "",
            current.get("error"),
        )

    async def stop(self) -> None:
        self.started = False
        if self._lease_task is not None:
            task, self._lease_task = self._lease_task, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        while self._running:
            tasks = list(self._running.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for waiter in self._waiters.values():
            if not waiter.done():
                waiter.set_result({"content": "", "error": "项目停止"})
        self._waiters.clear()
        self._output_seq.clear()