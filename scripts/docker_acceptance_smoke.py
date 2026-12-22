"""真实 Docker 项目容器 + 真实产品 HTTP + 确定性假模型全链路验收。"""
import asyncio
import json
import shutil
import sys
import uuid
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request, Response

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from blackboard_helpers import COMPANY_REPLY
from backend.core.container_manager import ProjectContainerManager
from backend.core.model_gateway import create_model_gateway_app
from backend.core.project_manager import get_project_manager
from backend.core.project_service_manager import ProjectServiceManager
from backend.db.database import close_db, get_db, init_data_directories


def _tool(name, arguments):
    return {
        "id": f"call-{uuid.uuid4().hex[:10]}", "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def _last_user_text(messages) -> str:
    for message in reversed(messages):
        if message.get("role") == "user":
            content = message.get("content") or ""
            return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    return ""


def _message(body):
    messages = body.get("messages", [])
    text = json.dumps(messages, ensure_ascii=False)
    step = sum(
        1 for m in messages
        if m.get("role") == "assistant" and m.get("tool_calls")
    )
    if "【当前任务】" in text:
        if "增加本周风险" in text:
            if step == 0:
                return "", [_tool("file_write", {
                    "path": "index.html",
                    "content": "<h1>Docker 团队周报</h1><p>本周风险已增加</p>",
                })]
            if step == 1:
                return "", [_tool("product_service", {"action": "restart"})]
            return "本周风险已增加并重新部署", []
        if step == 0:
            return "", [_tool("file_write", {
                "path": "index.html",
                "content": "<h1>Docker 团队周报</h1>",
            })]
        if step == 1:
            return "", [_tool("product_service", {
                "action": "configure",
                "start_command": "python serve_probe.py",
                "health_path": "/index.html",
            })]
        if step == 2:
            return "", [_tool("product_service", {"action": "start"})]
        return "Docker 首版团队周报已完成", []

    last = _last_user_text(messages)
    if "【事件详情】" in last or "巡检" in last:
        return COMPANY_REPLY, []
    if "制作团队周报网站" in last:
        if step == 0:
            return "", [_tool("capability_request", {"capabilities": ["task_publish"]})]
        if step == 1:
            return "", [_tool("task_publish", {
                "title": "制作团队周报网站",
                "description": "制作团队周报网站首页并启动产品",
                "prompt_key": "prompt:task:default",
                "task_type": "product_slice",
            })]
        return (
            "理解：用户需要团队周报网站。\n"
            "下一步：等待页面任务完成。\n"
            "已安排：prompt:task:default：制作团队周报网站\n"
            "需要你决定：无"
        ), []
    if "在同一页面增加本周风险" in last:
        if step == 0:
            return "", [_tool("capability_request", {"capabilities": ["task_publish"]})]
        if step == 1:
            return "", [_tool("task_publish", {
                "title": "增加本周风险",
                "description": "在同一页面增加本周风险内容并重新部署产品",
                "prompt_key": "prompt:task:default",
                "task_type": "product_slice",
            })]
        return (
            "理解：用户需要增加本周风险。\n"
            "下一步：等待更新完成。\n"
            "已安排：prompt:task:default：增加本周风险\n"
            "需要你决定：无"
        ), []
    return COMPANY_REPLY, []


async def _fake_upstream(request: Request):
    body = await request.json()
    content, calls = _message(body)
    model = body.get("model", "fake")
    if body.get("stream"):
        events = []
        if calls:
            events.append({
                "id": f"chatcmpl-{uuid.uuid4().hex}", "object": "chat.completion.chunk",
                "created": 1760000000, "model": model,
                "choices": [{
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": index,
                                "id": call["id"],
                                "type": "function",
                                "function": call["function"],
                            }
                            for index, call in enumerate(calls)
                        ],
                    },
                    "finish_reason": None,
                }],
            })
            finish_reason = "tool_calls"
        else:
            if content:
                events.append({
                    "id": f"chatcmpl-{uuid.uuid4().hex}", "object": "chat.completion.chunk",
                    "created": 1760000000, "model": model,
                    "choices": [{
                        "index": 0,
                        "delta": {"role": "assistant", "content": content},
                        "finish_reason": None,
                    }],
                })
            finish_reason = "stop"
        events.append({
            "id": f"chatcmpl-{uuid.uuid4().hex}", "object": "chat.completion.chunk",
            "created": 1760000000, "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
        })
        payload = "".join(
            f"data: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events
        ) + "data: [DONE]\n\n"
        return Response(content=payload, media_type="text/event-stream")
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}", "object": "chat.completion",
        "created": 1760000000, "model": model,
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant", "content": content,
                **({"tool_calls": calls} if calls else {}),
            },
            "finish_reason": "tool_calls" if calls else "stop",
        }],
    }


async def _wait_product(manager, pid, version=1):
    for _ in range(200):
        info = await manager.get_product(pid)
        product = info["product"]
        if product["status"] == "running" and product["version"] == version:
            return product
        await asyncio.sleep(0.1)
    raise RuntimeError(f"产品未按预期运行: {info}")


async def _page(manager, pid):
    status, headers, stream = await manager.proxy_product(pid, "index.html", "GET", {}, b"", "")
    body = b"".join([chunk async for chunk in stream]).decode("utf-8")
    assert status == 200, (status, body)
    return body


async def main():
    root = ROOT / "build" / "manual-docker-data"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    upstream = FastAPI(title="deterministic-fake-upstream", docs_url=None, redoc_url=None)
    upstream.post("/v1/chat/completions")(_fake_upstream)
    config_path = root / "model-config.json"
    config_path.write_text(
        json.dumps(
            {
                "version": 1,
                "default_model": "acceptance-model",
                "channels": [{
                    "id": "ch-acceptance",
                    "name": "验收渠道",
                    "base_url": "http://127.0.0.1:8893/v1",
                    "api_key": "fake",
                    "models": [{
                        "id": "acceptance-model",
                        "name": "验收模型",
                        "model": "acceptance-model",
                    }],
                }],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    gateway = create_model_gateway_app(
        data_root=root, config_path=config_path,
    )
    servers = [
        uvicorn.Server(uvicorn.Config(upstream, host="0.0.0.0", port=8893, log_level="warning")),
        uvicorn.Server(uvicorn.Config(gateway, host="0.0.0.0", port=8892, log_level="warning")),
    ]
    tasks = [asyncio.create_task(server.serve()) for server in servers]
    manager = None
    pid = None
    try:
        await asyncio.sleep(0.5)
        init_data_directories()
        await get_db()
        manager = ProjectServiceManager(
            data_root=root,
            container_manager_factory=lambda data_root: ProjectContainerManager(
                data_root, model_gateway_url="http://host.docker.internal:8892/v1",
            ),
        )
        created = await manager.create_project("Docker 核心验收", "团队周报")
        pid = created["project"]["id"]
        resources = await manager.save_resources(pid, [{
            "key": "ACCEPTANCE_TEST_KEY",
            "value": "resource-secret-123",
            "note": "验收环境变量",
        }])
        assert resources["resources"][0]["note"] == "验收环境变量"
        workspace = root / "projects" / pid / "workspace"
        (workspace / "serve_probe.py").write_text(
            "import http.server, os, pathlib\n"
            "pathlib.Path('env_probe.txt').write_text('|'.join([\n"
            "    os.environ.get('ACCEPTANCE_TEST_KEY', ''),\n"
            "    os.environ.get('LLM_API_BASE', ''),\n"
            "    os.environ.get('LLM_API_KEY', ''),\n"
            "    os.environ.get('LLM_MODEL', ''),\n"
            "]), encoding='utf-8')\n"
            "http.server.ThreadingHTTPServer(\n"
            "    ('0.0.0.0', int(os.environ['PORT'])),\n"
            "    http.server.SimpleHTTPRequestHandler,\n"
            ").serve_forever()\n",
            encoding="utf-8",
        )
        await manager.chat(pid, "制作团队周报网站，先给可访问首页")
        product = await _wait_product(manager, pid)
        assert "Docker 团队周报" in await _page(manager, pid)
        assert (workspace / "env_probe.txt").read_text(encoding="utf-8") == "resource-secret-123|||"

        await manager._stop_transport(pid)
        await manager._container_manager.recreate(pid)
        await manager.ensure_started(pid)
        recovered = await _wait_product(manager, pid)
        assert recovered["url"] == product["url"]
        assert "Docker 团队周报" in await _page(manager, pid)

        await manager.chat(pid, "在同一页面增加本周风险")
        updated = await _wait_product(manager, pid, version=2)
        assert updated["url"] == product["url"]
        assert "本周风险已增加" in await _page(manager, pid)
        print(json.dumps({
            "result": "passed", "project_id": pid, "url": product["url"],
            "first_version": 1, "updated_version": 2,
            "container": "真实 Docker 项目容器，已删除并重建",
            "product": "容器内真实 HTTP 服务，固定地址恢复并原地更新",
            "llm": "宿主模型网关 + 确定性假上游，非真实模型验收",
        }, ensure_ascii=False, indent=2))
    finally:
        if manager is not None and pid is not None:
            await manager._discard(pid)
            pm = await get_project_manager()
            await pm.delete_project(pid)
        await close_db()
        for server in servers:
            server.should_exit = True
        await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
