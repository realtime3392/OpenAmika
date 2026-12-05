"""messengers/: places. One Discord channel with rules of its own (discord.listen.places) and a server where she
is deaf outside her places (discord.listen.servers): who is heard, what wakes her, how she answers, how often she
chimes in, and that a config without either behaves as before. unittest, so it runs without pytest."""
import functools
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "messengers", ROOT / "tests"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import core  # noqa: E402
from test_messengers_listen import (COMPANION, DEFAULT_LISTEN, FRIEND, HER, OTHER_BOT, OWNER, STRANGER,  # noqa: E402
                                    THIRD, FakeChannel, ServerChannel, WithAdvisor, advisor_yes, needs_discord,
                                    person, service)

try:
    from aiohttp import test_utils
except ImportError:
    test_utils = None

PASSERBY = person(5, "passerby", "Passerby")
PUBLIC = SimpleNamespace(id=700, me=SimpleNamespace(display_name="Amika"))     # a server that is not the owner's
OPEN = {"hear": "humans", "name_wake": False, "reply_to": True}


# ───────────────────────────── config ─────────────────────────────
PLACES = {"60": {**OPEN, "continue_window_s": 60.0, "context_messages": 20,
                 "chime": {"enabled": True, "eagerness": 0.3, "cooldown_s": 300.0, "per_hour": 6}},
          "51": {}}
SERVERS = {"700": {"only_places": True}, "500": {"only_places": False}}


def config_file(tmp, listen):
    path = Path(tmp) / "m.json"
    path.write_text(json.dumps({"discord": {"enabled": True, "token": "t", "allowed_users": [1], "listen": listen}}),
                    "utf-8")
    return path


class PlacesConfig(unittest.TestCase):
    def test_places_and_servers_load_with_junk_dropped_and_numbers_clamped_and_the_log_names_what_is_not_read(self):
        listen = {"enabled": True, "places": {
            " 60 ": {**OPEN, "continue_window_s": 99999, "context_messages": "20",
                     "chime": {"enabled": True, "eagerness": 7, "cooldown_s": -5, "per_hour": 600, "advisor": "decide"}},
            "51": {"hear": "everyone", "name_wake": "no", "colour": "red", "chime": {"per_hour": "lots"}},
            "general": {"hear": "humans"}, "62": "humans", "-3": {}},
            "servers": {"700": {"only_places": True}, "500": {"only_places": "yes"}, "lobby": {"only_places": True},
                        "701": True}}
        with tempfile.TemporaryDirectory() as tmp:
            path = config_file(tmp, listen)
            with self.assertLogs("messengers", "WARNING") as logs:
                cfg = core.load_config(path)
            loaded = cfg["discord"]["listen"]
            self.assertEqual(loaded["places"], {
                "60": {**OPEN, "continue_window_s": 3600, "context_messages": 20,
                       "chime": {"enabled": True, "eagerness": 1.0, "cooldown_s": 0, "per_hour": 60}},
                "51": {}})
            self.assertEqual(loaded["servers"], {"700": {"only_places": True}, "500": {}})
            self.assertEqual(len(logs.output), 1)
            for unread in ("places.60.chime.advisor", "places.51.hear", "places.51.name_wake", "places.51.colour",
                           "places.51.chime", "places.general", "places.62", "places.-3", "servers.500.only_places",
                           "servers.lobby", "servers.701"):
                self.assertIn(unread, logs.output[0])
            self.assertNotIn("places.60.hear", logs.output[0])
            core.save_config(cfg, path)
            with self.assertNoLogs("messengers", "WARNING"):
                self.assertEqual(core.load_config(path), cfg)
            self.assertEqual(core.public_view(cfg)["discord"]["listen"], loaded)

    def test_they_survive_listen_block_and_a_setup_page_save_that_does_not_know_them(self):
        listen = core.listen_block(core.listen_settings({"enabled": True, "places": PLACES, "servers": SERVERS}))
        self.assertEqual((listen["places"], listen["servers"]), (PLACES, SERVERS))
        self.assertEqual(core.listen_block(core.listen_settings(listen)), listen)
        cfg = core.default_config()
        cfg["discord"].update(token="tok-1234567", enabled=True, allowed_users=[1], listen=listen)
        out = core.apply_update(cfg, {"discord": {"token": "", "allowed_users": "1, 2", "enabled": True}})
        self.assertEqual(out["discord"]["listen"], listen)
        out = core.apply_update(out, {"discord": {"listen": {"continue_window_s": 60, "chime": {"enabled": True}}}})
        self.assertEqual(out["discord"]["listen"], {**listen, "continue_window_s": 60.0,
                                                    "chime": {**listen["chime"], "enabled": True}})
        out = core.apply_update(out, {"discord": {"listen": {"places": {"60": {"hear": "allowlist"}}}}})
        self.assertEqual(out["discord"]["listen"]["places"], {"60": {"hear": "allowlist"}})
        self.assertEqual(out["discord"]["listen"]["servers"], SERVERS)

    def test_absent_or_malformed_they_never_break_loading_and_leave_no_key_behind(self):
        self.assertEqual(core.listen_block(core.listen_settings({"enabled": True})), {**DEFAULT_LISTEN, "enabled": True})
        for junk in (None, [], "60", 7, {"lobby": 1}, {"60": None}, {"60": [1, 2]}):
            with tempfile.TemporaryDirectory() as tmp, mock.patch.object(core.log, "warning"):
                cfg = core.load_config(config_file(tmp, {"enabled": True, "places": junk, "servers": junk}))
            self.assertEqual(cfg["discord"]["listen"], {**DEFAULT_LISTEN, "enabled": True}, junk)

    def test_a_place_lays_its_overrides_over_listen_and_any_other_channel_keeps_listen(self):
        listen = core.listen_settings({"enabled": True, "continue_window_s": 120, "places": PLACES, "servers": SERVERS,
                                       "chime": {"advisor": "decide", "per_hour": 2, "eagerness_toward": {"kiri": 0.2}}})
        lobby = core.place_for(listen, 60, 700)
        self.assertEqual((lobby.hear, lobby.name_wake, lobby.reply_to, lobby.own_chime, lobby.deaf),
                         ("humans", False, True, True, False))
        self.assertEqual((lobby.listen.continue_window_s, lobby.listen.context_messages), (60.0, 20))
        chime = lobby.listen.chime
        self.assertEqual((chime.enabled, chime.eagerness, chime.cooldown_s, chime.per_hour), (True, 0.3, 300.0, 6))
        self.assertEqual((chime.advisor, chime.eagerness_toward), ("decide", {"kiri": 0.2}))
        self.assertEqual(core.place_for(listen, 51, 500), core.Place(listen, listed=True))
        self.assertEqual(core.place_for(listen, 50, 500), core.Place(listen))
        self.assertEqual(core.place_for(listen, 61, 700), core.Place(listen, deaf=True))
        self.assertEqual(core.place_for(listen, 61, 999), core.Place(listen))


@needs_discord
class SetupSave(unittest.IsolatedAsyncioTestCase):
    async def test_the_setup_save_route_leaves_places_and_servers_in_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"

            class Running:
                cfg = core.default_config()

                def save(self):
                    core.save_config(self.cfg, path)

                async def apply(self):
                    pass

                def status(self):
                    return {"ok": True, **core.public_view(self.cfg)}

            running = Running()
            running.cfg["discord"].update(token="tok-1234567", enabled=True, allowed_users=[1], listen=core.stored_listen(
                {"enabled": True, "places": PLACES, "servers": SERVERS}))
            async with test_utils.TestClient(test_utils.TestServer(service.build_app(running))) as client:
                response = await client.post("/api/config", json={"discord": {
                    "enabled": True, "token": "", "allowed_users": "1, 2",
                    "listen": {"enabled": True, "continue_window_s": 60, "nicknames": "Ami", "chime": {"per_hour": 4}}}})
                shown = (await response.json())["discord"]["listen"]
            self.assertEqual((shown["places"], shown["servers"]), (PLACES, SERVERS))
            saved = core.load_config(path)["discord"]
            self.assertEqual(saved["listen"], shown)
            self.assertEqual((saved["allowed_users"], shown["continue_window_s"], shown["chime"]["per_hour"]),
                             ([1, 2], 60.0, 4))


# ───────────────────────────── her words ─────────────────────────────
class Mentions(unittest.TestCase):
    def test_a_handle_or_a_name_is_a_real_mention_for_a_person_and_stays_plain_text_for_a_bot(self):
        people = [{"id": 2, "handle": "kiri", "name": "Kiri K", "is_bot": False},
                  {"id": 7, "handle": "mira_bot", "name": "Mira", "is_bot": True}]
        self.assertEqual(core.discord_mentions("@kiri, @Kiri K: meet @mira_bot (@Mira)", people),
                         "<@2>, <@2>: meet @mira_bot (@Mira)")
        self.assertEqual(core.discord_mentions("@mira_bot hello", people[1:]), "@mira_bot hello")

    def test_a_display_name_never_takes_a_handle_away_from_its_owner_and_an_empty_one_matches_nothing(self):
        people = [{"id": 2, "handle": "kiri", "name": "Kiri"}, {"id": 66, "handle": "eve", "name": "kiri"},
                  {"id": 67, "handle": "blank", "name": ""}]
        self.assertEqual(core.discord_mentions("@kiri, look @ this, @eve", people), "<@2>, look @ this, <@66>")

    def test_she_is_not_told_she_can_ping_a_bot(self):
        people = [{"id": 2, "handle": "kiri", "name": "Kiri", "is_bot": False},
                  {"id": 7, "handle": "mira_bot", "name": "Mira", "is_bot": True}]
        context = core.turn_context("discord", people[0], people)
        self.assertIn("@kiri（Kiri）", roster(context))
        self.assertNotIn("mira_bot", context)
        self.assertNotIn("[点名]", core.turn_context("discord", people[0], people[1:]))


def roster(context):
    """The line of her per-turn note that lists who she can @."""
    return next((line for line in context.splitlines() if line.startswith("[点名]")), "")


# ───────────────────────────── on the channels ─────────────────────────────
class PublicServer:
    """Mixin: a public server next to the owner's (#general, 50). On it #lobby (60) is a place and #off-topic
    (61) is not; #den (51) is a second channel on the owner's server."""

    @functools.cached_property
    def lobby(self):
        return FakeChannel(60, "lobby")

    @functools.cached_property
    def side(self):
        return FakeChannel(61, "off-topic")

    @functools.cached_property
    def den(self):
        return FakeChannel(51, "den")

    async def in_lobby(self, author, text, **kw):
        return await self.say(author, text, channel=self.lobby, guild=PUBLIC, **kw)

    async def pinged_in_lobby(self, author, text, **kw):
        return await self.mention(author, text, channel=self.lobby, guild=PUBLIC, **kw)


class OpenRoom(PublicServer, ServerChannel):
    """#lobby hears every human, her bare name does not wake her there and she answers with a Discord reply;
    on the rest of that server she is deaf. #den is a place that overrides nothing."""
    listen = {"enabled": True, "nicknames": ["Ami"], "places": {"60": OPEN, "51": {}},
              "servers": {"700": {"only_places": True}}}


class HearHumans(OpenRoom):
    async def test_a_stranger_is_answered_there_and_is_sent_no_allow_list_hint(self):
        [pinged] = await self.pinged_in_lobby(STRANGER, "is anyone here?")
        self.assertEqual(pinged["text"], "[Discord: Lurker (@lurker)] is anyone here?")
        [replied] = await self.in_lobby(PASSERBY, "haha true", reply_to=SimpleNamespace(author=HER), at=5000)
        self.assertEqual(replied["text"], "[Discord: Passerby (@passerby)] haha true")
        self.assertEqual(self.lobby.sent, ["mm", "mm"])

    async def test_the_same_stranger_in_an_allow_list_channel_still_gets_the_hint_and_no_turn(self):
        self.assertEqual(await self.mention(STRANGER, "hello?"), [])
        self.assertEqual(len(self.channel.sent), 1)
        self.assertIn(f"allow list. Your Discord user ID is {STRANGER.id}", self.channel.sent[0])
        self.assertEqual(await self.mention(PASSERBY, "hello?", channel=self.den), [])       # a place, on the allow list
        self.assertEqual(len(self.den.sent), 1)
        self.assertIn(str(PASSERBY.id), self.den.sent[0])

    async def test_a_strangers_dm_is_unchanged(self):
        await self.pinged_in_lobby(STRANGER, "hi")
        self.assertEqual(await self.say(STRANGER, "hi again, in private", dm=True), [])
        self.assertEqual(len(self.said.channel.sent), 1)
        self.assertIn(str(STRANGER.id), self.said.channel.sent[0])

    async def test_she_may_ping_the_people_in_the_room_and_is_told_who_is_and_is_not_the_owner(self):
        await self.in_lobby(THIRD, "morning all", at=1000)
        await self.in_lobby(PASSERBY, "hi", at=1001)
        [turn] = await self.pinged_in_lobby(STRANGER, "who is around?", at=1002,
                                            answer="@lurker ask @passerby or @Mo. @kiri is not here")
        self.assertEqual(self.lobby.sent, [f"<@{STRANGER.id}> ask <@{PASSERBY.id}> or <@{THIRD.id}>. @kiri is not here"])
        who = roster(turn["context"])
        for handle in ("@example123（Sam）", "@lurker（Lurker）", "@passerby（Passerby）", "@mo（Mo）"):
            self.assertIn(handle, who)
        self.assertNotIn("kiri", turn["context"])                 # on the allow list, but not seen in this room
        self.assertIn("[发言人] 这条不是他发的，是 Lurker（@lurker）发的：这个人不是他", turn["context"])
        self.assertIn("[在场的人] @example123（Sam）就是他本人", turn["context"])

    async def test_the_log_line_of_a_turn_names_the_rules_of_its_place(self):
        with self.assertLogs("messengers", "INFO") as logs:
            await self.pinged_in_lobby(STRANGER, "hello")
            await self.mention(FRIEND, "hello", channel=self.den, at=2000)
            await self.mention(FRIEND, "hello", at=3000)
        heard = [line.split(":", 2)[-1] for line in logs.output if "addressed" in line]
        self.assertEqual(heard, ["discord #lobby (place: hear humans, no name wake, replies): addressed · @lurker",
                                 "discord #den (place: hear allowlist): addressed · @kiri",
                                 "discord #general: addressed · @kiri"])


class OnlyPlaces(OpenRoom):
    async def test_outside_her_places_on_that_server_nothing_happens_at_all(self):
        for author in (STRANGER, FRIEND, OWNER, COMPANION):
            self.assertEqual(await self.mention(author, "hello?", channel=self.side, guild=PUBLIC), [])
            self.assertEqual(await self.say(author, "amika, look at this", channel=self.side, guild=PUBLIC), [])
        self.assertEqual(await self.say(FRIEND, "true", channel=self.side, guild=PUBLIC,
                                        reply_to=SimpleNamespace(author=HER)), [])
        self.assertEqual(self.side.sent, [])                      # no answer and no allow-list hint
        self.assertNotIn(self.side.id, self.bot.rooms)            # and no line kept as background
        self.assertEqual(self.brain.sent, [])
        self.assertEqual(len(await self.pinged_in_lobby(FRIEND, "and here?")), 1)

    async def test_the_owners_server_is_as_it_was(self):
        await self.say(OWNER, "line one", at=1000)
        [named] = await self.say(FRIEND, "what does amika think", at=1001)
        self.assertIn("[Discord: Sam (@example123)] line one", named["context"])
        self.assertIn("@kiri（Kiri）", roster(named["context"]))
        self.assertIn("@mo（Mo）", roster(named["context"]))       # the allow list, spoken or not
        self.assertEqual(len(await self.say(THIRD, "Ami, dinner?", channel=self.den, at=2000)), 1)
        self.assertEqual([set(sent) for sent in self.channel.sends + self.den.sends], [{"text", "allowed_mentions"}] * 2)


class NameWake(OpenRoom):
    async def test_her_bare_name_is_only_overheard_there_but_a_mention_a_reply_and_going_on_are_answered(self):
        self.assertEqual(await self.in_lobby(STRANGER, "what does amika think", at=1000), [])
        self.assertEqual(await self.in_lobby(FRIEND, "Ami, dinner?", at=1001), [])
        self.assertEqual(self.lobby.sent, [])
        [turn] = await self.pinged_in_lobby(STRANGER, "what do you think?", at=1002)
        self.assertIn("[Discord: Kiri (@kiri)] Ami, dinner?", turn["context"])
        self.assertEqual(len(await self.in_lobby(STRANGER, "and tomorrow?", at=1010)), 1)
        self.assertEqual(len(await self.in_lobby(FRIEND, "true", at=1020, reply_to=SimpleNamespace(author=HER))), 1)
        self.assertEqual(len(await self.say(FRIEND, "what does amika think", at=1030)), 1)     # #general: as before


class ListenOffWithPlaces(OpenRoom):
    """Without listening (or without the Message Content Intent) she answers @mentions only; who may @mention
    her, and where she is deaf, still follow the places."""
    listen = {**OpenRoom.listen, "enabled": False}

    async def test_a_strangers_mention_is_answered_in_the_open_place_and_nothing_else_changes(self):
        self.assertEqual(len(await self.pinged_in_lobby(STRANGER, "hello?")), 1)
        self.assertEqual(self.lobby.sent, ["mm"])
        self.assertEqual(await self.in_lobby(STRANGER, "and you?", at=1001), [])
        self.assertEqual(await self.mention(FRIEND, "hello?", channel=self.side, guild=PUBLIC), [])
        self.assertEqual(await self.mention(PASSERBY, "hello?", channel=self.side, guild=PUBLIC), [])
        self.assertEqual(self.side.sent, [])


class OwnWindowAndContext(PublicServer, ServerChannel):
    listen = {"enabled": True, "continue_window_s": 180, "context_messages": 8,
              "places": {"60": {"continue_window_s": 0, "context_messages": 1}}}

    async def test_a_place_keeps_its_own_window_and_its_own_number_of_background_lines(self):
        await self.pinged_in_lobby(FRIEND, "guess what", at=1000)
        self.assertEqual(await self.in_lobby(FRIEND, "line one", at=1010), [])
        self.assertEqual(await self.in_lobby(THIRD, "line two", at=1011), [])
        [turn] = await self.pinged_in_lobby(FRIEND, "well?", at=1012)
        self.assertIn("line two", turn["context"])
        self.assertNotIn("line one", turn["context"])
        await self.mention(FRIEND, "guess what", at=2000)
        self.assertEqual(len(await self.say(FRIEND, "I got the job", at=2010)), 1)


class CompanionsInAnOpenRoom(PublicServer, WithAdvisor):
    """A room open to every human, with chime-in on and an advisor that always says yes. One companion is on
    her allow list (the owner's server answers it), one bot is not."""
    listen = {"enabled": True, "continue_window_s": 0, "places": {"60": {"hear": "humans"}},
              "chime": {"enabled": True, "advisor": "yes", "cooldown_s": 0, "per_hour": 60}}

    async def start_bot(self):
        self.cfg["discord"]["allowed_users"].append(COMPANION.id)
        await super().start_bot()

    async def test_a_bot_starts_no_turn_and_is_not_put_to_the_advisor_and_its_line_is_background_later(self):
        self.assertEqual(await self.pinged_in_lobby(COMPANION, "I think it rains tomorrow", at=1000), [])
        self.assertEqual(await self.in_lobby(OTHER_BOT, "now playing: rain sounds", at=1001), [])
        self.assertEqual(await self.in_lobby(COMPANION, "haha true", at=1002, reply_to=SimpleNamespace(author=HER)), [])
        self.assertEqual(advisor_yes.asks, [])
        self.assertEqual(self.lobby.sent, [])
        [turn] = await self.pinged_in_lobby(STRANGER, "is that right?", at=1003)
        for line in ("[Discord: Mira (@mira_bot)] I think it rains tomorrow",
                     "[Discord: MusicBot (@musicbot)] now playing: rain sounds", "[Discord: Mira (@mira_bot)] haha true"):
            self.assertIn(line, turn["context"])
        self.assertEqual(len(await self.in_lobby(STRANGER, "anyone up for pizza", at=1004)), 1)     # a person may be
        self.assertEqual([ask.said.text for ask in advisor_yes.asks], ["anyone up for pizza"])

    async def test_on_the_owners_server_an_allow_listed_bot_is_answered_as_before(self):
        self.assertEqual(len(await self.mention(COMPANION, "hi, I am new here", at=1000)), 1)
        self.assertEqual(len(await self.say(COMPANION, "pizza, anyone?", at=1001)), 1)       # and may be chimed in on
        self.assertEqual(await self.mention(OTHER_BOT, "now playing", at=1002), [])

    async def test_her_words_never_ping_a_bot_account_in_any_channel(self):
        await self.in_lobby(COMPANION, "ask me anything", at=1000)
        [open_room] = await self.pinged_in_lobby(STRANGER, "who knows about rain?", at=1001,
                                                 answer="@lurker ask @mira_bot. @Mira knows")
        self.assertEqual(self.lobby.sent, [f"<@{STRANGER.id}> ask @mira_bot. @Mira knows"])
        [home] = await self.mention(FRIEND, "who knows about rain?", at=2000, answer="@kiri ask @mira_bot")
        self.assertEqual(self.channel.sent, [f"<@{FRIEND.id}> ask @mira_bot"])
        for turn in (open_room, home):
            self.assertNotIn("mira_bot", roster(turn["context"]))


class GoneChannel(FakeChannel):
    """A channel where the message she answers has been deleted: Discord refuses the reply."""

    async def send(self, text, allowed_mentions=None, **how):
        if "reference" in how:
            raise service.discord.HTTPException(SimpleNamespace(status=400, reason="Bad Request"), "Unknown message")
        await super().send(text, allowed_mentions, **how)


class ReplyTo(PublicServer, ServerChannel):
    listen = {"enabled": True, "places": {"60": {"hear": "humans", "reply_to": True}}}

    async def last_chat(self):
        self.bot.client.get_channel = {60: self.lobby}.get
        return await self.bot.chat_from_ref({"platform": "discord", "chat_id": "60", "label": "Discord #lobby"})

    async def test_her_first_message_of_a_turn_is_a_reply_to_the_message_it_answers_and_the_next_is_plain(self):
        await self.pinged_in_lobby(STRANGER, "what is quantization?", quick="oh!", answer="smaller numbers")
        first, second = self.lobby.sends
        self.assertEqual((first["text"], second["text"]), ("oh!", "smaller numbers"))
        self.assertIs(first["reference"].to, self.said)
        self.assertIs(first["mention_author"], True)
        self.assertEqual(set(second), {"text", "allowed_mentions"})
        for sent in (first, second):
            mentions = sent["allowed_mentions"]
            self.assertEqual((mentions.everyone, mentions.roles, mentions.users), (False, False, True))

    async def test_each_turn_replies_to_its_own_message(self):
        await self.pinged_in_lobby(STRANGER, "one", at=1000)
        first = self.said
        await self.pinged_in_lobby(PASSERBY, "two", at=2000)
        self.assertEqual([sent["reference"].to for sent in self.lobby.sends], [first, self.said])

    async def test_a_line_she_starts_herself_is_never_a_reply(self):
        await self.pinged_in_lobby(STRANGER, "hello")
        await self.outbox.on_event("begin", {"turn_id": "open-1", "proactive": True})
        await self.outbox.on_event("deep_done", {"turn_id": "open-1", "speech": "I was thinking"})
        await self.outbox.on_event("end", {"turn_id": "open-1"})
        answer, own = self.lobby.sends
        self.assertIn("reference", answer)
        self.assertEqual((own["text"], set(own)), ("I was thinking", {"text", "allowed_mentions"}))

    async def test_when_the_message_is_gone_the_same_words_go_out_as_a_plain_message(self):
        self.lobby = GoneChannel(60, "lobby")
        [turn] = await self.pinged_in_lobby(STRANGER, "never mind", quick="oh!", answer="too late")
        self.assertEqual(self.lobby.sent, ["oh!", "too late"])
        self.assertEqual(self.brain.spoken, [turn["turn_id"]])    # delivered in full, so she may remember it

    async def test_where_reply_to_is_not_set_every_message_is_plain_as_before(self):
        await self.mention(FRIEND, "what is quantization?", quick="oh!", answer="smaller numbers")
        self.assertEqual([set(sent) for sent in self.channel.sends], [{"text", "allowed_mentions"}] * 2)


class ChimeBudgets(PublicServer, WithAdvisor):
    """Chime-in is on everywhere with an advisor that always says yes. #lobby paces itself, #den has an entry
    without chime overrides, and channel 52 switches chime-in off for itself."""
    listen = {"enabled": True, "continue_window_s": 0,
              "chime": {"enabled": True, "advisor": "yes", "cooldown_s": 600, "per_hour": 2},
              "places": {"60": {"chime": {"cooldown_s": 100, "per_hour": 3}}, "51": {"name_wake": False},
                         "52": {"chime": {"enabled": False}}}}

    async def test_a_place_with_chime_overrides_has_its_own_budget_and_every_other_channel_shares_one(self):
        async def joins(channel, at):
            return len(await self.say(FRIEND, f"pizza at {at}", at=at, channel=channel))

        self.assertEqual(await joins(self.channel, 1000), 1)
        self.assertEqual(await joins(self.lobby, 1001), 1)        # the cooldown she is in at home is not the lobby's
        self.assertEqual(await joins(FakeChannel(52, "quiet"), 1002), 0)
        self.assertEqual(await joins(self.channel, 1050), 0)
        self.assertEqual(await joins(self.den, 1051), 0)          # no chime overrides: it shares the cooldown of #general
        self.assertEqual(await joins(self.lobby, 1050), 0)        # the lobby's own cooldown, 100 s
        self.assertEqual(await joins(self.lobby, 1101), 1)
        self.assertEqual(await joins(self.lobby, 1201), 1)
        self.assertEqual(await joins(self.lobby, 1301), 0)        # the lobby's own cap, 3 an hour
        self.assertEqual(await joins(self.den, 1600), 1)          # the shared budget was never touched by the lobby
        self.assertEqual(await joins(self.channel, 2200), 0)      # and #den used the second of its 2 an hour
        self.assertEqual(len(advisor_yes.asks), 5)                # asked only when a budget was open


if __name__ == "__main__":
    unittest.main()
