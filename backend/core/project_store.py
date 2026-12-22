"""项目专属持久存储：目录、单项目数据库与内部日志。"""

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from backend.db.database import DATA_ROOT
from backend.db.project_database import ProjectDatabase

_PROJECT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


class ProjectStore:
    """一个项目自己的持久存储，不隐式连接全局 projects.db。"""

    def __init__(
        self,
        project_id: str,
        data_root: Optional[Path] = None,
        project_dir: Optional[Path] = None,
    ):
        if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
            raise ValueError("project_id 只能包含字母、数字、下划线与连字符（1~64 位）")
        self.project_id = project_id
        self.data_root = Path(data_root) if data_root is not None else DATA_ROOT
        self.project_dir = (
            Path(project_dir)
            if project_dir is not None
            else self.data_root / "projects" / project_id
        )
        self.db_path = self.project_dir / "project.db"
        self.workspace_dir = self.project_dir / "workspace"
        self.logs_dir = self.project_dir / "logs"
        self.manifest_path = self.project_dir / "manifest.json"
        self.db: Optional[ProjectDatabase] = None

    def _require_db(self) -> ProjectDatabase:
        if self.db is None:
            raise RuntimeError("项目数据库未打开")
        return self.db

    async def open(self, read_only: bool = False) -> "ProjectStore":
        """打开项目库；只读模式不会创建任何目录或文件。"""
        if self.db is not None:
            if self.db.read_only == read_only:
                return self
            await self.close()
        if read_only:
            if not self.db_path.is_file():
                raise FileNotFoundError(self.db_path)
            self.db = ProjectDatabase(self.db_path, read_only=True)
            await self.db.connect()
            return self
        for directory in (self.project_dir, self.workspace_dir, self.logs_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self.db = ProjectDatabase(self.db_path)
        await self.db.init_tables()
        return self

    async def initialize(
        self,
        *,
        name: str,
        description: str = "",
        status: str = "active",
        run_state: str = "working",
        started: bool = False,
        runtime_mode: str = "container",
        created_at: Optional[str] = None,
        updated_at: Optional[str] = None,
    ) -> dict:
        """初始化项目身份；已有项目行保持原值，不重置运行状态。"""
        await self.open()
        db = self._require_db()
        now = datetime.now().isoformat()
        created = created_at or now
        updated = updated_at or created
        await db.execute(
            """
            INSERT OR IGNORE INTO projects
            (id, name, description, status, started, runtime_mode, run_state,
             created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self.project_id,
                name,
                description or "",
                status,
                1 if started else 0,
                runtime_mode,
                run_state,
                created,
                updated,
            ),
        )
        await db.commit()
        project = await self.get_project()
        self._write_manifest(project)
        return project

    async def update_identity(
        self,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Optional[dict]:
        """更新项目名称或描述，并同步清单文件；项目不存在时返回 None。"""
        await self.open()
        project = await self.get_project()
        if project is None:
            return None
        if name is None and description is None:
            return project
        updates = []
        params = []
        if name is not None:
            updates.append("name = ?")
            params.append(name)
        if description is not None:
            updates.append("description = ?")
            params.append(description)
        updates.append("updated_at = ?")
        params.append(datetime.now().isoformat())
        params.append(self.project_id)
        await self._require_db().execute(
            f"UPDATE projects SET {', '.join(updates)} WHERE id = ?",
            tuple(params),
        )
        await self._require_db().commit()
        updated = await self.get_project()
        if updated is not None:
            self._write_manifest(updated)
        return updated

    def _write_manifest(self, project: dict) -> None:
        manifest = {
            "project_id": self.project_id,
            "name": project["name"],
            "created_at": project["created_at"],
        }
        temporary = self.project_dir / ".manifest.json.tmp"
        temporary.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(self.manifest_path)

    async def get_project(self) -> Optional[dict]:
        return await self._require_db().fetch_one(
            "SELECT * FROM projects WHERE id = ?", (self.project_id,)
        )

    def append_runtime_log(self, message: str) -> Path:
        """追加项目运行时日志；项目日志不依赖宿主通用日志文件。"""
        if not self.project_dir.is_dir():
            raise FileNotFoundError(self.project_dir)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        path = self.logs_dir / "runtime.log"
        timestamp = datetime.now().isoformat(timespec="microseconds")
        text = str(message).rstrip("\r\n")
        with path.open("a", encoding="utf-8") as stream:
            for line in text.splitlines() or [""]:
                stream.write(f"{timestamp} {line}\n")
        return path

    async def close(self):
        if self.db is not None:
            await self.db.close()
            self.db = None