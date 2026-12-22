"""API 路由"""

import asyncio
import json
import uuid
from datetime import datetime
from urllib.parse import quote

from fastapi import (
    APIRouter, WebSocket, WebSocketDisconnect, HTTPException, Query, Request,
)
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from typing import Optional
from backend.core.controller import controller
from backend.core.project_manager import get_project_manager
from backend.core.sandbox_runtime import SandboxRuntime
from backend.db.database import get_project_sandbox_dir
from backend.models.schemas import UserInput

router = APIRouter()


# ─── 项目管理请求模型 ──────────────────────────────────────

class CreateProjectRequest(BaseModel):
    """创建项目请求"""
    name: str = Field(min_length=1, max_length=120, pattern=r"\S")
    description: str = Field(default="", max_length=2000)
    template: str = Field(default="custom", max_length=64)


class UpdateProjectRequest(BaseModel):
    """更新项目请求"""
    name: Optional[str] = Field(default=None, min_length=1, max_length=120, pattern=r"\S")
    description: Optional[str] = Field(default=None, max_length=2000)


class SandboxExecRequest(BaseModel):
    """沙箱命令执行请求"""
    command: str
    timeout: int = 30


class ProjectResourceRow(BaseModel):
    """项目资源表单的一行：键、值、备注。"""
    key: str = ""
    value: str = ""
    note: str = ""


class ProjectResourcesRequest(BaseModel):
    """整表保存项目资源。"""
    resources: list[ProjectResourceRow] = Field(default_factory=list)


# ─── REST API ─────────────────────────────────────────────

@router.get("/api/health")
async def health():
    """健康检查"""
    return {"status": "ok", "active_runtimes": len(controller.runtimes)}


@router.get("/api/projects/{project_id}/resources")
async def get_project_resources(project_id: str):
    """读取项目资源表单（键、值、备注）。"""
    result = await controller.get_project_resources(project_id)
    if isinstance(result, dict) and result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400), detail=result["error"]
        )
    return result


@router.put("/api/projects/{project_id}/resources")
async def save_project_resources(project_id: str, request: ProjectResourcesRequest):
    """整表保存项目资源；保存后作为环境变量注入容器内命令和产品进程。"""
    result = await controller.save_project_resources(
        project_id, [item.model_dump() for item in request.resources]
    )
    if isinstance(result, dict) and result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400), detail=result["error"]
        )
    return result


@router.get("/api/projects/{project_id}/product")
async def get_project_product(project_id: str):
    """返回项目产品的固定地址、运行状态与部署版本。"""
    from backend.core.product_service import ProductUnavailable

    try:
        return await controller.get_product(project_id)
    except ProductUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/products/{project_id}")
async def redirect_project_product(project_id: str):
    return RedirectResponse(url=f"/products/{project_id}/", status_code=308)


@router.get("/products/{project_id}/{path:path}")
@router.post("/products/{project_id}/{path:path}")
@router.put("/products/{project_id}/{path:path}")
@router.patch("/products/{project_id}/{path:path}")
@router.delete("/products/{project_id}/{path:path}")
@router.options("/products/{project_id}/{path:path}")
@router.head("/products/{project_id}/{path:path}")
async def proxy_project_product(project_id: str, path: str, request: Request):
    """固定产品入口，只代理产品服务，不回落到 InfiniCorp 前端。"""
    from backend.core.product_service import ProductUnavailable

    try:
        status, headers, stream = await controller.proxy_product(
            project_id,
            path,
            request.method,
            dict(request.headers),
            await request.body(),
            request.url.query,
        )
    except ProductUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    headers.pop("content-length", None)
    headers.pop("transfer-encoding", None)
    headers.pop("connection", None)
    return StreamingResponse(stream, status_code=status, headers=headers)


@router.get("/api/projects/{project_id}/state")
async def get_project_state(project_id: str):
    """获取项目运行时状态（智能体/黑板/聊天历史），用于前端进入项目时初始化"""
    return await controller.get_project_state(project_id)


@router.get("/api/projects/{project_id}/agents")
async def get_project_agents(project_id: str):
    """获取项目内的团队智能体（含岗位、状态、权限）"""
    state = await controller.get_project_state(project_id)
    return {"agents": state["agents"]}


@router.get("/api/projects/{project_id}/blackboard")
async def get_project_blackboard(project_id: str):
    """获取项目黑板完整视图（按 6 个 block 分组的条目流，含历史版本）"""
    state = await controller.get_project_state(project_id)
    return {"blackboard": state["blackboard"]}


@router.get("/api/projects/{project_id}/deliveries")
async def get_project_deliveries(project_id: str):
    """用户交付视图：只返回 delivery 可见范围的当前与历史条目。"""
    return await controller.get_deliveries(project_id)


@router.get("/api/projects/{project_id}/blackboard/entry/{entry_id}")
async def get_blackboard_entry_detail(project_id: str, entry_id: int):
    """读取黑板单条条目的全文（summary/detail 分层，detail 按需懒加载）"""
    if await controller.is_container_project(project_id):
        entry = await controller.get_blackboard_entry(project_id, entry_id)
    else:
        rt = await controller.ensure_runtime(project_id)
        if not rt:
            raise HTTPException(status_code=404, detail="项目未启动或不存在")
        entry = await rt.blackboard.read_detail(entry_id, viewer_role="user")
    if not entry:
        raise HTTPException(status_code=404, detail="条目不存在")
    return {"entry": entry}


@router.get("/api/projects/{project_id}/activity")
async def get_project_activity(
    project_id: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    type: Optional[str] = None,
    position_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    task_id: Optional[str] = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    """活动日志按条件查询：只读、只追加。"""
    result = await controller.get_activity(
        project_id,
        start=start,
        end=end,
        type=type,
        position_id=position_id,
        agent_id=agent_id,
        task_id=task_id,
        limit=limit,
        offset=offset,
    )
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 404), detail=result["error"]
        )
    return result


@router.get("/api/projects/{project_id}/chat/history")
async def get_project_chat_history(project_id: str, limit: int = 100):
    """获取项目聊天历史"""
    return {"messages": await controller.get_chat_history(project_id, limit)}


@router.post("/api/projects/{project_id}/chat")
async def project_group_chat(project_id: str, user_input: UserInput):
    """项目对话：用户消息只由 Leader 接收与回复"""
    if not user_input.content.strip() and not user_input.attachments:
        raise HTTPException(status_code=400, detail="消息内容不能为空")
    from backend.core.file_transfer import InvalidFilePath

    try:
        if user_input.client_message_id:
            result = await controller.group_chat(
                project_id, user_input.content, user_input.attachments,
                client_message_id=user_input.client_message_id,
            )
        else:
            result = await controller.group_chat(
                project_id, user_input.content, user_input.attachments,
            )
    except (ValueError, InvalidFilePath) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="文件不存在")
    if result.get("status_code"):
        raise HTTPException(status_code=result["status_code"], detail=result["error"])
    return result


@router.post("/api/projects/{project_id}/files")
async def upload_project_file(project_id: str, request: Request):
    """对话文件上传：原始字节流 + X-Filename 头；单文件上限 100MB。"""
    from backend.core.file_transfer import (
        FileTooLarge,
        InvalidFilePath,
        MAX_FILE_BYTES,
    )

    length = request.headers.get("content-length")
    if length:
        try:
            if int(length) > MAX_FILE_BYTES:
                raise HTTPException(
                    status_code=413, detail="单个文件不能超过 100MB"
                )
        except ValueError:
            pass
    filename = request.headers.get("x-filename", "")
    try:
        return await controller.upload_file(
            project_id, filename, request.stream(),
        )
    except FileTooLarge as e:
        raise HTTPException(status_code=413, detail=str(e))
    except InvalidFilePath as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="项目未启动或不存在")


@router.get("/api/projects/{project_id}/files")
async def download_project_file(project_id: str, path: str):
    """下载项目工作区文件；容器项目经项目服务转发。"""
    from backend.core.file_transfer import InvalidFilePath

    try:
        iterator, filename, media_type = await controller.open_download(
            project_id, path,
        )
    except InvalidFilePath as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="文件不存在")
    ascii_name = filename.encode("ascii", "ignore").decode() or "file"
    disposition = (
        f"attachment; filename=\"{ascii_name}\"; "
        f"filename*=UTF-8''{quote(filename)}"
    )
    return StreamingResponse(
        iterator,
        media_type=media_type,
        headers={"Content-Disposition": disposition},
    )


@router.post("/api/projects/{project_id}/agents/{id_card}/reflux")
async def reflux_member(project_id: str, id_card: str):
    """用户主动回流：把成员当时的提示词、技能与记忆复制成新智能体。"""
    result = await controller.reflux_member(project_id, id_card)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 404), detail=result["error"]
        )
    return result


@router.post("/api/projects/{project_id}/agents/{id_card}/chat")
async def project_chat_direct(project_id: str, id_card: str, user_input: UserInput):
    """与项目内指定智能体单聊；只有 Leader 可以对话"""
    if not user_input.content.strip() and not user_input.attachments:
        raise HTTPException(status_code=400, detail="消息内容不能为空")
    from backend.core.file_transfer import InvalidFilePath

    try:
        if user_input.client_message_id:
            result = await controller.chat_direct(
                project_id, id_card, user_input.content, user_input.attachments,
                client_message_id=user_input.client_message_id,
            )
        else:
            result = await controller.chat_direct(
                project_id, id_card, user_input.content, user_input.attachments,
            )
    except (ValueError, InvalidFilePath) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="文件不存在")
    if result.get("status_code"):
        raise HTTPException(status_code=result["status_code"], detail=result["error"])
    return result


@router.post("/api/projects/{project_id}/executions/{execution_id}/retry")
async def retry_project_execution(project_id: str, execution_id: str):
    """重试一条失败或已取消的用户消息执行。"""
    result = await controller.retry_execution(project_id, execution_id)
    if isinstance(result, dict) and result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400), detail=result["error"]
        )
    return result


# ─── WebSocket ────────────────────────────────────────────

class ConnectionManager:
    """WebSocket 连接管理器（按项目分组）"""

    def __init__(self):
        self.connections: dict[str, list[WebSocket]] = {}  # project_id -> 该项目的连接列表

    async def connect(self, websocket: WebSocket, project_id: str):
        await websocket.accept()
        self.register(websocket, project_id)

    def register(self, websocket: WebSocket, project_id: str):
        self.connections.setdefault(project_id, []).append(websocket)

    def disconnect(self, websocket: WebSocket, project_id: str):
        conns = self.connections.get(project_id, [])
        if websocket in conns:
            conns.remove(websocket)
        if not conns:
            self.connections.pop(project_id, None)

    async def broadcast_to_project(self, project_id: str, message: dict):
        """只广播给订阅该项目的客户端（快照迭代，发送失败当场摘掉）"""
        disconnected = []
        for connection in list(self.connections.get(project_id, [])):
            try:
                await connection.send_json(message)
            except Exception:
                disconnected.append(connection)
        for conn in disconnected:
            self.disconnect(conn, project_id)


ws_manager = ConnectionManager()

# 向 controller 注册带 project_id 的广播回调
controller.set_ws_broadcast(ws_manager.broadcast_to_project)


async def _send_ws_error(
    websocket: WebSocket, exc: Exception,
    client_message_id: Optional[str] = None,
):
    """通过聊天消息把发送失败原因告诉用户，不直接断开连接。"""
    meta = None
    if client_message_id:
        meta = {"kind": "send_failed", "client_message_id": client_message_id}
    await websocket.send_json({
        "type": "chat",
        "data": {
            "id": uuid.uuid4().hex[:8],
            "role": "system",
            "content": f"⚠️ 消息发送失败：{exc}",
            "agent_id": None, "agent_name": None, "avatar": None,
            "chat_type": "group", "meta": meta, "attachments": [],
            "timestamp": datetime.now().isoformat(),
        },
    })


@router.websocket("/ws/{project_id}")
async def websocket_endpoint(websocket: WebSocket, project_id: str):
    """项目级 WebSocket 端点 - 实时推送该项目的状态更新。

    上行聊天消息放到独立任务里处理：一轮 Leader 执行可能持续数分钟，
    接收循环不等它结束，后续消息照常读取、送达和排队。
    """
    from backend.core.file_transfer import InvalidFilePath

    await websocket.accept()
    # 确保广播回调已注册（幂等）
    controller.set_ws_broadcast(ws_manager.broadcast_to_project)

    # 先取初始状态并发 init，再登记广播订阅，保证首帧一定是 init 且不会收到
    # 初始化期间伴随的状态广播（例如重建运行时触发的 leader_status）。
    state = await controller.get_project_state(project_id)
    live = await controller.get_project_live_state(project_id)
    await websocket.send_json({
        "type": "init",
        "data": {
            "project_id": project_id,
            "started": state["started"],
            "mode": state["mode"],
            "agents": state["agents"],
            "blackboard": state["blackboard"],
            "chat_history": state["chat_history"],
            "leader_state": live["leader_state"],
            "executions": live["executions"],
        },
    })
    ws_manager.register(websocket, project_id)

    pending: list[asyncio.Task] = []

    async def _report_send_error(
        exc: Exception, client_message_id: Optional[str] = None,
    ) -> None:
        try:
            await _send_ws_error(
                websocket, exc, client_message_id=client_message_id,
            )
        except Exception:
            # 连接已经断开时无需再通知
            pass

    async def _run_chat(
        content: str, attachments: list,
        client_message_id: Optional[str] = None,
    ) -> None:
        try:
            if client_message_id:
                if attachments:
                    await controller.group_chat(
                        project_id, content, attachments,
                        client_message_id=client_message_id,
                    )
                else:
                    await controller.group_chat(
                        project_id, content,
                        client_message_id=client_message_id,
                    )
            elif attachments:
                await controller.group_chat(project_id, content, attachments)
            else:
                await controller.group_chat(project_id, content)
        except (ValueError, InvalidFilePath, FileNotFoundError) as exc:
            await _report_send_error(exc, client_message_id)
        except Exception as exc:
            print(f"[WS] 群聊发送失败: {exc}")
            await _report_send_error(exc, client_message_id)

    async def _run_direct(
        id_card: str, content: str, attachments: list,
        client_message_id: Optional[str] = None,
    ) -> None:
        try:
            if client_message_id:
                if attachments:
                    await controller.chat_direct(
                        project_id, id_card, content, attachments,
                        client_message_id=client_message_id,
                    )
                else:
                    await controller.chat_direct(
                        project_id, id_card, content,
                        client_message_id=client_message_id,
                    )
            elif attachments:
                await controller.chat_direct(
                    project_id, id_card, content, attachments,
                )
            else:
                await controller.chat_direct(project_id, id_card, content)
        except (ValueError, InvalidFilePath, FileNotFoundError) as exc:
            await _report_send_error(exc, client_message_id)
        except Exception as exc:
            print(f"[WS] 单聊发送失败: {exc}")
            await _report_send_error(exc, client_message_id)

    try:
        while True:
            data = await websocket.receive_text()
            try:
                msg = json.loads(data)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("type") == "chat":
                content = msg.get("content") or ""
                attachments = msg.get("attachments") or []
                client_message_id = msg.get("client_message_id")
                if content or attachments:
                    pending = [task for task in pending if not task.done()]
                    pending.append(asyncio.create_task(
                        _run_chat(content, attachments, client_message_id)
                    ))
            elif msg.get("type") == "direct_chat":
                id_card = msg.get("agent_id") or msg.get("id_card")
                content = msg.get("content") or ""
                attachments = msg.get("attachments") or []
                client_message_id = msg.get("client_message_id")
                if id_card and (content or attachments):
                    pending = [task for task in pending if not task.done()]
                    pending.append(asyncio.create_task(
                        _run_direct(id_card, content, attachments, client_message_id)
                    ))
    except WebSocketDisconnect:
        pass
    finally:
        try:
            # 等已在处理的发送收尾（它们可能还要往这个连接发失败提示）
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            ws_manager.disconnect(websocket, project_id)


# ─── 项目管理 API ──────────────────────────────────────────

@router.post("/api/projects")
async def create_project(request: CreateProjectRequest):
    """创建项目：自动生成 Leader、按公司模板初始化岗位并启动，返回项目与 Leader"""
    try:
        return await controller.create_project(
            request.name, request.description, template=request.template,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        print(f"[API] 创建项目失败: {e}")
        from backend.core.env_flags import DockerUnavailable

        if isinstance(e, DockerUnavailable):
            raise HTTPException(
                status_code=503,
                detail="项目容器不可用，未创建项目",
            )
        raise HTTPException(status_code=500, detail="创建项目失败")


@router.get("/api/projects")
async def list_projects(status: str = "working"):
    """获取项目列表（默认只返回 status=active 的项目）"""
    pm = await get_project_manager()
    projects = await pm.list_projects(status)
    return {"projects": projects}


@router.get("/api/projects/{project_id}")
async def get_project(project_id: str):
    """获取项目详情"""
    pm = await get_project_manager()
    project = await pm.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"project": project}


@router.put("/api/projects/{project_id}")
async def update_project(project_id: str, request: UpdateProjectRequest):
    """更新项目信息"""
    pm = await get_project_manager()
    project = await pm.update_project(project_id, request.name, request.description)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"project": project}


@router.delete("/api/projects/{project_id}")
async def delete_project(project_id: str):
    """删除项目（先停运行时，再删数据与目录）"""
    result = await controller.delete_project(project_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 404), detail=result["error"]
        )
    return {"success": True}


@router.post("/api/projects/{project_id}/switch")
async def switch_project(project_id: str):
    """切换当前项目"""
    pm = await get_project_manager()
    project = await pm.switch_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"project": project}


@router.post("/api/projects/{project_id}/archive")
async def archive_project(project_id: str):
    """归档项目"""
    pm = await get_project_manager()
    project = await pm.archive_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"project": project}


@router.post("/api/projects/{project_id}/restore")
async def restore_project(project_id: str):
    """恢复已归档的项目"""
    pm = await get_project_manager()
    project = await pm.restore_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"project": project}


# ─── 沙箱操作 API ──────────────────────────────────────────

@router.post("/api/projects/{project_id}/start")
async def start_project(project_id: str):
    """
    启动项目：确认团队就绪 → 建沙箱 → 复制选定智能体进沙箱 → 项目转 active。

    这是组队完成后真正开工的入口。Docker 不可用时自动回退本地文件模式。
    """
    result = await controller.start_project(project_id)
    if result.get("error"):
        raise HTTPException(status_code=result.get("status_code", 400), detail=result["error"])
    return result


@router.post("/api/projects/{project_id}/sandbox/stop")
async def stop_sandbox(project_id: str):
    """停止项目运行时（停沙箱容器，保留数据）"""
    pm = await get_project_manager()
    project = await pm.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return await controller.stop_project(project_id)


@router.get("/api/projects/{project_id}/sandbox/status")
async def get_sandbox_status(project_id: str):
    """获取沙箱状态"""
    pm = await get_project_manager()
    project = await pm.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    sandbox_dir = get_project_sandbox_dir(project_id)
    sandbox = SandboxRuntime(project_id, sandbox_dir)

    return {"status": sandbox.status.value, "info": sandbox.get_info()}


@router.post("/api/projects/{project_id}/sandbox/exec")
async def exec_in_sandbox(project_id: str, request: SandboxExecRequest):
    """在沙箱内执行命令"""
    pm = await get_project_manager()
    project = await pm.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    sandbox_dir = get_project_sandbox_dir(project_id)
    sandbox = SandboxRuntime(project_id, sandbox_dir)

    # 确保沙箱运行
    if sandbox.status != "running":
        success = await sandbox.start()
        if not success:
            raise HTTPException(status_code=500, detail="沙箱启动失败")

    result = await sandbox.exec_command(request.command, request.timeout)

    # 记录工具调用
    await pm.save_tool_call(
        project_id=project_id,
        agent_id="user",
        tool_name="shell_exec",
        input_data={"command": request.command, "timeout": request.timeout},
        output=result.get("stdout", "") + result.get("stderr", ""),
        success=result.get("success", False),
        duration_ms=0,  # TODO: 计算实际耗时
    )

    return result


@router.post("/api/projects/{project_id}/sandbox/destroy")
async def destroy_sandbox(project_id: str):
    """销毁沙箱容器"""
    pm = await get_project_manager()
    project = await pm.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    sandbox_dir = get_project_sandbox_dir(project_id)
    sandbox = SandboxRuntime(project_id, sandbox_dir)

    success = await sandbox.destroy()
    if not success:
        raise HTTPException(status_code=500, detail="沙箱销毁失败")

    return {"success": True}


# ─── 项目数据 API ──────────────────────────────────────────

@router.get("/api/projects/{project_id}/conversations")
async def get_project_conversations(project_id: str, limit: int = 100):
    """获取项目对话历史"""
    pm = await get_project_manager()
    project = await pm.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    conversations = await pm.get_conversations(project_id, limit)
    return {"conversations": conversations}


@router.get("/api/projects/{project_id}/tool-calls")
async def get_project_tool_calls(project_id: str, limit: int = 100):
    """获取项目工具调用记录"""
    pm = await get_project_manager()
    project = await pm.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    tool_calls = await pm.get_tool_calls(project_id, limit)
    return {"tool_calls": tool_calls}


@router.get("/api/agents/{agent_id}/skills")
async def get_agent_skills(agent_id: str, category: Optional[str] = None, project_id: Optional[str] = None):
    """获取智能体的技能列表"""
    from backend.core.knowledge_store import get_knowledge_store

    store = await get_knowledge_store()
    skills = await store.get_skills_for_agent(agent_id, category, project_id=project_id)

    return {
        "agent_id": agent_id,
        "skills": [s.to_dict() for s in skills],
    }


@router.get("/api/agents/{agent_id}/memories")
async def get_agent_memories(agent_id: str, category: Optional[str] = None, project_id: Optional[str] = None):
    """获取智能体的记忆列表"""
    from backend.core.knowledge_store import get_knowledge_store

    store = await get_knowledge_store()
    memories = await store.get_memories_for_agent(agent_id, category, project_id=project_id)

    return {
        "agent_id": agent_id,
        "memories": [m.to_dict() for m in memories],
    }
