"""事件上下文组装：从黑板读取目标、会话、任务与可见事实。"""

import json

import pytest

from blackboard_helpers import (
    FakeHub, install_fake_llm, running_project, wait_for,
)
from backend.core.project_service import ProjectService


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def test_goal_and_work_orders_survive_history_window(tmp_path, fake_llm):
    """目标与用户工作请求保存在黑板事实中，不依赖最近消息窗口。"""
    async with running_project(tmp_path) as service:
        for index in range(12):
            await service.chat(f"历史消息-{index}")
        await service.chat("最新任务")
        text = json.dumps(fake_llm.calls[-1]["messages"], ensure_ascii=False)
        assert "【项目目标与当前用户需求】" in text
        assert "最新任务" in text
        rows = await service.runtime.blackboard.read(
            block="facts", key="project:conversation"
        )
        detail = json.loads(
            (await service.runtime.blackboard.read_detail(rows[0]["id"]))["detail"]
        )
        assert len(detail["work_orders"]) == 13
        assert detail["work_orders"][0]["content"] == "历史消息-0"


async def test_context_does_not_expose_internal_addresses(tmp_path, fake_llm):
    """进入模型的上下文与提示词不包含本机/容器内部服务地址。"""
    async with running_project(tmp_path) as service:
        await service.chat("查看环境")
        text = json.dumps(fake_llm.calls[-1]["messages"], ensure_ascii=False)
        for secret in ("127.0.0.1", "host.docker.internal", ":8890", ":8811", "model_gateway_token"):
            assert secret not in text, secret
        assert "【项目环境】" in text


async def test_new_execution_after_restart_recovers_conversation(tmp_path, fake_llm):
    """重启运行时后新执行的提示词仍包含之前的对话。"""
    from blackboard_helpers import seed_project

    await seed_project(tmp_path)
    first = ProjectService("project-a", data_root=tmp_path)
    await first.start()
    await first.chat("重启前的对话")
    await first.stop()

    second = ProjectService("project-a", data_root=tmp_path)
    await second.start(auto_recover=False)
    try:
        calls_before = len(fake_llm.calls)
        await second.chat("重启后的新消息")
        new_text = json.dumps(fake_llm.calls[calls_before:], ensure_ascii=False)
        assert "重启前的对话" in new_text
        assert "重启后的新消息" in new_text
    finally:
        await second.stop()


async def test_parallel_task_contexts_do_not_leak_each_other_or_user_chat(tmp_path, fake_llm):
    """并行任务的提示词只含自己的任务说明，不混入用户聊天或其他任务。"""
    async with running_project(tmp_path, template="asr_transcribe") as service:
        runtime = service.runtime
        await service.chat("用户聊天内容不应进任务")
        first = await runtime.program.tasks.publish(
            title="任务甲", description="只处理甲文件", prompt_key="prompt:role:transcribe",
            source="model",
        )
        second = await runtime.program.tasks.publish(
            title="任务乙", description="只处理乙文件", prompt_key="prompt:role:qa",
            source="model",
        )

        async def both_delivered():
            a = await runtime.program.tasks.get(first["task"]["id"])
            b = await runtime.program.tasks.get(second["task"]["id"])
            if a and b and a["status"] == "delivered" and b["status"] == "delivered":
                return True
            return False

        await wait_for(both_delivered)
        a_calls = [
            call for call in fake_llm.calls
            if "只处理甲文件" in json.dumps(call["messages"], ensure_ascii=False)
        ]
        b_calls = [
            call for call in fake_llm.calls
            if "只处理乙文件" in json.dumps(call["messages"], ensure_ascii=False)
        ]
        assert a_calls and b_calls
        a_text = json.dumps(a_calls[0]["messages"], ensure_ascii=False)
        assert "只处理乙文件" not in a_text
        assert "用户聊天内容不应进任务" not in a_text
        assert "## 【转写任务规则】" in a_text
        b_text = json.dumps(b_calls[0]["messages"], ensure_ascii=False)
        assert "只处理甲文件" not in b_text
        assert "## 【校对质检任务规则】" in b_text


async def test_history_attachments_restore_relative_workspace_metadata(tmp_path, fake_llm):
    """对话历史里的附件恢复为相对工作区路径，并能进入后续提示词。"""
    async with running_project(tmp_path) as service:
        upload = service.store.workspace_dir / "uploads" / "sample.wav"
        upload.parent.mkdir(parents=True, exist_ok=True)
        upload.write_bytes(b"RIFF")
        await service.chat("", attachments=[{
            "name": "sample.wav", "size": 4, "path": "uploads/sample.wav",
            "mime": "audio/wav",
        }])
        history = service.runtime.get_chat_history()
        assert history[0]["attachments"][0]["path"] == "uploads/sample.wav"
        await service.chat("基于刚才的附件继续")
        text = json.dumps(fake_llm.calls[-1]["messages"], ensure_ascii=False)
        assert "sample.wav" in text
        assert "uploads/sample.wav" in text


async def test_missing_required_task_context_fails_before_model_call(tmp_path, fake_llm):
    """任务执行缺少有效任务时在调用模型前失败。"""
    async with running_project(tmp_path) as service:
        calls_before = len(fake_llm.calls)
        result = await service.runtime.program.invoke(
            "task_ready", "缺失任务",
            metadata={"task_id": "missing", "claim_id": "claim-x"}, wait=True,
        )
        assert result["error"]
        assert "context_unavailable" in result["error"]
        assert len(fake_llm.calls) == calls_before


async def test_platform_facts_never_enter_model_context(tmp_path, fake_llm):
    """平台内部事实不进入模型提示词，也不出现在用户黑板视图。"""
    async with running_project(tmp_path) as service:
        await service.runtime.blackboard.write(
            "facts", "platform-secret", "平台内部", detail="TOP-SECRET-PLATFORM",
            source="system", visibility="platform",
        )
        await service.chat("查看资料")
        text = json.dumps(fake_llm.calls[-1]["messages"], ensure_ascii=False)
        assert "TOP-SECRET-PLATFORM" not in text
        view = await service.runtime.get_blackboard_view()
        visible = json.dumps(view, ensure_ascii=False)
        assert "platform-secret" not in visible and "TOP-SECRET-PLATFORM" not in visible