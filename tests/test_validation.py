"""Exercise fail-closed claim, source-read, limitation and legacy location contracts.

Synthetic ledgers and fake receipts test acceptance/rendering independently of
live inference; a valid citation or supported fixture is not field confirmation.
"""

import json
from datetime import timedelta

import pytest
from test_agents import snapshot as snapshot_fixture

from subsea_copilot.contracts import AgentResult, AgentTask, Claim, utc_now
from subsea_copilot.runtime.registry import REGISTRY
from subsea_copilot.validation import (
    ValidationError,
    bind_read_claim_evidence,
    investigation_facts_available,
    render_result,
    validate_grounded_result,
    validate_result,
)


@pytest.fixture(name="snapshot")
def ledger_snapshot():
    return snapshot_fixture.__wrapped__()


def quality_task(snapshot):
    return AgentTask(
        id="quality",
        root_id="root",
        parent_id="root",
        site_id=snapshot.site_id,
        generation_id=snapshot.generation_id,
        snapshot_id=snapshot.id,
        role="sensor_quality",
        purpose=REGISTRY["sensor_quality"].purpose,
        question="health",
        mode="scripted",
        deadline=utc_now() + timedelta(seconds=300),
    )


def valid_result():
    return AgentResult(
        outcome="supported",
        claim_refs=["coverage", "health", "limit"],
        evidence_ids=["coverage-e", "health-e", "limit-e"],
        limitations=["synthetic_data"],
    )


def receipts():
    return [
        {
            "name": name,
            "error": None,
            "result": {
                "metadata": [{"id": "sensor", "failure_domain_id": "gateway"}],
                "findings": [{"sensor_id": "sensor", "channel": "acoustic"}],
            },
        }
        for name in REGISTRY["sensor_quality"].required
    ]


@pytest.fixture
def structured_empty_result():
    from subsea_copilot.contracts import EngineerInterpretation

    result = valid_result()
    result.interpretation = EngineerInterpretation.model_validate(
        {
            "focus": "sensor_quality",
            "answer": {"text": "The monitoring window has coverage.", "references": ["coverage"]},
            "competing_causes": [
                {
                    "cause": "leak",
                    "stance": "not_established",
                    "text": "Coverage alone does not determine the physical cause.",
                    "references": ["coverage"],
                }
            ],
            "follow_up_questions": ["Can independent measurements resolve the cause?"],
            "map_findings": {
                "version": "structured-map-v1",
                "leaks": [],
                "sensor_issues": [],
                "instrumentation_concern": False,
                "instrumentation_quote": None,
                "references": ["health-e"],
            },
        }
    )
    return result


def test_grounding_resolves_and_checks_sources_cited_only_by_structured_findings(
    snapshot, structured_empty_result
):
    from subsea_copilot.grounding import source_texts

    result = structured_empty_result
    observed = [
        {
            "name": "evidence.get",
            "result": {"evidence": {"health-e": snapshot.evidence["health-e"]}},
        }
    ]
    sources = source_texts(result, snapshot, observed)
    assert "health-e" in sources
    assert sources["health-e"] == json.dumps(
        snapshot.evidence["health-e"].model_dump(mode="json"), sort_keys=True
    )
    with pytest.raises(ValidationError) as rejected:
        source_texts(result, snapshot, [])
    assert rejected.value.code == "grounding_sources"


def test_empty_typed_inventory_checks_quotes_without_reconstructing_unused_geometry(
    snapshot, structured_empty_result
):
    from subsea_copilot.interpretation import validate_interpretation
    from subsea_copilot.mapping_contracts import StructuredMapFindings

    task = quality_task(snapshot).model_copy(
        update={
            "role": "operator_response",
            "response_protocol": "engineer-v2",
            "report_schema": "structured-map-v1",
        }
    )
    unknown_geometry = snapshot.model_copy(update={"pack_version": "not-a-synthetic-pack"})
    observed = [{"name": "evidence.get", "result": {"evidence": {"health-e": {}}}}]
    validate_interpretation(structured_empty_result, task, observed, unknown_geometry)
    findings = structured_empty_result.interpretation.map_findings.model_dump()
    findings["instrumentation_concern"] = True
    findings["instrumentation_quote"] = {
        "path": "answer.text",
        "text": "An instrumentation assertion absent from the actual report.",
    }
    structured_empty_result.interpretation.map_findings = StructuredMapFindings.model_validate(
        findings
    )
    with pytest.raises(ValidationError, match="extraction_quote_mismatch"):
        validate_interpretation(structured_empty_result, task, observed, unknown_geometry)


def test_positive_typed_findings_fail_closed_when_pinned_geometry_cannot_resolve(
    snapshot, structured_empty_result
):
    from subsea_copilot.interpretation import validate_interpretation
    from subsea_copilot.mapping_contracts import StructuredMapFindings

    task = quality_task(snapshot).model_copy(
        update={
            "role": "operator_response",
            "response_protocol": "engineer-v2",
            "report_schema": "structured-map-v1",
        }
    )
    result = structured_empty_result
    result.interpretation.answer.text = "P1-ST1-A has a suspected spike."
    findings = result.interpretation.map_findings.model_dump()
    quote = {"path": "answer.text", "text": result.interpretation.answer.text}
    findings["instrumentation_concern"] = True
    findings["instrumentation_quote"] = quote
    findings["sensor_issues"] = [
        {
            "sensor_id": "P1-ST1-A",
            "kind": "spike",
            "assertion": "suspected",
            "quote": quote,
            "references": ["health-e"],
        }
    ]
    result.interpretation.map_findings = StructuredMapFindings.model_validate(findings)
    observed = [{"name": "evidence.get", "result": {"evidence": {"health-e": {}}}}]
    unknown_geometry = snapshot.model_copy(update={"pack_version": "not-a-synthetic-pack"})
    with pytest.raises(ValidationError) as rejected:
        validate_interpretation(result, task, observed, unknown_geometry)
    assert rejected.value.code == "map_findings_scope"


def test_claim_evidence_binding_completes_only_read_sources_without_changing_the_draft(snapshot):
    draft = valid_result().model_copy(update={"evidence_ids": ["health-e"]})
    observed = [
        {
            "name": "evidence.get",
            "error": None,
            "result": {"evidence": snapshot.evidence},
        }
    ]
    bound = bind_read_claim_evidence(draft, snapshot, observed)
    assert bound.evidence_ids == ["health-e", "coverage-e", "limit-e"]
    assert draft.evidence_ids == ["health-e"]
    assert bound.model_dump(exclude={"evidence_ids"}) == draft.model_dump(exclude={"evidence_ids"})
    with pytest.raises(ValidationError) as error:
        validate_result(draft, quality_task(snapshot), snapshot, receipts())
    assert error.value.code == "evidence"
    validate_result(bound, quality_task(snapshot), snapshot, receipts())


@pytest.mark.parametrize("error", [None, "context_budget_exceeded"])
def test_claim_evidence_binding_rejects_unread_or_failed_source_receipts(snapshot, error):
    observed = [
        {
            "name": "evidence.get",
            "error": error,
            "result": {"evidence": snapshot.evidence if error else {}},
        }
    ]
    with pytest.raises(ValidationError) as rejected:
        bind_read_claim_evidence(valid_result(), snapshot, observed)
    assert rejected.value.code == "evidence_receipts"


def test_claim_evidence_binding_does_not_legitimize_fabricated_claims_or_sources(snapshot):
    observed = [
        {
            "name": "evidence.get",
            "error": None,
            "result": {"evidence": snapshot.evidence},
        }
    ]
    with pytest.raises(ValidationError) as rejected:
        bind_read_claim_evidence(
            valid_result().model_copy(update={"claim_refs": ["fabricated"]}), snapshot, observed
        )
    assert rejected.value.code == "citations"
    bound = bind_read_claim_evidence(
        valid_result().model_copy(update={"evidence_ids": ["foreign"]}), snapshot, observed
    )
    with pytest.raises(ValidationError) as rejected:
        validate_result(bound, quality_task(snapshot), snapshot, receipts())
    assert rejected.value.code == "evidence"


def test_binding_forwards_only_successfully_read_requested_source_kinds(snapshot):
    draft = valid_result().model_copy(update={"claim_refs": ["coverage"], "evidence_ids": []})
    observed = [
        {
            "name": "evidence.get",
            "error": None,
            "result": {"evidence": {"coverage-e": {}, "health-e": {}}},
        },
        {"name": "pressure.measurements", "error": None, "result": {"evidence": {"limit-e": {}}}},
        {"name": "task.result", "error": None, "result": {"evidence": {"limit-e": {}}}},
        {
            "name": "evidence.get",
            "error": "context_budget_exceeded",
            "result": {"evidence": {"limit-e": {}}},
        },
    ]
    kinds = frozenset({snapshot.evidence["health-e"].kind, snapshot.evidence["limit-e"].kind})
    bound = bind_read_claim_evidence(draft, snapshot, observed, include_read_kinds=kinds)
    assert set(bound.evidence_ids) == {"coverage-e", "health-e"}
    assert bound.claim_refs == ["coverage"]
    assert bound.model_dump(exclude={"evidence_ids"}) == draft.model_dump(exclude={"evidence_ids"})


def test_context_budget_denial_must_remain_an_explicit_report_limitation(snapshot):
    observed = [
        *receipts(),
        {
            "name": "evidence.get",
            "error": "context_budget_exceeded",
            "result": None,
        },
    ]
    result = valid_result()
    with pytest.raises(ValidationError, match="limitations"):
        validate_result(result, quality_task(snapshot), snapshot, observed)
    result.limitations.append("context_budget_exceeded")
    validate_result(result, quality_task(snapshot), snapshot, observed)


@pytest.fixture
def unresolved_pressure():
    from subsea_copilot.diagnostics import analyze_window
    from subsea_copilot.ingest import normalize_records
    from subsea_copilot.synthetic import generate_scenario

    source = generate_scenario("S7", 2026)
    snapshot = analyze_window(
        source.pack,
        normalize_records(source.baseline, source.pack),
        normalize_records(source.records, source.pack),
        generation_id="unresolved-pressure",
        end_seconds=150,
        clock_seconds=155,
        epoch=source.epoch,
    )
    task = AgentTask(
        id="investigation",
        root_id="investigation",
        tenant_id=snapshot.tenant_id,
        site_id=snapshot.site_id,
        generation_id=snapshot.generation_id,
        snapshot_id=snapshot.id,
        role="operator_response",
        purpose="evaluate_single_agent_baseline",
        question="Where is the pressure focus?",
        mode="live",
        history_version="reviewed-history",
        deadline=utc_now() + timedelta(seconds=300),
    )
    return task, snapshot


def test_completed_unresolved_investigation_keeps_the_numerical_abstention(unresolved_pressure):
    task, snapshot = unresolved_pressure
    hypothesis = next(c for c in snapshot.claims.values() if c.kind == "hypothesis")
    observed = [{"name": "evidence.get", "result": {"evidence": snapshot.evidence}}]
    result = AgentResult(
        outcome="supported",
        hypothesis="insufficient_evidence",
        claim_refs=[hypothesis.id],
        evidence_ids=hypothesis.evidence_ids,
        limitations=[
            "location_withheld",
            "insufficient_evidence",
            *[
                str(c.value["code"]) if isinstance(c.value, dict) else str(c.value)
                for c in snapshot.claims.values()
                if c.kind == "limitation"
            ],
        ],
    )
    assert investigation_facts_available(task, snapshot, observed)
    validate_grounded_result(
        result,
        task,
        snapshot,
        observed,
        claim_kinds=frozenset({"hypothesis"}),
    )
    assert snapshot.event.hypothesis == "insufficient_evidence"
    assert snapshot.location is None
    with pytest.raises(ValidationError, match="screening abstention"):
        validate_grounded_result(
            result.model_copy(
                update={
                    "limitations": [
                        code for code in result.limitations if code != "insufficient_evidence"
                    ],
                }
            ),
            task,
            snapshot,
            observed,
            claim_kinds=frozenset({"hypothesis"}),
        )
    with pytest.raises(ValidationError) as rejected:
        validate_grounded_result(
            result.model_copy(update={"hypothesis": "suspected_leak"}),
            task,
            snapshot,
            observed,
            claim_kinds=frozenset({"hypothesis"}),
        )
    assert rejected.value.code == "hypothesis"


@pytest.mark.parametrize("error", [None, "context_budget_exceeded"])
def test_unresolved_investigation_cannot_use_unread_pressure_data(unresolved_pressure, error):
    task, snapshot = unresolved_pressure
    observed = [
        {
            "name": "evidence.get",
            "error": error,
            "result": {"evidence": snapshot.evidence if error else {}},
        }
    ]
    assert not investigation_facts_available(task, snapshot, observed)


@pytest.mark.parametrize("status", ["WARMING_UP", "COVERAGE_LOST"])
def test_unresolved_investigation_preserves_real_data_abstention(unresolved_pressure, status):
    task, snapshot = unresolved_pressure
    snapshot.quality.status = status
    assert not investigation_facts_available(task, snapshot)


def test_legacy_complete_twenty_seconds_proves_current_coverage(unresolved_pressure):
    task, snapshot = unresolved_pressure
    for evidence in snapshot.evidence.values():
        if evidence.kind == "channel_summary":
            evidence.value.pop("recent_5s_usable_samples", None)
    assert investigation_facts_available(task, snapshot)
    for evidence in snapshot.evidence.values():
        if evidence.kind == "channel_summary":
            evidence.value["recent_usable_samples"] = 0
    assert not investigation_facts_available(task, snapshot)


@pytest.mark.parametrize(
    "change,code",
    [
        ({"summary": "confirmed leak; safe to operate; shutdown"}, "certainty"),
        ({"claim_refs": ["fabricated"]}, "citations"),
        ({"evidence_ids": ["foreign"]}, "evidence"),
        ({"limitations": []}, "limitations"),
        ({"recommendation_ids": ["shutdown"]}, "role"),
        ({"hypothesis": "suspected_leak"}, "hypothesis"),
    ],
)
def test_rejects_unsupported_scope_citations_and_certainty(snapshot, change, code):
    with pytest.raises(ValidationError) as error:
        validate_result(
            valid_result().model_copy(update=change), quality_task(snapshot), snapshot, receipts()
        )
    assert error.value.code == code


def test_numbers_units_cannot_be_smuggled_as_fields_or_commentary(snapshot):
    task = quality_task(snapshot)
    payload = valid_result().model_dump()
    payload["coverage"] = {"value": 1000, "unit": "m"}
    with pytest.raises(ValidationError) as error:
        validate_result(payload, task, snapshot, receipts())
    assert error.value.code == "structure"
    payload = valid_result().model_copy(update={"summary": "Coverage 10 m"})
    with pytest.raises(ValidationError):
        validate_result(payload, task, snapshot, receipts())


def test_accepts_equivalent_supported_ledger_unit_representations(snapshot):
    snapshot.claims["coverage-percent"] = Claim(
        id="coverage-percent",
        kind="coverage",
        value={"coverage": 100, "unit": "%"},
        evidence_ids=["coverage-e"],
    )
    original = valid_result()
    equivalent = original.model_copy(update={"claim_refs": ["coverage-percent", "health", "limit"]})
    task = quality_task(snapshot)
    first = validate_result(original, task, snapshot, receipts())
    second = validate_result(equivalent, task, snapshot, receipts())
    assert render_result(first, task, snapshot) == render_result(second, task, snapshot)
    assert "100.0%" in render_result(second, task, snapshot)
    assert "2 spike-screening flags" in render_result(first, task, snapshot)


def test_required_receipts_and_cross_snapshot_fail(snapshot):
    task = quality_task(snapshot)
    with pytest.raises(ValidationError) as error:
        validate_result(valid_result(), task, snapshot, [])
    assert error.value.code == "required_receipts"
    task.snapshot_id = "another"
    with pytest.raises(ValidationError) as error:
        validate_result(valid_result(), task, snapshot, receipts())
    assert error.value.code == "scope"


@pytest.mark.parametrize(
    "payload",
    [
        '{"outcome":"supported","outcome":"insufficient_evidence"}',
        '{"outcome":"supported","claim_refs":[],"limitations":[],"extra":NaN}',
    ],
)
def test_ambiguous_inner_json_is_rejected(snapshot, payload):
    with pytest.raises(ValidationError) as error:
        validate_result(payload, quality_task(snapshot), snapshot, receipts())
    assert error.value.code == "structure"


def test_section_answer_requires_computed_location_or_explicit_abstention(snapshot):
    from test_agents import located_snapshot

    from subsea_copilot.runtime.baseline import BASELINE_CLAIMS
    from subsea_copilot.validation import validate_grounded_result

    snapshot = located_snapshot(snapshot)
    task = quality_task(snapshot).model_copy(
        update={
            "role": "operator_response",
            "purpose": "evaluate_single_agent_baseline",
            "question": "Which pipeline section should the engineer inspect first?",
        }
    )
    result = AgentResult(
        outcome="supported",
        claim_refs=["coverage", "event", "limit"],
        evidence_ids=["coverage-e", "event-e", "limit-e"],
        limitations=["synthetic_data"],
        hypothesis="suspected_leak",
    )
    with pytest.raises(ValidationError) as error:
        validate_grounded_result(result, task, snapshot, [], claim_kinds=BASELINE_CLAIMS)
    assert error.value.code == "location_required"
    located = result.model_copy(
        update={
            "claim_refs": [*result.claim_refs, "location"],
            "evidence_ids": [*result.evidence_ids, "location-e"],
        }
    )
    assert (
        validate_grounded_result(
            located,
            task,
            snapshot,
            [{"name": "location.fit"}],
            claim_kinds=BASELINE_CLAIMS,
        )
        == located
    )
    unsupported = AgentResult(
        outcome="insufficient_evidence",
        claim_refs=["coverage", "limit"],
        evidence_ids=["coverage-e", "limit-e"],
        limitations=["synthetic_data", "location_withheld"],
    )
    assert (
        validate_grounded_result(
            unsupported,
            task,
            snapshot,
            [],
            claim_kinds=BASELINE_CLAIMS,
        )
        == unsupported
    )


def test_quality_support_is_about_sensor_findings_not_physical_corroboration(snapshot):
    snapshot.event.hypothesis = "insufficient_evidence"
    task = quality_task(snapshot)
    assert validate_result(valid_result(), task, snapshot, receipts()).outcome == "supported"
    with pytest.raises(ValidationError) as error:
        validate_result(
            valid_result().model_copy(update={"outcome": "insufficient_evidence"}),
            task,
            snapshot,
            receipts(),
        )
    assert error.value.code == "quality_outcome"
    with pytest.raises(ValidationError) as error:
        validate_result(
            valid_result().model_copy(
                update={"claim_refs": ["limit"], "evidence_ids": ["limit-e"]}
            ),
            task,
            snapshot,
            receipts(),
        )
    assert error.value.code == "quality_scope"


@pytest.mark.parametrize(
    "hypothesis",
    ["suspected_leak", "sensor_or_telemetry_issue", "environmental_disturbance", "no_event"],
)
def test_abstention_still_rejects_categorical_hypothesis_claims(snapshot, hypothesis):
    from subsea_copilot.runtime.baseline import BASELINE_CLAIMS
    from subsea_copilot.validation import validate_grounded_result

    task = quality_task(snapshot).model_copy(
        update={
            "role": "operator_response",
            "purpose": "evaluate_single_agent_baseline",
        }
    )
    snapshot.claims["event"].value = hypothesis
    result = valid_result().model_copy(
        update={
            "outcome": "insufficient_evidence",
            "claim_refs": ["coverage", "event", "limit"],
            "evidence_ids": ["coverage-e", "event-e", "limit-e"],
            "hypothesis": None,
        }
    )
    with pytest.raises(ValidationError) as error:
        validate_grounded_result(result, task, snapshot, [], claim_kinds=BASELINE_CLAIMS)
    assert error.value.code == "abstention"


def test_abstention_still_rejects_position_even_with_withheld_limitation(snapshot):
    from test_agents import located_snapshot

    from subsea_copilot.runtime.baseline import BASELINE_CLAIMS
    from subsea_copilot.validation import validate_grounded_result

    snapshot = located_snapshot(snapshot)
    task = quality_task(snapshot).model_copy(
        update={
            "role": "operator_response",
            "purpose": "evaluate_single_agent_baseline",
        }
    )
    result = AgentResult(
        outcome="insufficient_evidence",
        claim_refs=["coverage", "location", "limit"],
        evidence_ids=["coverage-e", "location-e", "limit-e"],
        limitations=["synthetic_data", "location_withheld"],
    )
    with pytest.raises(ValidationError) as error:
        validate_grounded_result(
            result,
            task,
            snapshot,
            [{"name": "location.fit"}],
            claim_kinds=BASELINE_CLAIMS,
        )
    assert error.value.code == "abstention"
