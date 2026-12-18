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
GLOBAL_KNOWLEDGE_DIR = DATA_ROOT / "global_knowledge"


def init_data_directories():
    """初始化数据目录结构"""
    directories = [
        DATA_ROOT,
        PROJECTS_DIR,
        GLOBAL_KNOWLEDGE_DIR,
        GLOBAL_KNOWLEDGE_DIR / "skills",
        GLOBAL_KNOWLEDGE_DIR / "memories",
    ]
    for d in directories:
        d.mkdir(parents=True, exist_ok=True)
    print(f"[数据目录] 初始化完成: {DATA_ROOT}")


def get_project_dir(project_id: str) -> Path:
    """获取项目目录路径"""
    return PROJECTS_DIR / project_id


def get_project_sandbox_dir(project_id: str) -> Path:
    """获取项目沙箱目录路径"""
    return get_project_dir(project_id) / "sandbox"


def get_project_memory_dir(project_id: str) -> Path:
    """获取项目记忆目录路径"""
    return get_project_dir(project_id) / "project_memory"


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
            # 启用外键约束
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

        # 项目表
        # status: active(运行中) / completed(Leader 自评完成) / archived(用户停止或归档)
        # started: 0=未启动, 1=运行时正在运行（持久化，服务重启后仍可区分）
        # leader_id_card: 本项目 Leader 的身份证号（创建时写入，重启后不变）
        # leader_status: Leader 运行状态（使用，只用到 working）
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT,
                status TEXT DEFAULT 'active',
                started INTEGER DEFAULT 0,
                leader_id_card TEXT,
                leader_status TEXT DEFAULT 'working',
                runtime_mode TEXT DEFAULT 'host',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 智能体人才库表（每个智能体是独立数字员工，身份证号唯一）
        # card_front/card_back/resume 均为 JSON 字符串
        # origin: 'template'(模板生成) 或 'cloned:{源身份证号}'(从沙箱复制)
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS agents (
                id_card TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                name_lang TEXT DEFAULT 'zh',
                avatar TEXT DEFAULT '🤖',
                system_prompt TEXT NOT NULL,
                recommended_model TEXT,
                card_front TEXT,
                card_back TEXT,
                resume TEXT,
                origin TEXT DEFAULT 'template',
                responsibilities TEXT DEFAULT '[]',
                is_leader INTEGER DEFAULT 0,
                is_creator INTEGER DEFAULT 0,
                is_creator_generated INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 项目岗位表（用户组队：岗位框架 + 分配的智能体）
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS project_positions (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                title TEXT NOT NULL,
                responsibility TEXT DEFAULT '',
                preset INTEGER DEFAULT 0,
                is_leader INTEGER DEFAULT 0,
                assigned_agent_card TEXT,
                position_order INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)

        # 对话历史表
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                agent_id TEXT,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                metadata TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)

        # 黑板条目表（黑板中心架构：append-only 条目流）
        # 只进不出：更新 = 插入新行 + 把旧行 status 标记为 'superseded'，历史永不删。
        # summary/detail 分层：组装上下文只带 summary，detail 按 id 单独取。
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS blackboard_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                block TEXT NOT NULL,          -- 六选一: tasks|facts|artifacts|failures|claims|delivery
                key TEXT NOT NULL,            -- 条目主题键，如 "HEALTH-方案"
                summary TEXT NOT NULL,        -- 一句话摘要（组装上下文时只带这个）
                detail TEXT DEFAULT '',       -- 全文细节（按需读取）
                status TEXT DEFAULT 'active', -- active | superseded
                superseded_by INTEGER,        -- 被哪条新条目取代
                source TEXT DEFAULT '',       -- 写入者标识，如 agent id_card 或 "user"/"system"
                visibility TEXT NOT NULL DEFAULT 'project', -- project|delivery|agent_private|platform
                owner_agent_id TEXT,
                created_at TEXT NOT NULL
            )
        """)
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_bb_project_block "
            "ON blackboard_entries(project_id, block, status)"
        )

        # 活动日志（只追加；字段约定见，先写入用户消息、创建轮次、重新开启等事件）
        # detail 为 JSON 字符串；occurred_at 为本地时间 YYYY-MM-DDTHH:MM:SS.ffffff
        # actor 记录操作者（leader / user / system），字段契约允许附加字段
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS activity_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                type TEXT NOT NULL,
                position_id TEXT,
                agent_id TEXT,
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

        # 项目任务清单：由 Leader 创建 / 更新，用户只读
        # status: pending / in_progress / done / failed / cancelled
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                assignee_id_card TEXT,
                position_id TEXT,
                failure_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_project_time "
            "ON tasks(project_id, created_at, id)"
        )

        # 任务执行尝试：每次派发 / 重试产生一行，产出独立保存、互不覆盖
        # status: running / success / failed / cancelled
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS task_attempts (
                attempt_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                attempt INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'running',
                started_at TEXT NOT NULL,
                finished_at TEXT,
                output TEXT NOT NULL DEFAULT '',
                error TEXT,
                failure_count INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_attempts_task "
            "ON task_attempts(task_id, attempt)"
        )
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_attempts_project_agent_status "
            "ON task_attempts(project_id, agent_id, status)"
        )

        # 统一 Agent 执行记录：Leader 与成员使用同一状态集合。
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS agent_executions (
                execution_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                trigger_event_id TEXT NOT NULL,
                trigger_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                input_text TEXT NOT NULL DEFAULT '',
                output_text TEXT NOT NULL DEFAULT '',
                error TEXT,
                growth_status TEXT,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_executions_project_status "
            "ON agent_executions(project_id, status, created_at, execution_id)"
        )

        # Agent 个人提示词版本：项目内成长，不改人才库原版。
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS agent_prompt_versions (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                content TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                source_execution_id TEXT NOT NULL,
                base_version INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(project_id, agent_id, version),
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_prompt_versions_agent "
            "ON agent_prompt_versions(project_id, agent_id, status, version)"
        )

        # 每日模型调用预算：每个项目每天一行，互不影响
        # limit_value 对应接口里的 limit；date 为服务器本地自然日 YYYY-MM-DD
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

        # 工具调用记录表
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS tool_calls (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                input TEXT,
                output TEXT,
                success BOOLEAN,
                duration_ms INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            )
        """)

        # 全局技能表
        # agent_id 存智能体身份证号；project_id: NULL=人才库基线(冻结)，非NULL=某项目内成长
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS skills (
                id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                project_id TEXT,
                name TEXT NOT NULL,
                description TEXT,
                content TEXT NOT NULL,
                category TEXT,
                confidence REAL DEFAULT 0.5,
                source_projects TEXT,
                usage_count INTEGER DEFAULT 0,
                success_count INTEGER DEFAULT 0,
                version INTEGER NOT NULL DEFAULT 1,
                source_execution_id TEXT DEFAULT '',
                base_version INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 全局记忆表
        # agent_id 存智能体身份证号；project_id: NULL=人才库基线(冻结)，非NULL=某项目内成长
        await self._connection.execute("""
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                project_id TEXT,
                category TEXT NOT NULL,
                content TEXT NOT NULL,
                importance REAL DEFAULT 0.5,
                access_count INTEGER DEFAULT 0,
                source TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_accessed TIMESTAMP
            )
        """)

        # 创建索引
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_conversations_project ON conversations(project_id)"
        )
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_tool_calls_project ON tool_calls(project_id)"
        )
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_skills_agent ON skills(agent_id)"
        )
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_agent ON memories(agent_id)"
        )
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_skills_agent_project "
            "ON skills(agent_id, project_id)"
        )
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_agent_project "
            "ON memories(agent_id, project_id)"
        )
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_positions_project ON project_positions(project_id)"
        )

        await self._connection.commit()

        print("[数据库] 表结构初始化完成")

    @property
    def connection(self) -> aiosqlite.Connection:
        """获取数据库连接"""
        if self._connection is None:
            raise RuntimeError("数据库未连接，请先调用 connect()")
        return self._connection

    async def execute(self, sql: str, params: tuple = ()) -> aiosqlite.Cursor:
        """执行 SQL 语句"""
        return await self.connection.execute(sql, params)

    async def fetch_one(self, sql: str, params: tuple = ()) -> Optional[dict]:
        """查询单条记录"""
        cursor = await self.connection.execute(sql, params)
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def fetch_all(self, sql: str, params: tuple = ()) -> list[dict]:
        """查询多条记录"""
        cursor = await self.connection.execute(sql, params)
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def commit(self):
        """提交事务"""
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
# 整块追加在文件末尾、且 threading 只在函数内导入：保持前面的代码位置稳定。

_teardown_hook_installed = False


def close_db_sync() -> bool:
    """没有事件循环时的收尾：只把 aiosqlite 的工作线程放出来，返回是否真有连接可放

    `Connection.stop()` 是同步的：它往线程自己的队列尾部投一个"关 sqlite3 连接并退出"
    的任务，排在前面的语句照常跑完，所以不要求当前有可用的事件循环。
    """
    global _db
    db, _db = _db, None
    if db is None or db._connection is None:
        return False
    connection, db._connection = db._connection, None
    connection.stop()
    return True


def _register_teardown_hook() -> None:
    """把 close_db_sync 挂到"join 非守护线程之前"执行的钩子表上

    atexit 挂不住：CPython 先跑 `threading._shutdown()`（join），之后才跑 atexit，
    被阻塞的工作线程一挡，atexit 回调永远轮不到（3.11.15 / 3.13.13 实测退 124）。
    `threading._register_atexit` 是 CPython 私有 API（`concurrent.futures` 自用），
    它哪天消失时 getattr 拿到 None ⇒ 退回原来的挂死，不会退成崩溃。这是已知限制。
    """
    global _teardown_hook_installed
    if _teardown_hook_installed:
        return
    _teardown_hook_installed = True
    import threading

    register = getattr(threading, "_register_atexit", None)
    if register is not None:
        register(close_db_sync)


_register_teardown_hook()
