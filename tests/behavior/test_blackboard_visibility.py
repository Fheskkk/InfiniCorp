"""黑板过程记录的分层可见范围。"""

import json

import pytest

from blackboard_helpers import FakeHub, LEADER_ID, MEMBER_ID, install_fake_llm, running_project
from backend.core.tools import run_bb_tool


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def _entries(service):
    board = service.runtime.blackboard
    await board.write("facts", "project-visible", "项目资料", source=MEMBER_ID)
    await board.write(
        "delivery", "user-delivery", "用户交付", detail=json.dumps({"execution_id": "exec-delivery"}),
        source=MEMBER_ID, visibility="delivery",
    )
    await board.write(
        "facts", "member-private", "成员私有秘密", detail="private-detail",
        source=MEMBER_ID, visibility="agent_private", owner_agent_id=MEMBER_ID,
    )
    await board.write(
        "facts", "leader-private", "Leader 私有秘密", source=LEADER_ID,
        visibility="agent_private", owner_agent_id=LEADER_ID,
    )
    await board.write(
        "facts", "platform-only", "平台内部秘密", detail="platform-detail",
        source="system", visibility="platform",
    )
    return board


async def test_visibility_fields_and_write_rules(tmp_path):
    """ 可见范围随条目保存，越权写入被拒绝且不产生条目。"""
    async with running_project(tmp_path) as service:
        board = await _entries(service)
        rows = await board.read(key="member-private")
        assert rows[0]["visibility"] == "agent_private"
        assert rows[0]["owner_agent_id"] == MEMBER_ID
        before = len(await board.read(status=None, limit=1000))
        for kwargs in (
            {"source": MEMBER_ID, "visibility": "platform"},
            {"source": MEMBER_ID, "visibility": "agent_private", "owner_agent_id": LEADER_ID},
            {"source": MEMBER_ID, "visibility": "project", "owner_agent_id": MEMBER_ID},
        ):
            with pytest.raises(ValueError):
                await board.write("facts", "forbidden", "越权", **kwargs)
        after = await board.read(status=None, limit=1000)
        assert len(after) == before
        assert not await board.read(key="forbidden")


async def test_list_detail_and_tools_share_filters(tmp_path):
    """ 用户、Agent 与平台读取范围不同，详情和工具无旁路。"""
    async with running_project(tmp_path) as service:
        board = await _entries(service)
        member = await board.read(viewer_role="agent", viewer_agent_id=MEMBER_ID, limit=100)
        member_keys = {row["key"] for row in member}
        assert member_keys == {"project-visible", "user-delivery", "member-private"}
        user = await board.read(viewer_role="user", limit=100)
        assert {row["key"] for row in user} == {"user-delivery", "project-visible"}
        platform_row = (await board.read(key="platform-only"))[0]
        leader_private = (await board.read(key="leader-private"))[0]
        assert await board.read_detail(
            platform_row["id"], viewer_role="agent", viewer_agent_id=MEMBER_ID,
        ) is None
        assert await board.read_detail(
            leader_private["id"], viewer_role="agent", viewer_agent_id=MEMBER_ID,
        ) is None
        raw = await run_bb_tool(
            board, MEMBER_ID, "bb_read", {"entry_id": leader_private["id"]},
        )
        assert "Leader 私有秘密" not in raw and "private-detail" not in raw
        raw_list = json.loads(await run_bb_tool(board, MEMBER_ID, "bb_read", {}))
        assert {row["key"] for row in raw_list["entries"]} == member_keys


async def test_ui_and_realtime_events_are_filtered_on_server(tmp_path):
    """ 用户黑板视图与实时事件在服务端过滤私有和平台记录。"""
    async with running_project(tmp_path) as service:
        board = await _entries(service)
        view = await service.runtime.get_blackboard_view()
        visible = {
            row["key"] for group in view.values() for row in group["entries"]
        }
        assert visible == {"project-visible", "user-delivery"}
        sent = []
        async def broadcast(kind, data):
            sent.append((kind, data))
        service.runtime._broadcast_fn = broadcast
        for key in ("member-private", "leader-private", "platform-only", "user-delivery"):
            row = (await board.read(key=key))[0]
            await service.runtime._on_bb_entry({"entry": row})
        assert [data["data"]["key"] for kind, data in sent] == ["user-delivery"]
        entry = await service.get_blackboard_entry((await board.read(key="platform-only"))[0]["id"])
        assert entry is None


async def test_delivery_view_contains_only_delivery_with_history(tmp_path):
    """ 用户交付接口只含 delivery 当前与历史记录，不引入新的用户鉴权假设。"""
    async with running_project(tmp_path) as service:
        await _entries(service)
        result = await service.get_deliveries()
        deliveries = result["deliveries"]
        assert [row["summary"] for row in deliveries] == ["用户交付"]
        assert deliveries[0]["source_execution"] == "exec-delivery"
        assert deliveries[0]["entry_id"]
        assert deliveries[0]["created_at"]
        assert "member-private" not in json.dumps(result, ensure_ascii=False)
        assert "platform-only" not in json.dumps(result, ensure_ascii=False)
