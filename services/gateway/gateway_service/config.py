"""Gateway settings."""

from functools import lru_cache

from common.settings import BaseServiceSettings


class Settings(BaseServiceSettings):
    """Settings for the gateway, read from environment variables."""

    redis_url: str = "redis://redis:6379/0"
    auth_url: str = "http://auth:8003"
    ingestion_url: str = "http://ingestion:8001"
    retrieval_url: str = "http://retrieval:8002"

    llm_provider: str = "anthropic"
    llm_model: str = "claude-sonnet-5-5"
    planner_model: str = "claude-haiku-5-5"
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    llm_base_url: str | None = None

    query_planner: bool = True
    max_answer_tokens: int = 1500
    history_max_messages: int = 12
    semantic_cache_enabled: bool = True
    rate_limit_per_minute: int = 30
    login_rate_limit_per_minute: int = 10
    cookie_secure: bool = False
    refresh_token_ttl_days: int = 7
    max_upload_mb: int = 25
    static_dir: str = "static"


@lru_cache
def get_settings() -> Settings:
    """Return the cached gateway settings."""
    return Settings()
