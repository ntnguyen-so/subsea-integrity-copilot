"""Project accepted structured findings; retain extraction only for historical prose.

New findings are authored and grounded with the report, not inferred a second time.
Historical extraction artifacts keep their exact identity, validation and retry rules.
"""

import logging
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from pydantic import Field, JsonValue, TypeAdapter

from .contracts import AgentTask, SitePack, content_hash
from .execution_usage import summarize_usage
from .mapping_contracts import (
    OutputMapping,
    StrictMapping,
    extraction_packet,
    public_texts,
    validate_mapping,
)
from .telemetry import Telemetry

LOGGER = logging.getLogger(__name__)
JSON_VALUE = TypeAdapter(JsonValue)


class SavedReportMapping(StrictMapping):
    task_id: str
    tenant_id: str
    generation_id: str
    snapshot_id: str
    pack_version: str
    interpretation_sha256: str
    catalog_sha256: str
    extraction: dict[str, Any] = Field()


def sensor_catalog(pack: SitePack) -> list[dict[str, Any]]:
    return [
        {"id": sensor.id, "station_id": sensor.station_id, "segment_id": sensor.segment_id}
        for sensor in pack.sensors
    ]


def _basis(task: AgentTask, pack: SitePack) -> dict[str, str]:
    """Bind extraction to a succeeded root interpretation, excluding partial/child outputs."""
    # Harness guide section 19: extraction labels what this exact accepted report
    # said; it must not diagnose from sensor data or use hidden scenario truth.
    # Identity/catalog changes invalidate reuse even when a label happens to match.
    if (
        task.state != "SUCCEEDED"
        or task.parent_id is not None
        or task.role != "operator_response"
        or task.result is None
        or task.result.interpretation is None
    ):
        raise ValueError("Map extraction requires an accepted coordinator interpretation")
    return {
        "task_id": task.id,
        "tenant_id": task.tenant_id,
        "generation_id": task.generation_id,
        "snapshot_id": task.snapshot_id,
        "pack_version": pack.version,
        "interpretation_sha256": content_hash(
            task.result.interpretation.model_dump(mode="json"),
        ),
        "catalog_sha256": content_hash(JSON_VALUE.validate_python(sensor_catalog(pack))),
    }


def _path(directory: Path, task: AgentTask) -> Path:
    identifier = content_hash([task.tenant_id, task.id])
    return directory / "incident-report-mappings" / f"{identifier}.json"


def _execution_usage(task: AgentTask, receipt: dict[str, Any]) -> dict[str, object]:
    """Reprice current and retained failed attempts from original model receipts."""
    attempts = [*receipt.get("previous_extractions", []), receipt]
    calls = [
        metadata
        for attempt in attempts
        for metadata in attempt.get(
            "model_receipts",
            [attempt["model_receipt"]] if attempt.get("model_receipt") else [],
        )
    ]
    return summarize_usage(
        [
            task.model_copy(
                update={
                    "model_calls": sum(attempt["model_calls"] for attempt in attempts),
                }
            )
        ],
        calls,
    )


def load_report_mapping(
    directory: Path,
    task: AgentTask,
    pack: SitePack,
) -> dict[str, Any] | None:
    """Project reviewed typed findings, or validate a historical extraction artifact.

    Legacy artifact absence returns None. Invalid structured findings, symlinks,
    oversized files and mismatched legacy packets raise without inference or fallback.
    """
    if _has_structured_report(task):
        return _structured_report_mapping(task, pack)
    path = _path(directory, task)
    if not path.exists():
        return None
    if path.is_symlink() or path.stat().st_size > 2_000_000:
        raise ValueError("Map extraction artifact is linked or exceeds its size bound")
    saved = SavedReportMapping.model_validate_json(path.read_text(encoding="utf-8"))
    if saved.model_dump(exclude={"extraction"}) != _basis(task, pack):
        raise ValueError("Map extraction does not match the accepted report and catalog")
    assert task.result is not None and task.result.interpretation is not None
    texts = public_texts(task.result.interpretation.model_dump(mode="json"))
    extraction = saved.extraction
    packet = (
        extraction_packet(
            task.result.interpretation.model_dump(mode="json"),
            sensor_catalog(pack),
        )
        if extraction.get("quote_protocol") == "paragraph-pointer-v1"
        else {
            "public_texts": texts,
            "sensor_catalog": sensor_catalog(pack),
        }
    )
    if (
        extraction.get("packet_sha256") != content_hash(JSON_VALUE.validate_python(packet))
        or extraction.get("ground_truth_supplied") is not False
        or extraction.get("source_text_scope") != "incident-answer-only-v1"
    ):
        raise ValueError("Map extraction has an unmatched or non-truth-blind input")
    if extraction.get("status") == "completed":
        mapping = OutputMapping.model_validate(extraction.get("mapping"))
        validate_mapping(mapping, texts, sensor_catalog(pack))
        if extraction.get("output_sha256") != content_hash(
            mapping.model_dump(mode="json"),
        ):
            raise ValueError("Map labels differ from the preserved extractor output")
    elif extraction.get("status") != "failed" or extraction.get("mapping") is not None:
        raise ValueError("Map extraction has an invalid completion state")
    extraction["execution_usage"] = _execution_usage(task, extraction)
    return extraction


def prepare_report_mapping(
    directory: Path,
    task: AgentTask,
    pack: SitePack,
    model: BaseChatModel | None,
    telemetry: Telemetry,
    *,
    retry_failed: bool = False,
) -> dict[str, Any]:
    """Project typed reports without inference; cache historical extraction atomically.

    retry_failed preserves previous receipts and their costs; completed results are
    never automatically reinterpreted. Mapping failure is evidence, not an empty success.
    """
    # Retry only this presentation step when explicitly requested, retaining
    # failed inference receipts and usage. Never rerun diagnosis or fall back to
    # detector labels to make an extraction failure look like a completed map.
    if _has_structured_report(task):
        return _structured_report_mapping(task, pack)

    basis = _basis(task, pack)
    existing = load_report_mapping(directory, task, pack)
    if existing is not None and (existing["status"] == "completed" or not retry_failed):
        return existing
    if model is None:
        raise ValueError(
            "Historical report extraction requires a model when no reusable result exists"
        )
    from .evaluation_mapping import run_mapping

    assert task.result is not None and task.result.interpretation is not None
    receipt = run_mapping(
        model,
        task.result.interpretation.model_dump(mode="json"),
        sensor_catalog(pack),
        telemetry,
        tenant_id=task.tenant_id,
        generation_id=task.generation_id,
    )
    previous = (
        []
        if existing is None
        else [
            *existing.get("previous_extractions", []),
            {key: value for key, value in existing.items() if key != "previous_extractions"},
        ]
    )
    receipt["previous_extractions"] = previous
    receipt["execution_usage"] = _execution_usage(task, receipt)
    path = _path(directory, task)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".pending")
    temporary.write_text(
        SavedReportMapping(**basis, extraction=receipt).model_dump_json(),
        encoding="utf-8",
    )
    temporary.replace(path)
    if receipt["status"] != "completed":
        LOGGER.error(
            "Report map extraction failed task_id=%s code=%s", task.id, receipt.get("error_code")
        )
    return receipt


def _has_structured_report(task: AgentTask) -> bool:
    return task.report_schema is not None or (
        task.result is not None
        and task.result.interpretation is not None
        and task.result.interpretation.map_findings is not None
    )


def _structured_report_mapping(task: AgentTask, pack: SitePack) -> dict[str, Any]:
    """Keep the browser receipt shape without an extractor, sidecar or fallback."""
    from .grounding import candidate_hash, paragraphs, structured_review_material_hash
    from .interpretation import validate_map_findings

    basis = _basis(task, pack)
    assert task.result is not None and task.result.interpretation is not None
    if task.report_schema is None or task.response_protocol != "engineer-v2":
        raise ValueError("Structured findings require an admitted engineer-v2 report schema")
    if task.site_id != pack.id:
        raise ValueError("Structured report map differs from its pinned site")
    interpretation = task.result.interpretation
    validate_map_findings(interpretation, pack)
    review = task.interpretation_review
    if review is None:
        raise ValueError("Structured report map requires an accepted grounding review")
    final = review.rounds[-1]
    checks = final.assessment.checks
    if (
        review.protocol != "semantic-grounding-v2"
        or final.material_hash
        != structured_review_material_hash(task, task.result, review.source_hash)
        or final.candidate_hash != candidate_hash(task.result)
        or final.assessment.decision != "accept"
        or len(checks) != len(paragraphs(task.result))
        or {check.paragraph_id for check in checks} != paragraphs(task.result).keys()
        or any(check.verdict != "supported" for check in checks)
    ):
        raise ValueError("Structured report map lacks review of this exact prose and findings")
    assert interpretation.map_findings is not None
    mapping = interpretation.map_findings.output_mapping().model_dump(mode="json")
    packet = {
        **basis,
        "findings": interpretation.map_findings.model_dump(mode="json"),
        "reviewed_candidate_sha256": final.candidate_hash,
    }
    receipt: dict[str, Any] = {
        "status": "completed",
        "protocol": "structured-map-v1",
        "input_sha256": content_hash(JSON_VALUE.validate_python(packet)),
        "packet_sha256": content_hash(JSON_VALUE.validate_python(packet)),
        "ground_truth_supplied": False,
        "source_text_scope": "incident-answer-only-v1",
        "quote_protocol": "authored-quote-v1",
        "mapping": mapping,
        "output_sha256": content_hash(mapping),
        "model_calls": 0,
        "model_receipts": [],
        "previous_extractions": [],
    }
    receipt["execution_usage"] = _execution_usage(task, receipt)
    return receipt
