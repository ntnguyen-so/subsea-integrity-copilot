"""Conversation validation and message projection; Store owns workflow execution."""

import json
from collections.abc import Callable
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from pydantic import BaseModel, JsonValue

from subsea_copilot.budgets import SCHEMA_REPAIR_LIMIT
from subsea_copilot.runtime.diagnostics import REPAIR_INSTRUCTION, validation_diagnostic
from subsea_copilot.validation import ValidationError


def validate_reply(
    state: dict[str, Any],
    validator: Callable[[str], BaseModel],
    on_rejection: Callable[[Exception, int, bool, str | None], dict[str, Any]] | None = None,
) -> None:
    """Validate a saved final reply or append bounded repair feedback in place."""
    message = state["messages"][-1]
    try:
        if not isinstance(message, AIMessage) or not isinstance(message.content, str):
            raise ValidationError("structure", "Final output must be a JSON string.")
        accepted = validator(message.content)
        state["parsed"] = accepted.model_dump(mode="json")
    except (ValueError, TypeError) as exc:
        repairs = state.get("repairs", 0)
        retry = repairs < SCHEMA_REPAIR_LIMIT
        candidate = message.content if isinstance(message.content, str) else None
        diagnostic = (
            on_rejection(exc, repairs, retry, candidate)
            if on_rejection
            else {**validation_diagnostic(exc), "repair_requested": retry}
        )
        if not diagnostic["repair_requested"]:
            state["failure"] = diagnostic["code"]
            return
        state["repairs"] = repairs + 1
        state["messages"].append(
            HumanMessage(
                content=json.dumps(
                    {
                        "repair": diagnostic["code"],
                        "validator_feedback": diagnostic["validator_feedback"],
                        "validator_issues": diagnostic["issues"],
                        "repair_hint": diagnostic["repair_instruction"],
                        **(
                            {"rejection_id": diagnostic["rejection_id"]}
                            if "rejection_id" in diagnostic
                            else {}
                        ),
                        **(
                            {"validator_details": diagnostic["issues"][0]["details"]}
                            if diagnostic["issues"] and diagnostic["issues"][0].get("details")
                            else {}
                        ),
                        "instruction": REPAIR_INSTRUCTION,
                        "expected_schema_source": "BOUND_CONTEXT.result_schema",
                    }
                ),
                additional_kwargs={"validation_repair": True},
            )
        )


def model_tool_result(result: JsonValue) -> dict[str, Any]:
    """Losslessly project large tool bodies for the model without changing receipts."""
    from subsea_copilot.profiles import compact_comparison, compact_documents, compact_evidence

    if not isinstance(result, dict):
        raise ValueError("A model tool result must be a scoped JSON object.")
    value = result.get("result")
    if isinstance(value, dict) and "joint_pattern" in value and "sensors" in value:
        return {**result, "result": compact_comparison(value)}
    if isinstance(value, dict) and value.get("documents"):
        return {**result, "result": compact_documents(value)}
    if isinstance(value, dict) and "evidence" in value and "claims" in value:
        return {**result, "result": compact_evidence(value)}
    return result


def repair_model_messages(messages: list[AnyMessage]) -> list[AnyMessage]:
    """Hide rejected final drafts from retries, retaining evidence and validator feedback."""
    invalid_drafts = set()
    for index, message in enumerate(messages):
        if not (
            isinstance(message, HumanMessage)
            and message.additional_kwargs.get("validation_repair") is True
        ):
            continue
        draft = messages[index - 1] if index else None
        if not isinstance(draft, AIMessage) or draft.tool_calls:
            raise ValidationError("repair_context", "Repair must follow an invalid final draft.")
        invalid_drafts.add(index - 1)
    return [message for index, message in enumerate(messages) if index not in invalid_drafts]


def tool_messages(
    calls: list[dict[str, Any]],
    results: list[dict[str, Any]],
) -> list[ToolMessage]:
    """Pair each scoped result with its originating request identity, preserving order."""
    return [
        ToolMessage(
            content=json.dumps(model_tool_result(result), allow_nan=False, separators=(",", ":")),
            tool_call_id=call["id"],
        )
        for call, result in zip(calls, results, strict=True)
    ]
