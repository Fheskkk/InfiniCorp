"""项目资源：用户配置的键值对与备注，注入容器环境供命令和产品使用。

存储按项目隔离；智能体只能读到“键 + 备注”的只读视图，值只作为环境变量注入
命令和产品进程，不进入模型上下文。
"""

from __future__ import annotations

import re
from datetime import datetime

KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
MAX_RESOURCES = 100
MAX_KEY_LENGTH = 128
MAX_VALUE_LENGTH = 200_000
MAX_NOTE_LENGTH = 500

# 这些名字属于平台/系统运行环境，不允许用户在项目资源里覆盖。
RESERVED_KEYS = frozenset({
    "PATH",
    "HOME",
    "PWD",
    "PORT",
    "HOST",
    "SANDBOX_PATH",
    "PYTHONPATH",
    "PYTHONHOME",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
})


class ResourceValidationError(ValueError):
    """项目资源表单校验失败。"""


def _now() -> str:
    return datetime.now().isoformat(timespec="microseconds")


def _is_reserved(key: str) -> bool:
    return key in RESERVED_KEYS or key.startswith("INFINICORP_")


def validate_resources(rows) -> list[dict]:
    """校验并规范化表单行；返回 [{key, value, note}, ...]。"""
    if not isinstance(rows, list):
        raise ResourceValidationError("项目资源必须是列表")
    if len(rows) > MAX_RESOURCES:
        raise ResourceValidationError(f"项目资源最多 {MAX_RESOURCES} 条")
    normalized: list[dict] = []
    seen: set[str] = set()
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise ResourceValidationError(f"第 {index} 行格式不正确")
        key = str(row.get("key", "")).strip()
        value = row.get("value", "")
        note = row.get("note", "")
        if not key:
            raise ResourceValidationError(f"第 {index} 行的键不能为空")
        if len(key) > MAX_KEY_LENGTH:
            raise ResourceValidationError(
                f"第 {index} 行的键不能超过 {MAX_KEY_LENGTH} 个字符"
            )
        if not KEY_PATTERN.fullmatch(key):
            raise ResourceValidationError(
                f"第 {index} 行的键不合法：只能使用字母、数字和下划线，且不能以数字开头"
            )
        if _is_reserved(key):
            raise ResourceValidationError(f"第 {index} 行的键 {key} 是系统保留名称")
        if key in seen:
            raise ResourceValidationError(f"第 {index} 行的键重复：{key}")
        seen.add(key)
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ResourceValidationError(f"第 {index} 行的值必须是文本")
        if len(value) > MAX_VALUE_LENGTH:
            raise ResourceValidationError(
                f"第 {index} 行的值不能超过 {MAX_VALUE_LENGTH} 个字符"
            )
        if note is None:
            note = ""
        if not isinstance(note, str):
            raise ResourceValidationError(f"第 {index} 行的备注必须是文本")
        note = note.strip()
        if len(note) > MAX_NOTE_LENGTH:
            raise ResourceValidationError(
                f"第 {index} 行的备注不能超过 {MAX_NOTE_LENGTH} 个字符"
            )
        normalized.append({"key": key, "value": value, "note": note})
    return normalized


async def list_resources(db, project_id: str) -> list[dict]:
    """用户视图：返回完整键值对与备注（按表单顺序）。"""
    rows = await db.fetch_all(
        "SELECT env_key, value, note FROM project_resources "
        "WHERE project_id = ? ORDER BY position ASC, env_key ASC",
        (project_id,),
    )
    return [
        {"key": row["env_key"], "value": row["value"], "note": row["note"]}
        for row in rows
    ]


async def readonly_summary(db, project_id: str) -> list[dict]:
    """智能体只读视图：只给键和备注，不包含值。"""
    rows = await db.fetch_all(
        "SELECT env_key, note FROM project_resources "
        "WHERE project_id = ? ORDER BY position ASC, env_key ASC",
        (project_id,),
    )
    return [{"key": row["env_key"], "note": row["note"]} for row in rows]


async def replace_resources(db, project_id: str, rows) -> list[dict]:
    """整表替换项目资源；校验失败不写库。"""
    normalized = validate_resources(rows)
    now = _now()
    await db.execute(
        "DELETE FROM project_resources WHERE project_id = ?", (project_id,)
    )
    for position, item in enumerate(normalized):
        await db.execute(
            "INSERT INTO project_resources "
            "(project_id, env_key, value, note, position, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                project_id,
                item["key"],
                item["value"],
                item["note"],
                position,
                now,
                now,
            ),
        )
    await db.commit()
    return await list_resources(db, project_id)


async def resource_env(db, project_id: str) -> dict[str, str]:
    """返回注入容器命令/产品进程的环境变量映射。"""
    rows = await db.fetch_all(
        "SELECT env_key, value FROM project_resources "
        "WHERE project_id = ? ORDER BY position ASC, env_key ASC",
        (project_id,),
    )
    return {row["env_key"]: row["value"] for row in rows}
