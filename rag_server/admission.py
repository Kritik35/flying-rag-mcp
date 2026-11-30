from __future__ import annotations
"""Bounded admission control and per-request worker lifecycle tracing (F38)."""

import asyncio
import json
import os
import threading
import time
from pathlib import Path


class LifecycleTracer:
    """Thread-safe JSONL lifecycle tracer for per-request ordering audits."""

    def __init__(self, path: str | Path | None) -> None:
        self.path = Path(path) if path else None
        self._lock = threading.Lock()

    def emit(self, event: str, **fields) -> None:
        if not self.path:
            return
        row = {
            "t": time.time(),
            "mono": time.perf_counter(),
            "event": event,
            "pid": os.getpid(),
            **fields,
        }
        line = json.dumps(row, ensure_ascii=False) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line)


class AdmissionController:
    """Bounded concurrency & waiting queue with truthful synchronous completion tracking."""

    def __init__(
        self,
        max_active: int = 1,
        max_queue: int = 2,
        tracer: LifecycleTracer | None = None,
    ) -> None:
        self.max_active = max(1, int(max_active))
        self.max_queue = max(0, int(max_queue))
        self.max_admitted = self.max_active + self.max_queue
        self.slots = asyncio.Semaphore(self.max_active)
        self.admitted = 0
        self.active_workers = 0
        self.rejected_busy = 0
        self.rejected_shutdown = 0
        self.completed_workers = 0
        self.cancelled_queued = 0
        self.cancelled_active = 0
        self.shutting_down = False
        self._in_flight: set[asyncio.Task] = set()
        self.tracer = tracer

    def begin_shutdown(self) -> None:
        self.shutting_down = True
        if self.tracer:
            self.tracer.emit(
                "shutdown_initiated",
                active=self.active_workers,
                admitted=self.admitted,
            )

    async def execute(self, worker_fn, req_id: str, session_hint: str, tool_name: str, args: dict):
        if self.shutting_down:
            self.rejected_shutdown += 1
            if self.tracer:
                self.tracer.emit("admission_rejected_shutdown", req=req_id, session=session_hint, tool=tool_name)
            return {"_busy": True, "status": "shutting_down", "message": "Service is shutting down."}

        if self.admitted >= self.max_admitted:
            self.rejected_busy += 1
            if self.tracer:
                self.tracer.emit("admission_rejected", req=req_id, session=session_hint, tool=tool_name)
            return {"_busy": True, "status": "busy", "message": "Admission limit reached (server busy)."}

        self.admitted += 1
        q_start = time.perf_counter()
        if self.tracer:
            self.tracer.emit("queued", req=req_id, session=session_hint, tool=tool_name, admitted=self.admitted)

        try:
            await self.slots.acquire()
        except BaseException:
            self.admitted -= 1
            self.cancelled_queued += 1
            if self.tracer:
                self.tracer.emit("cancelled_while_queued", req=req_id, session=session_hint, tool=tool_name)
            raise

        # If shutdown started while waiting in queue, release slot cleanly without starting new work
        if self.shutting_down:
            self.slots.release()
            self.admitted -= 1
            self.rejected_shutdown += 1
            if self.tracer:
                self.tracer.emit("queued_rejected_on_shutdown", req=req_id, session=session_hint, tool=tool_name)
            return {"_busy": True, "status": "shutting_down", "message": "Service is shutting down."}

        queue_wait_ms = (time.perf_counter() - q_start) * 1000.0
        self.active_workers += 1
        sync_finished_evt = threading.Event()
        if self.tracer:
            self.tracer.emit(
                "worker_start",
                req=req_id,
                session=session_hint,
                tool=tool_name,
                queue_wait_ms=round(queue_wait_ms, 3),
                active=self.active_workers,
            )

        def _sync_guarded():
            try:
                return worker_fn(tool_name, args)
            finally:
                # Signal and trace ONLY upon actual return/exit of the synchronous worker function.
                sync_finished_evt.set()
                if self.tracer:
                    self.tracer.emit(
                        "worker_finish",
                        req=req_id,
                        session=session_hint,
                        tool=tool_name,
                        sync_exited=True,
                    )

        async def _run_guarded():
            return await asyncio.to_thread(_sync_guarded)

        worker_task = asyncio.create_task(_run_guarded())
        self._in_flight.add(worker_task)

        def _release_slot(t: asyncio.Task) -> None:
            # Never release slot if synchronous worker hasn't exited.
            if not sync_finished_evt.is_set():
                sync_finished_evt.wait(timeout=5.0)
            self._in_flight.discard(t)
            self.active_workers -= 1
            self.slots.release()
            self.admitted -= 1
            self.completed_workers += 1
            if self.tracer:
                self.tracer.emit(
                    "slot_released",
                    req=req_id,
                    session=session_hint,
                    tool=tool_name,
                    active=self.active_workers,
                    admitted=self.admitted,
                    sync_exited=sync_finished_evt.is_set(),
                )
            if not t.cancelled():
                t.exception()

        worker_task.add_done_callback(_release_slot)
        try:
            return await asyncio.shield(worker_task)
        except BaseException:
            if not worker_task.done():
                self.cancelled_active += 1
                if self.tracer:
                    self.tracer.emit(
                        "client_cancelled_worker_still_running",
                        req=req_id,
                        session=session_hint,
                        tool=tool_name,
                        active=self.active_workers,
                    )
            raise

    async def drain(self, timeout: float = 15.0) -> dict:
        if not self._in_flight:
            return {"drained_remaining": 0, "forced_timeout": False, "active_workers": 0, "admitted": 0}
        pending = list(self._in_flight)
        _, still = await asyncio.wait(pending, timeout=timeout)
        rem = len(still)
        if rem > 0 and self.tracer:
            self.tracer.emit("drain_timeout_workers_still_running", remaining=rem, active=self.active_workers)
        return {
            "drained_remaining": rem,
            "forced_timeout": rem > 0,
            "active_workers": self.active_workers,
            "admitted": self.admitted,
        }
