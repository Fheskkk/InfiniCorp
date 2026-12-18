"""岗位安排 API 路由 - 项目岗位框架管理与智能体分配"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Optional

from backend.core.controller import controller
from backend.core.project_manager import get_project_manager

router = APIRouter(prefix="/api/projects/{project_id}/team", tags=["team"])


# ─── 请求模型 ──────────────────────────────────────────────

class AddPositionRequest(BaseModel):
    """添加岗位请求（名称与职责都必填，缺失字段交给业务规则返回 400）"""
    title: str = ""
    responsibility: str = ""


class RenamePositionRequest(BaseModel):
    """重命名岗位请求"""
    title: str


class AssignAgentRequest(BaseModel):
    """分配智能体到岗位请求（id_card 为 None 时清空分配）"""
    id_card: Optional[str] = None


class ReplaceAgentRequest(BaseModel):
    """替换岗位成员请求"""
    id_card: str


# ─── 路由 ─────────────────────────────────────────────────

@router.get("")
async def list_team(project_id: str):
    """列出项目岗位框架（含各岗位分配的智能体名片）"""
    pos_mgr = await controller.get_team_manager(project_id)
    positions = await pos_mgr.list_positions(project_id)
    ready = await pos_mgr.is_team_ready(project_id)
    return {"positions": positions, "team_ready": ready}


@router.get("/positions")
async def list_positions(project_id: str):
    """列出项目全部岗位（内置 Leader 岗位排在最前）"""
    pos_mgr = await controller.get_team_manager(project_id)
    items = await pos_mgr.list_positions(project_id)
    return {"positions": items, "team_ready": await pos_mgr.is_team_ready(project_id)}


@router.post("/positions")
async def add_position(project_id: str, req: AddPositionRequest):
    """添加普通岗位（名称与职责非空且各自唯一）"""
    pos_mgr = await controller.get_team_manager(project_id)
    result = await pos_mgr.create_position(
        project_id, req.title, req.responsibility, actor="user"
    )
    if not result["success"]:
        raise HTTPException(
            status_code=result.get("status_code", 400), detail=result["error"]
        )
    return {"position": result["position"]}


@router.put("/positions/{position_id}")
async def rename_position(project_id: str, position_id: str, req: RenamePositionRequest):
    """重命名岗位"""
    pos_mgr = await controller.get_team_manager(project_id)
    if await pos_mgr.is_leader_position(position_id):
        raise HTTPException(status_code=400, detail="Leader 岗位不能变更")
    ok = await pos_mgr.rename_position(position_id, req.title)
    if not ok:
        raise HTTPException(status_code=404, detail="岗位不存在")
    return {"success": True}


@router.delete("/positions/{position_id}")
async def remove_position(project_id: str, position_id: str):
    """删除岗位（仍有成员时先自动解雇，再删除；）"""
    pos_mgr = await controller.get_team_manager(project_id)
    result = await pos_mgr.delete_position(project_id, position_id, actor="user")
    if not result["success"]:
        raise HTTPException(
            status_code=result.get("status_code", 400), detail=result["error"]
        )
    await controller.sync_runtime_members(project_id)
    return {"success": True}


@router.post("/positions/{position_id}/assign")
async def assign_agent(project_id: str, position_id: str, req: AssignAgentRequest):
    """把智能体绑定到岗位（id_card 为 None 时清空该岗位）"""
    pos_mgr = await controller.get_team_manager(project_id)
    result = await pos_mgr.assign_agent(position_id, req.id_card)
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])

    # 已启动项目：绑定立即反映到运行时的成员列表
    await controller.sync_runtime_members(project_id)

    return {"success": True}


@router.post("/positions/{position_id}/fire")
async def fire_member(project_id: str, position_id: str):
    """解雇岗位成员（只解除绑定，保留项目内成长）"""
    pos_mgr = await controller.get_team_manager(project_id)
    result = await pos_mgr.fire_member(project_id, position_id, actor="user")
    if not result["success"]:
        raise HTTPException(
            status_code=result.get("status_code", 400), detail=result["error"]
        )
    await controller.sync_runtime_members(project_id)
    return {"success": True}


@router.post("/positions/{position_id}/replace")
async def replace_member(
    project_id: str, position_id: str, req: ReplaceAgentRequest
):
    """替换岗位成员（一次动作解除旧成员并绑定新成员）"""
    pos_mgr = await controller.get_team_manager(project_id)
    result = await pos_mgr.replace_member(
        project_id, position_id, req.id_card, actor="user"
    )
    if not result["success"]:
        raise HTTPException(
            status_code=result.get("status_code", 400), detail=result["error"]
        )
    await controller.sync_runtime_members(project_id)
    return {"success": True}


@router.post("/confirm")
async def confirm_team(project_id: str):
    """
    确认人员。

    要求：至少一个岗位分配了智能体。确认后项目具备启动条件
    （真正建沙箱、复制智能体进沙箱在阶段三的"启动项目"完成）。
    """
    pm = await get_project_manager()
    project = await pm.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    pos_mgr = await controller.get_team_manager(project_id)
    if not await pos_mgr.is_team_ready(project_id):
        raise HTTPException(status_code=400, detail="人员未就绪：请至少为一个岗位分配智能体")

    assigned = await pos_mgr.get_assigned_agents(project_id)
    return {"success": True, "team": assigned, "team_size": len(assigned)}


class CloneOutRequest(BaseModel):
    """复制出沙箱请求"""
    id_card: str                       # 要复制的项目内智能体身份证号
    new_name: Optional[str] = None


@router.post("/clone-out")
async def clone_out(project_id: str, req: CloneOutRequest):
    """
    复制出沙箱：把项目内某智能体的当前状态（基线 + 本项目成长）快照为
    一个带新身份证号的新智能体加入人才库。原版冻结不动。

    新智能体简历自动追加本项目经历（含项目内习得的技能）。
    """
    from backend.core.talent_pool import get_talent_pool

    pm = await get_project_manager()
    project = await pm.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    # 解析该智能体在本项目担任的岗位
    pos_mgr = await controller.get_team_manager(project_id)
    assigned = await pos_mgr.get_assigned_agents(project_id)
    role = next((a["title"] for a in assigned if a["id_card"] == req.id_card), "")

    pool = await get_talent_pool()
    new_profile = await pool.clone(
        req.id_card,
        project_id=project_id,
        new_name=req.new_name,
        project_name=project.get("name", ""),
        role=role,
    )
    if not new_profile:
        raise HTTPException(status_code=404, detail="源智能体不存在")
    return {"success": True, "agent": new_profile.model_dump(mode="json")}
