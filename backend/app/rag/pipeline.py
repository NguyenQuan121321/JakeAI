"""Unified Lean Dense RAG Pipeline for JakeAI Platform."""

from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import Any

from app.rag.citations import CitationGenerator
from app.rag.context_selector import ContextSelector, get_context_selector
from app.rag.embedding import EmbeddingServiceError
from app.rag.grounding import (
    GroundingVerifier,
    get_grounding_verifier,
    is_epistemic_abstention,
)
from app.rag.ingestion import (
    DocumentIngestionPipeline,
    DocumentIngestRequest,
    DocumentIngestResponse,
    default_ingestion_pipeline,
)
from app.rag.models import (
    AbstentionReason,
    Citation,
    ClaimEntailment,
    ContextSelectionResult,
    RAGGenerationResult,
    RetrievalResult,
)
from app.rag.retriever import (
    DenseRetriever,
    default_dense_retriever,
)
from app.rag.vector_store import VectorStoreUnavailableError

logger = logging.getLogger(__name__)

DEFAULT_RAG_SYSTEM_PROMPT = (
    "You are JakeAI's verified enterprise financial and technical knowledge specialist.\n"
    "Answer the user query faithfully and accurately based strictly on the provided verified sources.\n"
    "Rules:\n"
    "1. Only state facts, numbers, dates, and metrics directly supported by the context.\n"
    "2. Never fabricate, estimate, or hallucinate financial figures.\n"
    "3. Reference source documents using inline citations like [^1], [^2] where applicable.\n"
    "4. If the context does not contain enough information, explicitly state that."
)


async def _default_call_upstream_llm(*args: Any, **kwargs: Any) -> Any:
    """Default forwarder to app.core.llm_provider.call_upstream_llm."""
    from app.core.llm_provider import call_upstream_llm as _call_llm

    return await _call_llm(*args, **kwargs)


call_upstream_llm = _default_call_upstream_llm


async def call_upstream_llm_detailed(*args: Any, **kwargs: Any) -> Any:
    """Module-level forwarder to app.core.llm_provider.call_upstream_llm_detailed."""
    from app.core.llm_provider import call_upstream_llm_detailed as _call_llm_detailed

    return await _call_llm_detailed(*args, **kwargs)


def _empty_context() -> ContextSelectionResult:
    return ContextSelectionResult(
        selected_chunks=[],
        formatted_context="",
        raw_tokens=0,
        selected_tokens=0,
        tokens_saved=0,
        reduction_ratio=0.0,
        pruned_chunks_count=0,
        citations_preserved=[],
    )


def _estimate_usage(prompt: str, answer: str, model: str) -> dict[str, Any]:
    """Compute fallback token and Decimal cost telemetry when only text is returned."""
    from app.finops.pricing import get_pricing
    from app.optimizer.token_pruner import estimate_tokens

    input_tokens = max(0, int(estimate_tokens(prompt)))
    output_tokens = max(0, int(estimate_tokens(answer)))
    pricing = get_pricing(model)
    cost = (
        (
            Decimal(input_tokens) * Decimal(str(pricing.input_per_million))
            + Decimal(output_tokens) * Decimal(str(pricing.output_per_million))
        )
        / Decimal("1000000")
    ).quantize(Decimal("0.00000001"))
    provider = (
        "openai"
        if "gpt" in model.lower()
        else "anthropic"
        if "claude" in model.lower()
        else "gemini"
    )
    return {
        "provider": provider,
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost,
    }


class RAGPipeline:
    """Enterprise RAG engine unifying dense Qdrant retrieval, context selection, and synthesis."""

    def __init__(
        self,
        retriever: DenseRetriever | None = None,
        ingestion_pipeline: DocumentIngestionPipeline | None = None,
        context_selector: ContextSelector | None = None,
        citation_generator: CitationGenerator | None = None,
        grounding_verifier: GroundingVerifier | None = None,
    ) -> None:
        self.retriever = retriever or default_dense_retriever
        if ingestion_pipeline is not None:
            self.ingestion_pipeline = ingestion_pipeline
        elif retriever is not None:
            self.ingestion_pipeline = DocumentIngestionPipeline(
                retriever=self.retriever
            )
        else:
            self.ingestion_pipeline = default_ingestion_pipeline
        self.context_selector = context_selector or get_context_selector()
        self.citation_generator = citation_generator or CitationGenerator()
        self.grounding_verifier = grounding_verifier or get_grounding_verifier()

    async def ingest_document(
        self,
        request: DocumentIngestRequest,
        tenant_id: str,
        *,
        created_by: str = "system",
        persist_catalog: bool = True,
    ) -> DocumentIngestResponse:
        """Ingest, chunk, tag metadata, and index document into tenant namespace."""
        return await self.ingestion_pipeline.ingest(
            request=request,
            tenant_id=tenant_id,
            created_by=created_by,
            persist_catalog=persist_catalog,
        )

    async def retrieve_candidates(
        self,
        query: str,
        tenant_id: str,
        candidate_pool: int = 15,
        top_k: int = 5,
    ) -> RetrievalResult:
        """Retrieve top-K dense vector candidates from Qdrant strictly scoped by tenant."""
        return await self.retriever.retrieve(
            query=query,
            tenant_id=tenant_id,
            top_k=top_k,
            candidate_pool=candidate_pool,
        )

    async def retrieve_and_select_context(
        self,
        query: str,
        tenant_id: str,
        top_k: int = 5,
        candidate_pool: int = 15,
        max_context_tokens: int = 800,
        min_relative_score: float = 0.30,
        redundancy_threshold: float = 0.65,
    ) -> tuple[RetrievalResult, ContextSelectionResult]:
        """Retrieve candidate passages and select minimal sufficient evidence context."""
        retrieval_res = await self.retrieve_candidates(
            query=query,
            tenant_id=tenant_id,
            candidate_pool=candidate_pool,
            top_k=top_k,
        )

        context_res = self.context_selector.select_context(
            candidates=retrieval_res.chunks,
            query=query,
            tenant_id=tenant_id,
            max_tokens=max_context_tokens,
            min_relative_score=min_relative_score,
            redundancy_threshold=redundancy_threshold,
        )

        return retrieval_res, context_res

    async def generate_grounded_answer(
        self,
        query: str,
        tenant_id: str,
        max_context_tokens: int = 800,
        top_k: int = 5,
        candidate_pool: int = 15,
        model: str | None = None,
        system_instruction: str | None = None,
        correlation_id: str | None = None,
        task_constraints: list[str] | str | None = None,
        conversation_history: list[dict[str, Any]] | str | None = None,
        verified_memory: list[str] | list[Any] | str | None = None,
    ) -> RAGGenerationResult:
        """Execute end-to-end grounded RAG generation with citations and usage telemetry."""
        start_time = time.time()

        # Input guardrail check.
        from app.guardrails import GuardrailsEngine

        guard_decision = GuardrailsEngine.inspect_input(query)
        if not guard_decision.allowed:
            elapsed = round((time.time() - start_time) * 1000, 2)
            return RAGGenerationResult(
                query=query,
                tenant_id=tenant_id,
                answer=(
                    f"I cannot process this request because it violates safety policies "
                    f"({guard_decision.violation_type or 'SECURITY_VIOLATION'})."
                ),
                citations=[],
                context_selection=_empty_context(),
                latency_ms=elapsed,
                status="ABSTAINED",
                abstention_reason=AbstentionReason.GUARDRAIL_VIOLATION,
                correlation_id=correlation_id,
            )

        # Dense retrieval + context selection.
        try:
            _retrieval_res, context_res = await self.retrieve_and_select_context(
                query=query,
                tenant_id=tenant_id,
                top_k=top_k,
                candidate_pool=candidate_pool,
                max_context_tokens=max_context_tokens,
            )
        except (VectorStoreUnavailableError, EmbeddingServiceError) as exc:
            logger.warning("RAG retrieval infrastructure failure: %s", exc)
            elapsed = round((time.time() - start_time) * 1000, 2)
            return RAGGenerationResult(
                query=query,
                tenant_id=tenant_id,
                answer=(
                    "I cannot answer this question because the retrieval "
                    "infrastructure is currently unavailable. Please retry "
                    "once the search backend has recovered."
                ),
                citations=[],
                context_selection=_empty_context(),
                latency_ms=elapsed,
                status="ABSTAINED",
                abstention_reason=AbstentionReason.RETRIEVAL_FAILURE,
                correlation_id=correlation_id,
            )

        if not context_res.selected_chunks and (
            _retrieval_res is not None and _retrieval_res.retrieval_mode == "failed"
        ):
            elapsed = round((time.time() - start_time) * 1000, 2)
            return RAGGenerationResult(
                query=query,
                tenant_id=tenant_id,
                answer=(
                    "I cannot answer this question because the retrieval "
                    "infrastructure is currently unavailable. Please retry "
                    "once the search backend has recovered."
                ),
                citations=[],
                context_selection=context_res,
                latency_ms=elapsed,
                status="ABSTAINED",
                abstention_reason=AbstentionReason.RETRIEVAL_FAILURE,
                correlation_id=correlation_id,
            )

        if not context_res.selected_chunks:
            answer = (
                f"I cannot answer this question because no verified documents were found for tenant `{tenant_id}`. "
                "Please ensure relevant documents are indexed in your tenant workspace."
            )
            elapsed = round((time.time() - start_time) * 1000, 2)
            return RAGGenerationResult(
                query=query,
                tenant_id=tenant_id,
                answer=answer,
                citations=[],
                context_selection=context_res,
                latency_ms=elapsed,
                status="ABSTAINED",
                abstention_reason=AbstentionReason.NO_RELEVANT_EVIDENCE,
                correlation_id=correlation_id,
            )

        # Assemble canonical context envelope.
        from app.rag.context_envelope import get_context_envelope_builder

        builder = get_context_envelope_builder()
        sys_prompt = system_instruction or DEFAULT_RAG_SYSTEM_PROMPT
        safe_context = (
            context_res.formatted_context.replace("<|im_start|>", "&lt;|im_start|&gt;")
            .replace("<|im_end|>", "&lt;|im_end|&gt;")
            .replace("[SYSTEM OVERRIDE]", "[DOCUMENT EXCERPT]")
            .replace("[DEVELOPER MODE]", "[DOCUMENT EXCERPT]")
        )

        default_constraints = [
            "Financial Precision: Rely strictly on verified numbers and dates.",
            "Anti-Hallucination: Do not fabricate facts not directly supported by the evidence.",
            "Footnote Attribution: Reference sources using inline citations like [^1], [^2] where applicable.",
        ]
        if task_constraints:
            if isinstance(task_constraints, list):
                constraints_to_use = [
                    *default_constraints,
                    *(str(c) for c in task_constraints),
                ]
            else:
                constraints_to_use = [*default_constraints, str(task_constraints)]
        else:
            constraints_to_use = default_constraints

        envelope = builder.assemble(
            system_instructions=sys_prompt,
            task_constraints=constraints_to_use,
            conversation_history=conversation_history or "",
            verified_memory=verified_memory or "",
            retrieved_evidence=safe_context,
            user_query=query,
            tenant_id=tenant_id,
            max_tokens=max_context_tokens + 1500,
        )
        prompt = envelope.serialized_prompt
        target_model = model or "gemini-1.5-flash"

        # Call upstream LLM (support tests monkeypatching call_upstream_llm directly).
        raw_answer: str | None = None
        usage: dict[str, Any] = {}
        try:
            if call_upstream_llm is not _default_call_upstream_llm:
                raw_answer = await call_upstream_llm(
                    prompt=prompt,
                    tenant_id=tenant_id,
                    model=model or "default",
                    correlation_id=correlation_id,
                )
                if raw_answer:
                    usage = _estimate_usage(prompt, raw_answer, target_model)
            else:
                llm_resp = await call_upstream_llm_detailed(
                    prompt=prompt,
                    tenant_id=tenant_id,
                    model=target_model,
                    correlation_id=correlation_id,
                )
                if llm_resp is not None:
                    raw_answer = llm_resp.text
                    telemetry = llm_resp.telemetry
                    in_tok = int(
                        getattr(telemetry, "uncached_input_tokens", 0)
                        + getattr(telemetry, "cached_tokens", 0)
                    )
                    out_tok = int(getattr(telemetry, "output_tokens", 0))
                    cost_val = Decimal(
                        str(getattr(telemetry, "actual_cost_usd", 0.0) or 0.0)
                    ).quantize(Decimal("0.00000001"))
                    if in_tok == 0 and out_tok == 0 and raw_answer:
                        usage = _estimate_usage(
                            prompt,
                            raw_answer,
                            getattr(llm_resp, "model", target_model) or target_model,
                        )
                        usage["provider"] = (
                            getattr(llm_resp, "provider", usage["provider"])
                            or usage["provider"]
                        )
                    else:
                        usage = {
                            "provider": str(
                                getattr(llm_resp, "provider", "unknown") or "unknown"
                            ),
                            "model": str(
                                getattr(llm_resp, "model", target_model) or target_model
                            ),
                            "input_tokens": in_tok,
                            "output_tokens": out_tok,
                            "cost_usd": cost_val,
                        }
        except Exception as exc:
            logger.warning("Upstream LLM invocation failed: %s", exc)
            elapsed = round((time.time() - start_time) * 1000, 2)
            return RAGGenerationResult(
                query=query,
                tenant_id=tenant_id,
                answer="I am unable to generate an answer at this time due to an upstream model provider failure.",
                citations=[],
                context_selection=context_res,
                latency_ms=elapsed,
                status="ABSTAINED",
                abstention_reason=AbstentionReason.PROVIDER_FAILURE,
                correlation_id=correlation_id,
            )

        if not raw_answer:
            elapsed = round((time.time() - start_time) * 1000, 2)
            return RAGGenerationResult(
                query=query,
                tenant_id=tenant_id,
                answer="I am unable to generate an answer at this time due to an upstream model provider failure.",
                citations=[],
                context_selection=context_res,
                latency_ms=elapsed,
                status="ABSTAINED",
                abstention_reason=AbstentionReason.PROVIDER_FAILURE,
                correlation_id=correlation_id,
            )

        # Grounding and entailment verification.
        verification = self.grounding_verifier.verify(
            text=raw_answer,
            passages=context_res.selected_chunks,
            tenant_id=tenant_id,
        )

        if is_epistemic_abstention(raw_answer) and not any(
            c.entailment == ClaimEntailment.SUPPORTED and c.supporting_chunk_ids
            for c in verification.claims
        ):
            elapsed = round((time.time() - start_time) * 1000, 2)
            return RAGGenerationResult(
                query=query,
                tenant_id=tenant_id,
                answer=raw_answer,
                citations=[],
                context_selection=context_res,
                latency_ms=elapsed,
                status="ABSTAINED",
                abstention_reason=AbstentionReason.NO_RELEVANT_EVIDENCE,
                grounding=verification,
                correlation_id=correlation_id,
                usage=usage,
            )

        if not verification.is_grounded and not verification.verified_answer:
            elapsed = round((time.time() - start_time) * 1000, 2)
            has_contradiction = any(
                c.entailment == ClaimEntailment.CONTRADICTED
                or "contradicts" in c.reasoning.lower()
                for c in verification.claims
            )
            reason = (
                AbstentionReason.CONTRADICTORY_EVIDENCE
                if has_contradiction
                else AbstentionReason.GENERATION_FAILURE
            )
            return RAGGenerationResult(
                query=query,
                tenant_id=tenant_id,
                answer="I cannot verify the generated statements against the retrieved enterprise records. To avoid inaccurate information, generation was halted.",
                citations=[],
                context_selection=context_res,
                latency_ms=elapsed,
                status="ABSTAINED",
                abstention_reason=reason,
                grounding=verification,
                correlation_id=correlation_id,
                usage=usage,
            )

        verified_text = (
            verification.verified_answer if verification.verified_answer else raw_answer
        )

        # Deterministic citations restricted strictly to retrieved tenant chunks.
        annotated_answer, citations = self.citation_generator.generate_citations(
            text=verified_text,
            passages=context_res.selected_chunks,
            tenant_id=tenant_id,
        )
        retrieved_ids = {c.chunk_id for c in context_res.selected_chunks}
        valid_citations: list[Citation] = [
            c
            for c in citations
            if c.tenant_id == tenant_id
            and (c.chunk_id is None or c.chunk_id in retrieved_ids)
        ]

        # Output sanitization guardrail.
        sanitized_answer, leak_detected = GuardrailsEngine.inspect_and_sanitize_output(
            annotated_answer, tenant_id=tenant_id
        )
        if leak_detected:
            from app.telemetry.metrics import metrics

            metrics.record_security_incident("OUTPUT_DATA_LEAKAGE", tenant_id)
            logger.warning(
                "Output data leakage detected and sanitized for tenant '%s'",
                tenant_id,
            )

        elapsed_ms = round((time.time() - start_time) * 1000, 2)
        return RAGGenerationResult(
            query=query,
            tenant_id=tenant_id,
            answer=sanitized_answer,
            citations=valid_citations,
            context_selection=context_res,
            latency_ms=elapsed_ms,
            status="SUCCESS",
            abstention_reason=None,
            grounding=verification,
            correlation_id=correlation_id,
            context_envelope=envelope,
            usage=usage,
        )


default_rag_pipeline = RAGPipeline()


def get_rag_pipeline() -> RAGPipeline:
    """Singleton getter for unified RAGPipeline."""
    global default_rag_pipeline
    return default_rag_pipeline
