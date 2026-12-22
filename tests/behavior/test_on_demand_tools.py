"""系统工具按需、按权限装载与调用。"""

import json

import pytest

from blackboard_helpers import (
    FakeHub, LEADER_REPLY, install_fake_llm, running_project, tool_response,
)

@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub

def _names(call):
    return {item["function"]["name"] for item in call["tools"]}

async def test_capability_is_loaded_only_for_current_execution(tmp_path, fake_llm):
    """ 普通执行先发现能力，下一次请求才追加工具且不带全量工具。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["file_write"]})),
            tool_response(("file_write", {"path": "result.txt", "content": "按需加载成功"})),
            LEADER_REPLY,
        ]
        await service.chat("需要写入一个结果文件")
        assert _names(fake_llm.calls[0]) == {"capability_request"}
        assert "file_write" in _names(fake_llm.calls[1])
        assert "shell_exec" not in _names(fake_llm.calls[1])
        assert "product_service" not in _names(fake_llm.calls[1])
        assert not {"bb_read", "bb_write"} & _names(fake_llm.calls[1])
        assert (service.store.workspace_dir / "result.txt").read_text(encoding="utf-8") == "按需加载成功"
        loaded = fake_llm.calls[0]["tools"][0]["function"]
        assert loaded["name"] == "capability_request"
        stable = json.dumps(fake_llm.calls[0]["messages"][0], ensure_ascii=False)
        assert '"parameters"' not in stable
        assert "read_blackboard" not in stable
        await service.chat("下一次执行重新计算")
        assert _names(fake_llm.calls[-1]) == {"capability_request"}

async def test_unauthorized_capability_is_hidden_and_denied(tmp_path, fake_llm):
    """ 未授权工具申请与直接调用都 capability_denied，且不产生副作用。"""
    async with running_project(tmp_path) as service:
        service.runtime.tool_registry.get("shell_exec").allowed_agents = ["another-agent"]
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["shell_exec"]})),
            tool_response(("shell_exec", {"command": "touch denied.txt"})),
            LEADER_REPLY,
        ]
        await service.chat("尝试越权执行命令")
        text = json.dumps(fake_llm.calls, ensure_ascii=False)
        assert "capability_denied" in text
        assert not (service.store.workspace_dir / "denied.txt").exists()
        for call in fake_llm.calls:
            assert "shell_exec" not in _names(call)

async def test_authorized_but_not_loaded_cannot_bypass_discovery(tmp_path, fake_llm):
    """ 已授权但未装载的工具返回 capability_not_loaded，不能绕过发现流程。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("file_write", {"path": "bypass.txt", "content": "不应写入"})),
            LEADER_REPLY,
        ]
        await service.chat("绕过能力申请")
        assert "capability_not_loaded" in json.dumps(fake_llm.calls, ensure_ascii=False)
        assert not (service.store.workspace_dir / "bypass.txt").exists()

async def test_product_slice_has_minimal_tools_and_host_writes_delivery(tmp_path, fake_llm):
    """ 手动发布的产品切片任务获得最小实现工具，不加载黑板与招聘工具。"""
    from blackboard_helpers import wait_for

    async with running_project(tmp_path, with_member=False) as service:
        leader_position = await service.store.db.fetch_one(
            "SELECT id FROM project_positions WHERE project_id = ? AND is_leader = 1",
            ("project-a",),
        )

        def responder(messages):
            text = json.dumps(messages, ensure_ascii=False)
            if "用户第一个明确需求" not in text:
                return LEADER_REPLY
            step = sum(
                len(message.get("tool_calls", []))
                for message in messages if message["role"] == "assistant"
            )
            if step == 0:
                return tool_response(("file_write", {"path": "index.html", "content": "<h1>最小页面</h1>"}))
            return "页面文件已经完成，但本测试不启动产品"

        fake_llm.responder = responder
        await service.runtime.execution_engine.blackboard_tasks.publish(
            title="首个可访问产品：测试网站",
            description="用户第一个明确需求：制作一个测试网站",
            position_id=leader_position["id"],
            source="test",
            task_type="product_slice",
        )

        async def has_product_call():
            return any(
                "用户第一个明确需求" in json.dumps(call["messages"], ensure_ascii=False)
                for call in fake_llm.calls
            )

        await wait_for(has_product_call)
        product_calls = [
            call for call in fake_llm.calls
            if "用户第一个明确需求" in json.dumps(call["messages"], ensure_ascii=False)
        ]
        assert product_calls
        names = _names(product_calls[0])
        assert {"file_read", "file_write", "file_list", "shell_exec", "product_service"} <= names
        assert not {"bb_read", "bb_write", "position_create", "member_hire"} & names

async def test_skill_growth_does_not_change_tool_permission_snapshot(tmp_path, fake_llm):
    """ 学习技能不扩大权限，执行期间授权变化只影响后续执行，技能正文仍保留。"""
    from backend.models.knowledge import Skill

    async with running_project(tmp_path) as service:
        store = service.runtime.knowledge_store
        await store.save_skill(Skill(
            id="skill-snapshot", agent_id=service.runtime.leader_id_card,
            name="文件整理", description="整理项目文件", content="先列文件，再按任务整理。",
        ), project_id="project-a")
        def responder(messages):
            steps = sum(
                len(message.get("tool_calls", []))
                for message in messages if message["role"] == "assistant"
            )
            if steps == 0:
                # 首次模型请求已经固定权限快照；此处改变只应影响后续执行。
                service.runtime.tool_registry.get("file_list").allowed_agents = ["another-agent"]
                return tool_response(("capability_request", {"capabilities": ["file_list"]}))
            return LEADER_REPLY

        fake_llm.responder = responder
        await service.chat("执行期间验证权限快照")
        assert "file_list" in _names(fake_llm.calls[1])
        fake_llm.responder = None
        await service.chat("后续执行应用新权限")
        denied = service.runtime.execution_engine.tool_broker.request(
            "leader-preview", service.runtime.leader_id_card, ["file_list"],
        )
        assert denied["success"] is False
        assert denied["error"] == "capability_denied"
        skills = await store.list_skills(service.runtime.leader_id_card, project_id="project-a")
        assert any(skill.content == "先列文件，再按任务整理。" for skill in skills)


async def test_capability_request_lists_names_and_grants_partial_matches(tmp_path, fake_llm):
    """ Leader 能看到可申请能力名称；一次申请里有名字不合法时，合法能力仍能加载。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {
                "capabilities": [
                    "file_read", "file_list", "task_list", "member_status",
                    "blackboard_read", "product_health",
                ],
                "query": "读取当前项目工作区文件、任务清单与成员岗位状态，并检查产品健康状态",
            })),
            tool_response(("file_list", {"path": "."})),
            LEADER_REPLY,
        ]
        await service.chat("查看项目文件、任务清单和健康状态")

        request_schema = fake_llm.calls[0]["tools"][0]["function"]
        assert request_schema["name"] == "capability_request"
        assert "当前可申请能力" in request_schema["description"]
        assert "file_read" in request_schema["description"]
        assert "product_service" in request_schema["description"]

        first_names = _names(fake_llm.calls[1])
        assert {"file_read", "file_list", "task_list", "position_list", "product_service"} <= first_names
        assert not {"bb_read", "bb_write", "shell_exec", "member_hire"} & first_names

        capability_results = [
            json.loads(message["content"])
            for message in fake_llm.calls[1]["messages"]
            if message.get("role") == "tool"
        ]
        assert capability_results, "缺少能力申请的返回结果"
        result = capability_results[0]
        assert result["success"] is True, result
        assert {"file_read", "task_list", "position_list", "product_service"} <= set(result["loaded"])
        assert "blackboard_read" in result["denied"]

        tool_results = [
            message["content"]
            for message in fake_llm.calls[2]["messages"]
            if message.get("role") == "tool"
        ]
        assert len(tool_results) == 2
        assert "capability_denied" not in tool_results[-1]
        assert "capability_not_loaded" not in tool_results[-1]


async def test_chinese_query_loads_matching_tools_without_loading_everything(tmp_path, fake_llm):
    """ 只写中文需求也能申请到对应能力，不会因为常见字而把无关工具全打开。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {
                "query": (
                    "读取当前项目工作区文件（README.md、docs/、data/），"
                    "并检查产品 /products/project-a/api/health 的运行与健康状态"
                ),
            })),
            LEADER_REPLY,
        ]
        await service.chat("查看工作区文件并确认健康状态")

        second_names = _names(fake_llm.calls[1])
        assert second_names == {
            "capability_request", "file_read", "file_list", "product_service",
        }, second_names
        capability_results = [
            json.loads(message["content"])
            for message in fake_llm.calls[1]["messages"]
            if message.get("role") == "tool"
        ]
        assert capability_results[0]["success"] is True, capability_results
        assert set(capability_results[0]["loaded"]) == {
            "file_read", "file_list", "product_service",
        }


async def test_unmatched_capability_request_returns_available_names(tmp_path, fake_llm):
    """ 申请的能力全部对不上时，Leader 会拿到当前可申请的能力名称；未授权能力不在其中。"""
    async with running_project(tmp_path) as service:
        service.runtime.tool_registry.get("shell_exec").allowed_agents = ["another-agent"]
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["完全不存在的能力"]})),
            LEADER_REPLY,
        ]
        await service.chat("申请一个不存在的能力")

        schema_text = fake_llm.calls[0]["tools"][0]["function"]["description"]
        assert "file_read" in schema_text
        assert "shell_exec" not in schema_text
        result = next(
            json.loads(message["content"])
            for message in fake_llm.calls[1]["messages"]
            if message.get("role") == "tool"
        )
        assert result["success"] is False, result
        assert result["error"] == "capability_denied"
        assert result["denied"] == ["完全不存在的能力"]
        assert {"file_read", "file_list", "task_list"} <= set(result["available"]), result
        assert "shell_exec" not in result["available"]
        assert _names(fake_llm.calls[1]) == {"capability_request"}


async def test_partial_grant_never_exposes_unauthorized_tool(tmp_path, fake_llm):
    """ 申请里混入未授权能力时，只加载已授权部分，未授权工具仍不可见、不可调用。"""
    async with running_project(tmp_path) as service:
        service.runtime.tool_registry.get("shell_exec").allowed_agents = ["another-agent"]
        fake_llm.script = [
            tool_response(("capability_request", {
                "capabilities": ["文件读取", "shell_exec"],
                "query": "读取文件并执行命令",
            })),
            tool_response(("shell_exec", {"command": "touch denied.txt"})),
            LEADER_REPLY,
        ]
        await service.chat("读取文件并尝试执行命令")

        first_names = _names(fake_llm.calls[1])
        assert "file_read" in first_names
        assert "shell_exec" not in first_names
        capability_result = next(
            json.loads(message["content"])
            for message in fake_llm.calls[1]["messages"]
            if message.get("role") == "tool"
        )
        assert capability_result["success"] is True, capability_result
        assert "file_read" in capability_result["loaded"]
        assert "shell_exec" in capability_result["denied"]
        tool_results = [
            message["content"]
            for message in fake_llm.calls[2]["messages"]
            if message.get("role") == "tool"
        ]
        assert "capability_denied" in tool_results[-1]
        assert not (service.store.workspace_dir / "denied.txt").exists()


async def test_descriptive_query_does_not_widen_an_exact_request(tmp_path, fake_llm):
    """ 已经写准能力名称时，顺带写的一句说明不会多加载别的能力（例如“完成项目”）"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {
                "capabilities": ["task_list"],
                "query": "检查项目完成情况和任务进度，并为提示词模板编写文件",
            })),
            LEADER_REPLY,
        ]
        await service.chat("看一下任务进度")
        result = next(
            json.loads(message["content"])
            for message in fake_llm.calls[1]["messages"]
            if message.get("role") == "tool"
        )
        assert result["loaded"] == ["task_list"], result
        names = _names(fake_llm.calls[1])
        assert not {"complete_project", "prompt_update", "file_write"} & names


async def test_sentence_request_loads_only_view_capabilities_and_says_how_to_get_the_rest(tmp_path, fake_llm):
    """ 只写一句话需求时只会加载查看类能力，并告诉 Leader 需要改动类能力时写准确名称"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"query": "创建一个前端开发岗位，并招聘一名工程师"})),
            tool_response(("capability_request", {"capabilities": ["position_create", "member_hire"]})),
            LEADER_REPLY,
        ]
        await service.chat("建一个岗位并招人")
        first = next(
            json.loads(message["content"])
            for message in fake_llm.calls[1]["messages"]
            if message.get("role") == "tool"
        )
        assert first["success"] is True, first
        assert first["loaded"] == ["position_list"], first
        assert "position_create" in first["available"] and "member_hire" in first["available"]
        assert "capabilities" in first["note"]
        assert not {"position_create", "member_hire"} & _names(fake_llm.calls[1])

        second = _names(fake_llm.calls[2])
        assert {"position_create", "member_hire", "position_list"} <= second, "写准确名称后可以加载"


async def test_nothing_matches_means_denied_with_the_list_of_available_names(tmp_path, fake_llm):
    """ 一句话里没有任何可对应的能力时，明确告知被拒绝并列出还能申请的能力名称"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"query": "招聘一名新同事"})),
            LEADER_REPLY,
        ]
        await service.chat("需要人手")
        result = next(
            json.loads(message["content"])
            for message in fake_llm.calls[1]["messages"]
            if message.get("role") == "tool"
        )
        assert result["success"] is False and result["error"] == "capability_denied", result
        assert "member_hire" in result["available"]
        assert "available" in result["message"], "要说清楚这是名称没对上，不是权限问题"
        assert _names(fake_llm.calls[1]) == {"capability_request"}


async def test_query_fills_in_what_unrecognized_capability_names_missed(tmp_path, fake_llm):
    """ 能力名里有写错的，也还能靠同一句话里的说明补上查看类能力，Leader 不会因为一个错名字什么都读不了"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {
                "capabilities": ["workspace_read", "task_list_read", "member_status_read", "blackboard_read"],
                "query": "读取当前项目工作区文件列表、任务清单、成员状态与黑板产出，以核查是否有待推进的工作",
            })),
            LEADER_REPLY,
        ]
        await service.chat("看一下项目现状")
        result = next(
            json.loads(message["content"])
            for message in fake_llm.calls[1]["messages"]
            if message.get("role") == "tool"
        )
        assert result["success"] is True, result
        assert {"task_list", "position_list", "file_list"} <= set(result["loaded"]), result
        assert {"workspace_read", "blackboard_read"} <= set(result["denied"]), result
        assert "note" in result and "available" in result, "用文字补全时要说明还能申请什么"


async def test_tool_names_mentioned_in_prose_do_not_load_tools_that_change_things(tmp_path, fake_llm):
    """ 一句话里随口提到 shell_exec、complete_project 之类的名字（甚至是“不要用”）不会把它们加载出来"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"query": "不要使用 shell_exec，只读取任务清单"})),
            tool_response(("capability_request", {"query": "检查项目完成情况，是否满足 complete_project 的条件"})),
            LEADER_REPLY,
        ]
        await service.chat("先看看任务")
        names = _names(fake_llm.calls[-1])
        assert "task_list" in names
        assert not {"shell_exec", "complete_project"} & names, names


async def test_comma_separated_capability_string_is_understood(tmp_path, fake_llm):
    """ 把多个能力名写成一个逗号分隔的字符串也能正确加载"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": "file_read, file_write"})),
            LEADER_REPLY,
        ]
        await service.chat("需要读写文件")
        assert {"file_read", "file_write"} <= _names(fake_llm.calls[1])


@pytest.mark.unit
@pytest.mark.parametrize("request_args", [
    {"capabilities": ["shell_exec"]},
    {"capabilities": ["执行命令"]},
    {"capabilities": ["招聘"]},
    {"capabilities": ["完成项目"]},
    {"capabilities": ["读取文件并执行命令"]},
    {"capabilities": "file_read, shell_exec"},
    {"query": "运行命令执行脚本，并招聘一名工程师"},
    {"query": "检查是否满足 complete_project 的条件"},
])
def test_unauthorized_capabilities_are_never_loaded_by_any_wording(request_args):
    """ 没有授权的能力，不管用准确名称、中文叫法、一句话还是逗号分隔的字符串，都不会被加载或在清单里露出"""
    from backend.core.tool_broker import ExecutionToolBroker

    names = ("file_read", "file_list", "file_write", "task_list")  # 普通成员：没有命令、招聘、完成项目
    allowed = {
        name: {"type": "function", "function": {"name": name, "description": f"{name} 说明"}}
        for name in names
    }
    broker = ExecutionToolBroker(runtime=None)
    broker._allowed["member"] = allowed
    broker._loaded["member"] = set()
    result = broker.request("member", "agent", request_args.get("capabilities", []), request_args.get("query", ""))
    unauthorized = {"shell_exec", "member_hire", "complete_project"}
    mentioned = set(result.get("loaded", [])) | set(result.get("already_loaded", [])) | set(result.get("available", []))
    assert not unauthorized & mentioned, result
    assert not unauthorized & {item["function"]["name"] for item in broker.schemas("member")}
    description = broker.schemas("member")[0]["function"]["description"]
    assert not any(name in description for name in unauthorized), "能力申请说明里不能出现没授权的能力"
