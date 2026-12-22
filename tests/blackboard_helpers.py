"""项目内执行测试样板；断言留在各 spec 文件中。"""

import asyncio
import inspect
import json
import time
import uuid
from contextlib import asynccontextmanager

from backend.core.blackboard import Blackboard
from backend.core.company_templates import seed_company_template
from backend.core.project_service import ProjectService
from backend.core.project_store import ProjectStore


COMPANY_REPLY = "理解：推进公司工作。\n下一步：继续。\n已安排：无\n需要你决定：无"


class FakeHub:
    def __init__(self):
        self.script = []
        self.default = COMPANY_REPLY
        self.calls = []
        self.gate = None
        self.responder = None

    def __call__(self, model=None):
        return FakeClient(self)


class FakeClient:
    def __init__(self, hub):
        self.hub = hub
        self.model = "fake"

    async def _reply(self):
        if self.hub.gate is not None:
            await self.hub.gate.wait()
        return self.hub.script.pop(0) if self.hub.script else self.hub.default

    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"method": "chat", "messages": messages})
        return await self._reply()

    async def chat_stream(self, messages, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"method": "chat_stream", "messages": messages})
        yield await self._reply()

    async def chat_with_tools(self, messages, tools, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({
            "method": "chat_with_tools", "messages": messages, "tools": tools,
        })
        if self.hub.responder is not None:
            if self.hub.gate is not None:
                await self.hub.gate.wait()
            result = self.hub.responder(messages)
            if inspect.isawaitable(result):
                result = await result
            return result
        return await self._reply()


def install_fake_llm(monkeypatch, hub):
    import backend.core.llm_resource as llm_resource

    monkeypatch.setattr(llm_resource, "LLMClient", hub)
    monkeypatch.delenv("INFINICORP_DISABLE_LLM", raising=False)


def tool_response(*calls):
    return {
        "tool_calls": [
            {
                "id": f"call-{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": arguments,
                    "_raw_arguments": json.dumps(arguments, ensure_ascii=False),
                },
            }
            for name, arguments in calls
        ],
        "content": "",
    }


async def seed_project(tmp_path, template: str = "custom"):
    store = ProjectStore("project-a", data_root=tmp_path)
    await store.initialize(name="黑板项目", description="原始项目目标")
    blackboard = Blackboard("project-a", store.db)
    await seed_company_template(
        project_id="project-a",
        template_id=template,
        name="黑板项目",
        description="原始项目目标",
        workspace_dir=store.workspace_dir,
        blackboard=blackboard,
    )
    await store.close()


@asynccontextmanager
async def running_project(tmp_path, template: str = "custom"):
    await seed_project(tmp_path, template=template)
    service = ProjectService("project-a", data_root=tmp_path)
    await service.start()
    try:
        yield service
    finally:
        await service.stop()


async def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = await predicate()
        if value:
            return value
        await asyncio.sleep(0.01)
    raise AssertionError("等待条件超时")