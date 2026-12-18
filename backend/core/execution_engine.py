"""事件驱动的统一 Agent 临时执行。

每次执行重新加载 Agent 档案并组装独立上下文。执行对象只存在于一次调用期间，
持久身份、对话、黑板和成长记录都留在项目存储中。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime
from typing import Optional

from backend.core.leader_budget import BudgetExhaustedError
from backend.core.leader_runtime import (
    LEADER_ROUND_ACTION_LIMIT,
    LeaderRuntime,
    llm_disabled,
    parse_leader_reply,
    render_completion_report,
)
from backend.core.tool_broker import ExecutionToolBroker


TERMINAL_EXECUTION_STATUSES = ("succeeded", "failed", "cancelled")


def _now() -> str:
    return datetime.now().isoformat(timespec="microseconds")


def _failed(result: str) -> bool:
    try:
        data = json.loads(result)
    except (TypeError, ValueError):
        return False
    return isinstance(data, dict) and bool(data.get("error"))


class AgentExecutionEngine:
    """一个项目内的执行队列；不为 Leader 建立第二套执行语义。"""

    def __init__(self, runtime):
        self.runtime = runtime
        self.db = runtime.project_manager.db
        self.project_id = runtime.project_id
        self._running: dict[str, asyncio.Task] = {}
        self._running_agent_ids: dict[str, str] = {}
        self._waiters: dict[str, asyncio.Future] = {}
        self._growth: dict[str, str] = {}
        self._lease_heartbeats: dict[str, asyncio.Task] = {}
        self._pump_lock = asyncio.Lock()
        self._lease_task: Optional[asyncio.Task] = None
        self.started = True
        self.tool_broker = ExecutionToolBroker(runtime)
        from backend.core.blackboard_tasks import BlackboardTaskService

        self.blackboard_tasks = BlackboardTaskService(runtime, self)

    def running_count(self, agent_id: Optional[str] = None) -> int:
        if agent_id is None:
            return len(self._running)
        return sum(
            1 for current in self._running_agent_ids.values() if current == agent_id
        )

    async def start(self) -> None:
        interrupted = await self.db.fetch_all(
            "SELECT * FROM agent_executions WHERE project_id = ? AND status = 'running'",
            (self.project_id,),
        )
        for record in interrupted:
            await self._finish(record, "cancelled", error="容器中断，执行被取消")
        await self.blackboard_tasks.schedule_ready()
        await self._pump()
        self._lease_task = asyncio.create_task(self._lease_loop())

    async def _lease_loop(self) -> None:
        while self.started:
            await asyncio.sleep(max(0.05, min(1.0, self.blackboard_tasks.lease_seconds / 3)))
            try:
                await self.blackboard_tasks.recover_expired()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[执行引擎] 租约恢复失败: {exc}")

    async def _lease_heartbeat(self, metadata: dict, execution_id: str, agent_id: str) -> None:
        while self.started:
            await asyncio.sleep(max(0.05, min(30.0, self.blackboard_tasks.lease_seconds / 3)))
            if not await self.blackboard_tasks.renew(metadata, execution_id, agent_id):
                return

    async def invoke(
        self,
        trigger_type: str,
        prompt: str,
        agent_id: str,
        *,
        metadata: Optional[dict] = None,
        wait: bool = True,
    ) -> dict:
        """持久化事件与 queued 执行，再按统一并发规则启动。"""
        if not self.started:
            return {"queued": False, "content": "", "error": "项目执行调度已停止"}
        if not agent_id or agent_id not in self.runtime.agent_profiles:
            return {"queued": False, "content": "", "error": "执行者不在本项目"}
        event_id = uuid.uuid4().hex
        execution_id = uuid.uuid4().hex
        self._growth[execution_id] = "unchanged"
        now = _now()
        payload = {
            "prompt": prompt,
            "agent_id": agent_id,
            "metadata": metadata or {},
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
            "INSERT INTO agent_executions "
            "(execution_id, project_id, agent_id, trigger_event_id, trigger_type, "
            "status, input_text, output_text, error, growth_status, created_at, "
            "started_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, 'queued', ?, '', NULL, NULL, ?, NULL, NULL)",
            (execution_id, self.project_id, agent_id, event_id, trigger_type, prompt, now),
        )
        await self.db.commit()
        if wait:
            self._waiters[execution_id] = asyncio.get_running_loop().create_future()
        await self._pump()
        if not wait:
            return {"queued": True, "execution_id": execution_id, "event_id": event_id}
        return await self._waiters[execution_id]

    async def get_execution(self, execution_id: str) -> Optional[dict]:
        return await self.db.fetch_one(
            "SELECT * FROM agent_executions WHERE execution_id = ? AND project_id = ?",
            (execution_id, self.project_id),
        )

    async def _project_allows(self, record: dict) -> bool:
        project = await self.runtime.project_manager.get_project(self.project_id)
        if not project or project.get("status") not in ("active", "completed"):
            return False
        if project.get("status") == "completed":
            return record["trigger_type"] == "user_message"
        return project.get("leader_status") in ("working", "waiting_user") and (
            project.get("leader_status") == "working"
            or record["trigger_type"] == "user_message"
        )

    async def _pump(self) -> None:
        """启动当前可运行的 queued 执行；暂停与预算状态只保留队列。"""
        if not self.started:
            return
        async with self._pump_lock:
            rows = await self.db.fetch_all(
                "SELECT * FROM agent_executions WHERE project_id = ? AND status = 'queued' "
                "ORDER BY created_at ASC, execution_id ASC",
                (self.project_id,),
            )
            for record in rows:
                if record["execution_id"] in self._running:
                    continue
                if not self.started:
                    break
                if self.running_count(record["agent_id"]) >= 5:
                    continue
                if not await self._project_allows(record):
                    continue
                task = asyncio.create_task(self._run_wrapper(record))
                self._running[record["execution_id"]] = task
                self._running_agent_ids[record["execution_id"]] = record["agent_id"]

    async def _event_payload(self, event_id: str) -> dict:
        row = await self.db.fetch_one(
            "SELECT payload FROM runtime_events WHERE event_id = ? AND project_id = ?",
            (event_id, self.project_id),
        )
        try:
            return json.loads(row["payload"]) if row else {}
        except (TypeError, ValueError):
            return {}

    async def _run_wrapper(self, record: dict) -> None:
        execution_id = record["execution_id"]
        result = {"execution_id": execution_id, "content": "", "error": None}
        try:
            result = await self._run(record)
        except asyncio.CancelledError:
            await self._finish(record, "cancelled", error="项目停止，执行被取消")
            result = {"execution_id": execution_id, "content": "", "error": "执行被取消"}
        except Exception as exc:
            payload = await self._event_payload(record["trigger_event_id"])
            metadata = payload.get("metadata") or {}
            if metadata.get("task_id"):
                await self.blackboard_tasks.fail(
                    metadata, execution_id, str(exc), record["agent_id"],
                )
            await self._finish(record, "failed", error=str(exc))
            result = {"execution_id": execution_id, "content": "", "error": str(exc)}
        finally:
            self._running.pop(execution_id, None)
            self._running_agent_ids.pop(execution_id, None)
            heartbeat = self._lease_heartbeats.pop(execution_id, None)
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            self.tool_broker.finish_execution(execution_id)
            waiter = self._waiters.pop(execution_id, None)
            if waiter is not None and not waiter.done():
                waiter.set_result(result)
            await self.blackboard_tasks.schedule_ready()
            await self._pump()

    async def _set_running(self, record: dict) -> None:
        now = _now()
        await self.db.execute(
            "UPDATE agent_executions SET status = 'running', started_at = ? "
            "WHERE execution_id = ? AND status = 'queued'",
            (now, record["execution_id"]),
        )
        await self.db.execute(
            "UPDATE runtime_events SET status = 'running', attempt_count = attempt_count + 1, "
            "updated_at = ? WHERE event_id = ?",
            (now, record["trigger_event_id"]),
        )
        await self.db.commit()
        payload = await self._event_payload(record["trigger_event_id"])
        metadata = payload.get("metadata") or {}
        if metadata.get("task_id"):
            await self.blackboard_tasks.mark_running(metadata, record["execution_id"])

    async def _position_for_execution(self, agent_id: str, metadata: dict) -> dict:
        position_id = metadata.get("position_id")
        if position_id:
            position = await self.blackboard_tasks.get_position(position_id)
        else:
            position = await self.db.fetch_one(
                "SELECT * FROM project_positions WHERE project_id = ? AND assigned_agent_card = ? "
                "ORDER BY is_leader DESC LIMIT 1",
                (self.project_id, agent_id),
            )
        if position is None:
            raise RuntimeError("context_unavailable: 当前执行缺少有效岗位职责")
        return position

    def _project_environment(self) -> str:
        product = self.runtime.product.info() if self.runtime.product else None
        public_product = None
        if product is not None:
            public_product = {
                key: product.get(key)
                for key in ("url", "status", "version", "health_path", "error")
            }
        return json.dumps({
            "项目工作区": "当前项目工作区根目录（文件工具使用相对路径）",
            "产品运行环境": public_product,
            "产品入口": (
                "产品上线后由平台在项目工作区顶部直接展示可打开地址；"
                "产品访问地址由平台负责，不要自行拼接或猜测容器外地址，"
                "也不要在给用户的回复中写容器、端口、控制面或内部服务状态。"
            ),
            "可用范围": "仅限当前项目提供的文件、运行时与产品资源",
        }, ensure_ascii=False)

    @staticmethod
    def _skill_text(skills: list) -> str:
        blocks = []
        for skill in skills:
            blocks.append(
                f"### {skill.name}\n{skill.description or ''}\n{skill.content or ''}".strip()
            )
        return "\n\n".join(blocks)

    async def _conversation_state(self, project: dict) -> dict:
        rows = await self.runtime.blackboard.read(block="facts", key="project:conversation")
        if rows:
            detail = await self.runtime.blackboard.read_detail(rows[0]["id"])
            try:
                return json.loads(detail.get("detail") or "{}")
            except (TypeError, ValueError):
                pass
        return {
            "original_goal": (project or {}).get("description", ""),
            "current_need": (project or {}).get("description", ""),
            "unresolved_feedback": "",
        }

    async def _project_resource_context(self) -> str:
        """智能体只读视图：只展示资源键与备注，不把值放进模型上下文。"""
        from backend.core.project_resources import readonly_summary

        rows = await readonly_summary(
            self.runtime.project_manager.db, self.project_id
        )
        if not rows:
            return ""
        lines = [
            "【项目资源】",
            "以下资源由用户配置，值已注入容器环境变量，可在命令中使用 $KEY "
            "或在代码中读取 os.environ[\"KEY\"]；你只能只读查看，不能修改：",
        ]
        for row in rows:
            note = row.get("note") or "（无备注）"
            lines.append(f"- {row['key']}：{note}")
        return "\n".join(lines)

    @staticmethod
    def _history_content(message) -> str:
        content = message.content or ""
        attachments = getattr(message, "attachments", None) or []
        if attachments:
            lines = ["附件："]
            for item in attachments:
                lines.append(
                    f"- {item.get('name', '')}，{item.get('size', 0)} 字节，"
                    f"项目相对路径：{item.get('path', '')}"
                )
            return content + "\n" + "\n".join(lines)
        return content

    async def _build_messages(
        self, agent, record: dict, prompt: str, metadata: dict, skills: list,
    ) -> list[dict]:
        position = await self._position_for_execution(record["agent_id"], metadata)
        stable = await agent.context_builder.build_stable_prefix(skills=skills)
        dynamic = [
            f"【岗位职责】\n岗位：{position['title']}\n职责：{position.get('responsibility') or '未设置'}",
            f"【项目环境】\n{self._project_environment()}",
        ]
        if skills:
            dynamic.append(f"【个人技能】\n{self._skill_text(skills)}")
        resources = await self._project_resource_context()
        if resources:
            dynamic.append(resources)
        messages = [{"role": "system", "content": stable}]

        if isinstance(agent, LeaderRuntime):
            project = await self.runtime.project_manager.get_project(self.project_id)
            if project is None:
                raise RuntimeError("context_unavailable: 项目目标不可读取")
            state = await self._conversation_state(project)
            history_source = [
                message for message in self.runtime.chat_history
                if message.role in ("user", "assistant")
            ]
            recent = history_source[-10:]
            recent_ids = {message.id for message in recent}
            prompt_terms = [term for term in prompt.split() if len(term) >= 2]
            related = [
                message for message in history_source[:-10]
                if message.id not in recent_ids and any(
                    term in message.content for term in prompt_terms
                )
            ][-5:]
            deliveries = await self.runtime.blackboard.read(
                block="delivery", limit=1, viewer_role="agent", viewer_agent_id=agent.id,
            )
            facts = [
                "【项目原始目标】\n" + (state.get("original_goal") or project.get("description") or "未设置"),
                "【当前有效需求】\n" + (state.get("current_need") or prompt),
                "【未解决用户反馈】\n" + (state.get("unresolved_feedback") or "无"),
                "【最近交付】\n" + (deliveries[0]["summary"] if deliveries else "无"),
            ]
            messages.append({"role": "system", "content": "\n\n".join(dynamic + facts)})
            for message in related + recent:
                messages.append({
                    "role": message.role, "content": self._history_content(message),
                })
            messages.append({"role": "user", "content": prompt})
            return messages

        if not metadata.get("task_id"):
            raise RuntimeError("context_unavailable: 普通成员执行缺少当前任务")
        instruction = await self.blackboard_tasks.task_instruction(
            metadata["task_id"], prompt, agent.id,
        )
        messages.append({"role": "system", "content": "\n\n".join(dynamic)})
        messages.append({"role": "user", "content": instruction})
        return messages

    async def _execute_action(self, agent, name: str, arguments: dict):
        execution_id = getattr(agent, "_execution_id", "unknown")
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
                execution_id, agent.id,
                arguments.get("capabilities") or [], arguments.get("query") or "",
            )
            return json.dumps(result, ensure_ascii=False), None
        if isinstance(agent, LeaderRuntime) and name in __import__(
            "backend.core.leader_runtime", fromlist=["LEADER_TOOL_NAMES"]
        ).LEADER_TOOL_NAMES:
            return await agent.handle_leader_tool(name, arguments)
        registry = self.runtime.tool_registry
        if registry is None:
            return json.dumps({"error": "工具未就绪"}, ensure_ascii=False), None
        if name in ("prompt_update", "product_service", "learn_skill"):
            arguments = dict(arguments)
            arguments["_execution_id"] = execution_id
        try:
            if hasattr(registry, "sandbox"):
                result = await registry.execute(name, arguments, agent_id=agent.id)
            else:
                result = await registry.execute(
                    name, arguments, self.runtime._local_sandbox_path, agent_id=agent.id,
                )
        except Exception as exc:
            result = json.dumps({"error": f"工具执行失败: {exc}"}, ensure_ascii=False)
        return result, None

    async def _run(self, record: dict) -> dict:
        await self._set_running(record)
        execution_id = record["execution_id"]
        tasks = await self.blackboard_tasks.list()
        task_counts: dict[str, int] = {}
        for item in tasks:
            task_counts[item["status"]] = task_counts.get(item["status"], 0) + 1
        await self.runtime.activity_log.append(
            self.project_id, "context_read", action="读取执行上下文", result="success",
            agent_id=record["agent_id"],
            detail={
                "execution_id": execution_id, "trigger": record["trigger_type"],
                "task_counts": task_counts,
                "member_count": max(0, len(self.runtime.agent_profiles) - 1),
                "blackboard_count": await self.runtime._blackboard_entry_count(),
            },
        )
        if record["agent_id"] == self.runtime.leader_id_card:
            await self.runtime.activity_log.append(
                self.project_id, "leader_decision", action="Leader 执行", result="info",
                agent_id=record["agent_id"],
                detail={"execution_id": execution_id, "trigger": record["trigger_type"]},
            )
        payload = await self._event_payload(record["trigger_event_id"])
        metadata = dict(payload.get("metadata") or {})
        if metadata.get("task_id"):
            current_task = await self.blackboard_tasks.get(metadata["task_id"])
            if current_task is None:
                raise RuntimeError("context_unavailable: 当前任务不存在")
            metadata.setdefault("task_type", current_task.get("task_type", "general"))
        agent = self.runtime._create_execution_agent(record["agent_id"], execution_id)
        await self.tool_broker.start_execution(
            execution_id, agent.id, record["trigger_type"], metadata,
        )
        skills = await self.runtime.skill_store.snapshot(
            agent.id, record["input_text"], project_id=self.project_id,
        )
        messages = await self._build_messages(
            agent, record, record["input_text"], metadata, skills,
        )
        schemas = self.tool_broker.schemas(execution_id)
        if metadata.get("task_id"):
            self._lease_heartbeats[execution_id] = asyncio.create_task(
                self._lease_heartbeat(metadata, execution_id, agent.id)
            )
        content = ""
        error = None
        empty_retried = False
        completion = False
        try:
            if llm_disabled():
                content = f"理解：{record['input_text']}\n下一步：无\n已安排：无\n需要你决定：无"
            else:
                for action_index in range(1, LEADER_ROUND_ACTION_LIMIT + 1):
                    if not self.runtime.started or not self.started:
                        raise asyncio.CancelledError
                    response = await agent.llm.chat_with_tools(messages, schemas)
                    if not isinstance(response, dict) or not response.get("tool_calls"):
                        candidate = (
                            response.get("content", "") if isinstance(response, dict)
                            else str(response or "")
                        )
                        if not candidate.strip() and not empty_retried:
                            empty_retried = True
                            messages.append({
                                "role": "user",
                                "content": "请给出本次执行的明确结果，不要返回空内容。",
                            })
                            continue
                        if not candidate.strip():
                            raise RuntimeError("模型本次没有返回内容")
                        content = candidate
                        break

                    history_calls = []
                    for call in response["tool_calls"]:
                        history_calls.append({
                            "id": call["id"], "type": "function",
                            "function": {
                                "name": call["function"]["name"],
                                "arguments": call["function"].get(
                                    "_raw_arguments",
                                    json.dumps(call["function"].get("arguments", {}), ensure_ascii=False),
                                ),
                            },
                        })
                    messages.append({"role": "assistant", "tool_calls": history_calls})
                    for call in response["tool_calls"]:
                        name = call["function"]["name"]
                        arguments = call["function"].get("arguments", {})
                        if isinstance(arguments, str):
                            arguments = json.loads(arguments or "{}")
                        result, effect = await self._execute_action(agent, name, arguments)
                        if name in ("learn_skill", "remember", "prompt_update"):
                            if _failed(result):
                                self._growth[execution_id] = "failed"
                            elif self._growth.get(execution_id) != "failed":
                                self._growth[execution_id] = "applied"
                        messages.append({
                            "role": "tool", "tool_call_id": call["id"], "content": result,
                        })
                        schemas = self.tool_broker.schemas(execution_id)
                        await self.runtime.activity_log.append(
                            self.project_id, "tool_call", action=name,
                            result="failed" if _failed(result) else "success",
                            agent_id=agent.id,
                            detail={
                                "execution_id": execution_id, "action_index": action_index,
                                "tool": name, "arguments": arguments, "output": result[:2000],
                            },
                        )
                        await self.runtime.blackboard.write(
                            "facts", f"tool:{execution_id}:{action_index}:{call['id']}",
                            f"执行工具 {name}",
                            detail=json.dumps({
                                "execution_id": execution_id, "action_index": action_index,
                                "tool": name, "arguments": arguments, "output": result[:2000],
                            }, ensure_ascii=False),
                            source="system", visibility="platform",
                        )
                        if effect == "completed":
                            content = render_completion_report(arguments)
                            completion = True
                            break
                    if completion:
                        break
                else:
                    raise RuntimeError("本次执行动作已达上限")
        except BudgetExhaustedError:
            error = "今日模型调用预算已到顶"
            await self.runtime._handle_budget_exhausted(execution_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = str(exc)

        if error is None and isinstance(agent, LeaderRuntime):
            visible, meta = parse_leader_reply(content)
            content = visible
            await self.runtime._emit_agent_msg(agent, visible, "group", meta=meta)
        if metadata.get("task_id"):
            task = await self.blackboard_tasks.get(metadata["task_id"])
            is_product_slice = bool(task and task.get("task_type") == "product_slice")
            if is_product_slice and error is None:
                product = self.runtime.product.info()
                if product["status"] != "running":
                    error = "首个产品尚未通过运行与访问检查，不能只凭计划或文本标记交付"
            if is_product_slice and error is not None:
                await self.runtime._emit_agent_msg(
                    agent,
                    f"首个产品尚未交付：{error}\n已保留当前产物与失败记录，请根据阻塞继续处理。",
                    "group",
                )
            if error is None:
                await self.blackboard_tasks.deliver(metadata, execution_id, content, agent.id)
                if is_product_slice:
                    product = self.runtime.product.info()
                    await self.runtime._emit_agent_msg(
                        agent,
                        f"产品已可访问（版本 {product['version']}），请在项目工作区顶部打开。\n本次已实现：{content}",
                        "group",
                    )
            else:
                await self.blackboard_tasks.fail(metadata, execution_id, error, agent.id)
        await self._finish(record, "failed" if error else "succeeded", content, error)
        return {"execution_id": execution_id, "content": content, "error": error}

    async def _finish(
        self, record: dict, status: str, output: str = "", error: Optional[str] = None,
    ) -> None:
        current = await self.get_execution(record["execution_id"])
        if current and current["status"] in TERMINAL_EXECUTION_STATUSES:
            return
        now = _now()
        growth_status = self._growth.pop(record["execution_id"], "unchanged")
        await self.db.execute(
            "UPDATE agent_executions SET status = ?, output_text = ?, error = ?, "
            "growth_status = ?, finished_at = ? WHERE execution_id = ?",
            (status, output or "", error, growth_status, now, record["execution_id"]),
        )
        await self.db.execute(
            "UPDATE runtime_events SET status = ?, last_error = ?, updated_at = ?, "
            "processed_at = ? WHERE event_id = ?",
            ("failed" if status == "failed" else "done", error, now, now,
             record["trigger_event_id"]),
        )
        await self.db.commit()
        detail = {
            "execution_id": record["execution_id"],
            "agent_id": record["agent_id"],
            "trigger_type": record["trigger_type"],
            "status": status,
            "growth_status": growth_status,
            "error": error,
            "output": output,
        }
        await self.runtime.blackboard.write(
            "facts", f"execution:{record['execution_id']}",
            f"执行 {status}：{record['trigger_type']}",
            detail=json.dumps(detail, ensure_ascii=False), source="system",
            visibility="platform",
        )
        payload = await self._event_payload(record["trigger_event_id"])
        metadata = payload.get("metadata") or {}
        if status == "cancelled" and metadata.get("task_id"):
            await self.blackboard_tasks.cancel(metadata, record["execution_id"], error or "执行取消")

    async def stop(self) -> None:
        self.started = False
        if self._lease_task is not None:
            task, self._lease_task = self._lease_task, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # 取消期间仍可能有执行刚写完结果并产生后续事件；直到运行集合清空再允许关库。
        while self._running:
            tasks = list(self._running.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for waiter in self._waiters.values():
            if not waiter.done():
                waiter.set_result({"content": "", "error": "项目停止"})
        self._waiters.clear()
