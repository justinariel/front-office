import pytest

from front_office.config import TeamsConfig


def test_unknown_account_rejected():
    with pytest.raises(ValueError):
        TeamsConfig.model_validate(
            {
                "accounts": [{"name": "a"}],
                "teams": [{"slug": "t", "league_id": 1, "team_name": "T", "account": "b"}],
            }
        )


def test_duplicate_slugs_rejected():
    with pytest.raises(ValueError):
        TeamsConfig.model_validate(
            {
                "accounts": [{"name": "a"}],
                "teams": [
                    {"slug": "t", "league_id": 1, "team_name": "T", "account": "a"},
                    {"slug": "t", "league_id": 2, "team_name": "U", "account": "a"},
                ],
            }
        )


def test_placeholder_detection():
    cfg = TeamsConfig.model_validate(
        {
            "accounts": [{"name": "a"}],
            "teams": [{"slug": "t", "league_id": 0, "team_name": "T", "account": "a"}],
        }
    )
    assert cfg.teams[0].is_placeholder


def test_settings_treats_empty_env_as_unset(monkeypatch):
    from front_office.settings import Settings

    monkeypatch.setenv("FO_DISCORD_GUILD_ID", "")
    monkeypatch.setenv("FO_SECRET_KEY", "")
    s = Settings(_env_file=None)
    assert s.discord_guild_id is None and s.secret_key is None
