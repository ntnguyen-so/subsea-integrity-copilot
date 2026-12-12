"""Supported specialist-workflow commands; research is explicit under ``subsea lab``."""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path

from .config import Settings, default_runtime_dir

_LEGACY_LAB_COMMANDS = frozenset(
    {
        "evaluate",
        "golden",
        "reference-evaluation",
        "spatial-evaluation",
        "agent-evaluation",
        "agent-audit",
        "showcase-evaluation",
        "retrieval-evaluation",
    }
)


def runtime_directory() -> Path:
    return default_runtime_dir()


def build_console() -> None:
    node = shutil.which("node")
    if node is None:
        raise ValueError("Node.js is required to build the dashboard before starting it.")
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [node, str(root / "scripts" / "build-console.cjs")],
        cwd=root,
        check=False,
    )
    if result.returncode:
        raise ValueError("Console build failed; the dashboard was not started.")


def provider_check(model_id: str | None = None) -> dict[str, object]:
    """Make one explicit hosted transport probe; this does not evaluate answer reliability."""
    from langchain_core.messages import HumanMessage, SystemMessage

    from .budgets import MODEL_TIMEOUT_SECONDS
    from .llm.copilot_cli import CopilotCLIChatModel

    model = CopilotCLIChatModel(runtime_dir=runtime_directory(), model_id=model_id)
    message = model.invoke(
        [
            SystemMessage(
                content=(
                    "This is one synthetic availability check. No tools or data access "
                    "are requested. Respond with the exact outer JSON envelope "
                    '{"kind":"final","value":{"outcome":"available"}}'
                )
            ),
            HumanMessage(content="Confirm the synthetic-only transport probe."),
        ],
        timeout=MODEL_TIMEOUT_SECONDS,
    )
    if not isinstance(message.content, str):
        raise ValueError("Provider probe did not return text")
    parsed = json.loads(message.content)
    if parsed != {"outcome": "available"}:
        raise ValueError("Provider probe returned an unexpected final payload")
    return {"outcome": "available", "mode": "live", "metadata": message.response_metadata}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="subsea",
        description=(
            "Run the supported read-only monitoring console and specialist investigation "
            "workflow with 'subsea serve'. Research experiments are separate under 'subsea lab'."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("migrate", help="Create independent PostgreSQL roles/schema")
    serve = subparsers.add_parser(
        "serve", help="Run the supported console and specialist investigation workers"
    )
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)
    recorded = subparsers.add_parser(
        "serve-recorded", help="Read-only, no-worker QA console for an explicit recorded tenant"
    )
    recorded.add_argument("--tenant", required=True)
    recorded.add_argument("--host", default="127.0.0.1")
    recorded.add_argument("--port", type=int, default=8087)
    probe = subparsers.add_parser("provider-check", help="One explicit synthetic live call")
    probe.add_argument("--mode", choices=["live"], required=True)
    probe.add_argument("--model")
    knowledge = subparsers.add_parser("knowledge", help="Validate and preview advisory knowledge")
    knowledge.add_argument("--path", type=Path)
    knowledge.add_argument("--site", default="northsea")
    knowledge.add_argument("--pack-version", default="pressure-pack-v4-extended")
    generate = subparsers.add_parser("generate", help="Write original synthetic raw data")
    generate.add_argument("--seed", type=int, default=2026)
    generate.add_argument(
        "--scenario", choices=["S1", "S2", "S3", "S4", "S5", "S6", "S7"], default="S1"
    )
    generate.add_argument("--output", type=Path, default=Path("runtime") / "generated")
    ingest = subparsers.add_parser("ingest", help="Create a paused named synthetic replay")
    ingest.add_argument("--fixture-set", choices=["interview"], default="interview")
    ingest.add_argument(
        "--scenario", choices=["S1", "S2", "S3", "S4", "S5", "S6", "S7"], default="S1"
    )
    ingest.add_argument("--mode", choices=["scripted", "live"], default="scripted")
    subparsers.add_parser(
        "lab", help="Research/qualification experiments (not the product workflow)"
    )
    return parser


def main() -> None:
    """Keep historical experiment invocations on one deprecated compatibility route."""
    argv = sys.argv[1:]
    if argv and argv[0] in _LEGACY_LAB_COMMANDS:
        print(
            f"WARNING: 'subsea {argv[0]}' is deprecated; use 'subsea lab {argv[0]}' instead.",
            file=sys.stderr,
        )
        argv = ["lab", *argv]
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        if argv and argv[0] == "lab":
            from .lab_cli import run

            run(argv[1:])
        else:
            parser = build_parser()
            _run_product(parser.parse_args(argv), parser)
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    finally:
        sdk = sys.modules.get("subsea_copilot.llm.copilot_sdk")
        if sdk is not None:
            sdk.close_hosts()


def _run_product(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if args.command == "serve-recorded":
        from dataclasses import replace

        import uvicorn

        from .recorded_console import create_recorded_console

        if args.host not in ("127.0.0.1", "localhost", "::1"):
            parser.error("Recorded QA console may bind only to loopback")
        build_console()
        print(f"Recorded investigation console: http://{args.host}:{args.port}")
        uvicorn.run(
            create_recorded_console(
                replace(Settings.from_env(), host=args.host, port=args.port),
                args.tenant,
            ),
            host=args.host,
            port=args.port,
        )
    elif args.command == "knowledge":
        from .contracts import utc_now
        from .knowledge import DEFAULT_KNOWLEDGE_PATH, load_knowledge, select_knowledge

        packet = select_knowledge(
            load_knowledge(args.path or DEFAULT_KNOWLEDGE_PATH),
            site_id=args.site,
            pack_version=args.pack_version,
            as_of=utc_now(),
        )
        print(packet.model_dump_json(indent=2))
    elif args.command == "provider-check":
        from .store import Store

        probe_result = provider_check(args.model)
        settings = Settings.from_env()
        with Store(settings.database_dsn, settings.tenant_id, settings.site_id) as store:
            store.clear_provider_failure()
        print(json.dumps(probe_result, indent=2))
    elif args.command == "generate":
        from .synthetic import generate_scenario

        data = generate_scenario(args.scenario, args.seed)
        args.output.mkdir(parents=True, exist_ok=True)
        destination = args.output / f"{args.scenario}-{args.seed}.jsonl"
        with destination.open("w", encoding="utf-8") as stream:
            for row in data.records:
                stream.write(row.model_dump_json() + "\n")
        print(f"Synthetic raw records: {destination}")
    elif args.command == "migrate":
        from .runtime.checkpointer import postgres_checkpointer
        from .store import migrate

        settings = Settings.from_env()
        migrate(
            settings.admin_dsn,
            settings.app_password,
            settings.tools_password,
            settings.checkpoint_password,
        )
        with postgres_checkpointer(settings.checkpoint_dsn, setup=True):
            pass
        print(
            "Independent PostgreSQL schema, scoped roles and investigation checkpoints are ready."
        )
    elif args.command == "serve":
        from dataclasses import replace

        import uvicorn

        from .api import create_app

        settings = Settings.from_env()
        host = args.host or getattr(settings, "host", "127.0.0.1")
        port = args.port if args.port is not None else getattr(settings, "port", 8086)
        if host not in ("127.0.0.1", "localhost", "::1"):
            parser.error("This installation may bind only to loopback")
        if isinstance(settings, Settings):
            settings = replace(settings, host=host, port=port)
        build_console()
        print(f"Read-only pressure-monitoring console: http://{host}:{port}")
        uvicorn.run(create_app(settings), host=host, port=port)
    elif args.command == "ingest":
        import uuid

        from .contracts import ReplaySession
        from .store import Store
        from .synthetic import SOURCE_VERSION, generate_scenario

        settings = Settings.from_env()
        dataset = generate_scenario(args.scenario)
        with Store(settings.database_dsn, settings.tenant_id, settings.site_id) as store:
            result = store.create_replay(
                ReplaySession(
                    id="replay-" + uuid.uuid4().hex,
                    scenario=args.scenario,
                    source_version=SOURCE_VERSION,
                    mode=args.mode,
                    epoch=dataset.epoch,
                )
            )
            print(f"Paused synthetic replay: {result.id}")


if __name__ == "__main__":
    main()
