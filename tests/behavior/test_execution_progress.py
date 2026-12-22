"""执行进度、流式回复、失败重试与实时状态。"""

import asyncio
import inspect
import json
import time

import pytest

from blackboard_helpers import (
    FakeClient, FakeHub, install_fake_llm, running_project, tool_response, wait_for,
)

pytestmark = pytest.mark.integration

COMPANY_REPLY = "理解：推进公司工作。\n下一步：继续。\n已安排：无\n需要你决定：无"


class StreamingHub(FakeHub):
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
                result = on_text_delta(chunk)
                if inspect.isawaitable(result):
                    await result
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
        f"等待执行进度事件超时；已收到类型：{[e.get('type') for e in collected]}"
    )


async def test_user_message_execution_progress_timeline(tmp_path, fake_llm):
    """用户消息经历排队、思考、工具、整理回复到完成的完整时间线，并落库。"""
    async with running_project(tmp_path) as service:
        events = service.subscribe()
        try:
            fake_llm.script = [
                tool_response(("capability_request", {"capabilities": ["file_write"]})),
                tool_response(("file_write", {"path": "output/result.txt", "content": "真实产物"})),
                COMPANY_REPLY,
            ]
            result = await service.chat("写入产物", client_message_id="client-progress-1")
            emitted = _drain(events)
        finally:
            service.unsubscribe(events)

        assert result["content"] == COMPANY_REPLY
        updates = _execution_updates(emitted)
        assert updates
        assert len({item["execution_id"] for item in updates}) == 1
        required_fields = {
            "execution_id", "kind", "title", "trigger_type", "message_id",
            "client_message_id", "task_id", "status", "stage", "stage_text",
            "current_tool", "steps", "draft", "content", "error", "retryable",
            "created_at", "started_at", "finished_at",
        }
        for snapshot in updates:
            assert required_fields <= set(snapshot), snapshot
            assert snapshot["kind"] == "coordinator"
            assert snapshot["title"] == "公司处理"
            assert snapshot["trigger_type"] == "user_message"
            assert "agent_id" not in snapshot and "agent_name" not in snapshot

        chat_messages = [
            event["data"] for event in emitted
            if event.get("type") == "chat" and isinstance(event.get("data"), dict)
        ]
        user_messages = [m for m in chat_messages if m["role"] == "user"]
        assert len(user_messages) == 1
        user_message = user_messages[0]
        assert user_message["content"] == "写入产物"
        assert user_message["meta"] == {"client_message_id": "client-progress-1"}
        assistant_messages = [m for m in chat_messages if m["role"] == "assistant"]
        assert len(assistant_messages) == 1
        assert assistant_messages[0]["content"] == COMPANY_REPLY

        for snapshot in updates:
            assert snapshot["message_id"] == user_message["id"]
            assert snapshot["client_message_id"] == "client-progress-1"

        rows = await service.store.db.fetch_all(
            "SELECT * FROM conversations WHERE project_id = 'project-a'"
        )
        user_rows = [row for row in rows if row["role"] == "user"]
        assert len(user_rows) == 1
        assert user_rows[0]["id"] == user_message["id"]
        assert json.loads(user_rows[0]["metadata"]) == {
            "client_message_id": "client-progress-1",
        }
        assistant_rows = [row for row in rows if row["role"] == "assistant"]
        assert len(assistant_rows) == 1
        assert assistant_rows[0]["content"] == COMPANY_REPLY

        first = updates[0]
        assert first["status"] == "queued" and first["stage"] == "queued"
        assert first["steps"] == []
        stages = list(dict.fromkeys(snapshot["stage"] for snapshot in updates))
        assert stages == ["queued", "thinking", "tool", "responding", "done"], stages
        tool_snapshots = [s for s in updates if s["stage"] == "tool"]
        assert any(item["current_tool"] == "capability_request" for item in tool_snapshots)
        assert any(item["current_tool"] == "file_write" for item in tool_snapshots)

        final = updates[-1]
        assert final["status"] == "succeeded" and final["stage"] == "done"
        assert final["stage_text"] == "已完成"
        assert final["content"] == COMPANY_REPLY
        assert final["error"] is None and final["retryable"] is False
        assert final["task_id"] is None
        assert final["started_at"] and final["finished_at"]

        steps = final["steps"]
        assert steps[0]["kind"] == "thinking" and steps[0]["label"] == "理解需求"
        assert steps[-1]["kind"] == "respond" and steps[-1]["label"] == "整理回复"
        tools = [step for step in steps if step["kind"] == "tool"]
        assert [step["name"] for step in tools] == ["capability_request", "file_write"]
        assert "output/result.txt" in tools[1]["summary"]
        assert tools[1]["success"] is True
        for step in steps:
            assert step["status"] == "done"
            assert isinstance(step["duration_ms"], int) and step["duration_ms"] >= 0


async def test_streaming_reply_emits_visible_deltas_without_company_meta(
    tmp_path, streaming_llm,
):
    """流式回复边生成边显示可见草稿，不暴露 company-meta 内部标记。"""
    visible_first = "理解：流式说明项目进展。"
    visible_second = (
        "下一步：继续完成当前任务，并在完成后向用户说明项目进展。\n"
        "已安排：无\n需要你决定：无"
    )
    meta_block = (
        "\n```company-meta\n"
        '{"understanding": "流式说明项目进展", "next_steps": ["继续完成当前任务"], '
        '"assignments": [], "decisions_needed": []}\n```'
    )
    streaming_llm.stream_chunks = [visible_first + "\n", visible_second + meta_block]
    streaming_llm.stream_delay = 0.15
    expected_visible = f"{visible_first}\n{visible_second}"

    async with running_project(tmp_path) as service:
        events = service.subscribe()
        try:
            result = await service.chat("说说项目进展")
            emitted = _drain(events)
        finally:
            service.unsubscribe(events)

        assert result["content"] == expected_visible
        deltas = [
            event["data"] for event in emitted
            if event.get("type") == "execution_delta"
        ]
        assert len(deltas) >= 2
        for delta in deltas:
            assert set(delta) == {"execution_id", "draft"}
            assert "company-meta" not in delta["draft"]
            assert "```" not in delta["draft"]
        assert deltas[0]["draft"] == visible_first
        assert deltas[-1]["draft"] == expected_visible
        updates = _execution_updates(emitted)
        final = updates[-1]
        assert final["status"] == "succeeded" and final["stage"] == "done"
        assert final["draft"] == ""
        assert final["content"] == expected_visible
        assert all(delta["execution_id"] == final["execution_id"] for delta in deltas)

        chat_messages = [
            event["data"] for event in emitted
            if event.get("type") == "chat" and isinstance(event.get("data"), dict)
        ]
        assistant_messages = [m for m in chat_messages if m["role"] == "assistant"]
        assert len(assistant_messages) == 1
        assert assistant_messages[0]["content"] == expected_visible
        assert "company-meta" not in assistant_messages[0]["content"]


async def test_empty_reply_failure_card_and_retry_without_duplicate_user_message(
    tmp_path, fake_llm,
):
    """连续空回复给出可重试失败提示；重试成功后不重复写用户消息且失败标记变为已解决。"""
    async with running_project(tmp_path) as service:
        events = service.subscribe()
        try:
            fake_llm.script = ["", ""]
            result = await service.chat(
                "请回答这个问题", client_message_id="client-retry-1",
            )
            assert result == {"content": ""}
            first_events = _drain(events)
            chat_messages = [
                event["data"] for event in first_events
                if event.get("type") == "chat" and isinstance(event.get("data"), dict)
            ]
            user_messages = [m for m in chat_messages if m["role"] == "user"]
            assert len(user_messages) == 1
            user_message = user_messages[0]
            system_messages = [m for m in chat_messages if m["role"] == "system"]
            assert len(system_messages) == 1
            failure_message = system_messages[0]
            assert "模型本次没有返回内容" in failure_message["content"]
            failure_meta = failure_message["meta"]
            assert failure_meta["kind"] == "execution_failure"
            assert failure_meta["error"] == "模型本次没有返回内容"
            assert failure_meta["error_code"] == "model_empty"
            assert failure_meta["retryable"] is True
            assert failure_meta["message_id"] == user_message["id"]
            assert failure_meta["client_message_id"] == "client-retry-1"

            before_retry = await service.runtime.chat_history_for_init()
            before_failure = [
                m for m in before_retry
                if m["role"] == "system"
                and (m.get("meta") or {}).get("kind") == "execution_failure"
            ]
            assert len(before_failure) == 1
            assert before_failure[0]["meta"].get("resolved") is not True

            failed_updates = _execution_updates(first_events)
            failed_snapshot = failed_updates[-1]
            failed_id = failed_snapshot["execution_id"]
            assert failure_meta["execution_id"] == failed_id
            assert failed_snapshot["status"] == "failed"
            assert failed_snapshot["stage"] == "failed"
            assert failed_snapshot["error"] == "模型本次没有返回内容"
            assert failed_snapshot["retryable"] is True
            assert failed_snapshot["steps"][-1]["status"] == "failed"

            failed_row = await service.runtime.program.get_execution(failed_id)
            assert failed_row["status"] == "failed"

            rows = await service.store.db.fetch_all(
                "SELECT * FROM conversations WHERE project_id = 'project-a'"
            )
            assert [row["id"] for row in rows if row["role"] == "user"] == [user_message["id"]]
            system_rows = [row for row in rows if row["role"] == "system"]
            assert len(system_rows) == 1
            assert system_rows[0]["id"] == failure_message["id"]

            fake_llm.script = [COMPANY_REPLY]
            retry = await service.retry_execution(failed_id)
            assert retry.get("success") is True and retry.get("queued") is True
            new_id = retry["execution_id"]
            assert new_id != failed_id
            final_update, retry_events = await _wait_for_update(
                events,
                lambda data: data.get("execution_id") == new_id
                and data.get("status") in ("succeeded", "failed", "cancelled"),
            )
            assert final_update["status"] == "succeeded"
            assert final_update["message_id"] == user_message["id"]
            assert final_update["client_message_id"] == "client-retry-1"
            retry_chat = [
                event["data"] for event in retry_events
                if event.get("type") == "chat" and isinstance(event.get("data"), dict)
            ]
            assert not any(m["role"] == "user" for m in retry_chat)
            assistant = [m for m in retry_chat if m["role"] == "assistant"]
            assert len(assistant) == 1 and assistant[0]["content"] == COMPANY_REPLY

            rows = await service.store.db.fetch_all(
                "SELECT * FROM conversations WHERE project_id = 'project-a'"
            )
            assert len([row for row in rows if row["role"] == "user"]) == 1
            after_retry = await service.runtime.chat_history_for_init()
            resolved = [
                m for m in after_retry
                if m["role"] == "system"
                and (m.get("meta") or {}).get("kind") == "execution_failure"
            ]
            assert resolved[-1]["meta"]["resolved"] is True
        finally:
            service.unsubscribe(events)


async def test_truncated_model_reply_shows_reason_and_guidance(tmp_path, fake_llm):
    """模型输出被截断时给出具体原因与处理建议。"""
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
            assert result == {"content": ""}
            emitted = _drain(events)
            system_messages = [
                event["data"] for event in emitted
                if event.get("type") == "chat"
                and isinstance(event.get("data"), dict)
                and event["data"]["role"] == "system"
            ]
            assert len(system_messages) == 1
            meta = system_messages[0]["meta"]
            assert meta["error"] == MODEL_TRUNCATED_MESSAGE
            assert meta["error_code"] == "model_output_truncated"
            assert "拆小" in meta["hint"] and "其他模型" in meta["hint"]
            updates = _execution_updates(emitted)
            assert updates and updates[-1]["status"] == "failed"
            assert updates[-1]["error"] == MODEL_TRUNCATED_MESSAGE
        finally:
            service.unsubscribe(events)


async def test_retry_while_active_reuses_existing_execution(tmp_path, fake_llm):
    """同一条失败消息正在重试时再次点击重试，不会重复创建处理任务。"""
    async with running_project(tmp_path) as service:
        events = service.subscribe()
        try:
            fake_llm.script = ["", ""]
            await service.chat("请回答这个问题")
            first_events = _drain(events)
            updates = _execution_updates(first_events)
            failed_id = updates[-1]["execution_id"]
            assert updates[-1]["status"] == "failed"

            gate = asyncio.Event()
            fake_llm.default = COMPANY_REPLY
            fake_llm.gate = gate
            try:
                first_retry = await service.retry_execution(failed_id)
                assert first_retry.get("success") is True and first_retry.get("queued")
                new_id = first_retry["execution_id"]
                second_retry = await service.retry_execution(failed_id)
                assert second_retry.get("success") is True
                assert second_retry.get("already_active") is True
                assert second_retry["execution_id"] == new_id
                rows = await service.store.db.fetch_all(
                    "SELECT execution_id, status FROM work_executions "
                    "WHERE project_id = 'project-a' ORDER BY created_at ASC"
                )
                active_rows = [
                    row for row in rows if row["status"] in ("queued", "running")
                ]
                assert [row["execution_id"] for row in active_rows] == [new_id]
                assert len(rows) == 2
            finally:
                gate.set()

            async def retry_finished():
                program = service.runtime.program
                row = await program.get_execution(new_id)
                if row and row["status"] == "succeeded" and program.running_count() == 0:
                    return row
                return None

            await wait_for(retry_finished)
        finally:
            service.unsubscribe(events)


async def test_pause_resume_broadcasts_run_status_and_live_state(tmp_path, fake_llm):
    """暂停和继续项目后，顶部状态与实时状态查询马上保持一致。"""
    async with running_project(tmp_path) as service:
        events = service.subscribe()
        try:
            await service.pause()
            paused_events = _drain(events)
            assert any(
                event.get("type") == "run_status"
                and event.get("data", {}).get("state") == "paused"
                for event in paused_events
            )
            live_paused = await service.get_live_state()
            assert live_paused["run_state"] == "paused"
            assert live_paused["executions"] == []

            await service.resume()
            resumed_events = _drain(events)
            assert any(
                event.get("type") == "run_status"
                and event.get("data", {}).get("state") == "working"
                for event in resumed_events
            )
            live_working = await service.get_live_state()
            assert live_working["run_state"] == "working"

            async def resume_round_finished():
                program = service.runtime.program
                if program.running_count() != 0:
                    return False
                active = await service.store.db.fetch_one(
                    "SELECT COUNT(*) AS n FROM work_executions "
                    "WHERE status IN ('queued', 'running')"
                )
                done = await service.store.db.fetch_one(
                    "SELECT COUNT(*) AS n FROM work_executions "
                    "WHERE trigger_type = 'resume' "
                    "AND status IN ('succeeded', 'failed', 'cancelled')"
                )
                return bool(active and active["n"] == 0 and done and done["n"] >= 1)

            await wait_for(resume_round_finished)
        finally:
            service.unsubscribe(events)


async def test_live_state_lists_running_execution_with_steps(tmp_path, fake_llm):
    """模型处理用户消息时，实时状态能看到运行中的执行及当前步骤。"""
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
            assert live["run_state"] == "working"
            user_messages = [
                event["data"] for event in _drain(events)
                if event.get("type") == "chat"
                and isinstance(event.get("data"), dict)
                and event["data"]["role"] == "user"
            ]
            assert len(user_messages) == 1
            assert snapshot["message_id"] == user_messages[0]["id"]
            assert snapshot["client_message_id"] == "live-1"
            assert snapshot["trigger_type"] == "user_message"
            assert snapshot["stage"] == "thinking"
            assert snapshot["stage_text"] == "正在思考"
            assert snapshot["steps"][0]["kind"] == "thinking"
            assert snapshot["steps"][0]["label"] == "理解需求"
            assert snapshot["steps"][0]["status"] == "running"
            assert snapshot["execution_id"] in {
                item["execution_id"] for item in live["executions"]
            }
        finally:
            gate.set()
            result = await asyncio.wait_for(task, timeout=5)
            final_events = _drain(events)
            service.unsubscribe(events)

        assert result["content"] == COMPANY_REPLY
        final_updates = _execution_updates(final_events)
        assert final_updates
        final = final_updates[-1]
        assert final["status"] == "succeeded" and final["stage"] == "done"
        assert final["content"] == COMPANY_REPLY
        assert service.runtime.program.running_count() == 0