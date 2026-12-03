"""Family-separated synthetic regression, not independent diagnostic qualification."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import numpy as np

from .budgets import ROOT_WATCHDOG_SECONDS, WORKER_POLL_LIMIT
from .config import Settings
from .contracts import AgentTask, Contract, Mode, ReplaySession, WindowSnapshot, content_hash
from .diagnostics import analyze_window
from .evaluation import EXPECTED
from .execution_usage import summarize_usage
from .history_data import DEFAULT_HISTORY_PATH
from .ingest import normalize_records
from .operations_evaluation import deterministic_report
from .prompts import prompt_catalog_provenance
from .qualification import model_receipts, qualification_model_factory
from .runtime.checkpointer import postgres_checkpointer
from .runtime.workflow import AgentService
from .store import Store
from .synthetic import CUSTOMER_QUESTIONS, SOURCE_VERSION, generate_scenario
from .telemetry import Telemetry

Split = Literal["development", "held_out"]
TERMINAL = {"SUCCEEDED", "ABSTAINED", "FAILED", "CANCELLED"}
ARMS = ("F0", "A1", "A2")


class ShowcaseCase(Contract):
    id: str
    split: Split
    family: str
    scenario: str
    seed: int
    question_index: int
    question: str
    end_seconds: int = 180
    clock_seconds: int = 185


def cases() -> list[ShowcaseCase]:
    splits: tuple[tuple[Split, tuple[str, ...], tuple[int, ...]], ...] = (
        ("development", ("S1", "S2"), (20261201, 20261202)),
        ("held_out", ("S3", "S4", "S5", "S6"), (20261211, 20261212)),
    )
    return [
        ShowcaseCase(
            id=f"{split}-{scenario}-{seed}-q{index}",
            split=split,
            family=scenario,
            scenario=scenario,
            seed=seed,
            question_index=index,
            question=question,
        )
        for split, scenarios, seeds in splits
        for scenario in scenarios
        for seed in seeds
        for index, question in enumerate(CUSTOMER_QUESTIONS, 1)
    ]


def contract() -> dict[str, Any]:
    import hashlib

    root = Path(__file__).parent
    source_files = sorted(
        path for path in root.rglob("*") if path.is_file() and path.suffix in {".py", ".sql"}
    )
    fixture_files = sorted(
        path
        for path in (root.parents[1] / "fixtures").rglob("*")
        if path.is_file() and path.suffix in {".json", ".jsonl", ".yaml", ".yml"}
    )
    payload: dict[str, Any] = {
        "schema_version": "agent-showcase-regression-v1",
        "source_version": SOURCE_VERSION,
        "arms": list(ARMS),
        "cases": [case.model_dump(mode="json") for case in cases()],
        "source_sha256": {
            path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in source_files
        },
        "fixture_sha256": {
            path.relative_to(root.parents[1]).as_posix(): hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
            for path in fixture_files
        },
        "history_sha256": hashlib.sha256(DEFAULT_HISTORY_PATH.read_bytes()).hexdigest(),
        "lock_sha256": hashlib.sha256((root.parents[1] / "uv.lock").read_bytes()).hexdigest(),
        **prompt_catalog_provenance(),
        "root_limits": {"model_calls": 30, "tool_calls": 54, "deadline_seconds": 900},
        "rubric": {
            "accepted": "Runtime acceptance, including grounding; not independent correctness.",
            "structured_label_agreement": (
                "Agreement of structured hypothesis with authored scenario expectation; "
                "not a semantic score of the stand-alone report or a physical safety claim. "
                "Unscored when the measurement-only policy intentionally emits no such label."
            ),
            "scripted": "Contract/failure testing only; no model-quality score.",
        },
        "limitations": [
            "Author-created, previously inspected synthetic scenario families.",
            "Family-separated regression, not developer-blind or independent validation.",
            "Seeds and questions within a family are correlated.",
            "All unsuccessful and unattempted arms stay in the planned denominator.",
            "A3 and changed retrieval are excluded from this matched comparison.",
            "No architecture winner is established by scripted acceptance.",
        ],
    }
    return {**payload, "contract_sha256": content_hash(payload)}


def freeze_contract(output: Path) -> dict[str, Any]:
    frozen = contract()
    output.mkdir(parents=True, exist_ok=True)
    destination = output / "contract.json"
    if destination.exists():
        if json.loads(destination.read_text(encoding="utf-8")) != frozen:
            raise ValueError(
                "Frozen contract changed; retain this run and use a new output directory."
            )
    else:
        with destination.open("x", encoding="utf-8") as stream:
            json.dump(frozen, stream, indent=2, allow_nan=False)
    return frozen


def prepare_case(
    store: Store,
    case: ShowcaseCase,
    mode: Mode,
) -> tuple[ReplaySession, WindowSnapshot]:
    source = generate_scenario(case.scenario, case.seed, site_id=store.site_id)
    replay = store.create_replay(
        ReplaySession(
            id="showcase-" + uuid4().hex,
            tenant_id=store.tenant_id,
            site_id=store.site_id,
            scenario=case.scenario,
            source_version=SOURCE_VERSION,
            mode=mode,
            clock_seconds=case.clock_seconds,
            epoch=source.epoch,
        )
    )
    arrived = [
        row
        for row in source.records
        if (
            datetime.fromisoformat(row.received_at.replace("Z", "+00:00")) - source.epoch
        ).total_seconds()
        <= case.clock_seconds
    ]
    canonical = normalize_records(arrived, source.pack)
    store.save_observations(replay.id, canonical)
    snapshot = store.save_window(
        analyze_window(
            source.pack,
            normalize_records(source.baseline, source.pack),
            canonical,
            replay.id,
            case.end_seconds,
            case.clock_seconds,
            source.epoch,
            tenant_id=store.tenant_id,
        )
    )
    return replay, snapshot


def structured_label_agreement(root: AgentTask, expected: str) -> bool | None:
    if root.mode != "live" or root.decision_policy == "llm-diagnosis-v1":
        return None
    return (
        root.state in {"SUCCEEDED", "ABSTAINED"}
        and root.result is not None
        and root.result.hypothesis == expected
    )


def comparison_summary(
    rows: list[dict[str, Any]],
    planned_cases: int,
    mode: Mode,
) -> dict[str, Any]:
    summary = {}
    for arm in ARMS:
        selected = [row for row in rows if row["arm"] == arm]
        times = [row["elapsed_seconds"] for row in selected]
        label_scores = [
            row["structured_label_agreement"]
            for row in selected
            if row["structured_label_agreement"] is not None
        ]
        summary[arm] = {
            "planned": planned_cases,
            "attempted": len(selected),
            "accepted": sum(row["accepted"] for row in selected),
            "failed_or_withheld": sum(not row["accepted"] for row in selected),
            "not_attempted": planned_cases - len(selected),
            "structured_label_agreement": (
                sum(score is True for score in label_scores)
                if label_scores and (mode == "live" or arm == "F0")
                else None
            ),
            "structured_label_scored": len(label_scores) if mode == "live" or arm == "F0" else 0,
            "model_calls": sum(row["model_calls"] for row in selected),
            "tool_calls": sum(row["tool_calls"] for row in selected),
            "all_attempt_latency_seconds": {
                "p50": float(np.percentile(times, 50)) if times else None,
                "p95": float(np.percentile(times, 95)) if times else None,
            },
        }
    return summary


def compare(
    settings: Settings,
    output: Path,
    *,
    mode: Mode,
    split: Split,
    case_limit: int,
    model_id: str = "gpt-6.1-sol",
    allow_live: bool = False,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    cohort = [case for case in cases() if case.split == split]
    if not 1 <= case_limit <= len(cohort):
        raise ValueError("Case limit must select at least one case within the declared split.")
    if mode == "live" and not allow_live:
        raise ValueError("Hosted runs require explicit --allow-live and a chosen case limit.")
    frozen = freeze_contract(output)
    cohort = cohort[:case_limit]
    rows: list[dict[str, Any]] = []
    tenant = "showcase-" + uuid4().hex
    telemetry = Telemetry(runtime_dir=settings.runtime_dir)
    factory = qualification_model_factory(settings, model_id)
    blocked: str | None = None
    completed = False
    with (output / "attempts.jsonl").open("x", encoding="utf-8") as attempts:
        try:
            with (
                Store(
                    settings.database_dsn,
                    tenant_id=tenant,
                    site_id=settings.site_id,
                    tools_dsn=settings.tools_dsn,
                    qualification=True,
                ) as store,
                postgres_checkpointer(settings.checkpoint_dsn) as saver,
            ):
                for case in cohort:
                    if blocked:
                        break
                    replay, snapshot = prepare_case(store, case, mode)
                    admission = AgentService(store, factory, saver, telemetry)
                    investigator = admission.submit_question(
                        replay,
                        snapshot,
                        case.question,
                        "matched",
                        strategy="investigator-v1",
                    )
                    fixed = deterministic_report(
                        store,
                        investigator,
                        snapshot,
                        case.question_index,
                    )
                    fixed_report = fixed["report"]
                    fixed_row = {
                        "case_id": case.id,
                        "arm": "F0",
                        "accepted": fixed_report["completed"],
                        "structured_label_agreement": (
                            fixed_report["physical_decision"] == EXPECTED[case.scenario]
                        ),
                        "model_calls": 0,
                        "tool_calls": fixed["tool_reads"],
                        "elapsed_seconds": fixed["elapsed_seconds"],
                        "fixed": fixed,
                    }
                    for arm in ARMS:
                        interruption: Exception | None = None
                        if arm == "F0":
                            row = fixed_row
                        else:
                            root = (
                                investigator
                                if arm == "A1"
                                else admission.submit_question(
                                    replay,
                                    snapshot,
                                    case.question,
                                    "matched",
                                )
                            )
                            service = AgentService(
                                store,
                                factory,
                                saver,
                                telemetry,
                                root_id=root.id,
                            )
                            started = time.monotonic()
                            try:
                                for _ in range(WORKER_POLL_LIMIT):
                                    root = store.get_task(root.id)
                                    if root.state in TERMINAL:
                                        break
                                    if time.monotonic() - started > ROOT_WATCHDOG_SECONDS:
                                        raise RuntimeError(
                                            "Comparison watchdog expired; retain this attempt."
                                        )
                                    if not service.run_once():
                                        time.sleep(0.05)
                                else:
                                    raise RuntimeError("Comparison poll allowance exhausted.")
                            except Exception as exc:
                                interruption = exc
                            root = store.get_task(root.id)
                            members = [
                                task
                                for task in store.list_tasks(replay.id)
                                if task.root_id == root.id
                            ]
                            accepted = interruption is None and root.state in {
                                "SUCCEEDED",
                                "ABSTAINED",
                            }
                            row = {
                                "case_id": case.id,
                                "arm": arm,
                                "task_id": root.id,
                                "snapshot_id": snapshot.id,
                                "input_hash": snapshot.input_hash,
                                "strategy": root.strategy,
                                "state": root.state,
                                "accepted": accepted,
                                "structured_label_agreement": structured_label_agreement(
                                    root,
                                    EXPECTED[case.scenario],
                                ),
                                "error_code": (
                                    type(interruption).__name__ if interruption else root.error_code
                                ),
                                "error_message": (
                                    "Comparison interrupted; original exception re-raised."
                                    if interruption
                                    else root.error_message
                                ),
                                "harness_interrupted": interruption is not None,
                                "model_calls": sum(task.model_calls for task in members),
                                "tool_calls": sum(task.tool_calls for task in members),
                                "elapsed_seconds": time.monotonic() - started,
                                "model_receipts": model_receipts(
                                    store,
                                    [task.id for task in members],
                                ),
                                "execution_usage": summarize_usage(
                                    members,
                                    [
                                        receipt
                                        for task in members
                                        for receipt in store.list_model_calls(task.id)
                                    ],
                                ),
                                "result": (
                                    root.result.model_dump(mode="json") if root.result else None
                                ),
                            }
                            blocked = next(
                                (
                                    task.error_code
                                    for task in members
                                    if task.error_code in {"proxy_auth", "proxy_quota"}
                                ),
                                None,
                            )
                        rows.append(row)
                        attempts.write(json.dumps(row, allow_nan=False) + "\n")
                        attempts.flush()
                        if on_progress:
                            on_progress(row)
                        if interruption is not None:
                            raise interruption
                        if blocked:
                            break
                completed = not blocked
        finally:
            report = {
                "schema_version": "agent-showcase-comparison-v1",
                "contract_sha256": frozen["contract_sha256"],
                "mode": mode,
                "split": split,
                "case_ids": [case.id for case in cohort],
                "tenant_id": tenant,
                "requested_model": model_id if mode == "live" else None,
                "live_inference_attempted": (
                    mode == "live" and any(row["model_calls"] for row in rows)
                ),
                "independent_semantic_evaluation": False,
                "diagnostic_accuracy_established": False,
                "provider_blocked": blocked,
                "run_status": (
                    "provider_blocked" if blocked else "completed" if completed else "interrupted"
                ),
                "summary": comparison_summary(rows, len(cohort), mode),
                "limitations": frozen["limitations"],
            }
            with (output / "summary.json").open("x", encoding="utf-8") as stream:
                json.dump(report, stream, indent=2, allow_nan=False)
    return report
