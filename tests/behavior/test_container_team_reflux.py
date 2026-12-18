"""容器项目岗位管理与用户回流"""
import json
import uuid

import pytest

import backend.core.project_runtime as pr_mod
from backend.core.activity_log import ActivityLog
from backend.core.controller import controller
from backend.core.project_service_manager import ProjectServiceManager
from backend.core.project_store import ProjectStore
from backend.core.talent_pool import get_talent_pool
from backend.models.agent_profile import AgentProfile

pytestmark = pytest.mark.integration

LEADER_REPLY = """理解：推进项目。
下一步：继续。
已安排：无
需要你决定：无"""

class _FakeHub:
    def __call__(self, model=None):
        return _FakeClient()

class _FakeClient:
    model = "fake"

    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        return LEADER_REPLY

    async def chat_stream(self, messages, temperature=0.7, max_tokens=2048):
        yield LEADER_REPLY

    async def chat_with_tools(self, messages, tools, temperature=0.7, max_tokens=2048):
        return LEADER_REPLY

@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    monkeypatch.setattr(pr_mod, "LLMClient", _FakeHub())
    monkeypatch.delenv("INFINICORP_DISABLE_LLM", raising=False)

@pytest.fixture
async def container_runtime(data_root, monkeypatch):
    manager = ProjectServiceManager(data_root=data_root, use_docker=False)
    manager.set_ws_broadcast(controller._broadcast)
    previous = controller.project_services
    controller.project_services = manager
    monkeypatch.setenv("INFINICORP_PROJECT_RUNTIME", "container")
    yield manager
    controller.project_services = previous
    for pid in list(manager._services):
        await manager._stop_transport(pid)

async def _create_project(client):
    response = await client.post(
        "/projects",
        json={"name": f"团队项目-{uuid.uuid4().hex[:6]}", "description": "目标"},
    )
    assert response.status_code == 200, response.text
    return response.json()["project"]["id"]

async def _make_agent(name: str) -> AgentProfile:
    pool = await get_talent_pool()
    while True:
        id_card = "9" + uuid.uuid4().hex[:17]
        if await pool.get(id_card) is None:
            break
    profile = AgentProfile(
        id_card=id_card,
        name=f"{name}-{uuid.uuid4().hex[:4]}",
        system_prompt="执行开发任务",
    )
    await pool.save(profile)
    return profile

async def _positions(client, pid):
    response = await client.get(f"/projects/{pid}/team")
    assert response.status_code == 200, response.text
    return response.json()

async def test_team_reads_project_positions(client, container_runtime):
    """岗位查询来自项目库，返回 Leader 岗位与 team_ready"""
    pid = await _create_project(client)
    team = await _positions(client, pid)
    assert team["team_ready"] is True
    assert [position["title"] for position in team["positions"]] == ["项目 Leader"]
    assert team["positions"][0]["is_leader"] is True
    await client.delete(f"/projects/{pid}")

async def test_create_rename_delete_position(client, container_runtime):
    """容器项目岗位创建、重命名与删除走项目服务"""
    pid = await _create_project(client)
    created = await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": "开发工程师", "responsibility": "实现项目功能"},
    )
    assert created.status_code == 200, created.text
    position_id = created.json()["position"]["id"]

    renamed = await client.put(
        f"/projects/{pid}/team/positions/{position_id}",
        json={"title": "后端工程师"},
    )
    assert renamed.status_code == 200
    assert any(
        p["title"] == "后端工程师"
        for p in (await _positions(client, pid))["positions"]
    )

    deleted = await client.delete(f"/projects/{pid}/team/positions/{position_id}")
    assert deleted.status_code == 200
    assert all(
        p["id"] != position_id
        for p in (await _positions(client, pid))["positions"]
    )
    await client.delete(f"/projects/{pid}")

async def test_assign_copies_snapshot_and_syncs_member(
    client, container_runtime, data_root
):
    """绑定成员先写项目档案快照，运行时立即出现该成员"""
    pid = await _create_project(client)
    member = await _make_agent("开发")
    position = (await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": "开发工程师", "responsibility": "实现"},
    )).json()["position"]

    assigned = await client.post(
        f"/projects/{pid}/team/positions/{position['id']}/assign",
        json={"id_card": member.id_card},
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["success"] is True

    store = ProjectStore(pid, data_root=data_root)
    await store.open(read_only=True)
    try:
        snapshot = await store.get_agent_snapshot(member.id_card)
        positions = await store.db.fetch_all(
            "SELECT * FROM project_positions WHERE id = ?", (position["id"],)
        )
    finally:
        await store.close()
    assert snapshot is not None and snapshot.name == member.name
    assert positions[0]["assigned_agent_card"] == member.id_card
    service = container_runtime._services[pid]
    assert member.id_card in service.runtime.agent_profiles
    await client.delete(f"/projects/{pid}")

async def test_fire_and_replace(client, container_runtime):
    """解雇保留成长，替换一次完成旧成员解除与新成员绑定"""
    pid = await _create_project(client)
    first = await _make_agent("甲")
    second = await _make_agent("乙")
    position = (await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": "开发工程师", "responsibility": "实现"},
    )).json()["position"]
    await client.post(
        f"/projects/{pid}/team/positions/{position['id']}/assign",
        json={"id_card": first.id_card},
    )

    replaced = await client.post(
        f"/projects/{pid}/team/positions/{position['id']}/replace",
        json={"id_card": second.id_card},
    )
    assert replaced.status_code == 200, replaced.text
    positions = (await _positions(client, pid))["positions"]
    bound = next(p for p in positions if p["id"] == position["id"])
    assert bound["assigned_agent_card"] == second.id_card

    fired = await client.post(f"/projects/{pid}/team/positions/{position['id']}/fire")
    assert fired.status_code == 200
    positions = (await _positions(client, pid))["positions"]
    bound = next(p for p in positions if p["id"] == position["id"])
    assert bound["assigned_agent_card"] is None
    await client.delete(f"/projects/{pid}")

async def test_reflux_creates_global_agent_and_logs(
    client, db, container_runtime, data_root
):
    """回流导出项目成长，创建新全局智能体，原成员不变并写项目日志"""
    pid = await _create_project(client)
    member = await _make_agent("回流成员")
    position = (await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": "开发工程师", "responsibility": "实现"},
    )).json()["position"]
    await client.post(
        f"/projects/{pid}/team/positions/{position['id']}/assign",
        json={"id_card": member.id_card},
    )
    store = ProjectStore(pid, data_root=data_root)
    await store.open()
    await store.db.execute(
        "INSERT INTO skills (id, agent_id, project_id, name, content, category) "
        "VALUES (?, ?, ?, '项目技能', '正文', 'other')",
        (str(uuid.uuid4()), member.id_card, pid),
    )
    await store.db.execute(
        "INSERT INTO memories (id, agent_id, project_id, category, content) "
        "VALUES (?, ?, ?, 'fact', '项目记忆')",
        (str(uuid.uuid4()), member.id_card, pid),
    )
    await store.db.commit()
    await store.close()

    reflux = await client.post(f"/projects/{pid}/agents/{member.id_card}/reflux")
    assert reflux.status_code == 200, reflux.text
    created = reflux.json()["created"]
    assert created["id_card"] != member.id_card

    pool = await get_talent_pool()
    new_profile = await pool.get(created["id_card"])
    original = await pool.get(member.id_card)
    assert new_profile is not None and new_profile.origin == f"reflux:{member.id_card}"
    assert original is not None

    store = ProjectStore(pid, data_root=data_root)
    await store.open(read_only=True)
    try:
        logs = await ActivityLog(store.db).list_for_project(pid)
    finally:
        await store.close()
    assert any(
        row["type"] == "reflux" and row["detail"]["created_id_card"] == created["id_card"]
        for row in logs
    )
    await client.delete(f"/projects/{pid}")

# ─── / 容器 Leader 与宿主人才库的受控接口 ─────

class _FakeBridge:
    """替身宿主接口：只实现 Leader 用到的三个方法。"""

    def __init__(self, profiles: dict):
        self.profiles = profiles
        self.created: list[dict] = []

    async def list_talent(self, keyword: str = ""):
        return [profile.to_summary() for profile in self.profiles.values()]

    async def get_talent(self, id_card: str):
        profile = self.profiles.get(id_card)
        return profile.model_dump(mode="json") if profile else None

    async def creator_request(
        self, responsibility: str, capabilities: list[str], name: str | None = None,
    ):
        self.created.append({
            "responsibility": responsibility,
            "capabilities": capabilities,
            "name": name,
        })
        profile = next(iter(self.profiles.values()))
        return {"success": True, "agent": profile.to_summary()}

async def test_host_bridge_talent_requires_project_token(client, container_runtime):
    """宿主人才库接口只认宿主桥令牌；无效令牌与模型网关令牌都返回 401"""
    from backend.core.model_gateway import (
        host_bridge_token, load_token_secret, project_token,
    )

    pid = await _create_project(client)
    token = host_bridge_token(pid, load_token_secret())
    url = "http://infinicorp.test/internal/host/talent"
    ok = await client.get(url, headers={"Authorization": f"Bearer {token}"})
    assert ok.status_code == 200, ok.text
    assert isinstance(ok.json()["agents"], list)

    bad = await client.get(url, headers={"Authorization": "Bearer invalid"})
    assert bad.status_code == 401
    model_token = project_token(pid, load_token_secret())
    cross = await client.get(url, headers={"Authorization": f"Bearer {model_token}"})
    assert cross.status_code == 401
    await client.delete(f"/projects/{pid}")

async def test_container_leader_hire_snapshots_from_host(client, container_runtime):
    """容器 Leader 招聘前经宿主读取档案并写入项目库快照"""
    pid = await _create_project(client)
    profile = await _make_agent("快照成员")
    service = container_runtime._services[pid]
    leader = service.runtime.leader
    leader.host_bridge = _FakeBridge({profile.id_card: profile})

    created, _ = await leader.handle_leader_tool(
        "position_create", {"title": "开发工程师", "responsibility": "实现功能"},
    )
    position_id = json.loads(created)["position"]["id"]
    result, _ = await leader.handle_leader_tool(
        "member_hire", {"position_id": position_id, "id_card": profile.id_card},
    )
    data = json.loads(result)
    assert data.get("success"), data

    row = await service.store.db.fetch_one(
        "SELECT name FROM agents WHERE id_card = ?", (profile.id_card,),
    )
    assert row is not None and row["name"] == profile.name
    await client.delete(f"/projects/{pid}")

