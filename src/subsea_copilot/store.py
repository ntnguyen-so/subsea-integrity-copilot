"""PostgreSQL persistence with scoped transactions, immutable evidence and fenced work.

Business state lives in ``subsea``; graph checkpoints belong exclusively to
``subsea_checkpoint``. Events are append-only and retained, so reconnect cursors
remain usable for the lifetime of a generation. No SQL transaction spans inference.
CLI-only qualification permits 27 cohort manual roots and three separately identified
single-agent baselines per generation, instead of the interactive nine-per-minute
throttle. These operational caps are enforced in ``001_initial.sql``.
"""

from __future__ import annotations

from pathlib import Path

import psycopg
from psycopg import sql
from pydantic import JsonValue

from .contracts import content_hash
from .storage import (
    REPLAY_SOURCE_FIELDS,
    TERMINAL,
    BudgetExceeded,
    Conflict,
    NotFound,
    QueueFull,
    ReceiptStoreMixin,
    ReplayStoreMixin,
    ScopeError,
    StoreError,
    history_search_query,
)

__all__ = [
    "BudgetExceeded",
    "Conflict",
    "NotFound",
    "QueueFull",
    "REPLAY_SOURCE_FIELDS",
    "ScopeError",
    "Store",
    "StoreError",
    "TERMINAL",
    "content_hash",
    "history_search_query",
    "migrate",
]


def migrate(
    admin_dsn: str, app_password: str, tools_password: str, checkpoint_password: str
) -> None:
    """Install/reapply the PostgreSQL 16 schema; passwords never enter logs or SQL files."""
    if not all((app_password, tools_password, checkpoint_password)):
        raise ValueError("All database role passwords are required")
    with psycopg.connect(admin_dsn, autocommit=False) as conn:
        if conn.info.server_version < 160000:
            raise StoreError("database_version", "PostgreSQL 16 or newer is required")
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('subsea:migrate',0))")
        for role, password in (
            ("subsea_app", app_password),
            ("subsea_tools_ro", tools_password),
            ("subsea_checkpoint", checkpoint_password),
        ):
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone():
                conn.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
            conn.execute(
                sql.SQL(
                    "ALTER ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    "NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD {}"
                ).format(sql.Identifier(role), sql.Literal(password))
            )
            # Remove inherited authority if an existing installation was misconfigured.
            memberships = conn.execute(
                "SELECT r.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.roleid "
                "JOIN pg_roles member ON member.oid=m.member WHERE member.rolname=%s",
                (role,),
            ).fetchall()
            for membership in memberships:
                conn.execute(
                    sql.SQL("REVOKE {} FROM {}").format(
                        sql.Identifier(membership[0]), sql.Identifier(role)
                    )
                )
            path = (
                "subsea_checkpoint, pg_catalog"
                if role == "subsea_checkpoint"
                else ("pg_catalog, subsea")
            )
            conn.execute(
                sql.SQL("ALTER ROLE {} SET search_path TO {}").format(
                    sql.Identifier(role), sql.SQL(path)
                )
            )
        for migration in sorted((Path(__file__).parent / "migrations").glob("*.sql")):
            conn.execute(migration.read_text(encoding="utf-8"))


class Store(ReplayStoreMixin, ReceiptStoreMixin):
    """Scoped business-state repository with database-enforced invariants.

    Application writes and read-only tool access use separate connection pools.
    JSON payloads retain contract detail; relational columns support constraints,
    scheduling and event cursors. SQL triggers independently enforce task budgets.
    """

    @staticmethod
    def _content_hash(value: JsonValue) -> str:
        # Resolve through this module so test monkeypatches on store.content_hash apply.
        return content_hash(value)
