"""每日模型调用预算

口径：
- 每个项目每天一份计数，日期按服务器本地时区自然日，字段 `YYYY-MM-DD`。
- 每一次向模型服务发出的请求在**发送前**把当日 used 加 1；重试 / 超时 / 错误 /
 取消都各计 1 次，工具调用本身不计次。模型网关为兼容上游参数（去掉 temperature 等被拒
 的可选参数）而在内部多发的请求不另计次，只在学会之前出现，每个请求最多多发 4 次。
- 发送前 used 已经大于等于 limit 时请求不发送，直接抛 `BudgetExhaustedError`。
- 当日上限默认 10000，来自启动时读取的环境变量 `INFINICORP_DAILY_CALL_LIMIT`；
 非法值一律按 10000 处理并打印固定告警。
- 用户可以提高**当日**上限；跨日时 used 归零、limit 回到环境默认值。
"""

import os
from datetime import datetime
from typing import Optional

DEFAULT_DAILY_LIMIT = 10000
INVALID_LIMIT_MESSAGE = "[预算] INFINICORP_DAILY_CALL_LIMIT 无效，使用默认值 10000"

# 启动时读取一次；测试可以调用 configure_from_env() 模拟重启
_config: dict = {"limit": DEFAULT_DAILY_LIMIT, "loaded": False}


class BudgetExhaustedError(Exception):
    """当日调用次数已经到顶，本次请求不发送。"""

    def __init__(self, date: str, used: int, limit: int):
        self.date = date
        self.used = used
        self.limit = limit
        self.budget = {"date": date, "used": used, "limit": limit}
        super().__init__(f"今日模型调用次数已达上限（{used}/{limit}）")


def parse_daily_limit(raw) -> tuple[int, bool]:
    """解析上限：缺失 / 空串 / 非整数 / 小于 1 一律视为无效，返回 (10000, False)。"""
    text = "" if raw is None else str(raw).strip()
    if not text:
        return DEFAULT_DAILY_LIMIT, False
    try:
        value = int(text)
    except (TypeError, ValueError):
        return DEFAULT_DAILY_LIMIT, False
    if value < 1:
        return DEFAULT_DAILY_LIMIT, False
    return value, True


def configure_from_env(env: Optional[dict] = None) -> int:
    """在服务启动时调用：读取环境变量并缓存默认上限；非法值打印固定告警。"""
    raw = (
        os.getenv("INFINICORP_DAILY_CALL_LIMIT")
        if env is None
        else env.get("INFINICORP_DAILY_CALL_LIMIT")
    )
    limit, valid = parse_daily_limit(raw)
    _config["limit"] = limit
    _config["loaded"] = True
    if not valid:
        print(INVALID_LIMIT_MESSAGE)
    return limit


def configured_daily_limit() -> int:
    """当前进程生效的默认上限（首次访问时按环境变量初始化）。"""
    if not _config["loaded"]:
        configure_from_env()
    return _config["limit"]


def _date_of(now: Optional[datetime] = None) -> str:
    return (now or datetime.now()).date().isoformat()


def _timestamp(now: Optional[datetime] = None) -> str:
    return (now or datetime.now()).isoformat(timespec="seconds")


class LeaderBudget:
    """单个项目的每日预算存储（项目之间互不影响）。"""

    def __init__(self, db, project_id: str):
        self.db = db
        self.project_id = project_id

    async def get(self, now: Optional[datetime] = None) -> dict:
        """读取当日预算；当天还没有记录时按默认上限建一行。"""
        day = _date_of(now)
        row = await self.db.fetch_one(
            "SELECT * FROM project_budgets WHERE project_id = ? AND date = ?",
            (self.project_id, day),
        )
        if row is None:
            limit = configured_daily_limit()
            await self.db.execute(
                "INSERT OR IGNORE INTO project_budgets "
                "(project_id, date, used, limit_value, rollover_done, updated_at) "
                "VALUES (?, ?, 0, ?, 0, ?)",
                (self.project_id, day, limit, _timestamp(now)),
            )
            await self.db.commit()
            row = await self.db.fetch_one(
                "SELECT * FROM project_budgets WHERE project_id = ? AND date = ?",
                (self.project_id, day),
            )
        return {
            "date": row["date"],
            "used": int(row["used"]),
            "limit": int(row["limit_value"]),
        }

    async def try_consume(self, now: Optional[datetime] = None) -> dict:
        """发送模型请求前调用：先查上限，再给 used 加 1。

        used 已经大于等于上限时抛 `BudgetExhaustedError`，used 不再增加。
        """
        budget = await self.get(now)
        if budget["used"] >= budget["limit"]:
            raise BudgetExhaustedError(budget["date"], budget["used"], budget["limit"])
        # 原子自增：并发请求不会同时读到同一个 used 再各自 +1
        cursor = await self.db.execute(
            "UPDATE project_budgets SET used = used + 1, updated_at = ? "
            "WHERE project_id = ? AND date = ? AND used < limit_value",
            (_timestamp(now), self.project_id, budget["date"]),
        )
        await self.db.commit()
        if cursor.rowcount == 0:
            latest = await self.get(now)
            raise BudgetExhaustedError(latest["date"], latest["used"], latest["limit"])
        return await self.get(now)

    async def is_at_limit(self, now: Optional[datetime] = None) -> bool:
        budget = await self.get(now)
        return budget["used"] >= budget["limit"]

    async def set_limit(self, new_limit: int, now: Optional[datetime] = None) -> dict:
        """只修改当日的上限；跨日 / 其它项目 / 环境默认值都不动。"""
        await self.get(now)
        day = _date_of(now)
        await self.db.execute(
            "UPDATE project_budgets SET limit_value = ?, updated_at = ? "
            "WHERE project_id = ? AND date = ?",
            (int(new_limit), _timestamp(now), self.project_id, day),
        )
        await self.db.commit()
        return await self.get(now)

    async def rollover_if_new_day(self, now: Optional[datetime] = None) -> Optional[dict]:
        """跨日时重置当日预算；返回旧 / 新两份记录，没跨日或已处理过返回 None。

        同一天只处理一次：`get()` 可能先建出今天的 0 次记录（GET /leader 先于调度器），
        用 `rollover_done` 标记避免重复写 reset 活动日志。
        """
        day = _date_of(now)
        today = await self.db.fetch_one(
            "SELECT * FROM project_budgets WHERE project_id = ? AND date = ?",
            (self.project_id, day),
        )
        if today is not None and int(today.get("rollover_done") or 0) == 1:
            return None
        previous_row = await self.db.fetch_one(
            "SELECT * FROM project_budgets WHERE project_id = ? AND date < ? "
            "ORDER BY date DESC LIMIT 1",
            (self.project_id, day),
        )
        if previous_row is None:
            return None
        limit = configured_daily_limit()
        if today is None:
            await self.db.execute(
                "INSERT INTO project_budgets "
                "(project_id, date, used, limit_value, rollover_done, updated_at) "
                "VALUES (?, ?, 0, ?, 1, ?)",
                (self.project_id, day, limit, _timestamp(now)),
            )
            used_now = 0
        else:
            # 保留今天已经发生的调用（跨日后、调度 tick 前可能已有请求）
            used_now = int(today["used"])
            await self.db.execute(
                "UPDATE project_budgets SET limit_value = ?, "
                "rollover_done = 1, updated_at = ? "
                "WHERE project_id = ? AND date = ?",
                (limit, _timestamp(now), self.project_id, day),
            )
        await self.db.commit()
        previous = {
            "date": previous_row["date"],
            "used": int(previous_row["used"]),
            "limit": int(previous_row["limit_value"]),
        }
        return {
            "previous": previous,
            "budget": {"date": day, "used": used_now, "limit": limit},
        }


class BudgetedLLMClient:
    """项目级 LLM 包装：每一次真实请求都先记一次预算。

    对内层客户端只做透传，不改变返回形状；预算到顶时抛 `BudgetExhaustedError`，
    请求不会发到模型服务。
    """

    def __init__(self, inner, budget: LeaderBudget, on_limit=None):
        self._inner = inner
        self._budget = budget
        self._on_limit = on_limit
        self.model = getattr(inner, "model", None)

    async def _before_request(self):
        try:
            return await self._budget.try_consume()
        except BudgetExhaustedError:
            if self._on_limit is not None:
                await self._on_limit()
            raise

    async def _after_request(self, budget: dict):
        if (
            self._on_limit is not None
            and budget["used"] >= budget["limit"]
        ):
            await self._on_limit()

    @staticmethod
    def _options(temperature: float, max_tokens: Optional[int]) -> dict:
        options: dict = {"temperature": temperature}
        if max_tokens is not None:
            options["max_tokens"] = max_tokens
        return options

    async def chat(
        self, messages, temperature: float = 0.7,
        max_tokens: Optional[int] = None,
    ):
        budget = await self._before_request()
        result = await self._inner.chat(
            messages, **self._options(temperature, max_tokens)
        )
        await self._after_request(budget)
        return result

    async def chat_stream(
        self, messages, temperature: float = 0.7,
        max_tokens: Optional[int] = None,
    ):
        budget = await self._before_request()
        async for chunk in self._inner.chat_stream(
            messages, **self._options(temperature, max_tokens)
        ):
            yield chunk
        await self._after_request(budget)

    async def chat_with_tools(
        self, messages, tools, temperature: float = 0.7,
        max_tokens: Optional[int] = None,
    ):
        budget = await self._before_request()
        result = await self._inner.chat_with_tools(
            messages, tools, **self._options(temperature, max_tokens)
        )
        await self._after_request(budget)
        return result

    async def chat_with_tools_stream(
        self, messages, tools, temperature: float = 0.7,
        max_tokens: Optional[int] = None, on_text_delta=None,
    ):
        budget = await self._before_request()
        options = self._options(temperature, max_tokens)
        stream_fn = getattr(self._inner, "chat_with_tools_stream", None)
        if callable(stream_fn):
            result = await stream_fn(
                messages, tools, on_text_delta=on_text_delta, **options,
            )
        else:
            result = await self._inner.chat_with_tools(
                messages, tools, **options,
            )
        await self._after_request(budget)
        return result


async def get_leader_budget(project_id: str) -> LeaderBudget:
    """全局数据库上的项目预算实例。"""
    from ..db.database import get_db

    return LeaderBudget(await get_db(), project_id)