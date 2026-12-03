# Agent engineering experiments

I implemented a single-investigator strategy and comparison harness to examine
how investigation organization changes report delivery and evidence gathering.
I also built a separate local retrieval lab for lexical, hybrid and reranked
search. The ledger retains scripted contract checks, local retrieval measurements
and all 108 hosted arms across 36 matched synthetic cases.

These development experiments have their own frozen contracts and receipts.
The historical [qualification ledger](RESULTS.md) retains its original policies
and outcomes. Runtime acceptance, retrieval relevance and independently assessed
diagnostic quality have separate meanings throughout this report.

The runtime has since replaced model planning with fixed application stages and
authors reviewed map findings alongside new reports. The results and diagrams
below describe the frozen experimental runs, not fresh measurements of that
simplified implementation. Experiment commands now use `subsea lab`.

## Investigation strategies and shared controls

The opt-in `investigator-v1` selects scoped record searches, original reads and
pressure comparisons, then authors its own report and uses the grounding reviewer.
The default `specialists-v1` runs Sensor Quality, Event Diagnosis and coordinator
report writing in sequence. Archived tasks without a strategy retain that original
workflow.

Both strategies retain read-only authority, original-source grounding, durable
reservations, leases and checkpoints. Their shared root ceiling is 30 model
calls, 54 tools and 900 seconds. Failed calls consume the same allowance.
Casefiles and the dashboard show each strategy's actual task and receipt structure.

The frozen F0/A1/A2 harness compares the fixed workflow with these two strategies.
R0/R1/R2 retrieval measurements run in a separate local lab. A parallel
planner/workers/join design remains outside the implemented comparison.
Independent semantic grading is still needed to assess architecture quality.

## Code-owned controls versus model choices

```mermaid
flowchart TD
    Q[Question and pinned synthetic snapshot] --> C[Code: scope, measurement arithmetic and quality intake]
    C --> S{Versioned strategy}
    S -->|specialists-v1| P[Coordinator: select a bounded serial template]
    P --> SQ[Sensor Quality]
    SQ --> ED[Event Diagnosis]
    ED --> A[Report authoring within the investigator or coordinator root]
    S -->|investigator-v1| I[One Investigator: choose searches, original reads and comparisons]
    I --> A
    I <--> T[Read-only scoped tools and original receipts]
    ED <--> T
    A --> R[Grounding Reviewer: check the draft against sources]
    R -->|bounded correction| A
    R -->|accept plus structural checks| H[Report for an engineer, not physical clearance]
    R -->|unavailable or unresolved| W[Withhold report; retain errors and spent budget]
```

The investigator's initial `answer` route is code-owned, not an LLM-generated
plan. The reviewer is a separate call within the root allowance, not another
autonomous investigator. Existing specialist quality intake also contains
application-required reads; not every tool receipt represents a model choice.

## Matched architecture contract

The frozen cohort has 12 development cases (S1/S2) and 24 family-separated
regression cases (S3/S4/S5/S6): two seeds and three existing operator questions
per family. Question variants share underlying physical scenarios. The synthetic
families have been inspected before; this is not developer-blind validation.

Within each case, all arms use the same persisted replay and immutable snapshot:

| Arm | Implementation | What completion means |
|---|---|---|
| F0 | Existing quality-aware fixed history workflow and report template | Fixed checks completed; no LLM critic |
| A1 | One investigator plus grounding reviewer | Runtime and source-grounding acceptance |
| A2 | Existing specialists plus the same grounding reviewer | Runtime and source-grounding acceptance |

F0 uses the numerical detector's hypothesis. A1/A2 receive measurement tools,
not that legacy diagnosis as an alleged model discovery. These completion
signals are not equivalent independent prose-quality scores.

Source/prompt/corpus/dependency hashes are frozen. The primary comparison
contract is `26ecbff3d4e97e139d66be1b2aa9313fde81a785d1a022d34b9c903785a60b8d`.
All attempted, failed and unattempted cases retain their planned denominator.
Authentication/quota failures in a child also stop subsequent cases. Harness
interruptions are recorded before the original exception is re-raised.

### Primary scripted results

| Split | Arm | Accepted / planned | Failed or withheld | Model-step reservations | Tool reservations | All-attempt p50 / p95, seconds |
|---|---|---:|---:|---:|---:|---:|
| Development | F0 | 12 / 12 | 0 | 0 | 36 | 0.542 / 0.806 |
| Development | A1 | 12 / 12 | 0 | 60 | 120 | 2.969 / 3.836 |
| Development | A2 | 12 / 12 | 0 | 72 | 240 | 5.313 / 6.802 |
| Held-out families | F0 | 24 / 24 | 0 | 0 | 72 | 0.522 / 0.655 |
| Held-out families | A1 | 23 / 24 | 1 | 116 | 237 | 3.101 / 3.613 |
| Held-out families | A2 | 24 / 24 | 0 | 168 | 480 | 5.735 / 7.948 |

These model steps use a deterministic contract fixture, not hosted inference.
Their timing and call counts do not measure an LLM architecture's performance.
Per-attempt usage reporting retains coverage; missing provider usage is not a
zero-cost inference claim. API-equivalent estimates, where available in the
shared usage helper, are not actual Copilot charges.

The failed A1 case, `held_out-S5-20261212-q2`, remains in the table. PostgreSQL
reported `DeadlockDetected`, SQLSTATE `40P01`, after one model step and seven
tools. Concurrent schema-changing integration tests shared this database.
The server lock diagnostics showed a RowExclusiveLock wait on `events` and an
AccessExclusiveLock wait on `replays`. No agent result was accepted.
An isolated repetition was then run with unchanged code, cases and contract,
after schema-changing tests had finished. F0, A1 and A2 each accepted 24/24.
A1 reserved 120 model steps / 240 tools; A2 reserved 168 / 480. That repetition
is a separate result, not a replacement for the failed original attempt or
an independent model-quality assessment.

Portable generated evidence, including original failures:

- [Development comparison](evidence/agent-showcase/scripted-development-v2/summary.json)
  and [attempt records](evidence/agent-showcase/scripted-development-v2/attempts.jsonl).
- [Primary held-out comparison](evidence/agent-showcase/scripted-held-out-v2/summary.json)
  and [attempt records](evidence/agent-showcase/scripted-held-out-v2/attempts.jsonl).
- [Isolated held-out repetition](evidence/agent-showcase/scripted-held-out-v3/summary.json)
  and [attempt records](evidence/agent-showcase/scripted-held-out-v3/attempts.jsonl).

Each directory also contains its frozen `contract.json`.

### Final formatted-source verification

A final formatter pass joined two adjacent string literals in `retrieval_lab.py`.
Its Python AST was verified identical to the earlier execution wheel. No ranking
logic, questions, labels, budgets or agent decisions were tuned. The frozen
source contract consequently changed to
`a9e8cc0263531b58f4ceb1a6c92da4f0fded44516887fa7bcfde990fa543e0f0`.
Both complete splits were rerun without concurrent schema changes:

| Arm | Accepted / planned | Model-step reservations | Tool reservations |
|---|---:|---:|---:|
| F0 | 36 / 36 | 0 | 108 |
| A1 | 36 / 36 | 180 | 360 |
| A2 | 36 / 36 | 240 | 720 |

[Final development evidence](evidence/agent-showcase/scripted-development-v3/summary.json)
and [final held-out evidence](evidence/agent-showcase/scripted-held-out-v4/summary.json)
retain their contracts, per-attempt records and all-attempt timings. The earlier
deadlock remains an original failed attempt, not erased by these repeats.
All these are scripted contract results, not diagnostic accuracy scores.

## Authorized hosted comparison

This later run uses requested and observed `gpt-6.1-sol`, with CLI `1.0.117` and
explicit `SUBSEA_COPILOT_TRANSPORT=cli`. The initial SDK probe failed before
inference because SDK/server protocols were incompatible. Its failure receipt
was retained; the supported CLI transport was checked explicitly without a
model change. A previously active provider breaker was cleared only after that
successful hosted probe.

The immutable execution copy includes source, prompts, fixtures, configuration
and lockfile. Its comparison contract is
`7071f8d345102472bd7fee27e7eec209902bc9d5b51db73691189bcdf752420c`.
The shared root limits remain 30 model calls, 54 tools and 900 seconds, with a
990-second outer watchdog. Schema-changing tests were not run as part of this
hosted replay. External Langfuse trace-server verification
was disabled; local model/tool receipts and runtime checks still ran.

| Split | Arm | Accepted / planned | Supported / reviewed abstentions | Execution failures | Model calls | Tool calls | All-attempt p50 / p95, seconds |
|---|---|---:|---:|---:|---:|---:|---:|
| Development | F0 | 12 / 12 | Not an LLM outcome | 0 | 0 | 36 | 1.243 / 2.413 |
| Development | A1 | 12 / 12 | 11 / 1 | 0 | 74 | 133 | 176.679 / 241.812 |
| Development | A2 | 12 / 12 | 12 / 0 | 0 | 72 | 255 | 165.118 / 177.088 |
| Family-separated regression | F0 | 24 / 24 | Not an LLM outcome | 0 | 0 | 72 | 0.796 / 1.769 |
| Family-separated regression | A1 | 24 / 24 | 1 / 23 | 0 | 110 | 254 | 121.359 / 164.611 |
| Family-separated regression | A2 | 24 / 24 | 7 / 17 | 0 | 170 | 488 | 167.329 / 220.589 |

All 108 planned arms finished. The 426 A1/A2 model receipts identify the requested
model and have no recorded transport errors. A1 has 12 supported reports and 24
reviewed abstentions overall; A2 has 19 and 17. These outcome labels describe
the system's own supported/uncertain decisions, not independently established
answer quality. In particular, **36/36 accepted is not 100% diagnostic accuracy**.

A1 uses fewer total model/tool calls but also returns fewer supported outcomes.
It is not a demonstrated quality-preserving replacement for A2. Development
timings do not uniformly favor A1. No architecture winner follows from these
unblinded, correlated synthetic cases or an LLM's grounding review.

Under the current measurement-only policy, A1/A2 deliberately do not emit the
legacy hypothesis label. Their structured-label score is therefore **unscored**,
not zero accuracy and not evidence that a diagnostic rubric passed. F0's label
comparison is a separate fixed-workflow check, not an equivalent prose score.

Portable evidence retains the exact contracts, summaries and all attempts:

- [Hosted development](evidence/agent-showcase/live-development-v1/summary.json)
  and [attempts](evidence/agent-showcase/live-development-v1/attempts.jsonl).
- [Hosted family-separated regression](evidence/agent-showcase/live-held-out-v1/summary.json)
  and [attempts](evidence/agent-showcase/live-held-out-v1/attempts.jsonl).

## Replay against all 66 historical checkpoints

The real specialist rerun completed all 66 checkpoints, including the three
intermediate extras. All 12 operational checks and report/mapping gates passed
for every checkpoint. Original and fresh input/dataset hashes match **66/66**.
Both cohorts report `gpt-6.1-sol`, but the original receipts use CLI `1.0.108`
through the SDK and the fresh run uses CLI `1.0.117` explicitly. A shared
provider-reported model name does not freeze backend generation or transport.

| Comparison | Result |
|---|---:|
| Original supported reports / reviewed abstentions | 41 / 25 |
| Fresh supported reports / reviewed abstentions | 38 / 28 |
| Identical support state | 63 / 66 |
| Originally positive leak cases retaining the same pipeline/assertion | 20 / 20 |
| Pipeline and leak-assertion agreement where both reports have maps | 38 / 38 |
| Exact mapped inspection-interval agreement | 36 / 38 |
| Exact mapped sensor-ID set agreement | 35 / 38 |
| Exact sensor issue-label agreement | 24 / 38 |
| Exact instrumentation-concern flag agreement | 35 / 38 |

These are paired agreement counts, not accuracy against independent physical
truth. The three newly abstaining cases are S6 at 110, 135 and 180 seconds.
Their old and new prose both establish neither a localized leak nor a specific
instrument fault; the new tasks record the remaining uncertainty as abstention.
No previously positive leak case was lost to abstention.

The two interval differences remain visible:

- **S7 at 105 s:** old map 700-900 m; fresh map 500-1100 m. Both reports give
  first attention to ST4-ST5 at 700-900 m, but the fresh report also prioritizes
  the broader ST3-ST6 survey footprint. The rendered map is not identical.
- **S7 at 360 s:** old map 700-900 m; fresh interval withheld. Both identify
  P5 and its ST4-ST5 pressure peak. The fresh report applies the paired-coverage
  prerequisite because ST5-B has only 4/5 usable final-five-second readings;
  the old report retained a provisional focus despite the same disclosed gap.
  [KN-LOCALIZATION-R1](../fixtures/knowledge/pressure-investigation.json) calls
  for fully observed paired readings. Forcing the old
  interval would not be a justified compatibility repair.

Sensor differences include `invalid`, `missing` and `unspecified` translations,
more or less resolved spike/drift/offset language, and differing explicit
attribution of historical availability gaps. These mapped sensor sets are not
all diagnosed hardware failures. For example, S7 at 150 s now names eight more
channels with unavailable readings from executed comparisons; S4 at 150 s
omits two historical gap-only channels. Neither direction alone establishes
better diagnostic quality. Original labels are not treated as ground truth.

Separate deterministic compatibility checks establish what really stayed
identical: **66/66 original recorded reports render unchanged**, all **41**
original supported-report maps revalidate, and their original 41/25 outcomes
remain intact, without new model calls. All seven mapping schemas and the
saved-map binding/loading/reuse implementations are unchanged; six supplied
report inputs also produce identical old/current mapping requests. The prompt
asset migration did not change the mapper policy.

The fresh historical run reserved 457 agent model calls and 1,594 tools, plus
38 report-to-map calls. All observed model receipts name `gpt-6.1-sol`.
External trace-server verification did not run. Some frozen raw manifests retain
the earlier elapsed-scope wording mentioning trace verification; actual timing
covers report/mapping work, not an external trace check.

Evidence:

- [Full historical parity, including original/new signatures and quoted differences](evidence/agent-showcase/historical66-parity-v1.json).
- [Exact recorded-report and retained-map compatibility](evidence/agent-showcase/historical-recorded-replay-compatibility-v1.json).
- [Mapper request/schema compatibility](evidence/agent-showcase/historical-mapper-compatibility-v1.json).
- [Combined live overview and explicit abstention counts](evidence/agent-showcase/live-evaluation-overview-v1.json).
- [Initial SDK failure](evidence/agent-showcase/live-provider-check-20261201-v1.json),
  [successful explicit CLI probe](evidence/agent-showcase/live-provider-cli-check-20261201-v1.json)
  and [subsequent breaker reset](evidence/agent-showcase/provider-breaker-reset-20261201-v1.json).

Archived raw manifests were not rewritten, including the original S7 at 105 s
mapping failure and its separately retained recovered extraction. Fresh outputs
were not repeatedly generated until an old label happened to match. The
specialist and lexical defaults remain unchanged; exact historical playback
and fresh stochastic inference are separate claims.

## Local retrieval experiment

R0 is the actual scoped PostgreSQL lexical query. R1 combines its candidates
with local dense retrieval using reciprocal-rank fusion (constant 60).
R2 applies a cross-encoder to the bounded hybrid candidate list. Candidate-k is
10 and scoring is top-5. The original short record is the retrieval unit;
original body hashes and offsets remain attached.

Models run locally on CPU: `BAAI/bge-small-en-v1.5` and
`Xenova/ms-marco-MiniLM-L-6-v2`. Weights were downloaded explicitly; cached
development and held-out runs used `HF_HUB_OFFLINE=1`. Synthetic source text was
not sent to a hosted embedding/reranking API.

| Split | Positive queries | Arm | Recall@5 | nDCG@5 |
|---|---:|---|---:|---:|
| Development | 8 | R0 lexical | 1.000 | 0.932 |
| Development | 8 | R1 hybrid | 1.000 | 0.917 |
| Development | 8 | R2 reranked | 1.000 | 0.903 |
| Held-out families | 9 | R0 lexical | 1.000 | 0.858 |
| Held-out families | 9 | R1 hybrid | 1.000 | 0.922 |
| Held-out families | 9 | R2 reranked | 1.000 | 0.897 |

Three additional held-out queries have no approved answer. R0 returned
candidates for two; R1/R2 returned candidates for all three. These are related
records, not answer authorization. Empty-relevance queries are excluded from
positive Recall/nDCG, not silently counted as correct answers.

Hybrid improved ranking on these nine held-out positive queries but not on
development; reranking did not improve hybrid ranking. The corpus is small and
author-labeled. No downstream diagnostic or abstention improvement was measured,
so runtime retrieval remains lexical. Index construction is recorded separately
from query/reranking time; this is not a warmed persistent vector index.

[Development retrieval evidence](evidence/agent-showcase/retrieval-development-v3/summary.json)
and [held-out retrieval evidence](evidence/agent-showcase/retrieval-held-out-v2/summary.json)
include frozen contracts and per-query `queries.jsonl` files alongside the summaries.

## Three reviewable walkthroughs

1. **Evidence selection:** inspect an A1 attempt's original record references,
   comparison call IDs and result, then its
   [validated original-source casefile](evidence/agent-showcase/investigator-casefile.json).
   The HTTP regression
   exercises real PostgreSQL, author/reviewer completion, no children, original
   history rendering and identical casefile export. Its transport is scripted:
   this proves execution/provenance, not autonomously discovered insight.
2. **Insufficient authority:** retrieval cases H10-H12 ask for a later physical
   inspection, execution approval or blanket safety certification that the
   eligible corpus cannot supply. Related top-5 hits are not a supported answer.
   The retrieval lab does not pretend to be an answer/abstention evaluator.
3. **Withheld failure:** the observed deadlock above produced no accepted report.
   Separate controlled tests inject author/reviewer unavailability, an interrupted
   comparison and a child's quota error. Errors and spent reservations remain;
   the quota fault stops later cases, and the dashboard exposes reviewer
   corrections without invented specialist work. A fresh evaluation repeat is
   not checkpoint recovery of a failed terminal task. Existing restart/fencing
   tests separately qualify durable recovery of the specialist workflow.

## Verification and reproduction

The complete non-live Python suite passed **708 tests** at the original
implementation verification. Subsequent comparison regressions also passed,
including the unscored-label correction. The final offline regression run
passed **603 tests**, with 109 integration/live cases deliberately deselected;
it made no new hosted calls or database migrations. Five distinct isolated browser scenarios cover
the new investigator and existing specialist/reviewer/mapper presentations.
TypeScript checking, frontend build, Ruff and wheel asset checks passed.

Strict typing passed for the 15 implementation modules. Repository-wide mypy
still reports one pre-existing error at `agent_answer_quality.py:438`, confirmed
against the committed baseline. The baseline also had the `runtime` annotation
error in `runtime/scripted.py`, now fixed in the touched implementation.
Native mypy was blocked by Windows Application Control; validation used a
disposable Linux container, a Windows target and a clean cache, without changing
that policy.

Use the implementation checkout, not the older public baseline alone.
Integration tests and comparisons must use an independently owned database.
Do not run schema-changing tests/migrations concurrently with a comparison;
tenant isolation does not isolate database DDL locks.

```powershell
. .\tools\load-environment.ps1
$env:SUBSEA_TELEMETRY_ENABLED = "0"
$env:SUBSEA_LANGFUSE_ENABLED = "0"
uv sync --locked --extra retrieval
docker compose up -d --wait db
uv run --no-sync subsea migrate

uv run --no-sync subsea showcase-evaluation --stage compare --mode scripted `
  --split development --case-limit 12 --output runtime\showcase\new-development
uv run --no-sync subsea showcase-evaluation --stage compare --mode scripted `
  --split held_out --case-limit 24 --output runtime\showcase\new-held-out

uv run --no-sync subsea retrieval-evaluation --semantic --allow-model-download `
  --split development --output runtime\showcase\new-retrieval-development
$env:HF_HUB_OFFLINE = "1"
uv run --no-sync subsea retrieval-evaluation --semantic `
  --split held_out --output runtime\showcase\new-retrieval-held-out
```

Use fresh output directories. Frozen contracts and existing attempts must not
be overwritten. Scripted checks make no hosted calls; semantic retrieval
requires the optional extra and cached public model weights.

Hosted comparisons require an explicitly approved allowance and available
provider. On the qualified CLI transport, select
`$env:SUBSEA_COPILOT_TRANSPORT = "cli"` and pass `--mode live --allow-live`
to `showcase-evaluation`, retaining the same split sizes and fresh output paths.
Do not silently substitute a different model or mix these with scripted results.

For current checkout validation, use the
[development check script](DEMO_DETAILS.md#development-checks). The counts above
describe the recorded implementation verification; a new run has its own results.
