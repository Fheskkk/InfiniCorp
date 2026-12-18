"""项目级 SQLite 数据库。

全局 Database 的表结构在项目库中只保存一个项目的数据；全局人才库与
管理记录仍由 backend.db.database.Database 持有。这里增加项目自治所需的
持久事件与存储版本，不提供任何跨项目查询入口。
"""

from pathlib import Path

import aiosqlite

from backend.db.database import Database

PROJECT_SCHEMA_REVISION = 2


class ProjectDatabase(Database):
    """单个项目的数据库连接，可选 SQLite 只读模式。"""

    def __init__(self, db_path: Path, read_only: bool = False):
        super().__init__(Path(db_path))
        self.read_only = read_only

    async def connect(self):
        if self._connection is not None:
            return
        if self.read_only:
            if not self.db_path.is_file():
                raise FileNotFoundError(self.db_path)
            uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
            self._connection = await aiosqlite.connect(uri, uri=True)
            self._connection.row_factory = aiosqlite.Row
            await self._connection.execute("PRAGMA foreign_keys = ON")
            await self._connection.execute("PRAGMA query_only = ON")
            return
        await super().connect()
        await self._connection.execute("PRAGMA busy_timeout = 5000")
        await self._connection.execute("PRAGMA journal_mode = WAL")

    async def init_tables(self):
        """初始化单项目业务表及自治运行所需的扩展表。"""
        if self.read_only:
            raise sqlite3_readonly_error()
        await super().init_tables()
        await self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS project_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        await self._connection.execute(
            """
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
            """
        )
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_runtime_events_project_status "
            "ON runtime_events(project_id, status, created_at, event_id)"
        )
        await self._connection.execute(
            """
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
            """
        )
        await self._connection.execute(
            "INSERT OR REPLACE INTO project_meta(key, value) VALUES ('schema_version', ?)",
            (str(PROJECT_SCHEMA_REVISION),),
        )
        await self._connection.commit()


def sqlite3_readonly_error() -> Exception:
    """延迟构造标准只读异常，避免在模块导入时初始化任何数据库。"""
    import sqlite3

    return sqlite3.OperationalError("attempt to write a readonly database")
