from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://conduit:conduit@localhost:5432/conduit"
    redis_url: str = "redis://localhost:6379/0"

    mock_latency_ms: int = 0
    mock_failure_rate: float = 0.0

    idempotency_lock_ttl: int = 30
    idempotency_wait_seconds: float = 10.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
