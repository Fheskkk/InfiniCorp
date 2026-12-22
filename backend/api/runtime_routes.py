"""公司运行时路由：运行状态、任务、预算与生命周期操作。"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from backend.core.controller import controller

router = APIRouter(prefix="/api/projects/{project_id}", tags=["runtime"])


class BudgetRaiseRequest(BaseModel):
    daily_limit: int = Field(ge=1)


@router.get("/runtime")
async def get_runtime(project_id: str):
    """读取公司运行状态与当日模型调用预算。"""
    result = await controller.get_runtime_info(project_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 404),
            detail=result["error"],
        )
    return result


@router.get("/tasks")
async def list_tasks(project_id: str):
    """读取公司黑板上的任务列表（用户只读）。"""
    result = await controller.list_tasks(project_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 404),
            detail=result["error"],
        )
    return result


@router.get("/tasks/{task_id}")
async def get_task_detail(project_id: str, task_id: str):
    """读取单个任务与它的全部执行尝试。"""
    result = await controller.get_task_detail(project_id, task_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 404),
            detail=result["error"],
        )
    return result


@router.put("/runtime/budget")
async def raise_budget(project_id: str, request: BudgetRaiseRequest):
    """用户手动提高当日模型调用上限。"""
    result = await controller.raise_daily_limit(project_id, request.daily_limit)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=result["error"],
        )
    return result


@router.post("/runtime/pause")
async def pause_project(project_id: str):
    result = await controller.pause_project(project_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=result["error"],
        )
    return result


@router.post("/runtime/resume")
async def resume_project(project_id: str):
    result = await controller.resume_project(project_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=result["error"],
        )
    return result


@router.post("/runtime/stop")
async def stop_project_terminal(project_id: str):
    result = await controller.stop_project_terminal(project_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=result["error"],
        )
    return result


@router.post("/runtime/reopen")
async def reopen_project(project_id: str):
    result = await controller.reopen_project(project_id)
    if result.get("error"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=result["error"],
        )
    return result