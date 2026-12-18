"""宿主对项目容器开放的最小受控接口。

只做两件事：查询全局人才库、代为提交创造者创建请求。调用方必须携带项目宿主桥
令牌（与模型网关令牌分开派生），令牌对不上返回 401。项目容器不能借此读写
其他项目数据，也不能直接操作全局数据库。
"""

import hmac

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from typing import Optional

from backend.core.model_gateway import host_bridge_token, load_token_secret
from backend.db.database import get_db

router = APIRouter()


class CreatorRequest(BaseModel):
    responsibility: str = ""
    capabilities: list[str] = []
    name: Optional[str] = None


def _bearer_token(request: Request) -> str:
    authorization = request.headers.get("authorization", "")
    if not authorization.startswith("Bearer "):
        return ""
    return authorization[len("Bearer "):].strip()


async def _project_from_token(request: Request) -> str:
    """用项目令牌反查 project_id；令牌无效时返回 401。"""
    token = _bearer_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="项目令牌无效")
    database = await get_db()
    secret = load_token_secret()
    rows = await database.fetch_all("SELECT id FROM projects")
    for row in rows:
        if hmac.compare_digest(host_bridge_token(row["id"], secret), token):
            return row["id"]
    raise HTTPException(status_code=401, detail="项目令牌无效")


@router.get("/internal/host/talent")
async def list_talent(request: Request, keyword: str = ""):
    """返回全局人才库中可招聘的候选人（排除创造者），与 Leader 的 talent_list 一致。"""
    await _project_from_token(request)
    from backend.core.talent_pool import TalentPool

    pool = TalentPool(await get_db())
    profiles = await pool.list_available()
    keyword = (keyword or "").strip().lower()
    agents = []
    for profile in profiles:
        if profile.is_creator:
            continue
        summary = profile.to_summary()
        haystack = " ".join(str(x) for x in (
            summary.get("name"), summary.get("title"),
            summary.get("summary"), " ".join(summary.get("tags") or []),
        )).lower()
        if keyword and keyword not in haystack:
            continue
        agents.append(summary)
    return {"agents": agents}


@router.get("/internal/host/talent/{id_card}")
async def get_talent(request: Request, id_card: str):
    """返回单个候选人的完整档案，供项目招聘时写入项目档案快照。"""
    await _project_from_token(request)
    from backend.core.talent_pool import TalentPool

    pool = TalentPool(await get_db())
    profile = await pool.get(id_card)
    if profile is None or profile.is_creator:
        raise HTTPException(status_code=404, detail="智能体不存在")
    return {"profile": profile.model_dump(mode="json")}


@router.post("/internal/host/creator-request")
async def creator_request(request: Request, command: CreatorRequest):
    """代为提交创造者创建请求；创建结果只进入全局人才库，由项目自行招聘。"""
    project_id = await _project_from_token(request)
    from backend.core.creator import get_creator_service

    service = await get_creator_service()
    result = await service.create_agent(
        project_id,
        command.responsibility or "",
        command.capabilities or [],
        name=command.name,
        actor="leader",
    )
    if not result.get("success"):
        raise HTTPException(
            status_code=result.get("status_code", 400),
            detail=result.get("error", "创造者创建失败"),
        )
    return result
