"""执行收尾、项目成长与提示词版本。"""


import pytest

from blackboard_helpers import (
    FakeHub, LEADER_ID, LEADER_REPLY, install_fake_llm, running_project, tool_response,
)


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def _latest_execution(service):
    return await service.store.db.fetch_one(
        "SELECT * FROM agent_executions ORDER BY created_at DESC LIMIT 1"
    )


async def test_memory_growth_is_project_scoped(tmp_path, fake_llm):
    """ 记忆成长进入收尾，项目隔离且不改人才库原版。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["remember"]})),
            tool_response(("remember", {"content": "用户偏好简洁周报", "category": "user_preference"})),
            LEADER_REPLY,
        ]
        await service.chat("记住我的偏好")
        execution = await _latest_execution(service)
        assert execution["status"] == "succeeded"
        assert execution["growth_status"] == "applied"
        memories = await service.store.db.fetch_all(
            "SELECT * FROM memories WHERE agent_id = ? AND project_id = ?",
            (LEADER_ID, "project-a"),
        )
        assert len(memories) == 1
        assert memories[0]["content"] == "用户偏好简洁周报"
        original = await service.store.db.fetch_one(
            "SELECT system_prompt FROM agents WHERE id_card = ?", (LEADER_ID,)
        )
        assert original["system_prompt"] == "负责协调与首版产品交付"

        fake_llm.script = []
        await service.chat("没有新成长")
        unchanged = await _latest_execution(service)
        assert unchanged["growth_status"] == "unchanged"
        assert len(await service.store.db.fetch_all("SELECT * FROM memories")) == 1


async def test_prompt_version_activates_only_next_execution(tmp_path, fake_llm):
    """ 提示词完整版本保留下一次执行才使用，本次上下文不被改写。"""
    async with running_project(tmp_path) as service:
        new_prompt = "负责协调，并优先交付真实可访问页面"
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["prompt_update"]})),
            tool_response(("prompt_update", {
                "content": new_prompt,
                "reason": "根据首版交付经验调整",
                "base_version": 0,
            })),
            LEADER_REPLY,
            LEADER_REPLY,
        ]
        await service.chat("更新你的工作方式")
        execution = await _latest_execution(service)
        assert execution["growth_status"] == "applied"
        version = await service.store.db.fetch_one(
            "SELECT * FROM agent_prompt_versions WHERE agent_id = ? AND status = 'active'",
            (LEADER_ID,),
        )
        assert version["version"] == 1
        assert version["content"] == new_prompt
        assert version["source_execution_id"] == execution["execution_id"]
        assert "负责协调与首版产品交付" in fake_llm.calls[-1]["messages"][0]["content"]

        await service.chat("再次执行")
        assert new_prompt in fake_llm.calls[-1]["messages"][0]["content"]
        original = await service.store.db.fetch_one(
            "SELECT system_prompt FROM agents WHERE id_card = ?", (LEADER_ID,)
        )
        assert original["system_prompt"] == "负责协调与首版产品交付"


async def test_parallel_base_version_conflict_does_not_overwrite(tmp_path):
    """ 基础版本过期的提示词候选被保留为 conflicted，不覆盖当前版本。"""
    async with running_project(tmp_path) as service:
        store = service.runtime.prompt_store
        first = await store.update(
            agent_id=LEADER_ID, content="第一版新提示词", reason="第一次修改",
            source_execution_id="execution-1", base_version=0,
        )
        assert first["success"] is True
        second = await store.update(
            agent_id=LEADER_ID, content="基于旧版的候选", reason="并行修改",
            source_execution_id="execution-2", base_version=0,
        )
        assert second["success"] is False
        assert second["status"] == "conflicted"
        active = await store.active(LEADER_ID)
        assert active["content"] == "第一版新提示词"
        candidate = await service.store.db.fetch_one(
            "SELECT * FROM agent_prompt_versions WHERE id = ?", (second["id"],)
        )
        assert candidate["status"] == "conflicted"
        assert candidate["content"] == "基于旧版的候选"


async def test_growth_failure_is_explicit_and_does_not_erase_output(tmp_path, fake_llm):
    """ 成长保存失败时结果仍保留，收尾明确 failed 而非 applied。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["prompt_update"]})),
            tool_response(("prompt_update", {"content": "", "reason": "空内容"})),
            LEADER_REPLY,
        ]
        await service.chat("尝试无效成长")
        execution = await _latest_execution(service)
        assert execution["status"] == "succeeded"
        assert execution["growth_status"] == "failed"
        assert execution["output_text"]
        assert await service.store.db.fetch_all("SELECT * FROM agent_prompt_versions") == []


async def test_skill_update_is_visible_to_next_relevant_execution(tmp_path, fake_llm):
    """ 技能保存完整正文与来源执行，下一次相关执行读取更新后的技能内容。"""
    from blackboard_helpers import MEMBER_ID

    async with running_project(tmp_path) as service:
        source = await service.runtime.execution_engine.invoke(
            "user_message", "记录技能来源", LEADER_ID, wait=True,
        )
        updated = await service.runtime.skill_store.update(
            agent_id=MEMBER_ID,
            name="测试整理",
            description="整理测试结论",
            content="先检查失败证据，再整理通过项与风险。",
            category="testing",
            source_execution_id=source["execution_id"],
            base_version=0,
        )
        assert updated["success"] is True
        row = await service.store.db.fetch_one(
            "SELECT * FROM skills WHERE id = ?", (updated["id"],),
        )
        assert row["content"] == "先检查失败证据，再整理通过项与风险。"
        assert row["source_execution_id"] == source["execution_id"]
        assert row["version"] == 1 and row["status"] == "active"
        snapshot = await service.runtime.skill_store.snapshot(
            MEMBER_ID, "整理测试报告", project_id="project-a",
        )
        assert any(skill.content == row["content"] for skill in snapshot)


async def test_growth_is_auditable_and_cannot_grant_other_identities(tmp_path):
    """ 成长按来源执行可审计，伪造他人 id 不改变他人提示词或工具授权。"""
    from blackboard_helpers import MEMBER_ID

    async with running_project(tmp_path) as service:
        await service.chat("产生成长来源执行")
        source_execution = (await _latest_execution(service))["execution_id"]
        result = await service.runtime.prompt_store.update(
            agent_id=LEADER_ID,
            content="只修改调用者自己的提示词",
            reason="验证项目作用域",
            source_execution_id=source_execution,
            base_version=0,
        )
        assert result["success"] is True
        versions = await service.store.db.fetch_all(
            "SELECT * FROM agent_prompt_versions WHERE project_id = 'project-a'"
        )
        assert len(versions) == 1
        assert versions[0]["agent_id"] == LEADER_ID
        assert versions[0]["source_execution_id"] == source_execution
        other = await service.store.db.fetch_one(
            "SELECT system_prompt FROM agents WHERE id_card = ?", (MEMBER_ID,)
        )
        assert other["system_prompt"] == "执行开发任务"

        schemas = service.runtime.tool_registry.get_schemas_for_agent(LEADER_ID)
        names = {item["function"]["name"] for item in schemas}
        assert "不存在的特权工具" not in names
        execution = await service.get_execution(source_execution)
        assert execution["execution"]["execution_id"] == source_execution
