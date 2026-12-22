"""公司承接用户工作并按文件交付，不再把第一个需求自动变成建站任务。"""

import pytest

from blackboard_helpers import (
    FakeHub, LEADER_REPLY, install_fake_llm, running_project, tool_response,
)


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def test_first_work_request_does_not_auto_create_product_task(tmp_path, fake_llm):
    """ 用户提出网页类需求时，公司不会自动创建“首个可访问产品”任务，也不会自动启动产品服务。"""
    async with running_project(tmp_path, with_member=False) as service:
        await service.chat("制作一个团队周报网站，首页展示进度图表")
        tasks = await service.runtime.execution_engine.blackboard_tasks.list()
        assert not [task for task in tasks if task.get("task_type") == "product_slice"]
        product = service.runtime.product.info()
        assert product["version"] == 0
        assert product["status"] != "running"
        history = service.runtime.get_chat_history()
        assert not any("首个产品尚未交付" in message["content"] for message in history)


async def test_company_delivers_work_file_via_send_file(tmp_path, fake_llm):
    """ 公司完成工作后通过 send_file 把成果文件发给用户，不需要部署网站。"""
    async with running_project(tmp_path, with_member=False) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["file_write"]})),
            tool_response(("file_write", {
                "path": "outputs/转写稿.md",
                "content": "# 音频转写稿\n\n这是公司交付的文稿内容。",
            })),
            tool_response(("capability_request", {"capabilities": ["send_file"]})),
            tool_response(("send_file", {
                "path": "outputs/转写稿.md",
                "note": "转写稿已完成，请查收。",
            })),
            LEADER_REPLY,
        ]
        await service.chat("请把转写稿交给我")
        history = service.runtime.get_chat_history()
        delivered = [
            message for message in history
            if message["role"] == "assistant" and message.get("attachments")
        ]
        assert delivered, "用户的对话历史中应出现带附件的交付消息"
        attachment = delivered[-1]["attachments"][0]
        assert attachment["name"] == "转写稿.md"
        assert attachment["path"] == "outputs/转写稿.md"
        assert "转写稿已完成" in delivered[-1]["content"]
        assert (service.store.workspace_dir / "outputs" / "转写稿.md").is_file()
        assert service.runtime.product.info()["version"] == 0
