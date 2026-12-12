"""Bounded background worker dispatching independent investigation roots.

Each active root runs in its own worker thread with a dedicated graph-checkpoint
connection, capped at ``max_workers`` concurrent roots so bursts queue cleanly in
PostgreSQL instead of exhausting database connections.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager

from .budgets import ROOT_WATCHDOG_SECONDS
from .contracts import AgentTask
from .runtime.workflow import AgentService
from .store import TERMINAL

logger = logging.getLogger(__name__)

DEFAULT_MAX_INVESTIGATION_WORKERS = 4


class AgentWorker:
    """Dispatch independent roots up to ``max_workers``, each with its own checkpointer.

    Report-to-map extraction happens after investigation completion and reports
    its own errors; visualization failure must not erase the accepted report.
    """

    def __init__(
        self,
        service: AgentService,
        map_report: Callable[[AgentTask], str | None] | None = None,
        *,
        service_factory: Callable[[str], AbstractContextManager[AgentService]],
        max_workers: int = DEFAULT_MAX_INVESTIGATION_WORKERS,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be at least 1")
        self.service = service
        self.service_factory = service_factory
        self.map_report = map_report
        self.max_workers = max_workers
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self._workers: dict[str, threading.Thread] = {}
        self._failed_roots: set[str] = set()
        self._mapping_roots: set[str] = set()
        self._mapping_errors: dict[str, str] = {}
        self._dispatcher_failed = False

    @property
    def error(self) -> str | None:
        with self._lock:
            return "agent_worker_failed" if self._dispatcher_failed or self._failed_roots else None

    @property
    def mapping_error(self) -> str | None:
        with self._lock:
            return next(iter(self._mapping_errors.values()), None)

    @property
    def active_workers(self) -> int:
        with self._lock:
            return sum(thread.is_alive() for thread in self._workers.values()) - len(
                self._mapping_roots
            )

    def start(self) -> None:
        self.thread = threading.Thread(
            target=self.run,
            name="subsea-investigation-dispatcher",
            daemon=True,
        )
        self.thread.start()

    def _map_one(self, task: AgentTask) -> None:
        if task.report_schema == "structured-map-v1":
            return
        # A failed map extraction must not invalidate the accepted report or
        # block other investigation roots.
        if self.map_report is None:
            return
        with self._lock:
            self._mapping_roots.add(task.root_id)
        error_code = None
        try:
            error_code = self.map_report(task)
        except Exception:
            logger.exception("Background report mapping failed; investigations remain available")
            error_code = "mapping_worker_failed"
            self.service.store.publish_event(
                task.generation_id,
                "mapping.completed",
                {"status": "failed", "error_code": "mapping_worker_failed"},
                task_id=task.id,
                snapshot_id=task.snapshot_id,
            )
        finally:
            with self._lock:
                if error_code:
                    self._mapping_errors[task.root_id] = error_code
                else:
                    self._mapping_errors.pop(task.root_id, None)
                self._mapping_roots.discard(task.root_id)

    def _investigate(self, root_id: str) -> None:
        try:
            with self.service_factory(root_id) as service:
                while not self._stop.is_set():
                    if self.service.store.get_task(root_id).state in TERMINAL:
                        break
                    progressed = service.run_once()
                    root = self.service.store.get_task(root_id)
                    if root.state in TERMINAL:
                        self._map_one(root)
                        break
                    if not progressed:
                        self._stop.wait(0.25)
        except Exception:
            logger.exception("Investigation worker failed root_id=%s", root_id)
            with self._lock:
                self._failed_roots.add(root_id)
            try:
                root = self.service.store.get_task(root_id)
                self.service.store.publish_event(
                    root.generation_id,
                    "agent.worker_failed",
                    {"error_code": "agent_worker_failed"},
                    task_id=root.id,
                    snapshot_id=root.snapshot_id,
                )
            except Exception:
                logger.exception("Could not persist worker failure root_id=%s", root_id)
            self._stop.wait(1)
        else:
            with self._lock:
                self._failed_roots.discard(root_id)

    def _dispatch_once(self) -> None:
        roots = self.service.store.pending_root_ids()
        with self._lock:
            self._dispatcher_failed = False
            self._failed_roots.intersection_update(roots)
            self._workers = {
                root_id: thread for root_id, thread in self._workers.items() if thread.is_alive()
            }
            for root_id in roots:
                if root_id in self._workers:
                    continue
                if len(self._workers) >= self.max_workers:
                    break
                thread = threading.Thread(
                    target=self._investigate,
                    args=(root_id,),
                    name=f"subsea-investigation-{root_id}",
                    daemon=True,
                )
                self._workers[root_id] = thread
                thread.start()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self._dispatch_once()
            except Exception:
                logger.exception("Investigation dispatch failed; pending work will be retried")
                with self._lock:
                    self._dispatcher_failed = True
                self._stop.wait(1)
            else:
                self._stop.wait(0.25)

    def close(self) -> None:
        self._stop.set()
        deadline = time.monotonic() + ROOT_WATCHDOG_SECONDS
        if self.thread:
            self.thread.join(timeout=10)
        with self._lock:
            threads = list(self._workers.values())
        for thread in threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                logger.error("Agent worker exceeded its root deadline during shutdown")
