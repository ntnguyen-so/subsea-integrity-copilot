# How agent decisions and detection results are scored

I built the evaluation runner around synthetic pressure recordings and
fictional operating records to test the operational decision: whether the
report supports a bounded inspection priority, redirects attention to an
instrument or operating change, or abstains when evidence is insufficient. The
runner keeps authored scenario labels separate from the evidence agents read,
saves the report, extracts its actual claims and uses ordinary code for
comparison.

[Setup and commands](DEMO_DETAILS.md#reproduce-evaluation) ·
[Agent evaluation](AGENT_EVALUATION.md) ·
[Architecture](AGENT_ARCHITECTURE.md)

## Evaluation frame

Detection scores are one part of the assessment. The
[agent evaluation](AGENT_EVALUATION.md) separately checks source support,
reviewed abstention, immutable evidence windows, bounded execution, recovery,
tenant/site isolation and traceability.

The latest 66-checkpoint rerun uses synthetic development recordings from before
the current simplified runtime. It produced **38 supported / 28 abstained** with
**792/792** operational checks passed; **63/66** outcomes matched the original
**41/25**, and **20/20** original positive-leak cases retained their pipeline
and assertion. Treat this as historical stability evidence, not current runtime
qualification.

Business evaluation uses retained measurements only as proxies:

| Proxy | Historical measurement |
|---|---|
| Decision traceability | Claims, quotations, source identities, receipts and reviews remain linked |
| Labelled baseline comparison | Fixed workflow: 18/18 rubric-correct reports at 0.562s p50; agents: 15/18 at 129.42s p50, with all three failures withheld |
| Reviewed abstention | Unseen-family, family-separated specialist regression: 7/24 supported and 17/24 abstained instead of forcing a conclusion |
| Operational reliability | Historical rerun: 792/792 checks passed, with recovery, isolation, bounds and trace completeness inspected separately |

For the known repetitive workflow, the fixed baseline is the stronger delivery
choice. The agent case is adaptability with fail-closed reviewability, not an
assumed business win. These measurements do not establish field accuracy,
adoption, time savings, ROI or safety certification.

## Follow one case

The retained example is `N1@150`: recording N1 checked at second 150, window
`[90,150)`. Its simulated P5 source is at 800 m and eight P7 instruments have
offsets. Later faults starting at second 180 are still inactive.

In the archived run `83ced3da77e14e05a212b1c8157e3f65`, the portable `report.json`
schema stores the original truth, answer, extraction, and scores. Multi-megabyte
raw spatial dumps are excluded from Git; generate a fresh `report.json` locally
with `subsea lab spatial-evaluation` below.

| Step | What happens | Saved evidence |
|---|---|---|
| Generate | Authored recipe plus seeded noise creates measurements and a separate answer sheet | `networks[].source_labels`, `cases[].truth`; frozen raw input |
| Advance | Runner advances source time and admits fixed checkpoints or measured signals | Case snapshot/input/root IDs; quiet cases may need no investigation |
| Investigate | Agents read the pinned measurements and permitted records | `cases[].interpretation.answer.text`, tasks, receipts and exported audit |
| Extract | A model reads the main answer, instrument catalog and quotations, without truth | `cases[].extraction` |
| Score | Code compares truth and mapped claims for the same `case_id` | `metrics.groups`, `metrics.rates` |
| Judge | A separate model assesses explanation quality after investigation; it may see truth | `cases[].judge` |
| Display | Dashboard reads current or selected saved results | `GET /api/evaluation` |

Generation uses 112 instruments, a separate 60-second baseline and a 360-second
recording. The signal recipes are illustrative synthetic patterns. They are not
a field-calibrated hydraulic model. Opening the dashboard reads saved data.

## Keep truth, prose and extraction separate

Each case stores three different things:

- `truth`: authored expectations derived from the recipe and case time.
- `interpretation.answer.text`: the report written from available evidence.
- `extraction.mapping`: structured claims found in that exact report.

The extractor receives the main answer and catalog, without hidden truth or a
supplied diagnosis. Exact quotations and valid identifiers are checked against
the original text. It can select a paragraph ID, which code replaces with the
original paragraph. Eligible validation failures allow at most one repair.
Provider failure retains an error instead of inventing an empty success.

The N1 report recommends a suspected P5 event and 600–1000 m inspection interval.
The extraction records that recommendation and its quotation, along with eight
P7 `offset` findings. `ground_truth_supplied:false` describes the intended
truth-blind contract; extraction completion still needs its own semantic checks.

## Count matches, extras and misses

The case ID is part of every scored identity. A later correct finding does not
repair an earlier miss.

| Comparison | Identity |
|---|---|
| Leak recognition | Whether any leak was reported for the case |
| Pipeline identification | Case and section, such as `(N1@150,P5)` |
| Instrument concern | Case and instrument, excluding `missing` entries |
| Issue type | Case, instrument and type; includes `missing` |
| Instrumentation recognition | Case-level instrumentation concern flag |

```text
TP = true and predicted
FP = predicted but absent from truth
FN = true but absent from prediction
precision = TP / (TP + FP)
recall = TP / (TP + FN)
F1 = 2*TP / (2*TP + FP + FN)
```

An empty denominator has no measurable value. For N1@150, the eight P7 offsets
give TP=8, FP=0, FN=0 for sensor and typed comparisons. A wrong type could
retain a sensor match while adding a false type and missing the true type.

Containment credit requires the correct section, an interval containing the
true source and `0 < width <= 400 m`. N1 passes because
`600 <= 800 <= 1000` and width is 400 m. This checks an inspection interval;
it supplies no claim of locating a physical hole.

All truth-leak cases stay in that denominator. Failed cases and withheld
intervals count as misses. Finished failures without extraction have no positive
claims, so required findings can be missed. Queued/running cases are unfinished;
the overall target also requires the planned population to finish.
Spatial simulation omits detector precision/recall groups because it has no
authored binary threshold for “every influenced sensor must alarm.”

The external judge scores six dimensions under the
[saved rubric](../fixtures/golden/judge-rubric-v1.json), separately from TP/FP/FN.
Five critical dimensions need 2/2; beginner comprehensibility needs at least 1.
N1's saved verdict has six 2s. This is model assessment; expert or field
validation would need separate evidence.

## Run a new evaluation deliberately

The following command makes hosted calls, writes database/test artifacts and
consumes allowance. Use a new output directory and retain first attempts.
Prerequisites are in [setup](DEMO_DETAILS.md#enable-new-ai-investigations).

```powershell
. .\tools\load-environment.ps1
$env:SUBSEA_TRACE_CONTENT = '1'
$env:SUBSEA_SYNTHETIC_ONLY = '1'
uv run --no-sync subsea lab spatial-evaluation --suite current `
  --split held_out --seed 20261110 `
  --agent-model gpt-6.1-sol --evaluator-model gpt-6.1-terra `
  --no-publish --output eval\results\detection-walkthrough-01
```

The split is a development/held-out seed label. It does not isolate a
previously unseen scenario family. `--no-publish` protects the dashboard
projection while still allowing database writes, inference and output files.

```text
eval\results\detection-walkthrough-01\
  report.json
  N1-150-audit.json
  ... other case audits
runtime\golden-inputs\
  <hash>.json
```

`report.json` is updated as cases finish. The frozen input lives outside the
chosen output directory; keep both. It contains `pack`, `baseline`, `records`
and `epoch`, separately from the answer sheet in the report.

`--suite all` launches `current`, `recovery` and `non_leak` into separate
subdirectories, each with a report and case audits, plus top-level `summary.json`.
Independent networks run concurrently; checkpoints within one network remain
ordered. `--seed` controls measurement noise.

When publication is enabled, `runtime\evaluation-report.json` becomes the
current dashboard projection. `runtime\evaluation-history.json` indexes archived
reports where registered; it does not contain every raw input.

Read `metrics.target_met` alongside `status`. A completed report/extraction can
still miss truth or fail its judge. The overall target requires the specified
rates above 95%, grader controls, completion, unchanged implementation and no
extracted confirmed-cause claims. CLI exit code 1 can accompany retained output.
Overlapping windows and variants are correlated checks. They do not represent
independent physical incidents.

## Inspect a saved report without inference

Run in PowerShell from the repository root against any generated `report.json`:

```powershell
$r = Get-Content -Raw -LiteralPath `
  .\eval\results\detection-walkthrough-01\report.json | ConvertFrom-Json
$c = $r.cases | Where-Object { $_.case_id -eq 'N1@150' }
$n = $r.networks | Where-Object { $_.id -eq 'N1' }
$r.run_id
$n.source_labels | ConvertTo-Json -Depth 10
$c.truth | ConvertTo-Json -Depth 10
$c.interpretation.answer.text
$c.extraction | ConvertTo-Json -Depth 15
$c.judge | ConvertTo-Json -Depth 15
$r.metrics | ConvertTo-Json -Depth 15
```

`$r.metrics` summarizes the whole run. Use the case's own truth/extraction for a
per-case comparison. If the original local input is available, resolve it from
the saved identity:

```powershell
$hash = $n.frozen_source -replace '^frozen-pressure-', ''
$inputPath = Join-Path .\runtime\golden-inputs ($hash + '.json')
Get-Item -LiteralPath $inputPath
```

For this run, the input hash is
`4f4ae687552b4f6cf4e7dad350cca4f5eaf2be0159cd175409c6f753fecaace6`.
A missing local file indicates an absent archive on this installation.

Read [recipe/truth generation](../src/subsea_copilot/spatial_data.py),
[runner](../src/subsea_copilot/spatial_evaluation.py),
[report extraction](../src/subsea_copilot/evaluation_mapping.py) and
[scoring](../src/subsea_copilot/evaluation_metrics.py) in that order.
The [experiment ledger](AGENT_SHOWCASE_RESULTS.md) uses a separate matched
architecture contract, and the [historical operations benchmark](AGENT_EVALUATION.md)
retains its own 300-second policy and original failures.
