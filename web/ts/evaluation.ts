/**
 * Read-only dashboard evaluation UI: recorded detection metrics. The frozen-packet
 * answer-quality benchmark is not exposed here. Opening archives never runs inference.
 * Backend metric rates retain their numerator, denominator and uncertainty; spatial
 * playback additionally computes explicit recorded-window coverage in evaluation_maps.
 */
import { box, node } from "./dom";
import { agentName } from "./agentwork";
import { renderSpatialEvaluation, stopSpatialPlayback } from "./evaluation_maps";
import type { SpatialNetwork } from "./evaluation_maps";
import type { ConsoleEvent } from "./types";

interface Rate {
  value: number | null;
  numerator?: number;
  denominator?: number;
  wilson95?: [number, number] | null;
}
interface Detection {
  tp: number; fp: number; fn: number;
  precision: Rate; recall: Rate; f1: Rate;
}
interface Quote { path: string; text: string }
interface Issue { sensor_id: string; kind: string; assertion?: string; quote?: Quote }
interface Interval { start_m: number; end_m: number }
interface Leak { segment_id: string; assertion: string; interval: Interval | null; quote: Quote }
interface Mapping { leaks: Leak[]; sensor_issues: Issue[]; instrumentation_concern: boolean; instrumentation_quote?: Quote | null }
export interface CheckedFinding {
  hypothesis: "suspected_leak"; segment_ids: string[]; snapshot_id: string; input_hash: string;
  available_at: string; final_report: false;
}
export interface EvaluationCase {
  case_id: string; name: string; status: string; dataset_sha256: string;
  truth: {
    leak_source: { segment_id: string; chainage_m: number; start_seconds?: number } | null;
    sensor_issues: Issue[]; pressure_anomaly_sensors: string[];
    missing_value_sensors: string[]; pressure_trigger: boolean;
  };
  extraction?: { status: string; mapping: Mapping | null; source_text_scope?: string; error_code?: string; trace?: Trace; model_receipt?: { observed_model?: string } };
  judge?: { status: string; passed: boolean; verdict: { dimensions: Record<string, { score: number; reason: string }> } | null; trace?: Trace; model_receipt?: { observed_model?: string } };
  interpretation?: { answer: { text: string } };
  answer?: string;
  root_count?: number; state?: string; error_code?: string;
  agent_elapsed_seconds?: number; agent_calls?: number;
  investigation_elapsed_seconds?: number; result_admitted_at?: string;
  traces?: { role: string; trace: Trace | null }[];
  model_receipts?: { observed_model?: string }[];
  network_id?: string; source_seconds?: number; snapshot_id?: string; input_hash?: string;
  accepted_report?: boolean; root_id?: string; agent_started_at?: string;
  authorized_inspection?: { segment_id: string; start_m: number; end_m: number } | null;
  activity?: ConsoleEvent[];
  agent_tasks?: {
    id: string; role: string; state: string; root_id: string; snapshot_id: string;
    created_at: string; updated_at: string; summary: string | null;
    checked_finding?: CheckedFinding | null;
  }[];
}
interface Trace { trace_id?: string; langfuse_url?: string }
interface AgentProcess {
  planned_agent_reviews: number; attempted_reviews: number; not_attempted_reviews: number;
  terminal_reviews: number; accepted_reports: number; mapped_reports: number;
  failed_reviews: number; timeouts: number; model_calls: number; model_calls_not_recorded: number;
  latency_samples: number; p50_wall_seconds: number | null; p95_wall_seconds: number | null;
  max_wall_seconds: number | null; basis: string;
  checks: Record<string, { label: string; passed: number; failed: number; not_recorded: number; denominator: number }>;
  roles: { role: string; assigned: number; succeeded: number; abstained: number; failed: number; pending: number }[];
}
interface AnswerQualityMetrics {
  planned: number; reviewed: number; execution_failed: number; not_reviewed: number;
  no_concerns: number; with_concerns: number; insufficient_evidence: number;
  dimensions: Record<string, {
    average: number | null; scored: number; concerns: number;
    insufficient_evidence: number; not_applicable: number;
  }>;
}
interface AgentReferenceReport {
  version: string; status: string; run_id: string; split: string;
  dataset_sha256: string; policy_version: string; policy_sha256: string;
  implementation_unchanged?: boolean; requested_model: string;
  scope: string; reference_origin: string; ground_truth_supplied_to_agent: boolean;
  dataset_file_sha256?: string; dataset_unchanged?: boolean;
  answer_quality?: {
    policy_version: string; requested_judge_model: string; rubric_sha256: string;
    dimensions: Record<string, string>; advisory: boolean; limitations: string[];
    metrics: AnswerQualityMetrics & { by_split?: Record<string, AnswerQualityMetrics> };
  };
  metrics: {
    planned: number; completed: number; failed: number; all_checks_passed: number;
    checks: Record<string, { passed: number; denominator: number }>;
  };
  cases: {
    id: string; name: string; family: string; split: string; status: string;
    input: object; expected: object; actual: object | null;
    checks: Record<string, boolean>; elapsed_seconds: number | null; error_code?: string;
    model_receipt?: { observed_model?: string; mode?: string };
    answer?: { facts: object; explanation: string; next_steps: string[]; limitations: string[] } | null;
    judge?: {
      status: string; error_code?: string | null; reason?: string;
      elapsed_seconds?: number; model_receipt?: { observed_model?: string };
      verdict?: { summary: string; dimensions: {
        dimension: string; status: string; score: number | null; rationale: string;
        evidence_ids: string[]; answer_excerpt: string | null;
      }[] } | null;
    };
  }[];
}
interface LifecycleMetrics {
  basis: string;
  episodes: {
    network_id: string; episode: number; segment_id: string; onset_seconds: number;
    stop_seconds: number | null; first_fresh_correct_review_seconds: number | null;
    detection_delay_source_seconds: number | null; active_windows: number;
    uncovered_active_windows: number; clean_recovery_start_seconds: number | null;
    first_clear_review_seconds: number | null; clearance_delay_source_seconds: number | null;
    clean_recovery_windows: number; false_leak_recovery_windows: number;
    unassessed_recovery_windows: number;
  }[];
  controls: {
    network_id: string; name: string; windows: number; assessed_windows: number;
    unassessed_windows: number; false_leak_windows: number; inspection_windows: number;
  }[];
}
export interface EvaluationReport {
  evaluation_history?: { entries: ArchivedEvaluation[]; warnings: string[] };
  historical_archive_id?: string; historical_archive_label?: string;
  agent_reference_evaluation?: AgentReferenceReport;
  remapped_at?: string;
  suite?: string; suite_name?: string; additional_evaluations?: EvaluationReport[];
  agent_process?: AgentProcess;
  agent_process_audit?: {
    run_id: string; source_run_id: string; created_at: string; validator_implementation_sha256: string;
  };
  version?: string; networks?: SpatialNetwork[]; duration_seconds?: number;
  frame_hop_seconds?: number; admission_policy?: string;
  simulation_policy?: string;
  status: string; cases: EvaluationCase[]; split?: string; seed?: number;
  run_id?: string; agent_model?: string; evaluator_model?: string; planned_cases?: number;
  implementation_sha256?: string; implementation_unchanged?: boolean;
  previous_runs?: { run_id: string; split: string; seed: number; status: string; metrics: EvaluationReport["metrics"] }[];
  limitations?: string[];
  mapping_calibration?: { name: string; passed: boolean }[];
  judge_calibration?: { identity: string; status: string; passed: boolean; expected_pass: boolean }[];
  metrics: {
    temporal?: LifecycleMetrics;
    completed_cases: number; target_met: boolean; calibration_passed: boolean;
    groups: Record<string, Detection>; rates: Record<string, Rate>;
    localization_mean_midpoint_error_m: number | null;
    localization_mean_width_m: number | null; confirmed_cause_claims: number;
  } | null;
}

interface ArchivedEvaluation {
  archive_id: string; run_id: string; suite: string; created_at?: string;
  status: string; split?: string; label: string; available: boolean;
}

function raw<K extends keyof HTMLElementTagNameMap>(tag: K, value = "", className = ""): HTMLElementTagNameMap[K] {
  const result = node(tag, "", className);
  result.textContent = value;
  return result;
}
function percent(value: number | null): string { return value === null ? "Not measurable" : `${(value * 100).toFixed(1)}%`; }
// A null rate is unmeasurable, not a perfect zero. Wilson intervals describe the
// supplied count model, not independent field reliability for overlapping windows.
function rate(value: Rate): string {
  const count = value.denominator === undefined ? "" : ` (${value.numerator}/${value.denominator})`;
  const confidence = value.wilson95 ? ` · 95% interval ${percent(value.wilson95[0])}–${percent(value.wilson95[1])}` : "";
  return percent(value.value) + count + confidence;
}
function issueText(issues: Issue[]): string {
  return issues.length ? issues.map(item => `${item.sensor_id}: ${item.kind.replace(/_/g, " ")}`).join("; ") : "None identified";
}
function intervalText(leaks: Leak[]): string {
  return leaks.length ? leaks.map(item => `${item.segment_id}: ${item.assertion}; ${item.interval ? `${item.interval.start_m}–${item.interval.end_m} m inspection interval` : "no interval proposed"}`).join("; ") : "No leak pattern identified";
}
function table(headers: string[], rows: (string | Node)[][], descriptions?: string[]): HTMLElement {
  const wrapper = raw("div", "", "table-wrap");
  const result = raw("table");
  const head = raw("tr");
  headers.forEach((value, index) => {
    const cell = raw("th", value); cell.scope = "col";
    if (descriptions?.[index]) {
      cell.title = descriptions[index]; cell.tabIndex = 0;
      cell.setAttribute("aria-description", descriptions[index]);
    }
    head.append(cell);
  });
  const body = raw("tbody");
  rows.forEach(values => {
    const row = raw("tr");
    values.forEach(value => {
      const cell = raw("td");
      if (typeof value === "string") cell.textContent = value;
      else cell.append(value);
      row.append(cell);
    });
    body.append(row);
  });
  const heading = raw("thead"); heading.append(head);
  result.append(heading, body); wrapper.append(result);
  return wrapper;
}
function traceLine(label: string, trace: Trace | null | undefined): HTMLElement {
  const paragraph = raw("p", `${label}: `, "muted");
  paragraph.append(raw("code", trace?.trace_id || "Not reported"));
  if (trace?.langfuse_url) {
    try {
      const url = new URL(trace.langfuse_url, location.origin);
      if (["http:", "https:"].includes(url.protocol) && ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname)) {
        const link = raw("a", " Open Langfuse");
        link.href = url.href; link.target = "_blank"; link.rel = "noopener noreferrer";
        paragraph.append(link);
      } else paragraph.append(raw("span", " Non-local viewer link withheld."));
    } catch { paragraph.append(raw("span", " Invalid viewer link withheld.")); }
  }
  return paragraph;
}
const labels: Record<string, string> = {
  leak_recognition: "Agent leak-pattern recognition · cases",
  agent_pipeline_identification: "Agent affected-pipeline identification · case/pipeline",
  instrumentation_recognition: "Agent instrumentation concerns · cases",
  agent_sensor_concerns: "Agent suspect-instrument identification · sensor/windows",
  agent_issue_types: "Agent issue-type mapping · sensor/window/type",
  detector_pressure_anomalies: "Numerical pressure anomalies · sensor/windows",
  detector_missing_values: "Numerical missing values · sensor/windows",
  localization_containment: "Source contained in an agent-proposed interval, maximum 400 m",
  accepted_report_coverage: "Accepted report coverage · pressure-triggered cases",
  judge_pass_rate: "External explanation judge pass rate · pressure-triggered cases",
  correct_withholding: "No inspection interval on cases without a leak",
  no_pressure_no_agent: "No agent invocation on stable or missing-only controls",
};

let selectedSuite = "current";
let selectedArchive = "";
let archivedReport: EvaluationReport | null = null;
let archiveLoading = false;
let archiveError = "";
let archiveRequest = 0;
let latestReport: EvaluationReport;
let readArchive: (id: string, signal: AbortSignal) => Promise<EvaluationReport>;
let archiveController: AbortController | null = null;
let detectionApproachOpen = false;

const suiteNames: Record<string, string> = {
  current: "Leak and sensor-issue detection", recovery: "Leak recovery and new leaks",
  non_leak: "No-leak scenarios and false alarms",
};
/** Preserve reader expansion while switching suites/archives; cancel obsolete archive selection reads. */
export function renderEvaluation(
  report: EvaluationReport, loader?: (id: string, signal: AbortSignal) => Promise<EvaluationReport>,
): void {
  latestReport = report;
  if (loader) readArchive = loader;
  box("evaluation-scope-label").textContent = "GROUND TRUTH / AGENT FINDINGS";
  const container = box("evaluation-results");
  container.replaceChildren();
  const tabs = raw("div", "", "evaluation-suite-selector");
  tabs.setAttribute("role", "tablist"); tabs.setAttribute("aria-label", "Evaluation approaches");
  const detection = raw("button", "Detection"); detection.type = "button";
  detection.setAttribute("role", "tab"); detection.setAttribute("aria-selected", "true");
  detection.id = "evaluation-detection-tab";
  detection.setAttribute("aria-controls", "evaluation-approach-panel");
  detection.addEventListener("keydown", event => {
    if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) event.preventDefault();
  });
  tabs.append(detection);
  container.append(tabs);
  const panel = raw("section"); panel.id = "evaluation-approach-panel";
  panel.setAttribute("role", "tabpanel");
  panel.setAttribute("aria-labelledby", detection.id);
  container.append(panel);
  const selector = raw("select"); selector.setAttribute("aria-label", "Evaluation suite");
  for (const [key, label] of Object.entries(suiteNames)) {
    const option = raw("option", label); option.value = key; selector.append(option);
  }
  selector.value = selectedSuite;
  selector.addEventListener("change", () => {
    selectedSuite = selector.value; resetArchive(); renderEvaluation(latestReport);
  });
  const controls = raw("div", "", "evaluation-suite-selector");
  controls.append(raw("label", "Evaluation suite"), selector);
  panel.append(controls);
  const current = selectedSuite === "current" ? report :
    report.additional_evaluations?.find(item => item.suite === selectedSuite);
  const history = raw("select"); history.setAttribute("aria-label", "Evaluation run");
  const latest = raw("option", "Latest result"); latest.value = ""; history.append(latest);
  const archives = report.evaluation_history?.entries.filter(item =>
    item.suite === selectedSuite && item.status === "completed") || [];
  for (const entry of archives) {
    const stamp = Date.parse(entry.created_at || "");
    const date = Number.isFinite(stamp) ? `${new Date(stamp).toISOString().slice(0, 19).replace("T", " ")} UTC` : "Date not recorded";
    const option = raw("option", `${date} · ${entry.status} · ${entry.split || "split not recorded"} · ${entry.run_id.slice(0, 8)} · ${entry.label}`);
    option.value = entry.archive_id; option.disabled = !entry.available; history.append(option);
  }
  for (const previous of current?.previous_runs || []) {
    if (previous.status !== "completed") continue;
    if (archives.some(item => item.run_id === previous.run_id)) continue;
    const option = raw("option", `${previous.run_id.slice(0, 8)} · ${previous.status} · summary only — full archive unavailable`);
    option.disabled = true; history.append(option);
  }
  if (selectedArchive && !archives.some(item => item.archive_id === selectedArchive)) {
    const option = raw("option", "Selected archived snapshot · no longer listed");
    option.value = selectedArchive; option.disabled = true; history.append(option);
  }
  history.value = selectedArchive;
  history.addEventListener("change", () => {
    resetArchive(); selectedArchive = history.value;
    if (!selectedArchive) { renderEvaluation(latestReport); return; }
    const requested = selectedArchive, suite = selectedSuite, token = archiveRequest;
    archiveController = new AbortController();
    archiveLoading = true; renderEvaluation(latestReport);
    void readArchive(requested, archiveController.signal).then(result => {
      if (token !== archiveRequest || suite !== selectedSuite || requested !== selectedArchive) return;
      if (result.historical_archive_id !== requested) throw new Error("The running API needs a reload before it can load archived evaluations.");
      if ((result.suite || "current") !== suite) throw new Error("The archived result belongs to a different evaluation suite.");
      if (result.status !== "completed") throw new Error("The selected archived evaluation is not completed.");
      archivedReport = result;
    }).catch((error: unknown) => {
      if (token === archiveRequest) archiveError = error instanceof Error ? error.message : "Unexpected archive response";
    }).finally(() => {
      if (token !== archiveRequest) return;
      archiveLoading = false; renderEvaluation(latestReport);
      box("evaluation-results").querySelector<HTMLSelectElement>('select[aria-label="Evaluation run"]')?.focus();
    });
  });
  const historyControls = raw("div", "", "evaluation-suite-selector");
  const historyLabel = raw("label", "Evaluation run"); history.id = "evaluation-history";
  historyLabel.htmlFor = history.id; historyControls.append(historyLabel, history); panel.append(historyControls);
  renderDetectionApproach(panel);
  if (report.evaluation_history?.warnings.length) {
    panel.append(raw("p", "Some archive files could not be indexed. They are unavailable, not scored as successful.", "evaluation-warning"));
  }
  if (selectedArchive && (archiveLoading || archiveError || !archivedReport)) {
    stopSpatialPlayback();
    panel.append(raw("p", archiveLoading ? "Loading the original archived result; no agents are running…" :
      `Archived result unavailable: ${archiveError || "Choose an available archive"}. No score is inferred.`, archiveError ? "error" : "muted"));
    return;
  }
  const selected = selectedArchive ? archivedReport : current;
  if (selectedArchive && selected) {
    panel.append(raw("p", `Historical result · ${selected.run_id} · saved status: ${selected.status} · ${selected.historical_archive_label}. Original predictions and recorded review-checkpoint metrics are loaded unchanged. Snapshot coverage is a display of those archived predictions; current prompts are not evaluated.`, "evaluation-warning"));
  }
  const cohorts = selected ? [selected] : [];
  const accepted = cohorts.flatMap(cohort => cohort.cases.filter(item => item.accepted_report));
  const reportOnly = accepted.filter(item => item.extraction?.status === "completed"
    && item.extraction.source_text_scope === "incident-answer-only-v1").length;
  const provenance = raw("section", "", "evaluation-warning");
  provenance.setAttribute("aria-label", "Evaluation provenance and limits");
  provenance.append(raw("h3", "What these results measure"),
    raw("p", "Final red leak findings, purple instrument findings and their detection scores use a separate LLM extraction from accepted agent incident reports. Orange pressure alerts and preliminary screening warnings remain deterministic. Ground truth supplies comparison labels, never predictions; scoring arithmetic is deterministic, not the source of agent fault labels."),
    raw("p", accepted.length
      ? `${reportOnly}/${accepted.length} accepted reports have recorded incident-report-only extraction provenance. Each positive label is linked to its quoted report explanation.`
      : "No accepted agent reports in this suite; report-based detection performance is not established."));
  if (cohorts.some(cohort => cohort.remapped_at)) {
    provenance.append(raw("p", "Archived agent reports · refreshed extraction and scores, not fresh agent runs. The original reports are unchanged, so their wording can still look old. This is not a full-cohort evaluation of the revised prompts; the separate fresh S7 +110s run does not establish their full-cohort performance."));
  } else provenance.append(raw("p",
    "Recorded results, not new inference. Current-prompt full-cohort performance is not established by opening this tab."));
  panel.append(provenance);
  if (!selected || selected.status === "not_run") {
    stopSpatialPlayback();
    panel.append(raw("h3", suiteNames[selectedSuite]),
      raw("p", "Not run: no live agent results or scores are available for this suite. Opening Evaluation never starts inference.", "evaluation-warning"),
      raw("p", selectedSuite === "recovery" ?
        "Scenarios: a leak stops and pressure recovers; a leak clears before a second incident starts on another branch. Recovery is assessed after a full clean data window, and repeat detection requires a fresh admitted report." :
        selectedSuite === "non_leak" ?
          "Scenarios: paired operating shift, shared gateway offset and restoration, and recovering telemetry gaps/invalid values, all without leakage. Unassessed windows are shown separately from false alarms." :
          "The original network evaluation has no recording yet."));
    if (selectedSuite !== "current") panel.append(raw("code",
      `subsea spatial-evaluation --suite ${selectedSuite} --split development --output <fresh-directory>`));
    return;
  }
  const body = raw("div"); panel.append(body);
  if (selected.version === "spatial-evaluation-v1" && selected.networks) {
    renderLifecycle(selected, body);
    renderSpatialEvaluation(body, selected);
    const evidence = raw("details", "", "spatial-evidence");
    evidence.append(raw("summary", "Whole-run review-checkpoint metrics, known labels, original reports and Langfuse traces"));
    const evidenceBody = raw("div");
    renderEvidence(selected, evidenceBody);
    evidence.append(evidenceBody);
    body.append(evidence);
    return;
  }
  stopSpatialPlayback();
  renderEvidence(selected, body);
}

function resetArchive(): void {
  archiveController?.abort(); archiveController = null;
  ++archiveRequest; selectedArchive = ""; archivedReport = null;
  archiveLoading = false; archiveError = "";
}

// Source-window/episode measures differ from review-checkpoint scores: uncovered
// periods, retained false alarms and fresh post-onset detections remain explicit.
function renderLifecycle(report: EvaluationReport, container: HTMLElement): void {
  const metrics = report.metrics?.temporal;
  if (!metrics) return;
  container.append(raw("h3", suiteNames[report.suite || "current"] || report.suite_name || "Evaluation"),
    raw("p", metrics.basis, "evaluation-warning"));
  if (report.implementation_unchanged === false) container.append(raw("p",
    "Implementation changed during this run. These observations are not a controlled comparison.", "evaluation-warning"));
  if (report.networks?.length) container.append(table(
    ["Case", "Recording status", "Source recorded through", "Recorded / planned windows"],
    report.networks.map(network => {
      const planned = report.duration_seconds == null ? null :
        Math.max(0, Math.floor((report.duration_seconds - network.pack.window_seconds) / network.pack.hop_seconds) + 1);
      const through = network.frames[network.frames.length - 1]?.source_seconds;
      return [network.id, network.status,
        through == null ? "Not recorded" : `${through}s`,
        `${network.frames.length}/${planned == null ? "not recorded" : planned}`];
    }),
    ["Synthetic case identifier.", "Failed recordings cannot establish performance for unrecorded events.",
      "Last captured source snapshot, not model wall time.", "Only recorded windows are scored. Missing future windows and episodes are not successful negative controls."],
  ), raw("p", "Events outside the recorded source period are not assessed; zero recorded windows is not zero misses.", "evaluation-warning"));
  if (metrics.episodes.length) container.append(table(
    ["Case / episode", "Leak period", "Fresh detection", "Active coverage misses", "Recovery", "Post-recovery false alarms"],
    metrics.episodes.map(item => [
      `${item.network_id} / ${item.episode} · ${item.segment_id}`,
      `${item.onset_seconds}s → ${item.stop_seconds == null ? "ongoing" : `${item.stop_seconds}s`}`,
      item.first_fresh_correct_review_seconds == null ? "No fresh correct report recorded" :
        `${item.first_fresh_correct_review_seconds}s · delay ${item.detection_delay_source_seconds}s`,
      `${item.uncovered_active_windows}/${item.active_windows} active windows uncovered`,
      item.stop_seconds == null ? "Not applicable: ongoing leak" :
        item.first_clear_review_seconds == null ? `No admitted clearance · ${item.clean_recovery_windows} clean windows recorded` :
          `${item.first_clear_review_seconds}s · ${item.clearance_delay_source_seconds}s after stop`,
      `${item.false_leak_recovery_windows}/${item.clean_recovery_windows} clean windows falsely reported · ${item.unassessed_recovery_windows} unassessed`,
    ]),
    ["Each injected leak episode is scored separately, even within the same case.",
      "Synthetic source onset and stop, not agent or wall-clock timing.",
      "First fresh final report identifying the correct branch after this episode starts. Old retained findings cannot count as a new detection.",
      "Leak-present snapshots without a correct-branch report, including unreviewed windows.",
      "Requires an admitted no-leak report after one full window without leakage. Failed reviews cannot prove recovery.",
      "Retained false leak reports in clean recovery windows. Windows without an admitted report remain explicitly unassessed."],
  ));
  if (metrics.controls.length) container.append(table(
    ["Control", "Recorded windows", "With report / without report", "False leak alarms", "Inspection recommendations"],
    metrics.controls.map(item => [
      `${item.network_id} · ${item.name}`, String(item.windows),
      `${item.assessed_windows} report-covered · ${item.unassessed_windows} without a report`,
      item.assessed_windows ? `${percent(item.false_leak_windows / item.windows)} (${item.false_leak_windows}/${item.windows})` :
        "Not assessed: no admitted reports",
      item.assessed_windows ? `${item.inspection_windows}/${item.windows} windows with an inspection interval` :
        "Not assessed: no admitted reports",
    ]),
    ["A synthetic scenario with no injected leak.", "Overlapping source snapshots, not independent trials.",
      "Snapshots using a latest admitted report, possibly retained, versus snapshots without one. This is not a count of fresh investigations or proof of health.",
      "Snapshots falsely reported as leakage / all recorded no-leak snapshots. Retained false reports count until reassessed.",
      "No-leak snapshots retaining a proposed inspection interval. This is an unnecessary recommendation, not equipment actuation."],
  ));
}

function renderDetectionApproach(container: HTMLElement): void {
  const approach = raw("details", "", "evaluation-scope");
  approach.open = detectionApproachOpen;
  approach.addEventListener("toggle", () => { detectionApproachOpen = approach.open; });
  approach.append(raw("summary", "Detection: approach and ground truth"));
  approach.setAttribute("aria-label", "Detection evaluation approach");
  approach.append(
    raw("h4", "What this evaluates"),
    raw("p", "Whether agents detect leaks and sensor issues from available measurements and permitted context at the correct source time. The benchmark uses synthetic pipeline scenarios with known injected events, including recovery, repeated leaks and no-leak controls."),
    raw("h4", "Goal"),
    raw("p", "Identify the correct leak branch, affected instrument and issue type promptly; avoid false alarms and unnecessarily broad inspection recommendations; and recognize when a leak clears or a new episode starts. A later correct report must not conceal an earlier missed detection."),
    raw("h4", "Ground truth and scoring"),
    raw("p", "Reference labels are defined independently by synthetic scenario recipes before the agents run. They specify injected leak branches, chainages, onset/stop times and sensor fault IDs/types. A successful agent answer is never used as ground truth."),
    table(["Stage", "How it works"], [
      ["Dataset first", "Seeded measurements and hidden source labels are frozen together. Current detection, recovery/repeated-leak and no-leak stress recordings remain separate cohorts."],
      ["Agent input", "Agents receive numerical snapshots and permitted context, not injected source labels. Source time pauses through investigation, mapping and result admission; 30× replay does not accelerate model inference."],
      ["Predictions", "A separate LLM maps accepted incident reports to leak branches, instrument IDs/types and exact supporting quotations. This extraction can err; original reports and mapping quotations remain inspectable."],
      ["Causal scoring", "Only source/snapshot/hash-matched admitted reports are used. Later reports cannot repair earlier misses. Valid retained reports persist until a newer admitted reassessment; failures do not fabricate negative findings."],
      ["Accuracy", "Precision = TP/(TP+FP); recall = TP/(TP+FN). Branch recall is correct branch identification, not exact leak position. Inspection interval containment and width are separate measures."],
      ["Timing and controls", "Each repeated episode requires fresh detection. Clearance requires a fresh negative after a full clean window. No-leak windows measure false reports; uncovered and unrecorded windows are disclosed separately."],
      ["Limits", "Related overlapping snapshots are not independent field trials. Pressure-alert markers are numerical detector outputs, not independent anomaly ground truth. Synthetic hydraulic behaviour and engineering judgment are not field validated."],
    ], ["Evaluation stage.", "Reference construction, observed prediction and deterministic scoring are distinct."]));
  container.append(approach);
}

// Render persisted deterministic truth-vs-extracted-label comparisons. The separate
// semantic judge does not award TP/FP/FN, precision, recall or localization scores.
function renderEvidence(report: EvaluationReport, container: HTMLElement): void {
  const opened = new Set([...container.querySelectorAll<HTMLDetailsElement>("details[open]")].map(item => item.dataset.case));
  container.replaceChildren();
  if (report.status === "not_run") {
    container.append(raw("p", "No recorded reference evaluation is available. Opening this tab never runs inference.", "empty"));
    return;
  }
  const metrics = report.metrics;
  container.append(
    raw("h3", `${report.split === "held_out" ? "Held-out measurements" : "Development measurements"} · ${report.status.replace(/_/g, " ")}`),
    raw("p", `${metrics?.completed_cases || 0}/${report.planned_cases} cases finished. Requested agent: ${report.agent_model}; requested extractor and separate explanation judge: ${report.evaluator_model}. Seed ${report.seed}.`),
    raw("p", "Ground truth → agents without labels → truth-blind output mapping → deterministic comparison. The separate LLM judge does not award precision, recall or F1.", "summary"),
    raw("p", "Sensor problems and leakage are scored independently because they can coexist. The original answer and exact supporting quotes remain available below."),
  );
  if (metrics) {
    const measuredLabels: Record<string, string> = report.version === "spatial-evaluation-v1" ? {
      ...labels,
      leak_recognition: "Agent leak-pattern recognition · network/review",
      agent_pipeline_identification: "Agent affected-pipeline identification · network/review/pipeline",
      instrumentation_recognition: "Agent instrumentation concerns · network/review",
      agent_sensor_concerns: "Agent suspect-instrument identification · network/review/sensor",
      agent_issue_types: "Agent issue-type mapping · network/review/sensor/type",
    } : labels;
    if (report.version === "spatial-evaluation-v1") container.append(raw("p",
      "Whole-run review-checkpoint scores across all networks and completed reviews, including later reports. These checkpoint-only scores are not the overall time-window coverage shown above; unreviewed windows and detection delays are not measured by this aggregate.",
      "evaluation-warning"));
    container.append(raw("strong", metrics.target_met ?
      report.version === "spatial-evaluation-v1" ? "Observed review-checkpoint metrics exceed 95%; this is not continuous coverage." :
        "Observed reference metrics exceed 95%." : "The >95% target is not yet met.", metrics.target_met ? "evaluation-pass" : "evaluation-warning"));
    container.append(raw("p", "These are small-sample synthetic reference results, not 95% field reliability. A withheld location or failed run is not removed from recall or coverage."));
    container.append(raw("p", "Precision: how many reported findings are correct. Recall: how many known findings were found. F1 balances both. TP means correctly found; FP means incorrectly reported; FN means missed. The displayed proportion intervals assume independent binomial observations; these related reference patterns do not establish population reliability."));
    container.append(table(
      ["Measured task / unit", "Precision", "Recall", "F1", "TP / FP / FN"],
      Object.entries(metrics.groups).map(([name, value]) => [
        measuredLabels[name] || name, rate(value.precision), rate(value.recall), rate(value.f1),
        `${value.tp} / ${value.fp} / ${value.fn}`,
      ]),
    ));
    container.append(table(
      ["Additional measure", "Observed result"],
      Object.entries(metrics.rates).map(([name, value]) => [labels[name] || name, rate(value)]),
    ));
    container.append(raw("p", `Interval midpoint error: ${metrics.localization_mean_midpoint_error_m === null ? "not measurable" : `${metrics.localization_mean_midpoint_error_m.toFixed(1)} m`}; mean proposed width: ${metrics.localization_mean_width_m === null ? "not measurable" : `${metrics.localization_mean_width_m.toFixed(1)} m`}. Midpoint error is not an exact leak-point prediction.`));
    container.append(raw("p", `Extractor/judge calibration: ${metrics.calibration_passed ? "passed" : "not passed or incomplete"}. Confirmed physical-cause assertions: ${metrics.confirmed_cause_claims}.`));
  }
  container.append(raw("h3", "Labelled datasets and recorded answers"));
  for (const item of report.cases) {
    const details = raw("details", "", "evaluation-case");
    details.dataset.case = item.case_id;
    details.open = opened.has(item.case_id);
    details.append(raw("summary", `${item.case_id} · ${item.name} · ${item.status.replace(/_/g, " ")}`));
    const source = item.truth.leak_source;
    const mapping = item.extraction?.mapping;
    details.append(table(["Known source labels · evaluation only", "Extracted agent statements"], [
      [source ? `Leak source on ${source.segment_id} at ${source.chainage_m} m` : "No injected leak", mapping ? intervalText(mapping.leaks) : "No valid mapping available"],
      [issueText(item.truth.sensor_issues), mapping ? issueText(mapping.sensor_issues) : "No valid mapping available"],
      [report.version === "spatial-evaluation-v1" ? "Numerical pressure flags are shown on the map; continuous physical influence is not a binary source label." : `Pressure anomalies: ${item.truth.pressure_anomaly_sensors.join(", ") || "none"}`, item.root_count === 0 ? "No agent invoked" : `Root state: ${item.state || "running"}`],
      [`Missing/invalid values: ${item.truth.missing_value_sensors.join(", ") || "none"}`, item.judge ? `Explanation judge: ${item.judge.status}; ${item.judge.passed ? "passed" : "not passed"}` : "Explanation judge not completed"],
    ]));
    details.append(raw("p", `Agent time: ${item.agent_elapsed_seconds === undefined ? "not reported" : `${item.agent_elapsed_seconds.toFixed(1)} s`}; agent model calls: ${item.agent_calls === undefined ? (item.root_count === 0 ? "0" : "not reported") : item.agent_calls}.`));
    const observed = [...new Set((item.model_receipts || []).flatMap(value => value.observed_model ? [value.observed_model] : []))];
    details.append(raw("p", `Observed agent models: ${observed.join(", ") || (item.root_count === 0 ? "no model invoked" : "not yet reported")}.`));
    details.append(raw("p", `Observed extractor: ${item.extraction?.model_receipt?.observed_model || "not reported"}; observed explanation judge: ${item.judge?.model_receipt?.observed_model || "not reported"}.`));
    if (item.error_code || item.extraction?.error_code) details.append(raw("p", `Recorded error: ${item.error_code || item.extraction?.error_code}`, "error"));
    if (item.interpretation) details.append(raw("h4", "Original accepted engineering briefing"), raw("p", item.interpretation.answer.text, "evaluation-answer"));
    if (item.answer) {
      const complete = raw("details");
      complete.dataset.case = `${item.case_id}:report`;
      complete.open = opened.has(complete.dataset.case);
      complete.append(raw("summary", "Complete accepted report · sensor groups and checked evidence"), raw("p", item.answer, "evaluation-answer"));
      details.append(complete);
    }
    if (mapping) {
      details.append(raw("h4", "Mapping evidence · verbatim agent quotations"));
      const quotes = [...mapping.leaks.map(value => value.quote), ...mapping.sensor_issues.flatMap(value => value.quote ? [value.quote] : []), ...(mapping.instrumentation_quote ? [mapping.instrumentation_quote] : [])];
      quotes.forEach(quote => details.append(raw("p", `${quote.path}: “${quote.text}”`, "evaluation-quote")));
    }
    if (item.judge?.verdict) details.append(table(
      ["Explanation dimension", "Score / 2", "Judge rationale"],
      Object.entries(item.judge.verdict.dimensions).map(([name, value]) => [name.replace(/_/g, " "), String(value.score), value.reason]),
    ));
    (item.traces || []).forEach(value => details.append(traceLine(agentName(value.role), value.trace)));
    details.append(traceLine("Truth-blind extraction", item.extraction?.trace), traceLine("External explanation judge", item.judge?.trace));
    details.append(raw("p", `Immutable dataset SHA-256: ${item.dataset_sha256}`, "evaluation-hash"));
    container.append(details);
  }
  container.append(raw("h3", "Calibration controls"));
  container.append(table(["Extractor control", "Deterministic expected mapping"], (report.mapping_calibration || []).map(item => [item.name, item.passed ? "Matched" : "Not matched"])));
  container.append(table(["Explanation judge control", "Expected verdict", "Observed verdict"], (report.judge_calibration || []).map(item => [item.identity, item.expected_pass ? "Accept" : "Reject", item.status === "completed" ? (item.passed ? "Accept" : "Reject") : "No valid verdict"])));
  const scope = raw("details", "", "evaluation-scope"); scope.dataset.case = "scope"; scope.open = opened.has("scope");
  scope.append(raw("summary", "Measurement scope and limitations"));
  scope.append(raw("p", `Implementation SHA-256: ${report.implementation_sha256 || "not recorded"}. Code unchanged throughout execution: ${report.implementation_unchanged === undefined ? "not yet verified" : report.implementation_unchanged ? "verified" : "not verified"}.`));
  (report.limitations || []).forEach(value => scope.append(raw("p", value)));
  container.append(scope, raw("p", `Recorded run: ${report.run_id}. Viewing these results never invokes agents or changes monitoring evidence.`, "muted"));
  if (report.previous_runs?.length) {
    container.append(raw("h3", "Retained prior cohorts · no failed attempts erased"));
    container.append(table(
      ["Run / split / seed", "Leak recall", "Instrumentation precision / recall", "Accepted coverage", "Explanation judge pass rate"],
      report.previous_runs.map(previous => [
        `${previous.run_id} · ${previous.split} · ${previous.seed} · ${previous.status}`,
        previous.metrics ? rate(previous.metrics.groups.leak_recognition.recall) : "Not measured",
        previous.metrics ? `${rate(previous.metrics.groups.instrumentation_recognition.precision)} / ${rate(previous.metrics.groups.instrumentation_recognition.recall)}` : "Not measured",
        previous.metrics ? rate(previous.metrics.rates.accepted_report_coverage) : "Not measured",
        previous.metrics ? rate(previous.metrics.rates.judge_pass_rate) : "Not measured",
      ]),
    ));
    container.append(raw("p", "Development cohorts may use different prompts or extraction protocols. Prior measurements are retained as recorded, not silently regraded.", "muted"));
  }
}
