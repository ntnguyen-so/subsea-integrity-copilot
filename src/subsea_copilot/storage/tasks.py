"""Task scheduling, leases, child handoffs, specialist reuse, and provider health state."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
from pydantic import JsonValue

from ..budgets import TASK_LEASE_SECONDS
from ..contracts import AgentTask, MonitoringEpisode, ReplaySession, utc_now
from .base import StoreCore
from .errors import TERMINAL, Conflict, ScopeError


class TaskStoreMixin(StoreCore):
    """Fenced task lifecycle, scheduling leases, child orchestration, and reuse bindings."""

    def _insert_task(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        task: AgentTask,
        *,
        operator_id: str = "local",
        step_index: int | None = None,
        plan_revision: int | None = None,
    ) -> AgentTask:
        data = task.model_dump(mode="json")
        conn.execute(
            "INSERT INTO subsea.tasks "
            "(tenant_id,site_id,id,generation_id,root_id,parent_id,snapshot_id,episode_id,"
            "role,state,version,lease_token,lease_expires_at,deadline,model_calls,tool_calls,"
            "automatic,operator_id,idempotency_key,step_index,plan_revision,initial_payload,payload)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                self.tenant_id,
                self.site_id,
                task.id,
                task.generation_id,
                task.root_id,
                task.parent_id,
                task.snapshot_id,
                task.episode_id,
                task.role,
                task.state,
                task.version,
                task.lease_token,
                task.lease_expires_at,
                task.deadline,
                task.model_calls,
                task.tool_calls,
                task.automatic,
                operator_id,
                task.idempotency_key,
                step_index,
                plan_revision,
                Jsonb(data),
                Jsonb(data),
            ),
        )
        self._event(
            conn,
            task.generation_id,
            "task.queued",
            data,
            task_id=task.id,
            snapshot_id=task.snapshot_id,
        )
        return task

    @staticmethod
    def _compatible(existing: dict[str, Any], proposed: AgentTask) -> bool:
        # Retry identity may use a fresh generated ID/timestamps; all execution inputs
        # (including question, role, mode and pinned evidence) must remain identical.
        ignored = {"id", "root_id", "created_at", "updated_at", "deadline", "knowledge_packet"}

        def execution_inputs(task: AgentTask) -> dict[str, Any]:
            inputs = task.model_dump(mode="json", exclude=ignored)
            inputs["knowledge_packet"] = (
                task.knowledge_packet.identity() if task.knowledge_packet else None
            )
            return inputs

        return execution_inputs(AgentTask.model_validate(existing)) == execution_inputs(proposed)

    def create_task(self, task: AgentTask, *, operator_id: str = "local") -> AgentTask:
        """Atomically admit an idempotent root; SQL guards serialize quota/queue checks."""
        self._scope(task)
        if task.parent_id is not None:
            raise Conflict("use_create_child")
        if not operator_id or len(operator_id) > 200:
            raise ValueError("A bounded operator identity is required")
        with self._tx() as conn:
            self._generation(conn, task.generation_id)
            existing = conn.execute(
                "SELECT initial_payload,payload FROM subsea.tasks "
                "WHERE generation_id=%s AND (id=%s OR "
                "(idempotency_key IS NOT NULL AND idempotency_key=%s))",
                (task.generation_id, task.id, task.idempotency_key),
            ).fetchone()
            if existing:
                if not self._compatible(existing["initial_payload"], task):
                    raise Conflict("idempotency_conflict")
                return AgentTask.model_validate(existing["payload"])
            saved = self._insert_task(conn, task, operator_id=operator_id)
            if task.automatic and task.episode_id:
                episode = self._get(conn, "episodes", task.episode_id, MonitoringEpisode)
                episode = episode.model_copy(update={"auto_roots": episode.auto_roots + 1})
                conn.execute(
                    "UPDATE subsea.episodes SET payload=%s WHERE id=%s",
                    (Jsonb(episode.model_dump(mode="json")), episode.id),
                )
                self._event(
                    conn,
                    task.generation_id,
                    "episode.changed",
                    episode.model_dump(mode="json"),
                    snapshot_id=task.snapshot_id,
                )
            return saved

    def get_task(self, id: str) -> AgentTask:
        with self._tx(read=True) as conn:
            return self._get(conn, "tasks", id, AgentTask)

    def list_tasks(self, generation_id: str) -> list[AgentTask]:
        with self._tx(read=True) as conn:
            self._get(conn, "replays", generation_id, ReplaySession)
            rows = conn.execute(
                "SELECT payload FROM subsea.tasks WHERE generation_id=%s ORDER BY created_at,id",
                (generation_id,),
            )
            return [AgentTask.model_validate(row["payload"]) for row in rows]

    def _update_task(self, conn: psycopg.Connection[dict[str, Any]], task: AgentTask) -> AgentTask:
        saved = task.model_copy(update={"version": task.version + 1, "updated_at": utc_now()})
        conn.execute(
            "UPDATE subsea.tasks SET payload=%s,state=%s,version=%s,lease_token=%s,"
            "lease_expires_at=%s,model_calls=%s,tool_calls=%s WHERE id=%s",
            (
                Jsonb(saved.model_dump(mode="json")),
                saved.state,
                saved.version,
                saved.lease_token,
                saved.lease_expires_at,
                saved.model_calls,
                saved.tool_calls,
                saved.id,
            ),
        )
        return saved

    def _live_task(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        task_id: str,
        token: str | None,
        *,
        allow_waiting: bool = False,
    ) -> AgentTask:
        """Fence writes with database time, live state, token and the root's hard deadline."""
        # Harness guide section 14: a lease is permission to commit, not a way to
        # interrupt remote inference. A call may finish after ownership expires;
        # this DB-time/token check prevents its old worker publishing afterward.
        task = self._get(conn, "tasks", task_id, AgentTask, lock=True)
        now = conn.execute("SELECT clock_timestamp() AS now").fetchone()
        assert now
        allowed_states = {"RUNNING", "WAITING_ON_CHILD"} if allow_waiting else {"RUNNING"}
        if (
            not token
            or token != task.lease_token
            or task.state not in allowed_states
            or not task.lease_expires_at
            or task.lease_expires_at <= now["now"]
            or task.deadline <= now["now"]
        ):
            raise Conflict("stale_lease")
        return task

    def save_task(
        self,
        task: AgentTask,
        expected_version: int | None = None,
        lease_token: str | None = None,
    ) -> AgentTask:
        # Business-state transitions and optimistic version checks are separate
        # from LangGraph checkpoints. Identity fields and reserved counters cannot
        # be edited through a normal save to widen scope or refund previous work.
        self._scope(task)
        with self._tx(token=lease_token or task.lease_token) as conn:
            self._generation(conn, task.generation_id)
            old = self._get(conn, "tasks", task.id, AgentTask, lock=True)
            if old.version != (task.version if expected_version is None else expected_version):
                raise Conflict("version_conflict")
            for field in (
                "root_id",
                "parent_id",
                "generation_id",
                "snapshot_id",
                "episode_id",
                "role",
                "mode",
                "question",
                "purpose",
                "deadline",
                "created_at",
                "automatic",
                "idempotency_key",
                "history_version",
                "knowledge_packet",
                "response_protocol",
                "report_schema",
                "decision_policy",
                "strategy",
                "model_calls",
                "tool_calls",
                "lease_token",
            ):
                if getattr(old, field) != getattr(task, field):
                    raise Conflict("task_identity_conflict")
            # A heartbeat leaves the business version unchanged; keep its fresher expiry.
            if task.lease_expires_at != old.lease_expires_at and (
                task.lease_expires_at is None
                or old.lease_expires_at is None
                or task.lease_expires_at > old.lease_expires_at
            ):
                raise Conflict("task_identity_conflict")
            saved = self._update_task(
                conn,
                task.model_copy(
                    update={"version": old.version, "lease_expires_at": old.lease_expires_at}
                ),
            )
            if saved.state == "WAITING_ON_CHILD":
                saved = self._resume_parent_if_ready(conn, saved, require_child=True)
                self._event(
                    conn,
                    task.generation_id,
                    "task.queued" if saved.state == "QUEUED" else "task.waiting",
                    saved.model_dump(mode="json"),
                    task_id=task.id,
                    snapshot_id=task.snapshot_id,
                )
            if saved.state in TERMINAL:
                self._event(
                    conn,
                    task.generation_id,
                    "task.finished",
                    saved.model_dump(mode="json"),
                    task_id=task.id,
                    snapshot_id=task.snapshot_id,
                )
                if task.parent_id:
                    # Completion wakes the persisted waiting parent by requeueing
                    # it with no old ownership token. The next worker attempt must
                    # claim a fresh lease and recheck the child result.
                    parent = self._get(conn, "tasks", task.parent_id, AgentTask, lock=True)
                    self._resume_parent_if_ready(conn, parent)
            return saved

    def pending_root_ids(self) -> list[str]:
        with self._tx(read=True) as conn:
            return [
                row["id"]
                for row in conn.execute(
                    "SELECT id FROM subsea.tasks WHERE parent_id IS NULL "
                    "AND state IN ('QUEUED','RUNNING','WAITING_ON_CHILD') "
                    "ORDER BY created_at,id"
                )
            ]

    def renew_task_lease(
        self,
        task_id: str,
        lease_token: str,
        ttl_seconds: int = TASK_LEASE_SECONDS,
    ) -> None:
        """Extend live ownership without changing business versions, counters or deadlines."""
        if ttl_seconds <= 0:
            raise ValueError("A positive lease TTL is required")
        with self._tx(action="renew", token=lease_token) as conn:
            task = self._get(conn, "tasks", task_id, AgentTask)
            self._generation(conn, task.generation_id)
            task = self._live_task(conn, task_id, lease_token)
            now = conn.execute("SELECT clock_timestamp() AS now").fetchone()
            assert now
            expiry = min(task.deadline, now["now"] + timedelta(seconds=ttl_seconds))
            if task.lease_expires_at is not None and expiry <= task.lease_expires_at:
                return
            conn.execute(
                "UPDATE subsea.tasks SET lease_expires_at=%s,"
                "payload=jsonb_set(payload,'{lease_expires_at}',%s) WHERE id=%s",
                (expiry, Jsonb(expiry.isoformat()), task_id),
            )

    def claim_task(
        self,
        owner: str,
        ttl_seconds: int = TASK_LEASE_SECONDS,
        *,
        task_id: str | None = None,
        root_id: str | None = None,
    ) -> AgentTask | None:
        """Expire overdue work, then lease a queued/reclaimable task without waiting on peers.

        Children sort first so specialists can unblock a waiting parent. Reclaim
        creates a fresh token: an old worker cannot commit after losing ownership.
        """
        # SKIP LOCKED permits other roots to progress while a row is owned.
        # Scheduling concurrent roots does not parallelize one root's serial
        # quality -> diagnosis -> synthesis dependencies.
        if not owner or ttl_seconds <= 0:
            raise ValueError("A lease owner and positive TTL are required")
        with self._tx(action="claim") as conn:
            if root_id is not None:
                root = self._get(conn, "tasks", root_id, AgentTask)
                if root.parent_id is not None or root.root_id != root.id:
                    raise ScopeError("Investigation worker requires a root task")
            if task_id is not None:
                selected_task = self._get(conn, "tasks", task_id, AgentTask)
                if root_id is not None and selected_task.root_id != root_id:
                    raise ScopeError("Task belongs to a different investigation")
            # Acquire generation locks before task locks, matching every writer.
            generations = conn.execute(
                "SELECT DISTINCT generation_id FROM subsea.tasks "
                "WHERE state IN ('QUEUED','RUNNING','WAITING_ON_CHILD') "
                "AND (%s::text IS NULL OR id=%s) "
                "AND (%s::text IS NULL OR root_id=%s) ORDER BY generation_id",
                (task_id, task_id, root_id, root_id),
            ).fetchall()
            for generation in generations:
                self._generation(conn, generation["generation_id"])
            expired = conn.execute(
                "SELECT payload FROM subsea.tasks "
                "WHERE state IN ('QUEUED','RUNNING','WAITING_ON_CHILD') "
                "AND deadline <= clock_timestamp() AND (%s::text IS NULL OR id=%s) "
                "AND (%s::text IS NULL OR root_id=%s) FOR UPDATE",
                (task_id, task_id, root_id, root_id),
            ).fetchall()
            for row in expired:
                task = AgentTask.model_validate(row["payload"])
                failed = self._update_task(
                    conn,
                    task.model_copy(
                        update={
                            "state": "FAILED",
                            "error_code": "deadline_exceeded",
                            "error_message": "Root workflow deadline exceeded",
                            "lease_token": None,
                            "lease_expires_at": None,
                        }
                    ),
                )
                self._event(
                    conn,
                    task.generation_id,
                    "task.finished",
                    failed.model_dump(mode="json"),
                    task_id=task.id,
                )
            selected = conn.execute(
                "SELECT payload FROM subsea.tasks WHERE deadline > clock_timestamp() "
                "AND (state='QUEUED' OR (state='RUNNING' AND lease_expires_at<=clock_timestamp())) "
                "AND (%s::text IS NULL OR id=%s) "
                "AND (%s::text IS NULL OR root_id=%s) "
                "ORDER BY (parent_id IS NOT NULL) DESC,created_at,id "
                "FOR UPDATE SKIP LOCKED LIMIT 1",
                (task_id, task_id, root_id, root_id),
            ).fetchone()
            if not selected:
                return None
            task = AgentTask.model_validate(selected["payload"])
            now = conn.execute("SELECT clock_timestamp() AS now").fetchone()
            assert now
            token = str(uuid.uuid4())
            saved = self._update_task(
                conn,
                task.model_copy(
                    update={
                        "state": "RUNNING",
                        "lease_token": token,
                        "lease_expires_at": min(
                            task.deadline, now["now"] + timedelta(seconds=ttl_seconds)
                        ),
                    }
                ),
            )
            conn.execute(
                "INSERT INTO subsea.attempts (tenant_id,site_id,task_id,id,owner,lease_token)"
                " VALUES (%s,%s,%s,%s,%s,%s)",
                (self.tenant_id, self.site_id, task.id, str(uuid.uuid4()), owner, token),
            )
            self._event(
                conn,
                task.generation_id,
                "task.started",
                saved.model_dump(mode="json"),
                task_id=task.id,
                snapshot_id=task.snapshot_id,
            )
            return saved

    def create_child(
        self,
        child: AgentTask,
        step_index: int,
        plan_revision: int = 1,
        *,
        lease_token: str | None = None,
    ) -> AgentTask:
        # Guide sections 6 and 14: stable parent/plan-step identity deduplicates
        # child creation across a crash after commit. Insert and parent wait use
        # one transaction so the specialist cannot exist without a recoverable
        # parent state, or inherit the parent's execution lease as its own.
        self._scope(child)
        if not child.parent_id:
            raise Conflict("parent_required")
        with self._tx(token=lease_token) as conn:
            self._generation(conn, child.generation_id)
            existing = conn.execute(
                "SELECT initial_payload,payload FROM subsea.tasks "
                "WHERE parent_id=%s AND plan_revision=%s AND step_index=%s",
                (child.parent_id, plan_revision, step_index),
            ).fetchone()
            if existing:
                if not self._compatible(existing["initial_payload"], child):
                    raise Conflict("idempotency_conflict")
                parent = self._get(conn, "tasks", child.parent_id, AgentTask, lock=True)
                token = lease_token or child.lease_token
                if existing["payload"]["state"] not in TERMINAL:
                    conn.execute("SELECT set_config('subsea.lease_token',%s,true)", (token,))
                    self._live_task(conn, parent.id, token, allow_waiting=True)
                    if parent.state == "RUNNING":
                        self._wait_for_children(conn, parent)
                return AgentTask.model_validate(existing["payload"])
            parent = self._get(conn, "tasks", child.parent_id, AgentTask, lock=True)
            # Frozen three-argument API can carry ownership through the child's token.
            token = lease_token or child.lease_token
            if not token:
                raise Conflict("stale_lease")
            conn.execute("SELECT set_config('subsea.lease_token',%s,true)", (token,))
            if parent.lease_token != token:
                raise Conflict("stale_lease")
            self._live_task(conn, parent.id, token, allow_waiting=True)
            if child.decision_policy != parent.decision_policy:
                raise Conflict("child_decision_policy_conflict")
            if child.strategy != parent.strategy or parent.strategy == "investigator-v1":
                raise Conflict("child_strategy_conflict")
            clean = child.model_copy(update={"lease_token": None, "lease_expires_at": None})
            saved = self._insert_task(
                conn, clean, step_index=step_index, plan_revision=plan_revision
            )
            self._event(
                conn,
                child.generation_id,
                "agent.handoff_requested",
                {
                    "from_task_id": parent.id,
                    "to_task_id": saved.id,
                    "from_role": parent.role,
                    "to_role": saved.role,
                    "snapshot_id": saved.snapshot_id,
                    "reason": "Check reading reliability before assessing causes"
                    if saved.role == "sensor_quality"
                    else "Investigate pressure patterns using the checked quality handoff",
                },
                task_id=parent.id,
                snapshot_id=parent.snapshot_id,
            )
            self._wait_for_children(conn, parent)
            return saved

    def _resume_parent_if_ready(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        parent: AgentTask,
        *,
        require_child: bool = False,
    ) -> AgentTask:
        if parent.state != "WAITING_ON_CHILD":
            return parent
        children = conn.execute(
            "SELECT state FROM subsea.tasks WHERE parent_id=%s", (parent.id,)
        ).fetchall()
        if require_child and not children:
            raise Conflict("child_required")
        if any(child["state"] not in TERMINAL for child in children):
            return parent
        conn.execute("SELECT set_config('subsea.action','resume',true)")
        return self._update_task(
            conn,
            parent.model_copy(
                update={"state": "QUEUED", "lease_token": None, "lease_expires_at": None}
            ),
        )

    def _wait_for_children(
        self, conn: psycopg.Connection[dict[str, Any]], parent: AgentTask
    ) -> AgentTask:
        if parent.state != "WAITING_ON_CHILD":
            parent = self._update_task(
                conn,
                parent.model_copy(
                    update={
                        "state": "WAITING_ON_CHILD",
                    }
                ),
            )
        parent = self._resume_parent_if_ready(conn, parent)
        self._event(
            conn,
            parent.generation_id,
            "task.queued" if parent.state == "QUEUED" else "task.waiting",
            parent.model_dump(mode="json"),
            task_id=parent.id,
            snapshot_id=parent.snapshot_id,
        )
        return parent

    def get_provider_failure(self) -> str | None:
        with self._tx(read=True) as conn:
            row = conn.execute("SELECT subsea.get_provider_failure() AS code").fetchone()
            assert row
            return str(row["code"]) if row["code"] is not None else None

    def record_provider_failure(self, task_id: str, lease_token: str, code: str) -> None:
        if code not in {"proxy_auth", "proxy_quota"}:
            raise Conflict("invalid_provider_failure")
        with self._tx(token=lease_token) as conn:
            task = self._get(conn, "tasks", task_id, AgentTask)
            self._generation(conn, task.generation_id)
            self._live_task(conn, task_id, lease_token)
            conn.execute(
                "SELECT subsea.mark_provider_failure(%s,%s,%s)",
                (task_id, lease_token, code),
            )

    def clear_provider_failure(self) -> None:
        """Administrative action only after an explicit successful provider check."""
        with self._tx() as conn:
            conn.execute("SELECT subsea.clear_provider_failure()")

    def authorize_reuse(
        self, parent_id: str, task_ids: list[str], lease_token: str
    ) -> list[AgentTask]:
        """Bind accepted specialists to the exact snapshot, policy and consumed ancestry."""
        if not 1 <= len(task_ids) <= 2 or len(set(task_ids)) != len(task_ids):
            raise Conflict("invalid_reuse_set")
        with self._tx(token=lease_token) as conn:
            initial = self._get(conn, "tasks", parent_id, AgentTask)
            self._generation(conn, initial.generation_id)
            parent = self._live_task(conn, parent_id, lease_token)
            if (
                parent.role != "operator_response"
                or parent.plan != ["reuse", "answer"]
                or parent.strategy != "specialists-v1"
            ):
                raise Conflict("reuse_not_planned")
            existing = conn.execute(
                "SELECT task_id FROM subsea.reuse_bindings WHERE parent_id=%s ORDER BY task_id",
                (parent_id,),
            ).fetchall()
            if existing and {row["task_id"] for row in existing} != set(task_ids):
                raise Conflict("idempotency_conflict")
            tasks = [self._get(conn, "tasks", id, AgentTask) for id in task_ids]
            quality = [task for task in tasks if task.role == "sensor_quality"]
            diagnosis = [task for task in tasks if task.role == "event_diagnosis"]
            if len(quality) != 1 or len(diagnosis) != len(tasks) - 1:
                raise Conflict("invalid_reuse_set")
            for task in tasks:
                if task.strategy != parent.strategy:
                    raise ScopeError("scope_error")
                if (task.generation_id, task.snapshot_id, task.mode, task.decision_policy) != (
                    parent.generation_id,
                    parent.snapshot_id,
                    parent.mode,
                    parent.decision_policy,
                ):
                    raise ScopeError("scope_error")
                expected_purpose = (
                    "assess_sensor_health"
                    if task.role == "sensor_quality"
                    else "assess_event_and_location"
                )
                if task.purpose != expected_purpose or task.parent_id != task.root_id:
                    raise Conflict("reuse_ancestry_conflict")
                if task.state not in {"SUCCEEDED", "ABSTAINED"} or task.result is None:
                    raise Conflict("reuse_result_not_accepted")
            if diagnosis and diagnosis[0].root_id != quality[0].root_id:
                raise Conflict("reuse_ancestry_conflict")
            if (
                diagnosis
                and not conn.execute(
                    "SELECT 1 FROM subsea.tool_receipts WHERE task_id=%s "
                    "AND payload->>'name'='task.result' "
                    "AND payload->'arguments'->>'task_id'=%s "
                    "AND payload->>'error' IS NULL AND payload->'result' <> 'null'::jsonb LIMIT 1",
                    (diagnosis[0].id, quality[0].id),
                ).fetchone()
            ):
                raise Conflict("reuse_dependency_not_consumed")
            if not existing:
                for task in sorted(tasks, key=lambda item: item.role != "sensor_quality"):
                    conn.execute(
                        "INSERT INTO subsea.reuse_bindings (tenant_id,site_id,parent_id,task_id)"
                        " VALUES (%s,%s,%s,%s)",
                        (self.tenant_id, self.site_id, parent_id, task.id),
                    )
                self._event(
                    conn,
                    parent.generation_id,
                    "task.dependencies",
                    {"task_ids": [task.id for task in tasks]},
                    task_id=parent_id,
                    snapshot_id=parent.snapshot_id,
                )
            return tasks

    def reuse_task_ids(self, parent_id: str) -> list[str]:
        with self._tx(read=True) as conn:
            self._get(conn, "tasks", parent_id, AgentTask)
            return [
                str(row["task_id"])
                for row in conn.execute(
                    "SELECT task_id FROM subsea.reuse_bindings WHERE parent_id=%s ORDER BY task_id",
                    (parent_id,),
                )
            ]

    def latest_task_trace(self, task_id: str) -> dict[str, JsonValue] | None:
        return self._task_trace(task_id, first=False)

    def first_task_trace(self, task_id: str) -> dict[str, JsonValue] | None:
        return self._task_trace(task_id, first=True)

    def _task_trace(self, task_id: str, *, first: bool) -> dict[str, JsonValue] | None:
        with self._tx(read=True) as conn:
            self._get(conn, "tasks", task_id, AgentTask)
            direction = sql.SQL("ASC") if first else sql.SQL("DESC")
            query = sql.SQL(
                "SELECT payload FROM subsea.events WHERE task_id=%s AND type='task.started' "
                "AND coalesce(payload->'trace_metadata'->>'trace_id',payload->>'trace_id') "
                "IS NOT NULL ORDER BY id {} LIMIT 1"
            ).format(direction)
            row = conn.execute(query, (task_id,)).fetchone()
            if not row:
                return None
            payload = row["payload"]
            metadata = payload.get("trace_metadata")
            if not isinstance(metadata, dict):
                metadata = payload
            return {
                key: metadata.get(key, payload.get(key))
                for key in ("trace_id", "span_id", "attempt_id", "session_id", "trace_layout")
                if metadata.get(key, payload.get(key)) is not None
            }
