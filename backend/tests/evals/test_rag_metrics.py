"""Unit tests for RAG Retrieval Metrics (TASK OPS-08)."""

from app.evals.retrieval_metrics import (
    compute_ndcg_at_k,
    compute_precision_at_k,
    compute_recall_at_k,
    compute_reciprocal_rank,
    evaluate_retrieval_batch,
)
from app.rag.grounding import GroundingVerifier
from app.rag.models import ClaimEntailment, DocumentChunk


def test_retrieval_metrics_individual():
    retrieved = ["doc1", "doc2", "doc3", "doc4", "doc5"]
    relevant = {"doc2", "doc4", "doc6"}
    relevance_scores = {"doc2": 2.0, "doc4": 1.0, "doc6": 3.0}

    assert compute_precision_at_k(retrieved, relevant, k=1) == 0.0
    assert compute_precision_at_k(retrieved, relevant, k=2) == 0.5
    assert compute_precision_at_k(retrieved, relevant, k=4) == 0.5

    assert compute_recall_at_k(retrieved, relevant, k=1) == 0.0
    assert compute_recall_at_k(retrieved, relevant, k=2) == round(1.0 / 3.0, 4)
    assert compute_recall_at_k(retrieved, relevant, k=4) == round(2.0 / 3.0, 4)

    assert compute_reciprocal_rank(retrieved, relevant) == 0.5

    ndcg_2 = compute_ndcg_at_k(retrieved, relevance_scores, k=2)
    assert 0.0 < ndcg_2 <= 1.0


def test_retrieval_batch_evaluation():
    batch = [
        {"query_id": "q1", "retrieved": ["d1", "d2", "d3"], "relevant": ["d1"]},
        {"query_id": "q2", "retrieved": ["d4", "d5", "d6"], "relevant": ["d5"]},
    ]
    res = evaluate_retrieval_batch(batch, k_values=[1, 3])
    assert res.total_queries == 2
    assert res.mean_mrr == 0.75
    assert res.mean_precision_at_k[1] == 0.5
    assert res.mean_recall_at_k[3] == 1.0


def test_grounding_verifier_supported_and_hallucinated():
    verifier = GroundingVerifier()
    passages = [
        DocumentChunk(
            chunk_id="c1",
            content="In Q3 2025, enterprise revenue reached $5.2M, representing a 14% year-over-year increase.",
            tenant_id="tenant-eval",
            source="q3.txt",
        ),
        DocumentChunk(
            chunk_id="c2",
            content="Operating expenses for the quarter were recorded at $1.1M.",
            tenant_id="tenant-eval",
            source="q3.txt",
        ),
    ]
    supported = verifier.verify(
        "Revenue reached $5.2M with a 14% increase. Operating expenses were recorded at $1.1M.",
        passages,
        tenant_id="tenant-eval",
    )
    assert supported.is_grounded is True
    assert supported.groundedness_ratio == 1.0

    hallucinated = verifier.verify(
        "Revenue reached $99.9M with massive 55% growth across all sectors.",
        passages,
        tenant_id="tenant-eval",
    )
    assert hallucinated.is_grounded is False
    assert any(c.entailment != ClaimEntailment.SUPPORTED for c in hallucinated.claims)
