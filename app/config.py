"""Application configuration via pydantic-settings."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and optional .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_path: str = "data/leads.db"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    api_key: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    crm_webhook_url: str = ""
    scheduler_enabled: bool = True
    schedule_interval_hours: int = 6
    default_min_score: int = 75
    default_max_candidates: int = 12
    http_timeout_s: float = 15.0


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()
