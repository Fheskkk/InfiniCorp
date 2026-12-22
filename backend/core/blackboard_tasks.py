"""以黑板为事实来源的岗位任务发布、调度、认领、租约与交付。"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta
from typing import Optional


def _now() -> str:
    return datetime.now().isoformat(timespec="microseconds")


def _loads(text: str) -> dict:
    try:
        value = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class BlackboardTaskService:
    """岗位任务服务；任务归属岗位，认领记录当次任职 Agent。"""

    def __init__(self, runtime, engine):
        self.runtime = runtime
        self.engine = engine
        self.db = runtime.project_manager.db
        self.project_id = runtime.project_id
        self.blackboard = runtime.blackboard
        self._claim_lock = asyncio.Lock()
        self.lease_seconds = 300.0

    async def get_position(self, position_id: str) -> Optional[dict]:
        if not position_id:
            return None
        return await self.db.fetch_one(
            "SELECT * FROM project_positions WHERE id = ? AND project_id = ?",
            (position_id, self.project_id),
        )

    async def publish(
        self,
        *,
        title: str,
        description: str = "",
        position_id: str,
        source: str = "system",
        task_type: str = "general",
    ) -> dict:
        if not (title or "").strip():
            return {"success": False, "error": "任务标题不能为空"}
        position = await self.get_position(position_id)
        if position is None:
            return {"success": False, "error": "负责岗位不存在"}
        now = _now()
        task = {
            "id": uuid.uuid4().hex[:12],
            "title": title.strip(),
            "description": description or "",
            "status": "ready",
            "position_id": position_id,
            "task_type": task_type,
            "failure_count": 0,
            "created_at": now,
            "updated_at": now,
            "claim_id": None,
            "execution_id": None,
            "claimed_agent_id": None,
            "lease_expires_at": None,
        }
        await self._write(task, source)
        await self.schedule_ready()
        return {"success": True, "task": await self.get(task["id"])}

    async def get(self, task_id: str) -> Optional[dict]:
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
        attempts = await self.db.fetch_all(
            "SELECT task_id, attempt_id, agent_id, attempt, started_at, finished_at, "
            "status, output, error, failure_count FROM task_attempts "
            "WHERE project_id = ? AND task_id = ? ORDER BY attempt ASC, started_at ASC",
            (self.project_id, task_id),
        )
        return {"task": task, "attempts": attempts}

    async def _attempt_count(self, task_id: str) -> int:
        row = await self.db.fetch_one(
            "SELECT COUNT(*) AS n FROM task_attempts WHERE project_id = ? AND task_id = ?",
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
            and project.get("leader_status") == "working"
        )

    async def _candidate(self, task: dict) -> tuple[dict, str] | tuple[None, None]:
        position = await self.get_position(task.get("position_id", ""))
        agent_id = (position or {}).get("assigned_agent_card")
        if not agent_id or agent_id not in self.runtime.agent_profiles:
            existing = await self.blackboard.read(
                block="failures", key=f"task-position:{task['id']}",
            )
            await self.blackboard.write(
                "failures", f"task-position:{task['id']}",
                "负责岗位当前没有可执行的任职 Agent",
                detail=json.dumps({
                    "event": "position_unstaffed", "task_id": task["id"],
                    "position_id": task.get("position_id"),
                }, ensure_ascii=False),
                source="system",
                supersedes=existing[0]["id"] if existing else None,
            )
            return None, None
        return position, agent_id

    async def schedule_ready(self) -> None:
        if not self.engine.started:
            return
        await self.recover_expired()
        for task in await self.list():
            if task["status"] == "ready":
                await self.claim_ready(task["id"])

    async def claim_ready(self, task_id: str) -> Optional[dict]:
        async with self._claim_lock:
            if not self.engine.started or not await self._project_allows():
                return None
            task = await self.get(task_id)
            if task is None or task["status"] != "ready":
                return None
            position, agent_id = await self._candidate(task)
            if agent_id is None or self.engine.running_count(agent_id) >= 5:
                return None
            claim_id = uuid.uuid4().hex
            lease_expires_at = (
                datetime.now() + timedelta(seconds=self.lease_seconds)
            ).isoformat(timespec="microseconds")
            claim = {
                "claim_id": claim_id,
                "task_id": task_id,
                "position_id": task["position_id"],
                "agent_id": agent_id,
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
                f"{position['title']} 由当前任职者认领 {task['title']}",
                detail=json.dumps(claim, ensure_ascii=False), source=agent_id,
                supersedes=current_claim[0]["id"] if current_claim else None,
            )
            task.update({
                "status": "claimed", "claim_id": claim_id, "execution_id": None,
                "claimed_agent_id": agent_id, "lease_expires_at": lease_expires_at,
            })
            await self._write(task, "system")
            queued = await self.engine.invoke(
                "task_ready", task["description"] or task["title"], agent_id,
                metadata={
                    "task_id": task_id, "claim_id": claim_id,
                    "position_id": task["position_id"], "attempt": claim["attempt"],
                    "task_type": task.get("task_type", "general"),
                },
                wait=False,
            )
            if not queued.get("queued"):
                task.update({
                    "status": "ready", "claim_id": None, "claimed_agent_id": None,
                    "lease_expires_at": None,
                })
                await self._write(task, "system")
                return None
            return claim

    async def _claimed_task(
        self, metadata: dict, execution_id: str, agent_id: Optional[str] = None,
        allow_expired: bool = False,
    ) -> Optional[dict]:
        task = await self.get(metadata.get("task_id", ""))
        if task is None or task.get("claim_id") != metadata.get("claim_id"):
            return None
        if task["status"] not in ("claimed", "running"):
            return None
        if task.get("execution_id") not in (None, execution_id):
            return None
        if agent_id is not None and task.get("claimed_agent_id") != agent_id:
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
        await self._write(task, "system")

    async def renew(self, metadata: dict, execution_id: str, agent_id: str) -> bool:
        task = await self._claimed_task(metadata, execution_id, agent_id)
        if task is None:
            return False
        task["lease_expires_at"] = (
            datetime.now() + timedelta(seconds=self.lease_seconds)
        ).isoformat(timespec="microseconds")
        await self._write(task, "system")
        return True

    async def _record_attempt(
        self, task: dict, execution_id: str, agent_id: str,
        status: str, output: str = "", error: Optional[str] = None,
    ) -> None:
        now = _now()
        await self.db.execute(
            "INSERT OR REPLACE INTO task_attempts "
            "(attempt_id, task_id, project_id, agent_id, attempt, status, "
            "started_at, finished_at, output, error, failure_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                execution_id, task["id"], self.project_id, agent_id,
                task["attempt_count"] + 1, status, now, now, output or "", error,
                task.get("failure_count", 0),
            ),
        )
        await self.db.commit()

    async def _stale(self, metadata: dict, execution_id: str, text: str) -> None:
        await self.blackboard.write(
            "failures", f"stale:{metadata.get('task_id')}:{execution_id}",
            "过期认领的结果未改变当前任务",
            detail=json.dumps({
                "event": "stale_result", "task_id": metadata.get("task_id"),
                "claim_id": metadata.get("claim_id"), "execution_id": execution_id,
                "result": text,
            }, ensure_ascii=False), source="system",
        )

    async def deliver(self, metadata, execution_id, output, agent_id) -> None:
        task = await self._claimed_task(metadata, execution_id, agent_id)
        if task is None:
            await self._stale(metadata, execution_id, output)
            return
        await self._record_attempt(task, execution_id, agent_id, "success", output=output)
        task.update({
            "status": "delivered", "failure_count": 0,
            "execution_id": execution_id, "lease_expires_at": None,
        })
        await self._write(task, agent_id)
        detail = {
            "task_id": task["id"], "position_id": task["position_id"],
            "claim_id": task["claim_id"], "execution_id": execution_id,
            "agent_id": agent_id, "output": output,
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
            detail=json.dumps(detail, ensure_ascii=False), source=agent_id,
        )
        await self.blackboard.write(
            "delivery", delivery_key, delivery_summary,
            detail=json.dumps(detail, ensure_ascii=False), source=agent_id,
            visibility="delivery",
        )
        await self.runtime.activity_log.append(
            self.project_id, "task_output", action="成员产出", result="success",
            actor="member", agent_id=agent_id, task_id=task["id"], detail=detail,
        )
        if agent_id != self.runtime.leader_id_card:
            await self.engine.invoke(
                "task_delivered", f"岗位任务 {task['id']} 已交付，请检查结果并决定下一步。",
                self.runtime.leader_id_card,
                metadata={"delivery_task_id": task["id"], "execution_id": execution_id},
                wait=False,
            )

    async def fail(self, metadata, execution_id, error, agent_id) -> None:
        task = await self._claimed_task(metadata, execution_id, agent_id, allow_expired=True)
        if task is None:
            await self._stale(metadata, execution_id, error)
            return
        task["failure_count"] = int(task.get("failure_count", 0)) + 1
        await self._record_attempt(task, execution_id, agent_id, "failed", error=error)
        task.update({
            "status": "failed", "execution_id": execution_id, "lease_expires_at": None,
        })
        await self._write(task, agent_id)
        await self.blackboard.write(
            "failures", f"task:{task['id']}:{execution_id}", f"任务失败：{error}",
            detail=json.dumps({
                "task_id": task["id"], "position_id": task["position_id"],
                "claim_id": task["claim_id"], "execution_id": execution_id,
                "error": error, "failure_count": task["failure_count"],
            }, ensure_ascii=False), source=agent_id,
        )
        await self.runtime.activity_log.append(
            self.project_id, "task_output", action="成员产出", result="failed",
            actor="member", agent_id=agent_id, task_id=task["id"],
            detail={"execution_id": execution_id, "error": error},
        )
        if agent_id != self.runtime.leader_id_card:
            await self.engine.invoke(
                "task_failed",
                f"岗位任务 {task['id']} 失败（连续 {task['failure_count']} 次）：{error}",
                self.runtime.leader_id_card,
                metadata={"failed_task_id": task["id"], "execution_id": execution_id},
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
        await self._write(task, "system")

    async def _execution_for_claim(self, task: dict) -> Optional[dict]:
        if task.get("execution_id"):
            return await self.engine.get_execution(task["execution_id"])
        rows = await self.db.fetch_all(
            "SELECT * FROM agent_executions WHERE project_id = ? AND trigger_type = 'task_ready' "
            "ORDER BY created_at ASC",
            (self.project_id,),
        )
        for record in rows:
            event = await self.db.fetch_one(
                "SELECT payload FROM runtime_events WHERE event_id = ?",
                (record["trigger_event_id"],),
            )
            metadata = _loads((event or {}).get("payload", "{}")).get("metadata") or {}
            if metadata.get("task_id") == task["id"] and metadata.get("claim_id") == task.get("claim_id"):
                return record
        return None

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
            record = await self._execution_for_claim(task)
            if record is not None:
                running = self.engine._running.get(record["execution_id"])
                if running is not None:
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)
                elif record["status"] not in ("succeeded", "failed", "cancelled"):
                    await self.engine._finish(record, "cancelled", error="claim_expired")
            current = await self.get(task["id"])
            if (
                current is None or current.get("claim_id") != task.get("claim_id")
                or current["status"] not in ("claimed", "running", "cancelled")
            ):
                continue
            agent_id = current.get("claimed_agent_id") or "system"
            current["failure_count"] = int(current.get("failure_count", 0)) + 1
            await self._record_attempt(
                current, record["execution_id"] if record else uuid.uuid4().hex,
                agent_id, "failed", error="claim_expired",
            )
            current.update({"status": "failed", "lease_expires_at": None})
            await self._write(current, "system")
            await self.blackboard.write(
                "failures", f"task:{current['id']}:claim-expired:{current['claim_id']}",
                "任务认领已过期，原执行停止后标记失败",
                detail=json.dumps({
                    "event": "claim_expired", "task_id": current["id"],
                    "claim_id": current["claim_id"],
                    "execution_id": current.get("execution_id"),
                }, ensure_ascii=False), source="system",
            )

    async def retry(self, task_id: str, source: str) -> dict:
        task = await self.get(task_id)
        if task is None:
            return {"success": False, "error": "任务不存在"}
        if task["status"] not in ("failed", "cancelled"):
            return {"success": False, "error": "只有失败或取消的任务可以重试"}
        task.update({
            "status": "ready", "failure_count": 0, "claim_id": None,
            "execution_id": None, "claimed_agent_id": None, "lease_expires_at": None,
        })
        await self._write(task, source)
        await self.schedule_ready()
        return {"success": True, "task": await self.get(task_id)}

    async def task_instruction(self, task_id: str, fallback: str, agent_id: str) -> str:
        task = await self.get(task_id)
        if task is None:
            raise RuntimeError("context_unavailable: 当前任务不存在")
        position = await self.get_position(task.get("position_id", ""))
        if position is None:
            raise RuntimeError("context_unavailable: 当前任务的负责岗位不存在")
        detail = await self.detail(task_id)
        lines = [
            f"【岗位职责】\n岗位：{position['title']}\n职责：{position.get('responsibility') or '未设置'}",
            f"【当前任务】\n任务标识：{task['id']}\n任务标题：{task['title']}\n"
            f"任务说明：{task['description']}",
            "【交付要求】\n"
            "必须产出真实产物，并在回复里给出产物相对路径、关键结果和可核查证据；"
            "文件类成果保存到工作区任务指定的路径。完成前自检产物存在且非空，"
            "不得用口头说明代替产物；任务是否通过由后续独立质检/验收决定。",
        ]
        prior = detail["attempts"]
        if prior:
            attempts = ["【此前尝试】"]
            for attempt in prior:
                text = (attempt["output"] or attempt["error"] or "")[:500]
                attempts.append(f"- 第 {attempt['attempt']} 次（{attempt['status']}）：{text}")
            lines.append("\n".join(attempts))
        related = []
        for block in ("artifacts", "facts"):
            rows = await self.blackboard.read(
                block=block, limit=100, viewer_role="agent", viewer_agent_id=agent_id,
            )
            for row in rows:
                if row["key"].startswith(f"task:{task_id}"):
                    related.append(f"- {row['summary']}")
        if related:
            lines.append("【相关资料】\n" + "\n".join(related))
        lines.append(
            "请完成这个岗位任务，返回结果摘要、产物位置、验收证据以及值得保存的个人成长。"
            "不要只给口头计划或未验证的结论。"
        )
        return "\n\n".join(lines)
