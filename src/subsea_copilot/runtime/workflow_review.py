"""Specialist dependency resolution, fixed-stage orchestration, and grounding review."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid5

from subsea_copilot.budgets import FRESH_REFLECTION_LIMIT, REFLECTION_LIMIT
from subsea_copilot.contracts import (
    AgentResult,
    AgentRole,
    AgentTask,
    GroundingAssessment,
    GroundingRound,
    InterpretationReview,
    WindowSnapshot,
    content_hash,
)
from subsea_copilot.grounding import candidate_hash, review_material_hash, source_texts
from subsea_copilot.public_activity import ROLE_NAMES
from subsea_copilot.runtime.gateway import ToolGateway
from subsea_copilot.runtime.registry import REGISTRY
from subsea_copilot.validation import (
    ValidationError,
    compatible,
    question_requires_location,
    validate_result,
)

if TYPE_CHECKING:
    from subsea_copilot.runtime.workflow import AgentService
    from subsea_copilot.store import Store
    from subsea_copilot.telemetry import Telemetry


def resolve_specialists(
    store: Store,
    telemetry: Telemetry,
    task: AgentTask,
    snapshot: WindowSnapshot,
    *,
    reuse: bool = False,
) -> list[AgentTask]:
    """Resolve checked dependencies, or the newest complete compatible pair for reuse."""
    fresh = task.automatic and store.get_replay(task.generation_id).pause_on_anomaly
    candidates = [
        t
        for t in store.list_tasks(task.generation_id)
        if t.role != "operator_response"
        and compatible(task, t, snapshot)
        and (
            task.prompt_catalog_sha256 is None
            or t.prompt_catalog_sha256 == task.prompt_catalog_sha256
        )
        and (not fresh or t.root_id == task.root_id)
    ]
    checked_candidates = []
    # Cached acceptance is only a candidate: validate its current contract and dependencies.
    for candidate in candidates:
        gateway = ToolGateway(store, candidate, snapshot, telemetry)
        dependencies = gateway.dependencies()
        try:
            for dependency in dependencies:
                assert dependency.result is not None
                validate_result(
                    dependency.result,
                    dependency,
                    snapshot,
                    store.tool_receipts(dependency.id),
                    ToolGateway(store, dependency, snapshot, telemetry).dependencies(),
                )
            assert candidate.result is not None
            validate_result(
                candidate.result,
                candidate,
                snapshot,
                store.tool_receipts(candidate.id),
                dependencies,
            )
        except ValidationError:
            continue
        checked_candidates.append(candidate)
    candidates = checked_candidates
    if (
        reuse
        and question_requires_location(task.question)
        and snapshot.event.eligible_location
        and snapshot.location
        and snapshot.location.status in {"located", "ambiguous"}
    ):
        candidates = [
            t
            for t in candidates
            if t.role != "event_diagnosis"
            or t.result is not None
            and (
                t.result.outcome == "insufficient_evidence"
                or any(snapshot.claims[r].kind == "location" for r in t.result.claim_refs)
            )
        ]
    if not reuse and "reuse" in task.plan:
        bound_ids = store.reuse_task_ids(task.id)
        candidates = [t for t in candidates if t.id in bound_ids]
    elif not reuse:
        candidates = [
            t
            for t in candidates
            if t.parent_id == (task.id if task.role == "operator_response" else task.parent_id)
        ]
    else:
        diagnoses = sorted(
            (t for t in candidates if t.role == "event_diagnosis"),
            key=lambda t: (t.created_at, t.id),
            reverse=True,
        )
        for selected in diagnoses:
            quality = [
                t
                for t in candidates
                if t.role == "sensor_quality" and t.parent_id == selected.parent_id
            ]
            if quality:
                return quality[:1] + [selected]
        return []
    return candidates


def review_interpretation(
    service: AgentService,
    task: AgentTask,
    snapshot: WindowSnapshot,
    result: AgentResult,
) -> tuple[AgentResult, AgentTask]:
    """Review all prose units, allow bounded revisions, and withhold persistent rejection."""
    # The reviewer is a separate, tool-free model phase of this coordinator task,
    # not a fourth child or a human approval. Its model may match the author's;
    # independence here is role/instruction separation, not a separate provider.
    rounds = []
    previous_result = None
    previous_assessment = None
    compact = task.decision_policy == "llm-diagnosis-v1"
    limit = FRESH_REFLECTION_LIMIT if compact else REFLECTION_LIMIT
    # Three author revisions permit four reviews; acceptance stops the loop immediately.
    for index in range(limit + 1):
        if result.interpretation is not None:
            service._event(
                task,
                "agent.draft",
                {
                    "agent": ROLE_NAMES[task.role],
                    "role": task.role,
                    "status": "draft_pending_review",
                    "round": index + 1,
                    "text": result.interpretation.answer.text,
                    "references": result.interpretation.answer.references,
                },
            )
        service._event(
            task,
            "agent.review_requested",
            {
                "agent": "Grounding Reviewer",
                "role": "grounding_reviewer",
                "round": index + 1,
                "candidate_hash": candidate_hash(result),
                "purpose": "Check each explanation against its cited evidence "
                "before releasing the report",
            },
        )
        reviewed, task = service._run_phase(
            task,
            snapshot,
            f"critic-{index}",
            candidate=result,
            criticism=previous_assessment,
            previous_candidate=previous_result,
        )
        assessment = GroundingAssessment.model_validate(reviewed)
        sources = source_texts(
            result, snapshot, service.store.tool_receipts(task.id), task.knowledge_packet
        )
        rounds.append(
            GroundingRound(
                candidate_hash=candidate_hash(result),
                assessment=assessment,
                material_hash=review_material_hash(task, result, sources) if compact else None,
            )
        )
        service._event(
            task,
            "answer.critique",
            {
                "round": index + 1,
                "decision": assessment.decision,
                "issues": sum(check.verdict != "supported" for check in assessment.checks),
                "checks": [check.model_dump(mode="json") for check in assessment.checks],
            },
        )
        if assessment.decision == "accept":
            task.interpretation_review = InterpretationReview(
                rounds=rounds,
                source_hash=content_hash({key: value for key, value in sources.items()}),
                protocol="semantic-grounding-v2" if compact else "grounding-v1",
            )
            return result, task
        if index < limit:
            previous_result, previous_assessment = result, assessment
            revised, task = service._run_phase(
                task,
                snapshot,
                "reflection" if index == 0 else f"reflection-{index}",
                candidate=result,
                criticism=assessment,
            )
            result = AgentResult.model_validate(revised)
    raise ValidationError(
        "grounding_rejected",
        "Independent review still found unsupported language after revision; report withheld.",
        details={
            "phase": f"critic-{limit}",
            "review_round": limit + 1,
            "rejected_checks": [
                check.model_dump(mode="json")
                for check in assessment.checks
                if check.verdict != "supported"
            ],
        },
    )


def orchestrate_specialists(
    service: AgentService,
    task: AgentTask,
    snapshot: WindowSnapshot,
) -> AgentTask | None:
    """Run fixed serial stages or reuse a checked pair; None is an atomic parent wait."""
    if task.strategy == "investigator-v1":
        if task.parent_id or task.role != "operator_response" or task.automatic:
            raise ValidationError("strategy_scope", "Investigator requires a manual root.")
        if task.plan and task.plan != ["answer"]:
            raise ValidationError("strategy_scope", "Investigator cannot delegate or reuse.")
        if not task.plan:
            task.plan = ["answer"]
            task = service._save(task)
        return task
    if not task.plan:
        reusable = service._specialists(task, snapshot, reuse=True)
        task.plan = ["reuse", "answer"] if reusable else ["quality", "diagnosis", "answer"]
        task = service._save(task)
        service._harness_event(
            task,
            "workflow.routed",
            {
                "steps": task.plan,
                "authority": "application_policy",
                "reason": "Reuse a checked specialist pair for this exact scope."
                if reusable
                else "Check measurement quality, compare causes, then write the report.",
            },
        )
    if "reuse" in task.plan:
        if task.plan != ["reuse", "answer"]:
            raise ValidationError("plan", "Invalid saved reuse stages.")
        if not service.store.reuse_task_ids(task.id):
            selected = service._specialists(task, snapshot, reuse=True)
            if not selected:
                raise ValidationError("reuse", "No complete compatible specialist pair.")
            assert task.lease_token is not None
            service.store.authorize_reuse(task.id, [item.id for item in selected], task.lease_token)
        return task
    if task.plan not in (
        ["quality", "diagnosis", "answer"],
        ["quality", "answer"],
    ) or (task.history_version and "diagnosis" not in task.plan):
        raise ValidationError("plan", "Invalid saved specialist stages.")
    for index, step in enumerate(task.plan):
        if step == "answer":
            return task
        role: AgentRole = "sensor_quality" if step == "quality" else "event_diagnosis"
        identifier = str(uuid5(NAMESPACE_URL, f"{task.id}:plan:1:step:{index}"))
        # Child identity survives a crash after commit, preventing duplicate specialist work.
        existing = service._optional_task(identifier)
        if existing is not None:
            if (
                existing.parent_id != task.id
                or existing.role != role
                or existing.snapshot_id != snapshot.id
            ):
                raise ValidationError("child_conflict", "Durable child identity changed scope.")
            if existing.state in {"FAILED", "CANCELLED"}:
                raise ValidationError(
                    "child_failed",
                    f"{ROLE_NAMES[existing.role]} ({existing.id}) failed with "
                    f"{existing.error_code or existing.state}; synthesis blocked.",
                    details={
                        "failed_role": existing.role,
                        "failed_task_id": existing.id,
                        "cause_code": existing.error_code or existing.state,
                    },
                )
            if existing.state in {"SUCCEEDED", "ABSTAINED"}:
                assert existing.result is not None
                gateway = ToolGateway(service.store, existing, snapshot, service.telemetry)
                validate_result(
                    existing.result,
                    existing,
                    snapshot,
                    service.store.tool_receipts(existing.id),
                    gateway.dependencies(),
                )
                continue
        child = AgentTask(
            id=identifier,
            root_id=task.root_id,
            parent_id=task.id,
            tenant_id=task.tenant_id,
            site_id=task.site_id,
            generation_id=task.generation_id,
            snapshot_id=task.snapshot_id,
            episode_id=task.episode_id,
            role=role,
            purpose=REGISTRY[role].purpose,
            question=task.question,
            mode=task.mode,
            deadline=task.deadline,
            automatic=task.automatic,
            history_version=task.history_version,
            prompt_catalog_sha256=task.prompt_catalog_sha256,
            knowledge_packet=task.knowledge_packet,
            decision_policy=task.decision_policy,
            strategy=task.strategy,
            report_schema=task.report_schema,
        )
        handoff_goal = (
            "Assess measurement quality first so missing or unreliable readings "
            "are not treated as physical pressure evidence."
            if role == "sensor_quality"
            else "Diagnose physical and operating alternatives using the completed "
            "quality assessment, while preserving its uncertainty and exclusions."
        )
        with service.telemetry.span(
            "handoff",
            {
                "task_id": task.id,
                "child_id": child.id,
                "role": role,
                "selection.provenance": "validated_plan_application_policy",
                "handoff.goal": handoff_goal,
                "handoff.next_step": (
                    "Queue the specialist and wait for its compatible validated result "
                    "before resuming the parent."
                ),
                "langfuse.observation.input": json.dumps(
                    {
                        "why_this_handoff": handoff_goal,
                        "why_this_scope": (
                            "Carry the parent's exact question, immutable snapshot "
                            "and deadline; a handoff cannot choose a different site, "
                            "time window or data version."
                        ),
                        "plan": task.plan,
                        "step_index": index,
                        "step": step,
                        "child_task_id": child.id,
                        "role": role,
                        "question": task.question,
                        "snapshot_id": snapshot.id,
                        "purpose": REGISTRY[role].purpose,
                        "policy": (
                            "Serial prerequisites: quality before diagnosis, then synthesis. "
                            "The gateway revalidates accepted prerequisites before their use."
                        ),
                        "provenance": (
                            "Fixed serial stages selected by application policy, "
                            "not by a model planner."
                        ),
                    }
                ),
            },
        ) as handoff:
            service.store.create_child(child, index, plan_revision=1, lease_token=task.lease_token)
            handoff.set_attribute("outcome", "WAITING_ON_CHILD")
            handoff.set_attribute(
                "langfuse.observation.output",
                json.dumps(
                    {
                        "child_task_id": child.id,
                        "child_state": "QUEUED",
                        "parent_state": service.store.get_task(task.id).state,
                        "resume_condition": (
                            "Child reaches a compatible, validated terminal result."
                        ),
                    }
                ),
            )
        parent = service.store.get_task(task.id)
        if parent.state not in {
            "WAITING_ON_CHILD",
            "QUEUED",
            "SUCCEEDED",
            "ABSTAINED",
            "FAILED",
            "CANCELLED",
        }:
            raise ValidationError(
                "child_wait_atomicity",
                "Child creation must atomically persist the parent wait.",
            )
        return None
    raise ValidationError("plan", "Plan has no answer step.")
