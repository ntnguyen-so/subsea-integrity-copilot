# Subsea Lens: project brief

I built Subsea Lens to help an integrity engineer investigate subsea pressure
alerts. The dashboard connects measurements, operating records and source-linked
reports so the engineer can distinguish a possible leak from sensor faults and
operating changes, then review a proposed inspection priority.

I designed the runtime around immutable measurement windows, read-only tools,
source review and durable task recovery. The demo uses synthetic data; the
engineer chooses the physical next steps.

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

I test simulated leaks, sensor faults, missing readings and operating changes.
The [evaluation method](EVALUATION_DEEP_DIVE.md) explains report matching and
scoring. Field validation would be separate work before operational use.

[Run the demo](../README.md#run-the-demo) ·
[Architecture](AGENT_ARCHITECTURE.md) ·
[Setup and playback](DEMO_DETAILS.md)
