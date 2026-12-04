# Subsea Lens: project brief

Subsea Lens helps an integrity engineer turn a pressure alert into a traceable
decision: inspect a bounded interval, investigate instrumentation or operations,
or abstain. It connects measurements, records and source-linked reports.

The runtime pins generated measurements and fictional records behind read-only
tools, source review and durable recovery. The engineer owns the physical step.

![Pressure alerts and missing readings on the synthetic S7 network](assets/brief-sensor-alerts.png)

Figure 1. S7 has seven connected sections, 112 instruments and 11.2 km of
pipeline. The displayed 50–110-second window has 69 flagged instruments while
a P5 leak occurs alongside sensor and data-connection problems.

The default investigation runs Sensor Quality, Event Diagnosis and Operator
Response in sequence. A separate grounding reviewer checks the report against
its original sources.

![Saved report highlighting P5 and separate sensor or data concerns](assets/brief-agent-assisted.png)

Figure 2. This saved report prioritizes P5 at 700–900 m from its start. The
engineer can open the quoted evidence and compare alternative explanations.

## Agent evaluation

A historical 66-checkpoint rerun predates the simplified runtime: **38 supported
/ 28 abstained**, **792/792** checks passed, **63/66** outcomes matched the
original **41/25**, and **20/20** positive-leak cases retained their pipeline
and assertion. It covers source support, immutable evidence, bounds, recovery,
isolation, traceability and reviewed abstention for that runtime version.

## Business evaluation

Historical labelled baseline: fixed **18/18** at **0.562s p50** versus agents
**15/18** at **129.42s p50**; all failures withheld a report. Unseen-family
regression: **7/24 supported**, **17/24 reviewed abstentions**. The signal is a
reviewable, fail-closed investigation path grounded in retained evidence.

The [agent evaluation](AGENT_EVALUATION.md) and
[scoring method](EVALUATION_DEEP_DIVE.md) retain the evidence and definitions.

[Run locally](../README.md#run-locally) ·
[Architecture](AGENT_ARCHITECTURE.md) ·
[Setup and playback](DEMO_DETAILS.md)
