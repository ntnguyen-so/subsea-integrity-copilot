# Subsea Lens

Subsea Lens helps an integrity engineer decide what to do after a subsea
pressure alert: inspect a pipeline interval, investigate a sensor or operating
change, or wait for more evidence. Measurements, operating records, agent
findings, and source links stay in one workspace.

The public repository runs locally on synthetic pressure scenarios. It includes
operator login, row-level tenant and site isolation, bounded agent execution,
original-source review, durable checkpoint recovery, and OpenTelemetry tracing.

[60-Second Quickstart](#60-second-quickstart) ·
[Architecture](docs/AGENT_ARCHITECTURE.md) ·
[S7 case study](docs/S7_AGENT_INVESTIGATION_DEEP_DIVE.md) ·
[Evaluation](docs/AGENT_EVALUATION.md)

## How an alert becomes an inspection priority

The S7 scenario models seven connected sections, 112 pressure instruments, and
11.2 km of synthetic pipeline. A localized pressure drop occurs alongside
sensor faults, missing readings, and an operating change.

![Pressure alerts and missing readings across the S7 network](docs/assets/brief-sensor-alerts.png)

Incoming readings pass through unit normalization, arrival-gated 60-second
windows, and immutable PostgreSQL snapshots. Application code selects the
investigation sequence with no planning-model call:

1. **Sensor Quality** checks missing, rejected, and erratic readings.
2. **Event Diagnosis** compares possible causes against measured profiles,
   network topology, and incident-time operating records.
3. **Response Coordinator** writes a source-linked report with typed map
   findings.
4. **Grounding Reviewer** checks claims and map findings against the original
   read receipts in a separate prompt, with up to three bounded revisions.

New reports include reviewed map findings, so map overlays render
deterministically with no second extraction model call.

![Saved report marking P5 and separate instrument concerns](docs/assets/brief-agent-assisted.png)

This saved report recommends inspecting P5 at 700-900 m from its start. The
overlay marks that report's recommendation. It is not a measured leak boundary.
An engineer can open the underlying receipts and compare raw readings directly.

## Evaluation summary

Two separate cohorts measure workflow reliability and baseline trade-offs on
synthetic data:

- **Historical 66-checkpoint rerun (earlier runtime before runtime
  simplification):** across 66 development alerts, the specialist workflow
  produced **38 source-supported inspection recommendations** and **28 reviewed
  abstentions**, passing **792/792** operational checks for source support,
  resource bounds, recovery, data isolation, and traceability. Outcomes matched
  the original 41/25 recordings on 63/66 checkpoints, and all 20/20 originally
  positive leak cases kept the same pipeline and leak assertion. Because this
  cohort predates the current simplified runtime, it is historical stability
  evidence and does not qualify the current runtime or field accuracy.
- **Matched deterministic baseline (18-case benchmark):** on matched synthetic
  evidence, the deterministic quality-aware fixed workflow delivered **18/18**
  rubric-correct reports at **0.562s p50** with zero LLM calls. The hosted
  specialist workflow delivered **15/18** on first attempt at **129.42s p50**,
  with all three failures withheld. On the separate 24-case family-separated
  regression, the specialist workflow supported **7/24** cases and abstained on
  **17/24**. For known repetitive workflows, the fixed baseline is faster and
  more reliable. Agents add value only where open-ended multi-source
  investigation is needed under fail-closed review.

See [agent evaluation](docs/AGENT_EVALUATION.md),
[experiment ledger](docs/AGENT_SHOWCASE_RESULTS.md), and
[scoring method](docs/EVALUATION_DEEP_DIVE.md) for full denominators, failures,
and metric definitions.

## 60-Second Quickstart

Prerequisites: Python 3.11, [uv](https://docs.astral.sh/uv/), Node.js 22+, and
Docker with Compose.

### Linux / macOS (bash)

```bash
cp .env.example .env
# Edit .env and replace the placeholder SUBSEA_*_PASSWORD values.
set -a && source .env && set +a
uv sync --locked --python 3.11 && npm ci
docker compose up -d --wait db
uv run --no-sync subsea migrate
uv run --no-sync subsea ingest --scenario S7 --mode scripted
uv run --no-sync subsea serve
```

### Windows (PowerShell 7)

```powershell
Copy-Item .env.example .env
# Edit .env and replace the placeholder SUBSEA_*_PASSWORD values.
Get-Content .env | Where-Object { $_ -match '^\s*[^#][^=]*=' } | ForEach-Object {
  $k, $v = $_ -split '=', 2
  Set-Item "Env:$($k.Trim())" $v.Trim()
}
uv sync --locked --python 3.11
npm ci
docker compose up -d --wait db
uv run --no-sync subsea migrate
uv run --no-sync subsea ingest --scenario S7 --mode scripted
uv run --no-sync subsea serve
```

For automated Windows secret generation, run `tools\bootstrap.ps1` and
`. .\tools\load-environment.ps1` (see the
[setup guide](docs/DEMO_DETAILS.md#install-and-start)).

Open **http://127.0.0.1:8086** and sign in as `operator` with your configured
`SUBSEA_OPERATOR_PASSWORD`. **Evaluation -> Detection** replays saved reports
with zero model calls, and **Live -> Sensor alerts only** runs the seeded S7
synthetic pressure stream locally. Fresh AI investigations require
[Copilot CLI setup](docs/DEMO_DETAILS.md#enable-new-ai-investigations) and use
hosted inference. Press **Ctrl+C** to stop the server, then run
`docker compose stop db`.

## Check changes

CI runs the offline and PostgreSQL integration suites in
[`.github/workflows/checks.yml`](.github/workflows/checks.yml). Locally:

```bash
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync mypy src
uv run --no-sync pytest -m "not integration and not live" --disable-socket -q
npm run typecheck
npm run build
```

On Windows, the check script runs the same offline suite or adds an isolated
loopback PostgreSQL container for integration tests:

```powershell
pwsh -File tools\check.ps1
pwsh -File tools\check.ps1 -Integration
```

See [development checks](docs/DEMO_DETAILS.md#development-checks) for details.

## Documentation

| Guide | What it covers |
|---|---|
| [Setup and use](docs/DEMO_DETAILS.md) | Linux/macOS/Windows setup, saved vs. fresh runs, privacy, recovery, and checks |
| [Architecture](docs/AGENT_ARCHITECTURE.md) | Specialist stages, read-only evidence tools, grounding review, and durable execution |
| [S7 case study](docs/S7_AGENT_INVESTIGATION_DEEP_DIVE.md) | Why P2, P7, and P5 require different explanations in the same window |
| [Measurement reference](docs/S7_SENSOR_DEEP_DIVE.md) | Units, MAD anomaly scoring, missing data, and arrival watermarks |
| [Agent evaluation](docs/AGENT_EVALUATION.md) | Historical 66-checkpoint rerun, fixed-vs-agent benchmark, and fault checks |
| [Experiment ledger](docs/AGENT_SHOWCASE_RESULTS.md) | Single-investigator vs. specialist comparison and local lexical/hybrid retrieval lab |
| [Scoring method](docs/EVALUATION_DEEP_DIVE.md) | Hidden synthetic truth, truth-blind extraction, and TP/FP/FN scoring |
