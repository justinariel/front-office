"""Display names for the roles. Avatars can be added later; names are what the reader sees."""

PERSONAS: dict[str, str] = {
    "gm": "General Manager",
    "scout": "Scout",
    "head_coach": "Head Coach",
    "personnel": "Personnel Director",
    "reviewer": "Reviewer",
    "ops": "Front Office Ops",
    "_": "",
}

STANDARD_CHANNELS = ["front-office", "alerts", "briefings", "ops"]


def team_channel(slug: str) -> str:
    return f"team-{slug}"
