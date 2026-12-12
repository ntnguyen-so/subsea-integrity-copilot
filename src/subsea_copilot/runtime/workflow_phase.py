"""Checkpointed single-phase conversation execution, validation, and model turns."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from pydantic import BaseModel

from subsea_copilot.budgets import MODEL_TIMEOUT_SECONDS, SCHEMA_REPAIR_LIMIT
from subsea_copilot.contracts import (
    AgentResult,
    AgentTask,
    GroundingAssessment,
    GroundingCheck,
    WindowSnapshot,
    content_hash,
    utc_now,
)
from subsea_copilot.grounding import (
    GroundingCheckBatch,
    InterpretationRevision,
    apply_revision,
    candidate_hash,
    critic_context,
    reusable_checks,
    source_texts,
    validate_assessment,
    validate_revision,
)
from subsea_copilot.investigation import history_reference_ids
from subsea_copilot.prompts import PromptTemplate, load_prompt
from subsea_copilot.public_activity import ROLE_NAMES, tool_selection
from subsea_copilot.runtime.agent import (
    model_tool_result,
    repair_model_messages,
    tool_messages,
    validate_reply,
)
from subsea_copilot.runtime.checkpointer import ConversationCheckpoint
from subsea_copilot.runtime.context import model_context
from subsea_copilot.runtime.diagnostics import transport_diagnostic, validation_diagnostic
from subsea_copilot.runtime.gateway import ToolGateway
from subsea_copilot.runtime.provenance import BOUND_ENVELOPE, RUNTIME_ENVELOPE, harness_provenance
from subsea_copilot.runtime.registry import role_policy
from subsea_copilot.validation import ValidationError, parse_json, read_evidence_reference

if TYPE_CHECKING:
    from subsea_copilot.runtime.workflow import AgentService

LOGGER = logging.getLogger(__name__)


def _prepare_phase_inputs(
    service: AgentService,
    task: AgentTask,
    snapshot: WindowSnapshot,
    phase: str,
    candidate: AgentResult | None,
    criticism: GroundingAssessment | None,
    previous_candidate: AgentResult | None,
    sources: dict[str, str],
    carried: list[GroundingCheck],
) -> tuple[PromptTemplate, dict[str, Any]]:
    critic = phase.startswith("critic-")
    reflection = phase.startswith("reflection")
    prompt_asset = load_prompt(
        ("llm-critic" if task.decision_policy == "llm-diagnosis-v1" else "critic")
        if critic
        else "reflection"
        if reflection
        else service._prompt_name(task).removesuffix(".md")
    )
    context: dict[str, Any] = (
        service._context(task, snapshot, "answer" if reflection else phase)
        if not critic and not reflection
        else critic_context(task, candidate, sources, phase)
        if candidate
        else {}
    )
    feedback = (
        [
            {
                "paragraph_id": check.paragraph_id,
                "reason": check.reason,
                "corrections": [
                    correction.model_dump(mode="json") for correction in check.corrections
                ],
            }
            for check in criticism.checks
            if check.verdict != "supported"
        ]
        if criticism is not None
        else []
    )
    if critic and previous_candidate is not None:
        context["previous_review_feedback"] = feedback
    if reflection:
        assert candidate is not None and candidate.interpretation is not None
        assert criticism is not None
        target_ids = {
            check.paragraph_id for check in criticism.checks if check.verdict != "supported"
        }
        context["revision_targets"] = {
            identifier: paragraph
            for identifier, paragraph in context.pop("candidate_paragraphs").items()
            if identifier in target_ids
        }
        context.update(
            {
                "phase": "reflection",
                "role": task.role,
                "result_schema": InterpretationRevision.model_json_schema(),
                "critic_feedback": feedback,
                "reflection_instruction": (load_prompt("reflection").content.removesuffix("\n")),
                "pressure_summary_contract": (
                    load_prompt("pressure-summary").content.removesuffix("\n")
                ),
            }
        )
    if carried:
        retained_ids = {check.paragraph_id for check in carried}
        context["candidate_paragraphs"] = {
            identifier: paragraph
            for identifier, paragraph in context["candidate_paragraphs"].items()
            if identifier not in retained_ids
        }
        context["unchanged_previously_grounded_units"] = sorted(retained_ids)
        if not any(
            identifier.startswith("question:") for identifier in context["candidate_paragraphs"]
        ):
            needed_sources = {
                reference
                for paragraph in context["candidate_paragraphs"].values()
                for reference in paragraph["references"]
            }
            context["source_texts"] = {
                reference: text
                for reference, text in sources.items()
                if reference in needed_sources
            }
        service._harness_event(
            task,
            "grounding.checks_reused",
            {
                "phase": phase,
                "paragraph_ids": sorted(retained_ids),
                "basis": "identical unit and original source bytes; exact anchors revalidated",
            },
        )
    return prompt_asset, context


def _build_validators(
    service: AgentService,
    task: AgentTask,
    snapshot: WindowSnapshot,
    phase: str,
    gateway: ToolGateway,
    context: dict[str, Any],
    candidate: AgentResult | None,
    criticism: GroundingAssessment | None,
    sources: dict[str, str],
    carried: list[GroundingCheck],
    output: dict[str, Any],
) -> tuple[
    Callable[[str], BaseModel], Callable[[Exception, int, bool, str | None], dict[str, Any]]
]:
    critic = phase.startswith("critic-")
    reflection = phase.startswith("reflection")

    def rejection(error: Exception, repairs: int, retry: bool, value: str | None) -> dict[str, Any]:
        current = service.store.get_task(task.id)
        diagnostic = {
            **validation_diagnostic(error),
            "phase": phase,
            "role": task.role,
            "attempt_id": service._attempt_id,
            "candidate_sha256": content_hash(value),
            "repair_requested": (
                retry
                and current.model_calls < service._model_limit(current)
                and current.deadline > utc_now()
            ),
            "repair_attempt": repairs + 1,
        }
        diagnostic["rejection_id"] = "rejection-" + content_hash(diagnostic)
        service._harness_event(current, "validation.rejected", diagnostic)
        if diagnostic["repair_requested"]:
            service._harness_event(
                current,
                "validation.repair_requested",
                {
                    "phase": phase,
                    "rejection_id": diagnostic["rejection_id"],
                    "repair_attempt": repairs + 1,
                    "candidate_sha256": diagnostic["candidate_sha256"],
                },
            )
        return diagnostic

    def validate(value: str) -> BaseModel:
        # Two independent questions: does this response satisfy the phase contract,
        # and does the reviewer accept the author's prose? A well-formed critic
        # requesting revision passes here while publication stays blocked in review.
        current = service.store.get_task(task.id)
        with service.telemetry.span(
            "guardrail", {"task_id": task.id, "role": task.role, "phase": phase}
        ) as guardrail:
            contract = service._validation_contract(task, phase)
            guardrail.set_attribute("guardrail.goal", contract["contract"])
            guardrail.set_attribute("guardrail.procedure", contract["why_this_check"])
            guardrail.set_attribute("guardrail.validator.name", contract["validator"])
            guardrail.set_attribute("guardrail.authority.source", contract["execution_authority"])
            guardrail.set_attribute("langfuse.observation.input", value)
            try:
                accepted: BaseModel
                if critic:
                    assert candidate is not None
                    batch = GroundingCheckBatch.model_validate(parse_json(value))
                    expected = set(context["candidate_paragraphs"])
                    received = [check.paragraph_id for check in batch.checks]
                    if len(set(received)) != len(received) or set(received) != expected:
                        raise ValidationError(
                            "grounding_coverage",
                            "Review every requested unit exactly once.",
                        )
                    assessment = GroundingAssessment(
                        decision=batch.decision,
                        checks=[*carried, *batch.checks],
                    )
                    accepted = validate_assessment(
                        assessment,
                        candidate,
                        sources,
                        require_quotes=task.decision_policy != "llm-diagnosis-v1",
                        require_corrections=(
                            task.decision_policy == "llm-diagnosis-v1" and task.mode == "live"
                        ),
                    )
                else:
                    if reflection:
                        assert candidate is not None
                        assert criticism is not None
                        value = apply_revision(value, candidate, criticism).model_dump_json()
                    result = service._accept(value, current, snapshot, gateway)
                    if candidate is not None:
                        validate_revision(candidate, result)
                    accepted = result
            except (ValueError, TypeError) as exc:
                diagnostic = validation_diagnostic(exc)
                code = diagnostic["code"]
                guardrail.set_attribute("error.code", code)
                guardrail.set_attribute("validation.status", "failed")
                guardrail.update_name(f"{ROLE_NAMES[task.role]} / {phase} check: failed ({code})")
                repairs = output.get("repairs", 0)
                repair_available = (
                    repairs < SCHEMA_REPAIR_LIMIT
                    and current.model_calls < service._model_limit(current)
                    and current.deadline > utc_now()
                )
                guardrail.set_attribute("validation.repair_requested", repair_available)
                guardrail.set_attribute(
                    "guardrail.result.summary",
                    f"Candidate rejected: {code}. No result is accepted by this check.",
                )
                guardrail.set_attribute(
                    "guardrail.next_step",
                    "Return validator feedback for a bounded model repair."
                    if repair_available
                    else "Fail this phase; no repair budget remains.",
                )
                guardrail.set_attribute(
                    "langfuse.observation.output",
                    json.dumps(
                        {
                            "status": "failed",
                            **service._validation_contract(task, phase),
                            **diagnostic,
                            "repair_requested": repair_available,
                            "repair_attempt": (repairs + 1 if repair_available else None),
                            "repair_instruction": (
                                "Regenerate a complete valid result using the supplied "
                                "evidence and this feedback. The invalid draft is excluded "
                                "from the retry prompt."
                                if repair_available
                                else None
                            ),
                        }
                    ),
                )
                raise
            guardrail.set_attribute("validation.status", "passed")
            guardrail.set_attribute(
                "guardrail.result.summary",
                "Candidate passed this phase's structural/domain validation. "
                + contract["does_not_prove"],
            )
            guardrail.set_attribute("guardrail.next_step", contract["on_pass"])
            guardrail.update_name(f"{ROLE_NAMES[task.role]} / {phase} check: passed")
            if isinstance(accepted, GroundingAssessment):
                issues = sum(check.verdict != "supported" for check in accepted.checks)
                guardrail.set_attribute("review.decision", accepted.decision)
                guardrail.set_attribute("review.issue_count", issues)
                guardrail.set_attribute(
                    "guardrail.next_step",
                    f"Reviewer decision: {accepted.decision}. {contract['on_pass']}",
                )
                guardrail.update_name(
                    f"{ROLE_NAMES[task.role]} / semantic review: "
                    f"{accepted.decision} ({issues} issues)"
                )
            resolved = [
                identifier
                for message in output.get("messages", [])
                if isinstance(message, HumanMessage)
                and isinstance(message.content, str)
                and message.additional_kwargs.get("validation_repair")
                if isinstance(identifier := json.loads(message.content).get("rejection_id"), str)
            ]
            guardrail.set_attribute(
                "langfuse.observation.output",
                json.dumps(
                    {
                        "status": "passed",
                        **service._validation_contract(task, phase),
                        "meaning": (
                            "The response passed this phase's structural/domain validator."
                        ),
                        "phase": phase,
                        "resolved_rejection_ids": resolved,
                        "validated_output": accepted.model_dump(mode="json"),
                        **(
                            {
                                "semantic_decision": accepted.decision,
                                "publication_allowed": accepted.decision == "accept",
                                "candidate_hash": candidate_hash(candidate),
                                "source_references": sorted(sources),
                                "note": (
                                    "Valid review output does not mean the draft was accepted."
                                ),
                            }
                            if isinstance(accepted, GroundingAssessment) and candidate is not None
                            else {}
                        ),
                    }
                ),
            )
            service._harness_event(
                current,
                "validation.passed",
                {
                    "phase": phase,
                    "role": task.role,
                    "candidate_sha256": content_hash(value),
                    "resolved_rejection_ids": resolved,
                },
            )
            return accepted

    return validate, rejection


def _record_model_response_span(
    span: Any,
    service: AgentService,
    task: AgentTask,
    phase: str,
    call_id: str,
    response: AIMessage,
    gateway: ToolGateway,
    receipts: list[dict[str, Any]],
    missing_reads: list[str],
    call_policy: dict[str, Any],
    invocation_messages: list[AnyMessage],
    metadata: dict[str, Any],
    remaining_turns: int,
    critic: bool,
    reflection: bool,
) -> None:
    requested_tools = list(
        dict.fromkeys(
            call["name"]
            if call["name"] in role_policy(task.role, task.decision_policy, task.strategy).tools
            else "unauthorized tool"
            for call in response.tool_calls
        )
    )
    repair_feedback = [
        json.loads(message.content)["repair"]
        for message in invocation_messages
        if isinstance(message, HumanMessage)
        and message.additional_kwargs.get("validation_repair") is True
        and isinstance(message.content, str)
    ]
    action = (
        "Request tools: " + ", ".join(requested_tools)
        if requested_tools
        else "Repair answer"
        if repair_feedback
        else "Submit " + phase
    )
    span.update_name(f"Turn {task.model_calls}: {ROLE_NAMES[task.role]} / {action}")
    span.set_attribute("model.repair_attempt", len(repair_feedback))
    span.set_attribute("model.tool_count", len(response.tool_calls))
    trace_context: dict[str, Any] = getattr(
        service.telemetry,
        "trace_metadata",
        lambda: {},
    )()
    response.additional_kwargs["subsea.trace"] = {
        "model_call_id": call_id,
        "model_span_id": trace_context.get("span_id"),
        "model_turn_index": task.model_calls,
    }
    decisions: dict[str, Any] = response.additional_kwargs.get("decision_summaries", {})
    decisions = decisions if isinstance(decisions, dict) else {}
    parameters = response.additional_kwargs.get("parameter_summaries", {})
    parameters = parameters if isinstance(parameters, dict) else {}
    references = response.additional_kwargs.get("decision_source_references", {})
    references = references if isinstance(references, dict) else {}
    selections = [
        {
            "call_id": tool_call["id"],
            "tool": tool_call["name"],
            **tool_selection(
                task.role,
                {
                    **tool_call,
                    **response.additional_kwargs["subsea.trace"],
                    "decision_summary": decisions.get(tool_call["id"] or ""),
                    "parameter_summary": parameters.get(tool_call["id"] or ""),
                    "source_references": references.get(tool_call["id"] or "", []),
                },
            ),
        }
        for tool_call in response.tool_calls
    ]
    span.set_attribute(
        "model.selection.provenance",
        "model_public"
        if selections and all(item["decision_provenance"] == "model_public" for item in selections)
        else "observed_model_tool_request"
        if selections
        else "observed_response_and_application_routing",
    )
    span.set_attribute(
        "model.selection.summary",
        "\n".join(
            f"{item['tool']}: "
            + (item["decision_summary"] or "No public selection explanation was recorded.")
            for item in selections
        )
        if selections
        else f"The response requested no tools and submitted a "
        f"{phase} candidate. "
        "Application code routes it to the phase validator; submission "
        "does not mean acceptance. "
        "The model's stopping reason is not recorded.",
    )
    span.set_attribute(
        "model.next_step",
        "Dispatch requested tools through the gateway, then call the model again."
        if selections
        else "Parse the candidate and run the phase validator.",
    )
    for index, selection in enumerate(selections, 1):
        prefix = f"model.tool_decision.{index}"
        for suffix, value in {
            "tool": selection["tool"],
            "call_id": selection["call_id"],
            "provenance": selection["decision_provenance"],
            "summary": selection["decision_summary"]
            or "No public selection explanation was recorded.",
            "parameter.summary": selection["parameter_summary"]
            or "No public parameter explanation was recorded.",
            "parameter.provenance": selection["parameter_provenance"],
        }.items():
            span.set_attribute(f"{prefix}.{suffix}", value)
    for tool_call, selection in zip(response.tool_calls, selections, strict=True):
        span.add_event(
            "model.tool_selected",
            {
                "call_id": tool_call["id"],
                "model_call_id": call_id,
                "tool": (
                    tool_call["name"]
                    if tool_call["name"] in gateway._argument_schemas()
                    else "unauthorized tool"
                ),
                "source": "observed_model_tool_request",
                "model.turn.index": task.model_calls,
                "selection.provenance": selection["decision_provenance"],
                "tool.selection.input": json.dumps(selection),
            },
        )
    if response.usage_metadata:
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            span.set_attribute(f"gen_ai.usage.{key}", response.usage_metadata[key])
    span.set_attribute(
        "langfuse.observation.output",
        json.dumps(
            {
                "turn": task.model_calls,
                "action": action,
                "workflow_transition": {
                    "authority": "observed_response_and_application_routing",
                    "completed_read_receipts": len(receipts),
                    "mandatory_reads_outstanding": missing_reads,
                    "runtime_preferred_action": call_policy["preferred_action"],
                    "runtime_final_only": call_policy["final_only"],
                    "observed_tool_requests": len(response.tool_calls),
                    "next_step": (
                        "dispatch_requested_tools_then_call_model_again"
                        if response.tool_calls
                        else "parse_and_validate_candidate"
                    ),
                    "why": (
                        "The response contains tool requests; execute them "
                        "through the gateway before the next model turn."
                        if response.tool_calls
                        else "The response contains no tool requests, so the "
                        "application runs this phase's validator. "
                        "Submit answer is a candidate, not another tool "
                        "call, accepted handoff or final safety verdict."
                    ),
                    "model_reason_for_stopping": "not_recorded"
                    if not response.tool_calls
                    else "not_applicable",
                },
                "repair_codes": repair_feedback,
                "content": response.content,
                "tool_calls": response.tool_calls,
                "tool_decisions": selections,
            },
            allow_nan=False,
        ),
    )
    metadata.update(response.response_metadata)
    if task.mode == "live" and response.response_metadata.get("mode") == "scripted":
        raise ValidationError("mode_mismatch", "Scripted output is not live.")
    if response.tool_calls and (remaining_turns == 0 or critic or reflection):
        raise ValidationError(
            "final_turn_reserved",
            "This reply must be a structured final, not another tool request.",
        )
    for key, value in metadata.items():
        if value is not None and isinstance(value, (str, bool, int, float)):
            span.set_attribute(key, value)


def _execute_model_turn(
    service: AgentService,
    task: AgentTask,
    phase: str,
    gateway: ToolGateway,
    context: dict[str, Any],
    base_model: BaseChatModel | None,
    prompt_limit: int,
    provenance: dict[str, Any],
    checkpoint: ConversationCheckpoint,
    output: dict[str, Any],
    request_messages: list[AnyMessage],
    rejection: Callable[[Exception, int, bool, str | None], dict[str, Any]],
    critic: bool,
    reflection: bool,
    transport_repairs: int,
    transport_feedback: dict[str, str] | None,
) -> tuple[AgentTask, AIMessage | None, int, dict[str, str] | None]:
    """Reserve budget, compact context, invoke the model, and persist the call receipt."""
    service._check_provider(task.generation_id, task.mode)
    assert task.lease_token is not None
    task = service.store.reserve_model_call(task.id, task.lease_token, service._model_limit(task))
    gateway.task = task
    receipts = service.store.tool_receipts(task.id)
    seen = {r["name"] for r in receipts if not r.get("error")}
    missing_reads = sorted(set(context["required_tools"]) - seen)
    remaining_turns = service._model_limit(task) - task.model_calls
    call_policy = {
        "transport_contract": load_prompt("transport").content.removesuffix("\n"),
        "transport_repair_attempt": transport_repairs,
        "transport_repair_feedback": transport_feedback,
        "read_evidence_reference": read_evidence_reference(task.snapshot_id, receipts)
        if task.role == "operator_response"
        else None,
        "history_reference_ids": history_reference_ids(receipts)
        if task.role == "event_diagnosis"
        else None,
        "model_turns_after_this_reply": remaining_turns,
        "new_tool_calls_available": service._tool_limit(task) - task.tool_calls,
        "mandatory_reads_outstanding": missing_reads,
        "final_schema_source": "BOUND_CONTEXT.result_schema",
        "final_only": remaining_turns == 0
        or task.tool_calls >= service._tool_limit(task)
        or (
            task.role == "event_diagnosis"
            and remaining_turns == 1
            and {"history.read", "history.compare"} <= seen
        )
        or critic
        or reflection,
        "preferred_action": "investigate_history_then_final"
        if task.role == "event_diagnosis"
        and task.history_version
        and remaining_turns
        and task.tool_calls < service._tool_limit(task)
        else "final"
        if not missing_reads
        else "one_batch_of_all_independent_required_reads",
        "review_scope": "Bounded health claims, not exhaustive pagination.",
    }
    if call_policy["final_only"]:
        call_policy["preferred_action"] = "final"
    invocation_messages = [
        *repair_model_messages(request_messages),
        SystemMessage(
            content=RUNTIME_ENVELOPE
            + json.dumps(call_policy, allow_nan=False, separators=(",", ":"))
        ),
    ]
    call_id = str(uuid4())
    started = time.monotonic()
    metadata: dict[str, Any] = {
        "call_id": call_id,
        "model.turn.index": task.model_calls,
        "attempt_id": service._attempt_id,
        "role": task.role,
        "phase": phase,
        "transport_repair_attempt": transport_repairs,
        "mode": task.mode,
        "lease_token_hash": hashlib.sha256((task.lease_token or "").encode()).hexdigest(),
        "prompt_hash": None,
        "agent_trace_id": service._agent_trace.get("trace_id"),
        "agent_span_id": service._agent_trace.get("span_id"),
        "harness": {key: value for key, value in provenance.items() if key != "policy"},
    }
    model_error: Exception | None = None
    try:
        schemas = [] if call_policy["final_only"] else service._schemas(task)
        try:
            view = model_context(invocation_messages, receipts, schemas, limit=prompt_limit)
        except ValidationError as exc:
            rejection(exc, 0, False, None)
            raise
        invocation_messages = view.messages
        metadata["prompt_hash"] = hashlib.sha256(view.prompt.encode()).hexdigest()
        metadata["context"] = view.metadata()
        service._event(task, "model.started", metadata)
        if view.stage or view.consolidated_receipts:
            service._harness_event(
                task,
                "model.context_compacted",
                {
                    "phase": phase,
                    "call_id": call_id,
                    **view.metadata(),
                    "harness_id": provenance["harness_id"],
                    "prompt_sha256": metadata["prompt_hash"],
                },
            )
        assert base_model is not None
        model = base_model.bind_tools(schemas)
        with service.telemetry.span(
            f"generation.{task.role}.{phase}",
            {
                "task_id": task.id,
                "role": task.role,
                "phase": phase,
                "mode": task.mode,
                "call_id": call_id,
                "prompt_hash": metadata["prompt_hash"],
                "harness.id": provenance["harness_id"],
                "harness.policy.sha256": provenance["policy_sha256"],
                **(
                    {
                        "harness.asset.id": provenance["prompt_asset"]["prompt_id"],
                        "harness.asset.version": provenance["prompt_asset"]["version"],
                    }
                    if provenance["prompt_asset"] is not None
                    else {}
                ),
                "harness.catalog.sha256": service._prompt_catalog_sha256,
                "harness.investigation.catalog.known": (task.prompt_catalog_sha256 is not None),
                "harness.bound_schema.sha256": provenance["bound_schema_sha256"],
                "harness.implementation.sha256": content_hash(provenance["implementation"]),
                **{
                    f"harness.template.{key}.sha256": value
                    for key, value in provenance["templates"].items()
                },
                "context.stage": view.stage,
                "context.original_chars": view.original_chars,
                "context.prompt_chars": len(view.prompt),
                "model.final_only": call_policy["final_only"],
                "model.tools_available": len(schemas),
                "model.remaining_calls": remaining_turns,
                "langfuse.observation.input": json.dumps(
                    [
                        {
                            "role": {"human": "user", "ai": "assistant"}.get(
                                message.type, message.type
                            ),
                            "content": message.content,
                            **(
                                {"tool_calls": message.tool_calls}
                                if isinstance(message, AIMessage) and message.tool_calls
                                else {}
                            ),
                            **(
                                {"tool_call_id": message.tool_call_id}
                                if isinstance(message, ToolMessage)
                                else {}
                            ),
                        }
                        for message in invocation_messages
                    ],
                    allow_nan=False,
                ),
            },
        ) as span:
            span.set_attribute(
                "model.context.input",
                json.dumps(
                    {
                        **view.metadata(),
                        "serialized_prompt_sha256": hashlib.sha256(
                            view.prompt.encode("utf-8")
                        ).hexdigest(),
                        "transport_instructions": load_prompt("transport").content,
                        "available_tools": schemas,
                        "receipt_sources": [
                            {
                                "call_id": receipt["call_id"],
                                "tool": receipt["name"],
                                "accepted": not bool(receipt.get("error")),
                                "result_sha256": content_hash(receipt.get("result")),
                            }
                            for receipt in receipts
                        ],
                        "note": (
                            "Receipt availability is not proof of use in the answer. "
                            "Archived/consolidated lists and actual input show the model view."
                        ),
                    },
                    allow_nan=False,
                ),
            )
            remaining = (task.deadline - utc_now()).total_seconds()
            if remaining <= 0:
                raise ValidationError("deadline", "Root elapsed-time bound exhausted.")
            try:
                response = model.invoke(
                    invocation_messages,
                    timeout=min(float(MODEL_TIMEOUT_SECONDS), remaining),
                )
            except Exception as exc:
                failure_code = getattr(exc, "code", "model_failed")
                failure_metadata = getattr(exc, "metadata", {})
                span.set_attribute("error.code", failure_code)
                span.set_attribute(
                    "langfuse.observation.output",
                    json.dumps(
                        {
                            "status": "failed",
                            "error_code": failure_code,
                            "exception_type": type(exc).__name__,
                            "response_validation_stage": failure_metadata.get(
                                "response_validation_stage"
                            ),
                            "note": "No model response was accepted. Subsequent repair "
                            "decisions are separate guardrail observations.",
                        }
                    ),
                )
                raise
            assert isinstance(response, AIMessage)
            _record_model_response_span(
                span,
                service,
                task,
                phase,
                call_id,
                response,
                gateway,
                receipts,
                missing_reads,
                call_policy,
                invocation_messages,
                metadata,
                remaining_turns,
                critic,
                reflection,
            )
        return task, response, transport_repairs, transport_feedback
    except Exception as exc:
        model_error = exc
        metadata["error"] = getattr(exc, "code", "model_failed")
        metadata.update(getattr(exc, "metadata", {}))
        if task.mode == "live" and metadata["error"] in {"proxy_auth", "proxy_quota"}:
            service._provider_error = metadata["error"]
        if metadata["error"] == "invalid_structured_output" and (
            task.decision_policy == "llm-diagnosis-v1"
        ):
            transport_feedback = transport_diagnostic(metadata.get("response_validation_stage"))
            retry = transport_repairs < SCHEMA_REPAIR_LIMIT and remaining_turns > 0
            metadata["transport_retry_scheduled"] = retry
            metadata["transport_repair_feedback"] = transport_feedback
            service._harness_event(
                task,
                "validation.repair_requested" if retry else "validation.rejected",
                {
                    **transport_feedback,
                    "phase": phase,
                    "model_call_id": call_id,
                    "repair_requested": retry,
                    "repair_attempt": transport_repairs,
                    "repair_limit": SCHEMA_REPAIR_LIMIT,
                },
            )
            with service.telemetry.span(
                "guardrail",
                {
                    "task_id": task.id,
                    "role": task.role,
                    "phase": phase,
                    "model_call_id": call_id,
                    "error.code": metadata["error"],
                    "validation.status": "failed",
                    "validation.repair_requested": retry,
                    "langfuse.observation.output": json.dumps(
                        {
                            **transport_feedback,
                            "source_model_call_id": call_id,
                            "repair_requested": retry,
                            "repair_attempt": transport_repairs + 1,
                            "remaining_model_turns": remaining_turns,
                            "repair_limit": SCHEMA_REPAIR_LIMIT,
                        }
                    ),
                },
            ) as repair_span:
                repair_span.update_name(
                    "Transport envelope / " + ("repair requested" if retry else "rejected")
                )
            if retry:
                transport_repairs += 1
                output["transport_repairs"] = transport_repairs
                output["transport_feedback"] = transport_feedback
                return task, None, transport_repairs, transport_feedback
        raise
    finally:
        metadata["duration_ms"] = (time.monotonic() - started) * 1000
        try:
            record = getattr(service.store, "record_model_call", None)
            if record is not None:
                record(task.id, task.lease_token, call_id, metadata)
            else:
                service._event(task, "model.completed", metadata)
            if metadata.get("transport_retry_scheduled"):
                checkpoint.save(output)
        except Exception as persistence_error:
            LOGGER.error(
                "Model-call receipt persistence failed: task=%s call=%s "
                "inference_error=%s persistence_error=%s",
                task.id,
                call_id,
                metadata.get("error"),
                getattr(persistence_error, "code", type(persistence_error).__name__),
            )
            if model_error is not None:
                raise persistence_error from model_error
            raise


def run_phase(
    service: AgentService,
    task: AgentTask,
    snapshot: WindowSnapshot,
    phase: str,
    candidate: AgentResult | None = None,
    criticism: GroundingAssessment | None = None,
    previous_candidate: AgentResult | None = None,
    activity_span: Any = None,
) -> tuple[dict[str, Any], AgentTask]:
    """Resume a saved conversation, executing each read/inference under task authority."""
    if phase != "answer" and not phase.startswith(("critic-", "reflection")):
        raise ValidationError("phase", "Unknown investigation phase.")
    gateway = service._gateway(task, snapshot)
    gateway.activity_span = activity_span

    critic = phase.startswith("critic-")
    reflection = phase.startswith("reflection")
    sources = (
        source_texts(
            candidate, snapshot, service.store.tool_receipts(task.id), task.knowledge_packet
        )
        if candidate
        else {}
    )
    carried = (
        reusable_checks(
            previous_candidate,
            candidate,
            criticism,
            source_texts(
                previous_candidate,
                snapshot,
                service.store.tool_receipts(task.id),
                task.knowledge_packet,
            ),
            sources,
            require_quotes=task.decision_policy != "llm-diagnosis-v1",
        )
        if critic
        and previous_candidate is not None
        and candidate is not None
        and criticism is not None
        else []
    )
    # Include task/phase and every incident scope so two replays or review
    # rounds cannot resume each other's messages, repairs or final result.
    thread_id = hashlib.sha256(
        json.dumps(
            [
                task.tenant_id,
                task.site_id,
                task.generation_id,
                task.snapshot_id,
                task.role,
                task.id,
                phase,
            ]
        ).encode()
    ).hexdigest()
    if (
        task.prompt_catalog_sha256 is not None
        and task.prompt_catalog_sha256 != service._prompt_catalog_sha256
    ):
        raise ValidationError(
            "prompt_catalog_changed",
            "Investigation is pinned to another prompt catalog; start a fresh investigation.",
        )
    prompt_asset, context = _prepare_phase_inputs(
        service, task, snapshot, phase, candidate, criticism, previous_candidate, sources, carried
    )
    prompt = prompt_asset.content
    checkpoint = ConversationCheckpoint(service.checkpointer, thread_id)
    prior = checkpoint.state
    completed = bool(prior and ("parsed" in prior or "failure" in prior))
    base_model: BaseChatModel | None = None
    if completed:
        assert prior is not None
        prompt_limit = prior.get("harness", {}).get("policy", {}).get("prompt_limit", 144000)
    else:
        base_model = service.model_factory(task.role, task.mode)
        prompt_limit = getattr(base_model, "max_prompt_chars", 144000)
    if type(prompt_limit) is not int or prompt_limit <= 0:
        raise ValidationError("context_policy", "Model-input limit must be a positive integer.")
    provenance = harness_provenance(
        task, phase, prompt, context, prompt_limit=prompt_limit, prompt_asset=prompt_asset
    )
    messages: list[AnyMessage] = [
        SystemMessage(
            content=prompt
            + BOUND_ENVELOPE
            + json.dumps(context, allow_nan=False, separators=(",", ":"))
        )
    ]
    if prior and prior.get("harness_id") != provenance["harness_id"]:
        raise ValidationError(
            "harness_changed", "Checkpoint harness changed; start a fresh investigation."
        )
    if activity_span is not None and prior:
        activity_span.set_attribute(
            "workflow.intake.input",
            json.dumps(
                {
                    "status": "resumed_existing_answer_conversation",
                    "why": (
                        "Resume the saved conversation instead of repeating upfront intake. "
                        "Earlier intake details belong to the original attempt and receipts; "
                        "they are not reconstructed as new calls here."
                    ),
                    "actual_call_count_this_attempt": 0,
                    "checkpoint_phase_complete": completed,
                }
            ),
        )
    if completed:
        assert prior is not None
        if prior.get("failure"):
            raise ValidationError(prior["failure"], "Previously rejected output.")
        return dict(prior["parsed"]), task
    service._harness_event(
        task,
        "harness.started",
        {
            "phase": phase,
            "attempt_id": service._attempt_id,
            **provenance,
            "historical_harness_known": True,
        },
    )
    if prior:
        output = prior
    else:
        if not critic and not reflection:
            intake, task = service._required_intake(task, snapshot, context, gateway)
            if activity_span is not None:
                activity_span.set_attribute(
                    "workflow.intake.input",
                    json.dumps(
                        {
                            "authority": "application_required_intake_not_model_tool_requests",
                            "why_before_model": (
                                "Supply the role's minimum evidence through audited gateway "
                                "reads before asking the model to interpret it."
                            ),
                            "actual_call_count": len(intake),
                            "calls": list(gateway.trace_calls),
                            "why_this_count": (
                                "Count actual dispatches, not distinct required tool names. "
                                "Referenced evidence, search-hit bodies and specialist "
                                "comparison pages add bounded reads when present. "
                                "It is not a six-call quota."
                            ),
                            "next_step": ("First answer-model turn with these completed receipts."),
                            "scope_limit": (
                                "Bounded intake is complete, not an exhaustive investigation. "
                                "The model may request additional allowed reads "
                                "for concrete gaps "
                                "or submit a result with explicit limitations."
                            ),
                        }
                    ),
                )
            messages.append(
                HumanMessage(
                    content=json.dumps(
                        {
                            "application_intake": [
                                {**item, "output": model_tool_result(item["output"])}
                                for item in intake
                            ],
                            "instruction": (
                                "Required reads are complete and audited. "
                                "Interpret this evidence; do not exhaust health pagination. "
                                "The supplied successful history reads count as completed "
                                "investigation. Request additional reads only for concrete "
                                "unresolved evidence gaps, batching independent requests. "
                                "Do not reopen a receipt merely to cite it when its original "
                                "body is already present in this model view. "
                                "Otherwise return the final schema."
                                if task.decision_policy == "llm-diagnosis-v1"
                                else "Required reads are complete and audited. "
                                "Interpret this evidence; do not exhaust health pagination. "
                                "If diagnosis has a history_version, "
                                "investigate with history tools "
                                "before returning the final schema. Otherwise return final."
                            ),
                        },
                        allow_nan=False,
                        separators=(",", ":"),
                    )
                )
            )
        output = {
            "messages": messages,
            "phase": phase,
            "repairs": 0,
            "harness_id": provenance["harness_id"],
            "harness": provenance,
        }
        checkpoint.save(output)
    validate, rejection = _build_validators(
        service,
        task,
        snapshot,
        phase,
        gateway,
        context,
        candidate,
        criticism,
        sources,
        carried,
        output,
    )
    transport_repairs = output.get("transport_repairs", 0)
    transport_feedback: dict[str, str] | None = output.get("transport_feedback")
    while "parsed" not in output and "failure" not in output:
        message = output["messages"][-1]
        if isinstance(message, AIMessage) and not message.tool_calls:
            validate_reply(output, validate, rejection)
            checkpoint.save(output)
            continue
        remaining = (task.deadline - utc_now()).total_seconds()
        if remaining <= 0:
            raise ValidationError("deadline", "Root workflow elapsed-time bound exhausted.")
        resumed: Any
        if isinstance(message, AIMessage):
            selection_context = message.additional_kwargs.get("subsea.trace", {})
            decisions = message.additional_kwargs.get("decision_summaries", {})
            parameters = message.additional_kwargs.get("parameter_summaries", {})
            references = message.additional_kwargs.get("decision_source_references", {})
            results = [
                gateway.dispatch(
                    {
                        **call,
                        **selection_context,
                        "decision_summary": decisions.get(call["id"]),
                        "parameter_summary": parameters.get(call["id"]),
                        "source_references": references.get(call["id"], []),
                    }
                )
                for call in message.tool_calls
            ]
            task = gateway.task
            resumed = tool_messages([dict(call) for call in message.tool_calls], results)
        else:
            task, response, transport_repairs, transport_feedback = _execute_model_turn(
                service,
                task,
                phase,
                gateway,
                context,
                base_model,
                prompt_limit,
                provenance,
                checkpoint,
                output,
                output["messages"],
                rejection,
                critic,
                reflection,
                transport_repairs,
                transport_feedback,
            )
            if response is None:
                continue
            resumed = response
        output["messages"].extend(resumed if isinstance(resumed, list) else [resumed])
        checkpoint.save(output)
    if output.get("failure"):
        raise ValidationError(output["failure"], "Structured output repair allowance exhausted.")
    if phase == "answer" and (
        task.role == "operator_response" or task.decision_policy == "llm-diagnosis-v1"
    ):
        final_message = output["messages"][-1]
        assert isinstance(final_message, AIMessage) and isinstance(final_message.content, str)
        authored = AgentResult.model_validate(parse_json(final_message.content))
        added = set(output["parsed"]["evidence_ids"]) - set(authored.evidence_ids)
        if added:
            service._event(
                task,
                "evidence.bound",
                {
                    "added_evidence_ids": sorted(added),
                    "authority": "immutable claim ledger and successful evidence.get receipts",
                    "authored_result_sha256": content_hash(authored.model_dump(mode="json")),
                    "bound_result_sha256": content_hash(output["parsed"]),
                },
            )
    return output["parsed"], task
