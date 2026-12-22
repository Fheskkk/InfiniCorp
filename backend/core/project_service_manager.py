"""宿主侧项目服务管理：创建容器项目、转发用户命令与事件。

生产使用 Docker 容器；测试与本地调试可注入 `use_docker=False`，直接在宿主进程内
运行 ProjectService。无论哪种后端，项目业务数据只存在项目自己的存储里。
"""

import asyncio
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Optional

import httpx

from backend.core.container_manager import ProjectContainerManager
from backend.core.position_manager import PositionManager
from backend.core.project_manager import get_project_manager
from backend.core.project_service import ProjectService
from backend.core.project_store import ProjectStore
from backend.core.product_service import ProductUnavailable
from backend.db.database import DATA_ROOT


def _error_detail(body: bytes, fallback: str) -> str:
    """从内部服务错误响应里取出可读 detail。"""
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return fallback
    if not isinstance(data, dict):
        return fallback
    detail = data.get("detail")
    if isinstance(detail, str) and detail:
        return detail
    error = data.get("error")
    if isinstance(error, str) and error:
        return error
    return fallback


# 容器内项目服务运行在 uvicorn 上，默认空闲 5 秒就关闭 keep-alive 连接。
# 宿主客户端保留空闲连接的时间必须明显短于它：否则前端每 5 秒轮询一次
# Leader 状态时，会复用容器刚好准备关闭的连接，报 RemoteProtocolError 并返回 500。
PROJECT_SERVICE_KEEPALIVE_EXPIRY = 1.0


def _new_project_client(base_url: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base_url,
        timeout=600.0,
        limits=httpx.Limits(keepalive_expiry=PROJECT_SERVICE_KEEPALIVE_EXPIRY),
    )


class ProjectServiceManager:
    def __init__(
        self,
        data_root: Optional[Path] = None,
        use_docker: bool = True,
        container_manager_factory=None,
    ):
        self.data_root = Path(data_root) if data_root is not None else DATA_ROOT
        self.use_docker = use_docker
        self._services: dict[str, ProjectService] = {}
        self._clients: dict[str, httpx.AsyncClient] = {}
        self._subscriptions: dict[str, asyncio.Task] = {}
        # 同一项目首次访问可能被多个请求并发触发，必须串行启动，避免重复订阅事件
        self._start_locks: dict[str, asyncio.Lock] = {}
        self._broadcast_fn = None
        self._container_manager = None
        if use_docker:
            self._container_manager = (
                container_manager_factory(self.data_root)
                if container_manager_factory is not None
                else ProjectContainerManager(self.data_root)
            )

    def set_ws_broadcast(self, callback):
        self._broadcast_fn = callback

    async def _broadcast(self, project_id: str, message: dict):
        if self._broadcast_fn is not None:
            await self._broadcast_fn(project_id, message)

    async def _global_project(self, project_id: str) -> Optional[dict]:
        pm = await get_project_manager()
        return await pm.get_project(project_id)

    async def create_project(
        self, name: str, description: str = "", template: Optional[str] = None,
    ) -> dict:
        from backend.core.company_templates import (
            COMPANY_CREATED_PROMPT,
            get_company_template,
            resolve_company_description,
            seed_company_template,
        )
        from backend.core.talent_pool import get_talent_pool

        template_def = get_company_template(template)
        resolved_description = resolve_company_description(template_def, description)
        pool = await get_talent_pool()
        leader = await pool.create_leader(name)
        project_id = uuid.uuid4().hex[:8]
        project_dir = self.data_root / "projects" / project_id
        try:
            store = ProjectStore(project_id, data_root=self.data_root)
            await store.initialize(
                name=name,
                description=resolved_description,
                leader_id_card=leader.id_card,
            )
            await store.save_agent_snapshot(leader)
            positions = PositionManager(store.db)
            await positions.create_leader_position(project_id, leader.id_card)
            try:
                await seed_company_template(
                    project_id=project_id,
                    template_id=template_def.id,
                    name=name,
                    description=resolved_description,
                    workspace_dir=store.workspace_dir,
                    positions=positions,
                    pool=pool,
                    snapshot_db=store.db,
                    blackboard_db=store.db,
                )
            finally:
                await store.close()

            pm = await get_project_manager()
            await pm.create_containerized_project(
                project_id, name, resolved_description, leader.id_card,
            )
            await self.ensure_started(project_id)
            await self.trigger_round(
                project_id, "project_created", COMPANY_CREATED_PROMPT,
            )
            return {
                "project": await pm.get_project(project_id),
                "leader": leader.to_summary(),
            }
        except Exception:
            await self._discard(project_id)
            try:
                await pm.delete_project(project_id)
            except Exception as exc:
                print(f"[项目服务] 回滚全局项目行失败: {exc}")
            shutil.rmtree(project_dir, ignore_errors=True)
            await pool.delete(leader.id_card)
            raise

    async def _discard(self, project_id: str):
        service = self._services.pop(project_id, None)
        if service is not None:
            await service.stop()
        client = self._clients.pop(project_id, None)
        if client is not None:
            await client.aclose()
        task = self._subscriptions.pop(project_id, None)
        if task is not None:
            task.cancel()
        if self._container_manager is not None:
            try:
                await self._container_manager.remove(project_id)
            except Exception:
                pass

    async def ensure_started(self, project_id: str) -> None:
        lock = self._start_locks.get(project_id)
        if lock is None:
            lock = asyncio.Lock()
            self._start_locks[project_id] = lock
        async with lock:
            if project_id in self._services or project_id in self._clients:
                return
            project = await self._global_project(project_id)
            if project is None or project.get("runtime_mode") != "container":
                raise RuntimeError("不是容器运行项目")
            if self.use_docker:
                await self._container_manager.ensure(project_id)
                status = self._container_manager.status(project_id)
                if not status.get("service_url"):
                    raise RuntimeError("项目服务端口未就绪")
                client = _new_project_client(status["service_url"])
                await self._wait_ready(client)
                self._clients[project_id] = client
                self._subscriptions[project_id] = asyncio.create_task(
                    self._pump_ws(project_id, status["service_url"])
                )
            else:
                service = ProjectService(project_id, data_root=self.data_root)
                await service.start()
                service.store.append_runtime_log("非容器隔离、非目标运行架构：进程内开发模式")
                self._services[project_id] = service
                self._subscriptions[project_id] = asyncio.create_task(
                    self._pump_inprocess(project_id, service)
                )
            pm = await get_project_manager()
            await pm.update_project_started(project_id, True)

    @staticmethod
    async def _wait_ready(client: httpx.AsyncClient, timeout: float = 30.0):
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            try:
                response = await client.get("/internal/health")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
        raise RuntimeError("项目服务启动超时")

    async def _pump_inprocess(self, project_id: str, service: ProjectService):
        queue = service.subscribe()
        try:
            while True:
                message = await queue.get()
                await self._broadcast(project_id, message)
        except asyncio.CancelledError:
            service.unsubscribe(queue)
            raise

    async def _pump_ws(self, project_id: str, base_url: str):
        import websockets

        ws_url = base_url.replace("http://", "ws://").rstrip("/") + "/internal/events"
        try:
            async with websockets.connect(ws_url) as socket:
                async for raw in socket:
                    import json
                    await self._broadcast(project_id, json.loads(raw))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[项目服务] 事件流断开: {e}")

    def _service(self, project_id: str) -> ProjectService:
        service = self._services.get(project_id)
        if service is None:
            raise RuntimeError("项目服务未启动")
        return service

    def _client(self, project_id: str) -> httpx.AsyncClient:
        client = self._clients.get(project_id)
        if client is None:
            raise RuntimeError("项目服务未启动")
        return client

    async def get_state(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_state()
        response = await self._client(project_id).get("/internal/state")
        return response.json()

    async def get_product(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_product()
        response = await self._client(project_id).get("/internal/product")
        return response.json()

    async def product_action(self, project_id: str, payload: dict) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            runtime = self._service(project_id).runtime
            return await runtime.product.action(payload["action"], payload)
        response = await self._client(project_id).post(
            "/internal/product", json=payload,
        )
        return response.json()

    async def proxy_product(
        self, project_id: str, path: str, method: str,
        headers: dict, body: bytes, query: str = "",
    ):
        """把固定产品地址转发到产品端口，不经过项目管理接口。"""
        descriptor = await self.get_product(project_id)
        product = descriptor["product"]
        if product["status"] != "running":
            raise ProductUnavailable(
                product.get("error") or f"产品当前状态为 {product['status']}"
            )
        if project_id in self._services:
            port = self._service(project_id).runtime.product.port
            base_url = f"http://127.0.0.1:{port}"
        else:
            status = self._container_manager.status(project_id)
            base_url = status.get("product_service_url")
            if not base_url:
                raise ProductUnavailable("产品端口未就绪")
        target = "/" + (path or "").lstrip("/")
        if query:
            target += "?" + query
        excluded = {"host", "content-length", "connection", "transfer-encoding"}
        request_headers = {
            key: value for key, value in headers.items()
            if key.lower() not in excluded
        }
        client = httpx.AsyncClient(base_url=base_url, timeout=60.0)
        try:
            request = client.build_request(
                method, target, headers=request_headers, content=body,
            )
            response = await client.send(request, stream=True)
        except httpx.HTTPError as exc:
            await client.aclose()
            raise ProductUnavailable(f"产品不可达: {exc}") from exc

        async def stream():
            try:
                async for chunk in response.aiter_raw():
                    yield chunk
            finally:
                await response.aclose()
                await client.aclose()

        response_headers = {
            key: value for key, value in response.headers.items()
            if key.lower() not in {"content-length", "connection", "transfer-encoding"}
        }
        return response.status_code, response_headers, stream()

    async def get_chat_history(self, project_id: str, limit: int = 100) -> list[dict]:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return self._service(project_id).runtime.get_chat_history(limit)
        response = await self._client(project_id).get(
            "/internal/chat/history", params={"limit": limit}
        )
        return response.json()["messages"]

    async def chat(
        self, project_id: str, content: str, chat_type: str = "group",
        attachments: Optional[list] = None,
        client_message_id: Optional[str] = None,
    ) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).chat(
                content, chat_type, attachments,
                client_message_id=client_message_id,
            )
        payload = {
            "content": content, "chat_type": chat_type,
            "attachments": list(attachments or []),
        }
        if client_message_id is not None:
            payload["client_message_id"] = client_message_id
        response = await self._client(project_id).post(
            "/internal/chat", json=payload,
        )
        return response.json()

    async def get_live_state(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_live_state()
        response = await self._client(project_id).get("/internal/live-state")
        return response.json()

    async def retry_execution(self, project_id: str, execution_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).retry_execution(execution_id)
        response = await self._client(project_id).post(
            f"/internal/executions/{execution_id}/retry"
        )
        if response.status_code >= 400:
            return {
                "error": _error_detail(response.content, "重试失败"),
                "status_code": response.status_code,
            }
        return response.json()

    async def chat_direct(
        self, project_id: str, id_card: str, content: str,
        attachments: Optional[list] = None,
        client_message_id: Optional[str] = None,
    ) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            runtime = self._service(project_id).runtime
            if id_card != runtime.leader_id_card:
                return {"error": "只能与项目 Leader 对话", "status_code": 400}
            return {"result": await runtime.leader_chat_direct(
                id_card, content, attachments,
                client_message_id=client_message_id,
            )}
        payload = {
            "content": content, "attachments": list(attachments or []),
        }
        if client_message_id is not None:
            payload["client_message_id"] = client_message_id
        response = await self._client(project_id).post(
            "/internal/chat/direct", json=payload,
        )
        return response.json()

    # ─── 文件上传与下载转发 ─────────────────────────

    async def upload_file(
        self, project_id: str, filename: str, chunks,
    ) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).save_upload(filename, chunks)
        from urllib.parse import quote
        from backend.core.file_transfer import FileTooLarge, InvalidFilePath

        headers = {"X-Filename": quote(filename or "")}
        async with self._client(project_id).stream(
            "POST", "/internal/files", content=chunks, headers=headers,
        ) as response:
            body = await response.aread()
            if response.status_code == 413:
                raise FileTooLarge(_error_detail(body, "单个文件不能超过 100MB"))
            if response.status_code >= 400:
                raise InvalidFilePath(_error_detail(body, "文件上传失败"))
            return json.loads(body)

    async def open_download(self, project_id: str, rel: str):
        """返回 (异步字节流, 文件名, MIME)；容器项目流式转发内部文件接口。"""
        await self.ensure_started(project_id)
        if project_id in self._services:
            import mimetypes
            from backend.core.file_transfer import iter_file

            path = self._service(project_id).resolve_download(rel)
            return (
                iter_file(path),
                path.name,
                mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            )
        from backend.core.file_transfer import InvalidFilePath

        client = self._client(project_id)
        request = client.build_request(
            "GET", "/internal/files", params={"path": rel}
        )
        response = await client.send(request, stream=True)
        if response.status_code >= 400:
            body = await response.aread()
            await response.aclose()
            if response.status_code == 400:
                raise InvalidFilePath(_error_detail(body, "文件路径不合法"))
            raise FileNotFoundError(rel)

        filename = os.path.basename(rel) or "file"

        async def stream():
            try:
                async for chunk in response.aiter_raw():
                    yield chunk
            finally:
                await response.aclose()

        return (
            stream(),
            filename,
            response.headers.get("content-type") or "application/octet-stream",
        )

    async def trigger_round(self, project_id: str, trigger: str, prompt: str = "") -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).trigger_round(trigger, prompt)
        response = await self._client(project_id).post(
            "/internal/round", json={"trigger": trigger, "prompt": prompt}
        )
        return response.json()

    async def get_resources(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_resources()
        response = await self._client(project_id).get("/internal/resources")
        return response.json()

    async def save_resources(self, project_id: str, resources: list[dict]) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            from backend.core.project_resources import ResourceValidationError

            try:
                return await self._service(project_id).save_resources(resources)
            except ResourceValidationError as exc:
                return {"error": str(exc), "status_code": 400}
        response = await self._client(project_id).put(
            "/internal/resources", json={"resources": resources},
        )
        if response.status_code >= 400:
            return {
                "error": _error_detail(response.content, "保存项目资源失败"),
                "status_code": response.status_code,
            }
        return response.json()

    async def get_leader_info(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_leader_info()
        response = await self._client(project_id).get("/internal/leader")
        return response.json()

    async def list_tasks(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_tasks()
        response = await self._client(project_id).get("/internal/tasks")
        return response.json()

    async def get_task_detail(self, project_id: str, task_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_task_detail(task_id)
        response = await self._client(project_id).get(f"/internal/tasks/{task_id}")
        data = response.json()
        if response.status_code == 404:
            data.setdefault("status_code", 404)
        return data

    async def get_activity(self, project_id: str, **filters) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_activity(**filters)
        response = await self._client(project_id).get("/internal/activity", params=filters)
        return response.json()

    async def _profile_payload(self, id_card: Optional[str]) -> Optional[dict]:
        if not id_card:
            return None
        from backend.core.talent_pool import get_talent_pool

        profile = await (await get_talent_pool()).get(id_card)
        return profile.model_dump(mode="json") if profile else None

    async def team_list(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).list_team()
        response = await self._client(project_id).get("/internal/team")
        return response.json()

    async def team_create_position(
        self, project_id: str, title: str, responsibility: str, actor: str = "user",
    ) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).create_position(
                title, responsibility, actor=actor,
            )
        response = await self._client(project_id).post(
            "/internal/team/positions",
            json={"title": title, "responsibility": responsibility},
        )
        return response.json()

    async def team_rename_position(
        self, project_id: str, position_id: str, title: str,
    ) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            if await self._service(project_id).is_leader_position(position_id):
                return {"success": False, "error": "Leader 岗位不能变更"}
            ok = await self._service(project_id).rename_position(position_id, title)
            return {"success": ok, "error": None if ok else "岗位不存在"}
        response = await self._client(project_id).put(
            f"/internal/team/positions/{position_id}", json={"title": title}
        )
        return response.json()

    async def team_is_leader_position(self, project_id: str, position_id: str) -> bool:
        team = await self.team_list(project_id)
        for position in team.get("positions", []):
            if position["id"] == position_id:
                return bool(position.get("is_leader"))
        return False

    async def team_delete_position(
        self, project_id: str, position_id: str, actor: str = "user",
    ) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).delete_position(
                position_id, actor=actor,
            )
        response = await self._client(project_id).delete(
            f"/internal/team/positions/{position_id}"
        )
        return response.json()

    async def team_assign(
        self, project_id: str, position_id: str, id_card: Optional[str],
    ) -> dict:
        await self.ensure_started(project_id)
        payload = {
            "id_card": id_card,
            "agent_profile": await self._profile_payload(id_card),
        }
        if project_id in self._services:
            return await self._service(project_id).assign_agent(
                position_id, id_card, payload["agent_profile"],
            )
        response = await self._client(project_id).post(
            f"/internal/team/positions/{position_id}/assign", json=payload,
        )
        return response.json()

    async def team_fire(self, project_id: str, position_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).fire_member(position_id)
        response = await self._client(project_id).post(
            f"/internal/team/positions/{position_id}/fire"
        )
        return response.json()

    async def team_replace(
        self, project_id: str, position_id: str, id_card: str,
    ) -> dict:
        await self.ensure_started(project_id)
        payload = {
            "id_card": id_card,
            "agent_profile": await self._profile_payload(id_card),
        }
        if project_id in self._services:
            return await self._service(project_id).replace_member(
                position_id, id_card, payload["agent_profile"],
            )
        response = await self._client(project_id).post(
            f"/internal/team/positions/{position_id}/replace", json=payload,
        )
        return response.json()

    async def team_confirm(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).confirm_team()
        response = await self._client(project_id).post("/internal/team/confirm")
        return response.json()

    async def export_member(self, project_id: str, id_card: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).export_member(id_card)
        response = await self._client(project_id).get(
            f"/internal/reflux/export/{id_card}"
        )
        return response.json()

    async def record_reflux(
        self, project_id: str, source_id_card: str,
        created_id_card: str, position_id: str,
    ) -> None:
        if project_id in self._services:
            await self._service(project_id).record_reflux(
                source_id_card, created_id_card, position_id,
            )
            return
        await self._client(project_id).post(
            "/internal/reflux/record",
            json={
                "source_id_card": source_id_card,
                "created_id_card": created_id_card,
                "position_id": position_id,
            },
        )

    def team_manager(self, project_id: str):
        return ContainerPositionManager(self, project_id)

    async def get_deliveries(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_deliveries()
        response = await self._client(project_id).get("/internal/deliveries")
        return response.json()

    async def get_blackboard_entry(self, project_id: str, entry_id: int) -> Optional[dict]:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_blackboard_entry(entry_id)
        response = await self._client(project_id).get(
            f"/internal/blackboard/entry/{entry_id}"
        )
        if response.status_code == 404:
            return None
        return response.json().get("entry")

    async def pause(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            result = await self._service(project_id).pause()
        else:
            response = await self._client(project_id).post("/internal/pause")
            result = response.json()
        await self._sync_global(project_id)
        return result

    async def resume(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            result = await self._service(project_id).resume()
        else:
            response = await self._client(project_id).post("/internal/resume")
            result = response.json()
        await self._sync_global(project_id)
        return result

    async def raise_budget(self, project_id: str, new_limit: int) -> dict:
        info = await self.get_leader_info(project_id)
        if new_limit <= info["budget"]["used"]:
            return {"error": "新上限必须大于今日已用次数", "status_code": 400}
        if project_id in self._services:
            result = await self._service(project_id).raise_budget(new_limit)
        else:
            response = await self._client(project_id).post(
                "/internal/budget", json={"daily_limit": new_limit}
            )
            result = response.json()
        await self._sync_global(project_id)
        return result

    async def stop_runtime(self, project_id: str) -> dict:
        await self._stop_transport(project_id)
        return {"success": True}

    async def stop_terminal(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            await self._service(project_id).stop_terminal()
        else:
            await self._client(project_id).post("/internal/stop")
        await self._sync_global(project_id)
        await self._stop_transport(project_id)
        return {"success": True, "project": await self._global_project(project_id)}

    async def reopen(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            result = await self._service(project_id).reopen()
        else:
            response = await self._client(project_id).post("/internal/reopen")
            result = response.json()
        await self._sync_global(project_id)
        return result

    async def delete_project(self, project_id: str) -> dict:
        await self._stop_transport(project_id)
        pm = await get_project_manager()
        success = await pm.delete_project(project_id)
        if not success:
            return {"error": "项目不存在", "status_code": 404}
        return {"success": True}

    async def _sync_global(self, project_id: str):
        """把项目库中的业务状态同步到全局管理行（只同步管理字段）。"""
        store = ProjectStore(project_id, data_root=self.data_root)
        await store.open(read_only=True)
        try:
            project = await store.get_project()
        finally:
            await store.close()
        if project is None:
            return
        pm = await get_project_manager()
        await pm.db.execute(
            "UPDATE projects SET status = ?, leader_status = ?, started = ?, "
            "updated_at = ? WHERE id = ?",
            (
                project["status"],
                project["leader_status"],
                project["started"],
                project["updated_at"],
                project_id,
            ),
        )
        await pm.db.commit()

    async def _stop_transport(self, project_id: str):
        task = self._subscriptions.pop(project_id, None)
        if task is not None:
            task.cancel()
        service = self._services.pop(project_id, None)
        if service is not None:
            await service.stop()
        client = self._clients.pop(project_id, None)
        if client is not None:
            await client.aclose()
        if self._container_manager is not None:
            try:
                await self._container_manager.stop(project_id)
            except Exception as e:
                print(f"[项目服务] 停止容器失败: {e}")
        pm = await get_project_manager()
        await pm.update_project_started(project_id, False)


class ContainerPositionManager:
    """把 team_routes 的 PositionManager 调用转给项目服务。"""

    def __init__(self, manager: ProjectServiceManager, project_id: str):
        self.manager = manager
        self.project_id = project_id

    async def list_positions(self, project_id: str) -> list[dict]:
        return (await self.manager.team_list(self.project_id))["positions"]

    async def create_position(
        self, project_id: str, title: str, responsibility: str = "",
        actor: str = "leader",
    ) -> dict:
        return await self.manager.team_create_position(
            self.project_id, title, responsibility, actor=actor,
        )

    async def rename_position(self, position_id: str, title: str) -> bool:
        result = await self.manager.team_rename_position(
            self.project_id, position_id, title,
        )
        return bool(result.get("success"))

    async def is_leader_position(self, position_id: str) -> bool:
        return await self.manager.team_is_leader_position(
            self.project_id, position_id,
        )

    async def delete_position(
        self, project_id: str, position_id: str, actor: str = "leader",
    ) -> dict:
        return await self.manager.team_delete_position(
            self.project_id, position_id, actor=actor,
        )

    async def assign_agent(self, position_id: str, id_card: Optional[str]) -> dict:
        return await self.manager.team_assign(
            self.project_id, position_id, id_card,
        )

    async def fire_member(
        self, project_id: str, position_id: str, actor: str = "leader",
    ) -> dict:
        return await self.manager.team_fire(self.project_id, position_id)

    async def replace_member(
        self, project_id: str, position_id: str, id_card: str,
        actor: str = "leader",
    ) -> dict:
        return await self.manager.team_replace(
            self.project_id, position_id, id_card,
        )

    async def get_assigned_agents(self, project_id: str) -> list[dict]:
        positions = await self.list_positions(project_id)
        return [
            {
                "position_id": position["id"],
                "title": position["title"],
                "id_card": position["assigned_agent_card"],
            }
            for position in positions
            if position.get("assigned_agent_card")
        ]

    async def is_team_ready(self, project_id: str) -> bool:
        return bool(await self.get_assigned_agents(project_id))