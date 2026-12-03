"""Durable serial investigation with passive conversation checkpoints.

Replay questions bind immutable snapshots, then application code runs quality,
diagnosis and answer stages or reuses a complete compatible specialist pair.
Store alone schedules work and owns leases/budgets. Conversation checkpoints save
messages, not another execution graph. Read receipts and provenance survive restarts.

New questions use measurement-only LLM diagnosis and independently reviewed
engineer-v2 prose; archived legacy tasks retain numerical eligibility rules.
Neither model output, research guidance nor cached success is trusted without
the corresponding scope, receipt and result checks.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid4, uuid5

import psycopg
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from pydantic import BaseModel

from subsea_copilot.agent_evidence import measurement_snapshot
from subsea_copilot.budgets import (
    BUDGET_MULTIPLIER,
    FRESH_REFLECTION_LIMIT,
    HEALTH_PAGE_SIZE,
    HISTORY_DOCUMENT_LIMIT,
    HISTORY_RANGE_SECONDS,
    MODEL_TIMEOUT_SECONDS,
    REFLECTION_LIMIT,
    ROOT_DEADLINE_SECONDS,
    SCHEMA_REPAIR_LIMIT,
    TASK_LEASE_SECONDS,
)
from subsea_copilot.contracts import (
    AgentResult,
    AgentRole,
    AgentTask,
    GroundingAssessment,
    GroundingRound,
    InterpretationReview,
    InvestigationStrategy,
    Mode,
    ReplaySession,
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
from subsea_copilot.knowledge import KnowledgePacket, load_knowledge, select_knowledge
from subsea_copilot.prompts import load_prompt, prompt_manifest_sha256
from subsea_copilot.public_activity import ROLE_NAMES, tool_selection
from subsea_copilot.runtime.agent import (
    model_tool_result,
    repair_model_messages,
    tool_messages,
    validate_reply,
)
from subsea_copilot.runtime.checkpointer import ConversationCheckpoint
from subsea_copilot.runtime.context import bind_report_schema, model_context
from subsea_copilot.runtime.diagnostics import transport_diagnostic, validation_diagnostic
from subsea_copilot.runtime.gateway import ToolGateway, context_sensors, ranked_findings
from subsea_copilot.runtime.provenance import (
    BOUND_ENVELOPE,
    RUNTIME_ENVELOPE,
    harness_provenance,
)
from subsea_copilot.runtime.registry import (
    LIMITATIONS,
    REGISTRY,
    role_policy,
    tool_schemas,
    tool_scope,
)
from subsea_copilot.store import Conflict, StoreError
from subsea_copilot.validation import (
    ValidationError,
    abstention_claim_allowed,
    bind_read_claim_evidence,
    compatible,
    dependency_limitations,
    investigation_facts_available,
    parse_json,
    quality_facts_available,
    question_requires_location,
    read_evidence_reference,
    render_result,
    validate_result,
)

if TYPE_CHECKING:
    from subsea_copilot.store import Store
    from subsea_copilot.telemetry import Telemetry

PROMPT_NAMES = {
    "sensor_quality": "quality.md",
    "event_diagnosis": "diagnosis.md",
    "operator_response": "response.md",
}
LOGGER = logging.getLogger(__name__)


class AgentService:
    """Execute leased stages, checkpointed conversations and checked public reports."""

    # Architecture: docs/AGENT_ARCHITECTURE.md#three-roles-in-order
    # This service is the dispatcher around the model, not an all-powerful agent.
    # Read the implementation in this order:
    #   submit_question -> _orchestrate -> _context/_required_intake -> _run_phase
    #   -> _accept -> _review_interpretation -> final fenced save in run_once.
    # Store owns durable work/allowance; checkpoints are passive message bookmarks;
    # ToolGateway owns read authority; the adapter owns bounded inference.
    # The author and reviewer produce the report and its map findings together.
    def __init__(
        self,
        store: Store,
        model_factory: Callable[[AgentRole, Mode], BaseChatModel],
        checkpointer: BaseCheckpointSaver[Any] | None,
        telemetry: Telemetry,
        *,
        root_id: str | None = None,
    ) -> None:
        self.store, self.model_factory = store, model_factory
        self.checkpointer, self.telemetry = checkpointer, telemetry
        self.root_id = root_id
        self.owner = "agent-worker-" + uuid4().hex
        self._provider_error: str | None = None
        self._attempt_id = ""
        self._agent_trace: dict[str, Any] = {}
        self._last_error: dict[str, Any] | None = None
        self._prompt_catalog_sha256 = prompt_manifest_sha256()
        self.completed_task: AgentTask | None = None

    def health(self) -> dict[str, Any]:
        # Authentication/quota unavailability is shared persisted state, not just
        # an exception in this process. A worker restart must not silently retry
        # a provider that requires an explicit successful administrative check.
        self._provider_error = self.store.get_provider_failure()
        return {
            "available": self._provider_error is None,
            "error_code": self._provider_error,
            "automatic_retry": False,
            "last_error": self._last_error,
        }

    def _optional_task(self, identifier: str) -> AgentTask | None:
        try:
            return self.store.get_task(identifier)
        except Exception as exc:
            if getattr(exc, "code", None) == "not_found":
                return None
            raise

    def reset_provider_availability(self, generation_id: str) -> None:
        """Only an explicit successful provider check may call this administrative hook."""
        self.store.clear_provider_failure()
        self._provider_error = None

    def _check_provider(self, generation_id: str, mode: Mode) -> None:
        if mode != "live":
            return
        self._provider_error = self.store.get_provider_failure()
        if self._provider_error:
            raise ValidationError(self._provider_error, "Provider unavailable; no automatic retry.")

    def submit_question(
        self,
        session: ReplaySession,
        snapshot: WindowSnapshot,
        question: str,
        idempotency_key: str,
        automatic: bool = False,
        episode_id: str | None = None,
        *,
        strategy: InvestigationStrategy = "specialists-v1",
    ) -> AgentTask:
        """Create an idempotent root pinned to persisted evidence and the prompt catalog."""
        from datetime import timedelta

        # Guide section 4: admitting an investigation is separate from detecting a
        # numerical alert. Sensor-only monitoring must remain usable without AI.
        # Verify the full saved snapshot, not merely a client-supplied identifier.
        if session.workflow == "sensor_alerts":
            raise ValidationError(
                "workflow_disabled",
                "Sensor alerts only: agent investigation is disabled. Start an agent-assisted run.",
            )
        if (
            session.id != snapshot.generation_id
            or session.site_id != snapshot.site_id
            or session.tenant_id != snapshot.tenant_id
        ):
            raise ValidationError("scope", "Question scope does not match the replay and window.")
        pinned = self.store.get_window(snapshot.id)
        if pinned is None or pinned != snapshot:
            raise ValidationError(
                "snapshot", "Question must bind the persisted immutable snapshot."
            )
        if not question.strip() or len(question) > 4000 or not idempotency_key:
            raise ValidationError("question", "Question and idempotency key must be bounded.")
        if strategy not in {"specialists-v1", "investigator-v1"}:
            raise ValidationError("strategy", "Unknown investigation strategy.")
        if strategy != "specialists-v1" and automatic:
            raise ValidationError("strategy", "Experimental strategies require a manual request.")
        submission_key = (
            idempotency_key
            if strategy == "specialists-v1"
            else "strategy:" + content_hash({"strategy": strategy, "key": idempotency_key})
        )
        # Same replay scope + submission key identifies the same business request.
        # This prevents duplicate roots; it is not an exactly-once guarantee for
        # inference that may have completed remotely just before a worker crash.
        identifier = str(
            uuid5(
                NAMESPACE_URL,
                json.dumps(
                    [
                        session.tenant_id,
                        session.site_id,
                        session.id,
                        submission_key,
                    ]
                ),
            )
        )
        existing = self._optional_task(identifier)
        # A retry of the same submission retains its original history, policy and guidance.
        if existing is None:
            self._check_provider(session.id, session.mode)
        history_version = existing.history_version if existing else None
        if existing is None:
            from subsea_copilot.synthetic import SOURCE_VERSION

            if session.source_version == SOURCE_VERSION:
                from subsea_copilot.history_data import EXTENDED_HISTORY_PATH, history_index_rows
                from subsea_copilot.synthetic import EXTENDED_PACK_VERSION

                history_rows = history_index_rows(
                    EXTENDED_HISTORY_PATH
                    if snapshot.pack_version == EXTENDED_PACK_VERSION
                    else None
                )
                if snapshot.pack_version == EXTENDED_PACK_VERSION and session.scenario.startswith(
                    "frozen-pressure-"
                ):
                    # Bind layout-wide records to the source identity, not a workload name.
                    history_rows = [
                        {**row, "scenarios": [session.scenario]} for row in history_rows
                    ]
                history_version = self.store.install_history(history_rows)
        # A retry retains the original history/guidance/policy/catalog instead of
        # drifting to the newest assets. Fresh roots explicitly opt into model-
        # derived diagnosis and independent engineer-v2 review; legacy defaults
        # in AgentTask remain necessary to interpret archived work correctly.
        task = AgentTask(
            id=identifier,
            root_id=identifier,
            site_id=session.site_id,
            tenant_id=session.tenant_id,
            generation_id=session.id,
            snapshot_id=snapshot.id,
            episode_id=episode_id,
            role="operator_response",
            purpose=REGISTRY["operator_response"].purpose,
            question=question,
            mode=session.mode,
            deadline=utc_now() + timedelta(seconds=ROOT_DEADLINE_SECONDS),
            automatic=automatic,
            idempotency_key=submission_key,
            strategy=strategy,
            history_version=history_version,
            prompt_catalog_sha256=(
                existing.prompt_catalog_sha256 if existing else self._prompt_catalog_sha256
            ),
            knowledge_packet=existing.knowledge_packet
            if existing
            else (self._knowledge_for(snapshot) if history_version else None),
            decision_policy=existing.decision_policy if existing else "llm-diagnosis-v1",
            response_protocol=existing.response_protocol if existing else "engineer-v2",
            report_schema=existing.report_schema if existing else "structured-map-v1",
        )
        return self.store.create_task(task)

    def _event(self, task: AgentTask, name: str, payload: dict[str, Any]) -> None:
        self.store.publish_event(
            task.generation_id, name, payload, snapshot_id=task.snapshot_id, task_id=task.id
        )

    def _harness_event(self, task: AgentTask, name: str, payload: dict[str, Any]) -> None:
        assert task.lease_token is not None
        self.store.record_task_event(task.id, task.lease_token, name, payload)

    def _knowledge_for(self, snapshot: WindowSnapshot) -> KnowledgePacket | None:
        """Pin applicable reviewed guidance; invalid guidance withholds RCA, not monitoring."""
        # Guide section 5: cards suggest discriminating checks but are not incident
        # observations, approved operating procedures or executable diagnosis rules.
        # Invalid guidance blocks this RCA admission, not numerical monitoring.
        try:
            packet = select_knowledge(
                load_knowledge(),
                site_id=snapshot.site_id,
                pack_version=snapshot.pack_version,
                as_of=utc_now(),
            )
        except (ValueError, OSError) as exc:
            raise ValidationError(
                "knowledge_unavailable",
                "Knowledge validation failed; numerical monitoring remains active.",
            ) from exc
        if not any("operator_response" in card.roles for card in packet.cards):
            raise ValidationError(
                "knowledge_unavailable",
                "No applicable reviewed research guidance; expert RCA is withheld.",
            )
        return packet

    def _save(self, task: AgentTask) -> AgentTask:
        return self.store.save_task(
            task, expected_version=task.version, lease_token=task.lease_token
        )

    def _claim_task(self) -> AgentTask | None:
        if self.root_id is not None:
            return self.store.claim_task(
                self.owner,
                ttl_seconds=TASK_LEASE_SECONDS,
                root_id=self.root_id,
            )
        return self.store.claim_task(self.owner, ttl_seconds=TASK_LEASE_SECONDS)

    @contextmanager
    def _maintain_task_lease(self, task: AgentTask) -> Iterator[None]:
        stopped = threading.Event()
        assert task.lease_token is not None
        token = task.lease_token

        def renew() -> None:
            while not stopped.wait(min(30, TASK_LEASE_SECONDS / 4)):
                try:
                    self.store.renew_task_lease(task.id, token, TASK_LEASE_SECONDS)
                except Conflict as exc:
                    if exc.reason != "stale_lease":
                        LOGGER.exception("Task lease renewal rejected task_id=%s", task.id)
                    return
                except psycopg.OperationalError:
                    LOGGER.warning(
                        "Lease renewal interrupted; retrying while ownership is live task_id=%s",
                        task.id,
                        exc_info=True,
                    )
                except (StoreError, psycopg.Error):
                    LOGGER.exception("Task lease renewal failed task_id=%s", task.id)
                    return

        heartbeat = threading.Thread(target=renew, name=f"lease-{task.id}", daemon=True)
        heartbeat.start()
        try:
            yield
        finally:
            stopped.set()
            heartbeat.join()

    def _gateway(self, task: AgentTask, snapshot: WindowSnapshot) -> ToolGateway:
        return ToolGateway(self.store, task, snapshot, self.telemetry)

    def _schemas(self, task: AgentTask) -> list[dict[str, Any]]:
        """Hide completed intake-only reads and bind current-policy schemas to exact scope."""
        # Hide redundant mandatory reads once receipts exist, but retain evidence
        # retrieval for concrete gaps. const pins help the model form requests;
        # they do not replace ToolGateway's independent server-side scope checks.
        completed = {
            receipt["name"]
            for receipt in self.store.tool_receipts(task.id)
            if not receipt.get("error")
        }
        intake_only = role_policy(
            task.role,
            task.decision_policy,
            task.strategy,
        ).required | {"location.fit"}
        schemas = [
            schema
            for schema in tool_schemas(task.role, task.decision_policy, task.strategy)
            if schema["function"]["name"] == "evidence.get"
            or schema["function"]["name"] not in completed & intake_only
        ]
        if task.decision_policy == "llm-diagnosis-v1":
            snapshot = self.store.get_window(task.snapshot_id)
            if snapshot is None:
                raise ValidationError("scope", "Pinned tool-schema window is unavailable.")
            scope = tool_scope(snapshot)
            for schema in schemas:
                properties = schema["function"]["parameters"]["properties"]
                for key, value in scope.items():
                    properties[key]["const"] = value
        return schemas

    def _prompt_name(self, task: AgentTask) -> str:
        if task.strategy == "investigator-v1":
            return "llm-investigator"
        if task.decision_policy == "llm-diagnosis-v1":
            return "llm-" + PROMPT_NAMES[task.role]
        return PROMPT_NAMES[task.role]

    @staticmethod
    def _model_limit(task: AgentTask) -> int:
        """Allow engineer-v2 coordinator review/reflection within one shared 18-call ceiling."""
        # Plan, author, critic, reflection and formatting repairs spend the same
        # coordinator task counter. A reviewer phase is not a fourth child agent
        # with a fresh allowance, even when telemetry labels it as a reviewer.
        if task.strategy == "investigator-v1":
            return role_policy(task.role, task.decision_policy, task.strategy).model_limit
        return (
            6 * BUDGET_MULTIPLIER
            if task.role == "operator_response" and task.response_protocol == "engineer-v2"
            else REGISTRY[task.role].model_limit
        )

    @staticmethod
    def _tool_limit(task: AgentTask) -> int:
        return role_policy(task.role, task.decision_policy, task.strategy).tool_limit

    def _accept(
        self,
        value: str,
        task: AgentTask,
        snapshot: WindowSnapshot,
        gateway: ToolGateway,
    ) -> AgentResult:
        """Attach only already-read sources, then validate without choosing model findings."""
        # Guide section 10: source bookkeeping may complete evidence_ids for the
        # model-selected claim_refs, but cannot select new claims, create a causal
        # answer, or legitimize unread evidence. Forwarding read pressure bodies
        # lets the coordinator verify quantities instead of trusting a summary.
        receipts = self.store.tool_receipts(task.id)
        candidate = (
            bind_read_claim_evidence(
                AgentResult.model_validate(parse_json(value)),
                snapshot,
                receipts,
                include_read_kinds=frozenset({"channel_summary"})
                if (task.role == "event_diagnosis" or task.strategy == "investigator-v1")
                and task.decision_policy == "llm-diagnosis-v1"
                else frozenset(),
            )
            if task.role == "operator_response" or task.decision_policy == "llm-diagnosis-v1"
            else value
        )
        return validate_result(
            candidate,
            task,
            snapshot,
            receipts,
            gateway.dependencies(),
        )

    @staticmethod
    def _intake_selection(
        task: AgentTask,
        snapshot: WindowSnapshot,
        name: str,
        arguments: dict[str, Any],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        # Guide sections 9 and 18: this explains application-owned intake choices.
        # It is audit metadata, not new model reasoning or another tool request.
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

    def _intake_call(
        self,
        task: AgentTask,
        snapshot: WindowSnapshot,
        name: str,
        arguments: dict[str, Any],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        identity = json.dumps(
            [task.id, snapshot.id, name, arguments, "required-intake-v1"], sort_keys=True
        )
        return {
            "id": str(uuid5(NAMESPACE_URL, identity)),
            "name": name,
            "args": arguments,
            "origin": "application_required_intake",
            "intake_context": self._intake_selection(task, snapshot, name, arguments, context),
        }

    @staticmethod
    def _dispatch_intake(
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

    def _required_intake(
        self,
        task: AgentTask,
        snapshot: WindowSnapshot,
        context: dict[str, Any],
        gateway: ToolGateway,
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
                call = self._intake_call(task, snapshot, name, arguments, context)
                call["intake_context"]["request_group"] = {
                    "number": target_index + 1,
                    "total": len(targets),
                }
                outputs.append(
                    self._dispatch_intake(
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
                call = self._intake_call(task, snapshot, "history.read", arguments, context)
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
                    self._dispatch_intake(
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
                {
                    ref
                    for claim_id in reviewed_claims
                    for ref in snapshot.claims[claim_id].evidence_ids
                }
            )
            for start in range(0, len(ids), 24):
                arguments = {**context["scope"], "ids": ids[start : start + 24]}
                call = self._intake_call(task, snapshot, "evidence.get", arguments, context)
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
                    self._dispatch_intake(
                        gateway,
                        call,
                        "Reviewed quality source read failed.",
                    )
                )
        return outputs, gateway.task

    def _specialists(
        self, task: AgentTask, snapshot: WindowSnapshot, *, reuse: bool = False
    ) -> list[AgentTask]:
        """Resolve checked dependencies, or the newest complete compatible pair for reuse."""
        fresh = task.automatic and self.store.get_replay(task.generation_id).pause_on_anomaly
        candidates = [
            t
            for t in self.store.list_tasks(task.generation_id)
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
            gateway = ToolGateway(self.store, candidate, snapshot, self.telemetry)
            dependencies = gateway.dependencies()
            try:
                for dependency in dependencies:
                    assert dependency.result is not None
                    validate_result(
                        dependency.result,
                        dependency,
                        snapshot,
                        self.store.tool_receipts(dependency.id),
                        ToolGateway(
                            self.store, dependency, snapshot, self.telemetry
                        ).dependencies(),
                    )
                assert candidate.result is not None
                validate_result(
                    candidate.result,
                    candidate,
                    snapshot,
                    self.store.tool_receipts(candidate.id),
                    dependencies,
                )
            except ValidationError:
                continue  # Incompatible cached contracts require fresh work, never a weaker check.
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
            bound_ids = self.store.reuse_task_ids(task.id)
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

    def _context(self, task: AgentTask, snapshot: WindowSnapshot, phase: str) -> dict[str, Any]:
        """Bind role instructions to rechecked dependencies, measurements and result schema."""
        investigator = task.strategy == "investigator-v1"
        scope = tool_scope(snapshot)
        candidates = self._specialists(task, snapshot)
        requires_location = question_requires_location(task.question)
        # Constrain the shape and permissible references without selecting the
        # model's physical finding. Current history-backed plans require diagnosis;
        # fresh automatic work can exclude reuse even when cached results exist.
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
                    if claim.kind in REGISTRY[task.role].claim_kinds
                    and abstention_claim_allowed(claim)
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
            self._initial_pressure_comparisons(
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
                read_evidence_reference(task.snapshot_id, self.store.tool_receipts(task.id))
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
                        for r in self.store.tool_receipts(t.id)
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
            "history_sensors": self._history_sensors(snapshot)
            if task.history_version
            and (task.role == "event_diagnosis" or investigator)
            and len(snapshot.quality.findings) <= 32 * BUDGET_MULTIPLIER
            else [],
            "network_pressure_table": self._network_pressure_table(snapshot)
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
            "pressure_summary_contract": (
                load_prompt("pressure-summary").content.removesuffix("\n")
            ),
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
            # Missing/invalid counts and actual measured patterns remain visible.
            for field in (
                "eligible_location",
                "usable_location",
                "inspection_interval_available",
                "requires_location",
            ):
                # Do not leak archived eligibility/location decisions into current reasoning.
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

    @staticmethod
    def _initial_pressure_comparisons(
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
            sensor.id
            for sensor in pack.sensors
            if (sensor.segment_id, sensor.station_id) in stations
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
        # Guide section 9: these are initial desk comparisons, not a localizer.
        # Current policy selects the full layout; sorted batches keep paired taps
        # together. The midpoint divides historical before/after periods and does
        # not estimate event onset. For S7 at end=120, batches are 24/24/24/24/16.
        # Paired-only results avoid cross-station matrices and keep station pairs together.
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

    @staticmethod
    def _network_pressure_table(snapshot: WindowSnapshot) -> dict[str, Any]:
        """Project all measured summaries; rounding is display compaction, not new evidence."""
        # This overview helps identify where to look, including quieter branches.
        # Its rounded display values are not replacements for exact evidence.get
        # bodies used by quantitative handoff and grounding. A zero-range trace
        # can matter even when the anomaly screen did not flag it.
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
            # Do not interchange this recent 5-second statistic with the channel
            # summary's recent_pressure_drop_bar (roughly 20 seconds) or the
            # conditional comparison median. Scope, baseline and usable counts
            # are part of what each number actually means; null is not zero.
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

    @staticmethod
    def _history_sensors(snapshot: WindowSnapshot) -> list[dict[str, Any]]:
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

    @staticmethod
    def _validation_contract(task: AgentTask, phase: str) -> dict[str, Any]:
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

    def _run_phase(
        self,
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
        gateway = self._gateway(task, snapshot)
        gateway.activity_span = activity_span

        critic = phase.startswith("critic-")
        reflection = phase.startswith("reflection")
        sources = (
            source_texts(
                candidate, snapshot, self.store.tool_receipts(task.id), task.knowledge_packet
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
                    self.store.tool_receipts(task.id),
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

        def rejection(
            error: Exception, repairs: int, retry: bool, value: str | None
        ) -> dict[str, Any]:
            current = self.store.get_task(task.id)
            diagnostic = {
                **validation_diagnostic(error),
                "phase": phase,
                "role": task.role,
                "attempt_id": self._attempt_id,
                "candidate_sha256": content_hash(value),
                "repair_requested": (
                    retry
                    and current.model_calls < self._model_limit(current)
                    and current.deadline > utc_now()
                ),
                "repair_attempt": repairs + 1,
            }
            diagnostic["rejection_id"] = "rejection-" + content_hash(diagnostic)
            self._harness_event(current, "validation.rejected", diagnostic)
            if diagnostic["repair_requested"]:
                self._harness_event(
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
            # There are two independent questions: does this response satisfy the
            # phase contract, and does the reviewer accept the author's prose?
            # A well-formed critic result requesting revision passes this validator
            # while publication stays blocked in _review_interpretation.
            current = self.store.get_task(task.id)
            with self.telemetry.span(
                "guardrail", {"task_id": task.id, "role": task.role, "phase": phase}
            ) as guardrail:
                contract = self._validation_contract(task, phase)
                guardrail.set_attribute("guardrail.goal", contract["contract"])
                guardrail.set_attribute("guardrail.procedure", contract["why_this_check"])
                guardrail.set_attribute("guardrail.validator.name", contract["validator"])
                guardrail.set_attribute(
                    "guardrail.authority.source",
                    contract["execution_authority"],
                )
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
                        result = self._accept(value, current, snapshot, gateway)
                        if candidate is not None:
                            validate_revision(candidate, result)
                        accepted = result
                except (ValueError, TypeError) as exc:
                    diagnostic = validation_diagnostic(exc)
                    code = diagnostic["code"]
                    guardrail.set_attribute("error.code", code)
                    guardrail.set_attribute("validation.status", "failed")
                    guardrail.update_name(
                        f"{ROLE_NAMES[task.role]} / {phase} check: failed ({code})"
                    )
                    repairs = output.get("repairs", 0)
                    repair_available = (
                        repairs < SCHEMA_REPAIR_LIMIT
                        and current.model_calls < self._model_limit(current)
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
                                **self._validation_contract(task, phase),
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
                    if isinstance(
                        identifier := json.loads(message.content).get("rejection_id"), str
                    )
                ]
                guardrail.set_attribute(
                    "langfuse.observation.output",
                    json.dumps(
                        {
                            "status": "passed",
                            **self._validation_contract(task, phase),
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
                                if isinstance(accepted, GroundingAssessment)
                                and candidate is not None
                                else {}
                            ),
                        }
                    ),
                )
                self._harness_event(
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

        # Guide section 14: a shared role name is not a conversation identity.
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
            and task.prompt_catalog_sha256 != self._prompt_catalog_sha256
        ):
            # Catalog drift must fail before new intake. Rewriting stored pins
            # would falsely attribute old evidence/work to new instructions.
            raise ValidationError(
                "prompt_catalog_changed",
                "Investigation is pinned to another prompt catalog; start a fresh investigation.",
            )
        prompt_asset = load_prompt(
            ("llm-critic" if task.decision_policy == "llm-diagnosis-v1" else "critic")
            if critic
            else "reflection"
            if reflection
            else self._prompt_name(task).removesuffix(".md")
        )
        prompt = prompt_asset.content
        context: dict[str, Any] = (
            self._context(task, snapshot, "answer" if reflection else phase)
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
                    "reflection_instruction": (
                        load_prompt("reflection").content.removesuffix("\n")
                    ),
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
            self._harness_event(
                task,
                "grounding.checks_reused",
                {
                    "phase": phase,
                    "paragraph_ids": sorted(retained_ids),
                    "basis": "identical unit and original source bytes; exact anchors revalidated",
                },
            )
        checkpoint = ConversationCheckpoint(self.checkpointer, thread_id)
        prior = checkpoint.state
        completed = bool(prior and ("parsed" in prior or "failure" in prior))
        base_model = None
        if completed:
            assert prior is not None
            prompt_limit = prior.get("harness", {}).get("policy", {}).get("prompt_limit", 144000)
        else:
            base_model = self.model_factory(task.role, task.mode)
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
            # This includes source-byte changes, even explanatory Python comments.
            # Preserve the old checkpoint; start a fresh investigation rather than
            # weakening compatibility checks or silently mixing implementations.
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
        self._harness_event(
            task,
            "harness.started",
            {
                "phase": phase,
                "attempt_id": self._attempt_id,
                **provenance,
                "historical_harness_known": True,
            },
        )
        if prior:
            output = prior
        else:
            if not critic and not reflection:
                # Intake is application policy, not a model-selected action.
                # It is performed only for a new answer conversation and already
                # has durable gateway receipts before being included in messages.
                intake, task = self._required_intake(task, snapshot, context, gateway)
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
                                "next_step": (
                                    "First answer-model turn with these completed receipts."
                                ),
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
        resumed: Any
        transport_repairs = output.get("transport_repairs", 0)
        transport_feedback: dict[str, str] | None = output.get("transport_feedback")
        while "parsed" not in output and "failure" not in output:
            message = output["messages"][-1]
            if isinstance(message, AIMessage) and not message.tool_calls:
                validate_reply(output, validate, rejection)
                checkpoint.save(output)
                continue
            request = (
                {
                    "kind": "tools",
                    "calls": message.tool_calls,
                    "selection_context": message.additional_kwargs.get("subsea.trace", {}),
                    "decision_summaries": message.additional_kwargs.get("decision_summaries", {}),
                    "parameter_summaries": message.additional_kwargs.get("parameter_summaries", {}),
                    "decision_source_references": message.additional_kwargs.get(
                        "decision_source_references", {}
                    ),
                }
                if isinstance(message, AIMessage)
                else {"kind": "model", "messages": output["messages"]}
            )
            remaining = (task.deadline - utc_now()).total_seconds()
            if remaining <= 0:
                raise ValidationError("deadline", "Root workflow elapsed-time bound exhausted.")
            if request["kind"] == "model":
                self._check_provider(task.generation_id, task.mode)
                assert task.lease_token is not None
                task = self.store.reserve_model_call(
                    task.id, task.lease_token, self._model_limit(task)
                )
                # Reserve before inference: failed calls/restarts never replenish the allowance.
                gateway.task = task
                receipts = self.store.tool_receipts(task.id)
                seen = {r["name"] for r in receipts if not r.get("error")}
                missing_reads = sorted(set(context["required_tools"]) - seen)
                remaining_turns = self._model_limit(task) - task.model_calls
                # Guide section 15: reserve the final response opportunity instead
                # of letting the model spend its last turn requesting more reads.
                # This constrains process/output shape, not the causal conclusion.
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
                    "new_tool_calls_available": self._tool_limit(task) - task.tool_calls,
                    "mandatory_reads_outstanding": missing_reads,
                    "final_schema_source": "BOUND_CONTEXT.result_schema",
                    "final_only": remaining_turns == 0
                    or task.tool_calls >= self._tool_limit(task)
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
                    and task.tool_calls < self._tool_limit(task)
                    else "final"
                    if not missing_reads
                    else "one_batch_of_all_independent_required_reads",
                    "review_scope": "Bounded health claims, not exhaustive pagination.",
                }
                if call_policy["final_only"]:
                    call_policy["preferred_action"] = "final"
                invocation_messages = [
                    *repair_model_messages(request["messages"]),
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
                    "attempt_id": self._attempt_id,
                    "role": task.role,
                    "phase": phase,
                    "transport_repair_attempt": transport_repairs,
                    "mode": task.mode,
                    "lease_token_hash": hashlib.sha256(
                        (task.lease_token or "").encode()
                    ).hexdigest(),
                    "prompt_hash": None,
                    "agent_trace_id": self._agent_trace.get("trace_id"),
                    "agent_span_id": self._agent_trace.get("span_id"),
                    "harness": {key: value for key, value in provenance.items() if key != "policy"},
                }
                model_error: Exception | None = None
                try:
                    schemas = [] if call_policy["final_only"] else self._schemas(task)
                    try:
                        # The exact serialized model view, not a template hash,
                        # defines this invocation's input identity. Consolidation
                        # and archival affect visibility but never alter receipts.
                        view = model_context(
                            invocation_messages, receipts, schemas, limit=prompt_limit
                        )
                    except ValidationError as exc:
                        rejection(exc, 0, False, None)
                        raise
                    invocation_messages = view.messages
                    metadata["prompt_hash"] = hashlib.sha256(view.prompt.encode()).hexdigest()
                    metadata["context"] = view.metadata()
                    self._event(task, "model.started", metadata)
                    if view.stage or view.consolidated_receipts:
                        self._harness_event(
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
                    with self.telemetry.span(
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
                            "harness.catalog.sha256": self._prompt_catalog_sha256,
                            "harness.investigation.catalog.known": (
                                task.prompt_catalog_sha256 is not None
                            ),
                            "harness.bound_schema.sha256": provenance["bound_schema_sha256"],
                            "harness.implementation.sha256": content_hash(
                                provenance["implementation"]
                            ),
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
                                        "Archived/consolidated lists and actual input "
                                        "show the model view."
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
                        requested_tools = list(
                            dict.fromkeys(
                                call["name"]
                                if call["name"]
                                in role_policy(task.role, task.decision_policy, task.strategy).tools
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
                        span.update_name(
                            f"Turn {task.model_calls}: {ROLE_NAMES[task.role]} / {action}"
                        )
                        span.set_attribute("model.repair_attempt", len(repair_feedback))
                        span.set_attribute("model.tool_count", len(response.tool_calls))
                        trace_context: dict[str, Any] = getattr(
                            self.telemetry,
                            "trace_metadata",
                            lambda: {},
                        )()
                        response.additional_kwargs["subsea.trace"] = {
                            "model_call_id": call_id,
                            "model_span_id": trace_context.get("span_id"),
                            "model_turn_index": task.model_calls,
                        }
                        decisions: dict[str, Any] = response.additional_kwargs.get(
                            "decision_summaries",
                            {},
                        )
                        decisions = decisions if isinstance(decisions, dict) else {}
                        parameters = response.additional_kwargs.get("parameter_summaries", {})
                        parameters = parameters if isinstance(parameters, dict) else {}
                        references = response.additional_kwargs.get(
                            "decision_source_references",
                            {},
                        )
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
                                        "source_references": references.get(
                                            tool_call["id"] or "", []
                                        ),
                                    },
                                ),
                            }
                            for tool_call in response.tool_calls
                        ]
                        span.set_attribute(
                            "model.selection.provenance",
                            "model_public"
                            if selections
                            and all(
                                item["decision_provenance"] == "model_public" for item in selections
                            )
                            else "observed_model_tool_request"
                            if selections
                            else "observed_response_and_application_routing",
                        )
                        span.set_attribute(
                            "model.selection.summary",
                            "\n".join(
                                f"{item['tool']}: "
                                + (
                                    item["decision_summary"]
                                    or "No public selection explanation was recorded."
                                )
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
                            "Dispatch requested tools through the gateway, "
                            "then call the model again."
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
                        for tool_call, selection in zip(
                            response.tool_calls,
                            selections,
                            strict=True,
                        ):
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
                                span.set_attribute(
                                    f"gen_ai.usage.{key}", response.usage_metadata[key]
                                )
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
                        if (
                            task.mode == "live"
                            and response.response_metadata.get("mode") == "scripted"
                        ):
                            raise ValidationError("mode_mismatch", "Scripted output is not live.")
                        if response.tool_calls and (remaining_turns == 0 or critic or reflection):
                            raise ValidationError(
                                "final_turn_reserved",
                                "This reply must be a structured final, not another tool request.",
                            )
                        for key, value in metadata.items():
                            if value is not None and isinstance(value, (str, bool, int, float)):
                                span.set_attribute(key, value)
                    resumed = response
                except Exception as exc:
                    model_error = exc
                    metadata["error"] = getattr(exc, "code", "model_failed")
                    metadata.update(getattr(exc, "metadata", {}))
                    if task.mode == "live" and metadata["error"] in {"proxy_auth", "proxy_quota"}:
                        self._provider_error = metadata["error"]
                    if metadata["error"] == "invalid_structured_output" and (
                        task.decision_policy == "llm-diagnosis-v1"
                    ):
                        # Envelope repair is separate from schema repair, but spends the same
                        # persisted model-call budget and deadline; auth/quota do not enter it.
                        transport_feedback = transport_diagnostic(
                            metadata.get("response_validation_stage")
                        )
                        retry = transport_repairs < SCHEMA_REPAIR_LIMIT and remaining_turns > 0
                        metadata["transport_retry_scheduled"] = retry
                        metadata["transport_repair_feedback"] = transport_feedback
                        self._harness_event(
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
                        with self.telemetry.span(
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
                                "Transport envelope / "
                                + ("repair requested" if retry else "rejected")
                            )
                        if retry:
                            transport_repairs += 1
                            output["transport_repairs"] = transport_repairs
                            output["transport_feedback"] = transport_feedback
                            continue
                    raise
                finally:
                    metadata["duration_ms"] = (time.monotonic() - started) * 1000
                    try:
                        record = getattr(self.store, "record_model_call", None)
                        if record is not None:
                            record(task.id, task.lease_token, call_id, metadata)
                        else:
                            self._event(task, "model.completed", metadata)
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
            else:
                # A batch saves model round trips but is dispatched serially here.
                # Model-provided reasons/parameters are audit context, not a source
                # of permission. Every call still passes independent gateway checks.
                selection_context = request.get("selection_context", {})
                decisions = request.get("decision_summaries", {})
                parameters = request.get("parameter_summaries", {})
                references = request.get("decision_source_references", {})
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
                    for call in request["calls"]
                ]
                task = gateway.task
                resumed = tool_messages(request["calls"], results)
            output["messages"].extend(resumed if isinstance(resumed, list) else [resumed])
            checkpoint.save(output)
        if output.get("failure"):
            raise ValidationError(
                output["failure"], "Structured output repair allowance exhausted."
            )
        if phase == "answer" and (
            task.role == "operator_response" or task.decision_policy == "llm-diagnosis-v1"
        ):
            final_message = output["messages"][-1]
            assert isinstance(final_message, AIMessage) and isinstance(final_message.content, str)
            authored = AgentResult.model_validate(parse_json(final_message.content))
            added = set(output["parsed"]["evidence_ids"]) - set(authored.evidence_ids)
            if added:
                self._event(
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

    def _review_interpretation(
        self,
        task: AgentTask,
        snapshot: WindowSnapshot,
        result: AgentResult,
    ) -> tuple[AgentResult, AgentTask]:
        """Review all prose units, allow bounded revisions, and withhold persistent rejection."""
        from subsea_copilot.grounding import review_material_hash

        # Guide section 16: the reviewer is a separate, tool-free model phase of
        # this coordinator task, not a fourth child or a human approval. Its model
        # may be the same as the author's; independence here is role/instruction
        # separation, not a guarantee of correct judgment or a different provider.
        rounds = []
        previous_result = None
        previous_assessment = None
        compact = task.decision_policy == "llm-diagnosis-v1"
        limit = FRESH_REFLECTION_LIMIT if compact else REFLECTION_LIMIT
        # Three author revisions permit four reviews; acceptance stops the loop immediately.
        for index in range(limit + 1):
            if result.interpretation is not None:
                # Draft events are intentionally visible as pending review. They
                # must never be treated as the final accepted publication channel.
                self._event(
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
            self._event(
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
            reviewed, task = self._run_phase(
                task,
                snapshot,
                f"critic-{index}",
                candidate=result,
                criticism=previous_assessment,
                previous_candidate=previous_result,
            )
            assessment = GroundingAssessment.model_validate(reviewed)
            sources = source_texts(
                result, snapshot, self.store.tool_receipts(task.id), task.knowledge_packet
            )
            rounds.append(
                GroundingRound(
                    candidate_hash=candidate_hash(result),
                    assessment=assessment,
                    material_hash=review_material_hash(task, result, sources) if compact else None,
                )
            )
            self._event(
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
                # Bind the accepted candidate and exact original sources. Final
                # publication and read-side exports recheck this identity instead
                # of trusting a detached "review passed" flag.
                task.interpretation_review = InterpretationReview(
                    rounds=rounds,
                    source_hash=content_hash({key: value for key, value in sources.items()}),
                    protocol="semantic-grounding-v2" if compact else "grounding-v1",
                )
                return result, task
            if index < limit:
                # The author patches rejected interpretation units only. Structural
                # fields and already-supported units cannot be changed to evade a
                # criticism; the revised candidate must pass a new review.
                previous_result, previous_assessment = result, assessment
                revised, task = self._run_phase(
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

    def _orchestrate(self, task: AgentTask, snapshot: WindowSnapshot) -> AgentTask | None:
        """Run fixed serial stages or reuse a checked pair; None is an atomic parent wait."""
        if task.strategy == "investigator-v1":
            if task.parent_id or task.role != "operator_response" or task.automatic:
                raise ValidationError("strategy_scope", "Investigator requires a manual root.")
            if task.plan and task.plan != ["answer"]:
                raise ValidationError("strategy_scope", "Investigator cannot delegate or reuse.")
            if not task.plan:
                task.plan = ["answer"]
                task = self._save(task)
            return task
        if not task.plan:
            reusable = self._specialists(task, snapshot, reuse=True)
            task.plan = ["reuse", "answer"] if reusable else ["quality", "diagnosis", "answer"]
            task = self._save(task)
            self._harness_event(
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
            if not self.store.reuse_task_ids(task.id):
                selected = self._specialists(task, snapshot, reuse=True)
                if not selected:
                    raise ValidationError("reuse", "No complete compatible specialist pair.")
                assert task.lease_token is not None
                self.store.authorize_reuse(
                    task.id, [item.id for item in selected], task.lease_token
                )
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
            existing = self._optional_task(identifier)
            if existing is not None:
                if (
                    existing.parent_id != task.id
                    or existing.role != role
                    or existing.snapshot_id != snapshot.id
                ):
                    raise ValidationError("child_conflict", "Durable child identity changed scope.")
                if existing.state in {"FAILED", "CANCELLED"}:
                    # Preserve failure rather than synthesizing a success-shaped
                    # answer from whichever other specialist happened to finish.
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
                    gateway = ToolGateway(self.store, existing, snapshot, self.telemetry)
                    validate_result(
                        existing.result,
                        existing,
                        snapshot,
                        self.store.tool_receipts(existing.id),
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
            with self.telemetry.span(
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
                self.store.create_child(child, index, plan_revision=1, lease_token=task.lease_token)
                handoff.set_attribute("outcome", "WAITING_ON_CHILD")
                handoff.set_attribute(
                    "langfuse.observation.output",
                    json.dumps(
                        {
                            "child_task_id": child.id,
                            "child_state": "QUEUED",
                            "parent_state": self.store.get_task(task.id).state,
                            "resume_condition": (
                                "Child reaches a compatible, validated terminal result."
                            ),
                        }
                    ),
                )
            parent = self.store.get_task(task.id)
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

    def run_once(self) -> bool:
        """Claim one task; execute, wait or finalize only while its worker lease remains valid."""
        # Guide sections 14 and 18: one invocation is a worker attempt, not the
        # whole investigation. Waiting releases business progress back to Store;
        # later attempts/trace spans can resume the same root and conversations.
        self.completed_task = None
        task = self._claim_task()
        if task is None:
            return False
        with self._maintain_task_lease(task):
            return self._run_claimed(task)

    def _run_claimed(self, task: AgentTask) -> bool:
        try:
            assert task.lease_token is not None
            begin_attempt = getattr(self.store, "begin_attempt", None)
            self._attempt_id = (
                begin_attempt(task.id, task.lease_token) if begin_attempt else uuid4().hex
            )
            latest_trace = getattr(self.store, "latest_task_trace", lambda task_id: None)
            first_trace = getattr(self.store, "first_task_trace", lambda task_id: None)
            investigation_trace = first_trace(task.root_id)
            unified = investigation_trace is None or (
                investigation_trace.get("trace_layout") == "investigation-v1"
            )
            parent_trace = None
            if unified and investigation_trace:
                parent_trace = (
                    latest_trace(task.parent_id) if task.parent_id else investigation_trace
                )
                if not parent_trace or parent_trace.get("trace_id") != investigation_trace.get(
                    "trace_id"
                ):
                    raise ValidationError(
                        "trace_context", "Investigation handoff context mismatch."
                    )
            elif unified and task.parent_id:
                raise ValidationError("trace_context", "Investigation root context is missing.")
            linked = (
                latest_trace(task.id)
                or (latest_trace(task.parent_id) if task.parent_id else None)
                or {}
            )
            with self.telemetry.span(
                "agent.investigation" if unified and parent_trace is None else f"agent.{task.role}",
                {
                    "task_id": task.id,
                    "root_id": task.root_id,
                    "parent_id": task.parent_id or "",
                    "tenant_id": task.tenant_id,
                    "site_id": task.site_id,
                    "replay_generation_id": task.generation_id,
                    "episode_id": task.episode_id or "",
                    "snapshot_id": task.snapshot_id,
                    "role": task.role,
                    "mode": task.mode,
                    "attempt_id": self._attempt_id,
                    "linked_trace_id": linked.get("trace_id", ""),
                    "linked_span_id": linked.get("span_id", ""),
                    **(
                        {"langfuse.trace.name": f"Subsea check {task.root_id[:8]} / {task.mode}"}
                        if parent_trace is None
                        else {}
                    ),
                },
                root=parent_trace is None,
                parent=parent_trace,
            ) as agent_span:
                trace_metadata: dict[str, Any] = getattr(
                    self.telemetry, "trace_metadata", lambda: {}
                )()
                if unified:
                    trace_metadata["trace_layout"] = "investigation-v1"
                self._agent_trace = trace_metadata
                self._event(
                    task,
                    "task.started",
                    {
                        "role": task.role,
                        "mode": task.mode,
                        "attempt_id": self._attempt_id,
                        **trace_metadata,
                    },
                )
                snapshot = self.store.get_window(task.snapshot_id)
                if snapshot is None:
                    raise ValidationError("snapshot", "Pinned snapshot unavailable.")
                if task.decision_policy == "llm-diagnosis-v1":
                    snapshot = measurement_snapshot(snapshot)
                if task.deadline <= utc_now():
                    raise ValidationError("deadline", "Root workflow deadline exhausted.")
                if (
                    task.prompt_catalog_sha256 is not None
                    and task.prompt_catalog_sha256 != self._prompt_catalog_sha256
                ):
                    raise ValidationError(
                        "prompt_catalog_changed",
                        "Investigation is pinned to another prompt catalog; start a fresh one.",
                    )
                role_goal = {
                    "sensor_quality": "Assess reading availability and quality; "
                    "do not diagnose a physical leak or clear every sensor.",
                    "event_diagnosis": "Compare pressure, instrument dependencies "
                    "and operating records to assess competing causes.",
                    "operator_response": "Run the fixed specialist stages, "
                    "synthesize checked evidence and answer the engineer.",
                }[task.role]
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
                            "model_call_limit": self._model_limit(task),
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
                                "required_read_names": sorted(
                                    role_policy(
                                        task.role,
                                        task.decision_policy,
                                        task.strategy,
                                    ).required
                                ),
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
                                "answer_check": self._validation_contract(task, "answer"),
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
                if task.role == "operator_response":
                    coordinator_id = task.id
                    orchestrated = self._orchestrate(task, snapshot)
                    if orchestrated is None:
                        coordinator = self.store.get_task(coordinator_id)
                        agent_span.set_attribute("outcome", coordinator.state)
                        agent_span.set_attribute(
                            "agent.next_step",
                            "Wait for the prerequisite specialist, then resume this coordinator.",
                        )
                        agent_span.set_attribute(
                            "langfuse.observation.output",
                            json.dumps(
                                {
                                    "state": coordinator.state,
                                    "plan": coordinator.plan,
                                    "handoffs": [
                                        {
                                            "task_id": child.id,
                                            "role": child.role,
                                            "state": child.state,
                                        }
                                        for child in self.store.list_tasks(
                                            coordinator.generation_id
                                        )
                                        if child.parent_id == coordinator.id
                                    ],
                                }
                            ),
                        )
                        return True
                    task = orchestrated
                parsed, task = self._run_phase(task, snapshot, "answer", activity_span=agent_span)
                result = AgentResult.model_validate(parsed)
                if task.role == "operator_response" and task.response_protocol == "engineer-v2":
                    try:
                        result, task = self._review_interpretation(task, snapshot, result)
                    except ValidationError as exc:
                        if exc.code == "grounding_rejected" and exc.details:
                            failure_output = json.dumps(
                                {
                                    "state": "FAILED",
                                    "error_code": exc.code,
                                    "failed_role": "grounding_reviewer",
                                    **exc.details,
                                    "accepted_result": None,
                                }
                            )
                            agent_span.set_attribute("failure.phase", str(exc.details["phase"]))
                            agent_span.set_attribute(
                                "langfuse.observation.output",
                                failure_output,
                            )
                            agent_span.set_attribute("langfuse.trace.output", failure_output)
                        raise
                task.result = result
                task.answer = render_result(result, task, snapshot)
                if result.investigation is not None:
                    from subsea_copilot.investigation import render_investigation

                    sources = [task]
                    if task.role == "operator_response" and task.strategy != "investigator-v1":
                        sources = [
                            child
                            for child in self._gateway(task, snapshot).dependencies()
                            if child.role == "event_diagnosis"
                        ]
                    history_receipts = [
                        receipt
                        for source in sources
                        for receipt in self.store.tool_receipts(source.id)
                    ]
                    task.answer += "\n" + render_investigation(
                        result.investigation, history_receipts
                    )
                if result.interpretation is not None:
                    from subsea_copilot.interpretation import render_interpretation

                    task.answer = (
                        render_interpretation(result.interpretation, task)
                        + "\n\nCHECKED EVIDENCE\n"
                        + task.answer
                    )
                # An evidence-based abstention is a valid terminal outcome, unlike
                # FAILED execution. Neither outcome grants physical confirmation,
                # dispatch authority, repair permission or safety clearance.
                task.state = "SUCCEEDED" if result.outcome == "supported" else "ABSTAINED"
                if task.deadline <= utc_now():
                    raise ValidationError("deadline", "Report completion exceeded root deadline.")
                if task.response_protocol == "engineer-v2":
                    # Recheck the accepted review against the final result before publication.
                    # This catches a candidate/source mismatch after review. The
                    # fenced save below also rejects expired/replaced ownership;
                    # a completed remote inference cannot override a stale lease.
                    self._accept(
                        result.model_dump_json(), task, snapshot, self._gateway(task, snapshot)
                    )
                task = self._save(task)
                recipient = "engineer"
                if task.parent_id:
                    parent = self.store.get_task(task.parent_id)
                    recipient = (
                        "event_diagnosis"
                        if task.role == "sensor_quality" and "diagnosis" in parent.plan
                        else parent.role
                    )
                self._event(
                    task,
                    "answer.checked",
                    {
                        "state": task.state,
                        "mode": task.mode,
                        "claim_refs": result.claim_refs,
                        "agent": ROLE_NAMES[task.role],
                        "role": task.role,
                        "public_output": task.answer,
                        "to_role": recipient,
                    },
                )
                agent_span.set_attribute("outcome", task.state)
                agent_span.set_attribute(
                    "agent.result.summary",
                    f"Saved {task.state} result after validation; return it to {recipient}. "
                    "Completion is not physical confirmation or exhaustive sensor review.",
                )
                agent_span.set_attribute("agent.next_step", f"Return the result to {recipient}.")
                agent_span.set_attribute(
                    "langfuse.observation.output",
                    json.dumps(
                        {
                            "state": task.state,
                            "execution_summary": {
                                "why_finished": (
                                    "The answer phase produced a validated result, not a "
                                    "pending tool request. Save this role's supported result "
                                    "or explicit abstention; completion is not proof of "
                                    "exhaustive evidence or physical confirmation."
                                ),
                                "model_calls_total": task.model_calls,
                                "tool_calls_total": task.tool_calls,
                                "next_recipient": recipient,
                                "why_this_recipient": (
                                    "Quality is a prerequisite for the parent's diagnosis "
                                    "step; diagnosis must revalidate this compatible handoff."
                                    if recipient == "event_diagnosis"
                                    else "Return the specialist result to its parent for synthesis."
                                    if task.parent_id
                                    else "Return the accepted coordinator result to the engineer."
                                ),
                                "submission_is_not_validation": True,
                            },
                            "accepted_result": result.model_dump(mode="json"),
                            "public_output": task.answer,
                            "to_role": recipient,
                            "model_calls": task.model_calls,
                            "tool_calls": task.tool_calls,
                        }
                    ),
                )
                if task.role == "operator_response":
                    agent_span.set_attribute(
                        "langfuse.trace.output",
                        json.dumps(
                            {
                                "state": task.state,
                                "accepted_result": result.model_dump(mode="json"),
                                "public_output": task.answer,
                            }
                        ),
                    )
                self.completed_task = task
        except Exception as exc:
            code = getattr(exc, "code", "runtime_failed")
            if isinstance(exc, psycopg.errors.UndefinedTable):
                code = "checkpoint_uninitialized"
            elif isinstance(exc, psycopg.Error):
                code = "database_error"
            frames = traceback.extract_tb(exc.__traceback__)
            origin = frames[-1] if frames else None
            diagnostic = {
                "error_code": code,
                "error_type": type(exc).__name__,
                "sqlstate": getattr(exc, "sqlstate", None),
                "origin": f"{Path(origin.filename).name}:{origin.lineno}" if origin else None,
                "attempt_id": self._attempt_id,
            }
            if code in {"grounding_rejected", "child_failed"} and (
                isinstance(exc, ValidationError) and exc.details
            ):
                diagnostic.update(exc.details)
            self._last_error = diagnostic
            LOGGER.error(
                "Agent execution failed task_id=%s diagnostic=%s",
                task.id if task else None,
                diagnostic,
            )
            # Never publish under an expired/replaced worker lease.
            if task is not None:
                current = self._optional_task(task.id)
                if (
                    current is not None
                    and current.state
                    not in {
                        "SUCCEEDED",
                        "ABSTAINED",
                        "FAILED",
                        "CANCELLED",
                    }
                    and current.lease_token == task.lease_token
                ):
                    current.state = "FAILED"
                    current.error_code = code
                    current.error_message = (
                        f"{type(exc).__name__}: {code}; no agent result accepted."
                    )
                    if code == "child_failed" and isinstance(exc, ValidationError) and exc.details:
                        current.error_message = f"{exc} Report withheld."
                    if code == "grounding_rejected" and isinstance(exc, ValidationError):
                        checks = (exc.details or {}).get("rejected_checks", [])
                        if isinstance(checks, list):
                            reasons = [
                                str(check["reason"])
                                for check in checks
                                if isinstance(check, dict) and "reason" in check
                            ]
                            current.error_message = (
                                f"Grounding Reviewer rejected round "
                                f"{(exc.details or {}).get('review_round', 'unknown')}: "
                                f"{'; '.join(reasons) or str(exc)} Report withheld."
                            )
                    try:
                        current = self._save(current)
                    except Exception as save_error:
                        reason = getattr(save_error, "reason", getattr(save_error, "code", None))
                        if reason not in {"stale_lease", "version_conflict", "stale_version"}:
                            LOGGER.error(
                                "Failure finalization rejected task_id=%s error_type=%s",
                                task.id,
                                type(save_error).__name__,
                            )
                            raise
                        LOGGER.warning(
                            "Failure finalization fenced task_id=%s reason=%s", task.id, reason
                        )
                    else:
                        self._event(current, "agent.failed", diagnostic)
        return True
