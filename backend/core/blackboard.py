"""黑板（Blackboard）—— append-only 条目流，落 SQLite 持久化

「黑板中心架构」的通信地基：每个项目一个 Blackboard 实例，隔离边界是 project_id。
黑板不再是"若干可覆盖的分区字符串"，而是一条只增不减的条目流（entries），
所有条目落库到 blackboard_entries 表。

三条铁律（在代码中强制执行）：
  1. 只进不出：没有 UPDATE content、没有 DELETE。更新 = 插入一条新行 + 把旧行
     status 标记为 'superseded'（唯一允许的 UPDATE 只有 status + superseded_by
     两个字段）。历史永不删除。
  2. 黑板不放文件本体：artifacts 分区只放文件路径索引，不放代码/文件正文
     （靠 bb_write 工具描述与本模块 docstring 约束，不做代码强制）。
  3. Summary / Detail 分层：读接口默认只返回一句话 summary；全文 detail 按
     条目 id 单独读取。

八个 block（分区）：
  prompts 提示词 📝 / tasks 任务 📌 / outputs 模型输出 💬 / facts 结论 🧠 /
  artifacts 产物 📦 / failures 失败 ⚠️ / claims 认领 🙋 / delivery 交付 ✅
"""

import asyncio
from datetime import datetime
from typing import Callable, Optional


# ─── 八个 block 的中文标题 / 图标元数据（唯一一份常量）──────────
BLOCKS: dict[str, dict] = {
    "prompts":   {"title": "提示词", "icon": "📝"},
    "tasks":     {"title": "任务", "icon": "📌"},
    "outputs":   {"title": "模型输出", "icon": "💬"},
    "facts":     {"title": "结论", "icon": "🧠"},
    "artifacts": {"title": "产物", "icon": "📦"},
    "failures":  {"title": "失败", "icon": "⚠️"},
    "claims":    {"title": "认领", "icon": "🙋"},
    "delivery":  {"title": "交付", "icon": "✅"},
}

# 合法 block 枚举（供校验与工具 schema 引用）
BLOCK_IDS: tuple[str, ...] = tuple(BLOCKS.keys())

# read() 返回的元数据列（不含 detail —— summary/detail 分层）
_META_COLUMNS = (
    "id, project_id, block, key, summary, status, superseded_by, source, "
    "visibility, created_at"
)
_VISIBILITY_IDS = ("project", "delivery", "platform")


class Blackboard:
    """
    项目级黑板：append-only 条目流。

    - per-project 实例化：构造参数 project_id + 数据库管理器（backend.db.database.Database）
    - 项目内所有步骤对所有 block 可读写（隔离边界是项目本身）
    - 写入串行化（asyncio.Lock），保证"插入新行 + 标记旧行 superseded"这对操作原子完成
    """

    def __init__(self, project_id: str, db):
        """
        Args:
            project_id: 项目 ID（隔离边界）
            db: 数据库管理器实例（需提供 execute/fetch_one/fetch_all/commit）
        """
        self.project_id = project_id
        self.db = db
        self._subscribers: list[Callable] = []
        self._write_lock = asyncio.Lock()

    # ─── 写入（只进不出）──────────────────────────────────────

    async def write(
        self,
        block: str,
        key: str,
        summary: str,
        detail: str = "",
        source: str = "",
        supersedes: Optional[int] = None,
        visibility: str = "project",
    ) -> dict:
        """
        向黑板写入一条新条目（append-only）。

        铁律一：只进不出。本方法永远是 INSERT 一条新行；若指定 supersedes（旧条目 id），
        则把那条旧行标记为 'superseded' 并记录 superseded_by=新条目 id —— 这是本系统
        唯一允许的 UPDATE（只动 status + superseded_by，绝不改 content，绝不 DELETE）。

        铁律二：黑板不放文件本体。artifacts 分区只写文件路径索引（如 "src/main.py 已实现登录"），
        不要把代码或文件正文塞进 detail。

        Args:
            block: 六选一（tasks|facts|artifacts|failures|claims|delivery）
            key: 条目主题键，如 "HEALTH-方案"
            summary: 一句话摘要（组装上下文时只带这个）
            detail: 全文细节（按需读取，默认空）
            source: 写入者标识（"user" / "program" / "model" / "system"）
            supersedes: 若本条是对某旧条目的更新，传旧条目 id，旧条目将被标记 superseded

        Returns:
            {"entry_id": int, "entry": {...元数据...}}
        """
        if block not in BLOCKS:
            raise ValueError(
                f"非法 block: {block!r}，合法值为 {BLOCK_IDS}"
            )
        if visibility not in _VISIBILITY_IDS:
            raise ValueError("非法可见范围")
        if visibility == "platform" and source not in ("system", "program", "platform"):
            raise ValueError("只有系统或程序可以写平台条目")

        created_at = datetime.now().isoformat()
        async with self._write_lock:
            cursor = await self.db.execute(
                """
                INSERT INTO blackboard_entries
                    (project_id, block, key, summary, detail, status, source,
                     visibility, created_at)
                VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?)
                """,
                (
                    self.project_id, block, key, summary, detail, source,
                    visibility, created_at,
                ),
            )
            entry_id = cursor.lastrowid

            if supersedes is not None:
                # 唯一允许的 UPDATE：只改 status + superseded_by，且限定在本项目内
                await self.db.execute(
                    """
                    UPDATE blackboard_entries
                    SET status = 'superseded', superseded_by = ?
                    WHERE id = ? AND project_id = ? AND status = 'active'
                    """,
                    (entry_id, supersedes, self.project_id),
                )

            await self.db.commit()

        entry = await self._get_meta(entry_id)
        # 通知订阅者（增量事件），支持同步与异步回调
        self._notify({"type": "bb_entry", "entry": entry})
        return {"entry_id": entry_id, "entry": entry}

    @staticmethod
    def _visibility_filter(viewer_role: str) -> tuple[str, tuple]:
        """平台内部默认可读全部；用户与模型在数据层只看项目与交付条目。"""
        if viewer_role == "platform":
            return "", ()
        if viewer_role in ("user", "model"):
            return " AND visibility IN ('project', 'delivery')", ()
        return " AND 1 = 0", ()

    # ─── 读取（默认只返回 summary，detail 按需取）─────────────────

    async def read(
        self,
        block: Optional[str] = None,
        key: Optional[str] = None,
        status: Optional[str] = "active",
        limit: int = 50,
        viewer_role: str = "platform",
    ) -> list[dict]:
        """
        按条件查询条目元数据 + summary（铁律三：不含 detail）。

        Args:
            block: 限定分区（None=不限）
            key: 限定主题键（None=不限）
            status: 限定状态，默认只看 'active'；传 None 则不限（含 superseded）
            limit: 返回条数上限（按 id 倒序取最近的）

        Returns:
            条目字典列表（不含 detail 字段），按 id 倒序（最新在前）
        """
        sql = f"SELECT {_META_COLUMNS} FROM blackboard_entries WHERE project_id = ?"
        params: list = [self.project_id]
        if block is not None:
            sql += " AND block = ?"
            params.append(block)
        if key is not None:
            sql += " AND key = ?"
            params.append(key)
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        visibility_sql, visibility_params = self._visibility_filter(viewer_role)
        sql += visibility_sql
        params.extend(visibility_params)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return await self.db.fetch_all(sql, tuple(params))

    async def read_detail(
        self, entry_id: int, viewer_role: str = "platform",
    ) -> Optional[dict]:
        """取单条全文；无权、跨项目与不存在统一返回 None。"""
        visibility_sql, visibility_params = self._visibility_filter(viewer_role)
        return await self.db.fetch_one(
            "SELECT * FROM blackboard_entries WHERE id = ? AND project_id = ?" + visibility_sql,
            (entry_id, self.project_id, *visibility_params),
        )

    async def read_details(
        self,
        *,
        block: Optional[str] = None,
        key_prefix: Optional[str] = None,
        limit: int = 500,
        viewer_role: str = "platform",
    ) -> list[dict]:
        """按创建顺序读取生效条目的完整内容（含 detail），供提示词组装重建历史。"""
        sql = "SELECT * FROM blackboard_entries WHERE project_id = ? AND status = 'active'"
        params: list = [self.project_id]
        if block is not None:
            sql += " AND block = ?"
            params.append(block)
        if key_prefix:
            escaped = (
                key_prefix.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            sql += " AND key LIKE ? ESCAPE '\\'"
            params.append(escaped + "%")
        visibility_sql, visibility_params = self._visibility_filter(viewer_role)
        sql += visibility_sql
        params.extend(visibility_params)
        sql += " ORDER BY id ASC LIMIT ?"
        params.append(limit)
        return await self.db.fetch_all(sql, tuple(params))

    # ─── 给 Context Builder 用的稳定摘要文本 ─────────────────────

    async def summary_for_context(
        self,
        blocks: tuple[str, ...] = ("prompts", "tasks", "outputs", "facts", "claims", "failures"),
        limit_per_block: int = 10,
        viewer_role: str = "platform",
    ) -> str:
        """
        生成拼进 LLM 上下文的黑板摘要文本。

        输出格式：按 block 分组，每条一行 `[block/key] summary`。

        顺序稳定性要求（prompt cache 前缀稳定）：
          - 按传入的 blocks 顺序分组，组内按条目 id 升序；
          - 输出中绝不出现时间戳；
          - 同样的数据两次调用输出逐字节一致。

        Args:
            blocks: 纳入摘要的分区及其顺序
            limit_per_block: 每个分区最多带几条（取 id 最大的最近 N 条）

        Returns:
            多行字符串（无内容时返回空串）
        """
        lines: list[str] = []
        visibility_sql, visibility_params = self._visibility_filter(viewer_role)
        for block in blocks:
            if block not in BLOCKS:
                continue
            rows = await self.db.fetch_all(
                """
                SELECT id, key, summary FROM blackboard_entries
                WHERE project_id = ? AND block = ? AND status = 'active'
                """ + visibility_sql + " ORDER BY id ASC",
                (self.project_id, block, *visibility_params),
            )
            # 取最近的 limit_per_block 条，仍保持 id 升序（稳定）
            if limit_per_block and len(rows) > limit_per_block:
                rows = rows[-limit_per_block:]
            for r in rows:
                lines.append(f"[{block}/{r['key']}] {r['summary']}")
        return "\n".join(lines)

    # ─── 给前端的完整视图 ────────────────────────────────────────

    async def read_all_for_ui(
        self, viewer_role: str = "user",
    ) -> dict:
        """
        给前端的完整视图：按 block 分组返回所有条目（含 active + superseded）。

        superseded 条目用于前端"显示历史版本"折叠展示。不含 detail（前端点开时懒加载）。

        Returns:
            {
              "tasks": {"id": "tasks", "title": "任务", "icon": "📌", "entries": [ ... ]},
              ...六个 block 固定顺序...
            }
            每个 entry 为条目元数据字典，按 id 倒序（最新在前）。
        """
        view: dict = {}
        for bid, meta in BLOCKS.items():
            view[bid] = {
                "id": bid,
                "title": meta["title"],
                "icon": meta["icon"],
                "entries": [],
            }
        visibility_sql, visibility_params = self._visibility_filter(viewer_role)
        rows = await self.db.fetch_all(
            f"SELECT {_META_COLUMNS} FROM blackboard_entries "
            "WHERE project_id = ?" + visibility_sql + " ORDER BY id DESC",
            (self.project_id, *visibility_params),
        )
        for r in rows:
            group = view.get(r["block"])
            if group is not None:
                group["entries"].append(r)
        return view

    # ─── 内部工具 ────────────────────────────────────────────────

    async def _get_meta(self, entry_id: int) -> Optional[dict]:
        """取单条条目的元数据（不含 detail）"""
        return await self.db.fetch_one(
            f"SELECT {_META_COLUMNS} FROM blackboard_entries WHERE id = ?",
            (entry_id,),
        )

    def _notify(self, event: dict):
        """通知订阅者；回调可为同步函数，也可为返回协程的异步函数"""
        for callback in list(self._subscribers):
            try:
                result = callback(event)
                if asyncio.iscoroutine(result):
                    # 在当前事件循环里调度异步回调（如 WebSocket 广播）
                    asyncio.create_task(result)
            except Exception:
                pass

    # ─── 订阅机制（保留）─────────────────────────────────────────

    def subscribe(self, callback: Callable):
        """订阅黑板写入事件，回调收到 {"type": "bb_entry", "entry": {...}}"""
        self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable):
        """取消订阅"""
        if callback in self._subscribers:
            self._subscribers.remove(callback)
