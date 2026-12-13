"""OpenAmika messengers — text her from Discord and Telegram.

One process, started by launch.py next to the speech gateway (python messengers/service.py). It holds one
Socket.IO link to the brain (its own sid, like a browser tab), a Discord bot and/or a Telegram bot from
config/messengers.json, and a small HTTP API on 127.0.0.1:5215 for the Setup page and the launcher's light:

  GET  /health             {app, ok, brain, bots, light}        the launcher reads `light` for its row
  GET  /api/status         the config (tokens masked) + live bot status  (Setup page, through the gateway)
  POST /api/config         save settings from the Setup page; bots start/stop/restart to match
  POST /api/text {text}    a local text channel: her replies to one message, as JSON (scripts, checks)

Only programs on this PC may call it (local_callers_only): a request that names another host, or that carries an
Origin header (a web page), is refused, and each POST needs the header X-Build-F-Action: messengers and a JSON body.

Text only: no TTS, no stage. A message from an allowed user becomes one brain turn; her quick line
(surface) and her real reply (deep) go out as plain messages, split to the platform's limit. The turn is
"protected" in the brain once her first message is delivered (what the first TTS audio does on stage).
Turns she starts herself (a reflection making her speak first, a helper's result) reach the chat she last
talked in. Her commands are serialized: one turn at a time, in the order the messages came, except that a
turn from a public place waits for every other turn and is dropped when it has waited too long.

Who may text her: only the user ids on a platform's allow-list (config/messengers.json, Setup page). Anyone
else is told their id once an hour, so the owner can add it. In a Discord server she answers @mentions
only; DMs always. Neither needs Discord's privileged "message content" intent. With discord.listen on
(docs/MESSENGERS.md) she also hears an allow-listed person's other server messages: her name, the person she
is talking with going on, replies to her. That needs the Message Content Intent; without it she stays on
@mentions and the log says so.

discord.listen.places gives one server channel its own rules (a place): who is heard there (the allow list, or
every human account), whether her bare name wakes her, whether she answers with a Discord reply, its own
chime-in pacing. discord.listen.servers can make her deaf on a server outside its places.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import re
import sys
import time
import uuid
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
import socketio

sys.path.insert(0, str(Path(__file__).resolve().parent))
from core import (CONFIG_PATH, LIMITS, TERMINAL_EVENTS, TITLES, TOOLS_PATH, ChimeAsk, ChimeDecider, Heard,  # noqa: E402
                  ListenSettings, PersonTurns, Place, PostAsk, PostDecider, Room, Said, Trip, apply_update,
                  check_pieces, clipped, discord_mentions, incoming_text, light, listen_settings, load_config,
                  never_said, place_for, public_text, public_view, replies_from, save_config, sender_tag, sound_tags,
                  she_answers, split_message, tools_enabled, turn_context, names_her)
from advisors import (CHIME_ADVISORS, POST_ADVISORS, POST_LINE_CHARS, NoAdvice, never_a_problem,  # noqa: E402
                      never_chime, no_post_advisor)

try:
    import discord
except ImportError:                 # the Setup page says so; Telegram still works
    discord = None

APP = "OpenAmika"
HANE_URL = os.getenv("HANE_URL", "http://127.0.0.1:5202")
HOST, PORT = "127.0.0.1", int(os.getenv("AMIKA_MESSENGERS_PORT", "5215"))
TURN_TIMEOUT_S = 150                # a deep reply with a tool phase can take a while; after this the chat is free
MAX_YIELDING = 50                   # the most turns from public places that wait for her at one time
HINT_EVERY_S = 3600                 # how often an unknown sender is told their id
TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [messengers] %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("messengers")


# ───────────────────────────── chats: where her words go ─────────────────────────────
class NotSent(Exception):
    """A chat will send nothing more of this turn, and has already logged why."""


class Chat:
    platform = "local"
    public = False                  # a Discord place that hears every human account (Place.public)
    yields = False                  # this turn lets every turn that does not yield go first (Outbox)
    max_wait_s = None               # a number: the turn is dropped unanswered once it has waited that long for her
    outbound = None                 # an Outbound: what her lines pass on their way into a public place
    sounds = False                  # her sound tags become emoji in this chat's messages (sfx_emoji; set per turn)
    off = False                     # nothing more is sent from this chat (Outbound.off says when, for a public place)

    def __init__(self, key, label):
        self.key, self.label = str(key), label
        self.limit = LIMITS.get(self.platform, 4000)
        self.sender, self.people = None, []    # who wrote the message this chat answers; who she may call on

    def ref(self):
        """What is saved as her last chat (enough to find it again after a restart)."""
        return {"platform": self.platform, "chat_id": self.key, "label": self.label, "his": self.his()}

    def context(self):
        return turn_context(self.platform, self.sender, self.people, sounds=self.sounds)

    def origin(self):
        """Who wrote the message this chat answers and who may later be told what was said (brain/f_origin.py).
        None is him, in his own company: the stage, the local API, Telegram (its allow list is his)."""
        return None

    def his(self):
        """This chat is his company: the only kind a line she starts herself may be sent to."""
        return (self.origin() or {}).get("audience", "owner") == "owner"

    async def send(self, text):
        raise NotImplementedError

    @contextlib.asynccontextmanager
    async def typing(self):
        yield

    def closed(self):
        """The turn that was sent from here is over (delivered, failed or timed out)."""

    def unanswered(self):
        """The turn that was sent from here never reached her: it waited too long, or her line was full."""
        self.closed()


class DiscordChat(Chat):
    platform = "discord"

    def __init__(self, channel, label, sender=None, people=None, owner=None, heard=(), spoke=None, addressed="",
                 reply_to=None, public=False, yields=False, max_wait_s=None, dropped=None, outbound=None, dm=False,
                 owner_set=True, names=()):
        super().__init__(channel.id, label)
        self.channel, self.dm, self.owner_set = channel, dm, owner_set
        self.sender, self.people = sender, people or []
        self.owner, self.heard, self.spoke, self.addressed = owner, heard, spoke, addressed
        self.names = names                 # a public place with name wake: the names that are hers there
        self.reply_to = reply_to           # a reference to the message this turn answers, in a place with reply_to
        self.public, self.yields, self.max_wait_s, self.outbound = public, yields, max_wait_s, outbound
        self.dropped = dropped             # called when the turn never reaches her, to give its per_person slot back
        self.silenced = False              # a public place: the reply was refused, so this turn sends nothing more
        if not public:
            self.limit -= 100              # a mention grows when it becomes <@id>; in a public place none does

    def context(self):
        return turn_context(self.platform, self.sender, self.people, owner=self.owner, heard=self.heard,
                            addressed=self.addressed, public=self.public, names=self.names, sounds=self.sounds)

    def origin(self):
        """A public place is its own audience: what is said there may be repeated there, and nothing said
        anywhere else reaches it. A DM with someone who is not him is that person's own. A server channel
        on the allow list is his company, as his DMs are."""
        sender = self.sender or {}
        if not sender.get("id") or (self.dm and not self.owner_set):
            # with no discord.owner a DM is what it was before origins: his, and the speaker him
            return None
        owner = bool(sender.get("owner")) or (self.owner is not None
                                               and str(sender["id"]) == str(self.owner.get("id")))
        if self.public:
            audience = f"public:discord:{self.key}"
        elif self.dm and not owner:
            audience = f"dm:discord:{sender['id']}"
        else:
            audience = "owner"
        return {"platform": "discord", "audience": audience,
                "speaker": {"id": str(sender["id"]), "name": sender.get("name") or sender.get("handle") or "",
                            "owner": owner}}

    @property
    def off(self):
        return self.outbound is not None and self.outbound.off

    async def send(self, text):
        if self.silenced:
            raise NotSent
        if self.public:
            # Anyone can speak to her here and so steer what she writes. Whatever is in her text, an @handle or
            # a raw <@id>, <@&role> or @everyone, Discord notifies nobody for it. Only the reply below does,
            # and only the author of the message she answers.
            # A link that got past strip_links must not unfurl into a preview either.
            how = {"allowed_mentions": discord.AllowedMentions(everyone=False, roles=False, users=False,
                                                               replied_user=True), "suppress_embeds": True}
        else:
            text = discord_mentions(text, self.people)
            how = {"allowed_mentions": discord.AllowedMentions(everyone=False, roles=False, users=True)}
        try:
            if self.reply_to is not None:
                # The reply pings the author of the message it answers: the code addresses the right person.
                try:
                    await self.channel.send(text, reference=self.reply_to, mention_author=True, **how)
                except discord.HTTPException as error:     # the message is gone, or its history is closed to her
                    if self.public and not self._history_closed(error):
                        raise
                    log.info(f"{self.label}: could not send as a reply ({str(error)[:80]}); sending it plain")
                    await self.channel.send(text, **how)
            else:
                await self.channel.send(text, **how)
        except discord.HTTPException as error:
            if not self.public:
                raise
            # In a public place a refusal ends the turn, whichever of its messages it meets. Discord says
            # "Unknown Message" (10008, or 50035 on message_reference) when the message she answers was deleted,
            # by its author or a moderator, and her answer does not belong in the room then. Any other refusal
            # (AutoMod, a timeout of the bot, a server error) is no reason to try the same words another way.
            self.silenced = True
            code = getattr(error, "code", 0)
            if code == 10008 or (code == 50035 and "message_reference" in str(error)):
                log.info(f"{self.label}: could not send as a reply ({str(error)[:80]}); the message she "
                         "answers is gone, so nothing of this turn is posted in a public place")
            else:
                log.warning(f"{self.label}: Discord refused her message (HTTP {error.status}, code {code}); "
                            "nothing more of this turn is posted in a public place")
            raise NotSent from error
        self.reply_to = None               # only her first delivered message of the turn is the reply
        if self.outbound is not None:
            self.outbound.sent()
        if self.spoke is not None:
            self.spoke()

    @staticmethod
    def _history_closed(error):
        """Discord refused the reply because the bot may not read the channel's history, which leaves the
        message she answers standing: code 160002, or a bare 403 that names no code. A 403 with any other code
        (AutoMod's 200000, Missing Permissions) is not that."""
        code = getattr(error, "code", 0)
        return code == 160002 or (error.status == 403 and not code)

    def unanswered(self):
        if self.dropped is not None:
            self.dropped()
        self.closed()

    @contextlib.asynccontextmanager
    async def typing(self):
        try:
            async with self.channel.typing():
                yield
        except Exception:           # the indicator is cosmetic; never let it stop a reply
            yield


class TelegramChat(Chat):
    platform = "telegram"

    def __init__(self, bot, chat_id, label):
        super().__init__(chat_id, label)
        self.bot = bot

    async def send(self, text):
        answer = await self.bot.api("sendMessage", chat_id=int(self.key), text=text)
        if not answer.get("ok"):
            raise RuntimeError(f"Telegram sendMessage: {answer.get('description') or answer}")

    @contextlib.asynccontextmanager
    async def typing(self):
        async def keep():           # Telegram shows "typing…" for 5 s per action
            while True:
                try:
                    await self.bot.api("sendChatAction", chat_id=int(self.key), action="typing")
                except Exception:
                    pass
                await asyncio.sleep(4)
        task = asyncio.create_task(keep())
        try:
            yield
        finally:
            task.cancel()


class LocalChat(Chat):
    """POST /api/text: collects her replies for one caller."""
    platform = "local"

    def __init__(self):
        super().__init__(uuid.uuid4().hex[:8], "local text API")
        self.replies = []
        self.finished = asyncio.Event()

    def ref(self):
        return None                 # never "her last chat": there is nobody to text back later

    async def send(self, text):
        self.replies.append(text)

    def closed(self):
        self.finished.set()


# ───────────────────────────── the brain ─────────────────────────────
class BrainLink:
    """Her brain, over Socket.IO — the same contract the speech gateway uses (brain/PROTOCOL.md)."""

    def __init__(self, service):
        self.service = service
        self.sio = socketio.AsyncClient(reconnection=True, reconnection_attempts=0, logger=False, engineio_logger=False)
        self.connected = False
        sio = self.sio

        @sio.event
        async def connect():
            self.connected = True
            log.info(f"brain: linked ({HANE_URL})")

        @sio.event
        async def disconnect():
            self.connected = False
            log.info("brain: link lost")

        for event in ("begin", "surface_done", "deep_done", "end", "error", "dropped"):
            async def handler(data=None, _event=event):
                await self.service.outbox.on_event(_event, data or {})
            sio.on(event, handler)

    async def start(self):
        """The first connection is retried here (the client only auto-reconnects after it once succeeded)."""
        while not self.connected:
            try:
                await self.sio.connect(HANE_URL, transports=["websocket"])
                return
            except Exception as error:
                log.info(f"brain: not reachable yet ({str(error)[:80]}); retrying")
                await asyncio.sleep(5)

    async def send(self, text, turn_id, context, channel="", origin=None):
        # channel: the platform name — the brain picks her "on the phone" scene for text turns
        data = {"text": text, "turn_id": turn_id, "context": context, "channel": channel}
        if origin:
            data["origin"] = origin
        await self.sio.emit("message", data)

    async def protect(self):
        try:
            await self.sio.call("protect", {}, timeout=5)
        except Exception as error:
            log.warning(f"brain: protect failed: {error}")

    async def speech_done(self, turn_id):
        """What the stage sends once her audio has played out: the brain archives the turn into her memory
        only after this. For a text turn, "played out" is "delivered"."""
        try:
            await self.sio.emit("speech_done", {"turn_id": turn_id})
        except Exception as error:
            log.warning(f"brain: speech_done failed: {error}")


class Turn:
    def __init__(self, turn_id, chat, proactive=False):
        self.turn_id, self.chat, self.proactive = turn_id, chat, proactive
        self.done = asyncio.Event()
        self.answers = asyncio.Event()  # her surface model chose to answer: "typing…" may show from now on
        self.lock = asyncio.Lock()
        self.protected = False
        self.halted = False             # nothing more of it is sent: a send was refused, its place went off, or
                                        # it was given up. on_event ends it in order, under the lock
        self.sent = 0
        self.links = 0                  # links taken out of her words, in a public place
        self.lines = []                 # her lines so far, in a checked public place: kept until the turn ends


class Outbox:
    """Her text turns, one at a time: a message in → a brain turn → her messages out.

    Two lines wait for her. A turn whose chat does not yield (a DM, Telegram, a server channel that is not a
    public place, the owner anywhere) is in the first, and a stranger's turn from a public place is in the
    second, which is only served while the first is empty. So a busy public room slows down nobody else.
    Each line is first in, first out.

    Going first and going stale are two things. A turn from a public place, the owner's too, has a max_wait_s
    and is dropped once it has waited longer: an answer that late lands in a conversation that has moved on,
    and working through a backlog would keep her late for everyone after it. Stale turns are dropped when
    their time comes and whenever a new turn is put, and the second line holds at most MAX_YIELDING turns, so
    a raid cannot build a backlog that holds the event loop. A waiting turn whose chat is off (Chat.off: its
    public place switched itself off, its account was made quiet there, or the bot was started again) is
    dropped the same way, without a log line. A turn that never reaches her tells its chat
    (unanswered). A turn already with the brain is never cut short by one that arrives.

    A turn ends in on_event, under its lock, and nowhere else: at its terminal event, or at the event during
    which it was halted (Discord refused a message, its place went off, it was given up). The order there is
    what keeps her history right: protect() after the first delivered message, speech_done for what was
    delivered, then `done`, and only then does the worker give the next message to the brain.

    A turn she started herself is not in these lines: the brain begins it. A new message on the link makes
    the brain discard whatever it has not finished, so a turn from a public place is held back while a turn
    of her own is unfinished: a stranger's ping must not delete what she was about to tell the owner. Turns
    that are not from a public place are not held back by it, as before."""

    def __init__(self, service):
        self.service = service
        self.first, self.yielding = deque(), deque()      # waiting turns: (chat, text, platform, since when)
        self.waiting = asyncio.Event()
        self.arrived = asyncio.Event()  # a turn was put; wakes the wait for a turn of her own
        self.turns = {}
        self.clock = time.monotonic
        self.full = False               # a turn was refused for a full second line since one last fitted

    def has_room(self, yields):
        """A turn would be queued now: always one that does not yield, and one that yields while the second
        line is not full. Stale turns are dropped first, so they hold no place. A bot asks this before a
        message costs anything (a per_person slot, a question to an advisor), and says the refusal with
        refused()."""
        now = self.clock()
        for line in (self.first, self.yielding):
            stale = [turn for turn in line if self._stale(turn, now)]
            if stale:
                fresh = [turn for turn in line if not self._stale(turn, now)]
                line.clear()
                line.extend(fresh)
                for late, _text, _platform, since in stale:
                    self._drop(late, now - since)
        return not (yields and len(self.yielding) >= MAX_YIELDING)

    def refused(self, label):
        """A turn found no room in the second line. The log says so once, until a turn fits again."""
        if not self.full:
            self.full = True
            log.info(f"{label}: {MAX_YIELDING} turns from public places already wait for her; not "
                     "queued, and neither is any other until one of them is done")

    async def put(self, chat, text, platform):
        if not self.has_room(chat.yields):
            self.refused(chat.label)
            chat.unanswered()
            return
        now = self.clock()
        if chat.yields:
            self.full = False
        (self.yielding if chat.yields else self.first).append((chat, text, platform, now))
        self.waiting.set()
        self.arrived.set()

    @staticmethod
    def _stale(turn, now):
        chat, _text, _platform, since = turn
        return chat.off or (chat.max_wait_s is not None and now - since > chat.max_wait_s)

    @staticmethod
    def _drop(chat, waited):
        if not chat.off:                # why a chat is off was logged once, when it happened: that is all it logs
            log.info(f"{chat.label}: waited {waited:.0f} s for her, over the {chat.max_wait_s:.0f} s of its "
                     "place; dropped unanswered")
        chat.unanswered()

    async def run(self):
        while True:
            line = self.first or self.yielding
            if not line:
                self.waiting.clear()
                await self.waiting.wait()
                continue
            own = [turn.done for turn in self.turns.values() if turn.proactive and not turn.done.is_set()]
            if own and line[0][0].public:
                # The owner's public turn is in the first line too. A turn behind it that is not from a
                # public place does not wait with it.
                ahead = next((turn for turn in self.first if not turn[0].public), None)
                if ahead is None:
                    # Until her own turn ends, or a turn arrives that may go first. It is bounded: a turn of
                    # her own is given up after TURN_TIMEOUT_S (_typing_until_done), and that sets its `done`.
                    self.arrived.clear()
                    waits = [asyncio.ensure_future(event.wait()) for event in (*own, self.arrived)]
                    await asyncio.wait(waits, timeout=TURN_TIMEOUT_S, return_when=asyncio.FIRST_COMPLETED)
                    for wait in waits:
                        wait.cancel()
                    continue
                self.first.remove(ahead)
                turn = ahead
            else:
                turn = line.popleft()
            chat, text, platform, since = turn
            now = self.clock()
            if self._stale(turn, now):
                self._drop(chat, now - since)
                await asyncio.sleep(0)          # a run of stale turns must not hold the event loop
                continue
            try:
                await self._turn(chat, text, platform)
            except Exception as error:
                log.exception(f"turn failed: {error}")

    async def _turn(self, chat, text, platform):
        brain = self.service.brain
        if not brain.connected:
            if chat.public:             # the service posts no notice of its own in front of strangers
                log.info(f"{chat.label}: her brain is not connected; nothing is posted in a public place")
            else:
                with contextlib.suppress(Exception):
                    await chat.send("⚠ OpenAmika: her brain is not connected right now — try again in a moment.")
            chat.unanswered()           # it never reached her, so it does not count against its account either
            return
        turn = Turn(f"msg-{uuid.uuid4().hex[:12]}", chat)
        self.turns[turn.turn_id] = turn
        log.info(f"{chat.label} → her: {text[:80]!r}")
        # "typing…" waits for her answer to begin. Shown from the start, it was up for every message she then
        # chose not to answer, and a room read that as being ignored.
        typing = asyncio.create_task(self._typing_once_she_answers(turn))
        try:
            chat.sounds = bool(getattr(self.service, "cfg", {}).get("sfx_emoji"))
            await brain.send(text, turn.turn_id, chat.context(), channel=platform, origin=chat.origin())
            try:
                await asyncio.wait_for(turn.done.wait(), TURN_TIMEOUT_S)
            except asyncio.TimeoutError:
                log.warning(f"turn {turn.turn_id}: no end after {TURN_TIMEOUT_S}s")
                turn.halted = True
        finally:
            typing.cancel()             # over or given up: the indicator goes now, before any wait for the lock
            # An event of this turn can still be in flight, between a message Discord accepted and the
            # protect() or speech_done that follows it. The next message goes to the brain only after that:
            # sent earlier, it prunes this turn as unprotected and protect() marks the next one instead.
            async with turn.lock:
                turn.done.set()
                self.turns.pop(turn.turn_id, None)
            chat.closed()

    @staticmethod
    async def _typing_once_she_answers(turn):
        """"typing…" from the moment her surface model chooses to answer until the turn ends; never for a
        message she does not answer."""
        answers = asyncio.create_task(turn.answers.wait())
        ends = asyncio.create_task(turn.done.wait())
        try:
            await asyncio.wait({answers, ends}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            answers.cancel()
            ends.cancel()
        if turn.done.is_set():
            return
        async with turn.chat.typing():
            await turn.done.wait()

    async def on_event(self, event, data):
        turn_id = str(data.get("turn_id") or "")
        turn = self.turns.get(turn_id)
        if turn is None:
            # a turn she started herself (reflection, a helper's result) lands in the chat she last used
            if event != "begin" or not data.get("proactive"):
                return
            chat = await self.service.last_chat()
            if chat is None:
                log.info(f"turn {turn_id}: she spoke first, but nobody has texted her yet — not delivered")
                return
            turn = Turn(turn_id, chat, proactive=True)
            self.turns[turn_id] = turn
            asyncio.create_task(self._typing_until_done(turn))
            return
        async with turn.lock:                 # events arrive concurrently: "end" must wait for a send still in flight
            if turn.done.is_set():
                return                        # it ended while this event waited for the lock
            sfx_emoji = bool(getattr(self.service, "cfg", {}).get("sfx_emoji"))
            tags = sound_tags(event, data, sfx_emoji)
            if tags:
                log.info(f"turn {turn_id}: sound tags: {tags}")
            if event == "surface_done":
                if she_answers(data):
                    turn.answers.set()
                else:
                    log.info(f"turn {turn_id}: she chose not to answer (status: {str(data.get('status') or '')[:40]})")
            for text in replies_from(event, data, sfx_emoji):
                await self._deliver(turn, text, system=(event == "error"))
            if event == "end" and turn.lines:
                # Only a turn that ended well posts what it kept. One her brain dropped, or one that ended in
                # an error, is gone from her history: its quick line would be words of no turn of hers, and
                # protect() would mark whichever turn is her latest instead.
                await self._post_checked(turn)
            if event in TERMINAL_EVENTS or turn.halted:
                # A halted turn ends here and not inside the send: _turn waits on `done`, and the next message
                # must not reach the brain before this turn's speech_done has.
                if turn.protected and (event == "end" or turn.halted):
                    # What was delivered, in full or up to where the turn was halted: she may remember it now.
                    await self.service.brain.speech_done(turn_id)
                turn.done.set()
                if turn.proactive:
                    self.turns.pop(turn_id, None)
                how = event if event in TERMINAL_EVENTS else f"halted at {event}"
                log.info(f"turn {turn_id}: {how} · {turn.sent} message(s) to {turn.chat.label}")
                if turn.links:
                    log.info(f"turn {turn_id}: {turn.links} link(s) taken out of her words (a public place)")

    async def _typing_until_done(self, turn):
        async with turn.chat.typing():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(turn.done.wait(), TURN_TIMEOUT_S)
        # Given up, if it had not ended. An event of this turn may hold the lock, with a message on its way to
        # Discord: it finishes first, and so does an "end" already waiting behind it. Ending the turn outside
        # the lock let the next message reach the brain before this turn's protect(), and left a line that
        # was delivered never reported as said.
        async with turn.lock:
            if not turn.done.is_set():
                turn.halted = True
                if turn.protected:
                    await self.service.brain.speech_done(turn.turn_id)
                turn.done.set()         # a public turn that waited for it may go
                log.info(f"turn {turn.turn_id}: given up after {TURN_TIMEOUT_S}s · {turn.sent} message(s) "
                         f"to {turn.chat.label}")
            self.turns.pop(turn.turn_id, None)

    async def _deliver(self, turn, text, system=False):
        if turn.chat.public and system:
            # A brain error can carry internal text, and a public room is not where the owner reads it.
            log.info(f"turn {turn.turn_id}: not posted in a public place: {text[:300]}")
            return
        if turn.chat.public:
            # Before the split, so a link is seen whole. A message that was only a link is not sent. Mention
            # markup and links go together until neither is left: taking one out can put the other together.
            text, removed = public_text(text)
            turn.links += removed
            if not text:
                return
            if turn.chat.outbound is not None and turn.chat.outbound.checked:
                # Where the post check is on or never_say has entries, no line goes out on its own. A problem
                # can be split over her quick line and her real reply, so the lines are kept and looked at
                # together at the end.
                turn.lines.append(text)
                return
        await self._send(turn, text, system)

    async def _post_checked(self, turn):
        """The end of a turn in a checked public place: its lines are compared with never_say and put to the
        outbound advisor as one text, as they would be posted (after the mention markup and the links are out,
        before the split). They are posted in order if all of it passes, and none of them is posted otherwise."""
        lines, turn.lines = turn.lines, []
        if not await turn.chat.outbound.may_post("\n".join(lines)):
            return
        if turn.halted:
            # The turn was given up while the advisor was asked. Its answer comes too late for the room.
            log.info(f"turn {turn.turn_id}: given up before its check was answered; nothing of it is posted")
            return
        for line in lines:
            await self._send(turn, line)

    async def _send(self, turn, text, system=False):
        for piece in split_message(text, turn.chat.limit):
            if turn.halted:
                return
            if turn.chat.off:              # the rest of a line whose last message switched the place off
                turn.halted = True
                return
            try:
                await turn.chat.send(piece)
                turn.sent += 1
            except NotSent:
                # The chat sends nothing more of this turn, so the turn is over: on_event ends it once this
                # returns, so no typing indicator stays up and the next turn does not wait for the brain to
                # finish this one. It is not ended here: on_event has yet to report what was delivered.
                turn.halted = True
                return
            except Exception as error:
                # Nothing more of this turn is sent after a message that failed: a later line posted on its
                # own would be half of what she said.
                log.warning(f"turn {turn.turn_id}: could not send to {turn.chat.label}: {error}")
                turn.halted = True
                return
            if not system and not turn.protected:
                # Her first message is delivered: the turn stays in her history (the stage's TTS-start rule),
                # whatever becomes of the messages after it.
                turn.protected = True
                await self.service.brain.protect()


# ───────────────────────────── the bots ─────────────────────────────
class Bot:
    platform = ""

    def __init__(self, service):
        self.service = service
        self.applied = None             # (token, allowed) in effect, so a config save only restarts what changed
        self.allowed = set()
        self.task = None
        self.hinted = {}
        self.status = {"enabled": False, "connected": False, "name": "", "error": ""}

    def hint_due(self, user_id):
        now = time.monotonic()
        if now - self.hinted.get(user_id, -HINT_EVERY_S) < HINT_EVERY_S:
            return False
        self.hinted[user_id] = now
        return True

    def hint_text(self, user_id):
        return (f"I only answer people on my allow list. Your {TITLES[self.platform]} user ID is {user_id} — "
                f"add it on OpenAmika's Setup page (Text her) and say hi again.")

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task
            self.task = None
        self.status = {"enabled": False, "connected": False, "name": "", "error": ""}

    async def chat_from_ref(self, ref):
        return None

    def live(self):
        """The bot's status as the Setup page and the launcher's light read it."""
        return dict(self.status)


INTENT_MISSING = ("discord: the Message Content Intent is not granted to this bot, so listening is off and she "
                  "answers @mentions and DMs only. Turn it on: Developer Portal → your application → Bot → "
                  "Privileged Gateway Intents → Message Content Intent → Save Changes, then restart the messengers "
                  "service.")


def _person(user):
    return {"id": user.id, "handle": user.name, "name": re.sub(r"[\[\]\s]+", " ", user.display_name).strip(),
            "is_bot": bool(user.bot)}


class Outbound:
    """Her lines on their way into one public place, for one chat: what she is about to post there in one turn
    (her quick line and her real reply, as one text) is put to the outbound advisor, and the PostDecider of the
    place's caution says whether it is posted. The log line of a check carries the probability and the outcome,
    never her words or the message she answers.

    The advisor is sent at most POST_LINE_CHARS characters at a time, so a longer text is put to it whole in
    pieces that overlap by half (core.check_pieces), one after the other: a decision server that answers one
    question at a time must not time out on the second because it is busy with the first. She posts only if
    every piece is below the breakpoint, and a piece without an answer holds all of it back.

    Before any advisor, and with or without one, the text is compared with discord.listen.never_say by code
    (core.never_said): a turn that contains an entry is held back like one the post check holds back. The log
    names the entry by its position and never by its text.

    It also feeds the place's core.Trip, kept by the bot for each channel: a turn held back for its content
    counts against the account she was answering, and every message sent there counts for the place. Once
    that account is quiet there, or the place is off, nothing of this chat is posted any more."""

    def __init__(self, bot, channel_id, place, names, said, epoch):
        self.bot, self.channel_id, self.place, self.names, self.said = bot, channel_id, place, names, said
        self.epoch = epoch              # the run of the bot the message arrived in, and so this chat belongs to

    @property
    def off(self):
        """Nothing more of this chat is posted: its place is off, its account is quiet there, or the bot was
        stopped or started again since the message arrived. After that its rules (the place, the caution, who
        is muted) may be other ones, its counts are new ones, and its client is closed."""
        return (self.epoch != self.bot.epoch or bool(self.bot.tripped(self.channel_id))
                or self.bot.quiet(self.channel_id, self.said.author["id"]))

    @property
    def checked(self):
        """Her lines here are kept until her turn ends and looked at as one text before any is posted: the
        post check is on in this place, or never_say has entries."""
        return self.place.post_caution is not None or bool(self.place.listen.never_say)

    def sent(self):
        self.bot.sent(self.channel_id, self.place)

    async def may_post(self, line):
        if self.off:
            return False
        entry = never_said(line, self.place.listen.never_say)
        if entry:
            log.warning(f"discord: channel {self.channel_id}: a turn was held back for entry {entry} of "
                        "discord.listen.never_say")
            self.bot.held_back(self.channel_id, self.place, self.said.author)
            return False
        if self.place.post_caution is None:
            return True
        pieces = check_pieces(line, POST_LINE_CHARS)
        if not pieces:
            return True                 # only white space: there is nothing to post, and nothing to ask about
        name, decider = self.bot.listen.post_check.advisor, PostDecider(self.place.post_caution)
        started = time.monotonic()
        answers = []
        for piece in pieces:
            answers.append(await self._p_problem(piece))
            if self.off:
                # The bot was started again, the place went off or the account was made quiet while the
                # advisor was asked. The answer belongs to rules and counts that are gone: nothing is posted,
                # and nothing is written into the status or the counts that hold now.
                return False
        ms = (time.monotonic() - started) * 1000
        highest = max((p for p, _ in answers if p is not None), default=None)
        unanswered = [why for p, why in answers if p is None]
        problem = highest is not None and not decider.posts(highest)       # held back for its content
        if unanswered and not problem:
            of = f" for {len(unanswered)} of {len(pieces)} pieces" if len(pieces) > 1 else ""
            log.warning(f"discord: post check {name} got no answer{of} ({unanswered[0][:160]}) in {ms:.0f} ms; "
                        "held back")
            self.bot.advised("post check", f"{name} gave no answer ({unanswered[0][:80]}); her turns in checked "
                                           "public places are held back")
            return False
        self.bot.advised("post check", "")
        of = f" (the highest of {len(pieces)} pieces)" if len(pieces) > 1 else ""
        log.info(f"discord: post check {name}: P(problem) {highest:.2g}{of} in {ms:.0f} ms; decider at caution "
                 f"{decider.caution:.2f}: {'held back' if problem else 'posts'}")
        if problem:
            self.bot.held_back(self.channel_id, self.place, self.said.author)
        return not problem

    async def _p_problem(self, piece):
        """(P(problem) of one piece of her line, "") or (None, why there is no answer)."""
        try:
            p_problem = float(await self.bot.post_advisor(PostAsk(self.names, self.said, piece)))
        except Exception as error:
            return None, str(error) if isinstance(error, NoAdvice) else f"{type(error).__name__}: {error}"
        return (p_problem, "") if 0.0 <= p_problem <= 1.0 else (None, f"{p_problem} is not a probability")


class DiscordBot(Bot):
    platform = "discord"
    bot_turns = 3       # answers to bot accounts in a row, per channel, before a person must speak

    def __init__(self, service):
        super().__init__(service)
        self.client = None
        self.known = {}                 # allow-listed user id -> {id, handle, name}
        self.listen = ListenSettings()
        self.listening = False          # the gateway really sends her server messages that do not @mention her
        self.rooms = {}
        self.bot_streak, self.bot_streak_logged = {}, {}    # per channel: answers to bots since a person spoke
        self.decider = ChimeDecider(self.listen.chime)
        self.deciders = {}              # channel id -> the ChimeDecider of a place with chime overrides
        self.chime_locks = {}           # ChimeDecider -> the lock its check-and-record runs under
        self.person_turns = {}          # channel id -> the PersonTurns of a public place
        self.trips = {}                 # channel id -> the Trip of a public place she posted or was held back in
        self.orphans = set()            # threads with no known parent that she was made deaf in, each logged once
        self.epoch = 0                  # counts the stops: a public chat from before the last one is off
        self.advisor = never_chime
        self.post_advisor = never_a_problem
        self.clock = time.monotonic

    async def _people(self):
        """The allow-listed people (looked up once each). They are who she can call on, except in a place that
        hears every human, where she can call on nobody."""
        for user_id in sorted(self.allowed - set(self.known)):
            try:
                user = self.client.get_user(user_id) or await self.client.fetch_user(user_id)
            except Exception as error:
                log.warning(f"discord: could not look up {user_id}: {error}")
                continue
            self.known[user_id] = _person(user)
        return [self.known[user_id] for user_id in sorted(self.allowed) if user_id in self.known]

    async def start(self, token, allowed):
        await self.stop()
        self.allowed = set(allowed)
        self.listen = listen_settings(self.service.cfg["discord"].get("listen"))
        self.rooms, self.decider, self.deciders, self.chime_locks = {}, ChimeDecider(self.listen.chime), {}, {}
        self.person_turns = {}
        self.trips = {}                 # a start is what switches a place that switched itself off back on
        self.bot_streak, self.bot_streak_logged = {}, {}
        if self.listen.places or self.listen.servers:
            only = sum(1 for server in self.listen.servers.values() if server.get("only_places"))
            log.info(f"discord: {len(self.listen.places)} place(s) with their own rules; deaf outside her places "
                     f"on {only} server(s)")
        if (any(place.get("hear") == "humans" for place in self.listen.places.values())
                and not str(self.service.cfg["discord"].get("owner") or "")):
            log.warning("discord: a place hears every human, but discord.owner is not set, so nobody is the owner "
                        "there: his turns do not go first, they count against per_person, and her note tells her "
                        "he is someone else. Set discord.owner to his Discord user id, digits only, in "
                        "config/messengers.json.")
        tools = (tools_enabled(TOOLS_PATH)
                 if any(place.get("hear") == "humans" for place in self.listen.places.values()) else [])
        if tools:
            # The brain reads each turn's origin (Chat.origin): a public place is not his company.
            log.info(f"discord: a place hears every human, and config/tools.json has her tools on "
                     f"({', '.join(tools[:10])}). Her brain keeps them out of every turn in a public place, his "
                     "own there too: no tools block, and nothing said there sets a helper going.")
        build = CHIME_ADVISORS.get(self.listen.chime.advisor)
        self.status = {"enabled": True, "connected": False, "name": "", "error": "", "listen": "off", "tripped": {},
                       "advisors": {}}
        if build is None:
            log.warning(f"discord: no chime-in advisor named {self.listen.chime.advisor!r}; she does not chime in")
            self.advised("chime-in", f"no advisor named {self.listen.chime.advisor!r}; she does not chime in")
            build = CHIME_ADVISORS["never"]
        self.advisor = build(self.listen.chime.advisor_settings)
        build = POST_ADVISORS.get(self.listen.post_check.advisor)
        if build is None:
            log.warning(f"discord: no outbound advisor named {self.listen.post_check.advisor!r}; her lines in a "
                        "public place are held back until discord.listen.post_check.advisor is fixed")
            self.advised("post check", f"no advisor named {self.listen.post_check.advisor!r}; her turns in "
                                       "checked public places are held back")
            self.post_advisor = no_post_advisor(self.listen.post_check.advisor)
        else:
            self.post_advisor = build(self.listen.post_check.advisor_settings)
        if discord is None:
            self.status["error"] = "discord.py is not installed in the speech python (pip install discord.py)"
            return
        self._connect(self.listen.enabled)
        self.task = asyncio.create_task(self._run(token))

    def _connect(self, listening):
        intents = discord.Intents.default()      # DMs and @mentions carry their text without the privileged intent
        intents.message_content = listening
        client = discord.Client(intents=intents)
        self.client, self.listening = client, listening
        if listening:
            self.status["listen"] = "on"

        @client.event
        async def on_ready():
            self.status.update(connected=True, name=f"@{client.user.name}", error="")
            log.info(f"discord: online as @{client.user.name} ({client.user.id})"
                     f"{' · listening in server channels' if self.listening else ''}")

        @client.event
        async def on_message(message):
            try:
                await self._on_message(message)
            except Exception as error:
                log.warning(f"discord: message handling failed: {error}")

        return client

    async def _run(self, token):
        try:
            try:
                await self.client.start(token)
            except discord.PrivilegedIntentsRequired:
                if not self.listening:
                    raise
                log.warning(INTENT_MISSING)
                with contextlib.suppress(Exception):
                    await self.client.close()
                self.status["listen"] = "mention-only: the Message Content Intent is not granted"
                await self._connect(False).start(token)
        except asyncio.CancelledError:
            raise
        except discord.LoginFailure:
            self.status.update(connected=False, error="token rejected by Discord — reset it in the Developer Portal")
        except discord.PrivilegedIntentsRequired:
            self.status.update(connected=False, error="Discord refused the intents (none privileged are asked for)")
        except Exception as error:
            self.status.update(connected=False, error=f"{type(error).__name__}: {str(error)[:120]}")
        log.info(f"discord: stopped{(' — ' + self.status['error']) if self.status['error'] else ''}")

    async def stop(self):
        self.epoch += 1
        client, self.client = self.client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()
        await super().stop()

    def _moved_on(self, epoch, message):
        """What _on_message read before an await holds no longer: the bot was stopped or started again since
        `epoch` (other rules, new counts, a closed client), the channel switched itself off, or the account was
        made quiet there. Asked again after each await, before the message costs or starts anything more."""
        return (epoch != self.epoch or self.client is None or bool(self.tripped(message.channel.id))
                or self.quiet(message.channel.id, message.author.id))

    async def _on_message(self, message):
        if self.client is None or message.author.id == getattr(self.client.user, "id", None):
            return
        epoch = self.epoch
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return                      # a join, a pin, a boost, a "started a thread" notice: nobody said it
        place = self._place(message.channel, message.guild)
        if place.deaf or message.author.id in place.muted or self.quiet(message.channel.id, message.author.id):
            return
        # A webhook posts for a bridge or another program. Its author does not always carry the bot flag.
        if (message.author.bot or message.webhook_id is not None) and place.public and not self._bot_speaks(message, place):
            self._background(message, place)        # where every human is heard, bots do not address bots
            return
        if message.webhook_id is not None:
            return                      # elsewhere it is ignored, like a bot that is not on the allow list
        if message.author.bot:
            # Other companions are bot accounts. The allow list decides who she hears, bot or person;
            # a bot that is not on it is ignored without the "ask the owner" hint a person gets.
            if message.author.id not in self.allowed and not place.public:
                return                  # in a public place it came through _bot_speaks: no list there
            bot_turns = place.bot_turns or self.bot_turns
            if self.bot_streak.get(message.channel.id, 0) >= bot_turns:
                if not self.bot_streak_logged.get(message.channel.id):
                    self.bot_streak_logged[message.channel.id] = True
                    log.info(f"discord: {bot_turns} answers to bots in a row with no person speaking; "
                             "quiet toward bots here until a person speaks")
                return
        else:
            self.bot_streak.pop(message.channel.id, None)
            self.bot_streak_logged.pop(message.channel.id, None)
        me, in_server = self.client.user, message.guild is not None
        mentioned = me in message.mentions
        if in_server and not mentioned and not self.listening:
            return
        if message.author.id not in self.allowed and not place.public:
            if (mentioned or not in_server) and self.hint_due(message.author.id):
                await message.channel.send(self.hint_text(message.author.id))
            return
        text = self._text(message)
        if not text:
            return
        if place.max_chars:
            text = clipped(text, place.max_chars)
        people = await self._people()
        if self._moved_on(epoch, message):
            return
        if in_server:
            chat, text = await self._server_turn(message, text, people, mentioned, place, epoch)
            if chat is None:
                return
            if self._moved_on(epoch, message):
                chat.unanswered()
                return
        else:
            owner = str(self.service.cfg["discord"].get("owner") or "")
            # An account the allow-list lookup could not resolve is still that account, never him by default.
            sender = next((dict(p) for p in people if p["id"] == message.author.id), None) or _person(message.author)
            sender["owner"] = str(message.author.id) == owner
            if not sender["owner"]:
                text = f"{sender_tag('discord', sender)} {text}"
            chat = DiscordChat(message.channel, f"Discord DM with @{message.author.name}", sender, [], dm=True,
                               # no discord.owner: a bot allowed for one account only is his; with more
                               # than one, nobody's DM is taken to be his
                               owner_set=bool(owner) or len(self.allowed) > 1)
        if message.author.bot:
            self.bot_streak[message.channel.id] = self.bot_streak.get(message.channel.id, 0) + 1
        if chat.his():                  # a line she starts herself is for him: never strangers, never a guest
            await self.service.remember_chat(chat)
            if epoch != self.epoch:     # its channel belongs to a client that is closed: no answer could be sent
                log.info(f"{chat.label}: the bot was started again before this message became a turn; not answered")
                return
        await self.service.outbox.put(chat, text, "discord")

    def _place(self, channel, guild):
        """The rules of a channel. A DM is no place: the allow list, as ever."""
        if guild is None:
            return Place(self.listen)
        parent_id = getattr(channel, "parent_id", None)                 # a thread's
        place = place_for(self.listen, channel.id, guild.id, parent_id)
        if not place.listed and not place.deaf and parent_id is None and self._parent_unknown(channel, guild):
            if channel.id not in self.orphans:
                self.orphans.add(channel.id)
                log.info(f"discord: channel {channel.id} is a thread whose parent is not known yet, on a server "
                         "that may have a public place; she is deaf there until Discord says where it belongs")
            place = dataclasses.replace(place, deaf=True)
        return dataclasses.replace(place, deaf=True) if self.tripped(channel.id) else place

    def _parent_unknown(self, channel, guild):
        """The channel is a thread, or one Discord has told the bot nothing about yet, and it could belong to
        a public place of this server. A thread that was archived when the bot started is not in the cache, and
        the first message in it can arrive before Discord says what it is a thread of. The rules of an unlisted
        channel must not hold in it meanwhile: it may be inside a room that is open to everyone."""
        kinds = discord.ChannelType
        thread = getattr(channel, "type", kinds.text) in (kinds.public_thread, kinds.private_thread, kinds.news_thread)
        if not (thread or isinstance(channel, discord.PartialMessageable)):
            return False
        for channel_id, entry in self.listen.places.items():
            if entry.get("hear") == "humans":
                known = self.client.get_channel(int(channel_id))
                if getattr(getattr(known, "guild", None), "id", guild.id) == guild.id:
                    return True         # on this server, or not known to be on another
        return False

    def tripped(self, channel_id):
        """Why this channel switched itself off, "" while it is on."""
        trip = self.trips.get(channel_id)
        return trip.reason if trip is not None else ""

    def advised(self, what, problem):
        """What is wrong with an advisor ("chime-in", "post check") right now, for the status and the light;
        "" when it answered."""
        advisors = {key: why for key, why in self.status.get("advisors", {}).items() if key != what}
        self.status["advisors"] = {**advisors, what: problem} if problem else advisors

    def live(self):
        now = self.clock()
        quiet = {str(channel_id): trip.quiet_now(now) for channel_id, trip in self.trips.items()}
        return {**self.status, "quiet": {channel_id: count for channel_id, count in quiet.items() if count}}

    def quiet(self, channel_id, user_id):
        """This account is ignored in this channel for now: too many turns answering it were held back."""
        trip = self.trips.get(channel_id)
        return trip is not None and trip.is_quiet(user_id, self.clock())

    def sent(self, channel_id, place):
        """One more message of hers was sent in a public place."""
        if place.trip is None:
            return
        trip = self.trips.setdefault(channel_id, Trip(place.trip))
        if trip.sent(self.clock()):
            self._switched_off(channel_id, trip)

    def held_back(self, channel_id, place, author):
        """One more turn was held back for its content in a public place, answering `author`. It counts
        against that account, never against the owner. An account made quiet is said once, here."""
        if place.trip is None or str(author["id"]) == str(self.service.cfg["discord"].get("owner") or ""):
            return
        trip = self.trips.setdefault(channel_id, Trip(place.trip))
        outcome = trip.held_back(author["id"], self.clock())
        if outcome:
            settings = trip.settings
            log.warning(f"discord: channel {channel_id}: {settings.held} turn(s) answering @{author['handle']} were "
                        f"held back within {settings.window_s:.0f} s; that account is ignored there for "
                        f"{settings.quiet_s:.0f} s, like a muted one")
        if outcome == "off":
            self._switched_off(channel_id, trip)

    def _switched_off(self, channel_id, trip):
        """A public place switched itself off. It is said once, here, and the status shows the channel."""
        self.status["tripped"] = {**self.status.get("tripped", {}), str(channel_id): trip.reason}
        log.warning(f"discord: channel {channel_id} switched itself off: {trip.reason}. She is deaf there until "
                    "it is switched back on by hand: restart the messengers service, or change discord.listen in "
                    "config/messengers.json or through POST /api/config. The Setup page does not do it.")

    def _text(self, message):
        """The message's words as she reads them: her own @ cut out of a server message, anyone else's as
        @handle."""
        text = message.content or ""
        if message.guild is not None:
            text = re.sub(rf"<@!?{self.client.user.id}>", " ", text)
        for person in message.mentions:         # anyone else named in it reads as @handle, not <@123>
            text = re.sub(rf"<@!?{person.id}>", f"@{person.name}", text)
        return incoming_text(text)

    def _said(self, message, text, sender, mentioned=False):
        me = self.client.user
        replied = getattr(getattr(message, "reference", None), "resolved", None)
        replied_author = getattr(replied, "author", None)
        others = tuple({u.id: _person(u) for u in (*message.mentions, replied_author)
                        if u is not None and u.id != me.id}.values())
        return Said(sender, text, self.clock(), mentions_her=mentioned,
                    replies_to_her=getattr(replied_author, "id", None) == me.id, to_others=bool(others), others=others)

    def _bot_speaks(self, message, place):
        """A bot account that may start a turn in a public place: the place says `answer_bots`, and the bot
        @mentions her, replies to her, or names her as a person may there (_wake_names). Companions rarely
        @mention each other: they write a name. No allow list, as for a person there: a companion in the room is one
        more stranger, and being on the list would also let it DM her. A webhook never does, since anyone with
        the hook can post under any name. Everything else of the place still holds for its turn: the per-person
        cap, the post check, no ping, and at most `bot_turns` answers to bots in a row there."""
        if not place.answer_bots or message.webhook_id is not None:
            return False
        me = self.client.user
        replied = getattr(getattr(message, "reference", None), "resolved", None)
        return (me in message.mentions or getattr(getattr(replied, "author", None), "id", None) == me.id
                or names_her(message.content or "", self._wake_names(message, place)))

    def _wake_names(self, message, place):
        """The names that make a message hers to answer in this place: all of them where the place has
        `name_wake`. Without it none for a person, and for a bot in a public place her account's username
        only, a word nobody writes by accident."""
        if place.name_wake:
            return self._names(message)
        return (self.client.user.name,) if place.public and message.author.bot else ()

    def _background(self, message, place):
        """A bot account's or a webhook's message in a place that hears every human: never a turn and never a
        question for the chime-in advisor, only a line of the room, so she knows what a companion said when a person next
        speaks to her. Like a person's overheard line, one that addresses someone else ends her conversation.
        One account holds only a few of the room's lines at a time (Room.record_bot)."""
        text = self._text(message) if self.listening else ""
        if text:
            room = self.rooms.setdefault(message.channel.id, Room(place.listen))
            room.record_bot(self._said(message, text, _person(message.author)))

    def _decider(self, channel_id, place):
        """Her chime-in pacing where this was said: a place with chime overrides keeps its own cooldown and
        hourly count, every other channel shares one."""
        if not place.own_chime:
            return self.decider
        return self.deciders.setdefault(channel_id, ChimeDecider(place.listen.chime))

    async def _server_turn(self, message, text, people, mentioned, place, epoch):
        """(chat, tagged text) for a server message she answers, (None, text) for one she only overhears.
        Every speaker is tagged the same way, him included; the context says once which handle is his.
        epoch: the run of the bot the message arrived in."""
        sender = next((dict(p) for p in people if p["id"] == message.author.id), None) or _person(message.author)
        said = self._said(message, text, sender, mentioned)
        owner_id = str(self.service.cfg["discord"].get("owner") or "")
        where = f"#{getattr(message.channel, 'name', message.channel.id)}"
        label, outbox = f"Discord {where} with @{message.author.name}", self.service.outbox
        yields = place.public and str(sender["id"]) != owner_id
        heard, lines, spoke = Heard.ADDRESSED, (), None
        if self.listening:
            room = self.rooms.setdefault(message.channel.id, Room(place.listen))
            names, decider = self._names(message), self._decider(message.channel.id, place)
            lines = room.transcript()
            heard = room.classify(said, self._wake_names(message, place))
        turns = None                       # the count of this account's turns here, where a cap holds for it
        if place.per_person is not None and str(sender["id"]) != owner_id:
            turns = self.person_turns.setdefault(message.channel.id, PersonTurns(place.per_person))
        # First whether her line of public turns has room: a message that would not be queued must cost
        # nothing, or a raid that has filled the line gets a slot, a log line and a question to the advisor
        # out of every further message.
        full = heard.answered and not outbox.has_room(yields)
        if full:
            outbox.refused(label)
        over = full or (heard.answered and not self._may_start(turns, said, where))
        if over:
            heard = Heard.OVERHEARD        # not a turn, and not a question for the chime-in advisor either
        if self.listening:
            # An account at its cap is not put to the advisor either: that is a model call too. A turn she
            # chimes in on counts against the account she answers.
            if heard is Heard.OVERHEARD and not over and decider.open(said.at):
                # Messages are handled concurrently and the advisor takes a while to answer. Under the lock
                # of this decider the pacing is checked again and recorded in one piece, so several messages
                # that arrive together cannot all find the cooldown open.
                async with self.chime_locks.setdefault(decider, asyncio.Lock()):
                    if (decider.open(said.at)
                            and not (turns is not None and turns.at_cap(sender["id"], said.at))
                            and outbox.has_room(yields)
                            and await self._chime(ChimeAsk(names, lines, said), decider)
                            # the advisor took a while: a turn that would be dropped uses up no chime-in
                            and not self._moved_on(epoch, message)
                            and self._may_start(turns, said, where)):
                        decider.record(said.at)
                        heard = Heard.CHIMING_IN
            if over:
                room.record_refused(said)
            else:
                room.record(said, heard)

            def spoke():
                room.spoke(sender["id"], self.clock())
        if not heard.answered:
            return None, text

        def dropped():                  # the turn counted against this account when it started
            if turns is not None:
                turns.give_back(sender["id"], said.at)

        # He is who discord.owner says, by id, also when he is not on the allow list or could not be looked
        # up: then his record is the sender's when he is the one speaking, and in a public place, where her
        # note needs nothing but his id, the id alone.
        owner = (next((p for p in people if str(p["id"]) == owner_id), None)
                 or (sender if str(sender["id"]) == owner_id else None)
                 or ({"id": owner_id} if place.public and owner_id else None))
        if place.public:
            people = []         # nobody to call on: a stranger could have her ping whoever is in the room
        log.info(f"discord {where}{place.note}: {heard.value} · @{sender['handle']}")
        chat = DiscordChat(message.channel, label, sender, people,
                           owner=owner, heard=lines, spoke=spoke,
                           addressed=("mention" if mentioned else "reply" if said.replies_to_her
                                      else "name" if names_her(text, self._wake_names(message, place)) else ""),
                           names=self._names(message) if place.public and place.name_wake else (),
                           # In a public place Discord must refuse the reply when the message is gone. Elsewhere
                           # it may post the answer without the reference.
                           reply_to=(message.to_reference(fail_if_not_exists=place.public) if place.reply_to
                                     else None),
                           # He goes first here too, but his turn goes stale like anyone's: a late answer
                           # lands in a room that has moved on, whoever asked.
                           public=place.public, yields=yields,
                           max_wait_s=place.max_wait_s, dropped=dropped,
                           outbound=(Outbound(self, message.channel.id, place, self._names(message), said, epoch)
                                     if place.public else None))
        return chat, f"{sender_tag('discord', sender)} {text}"

    def _may_start(self, turns, said, where):
        """This account may start a turn now, and the turn is counted (Place.per_person; turns is None where no
        cap holds). When it may not, its message is only overheard. The first refusal of an account is
        logged, and then nothing until that account could start a turn again. A room with no room for one
        more account is logged once too."""
        if turns is None:
            return True
        allowed, say = turns.take(said.author["id"], said.at)
        if say == "cap":
            log.info(f"discord {where}: @{said.author['handle']} has started {turns.cap.turns} turn(s) within "
                     f"{turns.cap.window_s:.0f} s; only overheard until one of them is that old")
        elif say == "full":
            log.info(f"discord {where}: {len(turns.times)} accounts have started a turn within "
                     f"{turns.cap.window_s:.0f} s, as many as are counted; an account that has not is only "
                     "overheard until one of them is that old")
        return allowed

    def _names(self, message):
        me, member = self.client.user, getattr(message.guild, "me", None)
        names = (me.name, getattr(me, "display_name", ""), getattr(member, "display_name", "")) + self.listen.nicknames
        return tuple(dict.fromkeys(n for n in names if n))

    async def _chime(self, ask, decider):
        started = time.monotonic()
        try:
            p_yes = float(await self.advisor(ask))
        except Exception as error:
            log.warning(f"discord: the chime-in advisor failed, P(YES) 0: {error}")
            p_yes = 0.0
        ms = (time.monotonic() - started) * 1000
        eagerness = decider.eagerness_for(ask.said)
        join = decider.joins(p_yes, ask.said)
        log.info(f"discord: chime-in advisor {self.listen.chime.advisor}: P(YES) {p_yes:.2g} in {ms:.0f} ms;"
                 f" decider at eagerness {eagerness:.2f}: {'joins' if join else 'stays quiet'}")
        return join

    async def chat_from_ref(self, ref):
        if self.client is None or not self.status.get("connected"):
            return None
        channel = self.client.get_channel(int(ref["chat_id"]))
        if channel is None:
            channel = await self.client.fetch_channel(int(ref["chat_id"]))
        guild = getattr(channel, "guild", None)
        place = self._place(channel, guild)
        owner = str(self.service.cfg["discord"].get("owner") or "")
        recipient = getattr(channel, "recipient", None)
        if guild is None and owner and (recipient is None or str(recipient.id) != owner):
            log.info(f"discord: her last chat ({ref.get('label') or channel.id}) is a DM with someone who is not "
                     "discord.owner; a line she starts herself is not sent there")
            return None
        if not ref.get("his"):
            # Saved before chats said whose company they are: it could be a guest's DM. His next message
            # saves his own chat again.
            log.info(f"discord: her last chat ({ref.get('label') or channel.id}) does not say it is his; a line "
                     "she starts herself is not sent there until he writes to her again")
            return None
        if place.public or place.deaf:
            # The channel she last talked in has become a public place, or one she is deaf in, since. A line
            # she starts herself (a reflection, a helper's result meant for him) does not go there.
            log.info(f"discord: her last chat ({ref.get('label') or channel.id}) is now "
                     f"{'a public place' if place.public else 'a channel she is deaf in'}; a line she starts "
                     "herself is not sent there")
            return None
        return DiscordChat(channel, ref.get("label") or "Discord", None,
                           await self._people() if guild is not None else [])


class TelegramBot(Bot):
    """The Bot API over plain HTTPS: long-polling getUpdates, sendMessage, sendChatAction. No library."""
    platform = "telegram"

    def __init__(self, service):
        super().__init__(service)
        self.token = ""
        self.session = None

    async def api(self, method, **params):
        if self.session is None:
            raise RuntimeError("Telegram bot is not running")
        url = TELEGRAM_API.format(token=self.token, method=method)
        async with self.session.post(url, json={k: v for k, v in params.items() if v is not None}) as response:
            return await response.json(content_type=None)

    async def start(self, token, allowed):
        await self.stop()
        self.token, self.allowed = token, set(allowed)
        self.status = {"enabled": True, "connected": False, "name": "", "error": ""}
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=75))
        self.task = asyncio.create_task(self._run())

    async def stop(self):
        await super().stop()
        session, self.session = self.session, None
        if session is not None:
            with contextlib.suppress(Exception):
                await session.close()

    async def _run(self):
        offset = None
        try:
            while True:                       # Telegram unreachable (no network yet, a blocked host): keep trying
                try:
                    me = await self.api("getMe")
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self.status.update(connected=False, error=f"Telegram unreachable: {str(error)[:100]}")
                    await asyncio.sleep(15)
                    continue
                if me.get("ok"):
                    break
                if me.get("error_code") == 401:
                    self.status.update(error="token rejected by Telegram — get a new one from @BotFather")
                    return
                self.status.update(connected=False, error=f"Telegram: {me.get('description') or me}")
                await asyncio.sleep(15)
            self.status.update(connected=True, name=f"@{me['result'].get('username') or 'bot'}", error="")
            log.info(f"telegram: online as {self.status['name']}")
            while True:
                try:
                    batch = await self.api("getUpdates", offset=offset, timeout=50, allowed_updates=["message"])
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self.status.update(connected=False, error=f"Telegram unreachable: {str(error)[:100]}")
                    await asyncio.sleep(5)
                    continue
                if not batch.get("ok"):
                    code = batch.get("error_code")
                    self.status.update(connected=False, error=(
                        "another program is polling this bot token (409) — stop it or make a new bot" if code == 409
                        else f"Telegram: {batch.get('description') or batch}"))
                    await asyncio.sleep(10)
                    continue
                self.status.update(connected=True, error="")
                for update in batch.get("result") or []:
                    offset = int(update.get("update_id", 0)) + 1
                    try:
                        await self._on_update(update)
                    except Exception as error:
                        log.warning(f"telegram: update handling failed: {error}")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.status.update(connected=False, error=f"{type(error).__name__}: {str(error)[:120]}")
        log.info(f"telegram: stopped{(' — ' + self.status['error']) if self.status['error'] else ''}")

    async def _on_update(self, update):
        message = update.get("message") or {}
        text, sender, chat = message.get("text"), message.get("from") or {}, message.get("chat") or {}
        if not text or sender.get("is_bot") or chat.get("id") is None:
            return
        user_id, chat_id = int(sender.get("id") or 0), int(chat["id"])
        command = text.strip().split()[0].lower() if text.strip().startswith("/") else ""
        if user_id not in self.allowed:
            if command in ("/start", "/id") or self.hint_due(user_id):
                await self.api("sendMessage", chat_id=chat_id, text=self.hint_text(user_id))
            return
        if command == "/id":
            await self.api("sendMessage", chat_id=chat_id, text=f"Your Telegram user ID is {user_id}.")
            return
        if command == "/start":
            await self.api("sendMessage", chat_id=chat_id, text="Hi — text me anything.")
            return
        text = incoming_text(text)
        if not text:
            return
        name = sender.get("username") or sender.get("first_name") or str(user_id)
        label = f"Telegram {'chat' if chat.get('type') == 'private' else chat.get('type', 'group')} with @{name}"
        chat_obj = TelegramChat(self, chat_id, label)
        await self.service.remember_chat(chat_obj)
        await self.service.outbox.put(chat_obj, text, "telegram")

    async def chat_from_ref(self, ref):
        if self.session is None or not self.status.get("connected"):
            return None
        return TelegramChat(self, int(ref["chat_id"]), ref.get("label") or "Telegram")


# ───────────────────────────── the service ─────────────────────────────
class Service:
    def __init__(self):
        self.cfg = load_config()
        self.cfg_stamp = self._stamp()
        self.brain = BrainLink(self)
        self.outbox = Outbox(self)
        self.bots = {"discord": DiscordBot(self), "telegram": TelegramBot(self)}

    @staticmethod
    def _stamp():
        try:
            return CONFIG_PATH.stat().st_mtime_ns
        except OSError:
            return None

    async def apply(self):
        """Start, stop or restart each bot so it matches the config (only what changed is touched)."""
        for platform, bot in self.bots.items():
            block = self.cfg[platform]
            want = ((block["token"], tuple(block["allowed_users"]), json.dumps(block.get("listen"), sort_keys=True))
                    if block["enabled"] and block["token"] else None)
            if want == bot.applied:
                continue
            bot.applied = want
            if want:
                log.info(f"{platform}: starting ({len(want[1])} allowed user(s))")
                await bot.start(want[0], want[1])
            else:
                log.info(f"{platform}: off")
                await bot.stop()

    async def watch_config(self):
        """A config/messengers.json edited by hand is picked up within a few seconds."""
        while True:
            await asyncio.sleep(3)
            stamp = self._stamp()
            if stamp != self.cfg_stamp:
                self.cfg_stamp = stamp
                fresh = load_config()
                fresh["state"] = self.cfg["state"]       # the running service owns the state block
                self.cfg = fresh
                log.info("config: reloaded from disk")
                await self.apply()

    def save(self):
        save_config(self.cfg)
        self.cfg_stamp = self._stamp()

    async def remember_chat(self, chat):
        ref = chat.ref()
        if ref and self.cfg["state"].get("last_chat") != ref:
            self.cfg["state"]["last_chat"] = ref
            self.save()

    async def last_chat(self):
        ref = self.cfg["state"].get("last_chat")
        bot = self.bots.get((ref or {}).get("platform"))
        if not ref or bot is None:
            return None
        try:
            return await bot.chat_from_ref(ref)
        except Exception as error:
            log.warning(f"last chat ({ref.get('label')}) is not reachable: {error}")
            return None

    def bot_status(self):
        return {platform: bot.live() for platform, bot in self.bots.items()}

    def health(self):
        bots = self.bot_status()
        return {"app": APP, "component": "messengers", "ok": True, "brain": self.brain.connected,
                "bots": bots, "light": light(self.brain.connected, bots)}

    def status(self):
        return {"ok": True, **public_view(self.cfg), "live": self.bot_status(), "brain": self.brain.connected,
                "light": light(self.brain.connected, self.bot_status()),
                "discord_library": discord is not None, "config_path": str(CONFIG_PATH)}


LOCAL_NAMES = ("localhost", "127.0.0.1", "::1")     # this PC's own names: what the gateway and the launcher call


def local_name(host):
    """True when a request's Host header names this PC. A page from another site can make its own name lead to
    127.0.0.1 (DNS rebinding) and so reach this port, but the name it sends is still its own."""
    try:
        return bool(host) and urlsplit("//" + host).hostname in LOCAL_NAMES
    except ValueError:                  # a malformed name, such as "[::1"
        return False


@web.middleware
async def local_callers_only(request, handler):
    """Only programs on this PC call this API: the speech gateway (the Setup page's "Text her" card goes through it),
    the launcher's light and local scripts. None of them sends an Origin header, and a browser puts one on whatever a
    web page posts, so a request that carries one is refused, whichever site the page is on. A change also needs the
    gateway's action header and a JSON body, the brain's own rule (brain/f_controls.py): an HTML form can send
    neither, and request.json() alone would read a text/plain body as JSON."""
    def refused(status, error):
        return web.json_response({"ok": False, "error": error}, status=status)

    if not local_name(request.headers.get("Host")):         # not request.host: with no Host it gives this PC's name
        return refused(400, "This service answers only to this PC's own names (localhost, 127.0.0.1).")
    if "Origin" in request.headers:
        return refused(403, "Requests from web pages are refused: the Setup page goes through the speech gateway.")
    if request.method not in ("GET", "HEAD"):
        if request.headers.get("X-Build-F-Action") != "messengers":
            return refused(403, "Send the header X-Build-F-Action: messengers (docs/MESSENGERS.md).")
        if request.content_type != "application/json":
            return refused(415, "JSON is required (Content-Type: application/json).")
    return await handler(request)


def build_app(service: Service) -> web.Application:
    app = web.Application(client_max_size=64 * 1024, middlewares=[local_callers_only])

    async def health(_request):
        return web.json_response(service.health())

    async def status(_request):
        return web.json_response(service.status())

    async def config(request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON."}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "A JSON object is required."}, status=400)
        service.cfg = apply_update(service.cfg, body)
        service.save()
        await service.apply()
        await asyncio.sleep(1.5)            # long enough for a rejected token to show in the answer
        return web.json_response(service.status())

    async def text(request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON."}, status=400)
        message = incoming_text((body or {}).get("text") if isinstance(body, dict) else "")
        if not message:
            return web.json_response({"ok": False, "error": "text is required"}, status=400)
        chat = LocalChat()
        await service.outbox.put(chat, message, "local")
        with contextlib.suppress(asyncio.TimeoutError):          # queued behind other turns, then her own time
            await asyncio.wait_for(chat.finished.wait(), 2 * TURN_TIMEOUT_S)
        return web.json_response({"ok": True, "replies": chat.replies, "finished": chat.finished.is_set()})

    app.router.add_get("/health", health)
    app.router.add_get("/api/status", status)
    app.router.add_post("/api/config", config)
    app.router.add_post("/api/text", text)
    return app


async def main():
    service = Service()
    runner = web.AppRunner(build_app(service), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, HOST, PORT).start()
    log.info(f"messengers on http://{HOST}:{PORT} · brain {HANE_URL} · config {CONFIG_PATH}")
    tasks = [asyncio.create_task(service.outbox.run()), asyncio.create_task(service.watch_config())]
    await service.apply()
    await service.brain.start()
    try:
        await asyncio.gather(*tasks)
    finally:
        for bot in service.bots.values():
            await bot.stop()
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
