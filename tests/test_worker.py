"""Offline unit tests for bounded AgentWorker root concurrency."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from subsea_copilot.worker import AgentWorker


def test_agent_worker_enforces_max_concurrent_roots() -> None:
    started = threading.Barrier(2)
    release = threading.Event()
    active = 0
    peak = 0
    completed: list[str] = []
    lock = threading.Lock()
    states = {f"root-{i}": "PENDING" for i in range(4)}

    class FakeStore:
        def pending_root_ids(self) -> list[str]:
            with lock:
                return [rid for rid, state in states.items() if state == "PENDING"]

        def get_task(self, root_id: str) -> Any:
            with lock:
                return SimpleNamespace(
                    id=root_id,
                    root_id=root_id,
                    state=states[root_id],
                    report_schema="structured-map-v1",
                )

    store = FakeStore()

    @contextmanager
    def make_service(root_id: str):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        if root_id in {"root-0", "root-1"}:
            started.wait(timeout=5)
            release.wait(timeout=5)

        class RootRunner:
            def run_once(self) -> bool:
                with lock:
                    states[root_id] = "SUCCEEDED"
                    completed.append(root_id)
                return True

        try:
            yield RootRunner()
        finally:
            with lock:
                active -= 1

    worker = AgentWorker(
        SimpleNamespace(store=store),  # type: ignore[arg-type]
        service_factory=make_service,  # type: ignore[arg-type]
        max_workers=2,
    )
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while worker.active_workers < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert worker.active_workers == 2
        time.sleep(0.35)
        assert peak == 2
        release.set()
        deadline = time.monotonic() + 5
        while len(completed) < 4 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert sorted(completed) == ["root-0", "root-1", "root-2", "root-3"]
        assert peak == 2
    finally:
        release.set()
        worker.close()


def test_agent_worker_rejects_invalid_max_workers() -> None:
    with pytest.raises(ValueError, match="max_workers"):
        AgentWorker(
            SimpleNamespace(),  # type: ignore[arg-type]
            service_factory=lambda _root: None,  # type: ignore[arg-type]
            max_workers=0,
        )
