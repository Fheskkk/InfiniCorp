"""以黑板为事实来源的任务发布、调度、认领、租约与交付。

任务不再归属岗位或智能体：每条任务在黑板 tasks 分区记录标题、说明、
prompt_keys（引用的提示词片段键）与生命周期状态；由黑板程序统一认领执行，
执行记录保存在 work_executions 表。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta
from typing import Optional

from backend.core.prompt_fragments import active_prompts, get_prompt


def _now() -> str:
    return datetime.now().isoformat(timespec="microseconds")


def _loads(text: str) -> dict:
    try:
        value = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _preview(text: str, limit: int = 120) -> str:
    compact = " ".join((text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


class BlackboardTaskService:
    """黑板任务服务；由程序认领执行，不绑定任何智能体身份。"""

    def __init__(self, runtime, program):
        self.runtime = runtime
        self.program = program
        self.db = runtime.project_manager.db
        self.project_id = runtime.project_id
        self.blackboard = runtime.blackboard
        self._claim_lock = asyncio.Lock()
        self.lease_seconds = 300.0

    # ─── 发布与查询 ─────────────────────────────────────────

    async def publish(
        self,
        *,
        title: str,
        description: str = "",
        prompt_key: str = "",
        prompt_keys: Optional[list[str]] = None,
        task_type: str = "general",
        source: str = "model",
    ) -> dict:
        if not (title or "").strip():
            return {"success": False, "error": "任务标题不能为空"}
        keys: list[str] = []
        for item in [prompt_key, *(prompt_keys or [])]:
            text = str(item or "").strip()
            if text and text not in keys:
                keys.append(text)
        for key in keys:
            if await get_prompt(self.blackboard, key) is None:
                available = [fragment["key"] for fragment in await active_prompts(self.blackboard)]
                return {
                    "success": False,
                    "error": f"提示词片段不存在：{key}；可用键：{', '.join(available) or '无'}",
                }
        now = _now()
        task = {
            "id": uuid.uuid4().hex[:12],
            "title": title.strip(),
            "description": description or "",
            "status": "ready",
            "prompt_keys": keys,
            "task_type": task_type or "general",
            "failure_count": 0,
            "created_at": now,
            "updated_at": now,
            "claim_id": None,
            "execution_id": None,
            "lease_expires_at": None,
        }
        await self._write(task, source or "model")
        await self.schedule_ready()
        return {"success": True, "task": await self.get(task["id"])}

    async def get(self, task_id: str) -> Optional[dict]:
        if not task_id:
            return None
        rows = await self.blackboard.read(block="tasks", key=f"task:{task_id}")
        if not rows:
            return None
        full = await self.blackboard.read_detail(rows[0]["id"])
        task = _loads((full or {}).get("detail"))
        if not task:
            return None
        task["entry_id"] = rows[0]["id"]
        task["attempt_count"] = await self._attempt_count(task_id)
        return task

    async def list(self) -> list[dict]:
        rows = await self.blackboard.read(block="tasks", limit=1000)
        tasks = []
        for row in rows:
            if not row["key"].startswith("task:"):
                continue
            full = await self.blackboard.read_detail(row["id"])
            task = _loads((full or {}).get("detail"))
            if task:
                task["entry_id"] = row["id"]
                task["attempt_count"] = await self._attempt_count(task["id"])
                tasks.append(task)
        tasks.sort(key=lambda item: (item["created_at"], item["id"]))
        return tasks

    async def detail(self, task_id: str) -> Optional[dict]:
        task = await self.get(task_id)
        if task is None:
            return None
        rows = await self.db.fetch_all(
            "SELECT * FROM work_executions WHERE project_id = ? AND task_id = ? "
            "ORDER BY created_at ASC, execution_id ASC",
            (self.project_id, task_id),
        )
        attempts = [
            {
                "attempt_id": row["execution_id"],
                "execution_id": row["execution_id"],
                "task_id": task_id,
                "attempt": index,
                "status": row["status"],
                "started_at": row["created_at"],
                "finished_at": row["finished_at"],
                "output": row["output_text"] or "",
                "error": row["error"],
                "failure_count": task.get("failure_count", 0),
            }
            for index, row in enumerate(rows, start=1)
        ]
        return {"task": task, "attempts": attempts}

    async def _attempt_count(self, task_id: str) -> int:
        row = await self.db.fetch_one(
            "SELECT COUNT(*) AS n FROM work_executions WHERE project_id = ? AND task_id = ?",
            (self.project_id, task_id),
        )
        return int(row["n"]) if row else 0

    async def _write(self, task: dict, source: str) -> None:
        current = await self.blackboard.read(block="tasks", key=f"task:{task['id']}")
        task = dict(task)
        task["updated_at"] = _now()
        await self.blackboard.write(
            "tasks", f"task:{task['id']}",
            f"{task['title']} [{task['status']}]",
            detail=json.dumps(task, ensure_ascii=False), source=source,
            supersedes=current[0]["id"] if current else None,
        )

    async def _project_allows(self) -> bool:
        project = await self.runtime.project_manager.get_project(self.project_id)
        return bool(
            project
            and project.get("status") == "active"
            and project.get("run_state") == "working"
        )

    # ─── 调度与认领 ─────────────────────────────────────────

    async def schedule_ready(self) -> None:
        if not self.program.started:
            return
        await self.recover_expired()
        for task in await self.list():
            if task["status"] == "ready":
                await self.claim_ready(task["id"])

    async def claim_ready(self, task_id: str) -> Optional[dict]:
        async with self._claim_lock:
            if not self.program.started or not await self._project_allows():
                return None
            task = await self.get(task_id)
            if task is None or task["status"] != "ready":
                return None
            if self.program.running_task_count() >= self.program.MAX_TASK_RUNS:
                return None
            claim_id = uuid.uuid4().hex
            lease_expires_at = (
                datetime.now() + timedelta(seconds=self.lease_seconds)
            ).isoformat(timespec="microseconds")
            claim = {
                "claim_id": claim_id,
                "task_id": task_id,
                "attempt": task["attempt_count"] + 1,
                "status": "active",
                "created_at": _now(),
                "lease_expires_at": lease_expires_at,
            }
            current_claim = await self.blackboard.read(
                block="claims", key=f"claim:{task_id}",
            )
            await self.blackboard.write(
                "claims", f"claim:{task_id}",
                f"任务认领：{task['title']}",
                detail=json.dumps(claim, ensure_ascii=False), source="program",
                supersedes=current_claim[0]["id"] if current_claim else None,
            )
            task.update({
                "status": "claimed", "claim_id": claim_id, "execution_id": None,
                "lease_expires_at": lease_expires_at,
            })
            await self._write(task, "program")
            queued = await self.program.invoke(
                "task_ready", task["description"] or task["title"],
                metadata={
                    "task_id": task_id, "claim_id": claim_id,
                    "attempt": claim["attempt"],
                    "task_type": task.get("task_type", "general"),
                    "task_title": task.get("title", ""),
                },
                wait=False,
            )
            if not queued.get("queued"):
                task.update({
                    "status": "ready", "claim_id": None, "lease_expires_at": None,
                })
                await self._write(task, "program")
                return None
            return claim

    async def _claimed_task(
        self, metadata: dict, execution_id: str, allow_expired: bool = False,
    ) -> Optional[dict]:
        task = await self.get(metadata.get("task_id", ""))
        if task is None or task.get("claim_id") != metadata.get("claim_id"):
            return None
        if task["status"] not in ("claimed", "running"):
            return None
        if task.get("execution_id") not in (None, execution_id):
            return None
        if not allow_expired and task.get("lease_expires_at"):
            try:
                expired = datetime.fromisoformat(task["lease_expires_at"]) <= datetime.now()
            except ValueError:
                expired = True
            if expired:
                return None
        return task

    async def mark_running(self, metadata: dict, execution_id: str) -> None:
        task = await self._claimed_task(metadata, execution_id)
        if task is None:
            raise RuntimeError("context_unavailable: 当前任务或有效认领上下文不存在")
        task.update({"status": "running", "execution_id": execution_id})
        await self._write(task, "program")

    async def renew(self, metadata: dict, execution_id: str) -> bool:
        task = await self._claimed_task(metadata, execution_id)
        if task is None:
            return False
        task["lease_expires_at"] = (
            datetime.now() + timedelta(seconds=self.lease_seconds)
        ).isoformat(timespec="microseconds")
        await self._write(task, "program")
        return True

    async def _stale(self, metadata: dict, execution_id: str, text: str) -> None:
        await self.blackboard.write(
            "failures", f"stale:{metadata.get('task_id')}:{execution_id}",
            "过期认领的结果未改变当前任务",
            detail=json.dumps({
                "event": "stale_result", "task_id": metadata.get("task_id"),
                "claim_id": metadata.get("claim_id"), "execution_id": execution_id,
                "result": text,
            }, ensure_ascii=False), source="program",
        )

    # ─── 交付与失败 ─────────────────────────────────────────

    async def deliver(
        self, metadata, execution_id, output, source: str = "model",
    ) -> None:
        task = await self._claimed_task(metadata, execution_id)
        if task is None:
            await self._stale(metadata, execution_id, output)
            return
        task.update({
            "status": "delivered", "failure_count": 0,
            "execution_id": execution_id, "lease_expires_at": None,
        })
        await self._write(task, source)
        detail = {
            "task_id": task["id"], "claim_id": task["claim_id"],
            "execution_id": execution_id, "output": output,
        }
        delivery_key = f"task:{task['id']}:delivery"
        delivery_summary = f"任务已交付：{task['title']}"
        if task.get("task_type") == "product_slice":
            product = self.runtime.product.info()
            detail.update({
                "product_url": product["url"], "version": product["version"],
                "summary": output, "health_status": product["status"],
            })
            delivery_key = f"product:{product['version']}:delivery"
            delivery_summary = f"产品已交付：{product['url']}（版本 {product['version']}）"
        await self.blackboard.write(
            "artifacts", f"task:{task['id']}:{execution_id}",
            (output or "任务完成").strip().replace("\n", " ")[:120],
            detail=json.dumps(detail, ensure_ascii=False), source=source,
        )
        await self.blackboard.write(
            "delivery", delivery_key, delivery_summary,
            detail=json.dumps(detail, ensure_ascii=False), source=source,
            visibility="delivery",
        )
        await self.runtime.activity_log.append(
            self.project_id, "task_output", action="任务交付", result="success",
            actor="program", task_id=task["id"], detail=detail,
        )
        await self.program.invoke(
            "task_delivered",
            f"任务 {task['id']}「{task['title']}」已完成并交付。\n"
            f"结果摘要：{_preview(output or '', 500)}",
            metadata={
                "delivery_task_id": task["id"], "execution_id": execution_id,
            },
            wait=False,
        )

    async def fail(
        self, metadata, execution_id, error, source: str = "program",
    ) -> None:
        task = await self._claimed_task(metadata, execution_id, allow_expired=True)
        if task is None:
            await self._stale(metadata, execution_id, error)
            return
        task["failure_count"] = int(task.get("failure_count", 0)) + 1
        task.update({
            "status": "failed", "execution_id": execution_id, "lease_expires_at": None,
        })
        await self._write(task, source)
        await self.blackboard.write(
            "failures", f"task:{task['id']}:{execution_id}", f"任务失败：{error}",
            detail=json.dumps({
                "task_id": task["id"], "claim_id": task["claim_id"],
                "execution_id": execution_id, "error": error,
                "failure_count": task["failure_count"],
            }, ensure_ascii=False), source=source,
        )
        await self.runtime.activity_log.append(
            self.project_id, "task_failure", action="任务失败", result="failed",
            actor="program", task_id=task["id"],
            detail={"execution_id": execution_id, "error": error},
        )
        await self.program.invoke(
            "task_failed",
            f"任务 {task['id']}「{task['title']}」执行失败"
            f"（连续 {task['failure_count']} 次）：{error}",
            metadata={
                "failed_task_id": task["id"], "execution_id": execution_id,
            },
            wait=False,
        )

    async def cancel(self, metadata, execution_id, error) -> None:
        task = await self.get(metadata.get("task_id", ""))
        if (
            task is None or task.get("claim_id") != metadata.get("claim_id")
            or task["status"] not in ("claimed", "running")
        ):
            return
        task.update({
            "status": "cancelled", "execution_id": execution_id, "lease_expires_at": None,
        })
        await self._write(task, "program")

    # ─── 过期回收与重试 ─────────────────────────────────────

    async def _active_execution_for_task(self, task_id: str) -> Optional[dict]:
        return await self.db.fetch_one(
            "SELECT * FROM work_executions WHERE project_id = ? AND task_id = ? "
            "AND status IN ('queued', 'running') ORDER BY created_at DESC LIMIT 1",
            (self.project_id, task_id),
        )

    async def recover_expired(self) -> None:
        now = datetime.now()
        for task in await self.list():
            if task["status"] not in ("claimed", "running") or not task.get("lease_expires_at"):
                continue
            try:
                if datetime.fromisoformat(task["lease_expires_at"]) > now:
                    continue
            except ValueError:
                pass
            record = await self._active_execution_for_task(task["id"])
            if record is not None:
                await self.program.cancel_execution(record["execution_id"], "claim_expired")
            current = await self.get(task["id"])
            if (
                current is None or current.get("claim_id") != task.get("claim_id")
                or current["status"] not in ("claimed", "running", "cancelled")
            ):
                continue
            current["failure_count"] = int(current.get("failure_count", 0)) + 1
            current.update({"status": "failed", "lease_expires_at": None})
            await self._write(current, "program")
            execution_id = record["execution_id"] if record else None
            await self.blackboard.write(
                "failures", f"task:{current['id']}:claim-expired:{current['claim_id']}",
                "任务认领已过期，原执行停止后标记失败",
                detail=json.dumps({
                    "event": "claim_expired", "task_id": current["id"],
                    "claim_id": current["claim_id"], "execution_id": execution_id,
                }, ensure_ascii=False), source="program",
            )
            await self.runtime.activity_log.append(
                self.project_id, "task_failure", action="任务失败", result="failed",
                actor="program", task_id=current["id"],
                detail={"execution_id": execution_id, "error": "claim_expired"},
            )
            await self.program.invoke(
                "task_failed",
                f"任务 {current['id']}「{current['title']}」认领过期，执行已停止并标记失败。",
                metadata={
                    "failed_task_id": current["id"], "execution_id": execution_id,
                },
                wait=False,
            )

    async def retry(self, task_id: str, source: str = "model") -> dict:
        task = await self.get(task_id)
        if task is None:
            return {"success": False, "error": "任务不存在"}
        if task["status"] not in ("failed", "cancelled"):
            return {"success": False, "error": "只有失败或取消的任务可以重试"}
        task.update({
            "status": "ready", "failure_count": 0, "claim_id": None,
            "execution_id": None, "lease_expires_at": None,
        })
        await self._write(task, source)
        await self.schedule_ready()
        return {"success": True, "task": await self.get(task_id)}