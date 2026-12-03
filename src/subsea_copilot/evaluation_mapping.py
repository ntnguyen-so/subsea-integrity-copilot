"""Translate published coordinator prose to auditable labels without source truth.

Only answer.text and catalog identities reach the extraction model; specialist
outputs, detector findings and hidden recipe labels do not. Exact paragraph quotes
and catalog membership constrain extraction but cannot prove semantic faithfulness.
Receipts preserve model identity, input/output hashes and at most one validation
repair. This is report interpretation, not a new diagnosis or a correctness judge.
"""

from __future__ import annotations

import json
import time
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from .budgets import MODEL_TIMEOUT_SECONDS
from .contracts import content_hash
from .llm.copilot_cli import CopilotCLIChatModel
from .mapping_contracts import (
    LeakMapping,
    MappedInterval,
    OutputMapping,
    SensorMapping,
    StrictMapping,
    SupportingQuote,
    extraction_packet,
    public_texts,
    validate_mapping,
)
from .prompts import load_prompt
from .qualification import MODEL_METADATA_KEYS
from .telemetry import Telemetry

__all__ = [
    "LeakMapping",
    "MappedInterval",
    "OutputMapping",
    "QuotePointer",
    "SensorMapping",
    "StrictMapping",
    "SupportingQuote",
    "bind_quote_pointers",
    "extraction_messages",
    "extraction_packet",
    "public_texts",
    "run_mapping",
    "validate_mapping",
]


class QuotePointer(StrictMapping):
    paragraph_id: str


def bind_quote_pointers(value: Any, choices: dict[str, str]) -> Any:
    """Resolve model-selected paragraph IDs to original text before schema validation."""
    if not isinstance(value, dict):
        return value
    quotes = [
        item
        for group in ("leaks", "sensor_issues")
        for item in value.get(group, [])
        if isinstance(item, dict)
    ]
    quotes.append({"quote": value.get("instrumentation_quote")})
    for item in quotes:
        quote = item.get("quote")
        if isinstance(quote, dict) and "paragraph_id" in quote:
            pointer = QuotePointer.model_validate(quote)
            if pointer.paragraph_id not in choices:
                raise ValueError("extraction_unknown_quote_pointer")
            item["quote"] = {
                "path": "answer.text",
                "text": choices[pointer.paragraph_id],
            }
    value["instrumentation_quote"] = quotes[-1]["quote"]
    return value


def extraction_messages(packet: dict[str, Any]) -> list[SystemMessage | HumanMessage]:
    schema = OutputMapping.model_json_schema()
    schema["$defs"]["SupportingQuote"] = {
        "oneOf": [
            schema["$defs"]["SupportingQuote"],
            {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "paragraph_id": {
                        "type": "string",
                        "enum": list(packet.get("quote_choices", {})),
                    }
                },
                "required": ["paragraph_id"],
            },
        ],
    }
    policy = (
        load_prompt("report-mapping")
        .render(schema=json.dumps(schema, separators=(",", ":")))
        .removesuffix("\n")
    )
    return [
        SystemMessage(content=policy),
        HumanMessage(content=json.dumps(packet, separators=(",", ":"), allow_nan=False)),
    ]


def run_mapping(
    model: BaseChatModel,
    interpretation: dict[str, Any],
    catalog: list[dict[str, Any]],
    telemetry: Telemetry,
    *,
    tenant_id: str,
    generation_id: str,
) -> dict[str, Any]:
    """Require observed live, tool-free JSON and retain failure rather than invent labels.

    Only a live, final response rejected by ValueError gets one correction request.
    Transport/provider failures are not retried here. Hashes and telemetry let stored
    output be checked against the exact submitted text and accepted mapping.
    """
    packet = extraction_packet(interpretation, catalog)
    messages: list[SystemMessage | HumanMessage | AIMessage] = list(extraction_messages(packet))
    captured: dict[str, Any] = {"system": str(messages[0].content), "packet": packet}
    receipt: dict[str, Any] = {
        "status": "failed",
        "protocol": "agent-output-mapping-v1",
        "input_sha256": content_hash(captured),
        "packet_sha256": content_hash(packet),
        "ground_truth_supplied": False,
        "source_text_scope": "incident-answer-only-v1",
        "quote_protocol": "paragraph-pointer-v1",
        "mapping": None,
        "model_calls": 0,
        "model_receipts": [],
    }
    started = time.monotonic()
    with telemetry.span(
        "evaluation.mapping",
        root=True,
        attributes={"tenant_id": tenant_id, "replay_generation_id": generation_id},
    ):
        receipt["trace"] = telemetry.trace_metadata()
        for attempt in range(2):
            with telemetry.span("generation.mapping") as span:
                span.set_attribute("langfuse.observation.input", json.dumps(captured))
                response = None
                try:
                    receipt["model_calls"] += 1
                    response = model.invoke(messages, timeout=MODEL_TIMEOUT_SECONDS)
                    receipt["model_receipt"] = {
                        key: response.response_metadata.get(key) for key in MODEL_METADATA_KEYS
                    }
                    if isinstance(model, CopilotCLIChatModel):
                        receipt["model_receipt"]["mode"] = "live"
                    receipt["model_receipts"].append(receipt["model_receipt"])
                    if (
                        response.tool_calls
                        or not isinstance(response.content, str)
                        or receipt["model_receipt"]["mode"] != "live"
                        or not receipt["model_receipt"]["observed_model"]
                    ):
                        raise ValueError("extraction_unobserved_or_nonfinal_output")
                    mapping = OutputMapping.model_validate(
                        bind_quote_pointers(
                            json.loads(response.content),
                            packet["quote_choices"],
                        )
                    )
                    span.set_attribute("langfuse.observation.output", mapping.model_dump_json())
                    validate_mapping(mapping, packet["public_texts"], catalog)
                    receipt.update(
                        status="completed",
                        mapping=mapping.model_dump(mode="json"),
                        output_sha256=content_hash(mapping.model_dump(mode="json")),
                    )
                    span.set_attribute(
                        "langfuse.observation.model",
                        receipt["model_receipt"]["observed_model"],
                    )
                    receipt.pop("error_code", None)
                    receipt.pop("error_detail", None)
                    break
                except Exception as exc:
                    receipt["error_code"] = getattr(exc, "code", "invalid_extraction_output")
                    receipt["error_detail"] = str(exc)[:1000]
                    span.set_attribute("error.code", receipt["error_code"])
                    span.set_attribute(
                        "langfuse.observation.output",
                        json.dumps(
                            {
                                "status": "failed",
                                "error_code": receipt["error_code"],
                            }
                        ),
                    )
                    if (
                        attempt == 0
                        and isinstance(exc, ValueError)
                        and response is not None
                        and isinstance(response.content, str)
                        and not response.tool_calls
                        and receipt["model_receipt"]["mode"] == "live"
                        and receipt["model_receipt"]["observed_model"]
                    ):
                        messages = [
                            *messages,
                            AIMessage(content=response.content),
                            HumanMessage(
                                content=load_prompt("report-mapping-repair")
                                .render(
                                    error=str(exc)[:1000],
                                )
                                .removesuffix("\n"),
                            ),
                        ]
                        captured = {
                            "system": str(messages[0].content),
                            "packet": packet,
                            "repair_error": str(exc)[:1000],
                        }
                        continue
                    break
    receipt["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return receipt
