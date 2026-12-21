"""
项目管理器 - 管理项目的生命周期
"""
import uuid
import shutil
from datetime import datetime
from typing import Optional
from pathlib import Path

from ..db.database import (
    Database,
    get_db,
    get_project_dir,
    get_project_sandbox_dir,
    get_project_memory_dir,
)


class ProjectManager:
    """项目管理器"""

    def __init__(self, db: Database):
        self.db = db
        self._current_project_id: Optional[str] = None

    @property
    def current_project_id(self) -> Optional[str]:
        """当前项目 ID"""
        return self._current_project_id

    @property
    def current_project_dir(self) -> Optional[Path]:
        """当前项目目录"""
        if self._current_project_id:
            return get_project_dir(self._current_project_id)
        return None

    @property
    def current_sandbox_dir(self) -> Optional[Path]:
        """当前项目沙箱目录"""
        if self._current_project_id:
            return get_project_sandbox_dir(self._current_project_id)
        return None

    async def create_project(
        self,
        name: str,
        description: str = "",
        leader_id_card: Optional[str] = None,
    ) -> dict:
        """
        创建项目的基础行与目录（不建岗位、不建运行时）。

        高层编排由 Controller.create_project() 负责：先生成 Leader，再创建本行、
        Leader 岗位并自动启动。这里保留低层语义，供测试与工具直接建行。

        Args:
            name: 项目名称
            description: 项目描述
            leader_id_card: 项目 Leader 的身份证号（可为空，低层建行时使用）

        Returns:
            完整项目行（SELECT *）
        """
        project_id = str(uuid.uuid4())[:8]  # 使用短 UUID
        now = datetime.now().isoformat()

        # 创建项目目录结构
        project_dir = get_project_dir(project_id)
        sandbox_dir = get_project_sandbox_dir(project_id)
        memory_dir = get_project_memory_dir(project_id)

        for d in [project_dir, sandbox_dir, memory_dir]:
            d.mkdir(parents=True, exist_ok=True)

        # 新建项目从 active 开始；started 由 Controller 在运行时起来后置 1
        await self.db.execute(
            """
            INSERT INTO projects
            (id, name, description, status, started, leader_id_card, leader_status,
             created_at, updated_at)
            VALUES (?, ?, ?, 'active', 0, ?, 'working', ?, ?)
            """,
            (project_id, name, description, leader_id_card, now, now),
        )
        await self.db.commit()

        print(f"[项目管理] 创建项目(active): {name} ({project_id})")

        return await self.get_project(project_id)

    async def create_containerized_project(
        self,
        project_id: str,
        name: str,
        description: str,
        leader_id_card: str,
    ) -> dict:
        """登记容器项目：项目数据在项目库，全局行只保留管理所需字段。"""
        now = datetime.now().isoformat()
        await self.db.execute(
            """
            INSERT INTO projects
            (id, name, description, status, started, leader_id_card, leader_status,
             runtime_mode, created_at, updated_at)
            VALUES (?, ?, ?, 'active', 0, ?, 'working', 'container', ?, ?)
            """,
            (project_id, name, description, leader_id_card, now, now),
        )
        await self.db.commit()
        return await self.get_project(project_id)

    async def get_project(self, project_id: str) -> Optional[dict]:
        """获取项目信息"""
        return await self.db.fetch_one(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        )

    async def list_projects(self, status: str = "working") -> list[dict]:
        """
        获取项目列表

        status:
        - "working"（默认）: 运行中的项目（仅 active）
        - "all": 全部
        - 其他具体状态值: 精确匹配
        """
        if status == "all":
            return await self.db.fetch_all(
                "SELECT * FROM projects ORDER BY updated_at DESC"
            )
        if status == "working":
            return await self.db.fetch_all(
                "SELECT * FROM projects WHERE status = 'active' "
                "ORDER BY updated_at DESC"
            )
        return await self.db.fetch_all(
            "SELECT * FROM projects WHERE status = ? ORDER BY updated_at DESC",
            (status,),
        )

    async def update_project(
        self,
        project_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Optional[dict]:
        """更新项目信息"""
        project = await self.get_project(project_id)
        if not project:
            return None

        updates = []
        params = []

        if name is not None:
            updates.append("name = ?")
            params.append(name)

        if description is not None:
            updates.append("description = ?")
            params.append(description)

        if not updates:
            return project

        updates.append("updated_at = ?")
        params.append(datetime.now().isoformat())
        params.append(project_id)

        sql = f"UPDATE projects SET {', '.join(updates)} WHERE id = ?"
        await self.db.execute(sql, tuple(params))
        await self.db.commit()

        return await self.get_project(project_id)

    async def delete_project(self, project_id: str) -> bool:
        """
        删除项目（包括目录和数据库记录）

        Args:
            project_id: 项目 ID

        Returns:
            是否删除成功
        """
        project = await self.get_project(project_id)
        if not project:
            return False

        # 如果是当前项目，清除当前项目
        if self._current_project_id == project_id:
            self._current_project_id = None

        # 销毁沙箱容器
        try:
            from .sandbox_runtime import SandboxRuntime
            sandbox_dir = get_project_sandbox_dir(project_id)
            sandbox = SandboxRuntime(project_id, sandbox_dir)
            await sandbox.destroy()
            print(f"[项目管理] 沙箱容器已销毁: {project_id}")
        except Exception as e:
            print(f"[项目管理] 沙箱销毁警告: {e}")

        # 删除数据库记录（级联删除相关数据）
        await self.db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        await self.db.commit()

        # 删除项目目录
        project_dir = get_project_dir(project_id)
        if project_dir.exists():
            shutil.rmtree(project_dir)
            print(f"[项目管理] 删除项目目录: {project_dir}")

        print(f"[项目管理] 删除项目: {project['name']} ({project_id})")
        return True

    async def switch_project(self, project_id: str) -> Optional[dict]:
        """
        切换当前项目

        Args:
            project_id: 项目 ID

        Returns:
            项目信息字典，如果项目不存在返回 None
        """
        project = await self.get_project(project_id)
        if not project:
            return None

        self._current_project_id = project_id
        print(f"[项目管理] 切换到项目: {project['name']} ({project_id})")

        return project

    async def archive_project(self, project_id: str) -> Optional[dict]:
        """归档项目（同时标记为未启动、Leader 运行状态 stopped）"""
        project = await self.update_project_status(project_id, "archived")
        if project:
            project = await self.update_project_started(project_id, False)
            project = await self.update_leader_status(project_id, "stopped")
        return project

    async def restore_project(self, project_id: str) -> Optional[dict]:
        """恢复已归档的项目"""
        return await self.update_project_status(project_id, "active")

    async def update_project_status(
        self, project_id: str, status: str
    ) -> Optional[dict]:
        """更新项目状态"""
        project = await self.get_project(project_id)
        if not project:
            return None

        await self.db.execute(
            "UPDATE projects SET status = ?, updated_at = ? WHERE id = ?",
            (status, datetime.now().isoformat(), project_id),
        )
        await self.db.commit()

        return await self.get_project(project_id)

    async def update_leader_status(
        self, project_id: str, status: str
    ) -> Optional[dict]:
        """更新 Leader 运行状态（状态集合的实现入口）"""
        project = await self.get_project(project_id)
        if not project:
            return None

        await self.db.execute(
            "UPDATE projects SET leader_status = ?, updated_at = ? WHERE id = ?",
            (status, datetime.now().isoformat(), project_id),
        )
        await self.db.commit()

        return await self.get_project(project_id)

    async def update_project_started(
        self, project_id: str, started: bool
    ) -> Optional[dict]:
        """更新项目启动状态（1=正在运行, 0=已停止）"""
        project = await self.get_project(project_id)
        if not project:
            return None

        await self.db.execute(
            "UPDATE projects SET started = ?, updated_at = ? WHERE id = ?",
            (1 if started else 0, datetime.now().isoformat(), project_id),
        )
        await self.db.commit()

        return await self.get_project(project_id)

    async def save_conversation(
        self,
        project_id: str,
        role: str,
        content: str,
        agent_id: Optional[str] = None,
        metadata: Optional[dict] = None,
        conversation_id: Optional[str] = None,
    ) -> str:
        """保存对话记录；传入 conversation_id 时沿用内存消息的 id，刷新后仍能对应。"""
        import json

        msg_id = conversation_id or str(uuid.uuid4())
        metadata_json = json.dumps(metadata) if metadata else None

        await self.db.execute(
            """
            INSERT INTO conversations (id, project_id, agent_id, role, content, metadata, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                msg_id,
                project_id,
                agent_id,
                role,
                content,
                metadata_json,
                datetime.now().isoformat(),
            ),
        )
        await self.db.commit()

        return msg_id

    async def get_conversations(
        self, project_id: str, limit: int = 100
    ) -> list[dict]:
        """获取对话历史"""
        return await self.db.fetch_all(
            """
            SELECT * FROM conversations
            WHERE project_id = ?
            ORDER BY created_at ASC
            LIMIT ?
            """,
            (project_id, limit),
        )

    async def save_tool_call(
        self,
        project_id: str,
        agent_id: str,
        tool_name: str,
        input_data: dict,
        output: str,
        success: bool,
        duration_ms: int,
    ) -> str:
        """保存工具调用记录"""
        import json

        call_id = str(uuid.uuid4())

        await self.db.execute(
            """
            INSERT INTO tool_calls (id, project_id, agent_id, tool_name, input, output, success, duration_ms, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                call_id,
                project_id,
                agent_id,
                tool_name,
                json.dumps(input_data),
                output,
                success,
                duration_ms,
                datetime.now().isoformat(),
            ),
        )
        await self.db.commit()

        return call_id

    async def get_tool_calls(
        self, project_id: str, limit: int = 100
    ) -> list[dict]:
        """获取工具调用记录"""
        return await self.db.fetch_all(
            """
            SELECT * FROM tool_calls
            WHERE project_id = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (project_id, limit),
        )


# 全局项目管理器实例
_project_manager: Optional[ProjectManager] = None


async def get_project_manager() -> ProjectManager:
    """获取全局项目管理器实例"""
    global _project_manager
    if _project_manager is None:
        db = await get_db()
        _project_manager = ProjectManager(db)
    return _project_manager
