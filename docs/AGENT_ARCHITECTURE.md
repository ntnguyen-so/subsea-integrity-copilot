# How Subsea Lens investigates an alert

I built the investigation around three jobs: check the measurements, compare
possible explanations and prepare a report an engineer can verify. The model
chooses evidence to read and writes the explanation. Application code controls
the measurement calculations, source scope, resource limits and publication.

[Setup](DEMO_DETAILS.md) · [S7 example](S7_AGENT_INVESTIGATION_DEEP_DIVE.md) ·
[Evaluation](AGENT_EVALUATION.md)

## Operational decision

The workflow turns a pressure alert into one of three reviewable outcomes:
a bounded inspection priority, an instrument or operating-change investigation,
or a reviewed abstention when the available evidence does not support a physical
conclusion. The engineer owns the physical next step; the application preserves
the evidence window, agent work and review behind the recommendation.

## Evaluation contract

The architecture makes the agent evaluation properties explicit:

| Property | Runtime mechanism |
|---|---|
| Source support | Read-only scoped tools, original-source receipts and grounding review before publication |
| Abstention | Unresolved evidence is published as a reviewed abstention. The runtime does not emit an unsupported diagnosis. |
| Immutable evidence windows | Snapshot identity binds observations, baseline, geometry, policy and source-time availability |
| Bounded execution | Persisted root and role budgets cover model calls, tools, revisions and restarts |
| Recovery | Durable checkpoints, leases and idempotent receipts resume work without silently repeating committed actions |
| Isolation | Tenant, site, role and snapshot checks apply at the gateway and database layers |
| Traceability | Tasks, handoffs, tool receipts, review attestations and map findings retain the decision path |

The [agent evaluation](AGENT_EVALUATION.md) reports the retained operational
checks; the [scoring guide](EVALUATION_DEEP_DIVE.md) explains hidden-label
scoring. Its 66-checkpoint rerun uses synthetic development recordings from an
earlier runtime. Treat it as historical stability evidence; it does not qualify
the simplified runtime described here.

## Start with the measurements

```text
Raw readings + separate normal reference
  → normalize units, timestamps and validity
  → arrival-gated measurement windows
  → immutable snapshots in PostgreSQL
      → numerical warnings → dashboard
      → fixed investigation stages → source review → report and map findings
```

The default window is 60 seconds, advancing every 5 seconds with a 5-second
lateness allowance. A snapshot binds the observations, baseline, geometry and
policy available at its source clock. Later arrivals can create a new revision;
the original snapshot keeps its identity and evidence.

The [measurement reference](S7_SENSOR_DEEP_DIVE.md) explains the formulas.
Fresh investigations use measurement-only `llm-diagnosis-v1` intake with
`screening_only=True`. The models receive measured profiles and permitted
records. Hidden synthetic truth stays on the evaluation path.

## Three roles, in order

The default strategy is `specialists-v1`:

1. Application code starts the fixed sequence, or reuses a complete checked
   specialist pair for the same immutable scope.
2. Sensor Quality checks missing, rejected and unusual readings and hands over
   its findings and limitations.
3. Event Diagnosis compares possible causes with measurements, topology and
   operating records.
4. The coordinator writes the report, shown as Operator Response in the dashboard.
5. A separately prompted grounding reviewer checks its claims against original
   sources and requests corrections when needed.

There is no planning-model call. Code enforces quality before diagnosis before
synthesis. Compatible specialist reuse requires the same immutable evidence,
prompt catalog, policy, and consumed quality result.
Separate investigations may run concurrently.

The experimental `investigator-v1` gives one Investigator the same required intake
and scoped tools. It chooses searches, original record reads and pressure
comparisons, then writes its own report for the same grounding review.
Its initial route is application-owned. It remains a comparison arm and does
not replace the supported specialist path.

<figure class="diagram">
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 760 280" role="img" aria-label="Specialist and single-investigator strategies share evidence and source review">
<g fill="#edf6f1" stroke="#b9d1cf"><rect x="20" y="15" width="720" height="50" rx="8"/><rect x="20" y="95" width="340" height="85" rx="8"/><rect x="400" y="95" width="340" height="85" rx="8"/><rect x="170" y="215" width="420" height="50" rx="8"/></g>
<g fill="#123952" font-family="Segoe UI,Arial" text-anchor="middle" font-size="17"><text x="380" y="47">Pinned measurements and read-only evidence</text><text x="190" y="128">One Investigator</text><text x="190" y="155" font-size="14">Select reads and write report</text><text x="570" y="128">Serial specialists</text><text x="570" y="155" font-size="14">Quality → diagnosis → coordinator</text><text x="380" y="247">Source review and publication checks</text></g>
<g fill="none" stroke="#08765f" stroke-width="2"><path d="M190 65V95M570 65V95M190 180V215M570 180V215"/></g>
</svg>
<figcaption>The strategies change how investigation is organized while sharing the same evidence boundary.</figcaption>
</figure>

Both paths have a shared root ceiling of 30 model calls, 54 tool calls and
900 seconds, with a 180-second deadline per model request. Role limits apply
within that ceiling. Failed calls, corrections and restarts consume the same
persisted allowance.

## Read evidence within a fixed scope

Required intake runs before the model chooses follow-up reads. Receipts label
these separately as `application_required_intake` and `model_request`.
Public selection reasons describe observable choices; provider-private reasoning
is excluded.

The gateway checks role, tenant, site, snapshot, versions, source-time
availability and remaining allowance before executing a tool:

| Tools | Purpose |
|---|---|
| `ontology.neighbors`, quality reads | Understand layout, coverage, conflicts and bounded instrument concerns |
| `pressure.measurements`, `history.compare` | Read measured profiles and calculate explicit time comparisons |
| `history.search`, `history.read` | Discover relevant records, then open their original bodies |
| `evidence.get`, `task.result` | Inspect executed sources and compatible specialist handoffs |

Operational history is fictional, versioned and filtered by availability at the
incident time. Advisory knowledge carries prerequisites, limitations, conflicts
and supersession. The runtime keeps measured observations, advisory guidance
and authored claims distinguishable. Copilot's native tools are disabled.
Retrieved documents supply read-only evidence and carry no execution authority.

An evidence ledger retains arguments, original results and source references.
Bounded context packets select relevant material for a role while original
receipts remain available for review. A search hit alone establishes discovery;
the original read supplies citable content.

## Check the report before publication

Code checks schemas, identity, scope, dependencies, references and required
coverage. New reports include typed map findings alongside the prose, with
original-source references and exact report quotations. The grounding reviewer
checks explanation units and map findings against their
original source material and binds its decision to candidate and source hashes.
It can use the same underlying model as the author.

Corrections return to the author within the root allowance. Current policy
allows up to three interpretation revisions, stopping at acceptance. Reusing
a review requires unchanged units and complete source bytes; final coverage
remains mandatory.

| Outcome | What the engineer sees |
|---|---|
| Supported report | A report accepted under runtime and source-review checks |
| Reviewed abstention | An accepted explanation of unresolved evidence or uncertainty |
| Withheld or failed | The execution error and spent work, without publishing an unchecked draft |

A structural check can pass while a valid semantic review asks for revision.
The [saved S7 case](S7_AGENT_INVESTIGATION_DEEP_DIVE.md#a-correction-in-the-saved-trace)
shows one such correction.

New map overlays are deterministic projections of those reviewed findings;
there is no second extraction-model call. Invalid findings block publication.
The runtime never substitutes an inferred replacement. Historical prose-only
reports keep their separate extraction artifacts. The offline evaluation path
also retains an independent extractor so scoring does not simply trust authored
labels.

## Resume the same investigation

PostgreSQL persists business state: task identity, immutable scope, leases,
reservations, receipts and public events. Store is the only work scheduler.
A passive checkpoint stores each conversation's messages, replies and validation
progress; there is no second graph execution engine. Restoring a saved model
reply does not repeat inference, and gateway receipts prevent repeated committed
reads from being charged or executed again.

Each root owns its worker and checkpointer context. Lease checks fence stale
workers. Database transactions finish before hosted inference starts.
Serialized event writes and coherent projections preserve browser reconnect
cursors.

Resume requires the same prompt catalog, harness and checkpoint format. A worker
does not upgrade an old in-flight conversation silently: start a new investigation
after an incompatible runtime change. Historical reports and evidence stay readable.

Playback binds a saved report to raw-data hashes, geometry and its measurement
window. It reconstructs readings at the original arrival cutoff and shows the
report at its recorded time. Selecting a saved frame reads local data; creating
a fresh investigation creates a separate execution.

## Keep experiments separate

Strategy and retrieval experiments live under `subsea lab` and load only when
requested. Serial specialists and lexical search remain the defaults.

<a id="before-operational-use"></a>

## Operational deployment

The current local runtime includes row-level tenant/site isolation,
separate database roles, Argon2 operator login, signed sessions, CSRF checks,
bounded execution, durable recovery and source-grounding review.

Operational deployment still requires representative field data and expert
evaluation, calibrated detection/timing policies, deployment and security
review, backup/restore validation, load/failure exercises and an agreed human
operating procedure. These remain operator-owned decisions. Engineers retain
physical authority while the application preserves evidence, workflow state
and review outcomes.

Hosted prompts and selected sources leave the local machine for the configured
Copilot service. See [data and credentials](DEMO_DETAILS.md#data-and-credentials)
before enabling inference or content tracing.

## Read the implementation

Paths below are under `src/subsea_copilot`:

| Start here | Follow |
|---|---|
| Measurements | `synthetic.py`, `ingest.py`, `anomaly.py`, `diagnostics.py`, `profiles.py` |
| Investigation | `runtime/workflow.py` (`workflow_intake.py`, `workflow_context.py`, `workflow_phase.py`, `workflow_review.py`, `workflow_telemetry.py`), `runtime/registry.py`, `runtime/gateway.py`, `runtime/context.py`, `worker.py` |
| Evidence and review | `history.py`, `knowledge.py`, `agent_evidence.py`, `validation.py`, `grounding.py` |
| Recovery and presentation | `store.py` (`storage/base.py`, `storage/replays.py`, `storage/tasks.py`, `storage/receipts.py`), `migrations/`, `runtime/checkpointer.py`, `casefile.py`, `playback.py`, `report_mapping.py` |
| Comparisons | `spatial_evaluation.py`, `evaluation_metrics.py`, `showcase_evaluation.py`, `retrieval_lab.py` |

[Development checks](DEMO_DETAILS.md#development-checks) covers offline and isolated
integration validation.
