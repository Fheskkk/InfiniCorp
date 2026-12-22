"""运行时状态、黑板工具与项目内部查询接口。"""

import json

import pytest
import httpx

from blackboard_helpers import (
    COMPANY_REPLY, FakeHub, install_fake_llm, running_project, seed_project,
)
from backend.core.blackboard_program import BlackboardProgram
from backend.core.project_service import ProjectService, create_project_service_app
from backend.core.tools import run_bb_tool


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def test_bb_write_and_read_tools_record_model_source(tmp_path):
    """模型通过 bb_write/bb_read 读写黑板，来源记为 model 且权限过滤生效。"""
    async with running_project(tmp_path) as service:
        raw = await service.runtime.tool_registry.execute(
            "bb_write",
            {
                "block": "facts", "key": "结论A", "summary": "一句话结论",
                "detail": "完整结论正文",
            },
            service.store.workspace_dir,
            source="model", execution_id="exec-bb",
        )
        result = json.loads(raw)
        assert result["success"] is True
        rows = await service.runtime.blackboard.read(key="结论A")
        assert rows[0]["source"] == "model"
        detail = await service.runtime.blackboard.read_detail(rows[0]["id"])
        assert detail["detail"] == "完整结论正文"

        read_raw = await run_bb_tool(
            service.runtime.blackboard, "model", "bb_read", {"key": "结论A"},
        )
        entries = json.loads(read_raw)["entries"]
        assert entries[0]["key"] == "结论A"
        full_raw = await run_bb_tool(
            service.runtime.blackboard, "model", "bb_read",
            {"entry_id": rows[0]["id"]},
        )
        assert json.loads(full_raw)["detail"] == "完整结论正文"

        denied_platform = await run_bb_tool(
            service.runtime.blackboard, "model", "bb_write",
            {"block": "facts", "key": "x", "summary": "y", "visibility": "platform"},
        )
        assert "project" in denied_platform and "delivery" in denied_platform
        bad_block = await run_bb_tool(
            service.runtime.blackboard, "model", "bb_write",
            {"block": "outputs", "key": "x", "summary": "y"},
        )
        assert "不支持分区" in bad_block


async def test_chat_history_limit_and_effective_conversation_state(tmp_path):
    """聊天历史可按条数读取最新记录；黑板事实保存目标与用户工作请求。"""
    async with running_project(tmp_path) as service:
        await service.chat("第一句")
        await service.chat("第二句")
        history = service.runtime.get_chat_history()
        assert [m["role"] for m in history] == [
            "user", "assistant", "user", "assistant",
        ]
        limited = service.runtime.get_chat_history(2)
        assert [m["content"] for m in limited] == ["第二句", COMPANY_REPLY]
        rows = await service.runtime.blackboard.read(
            block="facts", key="project:conversation"
        )
        state = json.loads(
            (await service.runtime.blackboard.read_detail(rows[0]["id"]))["detail"]
        )
        assert state["original_goal"] == "第一句"
        assert state["current_need"] == "第二句"
        assert [item["content"] for item in state["work_orders"]] == ["第一句", "第二句"]


async def test_internal_state_blackboard_and_entry_endpoints(tmp_path):
    """内部状态接口返回黑板与聊天；条目全文只能通过详情接口读取。"""
    async with running_project(tmp_path) as service:
        await service.chat("查看状态")
        row = await service.runtime.blackboard.write(
            "facts", "详情条目", "摘要", detail="完整正文",
            source="model",
        )
        app = create_project_service_app(service)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://project.internal"
        ) as client:
            state = (await client.get("/internal/state")).json()
            assert set(state) == {"started", "mode", "blackboard", "chat_history"}
            assert "agents" not in state
            blackboard = (await client.get("/internal/blackboard")).json()["blackboard"]
            assert blackboard == state["blackboard"]
            for group in blackboard.values():
                for entry in group["entries"]:
                    assert "detail" not in entry
            detail = await client.get(f"/internal/blackboard/entry/{row['entry_id']}")
            assert detail.status_code == 200
            assert detail.json()["entry"]["detail"] == "完整正文"
            missing = await client.get("/internal/blackboard/entry/999999")
            assert missing.status_code == 200
            assert missing.json()["error"] == "条目不存在"


async def test_runtime_state_and_live_state_shapes(tmp_path):
    """运行状态与实时状态不包含 agents 字段，可读运行值与活跃执行。"""
    async with running_project(tmp_path) as service:
        state = await service.get_state()
        assert "agents" not in state
        assert state["mode"] == "container"
        assert "blackboard" in state and "chat_history" in state
        live = await service.get_live_state()
        assert set(live) == {"run_state", "executions"}
        assert live["run_state"] == "working"
        retry = await service.retry_execution("不存在")
        assert retry == {"error": "执行不存在", "status_code": 404}


async def test_restart_keeps_history_blackboard_and_can_continue(tmp_path, fake_llm):
    """重启项目服务后聊天历史、黑板与提示词保留，并能继续处理新消息。"""
    await seed_project(tmp_path)
    first = ProjectService("project-a", data_root=tmp_path)
    await first.start()
    await first.chat("重启前的工作")
    await first.runtime.blackboard.write("facts", "保留事实", "保留摘要", source="model")
    await first.stop()

    second = ProjectService("project-a", data_root=tmp_path)
    await second.start(auto_recover=False)
    try:
        history = second.runtime.get_chat_history()
        assert any(m["content"] == "重启前的工作" for m in history)
        facts = await second.runtime.blackboard.read(key="保留事实")
        assert len(facts) == 1
        calls_before = len(fake_llm.calls)
        await second.chat("重启后的工作")
        assert len(fake_llm.calls) == calls_before + 1
        text = json.dumps(fake_llm.calls[-1]["messages"], ensure_ascii=False)
        assert "重启前的工作" in text
        assert "【系统规则】" in text
    finally:
        await second.stop()


def test_decide_next_is_pure_program_logic():
    """程序决策函数独立于模型客户端，可按输出与重试状态判断下一步。"""
    tool_reply = {"tool_calls": [{"id": "1"}], "content": "思考"}
    assert BlackboardProgram.decide_next(tool_reply) == "tool_calls"
    assert BlackboardProgram.decide_next({"content": "最终"}) == "answer"
    assert BlackboardProgram.decide_next({"content": ""}) == "retry_empty"
    assert BlackboardProgram.decide_next({"content": ""}, empty_retried=True) == "fail"