import json
import os
from datetime import UTC, datetime

import numpy as np
import pytest

from subsea_copilot.retrieval_lab import ranking_metrics, semantic_rankings, verify_eligible
from subsea_copilot.showcase_evaluation import comparison_summary, freeze_contract


@pytest.fixture(scope="module")
def owned_settings():
    from subsea_copilot.config import Settings
    from subsea_copilot.store import migrate

    if not os.environ.get("SUBSEA_DB_ADMIN_PASSWORD"):
        pytest.skip("Requires the migrated, independently owned PostgreSQL environment.")
    settings = Settings.from_env()
    migrate(
        settings.admin_dsn,
        settings.app_password,
        settings.tools_password,
        settings.checkpoint_password,
    )
    return settings


@pytest.mark.integration
def test_comparison_records_interrupted_attempt_before_reraising(
    tmp_path,
    monkeypatch,
    owned_settings,
):
    import subsea_copilot.showcase_evaluation as evaluation

    monkeypatch.setattr(evaluation, "ROOT_WATCHDOG_SECONDS", -1)
    with pytest.raises(RuntimeError, match="watchdog expired"):
        evaluation.compare(
            owned_settings,
            tmp_path,
            mode="scripted",
            split="development",
            case_limit=2,
        )
    rows = [json.loads(line) for line in (tmp_path / "attempts.jsonl").read_text().splitlines()]
    assert rows[-1]["arm"] == "A1" and rows[-1]["harness_interrupted"]
    assert not rows[-1]["accepted"] and rows[-1]["model_calls"] == 0
    report = json.loads((tmp_path / "summary.json").read_text())
    assert report["run_status"] == "interrupted"
    assert report["summary"]["A1"]["attempted"] == 1
    assert report["summary"]["A1"]["failed_or_withheld"] == 1
    assert report["summary"]["A1"]["not_attempted"] == 1


@pytest.mark.integration
def test_comparison_stops_after_child_quota_failure_without_attempting_later_cases(
    tmp_path,
    monkeypatch,
    owned_settings,
):
    import subsea_copilot.showcase_evaluation as evaluation
    from subsea_copilot.runtime.scripted import ScriptedChatModel
    from subsea_copilot.validation import ValidationError

    class QuotaModel(ScriptedChatModel):
        def _generate(self, *args, **kwargs):
            raise ValidationError("proxy_quota", "Controlled scripted quota fault.")

    monkeypatch.setattr(
        evaluation,
        "qualification_model_factory",
        lambda settings, model: (
            lambda role, mode: (
                QuotaModel(role=role) if role == "event_diagnosis" else ScriptedChatModel(role=role)
            )
        ),
    )
    report = evaluation.compare(
        owned_settings,
        tmp_path,
        mode="scripted",
        split="development",
        case_limit=2,
    )
    assert report["provider_blocked"] == "proxy_quota"
    assert report["run_status"] == "provider_blocked"
    rows = [json.loads(line) for line in (tmp_path / "attempts.jsonl").read_text().splitlines()]
    assert [row["arm"] for row in rows] == ["F0", "A1", "A2"]
    assert rows[-1]["error_code"] == "child_failed"
    assert not rows[-1]["accepted"]
    assert report["summary"]["A2"]["not_attempted"] == 1


def test_frozen_contract_cannot_be_silently_overwritten(tmp_path, monkeypatch):
    import subsea_copilot.showcase_evaluation as evaluation

    original = freeze_contract(tmp_path)
    monkeypatch.setattr(evaluation, "contract", lambda: {**original, "changed": True})
    with pytest.raises(ValueError, match="Frozen contract changed"):
        freeze_contract(tmp_path)
    assert json.loads((tmp_path / "contract.json").read_text()) == original


def test_comparison_keeps_failures_unattempted_and_scripted_scores_distinct():
    rows = [
        {
            "arm": "A1",
            "accepted": False,
            "structured_label_agreement": False,
            "model_calls": 2,
            "tool_calls": 3,
            "elapsed_seconds": 4.0,
        },
    ]
    summary = comparison_summary(rows, 3, "scripted")
    assert summary["A1"]["not_attempted"] == 2
    assert summary["A1"]["failed_or_withheld"] == 1
    assert summary["A1"]["structured_label_agreement"] is None
    assert summary["A2"]["planned"] == 3 and summary["A2"]["accepted"] == 0


def test_unscored_live_prose_is_not_reported_as_zero_label_accuracy():
    rows = [
        {
            "arm": "A1",
            "accepted": True,
            "structured_label_agreement": None,
            "model_calls": 5,
            "tool_calls": 10,
            "elapsed_seconds": 4.0,
        },
    ]
    summary = comparison_summary(rows, 3, "live")
    assert summary["A1"]["accepted"] == 1
    assert summary["A1"]["structured_label_agreement"] is None
    assert summary["A1"]["structured_label_scored"] == 0
    assert summary["A2"]["structured_label_agreement"] is None
    assert summary["A1"]["not_attempted"] == 2


def test_measurement_only_policy_does_not_grade_a_deliberately_absent_label():
    from subsea_copilot.contracts import AgentResult, AgentTask, utc_now
    from subsea_copilot.showcase_evaluation import structured_label_agreement

    root = AgentTask(
        id="comparison",
        root_id="comparison",
        generation_id="generation",
        snapshot_id="snapshot",
        site_id="northsea",
        role="operator_response",
        purpose="answer_incident_question",
        question="What should an engineer inspect?",
        mode="live",
        state="SUCCEEDED",
        deadline=utc_now(),
        decision_policy="llm-diagnosis-v1",
        result=AgentResult(outcome="supported", claim_refs=[], limitations=[]),
    )
    assert structured_label_agreement(root, "suspected_leak") is None
    legacy = root.model_copy(update={"decision_policy": "legacy-v1"})
    assert structured_label_agreement(legacy, "suspected_leak") is False
    legacy.result = legacy.result.model_copy(update={"hypothesis": "suspected_leak"})
    assert structured_label_agreement(legacy, "suspected_leak") is True


def test_ranking_metrics_penalize_missed_and_misranked_sources_and_exclude_no_answer():
    scores = ranking_metrics(["distractor", "relevant"], {"relevant": 3, "missing": 1})
    assert scores["recall_at_5"] == 0.5
    assert 0 < scores["ndcg_at_5"] < 1
    assert ranking_metrics(["related"], {}) == {"recall_at_5": None, "ndcg_at_5": None}
    with pytest.raises(ValueError, match="Duplicate"):
        ranking_metrics(["same", "same"], {"same": 3})


class FixtureModels:
    def __init__(self):
        self.inputs = []

    def encode(self, texts, *, query=False):
        self.inputs.extend(texts)
        return np.array([[1.0, 0.0]] if query else [[0.0, 1.0], [1.0, 0.0]], dtype=np.float32)

    def rerank(self, query, documents):
        self.inputs.extend(documents)
        return [1.0 if "target" in document else 0.0 for document in documents]


def test_hybrid_reranking_uses_only_eligible_source_text_and_records_no_gold_inputs():
    documents = [
        {"id": "noise", "title": "Distractor", "body": "Unrelated text."},
        {"id": "match", "title": "Evidence", "body": "The target original record."},
    ]
    models = FixtureModels()
    rankings, times = semantic_rankings("question", documents, ["noise"], models)
    assert rankings["R2"][0] == "match"
    assert set(rankings["R1"]) == {"noise", "match"}
    assert all("relevance" not in text and "held_out" not in text for text in models.inputs)
    assert times["index_seconds"] >= 0
    with pytest.raises(ValueError, match="eligible"):
        semantic_rankings("question", documents, ["foreign"], models)


@pytest.mark.parametrize("bad", [np.nan, 0.0])
def test_invalid_vectors_are_rejected_not_silently_replaced(bad):
    class InvalidModels(FixtureModels):
        def encode(self, texts, *, query=False):
            return np.full((len(texts), 2), bad, dtype=np.float32)

    with pytest.raises(ValueError, match="Embedding|Zero embeddings"):
        semantic_rankings(
            "question",
            [{"id": "one", "title": "Title", "body": "Original"}],
            ["one"],
            InvalidModels(),
        )


def test_future_or_other_asset_documents_never_reach_ranking():
    document = {
        "asset_ids": ["P1"],
        "available_at": "2026-01-01T00:04:00+00:00",
        "authored_at": "2026-01-01T00:00:00+00:00",
        "effective_from": "2026-01-01T00:00:00+00:00",
    }
    with pytest.raises(ValueError, match="future"):
        verify_eligible([document], datetime(2026, 1, 1, 0, 3, tzinfo=UTC), ["P1"])
    with pytest.raises(ValueError, match="scope"):
        verify_eligible([document], datetime(2026, 1, 1, 0, 5, tzinfo=UTC), ["P2"])
