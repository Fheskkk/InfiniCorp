"""公司业务模板：岗位、标准流程、工作请求留存、心跳静默与 ASR 转写脚本。"""

import asyncio
import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from blackboard_helpers import (
    FakeHub,
    LEADER_REPLY,
    install_fake_llm,
    running_project,
    tool_response,
    wait_for,
)
from backend.core.blackboard import Blackboard
from backend.core.controller import controller
from backend.core.project_service_manager import ProjectServiceManager
from backend.core.project_store import ProjectStore

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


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


async def _create_company(client, name: str, template: str, description: str = ""):
    return await client.post(
        "/projects",
        json={"name": name, "description": description, "template": template},
    )


@pytest.mark.smoke
async def test_asr_company_template_seeds_team_playbook_and_script(client, container_runtime):
    """ 新建 ASR 转写公司后，岗位成员、标准流程和转写脚本自动就位，用户可直接提交音频。"""
    resp = await _create_company(client, "ASR转写测试", "asr_transcribe")
    assert resp.status_code == 200, resp.text
    created = resp.json()
    pid = created["project"]["id"]
    try:
        assert created["project"]["description"], "ASR 模板应补默认业务描述"
        state = (await client.get(f"/projects/{pid}/state")).json()
        titles = {item["position"] for item in state["agents"]}
        assert {"项目 Leader", "转写工程师", "校对质检工程师"} <= titles
        assert len(state["agents"]) == 3

        workspace = container_runtime.data_root / "projects" / pid / "workspace"
        playbook = workspace / "company" / "PLAYBOOK.md"
        script = workspace / "tools" / "asr_transcribe.py"
        assert playbook.is_file() and "标准流程" in playbook.read_text(encoding="utf-8")
        assert script.is_file() and "ASR_API_KEY" in script.read_text(encoding="utf-8")

        store = ProjectStore(pid, data_root=container_runtime.data_root)
        await store.open(read_only=True)
        try:
            board = Blackboard(pid, store.db)
            rows = await board.read(block="facts", key="company:profile")
            assert rows
            detail = await board.read_detail(rows[0]["id"])
            profile = json.loads(detail["detail"])
            assert profile["template"] == "asr_transcribe"
            assert "验收标准" in profile["playbook"]
            assert len(profile["positions"]) == 2
        finally:
            await store.close()
    finally:
        await client.delete(f"/projects/{pid}")


async def test_custom_company_has_profile_but_no_template_positions(client, container_runtime):
    """ 自定义公司只写通用公司资料，不自动创建岗位；未知模板返回明确错误。"""
    resp = await _create_company(
        client, "通用公司测试", "custom", "承接用户提交的整理工作",
    )
    assert resp.status_code == 200, resp.text
    pid = resp.json()["project"]["id"]
    try:
        state = (await client.get(f"/projects/{pid}/state")).json()
        assert [item["position"] for item in state["agents"]] == ["项目 Leader"]
        bad = await _create_company(client, "未知模板", "not-a-template")
        assert bad.status_code == 400
        assert "未知的公司模板" in bad.json()["detail"]
    finally:
        await client.delete(f"/projects/{pid}")


async def test_template_company_stays_active_after_delivering_a_job(client, container_runtime, fake_llm):
    """ 公司交付一项工作后仍保持运行，不能把一次工作交付当成关闭公司。"""
    resp = await _create_company(client, "持续营业测试", "asr_transcribe")
    assert resp.status_code == 200, resp.text
    pid = resp.json()["project"]["id"]
    try:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["complete_project"]})),
            tool_response(("complete_project", {
                "done": "交付了一项工作", "outputs": ["outputs/a.md"],
                "unfinished": [], "team": [], "task_stats": {"delivered": 1},
            })),
            LEADER_REPLY,
        ]
        chat = await client.post(f"/projects/{pid}/chat", json={"content": "这次先到这里"})
        assert chat.status_code == 200, chat.text
        project = (await client.get(f"/projects/{pid}")).json()["project"]
        assert project["status"] == "active"
        assert project["leader_status"] == "working"
        entries = await container_runtime.get_activity(pid, type="tool_call")
        assert any("不能结束项目" in json.dumps(item, ensure_ascii=False)
                   for item in entries.get("items", []))
    finally:
        await client.delete(f"/projects/{pid}")


async def test_context_keeps_work_orders_and_injects_company_playbook(tmp_path, fake_llm):
    """ 公司流程会进入 Leader 与成员上下文；用户的历史请求和附件不会被下一句消息覆盖。"""
    async with running_project(tmp_path) as service:
        await service.runtime.blackboard.write(
            "facts", "company:profile", "公司业务：音频转写",
            detail=json.dumps({
                "template": "asr_transcribe",
                "company_name": "测试公司",
                "mission": "用户上传音频，公司转写并交付",
                "playbook": "ASR流程标记-ABC：先转写再质检",
                "acceptance": ["转写稿存在"],
            }, ensure_ascii=False),
            source="system",
        )
        calls_before = len(fake_llm.calls)
        await service.chat("第一件事：请转写音频A")
        leader_calls = fake_llm.calls[calls_before:]
        leader_text = json.dumps(leader_calls[-1]["messages"], ensure_ascii=False)
        assert "ASR流程标记-ABC" in leader_text
        assert "第一件事：请转写音频A" in leader_text

        upload = service.store.workspace_dir / "uploads" / "sample.wav"
        upload.parent.mkdir(parents=True, exist_ok=True)
        upload.write_bytes(b"RIFF")

        await service.chat("", attachments=[{
            "name": "sample.wav", "size": 4, "path": "uploads/sample.wav",
            "mime": "audio/wav",
        }])
        rows = await service.runtime.blackboard.read(block="facts", key="project:conversation")
        detail = await service.runtime.blackboard.read_detail(rows[0]["id"])
        state = json.loads(detail["detail"])
        assert [item["content"] for item in state["work_orders"]][-2:] == [
            "第一件事：请转写音频A", "",
        ]
        assert any(
            item["attachments"] and item["attachments"][0]["path"] == "uploads/sample.wav"
            for item in state["work_orders"]
        )
        assert state["original_goal"] == "第一件事：请转写音频A"

        # 成员任务上下文也能看到公司流程
        position = await service.store.db.fetch_one(
            "SELECT id FROM project_positions WHERE project_id = ? AND title = '开发工程师'",
            ("project-a",),
        )
        calls_before = len(fake_llm.calls)
        published = await service.runtime.execution_engine.blackboard_tasks.publish(
            title="转写任务", description="处理 uploads/sample.wav",
            position_id=position["id"], source="test",
        )
        task_id = published["task"]["id"]

        async def delivered():
            task = await service.runtime.execution_engine.blackboard_tasks.get(task_id)
            return task if task and task["status"] == "delivered" else None

        await wait_for(delivered)
        member_calls = fake_llm.calls[calls_before:]
        assert member_calls
        member_text = json.dumps(member_calls[0]["messages"], ensure_ascii=False)
        assert "ASR流程标记-ABC" in member_text
        assert "交付要求" in member_text


async def test_leader_executions_run_one_at_a_time(tmp_path, fake_llm):
    """ 同一公司的 Leader 同时只运行一轮，后续触发排队，避免重复判读和重复交付。"""
    async with running_project(tmp_path, with_member=False) as service:
        runtime = service.runtime
        leader_id = runtime.leader_id_card
        gate = asyncio.Event()
        fake_llm.gate = gate
        first = await runtime.execution_engine.invoke(
            "user_message", "第一项工作", leader_id, wait=False,
        )
        second = await runtime.execution_engine.invoke(
            "user_message", "第二项工作", leader_id, wait=False,
        )
        assert first["queued"] and second["queued"]

        async def one_running():
            return runtime.execution_engine.running_count(leader_id) == 1

        await wait_for(one_running)
        rows = await service.store.db.fetch_all(
            "SELECT execution_id, status FROM agent_executions WHERE agent_id = ?",
            (leader_id,),
        )
        statuses = {row["execution_id"]: row["status"] for row in rows}
        assert statuses[first["execution_id"]] == "running"
        assert statuses[second["execution_id"]] == "queued"

        gate.set()
        fake_llm.gate = None

        async def both_done():
            rows = await service.store.db.fetch_all(
                "SELECT execution_id, status FROM agent_executions WHERE agent_id = ?",
                (leader_id,),
            )
            return all(row["status"] == "succeeded" for row in rows)

        await wait_for(both_done)


async def test_heartbeat_skips_busy_project_and_does_not_post_to_chat(tmp_path, fake_llm):
    """ 有执行在跑时心跳不启动；空闲心跳只在活动日志留记录，不往用户聊天里发消息。"""
    async with running_project(tmp_path) as service:
        runtime = service.runtime
        gate = asyncio.Event()
        fake_llm.gate = gate
        running = asyncio.create_task(service.chat("用户工作"))

        async def started():
            return len(fake_llm.calls) > 0

        await wait_for(started)

        runtime.heartbeat_seconds = 0.01
        runtime._last_activity_at = datetime.now() - timedelta(seconds=1)
        assert (await runtime.tick())["heartbeat"] is False
        rows = await service.store.db.fetch_all(
            "SELECT * FROM agent_executions WHERE trigger_type = 'heartbeat'"
        )
        assert rows == []

        gate.set()
        await running
        fake_llm.gate = None
        fake_llm.default = "巡检完成，无待办"
        history_before = len(service.runtime.get_chat_history())
        runtime._last_activity_at = datetime.now() - timedelta(seconds=5)
        result = await runtime.tick()
        assert result["heartbeat"] is True
        assert len(service.runtime.get_chat_history()) == history_before
        entries = await service.store.db.fetch_all(
            "SELECT * FROM activity_log WHERE project_id = ? AND type = 'leader_decision'",
            ("project-a",),
        )
        assert any(
            "内部巡检" in (row["action"] or "") and "巡检完成，无待办" in (row["detail"] or "")
            for row in entries
        )
        rows = await service.store.db.fetch_all(
            "SELECT * FROM agent_executions WHERE trigger_type = 'heartbeat'"
        )
        assert len(rows) == 1 and rows[0]["status"] == "succeeded"


def test_asr_transcribe_script_speaks_dashscope_sync_protocol(tmp_path):
    """ ASR 转写脚本能调用 DashScope 同步接口并产出 Markdown 转写稿与分段 JSON。"""
    received = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server 约定
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8")
            received["path"] = self.path
            received["body"] = json.loads(body)
            payload = {
                "output": {
                    "output": {
                        "text": "你好世界",
                        "sentence": [{
                            "begin_time": 100, "end_time": 1900, "text": "你好世界",
                        }],
                    }
                },
                "usage": {"duration": 2},
            }
            data = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        audio = tmp_path / "sample.wav"
        audio.write_bytes(b"RIFF" + b"0" * 40)
        out_md = tmp_path / "outputs" / "sample_转写.md"
        out_json = tmp_path / "outputs" / "sample_segments.json"
        script = ROOT / "backend/core/company_assets/asr_transcribe.py"
        env = os.environ.copy()
        env.update({
            "ASR_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}/api/v1",
            "ASR_API_KEY": "test-asr-key",
            "ASR_MODEL": "test-asr-model",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        })
        proc = subprocess.run(
            [
                sys.executable, str(script), str(audio),
                "--out", str(out_md), "--json", str(out_json),
                "--hints", "测试专名",
            ],
            env=env, cwd=tmp_path, text=True, capture_output=True, timeout=30,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        summary = json.loads(proc.stdout.strip().splitlines()[-1])
        assert summary["ok"] is True
        assert summary["segment_count"] == 1
        assert summary["text_chars"] == 4
        assert out_md.is_file()
        markdown = out_md.read_text(encoding="utf-8")
        assert "你好世界" in markdown
        assert "分段数：1" in markdown
        assert "时长：2.0 秒" in markdown
        saved = json.loads(out_json.read_text(encoding="utf-8"))
        assert saved["segments"][0]["start_ms"] == 100
        assert saved["segments"][0]["end_ms"] == 1900
        assert received["path"] == "/api/v1/services/aigc/multimodal-generation/generation"
        sent = received["body"]
        assert sent["model"] == "test-asr-model"
        messages = sent["input"]["messages"]
        assert messages[0]["role"] == "system"
        assert "测试专名" in json.dumps(messages[0], ensure_ascii=False)
        assert messages[-1]["content"][0]["type"] == "input_audio"
    finally:
        server.shutdown()
        server.server_close()