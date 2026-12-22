"""提示词片段存储与按规则从黑板组装结构化提示词。"""

import json

import pytest

from blackboard_helpers import FakeHub, install_fake_llm, running_project, wait_for
from backend.core.blackboard import Blackboard
from backend.core.prompt_fragments import active_prompts, get_prompt, write_prompt
from backend.core.prompt_assembler import PromptAssembler
from backend.core.project_store import ProjectStore


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def test_prompt_fragment_write_sort_and_supersede(tmp_path):
    """写入提示词片段后可按固定顺序读取；同 key 更新生成新版本并保留旧记录。"""
    store = ProjectStore("project-p", data_root=tmp_path)
    await store.initialize(name="提示词测试")
    try:
        board = Blackboard("project-p", store.db)
        await write_prompt(
            board, "prompt:b", title="乙", content="乙内容",
            slot="company", order=30, source="system",
        )
        await write_prompt(
            board, "prompt:a", title="甲", content="甲内容",
            slot="company", order=10, source="system",
        )
        fragments = await active_prompts(board)
        assert [f["key"] for f in fragments] == ["prompt:a", "prompt:b"]
        assert fragments[0]["content"] == "甲内容"
        old = fragments[0]

        await write_prompt(
            board, "prompt:a", title="甲", content="甲内容新版",
            slot="company", order=10, source="model",
        )
        updated = await get_prompt(board, "prompt:a")
        assert updated["content"] == "甲内容新版"
        full_old = await board.read_detail(old["id"])
        assert full_old["status"] == "superseded"
        assert full_old["superseded_by"] == updated["id"]

        with pytest.raises(ValueError):
            await write_prompt(board, "bad-key", title="坏", content="x", slot="company")
        with pytest.raises(ValueError):
            await write_prompt(board, "prompt:empty", title="空", content=" ", slot="company")
    finally:
        await store.close()


async def test_assembler_builds_stable_prefix_and_dynamic_context_from_blackboard(tmp_path):
    """协调步骤提示词由黑板片段按规则拼接；稳定前缀逐字节一致，资源值不进入上下文。"""
    store = ProjectStore("project-a", data_root=tmp_path)
    await store.initialize(name="项目", description="公司使命")
    try:
        board = Blackboard("project-a", store.db)
        from backend.core.company_templates import seed_company_template

        await seed_company_template(
            project_id="project-a", template_id="asr_transcribe",
            name="转写公司", description="完成音频转写",
            workspace_dir=store.workspace_dir, blackboard=board,
        )
        await write_prompt(
            board, "prompt:trigger:recovery", title="恢复指令",
            content="黑板里的恢复指令ABC", slot="trigger", order=300, source="system",
        )
        await board.write(
            "facts", "project:conversation", "需求",
            detail=json.dumps({
                "original_goal": "原始目标X",
                "current_need": "当前需求Y",
                "unresolved_feedback": "未解决反馈Z",
                "work_orders": [],
            }, ensure_ascii=False), source="system",
        )
        await board.write(
            "facts", "company:profile", "公司资料",
            detail=json.dumps({
                "template": "asr_transcribe",
                "company_name": "转写公司",
                "mission": "完成音频转写",
            }, ensure_ascii=False), source="system",
        )
        from backend.core.project_resources import replace_resources

        await replace_resources(store.db, "project-a", [{
            "key": "ASR_API_KEY", "value": "very-secret-value",
            "note": "转写服务密钥",
        }])

        class RuntimeStub:
            project_id = "project-a"
            blackboard = board
            chat_history = []
            product = None

            class PM:
                db = store.db

            project_manager = PM()

        assembler = PromptAssembler(RuntimeStub())
        first = await assembler.assemble(
            execution_id="exec-1", kind="coordinator", trigger="user_message",
            input_text="请帮我转写音频",
        )
        second = await assembler.assemble(
            execution_id="exec-2", kind="coordinator", trigger="user_message",
            input_text="不同需求",
        )
        assert first.messages[0]["content"] == second.messages[0]["content"]
        stable = first.messages[0]["content"]
        assert "## 【系统规则】" in stable
        assert "## 【协调规则】" in stable
        assert "## 【回复格式】" in stable
        assert "## 【公司标准流程】" in stable
        assert "## 【转写任务规则】" not in stable
        assert "prompt:role:transcribe" in first.messages[1]["content"]
        dynamic = first.messages[1]["content"]
        assert "ASR_API_KEY" in dynamic and "转写服务密钥" in dynamic
        assert "very-secret-value" not in json.dumps(first.messages, ensure_ascii=False)
        assert "原始目标X" in dynamic and "当前需求Y" in dynamic
        assert "未解决反馈Z" in dynamic
        assert "prompt_entry_ids" not in first.messages[0]
        assert first.prompt_keys
        assert first.prompt_entry_ids

        recovery = await assembler.assemble(
            execution_id="exec-3", kind="coordinator", trigger="recovery",
            input_text="",
        )
        assert "黑板里的恢复指令ABC" in recovery.messages[-1]["content"]
    finally:
        await store.close()


async def test_task_assembly_uses_prompt_keys_without_history_and_rebuilds_loop(tmp_path, fake_llm):
    """任务步骤按 prompt_key 选片段、不带会话历史；循环历史来自黑板 outputs。"""
    async with running_project(tmp_path, template="asr_transcribe") as service:
        runtime = service.runtime
        runtime.chat_history = []
        await runtime._record_user_msg("不应进入任务上下文的历史", "group")
        published = await runtime.program.tasks.publish(
            title="转写", description="处理 uploads/a.wav", prompt_key="prompt:role:transcribe",
            source="model",
        )
        task_id = published["task"]["id"]

        async def delivered():
            task = await runtime.program.tasks.get(task_id)
            return task if task["status"] == "delivered" else None

        await wait_for(delivered)
        outputs = await runtime.blackboard.read_details(
            block="outputs", viewer_role="platform",
        )
        task_outputs = [
            json.loads(row["detail"]) for row in outputs
            if json.loads(row["detail"]).get("trigger_type") == "task_ready"
            or json.loads(row["detail"]).get("kind") in ("llm", "tool", "program")
        ]
        assert any(item.get("kind") == "llm" for item in task_outputs)
        task_calls = [
            call for call in fake_llm.calls
            if "处理 uploads/a.wav" in json.dumps(call["messages"], ensure_ascii=False)
        ]
        messages = task_calls[0]["messages"]
        text = json.dumps(messages, ensure_ascii=False)
        assert "## 【转写任务规则】" in text
        assert "## 【任务交付规则】" in text
        assert "不应进入任务上下文的历史" not in text
        assert next(m for m in messages if m["role"] == "user")["content"].count("当前任务") == 1


async def test_prompt_update_changes_next_assembly_and_preserves_history(tmp_path, fake_llm):
    """更新提示词片段后下一次调用立即使用新内容，旧版本保留在黑板历史中。"""
    async with running_project(tmp_path, template="asr_transcribe") as service:
        runtime = service.runtime
        updated = await runtime.prompt_store.update(
            key="prompt:role:transcribe",
            content="新转写规则XYZ",
            reason="根据经验调整",
            source_execution_id="exec-test",
        )
        assert updated["success"] is True
        task = await runtime.program.tasks.publish(
            title="验证新规则", description="读取规则", prompt_key="prompt:role:transcribe",
            source="model",
        )
        task_id = task["task"]["id"]

        async def delivered():
            current = await runtime.program.tasks.get(task_id)
            return current if current["status"] == "delivered" else None

        await wait_for(delivered)
        task_call = next(
            call for call in fake_llm.calls
            if "读取规则" in json.dumps(call["messages"], ensure_ascii=False)
        )
        assert "新转写规则XYZ" in json.dumps(task_call["messages"], ensure_ascii=False)
        rows = await runtime.blackboard.read(block="prompts", key="prompt:role:transcribe", status=None)
        assert len(rows) == 2
        assert {row["status"] for row in rows} == {"active", "superseded"}
        activity = await service.get_activity(type="prompt_updated")
        assert activity["total"] == 1
        assert activity["items"][0]["actor"] == "program"
        missing = await runtime.prompt_store.update(
            key="prompt:role:missing", content="x", reason="y",
        )
        assert missing["success"] is False