"""Leader 执行进度、流式回复、失败重试与实时状态。"""

import asyncio
import inspect
import json
import time

import pytest

from blackboard_helpers import (
    FakeClient,
    FakeHub,
    LEADER_ID,
    LEADER_REPLY,
    install_fake_llm,
    running_project,
    tool_response,
    wait_for,
)

pytestmark = pytest.mark.integration


class StreamingHub(FakeHub):
    """在基础假模型上增加流式输出：按脚本分段回调，并可控制回调间隔。"""

    def __init__(self):
        super().__init__()
        self.stream_chunks = None
        self.stream_delay = 0.0

    def __call__(self, model=None):
        return StreamingClient(self)


class StreamingClient(FakeClient):
    async def chat_with_tools_stream(
        self, messages, tools, temperature=0.7, max_tokens=2048,
        on_text_delta=None,
    ):
        self.hub.calls.append({
            "method": "chat_with_tools_stream", "messages": messages, "tools": tools,
        })
        chunks = self.hub.stream_chunks
        if chunks is None:
            return await self._reply()
        self.hub.stream_chunks = None
        parts = []
        for index, chunk in enumerate(chunks):
            if index > 0 and self.hub.stream_delay:
                await asyncio.sleep(self.hub.stream_delay)
            parts.append(chunk)
            if on_text_delta is not None:
                callback_result = on_text_delta(chunk)
                if inspect.isawaitable(callback_result):
                    await callback_result
        return "".join(parts)


@pytest.fixture
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


@pytest.fixture
def streaming_llm(monkeypatch):
    hub = StreamingHub()
    install_fake_llm(monkeypatch, hub)
    return hub


def _drain(queue):
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


def _execution_updates(events, execution_id=None):
    updates = [
        event["data"] for event in events
        if event.get("type") == "execution_update"
        and isinstance(event.get("data"), dict)
    ]
    if execution_id is not None:
        updates = [item for item in updates if item["execution_id"] == execution_id]
    return updates


async def _wait_for_update(queue, predicate, timeout=5):
    collected = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while not queue.empty():
            event = queue.get_nowait()
            collected.append(event)
            data = event.get("data")
            if (
                event.get("type") == "execution_update"
                and isinstance(data, dict)
                and predicate(data)
            ):
                return data, collected
        await asyncio.sleep(0.01)
    raise AssertionError(
        "等待执行进度事件超时；已收到事件类型："
        f"{[event.get('type') for event in collected]}；"
        f"最后一条事件：{collected[-1] if collected else None}"
    )


async def test_user_message_execution_progress_timeline(tmp_path, fake_llm):
    """用户发送消息后，能看到从排队、思考、调用工具到整理回复的完整步骤时间线"""
    async with running_project(tmp_path) as service:
        events = service.subscribe()
        try:
            fake_llm.script = [
                tool_response(("capability_request", {"capabilities": ["file_write"]})),
                tool_response((
                    "file_write",
                    {"path": "output/result.txt", "content": "真实产物"},
                )),
                LEADER_REPLY,
            ]
            result = await service.chat("写入产物", client_message_id="client-progress-1")
            emitted = _drain(events)
        finally:
            service.unsubscribe(events)

        assert result["results"][LEADER_ID] == LEADER_REPLY, (
            f"最终助手回复应写入执行结果；实际返回：{result}"
        )
        updates = _execution_updates(emitted)
        assert updates, (
            f"没有收到 execution_update 事件；已收到类型：{[e.get('type') for e in emitted]}"
        )
        assert len({item["execution_id"] for item in updates}) == 1, updates

        required_fields = {
            "execution_id", "agent_id", "agent_name", "agent_avatar",
            "trigger_type", "message_id", "client_message_id", "task_id",
            "status", "stage", "stage_text", "current_tool", "steps",
            "draft", "content", "error", "retryable",
            "created_at", "started_at", "finished_at",
        }
        for snapshot in updates:
            missing = required_fields - set(snapshot)
            assert not missing, f"进度快照缺少字段 {sorted(missing)}：{snapshot}"
            assert snapshot["execution_id"] == updates[0]["execution_id"], snapshot
            assert snapshot["agent_id"] == LEADER_ID, snapshot
            assert snapshot["agent_name"] == "Leader", snapshot
            assert snapshot["trigger_type"] == "user_message", snapshot

        chat_messages = [
            event["data"] for event in emitted
            if event.get("type") == "chat" and isinstance(event.get("data"), dict)
        ]
        user_messages = [message for message in chat_messages if message["role"] == "user"]
        assert len(user_messages) == 1, f"用户消息应只出现一次：{chat_messages}"
        user_message = user_messages[0]
        assert user_message["content"] == "写入产物", user_message
        assert user_message["meta"] == {"client_message_id": "client-progress-1"}, (
            user_message
        )
        assistant_messages = [
            message for message in chat_messages if message["role"] == "assistant"
        ]
        assert len(assistant_messages) == 1, f"应出现一条助手回复：{chat_messages}"
        assert assistant_messages[0]["content"] == LEADER_REPLY, assistant_messages[0]

        for snapshot in updates:
            assert snapshot["message_id"] == user_message["id"], (
                f"所有进度快照都应关联同一条用户消息：{snapshot}"
            )
            assert snapshot["client_message_id"] == "client-progress-1", snapshot

        rows = await service.store.db.fetch_all(
            "SELECT * FROM conversations WHERE project_id = ?", ("project-a",)
        )
        user_rows = [row for row in rows if row["role"] == "user"]
        assert len(user_rows) == 1, f"用户消息应只落库一条：{rows}"
        assert user_rows[0]["id"] == user_message["id"], (
            f"用户消息 id 应与会话记录 id 一致：{user_rows[0]} vs {user_message}"
        )
        assert json.loads(user_rows[0]["metadata"]) == {
            "client_message_id": "client-progress-1",
        }, user_rows[0]
        assistant_rows = [row for row in rows if row["role"] == "assistant"]
        assert len(assistant_rows) == 1, f"助手回复应落库一条：{rows}"
        assert assistant_rows[0]["content"] == LEADER_REPLY, assistant_rows[0]

        first = updates[0]
        assert first["status"] == "queued", first
        assert first["stage"] == "queued", first
        assert first["steps"] == [], first
        stages = list(dict.fromkeys(snapshot["stage"] for snapshot in updates))
        assert stages == ["queued", "thinking", "tool", "responding", "done"], (
            f"进度阶段顺序应为排队→思考→工具→整理回复→完成；实际：{stages}"
        )
        assert any(
            snapshot["status"] == "running" and snapshot["stage"] == "thinking"
            for snapshot in updates
        ), "应出现运行中的思考阶段快照"
        tool_snapshots = [snapshot for snapshot in updates if snapshot["stage"] == "tool"]
        assert any(
            item["current_tool"] == "capability_request" for item in tool_snapshots
        ), tool_snapshots
        assert any(item["current_tool"] == "file_write" for item in tool_snapshots), (
            tool_snapshots
        )
        assert any(snapshot["stage"] == "responding" for snapshot in updates), updates

        final = updates[-1]
        assert final["status"] == "succeeded", final
        assert final["stage"] == "done", final
        assert final["stage_text"] == "已完成", final
        assert final["content"] == LEADER_REPLY, final
        assert final["error"] is None, final
        assert final["retryable"] is False, final
        assert final["task_id"] is None, final
        assert final["started_at"] and final["finished_at"], final

        steps = final["steps"]
        assert steps, "最终进度快照应包含步骤时间线"
        assert steps[0]["kind"] == "thinking" and steps[0]["label"] == "理解需求", steps[0]
        assert steps[-1]["kind"] == "respond" and steps[-1]["label"] == "整理回复", (
            steps[-1]
        )
        tools = [step for step in steps if step["kind"] == "tool"]
        assert [step["name"] for step in tools] == ["capability_request", "file_write"], (
            tools
        )
        capability_step, write_step = tools
        assert capability_step["label"] == "申请能力", capability_step
        assert write_step["label"] == "写入文件", write_step
        assert "output/result.txt" in write_step["summary"], write_step
        assert write_step["status"] == "done" and write_step["success"] is True, write_step
        for step in steps:
            assert step["status"] == "done", f"步骤最终应完成：{step}"
            assert isinstance(step["duration_ms"], int) and step["duration_ms"] >= 0, step
            assert step["started_at"] and step["finished_at"], step


async def test_streaming_reply_emits_visible_deltas_without_leader_meta(
    tmp_path, streaming_llm
):
    """流式回复会边生成边显示可见草稿，不会露出内部格式标记"""
    visible_first = "理解：流式说明项目进展。"
    visible_second = (
        "下一步：继续完成当前任务，并在完成后向用户说明项目进展、已完成内容和下一步安排。\n"
        "已安排：无\n"
        "需要你决定：无"
    )
    meta_block = (
        "\n```leader-meta\n"
        '{"understanding": "流式说明项目进展", "next_steps": ["继续完成当前任务"], '
        '"assignments": [], "decisions_needed": []}\n'
        "```"
    )
    chunk_first = visible_first + "\n"
    chunk_second = visible_second + meta_block
    expected_visible = f"{visible_first}\n{visible_second}"
    streaming_llm.stream_chunks = [chunk_first, chunk_second]
    streaming_llm.stream_delay = 0.15

    async with running_project(tmp_path) as service:
        events = service.subscribe()
        try:
            result = await service.chat("说说项目进展")
            emitted = _drain(events)
        finally:
            service.unsubscribe(events)

        assert result["results"][LEADER_ID] == expected_visible, (
            f"流式回复应把可见正文作为助手回复；实际返回：{result}"
        )
        deltas = [
            event["data"] for event in emitted
            if event.get("type") == "execution_delta"
        ]
        assert len(deltas) >= 2, (
            "两段流式文本应至少推送两次可见草稿增量；"
            f"已收到事件类型：{[e.get('type') for e in emitted]}"
        )
        for delta in deltas:
            assert set(delta) == {"execution_id", "draft"}, delta
            assert "leader-meta" not in delta["draft"], delta
            assert "```" not in delta["draft"], delta
        assert deltas[0]["draft"] == visible_first, deltas
        assert deltas[-1]["draft"] == expected_visible, deltas

        updates = _execution_updates(emitted)
        assert updates, "没有收到 execution_update 事件"
        final = updates[-1]
        assert final["status"] == "succeeded", final
        assert final["stage"] == "done", final
        assert final["draft"] == "", final
        assert final["content"] == expected_visible, final
        assert all(
            delta["execution_id"] == final["execution_id"] for delta in deltas
        ), deltas

        chat_messages = [
            event["data"] for event in emitted
            if event.get("type") == "chat" and isinstance(event.get("data"), dict)
        ]
        assistant_messages = [
            message for message in chat_messages if message["role"] == "assistant"
        ]
        assert len(assistant_messages) == 1, chat_messages
        assistant_text = assistant_messages[0]["content"]
        assert assistant_text == expected_visible, assistant_messages[0]
        assert "leader-meta" not in assistant_text, assistant_messages[0]
        assert "```" not in assistant_text, assistant_messages[0]


async def test_empty_reply_failure_card_and_retry_without_duplicate_user_message(
    tmp_path, fake_llm
):
    """模型连续空回复会显示可重试的失败提示，重试成功后不会重复写入用户消息"""
    async with running_project(tmp_path) as service:
        events = service.subscribe()
        try:
            fake_llm.script = ["", ""]
            result = await service.chat(
                "请回答这个问题", client_message_id="client-retry-1",
            )
            assert result == {"results": {}}, f"空回复失败时不应产生助手结果：{result}"
            first_events = _drain(events)

            chat_messages = [
                event["data"] for event in first_events
                if event.get("type") == "chat" and isinstance(event.get("data"), dict)
            ]
            user_messages = [
                message for message in chat_messages if message["role"] == "user"
            ]
            assert len(user_messages) == 1, chat_messages
            user_message = user_messages[0]
            assert user_message["content"] == "请回答这个问题", user_message
            assert user_message["meta"] == {"client_message_id": "client-retry-1"}, (
                user_message
            )

            system_messages = [
                message for message in chat_messages if message["role"] == "system"
            ]
            assert len(system_messages) == 1, f"失败后应出现一条提示消息：{chat_messages}"
            failure_message = system_messages[0]
            assert "模型本次没有返回内容" in failure_message["content"], failure_message
            failure_meta = failure_message["meta"]
            assert failure_meta["kind"] == "execution_failure", failure_meta
            assert failure_meta["error"] == "模型本次没有返回内容", failure_meta
            assert failure_meta["error_code"] == "model_empty", failure_meta
            assert "重试" in failure_meta["hint"], failure_meta
            assert failure_meta["retryable"] is True, failure_meta
            assert failure_meta["message_id"] == user_message["id"], failure_meta
            assert failure_meta["client_message_id"] == "client-retry-1", failure_meta

            before_retry = await service.runtime.chat_history_for_init()
            before_failure = [
                message for message in before_retry
                if message["role"] == "system"
                and (message.get("meta") or {}).get("kind") == "execution_failure"
            ]
            assert len(before_failure) == 1, before_failure
            assert before_failure[0]["meta"].get("resolved") is not True, (
                f"还没重试成功时不应标记为已解决：{before_failure[0]}"
            )

            failed_updates = _execution_updates(first_events)
            assert failed_updates, "失败执行也应推送进度快照"
            failed_snapshot = failed_updates[-1]
            failed_id = failed_snapshot["execution_id"]
            assert failure_meta["execution_id"] == failed_id, failure_meta
            assert failed_snapshot["status"] == "failed", failed_snapshot
            assert failed_snapshot["stage"] == "failed", failed_snapshot
            assert failed_snapshot["error"] == "模型本次没有返回内容", failed_snapshot
            assert failed_snapshot["retryable"] is True, failed_snapshot
            assert failed_snapshot["content"] == "", failed_snapshot
            assert failed_snapshot["steps"][-1]["status"] == "failed", failed_snapshot

            failed_row = await service.runtime.execution_engine.get_execution(failed_id)
            assert failed_row["status"] == "failed", failed_row
            assert failed_row["error"] == "模型本次没有返回内容", failed_row

            rows = await service.store.db.fetch_all(
                "SELECT * FROM conversations WHERE project_id = ?", ("project-a",)
            )
            user_rows = [row for row in rows if row["role"] == "user"]
            assert [row["id"] for row in user_rows] == [user_message["id"]], rows
            system_rows = [row for row in rows if row["role"] == "system"]
            assert len(system_rows) == 1, rows
            assert system_rows[0]["id"] == failure_message["id"], system_rows
            assert system_rows[0]["content"] == failure_message["content"], system_rows
            assert json.loads(system_rows[0]["metadata"]) == failure_meta, system_rows

            fake_llm.script = []
            fake_llm.default = LEADER_REPLY
            retry = await service.retry_execution(failed_id)
            assert retry.get("success") is True, f"重试应排队成功：{retry}"
            assert retry.get("queued") is True, retry
            new_id = retry["execution_id"]
            assert new_id != failed_id, retry

            final_update, retry_events = await _wait_for_update(
                events,
                lambda data: data.get("execution_id") == new_id
                and data.get("status") in ("succeeded", "failed", "cancelled"),
            )
            assert final_update["status"] == "succeeded", (
                f"重试执行应成功：{final_update}"
            )
            assert final_update["message_id"] == user_message["id"], final_update
            assert final_update["client_message_id"] == "client-retry-1", final_update

            retry_chat = [
                event["data"] for event in retry_events
                if event.get("type") == "chat" and isinstance(event.get("data"), dict)
            ]
            assert [
                message for message in retry_chat if message["role"] == "user"
            ] == [], f"重试不应再次发送用户消息：{retry_chat}"
            retry_assistants = [
                message for message in retry_chat if message["role"] == "assistant"
            ]
            assert len(retry_assistants) == 1, retry_chat
            assert retry_assistants[0]["content"] == LEADER_REPLY, retry_assistants[0]

            history = service.runtime.get_chat_history()
            user_history = [
                message for message in history if message["role"] == "user"
            ]
            assert len(user_history) == 1, f"聊天历史中该用户消息应只有一条：{history}"
            assert user_history[0]["id"] == user_message["id"], user_history[0]
            assistant_meta = [
                message.get("meta") or {}
                for message in history if message["role"] == "assistant"
            ]
            assert any(
                meta.get("message_id") == user_message["id"]
                and meta.get("execution_id") == new_id
                for meta in assistant_meta
            ), f"成功回复应关联回原用户消息与执行：{assistant_meta}"

            init_history = await service.runtime.chat_history_for_init()
            resolved_failures = [
                message for message in init_history
                if message["role"] == "system"
                and (message.get("meta") or {}).get("kind") == "execution_failure"
            ]
            assert len(resolved_failures) == 1, resolved_failures
            resolved_meta = resolved_failures[0]["meta"]
            assert resolved_meta.get("resolved") is True, (
                f"重试成功后刷新页面，旧失败提示应显示为已解决：{resolved_meta}"
            )
            assert resolved_meta.get("resolved_execution_id") == new_id, resolved_meta
            state = await service.get_state()
            state_failures = [
                message for message in state["chat_history"]
                if message["role"] == "system"
                and (message.get("meta") or {}).get("kind") == "execution_failure"
            ]
            assert state_failures and state_failures[0]["meta"].get("resolved") is True, (
                state_failures
            )

            all_rows = await service.store.db.fetch_all(
                "SELECT * FROM conversations WHERE project_id = ?", ("project-a",)
            )
            all_user_rows = [row for row in all_rows if row["role"] == "user"]
            assert len(all_user_rows) == 1, f"用户消息应只落库一条：{all_rows}"
            assert all_user_rows[0]["id"] == user_message["id"], all_user_rows[0]
            assistant_rows = [row for row in all_rows if row["role"] == "assistant"]
            assert any(row["content"] == LEADER_REPLY for row in assistant_rows), all_rows

            original = await service.runtime.execution_engine.get_execution(failed_id)
            assert original["status"] == "failed", original
            assert original["error"] == "模型本次没有返回内容", original
            retried = await service.runtime.execution_engine.get_execution(new_id)
            assert retried["status"] == "succeeded", retried
            assert retried["trigger_type"] == "user_message", retried
            assert retried["input_text"] == "请回答这个问题", retried
            event_row = await service.store.db.fetch_one(
                "SELECT payload FROM runtime_events WHERE event_id = ?",
                (retried["trigger_event_id"],),
            )
            payload = json.loads(event_row["payload"])
            assert payload["metadata"]["message_id"] == user_message["id"], payload
            assert payload["metadata"]["client_message_id"] == "client-retry-1", (
                payload
            )
        finally:
            service.unsubscribe(events)


async def test_truncated_model_reply_shows_reason_and_guidance(tmp_path, fake_llm):
    """模型思考内容太长被截断时，用户能看到具体原因和可操作的处理建议"""
    from backend.llm.client import MODEL_TRUNCATED_MESSAGE

    async with running_project(tmp_path) as service:
        events = service.subscribe()
        try:
            def raise_truncated(messages):
                raise RuntimeError(MODEL_TRUNCATED_MESSAGE)

            fake_llm.responder = raise_truncated
            result = await service.chat(
                "请分析这一大段代码", client_message_id="client-truncated-1",
            )
            assert result == {"results": {}}, result
            emitted = _drain(events)
            system_messages = [
                event["data"] for event in emitted
                if event.get("type") == "chat"
                and isinstance(event.get("data"), dict)
                and event["data"]["role"] == "system"
            ]
            assert len(system_messages) == 1, system_messages
            message = system_messages[0]
            assert "截断" in message["content"], message
            meta = message["meta"]
            assert meta["error"] == MODEL_TRUNCATED_MESSAGE, meta
            assert meta["error_code"] == "model_output_truncated", meta
            assert "拆小" in meta["hint"] and "其他模型" in meta["hint"], meta

            updates = _execution_updates(emitted)
            assert updates and updates[-1]["status"] == "failed", updates
            assert updates[-1]["error"] == MODEL_TRUNCATED_MESSAGE, updates[-1]
        finally:
            service.unsubscribe(events)


async def test_retry_while_active_reuses_existing_execution(tmp_path, fake_llm):
    """同一条失败消息还在重试时再次点击重试，不会重复创建处理任务"""
    async with running_project(tmp_path) as service:
        events = service.subscribe()
        try:
            fake_llm.script = ["", ""]
            await service.chat("请回答这个问题")
            first_events = _drain(events)
            updates = _execution_updates(first_events)
            assert updates, (
                f"没有收到执行进度事件；已收到类型：{[e.get('type') for e in first_events]}"
            )
            failed_id = updates[-1]["execution_id"]
            assert updates[-1]["status"] == "failed", updates[-1]

            gate = asyncio.Event()
            fake_llm.default = LEADER_REPLY
            fake_llm.gate = gate
            try:
                first_retry = await service.retry_execution(failed_id)
                assert first_retry.get("success") is True, first_retry
                assert first_retry.get("queued") is True, first_retry
                new_id = first_retry["execution_id"]

                second_retry = await service.retry_execution(failed_id)
                assert second_retry.get("success") is True, second_retry
                assert second_retry.get("already_active") is True, second_retry
                assert second_retry["execution_id"] == new_id, second_retry

                rows = await service.store.db.fetch_all(
                    "SELECT execution_id, status FROM agent_executions "
                    "WHERE project_id = ? ORDER BY created_at ASC",
                    ("project-a",),
                )
                active_rows = [
                    row for row in rows if row["status"] in ("queued", "running")
                ]
                assert [row["execution_id"] for row in active_rows] == [new_id], rows
                assert len(rows) == 2, rows
            finally:
                gate.set()

            async def retry_finished():
                engine = service.runtime.execution_engine
                row = await engine.get_execution(new_id)
                if row and row["status"] == "succeeded" and engine.running_count() == 0:
                    return row
                return None

            await wait_for(retry_finished)
        finally:
            service.unsubscribe(events)


async def test_pause_resume_broadcasts_leader_status_and_live_state(tmp_path, fake_llm):
    """暂停和继续项目后，顶部的 Leader 状态和实时状态查询马上保持一致"""
    async with running_project(tmp_path) as service:
        events = service.subscribe()
        try:
            await service.pause()
            paused_events = _drain(events)
            assert any(
                event.get("type") == "leader_status"
                and event.get("data", {}).get("state") == "paused"
                for event in paused_events
            ), f"暂停后应广播 leader_status=paused：{paused_events}"
            live_paused = await service.get_live_state()
            assert live_paused["leader_state"] == "paused", live_paused
            assert live_paused["executions"] == [], live_paused

            await service.resume()
            resumed_events = _drain(events)
            assert any(
                event.get("type") == "leader_status"
                and event.get("data", {}).get("state") == "working"
                for event in resumed_events
            ), f"继续后应广播 leader_status=working：{resumed_events}"
            live_working = await service.get_live_state()
            assert live_working["leader_state"] == "working", live_working

            async def resume_round_finished():
                engine = service.runtime.execution_engine
                if engine.running_count() != 0:
                    return False
                active = await service.store.db.fetch_one(
                    "SELECT COUNT(*) AS n FROM agent_executions "
                    "WHERE status IN ('queued', 'running')"
                )
                done = await service.store.db.fetch_one(
                    "SELECT COUNT(*) AS n FROM agent_executions "
                    "WHERE trigger_type = 'resume' "
                    "AND status IN ('succeeded', 'failed', 'cancelled')"
                )
                return bool(
                    active and active["n"] == 0 and done and done["n"] >= 1
                )

            await wait_for(resume_round_finished)
        finally:
            service.unsubscribe(events)


async def test_live_state_lists_running_execution_with_steps(tmp_path, fake_llm):
    """模型还在处理用户消息时，实时状态能看到运行中的执行及其当前步骤"""
    async with running_project(tmp_path) as service:
        gate = asyncio.Event()
        fake_llm.gate = gate
        events = service.subscribe()
        task = asyncio.create_task(
            service.chat("查看实时进度", client_message_id="live-1")
        )
        try:
            async def running_snapshot():
                live = await service.get_live_state()
                for item in live["executions"]:
                    if item["status"] == "running" and item["steps"]:
                        return live, item
                return None

            live, snapshot = await wait_for(running_snapshot)
            assert live["leader_state"] == "working", live
            user_messages = [
                event["data"] for event in _drain(events)
                if event.get("type") == "chat"
                and isinstance(event.get("data"), dict)
                and event["data"]["role"] == "user"
            ]
            assert len(user_messages) == 1, user_messages
            assert snapshot["message_id"] == user_messages[0]["id"], snapshot
            assert snapshot["client_message_id"] == "live-1", snapshot
            assert snapshot["trigger_type"] == "user_message", snapshot
            assert snapshot["stage"] == "thinking", snapshot
            assert snapshot["stage_text"] == "正在思考", snapshot
            assert snapshot["steps"][0]["kind"] == "thinking", snapshot
            assert snapshot["steps"][0]["label"] == "理解需求", snapshot
            assert snapshot["steps"][0]["status"] == "running", snapshot
            assert snapshot["execution_id"] in {
                item["execution_id"] for item in live["executions"]
            }, live
        finally:
            gate.set()
            try:
                result = await asyncio.wait_for(task, timeout=5)
                final_events = _drain(events)
            finally:
                service.unsubscribe(events)

        assert result["results"][LEADER_ID] == LEADER_REPLY, result
        final_updates = _execution_updates(final_events)
        assert final_updates, f"释放后应收到最终进度更新：{final_events}"
        final = final_updates[-1]
        assert final["status"] == "succeeded", final
        assert final["stage"] == "done", final
        assert final["content"] == LEADER_REPLY, final
        assert service.runtime.execution_engine.running_count() == 0