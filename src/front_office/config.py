"""Teams and accounts as configured in config/teams.yaml. Nothing secret lives here."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, field_validator, model_validator


class AccountConfig(BaseModel):
    name: str


class TeamConfig(BaseModel):
    slug: str
    league_id: int
    team_name: str
    account: str
    playbook: str | None = None

    @field_validator("slug")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not v or any(c for c in v if not (c.isalnum() or c in "-_")):
            raise ValueError("slug must be letters, digits, '-' or '_'")
        return v

    @property
    def is_placeholder(self) -> bool:
        return self.league_id <= 0


class TeamsConfig(BaseModel):
    accounts: list[AccountConfig]
    teams: list[TeamConfig]

    @model_validator(mode="after")
    def _accounts_exist(self) -> TeamsConfig:
        names = {a.name for a in self.accounts}
        for t in self.teams:
            if t.account not in names:
                raise ValueError(f"team {t.slug!r} references unknown account {t.account!r}")
        slugs = [t.slug for t in self.teams]
        if len(slugs) != len(set(slugs)):
            raise ValueError("team slugs must be unique")
        return self

    def team(self, slug: str) -> TeamConfig:
        for t in self.teams:
            if t.slug == slug:
                return t
        raise KeyError(slug)


def load_teams_config(path: str | Path) -> TeamsConfig:
    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    return TeamsConfig.model_validate(raw)
