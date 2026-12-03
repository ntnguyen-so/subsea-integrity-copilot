# Run Subsea Lens locally

Use this guide to install the local dashboard, replay saved cases and run a new
investigation. The [README](../README.md) introduces the project;
[architecture](AGENT_ARCHITECTURE.md) explains its design;
[qualification history](RESULTS.md) retains measured outcomes and failed attempts.

The demo uses synthetic data and read-only investigation tools. Run commands
from the repository root in PowerShell 7. Fresh investigations use hosted inference
and consume your Copilot allowance. New reports supply map findings without a
separate model call; older prose-only reports may need hosted extraction.
Playback and document export use local data.

## Install and start

### Install Windows tools

For a new Windows installation, open **PowerShell as Administrator** and run
the following block. It installs WSL, PowerShell 7, Git, uv, Node.js and
Docker Desktop. Approve the installation and local-script prompts.

```powershell
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned

if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    Install-PackageProvider -Name NuGet -Force | Out-Null
    Install-Module -Name Microsoft.WinGet.Client -Force -Repository PSGallery
    Repair-WinGetPackageManager -AllUsers
}

wsl --install --no-distribution
winget install --id Microsoft.PowerShell --exact --source winget --accept-package-agreements --accept-source-agreements
winget install --id Git.Git --exact --source winget --accept-package-agreements --accept-source-agreements
winget install --id astral-sh.uv --exact --source winget --accept-package-agreements --accept-source-agreements
winget install --id OpenJS.NodeJS.LTS --exact --source winget --accept-package-agreements --accept-source-agreements
winget install --id Docker.DockerDesktop --exact --source winget --accept-package-agreements --accept-source-agreements
```

Restart Windows, then open **PowerShell 7** under your usual account.

### Install the project and open the dashboard

Run this block in PowerShell 7. Complete Docker Desktop's first-run prompts.
The commands clone the project, install Python 3.11 and dependencies, create
local credentials, prepare PostgreSQL and start the server.

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

wsl --update
docker desktop start --timeout 180
docker desktop engine use linux

Set-Location $HOME
git clone https://github.com/ntnguyen-so/subsea-integrity-copilot.git
Set-Location subsea-integrity-copilot
uv sync --locked --python 3.11
npm ci

$secretFile = Join-Path $env:LOCALAPPDATA 'SubseaCopilot\secrets.json'
if (-not (Test-Path -LiteralPath $secretFile)) {
    .\tools\bootstrap.ps1
}
. .\tools\load-environment.ps1
$env:SUBSEA_TELEMETRY_ENABLED = '0'
docker compose up -d --wait db
uv run --no-sync subsea migrate

Write-Host "Dashboard: http://127.0.0.1:8086"
Write-Host "Username: operator"
Write-Host "Password: $env:SUBSEA_OPERATOR_PASSWORD"
uv run --no-sync subsea serve
```

Open **http://127.0.0.1:8086** and sign in as `operator` using the printed
password. This local dashboard login is separate from GitHub sign-in.
Keep the terminal open while using the dashboard.

Keep the credentials private. They are stored in
`%LOCALAPPDATA%\SubseaCopilot\secrets.json` and reused on later starts.
Begin with **Evaluation → Detection** or **Live → Sensor alerts only**.

## Enable new AI investigations

Fresh AI investigations require a signed-in GitHub Copilot account with access
to `gpt-6.1-sol`. The model-access check and new reports consume your allowance.

Press **Ctrl+C** in the server terminal and leave the database running. In that
same terminal, install Copilot, sign in and check model access:

```powershell
npm install --global @github/copilot
copilot login
uv run --no-sync subsea provider-check --mode live --model gpt-6.1-sol
uv run --no-sync subsea serve
```

After a successful check and server startup, choose **Live → S7 →
Agent-assisted investigation**.

## Stop and return later

Press **Ctrl+C** in the server terminal, then stop PostgreSQL:

```powershell
docker compose stop db
```

For a later session, open PowerShell 7 and run:

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
Set-Location (Join-Path $HOME 'subsea-integrity-copilot')
. .\tools\load-environment.ps1
$env:SUBSEA_TELEMETRY_ENABLED = '0'
docker desktop start --timeout 180
docker compose up -d --wait db
uv run --no-sync subsea serve
```

The local credentials and database remain available between sessions.

## Choose a walkthrough

| Path | Requirements | What it demonstrates |
|---|---|---|
| **Evaluation → Detection** | Console and database | Bundled synthetic evaluation, original reports and truth-versus-agent maps. Playback makes no model calls. |
| **Live → Sensor alerts only** | Console and database | Measurements, data quality and anomaly alerts without inference. |
| **Load recorded timeline** | A locally prepared recording library | Saved investigations at their original evidence times, with retained supported, abstained and failed outcomes. |
| **Agent-assisted investigation** | Authenticated Copilot CLI and database/checkpoints | Fresh, bounded specialist investigation and grounding review. Allow several minutes; acceptance is not guaranteed. |

Use the **same scenario, seed and measurement window** when comparing workflows.
S1-S6 have 24 instruments on three segments; S7 has 112 on seven segments.
S7 is the customer brief's selected example; S1 is the smaller code walkthrough.
Neither is a hydraulic or field-accuracy validation.

The [S7 case study](S7_AGENT_INVESTIGATION_DEEP_DIVE.md)
([Tiếng Việt](S7_AGENT_INVESTIGATION_DEEP_DIVE_VI.md)) explains the readings and
saved reports. Use the [measurement reference](S7_SENSOR_DEEP_DIVE.md) for formulas,
[architecture](AGENT_ARCHITECTURE.md) for execution, and
[evaluation method](EVALUATION_DEEP_DIVE.md) for scoring.

Monitoring warnings continue independently of model execution. Agent reports
apply to their pinned windows; inspect report status and evidence at that time.

## Dashboard recorded walkthrough

Choose **Agent-assisted investigation**, a scenario and seed, then **Load recorded timeline**. Use **Play**, the
timeline, **Back/Forward** and **Speed** to review measurements and saved findings.
The main selector offers **5x, 10x, 20x and 30x**, defaulting to 5x.
Faster playback reuses the same saved investigations; it does not accelerate
model inference. Playback waits for each selected frame to load rather than
skipping ahead to repay loading time.

Recorded investigations are exclusive to agent-assisted mode. **Sensor alerts only**
keeps live measurement controls, anomaly/missing-value warnings and raw inspection;
it does not load recorded reports, traces, agent overlays or investigation controls.

The measurement map follows the selected source time. An agent overlay on that
map requires matching evidence; the report retains its explicitly labelled
investigation time. Findings are never backfilled onto earlier windows.
Open a sensor to compare actual readings and report quotations. **Review evidence**
and execution details expose sources, grounding decisions, usage and original
trace links, not private model reasoning.

Switching to **Live investigation** makes no model call by itself. Explicitly
selecting **Run agents at +Xs** creates a fresh investigation in a separate replay
at the chosen endpoint. It does not rewrite or cancel the saved recording.
**Start new run** instead starts ordinary live monitoring.

### Prepare a local recording library

This is optional and makes real hosted calls. A clean clone contains the bundled
Detection evaluation, not the locally generated main-timeline library.
Use a **new output directory** on each recording run. First start the optional
trace services described under [observability](#live-runtime-and-observability);
recording verification requires them.

```powershell
. .\tools\load-environment.ps1
$env:SUBSEA_TELEMETRY_ENABLED = '1'
$env:SUBSEA_TRACE_CONTENT = '1'
$env:SUBSEA_SYNTHETIC_ONLY = '1'
uv run --no-sync subsea provider-check --mode live --model gpt-6.1-sol
uv run --no-sync python tools\verify-s7-agents.py `
  --scenarios S1 S2 S3 S4 S5 S6 S7 --record `
  --checkpoints 95 100 105 110 120 135 150 180 360 `
  --workers 4 --output runtime\recordings-new
uv run --no-sync python tools\prepare-agent-playback.py --runs runtime\recordings-new
```

`--record` requires validated terminal reports, final grounding acceptance and
verified stored traces. Supported reports also need a completed map artifact.
New reports supply reviewed typed findings; older prose reports use extraction.
A reviewed abstention is a valid recording, not a supported physical
diagnosis or leak clearance. Raw manifests and failed attempts remain available.
`--workers` controls checkpoint concurrency, not parallel reasoning inside a root.

Export merges by task ID into `agent-playback.json` in the configured runtime
directory. It reads original database records and makes **no inference calls**.
The library, mappings and trace services must be retained for local playback.
Published recording receipts and their limitations are in [RESULTS.md](RESULTS.md).

To refresh an older library's original trace metadata, stop the dashboard first:

```powershell
uv run --no-sync python tools\prepare-agent-playback.py --refresh-traces
```

This changes trace metadata only; missing original metadata is an error, not
permission to substitute a different execution.

### Prepare missing report mappings

New investigations save their reviewed map findings without another model call.
Preparing a missing mapping for an older prose-only recording is a separate
**hosted** operation:

```powershell
uv run --no-sync python tools\prepare-report-mapping.py --library
```

Use `--retry-failed` only for an explicit retry of preserved failed extractions.
The mapper quotes the accepted report; it does not rerun or rewrite diagnosis.
Mapping failure remains visible without erasing the report.

## Live runtime and observability

The default transport reuses one owned, installed Copilot CLI runtime through the
pinned Python SDK. Each model call creates and deletes an isolated, native-tool-
disabled session. Application tools remain scoped and audited. Authentication,
quota, timeout or grounding failures are explicit; no recording or alternate
transport is silently substituted.

For explicit transport troubleshooting, set
`$env:SUBSEA_COPILOT_TRANSPORT = 'cli'` before server startup. This selects the
older per-call subprocess adapter; there is no automatic transport fallback.

Jaeger and Langfuse are optional for ordinary monitoring. To inspect stored traces:

```powershell
. .\tools\load-environment.ps1
docker compose up -d --wait
docker compose -f docker-compose.langfuse.yml up -d --wait
$env:SUBSEA_TELEMETRY_ENABLED = '1'
$env:SUBSEA_TRACE_CONTENT = '1'
$env:SUBSEA_SYNTHETIC_ONLY = '1'
uv run --no-sync subsea serve
```

Use the task's original trace link and stored-tree verification to check delivery.
The console shows reported usage and a labelled API-equivalent estimate;
Copilot billing is separate, and missing usage stays unknown.

The owned loader enables detailed capture for this synthetic demo. To opt out,
set `$env:SUBSEA_TRACE_CONTENT = '0'` before dot-sourcing it. Content capture
requires both capture and synthetic-only flags. Restart API/worker processes
after changing settings; old traces retain their original content.

In Langfuse, select an observation and open **Preview** for Input/Output,
**Attributes → Metadata** for summaries, or **Log View** for activity order:

| Inspect | Fields and meaning |
|---|---|
| Agent procedure | `execution_procedure`, `workflow.intake.input`: role, required reads, application rules and checkpoint reuse |
| Tool choice | `why_this_call`, `why_these_parameters`, `selection`: application/model origin, public reason, exact arguments, scope and selected sources |
| Parameter provenance | `parameter_provenance`, `declared_source_references`: the model's declared explanation; check references against executed receipts |
| Generation context | `model.context.input`: actual message view, available tools, limits and archived receipts |
| Tool result | `execution`, `result`: execution/acceptance status, original evidence and pagination |
| Review | `accept`/`revise`, reasons, corrections, support references and candidate hash; separate from structural `passed` |
| Handoff | `why_this_handoff`, `why_this_scope`: constrained plan and actual recipient |
| Failure | `error.code`, phase, safe exception type/SQLSTATE and repair feedback |

For summaries without opening every child span, use `agent.selection.summary`
and `agent.tool_calls.input.calls`. Numbered `agent.tool_call.N.*` previews stop
at 64; the structured list remains subject to capture limits. Generations expose
`model.selection.summary`, `model.tool_decision.N.*` and `model.next_step`.
Tool, guardrail and handoff spans expose goals, result summaries and next steps.
An unrecorded public reason remains `not_recorded`.

Required intake, a submitted answer, Python validation and semantic review are
different steps. Submission asks the graph to validate a candidate; a passed
guardrail may validate a review whose decision is still `revise`. Follow the
final task outcome. The [saved S7 trace](S7_AGENT_INVESTIGATION_DEEP_DIVE.md#a-correction-in-the-saved-trace)
shows the distinction.

Captures are redacted and capped at 524,288 characters per field. Oversized
fields retain valid JSON with `capture.truncated`, a fingerprint and a partial
`preview`. Credentials and provider-private reasoning are excluded; the local
telemetry audit is content-free.

When a server holds Python executables open on Windows, use `--no-sync` for
auxiliary commands. Install/restore dependencies before starting the server.

## Data and credentials

The dashboard password and database credentials belong in the local secrets file
created by `tools\bootstrap.ps1`. Keep them out of source control, screenshots
and exported evidence. The operator session is separate from Copilot
authentication. Bind the demonstration to loopback; review authentication,
TLS, access policy and infrastructure before exposing it elsewhere.

Playback and numerical screening use local data. Fresh investigations send
prompts and selected measurements/records to the configured Copilot service.
Report mapping and model judges also make hosted calls. Optional tracing can
retain source content. Use the supplied synthetic data; assess authorization,
provider terms and retention before introducing any real or confidential data.

## If something fails

| Problem | Check and recovery |
|---|---|
| Dashboard unavailable | Keep the serving terminal open; check Docker Desktop and `docker compose ps db`, then inspect the server error |
| Missing local password | Reload `tools\load-environment.ps1`; keep the original secrets file and database together |
| Authentication, quota or model error | Check Copilot sign-in and `subsea provider-check`; preserve the failed attempt before an explicit new run |
| Failed or withheld investigation | Open task detail and its earliest child error, receipts and review rounds; retain task/input IDs and spent allowance |
| Accepted report with missing overlay | Check the separate mapping status and report quotations; prepare older mappings explicitly |
| Empty trace Preview | Inspect task receipts/casefile; earlier uncaptured content cannot be recovered by toggling capture |
| Missing recording library | Use bundled Detection playback or explicitly prepare a new library; the app does not silently substitute saved output for fresh inference |

Preserve failed artifacts and use a new output directory for a rerun. Restart
processes after changing code or settings. Avoid deleting database volumes or
resetting budgets to make a run appear successful. Detailed read-only endpoints
and the saved failure-review example are in the [S7 case study](S7_AGENT_INVESTIGATION_DEEP_DIVE.md#inspect-a-saved-execution).

## Reproduce evaluation

Use new output paths and retain every first attempt and explicit retry.
Historical results belong to their recorded policy, prompts, model and input
hashes; they do not automatically qualify current code.

### Detection and spatial findings

```powershell
. .\tools\load-environment.ps1
$env:SUBSEA_TRACE_CONTENT = '1'
$env:SUBSEA_SYNTHETIC_ONLY = '1'
uv run --no-sync subsea lab spatial-evaluation --split development `
  --seed 20261109 --output eval\results\spatial-development-new
# Freeze code/prompts before the separate held-out measurement run.
uv run --no-sync subsea lab spatial-evaluation --split held_out `
  --seed 20261110 --output eval\results\spatial-held-out-new
# Start all three independent suites together (eight network workers).
uv run --no-sync subsea lab spatial-evaluation --suite all --split held_out `
  --seed 20261110 --output eval\results\spatial-all-new
```

`--suite all` starts every suite without a shared worker cap and publishes
finished suites through one writer. Each network advances in order and holds
source time through investigation and admission: queued future checkpoints are
not idle workers. Independent model calls share a warm SDK runtime; only
session-file cleanup is serialized, without serializing inference.

This makes fresh hosted investigations and truth-blind report-mapping calls.
Independent synthetic labels, missed findings, failures and withheld intervals
remain in deterministic scoring denominators. A `held_out` label is not an
independently authored customer trial. See the report for metric boundaries.

### Agent answer quality

```powershell
uv run --no-sync subsea agent-evaluation --split all `
  --output runtime\agent-evaluation-new
```

The eight authored factual-reference cases are in
[`agent-reliability-cases.json`](../fixtures/synthetic/agent-reliability-cases.json).
Factual checks and the six advisory model-review dimensions are separate.
Judge opinions do not establish expert agreement or field reliability.
Every selected case starts concurrently; its reviewer waits for its own answer.

### Historical comparators and specialist checks

For the matched fixed-versus-agent protocol and commands, use
[AGENT_EVALUATION.md](AGENT_EVALUATION.md). Additional CLI paths are available
through `uv run --no-sync subsea --help`: `reference-evaluation`, `golden`,
`evaluate` and `agent-audit`. These have distinct scopes; do not merge their
scores or mistake scripted contract checks for hosted trials.

## Development checks

Run the reusable check script from the repository root:

```powershell
pwsh -File tools\check.ps1
pwsh -File tools\check.ps1 -Integration
```

The default runs lint, format checks, mypy, offline pytest, TypeScript checking
and the frontend build. `-Integration` adds scripted integration tests using an
ephemeral loopback PostgreSQL container, fresh credentials and a separate runtime.
It preserves the existing database/runtime and uses the cached pinned PostgreSQL
16 image. See [the script](../tools/check.ps1) for prerequisites and cleanup.

Browser tests need the console and installed Chrome; start the server again first:

```powershell
npx playwright test console.spec.ts investigation-playback.spec.ts --reporter=line
```

Specs explicitly opt in to hosted checks; read their prerequisites before enabling
them. Record results for the actual checkout and keep hosted trials separate from
scripted software checks.

## Interview materials

Use the [project brief](ONE_PAGE_BRIEF.md) and its
[PDF](ONE_PAGE_BRIEF.pdf) for a short overview.
Open [INTERVIEW_DECK.html](INTERVIEW_DECK.html) in Chrome/Edge with `assets/`
alongside it. [INTERVIEW_DECK.pdf](INTERVIEW_DECK.pdf) is the print export.
The deck is a presentation snapshot; the [architecture guide](AGENT_ARCHITECTURE.md#read-the-implementation)
and experiment ledger provide current implementation detail.

Rebuild locally without inference:

```powershell
$env:UV_NO_SYNC = '1'  # Dependencies are already installed; leave running services alone.
node scripts\render-system-guide.cjs --all
npm run deck:pdf
npm run deck:test
```

The renderer uses project Python's `markdown-it`, installed Chrome/Playwright
and the existing `uv --with pymupdf==2.1` PDF-link normalization path. Retained
guides use ordinary code formulas and local illustrations, with embedded images
for offline reading. Markdown is the authored source; regenerate HTML/PDF
whenever it changes. The deck also checks page containment and offline navigation.
Figure export reads the existing pack and evidence fixture without rewriting
their provenance. Refresh those inputs explicitly with
`uv run --no-sync python scripts\export-brief-evidence.py` only when intentionally
regenerating the synthetic source.

Use recorded cases for predictable timing. Label fresh investigations as live
and preserve their actual outcome.
