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

import json
import logging
import threading
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid4, uuid5

import psycopg
from langchain_core.language_models import BaseChatModel
from langgraph.checkpoint.base import BaseCheckpointSaver

from subsea_copilot.agent_evidence import measurement_snapshot
from subsea_copilot.budgets import (
    BUDGET_MULTIPLIER,
    ROOT_DEADLINE_SECONDS,
    TASK_LEASE_SECONDS,
)
from subsea_copilot.contracts import (
    AgentResult,
    AgentRole,
    AgentTask,
    GroundingAssessment,
    InvestigationStrategy,
    Mode,
    ReplaySession,
    WindowSnapshot,
    content_hash,
    utc_now,
)
from subsea_copilot.knowledge import KnowledgePacket, load_knowledge, select_knowledge
from subsea_copilot.prompts import prompt_manifest_sha256
from subsea_copilot.public_activity import ROLE_NAMES
from subsea_copilot.runtime.gateway import ToolGateway
from subsea_copilot.runtime.registry import REGISTRY, role_policy, tool_schemas, tool_scope
from subsea_copilot.runtime.workflow_context import (
    build_phase_context,
    history_sensors,
    initial_pressure_comparisons,
    network_pressure_table,
    validation_contract,
)
from subsea_copilot.runtime.workflow_intake import (
    dispatch_intake,
    intake_call,
    intake_selection,
    run_required_intake,
)
from subsea_copilot.runtime.workflow_phase import run_phase
from subsea_copilot.runtime.workflow_review import (
    orchestrate_specialists,
    resolve_specialists,
    review_interpretation,
)
from subsea_copilot.store import Conflict, StoreError
from subsea_copilot.validation import (
    ValidationError,
    bind_read_claim_evidence,
    parse_json,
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

__all__ = [
    "AgentService",
    "LOGGER",
    "PROMPT_NAMES",
    "TASK_LEASE_SECONDS",
    "build_phase_context",
    "dispatch_intake",
    "history_sensors",
    "initial_pressure_comparisons",
    "intake_call",
    "intake_selection",
    "network_pressure_table",
    "orchestrate_specialists",
    "resolve_specialists",
    "review_interpretation",
    "run_phase",
    "run_required_intake",
    "validation_contract",
]


class AgentService:
    """Execute leased stages, checkpointed conversations and checked public reports."""

    # Architecture: docs/AGENT_ARCHITECTURE.md#three-roles-in-order
    # Read the implementation in this order:
    #   submit_question -> _orchestrate -> _context/_required_intake -> _run_phase
    #   -> _accept -> _review_interpretation -> final fenced save in run_once.
    # Store owns durable work/allowance; checkpoints are passive message bookmarks;
    # ToolGateway owns read authority; the adapter owns bounded inference.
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
                    history_rows = [
                        {**row, "scenarios": [session.scenario]} for row in history_rows
                    ]
                history_version = self.store.install_history(history_rows)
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
        return intake_selection(task, snapshot, name, arguments, context)

    def _intake_call(
        self,
        task: AgentTask,
        snapshot: WindowSnapshot,
        name: str,
        arguments: dict[str, Any],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        return intake_call(
            task, snapshot, name, arguments, context, selection_fn=self._intake_selection
        )

    @staticmethod
    def _dispatch_intake(
        gateway: ToolGateway,
        call: dict[str, Any],
        failure_message: str,
    ) -> dict[str, Any]:
        return dispatch_intake(gateway, call, failure_message)

    def _required_intake(
        self,
        task: AgentTask,
        snapshot: WindowSnapshot,
        context: dict[str, Any],
        gateway: ToolGateway,
    ) -> tuple[list[dict[str, Any]], AgentTask]:
        return run_required_intake(
            task,
            snapshot,
            context,
            gateway,
            intake_call_fn=self._intake_call,
            dispatch_fn=self._dispatch_intake,
        )

    def _specialists(
        self, task: AgentTask, snapshot: WindowSnapshot, *, reuse: bool = False
    ) -> list[AgentTask]:
        return resolve_specialists(self.store, self.telemetry, task, snapshot, reuse=reuse)

    def _context(self, task: AgentTask, snapshot: WindowSnapshot, phase: str) -> dict[str, Any]:
        candidates = self._specialists(task, snapshot)
        return build_phase_context(self.store, task, snapshot, phase, candidates)

    @staticmethod
    def _initial_pressure_comparisons(
        snapshot: WindowSnapshot,
        *,
        measurements_only: bool = False,
    ) -> list[dict[str, Any]]:
        return initial_pressure_comparisons(snapshot, measurements_only=measurements_only)

    @staticmethod
    def _network_pressure_table(snapshot: WindowSnapshot) -> dict[str, Any]:
        return network_pressure_table(snapshot)

    @staticmethod
    def _history_sensors(snapshot: WindowSnapshot) -> list[dict[str, Any]]:
        return history_sensors(snapshot)

    @staticmethod
    def _validation_contract(task: AgentTask, phase: str) -> dict[str, Any]:
        return validation_contract(task, phase)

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
        return run_phase(
            self,
            task,
            snapshot,
            phase,
            candidate=candidate,
            criticism=criticism,
            previous_candidate=previous_candidate,
            activity_span=activity_span,
        )

    def _review_interpretation(
        self,
        task: AgentTask,
        snapshot: WindowSnapshot,
        result: AgentResult,
    ) -> tuple[AgentResult, AgentTask]:
        return review_interpretation(self, task, snapshot, result)

    def _orchestrate(self, task: AgentTask, snapshot: WindowSnapshot) -> AgentTask | None:
        return orchestrate_specialists(self, task, snapshot)

    def run_once(self) -> bool:
        """Claim one task; execute, wait or finalize only while its worker lease remains valid."""
        self.completed_task = None
        task = self._claim_task()
        if task is None:
            return False
        with self._maintain_task_lease(task):
            return self._run_claimed(task)

    def _render_answer(self, task: AgentTask, snapshot: WindowSnapshot, result: AgentResult) -> str:
        answer = render_result(result, task, snapshot)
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
                receipt for source in sources for receipt in self.store.tool_receipts(source.id)
            ]
            answer += "\n" + render_investigation(result.investigation, history_receipts)
        if result.interpretation is not None:
            from subsea_copilot.interpretation import render_interpretation

            answer = (
                render_interpretation(result.interpretation, task)
                + "\n\nCHECKED EVIDENCE\n"
                + answer
            )
        return answer

    def _finalize_failure(self, task: AgentTask, exc: Exception) -> None:
        code = getattr(exc, "code", "runtime_failed")
        if isinstance(exc, psycopg.errors.UndefinedTable):
            code = "checkpoint_uninitialized"
        elif isinstance(exc, psycopg.Error):
            code = "database_error"
        frames = traceback.extract_tb(exc.__traceback__)
        origin = frames[-1] if frames else None
        diagnostic: dict[str, Any] = {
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
        LOGGER.error("Agent execution failed task_id=%s diagnostic=%s", task.id, diagnostic)
        # Never publish under an expired/replaced worker lease.
        current = self._optional_task(task.id)
        if (
            current is not None
            and current.state not in {"SUCCEEDED", "ABSTAINED", "FAILED", "CANCELLED"}
            and current.lease_token == task.lease_token
        ):
            current.state = "FAILED"
            current.error_code = code
            current.error_message = f"{type(exc).__name__}: {code}; no agent result accepted."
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
                LOGGER.warning("Failure finalization fenced task_id=%s reason=%s", task.id, reason)
            else:
                self._event(current, "agent.failed", diagnostic)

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
                            agent_span.set_attribute("langfuse.observation.output", failure_output)
                            agent_span.set_attribute("langfuse.trace.output", failure_output)
                        raise
                task.result = result
                task.answer = self._render_answer(task, snapshot, result)
                task.state = "SUCCEEDED" if result.outcome == "supported" else "ABSTAINED"
                if task.deadline <= utc_now():
                    raise ValidationError("deadline", "Report completion exceeded root deadline.")
                if task.response_protocol == "engineer-v2":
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
            self._finalize_failure(task, exc)
        return True
