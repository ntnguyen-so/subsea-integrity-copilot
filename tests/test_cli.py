"""Exercise the product/lab boundary without database or hosted model calls."""

import json
import subprocess
import sys
import textwrap
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from subsea_copilot import cli, lab_cli

LAB_COMMANDS = (
    "evaluate",
    "golden",
    "reference-evaluation",
    "spatial-evaluation",
    "agent-evaluation",
    "agent-audit",
    "showcase-evaluation",
    "retrieval-evaluation",
)

IMPORT_GUARD = """
import importlib.abc
import sys

blocked = {
    "subsea_copilot.qualification",
    "subsea_copilot.golden_data",
    "subsea_copilot.golden_evaluation",
    "subsea_copilot.golden_judge",
    "subsea_copilot.golden_publication",
    "subsea_copilot.reference_evaluation",
    "subsea_copilot.spatial_evaluation",
    "subsea_copilot.temporal_evaluation",
    "subsea_copilot.agent_answer_quality",
    "subsea_copilot.evaluation_mapping",
    "subsea_copilot.retrieval_lab",
    "subsea_copilot.showcase_evaluation",
    "fastembed",
}

class BlockLabImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == name or fullname.startswith(name + ".") for name in blocked):
            raise AssertionError("Product startup imported lab dependency: " + fullname)

sys.meta_path.insert(0, BlockLabImports())
"""


def isolated_cli(script):
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(IMPORT_GUARD) + textwrap.dedent(script)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_console_startup_builds_current_sources(monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: "node")
    run = Mock(return_value=CompletedProcess([], 0))
    monkeypatch.setattr(cli.subprocess, "run", run)
    cli.build_console()
    arguments, options = run.call_args
    assert arguments[0] == ["node", str(options["cwd"] / "scripts" / "build-console.cjs")]


def test_console_build_failure_prevents_startup(monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: "node")
    monkeypatch.setattr(cli.subprocess, "run", Mock(return_value=CompletedProcess([], 1)))
    with pytest.raises(ValueError, match="dashboard was not started"):
        cli.build_console()


@pytest.mark.parametrize(
    "arguments",
    [["--help"], ["serve", "--help"], ["serve-recorded", "--help"], ["migrate", "--help"]],
)
def test_product_help_does_not_register_or_import_experiments(arguments):
    result = isolated_cli(
        f"""
        blocked.add("subsea_copilot.lab_cli")
        from subsea_copilot.cli import main
        sys.argv = ["subsea", *{arguments!r}]
        main()
        """
    )
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    assert all(command not in result.stdout for command in LAB_COMMANDS)
    if arguments == ["--help"]:
        assert "specialist" in result.stdout
        for command in (
            "serve",
            "serve-recorded",
            "migrate",
            "ingest",
            "generate",
            "knowledge",
            "provider-check",
        ):
            assert command in result.stdout
        assert "lab" in result.stdout


def test_lab_help_lists_experiments_without_loading_implementations():
    result = isolated_cli(
        """
        from subsea_copilot.cli import main
        sys.argv = ["subsea", "lab", "--help"]
        main()
        """
    )
    assert result.returncode == 0, result.stderr
    assert "subsea lab" in result.stdout
    assert all(command in result.stdout for command in LAB_COMMANDS)
    assert "serve-recorded" not in result.stdout
    assert not result.stderr


def test_serving_does_not_load_lab_dependencies():
    result = isolated_cli(
        """
        blocked.add("subsea_copilot.lab_cli")
        from subsea_copilot import cli
        import subsea_copilot.api as api
        import uvicorn

        application = object()
        cli.build_console = lambda: None
        cli.Settings.from_env = lambda: object()
        api.create_app = lambda settings: application
        calls = []
        uvicorn.run = lambda app, **kwargs: calls.append((app, kwargs))
        sys.argv = ["subsea", "serve", "--host", "localhost", "--port", "9012"]
        cli.main()
        assert calls == [(application, {"host": "localhost", "port": 9012})]
        """
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("command", LAB_COMMANDS)
def test_legacy_aliases_warn_and_forward_once_to_the_same_lab_route(command, monkeypatch, capsys):
    run = Mock()
    monkeypatch.setattr(lab_cli, "run", run)
    monkeypatch.setattr(sys, "argv", ["subsea", command, "--output", "retained"])
    cli.main()
    run.assert_called_once_with([command, "--output", "retained"])
    output = capsys.readouterr()
    assert not output.out
    assert output.err.count("deprecated") == 1
    assert f"subsea lab {command}" in output.err


@pytest.mark.parametrize("prefix", [["lab", "golden"], ["golden"]])
def test_golden_alias_and_lab_dispatch_keep_output_path_and_json(prefix, monkeypatch, capsys):
    writer = Mock(return_value={"passed": True, "receipt": "retained"})
    monkeypatch.setitem(
        sys.modules, "subsea_copilot.golden_data", SimpleNamespace(write_manifest=writer)
    )
    monkeypatch.setattr(sys, "argv", ["subsea", *prefix, "--output", "retained"])
    cli.main()
    writer.assert_called_once_with(Path("retained"))
    output = capsys.readouterr()
    assert json.loads(output.out) == {"passed": True, "receipt": "retained"}
    assert ("deprecated" in output.err) == (prefix == ["golden"])


@pytest.mark.parametrize("accepted", [1, 2])
def test_showcase_lab_keeps_comparison_arguments_and_failure_exit(accepted, monkeypatch, capsys):
    settings = object()
    report = {"summary": {"A1": {"accepted": accepted, "planned": 2}}}
    compare = Mock(return_value=report)
    monkeypatch.setitem(
        sys.modules,
        "subsea_copilot.showcase_evaluation",
        SimpleNamespace(compare=compare, freeze_contract=Mock()),
    )
    monkeypatch.setattr(cli.Settings, "from_env", lambda: settings)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "subsea",
            "lab",
            "showcase-evaluation",
            "--stage",
            "compare",
            "--mode",
            "live",
            "--split",
            "held_out",
            "--case-limit",
            "2",
            "--model",
            "chosen-model",
            "--allow-live",
            "--output",
            "retained",
        ],
    )
    if accepted == 1:
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 1
    else:
        cli.main()
    compare.assert_called_once()
    arguments, options = compare.call_args
    assert arguments == (settings, Path("retained"))
    progress = options.pop("on_progress")
    assert options == {
        "mode": "live",
        "split": "held_out",
        "case_limit": 2,
        "model_id": "chosen-model",
        "allow_live": True,
    }
    output = capsys.readouterr()
    assert json.loads(output.out) == report
    assert not output.err
    progress({"arm": "A1", "accepted": True, "private_evidence": "not progress"})
    assert "private_evidence" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ([], "required: command"),
        (["reference-evaluation"], "required: --split, --output"),
        (["evaluate", "--repetitions", "4"], "invalid choice"),
        (["golden", "--stage", "judge-recorded"], "requires explicit --mode live"),
        (["golden", "--stage", "retry-case"], "needs --mode live and --source-output"),
        (
            ["retrieval-evaluation", "--allow-model-download", "--output", "retained"],
            "--allow-model-download requires --semantic",
        ),
    ],
)
def test_lab_argument_errors_keep_exit_codes_without_loading_experiments(arguments, message):
    result = isolated_cli(
        f"""
        from subsea_copilot.cli import main
        sys.argv = ["subsea", "lab", *{arguments!r}]
        main()
        """
    )
    assert result.returncode == 2, result.stderr
    assert "usage: subsea lab" in result.stderr
    assert message in result.stderr
    assert not result.stdout


def test_lab_errors_keep_cli_failure_status_and_cleanup(monkeypatch, capsys):
    close_hosts = Mock()
    monkeypatch.setitem(
        sys.modules, "subsea_copilot.llm.copilot_sdk", SimpleNamespace(close_hosts=close_hosts)
    )
    monkeypatch.setattr(lab_cli, "run", Mock(side_effect=ValueError("Invalid retained evidence")))
    monkeypatch.setattr(sys, "argv", ["subsea", "lab", "golden"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert capsys.readouterr().err == "ERROR: Invalid retained evidence\n"
    close_hosts.assert_called_once_with()


def test_default_runtime_dir_resolves_explicit_windows_xdg_and_posix_fallbacks(
    tmp_path, monkeypatch
):
    from subsea_copilot.config import default_runtime_dir

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    for key in ("SUBSEA_RUNTIME_DIR", "LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.delenv(key, raising=False)

    assert default_runtime_dir() == tmp_path / "home" / ".local" / "share" / "subsea-copilot"
    assert cli.runtime_directory() == tmp_path / "home" / ".local" / "share" / "subsea-copilot"

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert default_runtime_dir() == tmp_path / "xdg" / "subsea-copilot"

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    assert default_runtime_dir() == tmp_path / "localappdata" / "SubseaCopilot"

    monkeypatch.setenv("SUBSEA_RUNTIME_DIR", str(tmp_path / "explicit"))
    assert default_runtime_dir() == tmp_path / "explicit"
