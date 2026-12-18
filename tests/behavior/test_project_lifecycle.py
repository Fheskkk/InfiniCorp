"""项目生命周期与运行时编排测试。

覆盖创建、启动、停止、归档、恢复、删除，以及状态查询、错误码、目录清理、
重启自愈等用户可观察行为。测试环境固定禁用 Docker、使用假 LLM 凭据和临时数据目录；
需要沙箱分支时用本文件自建的 `_FakeSandbox` 替身驱动。
"""
import inspect
import re
import shutil
import uuid
from pathlib import Path

import pytest

import backend.core.project_manager as pm_mod
import backend.core.sandbox_runtime as sr_mod
from backend.core.controller import Controller, controller
from backend.core.env_flags import docker_disabled
from backend.core.position_manager import (
    LEADER_POSITION_TITLE, get_position_manager,
)
from backend.core.project_manager import ProjectManager, get_project_manager
from backend.core.project_runtime import ProjectRuntime
from backend.core.sandbox_runtime import SandboxRuntime
from backend.core.tools import ToolRegistry
from backend.db.database import (
    get_project_dir,
    get_project_memory_dir,
    get_project_sandbox_dir,
)
from helpers import agent_id_by_title, assign_team, positions, start_project

pytestmark = pytest.mark.integration

# ─── 本文件私有辅助（样板，不含断言）────────────────────────

def new_pid() -> str:
    """够短够唯一的 project_id（projects.id 是 TEXT 主键）"""
    return "s005" + uuid.uuid4().hex[:8]

async def row(db, project_id: str) -> dict | None:
    """直读 projects 表原始行（POST /projects 的响应体不含 started，只能看库）"""
    return await db.fetch_one("SELECT * FROM projects WHERE id = ?", (project_id,))

async def count_rows(db, table: str, project_id: str) -> int:
    """某 project_id 在指定表里还剩几行（ 的级联范围用）"""
    got = await db.fetch_one(
        f"SELECT COUNT(*) AS n FROM {table} WHERE project_id = ?", (project_id,)
    )
    return got["n"]

async def assign_one(client, project_id: str, position: str = "开发工程师",
                     talent: str = "开发工程师") -> str:
    """给某个预置岗位塞一个人才库成员（start 的前置条件），返回其身份证号

    岗位名取自 PRESET_POSITIONS（团队 Leader/产品经理/开发工程师/测试工程师/代码审核），
    人才工种名取自播种库（产品经理/规划师/架构师/设计师/开发工程师/评审官），两者可以不同。
    """
    card = await agent_id_by_title(client, talent)
    await assign_team(client, project_id, {position: card})
    return card

async def insert_projects_row(db, project_id: str, status: str = "draft",
                              started: int = 0) -> str:
    """直插一行 projects（不经 HTTP，因此没有目录、没有预置岗位）"""
    await db.execute(
        "INSERT INTO projects (id, name, description, status, started)"
        " VALUES (?, ?, ?, ?, ?)",
        (project_id, f"裸行项目-{project_id}", "spec 裸行", status, started),
    )
    await db.commit()
    return project_id

async def standalone_runtime(project_id: str) -> ProjectRuntime:
    """不经 HTTP/Controller 的 ProjectRuntime（/ 用它隔离沙箱分支，
 不污染进程级运行时字典）"""
    pm = await get_project_manager()
    return ProjectRuntime(project_id, pm, None, broadcast=None)

class _FakeSandbox:
    """ 容器分支替身：只满足 ProjectRuntime.start/stop 用到的那几处访问。

 记录三件要求"可观察"的事：
 1. 构造时 sandbox_dir 是否已被 mkdir —— 钉住"先 mkdir 再 new SandboxRuntime"的顺序
 2. start 返回 True / 抛异常 两条分支（True → mode=sandbox；抛 → 回退 local）
 3. stop 是否被调用 —— 的"仅 mode=='sandbox' and sandbox 才停容器"
 """

    instances: list["_FakeSandbox"] = []
    start_result: bool = True
    start_error: Exception | None = None
    stop_error: Exception | None = None

    def __init__(self, project_id: str, sandbox_dir, config=None):
        self.project_id = project_id
        self.sandbox_dir = sandbox_dir
        self.config = config
        self.container_name = f"infinicorp-sandbox-{project_id}"
        self.dir_existed_at_construction = Path(sandbox_dir).is_dir()
        self.start_called = False
        self.stop_called = False
        _FakeSandbox.instances.append(self)

    async def start(self) -> bool:
        self.start_called = True
        if _FakeSandbox.start_error is not None:
            raise _FakeSandbox.start_error
        return _FakeSandbox.start_result

    async def stop(self) -> bool:
        self.stop_called = True
        if _FakeSandbox.stop_error is not None:
            raise _FakeSandbox.stop_error
        return True

def patch_fake_sandbox(monkeypatch, **flags):
    """重置替身的全局状态并按分支配置它，返回被 patch 的类"""
    monkeypatch.setattr(_FakeSandbox, "instances", [])
    for key, value in flags.items():
        monkeypatch.setattr(_FakeSandbox, key, value)
    monkeypatch.setattr(sr_mod, "SandboxRuntime", _FakeSandbox)
    return _FakeSandbox

def trace_status_writes(monkeypatch, sink: list[str], obs: dict | None = None):
    """把 ProjectManager 的两处状态写库记进 sink（/5/6/7 的副作用顺序观察点）。

 obs 非空时额外记录那句"字典写回发生在 rt.start 之后、status='active' 之前"：
 写 status 那一刻该 pid 是否已经在 controller.runtimes 里。
 """
    orig_status = ProjectManager.update_project_status
    orig_started = ProjectManager.update_project_started

    async def spy_status(self, project_id, status):
        if obs is not None and status == "active":
            obs["dict_holds_runtime_at_status"] = project_id in controller.runtimes
        sink.append(f"status:{status}")
        return await orig_status(self, project_id, status)

    async def spy_started(self, project_id, started):
        sink.append(f"started:{1 if started else 0}")
        return await orig_started(self, project_id, started)

    monkeypatch.setattr(ProjectManager, "update_project_status", spy_status)
    monkeypatch.setattr(ProjectManager, "update_project_started", spy_started)
    return sink

# ─── 夹具 ─────────────────────────────────────────────────

@pytest.fixture
async def reaper(client):
    """登记用例的 project_id：先摘运行时再停掉、最后删项目（含目录）

 DELETE 不摘运行时是已登记的缺陷，所以收尾必须自己 pop，
 否则僵尸运行时会污染同会话其它用例的 /health active_runtimes。
 """
    pids: list[str] = []
    yield pids
    for pid in pids:
        rt = controller.runtimes.pop(pid, None)
        if rt is not None:
            await rt.stop()
        await client.delete(f"/projects/{pid}")
        shutil.rmtree(get_project_dir(pid), ignore_errors=True)

@pytest.fixture
async def project(client, reaper):
    """建 draft 项目的工厂；`project.last_body` 是 POST /projects 响应体里的 project"""
    async def _make(name: str = "生命周期项目", description: str = "spec 测试项目") -> str:
        resp = await client.post(
            "/projects",
            json={"name": f"{name}-{uuid.uuid4().hex[:6]}", "description": description},
        )
        assert resp.status_code == 200, resp.text
        _make.last_body = resp.json()["project"]
        pid = _make.last_body["id"]
        reaper.append(pid)
        # 夹具补齐普通岗位（真实产品里由 Leader 按需创建，）
        for title in ("产品经理", "开发工程师", "测试工程师", "代码审核"):
            await client.post(
                f"/projects/{pid}/team/positions",
                json={"title": title, "responsibility": f"{title}职责"},
            )
        return pid

    _make.last_body = {}
    yield _make

@pytest.fixture
async def bare_row(db, reaper):
    """给不经 HTTP 的用例一行 projects 记录，事后由 reaper 删行 + rmtree 目录"""
    async def _make(status: str = "draft", started: int = 0) -> str:
        return await insert_projects_row(db, new_pid(), status, started)

    yield _make

@pytest.fixture
async def sweep_orphans(db):
    """清扫数据库里"删项目后仍留在库里的孤儿行"（blackboard_entries / skills / memories）"""
    pids: list[str] = []
    yield pids
    for pid in pids:
        for table in ("blackboard_entries", "skills", "memories"):
            await db.execute(f"DELETE FROM {table} WHERE project_id = ?", (pid,))
        await db.commit()

@pytest.fixture(autouse=True)
async def keep_controller_clean():
    """controller 是进程级单例：用例留下的运行时与「当前项目」指针必须扫掉。
 直接读模块全局而不 await get_project_manager，避免给纯内存用例开数据库连接。
 """
    pm = pm_mod._project_manager
    before = set(controller.runtimes)
    before_current = pm._current_project_id if pm is not None else None
    yield
    for pid in set(controller.runtimes) - before:
        rt = controller.runtimes.pop(pid)
        await rt.stop()
    if pm is not None:
        pm._current_project_id = before_current

# ─── 状态机、建库建目录顺序与三态列表 ────────────────

async def test_create_response_has_full_row_and_autostarts(client, db, project):
    """create 响应返回完整项目行（含 started / leader_id_card）；库里 status='active'、started=1

 projects 表没有 company_id 列。
 """
    pid = await project("键集探针", description="带描述")
    body = project.last_body
    assert body["status"] == "active" and body["started"] == 1
    assert body["description"] == "带描述"
    assert body["leader_id_card"]

    got = await client.get(f"/projects/{pid}")
    assert got.status_code == 200, got.text
    detail = got.json()["project"]
    assert detail == body

    db_row = await row(db, pid)
    assert db_row["status"] == "active" and db_row["started"] == 1
    cols = [c["name"] for c in await db.fetch_all("PRAGMA table_info(projects)")]
    assert cols == [
        "id", "name", "description", "status", "started", "leader_id_card",
        "leader_status", "runtime_mode", "created_at", "updated_at",
    ]
    assert "company_id" not in cols, "项目表没有公司归属列"

async def test_get_unknown_project_is_404_and_list_items_are_full_rows(client, db, project):
    """ 读侧形状：未知 pid → 404 `{"detail": "项目不存在"}`；列表每一项也是 `SELECT *` 的完整行"""
    pid = await project("读侧形状")
    db_row = await row(db, pid)

    missing = await client.get("/projects/s005-1-不存在")
    assert missing.status_code == 404, missing.text
    assert missing.json() == {"detail": "项目不存在"}, "读侧 404 的 body 也是 detail 单键"

    listed = await client.get("/projects")
    assert listed.status_code == 200, listed.text
    items = {p["id"]: p for p in listed.json()["projects"]}
    assert pid in items, "新建的 active 项目在默认 working 分支里"
    assert items[pid] == db_row, "列表项与详情是同一份 SELECT * 行（含 started）"
    assert sorted(items[pid]) == [
        "created_at", "description", "id", "leader_id_card", "leader_status",
        "name", "runtime_mode", "started", "status", "updated_at",
    ]
    # 详情端点回的就是这一行
    assert (await client.get(f"/projects/{pid}")).json() == {"project": db_row}

async def test_list_status_three_states_working_default_all_unknown(client, db,
                                                                          project):
    """GET /projects?status= —— working（默认，只含 active）、all、具体状态精确匹配；
 未知状态串不报错，只是查不到"""
    active = await project("列表active")
    completed = await project("列表completed")
    archived = await project("列表archived")
    mine = {active: "active", completed: "completed", archived: "archived"}
    for pid, status in mine.items():
        await db.execute("UPDATE projects SET status = ? WHERE id = ?", (status, pid))
    await db.commit()

    async def listing(query: str | None = None) -> list[dict]:
        url = "/projects" + (f"?status={query}" if query is not None else "")
        resp = await client.get(url)
        assert resp.status_code == 200, f"{query} → {resp.text}"   # 三种分支都不报错
        return resp.json()["projects"]

    default = await listing()
    got = {p["id"]: p["status"] for p in default}
    assert got[active] == "active"
    assert completed not in got and archived not in got
    assert set(got.values()) <= {"active"}

    working = await listing("working")
    assert [p["id"] for p in working] == [p["id"] for p in default], "显式 working == 默认分支"

    everything = await listing("all")
    assert {active, completed, archived} <= {p["id"] for p in everything}

    exact = await listing("archived")
    assert archived in {p["id"] for p in exact}
    assert active not in {p["id"] for p in exact}
    assert all(p["status"] == "archived" for p in exact)

    unknown = await listing("no_such_status")
    assert {p["id"] for p in unknown} & set(mine) == set(), "未知串查不到，但不是错误"

async def test_all_three_list_branches_order_by_updated_at_desc(client, db, project):
    """三种分支都 ORDER BY updated_at DESC"""
    mine = [await project("顺序一"), await project("顺序二"), await project("顺序三")]
    await db.execute("UPDATE projects SET status = 'active' WHERE id = ?", (mine[1],))
    await db.execute("UPDATE projects SET status = 'archived' WHERE id = ?", (mine[2],))
    await db.commit()

    expected = {
        None: [mine[1], mine[0]],        # working = 仅 active
        "all": [mine[2], mine[1], mine[0]],
        "active": [mine[1], mine[0]],    # 精确匹配
        "no_such_status": [],
    }
    for query, expect_ids in expected.items():
        url = "/projects" + (f"?status={query}" if query is not None else "")
        listed = (await client.get(url)).json()["projects"]
        stamps = [p["updated_at"] for p in listed]
        assert stamps == sorted(stamps, reverse=True), query
        seen_mine = [p["id"] for p in listed if p["id"] in set(mine)]
        assert seen_mine == expect_ids, (query, seen_mine)

# ─── 启动前置校验 → 400 + detail ────────────────────

async def test_unknown_project_is_404_detail_not_error(client, db):
    """项目不存在 → 404 + {"detail": "项目不存在"}、不建运行时"""
    pid = "s005nope" + uuid.uuid4().hex[:6]
    resp = await client.post(f"/projects/{pid}/start")
    assert resp.status_code == 404, resp.text
    assert resp.json() == {"detail": "项目不存在"}
    assert pid not in controller.runtimes

    result = await controller.start_project(pid)
    assert result == {"error": "项目不存在", "status_code": 404}
    assert await row(db, pid) is None
    assert (await controller.get_project_state(pid))["mode"] == "none"

async def test_unready_team_is_400_and_writes_nothing(client, db, reaper):
    """没有任何岗位的裸项目 → 400 逐字文案；status/started 一字未改、不建运行时"""
    pid = await insert_projects_row(db, new_pid(), status="active", started=0)
    reaper.append(pid)
    before = await row(db, pid)

    resp = await client.post(f"/projects/{pid}/start")
    assert resp.status_code == 400, resp.text
    assert resp.json() == {"detail": "团队未就绪：请至少为一个岗位分配智能体"}
    assert await row(db, pid) == before, "失败分支不碰 status/started"
    assert pid not in controller.runtimes

    assert await controller.start_project(pid) == {
        "error": "团队未就绪：请至少为一个岗位分配智能体", "status_code": 400}
    pos_mgr = await get_position_manager()
    assert await pos_mgr.is_team_ready(pid) is False
    assert await pos_mgr.get_assigned_agents(pid) == []

# ─── 启动副作用序列（无公司环节）────────────────────

async def test_start_response_shape_and_agents_order(client, db, reaper):
    """启动响应 {"success", "mode", "agents"}；agents 顺序 = get_assigned_agents
 顺序（position_order ASC），每项是 {id_card, name, avatar, position}；成功后 active+started=1"""
    pid = await insert_projects_row(db, new_pid(), status="active", started=0)
    reaper.append(pid)
    lead_card = await agent_id_by_title(client, "评审官")
    dev_card = await agent_id_by_title(client, "开发工程师")
    pos_mgr = await get_position_manager()
    await pos_mgr.create_leader_position(pid, lead_card)
    dev_pos = await pos_mgr.add_position(pid, "开发工程师", "实现")
    await pos_mgr.assign_agent(dev_pos["id"], dev_card)
    assigned = await pos_mgr.get_assigned_agents(pid)
    assert [a["id_card"] for a in assigned] == [lead_card, dev_card]

    body = await start_project(client, pid)
    assert set(body) == {"success", "mode", "agents"}, body
    assert body["success"] is True
    assert [a["id_card"] for a in body["agents"]] == [lead_card, dev_card]
    assert [a["position"] for a in body["agents"]] == [
        LEADER_POSITION_TITLE, "开发工程师"]
    for a in body["agents"]:
        assert set(a) == {"id_card", "name", "avatar", "position"}

    rt = controller.runtimes[pid]
    assert isinstance(rt, ProjectRuntime) and rt.project_id == pid
    assert list(rt.agents) == [lead_card, dev_card], "成员字典按启动时的岗位顺序插入"
    assert rt.started is True
    assert list(controller.runtimes).count(pid) == 1, "一个 pid 最多一个 ProjectRuntime"
    db_row = await row(db, pid)
    assert db_row["status"] == "active" and db_row["started"] == 1

async def test_id_card_missing_from_talent_pool_is_skipped(client, db, reaper,
                                                                 capsys):
    """人才库里查不到的 id_card 被跳过（打印「跳过不存在的智能体」，不报错）"""
    pid = await insert_projects_row(db, new_pid(), status="active", started=0)
    reaper.append(pid)
    good = await agent_id_by_title(client, "产品经理")
    ghost = "GHOST" + uuid.uuid4().hex[:6]
    pos_mgr = await get_position_manager()
    await pos_mgr.create_leader_position(pid, ghost)
    product_pos = await pos_mgr.add_position(pid, "产品经理", "需求")
    await pos_mgr.assign_agent(product_pos["id"], good)

    assigned = await pos_mgr.get_assigned_agents(pid)
    assert [a["id_card"] for a in assigned] == [ghost, good], "幽灵岗位排在第一位"

    body = await start_project(client, pid)
    assert body["success"] is True
    assert [a["id_card"] for a in body["agents"]] == [good], "查不到的成员被跳过"
    assert list(controller.runtimes[pid].agents) == [good]
    assert f"[运行时] 跳过不存在的智能体: {ghost}" in capsys.readouterr().out
    db_row = await row(db, pid)
    assert db_row["status"] == "active" and db_row["started"] == 1

# ─── 沙箱只有两级（公司容器那一层不存在）─────────────

async def test_docker_disabled_degrades_to_local_silently(client, db, project,
                                                                 data_root):
    """Docker 禁用 → 静默降级 local —— start 仍 200、仍 active+started=1、绝不 5xx；
 sandbox is None、_local_sandbox_path = {pid}/sandbox 并下发到每个成员。"""
    assert docker_disabled() is True, "conftest 必须已置 INFINICORP_DISABLE_DOCKER=1"
    pid = await project("静默降级")
    card = await assign_one(client, pid)

    resp = await client.post(f"/projects/{pid}/start")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["mode"] == "local" and body["success"] is True

    rt = controller.runtimes[pid]
    assert rt.mode == "local"
    assert rt.sandbox is None, "本地模式不持有任何沙箱容器对象"
    host_dir = get_project_sandbox_dir(pid)
    assert host_dir == data_root / "projects" / pid / "sandbox"
    assert rt._local_sandbox_path == host_dir
    assert host_dir.is_dir()
    assert rt.agents[card]._local_sandbox_path == host_dir, "同一路径下发到每个成员"
    assert type(rt.tool_registry) is ToolRegistry, "create_default_registry(open_access=True)"
    assert rt.started is True, "rt.start() 末尾 rt.started = True"

    db_row = await row(db, pid)
    assert db_row["status"] == "active" and db_row["started"] == 1
    state = await client.get(f"/projects/{pid}/state")
    assert state.status_code == 200, state.text
    assert state.json()["mode"] == "local", "降级之后读接口同样不报错"

# ─── 停止只做三件事 ─────────────────────────────────

async def test_stop_does_exactly_three_things_keeps_status(client, db, project):
    """stop = ①rt.stop（started=False）②del controller.runtimes[pid]
 ③update_project_started(pid, False)（库里 started=0 且 updated_at 变）；status 不变；
 已知现状：不 unsubscribe 黑板、不清 rt.agents、不清 rt.chat_history"""
    pid = await project("停止三件事")
    leader_card = (await client.get(f"/projects/{pid}")).json()["project"]["leader_id_card"]
    card = await assign_one(client, pid, position="代码审核", talent="评审官")
    await start_project(client, pid)
    rt = controller.runtimes[pid]
    rt.chat_history.append("内存里的聊天")
    before = await row(db, pid)
    assert (before["status"], before["started"]) == ("active", 1)

    resp = await client.post(f"/projects/{pid}/sandbox/stop")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"success": True}

    assert pid not in controller.runtimes, "② del controller.runtimes[pid]"
    assert rt.started is False, "① rt.stop()"
    after = await row(db, pid)
    assert after["status"] == "active", "停止不改状态机"
    assert after["started"] == 0, "③ update_project_started(pid, False)"
    assert after["updated_at"] != before["updated_at"]
    assert list(rt.agents) == [leader_card, card], "stop 不清成员字典"
    assert rt._on_bb_entry in rt.blackboard._subscribers, "stop 不 unsubscribe 黑板"
    assert rt.chat_history[-1] == "内存里的聊天" and len(rt.chat_history) == 2, \
        "stop 不清 chat_history（保留创建轮次 + 手工追加的内存消息）"

async def test_stop_is_idempotent_and_404_is_a_different_path(client, db, project):
    """没有运行时的项目停一次也 success 并把 started 写成 0（幂等）；
 项目不存在 → 404，与另一条路径的 400 是两条不同路径"""
    pid = await project("未启动即停")
    await db.execute("UPDATE projects SET started = 1 WHERE id = ?", (pid,))
    await db.commit()

    resp = await client.post(f"/projects/{pid}/sandbox/stop")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"success": True}
    assert pid not in controller.runtimes
    db_row = await row(db, pid)
    assert db_row["status"] == "active", "停一次仍是 active（status 不由 stop 改）"
    assert db_row["started"] == 0

    again = await client.post(f"/projects/{pid}/sandbox/stop")
    assert again.status_code == 200 and again.json() == {"success": True}
    assert (await row(db, pid))["started"] == 0

    missing = new_pid()
    stopped = await client.post(f"/projects/{missing}/sandbox/stop")
    assert stopped.status_code == 404, stopped.text
    assert stopped.json() == {"detail": "项目不存在"}
    started = await client.post(f"/projects/{missing}/start")
    assert started.status_code == 404, started.text
    assert started.json() == {"detail": "项目不存在"}
    assert await controller.stop_project(missing) == {"success": True}

# ─── 重启自愈 ensure_runtime ────────────────────────

async def test_ensure_runtime_rebuilds_by_rerunning_start_project(
    client, db, project, monkeypatch
):
    """ensure_runtime 命中字典直接返回；否则只有 status=='active' 才重建，
 且重建是整段重跑 start_project（新建运行时覆盖字典、再写一次 started）；
 active 项目不再重复写 status，内存会话从 conversations 表恢复"""
    pid = await project("自愈")
    leader_card = (await client.get(f"/projects/{pid}")).json()["project"]["leader_id_card"]
    card = await assign_one(client, pid, position="产品经理", talent="产品经理")
    pm = await get_project_manager()
    await pm.save_conversation(project_id=pid, role="user", content="重启前说的话")
    await start_project(client, pid)

    old_rt = controller.runtimes[pid]
    old_agent = old_rt.agents[card]
    old_agent._conversation_history.append({"role": "user", "content": "内存里的话"})
    old_rt.chat_history.append("内存聊天")
    controller.runtimes.pop(pid)                       # 模拟进程重启：内存态全丢
    await db.execute("UPDATE projects SET started = 0 WHERE id = ?", (pid,))
    await db.commit()

    trace: list[str] = []
    trace_status_writes(monkeypatch, trace)

    rt = await controller.ensure_runtime(pid)
    assert rt is not None and rt is not old_rt, "重建出一个全新的 ProjectRuntime 覆盖字典"
    assert trace == ["started:1"], f"重建只补写 started：{trace}"
    assert controller.runtimes[pid] is rt
    db_row = await row(db, pid)
    assert db_row["status"] == "active" and db_row["started"] == 1

    assert list(rt.agents) == [leader_card, card]
    assert rt.agents[card] is not old_agent
    assert rt.agents[card]._conversation_history == [], "成员内存会话历史归零"
    contents = [m.content for m in rt.chat_history]
    assert contents[-1] == "重启前说的话", \
        "启动时从 conversations 表恢复用户/助手消息"
    assert contents[0].startswith("理解："), "创建轮次的 Leader 回复同样从库里恢复"
    assert rt.mode == "local", "重建时沙箱按原规则再走一遍（本机禁用 Docker → local）"
    assert old_agent._conversation_history == [{"role": "user", "content": "内存里的话"}]

    conv = await client.get(f"/projects/{pid}/conversations")
    assert conv.status_code == 200, conv.text
    assert "重启前说的话" in [c["content"] for c in conv.json()["conversations"]]

    trace.clear()                                      # 命中字典 → 直接返回，不重跑
    assert await controller.ensure_runtime(pid) is rt
    assert trace == []

async def test_state_without_runtime_is_empty_dict_skeleton(client, db, project):
    """/state 无运行时 → {"started":false,"mode":"none","agents":[],"blackboard":{},
 "chat_history":[]}，blackboard 是**空 dict**；archived / 项目不存在都让
 ensure_runtime 返回 None，但前者库里有行、后者连行都没有"""
    skeleton = {"started": False, "mode": "none", "agents": [], "blackboard": {},
                "chat_history": []}
    pm = await get_project_manager()
    pid = await project("归档不复活")
    rt = controller.runtimes.pop(pid)
    await rt.stop()
    await db.execute("UPDATE projects SET status='archived', started=1 WHERE id = ?", (pid,))
    await db.commit()
    got = await client.get(f"/projects/{pid}/state")
    assert got.status_code == 200, got.text
    assert got.json() == skeleton
    assert isinstance(got.json()["blackboard"], dict), "空 dict，不是空 list"
    assert pid not in controller.runtimes
    assert await pm.get_project(pid) is not None, "archived 有行，但 status != active"
    assert await controller.ensure_runtime(pid) is None
    assert (await row(db, pid))["started"] == 1, "ensure_runtime 不碰库里的 started"

    missing = new_pid()
    assert await pm.get_project(missing) is None, "不存在的项目连行都没有"
    assert await controller.ensure_runtime(missing) is None
    assert (await client.get(f"/projects/{missing}/state")).json() == skeleton
    assert missing not in controller.runtimes

async def test_blackboard_endpoint_has_no_sections_key(client, project):
    """GET .../blackboard 返回 {"blackboard": {...}}，没有 sections 键；
 响应里也没有 overview 分区"""
    pid = await project("黑板形状")
    resp = await client.get(f"/projects/{pid}/blackboard")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"blackboard"}
    assert "sections" not in body
    assert isinstance(body["blackboard"], dict)
    assert "overview" not in body["blackboard"]
    src = inspect.getsource(Controller.get_project_state)
    assert "sections" not in src and "overview" not in src

# ─── 归档 / 恢复 / 切换 ─────────────────────────────

async def test_archive_writes_twice_but_evicts_nothing(client, db, project, monkeypatch):
    """archive 两次写库（status='archived' 且 started=0），
 但不建/不摘运行时、不动容器、不删目录与文件（/health 的 active_runtimes 不变）"""
    pid = await project("归档")
    await assign_one(client, pid, position="测试工程师", talent="架构师")
    await start_project(client, pid)
    rt = controller.runtimes[pid]
    sandbox_dir = get_project_sandbox_dir(pid)
    memory_dir = get_project_memory_dir(pid)
    marker = sandbox_dir / "留在沙箱.txt"
    marker.write_text("不删", encoding="utf-8")
    n_before = (await client.get("/health")).json()["active_runtimes"]

    trace: list[str] = []
    trace_status_writes(monkeypatch, trace)

    resp = await client.post(f"/projects/{pid}/archive")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"project"}
    assert body["project"]["status"] == "archived"
    assert body["project"]["started"] == 0
    assert trace == ["status:archived", "started:0"], "archive 是两次写库"
    db_row = await row(db, pid)
    assert (db_row["status"], db_row["started"]) == ("archived", 0)

    assert controller.runtimes[pid] is rt, "归档不摘运行时"
    assert (await client.get("/health")).json()["active_runtimes"] == n_before
    assert sandbox_dir.is_dir() and memory_dir.is_dir(), "归档不删目录"
    assert marker.read_text(encoding="utf-8") == "不删", "归档不删文件"

async def test_restore_only_returns_active_never_lifts_started(client, db, project,
                                                                      monkeypatch):
    """restore 只回 status='active'，不把 started 抬回 1 ——
 "归档一个在跑的项目再恢复"得到 active + started=0，运行时全程不摘"""
    pid = await project("恢复")
    await assign_one(client, pid, position="产品经理", talent="产品经理")
    await start_project(client, pid)
    rt = controller.runtimes[pid]
    assert (await row(db, pid))["started"] == 1
    await client.post(f"/projects/{pid}/archive")
    assert (await row(db, pid))["started"] == 0

    trace: list[str] = []
    trace_status_writes(monkeypatch, trace)

    resp = await client.post(f"/projects/{pid}/restore")
    assert resp.status_code == 200, resp.text
    assert set(resp.json()) == {"project"}
    assert resp.json()["project"]["status"] == "active"
    assert resp.json()["project"]["started"] == 0
    assert trace == ["status:active"], "restore 只写 status，一次都不写 started"
    db_row = await row(db, pid)
    assert (db_row["status"], db_row["started"]) == ("active", 0)
    assert controller.runtimes[pid] is rt, "恢复同样不建/不摘运行时"

# ─── 删除 ───────────────────────────────────────────

async def test_delete_removes_row_and_whole_project_tree(client, db, project, capsys):
    """DELETE 成功 {"success": true}；项目目录整体 rmtree，sandbox/ 与 project_memory/
 连同文件一并消失；两条日志都打出来"""
    pid = await project("待删除")
    assert len(await positions(client, pid)) == 5, "内置 Leader 岗位 + 夹具补齐的 4 个普通岗位"
    name = project.last_body["name"]
    (get_project_sandbox_dir(pid) / "留着也没用.txt").write_text("x", encoding="utf-8")
    assert get_project_dir(pid).is_dir() and get_project_sandbox_dir(pid).is_dir()
    assert get_project_memory_dir(pid).is_dir()

    resp = await client.delete(f"/projects/{pid}")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"success": True}

    assert not get_project_dir(pid).exists()
    assert not get_project_sandbox_dir(pid).exists()
    assert not get_project_memory_dir(pid).exists()
    assert await row(db, pid) is None
    got = await client.get(f"/projects/{pid}")
    assert got.status_code == 404 and got.json() == {"detail": "项目不存在"}
    listed = (await client.get("/projects?status=all")).json()["projects"]
    assert pid not in [p["id"] for p in listed]

    out = capsys.readouterr().out
    assert f"[项目管理] 删除项目目录: {get_project_dir(pid)}" in out
    assert f"[项目管理] 删除项目: {name} ({pid})" in out

async def test_delete_unknown_project_returns_false_then_404(client, db):
    """项目不存在 → delete_project 返回 False → 路由 404 {"detail": "项目不存在"}"""
    missing = new_pid()
    pm = await get_project_manager()
    assert await pm.delete_project(missing) is False
    resp = await client.delete(f"/projects/{missing}")
    assert resp.status_code == 404, resp.text
    assert resp.json() == {"detail": "项目不存在"}
    assert missing not in controller.runtimes

async def test_destroy_exception_only_prints_a_warning(client, db, project, monkeypatch,
                                                             capsys):
    """销毁抛任何异常都只打印「沙箱销毁警告」，不影响删除成功（记录与目录照删）"""
    async def boom(self):
        raise RuntimeError("docker daemon 挂了")

    monkeypatch.setattr(SandboxRuntime, "destroy", boom)
    pid = await project("销毁报错")
    resp = await client.delete(f"/projects/{pid}")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"success": True}
    assert await row(db, pid) is None
    assert not get_project_dir(pid).exists()
    assert "[项目管理] 沙箱销毁警告: docker daemon 挂了" in capsys.readouterr().out

# ─── 缺陷登记（不是契约）───────────────────────────

async def test_delete_stops_and_removes_the_runtime(client, db, project):
    """删除运行中的 active 项目会先摘运行时，再删记录与目录。

 `DELETE /projects/{pid}` 走 `Controller.delete_project`：
 运行时不残留、`/health` 的 active_runtimes 立即下降。
 """
    pid = await project("删后干净")
    card = await assign_one(client, pid, position="开发工程师", talent="开发工程师")
    await start_project(client, pid)
    rt = controller.runtimes[pid]
    n_before = (await client.get("/health")).json()["active_runtimes"]

    resp = await client.delete(f"/projects/{pid}")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"success": True}

    assert await row(db, pid) is None, "记录被删了"
    assert not get_project_dir(pid).exists(), "目录被 rmtree 了"
    assert pid not in controller.runtimes, "运行时被摘除"
    assert rt.started is False, "运行时已停止"
    assert card in rt.agents, "停止运行时不清空成员对象（数据保留语义）"
    assert (await client.get("/health")).json()["active_runtimes"] == n_before - 1

# ─── PUT 更新项目 ───────────────────────────────────────

async def test_put_writes_the_two_fields_and_only_moves_updated_at(client, db, project):
    """PUT 只改 name/description；created_at 不动、updated_at 是 datetime.now 的 naive ISO

 要求可观察的四件事：响应体就是 `SELECT *` 回读的那一行（**9 键、含 `started`**）、
 两列都写进去、`updated_at` 换了而 `created_at` 没换、
 除 `projects` 一行外不牵连任何表。
 """
    pid = await project("更新项目")
    before = await row(db, pid)

    resp = await client.put(f"/projects/{pid}",
                            json={"name": "改过的名字", "description": "改过的描述"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body == {"project": await row(db, pid)}          # 响应 = 回读的行，没有别的键
    assert sorted(body["project"]) == [
        "created_at", "description", "id", "leader_id_card", "leader_status",
        "name", "runtime_mode", "started", "status", "updated_at",
    ]
    assert body["project"]["name"] == "改过的名字"
    assert body["project"]["description"] == "改过的描述"
    assert body["project"]["created_at"] == before["created_at"]
    assert body["project"]["updated_at"] != before["updated_at"]
    # naive 本地时间：微秒 6 位、没有时区后缀（不是 SQL CURRENT_TIMESTAMP 的 "YYYY-MM-DD HH:MM:SS"）
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}",
                        body["project"]["updated_at"]), body["project"]["updated_at"]
    assert await count_rows(db, "project_positions", pid) == 5

async def test_omitted_and_null_are_the_same_noop_that_skips_the_update(
    client, db, project, monkeypatch
):
    """省略与显式 null 等价（"这一列不改"，不是"清空"）；都不给时早退——一条 UPDATE 都不发

 `if not updates: return project` 那条分支是可观察的：空 body 的 PUT 仍然 200 + `{"project": …}`，
 但**库里连 `updated_at` 都没变**，且 spy 到 0 条 `UPDATE projects` 语句。
 """
    pid = await project("早退项目")
    baseline = await row(db, pid)

    issued: list[str] = []
    orig_execute = db.execute

    async def spy(sql, params=()):
        issued.append(sql)
        return await orig_execute(sql, params)

    monkeypatch.setattr(db, "execute", spy)

    for payload in ({}, {"name": None}, {"description": None},
                    {"name": None, "description": None}):
        resp = await client.put(f"/projects/{pid}", json=payload)
        assert resp.status_code == 200, (payload, resp.text)
        assert resp.json() == {"project": baseline}, payload
        assert await row(db, pid) == baseline, payload      # updated_at 也没动
    assert [s for s in issued if s.startswith("UPDATE projects")] == []

    # 只给一个字段 ⇒ 另一列保持原值（SET 子句逐个拼）
    only_name = await client.put(f"/projects/{pid}", json={"name": "只改名"})
    assert only_name.status_code == 200, only_name.text
    after = await row(db, pid)
    assert after["name"] == "只改名"
    assert after["description"] == baseline["description"]

async def test_description_can_still_be_cleared_while_name_blank_is_now_422(
    client, db, project
):
    """`description: ""` 仍是合法值（能把描述清空）；
 `name: ""` 返回 **422**；status/started/id 传了也没用；archived 项目照样能改
 """
    pid = await project("清空项目")
    original_name = project.last_body["name"]

    # 同一个 `""` 在两列上不同命：约束只挂在 name 上
    blank_name = await client.put(f"/projects/{pid}", json={"name": "", "description": ""})
    assert blank_name.status_code == 422, blank_name.text
    assert [(d["type"], d["loc"]) for d in blank_name.json()["detail"]] == \
        [("string_too_short", ["body", "name"])], blank_name.text
    assert (await row(db, pid))["name"] == original_name

    cleared = await client.put(f"/projects/{pid}", json={"description": ""})
    assert cleared.status_code == 200, cleared.text
    blanked = await row(db, pid)
    assert blanked["name"] == original_name and blanked["description"] == ""

    # 想借 PUT 改状态/启动位/主键：三个额外键全部被 pydantic 忽略
    hijack = await client.put(
        f"/projects/{pid}",
        json={"name": "带额外字段", "status": "archived", "started": 1, "id": "劫持"},
    )
    assert hijack.status_code == 200, hijack.text
    after = await row(db, pid)
    assert after["name"] == "带额外字段"
    assert after["status"] == "active" and after["started"] == 1
    assert after["id"] == pid

    # 归档后 PUT 仍然可用，且不改 status（无状态守卫）
    await client.post(f"/projects/{pid}/archive")
    archived_row = await row(db, pid)
    assert archived_row["status"] == "archived" and archived_row["started"] == 0
    renamed = await client.put(f"/projects/{pid}", json={"name": "归档后改名"})
    assert renamed.status_code == 200, renamed.text
    final = await row(db, pid)
    assert final["name"] == "归档后改名"
    assert final["status"] == "archived" and final["started"] == 0

async def test_unknown_project_404_but_body_type_422_comes_first(client, db):
    """未知 pid → 404 `{"detail": "项目不存在"}`；name 非字符串 → 422 + detail 数组

 两条错误分支的**先后顺序**也要钉：体校验发生在 handler 之前，
 所以"未知 pid + 错类型"得到的是 422 而不是 404（ 的通用约定在这条路由上成立）。
 """
    missing = await client.put("/projects/s005-11不存在", json={"name": "x"})
    assert missing.status_code == 404
    assert missing.json() == {"detail": "项目不存在"}

    bad = await client.put("/projects/s005-11不存在", json={"name": 123})
    assert bad.status_code == 422, bad.text
    detail = bad.json()["detail"]
    assert detail[0]["loc"] == ["body", "name"]
    assert detail[0]["type"] == "string_type"

    # 缺 name 只有 POST 侧能量到（PUT 两个字段都有默认值）
    no_name = await client.post("/projects", json={"description": "没有名字"})
    assert no_name.status_code == 422, no_name.text
    assert no_name.json()["detail"][0]["type"] == "missing"

async def test_post_name_rejects_the_three_shapes_and_creates_nothing(
    client, db, reaper
):
    """`min_length=1` / `pattern=\\S` / `max_length=120` 三型各自 422，
 `ctx` 逐字给出边界值；**被拒的 POST 既不写库也不建目录**（体校验在 `create_project` 之前）
 """
    projects_dir = get_project_dir(new_pid()).parent
    rows_before = (await db.fetch_one("SELECT COUNT(*) AS n FROM projects"))["n"]
    dirs_before = len(list(projects_dir.iterdir()))

    for payload, expected_type, expected_ctx in (
        ({"name": ""}, "string_too_short", {"min_length": 1}),
        ({"name": "   "}, "string_pattern_mismatch", {"pattern": r"\S"}),
        ({"name": "\t\n"}, "string_pattern_mismatch", {"pattern": r"\S"}),
        ({"name": "x" * 121}, "string_too_long", {"max_length": 120}),
    ):
        resp = await client.post("/projects", json=payload)
        assert resp.status_code == 422, (payload, resp.text)
        detail = resp.json()["detail"]
        assert len(detail) == 1, (payload, detail)
        assert detail[0]["loc"] == ["body", "name"], (payload, detail)
        assert detail[0]["type"] == expected_type, (payload, detail)
        assert detail[0]["ctx"] == expected_ctx, (payload, detail)

    assert (await db.fetch_one("SELECT COUNT(*) AS n FROM projects"))["n"] == rows_before
    assert len(list(projects_dir.iterdir())) == dirs_before, "被拒的 POST 不该留下项目目录"

    # 边界另一侧：正好 120 个字符要过（钉住"120 不是 119 也不是 121"这个具体数）
    ok = await client.post("/projects", json={"name": "x" * 120, "description": "满格"})
    assert ok.status_code == 200, ok.text
    reaper.append(ok.json()["project"]["id"])

async def test_the_edge_validates_but_does_not_trim_the_name(client, db, reaper):
    """名字只要求"至少有一个非空白字符"，**不做 strip** ⇒
 前后带空白的名字原样入库、原样回显（前端也不修剪）"""
    resp = await client.post("/projects", json={"name": " 张三 ", "description": "带空白"})
    assert resp.status_code == 200, resp.text
    pid = resp.json()["project"]["id"]
    reaper.append(pid)
    assert resp.json()["project"]["name"] == " 张三 "
    assert (await row(db, pid))["name"] == " 张三 "
    assert (await client.get(f"/projects/{pid}")).json()["project"]["name"] == " 张三 "

async def test_description_allows_blank_but_caps_length_and_orders_detail(
    client, db, reaper
):
    """描述允许空、上限 2000（POST/PUT 两侧同一条约束）；
 一次请求里两列都非法 ⇒ `detail` 两条，**顺序按字段声明序**（name 先于 description）"""
    ok = await client.post("/projects", json={"name": "满格描述", "description": "d" * 2000})
    assert ok.status_code == 200, ok.text
    pid = ok.json()["project"]["id"]
    reaper.append(pid)

    over = await client.post("/projects", json={"name": "超格描述", "description": "d" * 2001})
    assert over.status_code == 422, over.text
    assert [(d["type"], d["loc"]) for d in over.json()["detail"]] == \
        [("string_too_long", ["body", "description"])], over.text

    over_put = await client.put(f"/projects/{pid}", json={"description": "d" * 2001})
    assert over_put.status_code == 422, over_put.text
    assert (await row(db, pid))["description"] == "d" * 2000, "被拒的 PUT 不能改动行"

    both = await client.post("/projects", json={"name": "", "description": "d" * 2001})
    assert both.status_code == 422, both.text
    assert [(d["type"], d["loc"]) for d in both.json()["detail"]] == [
        ("string_too_short", ["body", "name"]),
        ("string_too_long", ["body", "description"]),
    ], both.text

