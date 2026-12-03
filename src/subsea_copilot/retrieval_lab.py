"""Local retrieval experiments; no change to the runtime's lexical tool or authority."""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Sequence
from datetime import datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

import numpy as np
from numpy.typing import NDArray
from pydantic import Field

from .config import Settings
from .contracts import Contract, ReplaySession, content_hash
from .history import admissible
from .history_data import (
    DEFAULT_HISTORY_PATH,
    EXTENDED_HISTORY_PATH,
    SYNTHETIC_EPOCH,
    history_index_rows,
)
from .showcase_evaluation import Split
from .store import Store
from .synthetic import SOURCE_VERSION

QUESTIONS_PATH = DEFAULT_HISTORY_PATH.with_name("retrieval-questions.json")
EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
RERANKING_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"
TOP_K = 5
CANDIDATE_K = 10
RRF_CONSTANT = 60


class RetrievalCase(Contract):
    id: str
    split: Split
    family: str
    scenario: str
    query: str = Field(min_length=1, max_length=160)
    asset_ids: list[str] = Field(default_factory=lambda: ["northsea"], min_length=1, max_length=12)
    clock_seconds: int = Field(default=185, ge=0, le=360)
    relevance: dict[str, int]


class SemanticModels(Protocol):
    def encode(self, texts: Sequence[str], *, query: bool = False) -> NDArray[np.float32]: ...

    def rerank(self, query: str, documents: Sequence[str]) -> list[float]: ...


class LocalModels:
    def __init__(self, cache_dir: Path, *, allow_download: bool = False) -> None:
        from fastembed import TextEmbedding
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        self.encoder = TextEmbedding(
            model_name=EMBEDDING_MODEL,
            cache_dir=str(cache_dir),
            threads=2,
            providers=["CPUExecutionProvider"],
            local_files_only=not allow_download,
        )
        self.cross_encoder = TextCrossEncoder(
            model_name=RERANKING_MODEL,
            cache_dir=str(cache_dir),
            threads=2,
            providers=["CPUExecutionProvider"],
            local_files_only=not allow_download,
        )
        self.cache_dir = cache_dir

    def encode(self, texts: Sequence[str], *, query: bool = False) -> NDArray[np.float32]:
        values = (
            self.encoder.query_embed(list(texts))
            if query
            else self.encoder.passage_embed(list(texts))
        )
        return np.asarray(list(values), dtype=np.float32)

    def rerank(self, query: str, documents: Sequence[str]) -> list[float]:
        return [float(score) for score in self.cross_encoder.rerank(query, list(documents))]

    def provenance(self) -> dict[str, Any]:
        files = {
            str(path.relative_to(self.cache_dir)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(self.cache_dir.rglob("*"))
            if path.is_file() and path.suffix in {".onnx", ".json", ".txt"}
        }
        if not any(path.endswith(".onnx") for path in files):
            raise ValueError(
                "Local model artifacts are missing; no model provenance can be recorded."
            )
        return {
            "fastembed_version": version("fastembed"),
            "embedding_model": EMBEDDING_MODEL,
            "embedding_license": "MIT",
            "reranking_model": RERANKING_MODEL,
            "reranking_license": "Apache-2.0",
            "providers": ["CPUExecutionProvider"],
            "artifact_sha256": files,
        }


def load_cases(path: Path = QUESTIONS_PATH) -> list[RetrievalCase]:
    envelope = json.loads(path.read_text(encoding="utf-8"))
    if envelope["schema_version"] != "showcase-retrieval-questions-v1":
        raise ValueError("Unknown retrieval question schema.")
    cases = [RetrievalCase.model_validate(value) for value in envelope["cases"]]
    if len({case.id for case in cases}) != len(cases):
        raise ValueError("Retrieval case IDs must be unique.")
    families = {
        split: {case.family for case in cases if case.split == split}
        for split in ("development", "held_out")
    }
    if families["development"] & families["held_out"]:
        raise ValueError("Retrieval families overlap across the declared splits.")
    if any(grade not in {1, 2, 3} for case in cases for grade in case.relevance.values()):
        raise ValueError("Relevance grades must be 1, 2 or 3; omit irrelevant document IDs.")
    return cases


def ranking_metrics(ranked: Sequence[str], relevance: dict[str, int]) -> dict[str, float | None]:
    if len(set(ranked)) != len(ranked):
        raise ValueError("Duplicate search hits cannot inflate ranking scores.")
    if not relevance:
        return {"recall_at_5": None, "ndcg_at_5": None}
    top = ranked[:TOP_K]
    recall = len(set(top) & relevance.keys()) / len(relevance)
    dcg = sum(
        (2 ** relevance.get(identifier, 0) - 1) / math.log2(index + 2)
        for index, identifier in enumerate(top)
    )
    ideal = sum(
        (2**grade - 1) / math.log2(index + 2)
        for index, grade in enumerate(sorted(relevance.values(), reverse=True)[:TOP_K])
    )
    return {"recall_at_5": recall, "ndcg_at_5": dcg / ideal}


def semantic_rankings(
    query: str,
    documents: list[dict[str, Any]],
    lexical_ids: list[str],
    models: SemanticModels,
) -> tuple[dict[str, list[str]], dict[str, float]]:
    by_id = {document["id"]: document for document in documents}
    if len(by_id) != len(documents) or not set(lexical_ids) <= by_id.keys():
        raise ValueError("Candidates must be unique and inside the eligible source pool.")
    if not documents:
        return {"R1": [], "R2": []}, {"index_seconds": 0.0, "R1_seconds": 0.0, "R2_seconds": 0.0}
    texts = [document["title"] + "\n" + document["body"] for document in documents]
    started = time.perf_counter()
    matrix = models.encode(texts)
    index_seconds = time.perf_counter() - started
    started = time.perf_counter()
    query_vector = models.encode([query], query=True)
    if (
        matrix.ndim != 2
        or matrix.shape[0] != len(documents)
        or matrix.shape[1] == 0
        or query_vector.shape != (1, matrix.shape[1])
        or not np.isfinite(matrix).all()
        or not np.isfinite(query_vector).all()
    ):
        raise ValueError("Embedding shapes and finite values must match the candidate pool.")
    norms = np.linalg.norm(matrix, axis=1) * np.linalg.norm(query_vector[0])
    if np.any(norms == 0):
        raise ValueError("Zero embeddings cannot supply meaningful cosine rankings.")
    similarities = matrix @ query_vector[0] / norms
    dense = [
        documents[index]["id"]
        for index in sorted(
            range(len(documents)),
            key=lambda index: (-float(similarities[index]), documents[index]["id"]),
        )[:CANDIDATE_K]
    ]
    fusion: dict[str, float] = {}
    for ranking in (lexical_ids, dense):
        for index, identifier in enumerate(ranking):
            fusion[identifier] = fusion.get(identifier, 0.0) + 1 / (RRF_CONSTANT + index + 1)
    hybrid = sorted(fusion, key=lambda identifier: (-fusion[identifier], identifier))[:CANDIDATE_K]
    hybrid_seconds = time.perf_counter() - started
    scores = models.rerank(
        query,
        [by_id[identifier]["title"] + "\n" + by_id[identifier]["body"] for identifier in hybrid],
    )
    if len(scores) != len(hybrid) or not all(math.isfinite(score) for score in scores):
        raise ValueError("Reranking must score every candidate with a finite value.")
    reranked = [
        hybrid[index]
        for index in sorted(
            range(len(hybrid)),
            key=lambda index: (-scores[index], hybrid[index]),
        )
    ]
    return {"R1": hybrid[:TOP_K], "R2": reranked[:TOP_K]}, {
        "index_seconds": index_seconds,
        "R1_seconds": hybrid_seconds,
        "R2_seconds": time.perf_counter() - started,
    }


def verify_eligible(
    documents: list[dict[str, Any]],
    as_of: datetime,
    assets: list[str],
) -> None:
    for document in documents:
        if not set(document["asset_ids"]) & set(assets) or any(
            datetime.fromisoformat(document[field]) > as_of
            for field in ("available_at", "authored_at", "effective_from")
        ):
            raise ValueError("Retrieval received an out-of-scope or future document.")


def evaluate_retrieval(
    settings: Settings,
    output: Path,
    *,
    split: Split,
    models: SemanticModels | None = None,
    model_provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cohort = [case for case in load_cases() if case.split == split]
    output.mkdir(parents=True, exist_ok=True)
    frozen: dict[str, Any] = {
        "schema_version": "showcase-retrieval-contract-v1",
        "questions_sha256": hashlib.sha256(QUESTIONS_PATH.read_bytes()).hexdigest(),
        "corpus_sha256": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (DEFAULT_HISTORY_PATH, EXTENDED_HISTORY_PATH)
        },
        "code_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "store_sha256": hashlib.sha256(
            Path(__file__).with_name("store.py").read_bytes()
        ).hexdigest(),
        "top_k": TOP_K,
        "candidate_k": CANDIDATE_K,
        "rrf_constant": RRF_CONSTANT,
        "models": model_provenance,
        "split": split,
        "chunking": (
            "One original short record; body offsets 0..len(body). Models truncate at 512 tokens."
        ),
        "labels": "Authored relevance, not independent review or causal truth.",
    }
    frozen["contract_sha256"] = content_hash(frozen)
    with (output / "contract.json").open("x", encoding="utf-8") as stream:
        json.dump(frozen, stream, indent=2, allow_nan=False)
    results: list[dict[str, Any]] = []
    with (
        Store(
            settings.database_dsn,
            tenant_id="retrieval-" + uuid4().hex,
            tools_dsn=settings.tools_dsn,
            site_id=settings.site_id,
            qualification=True,
        ) as store,
        (output / "queries.jsonl").open("x", encoding="utf-8") as stream,
    ):
        for case in cohort:
            corpus = EXTENDED_HISTORY_PATH if case.scenario == "S7" else DEFAULT_HISTORY_PATH
            corpus_version = store.install_history(history_index_rows(corpus))
            replay = store.create_replay(
                ReplaySession(
                    id="retrieval-" + uuid4().hex,
                    tenant_id=store.tenant_id,
                    site_id=store.site_id,
                    scenario=case.scenario,
                    source_version=SOURCE_VERSION,
                    epoch=SYNTHETIC_EPOCH,
                    clock_seconds=case.clock_seconds,
                )
            )
            as_of = SYNTHETIC_EPOCH + timedelta(seconds=case.clock_seconds)
            pool = store.history_documents(
                replay.id,
                corpus_version,
                as_of,
                assets=case.asset_ids,
                limit=256,
            )
            verify_eligible(pool, as_of, case.asset_ids)
            if len(pool) == 256 or not case.relevance.keys() <= {
                document["id"] for document in pool
            }:
                raise ValueError("The bounded eligible pool does not cover the labeled query.")
            started = time.perf_counter()
            lexical = store.history_documents(
                replay.id,
                corpus_version,
                as_of,
                query=case.query,
                assets=case.asset_ids,
            )
            times = {"R0_seconds": time.perf_counter() - started}
            rankings = {"R0": [document["id"] for document in lexical][:TOP_K]}
            if models is not None:
                alternatives, semantic_times = semantic_rankings(
                    case.query,
                    pool,
                    [document["id"] for document in lexical],
                    models,
                )
                rankings.update(alternatives)
                times.update(semantic_times)
            by_id = {document["id"]: document for document in pool}
            row = {
                "case_id": case.id,
                "corpus_version": corpus_version,
                "as_of": as_of.isoformat(),
                "query": case.query,
                "eligible_document_ids": sorted(by_id),
                "no_approved_answer": not case.relevance,
                "times": times,
                "arms": {
                    arm: {
                        "metrics": ranking_metrics(ranking, case.relevance),
                        "hits": [
                            {
                                "document_id": identifier,
                                "admissible": admissible(by_id[identifier], as_of),
                                "body_sha256": hashlib.sha256(
                                    by_id[identifier]["body"].encode("utf-8")
                                ).hexdigest(),
                                "body_start": 0,
                                "body_end": len(by_id[identifier]["body"]),
                            }
                            for identifier in ranking
                        ],
                    }
                    for arm, ranking in rankings.items()
                },
            }
            results.append(row)
            stream.write(json.dumps(row, allow_nan=False) + "\n")
            stream.flush()
    arms = ("R0", "R1", "R2") if models is not None else ("R0",)
    summary = {
        arm: {
            "positive_queries": sum(not row["no_approved_answer"] for row in results),
            **{
                metric: float(
                    np.mean(
                        [
                            row["arms"][arm]["metrics"][metric]
                            for row in results
                            if not row["no_approved_answer"]
                        ]
                    )
                )
                for metric in ("recall_at_5", "ndcg_at_5")
            },
            "no_answer_queries_with_candidates": sum(
                row["no_approved_answer"] and bool(row["arms"][arm]["hits"]) for row in results
            ),
        }
        for arm in arms
    }
    report = {
        "contract_sha256": frozen["contract_sha256"],
        "summary": summary,
        "split": split,
        "runtime_retrieval_changed": False,
        "hosted_inference_calls": 0,
        "limitations": [
            "Small author-labeled synthetic corpus; no field or independent accuracy claim.",
            "No-answer queries may return related records; retrieval is not answer authorization.",
            "Source authority remains labeled independently of relevance rank.",
            "No downstream diagnostic improvement measured by this retrieval-only laboratory.",
            "Index construction is measured separately; no vector database or hosted inference.",
        ],
    }
    with (output / "summary.json").open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
    return report
