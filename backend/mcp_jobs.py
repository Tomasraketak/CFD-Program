"""Background jobs for MCP clients.

A solve or a sweep takes far longer than an AI client is willing to wait for
one tool call, so the client would give up while the machine carried on with
nobody listening. A job returns an id at once; the client asks about it later.

Jobs run one at a time: two solves side by side would fight over the same
cores and memory. They live in the server process, so they end with it -- the
results they already wrote stay in the run registry.
"""

from __future__ import annotations

import queue
import threading
import time
import uuid
from collections import deque
from typing import Any, Callable

from backend.runner import cancel_all_runs

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"

_FINISHED = (DONE, FAILED, CANCELLED)

# How often a cancelled job's solver is stopped again. A sweep starts the next
# point by itself, and that one has to be stopped too.
_CANCEL_INTERVAL_S = 0.5

_LOG_LINES = 40


class Job:
    """One tool call running in the background."""

    def __init__(self, tool: str, function: Callable[[], dict[str, Any]]) -> None:
        self.job_id = f"job-{uuid.uuid4().hex[:8]}"
        self.tool = tool
        self.function = function
        self.state = QUEUED
        self.result: dict[str, Any] | None = None
        self.created = time.time()
        self.started: float | None = None
        self.ended: float | None = None
        self.cancel_requested = False
        self.log: deque[str] = deque(maxlen=_LOG_LINES)
        self.iteration: Any = None
        self.done = threading.Event()

    def as_dict(self, log_lines: int = 0) -> dict[str, Any]:
        end = self.ended or time.time()
        info: dict[str, Any] = {
            "job_id": self.job_id,
            "tool": self.tool,
            "state": self.state,
            "elapsed_s": round(end - self.started, 1) if self.started else 0.0,
            "cancel_requested": self.cancel_requested,
        }
        if self.iteration is not None:
            info["solver_iteration"] = self.iteration
        if log_lines > 0:
            info["solver_log"] = list(self.log)[-log_lines:]
        if self.state in _FINISHED:
            info["result"] = self.result
        return info


class JobManager:
    """A queue of jobs served by one worker thread."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._queue: queue.Queue[Job] = queue.Queue()
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None
        self._current: Job | None = None

    def submit(self, tool: str, function: Callable[[], dict[str, Any]]) -> Job:
        job = Job(tool, function)
        with self._lock:
            self._jobs[job.job_id] = job
            self._queue.put(job)
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._serve, daemon=True)
                self._worker.start()
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def all(self) -> list[Job]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda job: job.created)

    def cancel(self, job_id: str) -> Job | None:
        """Ask a job to stop. A queued one never starts."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state in _FINISHED:
                return job
            job.cancel_requested = True
            if job.state == QUEUED:
                self._finish(job, CANCELLED, None)
                return job
        threading.Thread(target=self._keep_cancelling, args=(job,), daemon=True).start()
        return job

    def observe(self, kind: str, payload: Any) -> None:
        """Solver events, recorded against whichever job is running."""
        job = self._current
        if job is None:
            return
        if kind == "line":
            job.log.append(str(payload))
        elif kind == "iteration":
            job.iteration = getattr(payload, "iteration", None)

    def _keep_cancelling(self, job: Job) -> None:
        while not job.done.is_set():
            cancel_all_runs()
            job.done.wait(_CANCEL_INTERVAL_S)

    def _finish(self, job: Job, state: str, result: dict[str, Any] | None) -> None:
        job.state = state
        job.result = result
        job.ended = time.time()
        job.done.set()

    def _serve(self) -> None:
        while True:
            job = self._queue.get()
            with self._lock:
                if job.state != QUEUED:
                    continue
                job.state = RUNNING
                job.started = time.time()
                self._current = job
            try:
                result = job.function()
                state = DONE if result.get("ok", True) else FAILED
            except BaseException as error:  # noqa: BLE001 - the worker must live
                result = {"ok": False, "error": f"{type(error).__name__}: {error}"}
                state = FAILED
            self._current = None
            self._finish(job, CANCELLED if job.cancel_requested else state, result)
