"""多线并行执行与成员隔离

任务执行走脚本化假 LLM；消息记录用于验证系统提示词逐字节一致与任务上下文隔离。
"""

import asyncio
import json
import time
import uuid
from pathlib import Path

import pytest

import backend.core.project_runtime as pr_mod
from backend.core.controller import controller

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]

LEADER_REPLY = """理解：推进项目目标。
下一步：继续执行任务。
已安排：无
需要你决定：无

```leader-meta
{"understanding": "推进项目目标。", "next_steps": ["继续执行任务"], "assignments": [], "decisions_needed": []}
```"""

MEMBER_REPLY = "成员产出：已经完成任务。"


class _FakeHub:
    """Leader 与成员共用的脚本化客户端；按工具清单区分两类调用。"""

    def __init__(self):
        self.calls: list[dict] = []
        self.member_calls: list[dict] = []
        self.leader_calls: list[dict] = []
        self.gate: asyncio.Event | None = None
        self.fail_member_attempts = 0
        self.member_reply = MEMBER_REPLY

    def __call__(self, model=None):
        return _FakeClient(self)

    @staticmethod
    def _is_leader(tools) -> bool:
        return any(
            isinstance(t, dict) and t.get("function", {}).get("name") == "complete_project"
            for t in (tools or [])
        )

    async def reply(self, messages, tools=None):
        record = {"messages": messages, "tools": tools}
        self.calls.append(record)
        if self._is_leader(tools):
            self.leader_calls.append(record)
            return LEADER_REPLY
        self.member_calls.append(record)
        if self.fail_member_attempts > 0:
            self.fail_member_attempts -= 1
            raise RuntimeError("模拟成员执行失败")
        if self.gate is not None:
            await self.gate.wait()
        return self.member_reply


class _FakeClient:
    def __init__(self, hub: _FakeHub):
        self.hub = hub
        self.model = "fake"

    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        return await self.hub.reply(messages, tools=None)

    async def chat_stream(self, messages, temperature=0.7, max_tokens=2048):
        yield await self.hub.reply(messages, tools=None)

    async def chat_with_tools(self, messages, tools, temperature=0.7, max_tokens=2048):
        return await self.hub.reply(messages, tools=tools)


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    from backend.core import leader_budget

    hub = _FakeHub()
    monkeypatch.setattr(pr_mod, "LLMClient", hub)
    monkeypatch.delenv("INFINICORP_DISABLE_LLM", raising=False)
    original = dict(leader_budget._config)
    leader_budget.configure_from_env()
    yield hub
    leader_budget._config.clear()
    leader_budget._config.update(original)


@pytest.fixture
async def project(client):
    created: list[str] = []

    async def _make(name: str = "项目") -> dict:
        resp = await client.post(
            "/projects",
            json={"name": f"{name}-{uuid.uuid4().hex[:6]}", "description": "spec"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        created.append(body["project"]["id"])
        return body

    yield _make

    for pid in created:
        await client.delete(f"/projects/{pid}")


@pytest.fixture
async def talent(client, db):
    ids: list[str] = []

    async def _make(**payload) -> dict:
        body = {"system_prompt": "你是测试成员。", **payload}
        resp = await client.post("/talent", json=body)
        assert resp.status_code == 200, resp.text
        profile = resp.json()
        ids.append(profile["id_card"])
        return profile

    yield _make

    for id_card in ids:
        resp = await client.delete(f"/talent/{id_card}")
        if resp.status_code != 200:
            await db.execute("DELETE FROM agents WHERE id_card = ?", (id_card,))
            await db.commit()


async def _create_position(client, pid: str, title: str, responsibility: str) -> dict:
    resp = await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": title, "responsibility": responsibility},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["position"]


async def _add_member(client, pid: str, talent, title: str = "执行工程师") -> tuple[dict, dict]:
    member = await talent(name=f"成员-{uuid.uuid4().hex[:4]}")
    pos = await _create_position(client, pid, title, f"{title}职责-{uuid.uuid4().hex[:4]}")
    resp = await client.post(
        f"/projects/{pid}/team/positions/{pos['id']}/assign",
        json={"id_card": member["id_card"]},
    )
    assert resp.status_code == 200, resp.text
    return member, pos


async def _activity(db, pid: str) -> list[dict]:
    rows = await db.fetch_all(
        "SELECT * FROM activity_log WHERE project_id = ? ORDER BY id ASC", (pid,)
    )
    for row in rows:
        row["detail"] = json.loads(row["detail"] or "{}")
    return rows


async def _wait_for(predicate, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("等待条件超时")


async def _wait_attempts_done(rt, timeout: float = 8.0):
    await _wait_for(lambda: _attempts_idle(rt), timeout=timeout)
    # 让完成事件触发的 Leader 轮次也有机会开始
    await asyncio.sleep(0.02)


async def _attempts_idle(rt) -> bool:
    return not rt._attempt_tasks and all(v == 0 for v in rt._active_tasks.values())


async def _member_calls_at_least(hub, count: int) -> bool:
    return len(hub.member_calls) >= count


async def _has_trigger(db, pid: str, trigger: str) -> bool:
    rows = await _activity(db, pid)
    return any(
        row["type"] == "context_read" and row["detail"].get("trigger") == trigger
        for row in rows
    )


def _instruction_text(call: dict) -> str:
    return "\n".join(
        m.get("content", "") for m in call["messages"] if m.get("role") == "user"
    )


def _system_text(call: dict) -> str:
    return "\n".join(
        m.get("content", "") for m in call["messages"] if m.get("role") == "system"
    )


# ─── 单个智能体最多 5 个并行任务 ──────────────────────


async def test_sixth_dispatch_is_rejected_without_task_or_attempt(
    client, project, talent, db, fake_llm
):
    """已有 5 个执行中任务时第 6 个派发 400，不建任务/尝试，日志 reason=parallel_limit"""
    body = await project()
    pid = body["project"]["id"]
    member, _ = await _add_member(client, pid, talent)
    rt = controller.runtimes[pid]
    fake_llm.gate = asyncio.Event()

    for idx in range(5):
        result = await rt.dispatch_task(f"并行任务{idx}", f"说明{idx}", member["id_card"])
        assert result["success"] is True, result

    sixth = await rt.dispatch_task("第六个任务", "不该创建", member["id_card"])
    assert sixth["success"] is False
    assert sixth["status_code"] == 400
    assert sixth["error"] == "单个智能体最多同时执行 5 个任务"

    tasks = (await client.get(f"/projects/{pid}/leader/tasks")).json()["tasks"]
    assert len(tasks) == 5
    assert all(t["title"] != "第六个任务" for t in tasks)
    attempts = await db.fetch_all(
        "SELECT * FROM task_attempts WHERE project_id = ?", (pid,)
    )
    assert len(attempts) == 5
    logs = await _activity(db, pid)
    rejected = [
        x for x in logs if x["type"] == "task_assigned" and x["result"] == "rejected"
    ]
    assert rejected and rejected[-1]["detail"]["reason"] == "parallel_limit"
    state = (await client.get(f"/projects/{pid}/state")).json()
    active = next(
        a for a in state["agents"] if a["id_card"] == member["id_card"]
    )
    assert active["active_task_count"] == 5

    fake_llm.gate.set()
    await _wait_attempts_done(rt)

    again = await rt.dispatch_task("第六个任务", "现在可以了", member["id_card"])
    assert again["success"] is True
    await _wait_attempts_done(rt)


# ─── 并行调用共用同一套系统提示词 ─────────────────────


async def test_parallel_tasks_share_byte_identical_system_prompt(
    client, project, talent, fake_llm
):
    """同一智能体两个并行任务的系统提示词逐字节相同，且不含任务 id / 指令原文"""
    body = await project()
    pid = body["project"]["id"]
    member, _ = await _add_member(client, pid, talent)
    rt = controller.runtimes[pid]
    fake_llm.gate = asyncio.Event()

    first = await rt.dispatch_task("任务甲-标记甲", "指令甲-不进门", member["id_card"])
    second = await rt.dispatch_task("任务乙-标记乙", "指令乙-不进门", member["id_card"])
    await _wait_for(lambda: _member_calls_at_least(fake_llm, 2))

    calls = fake_llm.member_calls[-2:]
    system_a, system_b = _system_text(calls[0]), _system_text(calls[1])
    assert system_a == system_b, "同一智能体的并行尝试必须共用逐字节相同的系统提示词"
    for marker in (
        first["task"]["id"], second["task"]["id"],
        "任务甲-标记甲", "任务乙-标记乙", "指令甲-不进门", "指令乙-不进门",
    ):
        assert marker not in system_a, marker

    fake_llm.gate.set()
    await _wait_attempts_done(rt)


# ─── 每个任务只带自己的上下文 ────────────────────────


async def test_task_context_contains_only_its_own_instruction(
    client, project, talent, fake_llm
):
    """任务 A 的上下文不出现任务 B 的 id / 指令 / 产出；两任务同时执行互不等待"""
    body = await project()
    pid = body["project"]["id"]
    member, _ = await _add_member(client, pid, talent)
    rt = controller.runtimes[pid]
    fake_llm.gate = asyncio.Event()

    a = await rt.dispatch_task("任务甲", "只属于甲的指令", member["id_card"])
    b = await rt.dispatch_task("任务乙", "只属于乙的指令", member["id_card"])
    await _wait_for(lambda: _member_calls_at_least(fake_llm, 2))
    assert rt._active_tasks[member["id_card"]] == 2, "两个任务必须同时处于执行中"

    for call in fake_llm.member_calls[-2:]:
        text = _instruction_text(call)
        has_a = a["task"]["id"] in text or "只属于甲的指令" in text
        has_b = b["task"]["id"] in text or "只属于乙的指令" in text
        assert has_a != has_b, "每个任务的上下文只能出现自己的任务内容"
        assert "成员产出：" not in text, "不能带入其它任务的产出"

    fake_llm.gate.set()
    await _wait_attempts_done(rt)


async def test_retry_context_contains_only_its_own_prior_attempts(
    client, project, talent, fake_llm
):
    """重试上下文只带本任务此前尝试的摘要，不带其它任务的内容"""
    body = await project()
    pid = body["project"]["id"]
    member, _ = await _add_member(client, pid, talent)
    rt = controller.runtimes[pid]

    fake_llm.fail_member_attempts = 1
    first = await rt.dispatch_task("任务甲", "甲的指令", member["id_card"])
    await _wait_attempts_done(rt)
    fake_llm.member_reply = "甲任务的重试产出"
    retry = await rt.dispatch_task(task_id=first["task"]["id"])
    assert retry["success"] is True
    await _wait_attempts_done(rt)

    retry_call = fake_llm.member_calls[-1]
    text = _instruction_text(retry_call)
    assert first["task"]["id"] in text
    assert "模拟成员执行失败" in text, "重试要带本任务上次失败原因"
    assert "甲的指令" in text


# ─── 产出独立记录、互不覆盖 ──────────────────────────


async def test_each_attempt_has_independent_output_and_detail_endpoint(
    client, project, talent, db, fake_llm
):
    """重试产生新 attempt，旧输出保留；详情接口按 attempt 升序；黑板 detail 带 task/attempt id"""
    body = await project()
    pid = body["project"]["id"]
    member, _ = await _add_member(client, pid, talent)
    rt = controller.runtimes[pid]

    fake_llm.fail_member_attempts = 1
    first = await rt.dispatch_task("会先失败的任务", "先失败再重试", member["id_card"])
    await _wait_attempts_done(rt)
    fake_llm.member_reply = "第二次尝试的独立产出"
    await rt.dispatch_task(task_id=first["task"]["id"])
    await _wait_attempts_done(rt)

    detail = (
        await client.get(f"/projects/{pid}/leader/tasks/{first['task']['id']}")
    ).json()
    attempts = detail["attempts"]
    assert [a["attempt"] for a in attempts] == [1, 2]
    assert [a["status"] for a in attempts] == ["failed", "success"]
    assert attempts[0]["output"] == ""
    assert attempts[1]["output"] == "第二次尝试的独立产出"
    for item in attempts:
        for key in (
            "task_id", "attempt_id", "agent_id", "started_at",
            "finished_at", "status", "output",
        ):
            assert key in item
        assert item["task_id"] == first["task"]["id"]

    tasks = (await client.get(f"/projects/{pid}/leader/tasks")).json()["tasks"]
    assert tasks[0]["attempt_count"] == 2

    entries = await db.fetch_all(
        "SELECT * FROM blackboard_entries WHERE project_id = ? AND block = 'artifacts' "
        "ORDER BY id ASC",
        (pid,),
    )
    assert entries
    matched = False
    for entry in entries:
        payload = json.loads(entry["detail"] or "{}")
        if payload.get("task_id") == first["task"]["id"]:
            assert payload["attempt_id"] == attempts[1]["attempt_id"]
            matched = True
    assert matched, "任务产出写黑板时 detail 必须带 task_id 与 attempt_id"

    missing = await client.get(f"/projects/{pid}/leader/tasks/不存在的任务")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "任务不存在"


# ─── 用户消息只由 Leader 回复 ────────────────────────


async def test_user_chat_is_leader_only_and_independent_of_member_count(
    client, project, talent, fake_llm
):
    """用户消息只产生 Leader 回复；成员任务不进入聊天历史；Leader 调用数不随成员数增加"""
    body = await project()
    pid = body["project"]["id"]
    for idx in range(3):
        await _add_member(client, pid, talent, title=f"成员岗位{idx}")

    before = len(fake_llm.leader_calls)
    resp = await client.post(f"/projects/{pid}/chat", json={"content": "大家开工"})
    assert resp.status_code == 200
    assert len(fake_llm.leader_calls) == before + 1, "一次用户消息只触发一次 Leader 调用"
    assert len(fake_llm.member_calls) == 0, "用户消息不直接触发成员"

    history = (await client.get(f"/projects/{pid}/chat/history")).json()["messages"]
    leader_id = body["leader"]["id_card"]
    assistant_ids = {m["agent_id"] for m in history if m["role"] == "assistant"}
    assert assistant_ids == {leader_id}

    member, _ = await _add_member(client, pid, talent, title="执行岗位")
    rt = controller.runtimes[pid]
    await rt.dispatch_task("后台任务", "不应进入聊天历史", member["id_card"])
    await _wait_attempts_done(rt)
    history = (await client.get(f"/projects/{pid}/chat/history")).json()["messages"]
    assert all(
        m["agent_id"] == leader_id for m in history if m["role"] == "assistant"
    )
    assert member["id_card"] not in {m["agent_id"] for m in history}


# ─── 互不依赖的任务可以同时派发 ──────────────────────


async def test_tasks_for_different_members_overlap_in_time(
    client, project, talent, db, fake_llm
):
    """不同成员的两个任务同时执行，started_at / finished_at 区间相交"""
    body = await project()
    pid = body["project"]["id"]
    member_a, _ = await _add_member(client, pid, talent, title="甲岗位")
    member_b, _ = await _add_member(client, pid, talent, title="乙岗位")
    rt = controller.runtimes[pid]
    fake_llm.gate = asyncio.Event()

    a = await rt.dispatch_task("甲任务", "", member_a["id_card"])
    b = await rt.dispatch_task("乙任务", "", member_b["id_card"])
    assert rt._active_tasks[member_a["id_card"]] == 1
    assert rt._active_tasks[member_b["id_card"]] == 1
    fake_llm.gate.set()
    await _wait_attempts_done(rt)

    rows = await db.fetch_all(
        "SELECT * FROM task_attempts WHERE project_id = ? ORDER BY attempt_id", (pid,)
    )
    by_task = {r["task_id"]: r for r in rows}
    first, second = by_task[a["task"]["id"]], by_task[b["task"]["id"]]
    assert first["started_at"] < second["finished_at"]
    assert second["started_at"] < first["finished_at"]
    assert first["status"] == second["status"] == "success"


# ─── 同一智能体的并行任务互不影响 ────────────────────


async def test_one_failure_does_not_change_other_tasks(
    client, project, talent, db, fake_llm
):
    """同一智能体并行任务中一个失败，其它任务照常完成，计数互不合并"""
    body = await project()
    pid = body["project"]["id"]
    member, _ = await _add_member(client, pid, talent)
    rt = controller.runtimes[pid]

    fake_llm.fail_member_attempts = 1
    failed = await rt.dispatch_task("会失败的任务", "", member["id_card"])
    ok = await rt.dispatch_task("会成功的任务", "", member["id_card"])
    await _wait_attempts_done(rt)

    detail_failed = (
        await client.get(f"/projects/{pid}/leader/tasks/{failed['task']['id']}")
    ).json()
    detail_ok = (
        await client.get(f"/projects/{pid}/leader/tasks/{ok['task']['id']}")
    ).json()
    assert detail_failed["task"]["status"] == "in_progress"
    assert detail_ok["task"]["status"] == "done"
    assert detail_ok["attempts"][-1]["output"] == MEMBER_REPLY
    counts = await db.fetch_all(
        "SELECT id, failure_count FROM tasks WHERE project_id = ?", (pid,)
    )
    by_id = {r["id"]: r["failure_count"] for r in counts}
    assert by_id[failed["task"]["id"]] == 1
    assert by_id[ok["task"]["id"]] == 0, "一次成功使自己的连续失败计数归零"


# ─── 连续失败 10 次后执行者停止并汇报 Leader ──────────


async def test_ten_consecutive_failures_stop_task_and_notify_leader(
    client, project, talent, db, fake_llm
):
    """第 10 次失败后任务 failed、日志 failure_count=10、触发 Leader；第 11 次不会自动发生"""
    body = await project()
    pid = body["project"]["id"]
    member, _ = await _add_member(client, pid, talent)
    rt = controller.runtimes[pid]
    fake_llm.fail_member_attempts = 100

    first = await rt.dispatch_task("必然失败的任务", "", member["id_card"])
    task_id = first["task"]["id"]
    await _wait_attempts_done(rt)
    for _ in range(9):
        result = await rt.dispatch_task(task_id=task_id)
        assert result["success"] is True
        await _wait_attempts_done(rt)

    detail = (await client.get(f"/projects/{pid}/leader/tasks/{task_id}")).json()
    assert detail["task"]["status"] == "failed"
    assert len(detail["attempts"]) == 10
    assert all(a["status"] == "failed" for a in detail["attempts"])
    await _wait_for(lambda: _has_trigger(db, pid, "member_task_failed"))
    logs = await _activity(db, pid)
    failure = next(x for x in logs if x["type"] == "task_failure")
    assert failure["detail"]["failure_count"] == 10
    assert any(
        x["type"] == "context_read" and x["detail"]["trigger"] == "member_task_failed"
        for x in logs
    ), "第 10 次失败要触发 Leader 一轮推进"

    await asyncio.sleep(0.05)
    assert len(
        await db.fetch_all(
            "SELECT * FROM task_attempts WHERE project_id = ? AND task_id = ?",
            (pid, task_id),
        )
    ) == 10, "第 11 次执行不会自动发生"
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["status"] == "active" and row["leader_status"] == "working", \
        "单个任务连续失败不会自动暂停项目"


# ─── 失败后的决定权在 Leader ─────────────────────────


async def test_leader_can_retry_or_correct_after_ten_failures(
    client, project, talent, db, fake_llm
):
    """Leader 重试从 0 开始计数；Leader 自己修正产出保存为新尝试，不覆盖失败尝试"""
    body = await project()
    pid = body["project"]["id"]
    member, _ = await _add_member(client, pid, talent)
    rt = controller.runtimes[pid]
    fake_llm.fail_member_attempts = 10

    first = await rt.dispatch_task("十次失败的任务", "", member["id_card"])
    task_id = first["task"]["id"]
    await _wait_attempts_done(rt)
    for _ in range(9):
        await rt.dispatch_task(task_id=task_id)
        await _wait_attempts_done(rt)
    assert (await rt.task_manager.get(task_id))["status"] == "failed"

    fake_llm.fail_member_attempts = 0
    retry = await rt.dispatch_task(task_id=task_id)
    assert retry["success"] is True
    await _wait_attempts_done(rt)
    task = await rt.task_manager.get(task_id)
    assert task["status"] == "done"
    assert await rt.task_manager.failure_count(task_id) == 0
    assert await rt.task_manager.attempt_count(task_id) == 11

    # 另一个任务：先失败一次，再由 Leader 自己修正产出
    leader = rt.leader
    fake_llm.fail_member_attempts = 1
    corrected = await rt.dispatch_task("需要修正的任务", "", member["id_card"])
    await _wait_attempts_done(rt)
    result = await rt.correct_task(corrected["task"]["id"], "Leader 修正后的产出")
    assert result["success"] is True
    detail = (
        await client.get(f"/projects/{pid}/leader/tasks/{corrected['task']['id']}")
    ).json()
    assert [a["status"] for a in detail["attempts"]] == ["failed", "success"]
    assert detail["attempts"][-1]["agent_id"] == leader.id
    assert detail["attempts"][-1]["output"] == "Leader 修正后的产出"
    assert detail["attempts"][0]["output"] == "", "原失败尝试不被覆盖"
    assert detail["task"]["status"] == "done"

    # 放弃：任务状态可以改为 cancelled
    fake_llm.fail_member_attempts = 1
    abandoned = await rt.dispatch_task("要放弃的任务", "", member["id_card"])
    await _wait_attempts_done(rt)
    await rt.task_manager.update(abandoned["task"]["id"], status="cancelled")
    assert (await rt.task_manager.get(abandoned["task"]["id"]))["status"] == "cancelled"
    info = (await client.get(f"/projects/{pid}/leader")).json()
    assert info["state"] not in ("waiting_user", "paused")


# ─── 并行状态可观察 ────────────────────────────────


async def test_state_active_task_count_and_task_list_shape(
    client, project, talent, fake_llm
):
    """/state 每个成员带 active_task_count（0~5），任务清单可同时有多个 in_progress"""
    body = await project()
    pid = body["project"]["id"]
    member, _ = await _add_member(client, pid, talent)
    rt = controller.runtimes[pid]
    fake_llm.gate = asyncio.Event()

    await rt.dispatch_task("并行一", "", member["id_card"])
    await rt.dispatch_task("并行二", "", member["id_card"])
    state = (await client.get(f"/projects/{pid}/state")).json()
    info = next(a for a in state["agents"] if a["id_card"] == member["id_card"])
    assert info["active_task_count"] == 2
    assert 0 <= info["active_task_count"] <= 5

    tasks = (await client.get(f"/projects/{pid}/leader/tasks")).json()["tasks"]
    in_progress = [t for t in tasks if t["status"] == "in_progress"]
    assert len(in_progress) == 2
    for task in tasks:
        for key in (
            "id", "title", "status", "assignee_id_card",
            "attempt_count", "created_at", "updated_at",
        ):
            assert key in task

    fake_llm.gate.set()
    await _wait_attempts_done(rt)
    state = (await client.get(f"/projects/{pid}/state")).json()
    info = next(a for a in state["agents"] if a["id_card"] == member["id_card"])
    assert info["active_task_count"] == 0


# ─── Leader 自己的执行不占成员并行名额 ──────────────


async def test_leader_actions_do_not_consume_member_parallel_slots(
    client, project, talent, fake_llm
):
    """成员 5 个任务满载时 Leader 仍可执行动作；Leader 尝试不计入任何成员名额"""
    body = await project()
    pid = body["project"]["id"]
    member, _ = await _add_member(client, pid, talent)
    rt = controller.runtimes[pid]
    fake_llm.gate = asyncio.Event()
    for idx in range(5):
        await rt.dispatch_task(f"满载任务{idx}", "", member["id_card"])

    leader = rt.leader
    output, _ = await leader.handle_leader_tool("task_list", {})
    assert "tasks" in output
    assert rt._active_tasks.get(leader.id, 0) == 0
    assert rt._active_tasks[member["id_card"]] == 5

    fake_llm.gate.set()
    await _wait_attempts_done(rt)
    corrected = await rt.correct_task(
        (await rt.task_manager.list())[0]["id"], "Leader 自查产出"
    )
    assert corrected["success"] is True
    assert corrected["attempt"]["agent_id"] == leader.id
    assert rt._active_tasks.get(leader.id, 0) == 0