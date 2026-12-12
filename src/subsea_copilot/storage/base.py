"""Core PostgreSQL connection pooling, RLS transaction scoping, and base helpers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Self, TypeVar

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from pydantic import JsonValue

from ..contracts import (
    AgentTask,
    ConsoleEvent,
    Contract,
    ReplaySession,
    WindowSnapshot,
    content_hash,
)
from .errors import BudgetExceeded, Conflict, NotFound, QueueFull, ScopeError

T = TypeVar("T", bound=Contract)


class StoreCore:
    """Scoped connection pools, transaction-local RLS setup, and shared row helpers."""

    def __init__(
        self,
        dsn: str,
        tenant_id: str = "demo",
        site_id: str = "northsea",
        tools_dsn: str | None = None,
        *,
        qualification: bool = False,
    ) -> None:
        if not tenant_id or not site_id or max(len(tenant_id), len(site_id)) > 200:
            raise ScopeError("A bounded tenant and site are required")
        self.tenant_id = tenant_id
        self.site_id = site_id
        self.qualification = qualification
        self._pool: ConnectionPool[psycopg.Connection[dict[str, Any]]] = ConnectionPool(
            dsn,
            min_size=1,
            max_size=8,
            open=True,
            kwargs={"row_factory": dict_row, "autocommit": False},
        )
        self._tools_pool: ConnectionPool[psycopg.Connection[dict[str, Any]]] | None = (
            ConnectionPool(
                tools_dsn,
                min_size=1,
                max_size=4,
                open=True,
                kwargs={"row_factory": dict_row, "autocommit": False},
            )
            if tools_dsn
            else None
        )

    def close(self) -> None:
        self._pool.close()
        if self._tools_pool:
            self._tools_pool.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @staticmethod
    def _content_hash(value: JsonValue) -> str:
        return content_hash(value)

    @contextmanager
    def _tx(
        self,
        *,
        read: bool = False,
        token: str | None = None,
        action: str = "",
        repeatable: bool = False,
    ) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        """Set transaction-local RLS scope and optional lease authority before any SQL."""
        pool = self._tools_pool if read and self._tools_pool else self._pool
        try:
            with pool.connection() as conn, conn.transaction():
                if repeatable:
                    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                if read:
                    conn.execute("SET TRANSACTION READ ONLY")
                conn.execute("SET LOCAL search_path = pg_catalog, subsea")
                conn.execute("SET LOCAL lock_timeout = '5s'")
                conn.execute("SET LOCAL statement_timeout = '15s'")
                conn.execute(
                    "SELECT set_config('subsea.tenant_id',%s,true),"
                    "set_config('subsea.site_id',%s,true),"
                    "set_config('subsea.lease_token',%s,true),"
                    "set_config('subsea.action',%s,true),"
                    "set_config('subsea.qualification',%s,true)",
                    (
                        self.tenant_id,
                        self.site_id,
                        token or "",
                        action,
                        "true" if self.qualification else "false",
                    ),
                )
                yield conn
        except psycopg.errors.RaiseException as exc:
            code = exc.diag.message_primary or "conflict"
            if code == "scope_error":
                raise ScopeError(code) from exc
            if code == "budget_blocked":
                raise BudgetExceeded() from exc
            if code == "queue_full":
                raise QueueFull() from exc
            raise Conflict(code) from exc
        except psycopg.errors.UniqueViolation as exc:
            raise Conflict("identity_conflict") from exc
        except (psycopg.errors.ForeignKeyViolation, psycopg.errors.InsufficientPrivilege) as exc:
            raise ScopeError("scope_error") from exc

    def _scope(self, value: Contract) -> None:
        if (getattr(value, "tenant_id", None), getattr(value, "site_id", None)) != (
            self.tenant_id,
            self.site_id,
        ):
            raise ScopeError("scope_error")

    def _get(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        table: str,
        id: str,
        cls: type[T],
        *,
        lock: bool = False,
    ) -> T:
        row = conn.execute(
            sql.SQL("SELECT payload FROM subsea.{} WHERE id=%s {}").format(
                sql.Identifier(table), sql.SQL("FOR UPDATE" if lock else "")
            ),
            (id,),
        ).fetchone()
        if not row:
            raise NotFound(f"{table}: not found in active scope")
        return cls.model_validate(row["payload"])

    def _generation(
        self, conn: psycopg.Connection[dict[str, Any]], generation_id: str
    ) -> ReplaySession:
        # Serialize all generation writes, including event identity allocation, for
        # commit-ordered cursors (sequence allocation alone is not commit ordered).
        return self._get(conn, "replays", generation_id, ReplaySession, lock=True)

    def _event(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        generation_id: str,
        type: str,
        payload: dict[str, JsonValue],
        snapshot_id: str | None = None,
        task_id: str | None = None,
        simulated_seconds: float | None = None,
    ) -> ConsoleEvent:
        if snapshot_id:
            window = self._get(conn, "windows", snapshot_id, WindowSnapshot)
            if window.generation_id != generation_id:
                raise ScopeError("scope_error")
        if task_id:
            task = self._get(conn, "tasks", task_id, AgentTask)
            if task.generation_id != generation_id:
                raise ScopeError("scope_error")
        row = conn.execute(
            "INSERT INTO subsea.events "
            "(tenant_id,site_id,generation_id,type,payload,snapshot_id,task_id,simulated_seconds)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
            (
                self.tenant_id,
                self.site_id,
                generation_id,
                type,
                Jsonb(payload),
                snapshot_id,
                task_id,
                simulated_seconds,
            ),
        ).fetchone()
        assert row
        return ConsoleEvent.model_validate(row)
