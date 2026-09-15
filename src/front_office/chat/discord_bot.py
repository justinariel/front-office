"""Discord gateway client. M0: channel setup, webhooks, hello. Buttons arrive in M1."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import discord
from sqlalchemy import select

from front_office.chat.engage import Incoming, should_engage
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


class DecisionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"(?P<action>approve|reject):(?P<pid>[0-9]+):(?P<ver>[0-9]+)",
):
    """Approve or Reject button on a proposal card. Survives restarts: matched by custom_id."""

    def __init__(self, action: str, pid: int, ver: int):
        style = discord.ButtonStyle.success if action == "approve" else discord.ButtonStyle.danger
        label = "Approve & Execute" if action == "approve" else "Reject"
        super().__init__(
            discord.ui.Button(label=label, style=style, custom_id=f"{action}:{pid}:{ver}")
        )
        self.action, self.pid, self.ver = action, pid, ver

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match, /
    ):
        return cls(match["action"], int(match["pid"]), int(match["ver"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        from front_office.execution.decisions import handle_decision

        await interaction.response.defer(ephemeral=True)
        outcome = await asyncio.to_thread(
            handle_decision,
            self.action,
            self.pid,
            self.ver,
            interaction.user.id,
            interaction.message.id,
        )
        await interaction.followup.send(outcome.message, ephemeral=True)


class FrontOfficeBot(discord.Client):
    def __init__(self, settings: Settings):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.settings = settings

    async def setup_hook(self) -> None:
        self.add_dynamic_items(DecisionButton)

    async def on_ready(self) -> None:
        log.info("discord connected as %s", self.user)

    async def on_message(self, message: discord.Message) -> None:
        """Owner commands (!...) and conversation with the GM."""
        if message.author.bot or message.author.id != self.settings.discord_owner_id:
            return
        if not await asyncio.to_thread(self.claim_fn, message.id):
            log.info("message %s already claimed by another instance", message.id)
            return
        log.info(
            "owner message in %s: %d chars",
            getattr(message.channel, "name", "?"),
            len(message.content or ""),
        )
        if message.content.startswith("!"):
            from front_office.execution.commands import owner_command

            reply = await asyncio.to_thread(owner_command, message.content, message.channel.id)
            await message.reply(reply[:1900], mention_author=False)
            return
        incoming = self._incoming(message)
        if not should_engage(incoming, self.settings.discord_owner_id):
            log.info("not engaging: %s", incoming)
            return
        team_slug = None
        if incoming.channel_name and incoming.channel_name.startswith("team-"):
            team_slug = incoming.channel_name[5:]
        text = message.content.replace(f"<@{self.user.id}>", "").strip()
        log.info("engaging GM for %s in %s", team_slug, incoming.channel_name)
        async with message.channel.typing():
            try:
                images = [
                    a.url
                    for a in getattr(message, "attachments", [])
                    if (getattr(a, "content_type", "") or "").startswith("image/")
                ]
                reply = await asyncio.to_thread(
                    self.chat_fn,
                    str(message.channel.id),
                    team_slug,
                    text,
                    message.author.id,
                    images,
                )
            except Exception as e:  # noqa: BLE001
                log.exception("gm chat failed")
                reply = (
                    f"I couldn't answer that ({type(e).__name__}), even after retrying. "
                    "Ask again in a minute; if it keeps happening, `!reset` clears this "
                    "channel's chat memory."
                )
        for chunk in _chunks(reply):
            await message.channel.send(chunk)

    def _incoming(self, message: discord.Message) -> Incoming:
        channel = message.channel
        is_thread = isinstance(channel, discord.Thread)
        parent = channel.parent if is_thread else None
        channel_name = parent.name if parent is not None else getattr(channel, "name", None)
        replies_to_bot = False
        ref = getattr(message, "reference", None)
        resolved = getattr(ref, "resolved", None) if ref else None
        if resolved is not None and getattr(resolved, "author", None) is not None:
            replies_to_bot = resolved.author.id == self.user.id
        return Incoming(
            author_id=message.author.id,
            content=message.content or "",
            channel_name=channel_name,
            is_thread=is_thread,
            thread_owner_is_bot=bool(
                is_thread and getattr(channel, "owner_id", None) == self.user.id
            ),
            mentions_bot=any(m.id == self.user.id for m in message.mentions),
            replies_to_bot=replies_to_bot,
        )

    @staticmethod
    def claim_fn(message_id: int) -> bool:
        from front_office.chat.claims import claim_message

        return claim_message(message_id)

    @staticmethod
    def chat_fn(
        key: str, team_slug: str | None, text: str, owner_id: int, images: list[str] | None = None
    ) -> str:
        from front_office.agents.gm_chat import chat

        return chat(key, team_slug, text, owner_id, images)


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


def _chunks(text: str, limit: int = 1900) -> list[str]:
    out, cur = [], ""
    for para in text.split("\n\n"):
        cand = (cur + "\n\n" + para) if cur else para
        if len(cand) > limit and cur:
            out.append(cur)
            cur = para
        else:
            cur = cand
    if cur:
        out.append(cur)
    return out or [text[:limit]]
