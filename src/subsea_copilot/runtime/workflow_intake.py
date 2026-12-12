"""Application-owned mandatory intake planning, audit metadata, and dispatch."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from subsea_copilot.budgets import (
    BUDGET_MULTIPLIER,
    HEALTH_PAGE_SIZE,
    HISTORY_DOCUMENT_LIMIT,
    HISTORY_RANGE_SECONDS,
)
from subsea_copilot.contracts import AgentTask, WindowSnapshot
from subsea_copilot.runtime.gateway import ToolGateway, ranked_findings
from subsea_copilot.validation import ValidationError


def intake_selection(
    task: AgentTask,
    snapshot: WindowSnapshot,
    name: str,
    arguments: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any]:
    """Explain application-owned intake choices as audit metadata, not model reasoning."""
    # Keep window bounds, source clock and historical comparison range distinct;
    # choosing a batch or midpoint is not detecting a physical event onset.
    duration = (snapshot.window_end - snapshot.window_start).total_seconds()
    start = snapshot.end_seconds - duration
    window = f"[{start:g}, {snapshot.end_seconds:g}) seconds"
    reasons = {
        "ontology.neighbors": (
            "Identify sensor positions, paired taps and shared acquisition connections "
            "before attributing a reading problem to an individual sensor. Agreement "
            "between sensors sharing a gateway is not independent confirmation."
        ),
        "quality.conflicts": (
            "Separate conflicting or hard-excluded readings from usable pressure changes "
            "before assessing sensor health. Coverage alone cannot explain unusable data."
        ),
        "quality.coverage": (
            "Establish expected, received and usable reading counts before interpreting "
            "sensor histories. Missing data must not be interpreted as zero pressure "
            "or as proof that an instrument failed."
        ),
        "quality.sensor_patterns": (
            "Aggregate coverage and conflicts cannot identify which individual histories "
            "need attention. Read the first bounded, ranked health page; selected "
            "instruments are triage candidates, not automatically faulty sensors."
        ),
        "evidence.get": (
            "Open original measurement or specialist-cited sources, rather than "
            "making an assessment from summaries or reference IDs alone."
        ),
        "pressure.measurements": (
            "Read actual measured network pressure changes before choosing a physical "
            "or instrumentation explanation; numerical screening labels are not a diagnosis."
        ),
        "task.result": (
            "Read the compatible specialist's validated findings, original reviewed "
            "context and limitations before downstream diagnosis or final synthesis."
        ),
        "history.search": (
            "Seek operating, calibration and shared-gateway explanations that could "
            "contradict a leak interpretation, rather than treating an alert as its cause."
        ),
        "history.read": (
            "Open actual records returned by the preceding search, including "
            "contradictory or superseded hits; search titles alone are not evidence."
        ),
        "history.compare": (
            "Read paired time profiles and contrasting observers to distinguish a joint "
            "physical pressure change from an isolated measurement or acquisition problem."
        ),
        "event.assess": (
            "Read the legacy numerical event screening and its prerequisites; "
            "a computed screening hypothesis is not physical confirmation."
        ),
        "event.counterevidence": (
            "Read legacy screening counterevidence and alternative explanations "
            "before deciding whether its event hypothesis can support an answer."
        ),
        "location.fit": (
            "The legacy snapshot is eligible for location fitting. Read its fit and "
            "limitations before offering an inspection interval; eligibility alone "
            "does not establish an exact leak point."
        ),
        "criteria.explain": (
            "Read legacy decision and publication limits before final synthesis, "
            "so unsupported causes or locations remain unresolved."
        ),
    }
    details: dict[str, Any] = {
        "rule": "application-intake-v2",
        "rule_source": "runtime.workflow.AgentService._required_intake",
        "trigger": (
            "Required by the role's tool policy; not triggered by a newly detected "
            "anomaly or conflict."
            if name in context["required_tools"]
            else "Conditional application intake derived from available source references, "
            "history context or legacy location eligibility."
        ),
        "execution_stage": "Before the first answer-model turn, not a model-selected call.",
        "required_role": task.role,
        "decision_policy": task.decision_policy,
        "why_this_call": reasons[name],
        "why_these_parameters": (
            f"Inherit the parent task's immutable {window} window ({duration:g} seconds); "
            "this tool does not choose a new time range. The window end is "
            f"{snapshot.end_seconds:g}s, not the source clock "
            f"{snapshot.clock_seconds:g}s. Keep the pinned snapshot and version arguments."
        ),
        "window": {
            "start_seconds": start,
            "end_seconds": snapshot.end_seconds,
            "duration_seconds": duration,
            "source_clock_seconds": snapshot.clock_seconds,
            "selection": "parent_task_pinned_snapshot",
            "boundaries": "start inclusive, end exclusive",
        },
    }
    if name == "task.result":
        source = next(
            item for item in context["compatible_tasks"] if item["id"] == arguments["task_id"]
        )
        comparisons = (source.get("investigation") or {}).get("comparison_call_ids", [])
        offset = arguments.get("comparison_offset", 0)
        reviewed = (
            task.response_protocol in {"engineer-v1", "engineer-v2"}
            and source.get("investigation") is not None
        )
        paged = reviewed and task.decision_policy == "llm-diagnosis-v1"
        details["source_task"] = {
            "task_id": source["id"],
            "role": source["role"],
            "comparison_offset": offset,
            "total_cited_comparisons": len(comparisons),
            "comparison_delivery": (
                "single_comparison_page"
                if paged
                else "all_cited_comparisons"
                if reviewed
                else "specialist_result_only"
            ),
            "comparison_call_ids_on_page": (
                comparisons[offset : offset + 1] if paged else comparisons if reviewed else []
            ),
        }
        details["why_these_parameters"] += (
            f" Select compatible {source['role']} task {source['id']}, not an arbitrary "
            "historical task. Revalidate its lineage and scope."
        )
        details["why_these_parameters"] += (
            " "
            f"Comparison page {offset} carries at most one original comparison; "
            "application intake visits every cited page instead of assuming page zero "
            "contains the complete specialist handoff."
            if paged
            else " Legacy reviewed context returns all cited comparisons together, not a "
            "single-comparison page."
            if reviewed
            else " This response protocol returns the specialist result without a "
            "reviewed-comparison context."
        )
    if name == "history.search":
        details["selected_assets"] = arguments["asset_ids"]
        details["why_these_parameters"] += (
            f" Query {arguments['query']!r} covers pressure, calibration, gateway and "
            "operating alternatives. The initial search selects segments containing "
            "screening anomalies, or the site scope if none exist; these are search "
            "candidates, not diagnosed faulty assets. Record validity is checked "
            "against the pinned incident, not today's wall clock."
        )
    if name == "history.compare":
        groups = context["initial_pressure_comparisons"]
        details["comparison_scope"] = {
            key: arguments[key]
            for key in (
                "sensor_ids",
                "start_seconds",
                "split_seconds",
                "end_seconds",
                "paired_only",
            )
        }
        details["why_these_parameters"] = (
            f"Historical range [{arguments['start_seconds']}, "
            f"{arguments['end_seconds']})s is distinct from the monitoring window "
            f"{window}. Initial history starts at max(0, window end - "
            f"{HISTORY_RANGE_SECONDS}s), with the split at its integer midpoint "
            f"({arguments['split_seconds']}s); neither boundary is a detected onset. "
            "Measurement-only policy includes all instruments; legacy policy expands "
            "flagged stations with paired taps and qualifying quiet references. "
            f"Sorted IDs are divided into {len(groups)} groups of at most 24 sensors; "
            "paired-only mode retains station pairs without a cross-station matrix."
        )
    if name == "evidence.get":
        selected = set(arguments["ids"])
        details["source_tasks"] = [
            {
                "task_id": item["id"],
                "role": item["role"],
                "selected_evidence_ids": sorted(selected.intersection(item["evidence_ids"])),
            }
            for item in context["compatible_tasks"]
            if selected.intersection(item["evidence_ids"])
        ]
        details["selected_sources"] = [
            {
                "evidence_id": ref,
                "kind": snapshot.evidence[ref].kind,
                "sensor_id": snapshot.evidence[ref].sensor_id,
            }
            for ref in arguments["ids"]
        ]
        details["why_these_parameters"] += (
            " Select the explicit referenced sources, including pressure summaries "
            "for diagnosis and location-fit sources for legacy synthesis where present; "
            "not every evidence item in the snapshot. Intake uses batches of at most "
            "24 IDs to bound upfront payloads, grouping large coordinator reads by "
            "evidence kind. This is an application batching choice, not the gateway's "
            "maximum ID allowance or a diagnostic threshold."
        )
    if name == "ontology.neighbors":
        details["why_these_parameters"] = (
            "Read layout metadata bound to the supplied pack version and snapshot; "
            "there is no caller-selected sensor or time-range filter. "
            f"The associated measurement assessment is {window}, "
            "but topology is not a pressure-history range query."
        )
    if name == "quality.sensor_patterns":
        offset = arguments.get("offset", 0)
        findings = ranked_findings(snapshot)
        page = findings[offset : offset + HEALTH_PAGE_SIZE]
        details["why_these_parameters"] += (
            f" No offset was requested: start at {offset}, with the gateway's "
            f"{HEALTH_PAGE_SIZE}-finding page limit, out of {len(findings)} findings. "
            "Use the same ranked_findings(snapshot) ordering as the executed read: "
            "concerns before quiet histories, with sensor ID/channel tie-breaks; "
            "large layouts additionally prioritize exclusions/missingness and event "
            "support where present. Unreturned histories are not cleared."
        )
        details["page"] = {
            "offset": offset,
            "limit": HEALTH_PAGE_SIZE,
            "total": len(findings),
            "selected_count": len(page),
            "not_read_by_this_call": len(findings) - len(page),
            "ranking_source": "runtime.gateway.ranked_findings",
            "ranking_priorities": [
                "On layouts larger than "
                f"{32 * BUDGET_MULTIPLIER}: hard exclusions or missing >10% first.",
                "On those larger layouts: event-support membership next, if any.",
                "Any hard exclusions, spikes, drift, peer disagreement or missing >10%.",
                "Sensor ID, then channel, ascending to break ties.",
            ],
            "selected_findings": [
                {
                    "sensor_id": item.sensor_id,
                    "channel": item.channel,
                    "hard_excluded": item.hard_excluded,
                    "missing": item.missing,
                    "expected": item.expected,
                    "spike_count": item.spike_count,
                    "drift_suspected": item.drift_suspected,
                    "peer_disagreement": item.peer_disagreement,
                    "in_event_support": item.sensor_id in snapshot.event.supporting_sensor_ids,
                }
                for item in page
            ],
        }
    return details


def intake_call(
    task: AgentTask,
    snapshot: WindowSnapshot,
    name: str,
    arguments: dict[str, Any],
    context: dict[str, Any],
    *,
    selection_fn: Callable[
        [AgentTask, WindowSnapshot, str, dict[str, Any], dict[str, Any]], dict[str, Any]
    ] = intake_selection,
) -> dict[str, Any]:
    identity = json.dumps(
        [task.id, snapshot.id, name, arguments, "required-intake-v1"], sort_keys=True
    )
    return {
        "id": str(uuid5(NAMESPACE_URL, identity)),
        "name": name,
        "args": arguments,
        "origin": "application_required_intake",
        "intake_context": selection_fn(task, snapshot, name, arguments, context),
    }


def dispatch_intake(
    gateway: ToolGateway,
    call: dict[str, Any],
    failure_message: str,
) -> dict[str, Any]:
    output = gateway.dispatch(call)
    if output["error"]:
        raise ValidationError(output["error"], failure_message)
    return {
        "call_id": call["id"],
        "name": call["name"],
        "output": output,
        "origin": call["origin"],
    }


def run_required_intake(
    task: AgentTask,
    snapshot: WindowSnapshot,
    context: dict[str, Any],
    gateway: ToolGateway,
    *,
    intake_call_fn: Callable[
        [AgentTask, WindowSnapshot, str, dict[str, Any], dict[str, Any]], dict[str, Any]
    ] = intake_call,
    dispatch_fn: Callable[[ToolGateway, dict[str, Any], str], dict[str, Any]] = dispatch_intake,
) -> tuple[list[dict[str, Any]], AgentTask]:
    """Perform mandatory reads through the gateway, distinct from model-selected actions."""
    # The role's baseline procedure is performed before its first answer turn.
    # Use the same authorization/receipts/budget path as model requests; do not
    # inject unrecorded "helpful" results directly into the prompt.
    # Conditional reads extend the minimum procedure with actual source IDs,
    # records and comparisons, not with preselected causes or leak locations.
    names = set(context["required_tools"])
    pressure_ids: set[str] = set()
    if task.role == "event_diagnosis":
        pressure_ids = {
            sensor["pressure_summary_evidence_id"]
            for sensor in context.get("history_sensors", [])
            if sensor.get("pressure_summary_evidence_id")
        }
        if context.get("network_pressure_table"):
            pressure_ids.update(
                item.id for item in snapshot.evidence.values() if item.kind == "channel_summary"
            )
        if task.decision_policy == "llm-diagnosis-v1":
            pressure_ids.update(
                ref
                for candidate in context["compatible_tasks"]
                if candidate["role"] == "sensor_quality"
                for ref in candidate["evidence_ids"]
            )
    if pressure_ids:
        names.add("evidence.get")
    if context.get("initial_record_search"):
        names.add("history.search")
    if context.get("initial_pressure_comparisons"):
        names.add("history.compare")
    if task.role == "event_diagnosis" or context.get("baseline"):
        if snapshot.event.eligible_location:
            names.add("location.fit")
    outputs = []
    for name in sorted(names, key=lambda item: (item == "history.compare", item)):
        targets = context["compatible_tasks"] if name == "task.result" else [None]
        if name == "history.compare":
            targets = context["initial_pressure_comparisons"]
        if name == "evidence.get":
            ids = sorted(
                pressure_ids
                if task.role == "event_diagnosis"
                else {ref for t in context["compatible_tasks"] for ref in t["evidence_ids"]}
            )
            if task.role == "operator_response":
                ids.extend(
                    item.id
                    for item in snapshot.evidence.values()
                    if item.kind == "location_fit" and item.id not in ids
                )
            by_kind: dict[str, list[str]] = {}
            for identifier in ids:
                kind = (
                    snapshot.evidence[identifier].kind
                    if task.role == "operator_response" and len(ids) > 24
                    else "batch"
                )
                by_kind.setdefault(kind, []).append(identifier)
            targets = [
                {"ids": group[start : start + 24]}
                for group in by_kind.values()
                for start in range(0, len(group), 24)
            ]
        if task.role == "event_diagnosis" and name == "task.result":
            targets = [t for t in targets if t is not None and t["role"] == "sensor_quality"]
        if (
            name == "task.result"
            and task.role == "operator_response"
            and task.decision_policy == "llm-diagnosis-v1"
        ):
            # Each task.result page carries at most one original comparison.
            # Reading page zero alone would preserve the summary but silently
            # drop the rest of the diagnosis evidence during synthesis.
            targets = [
                {**candidate, "comparison_offset": offset}
                for candidate in context["compatible_tasks"]
                for offset in range(
                    max(
                        1,
                        len(
                            (candidate.get("investigation") or {}).get(
                                "comparison_call_ids",
                                [],
                            )
                        ),
                    )
                )
            ]
        for target_index, target in enumerate(targets):
            arguments = dict(context["scope"])
            if target is not None and name == "task.result":
                arguments["task_id"] = target["id"]
                if "comparison_offset" in target:
                    arguments["comparison_offset"] = target["comparison_offset"]
            if name == "evidence.get":
                if target is None:
                    raise ValidationError("required_intake", "Evidence batch is missing.")
                arguments["ids"] = target["ids"]
            if name == "history.search":
                arguments.update(context["initial_record_search"])
            if name == "history.compare":
                if target is None:
                    raise ValidationError("required_intake", "Pressure comparison is missing.")
                arguments.update(target)
                arguments.update(
                    knowledge_ids=context["comparison_knowledge_ids"],
                    check_question=(
                        "Do paired time profiles support a joint pressure change "
                        "or an individual reading problem?"
                    ),
                    intent="test_instrumentation",
                )
            # Stable application call IDs let checkpoint recovery replay receipts safely.
            call = intake_call_fn(task, snapshot, name, arguments, context)
            call["intake_context"]["request_group"] = {
                "number": target_index + 1,
                "total": len(targets),
            }
            outputs.append(
                dispatch_fn(
                    gateway,
                    call,
                    "Mandatory scoped intake read failed.",
                )
            )
    if task.role == "event_diagnosis" and task.decision_policy == "llm-diagnosis-v1":
        # Search results are pointers/snippets, not proof of record contents.
        # Open the returned bodies, including contradictory/superseded hits;
        # history admissibility still controls which can support case claims.
        document_ids = sorted(
            {
                document["id"]
                for item in outputs
                if item["name"] == "history.search"
                for document in item["output"]["result"].get("documents", [])
            }
        )
        for start in range(0, len(document_ids), HISTORY_DOCUMENT_LIMIT):
            search = context["initial_record_search"]
            arguments = {
                **context["scope"],
                "document_ids": document_ids[start : start + HISTORY_DOCUMENT_LIMIT],
                "knowledge_ids": search["knowledge_ids"],
                "intent": search["intent"],
                "check_question": (
                    "Read actual records and contradictions relevant to the paired "
                    "measurements, not just titles; records alone do not establish cause."
                ),
            }
            call = intake_call_fn(task, snapshot, "history.read", arguments, context)
            call["intake_context"]["why_these_parameters"] += (
                f" Open sorted search-hit IDs [{start}, "
                f"{start + len(arguments['document_ids'])}) of {len(document_ids)}, "
                f"using the {HISTORY_DOCUMENT_LIMIT}-document read limit. "
                "Include returned contradictions, not only admissible-looking titles."
            )
            call["intake_context"]["source_reads"] = [
                {
                    "call_id": item["call_id"],
                    "tool": item["name"],
                    "selected_document_ids": sorted(
                        set(arguments["document_ids"]).intersection(
                            document["id"]
                            for document in item["output"]["result"].get("documents", [])
                        )
                    ),
                }
                for item in outputs
                if item["name"] == "history.search"
            ]
            outputs.append(
                dispatch_fn(
                    gateway,
                    call,
                    "Original record intake read failed.",
                )
            )
    if (
        task.role == "sensor_quality" or task.strategy == "investigator-v1"
    ) and task.decision_policy == "llm-diagnosis-v1":
        # A bounded health page is not exhaustive instrument attribution.
        # Read originals behind the claims actually reviewed and carry its
        # partial-review limitation; diagnosis may still inspect the full network.
        reviewed_claims = {
            ref
            for item in outputs
            if item["name"]
            in {
                "quality.coverage",
                "quality.conflicts",
                "quality.sensor_patterns",
            }
            for ref, body in item["output"]["result"].get("claims", {}).items()
            if ref in snapshot.claims and body == snapshot.claims[ref].model_dump(mode="json")
        }
        ids = sorted(
            {ref for claim_id in reviewed_claims for ref in snapshot.claims[claim_id].evidence_ids}
        )
        for start in range(0, len(ids), 24):
            arguments = {**context["scope"], "ids": ids[start : start + 24]}
            call = intake_call_fn(task, snapshot, "evidence.get", arguments, context)
            selection = call["intake_context"]
            batch = start // 24 + 1
            batches = (len(ids) + 23) // 24
            selected_ids = set(arguments["ids"])
            selected_claims = sorted(
                ref
                for ref in reviewed_claims
                if selected_ids.intersection(snapshot.claims[ref].evidence_ids)
            )
            selection["why_this_call"] += (
                f" This is batch {batch} of {batches}: {len(selected_ids)} of "
                f"{len(ids)} distinct referenced sources, using the application's "
                "24-ID intake batch size (not the gateway maximum). "
                "It is not a second discretionary search or a new measurement."
            )
            selection["why_these_parameters"] += (
                f" Sort only the referenced IDs and take indices "
                f"[{start}, {start + len(selected_ids)}) of {len(ids)}. "
                f"Do not fetch all {len(snapshot.evidence)} snapshot evidence items."
            )
            selection["batch"] = {
                "number": batch,
                "total": batches,
                "intake_batch_size": 24,
                "index_start": start,
                "index_end_exclusive": start + len(selected_ids),
                "total_referenced_ids": len(ids),
                "selected_ids": arguments["ids"],
            }
            selection["source_claims"] = [
                {
                    "claim_id": ref,
                    "evidence_ids": sorted(
                        selected_ids.intersection(snapshot.claims[ref].evidence_ids)
                    ),
                    "source_reads": [
                        {"call_id": item["call_id"], "tool": item["name"]}
                        for item in outputs
                        if item["name"]
                        in {
                            "quality.coverage",
                            "quality.conflicts",
                            "quality.sensor_patterns",
                        }
                        and (item["output"]["result"].get("claims") or {}).get(ref)
                        == snapshot.claims[ref].model_dump(mode="json")
                    ],
                }
                for ref in selected_claims
            ]
            outputs.append(
                dispatch_fn(
                    gateway,
                    call,
                    "Reviewed quality source read failed.",
                )
            )
    return outputs, gateway.task
