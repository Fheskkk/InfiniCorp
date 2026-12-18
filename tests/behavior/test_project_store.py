"""项目专属持久存储与内部日志"""
import hashlib
import json
import sqlite3
from datetime import datetime

import pytest

from backend.core.activity_log import ActivityLog
from backend.core.blackboard import Blackboard
from backend.core.project_manager import ProjectManager
from backend.core.project_store import ProjectStore
from backend.core.task_manager import TaskManager
from backend.models.agent_profile import AgentProfile


async def _initialized(tmp_path, project_id="project-a", **kwargs):
    store = ProjectStore(project_id, data_root=tmp_path)
    await store.initialize(
        name=kwargs.pop("name", "项目甲"),
        description=kwargs.pop("description", "项目描述"),
        leader_id_card=kwargs.pop("leader_id_card", "123456789012345678"),
        **kwargs,
    )
    return store


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def test_layout_and_manifest(tmp_path):
    """项目目录、数据库、工作区、记忆、日志与无密钥清单齐备"""
    store = await _initialized(tmp_path)
    try:
        assert store.project_dir == tmp_path / "projects" / "project-a"
        assert store.db_path.is_file()
        assert store.workspace_dir.is_dir()
        assert store.memory_dir.is_dir()
        assert store.logs_dir.is_dir()
        manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
        assert manifest == {
            "schema_version": 2,
            "project_id": "project-a",
            "name": "项目甲",
            "leader_id_card": "123456789012345678",
            "created_at": manifest["created_at"],
        }
        assert "LLM_API_KEY" not in store.manifest_path.read_text(encoding="utf-8")
    finally:
        await store.close()


async def test_explicit_project_dir_is_used_directly(tmp_path):
    """显式指定项目目录（容器挂载点）时直接使用，不再拼接 projects/id"""
    mount = tmp_path / "infinicorp"
    store = ProjectStore("project-a", data_root=tmp_path, project_dir=mount)
    await store.initialize(name="容器项目")
    try:
        assert store.project_dir == mount
        assert store.db_path == mount / "project.db"
        assert store.workspace_dir.is_dir()
        assert store.memory_dir.is_dir()
        assert store.logs_dir.is_dir()
        assert not (tmp_path / "projects").exists()
    finally:
        await store.close()


async def test_identity_and_idempotent_initialize(tmp_path):
    """初始化保留项目身份与状态，重复初始化不覆盖项目行"""
    created_at = "2026-12-08T01:02:03"
    store = await _initialized(
        tmp_path,
        created_at=created_at,
        updated_at=created_at,
        started=True,
    )
    project = await store.get_project()
    assert project["id"] == "project-a"
    assert project["name"] == "项目甲"
    assert project["description"] == "项目描述"
    assert project["leader_id_card"] == "123456789012345678"
    assert project["status"] == "active"
    assert project["leader_status"] == "working"
    assert project["started"] == 1
    assert project["created_at"] == created_at
    assert project["updated_at"] == created_at
    await store.close()

    reopened = ProjectStore("project-a", data_root=tmp_path)
    await reopened.initialize(name="不应覆盖", description="不应覆盖", leader_id_card="x")
    assert (await reopened.get_project())["name"] == "项目甲"
    await reopened.close()


async def test_self_contained_schema_and_agent_snapshot(tmp_path):
    """项目库含项目协作与持久事件表，成员快照可跨连接恢复"""
    store = await _initialized(tmp_path)
    profile = AgentProfile(
        id_card="123456789012345678",
        name="项目 Leader",
        system_prompt="负责项目",
        recommended_model="model-a",
        is_leader=True,
        created_at=datetime.fromisoformat("2026-12-08T01:02:03"),
        updated_at=datetime.fromisoformat("2026-12-08T01:02:03"),
    )
    await store.save_agent_snapshot(profile)
    rows = await store.db.fetch_all("SELECT name FROM sqlite_master WHERE type='table'")
    tables = {row["name"] for row in rows}
    assert {
        "projects", "agents", "project_positions", "conversations",
        "blackboard_entries", "activity_log", "tasks", "task_attempts",
        "tool_calls", "project_budgets", "skills", "memories", "runtime_events",
    } <= tables
    await store.close()

    reopened = ProjectStore("project-a", data_root=tmp_path)
    await reopened.open()
    loaded = await reopened.get_agent_snapshot(profile.id_card)
    assert loaded == profile
    await reopened.close()


async def test_project_isolation_and_no_global_db(tmp_path):
    """任务、黑板和活动日志按项目库物理隔离，不创建全局 projects.db"""
    first = await _initialized(tmp_path, "project-a")
    second = await _initialized(tmp_path, "project-b", name="项目乙")
    try:
        task = await TaskManager(first.db, "project-a").create(title="只属于甲")
        assert await TaskManager(second.db, "project-b").get(task["id"]) is None
        await Blackboard("project-a", first.db).write("facts", "甲事实", "甲摘要")
        assert await Blackboard("project-b", second.db).read() == []
        await ActivityLog(first.db).append("project-a", "tool_call", action="甲动作")
        assert await ActivityLog(second.db).list_for_project("project-b") == []
        assert await TaskManager(second.db, "project-b").count() == 0
        assert not (tmp_path / "projects.db").exists()
    finally:
        await first.close()
        await second.close()


async def test_reopen_files_conversations_and_internal_logs(tmp_path):
    """项目文件、记忆、对话、工具与活动日志跨连接保留"""
    store = await _initialized(tmp_path)
    (store.workspace_dir / "result.txt").write_text("项目产物", encoding="utf-8")
    (store.memory_dir / "agent.json").write_text('{"notes": ["记忆"]}', encoding="utf-8")
    pm = ProjectManager(store.db)
    message_id = await pm.save_conversation("project-a", "user", "保留这句话")
    tool_id = await pm.save_tool_call(
        "project-a", "agent-a", "file_write", {"path": "result.txt"},
        '{"success": true}', True, 12,
    )
    await ActivityLog(store.db).append("project-a", "tool_call", action="写文件")
    store.append_runtime_log("项目服务启动")
    await store.close()

    reopened = ProjectStore("project-a", data_root=tmp_path)
    await reopened.open()
    try:
        assert (reopened.workspace_dir / "result.txt").read_text(encoding="utf-8") == "项目产物"
        assert json.loads((reopened.memory_dir / "agent.json").read_text(encoding="utf-8"))["notes"] == ["记忆"]
        conversations = await ProjectManager(reopened.db).get_conversations("project-a")
        assert [row["id"] for row in conversations] == [message_id]
        tools = await ProjectManager(reopened.db).get_tool_calls("project-a")
        assert [row["id"] for row in tools] == [tool_id]
        logs = await ActivityLog(reopened.db).list_for_project("project-a")
        assert [row["action"] for row in logs] == ["写文件"]
        assert "项目服务启动" in (reopened.logs_dir / "runtime.log").read_text(encoding="utf-8")
        assert not (tmp_path / "projects.db").exists()
    finally:
        await reopened.close()


async def test_read_only_offline_access(tmp_path):
    """停止后的项目库可读不可写，查询不改变数据库文件"""
    store = await _initialized(tmp_path)
    await ActivityLog(store.db).append("project-a", "project_completed", action="完成")
    await store.close()
    before = _digest(store.db_path)

    readonly = ProjectStore("project-a", data_root=tmp_path)
    await readonly.open(read_only=True)
    try:
        assert (await readonly.get_project())["name"] == "项目甲"
        assert len(await ActivityLog(readonly.db).list_for_project("project-a")) == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            await readonly.db.execute(
                "INSERT INTO activity_log "
                "(project_id, occurred_at, type, action, result, detail, actor) "
                "VALUES ('project-a', 'now', 'x', 'x', 'x', '{}', 'system')"
            )
    finally:
        await readonly.close()
    assert _digest(store.db_path) == before


async def test_invalid_id_and_missing_read_only_do_not_create_data(tmp_path):
    """拒绝路径穿越；只读打开缺失项目时不创建目录"""
    with pytest.raises(ValueError, match="project_id"):
        ProjectStore("../escape", data_root=tmp_path)

    missing = ProjectStore("missing", data_root=tmp_path)
    with pytest.raises(FileNotFoundError):
        await missing.open(read_only=True)
    assert not (tmp_path / "projects" / "missing").exists()
