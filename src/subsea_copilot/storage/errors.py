"""Shared store exceptions, constants, and query normalization."""

from __future__ import annotations

import re

TERMINAL = frozenset({"SUCCEEDED", "ABSTAINED", "FAILED", "CANCELLED"})
REPLAY_SOURCE_FIELDS = (
    "scenario",
    "source_version",
    "seed",
    "epoch",
    "duration_seconds",
    "mode",
    "workflow",
    "pause_on_anomaly",
    "investigation_context_seconds",
    "investigation_context_policy",
)


def history_search_query(query: str) -> str:
    words = re.findall(r"[A-Za-z][A-Za-z0-9_-]*", query)
    return " OR ".join(
        dict.fromkeys(word for word in words if word.upper() not in {"AND", "OR", "NOT"})
    )


class StoreError(RuntimeError):
    code = "store_error"

    def __init__(self, code: str | None = None, message: str | None = None) -> None:
        if code:
            self.code = code
        super().__init__(message or self.code)


class NotFound(StoreError):
    code = "not_found"

    def __init__(self, message: str = "Not found in active scope") -> None:
        super().__init__(self.code, message)


class ScopeError(StoreError):
    code = "forbidden"

    def __init__(self, message: str = "Forbidden scope") -> None:
        super().__init__(self.code, message)


class Conflict(StoreError):
    code = "conflict"

    def __init__(self, reason: str = "conflict") -> None:
        self.reason = reason
        super().__init__(self.code, reason)


class BudgetExceeded(Conflict):
    def __init__(self, message: str = "Persisted work budget exhausted") -> None:
        StoreError.__init__(self, "budget_blocked", message)


class QueueFull(Conflict):
    def __init__(self, message: str = "Root queue is full") -> None:
        StoreError.__init__(self, "queue_full", message)
