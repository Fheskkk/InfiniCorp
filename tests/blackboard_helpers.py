"""~项目内执行测试样板；断言留在各 spec 文件中。"""

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager

from backend.core.position_manager import PositionManager
from backend.core.project_service import ProjectService
from backend.core.project_store import ProjectStore
from backend.models.agent_profile import AgentProfile, CardFront, Resume


LEADER_ID = "123456789012345678"
MEMBER_ID = "223456789012345678"
LEADER_REPLY = "理解：推进项目。\n下一步：继续。\n已安排：无\n需要你决定：无"


class FakeHub:
    def __init__(self):
        self.script = []
        self.default = LEADER_REPLY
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
            return self.hub.responder(messages)
        return await self._reply()


def install_fake_llm(monkeypatch, hub):
    import backend.core.project_runtime as runtime_module

    monkeypatch.setattr(runtime_module, "LLMClient", hub)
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


async def seed_project(tmp_path, with_member=True):
    store = ProjectStore("project-a", data_root=tmp_path)
    await store.initialize(name="黑板项目", description="原始项目目标", leader_id_card=LEADER_ID)
    await store.save_agent_snapshot(AgentProfile(
        id_card=LEADER_ID,
        name="Leader",
        system_prompt="负责协调与首版产品交付",
        is_leader=True,
        resume=Resume(abilities=["coordination", "web_development"]),
        card_front=CardFront(tags=["leader", "web_development"]),
    ))
    positions = PositionManager(store.db)
    await positions.create_leader_position("project-a", LEADER_ID)
    if with_member:
        await store.save_agent_snapshot(AgentProfile(
            id_card=MEMBER_ID,
            name="开发",
            system_prompt="执行开发任务",
            resume=Resume(abilities=["web_development", "testing"]),
            card_front=CardFront(tags=["developer", "web_development"]),
        ))
        created = await positions.create_position("project-a", "开发工程师", "实现项目功能")
        hired = await positions.hire_member("project-a", created["position"]["id"], MEMBER_ID)
        assert hired["success"], hired
    await store.close()


@asynccontextmanager
async def running_project(tmp_path, with_member=True):
    await seed_project(tmp_path, with_member=with_member)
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
