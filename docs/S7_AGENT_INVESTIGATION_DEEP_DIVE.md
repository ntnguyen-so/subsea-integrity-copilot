# Why S7 needs more than a red dot

I built Subsea Lens to help an engineer distinguish unusual pressure from a
likely explanation. This saved example shows why: P2, P7 and P5 all have alerts,
but their measurements and records point to different next checks.

[HTML](S7_AGENT_INVESTIGATION_DEEP_DIVE.html) ·
[PDF](S7_AGENT_INVESTIGATION_DEEP_DIVE.pdf) ·
[Tiếng Việt](S7_AGENT_INVESTIGATION_DEEP_DIVE_VI.md)

## Fix the case before comparing

S7 has seven 1600 m sections and 112 pressure instruments. This case uses seed
2026, measurement window `[60,120)` and source clock 125. “Current pressure”
below means the median usable value over `[115,120)`. The normal level is each
instrument's separate baseline median.

There are 6623 usable observations out of 6720 expected, about 98.56%.
That is observation coverage; the saved health review is partial.
The [measurement reference](S7_SENSOR_DEEP_DIVE.md) explains screening using
the earlier `[50,110)` window.

Two saved reports use the same measurement hash but propose different inspection
intervals:

| Saved execution | Root task | P5 recommendation |
|---|---|---|
| [A: archived report](evidence/diagnosis-first-v2-S7-120.json) | `95178929-c75b-5f84-9507-d9195a336311` | 600–1000 m, using neighbor midpoints |
| [B: trace audit](evidence/s7-langfuse-trace-debug-summary.json) | `8801bed8-10f2-53c1-9c08-9e8ad1dcdc2e` | 700–900 m, focusing on the strongest stations |

Both use input hash:

```text
ec4ffee81a413d9a78368b137bf29328b35704c34d76bb96a377dd4fe0177e00
```

The reports are historical development results, explained here without new
inference. Equal measurements do not freeze model wording, follow-up reads or
inspection proposals. Both intervals are proposed priorities for human review.

## Compare the records with the readings

Operating history comes from the authored
[synthetic log](../fixtures/synthetic/extended-operational-history.json).
The application loads it into database history; permitted tools discover
records with `history.search` and open original bodies with `history.read`.
`history.compare` calculates pressure comparisons.

| Record | What it says | What to check |
|---|---|---|
| `OP-P2-EXTENDED-001` | P2 pressure-setting change at 90–145 s, about +0.4 bar | Branch, timing, magnitude and availability |
| `MAINT-P7-GW-002` | Approved test on `gateway-P7-0`, about -0.75 bar | Shared equipment and current revision; it supersedes `MAINT-P7-GW-001` |
| `DRAFT-P5-EXTENDED-001` | Proposed P5 valve exercise | Approval and evidence that it actually occurred |

The P2 record becomes available at second 100, so clock 125 can use it.
Future records stay excluded. The log remains incomplete: an absent entry
leaves uncertainty about operations.

## P2: check the operating explanation

| Instrument | Normal, bar | Current, bar | Change |
|---|---:|---:|---:|
| P2-ST1-A | 79.08 | 79.47 | +0.39 |
| P2-ST1-B | 79.09 | 79.52 | +0.43 |

The common upward change agrees with the record's +0.4 bar transition starting
at 90 s. It supports an operating explanation for that pattern. P2-ST2-A's
isolated spikes still need their own attention, and recovery at second 145
lies beyond this window.

## P7: check the shared measurement path

Odd stations 1/3/5/7 share `gateway-P7-0`; even stations use `gateway-P7-1`.
Eight agreeing A/B instruments can therefore share one conversion error.

| Instrument | Gateway | Normal, bar | Current, bar |
|---|---|---:|---:|
| P7-ST1-A | 0 | 79.09 | 78.32 |
| P7-ST1-B | 0 | 79.08 | 78.32 |
| P7-ST2-A | 1 | 78.89 | 78.88 |
| P7-ST2-B | 1 | 78.89 | 78.90 |

The affected group, timing and approximate 0.75 bar offset fit the approved
calibration test. This makes the shared measurement path worth checking.
Agreement among those eight readings supplies less independent evidence than
the count alone suggests; a simultaneous physical event remains possible.

## P5: prioritize the stronger local loss

Compare departures from each instrument's own normal reference:

| Position on P5 | A drop, bar | B drop, bar | Gateway |
|---|---:|---:|---|
| 500 m, ST3 | 1.0046 | 0.9905 | 0 |
| 700 m, ST4 | 1.3273 | 1.3527 | 1 |
| 900 m, ST5 | 1.3194 | 1.2966 | 0 |
| 1100 m, ST6 | 0.9215 | 0.9165 | 1 |

The strongest losses are around 700 and 900 m, across two gateways. Neighboring
stations also lose pressure, but less. At 700 m, A/B medians fall from
77.60/77.63 bar over `[90,105)` to 77.19/77.16 over `[105,120)`.
The persistence, paired behavior and spatial pattern support inspection
priority. The unapproved valve proposal supplies no confirmation of an
operating action.

![P5 stations and archived example A's inspection interval](images/s7-agent-inspection-story.svg)

Report A places boundaries halfway to the weaker neighboring stations:
`(500+700)/2 = 600 m` and `(900+1100)/2 = 1000 m`.
That is a 400 m planning interval. Report B instead chooses 700–900 m and keeps
500–1100 m as comparison context. The current model path has no mandatory
midpoint formula, and neither recommendation measures the physical source.

## A correction in the saved trace

Trace B is `f96023e059e6586f6f9e136bf65cc8ba`.
Its [local Langfuse link](http://127.0.0.1:3001/project/subsea-copilot/traces/f96023e059e6586f6f9e136bf65cc8ba)
requires the original trace service. The portable
[audit](evidence/s7-langfuse-trace-debug-summary.json) retains identifiers and findings.

The saved execution uses `llm-diagnosis-v1`, `engineer-v2` and
`semantic-grounding-v2`. It contains 67 observations: 5 agent attempts,
10 model generations, 45 tool calls and 7 code guardrails. Three coordinator
attempts plus two specialist attempts account for the five agent observations.
The first coordinator span ends while waiting on children.

Of the tools, 36 were required intake and nine were model-selected follow-up.
Quality used six required calls, diagnosis 15 required plus nine selected,
and coordinator synthesis 15 required. Diagnosis's four model calls and
24 tools account for 29 children after its guardrail is included.

Initial comparisons covered all instruments in batches of 24/24/24/24/16,
using start/split/end 0/60/120 with paired usable data. A selected follow-up used
80/100/120 for 24 instruments to check stuck-like behavior and finer patterns.
These are distinct from the monitoring window and the offline illustration.

The first report draft said:

> some archived comparison bodies were unavailable

The source material did not establish that claim. Review returned `revise`;
the author removed it, then the next review returned `accept`.
All seven structural guardrails passed, including validation of the review
that requested revision. The final report retains the real limitations:
synthetic data, partial health review and incomplete operating logs.

All 67 trace observations have null Input/Output. Activity names and times
come from Langfuse; the document bodies, disputed sentence and review decisions
were checked against persisted execution data attached to that trace.
The database duration is 202.051 seconds; the trace spans about 199.748 seconds
because their endpoints differ.

## Inspect a saved execution

While signed into the local dashboard, open:

```text
/api/tasks/8801bed8-10f2-53c1-9c08-9e8ad1dcdc2e
/api/tasks/76aec3ef-0dd2-5c30-ad8d-81efda5858dc
/api/tasks/8801bed8-10f2-53c1-9c08-9e8ad1dcdc2e/casefile
/api/tasks/8801bed8-10f2-53c1-9c08-9e8ad1dcdc2e/trace
```

These require the original database. Root detail includes tasks, child
identities, receipts, harness events, review and mapping. Open child detail for
specialist receipts. Match task IDs to `attributes.task_id` and call IDs to
`attributes.call_id`; observation IDs identify trace nodes, not database calls.

1. Check scenario, window, source clock and input hash first.
2. Read final task state and the earliest meaningful child/tool error.
   `WAITING_ON_CHILD` describes progress; `FAILED` describes unsuccessful
   execution; `ABSTAINED` retains reviewed uncertainty.
3. Check every review decision and the original source for a disputed sentence,
   even when structural checks pass.
4. If only the overlay is wrong, compare mapping status, report hash and
   quotations with the accepted answer.

Provider auth/quota/timeouts, rejected tools, `grounding_rejected`,
`budget_blocked` and storage failures are execution diagnostics. Preserve the
task/source identities and failed attempt before a separately identified rerun.
Casefiles serve accepted or abstained handoffs; task detail and logs serve
failed execution.

Trace export acceptance alone does not establish stored delivery. Empty old
capture cannot be recovered by enabling a flag later. See
[observability and privacy](DEMO_DETAILS.md#live-runtime-and-observability)
for current capture controls and sanitized diagnostics.

## Reproduce the measurements offline

The [measurement receipt](evidence/s7-agent-deep-dive-measurements.json)
and archived report remain available without the original services. Run:

```powershell
@'
import json
from pathlib import Path
from subsea_copilot.diagnostics import analyze_window
from subsea_copilot.ingest import normalize_records
from subsea_copilot.synthetic import generate_scenario

source = generate_scenario("S7", seed=2026, duration_seconds=125)
snapshot = analyze_window(
    source.pack, normalize_records(source.baseline, source.pack),
    normalize_records(source.records, source.pack),
    "s7-agent-guide", 120, 125, source.epoch, screening_only=True,
)
archived = json.loads(
    (Path("docs") / "evidence" / "diagnosis-first-v2-S7-120.json")
    .read_text(encoding="utf-8")
)
assert snapshot.input_hash == archived["input_hash"]
summaries = {
    item.sensor_id: item.value for item in snapshot.evidence.values()
    if item.kind == "channel_summary"
}
for station in [3, 4, 5, 6]:
    values = [
        summaries[f"P5-ST{station}-{side}"]["recent_5s_pressure_drop_bar"]
        for side in ["A", "B"]
    ]
    print(station, *(round(value, 4) for value in values))
'@ | uv run --no-sync python -
```

This checks the shared measurement hash and the four P5 rows above. It calls
neither a model nor a database. The example uses simulated evidence;
engineers would still need physical checks to establish cause and location.
