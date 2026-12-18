"""全局创造者智能体

创造者全局唯一、由服务启动时播种；只接受项目 Leader 的创建请求，
按职责与能力生成一名新的数字员工并放进全局人才库，带 `is_creator_generated=true`。
创建调用计入发起项目的当日预算；创建失败不留下半成品。

设计边界：
- 创造者不直接与用户对话，也不能被招聘为普通成员（规则分别落在 Controller 与 PositionManager）。
- 本模块只负责「播种 + 创建请求」；人才库 CRUD 仍归 TalentPool。
"""

import json
from typing import Optional

from ..db.database import Database, get_db
from ..llm.client import LLMClient
from ..models.agent_profile import AgentProfile, CardBack, CardFront
from .activity_log import ActivityLog
from .leader_budget import (
    BudgetExhaustedError,
    BudgetedLLMClient,
    LeaderBudget,
)
from .talent_pool import TalentPool

CREATOR_SYSTEM_PROMPT = """你为项目 Leader 创建新的数字员工。
你只输出一个 JSON 对象，不要输出解释或代码块标记。字段：
- name: 姓名（2~4 个字或英文名）
- system_prompt: 该员工的系统提示词，说明专业领域与工作方式
- title: 名片头衔（一句话）
- summary: 名片简介（一句话）
- tags: 职责 / 能力标签数组
- abilities: 能力清单数组
- notes: 给用户看的使用建议（可空）
"""


class CreatorService:
    """创造者的创建请求处理（每个请求都归属到发起项目）。"""

    def __init__(self, db: Database, pool: TalentPool):
        self.db = db
        self.pool = pool
        self.activity = ActivityLog(db)

    @staticmethod
    def _fail(message: str, reason: str, status_code: int = 400) -> dict:
        return {
            "success": False,
            "error": message,
            "status_code": status_code,
            "reason": reason,
        }

    @staticmethod
    def _extract_json(raw: str) -> Optional[dict]:
        text = (raw or "").strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:]
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start:end + 1])
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def _log(
        self,
        project_id: str,
        result: str,
        detail: dict,
        actor: str = "leader",
    ) -> None:
        await self.activity.append(
            project_id,
            "creator_request",
            action="向创造者提交创建请求",
            result=result,
            actor=actor,
            agent_id=None,
            detail=detail,
        )

    async def create_agent(
        self,
        project_id: str,
        responsibility: str,
        capabilities: list[str],
        name: Optional[str] = None,
        actor: str = "leader",
    ) -> dict:
        """处理一次创建请求；成功返回新智能体，失败不留下任何记录。"""
        responsibility = (responsibility or "").strip()
        capabilities = [str(item).strip() for item in (capabilities or []) if str(item).strip()]
        base_detail = {
            "responsibility": responsibility,
            "capabilities": capabilities,
            "initiating_project_id": project_id,
        }

        if not responsibility or not capabilities:
            await self._log(
                project_id, "rejected",
                {**base_detail, "reason": "missing_requirements"},
                actor=actor,
            )
            return self._fail("创建请求必须包含职责与至少一项能力", "missing_requirements")

        # 可招聘列表中已有相同职责的普通智能体 / 项目 Leader ⇒ 拒绝创建
        existing = await self.pool.find_by_responsibility(responsibility)
        if existing is not None:
            await self._log(
                project_id, "rejected",
                {
                    **base_detail,
                    "reason": "duplicate_responsibility",
                    "existing_id_card": existing.id_card,
                },
                actor=actor,
            )
            return self._fail(
                f"人才库已有相同职责的智能体，请直接招聘：{existing.id_card}",
                "duplicate_responsibility",
            )

        # 请求开始前预算已到顶 ⇒ 不开始创建
        budget = LeaderBudget(self.db, project_id)
        if await budget.is_at_limit():
            await self._log(
                project_id, "rejected",
                {**base_detail, "reason": "budget_exhausted"},
                actor=actor,
            )
            return self._fail("今日预算已到上限，无法创建", "budget_exhausted")

        request_text = (
            "项目 Leader 提交了创建请求：\n"
            f"职责：{responsibility}\n"
            f"能力：{', '.join(capabilities)}\n"
            + (f"姓名建议：{name}\n" if name else "")
            + "请设计这名数字员工，并只输出 JSON。"
        )
        client = BudgetedLLMClient(LLMClient(), budget)
        try:
            raw = await client.chat([
                {"role": "system", "content": CREATOR_SYSTEM_PROMPT},
                {"role": "user", "content": request_text},
            ])
        except BudgetExhaustedError:
            await self._log(
                project_id, "failed",
                {**base_detail, "reason": "budget_exhausted"},
                actor=actor,
            )
            return self._fail("创建过程中预算到顶，本次创建按失败处理", "budget_exhausted")
        except Exception as e:
            await self._log(
                project_id, "failed",
                {**base_detail, "reason": f"model_error: {e}"},
                actor=actor,
            )
            return self._fail("创造者调用模型失败，本次创建未产生智能体", "model_error")

        data = self._extract_json(raw)
        if not data or not (data.get("system_prompt") or "").strip():
            await self._log(
                project_id, "failed",
                {**base_detail, "reason": "unparseable_response"},
                actor=actor,
            )
            return self._fail("创造者返回内容无法解析，本次创建未产生智能体", "unparseable_response")

        try:
            profile = await self.pool.generate(
                system_prompt=str(data.get("system_prompt")).strip(),
                name=name or (str(data.get("name")).strip() if data.get("name") else None),
                avatar="🤖",
                abilities=capabilities + [
                    str(item).strip()
                    for item in (data.get("abilities") or [])
                    if str(item).strip()
                ],
                responsibilities=[responsibility],
                card_front=CardFront(
                    title=str(data.get("title") or responsibility).strip(),
                    summary=str(data.get("summary") or "").strip(),
                    tags=[
                        str(item).strip()
                        for item in (data.get("tags") or [])
                        if str(item).strip()
                    ],
                ),
                card_back=CardBack(
                    notes=str(data.get("notes") or "").strip(),
                    recommended_model="",
                ),
                origin="creator",
                is_creator_generated=True,
            )
        except Exception as e:
            await self._log(
                project_id, "failed",
                {**base_detail, "reason": f"save_error: {e}"},
                actor=actor,
            )
            return self._fail("新智能体入库失败，本次创建未产生智能体", "save_error")

        await self._log(
            project_id, "success",
            {
                **base_detail,
                "created_id_card": profile.id_card,
            },
            actor=actor,
        )
        return {
            "success": True,
            "id_card": profile.id_card,
            "responsibility": responsibility,
            "agent": profile.model_dump(mode="json"),
        }


async def get_creator_service() -> CreatorService:
    db = await get_db()
    return CreatorService(db, TalentPool(db))


async def seed_creator_if_missing() -> Optional[AgentProfile]:
    """启动时播种全局创造者；已有则原样返回。"""
    pool = TalentPool(await get_db())
    return await pool.seed_creator_if_missing()