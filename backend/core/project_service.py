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
from backend.core.knowledge_store import KnowledgeStore
from backend.core.position_manager import PositionManager
from backend.core.project_manager import ProjectManager
from backend.core.project_runtime import ProjectRuntime
from backend.core.project_store import ProjectStore
from backend.core.task_manager import TaskManager
from backend.models.agent_profile import AgentProfile


class ChatCommand(BaseModel):
    content: str = ""
    chat_type: str = "group"
    attachments: list[dict] = []
    client_message_id: Optional[str] = None


class RoundCommand(BaseModel):
    trigger: str
    prompt: str = ""


class BudgetCommand(BaseModel):
    daily_limit: int


class ProductCommand(BaseModel):
    action: str
    start_command: str = ""
    health_path: str = "/"


class PositionCommand(BaseModel):
    title: str
    responsibility: str = ""


class RenamePositionCommand(BaseModel):
    title: str


class ResourcesCommand(BaseModel):
    resources: list[dict] = []


class AssignCommand(BaseModel):
    id_card: Optional[str] = None
    agent_profile: Optional[dict] = None


class ReplaceCommand(BaseModel):
    id_card: str
    agent_profile: Optional[dict] = None


class RefluxRecord(BaseModel):
    source_id_card: str
    created_id_card: str
    position_id: str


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
            await TaskManager(self.store.db, self.project_id).cancel_running_attempts(
                "容器中断，执行尝试被取消"
            )
            positions = PositionManager(self.store.db)
            assigned = await positions.get_assigned_agents(self.project_id)
            self.runtime = ProjectRuntime(
                self.project_id,
                self.project_manager,
                KnowledgeStore(self.store.db),
                broadcast=self._broadcast,
                execution_mode="container",
                workspace_path=self.store.workspace_dir,
                memory_path=self.store.memory_dir,
            )
            try:
                await self.runtime.start(assigned, service_resume=True)
                if project.get("status") in ("active", "completed"):
                    await self.project_manager.update_project_started(self.project_id, True)
                self._started = True
                self.store.append_runtime_log("项目运行时服务已启动")
                if auto_recover and await self._should_auto_recover():
                    asyncio.create_task(self.trigger_round(
                        "recovery",
                        "项目容器已重建。请检查任务清单、成员状态与工作区文件，继续推进；"
                        "如无需推进，简要说明当前状态。",
                    ))
            except Exception:
                await self.runtime.stop()
                await self.store.close()
                self.runtime = None
                raise

    async def _should_auto_recover(self) -> bool:
        """working 且此前跑过轮次的项目才自动续跑；新项目首建不触发。"""
        project = await self.store.get_project()
        if (
            project is None
            or project.get("status") != "active"
            or project.get("leader_status") != "working"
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
        return await self._require_runtime().leader_chat(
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

    async def trigger_round(self, trigger: str, prompt: str = "") -> dict:
        return await self._require_runtime().trigger_leader_round(trigger, prompt)

    async def get_state(self) -> dict:
        runtime = self._require_runtime()
        return {
            "started": runtime.started,
            "mode": runtime.mode,
            "agents": runtime.get_agents_info(),
            "blackboard": await runtime.get_blackboard_view(),
            "chat_history": await runtime.chat_history_for_init(),
        }

    async def get_live_state(self) -> dict:
        runtime = self._require_runtime()
        project = await self.store.get_project()
        return {
            "leader_state": (project or {}).get("leader_status") or "working",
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

    async def get_resources(self) -> dict:
        """读取用户填写的项目资源（完整键值对与备注）。"""
        from backend.core.project_resources import list_resources

        return {"resources": await list_resources(self.store.db, self.project_id)}

    async def save_resources(self, rows) -> dict:
        """整表保存项目资源；校验失败抛 ResourceValidationError。"""
        from backend.core.project_resources import replace_resources

        return {"resources": await replace_resources(self.store.db, self.project_id, rows)}

    async def get_leader_info(self) -> dict:
        runtime = self._require_runtime()
        project = await self.store.get_project()
        leader = None
        if project.get("leader_id_card"):
            profile = await self.store.get_agent_snapshot(project["leader_id_card"])
            if profile:
                leader = {"id_card": profile.id_card, "name": profile.name}
        await runtime._rollover_budget_if_new_day()
        project = await self.store.get_project()
        return {
            "leader": leader,
            "state": project.get("leader_status") or "working",
            "budget": await runtime.budget.get(),
        }

    async def get_tasks(self) -> dict:
        runtime = self._require_runtime()
        if runtime.execution_engine is not None:
            return {"tasks": await runtime.execution_engine.blackboard_tasks.list()}
        return {"tasks": await runtime.task_manager.list()}

    async def get_execution(self, execution_id: str) -> dict:
        runtime = self._require_runtime()
        if runtime.execution_engine is None:
            return {"error": "统一执行未启用", "status_code": 404}
        execution = await runtime.execution_engine.get_execution(execution_id)
        if execution is None:
            return {"error": "执行不存在", "status_code": 404}
        return {"execution": execution}

    async def get_task_detail(self, task_id: str) -> dict:
        runtime = self._require_runtime()
        if runtime.execution_engine is not None:
            detail = await runtime.execution_engine.blackboard_tasks.detail(task_id)
            if detail is None:
                return {"error": "任务不存在", "status_code": 404}
            return detail
        manager = runtime.task_manager
        task = await manager.get(task_id)
        if task is None:
            return {"error": "任务不存在", "status_code": 404}
        return {"task": task, "attempts": await manager.list_attempts(task_id)}

    async def get_activity(self, **filters) -> dict:
        return await ActivityLog(self.store.db).query(self.project_id, **filters)

    async def get_blackboard_entry(self, entry_id: int):
        return await self._require_runtime().blackboard.read_detail(
            entry_id, viewer_role="user",
        )

    async def get_deliveries(self) -> dict:
        return await self._require_runtime().get_deliveries()

    def _positions(self) -> PositionManager:
        return PositionManager(self.store.db)

    async def list_team(self) -> dict:
        manager = self._positions()
        return {
            "positions": await manager.list_positions(self.project_id),
            "team_ready": await manager.is_team_ready(self.project_id),
        }

    async def create_position(self, title: str, responsibility: str, actor: str = "user"):
        return await self._positions().create_position(
            self.project_id, title, responsibility, actor=actor,
        )

    async def rename_position(self, position_id: str, title: str) -> bool:
        return await self._positions().rename_position(position_id, title)

    async def is_leader_position(self, position_id: str) -> bool:
        return await self._positions().is_leader_position(position_id)

    async def delete_position(self, position_id: str, actor: str = "user") -> dict:
        result = await self._positions().delete_position(
            self.project_id, position_id, actor=actor,
        )
        if result.get("success"):
            await self._require_runtime().sync_members_from_positions()
        return result

    async def _save_profile(self, agent_profile: Optional[dict]):
        if agent_profile:
            await self.store.save_agent_snapshot(AgentProfile(**agent_profile))

    async def assign_agent(
        self, position_id: str, id_card: Optional[str],
        agent_profile: Optional[dict] = None,
    ) -> dict:
        await self._save_profile(agent_profile)
        result = await self._positions().assign_agent(position_id, id_card)
        if result.get("success"):
            await self._require_runtime().sync_members_from_positions()
        return result

    async def fire_member(self, position_id: str, actor: str = "user") -> dict:
        result = await self._positions().fire_member(
            self.project_id, position_id, actor=actor,
        )
        if result.get("success"):
            await self._require_runtime().sync_members_from_positions()
        return result

    async def replace_member(
        self, position_id: str, id_card: str,
        agent_profile: Optional[dict] = None,
        actor: str = "user",
    ) -> dict:
        await self._save_profile(agent_profile)
        result = await self._positions().replace_member(
            self.project_id, position_id, id_card, actor=actor,
        )
        if result.get("success"):
            await self._require_runtime().sync_members_from_positions()
        return result

    async def confirm_team(self) -> dict:
        assigned = await self._positions().get_assigned_agents(self.project_id)
        return {
            "success": True,
            "team": assigned,
            "team_size": len(assigned),
            "team_ready": bool(assigned),
        }

    async def export_member(self, id_card: str) -> dict:
        position = await self.store.db.fetch_one(
            "SELECT id, is_leader FROM project_positions "
            "WHERE project_id = ? AND assigned_agent_card = ? LIMIT 1",
            (self.project_id, id_card),
        )
        if position is None:
            return {"error": "智能体不存在", "status_code": 404}
        if position["is_leader"]:
            return {"error": "Leader 已在人才库中", "status_code": 400}
        profile = await self.store.get_agent_snapshot(id_card)
        if profile is None:
            return {"error": "智能体不存在", "status_code": 404}
        skills = await self.store.db.fetch_all(
            "SELECT * FROM skills WHERE agent_id = ? AND project_id = ?",
            (id_card, self.project_id),
        )
        memories = await self.store.db.fetch_all(
            "SELECT * FROM memories WHERE agent_id = ? AND project_id = ?",
            (id_card, self.project_id),
        )
        return {
            "profile": profile.model_dump(mode="json"),
            "position_id": position["id"],
            "skills": skills,
            "memories": memories,
        }

    async def record_reflux(
        self, source_id_card: str, created_id_card: str, position_id: str,
    ) -> None:
        await ActivityLog(self.store.db).append(
            self.project_id, "reflux",
            action="用户回流", result="success", actor="user",
            agent_id=source_id_card, position_id=position_id,
            detail={
                "source_id_card": source_id_card,
                "created_id_card": created_id_card,
                "position_id": position_id,
            },
        )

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
            and project.get("leader_status") == "budget_exhausted"
        ):
            await runtime.set_leader_status("working")
            runtime._last_activity_at = datetime.now()
            if runtime.execution_engine is not None:
                await runtime.execution_engine._pump()
            if runtime._pending_triggers:
                try:
                    asyncio.create_task(runtime.request_round(
                        "resume", runtime._pending_prompt,
                    ))
                except RuntimeError:
                    pass
        return {"budget": budget}

    async def stop_terminal(self):
        runtime = self._require_runtime()
        project = await self.store.get_project()
        if runtime.product is not None:
            await runtime.product.action("stop")
        await ActivityLog(self.store.db).append(
            self.project_id, "stopped", action="停止项目", result="success",
            agent_id=project.get("leader_id_card"), detail={},
        )
        await runtime.set_leader_status("stopped")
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
        await runtime.set_leader_status("working")
        await ActivityLog(self.store.db).append(
            self.project_id, "project_reopened", action="重新开启项目", result="success",
        )
        # 与暂停后的“继续”一致：立即返回，Leader 推进轮次在项目内后台执行，
        # 不把宿主的生命周期命令卡在一整轮模型调用上。
        try:
            asyncio.create_task(self.trigger_round(
                "reopen", "项目已被重新开启。请说明当前进展、下一步计划与需要决定的事项。",
            ))
        except RuntimeError:
            await self.trigger_round(
                "reopen", "项目已被重新开启。请说明当前进展、下一步计划与需要决定的事项。",
            )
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
            "leader_status": project["leader_status"],
        }

    @app.get("/internal/project")
    async def project():
        return {"project": await service.store.get_project()}

    @app.get("/internal/agents")
    async def agents():
        return {"agents": service._require_runtime().get_agents_info()}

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

    @app.post("/internal/round")
    async def round_command(command: RoundCommand):
        return await service.trigger_round(command.trigger, command.prompt)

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

    @app.get("/internal/leader")
    async def leader():
        return await service.get_leader_info()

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

    @app.post("/internal/chat/direct")
    async def direct(command: ChatCommand):
        from backend.core.file_transfer import InvalidFilePath

        runtime = service._require_runtime()
        try:
            result = await runtime.leader_chat_direct(
                runtime.leader_id_card, command.content, command.attachments,
                client_message_id=command.client_message_id,
            )
        except (ValueError, InvalidFilePath) as e:
            raise HTTPException(status_code=400, detail=str(e))
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="文件不存在")
        return {"result": result}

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

    @app.get("/internal/team")
    async def team():
        return await service.list_team()

    @app.post("/internal/team/positions")
    async def create_position(command: PositionCommand):
        return await service.create_position(
            command.title, command.responsibility, actor="user",
        )

    @app.put("/internal/team/positions/{position_id}")
    async def rename_position(position_id: str, command: RenamePositionCommand):
        if await service.is_leader_position(position_id):
            return {"success": False, "error": "Leader 岗位不能变更"}
        ok = await service.rename_position(position_id, command.title)
        return {"success": ok, "error": None if ok else "岗位不存在"}

    @app.delete("/internal/team/positions/{position_id}")
    async def delete_position(position_id: str):
        return await service.delete_position(position_id, actor="user")

    @app.post("/internal/team/positions/{position_id}/assign")
    async def assign_position(position_id: str, command: AssignCommand):
        return await service.assign_agent(
            position_id, command.id_card, command.agent_profile,
        )

    @app.post("/internal/team/positions/{position_id}/fire")
    async def fire_position(position_id: str):
        return await service.fire_member(position_id, actor="user")

    @app.post("/internal/team/positions/{position_id}/replace")
    async def replace_position(position_id: str, command: ReplaceCommand):
        return await service.replace_member(
            position_id, command.id_card, command.agent_profile, actor="user",
        )

    @app.post("/internal/team/confirm")
    async def confirm_team():
        return await service.confirm_team()

    @app.get("/internal/reflux/export/{id_card}")
    async def export_member(id_card: str):
        return await service.export_member(id_card)

    @app.post("/internal/reflux/record")
    async def record_reflux(command: RefluxRecord):
        await service.record_reflux(
            command.source_id_card, command.created_id_card, command.position_id,
        )
        return {"success": True}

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
        result = await ActivityLog(service.store.db).query(
            service.project_id, limit=limit, offset=offset,
        )
        return result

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
