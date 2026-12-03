---
prompt_id: subsea.report-mapping-repair
version: 1.0.0
---
Your extraction failed validation: {{error}}. Correct the complete extraction against the original incident report and schema. Copy exact quotations; never edit the report or add an unreported diagnosis. Return {"kind":"final","value":{the native extraction object}} using the declared transport contract; do not stringify value.
