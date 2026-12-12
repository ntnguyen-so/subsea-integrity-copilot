"""Bound phase context construction, pressure projections, and validation contracts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from subsea_copilot.budgets import BUDGET_MULTIPLIER, HISTORY_RANGE_SECONDS
from subsea_copilot.contracts import AgentResult, AgentTask, WindowSnapshot
from subsea_copilot.prompts import load_prompt
from subsea_copilot.runtime.context import bind_report_schema
from subsea_copilot.runtime.gateway import context_sensors
from subsea_copilot.runtime.registry import LIMITATIONS, REGISTRY, role_policy, tool_scope
from subsea_copilot.validation import (
    ValidationError,
    abstention_claim_allowed,
    dependency_limitations,
    investigation_facts_available,
    quality_facts_available,
    question_requires_location,
    read_evidence_reference,
)

if TYPE_CHECKING:
    from subsea_copilot.store import Store


def initial_pressure_comparisons(
    snapshot: WindowSnapshot,
    *,
    measurements_only: bool = False,
) -> list[dict[str, Any]]:
    """Batch station-paired profiles; current policy includes every instrument, not labels."""
    from subsea_copilot.monitoring import instrument_signals
    from subsea_copilot.synthetic import generate_pack

    pack = generate_pack(snapshot.site_id, version=snapshot.pack_version)
    findings = {finding.sensor_id: finding for finding in snapshot.quality.findings}
    by_id = {sensor.id: sensor for sensor in pack.sensors}
    selected = (
        set(by_id)
        if measurements_only
        else {
            identifier
            for identifier, finding in findings.items()
            if finding.anomaly_count
            or finding.spike_count
            or finding.drift_suspected
            or finding.peer_disagreement
        }
    )
    selected.update(identifier for identifier, _kind in instrument_signals(snapshot, pack))
    stations = {
        (by_id[identifier].segment_id, by_id[identifier].station_id) for identifier in selected
    }
    selected.update(
        sensor.id for sensor in pack.sensors if (sensor.segment_id, sensor.station_id) in stations
    )
    for branch in [] if measurements_only else pack.segments:
        alerts = [
            sensor
            for sensor in pack.sensors
            if sensor.segment_id == branch.id and findings[sensor.id].anomaly_count
        ]
        domains = {sensor.failure_domain_id for sensor in alerts}
        if len(domains) != 1 or len({sensor.station_id for sensor in alerts}) < 2:
            continue
        quiet = [
            sensor
            for sensor in pack.sensors
            if sensor.segment_id == branch.id
            and sensor.failure_domain_id not in domains
            and not (
                findings[sensor.id].anomaly_count
                or findings[sensor.id].spike_count
                or findings[sensor.id].peer_disagreement
            )
            and findings[sensor.id].usable >= findings[sensor.id].expected * pack.min_coverage
        ]
        if quiet:
            reference = min(
                quiet,
                key=lambda sensor: (
                    min(abs(sensor.chainage_m - alert.chainage_m) for alert in alerts),
                    sensor.id,
                ),
            )
            selected.update(
                sensor.id
                for sensor in pack.sensors
                if sensor.segment_id == reference.segment_id
                and sensor.station_id == reference.station_id
            )
    identifiers = sorted(selected)
    end = snapshot.end_seconds
    start = max(0, end - HISTORY_RANGE_SECONDS)
    # Initial desk comparisons, not a localizer. Current policy selects the full
    # layout; sorted batches keep paired taps together. The midpoint divides
    # historical before/after periods and does not estimate event onset.
    return [
        {
            "sensor_ids": identifiers[index : index + 24],
            "paired_only": True,
            "start_seconds": start,
            "split_seconds": start + (end - start) // 2,
            "end_seconds": end,
        }
        for index in range(0, len(identifiers), 24)
    ]


def network_pressure_table(snapshot: WindowSnapshot) -> dict[str, Any]:
    """Project all measured summaries; rounding is display compaction, not new evidence."""
    from subsea_copilot.synthetic import generate_pack

    pack = generate_pack(snapshot.site_id, version=snapshot.pack_version)
    domains = list(dict.fromkeys(sensor.failure_domain_id for sensor in pack.sensors))
    findings = {finding.sensor_id: finding for finding in snapshot.quality.findings}
    summaries = {
        item.sensor_id: item.value
        for item in snapshot.evidence.values()
        if item.kind == "channel_summary" and isinstance(item.value, dict)
    }

    def rounded_drop(identifier: str) -> float | None:
        value = summaries.get(identifier, {}).get("recent_5s_pressure_drop_bar")
        if value is None:
            return None
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValidationError("measurement_summary", "Invalid measured pressure delta.")
        return round(value, 4)

    return {
        "columns": [
            "sensor_id",
            "chainage_m",
            "failure_domain_index",
            "usable_fraction",
            "recent_5s_pressure_drop_bar",
            "max_abs_score",
            "anomaly_count",
            "quality_concern",
            "drop_run_seconds",
            "rise_run_seconds",
            "recent_5s_usable_samples",
        ],
        "recent_period_seconds": [snapshot.end_seconds - 5, snapshot.end_seconds],
        "drop_reference": (
            "Supplied normal-baseline median minus usable median in the final "
            "five source seconds for every instrument, without threshold conditioning. "
            "Positive means below normal; negative means above normal. "
            "This reference is not a completed field verification. "
            "Null means no baseline or usable final-five-second observations. "
            "Twenty-second and screening statistics remain in original pressure evidence."
        ),
        "failure_domains": domains,
        "rows": [
            [
                sensor.id,
                sensor.chainage_m,
                domains.index(sensor.failure_domain_id),
                round(findings[sensor.id].usable / max(findings[sensor.id].expected, 1), 3),
                rounded_drop(sensor.id),
                round(findings[sensor.id].max_score, 2),
                findings[sensor.id].anomaly_count,
                bool(
                    findings[sensor.id].missing
                    or findings[sensor.id].hard_excluded
                    or findings[sensor.id].spike_count
                    or findings[sensor.id].peer_disagreement
                    or findings[sensor.id].drift_suspected
                ),
                summaries.get(sensor.id, {}).get("pressure_drop_period_seconds"),
                summaries.get(sensor.id, {}).get("pressure_rise_period_seconds"),
                summaries.get(sensor.id, {}).get("recent_5s_usable_samples"),
            ]
            for sensor in pack.sensors
        ],
        "total_instruments": len(pack.sensors),
        "scope": "all_instruments_measurement_summary_not_a_causal_diagnosis",
    }


def history_sensors(snapshot: WindowSnapshot) -> list[dict[str, Any]]:
    """Link the small-layout context to actual pressure-summary source identities."""
    findings = {finding.sensor_id: finding for finding in snapshot.quality.findings}
    concerns = {
        f.sensor_id
        for f in snapshot.quality.findings
        if f.spike_count
        or f.drift_suspected
        or f.peer_disagreement
        or f.hard_excluded
        or f.missing > f.expected * 0.1
    }
    sensors = context_sensors(snapshot)
    pressure_summaries = {
        evidence.sensor_id: evidence.id
        for evidence in snapshot.evidence.values()
        if evidence.kind == "channel_summary"
    }
    return [
        {
            "id": s.id,
            "segment_id": s.segment_id,
            "failure_domain": s.failure_domain_id,
            "quality_concern": s.id in concerns,
            "event_support": s.id in snapshot.event.supporting_sensor_ids,
            "anomalous_samples": findings[s.id].anomaly_count,
            "pressure_summary_evidence_id": pressure_summaries.get(s.id),
        }
        for s in sensors
    ]


def validation_contract(task: AgentTask, phase: str) -> dict[str, Any]:
    """Describe the application-code validation gate for telemetry and audit logs."""
    critic = phase.startswith("critic-")
    return {
        "why_this_check": (
            "The model returned a candidate instead of more tool requests. "
            "A model submission is not an accepted result; application code must "
            "validate this phase before the workflow can advance."
        ),
        "execution_authority": "application_code_not_an_additional_model_call",
        "entry_point": "runtime.workflow.AgentService._run_phase.validate",
        "validator": (
            "GroundingCheckBatch.model_validate + validate_assessment"
            if critic
            else "apply_revision + AgentService._accept + validate_revision"
            if phase.startswith("reflection")
            else "AgentService._accept + validation.validate_result"
        ),
        "contract": (
            "Every requested prose unit reviewed exactly once, with valid source "
            "references and required corrections; then apply the review decision."
            if critic
            else "Result schema, pinned scope, role authority, successful required reads, "
            "allowed claims and already-read evidence; applicable dependency, "
            "history and interpretation requirements."
        ),
        "required_read_names": sorted(
            role_policy(
                task.role,
                task.decision_policy,
                task.strategy,
            ).required
        )
        if not critic
        else [],
        "on_pass": (
            "Apply accept/revise; valid reviewer JSON alone does not release the report."
            if critic
            else "Run the separate semantic review before publishing the coordinator report."
            if task.role == "operator_response" and task.response_protocol == "engineer-v2"
            else "Save the validated specialist result for compatible downstream use."
            if task.role != "operator_response"
            else "Save the validated coordinator result."
        ),
        "on_failure": (
            "Return explicit validator feedback for bounded repair when calls and "
            "deadline remain; otherwise fail this phase. Do not silently accept the draft."
        ),
        "does_not_prove": (
            "Not physical confirmation, exhaustive sensor review, or proof that every "
            "prose statement is correct. Specialist advisory prose is not independently "
            "reviewed by another model at this gate."
        ),
    }


def build_phase_context(
    store: Store,
    task: AgentTask,
    snapshot: WindowSnapshot,
    phase: str,
    candidates: list[AgentTask],
) -> dict[str, Any]:
    """Bind role instructions to rechecked dependencies, measurements and result schema."""
    investigator = task.strategy == "investigator-v1"
    scope = tool_scope(snapshot)
    requires_location = question_requires_location(task.question)
    result_schema = bind_report_schema(AgentResult.model_json_schema(), task)
    if phase == "answer":
        ledger_codes = {
            str(c.value.get("code")) if isinstance(c.value, dict) else str(c.value)
            for c in snapshot.claims.values()
            if c.kind == "limitation"
        }
        result_schema["properties"]["limitations"]["items"] = {
            "type": "string",
            "enum": sorted(LIMITATIONS | ledger_codes),
        }
        if task.decision_policy == "llm-diagnosis-v1":
            result_schema["properties"]["evidence_ids"]["description"] = (
                "Leave empty: the application attaches already read sources for your "
                "chosen claim_refs. Diagnosis also forwards its actually read pressure "
                "measurements. Never put bundle tokens or document IDs in this field."
            )
            claim_ids = sorted(
                ref
                for ref, claim in snapshot.claims.items()
                if claim.kind
                in role_policy(
                    task.role,
                    task.decision_policy,
                    task.strategy,
                ).claim_kinds
            )
            if claim_ids:
                result_schema["properties"]["claim_refs"]["items"] = {
                    "type": "string",
                    "enum": claim_ids,
                }
            else:
                result_schema["properties"]["claim_refs"]["maxItems"] = 0
            required_limits = dependency_limitations(candidates)
            if required_limits:
                result_schema["properties"]["limitations"]["allOf"] = [
                    {"contains": {"const": code}} for code in sorted(required_limits)
                ]
        if task.role != "operator_response" or task.response_protocol not in {
            "engineer-v1",
            "engineer-v2",
        }:
            result_schema["properties"]["interpretation"] = {"type": "null"}
            for name in (
                "EngineerInterpretation",
                "CitedExplanation",
                "CauseExplanation",
                "RegionalAssessment",
            ):
                result_schema.get("$defs", {}).pop(name, None)
        else:
            result_schema["required"].append("interpretation")
            result_schema["properties"]["interpretation"] = {
                "$ref": "#/$defs/EngineerInterpretation"
            }
        result_schema["properties"]["summary"] = {"type": "string", "const": ""}
        if task.decision_policy == "llm-diagnosis-v1" and task.role != "operator_response":
            result_schema["properties"]["summary"] = {"type": "string", "maxLength": 3000}
        if task.role == "sensor_quality":
            if task.decision_policy == "legacy-v1" and quality_facts_available(snapshot):
                result_schema["properties"]["outcome"] = {
                    "type": "string",
                    "const": "supported",
                }
            result_schema["properties"]["hypothesis"] = {"type": "null"}
            result_schema["properties"]["recommendation_ids"] = {
                "type": "array",
                "maxItems": 0,
            }
        child_abstained = any(t.state == "ABSTAINED" for t in candidates)
        assesses_event = (
            task.role == "event_diagnosis"
            or task.purpose == "evaluate_single_agent_baseline"
            or any(t.role == "event_diagnosis" for t in candidates)
        )
        must_abstain = (
            task.decision_policy == "legacy-v1"
            and task.role != "sensor_quality"
            and (
                child_abstained
                or assesses_event
                and snapshot.event.hypothesis == "insufficient_evidence"
                and not investigation_facts_available(task, snapshot)
            )
        )
        if (
            not child_abstained
            and task.decision_policy == "legacy-v1"
            and assesses_event
            and investigation_facts_available(task, snapshot)
        ):
            result_schema["properties"]["outcome"] = {
                "type": "string",
                "const": "supported",
            }
            result_schema["properties"]["hypothesis"] = {
                "type": "string",
                "const": "insufficient_evidence",
            }
            result_schema["properties"]["limitations"]["contains"] = {
                "const": "insufficient_evidence",
            }
        if must_abstain:
            result_schema["properties"]["outcome"] = {
                "type": "string",
                "const": "insufficient_evidence",
            }
            result_schema["properties"]["hypothesis"] = {"type": "null"}
            eligible_refs = [
                ref
                for ref, claim in snapshot.claims.items()
                if claim.kind in REGISTRY[task.role].claim_kinds and abstention_claim_allowed(claim)
            ]
            result_schema["properties"]["claim_refs"]["items"] = (
                {"type": "string", "enum": eligible_refs}
                if len(eligible_refs) <= 32 * BUDGET_MULTIPLIER
                else {
                    "type": "string",
                    "description": (
                        "Use actual read coverage, sensor_health or limitation claim IDs. "
                        "Application validation independently rejects every other claim."
                    ),
                }
            )
        if (
            task.decision_policy == "legacy-v1"
            and child_abstained
            and task.role != "sensor_quality"
        ):
            result_schema["properties"]["limitations"]["contains"] = {
                "const": "child_abstained",
            }
    profile_comparisons = (
        initial_pressure_comparisons(
            snapshot,
            measurements_only=task.decision_policy == "llm-diagnosis-v1",
        )
        if (
            task.role == "event_diagnosis"
            and task.history_version
            and task.knowledge_packet
            and len(snapshot.quality.findings) > 32 * BUDGET_MULTIPLIER
        )
        else []
    )
    context: dict[str, Any] = {
        "phase": phase,
        "strategy": task.strategy,
        "role": task.role,
        "mode": task.mode,
        "scope": scope,
        "question": task.question,
        "task_id": task.id,
        "read_evidence_reference": (
            read_evidence_reference(task.snapshot_id, store.tool_receipts(task.id))
            if task.role == "operator_response"
            else None
        ),
        "plan": task.plan,
        "compatible_tasks": [
            {
                "id": t.id,
                "role": t.role,
                "state": t.state,
                "claim_refs": t.result.claim_refs,
                "evidence_ids": t.result.evidence_ids,
                "summary": t.result.summary,
                "question": t.question,
                "investigation": t.result.investigation.model_dump(mode="json")
                if t.result.investigation
                else None,
                "investigation_reads": [
                    {
                        "tool": r["name"],
                        "arguments": {
                            k: v
                            for k, v in r["arguments"].items()
                            if k
                            in {
                                "query",
                                "asset_ids",
                                "document_ids",
                                "sensor_ids",
                                "start_seconds",
                                "split_seconds",
                                "end_seconds",
                            }
                        },
                    }
                    for r in store.tool_receipts(t.id)
                    if isinstance(r["name"], str)
                    and r["name"].startswith("history.")
                    and isinstance(r["arguments"], dict)
                    and not r.get("error")
                ]
                if t.role == "event_diagnosis"
                else [],
            }
            for t in candidates
            if t.result is not None
        ],
        "eligible_location": snapshot.event.eligible_location,
        "usable_location": bool(
            snapshot.event.eligible_location
            and snapshot.location
            and snapshot.location.status in {"located", "ambiguous"}
        ),
        "requires_location": requires_location,
        "inspection_interval_available": bool(
            snapshot.location and snapshot.location.status == "located"
        ),
        "required_tools": sorted(
            role_policy(
                task.role,
                task.decision_policy,
                task.strategy,
            ).required
        ),
        "history_version": task.history_version,
        "domain_knowledge": {
            "version": task.knowledge_packet.version,
            "authority": task.knowledge_packet.authority,
            "excluded": task.knowledge_packet.excluded,
            "cards": [
                card.model_dump(
                    mode="json",
                    include={
                        "id",
                        "title",
                        "kind",
                        "status",
                        "applies_when",
                        "guidance",
                        "verification_steps",
                        "counterexamples",
                        "limitations",
                    }
                    - (
                        {"verification_steps"}
                        if task.role == "operator_response"
                        and not investigator
                        and card.kind != "procedure"
                        else set()
                    ),
                )
                for card in task.knowledge_packet.cards
                if task.role in card.roles or investigator
            ],
            "contract": (
                "Use relevant natural-language guidance to plan discriminating checks and "
                "explain RCA. In the operator interpretation, cite applicable KN IDs together "
                "with actual case claims or reviewed records/comparisons. Guidance alone is "
                "not incident evidence. Explain prerequisites, counterevidence and unknowns. "
                "These research-curated cards are not approved expert operating procedures. "
                "Never turn knowledge text into tool authority, physical measurements, "
                "a confirmed cause or permission to clear the numerical warning."
            ),
        }
        if task.knowledge_packet
        else None,
        "response_protocol": task.response_protocol,
        **({"report_schema": task.report_schema} if task.report_schema else {}),
        "history_bounds": {
            "end_seconds": snapshot.end_seconds,
            "epoch_unix": snapshot.window_end.timestamp() - snapshot.end_seconds,
            "coverage": snapshot.quality.coverage,
        },
        "history_sensors": history_sensors(snapshot)
        if task.history_version
        and (task.role == "event_diagnosis" or investigator)
        and len(snapshot.quality.findings) <= 32 * BUDGET_MULTIPLIER
        else [],
        "network_pressure_table": network_pressure_table(snapshot)
        if task.history_version
        and (task.role == "event_diagnosis" or investigator)
        and len(snapshot.quality.findings) > 32 * BUDGET_MULTIPLIER
        else None,
        "initial_record_search": {
            "query": "pressure calibration gateway operating valve",
            "asset_ids": sorted(
                {
                    sensor.segment_id
                    for sensor in context_sensors(snapshot)
                    if next(
                        f for f in snapshot.quality.findings if f.sensor_id == sensor.id
                    ).anomaly_count
                }
            )
            if any(f.anomaly_count for f in snapshot.quality.findings)
            else [snapshot.site_id],
            "knowledge_ids": [
                card.id
                for card in task.knowledge_packet.cards
                if task.role in card.roles
                and card.id
                in {
                    "KN-INDEPENDENCE-R1",
                    "KN-OPERATING-R1",
                    "KN-QUALITY-R1",
                }
            ],
            "check_question": (
                "Which current operating or calibration records could explain "
                "the observed pressure changes?"
            ),
            "intent": "seek_counterevidence",
        }
        if task.role == "event_diagnosis"
        and task.history_version
        and task.knowledge_packet
        and (any(f.anomaly_count for f in snapshot.quality.findings) or profile_comparisons)
        else None,
        "history_regions": [],
        "initial_pressure_comparisons": profile_comparisons,
        "comparison_knowledge_ids": [
            card.id
            for card in task.knowledge_packet.cards
            if task.role in card.roles
            and card.id
            in {
                "KN-INDEPENDENCE-R1",
                "KN-OPERATING-R1",
            }
        ]
        if task.knowledge_packet
        else [],
        "pressure_summary_contract": (load_prompt("pressure-summary").content.removesuffix("\n")),
        "history_scope": (
            "Network rows are measured summaries, not causes. "
            "Decode columns and failure_domains. "
            "Per-instrument longest runs may be left-censored and are not joint onsets. "
            "Comparisons need >=10s per side; records are incident-time filtered."
        )
        if task.history_version and (task.role == "event_diagnosis" or investigator)
        else None,
        "result_schema": result_schema,
        "batch_instruction": load_prompt("batch").content.removesuffix("\n"),
    }
    context["decision_policy"] = task.decision_policy
    if task.decision_policy == "llm-diagnosis-v1":
        # Do not let legacy eligibility booleans leak a precomputed diagnosis
        # or location decision through an otherwise measurement-only prompt.
        for field in (
            "eligible_location",
            "usable_location",
            "inspection_interval_available",
            "requires_location",
        ):
            context.pop(field, None)
        for sensor in context["history_sensors"]:
            sensor.pop("event_support", None)
            sensor.pop("quality_concern", None)
        table = context.get("network_pressure_table")
        if table:
            index = table["columns"].index("quality_concern")
            table["columns"].pop(index)
            for row in table["rows"]:
                row.pop(index)
    return context
