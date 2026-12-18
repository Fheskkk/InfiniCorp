"""Leader 路由 - 项目 Leader 状态、任务、预算与生命周期操作"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from backend.core.controller import controller

router = APIRouter(prefix="/api/projects/{project_id}/leader", tags=["leader"])


class BudgetRaiseRequest(BaseModel):
    """提高当日调用上限的请求体"""

    daily_limit: int = Field(ge=1)


@router.get("")
async def get_leader(project_id: str):
    """读取项目 Leader 身份、运行状态与当日预算"""
    result = await controller.get_leader_info(project_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 404),
            detail=result["error"],
        )
    return result


@router.get("/tasks")
async def list_tasks(project_id: str):
    """读取项目任务清单（用户只读）"""
    result = await controller.list_tasks(project_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 404),
            detail=result["error"],
        )
    return result


@router.get("/tasks/{task_id}")
async def get_task_detail(project_id: str, task_id: str):
    """读取单个任务与它的全部执行尝试"""
    result = await controller.get_task_detail(project_id, task_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 404),
            detail=result["error"],
        )
    return result


@router.put("/budget")
async def raise_budget(project_id: str, request: BudgetRaiseRequest):
    """用户手动提高当日模型调用上限"""
    result = await controller.raise_daily_limit(project_id, request.daily_limit)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=result["error"],
        )
    return result


@router.post("/pause")
async def pause_project(project_id: str):
    """暂停项目（只允许进行中的项目）"""
    result = await controller.pause_project(project_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=result["error"],
        )
    return result


@router.post("/resume")
async def resume_project(project_id: str):
    """继续已暂停的项目，并排入一轮推进"""
    result = await controller.resume_project(project_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=result["error"],
        )
    return result


@router.post("/stop")
async def stop_project_terminal(project_id: str):
    """停止项目（终态：归档并移除运行时）"""
    result = await controller.stop_project_terminal(project_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=result["error"],
        )
    return result


@router.post("/reopen")
async def reopen_project(project_id: str):
    """重新开启已归档项目；已完成项目请直接与 Leader 对话"""
    result = await controller.reopen_project(project_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=result["error"],
        )
    return result