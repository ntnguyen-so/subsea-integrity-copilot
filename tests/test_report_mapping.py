"""Bind persisted extraction to the exact accepted report, catalog and snapshot.

Reuse needs no detector read or inference; original usage survives repricing. Invalid
quotes get one bounded repair, and paragraph pointers bind unchanged source text.
"""

import json
from datetime import timedelta
from unittest.mock import Mock

import pytest
from langchain_core.messages import AIMessage

from subsea_copilot.contracts import (
    AgentResult,
    AgentTask,
    EngineerInterpretation,
    GroundingAssessment,
    InterpretationReview,
    content_hash,
    utc_now,
)
from subsea_copilot.grounding import (
    GroundingCheckBatch,
    apply_revision,
    candidate_hash,
    critic_context,
    paragraphs,
    reusable_checks,
    structured_review_material_hash,
    validate_assessment,
)
from subsea_copilot.interpretation import validate_interpretation, validate_map_findings
from subsea_copilot.mapping_contracts import StructuredMapFindings
from subsea_copilot.report_mapping import load_report_mapping, prepare_report_mapping
from subsea_copilot.runtime.context import bind_report_schema
from subsea_copilot.synthetic import generate_pack
from subsea_copilot.telemetry import Telemetry
from subsea_copilot.validation import ValidationError


@pytest.fixture
def report():
    pack = generate_pack()
    text = "P1-ST1-A has a brief spike; P1-ST1-B is a healthy comparison."
    interpretation = EngineerInterpretation(
        focus="sensor_quality",
        answer={"text": text, "references": ["ev-1"]},
        competing_causes=[
            {
                "cause": "leak",
                "stance": "not_established",
                "text": "No joint loss.",
                "references": ["ev-1"],
            }
        ],
        follow_up_questions=["Did the instrument recover?"],
        regional_assessments=[
            {
                "hypothesis": "instrumentation_or_telemetry",
                "sensor_ids": ["P2-ST1-A", "P2-ST1-B"],
                "text": "Hidden group metadata claims P2-ST1-A has an offset.",
                "references": ["ev-2"],
            }
        ],
    )
    task = AgentTask(
        id="mapped",
        root_id="mapped",
        site_id=pack.id,
        generation_id="recorded",
        snapshot_id="snapshot-110",
        role="operator_response",
        mode="live",
        question="Which instruments need attention?",
        purpose="answer_question",
        state="SUCCEEDED",
        deadline=utc_now() + timedelta(seconds=300),
        result=AgentResult(
            outcome="supported",
            claim_refs=[],
            limitations=[],
            interpretation=interpretation,
        ),
    )
    mapping = {
        "version": "agent-output-mapping-v1",
        "leaks": [],
        "sensor_issues": [
            {
                "sensor_id": "P1-ST1-A",
                "kind": "spike",
                "assertion": "suspected",
                "quote": {"path": "answer.text", "text": text},
            }
        ],
        "instrumentation_concern": True,
        "instrumentation_quote": {"path": "answer.text", "text": text},
    }
    model = Mock()
    model.invoke.return_value = AIMessage(
        content=json.dumps(mapping),
        response_metadata={"mode": "live", "observed_model": "unit-test-only"},
    )
    return task, pack, model


def test_saved_labels_reuse_evaluation_extraction_without_reading_detectors(report, tmp_path):
    task, pack, model = report
    telemetry = Telemetry(runtime_dir=tmp_path)
    try:
        first = prepare_report_mapping(tmp_path, task, pack, model, telemetry)
        second = prepare_report_mapping(tmp_path, task, pack, None, telemetry)
    finally:
        telemetry.close()
    assert first == second == load_report_mapping(tmp_path, task, pack)
    assert model.invoke.call_count == 1
    assert [item["sensor_id"] for item in first["mapping"]["sensor_issues"]] == ["P1-ST1-A"]
    packet = json.loads(model.invoke.call_args.args[0][1].content)
    assert set(packet) == {"public_texts", "sensor_catalog", "quote_choices"}
    assert set(packet["sensor_catalog"][0]) == {"id", "station_id", "segment_id"}
    assert "healthy comparison" in packet["public_texts"]["answer.text"]
    assert "Hidden group metadata" not in json.dumps(packet)


def test_changed_report_or_snapshot_cannot_reuse_old_labels(report, tmp_path):
    task, pack, model = report
    telemetry = Telemetry(runtime_dir=tmp_path)
    try:
        prepare_report_mapping(tmp_path, task, pack, model, telemetry)
    finally:
        telemetry.close()
    altered = task.model_copy(update={"snapshot_id": "another-window"})
    with pytest.raises(ValueError, match="does not match"):
        load_report_mapping(tmp_path, altered, pack)
    changed = task.model_copy(deep=True)
    changed.result.interpretation.answer.text = "There is no instrument issue."
    with pytest.raises(ValueError, match="does not match"):
        load_report_mapping(tmp_path, changed, pack)


def test_saved_extraction_reprices_original_usage_without_new_inference(report, tmp_path):
    task, pack, model = report
    model.invoke.return_value.response_metadata.update(
        {
            "observed_model": "gpt-6.1-sol",
            "usage": {"input_tokens": 1000, "output_tokens": 100},
        }
    )
    telemetry = Telemetry(runtime_dir=tmp_path)
    try:
        original = prepare_report_mapping(tmp_path, task, pack, model, telemetry)
    finally:
        telemetry.close()
    path = next((tmp_path / "incident-report-mappings").glob("*.json"))
    saved = json.loads(path.read_text())
    saved["extraction"]["execution_usage"] = {
        "cost_min_usd": 0.00277,
        "cost_max_usd": 0.00352,
    }
    path.write_text(json.dumps(saved))
    reloaded = load_report_mapping(tmp_path, task, pack)
    assert reloaded["execution_usage"]["cost_usd"] == pytest.approx(0.003)
    assert reloaded["mapping"] == original["mapping"]
    assert model.invoke.call_count == 1


def test_invalid_quote_has_one_bounded_correction_and_no_playback_retry(report, tmp_path):
    task, pack, model = report
    response = json.loads(model.invoke.return_value.content)
    response["sensor_issues"][0]["quote"]["text"] = "Invented instrument diagnosis."
    model.invoke.return_value.content = json.dumps(response)
    telemetry = Telemetry(runtime_dir=tmp_path)
    try:
        result = prepare_report_mapping(tmp_path, task, pack, model, telemetry)
        assert prepare_report_mapping(tmp_path, task, pack, None, telemetry) == result
        with pytest.raises(ValueError, match="requires a model"):
            prepare_report_mapping(tmp_path, task, pack, None, telemetry, retry_failed=True)
    finally:
        telemetry.close()
    assert result["status"] == "failed" and result["mapping"] is None
    assert model.invoke.call_count == 2


def test_quote_pointer_binds_original_report_text_without_model_recopying(report, tmp_path):
    task, pack, model = report
    response = json.loads(model.invoke.return_value.content)
    response["sensor_issues"][0]["quote"] = {"paragraph_id": "paragraph-0"}
    response["instrumentation_quote"] = {"paragraph_id": "paragraph-0"}
    model.invoke.return_value.content = json.dumps(response)
    telemetry = Telemetry(runtime_dir=tmp_path)
    try:
        result = prepare_report_mapping(tmp_path, task, pack, model, telemetry)
    finally:
        telemetry.close()
    assert result["status"] == "completed"
    assert result["mapping"]["sensor_issues"][0]["quote"]["text"] == (
        task.result.interpretation.answer.text
    )


def accept_fixture_review(task):
    task.interpretation_review = InterpretationReview(
        protocol="semantic-grounding-v2",
        source_hash="unit-test-source-hash",
        rounds=[
            {
                "candidate_hash": candidate_hash(task.result),
                "material_hash": structured_review_material_hash(
                    task, task.result, "unit-test-source-hash"
                ),
                "assessment": {
                    "decision": "accept",
                    "checks": [
                        {
                            "paragraph_id": identifier,
                            "verdict": "supported",
                            "reason": "Unit-test review fixture, not semantic qualification.",
                        }
                        for identifier in paragraphs(task.result)
                    ],
                },
            }
        ],
    )


@pytest.fixture
def structured_report(report):
    task, pack, model = report
    task = task.model_copy(deep=True)
    task.report_schema = "structured-map-v1"
    task.response_protocol = "engineer-v2"
    task.decision_policy = "llm-diagnosis-v1"
    task.result.evidence_ids = ["ev-1", "ev-2"]
    finding = json.loads(model.invoke.return_value.content)
    finding["version"] = "structured-map-v1"
    finding["references"] = ["ev-1"]
    finding["sensor_issues"][0]["references"] = ["ev-1"]
    task.result.interpretation.map_findings = StructuredMapFindings.model_validate(finding)
    accept_fixture_review(task)
    return task, pack, model


def test_grounded_typed_map_is_projected_without_a_model_or_separate_artifact(
    structured_report, tmp_path
):
    task, pack, model = structured_report
    telemetry = Mock()
    first = prepare_report_mapping(tmp_path, task, pack, model, telemetry)
    second = load_report_mapping(tmp_path, task, pack)
    assert first == second
    assert prepare_report_mapping(tmp_path, task, pack, None, telemetry) == first
    assert first["mapping"] == json.loads(model.invoke.return_value.content)
    assert first["model_calls"] == 0 and first["model_receipts"] == []
    assert first["execution_usage"]["reserved_calls"] == 0
    assert first["protocol"] == "structured-map-v1"
    assert not (tmp_path / "incident-report-mappings").exists()
    model.invoke.assert_not_called()
    telemetry.span.assert_not_called()


def test_cited_missing_only_inventory_projects_without_an_instrumentation_diagnosis(
    structured_report, tmp_path
):
    task, pack, model = structured_report
    text = "P1-ST1-A readings are unavailable; missing data alone does not establish a fault."
    task.result.interpretation.answer.text = text
    value = task.result.interpretation.map_findings.model_dump()
    value["sensor_issues"][0].update(kind="missing", quote={"path": "answer.text", "text": text})
    value.update(instrumentation_concern=False, instrumentation_quote=None)
    findings = StructuredMapFindings.model_validate(value)
    task.result.interpretation.map_findings = findings
    validate_map_findings(task.result.interpretation, pack)
    accept_fixture_review(task)

    projected = prepare_report_mapping(tmp_path, task, pack, model, Mock())
    assert projected == load_report_mapping(tmp_path, task, pack)
    assert projected["mapping"] == findings.output_mapping().model_dump(mode="json")
    assert projected["mapping"]["sensor_issues"][0]["kind"] == "missing"
    assert not projected["mapping"]["instrumentation_concern"]
    assert projected["mapping"]["instrumentation_quote"] is None
    assert projected["model_calls"] == 0
    model.invoke.assert_not_called()
    assert not (tmp_path / "incident-report-mappings").exists()


@pytest.mark.parametrize(
    "kinds",
    [
        ["spike"],
        ["drift"],
        ["offset"],
        ["flatline"],
        ["invalid"],
        ["unspecified"],
        ["missing", "spike"],
    ],
)
def test_instrumentation_diagnoses_still_require_an_explicit_concern(structured_report, kinds):
    task, _, _ = structured_report
    value = task.result.interpretation.map_findings.model_dump()
    issue = value["sensor_issues"][0]
    value["sensor_issues"] = [{**issue, "kind": kind} for kind in kinds]
    value.update(instrumentation_concern=False, instrumentation_quote=None)
    with pytest.raises(ValueError, match="explicit instrumentation concern"):
        StructuredMapFindings.model_validate(value)


@pytest.mark.parametrize("concern", [False, True])
def test_missing_inventory_still_requires_quote_to_match_instrumentation_label(
    structured_report, concern
):
    task, _, _ = structured_report
    value = task.result.interpretation.map_findings.model_dump()
    value["sensor_issues"][0]["kind"] = "missing"
    value["instrumentation_concern"] = concern
    if concern:
        value["instrumentation_quote"] = None
    with pytest.raises(ValueError, match="supporting quote"):
        StructuredMapFindings.model_validate(value)


def test_uncached_historical_prose_requires_a_model_without_creating_an_artifact(report, tmp_path):
    task, pack, model = report
    with pytest.raises(ValueError, match="requires a model"):
        prepare_report_mapping(tmp_path, task, pack, None, Mock())
    assert not (tmp_path / "incident-report-mappings").exists()
    model.invoke.assert_not_called()


def test_required_findings_never_fall_back_to_an_existing_prose_extraction(report, tmp_path):
    task, pack, model = report
    telemetry = Telemetry(runtime_dir=tmp_path)
    try:
        prepare_report_mapping(tmp_path, task, pack, model, telemetry)
        task.report_schema = "structured-map-v1"
        task.response_protocol = "engineer-v2"
        with pytest.raises(ValidationError, match="missing"):
            load_report_mapping(tmp_path, task, pack)
        with pytest.raises(ValidationError, match="missing"):
            prepare_report_mapping(tmp_path, task, pack, model, telemetry, retry_failed=True)
        with pytest.raises(ValidationError) as rejected:
            validate_interpretation(task.result, task)
        assert rejected.value.code == "map_findings_required"
    finally:
        telemetry.close()
    assert model.invoke.call_count == 1


def test_unadmitted_typed_findings_are_rejected_without_prose_fallback(structured_report, tmp_path):
    task, pack, model = structured_report
    task.report_schema = None
    with pytest.raises(ValueError, match="admitted engineer-v2"):
        prepare_report_mapping(tmp_path, task, pack, model, Mock())
    with pytest.raises(ValidationError) as rejected:
        validate_interpretation(task.result, task)
    assert rejected.value.code == "map_findings_protocol"
    model.invoke.assert_not_called()


@pytest.mark.parametrize("defect", ["quote", "sensor", "pipeline", "interval"])
def test_typed_map_rejects_foreign_assets_unsupported_quotes_and_out_of_scope_intervals(
    structured_report, tmp_path, defect
):
    task, pack, model = structured_report
    findings = task.result.interpretation.map_findings
    if defect == "quote":
        findings.sensor_issues[0].quote.text = "An invented diagnosis not present in the answer."
    elif defect == "sensor":
        findings.sensor_issues[0].sensor_id = "another-site-sensor"
    else:
        value = findings.model_dump()
        value["leaks"] = [
            {
                "segment_id": "another-site-pipeline" if defect == "pipeline" else "P1",
                "assertion": "suspected",
                "interval": {"start_m": 0, "end_m": pack.segments[0].length_m + 1},
                "quote": value["instrumentation_quote"],
                "references": ["ev-1"],
            }
        ]
        task.result.interpretation.map_findings = StructuredMapFindings.model_validate(value)
    accept_fixture_review(task)
    with pytest.raises(ValidationError):
        prepare_report_mapping(tmp_path, task, pack, model, Mock())
    model.invoke.assert_not_called()


@pytest.mark.parametrize("references", [["unread-source"], ["ev-1", "ev-1"]])
def test_map_findings_reject_unread_or_duplicate_citations(structured_report, references):
    task, _, _ = structured_report
    task.result.interpretation.map_findings.sensor_issues[0].references = references
    receipts = [{"name": "evidence.get", "result": {"evidence": {"ev-1": {}, "ev-2": {}}}}]
    with pytest.raises(ValidationError) as rejected:
        validate_interpretation(task.result, task, receipts)
    assert rejected.value.code == "interpretation_citations"


def test_structured_map_requires_review_of_the_exact_prose_and_findings(
    structured_report, tmp_path
):
    task, pack, model = structured_report
    task.result.interpretation.map_findings.sensor_issues[0].kind = "drift"
    with pytest.raises(ValueError, match="exact prose and findings"):
        load_report_mapping(tmp_path, task, pack)
    task.interpretation_review = None
    with pytest.raises(ValueError, match="accepted grounding"):
        prepare_report_mapping(tmp_path, task, pack, model, Mock())
    model.invoke.assert_not_called()


@pytest.mark.parametrize("scope", ["snapshot_id", "generation_id", "tenant_id", "question"])
def test_typed_map_cannot_borrow_another_scope_or_questions_grounding_review(
    structured_report, tmp_path, scope
):
    task, pack, model = structured_report
    setattr(task, scope, "another-scope")
    with pytest.raises(ValueError, match="exact prose and findings"):
        load_report_mapping(tmp_path, task, pack)
    model.invoke.assert_not_called()


def test_grounding_covers_typed_inventory_and_rejects_partial_or_unsynchronized_review(
    structured_report,
):
    task, _, _ = structured_report
    assessment = task.interpretation_review.rounds[-1].assessment
    context = critic_context(task, task.result, {"ev-1": "original case source"}, "critic-0")
    assert "map_findings" in context["candidate_paragraphs"]
    assert context["candidate_paragraphs"]["map_findings"]["answer_text"] == (
        task.result.interpretation.answer.text
    )
    assert "original cited case sources and answer" in context["structured_map_review"]
    partial = assessment.model_dump()
    partial["checks"] = [
        check for check in partial["checks"] if check["paragraph_id"] != "map_findings"
    ]
    with pytest.raises(ValidationError) as rejected:
        validate_assessment(partial, task.result, {}, require_quotes=False)
    assert rejected.value.code == "grounding_coverage"
    inconsistent = assessment.model_dump()
    inconsistent["decision"] = "revise"
    inconsistent["checks"][0]["verdict"] = "unsupported"
    with pytest.raises(ValidationError) as rejected:
        validate_assessment(inconsistent, task.result, {}, require_quotes=False)
    assert rejected.value.code == "grounding_map_consistency"


def test_anchored_map_review_cannot_be_reused_after_its_authoritative_prose_changes(
    structured_report,
):
    task, _, _ = structured_report
    candidate = task.result
    sources = {"ev-1": "original case evidence", "ev-2": "original regional evidence"}
    assessment = task.interpretation_review.rounds[-1].assessment.model_dump()
    units = paragraphs(candidate)
    for check in assessment["checks"]:
        references = units[check["paragraph_id"]]["references"]
        reference = references[0] if references else "ev-1"
        check["support"] = [{"reference": reference, "quote": sources[reference]}]
    changed = candidate.model_copy(deep=True)
    changed.interpretation.answer.text += " Other observations require verification."
    retained = reusable_checks(
        candidate,
        changed,
        GroundingAssessment.model_validate(assessment),
        sources,
        sources,
    )
    assert retained
    assert "map_findings" not in {check.paragraph_id for check in retained}


def test_grounding_reviews_the_full_largest_report_including_typed_findings(structured_report):
    task, _, _ = structured_report
    value = task.result.model_dump()
    interpretation = value["interpretation"]
    for cause in ("operating_change", "instrumentation_or_telemetry"):
        interpretation["competing_causes"].append(
            {
                **interpretation["competing_causes"][0],
                "cause": cause,
            }
        )
    interpretation["regional_assessments"] *= 3
    interpretation["follow_up_questions"] = [
        "Did the instrument recover?",
        "Are the operating records complete?",
        "Can independent measurements resolve the cause?",
    ]
    task.result = AgentResult.model_validate(value)
    accept_fixture_review(task)
    assessment = GroundingCheckBatch.model_validate(
        task.interpretation_review.rounds[-1].assessment.model_dump()
    )
    reviewed = validate_assessment(assessment, task.result, {}, require_quotes=False)
    assert {check.paragraph_id for check in reviewed.checks} == paragraphs(task.result).keys()


def test_reflection_revises_prose_and_typed_findings_together_without_changing_the_ledger(
    structured_report,
):
    task, pack, _ = structured_report
    candidate = task.result
    criticism = task.interpretation_review.rounds[-1].assessment.model_dump()
    criticism["decision"] = "revise"
    for check in criticism["checks"]:
        if check["paragraph_id"] in {"answer", "map_findings"}:
            check["verdict"] = "unsupported"
    criticism = GroundingAssessment.model_validate(criticism)
    text = "P1-ST1-A has a suspected drift, not a confirmed hardware fault."
    findings = candidate.interpretation.map_findings.model_dump()
    findings["sensor_issues"][0]["kind"] = "drift"
    findings["sensor_issues"][0]["quote"]["text"] = text
    findings["instrumentation_quote"]["text"] = text
    revised = apply_revision(
        json.dumps(
            {
                "revisions": [
                    {"paragraph_id": "answer", "text": text, "references": ["ev-1"]},
                    {"paragraph_id": "map_findings", "map_findings": findings},
                ]
            }
        ),
        candidate,
        criticism,
    )
    validate_map_findings(revised.interpretation, pack)
    assert revised.model_dump(exclude={"interpretation"}) == candidate.model_dump(
        exclude={"interpretation"}
    )
    assert revised.interpretation.competing_causes == candidate.interpretation.competing_causes
    assert candidate_hash(revised) != candidate_hash(candidate)
    assert (
        reusable_checks(
            candidate,
            revised,
            task.interpretation_review.rounds[-1].assessment,
            {},
            {},
            require_quotes=False,
        )
        == []
    )


def test_structured_schema_is_required_only_for_explicitly_admitted_new_reports(report):
    task, _, _ = report
    legacy = bind_report_schema(AgentResult.model_json_schema(), task)
    assert "map_findings" not in legacy["$defs"]["EngineerInterpretation"]["properties"]
    assert "StructuredMapFindings" not in legacy["$defs"]
    task.report_schema = "structured-map-v1"
    current = bind_report_schema(AgentResult.model_json_schema(), task)
    interpretation = current["$defs"]["EngineerInterpretation"]
    assert "map_findings" in interpretation["required"]
    assert interpretation["properties"]["map_findings"] == {"$ref": "#/$defs/StructuredMapFindings"}
    specialist = task.model_copy(update={"role": "sensor_quality"})
    assert (
        "StructuredMapFindings"
        not in bind_report_schema(AgentResult.model_json_schema(), specialist)["$defs"]
    )


def test_legacy_serialization_hash_and_cached_artifact_bytes_are_unchanged(report, tmp_path):
    task, pack, model = report
    assert "report_schema" not in task.model_dump()
    assert "map_findings" not in task.model_dump()["result"]["interpretation"]
    expected = {
        "focus": "sensor_quality",
        "answer": {
            "text": "P1-ST1-A has a brief spike; P1-ST1-B is a healthy comparison.",
            "references": ["ev-1"],
        },
        "competing_causes": [
            {
                "text": "No joint loss.",
                "references": ["ev-1"],
                "cause": "leak",
                "stance": "not_established",
            }
        ],
        "regional_assessments": [
            {
                "text": "Hidden group metadata claims P2-ST1-A has an offset.",
                "references": ["ev-2"],
                "sensor_ids": ["P2-ST1-A", "P2-ST1-B"],
                "hypothesis": "instrumentation_or_telemetry",
            }
        ],
        "follow_up_questions": ["Did the instrument recover?"],
    }
    assert content_hash(task.result.interpretation.model_dump(mode="json")) == content_hash(
        expected
    )
    original = task.model_dump_json()
    assert AgentTask.model_validate_json(original).model_dump_json() == original
    telemetry = Telemetry(runtime_dir=tmp_path)
    try:
        first = prepare_report_mapping(tmp_path, task, pack, model, telemetry)
        artifact = next((tmp_path / "incident-report-mappings").glob("*.json"))
        exact_bytes = artifact.read_bytes()
        assert prepare_report_mapping(tmp_path, task, pack, model, telemetry) == first
        assert artifact.read_bytes() == exact_bytes
    finally:
        telemetry.close()
    assert first["protocol"] == "agent-output-mapping-v1"
    assert model.invoke.call_count == 1


@pytest.mark.parametrize("coercion", ["boolean", "interval"])
def test_new_typed_findings_do_not_coerce_invalid_values(structured_report, coercion):
    task, _, _ = structured_report
    value = task.result.interpretation.map_findings.model_dump()
    if coercion == "boolean":
        value["instrumentation_concern"] = "true"
    else:
        value["leaks"] = [
            {
                "segment_id": "P1",
                "assertion": "suspected",
                "interval": {"start_m": "100", "end_m": 200},
                "quote": value["instrumentation_quote"],
                "references": ["ev-1"],
            }
        ]
    with pytest.raises(ValueError):
        StructuredMapFindings.model_validate(value)


def test_offline_evaluation_still_extracts_independently_from_prose(structured_report, tmp_path):
    from subsea_copilot.evaluation_mapping import run_mapping

    task, pack, model = structured_report
    task.result.interpretation.map_findings.sensor_issues[0].kind = "drift"
    telemetry = Telemetry(runtime_dir=tmp_path)
    try:
        result = run_mapping(
            model,
            task.result.interpretation.model_dump(mode="json"),
            [{"id": s.id, "segment_id": s.segment_id} for s in pack.sensors],
            telemetry,
            tenant_id=task.tenant_id,
            generation_id=task.generation_id,
        )
    finally:
        telemetry.close()
    packet = json.loads(model.invoke.call_args.args[0][1].content)
    assert set(packet) == {"public_texts", "sensor_catalog", "quote_choices"}
    assert "map_findings" not in json.dumps(packet)
    assert result["mapping"]["sensor_issues"][0]["kind"] == "spike"
    assert model.invoke.call_count == 1
