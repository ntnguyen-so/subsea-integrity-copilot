"""Explicit research/qualification entrypoint; imported only for ``subsea lab``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .config import Settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="subsea lab",
        description=(
            "Research and qualification experiments, separate from the supported "
            "specialist workflow. Live runs may consume hosted quota and retain evidence."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    golden = subparsers.add_parser(
        "golden", help="Generate verified golden datasets or explicitly qualify fresh agents/judge"
    )
    golden.add_argument(
        "--stage",
        choices=[
            "manifest",
            "qualify",
            "audit",
            "judge-recorded",
            "retry-case",
            "qualify-retry",
            "public-receipts",
        ],
        default="manifest",
    )
    golden.add_argument("--mode", choices=["scripted", "live"], default="scripted")
    golden.add_argument("--agent-model", default="gpt-6.1-sol")
    golden.add_argument("--judge-model", default="gpt-6.1-sol")
    golden.add_argument("--case", choices=["G1", "G2", "G3"], default="G3")
    golden.add_argument("--source-output", type=Path)
    golden.add_argument("--retry-output", type=Path)
    golden.add_argument("--output", type=Path, default=Path("eval") / "results" / "golden")
    reference = subparsers.add_parser(
        "reference-evaluation", help="Live agents, truth-blind mapping and deterministic scores"
    )
    reference.add_argument("--seed", type=int, default=20261108)
    reference.add_argument("--split", choices=["development", "held_out"], required=True)
    reference.add_argument("--agent-model", default="gpt-6.1-sol")
    reference.add_argument("--evaluator-model", default="gpt-6.1-terra")
    reference.add_argument("--output", type=Path, required=True)
    spatial = subparsers.add_parser(
        "spatial-evaluation", help="S7-scale temporal recordings with real agent checkpoints"
    )
    spatial.add_argument("--seed", type=int, default=20261109)
    spatial.add_argument("--split", choices=["development", "held_out"], required=True)
    spatial.add_argument("--agent-model", default="gpt-6.1-sol")
    spatial.add_argument("--evaluator-model", default="gpt-6.1-terra")
    spatial.add_argument("--output", type=Path, required=True)
    spatial.add_argument(
        "--suite", choices=["current", "recovery", "non_leak", "all"], default="current"
    )
    spatial.add_argument(
        "--no-publish",
        action="store_true",
        help="Run independently without replacing the active dashboard evaluation",
    )
    agent_eval = subparsers.add_parser(
        "agent-evaluation", help="Reference-backed answers and six-dimensional quality review"
    )
    agent_eval.add_argument(
        "--split", choices=["development", "held_out", "all"], default="held_out"
    )
    agent_eval.add_argument("--agent-model", default="gpt-6.1-sol")
    agent_eval.add_argument("--judge-model", default="gpt-6.1-sol")
    agent_eval.add_argument("--output", type=Path, required=True)
    agent_audit = subparsers.add_parser(
        "agent-audit", help="Private read-only audit; never publishes customer reliability scores"
    )
    agent_audit.add_argument(
        "--suite", choices=["current", "recovery", "non_leak"], default="current"
    )
    agent_audit.add_argument("--output", type=Path, required=True)
    evaluate = subparsers.add_parser("evaluate", help="Run frozen synthetic qualification")
    evaluate.add_argument(
        "--suite",
        choices=["diagnostics", "agents", "qualification", "knowledge"],
        default="diagnostics",
    )
    evaluate.add_argument("--mode", choices=["scripted", "live"], default="scripted")
    evaluate.add_argument("--repetitions", type=int, choices=[1, 2, 3], default=3)
    evaluate.add_argument("--output", type=Path, default=Path("eval") / "results")
    showcase = subparsers.add_parser(
        "showcase-evaluation",
        help="Freeze or run a matched fixed/investigator/specialist regression",
    )
    showcase.add_argument("--stage", choices=["manifest", "compare"], default="manifest")
    showcase.add_argument("--mode", choices=["scripted", "live"], default="scripted")
    showcase.add_argument("--split", choices=["development", "held_out"], default="development")
    showcase.add_argument("--case-limit", type=int, default=1)
    showcase.add_argument("--model", default="gpt-6.1-sol")
    showcase.add_argument("--allow-live", action="store_true")
    showcase.add_argument("--output", type=Path, required=True)
    retrieval = subparsers.add_parser(
        "retrieval-evaluation",
        help="Compare scoped SQL retrieval with optional local neural models",
    )
    retrieval.add_argument("--split", choices=["development", "held_out"], default="development")
    retrieval.add_argument("--semantic", action="store_true")
    retrieval.add_argument("--allow-model-download", action="store_true")
    retrieval.add_argument(
        "--model-cache",
        type=Path,
        default=Path("runtime") / "retrieval-models",
    )
    retrieval.add_argument("--output", type=Path, required=True)
    return parser


def run(argv: list[str]) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "retrieval-evaluation":
        if args.allow_model_download and not args.semantic:
            parser.error("--allow-model-download requires --semantic")
        from .retrieval_lab import LocalModels, evaluate_retrieval

        models = (
            LocalModels(args.model_cache, allow_download=args.allow_model_download)
            if args.semantic
            else None
        )
        report = evaluate_retrieval(
            Settings.from_env(),
            args.output,
            split=args.split,
            models=models,
            model_provenance=models.provenance() if models is not None else None,
        )
        print(json.dumps(report, indent=2))
    elif args.command == "showcase-evaluation":
        from .showcase_evaluation import compare, freeze_contract

        if args.stage == "manifest":
            print(json.dumps(freeze_contract(args.output), indent=2))
        else:
            report = compare(
                Settings.from_env(),
                args.output,
                mode=args.mode,
                split=args.split,
                case_limit=args.case_limit,
                model_id=args.model,
                allow_live=args.allow_live,
                on_progress=lambda row: print(
                    json.dumps(
                        {
                            key: row.get(key)
                            for key in (
                                "case_id",
                                "arm",
                                "accepted",
                                "model_calls",
                                "elapsed_seconds",
                                "error_code",
                            )
                        }
                    ),
                    flush=True,
                ),
            )
            print(json.dumps(report, indent=2))
            if any(arm["accepted"] != arm["planned"] for arm in report["summary"].values()):
                raise SystemExit(1)
    elif args.command == "golden":
        if args.stage == "manifest":
            from .golden_data import write_manifest

            report = write_manifest(args.output)
        elif args.stage == "audit":
            from .golden_evaluation import audit_recorded_operator_outputs

            report = audit_recorded_operator_outputs(args.output)
        elif args.stage == "public-receipts":
            from .golden_publication import publish_recorded_receipts

            report = publish_recorded_receipts(args.output)
        elif args.stage == "judge-recorded":
            if args.mode != "live":
                parser.error("Recorded-report judging requires explicit --mode live")
            from .golden_evaluation import judge_recorded_reports

            report = judge_recorded_reports(args.output, judge_model=args.judge_model)
        elif args.stage == "qualify-retry":
            if args.mode != "live" or args.source_output is None or args.retry_output is None:
                parser.error("Retry qualification needs live mode and both source outputs")
            from .golden_evaluation import qualify_recorded_retry

            report = qualify_recorded_retry(
                args.source_output,
                args.retry_output,
                args.output,
                judge_model=args.judge_model,
            )
        elif args.stage == "retry-case":
            if args.mode != "live" or args.source_output is None:
                parser.error("Focused retry needs --mode live and --source-output")
            from .golden_evaluation import retry_recorded_case

            report = retry_recorded_case(args.source_output, args.output, args.case)
        else:
            from .golden_evaluation import qualify_golden

            report = qualify_golden(
                args.mode,
                args.output,
                agent_model=args.agent_model,
                judge_model=args.judge_model,
            )
        print(json.dumps(report, indent=2))
        if not report.get("passed"):
            raise SystemExit(1)
    elif args.command == "agent-evaluation":
        from .agent_answer_quality import run_answer_quality_evaluation

        report = run_answer_quality_evaluation(
            args.output,
            split=args.split,
            model_id=args.agent_model,
            judge_model_id=args.judge_model,
        )
        print(
            json.dumps(
                {
                    "run_id": report["run_id"],
                    "metrics": report["metrics"],
                    "answer_quality": report["answer_quality"]["metrics"],
                }
            )
        )
    elif args.command == "agent-audit":
        from .temporal_evaluation import run_agent_evaluation

        report = run_agent_evaluation(args.output, suite=args.suite)
        print(
            json.dumps(
                {
                    "run_id": report["run_id"],
                    "agent_process": report["agent_process"],
                }
            )
        )
    elif args.command == "spatial-evaluation":
        from .spatial_evaluation import run_spatial_evaluation, run_spatial_evaluations

        if args.suite == "all":
            from .temporal_evaluation import SUITE_NAMES

            summary = run_spatial_evaluations(
                args.output,
                cohorts={suite: (args.seed, args.split) for suite in SUITE_NAMES},
                agent_model=args.agent_model,
                evaluator_model=args.evaluator_model,
                publish=not args.no_publish,
            )
            print(json.dumps(summary))
            if summary["status"] != "completed" or not all(
                item["metrics"]["target_met"] for item in summary["suites"].values()
            ):
                raise SystemExit(1)
            return
        report = run_spatial_evaluation(
            args.output,
            seed=args.seed,
            split=args.split,
            agent_model=args.agent_model,
            evaluator_model=args.evaluator_model,
            suite=args.suite,
            publish=not args.no_publish,
        )
        print(json.dumps({"run_id": report["run_id"], "metrics": report["metrics"]}))
        if not report["metrics"]["target_met"]:
            raise SystemExit(1)
    elif args.command == "reference-evaluation":
        from .reference_evaluation import run_reference_evaluation

        report = run_reference_evaluation(
            args.output,
            seed=args.seed,
            split=args.split,
            agent_model=args.agent_model,
            evaluator_model=args.evaluator_model,
        )
        print(
            json.dumps(
                {
                    "run_id": report["run_id"],
                    "status": report["status"],
                    "metrics": report["metrics"],
                },
                indent=2,
            )
        )
        if not report["metrics"]["target_met"]:
            raise SystemExit(1)
    elif args.command == "evaluate":
        from .qualification import run_qualification

        report = run_qualification(args.suite, args.mode, args.output, args.repetitions)
        print(json.dumps(report, indent=2))
        if not report.get("passed"):
            raise SystemExit(1)
