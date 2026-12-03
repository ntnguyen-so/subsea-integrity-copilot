"""Shared execution allowances; evidence and authority checks are independent.

These are demo resource/latency ceilings, not calibrated engineering thresholds
or confidence levels. The registry derives per-role call budgets from the same
multiplier; store reservations persist spend across retries and worker restarts.
Larger allowances never expand tool scope or weaken result validation.
"""

# Architecture: docs/AGENT_ARCHITECTURE.md#three-roles-in-order
# There are separate clocks for source playback, root elapsed time, individual
# inference and worker ownership. Never add watchdog/lease time to the root's
# working deadline or interpret these ceilings as engineering confidence levels.
# Central scale factor: time/call/page allowances expand together, cooldown shrinks.
BUDGET_MULTIPLIER = 3
# Effective bounds: root 900s, watchdog 990s, model call 180s, renewable task lease 240s.
# Children inherit the root's original deadline; ownership renewal never extends it.
ROOT_DEADLINE_SECONDS = 300 * BUDGET_MULTIPLIER
ROOT_WATCHDOG_SECONDS = 330 * BUDGET_MULTIPLIER
WORKER_POLL_LIMIT = 100 * BUDGET_MULTIPLIER
AUTOMATIC_COOLDOWN_SECONDS = 60 // BUDGET_MULTIPLIER
MODEL_TIMEOUT_SECONDS = 60 * BUDGET_MULTIPLIER
TASK_LEASE_SECONDS = 80 * BUDGET_MULTIPLIER
# Repair counts limit local retry loops, while Store reserves every actual model
# call against persisted role allowance. Starting another phase/attempt cannot
# refund those calls. Engineer-v2 coordinator's shared override is in AgentService.
SCHEMA_REPAIR_LIMIT = BUDGET_MULTIPLIER
# Three author revisions allow four critic reviews, still within task call ceilings.
REFLECTION_LIMIT = BUDGET_MULTIPLIER
FRESH_REFLECTION_LIMIT = 3
REVIEW_ROUND_LIMIT = REFLECTION_LIMIT + 1
# Independent byte/character caps bound delivery; page sizes are not exhaustive-review promises.
# A health page of 24 does not clear all 112 S7 instruments. Similarly, comparison
# batching and history ranges limit payload/work, not causal eligibility.
TOOL_RESULT_MAX_BYTES = 16 * 1024 * BUDGET_MULTIPLIER
HISTORY_CONTEXT_MAX_CHARS = 21 * 1024 * BUDGET_MULTIPLIER
HISTORY_DOCUMENT_LIMIT = 3 * BUDGET_MULTIPLIER
COMPARISON_SENSOR_LIMIT = 8 * BUDGET_MULTIPLIER
HISTORY_RANGE_SECONDS = 300 * BUDGET_MULTIPLIER
HEALTH_PAGE_SIZE = 8 * BUDGET_MULTIPLIER
CONTEXT_SENSOR_LIMIT = 24 * BUDGET_MULTIPLIER
