"""首个需求的最小可访问产品交付。"""

import json
import socket
import sys

import pytest

from blackboard_helpers import (
    FakeHub, LEADER_REPLY, install_fake_llm, running_project, tool_response, wait_for,
)


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _server_command(port):
    return f'"{sys.executable}" -m http.server {port} --bind 127.0.0.1'


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


@pytest.mark.smoke
async def test_first_real_page_and_same_url_iteration(tmp_path, fake_llm):
    """ 无成员交付真实页面，后续版本沿用固定地址。"""
    port = _free_port()
    async with running_project(tmp_path, with_member=False) as service:
        service.runtime.product.port = port
        def first_product_reply(messages):
            if "用户第一个明确需求" not in json.dumps(messages, ensure_ascii=False):
                return LEADER_REPLY
            step = sum(
                len(message.get("tool_calls", []))
                for message in messages if message["role"] == "assistant"
            )
            if step == 0:
                return tool_response(("file_write", {
                    "path": "index.html",
                    "content": "<!doctype html><title>团队周报</title><h1>团队周报与进度图表</h1>",
                }))
            if step == 1:
                return tool_response(("product_service", {
                    "action": "configure",
                    "start_command": _server_command(port),
                    "health_path": "/index.html",
                }))
            if step == 2:
                return tool_response(("product_service", {"action": "start"}))
            return "团队周报首页已创建"

        fake_llm.responder = first_product_reply
        await service.chat("制作一个团队周报网站，首页展示进度图表")
        tasks = service.runtime.execution_engine.blackboard_tasks

        async def delivered():
            current = await tasks.list()
            slices = [task for task in current if task.get("task_type") == "product_slice"]
            return slices[0] if slices and slices[0]["status"] == "delivered" else None

        try:
            slice_task = await wait_for(delivered)
        except AssertionError:
            status = await tasks.list()
            executions = await service.store.db.fetch_all(
                "SELECT trigger_type, status, error FROM agent_executions"
            )
            tools = await service.store.db.fetch_all("SELECT tool_name, output FROM tool_calls")
            raise AssertionError(f"任务状态={status}；执行={executions}；产品={service.runtime.product.info()}；工具={tools}")
        leader_position = await service.store.db.fetch_one(
            "SELECT id FROM project_positions WHERE project_id = ? AND is_leader = 1",
            ("project-a",),
        )
        assert slice_task["position_id"] == leader_position["id"]
        assert "assignee_id_card" not in slice_task
        assert len(service.runtime.agent_profiles) == 1, "首版不等待招聘普通成员"
        product = service.runtime.product.info()
        assert product["status"] == "running"
        assert product["version"] == 1

        import httpx
        async with httpx.AsyncClient(timeout=2.0) as client:
            page = await client.get(f"http://127.0.0.1:{port}/index.html")
        assert page.status_code == 200
        assert "团队周报与进度图表" in page.text
        async def product_ready_message_visible():
            return any(
                "产品已可访问" in message["content"] and "项目工作区" in message["content"]
                for message in service.runtime.get_chat_history()
                if message["role"] == "assistant"
            )
        await wait_for(product_ready_message_visible)
        assert await product_ready_message_visible()
        ready_messages = [
            message["content"] for message in service.runtime.get_chat_history()
            if message["role"] == "assistant" and "产品已可访问" in message["content"]
        ]
        assert product["url"] not in ready_messages[-1], (
            "产品访问地址由平台工作区统一展示，聊天消息不应再让智能体转告相对路径"
        )

        deliveries = await service.runtime.blackboard.read(block="delivery", limit=100)
        product_delivery = next(row for row in deliveries if row["key"] == "product:1:delivery")
        detail = await service.runtime.blackboard.read_detail(product_delivery["id"])
        payload = json.loads(detail["detail"])
        assert payload["product_url"] == product["url"]
        assert payload["version"] == 1
        assert payload["health_status"] == "running"
        assert payload["execution_id"]

        fake_llm.responder = None
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["file_write", "product_service"]})),
            tool_response(("file_write", {
                "path": "index.html",
                "content": "<!doctype html><title>团队周报</title><h1>团队周报</h1><p>新增本周风险</p>",
            })),
            tool_response(("product_service", {"action": "restart"})),
            "已增加本周风险",
        ]
        await service.chat("在同一页面增加本周风险")

        async def version_two():
            return service.runtime.product.info()["version"] == 2
        await wait_for(version_two)
        assert service.runtime.product.info()["url"] == product["url"]
        deliveries_after = await service.runtime.blackboard.read(block="delivery", limit=100)
        assert any(row["key"].startswith("product:2:") for row in deliveries_after)
        assert service.runtime.product.info()["status"] == "running"


async def test_failed_product_cannot_be_reported_as_delivered(tmp_path, fake_llm):
    """ 启动检查失败时不发成功地址，项目保持进行中并说明阻塞。"""
    port = _free_port()
    async with running_project(tmp_path, with_member=False) as service:
        service.runtime.product.port = port
        def failed_product_reply(messages):
            if "用户第一个明确需求" not in json.dumps(messages, ensure_ascii=False):
                return LEADER_REPLY
            step = sum(
                len(message.get("tool_calls", []))
                for message in messages if message["role"] == "assistant"
            )
            if step == 0:
                return tool_response(("product_service", {
                    "action": "configure",
                    "start_command": f'"{sys.executable}" -c "pass"',
                    "health_path": "/",
                }))
            if step == 1:
                return tool_response(("product_service", {"action": "start"}))
            return "只完成了启动计划"

        fake_llm.responder = failed_product_reply
        await service.chat("制作一个数据大屏网页")
        tasks = service.runtime.execution_engine.blackboard_tasks

        async def failed():
            current = await tasks.list()
            slices = [task for task in current if task.get("task_type") == "product_slice"]
            return slices[0] if slices and slices[0]["status"] == "failed" else None

        await wait_for(failed)
        assert service.runtime.product.info()["status"] == "failed"
        assert service.runtime.product.info()["version"] == 0
        history = service.runtime.get_chat_history()
        assert any("首个产品尚未交付" in message["content"] for message in history)
        assert not any("产品已可访问" in message["content"] for message in history)
        project = await service.store.get_project()
        assert project["status"] == "active"
        assert project["leader_status"] == "working"
