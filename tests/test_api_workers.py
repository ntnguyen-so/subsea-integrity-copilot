"""Use controlled thread events to verify root dispatch and independent map failures."""

from contextlib import contextmanager
from datetime import timedelta
from threading import Event
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from subsea_copilot import api
from subsea_copilot.api import AgentWorker
from subsea_copilot.config import Settings
from subsea_copilot.contracts import AgentTask, utc_now
from subsea_copilot.runtime.workflow import AgentService


def report_task(identifier="report"):
    return AgentTask(
        id=identifier,
        root_id=identifier,
        generation_id="replay",
        snapshot_id="window",
        site_id="northsea",
        role="operator_response",
        purpose="answer_incident_question",
        question="Explain the measured pressure pattern.",
        mode="scripted",
        deadline=utc_now() + timedelta(minutes=5),
    )


def test_roots_run_independently_up_to_max_workers_cap():
    primary = MagicMock(spec=AgentService)
    primary.store = MagicMock()
    roots = {f"root-{index}": report_task(f"root-{index}") for index in range(8)}
    started = {identifier: Event() for identifier in roots}
    release = Event()
    contexts = []
    primary.store.pending_root_ids.return_value = list(roots)
    primary.store.get_task.side_effect = roots.__getitem__

    @contextmanager
    def factory(root_id):
        service = MagicMock(spec=AgentService)
        contexts.append(service)

        def run_once():
            started[root_id].set()
            assert release.wait(5)
            return False

        service.run_once.side_effect = run_once
        yield service

    worker = AgentWorker(primary, service_factory=factory, max_workers=4)
    worker.start()
    try:
        assert all(started[f"root-{index}"].wait(5) for index in range(4))
        assert worker.active_workers == 4
        assert len({id(service) for service in contexts}) == 4
        assert not any(started[f"root-{index}"].is_set() for index in range(4, 8))
        assert not release.is_set()
    finally:
        release.set()
        worker.close()
    assert worker.error is None


def test_slow_map_does_not_block_a_newly_admitted_investigation():
    primary = MagicMock(spec=AgentService)
    primary.store = MagicMock()
    first, second = report_task("first"), report_task("second")
    admitted, mapping_started, second_started, release = Event(), Event(), Event(), Event()
    primary.store.pending_root_ids.side_effect = lambda: (
        (["first"] if first.state == "QUEUED" else []) + (["second"] if admitted.is_set() else [])
    )
    primary.store.get_task.side_effect = {"first": first, "second": second}.__getitem__

    @contextmanager
    def factory(root_id):
        service = MagicMock(spec=AgentService)

        def run_once():
            if root_id == "first":
                first.state = "SUCCEEDED"
                return True
            second_started.set()
            assert release.wait(5)
            return False

        service.run_once.side_effect = run_once
        yield service

    def map_report(task):
        mapping_started.set()
        assert release.wait(5)

    worker = AgentWorker(primary, map_report, service_factory=factory)
    worker.start()
    try:
        assert mapping_started.wait(5)
        admitted.set()
        assert second_started.wait(5)
        assert not release.is_set()
    finally:
        release.set()
        worker.close()
    assert worker.error is None


def test_mapping_failure_is_reported_without_stopping_dispatch():
    primary = MagicMock(spec=AgentService)
    primary.store = MagicMock()
    task = report_task()
    primary.store.pending_root_ids.side_effect = lambda: [task.id] if task.state == "QUEUED" else []
    primary.store.get_task.return_value = task
    published = Event()
    primary.store.publish_event.side_effect = lambda *args, **kwargs: published.set()

    @contextmanager
    def factory(root_id):
        service = MagicMock(spec=AgentService)

        def run_once():
            task.state = "SUCCEEDED"
            return True

        service.run_once.side_effect = run_once
        yield service

    worker = AgentWorker(
        primary,
        MagicMock(side_effect=ValueError("Invalid source binding")),
        service_factory=factory,
    )
    worker.start()
    try:
        assert published.wait(5)
    finally:
        worker.close()
    assert worker.error is None
    assert worker.mapping_error == "mapping_worker_failed"
    primary.store.publish_event.assert_called_once_with(
        task.generation_id,
        "mapping.completed",
        {"status": "failed", "error_code": "mapping_worker_failed"},
        task_id=task.id,
        snapshot_id=task.snapshot_id,
    )


def test_mapping_health_retains_each_roots_failure():
    primary = MagicMock(spec=AgentService)
    primary.store = MagicMock()
    first, second = report_task("first"), report_task("second")
    mapping = MagicMock(side_effect=["mapping_evidence_invalid", None, None])
    worker = AgentWorker(primary, mapping, service_factory=MagicMock())

    worker._map_one(first)
    assert worker.mapping_error == "mapping_evidence_invalid"
    worker._map_one(second)
    assert worker.mapping_error == "mapping_evidence_invalid"
    worker._map_one(first)
    assert worker.mapping_error is None
    assert worker.active_workers == 0


def test_reviewed_structured_report_never_starts_a_mapping_worker():
    primary = MagicMock(spec=AgentService)
    primary.store = MagicMock()
    mapping = MagicMock()
    worker = AgentWorker(primary, mapping, service_factory=MagicMock())
    task = report_task().model_copy(update={"report_schema": "structured-map-v1"})
    worker._map_one(task)
    mapping.assert_not_called()
    primary.store.publish_event.assert_not_called()
    assert worker.mapping_error is None
    assert worker.active_workers == 0


@pytest.mark.parametrize("failure_stage", ["service", "iteration"])
def test_transient_worker_failure_retries_pending_root_without_restart(failure_stage):
    primary = MagicMock(spec=AgentService)
    primary.store = MagicMock()
    task = report_task()
    completed = Event()
    primary.store.pending_root_ids.side_effect = lambda: (
        [task.id] if task.state not in {"SUCCEEDED", "FAILED"} else []
    )
    primary.store.get_task.return_value = task
    attempts = 0

    @contextmanager
    def factory(root_id):
        nonlocal attempts
        assert root_id == task.id
        attempts += 1
        if attempts == 1 and failure_stage == "service":
            raise RuntimeError("Temporary checkpoint connection failure")
        service = MagicMock(spec=AgentService)

        def run_once():
            if attempts == 1:
                raise RuntimeError("Temporary store failure after claiming work")
            task.state = "SUCCEEDED"
            completed.set()
            return True

        service.run_once.side_effect = run_once
        yield service

    worker = AgentWorker(primary, service_factory=factory)
    worker.start()
    try:
        assert completed.wait(5)
    finally:
        worker.close()
    assert attempts == 2
    assert task.state == "SUCCEEDED"
    assert worker.error is None
    primary.store.publish_event.assert_called_once_with(
        task.generation_id,
        "agent.worker_failed",
        {"error_code": "agent_worker_failed"},
        task_id=task.id,
        snapshot_id=task.snapshot_id,
    )


def test_dispatcher_recovers_from_transient_store_failure():
    primary = MagicMock(spec=AgentService)
    primary.store = MagicMock()
    task = report_task()
    completed = Event()
    polls = 0

    def pending():
        nonlocal polls
        polls += 1
        if polls == 1:
            raise RuntimeError("Temporary database connection failure")
        return [task.id] if task.state == "QUEUED" else []

    primary.store.pending_root_ids.side_effect = pending
    primary.store.get_task.return_value = task

    @contextmanager
    def factory(root_id):
        assert root_id == task.id
        service = MagicMock(spec=AgentService)

        def run_once():
            task.state = "SUCCEEDED"
            completed.set()
            return True

        service.run_once.side_effect = run_once
        yield service

    worker = AgentWorker(primary, service_factory=factory)
    worker.start()
    try:
        assert completed.wait(5)
    finally:
        worker.close()
    assert polls >= 2
    assert task.state == "SUCCEEDED"
    assert worker.error is None


def test_shutdown_uses_one_deadline_for_all_investigations(monkeypatch, caplog):
    from subsea_copilot import worker as worker_module

    worker = AgentWorker(MagicMock(spec=AgentService), service_factory=MagicMock())
    first, second = MagicMock(), MagicMock()
    first.is_alive.return_value = True
    second.is_alive.return_value = False
    worker._workers = {"first": first, "second": second}
    monkeypatch.setattr(worker_module, "ROOT_WATCHDOG_SECONDS", 10)
    monkeypatch.setattr(
        worker_module.time, "monotonic", MagicMock(side_effect=[100.0, 102.0, 111.0])
    )

    worker.close()

    first.join.assert_called_once_with(timeout=8.0)
    second.join.assert_called_once_with(timeout=0.0)
    assert worker._stop.is_set()
    assert "exceeded its root deadline" in caplog.text


@pytest.fixture
def application_resources(monkeypatch, tmp_path):
    store, telemetry, monitor, worker, checkpoint = (MagicMock() for _ in range(5))
    close_hosts = MagicMock()
    monkeypatch.setattr(api, "Store", MagicMock(return_value=store))
    monkeypatch.setattr(api, "Telemetry", MagicMock(return_value=telemetry))
    monkeypatch.setattr(api, "SessionManager", MagicMock())
    monkeypatch.setattr(api, "AgentService", MagicMock())
    monkeypatch.setattr(api, "Monitor", MagicMock(return_value=monitor))
    monkeypatch.setattr(api, "AgentWorker", MagicMock(return_value=worker))
    monkeypatch.setattr(api, "postgres_checkpointer", MagicMock(return_value=checkpoint))
    monkeypatch.setattr("subsea_copilot.llm.copilot_sdk.close_hosts", close_hosts)
    settings = Settings(
        database_dsn="unused",
        tools_dsn="unused",
        checkpoint_dsn="unused",
        admin_dsn="unused",
        app_password="unused",
        tools_password="unused",
        checkpoint_password="unused",
        operator_password="unused",
        runtime_dir=tmp_path,
    )
    return settings, store, telemetry, monitor, worker, checkpoint, close_hosts


@pytest.mark.parametrize("stage", ["checkpoint", "monitor", "worker"])
def test_startup_failure_closes_acquired_resources(application_resources, stage):
    settings, store, telemetry, monitor, worker, checkpoint, close_hosts = application_resources
    failing = {
        "checkpoint": checkpoint.__enter__,
        "monitor": monitor.start,
        "worker": worker.start,
    }[stage]
    failing.side_effect = RuntimeError("startup failed")

    with pytest.raises(RuntimeError, match="startup failed"):
        with TestClient(api.create_app(settings)):
            pass

    store.close.assert_called_once()
    telemetry.close.assert_called_once()
    close_hosts.assert_called_once()
    if stage != "checkpoint":
        monitor.close.assert_called_once()
        worker.close.assert_called_once()
        checkpoint.__exit__.assert_called_once()


def test_shutdown_failure_still_closes_other_resources(application_resources):
    settings, store, telemetry, monitor, worker, checkpoint, close_hosts = application_resources
    worker.close.side_effect = RuntimeError("worker cleanup failed")

    with pytest.raises(RuntimeError, match="worker cleanup failed"):
        with TestClient(api.create_app(settings)):
            pass

    monitor.close.assert_called_once()
    checkpoint.__exit__.assert_called_once()
    close_hosts.assert_called_once()
    telemetry.close.assert_called_once()
    store.close.assert_called_once()


def test_failed_mapping_result_reaches_worker_health(application_resources, monkeypatch):
    settings, store, _, _, _, _, _ = application_resources
    monkeypatch.setattr(api, "CopilotCLIChatModel", MagicMock())
    monkeypatch.setattr(
        api,
        "prepare_report_mapping",
        MagicMock(return_value={"status": "failed", "error_code": "mapper_timeout"}),
    )
    task = MagicMock(
        mode="live",
        state="SUCCEEDED",
        role="operator_response",
        parent_id=None,
        id="report",
        generation_id="replay",
        snapshot_id="window",
    )

    with TestClient(api.create_app(settings)):
        mapping = api.AgentWorker.call_args.args[1]
        assert mapping(task) == "mapper_timeout"
        store.publish_event.assert_called_once_with(
            "replay",
            "mapping.completed",
            {"status": "failed"},
            task_id="report",
            snapshot_id="window",
        )
