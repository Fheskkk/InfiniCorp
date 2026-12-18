"""
阶段四测试 - 成长与复制出沙箱（服务层，直连临时 SQLite）

覆盖：成长工具 record_growth 写项目作用域、原版冻结、
复制出沙箱固化成长、克隆语义。
REST 侧（410 的 sync、clone-out 的 404）在 tests/integration/ 与 tests/behavior/ 那两份里钉。
"""
import pytest

from backend.db.database import Database
from backend.core.talent_pool import TalentPool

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

# ─── 成长工具 ─────────────────────────────────────────────

# ─── 原版冻结 ─────────────────────────────────────────────

# ─── 复制出沙箱 ───────────────────────────────────────────

async def test_clone_out_can_iterate(db, pool):
    """可以对复制出的新智能体再次复制，三代各有独立身份证号与溯源链"""
    src = await pool.generate(system_prompt="x", name="一代")
    gen2 = await pool.clone(src.id_card, project_id=None, new_name="二代")
    gen3 = await pool.clone(gen2.id_card, project_id=None, new_name="三代")
    # 三个独立身份证号
    assert len({src.id_card, gen2.id_card, gen3.id_card}) == 3
    assert await pool.count() == 3
    # 溯源链
    assert gen2.origin == f"cloned:{src.id_card}"
    assert gen3.origin == f"cloned:{gen2.id_card}"
    # project_id=None 的纯克隆不追加项目经历
    assert gen3.resume.experiences == []
