from __future__ import annotations

import os
import socket
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def normalize_db_url(url: str) -> str:
    """Render hands out postgres:// URLs; SQLAlchemy wants the psycopg dialect spelled out."""
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="FO_", extra="ignore")

    database_url: str = "postgresql+psycopg://localhost/front_office"
    secret_key: str | None = None
    discord_bot_token: str | None = None
    discord_guild_id: int | None = None
    discord_owner_id: int | None = None
    discord_webhook_ops: str | None = None
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    # Per-role model overrides, e.g. FO_ROLE_MODELS='{"head_coach":"anthropic:claude-fable-5-1"}'
    role_models: dict[str, str] = {}
    timezone: str = "America/Los_Angeles"
    season: int = 2026
    espn_reads_base: str = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl"
    teams_config: str = "config/teams.yaml"
    worker_id: str = f"{socket.gethostname()}-{os.getpid()}"
    job_lease_seconds: int = 120
    heartbeat_seconds: int = 30

    @field_validator("database_url")
    @classmethod
    def _normalize(cls, v: str) -> str:
        return normalize_db_url(v)

    @field_validator(
        "secret_key",
        "discord_bot_token",
        "discord_guild_id",
        "discord_owner_id",
        "discord_webhook_ops",
        "anthropic_api_key",
        "openai_api_key",
        mode="before",
    )
    @classmethod
    def _empty_is_none(cls, v):
        return None if isinstance(v, str) and v.strip() == "" else v


@lru_cache
def get_settings() -> Settings:
    return Settings()
