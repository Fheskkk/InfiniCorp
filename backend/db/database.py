"""
数据库模块 - 管理 SQLite 数据库和数据目录结构
"""
import os
import aiosqlite
from pathlib import Path
from typing import Optional

# 数据目录根路径
DATA_ROOT = Path(os.getenv("INFINICORP_DATA_ROOT", Path.home() / "infinicorp_data"))

# 数据库文件路径
DB_PATH = DATA_ROOT / "projects.db"

# 项目目录
PROJECTS_DIR = DATA_ROOT / "projects"


def init_data_directories():
    """初始化数据目录结构"""
    for directory in (DATA_ROOT, PROJECTS_DIR):
        directory.mkdir(parents=True, exist_ok=True)
    print(f"[数据目录] 初始化完成: {DATA_ROOT}")


def get_project_dir(project_id: str) -> Path:
    """获取项目目录路径"""
    return PROJECTS_DIR / project_id


def get_project_sandbox_dir(project_id: str) -> Path:
    """获取项目工作区目录路径"""
    return get_project_dir(project_id) / "workspace"


class Database:
    """SQLite 数据库管理类"""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = db_path or DB_PATH
        self._connection: Optional[aiosqlite.Connection] = None

    async def connect(self):
        """连接数据库"""
        if self._connection is None:
            self._connection = await aiosqlite.connect(str(self.db_path))
            self._connection.row_factory = aiosqlite.Row
            await self._connection.execute("PRAGMA foreign_keys = ON")
            print(f"[数据库] 连接成功: {self.db_path}")

    async def close(self):
        """关闭数据库连接"""
        if self._connection:
            await self._connection.close()
            self._connection = None

    async def init_tables(self):
        """初始化数据库表结构"""
        await self.connect()

        # 项目/公司表
        # status: active(运行中) / completed(用户明确关闭) / archived(用户停止或归档)
        # started: 0=未启动, 1=运行时正在运行（持久化，服务重启后仍可区分）
        # run_state: working / waiting_user / paused / budget_exhausted / stopped / completed
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT,
                status TEXT DEFAULT 'active',
                started INTEGER DEFAULT 0,
                runtime_mode TEXT DEFAULT 'host',
                run_state TEXT DEFAULT 'working',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 对话历史表
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                metadata TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)

        # 黑板条目表（append-only 条目流）
        # 只进不出：更新 = 插入新行 + 把旧行 status 标记为 'superseded'，历史永不删。
        # visibility: project / delivery / platform
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS blackboard_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                block TEXT NOT NULL,
                key TEXT NOT NULL,
                summary TEXT NOT NULL,
                detail TEXT DEFAULT '',
                status TEXT DEFAULT 'active',
                superseded_by INTEGER,
                source TEXT DEFAULT '',
                visibility TEXT NOT NULL DEFAULT 'project',
                created_at TEXT NOT NULL
            )
        """)
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_bb_project_block "
            "ON blackboard_entries(project_id, block, status)"
        )
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_bb_project_key "
            "ON blackboard_entries(project_id, key, status)"
        )

        # 活动日志（只追加）：actor: user / program / model / system
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS activity_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                type TEXT NOT NULL,
                action TEXT NOT NULL DEFAULT '',
                result TEXT NOT NULL DEFAULT 'info',
                task_id TEXT,
                detail TEXT NOT NULL DEFAULT '{}',
                actor TEXT NOT NULL DEFAULT 'system',
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_activity_project_time "
            "ON activity_log(project_id, occurred_at, id)"
        )

        # 统一模型执行记录：协调步骤与任务步骤共用同一状态集合。
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS work_executions (
                execution_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'coordinator',
                trigger_type TEXT NOT NULL,
                trigger_event_id TEXT NOT NULL,
                task_id TEXT,
                status TEXT NOT NULL DEFAULT 'queued',
                input_text TEXT NOT NULL DEFAULT '',
                output_text TEXT NOT NULL DEFAULT '',
                error TEXT,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_work_executions_project_status "
            "ON work_executions(project_id, status, created_at, execution_id)"
        )
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_work_executions_task "
            "ON work_executions(project_id, task_id, created_at)"
        )

        # 事件队列与投影：运行时事件先落库，再由黑板程序调度执行
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS runtime_events (
                event_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                type TEXT NOT NULL,
                payload TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                attempt_count INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                processed_at TEXT,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_runtime_events_project_status "
            "ON runtime_events(project_id, status, created_at, event_id)"
        )

        # 每日模型调用预算：每个项目每天一行，互不影响
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS project_budgets (
                project_id TEXT NOT NULL,
                date TEXT NOT NULL,
                used INTEGER NOT NULL DEFAULT 0,
                limit_value INTEGER NOT NULL DEFAULT 10000,
                rollover_done INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (project_id, date),
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)

        # 项目资源（宿主模式与容器模式共用同一表结构）
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS project_resources (
                project_id TEXT NOT NULL,
                env_key TEXT NOT NULL,
                value TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                position INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (project_id, env_key),
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)

        # 工具调用记录表
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS tool_calls (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                execution_id TEXT,
                tool_name TEXT NOT NULL,
                input TEXT,
                output TEXT,
                success BOOLEAN,
                duration_ms INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)

        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_conversations_project ON conversations(project_id)"
        )
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_tool_calls_project ON tool_calls(project_id)"
        )

        await self._connection.commit()
        print("[数据库] 表结构初始化完成")

    @property
    def connection(self) -> aiosqlite.Connection:
        if self._connection is None:
            raise RuntimeError("数据库未连接，请先调用 connect()")
        return self._connection

    async def execute(self, sql: str, params: tuple = ()) -> aiosqlite.Cursor:
        return await self.connection.execute(sql, params)

    async def fetch_one(self, sql: str, params: tuple = ()) -> Optional[dict]:
        cursor = await self.connection.execute(sql, params)
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def fetch_all(self, sql: str, params: tuple = ()) -> list[dict]:
        cursor = await self.connection.execute(sql, params)
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def commit(self):
        await self.connection.commit()


# 全局数据库实例
_db: Optional[Database] = None


async def get_db() -> Database:
    """获取全局数据库实例"""
    global _db
    if _db is None:
        _db = Database()
        await _db.connect()
        await _db.init_tables()
    return _db


async def close_db():
    """关闭全局数据库连接"""
    global _db
    if _db:
        await _db.close()
        _db = None


# ─── 退出收尾 ──────────────────────────────────────────────

_teardown_hook_installed = False


def close_db_sync() -> bool:
    """没有事件循环时的收尾：只把 aiosqlite 的工作线程放出来，返回是否真有连接可放"""
    global _db
    db, _db = _db, None
    if db is None or db._connection is None:
        return False
    connection, db._connection = db._connection, None
    connection.stop()
    return True


def _register_teardown_hook() -> None:
    global _teardown_hook_installed
    if _teardown_hook_installed:
        return
    _teardown_hook_installed = True
    import threading

    register = getattr(threading, "_register_atexit", None)
    if register is not None:
        register(close_db_sync)


_register_teardown_hook()