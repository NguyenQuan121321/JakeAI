"""RAG (Retrieval-Augmented Generation) package initialization."""

from app.rag.citations import CitationGenerator
from app.rag.context_envelope import (
    ContextEnvelope,
    ContextEnvelopeBuilder,
    get_context_envelope_builder,
)
from app.rag.context_selector import ContextSelector, get_context_selector
from app.rag.embedding import (
    DimensionMismatchError,
    EmbeddingProvider,
    EmbeddingServiceError,
    GeminiEmbeddingProvider,
    OpenAIEmbeddingProvider,
    TestOnlyFakeEmbeddingProvider,
    get_embedding_provider,
    set_embedding_provider,
)
from app.rag.grounding import (
    GroundingVerificationResult,
    GroundingVerifier,
    get_grounding_verifier,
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
    DocumentChunk,
    GroundingClaim,
    RAGGenerationResult,
    RetrievalCompressionResult,
    RetrievalResult,
)
from app.rag.normalizer import normalize_text
from app.rag.parsers import (
    ALLOWED_UPLOAD_EXTENSIONS,
    MAX_UPLOAD_BYTES,
    BaseDocumentParser,
    MarkdownParser,
    ParsedDocument,
    PDFParser,
    PlainTextParser,
    UnsupportedDocumentTypeError,
    get_parser,
    sanitize_filename,
)
from app.rag.pipeline import (
    RAGPipeline,
    default_rag_pipeline,
    get_rag_pipeline,
)
from app.rag.retriever import (
    DenseRetriever,
    default_dense_retriever,
    get_dense_retriever,
)
from app.rag.vector_store import (
    QdrantVectorStore,
    VectorStoreUnavailableError,
    build_collection_name,
    derive_point_id,
)

__all__ = [
    "ALLOWED_UPLOAD_EXTENSIONS",
    "MAX_UPLOAD_BYTES",
    "AbstentionReason",
    "BaseDocumentParser",
    "Citation",
    "CitationGenerator",
    "ClaimEntailment",
    "ContextEnvelope",
    "ContextEnvelopeBuilder",
    "ContextSelectionResult",
    "ContextSelector",
    "DenseRetriever",
    "DimensionMismatchError",
    "DocumentChunk",
    "DocumentIngestRequest",
    "DocumentIngestResponse",
    "DocumentIngestionPipeline",
    "EmbeddingProvider",
    "EmbeddingServiceError",
    "GeminiEmbeddingProvider",
    "GroundingClaim",
    "GroundingVerificationResult",
    "GroundingVerifier",
    "MarkdownParser",
    "OpenAIEmbeddingProvider",
    "PDFParser",
    "ParsedDocument",
    "PlainTextParser",
    "QdrantVectorStore",
    "RAGGenerationResult",
    "RAGPipeline",
    "RetrievalCompressionResult",
    "RetrievalResult",
    "TestOnlyFakeEmbeddingProvider",
    "UnsupportedDocumentTypeError",
    "VectorStoreUnavailableError",
    "build_collection_name",
    "default_dense_retriever",
    "default_ingestion_pipeline",
    "default_rag_pipeline",
    "derive_point_id",
    "get_context_envelope_builder",
    "get_context_selector",
    "get_dense_retriever",
    "get_embedding_provider",
    "get_grounding_verifier",
    "get_parser",
    "get_rag_pipeline",
    "normalize_text",
    "sanitize_filename",
    "set_embedding_provider",
]
