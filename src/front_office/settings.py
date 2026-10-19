from __future__ import annotations

import os
import secrets
import socket
from functools import lru_cache

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def normalize_db_url(url: str) -> str:
    """Render hands out postgres:// URLs; SQLAlchemy wants the psycopg dialect spelled out."""
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="FO_", extra="ignore", populate_by_name=True
    )

    database_url: str = "postgresql+psycopg://localhost/front_office"
    secret_key: str | None = None
    discord_bot_token: str | None = None
    discord_guild_id: int | None = None
    discord_owner_id: int | None = None
    discord_webhook_ops: str | None = None
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    # The key the owner's hub signs its requests with (D56). Named HUB_REQUEST_KEY on Render, with
    # no FO_ prefix, so the FO_ spelling the other variables use is accepted too. Unset: the
    # worker refuses every hub request instead of guessing.
    hub_request_key: str | None = Field(
        default=None, validation_alias=AliasChoices("HUB_REQUEST_KEY", "FO_HUB_REQUEST_KEY")
    )
    timezone: str = "America/Los_Angeles"
    season: int = 2026
    espn_reads_base: str = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl"
    teams_config: str = "config/teams.yaml"
    # host-pid.boot: a container restarted in place can reuse its pid, and a dead process's
    # claims must not read as this one's (D61).
    worker_id: str = f"{socket.gethostname()}-{os.getpid()}.{secrets.token_hex(3)}"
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
        "hub_request_key",
        mode="before",
    )
    @classmethod
    def _empty_is_none(cls, v):
        return None if isinstance(v, str) and v.strip() == "" else v


@lru_cache
def get_settings() -> Settings:
    return Settings()
