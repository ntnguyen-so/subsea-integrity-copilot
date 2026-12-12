"""Event streams, UI projections, budget reservations, attempts, and call receipts."""

from __future__ import annotations

import json
from typing import Any

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
from pydantic import JsonValue

from ..contracts import (
    TOOL_RESULT_MAX_BYTES,
    AgentTask,
    ConsoleEvent,
    ReplaySession,
    WindowSnapshot,
)
from .errors import BudgetExceeded, Conflict, NotFound
from .tasks import TaskStoreMixin


class ReceiptStoreMixin(TaskStoreMixin):
    """Append-only event log, projections, call reservations, and idempotent receipts."""

    def events(self, generation_id: str, after: int = 0, limit: int = 100) -> list[ConsoleEvent]:
        with self._tx(read=True) as conn:
            self._get(conn, "replays", generation_id, ReplaySession)
            return [
                ConsoleEvent.model_validate(row)
                for row in conn.execute(
                    "SELECT * FROM subsea.events WHERE generation_id=%s AND id>%s "
                    "ORDER BY id LIMIT %s",
                    (generation_id, after, max(0, min(limit, 1000))),
                )
            ]

    def publish_event(
        self,
        generation_id: str,
        type: str,
        payload: dict[str, JsonValue],
        snapshot_id: str | None = None,
        task_id: str | None = None,
        simulated_seconds: float | None = None,
    ) -> ConsoleEvent:
        with self._tx() as conn:
            self._generation(conn, generation_id)
            return self._event(
                conn, generation_id, type, payload, snapshot_id, task_id, simulated_seconds
            )

    def record_task_event(
        self, task_id: str, lease_token: str, type: str, payload: dict[str, JsonValue]
    ) -> ConsoleEvent:
        if type not in {
            "validation.rejected",
            "validation.repair_requested",
            "validation.passed",
            "harness.started",
            "model.context_compacted",
            "tool.rejected",
            "grounding.checks_reused",
            "workflow.routed",
        }:
            raise ValueError("Unsupported harness event type.")
        with self._tx(token=lease_token) as conn:
            task = self._get(conn, "tasks", task_id, AgentTask)
            self._generation(conn, task.generation_id)
            self._live_task(conn, task_id, lease_token)
            return self._event(conn, task.generation_id, type, payload, task.snapshot_id, task.id)

    def task_harness_events(self, task_id: str) -> list[ConsoleEvent]:
        with self._tx(read=True) as conn:
            self._get(conn, "tasks", task_id, AgentTask)
            return [
                ConsoleEvent.model_validate(row)
                for row in conn.execute(
                    "SELECT * FROM subsea.events WHERE task_id=%s AND type=ANY(%s) "
                    "ORDER BY id LIMIT 1000",
                    (
                        task_id,
                        [
                            "harness.started",
                            "workflow.routed",
                            "model.started",
                            "model.context_compacted",
                            "grounding.checks_reused",
                            "validation.rejected",
                            "validation.repair_requested",
                            "validation.passed",
                            "tool.rejected",
                        ],
                    ),
                )
            ]

    def public_agent_activity(self, task_id: str) -> list[ConsoleEvent]:
        kinds = [
            "agent.check_started",
            "agent.check_completed",
            "agent.handoff_requested",
            "agent.draft",
            "agent.review_requested",
            "answer.checked",
            "answer.critique",
        ]
        with self._tx(read=True) as conn:
            task = self._get(conn, "tasks", task_id, AgentTask)
            return [
                ConsoleEvent.model_validate(row)
                for row in conn.execute(
                    "SELECT * FROM subsea.events WHERE generation_id=%s AND type=ANY(%s) "
                    "AND task_id IN (SELECT id FROM subsea.tasks WHERE root_id=%s) "
                    "ORDER BY id LIMIT 500",
                    (task.generation_id, kinds, task.root_id),
                )
            ]

    def newest_event_id(self, generation_id: str) -> int:
        with self._tx(read=True) as conn:
            self._get(conn, "replays", generation_id, ReplaySession)
            row = conn.execute(
                "SELECT coalesce(max(id),0) AS id FROM subsea.events WHERE generation_id=%s",
                (generation_id,),
            ).fetchone()
            assert row
            return int(row["id"])

    def get_projection(self, generation_id: str) -> dict[str, JsonValue]:
        """Read UI state and its resume cursor in one repeatable-read database snapshot."""
        with self._tx(read=True, repeatable=True) as conn:
            replay = self._get(conn, "replays", generation_id, ReplaySession)
            latest = (
                self._get(conn, "windows", replay.latest_window_id, WindowSnapshot)
                if replay.latest_window_id
                else None
            )
            episodes = conn.execute(
                "SELECT payload FROM subsea.episodes WHERE generation_id=%s ORDER BY id",
                (generation_id,),
            ).fetchall()
            tasks = conn.execute(
                "SELECT payload FROM subsea.tasks WHERE generation_id=%s ORDER BY created_at,id",
                (generation_id,),
            ).fetchall()
            cursor = conn.execute(
                "SELECT coalesce(max(id),0) AS id FROM subsea.events WHERE generation_id=%s",
                (generation_id,),
            ).fetchone()
            assert cursor
            return {
                "replay": replay.model_dump(mode="json"),
                "latest_window": latest.model_dump(mode="json") if latest else None,
                "episodes": [row["payload"] for row in episodes],
                "tasks": [row["payload"] for row in tasks],
                "cursor": int(cursor["id"]),
            }

    def _reserve(self, task_id: str, lease_token: str, role_limit: int, field: str) -> AgentTask:
        """Persist a call reservation before execution; failed work still consumes its allowance."""
        # Guide section 15: reserve before the external effect. A failed provider
        # response or crash cannot restore allowance on restart. This is bounded
        # spending, not an exactly-once transaction with the external provider.
        with self._tx(token=lease_token) as conn:
            initial = self._get(conn, "tasks", task_id, AgentTask)
            self._generation(conn, initial.generation_id)
            task = self._live_task(conn, task_id, lease_token)
            if getattr(task, field) >= role_limit:
                raise BudgetExceeded()
            return self._update_task(
                conn,
                task.model_copy(
                    update={
                        field: getattr(task, field) + 1,
                    }
                ),
            )

    def reserve_model_call(self, task_id: str, lease_token: str, role_limit: int) -> AgentTask:
        return self._reserve(task_id, lease_token, role_limit, "model_calls")

    def reserve_tool_call(self, task_id: str, lease_token: str, role_limit: int) -> AgentTask:
        return self._reserve(task_id, lease_token, role_limit, "tool_calls")

    def begin_attempt(self, task_id: str, lease_token: str) -> str:
        with self._tx(read=True) as conn:
            self._live_task_read(conn, task_id, lease_token)
            row = conn.execute(
                "SELECT id FROM subsea.attempts WHERE task_id=%s AND lease_token=%s",
                (task_id, lease_token),
            ).fetchone()
            if not row:
                raise NotFound("attempt: not found in active scope")
            return str(row["id"])

    def _live_task_read(
        self, conn: psycopg.Connection[dict[str, Any]], task_id: str, token: str
    ) -> AgentTask:
        task = self._get(conn, "tasks", task_id, AgentTask)
        now = conn.execute("SELECT clock_timestamp() AS now").fetchone()
        assert now
        if (
            task.lease_token != token
            or task.state != "RUNNING"
            or not task.lease_expires_at
            or task.lease_expires_at <= now["now"]
            or task.deadline <= now["now"]
        ):
            raise Conflict("stale_lease")
        return task

    def _receipt(
        self,
        task_id: str,
        call_id: str,
        data: dict[str, JsonValue],
        lease_token: str | None,
        table: str,
        event_type: str,
    ) -> None:
        """Append an idempotent execution receipt only for a reserved call under a live lease."""
        # Guide section 10: a receipt binds task + call ID to the exact outcome.
        # Reusing the ID with different data is a conflict, not an update. The
        # reservation check also prevents manufacturing "successful reads" without
        # spending authorized work. Auth/quota failures become durable health state.
        if not call_id or len(call_id) > 200:
            raise ValueError("A bounded call identity is required")
        with self._tx(token=lease_token) as conn:
            task = self._get(conn, "tasks", task_id, AgentTask)
            self._generation(conn, task.generation_id)
            task = self._live_task(conn, task_id, lease_token)
            existing = conn.execute(
                sql.SQL("SELECT payload FROM subsea.{} WHERE task_id=%s AND call_id=%s").format(
                    sql.Identifier(table)
                ),
                (task_id, call_id),
            ).fetchone()
            if existing:
                if existing["payload"] != data:
                    raise Conflict("idempotency_conflict")
                return
            count = conn.execute(
                sql.SQL("SELECT count(*) AS n FROM subsea.{} WHERE task_id=%s").format(
                    sql.Identifier(table)
                ),
                (task_id,),
            ).fetchone()
            assert count
            budget = task.tool_calls if table == "tool_receipts" else task.model_calls
            if int(count["n"]) >= budget:
                raise Conflict("call_not_reserved")
            conn.execute(
                sql.SQL(
                    "INSERT INTO subsea.{} "
                    "(tenant_id,site_id,task_id,call_id,lease_token,payload) "
                    "VALUES (%s,%s,%s,%s,%s,%s)"
                ).format(sql.Identifier(table)),
                (self.tenant_id, self.site_id, task_id, call_id, lease_token, Jsonb(data)),
            )
            self._event(
                conn,
                task.generation_id,
                event_type,
                {
                    "call_id": call_id,
                    "task_id": task_id,
                    "error": data.get("error"),
                    **(
                        {"phase": data.get("phase"), "role": task.role}
                        if table == "model_receipts"
                        else {"tool": data.get("name")}
                    ),
                },
                task_id=task_id,
                snapshot_id=task.snapshot_id,
            )
            if table == "model_receipts":
                code = data.get("error_code") or data.get("error")
                if isinstance(code, str) and code in {"proxy_auth", "proxy_quota"}:
                    conn.execute(
                        "SELECT subsea.mark_provider_failure(%s,%s,%s)",
                        (task_id, lease_token, code),
                    )

    def record_tool_call(
        self,
        task_id: str,
        call_id: str,
        name: str,
        arguments: dict[str, JsonValue],
        result: dict[str, JsonValue] | None,
        error: str | None = None,
        *,
        lease_token: str | None = None,
        diagnostic: dict[str, JsonValue] | None = None,
    ) -> None:
        if result is not None and len(json.dumps(result).encode("utf-8")) > TOOL_RESULT_MAX_BYTES:
            raise Conflict("tool_payload_too_large")
        self._receipt(
            task_id,
            call_id,
            {
                "call_id": call_id,
                "name": name,
                "arguments": arguments,
                "result": result,
                "error": error,
                **({"diagnostic": diagnostic} if diagnostic is not None else {}),
            },
            lease_token,
            "tool_receipts",
            "tool.completed",
        )

    def tool_receipts(self, task_id: str) -> list[dict[str, JsonValue]]:
        with self._tx(read=True) as conn:
            self._get(conn, "tasks", task_id, AgentTask)
            return [
                row["payload"]
                for row in conn.execute(
                    "SELECT payload FROM subsea.tool_receipts WHERE task_id=%s ORDER BY call_id",
                    (task_id,),
                )
            ]

    def record_model_call(
        self, task_id: str, lease_token: str, call_id: str, metadata: dict[str, JsonValue]
    ) -> None:
        self._receipt(task_id, call_id, metadata, lease_token, "model_receipts", "model.completed")

    def list_model_calls(self, task_id: str) -> list[dict[str, JsonValue]]:
        with self._tx(read=True) as conn:
            self._get(conn, "tasks", task_id, AgentTask)
            return [
                row["payload"]
                for row in conn.execute(
                    "SELECT payload FROM subsea.model_receipts WHERE task_id=%s ORDER BY call_id",
                    (task_id,),
                )
            ]
