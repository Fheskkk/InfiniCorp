"""架构中立的按事件上下文与 Leader 对话恢复。"""

import asyncio
import json

import pytest

from blackboard_helpers import (
    FakeHub, LEADER_ID, MEMBER_ID, install_fake_llm, running_project, wait_for,
)


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def _position_id(service):
    row = await service.store.db.fetch_one(
        "SELECT id FROM project_positions WHERE project_id = ? AND title = '开发工程师'",
        ("project-a",),
    )
    return row["id"]


async def test_goal_and_product_state_survive_history_window(tmp_path, fake_llm):
    """ 原始目标独立持久保存，当前需求与产品状态不随历史窗口丢失。"""
    async with running_project(tmp_path) as service:
        await service.chat("原始目标：制作团队周报网站")
        for index in range(12):
            await service.chat(f"中间需求-{index}")
        await service.chat("当前有效需求：增加可访问首页")
        messages = fake_llm.calls[-1]["messages"]
        assert messages[0]["role"] == "system"
        stable = messages[0]["content"]
        assert "负责协调与首版产品交付" in stable
        for forbidden in ("黑板协作协议", "read_blackboard", "write_blackboard", "认领租约", "宿主路径"):
            assert forbidden not in stable
        text = json.dumps(messages, ensure_ascii=False)
        assert "原始目标：制作团队周报网站" in text
        assert "当前有效需求：增加可访问首页" in text
        assert "中间需求-11" in text
        assert "/products/project-a/" in text
        assert "not_configured" in text
        state_entries = await service.runtime.blackboard.read(block="facts", key="project:conversation")
        detail = await service.runtime.blackboard.read_detail(state_entries[0]["id"])
        state = json.loads(detail["detail"])
        assert state["original_goal"] == "原始目标：制作团队周报网站"
        assert state["current_need"] == "当前有效需求：增加可访问首页"


async def test_agent_context_does_not_expose_outside_addresses(tmp_path, fake_llm):
    """ 容器内智能体看不到平台对外的访问地址，产品入口由平台统一展示而不是交给智能体转告 """
    async with running_project(tmp_path) as service:
        await service.chat("说明当前产品状态")
        text = json.dumps(fake_llm.calls[-1]["messages"], ensure_ascii=False)
        assert "/products/project-a/" in text
        for forbidden in ("http://localhost", "http://host.docker.internal", "127.0.0.1"):
            assert forbidden not in text, f"容器内智能体上下文不应包含平台对外地址: {forbidden}"
        assert "http://" not in json.dumps(service.runtime.product.info(), ensure_ascii=False)


async def test_new_execution_after_restart_recovers_conversation(tmp_path, fake_llm):
    """ 服务重启后的新 Leader 执行仍能读取历史对话与未解决反馈。"""
    from backend.core.project_service import ProjectService
    from blackboard_helpers import seed_project

    await seed_project(tmp_path)
    first = ProjectService("project-a", data_root=tmp_path)
    await first.start()
    await first.chat("请保留这个用户反馈")
    await first.stop()
    second = ProjectService("project-a", data_root=tmp_path)
    await second.start()
    try:
        await second.chat("继续处理")
        text = json.dumps(fake_llm.calls[-1]["messages"], ensure_ascii=False)
        assert "请保留这个用户反馈" in text
        assert "继续处理" in text
    finally:
        await second.stop()


async def test_parallel_task_contexts_do_not_leak_each_other_or_user_chat(tmp_path, fake_llm):
    """ 并行成员任务只含本岗位、本任务与相关尝试，不混用户对话、原始黑板摘要或其他任务。"""
    async with running_project(tmp_path) as service:
        await service.chat("用户私密背景不应进入普通任务")
        position_id = await _position_id(service)
        gate = asyncio.Event()
        fake_llm.gate = gate
        first = await service.runtime.execution_engine.blackboard_tasks.publish(
            title="任务甲", description="实现甲页面", position_id=position_id,
        )
        second = await service.runtime.execution_engine.blackboard_tasks.publish(
            title="任务乙", description="实现乙页面", position_id=position_id,
        )
        first_id = first["task"]["id"]
        second_id = second["task"]["id"]

        async def task_calls_present():
            return first_id in json.dumps(fake_llm.calls) and second_id in json.dumps(fake_llm.calls)
        await wait_for(task_calls_present)
        member_calls = [
            call for call in fake_llm.calls
            if first_id in json.dumps(call["messages"]) or second_id in json.dumps(call["messages"])
        ]
        assert len(member_calls) == 2
        for call in member_calls:
            text = json.dumps(call["messages"], ensure_ascii=False)
            assert "用户私密背景不应进入普通任务" not in text
            assert "实现项目功能" in text  # 当前岗位职责按次注入
            assert "项目工作区" in text
            assert "[tasks/" not in text and "[claims/" not in text
            if first_id in text:
                assert second_id not in text
                assert "实现甲页面" in text
                assert "实现乙页面" not in text
            else:
                assert first_id not in text
                assert "实现乙页面" in text
                assert "实现甲页面" not in text
        gate.set()
        async def delivered():
            tasks = await service.runtime.execution_engine.blackboard_tasks.list()
            return tasks if all(task["status"] == "delivered" for task in tasks) else None
        await wait_for(delivered)


async def test_skill_content_is_relevant_snapshot_not_only_a_name(tmp_path, fake_llm):
    """ 相关 skills 正文进入执行快照，学习技能不自动附带系统工具。"""
    from backend.models.knowledge import Skill

    async with running_project(tmp_path) as service:
        skill = Skill(
            id="weekly-report-skill", agent_id=MEMBER_ID, name="周报整理",
            description="整理团队周报", content="先核对本周事实，再按进展、风险和下周计划组织内容。",
        )
        await service.runtime.knowledge_store.save_skill(skill, project_id="project-a")
        position_id = await _position_id(service)
        await service.runtime.execution_engine.blackboard_tasks.publish(
            title="团队周报", description="整理本周团队周报", position_id=position_id,
        )
        async def skill_visible():
            for call in fake_llm.calls:
                text = json.dumps(call["messages"], ensure_ascii=False)
                if "整理本周团队周报" in text and "先核对本周事实" in text:
                    return call
            return None
        call = await wait_for(skill_visible)
        text = json.dumps(call["messages"], ensure_ascii=False)
        assert "weekly-report-skill" not in call["messages"][0]["content"] or "周报整理" in text
        assert "capability_request" in {item["function"]["name"] for item in call["tools"]}
        assert "shell_exec" not in {item["function"]["name"] for item in call["tools"]}


async def test_history_attachments_restore_relative_workspace_metadata(tmp_path, fake_llm):
    """ 历史附件在新执行中恢复名称、大小和项目相对路径，不暴露宿主路径。"""
    async with running_project(tmp_path) as service:
        upload = service.store.workspace_dir / "uploads" / "requirements.txt"
        upload.parent.mkdir(parents=True, exist_ok=True)
        upload.write_text("首页需要展示周报", encoding="utf-8")
        await service.chat("请阅读附件", attachments=[{
            "path": "uploads/requirements.txt", "name": "requirements.txt", "size": upload.stat().st_size,
        }])
        await service.chat("继续处理刚才的附件")
        text = json.dumps(fake_llm.calls[-1]["messages"], ensure_ascii=False)
        assert "requirements.txt" in text
        assert "uploads/requirements.txt" in text
        assert str(upload.stat().st_size) in text
        assert str(service.store.workspace_dir) not in text


async def test_missing_required_task_context_fails_before_model_call(tmp_path, fake_llm):
    """ 必要任务上下文缺失以 context_unavailable 失败，不发送模型请求。"""
    async with running_project(tmp_path) as service:
        engine = service.runtime.execution_engine
        before = len(fake_llm.calls)
        result = await engine.invoke(
            "task_ready", "不存在的任务", MEMBER_ID,
            metadata={"task_id": "missing-task", "claim_id": "missing-claim", "attempt": 1}, wait=True,
        )
        assert result["error"]
        execution = await engine.get_execution(result["execution_id"])
        assert execution["status"] == "failed"
        assert "context_unavailable" in execution["error"]
        assert len(fake_llm.calls) == before


async def test_private_and_platform_facts_never_enter_member_context(tmp_path, fake_llm):
    """ 任务相关资料在进入成员上下文前完成权限过滤，私有与平台秘密不泄漏。"""
    async with running_project(tmp_path) as service:
        engine = service.runtime.execution_engine
        engine.started = False
        position_id = await _position_id(service)
        published = await engine.blackboard_tasks.publish(
            title="权限过滤任务", description="只能读取授权资料", position_id=position_id,
        )
        task_id = published["task"]["id"]
        await service.runtime.blackboard.write(
            "facts", f"task:{task_id}:private", "其他成员私有秘密",
            source=LEADER_ID, visibility="agent_private", owner_agent_id=LEADER_ID,
        )
        await service.runtime.blackboard.write(
            "facts", f"task:{task_id}:platform", "平台内部秘密",
            source="system", visibility="platform",
        )
        engine.started = True
        await engine.blackboard_tasks.schedule_ready()
        async def task_call():
            for call in fake_llm.calls:
                if task_id in json.dumps(call["messages"], ensure_ascii=False):
                    return call
            return None
        call = await wait_for(task_call)
        text = json.dumps(call["messages"], ensure_ascii=False)
        assert "其他成员私有秘密" not in text
        assert "平台内部秘密" not in text
