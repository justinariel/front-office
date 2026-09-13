"""Discord gateway client. M0: channel setup, webhooks, hello. Buttons arrive in M1."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import discord
from sqlalchemy import select

from front_office.chat.personas import STANDARD_CHANNELS, team_channel
from front_office.db.models import Team
from front_office.db.session import session_scope, set_setting
from front_office.secrets_store import Vault, put_secret
from front_office.settings import Settings

log = logging.getLogger(__name__)

WEBHOOK_NAME = "Front Office"


def bot_permissions() -> discord.Permissions:
    return discord.Permissions(
        view_channel=True,
        send_messages=True,
        send_messages_in_threads=True,
        create_public_threads=True,
        manage_threads=True,
        embed_links=True,
        attach_files=True,
        read_message_history=True,
        add_reactions=True,
        manage_channels=True,
        manage_webhooks=True,
    )


def client_id_from_token(token: str) -> int:
    """A bot token's first segment is the base64 application id."""
    import base64

    first = token.split(".")[0]
    padded = first + "=" * (-len(first) % 4)
    return int(base64.b64decode(padded).decode())


def invite_url(client_id: int) -> str:
    return discord.utils.oauth_url(client_id, permissions=bot_permissions(), scopes=("bot",))


class FrontOfficeBot(discord.Client):
    def __init__(self, settings: Settings):
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.settings = settings

    async def on_ready(self) -> None:
        log.info("discord connected as %s", self.user)


async def setup_guild(bot: FrontOfficeBot, vault: Vault) -> dict[str, int]:
    """Create standard and per-team channels if missing, one webhook each, and record ids."""
    guild = bot.get_guild(bot.settings.discord_guild_id) or await bot.fetch_guild(
        bot.settings.discord_guild_id
    )
    with session_scope() as session:
        slugs = [t.slug for t in session.execute(select(Team)).scalars()]
    wanted = STANDARD_CHANNELS + [team_channel(s) for s in slugs]
    existing = {
        c.name: c for c in await guild.fetch_channels() if isinstance(c, discord.TextChannel)
    }
    ids: dict[str, int] = {}
    for name in wanted:
        ch = existing.get(name) or await guild.create_text_channel(name)
        hooks = await ch.webhooks()
        hook = next((h for h in hooks if h.name == WEBHOOK_NAME), None) or await ch.create_webhook(
            name=WEBHOOK_NAME
        )
        with session_scope() as session:
            set_setting(session, f"discord:channel:{name}", ch.id)
            put_secret(session, vault, f"discord:webhook:{name}", hook.url)
            if name.startswith("team-"):
                team = session.execute(
                    select(Team).where(Team.slug == name[5:])
                ).scalar_one_or_none()
                if team:
                    team.discord_channel_id = ch.id
        ids[name] = ch.id
        log.info("channel #%s ready (%s)", name, ch.id)
    return ids


async def one_shot(settings: Settings, action: Callable[[FrontOfficeBot], Awaitable[None]]) -> None:
    """Connect, run one action once ready, disconnect."""
    bot = FrontOfficeBot(settings)
    done = asyncio.Event()
    error: list[BaseException] = []

    async def runner() -> None:
        await bot.wait_until_ready()
        try:
            await action(bot)
        except BaseException as e:  # noqa: BLE001
            error.append(e)
        finally:
            done.set()
            await bot.close()

    async with bot:
        asyncio.create_task(runner())
        await bot.start(settings.discord_bot_token)
    await done.wait()
    if error:
        raise error[0]


async def run_bot(settings: Settings) -> None:
    bot = FrontOfficeBot(settings)
    async with bot:
        await bot.start(settings.discord_bot_token)


async def create_thread_on(bot: FrontOfficeBot, channel_id: int, message_id: int, name: str) -> int:
    channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    msg = channel.get_partial_message(message_id)
    thread = await msg.create_thread(name=name[:100], auto_archive_duration=1440)
    return thread.id


async def webhook_message_ids(
    bot: FrontOfficeBot, channel_id: int, hook_id: int, limit: int = 50
) -> list[int]:
    channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    ids = []
    async for m in channel.history(limit=limit):
        if m.webhook_id == hook_id:
            ids.append(m.id)
    return ids


async def rotate_webhook(bot: FrontOfficeBot, channel_id: int, vault: Vault, name: str) -> str:
    """Delete every webhook we own in a channel and create a fresh one. Invalidates leaked URLs."""
    channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    for hook in await channel.webhooks():
        if hook.name == WEBHOOK_NAME:
            await hook.delete(reason="rotated")
    hook = await channel.create_webhook(name=WEBHOOK_NAME)
    with session_scope() as session:
        put_secret(session, vault, f"discord:webhook:{name}", hook.url)
    return hook.url
