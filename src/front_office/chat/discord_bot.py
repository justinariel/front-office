"""Discord gateway client. M0: channel setup, webhooks, hello. Buttons arrive in M1."""

from __future__ import annotations

import asyncio
import functools
import logging
import math
import weakref
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import discord
from pydantic_ai import CancellationToken  # imported here: a first-message import blocks the loop
from sqlalchemy import select

from front_office import inflight
from front_office.chat.conversation import ConversationBusy
from front_office.chat.engage import Incoming, should_engage
from front_office.chat.personas import STANDARD_CHANNELS, team_channel
from front_office.chat.surface import chunk_text as _chunks  # one splitter for both surfaces
from front_office.db.models import Team
from front_office.db.session import session_scope, set_setting
from front_office.secrets_store import Vault, put_secret
from front_office.settings import Settings

log = logging.getLogger(__name__)

WEBHOOK_NAME = "Front Office"

# Owner chat never shares the default executor with the job lanes and APScheduler (D53 put
# two long-lived handler threads there), and #ops reports never wait behind a chat turn.
CHAT_THREADS = 4
CHAT_POOL = ThreadPoolExecutor(max_workers=CHAT_THREADS, thread_name_prefix="gm-chat")
OPS_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bot-ops")
# The claim and owner commands (!kill, !reset) never queue behind a GM turn (!reset waits a few
# seconds for one that is finishing, then declines).
CONTROL_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bot-control")

CLAIM_TIMEOUT = 20  # seconds; the claim is one INSERT
ACK_AFTER = 120  # seconds before an interim note; the SEEN reaction already shows receipt
CHAT_DEADLINE = 10 * 60  # seconds before the turn is cancelled with a visible error
# A message waits this long for the one before it in its chat (no turn runs longer than the
# deadline), outside any slot, thread or clock. Its own deadline starts when its turn does.
QUEUE_WAIT = 10 * 60
WAITING_NOTE = "Waiting for the GM to finish your earlier message."
GAVE_UP_WAITING = (
    "I gave up waiting for the GM to finish your earlier message. That's a fault on my side "
    "and it's flagged in #ops; ask again."
)
GATEWAY_BEAT_SECONDS = 30
GATEWAY_OK_KEY = "discord:gateway_ok_at"
# The watchdog checks owner messages only from when this worker began marking them, and finds
# the owner here rather than in its own environment.
MARKS_SINCE_KEY, OWNER_KEY, GUILD_KEY = (
    "discord:marks_since",
    "discord:owner_id",
    "discord:guild_id",
)

# Marks on the owner's message; watchdog/check.py reads them (keep the two in step).
SEEN, ANSWERED, FAILED = "\N{EYES}", "\N{WHITE HEAVY CHECK MARK}", "\N{CROSS MARK}"

# After a connect, owner messages from this far back with no answer are answered: sent while no
# worker was connected, or taken by one that died mid-answer (D61). Discord replays neither.
CATCH_UP_WINDOW = timedelta(minutes=15)
CATCH_UP_LIMIT = 50  # messages read back per channel
RESTARTED_NOTE = "I restarted before answering this; answering it now."
CATCH_UP_RETRY = 90  # seconds: as long as a dead worker's heartbeat takes to go stale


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
    def __init__(self, settings: Settings, *, listen: bool = True):
        """`listen` is the worker's long-lived client; a CLI one-shot session neither answers
        the owner nor announces itself."""
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.settings = settings
        self.listen = listen
        self._ready_count = 0
        self._background: set[asyncio.Future] = set()
        self._turn_slots = asyncio.Semaphore(CHAT_THREADS)
        # Per chat, how many turns have begun: a message queued in it restarts its wait on each,
        # so it waits for the turn ahead, not for a whole catch-up queue (D61).
        self._turns_begun: dict[str, int] = {}
        # Clear from a connect until its catch-up has its place in the lock of every chat with
        # missed messages: a live message waits for that, then queues behind them (D61).
        self._looked = asyncio.Event()
        self._looked.set()
        # One turn at a time per conversation, decided here before a message takes a slot. (The
        # database lock in chat() still orders turns from the hub and from other processes.)
        self._conversation_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )

    def _conversation_lock(self, key: str) -> asyncio.Lock:
        lock = self._conversation_locks.get(key)
        if lock is None:
            lock = self._conversation_locks[key] = asyncio.Lock()
        return lock

    async def setup_hook(self) -> None:
        self.add_dynamic_items(DecisionButton)
        if self.listen:
            self._spawn(self._gateway_beat())

    async def on_connect(self) -> None:
        """READY: live messages arrive from here on, before the guild wait and on_ready."""
        if self.listen:
            self._looked.clear()

    async def on_ready(self) -> None:
        self._ready_count += 1
        log.info("discord connected as %s (ready #%d)", self.user, self._ready_count)
        if not self.listen:
            return
        if self._ready_count == 1:
            self._ops(f"GM is listening on Discord as {self.user}.")
            owner, guild = self.settings.discord_owner_id, self.settings.discord_guild_id
            try:
                await asyncio.get_running_loop().run_in_executor(
                    OPS_POOL, _record_marking, owner, guild
                )
            except Exception as e:  # noqa: BLE001
                log.warning("could not record the marking start: %s", e)
        else:
            self._ops(
                "Discord gateway re-identified: owner messages sent during the gap were not "
                "delivered; the GM is answering any from the last 15 minutes."
            )
        self._spawn(self._catch_up())

    async def on_error(self, event_method: str, /, *args, **kwargs) -> None:
        import sys

        log.exception("unhandled exception in %s", event_method)
        exc = sys.exc_info()[1]
        self._ops(f"Discord bot: unhandled {type(exc).__name__} in {event_method}: {exc}"[:500])

    async def on_message(self, message: discord.Message) -> None:
        """Owner commands (!...) and conversation with the GM. Never ends silently."""
        if not self.listen:
            return
        if message.author.bot or message.author.id != self.settings.discord_owner_id:
            return
        log.info("owner message %s received in %s", message.id, where_of(message))
        await self._answer(message)

    async def _answer(
        self, message: discord.Message, claimed: bool = False, locked: bool = False
    ) -> None:
        where = getattr(message.channel, "name", "?")
        try:
            await self._handle_owner_message(message, claimed, locked)
        except asyncio.CancelledError:
            log.warning("owner message %s in %s: handling cancelled (shutdown?)", message.id, where)
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("owner message %s in %s failed", message.id, where)
            await self._say(
                message.channel,
                f"Something broke before I could answer ({type(e).__name__}). "
                "It's flagged in #ops; ask again in a minute.",
            )
            self._react(message, FAILED)
            self._ops(f"GM chat: {type(e).__name__} handling a message in #{where}: {e}"[:500])

    async def _catch_up(self) -> None:
        """Answer owner messages from the last few minutes that no worker answered (D61). Every
        connect runs its own: a reconnect's gap is read even while an earlier one is still
        answering, and the claims keep two from answering one message. Live messages wait
        until every chat with missed messages has its place in the chat's lock, so they queue
        behind those."""
        loop = asyncio.get_running_loop()
        try:
            try:
                places = await self._catch_up_places()
            except Exception as e:  # noqa: BLE001
                log.warning("catch-up: could not read the GM channels: %s", e)
                return
            looked = [loop.create_future() for _ in places]
            runs = asyncio.gather(
                *(self._catch_up_place(c, f) for c, f in zip(places, looked, strict=True))
            )
            await asyncio.wait([runs, asyncio.gather(*looked)], return_when=asyncio.FIRST_COMPLETED)
            self._looked.set()  # every chat with missed messages has its place in the lock now
            await runs
        finally:
            self._looked.set()

    async def _catch_up_place(self, channel_id: int, looked: asyncio.Future | None = None) -> None:
        """One chat, on its own schedule: looked at again while another worker holds one of its
        messages (a deploy or a restart may be about to cut that turn off) or its history could
        not be read, until the window has passed. `looked` resolves once the first look has its
        place in the chat's lock or found nothing to answer."""
        loop = asyncio.get_running_loop()
        give_up = loop.time() + CATCH_UP_WINDOW.total_seconds()
        try:
            while await self._catch_up_channel(
                channel_id, datetime.now(UTC) - CATCH_UP_WINDOW, looked
            ):
                _resolve(looked)
                if loop.time() >= give_up:
                    return
                await asyncio.sleep(CATCH_UP_RETRY)  # its holder's heartbeat goes stale by then
        finally:
            _resolve(looked)

    async def _catch_up_places(self) -> list[int]:
        """The GM channels and their recently active threads (card threads included): a
        channel's history leaves out what was said in its threads."""
        ids = await asyncio.get_running_loop().run_in_executor(OPS_POOL, _gm_channel_ids)
        since = datetime.now(UTC) - CATCH_UP_WINDOW
        places = list(ids)
        for cid in ids:
            for thread in getattr(self.get_channel(cid), "threads", []):
                last = getattr(thread, "last_message_id", None)
                if last and discord.utils.snowflake_time(last) >= since:
                    places.append(thread.id)
        return places

    async def _catch_up_channel(
        self, channel_id: int, since: datetime, looked: asyncio.Future | None = None
    ) -> int:
        """Answer one chat's missed messages, oldest first. Returns how many are still to look
        at again: held by another worker, or unknown because the read failed."""
        try:
            channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
            missed = [
                m
                async for m in channel.history(after=since, oldest_first=True, limit=CATCH_UP_LIMIT)
                if self._unanswered(m)
            ]
        except (discord.Forbidden, discord.NotFound) as e:
            log.warning("catch-up: cannot read channel %s: %s", channel_id, e)
            return 0  # trying again cannot fix it
        except Exception as e:  # noqa: BLE001
            log.warning("catch-up: could not read channel %s: %s", channel_id, e)
            return 1  # unknown: looked at again
        if not missed:
            return 0
        loop = asyncio.get_running_loop()
        held = 0
        # The chat's lock is held across them all: a live message waits behind the missed ones
        # instead of slipping in between two of them.
        lock = self._conversation_lock(str(channel_id))
        acquiring = asyncio.ensure_future(lock.acquire())
        try:
            # One step: the acquire holds the lock or has its place in the lock's queue (FIFO),
            # so a live message may queue now, behind these, even while a turn holds the lock.
            await asyncio.sleep(0)
            _resolve(looked)
            await acquiring
        except BaseException:
            if acquiring.done() and not acquiring.cancelled():
                lock.release()
            acquiring.cancel()
            raise
        try:
            for message in missed:
                if inflight.draining():
                    return held  # restarting: left for the next worker's catch-up
                with inflight.tracking("turns"):  # a restart decided now waits for this answer
                    try:
                        took = await loop.run_in_executor(
                            CONTROL_POOL, self.take_over_fn, message.id
                        )
                    except Exception as e:  # noqa: BLE001
                        log.warning("catch-up: could not claim message %s: %s", message.id, e)
                        held += 1
                        continue
                    if not took:  # a live worker, or this one, is still answering it
                        held += 1
                        continue
                    log.info(
                        "catch-up: answering owner message %s in %s", message.id, where_of(message)
                    )
                    try:
                        await message.reply(RESTARTED_NOTE, mention_author=False)
                    except Exception as e:  # noqa: BLE001
                        log.warning("catch-up: could not post the restart note: %s", e)
                    await self._answer(message, claimed=True, locked=True)
        finally:
            lock.release()
        return held

    def _unanswered(self, message: discord.Message) -> bool:
        if message.author.bot or message.author.id != self.settings.discord_owner_id:
            return False
        if not should_engage(self._incoming(message), self.settings.discord_owner_id):
            return False  # commands included: a late !reset or !kill is not wanted
        return not any(
            getattr(r, "me", False) and str(r.emoji) in (ANSWERED, FAILED)
            for r in getattr(message, "reactions", [])
        )

    async def _handle_owner_message(
        self, message: discord.Message, claimed: bool = False, locked: bool = False
    ) -> None:
        """`claimed`: the catch-up took it over already. `locked`: the catch-up holds the chat's
        lock across its missed messages."""
        is_command = message.content.startswith("!")
        incoming = self._incoming(message)
        if incoming.channel_name is None and not isinstance(message.channel, discord.DMChannel):
            # Channel missing from the gateway cache (a PartialMessageable has no name), which
            # would read as "not a GM channel". Look it up instead of ignoring the owner.
            message.channel = await self.fetch_channel(message.channel.id)
            incoming = self._incoming(message)
        if not is_command and not should_engage(incoming, self.settings.discord_owner_id):
            log.info("not engaging: %s", incoming)
            return
        self._react(message, SEEN)  # proof of receipt, before any DB or thread work
        if inflight.draining() and not is_command:
            # Restarting to free memory: left unclaimed, the next worker's catch-up answers it.
            log.info("message %s left for the next worker: restarting", message.id)
            return
        # Counted from its claim until its last mark lands: a restart waits for all of it (D61).
        with inflight.tracking("turns"):
            await self._respond(message, claimed, locked, is_command, incoming)

    async def _respond(
        self,
        message: discord.Message,
        claimed: bool,
        locked: bool,
        is_command: bool,
        incoming: Incoming,
    ) -> None:
        loop = asyncio.get_running_loop()
        claimed = claimed or await asyncio.wait_for(
            loop.run_in_executor(CONTROL_POOL, self.claim_fn, message.id), CLAIM_TIMEOUT
        )
        if not claimed:
            log.info("message %s already claimed by another instance", message.id)
            if not is_command:
                # Its holder may be an old worker a deploy is about to cut off (D61): this chat
                # is looked at again until the message is answered or its holder is gone.
                self._spawn(self._catch_up_place(message.channel.id))
            return
        log.info(
            "owner message in %s: %d chars",
            getattr(message.channel, "name", "?"),
            len(message.content or ""),
        )
        if is_command:
            from front_office.execution.commands import owner_command

            reply = await loop.run_in_executor(
                CONTROL_POOL, owner_command, message.content, message.channel.id
            )
            await message.reply((reply or "(no output)")[:1900], mention_author=False)
            self._react(message, ANSWERED)
            return
        team_slug = None
        if incoming.channel_name and incoming.channel_name.startswith("team-"):
            team_slug = incoming.channel_name[5:]
        text = message.content.replace(f"<@{self.user.id}>", "").strip()
        log.info("engaging GM for %s in %s", team_slug, incoming.channel_name)
        attachments = list(getattr(message, "attachments", []))
        images = [
            a.url
            for a in attachments
            if (getattr(a, "content_type", "") or "").startswith("image/")
        ]
        if not text and not images and attachments:
            names = ", ".join(getattr(a, "filename", "that file") for a in attachments)
            await self._send_reply(
                message,
                f"I can read text and images, not {names}. Paste the part you want me to look "
                "at, or send a screenshot.",
            )
            self._react(message, ANSWERED)
            return
        key = str(message.channel.id)
        if locked:
            await self._take_turn(message, key, team_slug, text, images, False)
            return
        if not self._looked.is_set():  # just connected: missed messages in this chat go first
            try:
                await asyncio.wait_for(self._looked.wait(), CLAIM_TIMEOUT)
            except TimeoutError:
                log.warning("message %s: catch-up still reading; answering it now", message.id)
        lock = self._conversation_lock(key)
        told = lock.locked()
        if told:
            # His earlier message in this chat is still being answered. This one waits here,
            # holding no slot and no thread, and its clock has not started.
            await self._say(message.channel, WAITING_NOTE)
        if not await self._wait_for_chat(lock, key):
            await self._gave_up_waiting(message)
            return
        try:
            await self._take_turn(message, key, team_slug, text, images, told)
        finally:
            lock.release()

    async def _wait_for_chat(self, lock: asyncio.Lock, key: str) -> bool:
        """Take the chat's lock, giving up only when no turn has begun in it for QUEUE_WAIT: the
        wait is for the turn ahead, however many are queued (a catch-up's missed messages)."""
        acquiring = asyncio.ensure_future(lock.acquire())  # keeps its place in the lock's queue
        try:
            while True:
                begun = self._turns_begun.get(key, 0)
                done, _ = await asyncio.wait({acquiring}, timeout=QUEUE_WAIT)
                if done:
                    return True
                if self._turns_begun.get(key, 0) == begun:  # the turn ahead ran QUEUE_WAIT
                    acquiring.cancel()
                    return False
        except BaseException:
            if acquiring.done() and not acquiring.cancelled():
                lock.release()
            acquiring.cancel()
            raise

    async def _take_turn(
        self,
        message: discord.Message,
        key: str,
        team_slug: str | None,
        text: str,
        images: list[str],
        told: bool,
    ) -> None:
        """One GM turn, in a chat whose earlier turns are done here. It holds a slot and a thread
        while it runs; the chat's lock stays held until the reply is out, so replies keep order."""
        loop = asyncio.get_running_loop()
        self._turns_begun[key] = self._turns_begun.get(key, 0) + 1
        if self._turn_slots.locked():
            await self._say(
                message.channel, "Queued behind answers already in progress; I'll get to this."
            )
        await self._turn_slots.acquire()  # the deadline below starts when a thread is free
        cancel = CancellationToken()
        waiting, acquired = loop.create_future(), loop.create_future()
        call = functools.partial(
            self.chat_fn,
            key,
            team_slug,
            text,
            message.author.id,
            images,
            cancel=cancel,
            on_wait=_signal(loop, waiting),
            on_acquired=_signal(loop, acquired),
            sent_at=getattr(message, "created_at", None),
        )
        inflight.begin("turns")  # a worker restarting itself waits for this turn (D61)
        try:
            fut = loop.run_in_executor(CHAT_POOL, inflight.ending("turns", call))
        except BaseException:
            inflight.end("turns")
            self._turn_slots.release()
            raise
        fut.add_done_callback(lambda _: self._turn_slots.release())
        async with _SafeTyping(message.channel):
            done = await self._await_turn(message, fut, waiting, acquired, told)
        if not done:
            cancel.cancel()
            fut.add_done_callback(_log_late_turn)
            log.error("gm chat in %s passed the %ss deadline", where_of(message), CHAT_DEADLINE)
            await self._say(
                message.channel,
                f"I gave up after {CHAT_DEADLINE // 60} minutes without an answer. That's a "
                "fault on my side and it's flagged in #ops; ask again.",
            )
            self._react(message, FAILED)
            self._ops(f"GM chat in #{where_of(message)} hit the {CHAT_DEADLINE}s deadline.")
            return
        try:
            reply = fut.result()
        except ConversationBusy:
            await self._gave_up_waiting(message)
            return
        except Exception as e:  # noqa: BLE001
            log.exception("gm chat failed")
            from front_office.agents.provider_health import describe

            why = describe(e)
            reply = (
                f"I couldn't answer that. {why}"
                if why
                else (
                    f"I couldn't answer that ({type(e).__name__}), even after retrying. "
                    "Ask again in a minute; if it keeps happening, `!reset` clears this "
                    "channel's chat memory."
                )
            )
            await self._send_reply(message, reply)
            self._react(message, FAILED)
            return
        ok = await self._send_reply(message, reply)
        self._react(message, ANSWERED if ok else FAILED)

    async def _await_turn(
        self,
        message: discord.Message,
        fut: asyncio.Future,
        waiting: asyncio.Future,
        acquired: asyncio.Future,
        told: bool,
    ) -> bool:
        """Wait for the turn: True when it finished, False when it ran past its deadline.

        The clock (the interim note after ACK_AFTER, the cancel after CHAT_DEADLINE) runs while the
        turn works. When the turn says the conversation is busy, because an earlier message of his
        from the hub or another process is still being answered, the clock stops and he is told;
        it starts over when the turn gets the conversation. How long it may wait is chat()'s call
        (ten minutes), after which the turn fails with ConversationBusy.
        """
        loop = asyncio.get_running_loop()
        started, still_on_it = loop.time(), False
        while not fut.done():
            if waiting.done() and not acquired.done():
                if not told:
                    told = True
                    await self._say(message.channel, WAITING_NOTE)
                await asyncio.wait({fut, acquired}, return_when=asyncio.FIRST_COMPLETED)
                started, still_on_it = loop.time(), False
                continue
            limit = (CHAT_DEADLINE if still_on_it else ACK_AFTER) - (loop.time() - started)
            if limit <= 0:
                if still_on_it:
                    return False
                still_on_it = True
                await self._say(
                    message.channel,
                    "Still on it: checking the roster and the people I consult. "
                    "I'll post here when I have it.",
                )
                continue
            watching = {fut} if waiting.done() else {fut, waiting}
            await asyncio.wait(watching, timeout=limit, return_when=asyncio.FIRST_COMPLETED)
        return True

    async def _gave_up_waiting(self, message: discord.Message) -> None:
        log.error("gm chat in %s: gave up waiting for an earlier turn", where_of(message))
        await self._say(message.channel, GAVE_UP_WAITING)
        self._react(message, FAILED)
        self._ops(f"GM chat in #{where_of(message)} gave up waiting for an earlier turn.")

    async def _send_reply(self, message: discord.Message, reply: str) -> bool:
        """Post every chunk; on any failure say so in the channel. True when all posted."""
        chunks = _chunks(reply) or [
            "I came up empty on that one: no answer text came back. Ask again?"
        ]
        for i, chunk in enumerate(chunks):
            try:
                await message.channel.send(chunk)
            except Exception as e:  # noqa: BLE001
                code = getattr(e, "code", None)
                log.exception("gm reply chunk %d/%d failed (code %s)", i + 1, len(chunks), code)
                what = "My answer" if i == 0 else "The rest of my answer"
                await self._say(
                    message.channel, f"{what} failed to post ({type(e).__name__}). Ask again."
                )
                self._ops(f"GM reply failed in #{where_of(message)}: {type(e).__name__} {e}"[:500])
                return False
        return True

    async def _say(self, channel, text: str) -> bool:
        try:
            await channel.send(text)
            return True
        except Exception:  # noqa: BLE001
            log.exception("could not post a notice in %s", getattr(channel, "name", "?"))
            return False

    def _react(self, message: discord.Message, emoji: str) -> None:
        """Best-effort marker on the owner's message; never blocks or fails the turn."""

        async def go() -> None:
            try:
                await message.add_reaction(emoji)
            except Exception as e:  # noqa: BLE001
                log.warning("could not react %s on %s: %s", emoji, message.id, e)
            finally:
                inflight.end("turns")

        inflight.begin("turns")  # a restart waits for the mark too: without it, the next
        self._spawn(go())  # worker's catch-up answers the message again

    def _ops(self, text: str) -> None:
        """Post to #ops off the event loop (post_ops is sync REST with retries)."""

        def go() -> None:
            from front_office.chat.cards import post_ops

            try:
                post_ops(text)
            except Exception as e:  # noqa: BLE001
                log.warning("could not post to #ops: %s", e)

        try:
            self._spawn(asyncio.get_running_loop().run_in_executor(OPS_POOL, go))
        except RuntimeError:
            go()

    def _spawn(self, aw) -> None:
        fut = asyncio.ensure_future(aw)
        self._background.add(fut)
        fut.add_done_callback(self._background.discard)

    async def _gateway_beat(self) -> None:
        """Record gateway liveness so the watchdog can tell a deaf bot from a dead worker."""
        loop = asyncio.get_running_loop()
        while not self.is_closed():
            await asyncio.sleep(GATEWAY_BEAT_SECONDS)
            if self.is_ready() and math.isfinite(self.latency):
                try:
                    await loop.run_in_executor(OPS_POOL, _record_gateway_ok)
                except Exception as e:  # noqa: BLE001
                    log.warning("gateway beat not recorded: %s", e)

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
        attachments = list(getattr(message, "attachments", []))
        has_image = any(
            (getattr(a, "content_type", "") or "").startswith("image/") for a in attachments
        )
        # Any attachment is owed an answer (the watchdog checks the same rule): images go to
        # the GM; other files get a visible "text and images only".
        placeholder = "(image attached)" if has_image else "(file attached)" if attachments else ""
        return Incoming(
            author_id=message.author.id,
            content=message.content or placeholder,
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
    def take_over_fn(message_id: int) -> bool:
        from front_office.chat.claims import take_over_message

        return take_over_message(message_id)

    @staticmethod
    def chat_fn(
        key: str,
        team_slug: str | None,
        text: str,
        owner_id: int,
        images: list[str] | None = None,
        *,
        cancel=None,
        on_wait=None,
        on_acquired=None,
        sent_at=None,
    ) -> str:
        from front_office.agents.gm_chat import chat

        return chat(
            key,
            team_slug,
            text,
            owner_id,
            images,
            cancel=cancel,
            on_wait=on_wait,
            on_acquired=on_acquired,
            sent_at=sent_at,
        )


class _SafeTyping:
    """channel.typing() that never stops a turn: a failed typing POST is only a warning."""

    def __init__(self, channel):
        self.channel, self.cm = channel, None

    async def __aenter__(self):
        try:
            cm = self.channel.typing()
            await cm.__aenter__()
            self.cm = cm
        except Exception as e:  # noqa: BLE001
            log.warning("typing unavailable in %s: %s", getattr(self.channel, "name", "?"), e)
        return self

    async def __aexit__(self, *exc):
        if self.cm is not None:
            try:
                await self.cm.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
        return False


def where_of(message) -> str:
    return getattr(message.channel, "name", "?")


def _signal(loop: asyncio.AbstractEventLoop, fut: asyncio.Future):
    """A callback the chat thread can call to tell the event loop that something happened."""

    def resolve() -> None:
        if not fut.done():
            fut.set_result(True)

    return lambda: loop.call_soon_threadsafe(resolve)


def _resolve(fut: asyncio.Future | None) -> None:
    if fut is not None and not fut.done():
        fut.set_result(None)


def _log_late_turn(fut) -> None:
    try:
        fut.result()
        log.warning("a cancelled gm chat turn finished after its deadline; reply discarded")
    except BaseException as e:  # noqa: BLE001
        log.info("cancelled gm chat turn ended: %s", type(e).__name__)


def _record_gateway_ok() -> None:
    with session_scope() as session:
        set_setting(session, GATEWAY_OK_KEY, datetime.now(UTC).isoformat())


def _gm_channel_ids() -> list[int]:
    """#front-office and the team channels: where the GM answers the owner."""
    from front_office.db.models import Setting

    with session_scope() as session:
        rows = session.execute(
            select(Setting).where(
                (Setting.key == "discord:channel:front-office")
                | Setting.key.like("discord:channel:team-%")
            )
        ).scalars()
        return [int(r.value["v"]) for r in rows]


def _record_marking(owner_id: int, guild_id: int | None = None) -> None:
    """Once: when owner messages started getting SEEN/ANSWERED marks. Earlier messages have
    none and must not read as unanswered. The owner and guild let the watchdog find them."""
    from front_office.db.session import get_setting

    with session_scope() as session:
        set_setting(session, OWNER_KEY, owner_id)
        if guild_id:
            set_setting(session, GUILD_KEY, guild_id)
        if not get_setting(session, MARKS_SINCE_KEY):
            set_setting(session, MARKS_SINCE_KEY, datetime.now(UTC).isoformat())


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
    bot = FrontOfficeBot(settings, listen=False)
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
