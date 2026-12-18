"""
岗位管理器 - 管理项目岗位与智能体绑定

新建项目只自动创建一个内置「项目 Leader」岗位，其余岗位由 Leader 按需创建。
岗位创建必须声明职责；同名 / 同职责系统级拒绝；一个岗位一个智能体；
一个智能体在同一项目内只占一个岗位；普通成员不能被其他项目招聘，项目 Leader 可以；
项目成员上限 10 名（不含 Leader）；删除岗位先自动解雇成员。
岗位与成员变更一律写活动日志（actor 标明操作者：leader / user / system）。

设计约束：岗位与智能体是"绑定"关系（assigned_agent_card 引用人才库身份证号）。
同一项目内一个智能体只能占一个岗位；跨项目只允许项目 Leader 被其他项目招为普通成员。
"""

import uuid
from typing import Optional

from ..db.database import Database, get_db
from .activity_log import ActivityLog


# 内置 Leader 岗位（每个项目恰好一个，不可删除 / 改派 / 解雇）
LEADER_POSITION_TITLE = "项目 Leader"
LEADER_POSITION_RESPONSIBILITY = (
    "理解用户目标、制定计划、创建与调整岗位、招募成员、派发任务、检查结果并向用户汇报"
)

# 项目成员上限（不含 Leader）
TEAM_MEMBER_LIMIT = 10
MEMBER_LIMIT_MESSAGE = "项目成员已达上限 10 个（不含 Leader）"


def _norm(value) -> str:
    """去掉首尾空白后的比较用文本。"""
    return (value or "").strip()


class PositionManager:
    """岗位管理器 - 管理项目岗位与智能体分配"""

    def __init__(self, db: Database):
        self.db = db
        self.activity = ActivityLog(db)

    # ─── 内部辅助 ─────────────────────────────────────────

    @staticmethod
    def _fail(message: str, status_code: int = 400, **extra) -> dict:
        return {"success": False, "error": message, "status_code": status_code, **extra}

    async def _log(
        self,
        project_id: str,
        type: str,
        *,
        action: str,
        result: str,
        actor: str,
        position_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        detail: Optional[dict] = None,
    ) -> None:
        await self.activity.append(
            project_id,
            type,
            action=action,
            result=result,
            actor=actor,
            position_id=position_id,
            agent_id=agent_id,
            detail=detail or {},
        )

    async def _fetch_scoped_position(self, project_id: str, position_id: str) -> Optional[dict]:
        return await self.db.fetch_one(
            "SELECT * FROM project_positions WHERE id = ? AND project_id = ?",
            (position_id, project_id),
        )

    async def member_count(self, project_id: str) -> int:
        """项目内处于在职状态的成员数（不含 Leader 岗位）。"""
        row = await self.db.fetch_one(
            "SELECT COUNT(*) AS n FROM project_positions "
            "WHERE project_id = ? AND is_leader = 0 AND assigned_agent_card IS NOT NULL",
            (project_id,),
        )
        return int(row["n"]) if row else 0

    # ─── 内置 Leader 岗位 ─────────────────────────────────

    async def create_leader_position(self, project_id: str, id_card: str) -> dict:
        """为项目创建唯一的内置 Leader 岗位并绑定 Leader 身份证号"""
        pos_id = str(uuid.uuid4())[:12]
        await self.db.execute(
            """
            INSERT INTO project_positions
            (id, project_id, title, responsibility, preset, is_leader,
             assigned_agent_card, position_order)
            VALUES (?, ?, ?, ?, 1, 1, ?, 0)
            """,
            (pos_id, project_id, LEADER_POSITION_TITLE,
             LEADER_POSITION_RESPONSIBILITY, id_card),
        )
        await self.db.commit()
        return {
            "id": pos_id,
            "title": LEADER_POSITION_TITLE,
            "responsibility": LEADER_POSITION_RESPONSIBILITY,
            "preset": True,
            "is_leader": True,
            "assigned_agent_card": id_card,
            "order": 0,
        }

    async def list_positions(self, project_id: str) -> list[dict]:
        """列出项目所有岗位（含分配的智能体名片信息）"""
        rows = await self.db.fetch_all(
            """
            SELECT * FROM project_positions
            WHERE project_id = ?
            ORDER BY is_leader DESC, position_order ASC, created_at ASC
            """,
            (project_id,),
        )
        result = []
        for r in rows:
            item = {
                "id": r["id"],
                "project_id": r["project_id"],
                "title": r["title"],
                "responsibility": r["responsibility"] or "",
                "preset": bool(r["preset"]),
                "is_leader": bool(r["is_leader"]),
                "assigned_agent_card": r["assigned_agent_card"],
                "order": r["position_order"],
                "agent": None,
            }
            # 附带被分配智能体的名片摘要
            if r["assigned_agent_card"]:
                agent_row = await self.db.fetch_one(
                    "SELECT * FROM agents WHERE id_card = ?", (r["assigned_agent_card"],)
                )
                if agent_row:
                    from .talent_pool import TalentPool
                    profile = TalentPool(self.db)._row_to_profile(agent_row)
                    item["agent"] = profile.to_summary()
            result.append(item)
        return result

    # ─── 创建 / 删除岗位───────

    async def create_position(
        self,
        project_id: str,
        title: str,
        responsibility: str = "",
        actor: str = "leader",
    ) -> dict:
        """创建普通岗位：名称与职责都非空，且各自不得与现有岗位重复。"""
        raw_title = title or ""
        raw_responsibility = responsibility or ""
        title_text = _norm(raw_title)
        responsibility_text = _norm(raw_responsibility)

        if not title_text or not responsibility_text:
            await self._log(
                project_id, "position_created",
                action="创建岗位", result="rejected", actor=actor,
                detail={
                    "reason": "missing_responsibility",
                    "title": raw_title,
                    "responsibility": raw_responsibility,
                },
            )
            return self._fail("岗位名称和职责不能为空")

        existing = await self.db.fetch_all(
            "SELECT title, responsibility FROM project_positions WHERE project_id = ?",
            (project_id,),
        )
        for row in existing:
            if _norm(row["title"]) == title_text:
                await self._log(
                    project_id, "position_created",
                    action="创建岗位", result="rejected", actor=actor,
                    detail={
                        "reason": "duplicate_title",
                        "title": raw_title,
                        "responsibility": raw_responsibility,
                    },
                )
                return self._fail(f"已存在同名岗位：{title_text}")
        for row in existing:
            if _norm(row["responsibility"]) == responsibility_text:
                await self._log(
                    project_id, "position_created",
                    action="创建岗位", result="rejected", actor=actor,
                    detail={
                        "reason": "duplicate_responsibility",
                        "title": raw_title,
                        "responsibility": raw_responsibility,
                    },
                )
                return self._fail(f"已存在相同职责的岗位：{responsibility_text}")

        row = await self.db.fetch_one(
            "SELECT MAX(position_order) AS m FROM project_positions WHERE project_id = ?",
            (project_id,),
        )
        next_order = (row["m"] + 1) if row and row["m"] is not None else 1
        pos_id = str(uuid.uuid4())[:12]
        await self.db.execute(
            """
            INSERT INTO project_positions
            (id, project_id, title, responsibility, preset, is_leader,
             assigned_agent_card, position_order)
            VALUES (?, ?, ?, ?, 0, 0, NULL, ?)
            """,
            (pos_id, project_id, raw_title, raw_responsibility, next_order),
        )
        await self.db.commit()
        await self._log(
            project_id, "position_created",
            action="创建岗位", result="success", actor=actor,
            position_id=pos_id,
            detail={"title": raw_title, "responsibility": raw_responsibility},
        )
        return {
            "success": True,
            "position": {
                "id": pos_id,
                "title": raw_title,
                "responsibility": raw_responsibility,
                "preset": False,
                "is_leader": False,
                "assigned_agent_card": None,
                "order": next_order,
                "agent": None,
            },
        }

    async def delete_position(
        self, project_id: str, position_id: str, actor: str = "leader"
    ) -> dict:
        """删除普通岗位；仍有成员时先自动解雇，再删除。"""
        pos = await self._fetch_scoped_position(project_id, position_id)
        if not pos:
            return self._fail("岗位不存在", 404)
        if pos["is_leader"]:
            return self._fail("Leader 岗位不能变更")

        if pos["assigned_agent_card"]:
            await self.db.execute(
                "UPDATE project_positions SET assigned_agent_card = NULL WHERE id = ?",
                (position_id,),
            )
            await self.db.commit()
            await self._log(
                project_id, "member_fired",
                action="解雇成员", result="success", actor=actor,
                position_id=position_id,
                agent_id=pos["assigned_agent_card"],
                detail={"position_id": position_id, "reason": "position_deleted"},
            )

        await self.db.execute(
            "DELETE FROM project_positions WHERE id = ?", (position_id,)
        )
        await self.db.commit()
        await self._log(
            project_id, "position_deleted",
            action="删除岗位", result="success", actor=actor,
            position_id=position_id,
            detail={"title": pos["title"], "responsibility": pos["responsibility"] or ""},
        )
        return {"success": True}

    # ─── 招聘 / 解雇 / 替换（ ~ ）───────────────

    async def hire_member(
        self,
        project_id: str,
        position_id: str,
        id_card: str,
        actor: str = "leader",
    ) -> dict:
        """把人才库智能体绑定到岗位；违反招聘规则时返回 400 语义的失败结果。"""
        pos = await self._fetch_scoped_position(project_id, position_id)
        if not pos:
            await self._log(
                project_id, "member_hired",
                action="招聘成员", result="rejected", actor=actor,
                position_id=position_id, agent_id=id_card,
                detail={"reason": "position_not_found", "id_card": id_card},
            )
            return self._fail("岗位不存在")
        if pos["is_leader"]:
            return self._fail("Leader 岗位不能变更")

        # 同一岗位重复分配同一智能体：幂等成功，不产生第二条绑定与日志
        if pos["assigned_agent_card"] == id_card:
            return {"success": True, "position": await self.get_position(position_id)}

        agent_row = await self.db.fetch_one(
            "SELECT * FROM agents WHERE id_card = ?", (id_card,)
        )
        if not agent_row:
            await self._log(
                project_id, "member_hired",
                action="招聘成员", result="rejected", actor=actor,
                position_id=position_id, agent_id=id_card,
                detail={"reason": "not_in_talent_pool", "id_card": id_card},
            )
            return self._fail("人才库中不存在该智能体")
        if agent_row.get("is_creator"):
            await self._log(
                project_id, "member_hired",
                action="招聘成员", result="rejected", actor=actor,
                position_id=position_id, agent_id=id_card,
                detail={"reason": "creator_not_hireable", "id_card": id_card},
            )
            return self._fail("创造者不能被招聘为普通成员")

        if pos["assigned_agent_card"]:
            await self._log(
                project_id, "member_hired",
                action="招聘成员", result="rejected", actor=actor,
                position_id=position_id, agent_id=id_card,
                detail={
                    "reason": "position_occupied",
                    "id_card": id_card,
                    "current_agent_id": pos["assigned_agent_card"],
                },
            )
            return self._fail("岗位已有成员")

        same_project = await self.db.fetch_one(
            "SELECT id FROM project_positions "
            "WHERE project_id = ? AND assigned_agent_card = ? AND id != ?",
            (project_id, id_card, position_id),
        )
        if same_project:
            await self._log(
                project_id, "member_hired",
                action="招聘成员", result="rejected", actor=actor,
                position_id=position_id, agent_id=id_card,
                detail={"reason": "agent_in_other_position", "id_card": id_card},
            )
            return self._fail("该智能体已在本项目其他岗位任职")

        # 普通成员不能被其他项目招聘；项目 Leader 可以
        if not agent_row.get("is_leader"):
            other_project = await self.db.fetch_one(
                "SELECT id FROM project_positions "
                "WHERE assigned_agent_card = ? AND project_id != ? LIMIT 1",
                (id_card, project_id),
            )
            if other_project:
                await self._log(
                    project_id, "member_hired",
                    action="招聘成员", result="rejected", actor=actor,
                    position_id=position_id, agent_id=id_card,
                    detail={"reason": "agent_in_other_project", "id_card": id_card},
                )
                return self._fail("该智能体已被其他项目招聘")

        count = await self.member_count(project_id)
        if count >= TEAM_MEMBER_LIMIT:
            await self._log(
                project_id, "member_hired",
                action="招聘成员", result="rejected", actor=actor,
                position_id=position_id, agent_id=id_card,
                detail={
                    "reason": "member_limit",
                    "id_card": id_card,
                    "member_count": count,
                    "limit": TEAM_MEMBER_LIMIT,
                },
            )
            return self._fail(
                MEMBER_LIMIT_MESSAGE,
                notify_user=(
                    f"{MEMBER_LIMIT_MESSAGE}，当前成员 {count} 个，"
                    f"上限 {TEAM_MEMBER_LIMIT} 个，无法继续招聘。"
                ),
            )

        await self.db.execute(
            "UPDATE project_positions SET assigned_agent_card = ? WHERE id = ?",
            (id_card, position_id),
        )
        await self.db.commit()
        await self._log(
            project_id, "member_hired",
            action="招聘成员", result="success", actor=actor,
            position_id=position_id, agent_id=id_card,
            detail={"position_id": position_id, "id_card": id_card},
        )
        return {"success": True, "position": await self.get_position(position_id)}

    async def fire_member(
        self, project_id: str, position_id: str, actor: str = "leader"
    ) -> dict:
        """解雇：只解除岗位绑定；成员在本项目内的技能与记忆保留。"""
        pos = await self._fetch_scoped_position(project_id, position_id)
        if not pos:
            return self._fail("岗位不存在")
        if pos["is_leader"]:
            return self._fail("Leader 岗位不能变更")
        old_agent = pos["assigned_agent_card"]
        if not old_agent:
            return {"success": True, "position": await self.get_position(position_id)}

        await self.db.execute(
            "UPDATE project_positions SET assigned_agent_card = NULL WHERE id = ?",
            (position_id,),
        )
        await self.db.commit()
        await self._log(
            project_id, "member_fired",
            action="解雇成员", result="success", actor=actor,
            position_id=position_id, agent_id=old_agent,
            detail={"position_id": position_id, "id_card": old_agent},
        )
        return {"success": True, "position": await self.get_position(position_id)}

    async def replace_member(
        self,
        project_id: str,
        position_id: str,
        id_card: str,
        actor: str = "leader",
    ) -> dict:
        """替换：一次动作里解除旧成员并绑定新成员。"""
        pos = await self._fetch_scoped_position(project_id, position_id)
        if not pos:
            return self._fail("岗位不存在")
        if pos["is_leader"]:
            return self._fail("Leader 岗位不能变更")
        old_agent = pos["assigned_agent_card"]
        if not old_agent:
            return self._fail("岗位没有成员")
        if old_agent == id_card:
            return {"success": True, "position": await self.get_position(position_id)}

        agent_row = await self.db.fetch_one(
            "SELECT * FROM agents WHERE id_card = ?", (id_card,)
        )
        if not agent_row:
            return self._fail("人才库中不存在该智能体")
        if agent_row.get("is_creator"):
            return self._fail("创造者不能被招聘为普通成员")

        same_project = await self.db.fetch_one(
            "SELECT id FROM project_positions "
            "WHERE project_id = ? AND assigned_agent_card = ? AND id != ?",
            (project_id, id_card, position_id),
        )
        if same_project:
            return self._fail("该智能体已在本项目其他岗位任职")

        if not agent_row.get("is_leader"):
            other_project = await self.db.fetch_one(
                "SELECT id FROM project_positions "
                "WHERE assigned_agent_card = ? AND project_id != ? LIMIT 1",
                (id_card, project_id),
            )
            if other_project:
                return self._fail("该智能体已被其他项目招聘")

        await self.db.execute(
            "UPDATE project_positions SET assigned_agent_card = ? WHERE id = ?",
            (id_card, position_id),
        )
        await self.db.commit()
        await self._log(
            project_id, "member_replaced",
            action="替换成员", result="success", actor=actor,
            position_id=position_id, agent_id=id_card,
            detail={
                "position_id": position_id,
                "from_agent_id": old_agent,
                "to_agent_id": id_card,
            },
        )
        return {"success": True, "position": await self.get_position(position_id)}

    # ─── 服务层便捷入口 ───────────────────────────────────

    async def add_position(
        self, project_id: str, title: str, responsibility: str = ""
    ) -> dict:
        """添加普通岗位（服务层入口；校验规则同 create_position）。"""
        result = await self.create_position(
            project_id, title, responsibility, actor="system"
        )
        if not result["success"]:
            raise ValueError(result["error"])
        return result["position"]

    async def remove_position(self, position_id: str) -> bool:
        """删除普通岗位；内置 Leader 岗位不可删除（返回 False）"""
        pos = await self.get_position(position_id)
        if not pos or pos["is_leader"]:
            return False
        result = await self.delete_position(
            pos["project_id"], position_id, actor="system"
        )
        return bool(result.get("success"))

    async def rename_position(self, position_id: str, title: str) -> bool:
        """重命名普通岗位；内置 Leader 岗位不可改名（返回 False）"""
        if await self.is_leader_position(position_id):
            return False
        result = await self.db.execute(
            "UPDATE project_positions SET title = ? WHERE id = ?", (title, position_id)
        )
        await self.db.commit()
        return result.rowcount > 0

    async def assign_agent(self, position_id: str, id_card: Optional[str]) -> dict:
        """
 id_card 为 None 时清空岗位，否则按招聘规则绑定。

 约束：一个岗位一个智能体；同一项目内一个智能体不能占两个岗位；
 普通成员不能被其他项目招聘；项目 Leader 可以。
 """
        pos = await self.get_position(position_id)
        if not pos:
            return {"success": False, "error": "岗位不存在"}
        if pos["is_leader"]:
            return {"success": False, "error": "Leader 岗位不能变更"}

        if id_card is None:
            result = await self.fire_member(
                pos["project_id"], position_id, actor="user"
            )
        else:
            result = await self.hire_member(
                pos["project_id"], position_id, id_card, actor="user"
            )
        if result["success"]:
            return {"success": True}
        return {"success": False, "error": result["error"]}

    async def get_position(self, position_id: str) -> Optional[dict]:
        """按 id 取岗位原始行"""
        return await self.db.fetch_one(
            "SELECT * FROM project_positions WHERE id = ?", (position_id,)
        )

    async def is_leader_position(self, position_id: str) -> bool:
        """该岗位是否为内置 Leader 岗位"""
        row = await self.db.fetch_one(
            "SELECT is_leader FROM project_positions WHERE id = ?", (position_id,)
        )
        return bool(row and row["is_leader"])

    async def get_leader_id_card(self, project_id: str) -> Optional[str]:
        """取项目内置 Leader 岗位绑定的身份证号"""
        row = await self.db.fetch_one(
            "SELECT assigned_agent_card FROM project_positions "
            "WHERE project_id = ? AND is_leader = 1 LIMIT 1",
            (project_id,),
        )
        return row["assigned_agent_card"] if row else None

    async def get_assigned_agents(self, project_id: str) -> list[dict]:
        """获取项目中已分配智能体的岗位列表（岗位+身份证号），用于启动项目建沙箱"""
        rows = await self.db.fetch_all(
            """
            SELECT id, title, assigned_agent_card FROM project_positions
            WHERE project_id = ? AND assigned_agent_card IS NOT NULL
            ORDER BY position_order ASC
            """,
            (project_id,),
        )
        return [
            {"position_id": r["id"], "title": r["title"], "id_card": r["assigned_agent_card"]}
            for r in rows
        ]

    async def is_team_ready(self, project_id: str) -> bool:
        """团队是否就绪（至少有一个岗位分配了智能体）"""
        return len(await self.get_assigned_agents(project_id)) > 0


# 全局岗位管理器实例
_position_manager: Optional[PositionManager] = None


async def get_position_manager() -> PositionManager:
    """获取全局岗位管理器实例"""
    global _position_manager
    if _position_manager is None:
        db = await get_db()
        _position_manager = PositionManager(db)
    return _position_manager