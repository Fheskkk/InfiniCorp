"""项目容器内部服务：单个项目的自治运行时、查询接口与事件流。"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

from backend.core.activity_log import ActivityLog
from backend.core.project_manager import ProjectManager
from backend.core.project_runtime import ProjectRuntime
from backend.core.project_store import ProjectStore


class ChatCommand(BaseModel):
    content: str = ""
    chat_type: str = "group"
    attachments: list[dict] = []
    client_message_id: Optional[str] = None


class TriggerCommand(BaseModel):
    trigger: str
    prompt: str = ""


class BudgetCommand(BaseModel):
    daily_limit: int


class ProductCommand(BaseModel):
    action: str
    start_command: str = ""
    health_path: str = "/"


class ResourcesCommand(BaseModel):
    resources: list[dict] = []


class ProjectUpdateCommand(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None


class ProjectService:
    """一个项目容器内只存在一个 ProjectService。"""

    def __init__(
        self,
        project_id: str,
        data_root: Optional[Path] = None,
        project_dir: Optional[Path] = None,
    ):
        self.project_id = project_id
        self.store = ProjectStore(
            project_id, data_root=data_root, project_dir=project_dir,
        )
        self.project_manager: Optional[ProjectManager] = None
        self.runtime: Optional[ProjectRuntime] = None
        self._subscribers: set[asyncio.Queue] = set()
        self._lifecycle_lock = asyncio.Lock()
        self._started = False

    @property
    def started(self) -> bool:
        return self._started

    async def start(self, auto_recover: bool = True):
        async with self._lifecycle_lock:
            if self._started:
                return
            await self.store.open()
            self.project_manager = ProjectManager(self.store.db)
            project = await self.store.get_project()
            if project is None:
                await self.store.close()
                raise RuntimeError("项目存储尚未初始化")
            self.runtime = ProjectRuntime(
                self.project_id,
                self.project_manager,
                broadcast=self._broadcast,
                execution_mode="container",
                workspace_path=self.store.workspace_dir,
            )
            try:
                await self.runtime.start(service_resume=True)
                if project.get("status") in ("active", "completed"):
                    await self.project_manager.update_project_started(self.project_id, True)
                self._started = True
                self.store.append_runtime_log("项目运行时服务已启动")
                if auto_recover and await self._should_auto_recover():
                    asyncio.create_task(self.trigger_program("recovery", ""))
            except Exception:
                await self.runtime.stop()
                await self.store.close()
                self.runtime = None
                raise

    async def _should_auto_recover(self) -> bool:
        """working 且此前跑过协调步骤的公司才自动续跑；新公司首建不触发。"""
        project = await self.store.get_project()
        if (
            project is None
            or project.get("status") != "active"
            or project.get("run_state") != "working"
        ):
            return False
        row = await self.store.db.fetch_one(
            "SELECT COUNT(*) AS n FROM activity_log "
            "WHERE project_id = ? AND type = 'context_read'",
            (self.project_id,),
        )
        return bool(row and int(row["n"]) > 0)

    async def stop(self):
        async with self._lifecycle_lock:
            runtime = self.runtime
            if runtime is not None:
                await runtime.stop()
            if self.project_manager is not None and self.store.db is not None:
                await self.project_manager.update_project_started(self.project_id, False)
            if self.store.project_dir.is_dir():
                self.store.append_runtime_log("项目运行时服务已停止")
            await self.store.close()
            self.runtime = None
            self.project_manager = None
            self._started = False

    def _require_runtime(self) -> ProjectRuntime:
        if not self._started or self.runtime is None:
            raise RuntimeError("项目运行时服务未启动")
        return self.runtime

    async def chat(
        self, content: str, chat_type: str = "group",
        attachments: Optional[list] = None,
        client_message_id: Optional[str] = None,
    ) -> dict:
        return await self._require_runtime().handle_user_message(
            content, chat_type, attachments=attachments,
            client_message_id=client_message_id,
        )

    # ─── 项目文件上传与下载 ─────────────────────────

    async def save_upload(self, filename: str, chunks) -> dict:
        from backend.core.file_transfer import (
            attachment_meta,
            clean_display_name,
            unique_upload_path,
            write_stream,
        )

        workspace = self.store.workspace_dir
        workspace.mkdir(parents=True, exist_ok=True)
        display = clean_display_name(filename)
        target = unique_upload_path(workspace, display)
        await write_stream(target, chunks)
        return {"file": attachment_meta(workspace, target, display_name=display)}

    def resolve_download(self, rel: str) -> Path:
        from backend.core.file_transfer import resolve_within

        path = resolve_within(self.store.workspace_dir, rel)
        if not path.is_file():
            raise FileNotFoundError(rel)
        return path

    async def trigger_program(self, trigger: str, prompt: str = "") -> dict:
        return await self._require_runtime().trigger_program(trigger, prompt)

    async def get_state(self) -> dict:
        runtime = self._require_runtime()
        return {
            "started": runtime.started,
            "mode": runtime.mode,
            "blackboard": await runtime.get_blackboard_view(),
            "chat_history": await runtime.chat_history_for_init(),
        }

    async def get_live_state(self) -> dict:
        runtime = self._require_runtime()
        project = await self.store.get_project()
        return {
            "run_state": (project or {}).get("run_state") or "working",
            "executions": await runtime.active_execution_snapshots(),
        }

    async def retry_execution(self, execution_id: str) -> dict:
        runtime = self._require_runtime()
        return await runtime.retry_execution(execution_id)

    async def get_product(self) -> dict:
        runtime = self._require_runtime()
        if runtime.product is None:
            raise RuntimeError("产品服务未初始化")
        return {"product": runtime.product.info()}

    async def product_action(self, command: ProductCommand) -> dict:
        runtime = self._require_runtime()
        if runtime.product is None:
            raise RuntimeError("产品服务未初始化")
        return await runtime.product.action(command.action, command.model_dump())

    async def update_project(
        self, name: Optional[str] = None, description: Optional[str] = None,
    ) -> dict:
        from backend.core.blackboard import Blackboard
        from backend.core.company_templates import update_company_profile

        project = await self.store.update_identity(name=name, description=description)
        if project is None:
            return {"error": "项目不存在", "status_code": 404}
        board = (
            self.runtime.blackboard
            if self.runtime is not None
            else Blackboard(self.project_id, self.store.db)
        )
        await update_company_profile(board, name=name, description=description)
        return {"project": project}

    async def get_resources(self) -> dict:
        from backend.core.project_resources import list_resources

        return {"resources": await list_resources(self.store.db, self.project_id)}

    async def save_resources(self, rows) -> dict:
        from backend.core.project_resources import replace_resources

        return {"resources": await replace_resources(self.store.db, self.project_id, rows)}

    async def get_runtime_info(self) -> dict:
        runtime = self._require_runtime()
        await runtime._rollover_budget_if_new_day()
        project = await self.store.get_project()
        return {
            "state": project.get("run_state") or "working",
            "budget": await runtime.budget.get(),
        }

    async def get_tasks(self) -> dict:
        runtime = self._require_runtime()
        return {"tasks": await runtime.program.tasks.list()}

    async def get_execution(self, execution_id: str) -> dict:
        runtime = self._require_runtime()
        if runtime.program is None:
            return {"error": "统一执行未启用", "status_code": 404}
        execution = await runtime.program.get_execution(execution_id)
        if execution is None:
            return {"error": "执行不存在", "status_code": 404}
        return {"execution": execution}

    async def get_task_detail(self, task_id: str) -> dict:
        runtime = self._require_runtime()
        detail = await runtime.program.tasks.detail(task_id)
        if detail is None:
            return {"error": "任务不存在", "status_code": 404}
        return detail

    async def get_activity(self, **filters) -> dict:
        return await ActivityLog(self.store.db).query(self.project_id, **filters)

    async def get_blackboard_entry(self, entry_id: int):
        return await self._require_runtime().blackboard.read_detail(
            entry_id, viewer_role="user",
        )

    async def get_deliveries(self) -> dict:
        return await self._require_runtime().get_deliveries()

    async def pause(self) -> dict:
        return await self._require_runtime().pause()

    async def resume(self) -> dict:
        return await self._require_runtime().resume()

    async def raise_budget(self, new_limit: int) -> dict:
        runtime = self._require_runtime()
        budget = await runtime.budget.set_limit(new_limit)
        project = await self.store.get_project()
        if (
            project.get("status") == "active"
            and project.get("run_state") == "budget_exhausted"
        ):
            await runtime.set_run_state("working")
            runtime._last_activity_at = datetime.now()
            if runtime.program is not None:
                await runtime.program._pump()
        return {"budget": budget}

    async def stop_terminal(self):
        runtime = self._require_runtime()
        if runtime.product is not None:
            await runtime.product.action("stop")
        await ActivityLog(self.store.db).append(
            self.project_id, "stopped", action="停止项目", result="success",
            actor="program", detail={},
        )
        await runtime.set_run_state("stopped")
        await self.store.db.execute(
            "UPDATE projects SET status = 'archived', started = 0 WHERE id = ?",
            (self.project_id,),
        )
        await self.store.db.commit()
        await runtime.stop()

    async def reopen(self) -> dict:
        runtime = self._require_runtime()
        await self.store.db.execute(
            "UPDATE projects SET status = 'active', started = 1 WHERE id = ?",
            (self.project_id,),
        )
        await self.store.db.commit()
        await runtime.set_run_state("working")
        await ActivityLog(self.store.db).append(
            self.project_id, "project_reopened", action="重新开启项目",
            result="success", actor="system",
        )
        try:
            asyncio.create_task(self.trigger_program("reopen", ""))
        except RuntimeError:
            await self.trigger_program("reopen", "")
        return {"success": True, "project": await self.store.get_project()}

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue):
        self._subscribers.discard(queue)

    async def _broadcast(self, project_id: str, message: dict):
        if project_id != self.project_id:
            return
        for queue in list(self._subscribers):
            await queue.put(message)


def create_project_service_app(service: ProjectService) -> FastAPI:
    """构建项目内部应用；宿主不挂载这些路由到公网。"""

    @asynccontextmanager
    async def lifespan(_app):
        owns_runtime = not service.started
        if owns_runtime:
            await service.start()
        try:
            yield
        finally:
            if owns_runtime:
                await service.stop()

    app = FastAPI(title=f"InfiniCorp Project {service.project_id}", lifespan=lifespan)
    app.state.project_service = service

    @app.get("/internal/health")
    async def health():
        runtime = service._require_runtime()
        project = await service.store.get_project()
        return {
            "project_id": service.project_id,
            "status": "running",
            "mode": runtime.mode,
            "run_state": project["run_state"],
        }

    @app.get("/internal/project")
    async def project():
        return {"project": await service.store.get_project()}

    @app.put("/internal/project")
    async def update_project(command: ProjectUpdateCommand):
        result = await service.update_project(command.name, command.description)
        if result.get("status_code") == 404:
            raise HTTPException(status_code=404, detail=result.get("error", "项目不存在"))
        return result

    @app.post("/internal/chat")
    async def chat(command: ChatCommand):
        from backend.core.file_transfer import InvalidFilePath

        try:
            return await service.chat(
                command.content, command.chat_type, command.attachments,
                client_message_id=command.client_message_id,
            )
        except (ValueError, InvalidFilePath) as e:
            raise HTTPException(status_code=400, detail=str(e))
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="文件不存在")

    @app.post("/internal/trigger")
    async def trigger_command(command: TriggerCommand):
        return await service.trigger_program(command.trigger, command.prompt)

    @app.get("/internal/state")
    async def state():
        return await service.get_state()

    @app.get("/internal/live-state")
    async def live_state():
        return await service.get_live_state()

    @app.get("/internal/product")
    async def product():
        return await service.get_product()

    @app.post("/internal/product")
    async def product_action(command: ProductCommand):
        return await service.product_action(command)

    @app.get("/internal/runtime")
    async def runtime_info():
        return await service.get_runtime_info()

    @app.get("/internal/resources")
    async def resources():
        return await service.get_resources()

    @app.put("/internal/resources")
    async def save_resources(command: ResourcesCommand):
        from backend.core.project_resources import ResourceValidationError

        try:
            return await service.save_resources(command.resources)
        except ResourceValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/internal/chat/history")
    async def history(limit: int = 100):
        return {"messages": service._require_runtime().get_chat_history(limit)}

    @app.post("/internal/files")
    async def upload_file(request: Request):
        from backend.core.file_transfer import FileTooLarge, InvalidFilePath

        filename = request.headers.get("x-filename", "")
        try:
            return await service.save_upload(filename, request.stream())
        except FileTooLarge as e:
            raise HTTPException(status_code=413, detail=str(e))
        except InvalidFilePath as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/internal/files")
    async def download_file(path: str):
        from backend.core.file_transfer import InvalidFilePath

        try:
            file_path = service.resolve_download(path)
        except InvalidFilePath as e:
            raise HTTPException(status_code=400, detail=str(e))
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="文件不存在")
        return FileResponse(file_path)

    @app.post("/internal/pause")
    async def pause():
        return await service.pause()

    @app.post("/internal/resume")
    async def resume():
        return await service.resume()

    @app.post("/internal/stop")
    async def stop():
        await service.stop_terminal()
        return {"success": True}

    @app.post("/internal/reopen")
    async def reopen():
        return await service.reopen()

    @app.post("/internal/budget")
    async def budget(command: BudgetCommand):
        return await service.raise_budget(command.daily_limit)

    @app.get("/internal/tasks/{task_id}")
    async def task_detail(task_id: str):
        return await service.get_task_detail(task_id)

    @app.get("/internal/deliveries")
    async def deliveries():
        return await service.get_deliveries()

    @app.get("/internal/blackboard/entry/{entry_id}")
    async def blackboard_entry(entry_id: int):
        entry = await service.get_blackboard_entry(entry_id)
        if entry is None:
            return {"error": "条目不存在", "status_code": 404}
        return {"entry": entry}

    @app.get("/internal/tasks")
    async def tasks():
        return await service.get_tasks()

    @app.get("/internal/executions/{execution_id}")
    async def execution(execution_id: str):
        result = await service.get_execution(execution_id)
        if result.get("status_code") == 404:
            raise HTTPException(status_code=404, detail=result["error"])
        return result

    @app.post("/internal/executions/{execution_id}/retry")
    async def retry_execution(execution_id: str):
        result = await service.retry_execution(execution_id)
        if result.get("error"):
            raise HTTPException(
                status_code=result.get("status_code", 400), detail=result["error"],
            )
        return result

    @app.get("/internal/blackboard")
    async def blackboard():
        return {"blackboard": await service._require_runtime().get_blackboard_view()}

    @app.get("/internal/activity")
    async def activity(limit: int = 50, offset: int = 0):
        return await ActivityLog(service.store.db).query(
            service.project_id, limit=limit, offset=offset,
        )

    @app.websocket("/internal/events")
    async def events(websocket: WebSocket):
        await websocket.accept()
        queue = service.subscribe()
        try:
            await websocket.send_json({
                "type": "project_ready",
                "data": {"project_id": service.project_id},
            })
            while True:
                await websocket.send_json(await queue.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            service.unsubscribe(queue)

    return app