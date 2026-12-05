"""messengers/advisors.py: the decide chime-in advisor, seen from the channel and from the decision server it asks."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "messengers", ROOT / "tests"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import core  # noqa: E402
from _llm_stub import LlmStub, unused_url  # noqa: E402
from test_messengers_listen import FRIEND, OWNER, THIRD, ServerChannel, needs_discord, service  # noqa: E402

try:
    from aiohttp import test_utils
except ImportError:
    test_utils = None


def answer(p_yes, options=("false", "true")):
    """What the decision server answers: the options and their probabilities, P(YES) last."""
    return {"options": list(options), "probabilities": [1 - p_yes, p_yes]}


class DecideChannel(ServerChannel):
    """She listens with chime-in on, advised by decide on a stub server that answers P(YES) `p_yes`."""
    p_yes, delay, timeout, url = 0.9, 0.0, 2.0, None
    pacing = {"cooldown_s": 0, "per_hour": 60}
    chime = {}

    async def asyncSetUp(self):
        self.stub = LlmStub(delay=self.delay)
        self.stub.decide = answer(self.p_yes)
        self.addCleanup(self.stub.close)
        self.listen = {"enabled": True, "continue_window_s": 0,
                       "chime": {"enabled": True, "advisor": "decide", "advisor_url": self.url or self.stub.url,
                                 "advisor_timeout_s": self.timeout, **self.pacing, **self.chime}}
        await super().asyncSetUp()

    async def overheard(self, text, at, author=FRIEND, **kw):
        return await self.say(author, text, at=at, **kw)

    async def restart_with(self, **chime):
        self.cfg = core.apply_update(self.cfg, {"discord": {"listen": {"chime": chime}}})
        await self.bot.stop()
        await self.start_bot()


class Likely(DecideChannel):
    async def test_a_high_p_lets_her_join_and_the_server_is_sent_who_said_what_and_the_question(self):
        self.stub.decide = answer(0.01)
        await self.say(THIRD, "is she on the new box now?", at=990)
        self.stub.decide = answer(0.9)
        self.assertEqual(len(await self.overheard("does she remember yesterday", at=1000)), 1)
        request = self.stub.chats()[-1]
        self.assertEqual(request["path"], "/v1/decide")
        body = request["body"]
        self.assertEqual(set(body), {"kind", "state", "question"})
        self.assertEqual(body["kind"], "noul")
        self.assertIn("amika", body["state"].lower())
        self.assertIn("Mo (@mo): is she on the new box now?", body["state"])
        self.assertIn("Newest message, nobody @mentioned her:\nKiri (@kiri): does she remember yesterday", body["state"])
        self.assertIn("Should she join in", body["question"])

    async def test_the_yes_option_is_found_by_its_spelling_wherever_it_stands(self):
        self.stub.decide = {"options": ["Yes", "No"], "probabilities": [0.9, 0.1]}
        self.assertEqual(len(await self.overheard("anyone know what quantization does?", at=1000)), 1)
        self.stub.decide = {"options": ["Yes", "No"], "probabilities": [0.1, 0.9]}
        self.assertEqual(await self.overheard("you still coming saturday?", at=1010), [])


class Unlikely(DecideChannel):
    p_yes = 0.1

    async def test_a_low_p_keeps_her_quiet(self):
        self.assertEqual(await self.overheard("you still coming saturday?", at=1000), [])
        self.assertEqual(len(self.stub.chats()), 1)


class NoAnswer(DecideChannel):
    """Each failure is tried at eagerness 1, where any P(YES) above 0 would let her join."""
    chime = {"eagerness": 1.0}

    async def quiet_and_logged(self, at):
        with self.assertLogs("messengers", "WARNING") as logs:
            self.assertEqual(await self.overheard(f"anyone know what quantization does? {at}", at=at), [])
        self.assertTrue(any("decide advisor" in line for line in logs.output), logs.output)

    async def test_an_answer_that_cannot_be_read_keeps_her_quiet(self):
        unreadable = ({}, [0.1, 0.9], "true", {"probabilities": [0.1, 0.9]}, {"options": ["false", "true"]},
                      {"options": ["stay", "join"], "probabilities": [0.1, 0.9]},
                      {"options": ["false", "true"], "probabilities": [0.1]},
                      {"options": ["false", "true"], "probabilities": [0.1, "high"]},
                      {"options": ["false", "true"], "probabilities": [0.1, None]},
                      {"options": ["false", "true"], "probabilities": [-8.0, 9.0]})
        for at, payload in enumerate(unreadable, start=1000):
            self.stub.decide = payload
            await self.quiet_and_logged(at)
        self.assertEqual(len(self.stub.chats()), len(unreadable))

    async def test_an_http_error_keeps_her_quiet_and_is_not_asked_again(self):
        self.stub.decide = None
        await self.quiet_and_logged(1000)
        self.assertEqual(len(self.stub.chats()), 1)


class Timeout(DecideChannel):
    delay, timeout = 1.5, 0.3
    chime = {"eagerness": 1.0}

    async def test_a_slow_server_keeps_her_quiet_and_is_not_asked_again(self):
        with self.assertLogs("messengers", "WARNING") as logs:
            self.assertEqual(await self.overheard("anyone know what quantization does?", at=1000), [])
        self.assertTrue(any("timeout" in line for line in logs.output), logs.output)
        self.assertEqual(len(self.stub.chats()), 1)


class ServerDown(DecideChannel):
    url = unused_url()
    chime = {"eagerness": 1.0}

    async def test_an_unreachable_server_keeps_her_quiet(self):
        with self.assertLogs("messengers", "WARNING"):
            self.assertEqual(await self.overheard("anyone know what quantization does?", at=1000), [])


class Pacing(DecideChannel):
    pacing = {"cooldown_s": 600, "per_hour": 2}

    async def test_the_server_is_not_asked_during_the_cooldown_or_past_the_hourly_cap(self):
        answered = {at: len(await self.overheard(f"pizza at {at}", at=at)) for at in (1000, 1100, 1700, 2400, 4700)}
        self.assertEqual(answered, {1000: 1, 1100: 0, 1700: 1, 2400: 0, 4700: 1})
        self.assertEqual(len(self.stub.chats()), 3)


class Never(DecideChannel):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cfg["discord"]["listen"]["chime"]["advisor"] = "never"
        await self.bot.stop()
        await self.start_bot()

    async def test_with_advisor_never_she_stays_quiet_and_no_server_is_asked(self):
        self.assertEqual(await self.overheard("anyone know what quantization does?", at=1000), [])
        self.assertEqual(self.stub.chats(), [])


class Eagerness(DecideChannel):
    p_yes = 0.35

    async def test_a_p_under_even_odds_keeps_her_quiet_by_default_and_lets_her_join_when_she_is_eager(self):
        self.assertEqual(await self.overheard("anyone tried the new llama?", at=1000), [])
        await self.restart_with(eagerness=0.6)
        self.assertEqual(await self.overheard("anyone tried the new llama?", at=1010), [])
        await self.restart_with(eagerness=0.7)
        self.assertEqual(len(await self.overheard("anyone tried the new llama?", at=1020)), 1)

    async def test_a_p_over_even_odds_joins_by_default_but_not_when_she_is_reserved(self):
        self.stub.decide = answer(0.8)
        self.assertEqual(len(await self.overheard("can someone explain quantization?", at=1000)), 1)
        await self.restart_with(eagerness=0.25)
        self.assertEqual(len(await self.overheard("can someone explain quantization?", at=1010)), 1)
        await self.restart_with(eagerness=0.15)
        self.assertEqual(await self.overheard("can someone explain quantization?", at=1020), [])

    async def test_at_eagerness_zero_she_never_joins_and_at_one_any_p_above_zero_does(self):
        self.stub.decide = answer(1.0)
        await self.restart_with(eagerness=0.0)
        self.assertEqual(await self.overheard("can someone explain quantization?", at=1000), [])
        self.stub.decide = answer(0.001)
        await self.restart_with(eagerness=1.0)
        self.assertEqual(len(await self.overheard("you still coming saturday?", at=1010)), 1)
        self.stub.decide = answer(0.0)
        self.assertEqual(await self.overheard("you still coming saturday?", at=1020), [])


class TowardOnePerson(DecideChannel):
    p_yes = 0.35
    chime = {"eagerness_toward": {"@Mo": 0.2}}

    async def test_the_offset_applies_when_that_person_speaks_or_is_mentioned_and_to_nobody_else(self):
        self.assertEqual(await self.overheard("anyone tried the new llama?", at=1000), [])
        self.assertEqual(await self.overheard("anyone tried the new llama?", at=1010, author=OWNER), [])
        self.assertEqual(len(await self.overheard("anyone tried the new llama?", at=1020, author=THIRD)), 1)
        self.assertEqual(len(await self.overheard(f"<@{THIRD.id}> tried the new llama?", at=1030, mentions=[THIRD])), 1)
        self.assertEqual(len(await self.overheard("haha", at=1040, reply_to=SimpleNamespace(author=THIRD))), 1)

    async def test_an_id_key_works_and_a_negative_offset_makes_her_cooler_toward_that_person(self):
        self.stub.decide = answer(0.8)
        await self.restart_with(eagerness_toward={str(FRIEND.id): -0.4})
        self.assertEqual(await self.overheard("can someone explain quantization?", at=1000), [])
        self.assertEqual(len(await self.overheard("can someone explain quantization?", at=1010, author=THIRD)), 1)


MO, KIRI = (core.Said({"id": i, "handle": h, "name": h}, "hi", 0.0) for i, h in ((4, "mo"), (2, "kiri")))


def decider(**chime):
    return core.ChimeDecider(core.listen_settings({"chime": chime}).chime)


class Breakpoint(unittest.TestCase):
    def test_the_breakpoint_falls_in_a_straight_line_from_one_to_zero_and_half_is_even_odds(self):
        for i in range(101):
            self.assertAlmostEqual(core.chime_breakpoint(i / 100), 1 - i / 100)
        self.assertEqual(core.chime_breakpoint(0.5), 0.5)
        self.assertEqual((core.chime_breakpoint(-3), core.chime_breakpoint(9)), (1.0, 0.0))

    def test_she_joins_at_or_above_the_breakpoint_of_her_eagerness(self):
        for eagerness, quiet, joins in ((0.25, 0.74, 0.76), (0.5, 0.49, 0.5), (0.75, 0.24, 0.26)):
            self.assertFalse(decider(eagerness=eagerness).joins(quiet, MO), eagerness)
            self.assertTrue(decider(eagerness=eagerness).joins(joins, MO), eagerness)

    def test_eagerness_zero_never_joins_and_a_zero_p_never_joins(self):
        self.assertFalse(decider(eagerness=0).joins(1.0, MO))
        self.assertFalse(decider(eagerness=1).joins(0.0, MO))
        self.assertTrue(decider(eagerness=1).joins(1e-9, MO))

    def test_an_offset_moves_the_breakpoint_by_as_much_and_is_clamped_into_zero_to_one(self):
        warm = decider(eagerness=0.5, eagerness_toward={"mo": 0.25, "kiri": -0.25})
        self.assertEqual((warm.joins(0.26, MO), warm.joins(0.24, MO)), (True, False))
        self.assertEqual((warm.joins(0.76, KIRI), warm.joins(0.74, KIRI)), (True, False))
        eager = decider(eagerness=0.9, eagerness_toward={"mo": 1, "kiri": -1})
        self.assertEqual((eager.eagerness_for(MO), eager.eagerness_for(KIRI)), (1.0, 0.0))
        self.assertFalse(eager.joins(1.0, KIRI))


class ChimeConfig(unittest.TestCase):
    def test_eagerness_and_offsets_load_clamped_and_survive_save_load_and_a_partial_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            path.write_text(json.dumps({"discord": {"enabled": True, "token": "t", "allowed_users": [1], "listen": {
                "chime": {"eagerness": 7, "eagerness_toward": {" @Mo ": 3, "123": "-0.4", "": 1, "x": "lots"}}}}}), "utf-8")
            cfg = core.load_config(path)
            chime = cfg["discord"]["listen"]["chime"]
            self.assertEqual((chime["eagerness"], chime["eagerness_toward"]), (1.0, {"mo": 1.0, "123": -0.4}))
            core.save_config(cfg, path)
            self.assertEqual(core.load_config(path), cfg)
            self.assertEqual(core.public_view(cfg)["discord"]["listen"]["chime"], chime)
        out = core.apply_update(cfg, {"discord": {"listen": {"chime": {"eagerness": "soon", "per_hour": 5}}}})
        self.assertEqual(out["discord"]["listen"]["chime"], {**chime, "eagerness": 0.5, "per_hour": 5})
        self.assertEqual(core.listen_settings({}).chime.eagerness, 0.5)


@needs_discord
class SaveRoute(unittest.IsolatedAsyncioTestCase):
    async def test_the_setup_save_route_stores_the_chime_knobs_and_hands_them_to_the_running_bots(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"

            class Running:
                cfg, applied = core.default_config(), []

                def save(self):
                    core.save_config(self.cfg, path)

                async def apply(self):
                    self.applied.append(self.cfg["discord"]["listen"]["chime"])

                def status(self):
                    return {"ok": True, **core.public_view(self.cfg)}

            running = Running()
            async with test_utils.TestClient(test_utils.TestServer(service.build_app(running))) as client:
                response = await client.post("/api/config", json={"discord": {"listen": {"chime": {
                    "cooldown_s": 60, "per_hour": 6, "eagerness": 0.8, "eagerness_toward": {"@Kiri": 0.2}}}}})
                shown = (await response.json())["discord"]["listen"]["chime"]
            want = {"cooldown_s": 60.0, "per_hour": 6, "eagerness": 0.8, "eagerness_toward": {"kiri": 0.2}}
            self.assertEqual({k: shown[k] for k in want}, want)
            self.assertEqual(core.load_config(path)["discord"]["listen"]["chime"], shown)
            self.assertEqual(running.applied, [shown])


class AdvisorConfigFields(unittest.TestCase):
    def test_the_advisor_fields_load_trimmed_and_clamped_and_never_stays_the_default(self):
        self.assertEqual(core.listen_settings({}).chime.advisor, "never")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            path.write_text(json.dumps({"discord": {"enabled": True, "token": "t", "allowed_users": [1], "listen": {
                "enabled": True, "chime": {"enabled": True, "advisor": "decide", "advisor_url": " http://127.0.0.1:8610/v1/ ",
                                           "advisor_timeout_s": 600}}}}), "utf-8")
            chime = core.load_config(path)["discord"]["listen"]["chime"]
            self.assertEqual({k: chime[k] for k in ("advisor", "advisor_url", "advisor_timeout_s")},
                             {"advisor": "decide", "advisor_url": "http://127.0.0.1:8610/v1", "advisor_timeout_s": 30})
            self.assertEqual(core.public_view(core.load_config(path))["discord"]["listen"]["chime"], chime)

    def test_a_leftover_advisor_model_loads_without_complaint_and_is_not_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            path.write_text(json.dumps({"discord": {"enabled": True, "token": "t", "allowed_users": [1], "listen": {
                "enabled": True, "chime": {"enabled": True, "advisor": "decide", "advisor_url": "http://127.0.0.1:8610/v1",
                                           "advisor_model": "Bolt-E4B", "eagerness": 0.6}}}}), "utf-8")
            with self.assertNoLogs("messengers", "WARNING"):
                cfg = core.load_config(path)
            chime = cfg["discord"]["listen"]["chime"]
            self.assertEqual((chime["enabled"], chime["advisor"], chime["eagerness"]), (True, "decide", 0.6))
            self.assertNotIn("advisor_model", chime)
            self.assertEqual(core.listen_settings(cfg["discord"]["listen"]).chime.advisor, "decide")


def bolt_chime(url):
    return {"enabled": True, "advisor": "bolt", "advisor_url": url, "advisor_model": "Bolt-E4B"}


class RetiredAdvisor(unittest.TestCase):
    def test_a_file_that_still_says_bolt_logs_one_error_naming_decide_and_turns_chime_in_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            path.write_text(json.dumps({"discord": {"enabled": True, "token": "t", "allowed_users": [1], "listen": {
                "enabled": True, "chime": bolt_chime("http://127.0.0.1:8611/v1")}}}), "utf-8")
            with self.assertLogs("messengers", "ERROR") as logs:
                cfg = core.load_config(path)
            self.assertEqual(len(logs.output), 1)
            self.assertIn("bolt", logs.output[0])
            self.assertIn("decide", logs.output[0])
            self.assertEqual(core.listen_settings(cfg["discord"]["listen"]).chime.advisor, "never")
            core.save_config(cfg, path)
            with self.assertLogs("messengers", "ERROR"):          # a save does not quietly fix the file
                self.assertEqual(core.load_config(path), cfg)


class RetiredAdvisorOnTheChannel(DecideChannel):
    p_yes = 0.99

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cfg["discord"]["listen"]["chime"] = {**bolt_chime(self.stub.url), **self.pacing, "eagerness": 1.0}
        await self.bot.stop()
        await self.start_bot()

    async def test_she_stays_quiet_and_no_server_is_asked_until_the_advisor_is_changed(self):
        self.assertEqual(await self.overheard("anyone know what quantization does?", at=1000), [])
        self.assertEqual(self.stub.chats(), [])


def retired_chime(url):
    return {"enabled": True, "judge": "decide", "judge_url": url, "judge_model": "Bolt-E4B", "judge_timeout_s": 2}


class RetiredKeys(unittest.TestCase):
    def test_a_file_with_the_retired_keys_logs_one_error_naming_the_new_keys_and_turns_chime_in_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            path.write_text(json.dumps({"discord": {"enabled": True, "token": "t", "allowed_users": [1], "listen": {
                "enabled": True, "chime": retired_chime("http://127.0.0.1:8611/v1")}}}), "utf-8")
            with self.assertLogs("messengers", "ERROR") as logs:
                cfg = core.load_config(path)
            self.assertEqual(len(logs.output), 1)
            for key in ("advisor", "advisor_url", "advisor_timeout_s"):
                self.assertIn(key, logs.output[0])
            self.assertEqual(core.listen_settings(cfg["discord"]["listen"]).chime.advisor, "never")
            self.assertEqual(core.public_view(cfg)["discord"]["listen"]["chime"]["advisor"], "never")
            core.save_config(cfg, path)
            with self.assertLogs("messengers", "ERROR"):
                self.assertEqual(core.load_config(path), cfg)


class RetiredKeysOnTheChannel(DecideChannel):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cfg["discord"]["listen"]["chime"] = {**retired_chime(self.stub.url), **self.pacing}
        await self.bot.stop()
        await self.start_bot()

    async def test_she_stays_quiet_and_no_server_is_asked_until_the_keys_are_renamed(self):
        self.assertEqual(await self.overheard("anyone know what quantization does?", at=1000), [])
        self.assertEqual(self.stub.chats(), [])


if __name__ == "__main__":
    unittest.main()
