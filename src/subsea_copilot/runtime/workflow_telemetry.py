"""Structured telemetry span attribute builders for workflow and model-turn traces."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage

from subsea_copilot.contracts import AgentTask, WindowSnapshot
from subsea_copilot.public_activity import ROLE_NAMES, tool_selection
from subsea_copilot.runtime.gateway import ToolGateway
from subsea_copilot.runtime.registry import role_policy
from subsea_copilot.validation import ValidationError

if TYPE_CHECKING:
    from subsea_copilot.runtime.workflow import AgentService

_ROLE_GOALS = {
    "sensor_quality": "Assess reading availability and quality; "
    "do not diagnose a physical leak or clear every sensor.",
    "event_diagnosis": "Compare pressure, instrument dependencies "
    "and operating records to assess competing causes.",
    "operator_response": "Run the fixed specialist stages, "
    "synthesize checked evidence and answer the engineer.",
}


def record_agent_span_inputs(
    agent_span: Any,
    service: AgentService,
    task: AgentTask,
    snapshot: WindowSnapshot,
) -> None:
    """Attach bounded role-policy and procedure metadata to an agent attempt span."""
    role_goal = _ROLE_GOALS[task.role]
    policy = role_policy(task.role, task.decision_policy, task.strategy)
    if task.strategy == "investigator-v1":
        role_goal = (
            "Select scoped measurements, comparisons and records to investigate "
            "the question directly; no specialist delegation or precomputed diagnosis."
        )
    agent_span.set_attribute("agent.strategy", task.strategy)
    agent_span.set_attribute("agent.goal", role_goal)
    agent_span.set_attribute("agent.purpose", task.purpose)
    agent_span.set_attribute(
        "agent.procedure",
        "Application code performs mandatory intake before the first answer-model "
        "turn. The model may request additional authorized reads, then submit a "
        "candidate. Application validation and any required semantic review decide "
        "whether the workflow can advance; tool count alone is not model reasoning. "
        "Read agent.selection.summary and agent.tool_calls.input for each actual "
        "call's authority, trigger, public reason, exact parameters and outcome.",
    )
    agent_span.set_attribute(
        "agent.tools.input",
        json.dumps(
            {
                "allowed": sorted(policy.tools),
                "required": sorted(policy.required),
                "model_call_limit": service._model_limit(task),
                "tool_call_limit": policy.tool_limit,
                "note": "Role authority, not the phase-specific bound tool catalog. "
                "See model.context.input for the tools actually offered on each turn.",
            }
        ),
    )
    agent_span.set_attribute(
        "langfuse.observation.input",
        json.dumps(
            {
                "question": task.question,
                "execution_procedure": {
                    "role_goal": role_goal,
                    "who_runs_the_tools": (
                        "Application code performs mandatory intake before the "
                        "first answer-model turn. Subsequent tool requests, if any, "
                        "come from the model. The tree alone does not distinguish them."
                    ),
                    "required_read_names": sorted(policy.required),
                    "why_call_count_varies": (
                        "These are required tool names, not a fixed call count. "
                        "Evidence batches, record bodies and comparison pages add "
                        "reads. workflow.intake.input records the actual sequence."
                    ),
                    "after_intake": (
                        "Ask the model to interpret the completed reads. Do not "
                        "exhaust health pagination; request optional reads only "
                        "for concrete unresolved evidence gaps, otherwise submit "
                        "the phase schema with limitations."
                    ),
                    "after_model": (
                        "Tool requests -> gateway reads -> another model turn. "
                        "No tool requests -> parse candidate -> application "
                        "answer_check -> accepted role result or bounded repair. "
                        "The model does not call answer_check."
                    ),
                    "answer_check": service._validation_contract(task, "answer"),
                },
                "role": task.role,
                "task_id": task.id,
                "root_id": task.root_id,
                "parent_id": task.parent_id,
                "snapshot_id": snapshot.id,
                "mode": task.mode,
                "model_calls_before_attempt": task.model_calls,
                "tool_calls_before_attempt": task.tool_calls,
            }
        ),
    )
    if task.role == "operator_response":
        agent_span.set_attribute(
            "langfuse.trace.input",
            json.dumps(
                {
                    "question": task.question,
                    "snapshot_id": snapshot.id,
                    "root_task_id": task.root_id,
                    "mode": task.mode,
                }
            ),
        )


def record_model_response_span(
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
    """Attach structured tool-selection, usage, and transition metadata to a model-turn span."""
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
