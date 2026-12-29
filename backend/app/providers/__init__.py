"""JakeAI Provider Subsystem.

Clean provider abstraction layer providing unified inference contracts,
explicit model capabilities, normalized errors, and consolidated adapters:
- OpenAICompatibleAdapter (presets: OpenAI, OpenRouter, Groq, DeepSeek, Local)
- GeminiAdapter (native tools, response_format, and usage telemetry)
- AnthropicAdapter (prompt caching breakpoints and stream usage telemetry)
"""

from app.providers.anthropic import AnthropicAdapter
from app.providers.base import (
    CacheMissReason,
    ChatMessage,
    LLMProvider,
    ModelCapabilities,
    ModelCapabilityCatalog,
    ProviderRequest,
    ProviderResponse,
    StreamChunk,
    format_anthropic_chat_messages,
    format_gemini_chat_contents,
    format_openai_chat_messages,
    get_model_capabilities,
)
from app.providers.errors import (
    ErrorCategory,
    ProviderAuthenticationError,
    ProviderContextLimitError,
    ProviderError,
    ProviderInvalidRequestError,
    ProviderPolicyError,
    ProviderQuotaError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    normalize_provider_error,
    sanitize_error_message,
)
from app.providers.gemini import GeminiAdapter
from app.providers.openai_compatible import (
    DeepSeekAdapter,
    GroqAdapter,
    LocalModelAdapter,
    OpenAIAdapter,
    OpenAICompatibleAdapter,
    OpenRouterAdapter,
)
from app.providers.registry import ProviderRegistry, get_provider_registry

__all__ = [
    "AnthropicAdapter",
    "CacheMissReason",
    "ChatMessage",
    "DeepSeekAdapter",
    "ErrorCategory",
    "GeminiAdapter",
    "GroqAdapter",
    "LLMProvider",
    "LocalModelAdapter",
    "ModelCapabilities",
    "ModelCapabilityCatalog",
    "OpenAIAdapter",
    "OpenAICompatibleAdapter",
    "OpenRouterAdapter",
    "ProviderAuthenticationError",
    "ProviderContextLimitError",
    "ProviderError",
    "ProviderInvalidRequestError",
    "ProviderPolicyError",
    "ProviderQuotaError",
    "ProviderRateLimitError",
    "ProviderRegistry",
    "ProviderRequest",
    "ProviderResponse",
    "ProviderTimeoutError",
    "ProviderUnavailableError",
    "StreamChunk",
    "format_anthropic_chat_messages",
    "format_gemini_chat_contents",
    "format_openai_chat_messages",
    "get_model_capabilities",
    "get_provider_registry",
    "normalize_provider_error",
    "sanitize_error_message",
]
