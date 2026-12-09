"""OpenAmika messengers — text her from Discord and Telegram.

One process, started by launch.py next to the speech gateway (python messengers/service.py). It holds one
Socket.IO link to the brain (its own sid, like a browser tab), a Discord bot and/or a Telegram bot from
config/messengers.json, and a small HTTP API on 127.0.0.1:5215 for the Setup page and the launcher's light:

  GET  /health             {app, ok, brain, bots, light}        the launcher reads `light` for its row
  GET  /api/status         the config (tokens masked) + live bot status  (Setup page, through the gateway)
  POST /api/config         save settings from the Setup page; bots start/stop/restart to match
  POST /api/text {text}    a local text channel: her replies to one message, as JSON (scripts, checks)

Text only: no TTS, no stage. A message from an allowed user becomes one brain turn; her quick line
(surface) and her real reply (deep) go out as plain messages, split to the platform's limit. The turn is
"protected" in the brain once her first message is delivered (what the first TTS audio does on stage).
Turns she starts herself (a reflection making her speak first, a helper's result) reach the chat she last
talked in. Her commands are serialized: one turn at a time, in the order the messages came.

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
import json
import logging
import os
import re
import sys
import time
import uuid
from pathlib import Path

import aiohttp
from aiohttp import web
import socketio

sys.path.insert(0, str(Path(__file__).resolve().parent))
from core import (CONFIG_PATH, LIMITS, TERMINAL_EVENTS, TITLES, ChimeAsk, ChimeDecider, Heard,  # noqa: E402
                  ListenSettings, Place, Room, Said, apply_update, discord_mentions, incoming_text, light,
                  listen_settings, load_config, place_for, present_people, public_view, replies_from, save_config,
                  sender_tag, she_answers, split_message, turn_context)
from advisors import CHIME_ADVISORS, never_chime  # noqa: E402

try:
    import discord
except ImportError:                 # the Setup page says so; Telegram still works
    discord = None

APP = "OpenAmika"
HANE_URL = os.getenv("HANE_URL", "http://127.0.0.1:5202")
HOST, PORT = "127.0.0.1", int(os.getenv("AMIKA_MESSENGERS_PORT", "5215"))
TURN_TIMEOUT_S = 150                # a deep reply with a tool phase can take a while; after this the chat is free
HINT_EVERY_S = 3600                 # how often an unknown sender is told their id
TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [messengers] %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("messengers")


# ───────────────────────────── chats: where her words go ─────────────────────────────
class Chat:
    platform = "local"

    def __init__(self, key, label):
        self.key, self.label = str(key), label
        self.limit = LIMITS.get(self.platform, 4000)
        self.sender, self.people = None, []    # who wrote the message this chat answers; who she may call on

    def ref(self):
        """What is saved as her last chat (enough to find it again after a restart)."""
        return {"platform": self.platform, "chat_id": self.key, "label": self.label}

    def context(self):
        return turn_context(self.platform, self.sender, self.people)

    async def send(self, text):
        raise NotImplementedError

    @contextlib.asynccontextmanager
    async def typing(self):
        yield

    def closed(self):
        """The turn that was sent from here is over (delivered, failed or timed out)."""


class DiscordChat(Chat):
    platform = "discord"

    def __init__(self, channel, label, sender=None, people=None, owner=None, heard=(), spoke=None, addressed="",
                 reply_to=None):
        super().__init__(channel.id, label)
        self.channel = channel
        self.sender, self.people = sender, people or []
        self.owner, self.heard, self.spoke, self.addressed = owner, heard, spoke, addressed
        self.reply_to = reply_to           # a reference to the message this turn answers, in a place with reply_to
        self.limit -= 100                  # a mention grows when it becomes <@id>

    def context(self):
        return turn_context(self.platform, self.sender, self.people, owner=self.owner, heard=self.heard,
                            addressed=self.addressed)

    async def send(self, text):
        text = discord_mentions(text, self.people)
        mentions = discord.AllowedMentions(everyone=False, roles=False, users=True)
        reply_to, self.reply_to = self.reply_to, None      # only her first message of the turn is the reply
        if reply_to is not None:
            # The reply pings the author of the message it answers: the code addresses the right person.
            try:
                await self.channel.send(text, allowed_mentions=mentions, reference=reply_to, mention_author=True)
            except discord.HTTPException as error:         # the message is gone, or its history is closed to her
                log.info(f"{self.label}: could not send as a reply ({str(error)[:80]}); sending it plain")
                reply_to = None
        if reply_to is None:
            await self.channel.send(text, allowed_mentions=mentions)
        if self.spoke is not None:
            self.spoke()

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

    async def send(self, text, turn_id, context, channel=""):
        # channel: the platform name — the brain picks her "on the phone" scene for text turns
        await self.sio.emit("message", {"text": text, "turn_id": turn_id, "context": context, "channel": channel})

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
        self.sent = 0


class Outbox:
    """Her text turns, one at a time: a message in → a brain turn → her messages out."""

    def __init__(self, service):
        self.service = service
        self.queue = asyncio.Queue()
        self.turns = {}

    async def put(self, chat, text, platform):
        await self.queue.put((chat, text, platform))

    async def run(self):
        while True:
            chat, text, platform = await self.queue.get()
            try:
                await self._turn(chat, text, platform)
            except Exception as error:
                log.exception(f"turn failed: {error}")

    async def _turn(self, chat, text, platform):
        brain = self.service.brain
        if not brain.connected:
            with contextlib.suppress(Exception):
                await chat.send("⚠ OpenAmika: her brain is not connected right now — try again in a moment.")
            chat.closed()
            return
        turn = Turn(f"msg-{uuid.uuid4().hex[:12]}", chat)
        self.turns[turn.turn_id] = turn
        log.info(f"{chat.label} → her: {text[:80]!r}")
        # "typing…" waits for her answer to begin. Shown from the start, it was up for every message she then
        # chose not to answer, and a room read that as being ignored.
        typing = asyncio.create_task(self._typing_once_she_answers(turn))
        try:
            await brain.send(text, turn.turn_id, chat.context(), channel=platform)
            try:
                await asyncio.wait_for(turn.done.wait(), TURN_TIMEOUT_S)
            except asyncio.TimeoutError:
                log.warning(f"turn {turn.turn_id}: no end after {TURN_TIMEOUT_S}s")
        finally:
            typing.cancel()             # over or given up: the indicator goes now, before any wait for the lock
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
            if event == "surface_done":
                if she_answers(data):
                    turn.answers.set()
                else:
                    log.info(f"turn {turn_id}: she chose not to answer (status: {str(data.get('status') or '')[:40]})")
            for text in replies_from(event, data):
                await self._deliver(turn, text, system=(event == "error"))
            if event in TERMINAL_EVENTS:
                if event == "end" and turn.protected:
                    await self.service.brain.speech_done(turn_id)     # delivered in full: she may remember it now
                turn.done.set()
                if turn.proactive:
                    self.turns.pop(turn_id, None)
                log.info(f"turn {turn_id}: {event} · {turn.sent} message(s) to {turn.chat.label}")

    async def _typing_until_done(self, turn):
        async with turn.chat.typing():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(turn.done.wait(), TURN_TIMEOUT_S)
        self.turns.pop(turn.turn_id, None)

    async def _deliver(self, turn, text, system=False):
        for piece in split_message(text, turn.chat.limit):
            try:
                await turn.chat.send(piece)
                turn.sent += 1
            except Exception as error:
                log.warning(f"turn {turn.turn_id}: could not send to {turn.chat.label}: {error}")
                return
        if not system and not turn.protected:
            turn.protected = True          # delivered: the turn stays in her history (the stage's TTS-start rule)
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


INTENT_MISSING = ("discord: the Message Content Intent is not granted to this bot, so listening is off and she "
                  "answers @mentions and DMs only. Turn it on: Developer Portal → your application → Bot → "
                  "Privileged Gateway Intents → Message Content Intent → Save Changes, then restart the messengers "
                  "service.")


def _person(user):
    return {"id": user.id, "handle": user.name, "name": re.sub(r"[\[\]\s]+", " ", user.display_name).strip(),
            "is_bot": bool(user.bot)}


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
        self.advisor = never_chime
        self.clock = time.monotonic

    async def _people(self):
        """The allow-listed people (looked up once each). They are who she can call on, except in a place that
        hears every human, where it is whoever is in the room (core.present_people)."""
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
        self.rooms, self.decider, self.deciders = {}, ChimeDecider(self.listen.chime), {}
        self.bot_streak, self.bot_streak_logged = {}, {}
        if self.listen.places or self.listen.servers:
            only = sum(1 for server in self.listen.servers.values() if server.get("only_places"))
            log.info(f"discord: {len(self.listen.places)} place(s) with their own rules; deaf outside her places "
                     f"on {only} server(s)")
        build = CHIME_ADVISORS.get(self.listen.chime.advisor)
        if build is None:
            log.warning(f"discord: no chime-in advisor named {self.listen.chime.advisor!r}; she does not chime in")
            build = CHIME_ADVISORS["never"]
        self.advisor = build(self.listen.chime.advisor_settings)
        self.status = {"enabled": True, "connected": False, "name": "", "error": "", "listen": "off"}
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
        client, self.client = self.client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()
        await super().stop()

    async def _on_message(self, message):
        if self.client is None or message.author.id == getattr(self.client.user, "id", None):
            return
        place = self._place(message)
        if place.deaf:
            return
        if message.author.bot and place.hear == "humans":
            self._background(message, place)        # where every human is heard, bots do not address bots
            return
        if message.author.bot:
            # Other companions are bot accounts. The allow list decides who she hears, bot or person;
            # a bot that is not on it is ignored without the "ask the owner" hint a person gets.
            if message.author.id not in self.allowed:
                return
            if self.bot_streak.get(message.channel.id, 0) >= self.bot_turns:
                if not self.bot_streak_logged.get(message.channel.id):
                    self.bot_streak_logged[message.channel.id] = True
                    log.info(f"discord: {self.bot_turns} answers to bots in a row with no person speaking; "
                             "quiet toward bots here until a person speaks")
                return
        else:
            self.bot_streak.pop(message.channel.id, None)
            self.bot_streak_logged.pop(message.channel.id, None)
        me, in_server = self.client.user, message.guild is not None
        mentioned = me in message.mentions
        if in_server and not mentioned and not self.listening:
            return
        if message.author.id not in self.allowed and place.hear != "humans":
            if (mentioned or not in_server) and self.hint_due(message.author.id):
                await message.channel.send(self.hint_text(message.author.id))
            return
        text = self._text(message)
        if not text:
            return
        people = await self._people()
        if in_server:
            chat, text = await self._server_turn(message, text, people, mentioned, place)
            if chat is None:
                return
        else:
            owner = str(self.service.cfg["discord"].get("owner") or "")
            sender = next((dict(p) for p in people if p["id"] == message.author.id), None)
            if sender is not None:
                sender["owner"] = str(message.author.id) == owner
                if not sender["owner"]:
                    text = f"{sender_tag('discord', sender)} {text}"
            chat = DiscordChat(message.channel, f"Discord DM with @{message.author.name}", sender, [])
        if message.author.bot:
            self.bot_streak[message.channel.id] = self.bot_streak.get(message.channel.id, 0) + 1
        await self.service.remember_chat(chat)
        await self.service.outbox.put(chat, text, "discord")

    def _place(self, message):
        """The rules where this message was written. A DM is no place: the allow list, as ever."""
        if message.guild is None:
            return Place(self.listen)
        return place_for(self.listen, message.channel.id, message.guild.id)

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

    def _background(self, message, place):
        """A bot account's message in a place that hears every human: never a turn and never a question for
        the chime-in advisor, only a line of the room, so she knows what a companion said when a person next
        speaks to her. Like a person's overheard line, one that addresses someone else ends her conversation."""
        text = self._text(message) if self.listening else ""
        if text:
            room = self.rooms.setdefault(message.channel.id, Room(place.listen))
            room.record(self._said(message, text, _person(message.author)), Heard.OVERHEARD)

    def _decider(self, channel_id, place):
        """Her chime-in pacing where this was said: a place with chime overrides keeps its own cooldown and
        hourly count, every other channel shares one."""
        if not place.own_chime:
            return self.decider
        return self.deciders.setdefault(channel_id, ChimeDecider(place.listen.chime))

    async def _server_turn(self, message, text, people, mentioned, place):
        """(chat, tagged text) for a server message she answers, (None, text) for one she only overhears.
        Every speaker is tagged the same way, him included; the context says once which handle is his."""
        sender = next((dict(p) for p in people if p["id"] == message.author.id), None) or _person(message.author)
        said = self._said(message, text, sender, mentioned)
        heard, lines, spoke = Heard.ADDRESSED, (), None
        if self.listening:
            room = self.rooms.setdefault(message.channel.id, Room(place.listen))
            names, decider = self._names(message), self._decider(message.channel.id, place)
            lines = room.transcript()
            heard = room.classify(said, names if place.name_wake else ())
            if (heard is Heard.OVERHEARD and decider.open(said.at)
                    and await self._chime(ChimeAsk(names, lines, said), decider)):
                decider.record(said.at)
                heard = Heard.CHIMING_IN
            room.record(said, heard)

            def spoke():
                room.spoke(sender["id"], self.clock())
        if not heard.answered:
            return None, text
        owner_id = str(self.service.cfg["discord"].get("owner") or "")
        owner = next((p for p in people if str(p["id"]) == owner_id), None)
        if place.hear == "humans":
            people = present_people(sender, lines, owner)
        where = f"#{getattr(message.channel, 'name', message.channel.id)}"
        log.info(f"discord {where}{place.note}: {heard.value} · @{sender['handle']}")
        chat = DiscordChat(message.channel, f"Discord {where} with @{message.author.name}", sender, people,
                           owner=owner, heard=lines, spoke=spoke,
                           addressed="mention" if mentioned else "reply" if said.replies_to_her else "",
                           reply_to=message.to_reference(fail_if_not_exists=False) if place.reply_to else None)
        return chat, f"{sender_tag('discord', sender)} {text}"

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
        return DiscordChat(channel, ref.get("label") or "Discord", None,
                           await self._people() if getattr(channel, "guild", None) is not None else [])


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
        return {platform: dict(bot.status) for platform, bot in self.bots.items()}

    def health(self):
        bots = self.bot_status()
        return {"app": APP, "component": "messengers", "ok": True, "brain": self.brain.connected,
                "bots": bots, "light": light(self.brain.connected, bots)}

    def status(self):
        return {"ok": True, **public_view(self.cfg), "live": self.bot_status(), "brain": self.brain.connected,
                "light": light(self.brain.connected, self.bot_status()),
                "discord_library": discord is not None, "config_path": str(CONFIG_PATH)}


def build_app(service: Service) -> web.Application:
    app = web.Application(client_max_size=64 * 1024)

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
