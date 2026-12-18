"""岗位服务层（直连临时 SQLite）

新项目只自动创建内置「项目 Leader」岗位；本文件覆盖 Leader 岗位的不可变性、
普通岗位增删改、绑定规则、就绪判定与行形状。
"""
import pytest

from backend.db.database import Database
from backend.core.position_manager import (
    LEADER_POSITION_TITLE, PositionManager,
)
from backend.core.talent_pool import TalentPool

FIXTURE_POSITIONS = [
    ("产品经理", "负责需求"),
    ("开发工程师", "负责实现"),
    ("测试工程师", "负责验证"),
    ("代码审核", "负责质量"),
]

@pytest.fixture
async def db(tmp_path):
    database = Database(db_path=tmp_path / "test.db")
    await database.connect()
    await database.init_tables()
    yield database
    await database.close()

@pytest.fixture
async def pool(db):
    return TalentPool(db)

@pytest.fixture
async def pos_mgr(db):
    return PositionManager(db)

@pytest.fixture
async def project(db):
    """插入一个项目行"""
    await db.execute(
        "INSERT INTO projects (id, name, description, status) VALUES (?, ?, ?, 'active')",
        ("proj1", "测试项目", "desc"),
    )
    await db.commit()
    return "proj1"

async def seed_positions(pos_mgr, project_id: str) -> list[dict]:
    """内置 Leader 岗位 + 4 个普通岗位"""
    created = [await pos_mgr.create_leader_position(project_id, "0" * 18)]
    for title, responsibility in FIXTURE_POSITIONS:
        created.append(await pos_mgr.add_position(project_id, title, responsibility))
    return created

# ─── 内置 Leader 岗位 ─────────────────────────────────────

async def test_leader_position_is_immutable_at_service_layer(pos_mgr, project):
    """Leader 岗位在服务层也不可改名 / 删除 / 改派"""
    leader = await pos_mgr.create_leader_position(project, "123456789012345678")
    assert await pos_mgr.rename_position(leader["id"], "别的名字") is False
    assert await pos_mgr.remove_position(leader["id"]) is False
    result = await pos_mgr.assign_agent(leader["id"], "0" * 17 + "1")
    assert result == {"success": False, "error": "Leader 岗位不能变更"}
    listed = await pos_mgr.list_positions(project)
    assert [p["title"] for p in listed] == [LEADER_POSITION_TITLE]
    assert listed[0]["assigned_agent_card"] == "123456789012345678"

# ─── 增删改岗位 ───────────────────────────────────────────

# ─── 绑定智能体 ───────────────────────────────────────────

# ─── 就绪判定与已分配名单 ─────────────────────────────────

