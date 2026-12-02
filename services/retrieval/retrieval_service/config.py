"""Retrieval service settings."""

from functools import lru_cache

from common.settings import VectorSettings


class Settings(VectorSettings):
    """Settings for the retrieval service, read from environment variables."""

    rerank_model: str = "Xenova/ms-marco-MiniLM-L-6-v2"
    retrieval_candidates: int = 40
    semantic_cache_threshold: float = 0.95
    semantic_cache_ttl_hours: int = 24


@lru_cache
def get_settings() -> Settings:
    """Return the cached retrieval settings."""
    return Settings()
