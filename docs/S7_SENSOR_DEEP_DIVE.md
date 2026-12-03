# From a pressure reading to an alert

I built the measurement pipeline to keep the units, arrival time and normal
reference behind each alert visible. This reference follows S7, seed 2026,
window `[50,110)`, assessed at source clock 115 seconds.

[S7 investigation](S7_AGENT_INVESTIGATION_DEEP_DIVE.md) ·
[HTML](S7_SENSOR_DEEP_DIVE.html) · [PDF](S7_SENSOR_DEEP_DIVE.pdf)

## The network and reference

S7 has seven 1600 m sections, eight stations per section and two pressure
instruments per station: 112 instruments across 11.2 km. Stations lie at
100, 300, 500, 700, 900, 1100, 1300 and 1500 m. `P5-ST4-A` means section P5,
station 4 at 700 m, instrument A.

P1 connects to P2/P3; P2 connects to P4/P5; P3 connects to P6/P7. A/B pairs
share a gateway, and multiple stations can share that measurement path.
Coordinates are local metres; chainage is distance along a section from its start.

The generator creates 60 baseline readings per instrument at seconds -60
through -1, separately from replay at second 0 onward. Epoch is
`2026-01-01T00:00:00Z`. Replay never updates this fixed reference.
“Normal” is the synthetic input's declaration; field use would need an
independently verified reference and an operating-regime/retraining policy.

The simulator's nominal pressure in bar is:

```text
80 - 0.001 * chainage_m - (0.8 outside P1, otherwise 0)
   + Gaussian noise + 0.02 * sin(second / 18)
```

Noise standard deviation is `0.04 * noise_multiplier`, with a seeded multiplier
between 0.8 and 1.25. For `P5-ST4-A`, the nominal center before noise is 78.5 bar.
These are illustrative signal recipes rather than a calibrated hydraulic model.

## Normalize before scoring

Raw messages retain sensor/channel identity, value, unit, observation time,
arrival time and original source. Named timezones become UTC. Pressure becomes bar:

| Incoming unit | Multiply by |
|---|---:|
| bar | 1 |
| kPa | 0.01 |
| MPa | 10 |
| Pa | 0.00001 |

`P5-ST4-A` at +92 s arrives as `7814.290318 kPa`, or `78.142903 bar`.
The original payload and transformations remain auditable.

| Validity | Treatment |
|---|---|
| `usable` | Numeric pressure accepted for scoring when a baseline exists |
| `missing` | Absent value or recognized sentinel; contributes no usable observation |
| `malformed` | Invalid payload, timestamp, unit or sensor/channel |
| `impossible` | Outside the declared 0–250 bar validation range |
| `conflicted` | Contradictory payloads for the same source identity |

Recognized missing values include `None`, numeric/string `-9999`, `"null"` and
`"n/a"`. Exact duplicates are ignored; conflicting versions quarantine the
previously accepted version too. Usable pressure may still be anomalous:
77 bar can pass physical validation while differing greatly from its reference.

## Calculate the anomaly score

For each instrument's usable baseline values:

```text
center = median(baseline)
MAD = median(abs(value - center))
scale = max(1.4826 * MAD, 0.04 bar)
score = (current_pressure - center) / scale
anomalous = abs(score) >= 5
```

`1.4826` is approximately `1 / 0.67449`: for Gaussian observations, the median
absolute distance from the center is about `0.67449 * standard_deviation`.
The multiplier puts MAD on a comparable scale. The 0.04 bar floor is a chosen
demo policy, preventing nearly constant baselines from creating tiny thresholds.
It needs calibration against real resolution, variability and false/missed alerts.

For `P5-ST4-A`, the fitted center is `78.48589872544227 bar`,
MAD is about `0.031118 bar`, and scale is `0.04613534888082826 bar`.
Its anomaly band is approximately `[78.255222,78.716575] bar`.
The +92 s reading has score -7.43 and remains usable.

![Selected actual pressure readings and the fixed reference band](images/s7-pressure-example.svg)

| Replay second | Pressure, bar | Score | Anomalous |
|---|---:|---:|---|
| 89 | 78.456268 | -0.64 | No |
| 90 | 78.499409 | +0.29 | No |
| 91 | 78.345583 | -3.04 | No |
| 92 | 78.142903 | -7.43 | Yes |
| 100 | 77.488548 | -21.62 | Yes |
| 109 | 77.191850 | -28.05 | Yes |

The simulated disturbance starts at +90 s, but this instrument first crosses
the threshold at +92 s. Scores are signed departures, with no probability or
field-validated false-alarm guarantee attached.

## Count usable and missing observations

The default 60-second window advances every 5 seconds. `[50,110)` includes
integer seconds 50 through 109; overlapping windows reuse some observations.

```text
expected = ceil(window_seconds / sample_interval_seconds) = 60
missing = max(0, expected - distinct_usable_timestamps)
```

Counts use distinct event timestamps. This aggregate coverage rule assumes the
demo's regular sampling; irregular field streams need an appropriate policy.
Missing data means unknown pressure.

![Expected, received and usable observations for three S7 instruments](images/s7-coverage-example.svg)

| Instrument | Expected | Received | Usable | Missing | Anomalous |
|---|---:|---:|---:|---:|---:|
| P5-ST4-A | 60 | 60 | 60 | 0 | 18 |
| P3-ST5-B | 60 | 53 | 53 | 7 | 0 |
| P4-ST8-A | 60 | 60 | 54 | 6 | 0 |

`P3-ST5-B` sends no message at 90, 93, 96, 99, 102, 105 and 108.
`P4-ST8-A` sends missing sentinels at 92, 96, 100, 104 and 108, plus a generated
null at 51. Received and usable therefore answer different questions.
Malformed, impossible and conflicted records are also counted as
`hard_excluded`; missing already reflects their lack of usable timestamps.

For `P5-ST4-A`, anomalous seconds 92–109 form an 18-second run `[92,110)`.
The window's maximum absolute score is 28.048974, with zero isolated spikes.
Generic persistence counts either direction; directional runs are calculated
separately.

## Keep clocks and thresholds separate

A record belongs to a window by `observed_at` and becomes available only after
`received_at`. With five seconds of allowed lateness, `watermark = source_clock - 5`.
At clock 115, the window ending at 110 can complete. A later arrival can revise
a recent window within the default 120-second horizon relative to the watermark.
The original evidence stays immutable.

Warm-up applies before a full window, before endpoint plus lateness, or without
enough baseline data. The first complete window is normally eligible at
endpoint 60/source clock 65. An unassessed instrument has no health verdict.

| Mechanism | Default condition |
|---|---|
| Sample anomaly | `abs(score) >= 5` |
| Dashboard anomaly flag | `anomaly_count > 0` |
| Dashboard missing/invalid flag | `missing > 0 or hard_excluded > 0` |
| Separate monitoring missing-data signal | `missing > expected * 0.1` |
| Sustained-pattern analysis | 15 seconds of persistence |
| Legacy deterministic instrument participation | At least 60% usable coverage |

Six missing readings out of 60 trigger the dashboard flag but do not exceed
10%; seven do. An instrument can carry both anomaly and missing flags.
`QualityReport.status == NORMAL` describes its coverage/degradation rules,
rather than guaranteeing normal pressure.

## What screening leaves unresolved

S7 combines a P2 operating rise, a P7 gateway offset, a P5 pressure-loss pattern,
individual drift/spikes/stuck readings and missing data. Correlated instruments
can share an error. Quiet numerical alerts also cannot establish the absence
of a smaller or masked physical event.

Fresh measurement-only investigations compare these possibilities with
readings and records. Historical `event.assess`/`location.fit` helpers have
their own gates on legacy deterministic paths. They are separate from the
current model's cause and inspection reasoning.

## Reproduce without a server or model

Run in PowerShell from the repository root with project dependencies installed:

```powershell
@'
from subsea_copilot.diagnostics import analyze_window
from subsea_copilot.ingest import normalize_records
from subsea_copilot.synthetic import generate_scenario

source = generate_scenario("S7", seed=2026, duration_seconds=115)
snapshot = analyze_window(
    source.pack,
    normalize_records(source.baseline, source.pack),
    normalize_records(source.records, source.pack),
    "s7-measurements", 110, 115, source.epoch, screening_only=True,
)
for finding in snapshot.quality.findings:
    if finding.sensor_id in {"P5-ST4-A", "P3-ST5-B", "P4-ST8-A"}:
        print(finding)
'@ | uv run --no-sync python -
```

Read [ingestion](../src/subsea_copilot/ingest.py),
[anomaly scoring](../src/subsea_copilot/anomaly.py),
[window analysis](../src/subsea_copilot/diagnostics.py) and
[monitor scheduling](../src/subsea_copilot/monitoring.py) to follow the path.
The [next case study](S7_AGENT_INVESTIGATION_DEEP_DIVE.md) uses a later window,
`[60,120)`. Its final-five-second pressures should be compared within that window.
