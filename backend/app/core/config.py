"""Application configuration settings using Pydantic Settings."""

import hashlib
import json
from functools import lru_cache
from typing import Any

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application runtime settings and environment variables."""

    # Project Information
    PROJECT_NAME: str = "JakeAI Platform"
    VERSION: str = "0.1.0"
    DESCRIPTION: str = (
        "Enterprise-grade embedded AI platform integrating with FinnApiGo "
        "as upstream Identity and Access Management (IAM) service."
    )
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = "development"
    DEBUG: bool = True

    # Security & CORS
    CORS_ORIGINS: list[str] = [
        "http://localhost:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ]

    # FinnApiGo JWT & Identity Provider Integration
    FINNAPIGO_BASE_URL: str = ""
    JWT_ALGORITHM: str = "HS256"
    JWT_SECRET_KEY: str = Field(default="", repr=False, exclude=True)
    JWT_SECRET_PREVIOUS: str | None = Field(default=None, repr=False, exclude=True)
    JWT_AUDIENCE: str = "jakeai-service"
    JWT_ISSUER: str = "finnapigo"
    JWT_KEY_ID: str = ""
    JWT_PREVIOUS_KEY_ID: str = ""
    JWT_PREVIOUS_LAST_ISSUED_AT: str | None = None
    IDENTITY_STATE_URL: str = ""
    IDENTITY_STATE_KEY_ID: str = ""
    IDENTITY_STATE_SECRET: str = Field(default="", repr=False, exclude=True)
    IDENTITY_STATE_CA_FILE: str = ""
    IDENTITY_STATE_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0, le=30.0)
    IDENTITY_STATE_CONCURRENCY: int = Field(default=16, ge=1, le=64)
    OPERATOR_METRICS_SECRET: str = Field(default="", repr=False, exclude=True)

    # State, Caching & Vector Database
    DATABASE_URL: str = Field(
        default="sqlite+aiosqlite:///:memory:", repr=False, exclude=True
    )
    REDIS_URL: str = "redis://localhost:6379/0"
    QDRANT_URL: str = "http://localhost:6333"
    QDRANT_API_KEY: str | None = None
    EXACT_CACHE_ENABLED: bool = False
    EXACT_CACHE_TTL_SECONDS: int = 300

    # Context & Data Management (RAG) Settings (API-First Embeddings)
    EMBEDDING_PROVIDER: str = "gemini"
    EMBEDDING_MODEL: str = "text-embedding-004"
    EMBEDDING_DIMENSION: int = 768
    EMBEDDING_VERSION: str = "v1.0"
    EMBEDDING_TIMEOUT_SECONDS: float = Field(default=15.0, gt=0, le=60.0)

    # Model Provider API Keys
    GEMINI_API_KEY: str | None = Field(default=None, repr=False, exclude=True)
    OPENAI_API_KEY: str | None = Field(default=None, repr=False, exclude=True)
    ANTHROPIC_API_KEY: str | None = Field(default=None, repr=False, exclude=True)
    GROQ_API_KEY: str | None = Field(default=None, repr=False, exclude=True)
    DEEPSEEK_API_KEY: str | None = Field(default=None, repr=False, exclude=True)
    OPENROUTER_API_KEY: str | None = Field(default=None, repr=False, exclude=True)

    # Tier 5: Provider Prompt Caching Feature Flag
    PROVIDER_PROMPT_CACHE_ENABLED: bool = True

    # COST-12: Local Model Provider & Cost Routing Settings
    LOCAL_MODEL_ENDPOINT: str = "http://localhost:11434/v1"
    LOCAL_MODEL_NAME: str = "local-model"
    LOCAL_MODEL_CONTEXT_LIMIT: int = 32_768
    LOCAL_MODEL_TIMEOUT_SECONDS: float = 30.0
    LOCAL_MODEL_CONCURRENCY_LIMIT: int = 4
    LOCAL_MODEL_INPUT_PRICING: float = 0.10
    LOCAL_MODEL_OUTPUT_PRICING: float = 0.20
    LOCAL_MODEL_ENABLED: bool = True
    COST_AWARE_ROUTING_ENABLED: bool = True

    # Commercial SaaS & Security Settings
    BYOK_MASTER_KEY: str = Field(default="", repr=False, exclude=True)
    BYOK_MASTER_KEY_ID: str = ""
    BYOK_PREVIOUS_KEYS: dict[str, str] = Field(
        default_factory=dict, repr=False, exclude=True
    )
    BYOK_RETIRED_KEY_IDS: list[str] = []
    BYOK_RETIRED_KEY_HASHES: list[str] = []
    BYOK_STORAGE_BACKEND: str = "sql"
    FINNAPIGO_SERVICE_SECRET: str = Field(default="", repr=False, exclude=True)
    AUDIT_HMAC_KEY: str = Field(default="", repr=False, exclude=True)
    INTERNAL_GATEWAY_SECRET: str = Field(default="", repr=False, exclude=True)

    # Phase 07: Production Hardening, Timeouts & Safety Limits
    STREAM_TIMEOUT_SECONDS: float = 120.0
    PROVIDER_TIMEOUT_SECONDS: float = 30.0
    HTTP_CLIENT_TIMEOUT_SECONDS: float = 15.0
    MAX_REQUEST_BODY_BYTES: int = 10_485_760  # 10 MB payload ceiling
    REDIS_CONNECT_TIMEOUT_SECONDS: float = 0.5
    REDIS_COOLDOWN_SECONDS: float = 5.0

    # Canonical AI Orchestrator Bounds
    ORCHESTRATOR_DEFAULT_MAX_STEPS: int = Field(default=6, ge=1, le=10)
    ORCHESTRATOR_HARD_MAX_STEPS: int = Field(default=10, ge=1, le=20)
    ORCHESTRATOR_RUN_TIMEOUT_SECONDS: float = Field(default=120.0, gt=0, le=600.0)
    ORCHESTRATOR_TOOL_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0, le=60.0)
    IAM_TOOL_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0, le=30.0)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    @field_validator("JWT_PREVIOUS_LAST_ISSUED_AT", mode="before")
    @classmethod
    def empty_rotation_timestamp(cls, value: Any) -> Any:
        return None if value == "" else value

    @model_validator(mode="after")
    def validate_production_secrets(self) -> "Settings":
        from app.core.secret_material import (
            decode_secret,
            signing_key_is_retired,
            validate_key_id,
        )

        for key in (self.JWT_SECRET_KEY, self.JWT_SECRET_PREVIOUS):
            if key and signing_key_is_retired(key):
                raise ValueError(
                    "Published signing key is retired in every environment"
                )
        if self.BYOK_STORAGE_BACKEND not in {"sql", "memory"}:
            raise ValueError("Unsupported BYOK storage backend")
        if self.ENVIRONMENT.lower() != "production":
            return self
        try:
            from urllib.parse import urlsplit

            from app.core.identity import configured_keys, decode_signing_key

            signing = list(configured_keys(self).values())
            # Include retired-but-still-configured bytes in purpose separation.
            if self.JWT_SECRET_PREVIOUS:
                signing.append(decode_signing_key(self.JWT_SECRET_PREVIOUS))
            service = decode_signing_key(self.IDENTITY_STATE_SECRET)
            validate_key_id(self.IDENTITY_STATE_KEY_ID)
            target = urlsplit(self.IDENTITY_STATE_URL)
            if (
                target.scheme != "https"
                or not target.hostname
                or target.username
                or target.password
                or target.query
                or target.fragment
                or target.path != "/api/v1/identity/introspect"
            ):
                raise ValueError
            material = [
                decode_secret(value, encoding="hex")
                for value in (
                    self.INTERNAL_GATEWAY_SECRET,
                    self.FINNAPIGO_SERVICE_SECRET,
                    self.AUDIT_HMAC_KEY,
                )
            ]
            material.extend(dict.fromkeys(signing))
            material.append(service)
            if self.OPERATOR_METRICS_SECRET:
                material.append(
                    decode_secret(self.OPERATOR_METRICS_SECRET, encoding="hex")
                )
            material.append(decode_secret(self.BYOK_MASTER_KEY, encoding="base64"))
            validate_key_id(self.BYOK_MASTER_KEY_ID)
            if self.BYOK_MASTER_KEY_ID in self.BYOK_RETIRED_KEY_IDS:
                raise ValueError
            for kid, key in self.BYOK_PREVIOUS_KEYS.items():
                validate_key_id(kid)
                if kid == self.BYOK_MASTER_KEY_ID or kid in self.BYOK_RETIRED_KEY_IDS:
                    raise ValueError
                material.append(decode_secret(key, encoding="base64"))
            if any(
                hashlib.sha256(key).hexdigest() in self.BYOK_RETIRED_KEY_HASHES
                for key in material
            ):
                raise ValueError
            if len(set(material)) != len(material):
                raise ValueError
            db_target = urlsplit(self.DATABASE_URL.strip())
            if (
                db_target.scheme not in {"postgresql+asyncpg", "postgresql", "postgres"}
                or not db_target.hostname
            ):
                raise ValueError
            if self.BYOK_STORAGE_BACKEND != "sql":
                raise ValueError
            if self.EMBEDDING_PROVIDER.lower() not in {"gemini", "openai"}:
                raise ValueError(
                    "Production EMBEDDING_PROVIDER must be 'gemini' or 'openai'"
                )
        except ValueError:
            raise ValueError(
                "Production secrets require distinct provisioned signing/internal/service/audit/encryption material, key IDs, and PostgreSQL DATABASE_URL"
            ) from None
        return self

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Any) -> list[str]:
        """Validate and parse CORS origins from string, JSON array, or list."""
        if isinstance(v, str):
            if v.startswith("[") and v.endswith("]"):
                try:
                    parsed = json.loads(v)
                    if isinstance(parsed, list):
                        return [str(item) for item in parsed]
                except json.JSONDecodeError:
                    pass
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        if isinstance(v, list):
            return [str(item) for item in v]
        return []


@lru_cache
def get_settings() -> Settings:
    """Retrieve cached application settings instance."""
    return Settings()


def resolve_finnapigo_base_url(settings: Settings | None = None) -> str:
    """Resolve the FinnApiGo IAM base URL from explicit config or IDENTITY_STATE_URL."""
    from urllib.parse import urlsplit

    cfg = settings or get_settings()
    explicit = cfg.FINNAPIGO_BASE_URL.strip().rstrip("/")
    if explicit:
        return explicit
    state_url = cfg.IDENTITY_STATE_URL.strip()
    if state_url:
        parsed = urlsplit(state_url)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    return ""
