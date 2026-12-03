"""Validate fictional corpus schema, UTC clocks, asset IDs and revision boundaries.

Private scenario routing must not leak into public serialization; pressure caches must
preserve scoped calculations rather than mixing pinned evidence or incident times.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from subsea_copilot.history_data import (
    DEFAULT_HISTORY_PATH,
    HISTORY_SCHEMA_VERSION,
    SYNTHETIC_EPOCH,
    HistoryCorpus,
    HistoryDocument,
    history_index_rows,
    load_history_corpus,
)
from subsea_copilot.synthetic import generate_pack


@pytest.fixture
def history_path():
    path = Path("test-results") / f"history-data-{uuid4().hex}.json"
    path.parent.mkdir(exist_ok=True)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def test_default_corpus_is_deterministic_versioned_and_matches_network():
    first = load_history_corpus()
    assert first == load_history_corpus()
    envelope = HistoryCorpus.model_validate_json(DEFAULT_HISTORY_PATH.read_text(encoding="utf-8"))
    assert envelope.schema_version == HISTORY_SCHEMA_VERSION
    assert envelope.synthetic_epoch == SYNTHETIC_EPOCH
    assert "fictional" in envelope.disclaimer
    assert "nonconfidential" in envelope.disclaimer
    pack = generate_pack()
    assets = {"northsea", *(segment.id for segment in pack.segments)}
    for sensor in pack.sensors:
        assets.update((sensor.id, sensor.station_id, sensor.failure_domain_id))
    for record in first:
        assert set(record.asset_ids) <= assets
        assert not record.body.startswith("Fictional, nonconfidential")
        assert "northsea" in record.asset_ids
        assert "scenarios" not in record.model_dump()
        assert "scenarios" not in record.model_dump_json()
        for timestamp in (record.authored_at, record.available_at, record.effective_from):
            assert timestamp.tzinfo == UTC


def test_pressure_range_cache_preserves_group_calculation_and_isolates_pinned_scope():
    from types import SimpleNamespace

    from subsea_copilot.contracts import AgentTask, ReplaySession, utc_now
    from subsea_copilot.diagnostics import analyze_window
    from subsea_copilot.history import read_history
    from subsea_copilot.ingest import normalize_records
    from subsea_copilot.synthetic import generate_scenario
    from subsea_copilot.validation import ValidationError as SourceError

    source = generate_scenario("S1", duration_seconds=60)
    observations = normalize_records(source.records, source.pack)
    window = analyze_window(
        source.pack,
        normalize_records(source.baseline, source.pack),
        observations,
        "range-test",
        60,
        65,
        source.epoch,
        screening_only=True,
    )
    task = AgentTask(
        id="range",
        root_id="range",
        generation_id=window.generation_id,
        snapshot_id=window.id,
        site_id=window.site_id,
        role="event_diagnosis",
        purpose="assess_event_and_location",
        question="Compare readings.",
        mode="scripted",
        deadline=utc_now(),
        history_version="history-test",
        decision_policy="llm-diagnosis-v1",
    )
    reads = []

    def sensor_records(generation_id, sensor_ids, start, end, received_until):
        assert isinstance(sensor_ids, list)
        reads.append((generation_id, sensor_ids.copy(), start, end, received_until))
        return [
            row.original
            for row in observations
            if row.sensor_id in sensor_ids
            and start <= row.observed_at < end
            and row.received_at <= received_until
        ]

    store = SimpleNamespace(
        get_replay=lambda generation: ReplaySession(
            id=generation,
            scenario="S1",
            epoch=source.epoch,
        ),
        tool_receipts=lambda task_id: [
            {
                "name": "history.search",
                "error": None,
                "result": {"documents": []},
            }
        ],
        sensor_records=sensor_records,
    )
    arguments = {
        "intent": "test_instrumentation",
        "sensor_ids": [sensor.id for sensor in source.pack.sensors[:2]],
        "start_seconds": 0,
        "split_seconds": 30,
        "end_seconds": 60,
    }
    cache = {}
    first = read_history(store, task, window, "history.compare", arguments, range_cache=cache)
    assert reads == [
        (
            task.generation_id,
            arguments["sensor_ids"],
            source.epoch,
            source.epoch + timedelta(seconds=60),
            source.epoch + timedelta(seconds=65),
        )
    ]
    changed = {
        **arguments,
        "split_seconds": 40,
    }
    reused = read_history(store, task, window, "history.compare", changed, range_cache=cache)
    assert len(reads) == 1
    assert reused["input_hash"] == first["input_hash"]
    assert reused == read_history(store, task, window, "history.compare", changed)
    assert len(reads) == 2
    different_group = {
        **changed,
        "sensor_ids": [sensor.id for sensor in source.pack.sensors[2:4]],
    }
    different = read_history(
        store, task, window, "history.compare", different_group, range_cache=cache
    )
    assert len(reads) == 3
    assert reads[-1][1] == different_group["sensor_ids"]
    assert different["input_hash"] != first["input_hash"]
    assert [row["sensor_id"] for row in different["sensors"]] == different_group["sensor_ids"]
    reordered = read_history(
        store,
        task,
        window,
        "history.compare",
        {**different_group, "sensor_ids": list(reversed(different_group["sensor_ids"]))},
        range_cache=cache,
    )
    assert reordered["sensors"] == list(reversed(different["sensors"]))
    assert reordered["input_hash"] == different["input_hash"]
    assert len(reads) == 3
    changed_snapshot = window.model_copy(update={"input_hash": "changed-pinned-source"})
    read_history(store, task, changed_snapshot, "history.compare", changed, range_cache=cache)
    read_history(
        store,
        task.model_copy(update={"tenant_id": "another-tenant"}),
        window,
        "history.compare",
        changed,
        range_cache=cache,
    )
    assert len(reads) == 5
    with pytest.raises(SourceError, match="bounded past range"):
        read_history(
            store,
            task,
            window,
            "history.compare",
            {**changed, "end_seconds": 70},
            range_cache=cache,
        )
    assert len(reads) == 5


@pytest.mark.parametrize(
    ("conflict_second", "conflict_sensor"),
    [(-5, "P1-ST1-A"), (25, "P1-ST1-A"), (25, "P2-ST1-A")],
)
def test_comparison_resolves_cross_range_identity_conflicts_at_pinned_arrival(
    conflict_second, conflict_sensor
):
    from types import SimpleNamespace

    from subsea_copilot.contracts import AgentTask, RawRecord, ReplaySession, utc_now
    from subsea_copilot.diagnostics import analyze_window
    from subsea_copilot.history import read_history
    from subsea_copilot.ingest import normalize_records

    pack = generate_pack()
    epoch = SYNTHETIC_EPOCH
    first = RawRecord(
        sensor_id="P1-ST1-A",
        channel="pressure",
        observed_at=(epoch + timedelta(seconds=5)).isoformat(),
        received_at=(epoch + timedelta(seconds=5)).isoformat(),
        value=80,
        unit="bar",
        source_record_id="cross-range",
    )
    peer = first.model_copy(
        update={"sensor_id": "P1-ST1-B", "source_record_id": "peer", "value": 85.0}
    )
    conflict = first.model_copy(
        update={
            "sensor_id": conflict_sensor,
            "observed_at": (epoch + timedelta(seconds=conflict_second)).isoformat(),
            "received_at": (epoch + timedelta(seconds=30)).isoformat(),
            "value": 90.0,
        }
    )
    persisted = normalize_records([first, peer, conflict], pack)
    assert next(row for row in persisted if row.original == first).validity == "conflicted"
    snapshot = analyze_window(pack, [], [], "cross-range", 30, 30, epoch, screening_only=True)
    task = AgentTask(
        id="cross-range-task",
        root_id="cross-range-task",
        generation_id=snapshot.generation_id,
        snapshot_id=snapshot.id,
        site_id=snapshot.site_id,
        role="event_diagnosis",
        purpose="assess_event_and_location",
        question="Compare readings.",
        mode="scripted",
        deadline=utc_now(),
        history_version="history-test",
        decision_policy="llm-diagnosis-v1",
    )
    reads = []

    def observations(generation_id, start, end):
        assert generation_id == task.generation_id
        assert start == epoch
        assert end == epoch + timedelta(seconds=20)
        return [row for row in persisted if start <= row.observed_at < end]

    def sensor_records(generation_id, sensor_ids, start, end, received_until):
        assert isinstance(sensor_ids, list)
        reads.append((generation_id, sensor_ids.copy(), start, end, received_until))
        assert generation_id == task.generation_id
        assert start == epoch
        assert end == epoch + timedelta(seconds=20)
        visible = [row for row in persisted if row.received_at <= received_until]
        identities = {
            row.identity
            for row in visible
            if row.sensor_id in sensor_ids and start <= row.observed_at < end
        }
        return [row.original for row in visible if row.identity in identities]

    store = SimpleNamespace(
        get_replay=lambda generation: ReplaySession(id=generation, scenario="S1", epoch=epoch),
        tool_receipts=lambda task_id: [
            {"name": "history.search", "error": None, "result": {"documents": []}}
        ],
        observations=observations,
        sensor_records=sensor_records,
    )
    arguments = {
        "intent": "test_instrumentation",
        "sensor_ids": [first.sensor_id, peer.sensor_id],
        "start_seconds": 0,
        "split_seconds": 10,
        "end_seconds": 20,
    }
    cache = {}
    earlier = snapshot.model_copy(update={"clock_seconds": 29})
    before = read_history(store, task, earlier, "history.compare", arguments, range_cache=cache)
    assert before["sensors"][0]["before_usable"] == 1
    assert before["sensors"][0]["before_median_bar"] == 80
    assert before["sensors"][0]["invalid_received"] == 0
    after = read_history(store, task, snapshot, "history.compare", arguments, range_cache=cache)
    excluded = after["sensors"][0]
    assert excluded["before_usable"] == excluded["after_usable"] == 0
    assert excluded["before_median_bar"] is excluded["after_median_bar"] is None
    assert excluded["invalid_received"] == 1
    assert after["sensors"][1]["before_median_bar"] == 85
    assert after["input_hash"] != before["input_hash"]
    assert len(reads) == 2
    assert all(read[1] == arguments["sensor_ids"] for read in reads)
    assert {read[-1] for read in reads} == {
        epoch + timedelta(seconds=29),
        epoch + timedelta(seconds=30),
    }
    assert (
        read_history(store, task, earlier, "history.compare", arguments, range_cache=cache)
        == before
    )
    assert len(reads) == 2


def test_custom_path_preserves_file_order_and_rejects_duplicate_ids(history_path):
    path = history_path
    payload = json.loads(DEFAULT_HISTORY_PATH.read_text(encoding="utf-8"))
    payload["records"].reverse()
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert [record.id for record in load_history_corpus(path)] == [
        record["id"] for record in payload["records"]
    ]
    payload["records"].append(payload["records"][0])
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValidationError, match="duplicate history record IDs"):
        load_history_corpus(path)
    with pytest.raises(ValidationError, match="duplicate history record IDs"):
        history_index_rows(path)


def test_backend_export_includes_private_scenarios_without_changing_model_serialization():
    documents = load_history_corpus()
    rows = history_index_rows()
    assert len(rows) == len(documents)
    for document, row in zip(documents, rows, strict=True):
        assert row == {**document.model_dump(mode="json"), "scenarios": document.scenarios}
        assert row["scenarios"] is not document.scenarios
        assert "scenarios" not in document.model_dump(mode="json")
        assert isinstance(row["available_at"], str)
    assert json.loads(json.dumps(rows)) == rows


@pytest.mark.parametrize("field", ["authored_at", "available_at", "effective_from", "effective_to"])
def test_record_rejects_naive_timestamps(field):
    payload = load_history_corpus()[0].model_dump()
    payload[field] = "2025-12-20T09:00:00"
    with pytest.raises(ValidationError, match="timezone"):
        HistoryDocument.model_validate(payload)


def test_record_normalizes_offsets_and_rejects_invalid_time_order():
    payload = load_history_corpus()[0].model_dump()
    payload["authored_at"] = "2025-12-20T11:00:00+02:00"
    assert HistoryDocument.model_validate(payload).authored_at == datetime(
        2025, 12, 20, 9, tzinfo=UTC
    )
    payload["available_at"] = "2025-12-20T08:00:00Z"
    with pytest.raises(ValidationError, match="available_at"):
        HistoryDocument.model_validate(payload)
    payload["available_at"] = "2025-12-20T10:00:00Z"
    payload["effective_to"] = payload["effective_from"]
    with pytest.raises(ValidationError, match="effective_to"):
        HistoryDocument.model_validate(payload)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", "unknown"),
        ("synthetic_epoch", "2026-01-02T00:00:00Z"),
        ("synthetic_epoch", "2026-01-01T00:00:00"),
    ],
)
def test_corpus_rejects_incompatible_envelope(field, value):
    payload = json.loads(DEFAULT_HISTORY_PATH.read_text(encoding="utf-8"))
    payload[field] = value
    with pytest.raises(ValidationError):
        HistoryCorpus.model_validate(payload)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("asset_ids", ["P2-ST5-A"]),
        ("asset_ids", ["P1", "P1"]),
        ("type", "diagnostic_truth"),
        ("status", "confirmed"),
        ("revision", 0),
        ("scenarios", ["S8"]),
        ("scenarios", ["S1", "S1"]),
        ("asset_ids", ["P1"]),
    ],
)
def test_record_rejects_invalid_metadata(field, value):
    payload = load_history_corpus()[0].model_dump()
    payload[field] = value
    with pytest.raises(ValidationError):
        HistoryDocument.model_validate(payload)


@pytest.mark.parametrize("reference", ["missing-record", "MAINT-CAL-P1-DRAFT"])
def test_corpus_rejects_unknown_or_non_decreasing_supersession(reference):
    payload = json.loads(DEFAULT_HISTORY_PATH.read_text(encoding="utf-8"))
    next(record for record in payload["records"] if record["id"] == "MAINT-CAL-P1-002")[
        "supersedes"
    ] = reference
    with pytest.raises(ValidationError, match="supersedes"):
        HistoryCorpus.model_validate(payload)


def test_scenario_evidence_preserves_temporal_and_revision_boundaries():
    records = load_history_corpus()
    by_id = {record.id: record for record in records}
    at_185 = SYNTHETIC_EPOCH + timedelta(seconds=185)
    # This is a fixture sanity check, not the application's retrieval implementation.
    visible_s1 = [
        record
        for record in records
        if (not record.scenarios or "S1" in record.scenarios)
        and record.available_at <= at_185
        and record.effective_from <= at_185
    ]
    assert {record.id for record in visible_s1} == {
        "PROC-INSPECT-001",
        "LOG-COVERAGE-001",
    }
    future = by_id["INC-INSPECTION-001"]
    assert future.available_at == SYNTHETIC_EPOCH + timedelta(seconds=360)
    assert future.body not in "\n".join(record.body for record in visible_s1)
    operation = by_id["OP-VALVE-001"]
    assert operation.id in by_id["PROC-OPS-001"].body
    assert operation.effective_from == SYNTHETIC_EPOCH + timedelta(seconds=90)
    assert operation.available_at < at_185
    assert set(operation.asset_ids) == {"northsea", "P1", "P2", "P3"}
    assert by_id["INC-TRANSIENT-001"].effective_to < SYNTHETIC_EPOCH
    current = by_id["MAINT-CAL-P1-002"]
    assert by_id[current.supersedes].status == "superseded"
    assert by_id["MAINT-CAL-P1-DRAFT"].status == "draft"
    for record_id, asset_id in [
        ("MAINT-CAL-P1-002", "P1-ST2-A"),
        ("MAINT-SPIKE-P2-001", "P2-ST2-A"),
        ("MAINT-LINK-P3-001", "P3-ST3-A"),
    ]:
        assert asset_id in by_id[record_id].asset_ids
        assert by_id[record_id].status == "approved"
        assert by_id[record_id].available_at < at_185
    assert "incomplete" in by_id["WO-TELEMETRY-001"].body
