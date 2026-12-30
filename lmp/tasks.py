"""Long operations with progress. The page polls them; finished ones stay listed for a while."""

import asyncio
import logging
import time
import uuid

from .util import LmpError

log = logging.getLogger("lora_manager_plus")

KEEP = 20
MAX_ERRORS = 50


class Task:
    def __init__(self, kind):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.status = "running"
        self.total = 0
        self.done = 0
        self.ok = 0
        self.failed = 0
        self.current = ""
        self.errors = []
        self.result = {}
        self.started_at = time.time()
        self.finished_at = None
        self.cancelled = False
        self._job = None

    def fail(self, name, code, params=None):
        """Count one failed item and remember why."""
        self.failed += 1
        if len(self.errors) < MAX_ERRORS:
            self.errors.append({"name": name, "code": code, "params": params or {}})

    async def wait(self):
        await asyncio.wait([self._job])

    def as_dict(self):
        return {key: getattr(self, key) for key in (
            "id", "kind", "status", "total", "done", "ok", "failed", "current", "errors", "result",
            "started_at", "finished_at")}


class TaskManager:
    def __init__(self):
        self._tasks = {}

    def start(self, kind, coro_fn, *, exclusive=True):
        """Run coro_fn(task) in the background. It should stop between two items when task.cancelled is set."""
        if exclusive and any(t.kind == kind and t.status == "running" for t in self._tasks.values()):
            raise LmpError("task_running", status=409, params={"kind": kind})
        task = Task(kind)
        self._tasks[task.id] = task
        task._job = asyncio.create_task(self._run(task, coro_fn))
        finished = [t.id for t in self._tasks.values() if t.status != "running"]
        for task_id in finished[:max(0, len(self._tasks) - KEEP)]:
            del self._tasks[task_id]
        return task

    async def _run(self, task, coro_fn):
        try:
            await coro_fn(task)
            task.status = "cancelled" if task.cancelled else "done"
        except asyncio.CancelledError:
            task.status = "cancelled"
            raise
        except LmpError as error:
            task.status = "error"
            task.errors.append({"name": "", **error.as_dict()})
        except Exception:
            log.exception("task %s failed", task.kind)
            task.status = "error"
            task.errors.append({"name": "", "code": "internal", "params": {}})
        finally:
            task.current = ""
            task.finished_at = time.time()

    def list(self):
        return list(self._tasks.values())[::-1]

    def get(self, task_id):
        task = self._tasks.get(task_id)
        if task is None:
            raise LmpError("not_found", status=404)
        return task

    def cancel(self, task_id):
        self.get(task_id).cancelled = True

    async def close(self):
        jobs = [t._job for t in self._tasks.values() if t.status == "running"]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
