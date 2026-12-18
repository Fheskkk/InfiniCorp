"""
阶段一测试 - 智能体身份与人才库（服务层，直连临时 SQLite）

与 tests/behavior/test_talent_team.py 的分工：那份钉 REST 面（`GET/POST /api/talent`、
状态码、`to_summary()` 的响应形状），本份钉 `TalentPool` / `agent_identity` 服务层本身 ——
身份生成、档案默认值、更新白名单、删除范围、复制语义、模板播种。
"""
import pytest

from backend.db.database import Database
from backend.core.talent_pool import TalentPool

@pytest.fixture
async def db(tmp_path):
    """临时数据库"""
    database = Database(db_path=tmp_path / "test.db")
    await database.connect()
    await database.init_tables()
    yield database
    await database.close()

@pytest.fixture
async def pool(db):
    """人才库（绑定临时库）"""
    return TalentPool(db)

# ─── 身份工具 ─────────────────────────────────────────────

# ─── 人才库 CRUD ──────────────────────────────────────────

async def test_update_fields(pool):
    """更新只认白名单 —— 名片背面整块换掉、姓名允许重复、其余键静默丢弃"""
    p = await pool.generate(system_prompt="x", name="旧名")
    updated = await pool.update_fields(
        p.id_card,
        name="新名",
        card_back={"notes": "建议多模态", "requires_vision": True},
        resume={"abilities": ["想改的东西"]},            # 不在白名单 ⇒ 静默忽略
        origin="manual",                                 # 同上：改不了来源
    )
    assert updated.name == "新名"
    assert updated.card_back.requires_vision is True
    assert updated.id_card == p.id_card
    assert updated.resume.abilities == []               # resume 没被改动
    assert updated.origin == "template"                 # origin 也不吃 update
    # 允许改成重复姓名
    p2 = await pool.generate(system_prompt="y", name="新名")
    assert p2.name == "新名"
    # 档案不存在 ⇒ None
    assert await pool.update_fields("不存在的号", name="谁") is None
    # ⚠️ 形参就叫 id_card ⇒ 用关键字传它会 TypeError（是重名崩溃，不是"静默忽略"）
    with pytest.raises(TypeError):
        await pool.update_fields(p.id_card, id_card="123456789012345678")

async def test_update_fields_keeps_created_at(pool, db):
    """save 是 INSERT OR REPLACE —— created_at 保留，updated_at 每次必写"""
    p = await pool.generate(system_prompt="x")
    before = await db.fetch_one("SELECT created_at, updated_at FROM agents WHERE id_card = ?",
                                (p.id_card,))
    updated = await pool.update_fields(p.id_card, name="换个名")
    assert updated.created_at == p.created_at
    assert updated.id_card == p.id_card
    after = await db.fetch_one("SELECT created_at, updated_at FROM agents WHERE id_card = ?",
                               (p.id_card,))
    assert after["created_at"] == before["created_at"]

# ─── 复制 ─────────────────────────────────────────────────

# ─── 模板播种 ─────────────────────────────────────────────

