"""Lightweight report/map contracts shared by publication and offline extraction."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictMapping(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class SupportingQuote(StrictMapping):
    path: str = Field(min_length=1, max_length=180)
    text: str = Field(min_length=8, max_length=1800)


class MappedInterval(StrictMapping):
    start_m: float = Field(ge=0, le=20000)
    end_m: float = Field(ge=0, le=20000)

    @model_validator(mode="after")
    def ordered(self) -> MappedInterval:
        if self.end_m < self.start_m:
            raise ValueError("Reversed extracted interval")
        return self


class LeakMapping(StrictMapping):
    segment_id: str
    assertion: Literal["suspected", "confirmed"]
    interval: MappedInterval | None
    quote: SupportingQuote


class SensorMapping(StrictMapping):
    sensor_id: str
    kind: Literal["spike", "drift", "offset", "flatline", "invalid", "missing", "unspecified"]
    assertion: Literal["suspected", "confirmed"]
    quote: SupportingQuote


class OutputMapping(StrictMapping):
    version: Literal["agent-output-mapping-v1"]
    leaks: list[LeakMapping] = Field(max_length=12)
    sensor_issues: list[SensorMapping] = Field(max_length=224)
    instrumentation_concern: bool
    instrumentation_quote: SupportingQuote | None

    @model_validator(mode="after")
    def unique_and_supported(self) -> OutputMapping:
        if len({item.segment_id for item in self.leaks}) != len(self.leaks):
            raise ValueError("Duplicate mapped pipeline")
        if len({(item.sensor_id, item.kind) for item in self.sensor_issues}) != len(
            self.sensor_issues
        ):
            raise ValueError("Duplicate mapped sensor issue")
        if self.instrumentation_concern != (self.instrumentation_quote is not None):
            raise ValueError("Instrumentation label requires a supporting quote")
        return self


class AuthoredQuote(SupportingQuote):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class AuthoredInterval(MappedInterval):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class CitedLeakFinding(LeakMapping):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    assertion: Literal["suspected"]
    interval: AuthoredInterval | None
    quote: AuthoredQuote
    references: list[str] = Field(min_length=1, max_length=18)


class CitedSensorFinding(SensorMapping):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    quote: AuthoredQuote
    references: list[str] = Field(min_length=1, max_length=18)


class StructuredMapFindings(StrictMapping):
    """Author-selected findings, not detector labels or a second model interpretation."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    version: Literal["structured-map-v1"]
    leaks: list[CitedLeakFinding] = Field(max_length=12)
    sensor_issues: list[CitedSensorFinding] = Field(max_length=224)
    instrumentation_concern: bool
    instrumentation_quote: AuthoredQuote | None
    references: list[str] = Field(
        min_length=1,
        max_length=18,
        description="Case sources supporting the instrumentation assessment and inventory limits.",
    )

    @model_validator(mode="after")
    def supported_inventory(self) -> StructuredMapFindings:
        self.output_mapping()
        if (
            any(item.kind != "missing" for item in self.sensor_issues)
            and not self.instrumentation_concern
        ):
            raise ValueError("Sensor issues require an explicit instrumentation concern")
        return self

    def output_mapping(self) -> OutputMapping:
        return OutputMapping.model_validate(
            {
                **self.model_dump(exclude={"references", "version"}),
                "version": "agent-output-mapping-v1",
                "leaks": [item.model_dump(exclude={"references"}) for item in self.leaks],
                "sensor_issues": [
                    item.model_dump(exclude={"references"}) for item in self.sensor_issues
                ],
            }
        )

    def citation_groups(self) -> list[list[str]]:
        return [
            self.references,
            *(item.references for item in self.leaks),
            *(item.references for item in self.sensor_issues),
        ]


def public_texts(interpretation: dict[str, Any]) -> dict[str, str]:
    return {"answer.text": interpretation["answer"]["text"]}


def extraction_packet(
    interpretation: dict[str, Any], catalog: list[dict[str, Any]]
) -> dict[str, Any]:
    """Keep the legacy truth-blind packet byte-compatible and diagnosis-surface scoped."""
    texts = public_texts(interpretation)
    choices = {
        f"paragraph-{index}": paragraph.strip()
        for index, paragraph in enumerate(texts["answer.text"].split("\n\n"))
        if 8 <= len(paragraph.strip()) <= 1800
    }
    return {"public_texts": texts, "sensor_catalog": catalog, "quote_choices": choices}


def validate_mapping(
    mapping: OutputMapping, texts: dict[str, str], catalog: list[dict[str, Any]]
) -> None:
    """Check exact prose anchors and catalog scope, not semantic or physical truth."""
    sensors = {item["id"] for item in catalog}
    segments = {item["segment_id"] for item in catalog}
    quotes = [item.quote for item in mapping.leaks]
    quotes.extend(item.quote for item in mapping.sensor_issues)
    if mapping.instrumentation_quote:
        quotes.append(mapping.instrumentation_quote)
    if any(quote.text not in texts.get(quote.path, "") for quote in quotes):
        raise ValueError("extraction_quote_mismatch")
    if any(item.sensor_id not in sensors for item in mapping.sensor_issues):
        raise ValueError("extraction_unknown_sensor")
    if any(item.segment_id not in segments for item in mapping.leaks):
        raise ValueError("extraction_unknown_pipeline")
