"""Фоновые поиски в памяти процесса (поиск может идти минутами).

Ограничение: работает на ОДНОМ инстансе (Render: 1 instance). Для нескольких
инстансов хранилище нужно вынести в Redis.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from app.errors import SkyLuxError
from app.search_service import Progress

log = logging.getLogger(__name__)

JobStatus = Literal["running", "done", "failed"]


@dataclass
class Job:
    id: str
    created: float
    status: JobStatus = "running"
    completed: int = 0
    total: int = 0
    current: str | None = None
    result: Any = None
    error: dict[str, object] | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    def public(self) -> dict[str, object]:
        return {
            "jobId": self.id,
            "status": self.status,
            "completed": self.completed,
            "total": self.total,
            "current": self.current,
            "result": self.result,
            "error": self.error,
        }


class TooManyJobs(SkyLuxError):
    code = "too_many_jobs"
    http_status = 429


class JobStore:
    def __init__(self, *, max_running: int = 4, ttl_sec: float = 3600, max_jobs: int = 200) -> None:
        self._jobs: dict[str, Job] = {}
        self._max_running = max_running
        self._ttl = ttl_sec
        self._max_jobs = max_jobs

    def get(self, job_id: str) -> Job | None:
        self._gc()
        return self._jobs.get(job_id)

    def start(self, run: Callable[[Callable[[Progress], None]], Awaitable[Any]]) -> Job:
        self._gc()
        running = sum(1 for j in self._jobs.values() if j.status == "running")
        if running >= self._max_running:
            raise TooManyJobs(f"уже выполняется {running} поисков, попробуйте позже")
        job = Job(id=uuid.uuid4().hex, created=time.monotonic())

        def on_progress(p: Progress) -> None:
            job.completed, job.total, job.current = p.completed, p.total, p.current

        async def runner() -> None:
            try:
                job.result = await run(on_progress)
                job.status = "done"
            except SkyLuxError as exc:
                job.status, job.error = "failed", exc.to_dict()
            except Exception:  # noqa: BLE001 - фоновая задача не должна умирать молча
                log.exception("job %s crashed", job.id)
                job.status, job.error = "failed", {"code": "internal_error", "message": "internal error"}

        job.task = asyncio.create_task(runner(), name=f"job-{job.id}")
        self._jobs[job.id] = job
        return job

    def _gc(self) -> None:
        now = time.monotonic()
        for jid in [j.id for j in self._jobs.values() if j.status != "running" and now - j.created > self._ttl]:
            del self._jobs[jid]
        while len(self._jobs) > self._max_jobs:
            oldest = next((j for j in self._jobs.values() if j.status != "running"), None)
            if oldest is None:
                break
            del self._jobs[oldest.id]

    async def shutdown(self) -> None:
        tasks = [j.task for j in self._jobs.values() if j.task and not j.task.done()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
