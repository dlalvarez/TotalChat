from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    environment: str = "dev"
    service_name: str = "totalchat-api"
    database_url: str | None = None
    admin_cors_origins: str = 'http://127.0.0.1:5173,http://localhost:5173'
    jwt_secret: str | None = None
    llm_provider: str = "openai"
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str | None = None
    llm_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = 30
    llm_capture_reasoning: bool = False
    llm_reasoning_effort: Literal["none", "low", "medium", "high"] | None = None
    llm_max_retries: int = Field(default=0, ge=0)
    llm_max_completion_tokens: int = Field(default=1024, gt=0)
    llm_disable_thinking: bool = False
    embeddings_provider: str | None = None
    embeddings_base_url: str | None = None
    embeddings_api_key: str | None = None
    embeddings_model: str = "text-embedding-3-small"
    embedding_dimensions: int = 1536
    business_timezone: str = "America/Bogota"
    session_idle_hours: float = Field(default=24, gt=0)
    assistant_display_name: str = "Asistente"
    assistant_friendly_name: str | None = None
    organization_display_name: str | None = None
    telegram_bot_token: str | None = None
    telegram_bot_identifier: str | None = None
    telegram_webhook_secret: str | None = None
    telegram_tokens_dir: str | None = None

    @property
    def effective_llm_api_key(self) -> str | None:
        return self.llm_api_key

    @property
    def effective_embeddings_provider(self) -> str:
        return self.embeddings_provider or self.llm_provider

    @property
    def effective_embeddings_base_url(self) -> str:
        return self.embeddings_base_url or self.llm_base_url

    @property
    def effective_embeddings_api_key(self) -> str | None:
        return self.embeddings_api_key or self.llm_api_key

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="TOTALCHAT_",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
