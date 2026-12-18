"""项目对话文件上传、Agent 读取与 Leader 回传"""
import json
from pathlib import Path
from urllib.parse import quote

import pytest

import backend.core.file_transfer as file_transfer
from backend.core.controller import controller
from backend.core.project_service_manager import ProjectServiceManager
from backend.db.database import get_project_sandbox_dir

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]

async def _upload(client, pid: str, name: str, data: bytes):
    return await client.post(
        f"/projects/{pid}/files", content=data,
        headers={"X-Filename": quote(name, safe="")},
    )

async def _chat(client, pid: str, content: str, attachments=None):
    return await client.post(
        f"/projects/{pid}/chat",
        json={"content": content, "attachments": attachments or []},
    )

async def test_upload_any_type_and_per_file_size_limit(
    client, make_project, monkeypatch,
):
    """上传不限制类型，单文件超过上限返回 413，文件名不能带出目录"""
    pid = await make_project("上传限制项目")
    response = await _upload(client, pid, "访谈记录.txt", "语音转写内容".encode())
    assert response.status_code == 200, response.text
    meta = response.json()["file"]
    assert meta["name"] == "访谈记录.txt"
    assert meta["size"] == len("语音转写内容".encode())
    assert meta["path"].startswith("uploads/")

    monkeypatch.setattr(file_transfer, "MAX_FILE_BYTES", 10)
    too_big = await _upload(client, pid, "big.bin", b"x" * 11)
    assert too_big.status_code == 413
    assert "100MB" in too_big.json()["detail"]

    traversal = await _upload(client, pid, "../../evil.txt", b"ok")
    assert traversal.status_code == 200, traversal.text
    evil = traversal.json()["file"]
    assert evil["path"].startswith("uploads/")
    assert ".." not in evil["path"]
    assert evil["name"] == "evil.txt"

async def test_upload_lands_in_workspace_and_agent_can_read(client, make_project):
    """上传文件落在项目工作区 uploads/，Agent 的工具可以直接读到"""
    pid = await make_project("工作区项目")
    response = await _upload(client, pid, "资料.md", "文件内容ABC".encode())
    meta = response.json()["file"]

    workspace = get_project_sandbox_dir(pid)
    stored = workspace / meta["path"]
    assert stored.is_file()
    assert stored.read_text(encoding="utf-8") == "文件内容ABC"

    runtime = controller.runtimes[pid]
    result = await runtime.tool_registry.execute(
        "file_read", {"path": meta["path"]}, runtime._local_sandbox_path,
    )
    assert "文件内容ABC" in result

async def test_container_project_upload_uses_project_service(
    client, data_root, monkeypatch,
):
    """容器项目的上传由项目服务写入项目容器挂载目录"""
    manager = ProjectServiceManager(data_root=data_root, use_docker=False)
    previous = controller.project_services
    controller.project_services = manager
    monkeypatch.setenv("INFINICORP_PROJECT_RUNTIME", "container")
    try:
        created = await client.post(
            "/projects", json={"name": "容器文件项目", "description": "目标"},
        )
        pid = created.json()["project"]["id"]
        response = await _upload(client, pid, "容器资料.txt", "容器内容".encode())
        assert response.status_code == 200, response.text
        meta = response.json()["file"]
        stored = data_root / "projects" / pid / "workspace" / meta["path"]
        assert stored.read_text(encoding="utf-8") == "容器内容"

        downloaded = await client.get(
            f"/projects/{pid}/files", params={"path": meta["path"]},
        )
        assert downloaded.status_code == 200
        assert downloaded.content == "容器内容".encode()
        await client.delete(f"/projects/{pid}")
    finally:
        controller.project_services = previous
        for project_id in list(manager._services):
            await manager._stop_transport(project_id)

async def test_user_message_with_attachment_reaches_leader(client, make_project):
    """带附件的用户消息落库、随历史返回，Leader 上下文拿到文件路径"""
    pid = await make_project("附件消息项目")
    meta = (await _upload(client, pid, "会议记录.txt", b"hello")).json()["file"]

    response = await _chat(client, pid, "看看这个文件", [meta])
    assert response.status_code == 200, response.text

    history = (await client.get(f"/projects/{pid}/chat/history")).json()["messages"]
    user = next(m for m in history if m["role"] == "user")
    assert user["attachments"][0]["name"] == "会议记录.txt"
    assert user["attachments"][0]["path"] == meta["path"]

    assistant = [
        m for m in history if m["role"] == "assistant" and m["agent_id"]
    ][-1]
    assert meta["path"] in assistant["content"]
    assert "会议记录.txt" in assistant["content"]

async def test_user_attachment_must_come_from_uploads(client, make_project):
    """用户附件只能引用 uploads/ 中的现存文件，越界与缺失都拒绝"""
    pid = await make_project("附件校验项目")
    runtime = controller.runtimes[pid]
    workspace = get_project_sandbox_dir(pid)
    (workspace / "artifact.txt").write_text("产物", encoding="utf-8")

    outside_uploads = await _chat(
        client, pid, "", [{"name": "artifact.txt", "path": "artifact.txt"}],
    )
    assert outside_uploads.status_code == 400
    assert "上传目录" in outside_uploads.json()["detail"]

    traversal = await _chat(
        client, pid, "", [{"name": "db", "path": "../project.db"}],
    )
    assert traversal.status_code == 400

    missing = await _chat(
        client, pid, "", [{"name": "x", "path": "uploads/missing.txt"}],
    )
    assert missing.status_code == 404

    history = (await client.get(f"/projects/{pid}/chat/history")).json()["messages"]
    assert not any(m["role"] == "user" for m in history), "被拒绝的消息不产生聊天记录"
    assert runtime.started

async def test_leader_sends_file_to_user(client, make_project):
    """Leader 的 send_file 产生带附件的聊天消息，越界路径返回错误"""
    pid = await make_project("Leader 回传项目")
    meta = (await _upload(client, pid, "报告.md", b"# report")).json()["file"]
    runtime = controller.runtimes[pid]

    result, _ = await runtime.leader.handle_leader_tool(
        "send_file", {"path": meta["path"], "note": "报告给你"},
    )
    data = json.loads(result)
    assert data.get("success"), data

    history = (await client.get(f"/projects/{pid}/chat/history")).json()["messages"]
    sent = history[-1]
    assert sent["role"] == "assistant"
    assert sent["content"] == "报告给你"
    assert sent["attachments"][0]["name"] == "报告.md"

    denied = await runtime.send_file_to_user(runtime.leader, "../project.db", "")
    assert denied["success"] is False

async def test_download_streams_file_and_blocks_traversal(client, make_project):
    """下载返回文件内容与附件头，越界 400、缺失 404"""
    pid = await make_project("下载项目")
    meta = (await _upload(client, pid, "下载.txt", "下载内容".encode())).json()["file"]

    response = await client.get(
        f"/projects/{pid}/files", params={"path": meta["path"]},
    )
    assert response.status_code == 200
    assert response.content == "下载内容".encode()
    assert "attachment" in response.headers["content-disposition"]

    traversal = await client.get(
        f"/projects/{pid}/files", params={"path": "../project.db"},
    )
    assert traversal.status_code == 400

    missing = await client.get(
        f"/projects/{pid}/files", params={"path": "uploads/missing.txt"},
    )
    assert missing.status_code == 404

async def test_attachments_survive_runtime_restart(client, make_project):
    """附件随对话持久化，运行时重启后历史仍带附件"""
    pid = await make_project("附件持久化项目")
    meta = (await _upload(client, pid, "持久.txt", b"keep")).json()["file"]
    await _chat(client, pid, "保留这个", [meta])

    runtime = controller.runtimes.pop(pid)
    await runtime.stop()

    state = await client.get(f"/projects/{pid}/state")
    assert state.status_code == 200, state.text
    history = state.json()["chat_history"]
    user = next(m for m in history if m["role"] == "user")
    assert user["attachments"][0]["path"] == meta["path"]
    assert user["attachments"][0]["name"] == "持久.txt"

