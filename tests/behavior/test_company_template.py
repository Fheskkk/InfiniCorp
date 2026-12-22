"""公司业务模板：黑板提示词片段、标准流程、工作请求留存、心跳静默与 ASR 转写脚本。"""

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
    install_fake_llm,
    running_project,
    tool_response,
    wait_for,
)
from backend.core.blackboard import Blackboard
from backend.core.company_templates import load_company_profile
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
async def test_asr_company_template_seeds_prompts_playbook_and_script(client, container_runtime):
    """新建 ASR 转写公司后，提示词片段、标准流程和转写脚本自动就位，可直接提交音频。"""
    resp = await _create_company(client, "ASR转写测试", "asr_transcribe")
    assert resp.status_code == 200, resp.text
    created = resp.json()
    pid = created["project"]["id"]
    try:
        assert created["project"]["description"]
        assert "leader" not in created
        state = (await client.get(f"/projects/{pid}/state")).json()
        assert "agents" not in state
        prompt_keys = {entry["key"] for entry in state["blackboard"]["prompts"]["entries"]}
        assert {
            "prompt:system", "prompt:company:playbook", "prompt:company:acceptance",
            "prompt:role:transcribe", "prompt:role:qa", "prompt:coordinator",
        } <= prompt_keys

        workspace = container_runtime.data_root / "projects" / pid / "workspace"
        playbook = workspace / "company" / "PLAYBOOK.md"
        script = workspace / "tools" / "asr_transcribe.py"
        assert playbook.is_file() and "prompt:role:transcribe" in playbook.read_text(encoding="utf-8")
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
            assert "prompt:role:transcribe" in profile["prompt_keys"]
            assert "positions" not in profile
            prompt_rows = await board.read(block="prompts", key="prompt:role:transcribe")
            assert prompt_rows
            prompt_detail = json.loads(
                (await board.read_detail(prompt_rows[0]["id"]))["detail"]
            )
            assert "转写" in prompt_detail["content"]
        finally:
            await store.close()
    finally:
        await client.delete(f"/projects/{pid}")


async def test_rename_container_company_updates_store_manifest_and_profile(
    client, container_runtime,
):
    """容器项目的公司改名后，项目库、清单与黑板公司资料同步新名称，运行中的公司照常可用。"""
    resp = await _create_company(client, "改名前公司", "asr_transcribe")
    assert resp.status_code == 200, resp.text
    pid = resp.json()["project"]["id"]
    try:
        new_name = "改名后公司"
        updated = await client.put(f"/projects/{pid}", json={"name": new_name})
        assert updated.status_code == 200, updated.text
        assert updated.json()["project"]["name"] == new_name

        store = ProjectStore(pid, data_root=container_runtime.data_root)
        await store.open(read_only=True)
        try:
            assert (await store.get_project())["name"] == new_name
            manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
            assert manifest["name"] == new_name
            profile = await load_company_profile(Blackboard(pid, store.db))
            assert profile is not None and profile["company_name"] == new_name
        finally:
            await store.close()

        state = await client.get(f"/projects/{pid}/state")
        assert state.status_code == 200, state.text
        assert state.json()["blackboard"]["facts"]["entries"]
    finally:
        await client.delete(f"/projects/{pid}")


async def test_rename_stopped_container_company_updates_store_and_manifest(
    client, container_runtime,
):
    """停止运行的公司也能改名，下次启动前项目库与清单已经是新名称。"""
    resp = await _create_company(client, "停止前公司", "custom", "整理资料")
    assert resp.status_code == 200, resp.text
    pid = resp.json()["project"]["id"]
    try:
        await container_runtime._stop_transport(pid)
        new_name = "停止后新名"
        updated = await client.put(f"/projects/{pid}", json={"name": new_name})
        assert updated.status_code == 200, updated.text
        assert updated.json()["project"]["name"] == new_name

        store = ProjectStore(pid, data_root=container_runtime.data_root)
        await store.open(read_only=True)
        try:
            assert (await store.get_project())["name"] == new_name
            manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
            assert manifest["name"] == new_name
            profile = await load_company_profile(Blackboard(pid, store.db))
            assert profile is not None and profile["company_name"] == new_name
        finally:
            await store.close()
    finally:
        await client.delete(f"/projects/{pid}")


async def test_custom_company_has_base_prompts_and_no_role_fragments(client, container_runtime):
    """自定义公司写通用公司流程与基础提示词，不自动添加角色片段；未知模板返回 400。"""
    resp = await _create_company(
        client, "通用公司测试", "custom", "承接用户提交的整理工作",
    )
    assert resp.status_code == 200, resp.text
    pid = resp.json()["project"]["id"]
    try:
        state = (await client.get(f"/projects/{pid}/state")).json()
        keys = {entry["key"] for entry in state["blackboard"]["prompts"]["entries"]}
        assert "prompt:company:playbook" in keys
        assert not any(key.startswith("prompt:role:") for key in keys)
        bad = await _create_company(client, "未知模板", "not-a-template")
        assert bad.status_code == 400
        assert "未知的公司模板" in bad.json()["detail"]
    finally:
        await client.delete(f"/projects/{pid}")


async def test_template_company_stays_active_after_delivering_a_job(client, container_runtime, fake_llm):
    """公司交付一项工作后仍保持运行，不能把一次工作交付当成关闭公司。"""
    resp = await _create_company(client, "持续营业测试", "asr_transcribe")
    assert resp.status_code == 200, resp.text
    pid = resp.json()["project"]["id"]
    try:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["complete_project"]})),
            tool_response(("complete_project", {
                "done": "交付了一项工作", "outputs": ["outputs/a.md"],
                "unfinished": [], "task_stats": {"delivered": 1},
            })),
            "理解：这次先到这里。\n下一步：等待新工作。\n已安排：无\n需要你决定：无",
        ]
        chat = await client.post(f"/projects/{pid}/chat", json={"content": "这次先到这里"})
        assert chat.status_code == 200, chat.text
        project = (await client.get(f"/projects/{pid}")).json()["project"]
        assert project["status"] == "active"
        assert project["run_state"] == "working"
        entries = await container_runtime.get_activity(pid, type="tool_call")
        assert any(
            "不能结束项目" in json.dumps(item, ensure_ascii=False)
            for item in entries.get("items", [])
        )
    finally:
        await client.delete(f"/projects/{pid}")


async def test_context_keeps_work_orders_and_injects_company_prompts(tmp_path, fake_llm):
    """公司流程进入协调与任务步骤的提示词；用户历史请求和附件不会被下一句覆盖。"""
    async with running_project(tmp_path, template="asr_transcribe") as service:
        await service.runtime.prompt_store.update(
            key="prompt:company:playbook",
            content="ASR流程标记-ABC：先转写再质检",
            reason="测试用流程标记",
        )
        calls_before = len(fake_llm.calls)
        await service.chat("第一件事：请转写音频A")
        coord_calls = fake_llm.calls[calls_before:]
        coord_text = json.dumps(coord_calls[-1]["messages"], ensure_ascii=False)
        assert "ASR流程标记-ABC" in coord_text
        assert "第一件事：请转写音频A" in coord_text

        upload = service.store.workspace_dir / "uploads" / "sample.wav"
        upload.parent.mkdir(parents=True, exist_ok=True)
        upload.write_bytes(b"RIFF")
        await service.chat("", attachments=[{
            "name": "sample.wav", "size": 4, "path": "uploads/sample.wav",
            "mime": "audio/wav",
        }])
        rows = await service.runtime.blackboard.read(
            block="facts", key="project:conversation"
        )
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

        calls_before = len(fake_llm.calls)
        published = await service.runtime.program.tasks.publish(
            title="转写任务", description="处理 uploads/sample.wav",
            prompt_key="prompt:role:transcribe", source="model",
        )
        task_id = published["task"]["id"]

        async def delivered():
            task = await service.runtime.program.tasks.get(task_id)
            return task if task and task["status"] == "delivered" else None

        await wait_for(delivered)
        task_calls = fake_llm.calls[calls_before:]
        assert task_calls
        task_text = json.dumps(task_calls[0]["messages"], ensure_ascii=False)
        assert "ASR流程标记-ABC" in task_text
        assert "交付要求" in task_text


async def test_coordinator_executions_run_one_at_a_time(tmp_path, fake_llm):
    """协调步骤串行：同一公司同时只运行一个协调步骤，后续触发排队等待。"""
    async with running_project(tmp_path) as service:
        runtime = service.runtime
        gate = asyncio.Event()
        fake_llm.gate = gate
        first = await runtime.program.invoke(
            "user_message", "第一项工作", wait=False,
        )
        second = await runtime.program.invoke(
            "user_message", "第二项工作", wait=False,
        )
        assert first["queued"] and second["queued"]

        async def one_running():
            return runtime.program.running_coordinator_count() == 1

        await wait_for(one_running)
        rows = await service.store.db.fetch_all(
            "SELECT execution_id, status FROM work_executions"
        )
        statuses = {row["execution_id"]: row["status"] for row in rows}
        assert statuses[first["execution_id"]] == "running"
        assert statuses[second["execution_id"]] == "queued"

        gate.set()
        fake_llm.gate = None

        async def both_done():
            rows = await service.store.db.fetch_all(
                "SELECT execution_id, status FROM work_executions"
            )
            return all(row["status"] == "succeeded" for row in rows)

        await wait_for(both_done)


async def test_heartbeat_skips_busy_project_and_does_not_post_to_chat(tmp_path, fake_llm):
    """有执行在跑时心跳不启动；空闲心跳只在活动日志留记录，不往聊天里发消息。"""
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
            "SELECT * FROM work_executions WHERE trigger_type = 'heartbeat'"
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
            "SELECT * FROM activity_log WHERE project_id = ? AND type = 'program_decision'",
            ("project-a",),
        )
        assert any(
            "内部巡检" in (row["action"] or "") and "巡检完成，无待办" in (row["detail"] or "")
            for row in entries
        )
        rows = await service.store.db.fetch_all(
            "SELECT * FROM work_executions WHERE trigger_type = 'heartbeat'"
        )
        assert len(rows) == 1 and rows[0]["status"] == "succeeded"


def test_asr_transcribe_script_speaks_dashscope_sync_protocol(tmp_path):
    """ASR 转写脚本能调用 DashScope 同步接口并产出 Markdown 转写稿与分段 JSON。"""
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