"""
Application configuration.

All settings are read from environment variables or a .env file.
Import the `get_settings` function and call it to access settings anywhere
in the application. The result is cached — settings are parsed once.

Usage:
    from app.core.config import get_settings

    settings = get_settings()
    print(settings.llm_model)
"""

from functools import lru_cache

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Central configuration for the Industrial RAG Platform.

    Every field maps directly to an environment variable of the same name
    (case-insensitive). See .env.example for documentation on each variable.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        # Extra env vars are silently ignored (don't raise errors for
        # variables set by Docker or CI that we don't care about).
        extra="ignore",
    )

    # ── Application ──────────────────────────────────────────────────────────
    app_env: str = "development"
    log_level: str = "INFO"
    log_format: str = "text"  # "json" in production

    # ── Security ─────────────────────────────────────────────────────────────
    # Empty disables authentication (local use only; rejected in production).
    # repr=False keeps the key out of logs and tracebacks that print Settings.
    api_key: str = Field(default="", repr=False)
    # Comma-separated browser origins allowed to call the API directly. The
    # bundled web UI goes through nginx on the same origin and needs none.
    cors_allow_origins: str = "http://localhost:3000,http://localhost:5173"

    # ── Ollama ────────────────────────────────────────────────────────────────
    ollama_base_url: str = "http://localhost:11434"
    llm_model: str = "llama3.2:3b"
    embedding_model: str = "nomic-embed-text"
    embedding_dimensions: int = 768
    sparse_embedding_model: str = "Qdrant/bm25"  # BM25 via fastembed for hybrid search
    # 0 makes answers repeatable, which suits factual lookup and evaluation.
    llm_temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    # Ollama silently drops the start of prompts that exceed its context window,
    # and its default can be smaller than context + history. Set it explicitly.
    llm_num_ctx: int = Field(default=8192, ge=2048)
    ollama_timeout_seconds: float = Field(default=120.0, gt=0)
    # Most recent conversation messages passed to the LLM; older ones are dropped.
    max_history_messages: int = Field(default=6, ge=0)

    # ── Qdrant ────────────────────────────────────────────────────────────────
    qdrant_host: str = "localhost"
    qdrant_port: int = 6333
    qdrant_grpc_port: int = 6334
    qdrant_collection_name: str = "documents"

    # ── Chunking ──────────────────────────────────────────────────────────────
    # IMPORTANT: these are CHARACTER counts, not token counts.
    # RecursiveCharacterTextSplitter uses character-based splitting.
    # 1024 chars ≈ 256 tokens at ~4 chars/token.
    chunk_size_chars: int = 1024
    chunk_overlap_chars: int = 128

    # ── Retrieval ─────────────────────────────────────────────────────────────
    # Used when a request does not specify its own values.
    default_top_k: int = Field(default=5, ge=1, le=20)
    # Measured on the retrieval benchmark with nomic-embed-text: unrelated
    # questions score up to 0.43 and correct pages at least 0.52. Measure again
    # when changing the embedding model.
    relevance_score_threshold: float = 0.5
    max_context_chars: int = 8192  # ≈ 2048 tokens

    # ── Embedding ─────────────────────────────────────────────────────────────
    embedding_batch_size: int = 32

    # ── Ingestion ─────────────────────────────────────────────────────────────
    max_upload_size_mb: int = 50
    upload_dir: str = "./uploads"
    ingestion_concurrency: int = Field(default=2, ge=1)

    # ── Derived properties ────────────────────────────────────────────────────

    @property
    def max_upload_size_bytes(self) -> int:
        """Upload size limit in bytes, derived from max_upload_size_mb."""
        return self.max_upload_size_mb * 1024 * 1024

    @property
    def is_production(self) -> bool:
        """True when running in production environment."""
        return self.app_env == "production"

    @property
    def llm_options(self) -> dict[str, float | int]:
        """Generation options passed to Ollama with every request."""
        return {"temperature": self.llm_temperature, "num_ctx": self.llm_num_ctx}

    @property
    def cors_origins(self) -> list[str]:
        """Allowed browser origins as a list."""
        return [o.strip() for o in self.cors_allow_origins.split(",") if o.strip()]

    @property
    def qdrant_url(self) -> str:
        """Full Qdrant REST URL."""
        return f"http://{self.qdrant_host}:{self.qdrant_port}"

    # ── Validators ────────────────────────────────────────────────────────────

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        valid = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper = v.upper()
        if upper not in valid:
            raise ValueError(f"log_level must be one of {valid}, got '{v}'")
        return upper

    @field_validator("log_format")
    @classmethod
    def validate_log_format(cls, v: str) -> str:
        valid = {"json", "text"}
        lower = v.lower()
        if lower not in valid:
            raise ValueError(f"log_format must be one of {valid}, got '{v}'")
        return lower

    @field_validator("relevance_score_threshold")
    @classmethod
    def validate_score_threshold(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            raise ValueError(f"relevance_score_threshold must be between 0.0 and 1.0, got {v}")
        return v

    @model_validator(mode="after")
    def require_api_key_in_production(self) -> "Settings":
        """Fail at startup instead of serving an open API in production."""
        if self.is_production and len(self.api_key) < 16:
            raise ValueError("API_KEY must be set to at least 16 characters in production")
        return self


@lru_cache
def get_settings() -> Settings:
    """
    Return the cached application settings instance.

    The settings are parsed once on first call and cached for the lifetime
    of the process. In tests, override with:

        app.dependency_overrides[get_settings] = lambda: test_settings
    """
    return Settings()
