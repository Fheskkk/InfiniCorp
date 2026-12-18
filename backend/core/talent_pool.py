"""
人才库 - 管理全局智能体（数字员工人才库）

每个智能体是独立实体，以身份证号(id_card)为唯一标识。人才库负责：
- 智能体的增删改查
- 生成新智能体（随机身份 + 用户指定或模板提示词）
- 复制智能体（快照当前状态 → 新身份证的新智能体，用于"复制出沙箱"）

设计约束：人才库中的智能体是"原版"，**冻结不变**——项目内的成长通过
skills/memories 表的 project_id 列隔离，不回流到原版。复制出沙箱时把项目内
成长 + 基线一起固化为一个新身份证的新智能体。
"""

import json
import uuid
from datetime import datetime
from typing import Optional

from ..db.database import Database, get_db
from ..models.agent_profile import (
    AgentProfile,
    Resume,
    CardFront,
    CardBack,
)
from .agent_identity import generate_id_card, generate_name, random_avatar


class RefluxError(Exception):
    """回流校验失败。"""

    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message
        super().__init__(message)


class TalentPool:
    """人才库 - 管理全局智能体"""

    def __init__(self, db: Database):
        self.db = db

    # ─── 序列化辅助 ───────────────────────────────────────

    def _row_to_profile(self, row: dict) -> AgentProfile:
        """数据库行 → AgentProfile"""
        return AgentProfile(
            id_card=row["id_card"],
            name=row["name"],
            name_lang=row["name_lang"] or "zh",
            avatar=row["avatar"] or "🤖",
            system_prompt=row["system_prompt"] or "",
            recommended_model=row["recommended_model"] or "",
            card_front=CardFront(**json.loads(row["card_front"])) if row["card_front"] else CardFront(),
            card_back=CardBack(**json.loads(row["card_back"])) if row["card_back"] else CardBack(),
            resume=Resume(**json.loads(row["resume"])) if row["resume"] else Resume(),
            origin=row["origin"] or "template",
            responsibilities=json.loads(row["responsibilities"] or "[]"),
            is_leader=bool(row["is_leader"]),
            is_creator=bool(row["is_creator"]),
            is_creator_generated=bool(row["is_creator_generated"]),
            created_at=datetime.fromisoformat(row["created_at"]) if row["created_at"] else None,
            updated_at=datetime.fromisoformat(row["updated_at"]) if row["updated_at"] else None,
        )

    # ─── 唯一身份证号 ─────────────────────────────────────

    async def _unique_id_card(self) -> str:
        """生成一个库中不存在的身份证号"""
        for _ in range(10):
            candidate = generate_id_card()
            existing = await self.db.fetch_one(
                "SELECT id_card FROM agents WHERE id_card = ?", (candidate,)
            )
            if not existing:
                return candidate
        # 10 次全撞后不再拼接第 19 位：
        # 在 18 位序列空间里继续找空位，找不到就抛错。
        return await self._unique_id_card_retry()

    # ─── CRUD ────────────────────────────────────────────

    async def save(self, profile: AgentProfile) -> str:
        """保存（新增或覆盖）智能体档案"""
        now = datetime.now().isoformat()
        created = profile.created_at.isoformat() if profile.created_at else now
        await self.db.execute(
            """
            INSERT OR REPLACE INTO agents
            (id_card, name, name_lang, avatar, system_prompt, recommended_model,
             card_front, card_back, resume, origin, responsibilities,
             is_leader, is_creator, is_creator_generated, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile.id_card,
                profile.name,
                profile.name_lang,
                profile.avatar,
                profile.system_prompt,
                profile.recommended_model,
                json.dumps(profile.card_front.model_dump(), ensure_ascii=False),
                json.dumps(profile.card_back.model_dump(), ensure_ascii=False),
                json.dumps(profile.resume.model_dump(), ensure_ascii=False),
                profile.origin,
                json.dumps(profile.responsibilities or [], ensure_ascii=False),
                1 if profile.is_leader else 0,
                1 if profile.is_creator else 0,
                1 if profile.is_creator_generated else 0,
                created,
                now,
            ),
        )
        await self.db.commit()
        return profile.id_card

    async def get(self, id_card: str) -> Optional[AgentProfile]:
        """按身份证号获取智能体"""
        row = await self.db.fetch_one(
            "SELECT * FROM agents WHERE id_card = ?", (id_card,)
        )
        return self._row_to_profile(row) if row else None

    async def list_all(self) -> list[AgentProfile]:
        """列出人才库所有智能体"""
        rows = await self.db.fetch_all(
            "SELECT * FROM agents ORDER BY created_at ASC"
        )
        return [self._row_to_profile(row) for row in rows]

    async def count(self) -> int:
        """人才库智能体数量"""
        row = await self.db.fetch_one("SELECT COUNT(*) AS n FROM agents")
        return row["n"] if row else 0

    async def delete(self, id_card: str) -> bool:
        """删除智能体（同时清理其基线技能/记忆）；创造者不可删除。"""
        profile = await self.get(id_card)
        if profile is not None and profile.is_creator:
            return False
        result = await self.db.execute(
            "DELETE FROM agents WHERE id_card = ?", (id_card,)
        )
        # 清理该智能体的基线技能/记忆（project_id IS NULL）
        await self.db.execute(
            "DELETE FROM skills WHERE agent_id = ? AND project_id IS NULL", (id_card,)
        )
        await self.db.execute(
            "DELETE FROM memories WHERE agent_id = ? AND project_id IS NULL", (id_card,)
        )
        await self.db.commit()
        return result.rowcount > 0

    async def update_fields(self, id_card: str, **fields) -> Optional[AgentProfile]:
        """更新智能体的部分字段（name/avatar/system_prompt/card_front/card_back 等）"""
        profile = await self.get(id_card)
        if not profile:
            return None
        # 允许更新的字段
        for key in ("name", "name_lang", "avatar", "system_prompt", "recommended_model"):
            if key in fields and fields[key] is not None:
                setattr(profile, key, fields[key])
        if fields.get("card_front") is not None:
            profile.card_front = CardFront(**fields["card_front"])
        if fields.get("card_back") is not None:
            profile.card_back = CardBack(**fields["card_back"])
        if fields.get("responsibilities") is not None:
            profile.responsibilities = list(fields["responsibilities"])
        await self.save(profile)
        return profile

    # ─── 生成新智能体 ─────────────────────────────────────

    async def generate(
        self,
        system_prompt: str,
        name: Optional[str] = None,
        name_lang: Optional[str] = None,
        avatar: Optional[str] = None,
        recommended_model: str = "",
        card_front: Optional[CardFront] = None,
        card_back: Optional[CardBack] = None,
        abilities: Optional[list[str]] = None,
        responsibilities: Optional[list[str]] = None,
        origin: str = "template",
        is_leader: bool = False,
        is_creator: bool = False,
        is_creator_generated: bool = False,
    ) -> AgentProfile:
        """
        生成一个全新的智能体并入库。

        身份证号自动生成且唯一；姓名/头像未指定时随机生成。
        """
        id_card = await self._unique_id_card()
        if name is None:
            name, name_lang = generate_name(name_lang)
        elif name_lang is None:
            name_lang = "zh"
        if avatar is None:
            avatar = random_avatar()

        now = datetime.now()
        profile = AgentProfile(
            id_card=id_card,
            name=name,
            name_lang=name_lang,
            avatar=avatar,
            system_prompt=system_prompt,
            recommended_model=recommended_model,
            card_front=card_front or CardFront(),
            card_back=card_back or CardBack(recommended_model=recommended_model),
            resume=Resume(
                created_at=now.isoformat(),
                abilities=abilities or [],
                experiences=[],
            ),
            origin=origin,
            responsibilities=responsibilities or [],
            is_leader=is_leader,
            is_creator=is_creator,
            is_creator_generated=is_creator_generated,
            created_at=now,
            updated_at=now,
        )
        await self.save(profile)
        return profile

    # ─── 复制智能体（复制出沙箱 / 直接克隆） ────────────────

    async def clone(
        self,
        source_id_card: str,
        project_id: Optional[str] = None,
        new_name: Optional[str] = None,
        project_name: str = "",
        role: str = "",
    ) -> Optional[AgentProfile]:
        """
        复制一个智能体，生成带新身份证号的新智能体（原版不动）。

        Args:
            source_id_card: 源智能体身份证号
            project_id: 若指定，则把该项目内成长的技能/记忆(project_id 匹配)
                        连同基线一起固化到新智能体（"复制出沙箱"语义），
                        并在新智能体简历追加一条项目经历。
                        为 None 时仅复制基线（纯克隆）。
            new_name: 新智能体姓名，默认随机生成（避免与原版混淆）
            project_name: 项目名称（写入项目经历）
            role: 在该项目担任的岗位（写入项目经历）

        Returns:
            新智能体档案，源不存在时返回 None
        """
        source = await self.get(source_id_card)
        if not source:
            return None

        new_id_card = await self._unique_id_card()
        if new_name is None:
            new_name, name_lang = generate_name(source.name_lang)
        else:
            name_lang = source.name_lang

        now = datetime.now()
        # 简历：继承能力，项目经历也带过来
        new_resume = Resume(
            created_at=now.isoformat(),
            abilities=list(source.resume.abilities),
            experiences=list(source.resume.experiences),
        )
        # 复制出沙箱时追加一条本项目经历
        if project_id:
            from ..models.agent_profile import ProjectExperience
            # 统计本项目习得的技能名
            skill_rows = await self.db.fetch_all(
                "SELECT name FROM skills WHERE agent_id = ? AND project_id = ?",
                (source_id_card, project_id),
            )
            gained = [r["name"] for r in skill_rows]
            new_resume.experiences.append(ProjectExperience(
                project_id=project_id,
                project_name=project_name or project_id,
                role=role,
                summary=f"在项目「{project_name or project_id}」担任{role or '成员'}",
                skills_gained=gained,
                joined_at=source.created_at.isoformat() if source.created_at else now.isoformat(),
                completed_at=now.isoformat(),
            ))

        new_profile = AgentProfile(
            id_card=new_id_card,
            name=new_name,
            name_lang=name_lang,
            avatar=source.avatar,
            system_prompt=source.system_prompt,
            recommended_model=source.recommended_model,
            card_front=source.card_front.model_copy(deep=True),
            card_back=source.card_back.model_copy(deep=True),
            resume=new_resume,
            origin=f"cloned:{source_id_card}",
            responsibilities=list(source.responsibilities),
            created_at=now,
            updated_at=now,
        )
        await self.save(new_profile)

        # 复制知识：基线(project_id IS NULL) + 可选的项目内成长
        await self._copy_knowledge(source_id_card, new_id_card, project_id)
        return new_profile

    async def _copy_knowledge(
        self, source_id_card: str, new_id_card: str, project_id: Optional[str]
    ):
        """把源智能体的基线知识(+可选项目成长)复制为新智能体的基线知识"""
        import uuid

        # 构造查询条件：基线 或 (基线 + 指定项目)
        if project_id:
            skill_rows = await self.db.fetch_all(
                "SELECT * FROM skills WHERE agent_id = ? AND (project_id IS NULL OR project_id = ?)",
                (source_id_card, project_id),
            )
            mem_rows = await self.db.fetch_all(
                "SELECT * FROM memories WHERE agent_id = ? AND (project_id IS NULL OR project_id = ?)",
                (source_id_card, project_id),
            )
        else:
            skill_rows = await self.db.fetch_all(
                "SELECT * FROM skills WHERE agent_id = ? AND project_id IS NULL",
                (source_id_card,),
            )
            mem_rows = await self.db.fetch_all(
                "SELECT * FROM memories WHERE agent_id = ? AND project_id IS NULL",
                (source_id_card,),
            )

        # 新智能体的知识都作为基线(project_id=NULL)写入
        for r in skill_rows:
            await self.db.execute(
                """
                INSERT INTO skills
                (id, agent_id, project_id, name, description, content, category,
                 confidence, source_projects, usage_count, success_count, created_at, updated_at)
                VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()), new_id_card, r["name"], r["description"],
                    r["content"], r["category"], r["confidence"], r["source_projects"],
                    r["usage_count"], r["success_count"], r["created_at"], r["updated_at"],
                ),
            )
        for r in mem_rows:
            await self.db.execute(
                """
                INSERT INTO memories
                (id, agent_id, project_id, category, content, importance,
                 access_count, source, created_at, last_accessed)
                VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()), new_id_card, r["category"], r["content"],
                    r["importance"], r["access_count"], r["source"],
                    r["created_at"], r["last_accessed"],
                ),
            )
        await self.db.commit()

    # ─── 首次启动播种 ─────────────────────────────────────

    async def seed_templates_if_empty(self) -> int:
        """
        若人才库为空，从模板播种初始智能体（各带随机姓名+身份证号）。

        返回本次播种的数量（已非空时返回 0）。
        """
        if await self.count() > 0:
            return 0

        from .agent_templates import AGENT_TEMPLATES
        from ..models.agent_profile import CardFront, CardBack

        seeded = 0
        for tpl in AGENT_TEMPLATES:
            await self.generate(
                system_prompt=tpl["system_prompt"],
                avatar=tpl.get("avatar"),
                abilities=tpl.get("abilities", []),
                card_front=CardFront(**tpl["card_front"]),
                card_back=CardBack(**tpl["card_back"]),
                origin="template",
            )
            seeded += 1
        print(f"[人才库] 已播种 {seeded} 个初始智能体")
        return seeded

    # ─── 项目 Leader ──────────────────────────────────────

    async def create_leader(self, project_name: str) -> AgentProfile:
        """为项目创建一个 Leader 智能体并加入全局人才库（带 is_leader 标识）。"""
        from .agent_templates import LEADER_TEMPLATE

        prompt = LEADER_TEMPLATE.replace("{project_name}", project_name or "本项目")
        return await self.generate(
            system_prompt=prompt,
            avatar="🧑‍💼",
            abilities=["目标拆解", "任务派发", "进度管理", "风险汇报"],
            card_front=CardFront(
                title="项目 Leader",
                summary=f"负责「{project_name or '本项目'}」的目标理解、计划、分工与汇报",
                tags=["管理", "协调", "汇报"],
            ),
            card_back=CardBack(
                notes="项目唯一直接与用户对话的智能体，可被其他项目招为普通成员",
            ),
            responsibilities=["项目 Leader"],
            origin="leader",
            is_leader=True,
        )

    # ─── 默认可招聘列表 ───────────────────────────────────

    async def list_available(self) -> list[AgentProfile]:
        """默认可招聘列表：未绑定任何项目岗位的成员 + 全部 Leader + 创造者。

 普通成员被任一项目岗位绑定期间不出现在默认列表；Leader 是唯一例外，
 即使正在本项目任职也保持可见。
 """
        rows = await self.db.fetch_all(
            """
            SELECT a.* FROM agents a
            WHERE a.is_leader = 1 OR a.is_creator = 1
               OR NOT EXISTS (
                   SELECT 1 FROM project_positions p
                   WHERE p.assigned_agent_card = a.id_card
               )
            ORDER BY a.created_at ASC
            """
        )
        return [self._row_to_profile(row) for row in rows]

    async def reflux(self, project_id: str, id_card: str) -> dict:
        """用户主动回流：复制当时的提示词、技能与记忆，原智能体不变。

 返回 `{source, created, position_id}`；校验失败抛 `RefluxError`。
 新智能体的项目内成长会作为它自己的全局基线（project_id=NULL）。
 """
        position = await self.db.fetch_one(
            "SELECT id, is_leader FROM project_positions "
            "WHERE project_id = ? AND assigned_agent_card = ? LIMIT 1",
            (project_id, id_card),
        )
        if position is None or position["is_leader"]:
            # 本项目 Leader 已在人才库；其它情况视为不属于本项目
            if position is not None and position["is_leader"]:
                raise RefluxError(400, "Leader 已在人才库中")
            raise RefluxError(404, "智能体不存在")

        source = await self.get(id_card)
        if source is None:
            raise RefluxError(404, "智能体不存在")

        new_id_card = await self._unique_id_card()
        now = datetime.now()
        new_profile = AgentProfile(
            id_card=new_id_card,
            name=source.name,
            name_lang=source.name_lang,
            avatar=source.avatar,
            system_prompt=source.system_prompt,
            recommended_model=source.recommended_model,
            card_front=source.card_front.model_copy(deep=True),
            card_back=source.card_back.model_copy(deep=True),
            resume=source.resume.model_copy(deep=True),
            origin=f"reflux:{source.id_card}",
            responsibilities=list(source.responsibilities),
            created_at=now,
            updated_at=now,
        )

        skill_rows = await self.db.fetch_all(
            "SELECT * FROM skills WHERE agent_id = ? "
            "AND (project_id IS NULL OR project_id = ?)",
            (id_card, project_id),
        )
        mem_rows = await self.db.fetch_all(
            "SELECT * FROM memories WHERE agent_id = ? "
            "AND (project_id IS NULL OR project_id = ?)",
            (id_card, project_id),
        )
        try:
            await self.save(new_profile)
            for row in skill_rows:
                await self.db.execute(
                    """
                    INSERT INTO skills
                    (id, agent_id, project_id, name, description, content, category,
                     confidence, source_projects, usage_count, success_count,
                     created_at, updated_at)
                    VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()), new_id_card, row["name"], row["description"],
                        row["content"], row["category"], row["confidence"],
                        row["source_projects"], row["usage_count"], row["success_count"],
                        row["created_at"], row["updated_at"],
                    ),
                )
            for row in mem_rows:
                await self.db.execute(
                    """
                    INSERT INTO memories
                    (id, agent_id, project_id, category, content, importance,
                     access_count, source, created_at, last_accessed)
                    VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()), new_id_card, row["category"], row["content"],
                        row["importance"], row["access_count"], row["source"],
                        row["created_at"], row["last_accessed"],
                    ),
                )
            await self.db.commit()
        except Exception:
            await self.db.execute(
                "DELETE FROM agents WHERE id_card = ?", (new_id_card,)
            )
            await self.db.execute(
                "DELETE FROM skills WHERE agent_id = ? AND project_id IS NULL",
                (new_id_card,),
            )
            await self.db.execute(
                "DELETE FROM memories WHERE agent_id = ? AND project_id IS NULL",
                (new_id_card,),
            )
            await self.db.commit()
            raise

        return {
            "source": source.id_card,
            "position_id": position["id"],
            "created": new_profile,
        }

    async def reflux_snapshot(
        self,
        source: AgentProfile,
        position_id: str,
        skill_rows: list[dict],
        mem_rows: list[dict],
    ) -> dict:
        """按已导出的项目成员快照创建新智能体（容器项目回流用）。"""
        new_id_card = await self._unique_id_card()
        now = datetime.now()
        new_profile = AgentProfile(
            id_card=new_id_card,
            name=source.name,
            name_lang=source.name_lang,
            avatar=source.avatar,
            system_prompt=source.system_prompt,
            recommended_model=source.recommended_model,
            card_front=source.card_front.model_copy(deep=True),
            card_back=source.card_back.model_copy(deep=True),
            resume=source.resume.model_copy(deep=True),
            origin=f"reflux:{source.id_card}",
            responsibilities=list(source.responsibilities),
            created_at=now,
            updated_at=now,
        )
        try:
            await self.save(new_profile)
            for row in skill_rows:
                await self.db.execute(
                    """
                    INSERT INTO skills
                    (id, agent_id, project_id, name, description, content, category,
                     confidence, source_projects, usage_count, success_count,
                     created_at, updated_at)
                    VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()), new_id_card, row["name"], row["description"],
                        row["content"], row["category"], row["confidence"],
                        row["source_projects"], row["usage_count"], row["success_count"],
                        row["created_at"], row["updated_at"],
                    ),
                )
            for row in mem_rows:
                await self.db.execute(
                    """
                    INSERT INTO memories
                    (id, agent_id, project_id, category, content, importance,
                     access_count, source, created_at, last_accessed)
                    VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()), new_id_card, row["category"], row["content"],
                        row["importance"], row["access_count"], row["source"],
                        row["created_at"], row["last_accessed"],
                    ),
                )
            await self.db.commit()
        except Exception:
            await self.db.execute(
                "DELETE FROM agents WHERE id_card = ?", (new_id_card,)
            )
            await self.db.execute(
                "DELETE FROM skills WHERE agent_id = ? AND project_id IS NULL",
                (new_id_card,),
            )
            await self.db.execute(
                "DELETE FROM memories WHERE agent_id = ? AND project_id IS NULL",
                (new_id_card,),
            )
            await self.db.commit()
            raise
        return {"source": source.id_card, "position_id": position_id, "created": new_profile}

    async def get_creator(self) -> Optional[AgentProfile]:
        """全局唯一创造者；没有时返回 None。"""
        row = await self.db.fetch_one(
            "SELECT * FROM agents WHERE is_creator = 1 ORDER BY created_at ASC LIMIT 1"
        )
        return self._row_to_profile(row) if row else None

    async def seed_creator_if_missing(self) -> Optional[AgentProfile]:
        """播种全局创造者；已有创造者时不新增。"""
        existing = await self.get_creator()
        if existing is not None:
            return existing
        from ..models.agent_profile import CardBack, CardFront

        return await self.generate(
            system_prompt=(
                "你是无限公司的创造者，全局唯一的系统级智能体。"
                "你只接受项目 Leader 的创建请求：根据职责与能力需求，"
                "设计一名新的数字员工，包括姓名、系统提示词、名片与能力清单。"
                "你不直接与用户对话，也不能被任何项目招聘为普通成员。"
            ),
            name="创造者",
            name_lang="zh",
            avatar="🧬",
            abilities=["智能体设计", "职责分析", "能力规划"],
            responsibilities=["创造智能体"],
            card_front=CardFront(
                title="创造者",
                summary="全局唯一的系统级智能体，按 Leader 的需求创建新的数字员工",
                tags=["系统", "创造", "人才库"],
            ),
            card_back=CardBack(
                notes="不可删除、不可招聘、不直接与用户对话",
                recommended_model="",
            ),
            origin="creator",
            is_creator=True,
        )

    async def find_by_responsibility(
        self, responsibility: str
    ) -> Optional[AgentProfile]:
        """在默认可招聘列表中按职责标签逐字查找（排除创造者本人，）。"""
        target = (responsibility or "").strip()
        if not target:
            return None
        for profile in await self.list_available():
            if profile.is_creator:
                continue
            if any((item or "").strip() == target for item in profile.responsibilities):
                return profile
        return None

    async def employment_status(self, id_card: str) -> Optional[str]:
        """在职状态：Leader / 创造者恒为 available，其余按是否有岗位绑定判定。"""
        profile = await self.get(id_card)
        if profile is None:
            return None
        if profile.is_leader or profile.is_creator:
            return "available"
        bound = await self.db.fetch_one(
            "SELECT 1 AS x FROM project_positions WHERE assigned_agent_card = ? LIMIT 1",
            (id_card,),
        )
        return "in_project" if bound else "available"

    # ─── 身份证号兜底 ─────────────────────────────────────

    async def _unique_id_card_retry(self, space: int = 100000) -> str:
        """10 次碰撞后的 18 位兜底：沿用新候选的 13 位前缀，扫描 5 位序列空间。"""
        base = generate_id_card()
        prefix, seq = base[:13], int(base[13:])
        for offset in range(space):
            candidate = f"{prefix}{(seq + offset) % 100000:05d}"
            existing = await self.db.fetch_one(
                "SELECT id_card FROM agents WHERE id_card = ?", (candidate,)
            )
            if not existing:
                return candidate
        raise RuntimeError("身份证号序列空间耗尽：无法生成唯一的 18 位号码")
_talent_pool: Optional[TalentPool] = None


async def get_talent_pool() -> TalentPool:
    """获取全局人才库实例"""
    global _talent_pool
    if _talent_pool is None:
        db = await get_db()
        _talent_pool = TalentPool(db)
    return _talent_pool
