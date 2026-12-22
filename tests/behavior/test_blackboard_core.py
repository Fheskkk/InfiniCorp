"""黑板核心（append-only 条目流）

隔离方式：blackboard_entries 没有外键，所以每个用例用唯一 project_id 建 Blackboard，
不依赖 projects 表里有行。
"""
import asyncio
import uuid

import pytest

from backend.core.blackboard import BLOCK_IDS, BLOCKS, Blackboard

pytestmark = pytest.mark.unit

def pid() -> str:
    return f"s006-{uuid.uuid4().hex[:8]}"

async def new_bb(db, project_id: str | None = None) -> Blackboard:
    return Blackboard(project_id or pid(), db)

# ─── 六个 block ────────────────────────────────────

def test_block_inventory():
    """恰好 8 个 block，id / 标题 / 图标顺序固定"""
    assert BLOCK_IDS == (
        "prompts", "tasks", "outputs", "facts",
        "artifacts", "failures", "claims", "delivery",
    )
    assert list(BLOCKS) == list(BLOCK_IDS)
    assert BLOCKS["prompts"] == {"title": "提示词", "icon": "📝"}
    assert BLOCKS["tasks"] == {"title": "任务", "icon": "📌"}
    assert BLOCKS["outputs"] == {"title": "模型输出", "icon": "💬"}
    assert BLOCKS["delivery"] == {"title": "交付", "icon": "✅"}
    for bid, meta in BLOCKS.items():
        assert set(meta) == {"title", "icon"}, bid

# ─── 写入即 INSERT，非法 block 直接拒 ───────────────

async def test_write_returns_id_and_entry(db):
    """write 返回 {"entry_id", "entry"}，行落库 status=active"""
    bb = await new_bb(db)
    r = await bb.write("tasks", "T1", "摘要", detail="正文", source="model")
    assert set(r) == {"entry_id", "entry"}
    assert isinstance(r["entry_id"], int)
    assert r["entry"]["status"] == "active"
    row = await db.fetch_one(
        "SELECT * FROM blackboard_entries WHERE id = ?", (r["entry_id"],)
    )
    assert (row["project_id"], row["block"], row["key"], row["detail"]) == (
        bb.project_id, "tasks", "T1", "正文",
    )

# ─── entry 元数据不含 detail ────────────────────────

async def test_meta_columns_exclude_detail(db):
    """write 返回的 entry 与 read 的行都是十列元数据，没有 detail"""
    expected = {
        "id", "project_id", "block", "key", "summary",
        "status", "superseded_by", "source", "visibility", "created_at",
    }
    bb = await new_bb(db)
    r = await bb.write("facts", "F1", "结论", detail="很长的正文")
    assert set(r["entry"]) == expected
    rows = await bb.read()
    assert len(rows) == 1 and set(rows[0]) == expected
    assert "detail" not in rows[0]

async def test_detail_only_via_read_detail(db):
    """全文只能由 read_detail(entry_id) 取回"""
    bb = await new_bb(db)
    r = await bb.write("facts", "F1", "结论", detail="正文在此")
    full = await bb.read_detail(r["entry_id"])
    assert full["detail"] == "正文在此"
    assert set(full) >= {"detail", "summary"}

# ─── supersede 是唯一允许的 UPDATE ─────────────────

async def test_supersede_marks_old_row(db):
    """supersedes 把旧行改成 superseded 并记下新行 id"""
    bb = await new_bb(db)
    old = await bb.write("tasks", "T1", "旧摘要")
    new = await bb.write("tasks", "T1", "新摘要", supersedes=old["entry_id"])
    row = await bb.read_detail(old["entry_id"])
    assert row["status"] == "superseded"
    assert row["superseded_by"] == new["entry_id"]
    # 内容没被动过
    assert row["summary"] == "旧摘要"

async def test_supersede_is_scoped_to_active_rows_of_same_project(db):
    """跨项目 id 与已 superseded 的 id 都是静默无操作"""
    a = await new_bb(db)
    b = await new_bb(db)
    victim = await a.write("tasks", "T1", "别人项目的条目")
    await b.write("facts", "F1", "跨项目指向", supersedes=victim["entry_id"])
    assert (await a.read_detail(victim["entry_id"]))["status"] == "active"

    first = await a.write("tasks", "T2", "一代")
    second = await a.write("tasks", "T2", "二代", supersedes=first["entry_id"])
    third = await a.write("tasks", "T2", "三代", supersedes=first["entry_id"])
    after = await a.read_detail(first["entry_id"])
    assert after["superseded_by"] == second["entry_id"]      # 不被第二次改写
    assert (await a.read_detail(third["entry_id"]))["status"] == "active"
    assert [r["id"] for r in await a.read(key="T2")] == [third["entry_id"], second["entry_id"]]

# ─── 只进不出 ──────────────────────────────────────

async def test_history_rows_survive(db):
    """被取代的条目仍在表里，read_all_for_ui 也带出来"""
    bb = await new_bb(db)
    old = await bb.write("tasks", "T1", "旧")
    await bb.write("tasks", "T1", "新", supersedes=old["entry_id"])
    view = await bb.read_all_for_ui()
    statuses = [e["status"] for e in view["tasks"]["entries"]]
    assert sorted(statuses) == ["active", "superseded"]

# ─── 写路径串行化 ──────────────────────────────────

async def test_concurrent_writes_are_serialized(db):
    """并发 write 全部落库，id 与 supersede 关系不错乱"""
    bb = await new_bb(db)
    results = await asyncio.gather(*[
        bb.write("facts", f"F{i}", f"并发 {i}") for i in range(12)
    ])
    assert len({r["entry_id"] for r in results}) == 12
    assert isinstance(bb._write_lock, asyncio.Lock)
    assert not bb._write_lock.locked()

# ─── read 的过滤与排序 ─────────────────────────────

async def test_status_none_reveals_superseded(db):
    """status=None 才不加该条件；block/key 为 None 时同样不加"""
    bb = await new_bb(db)
    old = await bb.write("tasks", "T1", "旧")
    await bb.write("tasks", "T1", "新", supersedes=old["entry_id"])
    await bb.write("facts", "F1", "另一块")
    assert len(await bb.read()) == 2                      # active：新 T1 + F1
    assert len(await bb.read(status=None)) == 3           # 含被取代的那条
    assert [r["key"] for r in await bb.read(block="tasks", status=None)] == ["T1", "T1"]
    assert [r["block"] for r in await bb.read(key="F1")] == ["facts"]

# ─── summary_for_context 是稳定文本 ─────────────────

# ─── read_all_for_ui ───────────────────────────────

async def test_ui_view_always_has_six_groups(db):
    """六键固定顺序，空分区也在，组内 id 倒序，无 detail"""
    bb = await new_bb(db)
    first = await bb.write("artifacts", "A1", "索引一")
    second = await bb.write("artifacts", "A2", "索引二")
    view = await bb.read_all_for_ui()
    assert list(view) == list(BLOCK_IDS)
    assert view["tasks"] == {"id": "tasks", "title": "任务", "icon": "📌", "entries": []}
    group = view["artifacts"]
    assert [e["id"] for e in group["entries"]] == [second["entry_id"], first["entry_id"]]
    assert "detail" not in group["entries"][0]

async def test_dirty_block_rows_are_dropped_not_fatal(db):
    """库里 block 名不在 BLOCKS 的脏行被丢掉，不抛异常"""
    bb = await new_bb(db)
    await db.execute(
        "INSERT INTO blackboard_entries (project_id, block, key, summary, status, created_at)"
        " VALUES (?, 'ghost', 'G', '脏数据', 'active', '2026-01-01')",
        (bb.project_id,),
    )
    await db.commit()
    await bb.write("tasks", "T1", "正常")
    view = await bb.read_all_for_ui()
    assert "ghost" not in view
    assert len(view["tasks"]["entries"]) == 1

# ─── 隔离边界只有 project_id ──────────────────────

async def test_projects_do_not_see_each_other(db):
    """另一个项目的实例读不到、也取不到别人的条目"""
    a = await new_bb(db)
    b = await new_bb(db)
    r = await a.write("tasks", "T1", "A 的条目")
    assert await b.read() == []
    assert await b.read_detail(r["entry_id"]) is None
    assert await b.summary_for_context() == ""
    assert all(e["project_id"] == a.project_id for e in (await a.read_all_for_ui())["tasks"]["entries"])

# ─── / 订阅与回调 ─────────────────────────

# ─── 一张表一个库，无缓存无恢复 ────────────────────

async def test_no_cache_read_hits_db_every_time(db):
    """内存不存分区，第二个实例立刻能看到第一个实例写的条目"""
    project = pid()
    a = Blackboard(project, db)
    await a.write("tasks", "T1", "s")
    b = Blackboard(project, db)
    assert [r["key"] for r in await b.read()] == ["T1"]
    assert not hasattr(a, "sections") and not hasattr(a, "_sections")

# ─── 身份只是字符串，无权限判定 ───────────────────

