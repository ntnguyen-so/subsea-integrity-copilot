"""Checkpoint ownership is separate from application and gateway database roles.

An owned PostgreSQL connection/schema yields a LangGraph saver. Normal startup
verifies migrations instead of silently provisioning storage; only explicit
bootstrap performs setup. Checkpoints recover graph state, not tool authority.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver, ChannelVersions, empty_checkpoint
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row


class CheckpointError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ConversationCheckpoint:
    """Store a passive message bookmark; never schedule nodes or execute effects."""

    def __init__(self, saver: BaseCheckpointSaver[Any] | None, thread_id: str) -> None:
        self.saver = saver
        self.config: RunnableConfig = {
            "configurable": {"thread_id": thread_id, "checkpoint_ns": ""}
        }
        saved = saver.get_tuple(self.config) if saver is not None else None
        self.state: dict[str, Any] | None = None
        self.step = 0
        if saved is not None:
            self.config = saved.config
            self.state = dict(saved.checkpoint["channel_values"])
            if self.state.get("conversation_version") != 1:
                raise CheckpointError(
                    "checkpoint_version",
                    "Checkpoint predates this runtime; start a fresh investigation.",
                )
            self.step = saved.metadata.get("step", 0) + 1

    def save(self, state: dict[str, Any]) -> None:
        state["conversation_version"] = 1
        if self.saver is not None:
            checkpoint = empty_checkpoint()
            checkpoint["channel_values"] = state
            versions: ChannelVersions = dict.fromkeys(state, self.step + 1)
            checkpoint["channel_versions"] = versions
            self.config = self.saver.put(
                self.config,
                checkpoint,
                {"source": "update", "step": self.step, "parents": {}},
                versions,
            )
            self.step += 1
        self.state = state


@contextmanager
def postgres_checkpointer(
    connection_string: str,
    schema: str = "subsea_checkpoint",
    *,
    setup: bool = False,
) -> Iterator[PostgresSaver]:
    """Bootstrap explicitly with setup=True; default startup verifies readiness immediately."""
    # Harness guide section 14: this connection owns conversation checkpoints,
    # not business tasks/leases or tool permissions. Restoring messages cannot
    # renew ownership, refund calls or authorize reads from a different snapshot.
    # Normal workers verify setup rather than performing implicit schema changes.
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", schema):
        raise ValueError("Invalid checkpoint schema.")
    # PostgresSaver needs autocommit/dict rows; prepared statements are disabled here.
    with psycopg.connect(
        connection_string, autocommit=True, prepare_threshold=0, row_factory=dict_row
    ) as connection:
        connection.execute("SELECT set_config('search_path', %s, false)", (schema,))
        saver = PostgresSaver(connection)
        if setup:
            saver.setup()
        else:
            try:
                row = connection.execute(
                    "SELECT v FROM checkpoint_migrations ORDER BY v DESC LIMIT 1"
                ).fetchone()
                if row is None or row["v"] != len(saver.MIGRATIONS) - 1:
                    raise CheckpointError(
                        "checkpoint_uninitialized",
                        "Run checkpoint bootstrap with setup=True before starting the worker.",
                    )
            except psycopg.errors.UndefinedTable as exc:
                raise CheckpointError(
                    "checkpoint_uninitialized",
                    "Run checkpoint bootstrap with setup=True before starting the worker.",
                ) from exc
            except psycopg.errors.InsufficientPrivilege as exc:
                raise CheckpointError(
                    "checkpoint_permission", "Checkpoint role cannot read its owned schema."
                ) from exc
        yield saver
