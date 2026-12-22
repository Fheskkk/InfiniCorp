"""按步骤类型授权与按需装载工具（协调 / 任务）。"""

import json

import pytest

from blackboard_helpers import (
    COMPANY_REPLY, FakeHub, install_fake_llm, running_project, tool_response, wait_for,
)


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


def _names(call):
    return {item["function"]["name"] for item in call["tools"]}


async def _wait_delivered(service, task_id):
    async def check():
        task = await service.runtime.program.tasks.get(task_id)
        active = await service.store.db.fetch_one(
            "SELECT COUNT(*) AS n FROM work_executions WHERE status IN ('queued', 'running')"
        )
        if task and task["status"] in ("delivered", "failed") and active and active["n"] == 0:
            return task
        return None

    return await wait_for(check)


async def test_capability_is_loaded_only_for_current_execution(tmp_path, fake_llm):
    """执行开始时只给能力申请入口；申请后下一轮才追加工具，下一次执行重新计算。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["file_write"]})),
            tool_response(("file_write", {"path": "result.txt", "content": "按需加载成功"})),
            COMPANY_REPLY,
        ]
        await service.chat("需要写入一个结果文件")
        assert _names(fake_llm.calls[0]) == {"capability_request"}
        assert "file_write" in _names(fake_llm.calls[1])
        assert "shell_exec" not in _names(fake_llm.calls[1])
        assert "prompt_update" not in _names(fake_llm.calls[1])
        assert not {"bb_read", "bb_write"} & _names(fake_llm.calls[1])
        assert (service.store.workspace_dir / "result.txt").read_text(
            encoding="utf-8"
        ) == "按需加载成功"
        assert '"parameters"' not in json.dumps(
            fake_llm.calls[0]["messages"][0], ensure_ascii=False
        )
        await service.chat("下一次执行重新计算")
        assert _names(fake_llm.calls[-1]) == {"capability_request"}


async def test_capability_request_lists_available_and_grants_aliases(tmp_path, fake_llm):
    """能力申请说明列出当前可申请能力；准确名称与常见别名可加载，未知名被报告。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {
                "capabilities": [
                    "file_read", "file_list", "task_list", "member_status",
                    "product_health",
                ],
                "query": "读取工作区文件、任务清单并检查产品健康",
            })),
            tool_response(("file_list", {"path": "."})),
            COMPANY_REPLY,
        ]
        await service.chat("查看文件、任务与健康状态")
        description = fake_llm.calls[0]["tools"][0]["function"]["description"]
        assert "当前可申请能力" in description
        assert "file_read" in description
        assert "task_publish" in description
        assert "member_hire" not in description
        names = _names(fake_llm.calls[1])
        assert {"file_read", "file_list", "task_list", "product_service"} <= names
        assert "shell_exec" not in names
        assert "task_publish" not in names
        tool_messages = [
            json.loads(m["content"]) for m in fake_llm.calls[1]["messages"]
            if m["role"] == "tool"
        ]
        assert tool_messages
        assert tool_messages[-1]["success"] is True
        assert "denied" in tool_messages[-1]
        assert "member_status" in tool_messages[-1]["denied"]


async def test_authorized_but_not_loaded_cannot_bypass_discovery(tmp_path, fake_llm):
    """已授权工具未申请装载时直接调用返回 capability_not_loaded，且不执行。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("file_write", {"path": "bypass.txt", "content": "不应写入"})),
            COMPANY_REPLY,
        ]
        await service.chat("绕过能力申请")
        assert "capability_not_loaded" in json.dumps(fake_llm.calls, ensure_ascii=False)
        assert not (service.store.workspace_dir / "bypass.txt").exists()


async def test_task_steps_cannot_request_coordinator_tools(tmp_path, fake_llm):
    """任务步骤无权申请发布任务、更新提示词等协调工具，直接调用也被拒。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["task_publish"]})),
            tool_response(("task_publish", {"title": "不应发布"})),
            "任务结束。",
        ]
        published = await service.runtime.program.tasks.publish(
            title="受限任务", description="尝试越权工具", source="model",
        )
        task = await _wait_delivered(service, published["task"]["id"])
        assert task["status"] == "delivered"
        tasks = await service.runtime.program.tasks.list()
        assert len(tasks) == 1
        outputs = await service.runtime.blackboard.read_details(
            block="outputs", viewer_role="platform",
        )
        details = [json.loads(row["detail"]) for row in outputs]
        tool_results = [item["result"] for item in details if item.get("kind") == "tool"]
        assert any("capability_denied" in result for result in tool_results)
        task_call = next(
            call for call in fake_llm.calls
            if "尝试越权工具" in json.dumps(call["messages"], ensure_ascii=False)
        )
        assert "task_publish" not in _names(task_call)
        assert "prompt_update" not in _names(task_call)
        assert "send_file" not in _names(task_call)


async def test_product_slice_preloads_minimal_tools(tmp_path, fake_llm):
    """手动发布的产品切片任务预装最小实现工具，不预装黑板/发布工具。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("file_write", {
                "path": "index.html", "content": "<h1>最小页面</h1>",
            })),
            "页面文件已经完成。",
        ]
        published = await service.runtime.program.tasks.publish(
            title="首个可访问产品：测试网站",
            description="制作一个测试页面",
            prompt_key="prompt:task:default",
            source="test",
            task_type="product_slice",
        )
        task_id = published["task"]["id"]
        # 产品未启动，任务不能仅凭文本交付；这里只检查预装工具与执行结果
        await _wait_delivered(service, task_id)
        product_calls = [
            call for call in fake_llm.calls
            if "制作一个测试页面" in json.dumps(call["messages"], ensure_ascii=False)
        ]
        assert product_calls
        names = _names(product_calls[0])
        assert {"file_read", "file_write", "file_list", "shell_exec", "product_service"} <= names
        assert not {"bb_read", "bb_write", "task_publish", "prompt_update"} & names


async def test_descriptive_query_does_not_widen_exact_request(tmp_path, fake_llm):
    """已写准确能力名时，附带描述不会加载额外工具；纯描述只加载查看类能力。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {
                "capabilities": ["file_read"],
                "query": "然后执行 shell 命令并写入文件",
            })),
            COMPANY_REPLY,
        ]
        await service.chat("读取文件")
        names = _names(fake_llm.calls[1])
        assert "file_read" in names
        assert "shell_exec" not in names and "file_write" not in names

        fake_llm.script = [
            tool_response(("capability_request", {
                "capabilities": [],
                "query": "查看任务列表和文件列表",
            })),
            COMPANY_REPLY,
        ]
        await service.chat("查看清单")
        names = _names(fake_llm.calls[-1])
        assert {"task_list", "file_list"} <= names
        assert "shell_exec" not in names and "task_publish" not in names


async def test_unmatched_capability_request_returns_available_names(tmp_path, fake_llm):
    """申请不到任何能力时返回可申请名称清单，不构建未授权工具。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["不存在的工具"]})),
            COMPANY_REPLY,
        ]
        await service.chat("申请未知能力")
        tool_messages = [
            json.loads(m["content"]) for m in fake_llm.calls[1]["messages"]
            if m["role"] == "tool"
        ]
        denied = tool_messages[-1]
        assert denied["success"] is False
        assert denied["error"] == "capability_denied"
        assert "file_read" in denied["available"]
        assert "不存在的工具" in denied["denied"]
        assert _names(fake_llm.calls[1]) == {"capability_request"}