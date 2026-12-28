"""Deterministic post-execution verification for the Canonical AI Orchestrator."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.guardrails import GuardrailsEngine, check_input_guardrail
from app.orchestrator.models import CitationRecord


class VerificationOutcome(BaseModel):
    """Result of verifying citations, tenant isolation, and output safety."""

    sanitized_answer: str
    citations: list[CitationRecord] = Field(default_factory=list)
    leak_detected: bool = False
    tenant_violation_detected: bool = False
    tool_output_injection_detected: bool = False
    issues: list[str] = Field(default_factory=list)


class OrchestratorVerifier:
    """Validates citations, tenant isolation, tool outputs, and response safety."""

    @staticmethod
    def verify(
        *,
        final_answer: str,
        tenant_id: str,
        retrieved_chunks: list[dict[str, Any]],
        tool_outputs: list[str] | None = None,
        bearer_token: str | None = None,
    ) -> VerificationOutcome:
        """Verify tenant isolation, ground citations in real chunks, and scrub leaks."""
        issues: list[str] = []
        tenant_violation = False
        tool_injection = False

        # 1. Verify every retrieved chunk strictly belongs to caller tenant.
        verified_chunks: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for chunk in retrieved_chunks:
            chunk_tenant = str(chunk.get("tenant_id") or "")
            if chunk_tenant != tenant_id:
                tenant_violation = True
                issues.append(
                    f"Dropped foreign-tenant chunk belonging to '{chunk_tenant}'."
                )
                continue
            dedup_key = str(chunk.get("chunk_id") or chunk.get("document_id") or "")
            if dedup_key and dedup_key in seen_ids:
                continue
            if dedup_key:
                seen_ids.add(dedup_key)
            verified_chunks.append(chunk)

        # 2. Build deterministic citations strictly from verified chunks.
        citations: list[CitationRecord] = []
        for idx, chunk in enumerate(verified_chunks, start=1):
            citations.append(
                CitationRecord(
                    index=idx,
                    document_id=str(
                        chunk.get("document_id")
                        or chunk.get("chunk_id")
                        or f"doc-{idx}"
                    ),
                    source=str(chunk.get("source") or "unknown"),
                    snippet=str(chunk.get("snippet") or chunk.get("content") or "")[
                        :300
                    ],
                    score=round(float(chunk.get("score") or 0.0), 4),
                    chunk_id=(
                        str(chunk["chunk_id"]) if chunk.get("chunk_id") else None
                    ),
                    tenant_id=tenant_id,
                )
            )

        # 3. Scan tool outputs for prompt-injection markers.
        for output_text in tool_outputs or []:
            if not output_text:
                continue
            decision = check_input_guardrail(output_text[:4000])
            if not decision.allowed:
                tool_injection = True
                issues.append(
                    f"Potential prompt injection detected in tool output ({decision.violation_type})."
                )
                break

        # 4. Run output guardrail scrubbing.
        sanitized, leak_detected = GuardrailsEngine.inspect_and_sanitize_output(
            final_answer,
            tenant_id=tenant_id,
        )

        # 5. Explicitly ensure the transient user Bearer JWT can never exit.
        if bearer_token and bearer_token in sanitized:
            sanitized = sanitized.replace(bearer_token, "[REDACTED_JWT_TOKEN_LEAK]")
            leak_detected = True
            issues.append("User Bearer JWT detected and redacted from output.")

        return VerificationOutcome(
            sanitized_answer=sanitized,
            citations=citations,
            leak_detected=leak_detected,
            tenant_violation_detected=tenant_violation,
            tool_output_injection_detected=tool_injection,
            issues=issues,
        )
