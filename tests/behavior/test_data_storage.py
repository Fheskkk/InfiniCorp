"""数据目录与全局 SQLite

断言一律取自 backend/db/database.py 的实际行为（含子进程验证导入期求值的默认值）。
"""
import os
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from backend.db import database as dm

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parent.parent.parent

def new_pid() -> str:
    return f"s001-{uuid.uuid4().hex[:6]}"

async def table_names(db) -> list[str]:
    rows = await db.fetch_all(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )
    return sorted(r["name"] for r in rows)

def run_python(code: str, env_overrides: dict | None = None, drop: tuple = ()) -> str:
    """在干净子进程里跑一段代码（DATA_ROOT 是导入期求值，只能这么验）"""
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(env_overrides or {})
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()

# ─── DATA_ROOT 的默认值与冻结时机 ────────────────────

def test_default_data_root_is_home_not_repo():
    """不设环境变量时默认是 ~/infinicorp_data（仓库外）"""
    out = run_python(
        "from pathlib import Path;"
        "from backend.db.database import DATA_ROOT;"
        "print(DATA_ROOT == Path.home() / 'infinicorp_data', DATA_ROOT)",
        drop=("INFINICORP_DATA_ROOT",),
    )
    assert out.startswith("True"), out
    assert "infinicorp_data" in out
    # README/architecture 宣称的"仓库内 data/"与代码不符
    assert str(ROOT / "data") not in out

def test_env_var_redirects_root_but_is_frozen_at_import(data_root):
    """INFINICORP_DATA_ROOT 决定根目录；导入后改环境变量无效"""
    assert dm.DATA_ROOT == data_root            # conftest 抢在 import 前设好了
    original = os.environ.get("INFINICORP_DATA_ROOT")
    try:
        os.environ["INFINICORP_DATA_ROOT"] = "/tmp/late-change-must-not-matter"
        assert dm.DATA_ROOT == data_root        # 模块常量已冻结
    finally:
        os.environ["INFINICORP_DATA_ROOT"] = original
    out = run_python(
        "from backend.db.database import DATA_ROOT; print(DATA_ROOT)",
        {"INFINICORP_DATA_ROOT": "/tmp/explicit-root"},
    )
    assert out == "/tmp/explicit-root"

# ─── 派生常量与公开名字 ──────────────────────────────

# ─── init_data_directories 是同步函数 ────────────────

# ─── 项目路径函数是纯派生 ────────────────────────────

# ─── 十二张表 ───────────────────────────────────────

# ─── blackboard_entries 列契约 ──────────────────────

# ─── 黑板无外键 ─────────────────────────────────────

# ─── 级联只盖住另外 6 张表 ───────────────────────────

# ─── projects 的列 ──────────────────────────────────

# ─── 连接生命周期 ──────────────────────────────────

# ─── init_tables 幂等 + 当前初始结构 ─────────────────

async def test_init_tables_creates_current_schema_idempotently(tmp_path):
    """新库初始化直接包含当前完整表结构；重复初始化不报错、不重复改动结构"""
    path = tmp_path / "current.db"
    db = dm.Database(path)
    await db.init_tables()
    tables = await table_names(db)
    expected_tables = {
        "projects", "conversations", "blackboard_entries", "activity_log",
        "work_executions", "runtime_events", "project_budgets",
        "project_resources", "tool_calls",
    }
    assert expected_tables <= set(tables), tables
    for removed in ("agents", "project_positions", "tasks", "task_attempts",
                    "agent_executions", "skills", "memories", "agent_prompt_versions"):
        assert removed not in tables, removed
    expected_columns = {
        "projects": {"started", "runtime_mode", "run_state"},
        "work_executions": {"kind", "trigger_type", "trigger_event_id", "task_id", "status"},
        "project_budgets": {"rollover_done"},
        "activity_log": {"actor", "task_id"},
        "blackboard_entries": {"visibility", "source", "key", "detail"},
        "tool_calls": {"execution_id", "tool_name"},
    }
    for table, columns in expected_columns.items():
        cols = {c["name"] for c in await db.fetch_all(f"PRAGMA table_info({table})")}
        assert columns <= cols, (table, cols)
    for table, absent in (("projects", "leader_id_card"), ("activity_log", "agent_id"),
                          ("blackboard_entries", "owner_agent_id"), ("conversations", "agent_id")):
        cols = {c["name"] for c in await db.fetch_all(f"PRAGMA table_info({table})")}
        assert absent not in cols, (table, absent)
    before = len(await db.fetch_all("SELECT 1 FROM sqlite_master"))
    await db.init_tables()
    assert len(await db.fetch_all("SELECT 1 FROM sqlite_master")) == before
    await db.close()

# ─── 进程级单例 ────────────────────────────────────

# ─── 退出收尾 ──────────────────────────────────────

def run_child(code: str, env_extra: dict, timeout: int = 30) -> subprocess.CompletedProcess:
    """子进程探针：继承会话环境再覆盖，cwd 在仓库根（backend 因此可导入）"""
    env = dict(os.environ)
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=timeout,
    )

def registered_teardowns() -> list:
    """摊平 join-之前那张私有钩子表：3.11 存 `functools.partial`（原函数在 `.func`），
    3.13 存 `lambda: func(*arg, **kwargs)`（原函数在闭包 cell 里）—— 两种形态都要认，
    这是已知限制：私有 API 的**存储形状**已经在一个 minor 版本里换过一次。"""
    import threading

    out = []
    for call in getattr(threading, "_threading_atexits", []):
        out.append(getattr(call, "func", None))
        for cell in getattr(call, "__closure__", None) or ():
            try:
                out.append(cell.cell_contents)
            except ValueError:
                pass
    return [x for x in out if callable(x)]

def test_a_never_closed_singleton_still_exits_and_keeps_its_committed_rows(tmp_path):
    """绕开 lifespan 的入口不 close 也能退（修复证据），而钩子收线程不丢已提交的写"""
    code = "\n".join((
        "import asyncio",
        "from backend.db import database as d",
        "async def main():",
        "    d.init_data_directories()",
        "    db = await d.get_db()",
        "    await db.execute('CREATE TABLE s001_exit(x INTEGER)')",
        "    await db.execute('INSERT INTO s001_exit VALUES (7)')",
        "    await db.commit()",
        "    thread = db._connection._thread",
        "    print('daemon=%s installed=%s' % (thread.daemon, d._teardown_hook_installed))",
        "    print('MAIN-DONE')",
        "asyncio.run(main())",
    ))
    res = run_child(code, {"INFINICORP_DATA_ROOT": str(tmp_path)})
    assert res.returncode == 0, res.stderr
    assert "daemon=False installed=True" in res.stdout
    assert "MAIN-DONE" in res.stdout, res.stdout
    assert "Exception in thread" not in res.stderr, res.stderr

    rows = sqlite3.connect(tmp_path / "projects.db").execute("SELECT x FROM s001_exit").fetchall()
    assert rows == [(7,)], "同步收尾把已提交的数据弄丢了"

# ─── 收尾：确保这条会话没留下脏数据 ─────────────────────────

