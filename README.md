# Subsea Lens

I built Subsea Lens to help an integrity engineer investigate pressure alerts on
a subsea pipeline. It brings measurements, operating records and AI-written
reports into one dashboard, so the engineer can compare possible leaks with
sensor faults and operating changes.

The project is a local demonstration using simulated data. Its reports help an
engineer decide what to check next. Field validation, deployment hardening and
safety approval would be separate work before operational use.

[Run it locally](docs/DEMO_DETAILS.md#install-and-start) ·
[How it works](docs/AGENT_ARCHITECTURE.md) ·
[Follow an example](docs/S7_AGENT_INVESTIGATION_DEEP_DIVE.md)

## From an alert to an inspection priority

The S7 example has seven connected sections, 112 pressure instruments and
11.2 km of simulated pipeline. A pressure drop occurs alongside sensor faults,
missing readings and an operating change.

![Pressure alerts and missing readings across the S7 network](docs/assets/brief-sensor-alerts.png)

Sensor Quality checks measurement reliability. Event Diagnosis compares possible
causes with the readings and operating records. The Response Coordinator writes
a source-linked report; a separate review checks its claims against the evidence.
These roles run in sequence, with bounded corrections when a check fails.
Code selects the stages; no planning-model call is needed. New reports carry
reviewed map findings, so displaying their overlays needs no second model.

![A saved report highlights P5 and separate instrument concerns](docs/assets/brief-agent-assisted.png)

This saved report recommends inspecting P5 at 700–900 m from its start. The
marking describes that report's recommendation, rather than a measured leak
boundary. The engineer can open its sources and compare the readings.

## Run the demo

Follow the [setup guide](docs/DEMO_DETAILS.md#install-and-start) for Windows tools,
dependencies, local credentials and PostgreSQL. For an existing installation,
open PowerShell 7 in the repository root:

```powershell
. .\tools\load-environment.ps1
$env:SUBSEA_TELEMETRY_ENABLED = '0'
docker desktop start --timeout 180
docker compose up -d --wait db
uv run --no-sync subsea serve
```

Open **http://127.0.0.1:8086** and sign in as `operator` with your generated
local password. **Evaluation → Detection** plays bundled reports without model
calls. **Live → Sensor alerts only** shows simulated measurements.
Fresh investigations require [Copilot setup](docs/DEMO_DETAILS.md#enable-new-ai-investigations)
and consume your allowance. “Live” refers to a new simulated run.

Press **Ctrl+C** to stop the server, then run `docker compose stop db`.

## How I evaluate it

I test simulated leaks, sensor faults, missing readings and operating changes.
The [evaluation method](docs/EVALUATION_DEEP_DIVE.md) compares source-matched
reports with synthetic labels that stay out of the agents' input.
Detection quality, source support and execution failures are checked separately;
an accepted report is not proof of a correct diagnosis.

## Read more

| Guide | What it covers |
|---|---|
| [Setup and use](docs/DEMO_DETAILS.md) | Installation, saved versus fresh runs, privacy, recovery and checks |
| [Architecture](docs/AGENT_ARCHITECTURE.md) | Agents, evidence tools, review and durable execution |
| [S7 case study](docs/S7_AGENT_INVESTIGATION_DEEP_DIVE.md) · [Tiếng Việt](docs/S7_AGENT_INVESTIGATION_DEEP_DIVE_VI.md) | Why P2, P7 and P5 need different explanations |
| [Measurement reference](docs/S7_SENSOR_DEEP_DIVE.md) | Units, anomaly formulas, missing data and timing |
| [Evaluation method](docs/EVALUATION_DEEP_DIVE.md) | Hidden truth, report extraction and scoring |

## Check changes

```powershell
pwsh -File tools\check.ps1
pwsh -File tools\check.ps1 -Integration
```

The first command runs offline regressions and static/build checks.
`-Integration` adds scripted tests in an isolated loopback PostgreSQL container.
See [development checks](docs/DEMO_DETAILS.md#development-checks) for prerequisites.
