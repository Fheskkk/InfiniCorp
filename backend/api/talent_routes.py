"""人才库 API 路由 - 智能体的增删改查、生成、复制"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Optional

from backend.core.talent_pool import get_talent_pool

router = APIRouter(prefix="/api/talent", tags=["talent"])


# ─── 请求模型 ──────────────────────────────────────────────

class GenerateAgentRequest(BaseModel):
    """生成新智能体请求"""
    system_prompt: str
    name: Optional[str] = None
    name_lang: Optional[str] = None          # 'zh' / 'en' / None(随机)
    avatar: Optional[str] = None
    recommended_model: str = ""
    abilities: list[str] = []
    responsibilities: list[str] = []
    card_front: Optional[dict] = None
    card_back: Optional[dict] = None


class UpdateAgentRequest(BaseModel):
    """更新智能体请求"""
    name: Optional[str] = None
    name_lang: Optional[str] = None
    avatar: Optional[str] = None
    system_prompt: Optional[str] = None
    recommended_model: Optional[str] = None
    responsibilities: Optional[list[str]] = None
    card_front: Optional[dict] = None
    card_back: Optional[dict] = None


class CloneAgentRequest(BaseModel):
    """复制智能体请求"""
    project_id: Optional[str] = None         # 指定则连同该项目成长一起固化
    new_name: Optional[str] = None


# ─── 路由 ─────────────────────────────────────────────────

@router.get("")
async def list_agents():
    """默认可招聘列表：未绑定岗位的成员 + 全部 Leader + 创造者"""
    pool = await get_talent_pool()
    agents = await pool.list_available()
    return {"agents": [a.to_summary() for a in agents]}


@router.get("/{id_card}")
async def get_agent(id_card: str):
    """获取单个智能体完整档案（含简历、名片正反面与在职状态）"""
    pool = await get_talent_pool()
    profile = await pool.get(id_card)
    if not profile:
        raise HTTPException(status_code=404, detail="智能体不存在")
    data = profile.model_dump(mode="json")
    data["employment_status"] = await pool.employment_status(id_card)
    return data


@router.post("")
async def generate_agent(req: GenerateAgentRequest):
    """生成一个全新的智能体并入库"""
    from backend.models.agent_profile import CardFront, CardBack
    pool = await get_talent_pool()
    profile = await pool.generate(
        system_prompt=req.system_prompt,
        name=req.name,
        name_lang=req.name_lang,
        avatar=req.avatar,
        recommended_model=req.recommended_model,
        abilities=req.abilities,
        responsibilities=req.responsibilities,
        card_front=CardFront(**req.card_front) if req.card_front else None,
        card_back=CardBack(**req.card_back) if req.card_back else None,
        origin="manual",
    )
    return profile.model_dump(mode="json")


@router.put("/{id_card}")
async def update_agent(id_card: str, req: UpdateAgentRequest):
    """更新智能体字段"""
    pool = await get_talent_pool()
    profile = await pool.update_fields(id_card, **req.model_dump(exclude_none=True))
    if not profile:
        raise HTTPException(status_code=404, detail="智能体不存在")
    return profile.model_dump(mode="json")


@router.post("/{id_card}/clone")
async def clone_agent(id_card: str, req: CloneAgentRequest):
    """复制智能体 → 生成带新身份证号的新智能体（原版不动）"""
    pool = await get_talent_pool()
    project_name, role = await _resolve_clone_scope(id_card, req.project_id)
    new_profile = await pool.clone(
        id_card, project_id=req.project_id, new_name=req.new_name,
        project_name=project_name, role=role,
    )
    if not new_profile:
        raise HTTPException(status_code=404, detail="源智能体不存在")
    return new_profile.model_dump(mode="json")


@router.delete("/{id_card}")
async def delete_agent(id_card: str):
    """删除智能体（同时清理其基线技能/记忆）；创造者不可删除"""
    pool = await get_talent_pool()
    profile = await pool.get(id_card)
    if profile is not None and profile.is_creator:
        raise HTTPException(status_code=400, detail="创造者不能被删除")
    ok = await pool.delete(id_card)
    if not ok:
        raise HTTPException(status_code=404, detail="智能体不存在")
    return {"success": True}


async def _resolve_clone_scope(id_card: str, project_id: Optional[str]) -> tuple[str, str]:
    """clone 带 project_id 时解析真实项目名与本项目岗位；项目不存在 ⇒ 404（与 clone-out 同语义）"""
    if not project_id:
        return "", ""
    from backend.core.position_manager import get_position_manager
    from backend.core.project_manager import get_project_manager

    pm = await get_project_manager()
    project = await pm.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    pos_mgr = await get_position_manager()
    assigned = await pos_mgr.get_assigned_agents(project_id)
    role = next((a["title"] for a in assigned if a["id_card"] == id_card), "")
    return project.get("name", ""), role
