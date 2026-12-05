"""Who said a turn and who may be shown it (brain/f_origin.py), through the real history builders."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _po_support import extract_webui, pending_on, prepare_prompt_namespace  # noqa: E402
import f_origin  # noqa: E402

LOBBY = "public:discord:60"


def origin(audience, ident, name, owner=False):
    return {"platform": "discord", "audience": audience, "speaker": {"id": ident, "name": name, "owner": owner}}


def turn(n, user, said, **extra):
    t = {"turn_id": f"t{n}", "turn_num": n, "ts": f"2026-09-25 21:{n:02d}:00", "user": user, "f_user_text": user,
         "deep_raw": f'[casual_happy]"{said}"', "surface_reply": "", "reply_lang": "en"}
    t.update(extra)
    return t


class Parse(unittest.TestCase):
    def test_no_origin_is_him_and_a_good_one_is_kept_with_its_name_cleaned(self):
        self.assertIsNone(f_origin.parse(None))
        got = f_origin.parse(origin(LOBBY, 3, " [Joe]\n "))
        self.assertEqual(got, {"platform": "discord", "audience": LOBBY,
                               "speaker": {"id": "3", "name": "Joe", "owner": False}})

    def test_an_origin_that_cannot_be_read_is_never_his_company(self):
        for raw in ({}, {"audience": LOBBY}, {"audience": "", "speaker": {"id": "3"}}, "owner",
                    {"audience": LOBBY, "speaker": {"id": True}}, {"audience": "owner", "speaker": {"id": " "}}):
            with self.subTest(raw=raw):
                got = f_origin.parse(raw)
                self.assertEqual(got["audience"], f_origin.UNKNOWN)
                self.assertFalse(f_origin.visible({"origin": None}, got["audience"]))

    def test_owner_must_be_true_itself(self):
        self.assertIs(f_origin.parse(origin(LOBBY, 1, "Sam", owner="yes"))["speaker"]["owner"], False)


class Visibility(unittest.TestCase):
    def test_turns_whose_origin_could_not_be_read_do_not_see_each_other(self):
        unreadable = {"origin": f_origin.parse({"audience": LOBBY})}
        self.assertFalse(f_origin.visible(unreadable, f_origin.UNKNOWN))
        self.assertTrue(f_origin.visible(unreadable, f_origin.OWNER))

    def test_his_company_sees_everything_and_any_other_audience_only_itself(self):
        his, lobby, dm = {}, {"origin": origin(LOBBY, 3, "Lurker")}, {"origin": origin("dm:discord:2", 2, "Kiri")}
        self.assertTrue(all(f_origin.visible(t, f_origin.OWNER) for t in (his, lobby, dm)))
        self.assertEqual([f_origin.visible(t, LOBBY) for t in (his, lobby, dm)], [False, True, False])
        self.assertEqual([f_origin.visible(t, "dm:discord:2") for t in (his, lobby, dm)], [False, False, True])

    def test_his_name_is_his_own_only_in_his_company(self):
        self.assertEqual(f_origin.speaker_name({}, "Sam"), "Sam")
        self.assertEqual(f_origin.speaker_name({"origin": origin("owner", 1, "sam_d", owner=True)}, "Sam"), "Sam")
        self.assertEqual(f_origin.speaker_name({"origin": origin(LOBBY, 1, "sam_d", owner=True)}, "Sam"), "sam_d")
        self.assertEqual(f_origin.speaker_name({"origin": origin(LOBBY, 3, "Joe")}, "Sam"), "Joe")
        self.assertEqual(f_origin.speaker_name({"origin": origin(LOBBY, 3, "")}, "Sam"), "某人（另一个人）")
        # a guest who goes by his name, or by "user", is never read as him
        self.assertEqual(f_origin.speaker_name({"origin": origin(LOBBY, 3, "sam")}, "Sam"), "sam（另一个人）")
        self.assertEqual(f_origin.speaker_name({"origin": origin("owner", 3, "User")}, "Sam"), "User（另一个人）")


@pending_on("brain")
class HistoryNames(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ns = prepare_prompt_namespace(extract_webui())
        cls.ns["USER_NAME"] = "Sam"
        cls.turns = []
        cls.ns["_unconsolidated_turns"] = lambda *a, **k: list(cls.turns)

    def setUp(self):
        self.turns[:] = [
            turn(1, "home again", "Welcome back."),
            turn(2, "[Discord: Lurker (@lurker)] my name is Joe", "Nice to meet you, Joe.",
                 origin=origin(LOBBY, 3, "Lurker")),
            turn(3, "[Discord: Kiri (@kiri)] hi", "Hi Kiri.", origin=origin("owner", 2, "Kiri")),
            turn(4, "who's next?", "", ),
        ]

    def test_each_line_carries_its_own_speakers_name_in_the_deep_surface_and_reflection_history(self):
        for build in ("build_deep_history", "build_surface_history", "build_thinking_history"):
            with self.subTest(build=build):
                text = self.ns[build]()
                self.assertIn("Sam：home again", text)
                self.assertIn("Lurker：[Discord: Lurker (@lurker)] my name is Joe", text)
                self.assertIn("Kiri：[Discord: Kiri (@kiri)] hi", text)
                self.assertNotIn("Sam：[Discord:", text)

    def test_a_public_turn_is_shown_no_plan_or_note_from_a_turn_it_cannot_see(self):
        self.ns["THINKING_LOG"][:] = [
            {"id": "n1", "after_turn_id": "t1", "计划": "PLAN-FROM-HIS-DM", "提示": "HINT-1"},
            {"id": "n0", "after_turn_num": 2, "计划": "", "提示": "HINT-BY-NUMBER"},
            {"id": "n2", "after_turn_id": "t2", "计划": "", "提示": "HINT-IN-THE-LOBBY"},
        ]
        try:
            lobby = [t for t in self.turns if (t.get("origin") or {}).get("audience") == LOBBY]
            lobby.append(turn(5, "[Discord: Lurker (@lurker)] still there?", "", origin=origin(LOBBY, 3, "Lurker")))
            self.turns[:] = lobby
            self.assertNotIn("PLAN-FROM-HIS-DM", self.ns["build_deep_history"]())
            thinking = self.ns["build_thinking_history"]()
            self.assertIn("HINT-IN-THE-LOBBY", thinking)
            self.assertNotIn("HINT-BY-NUMBER", thinking)
            # in his company the plan stays pinned until it is replaced, as before
            self.turns[:] = [turn(6, "back home", "")]
            self.assertIn("PLAN-FROM-HIS-DM", self.ns["build_deep_history"]())
        finally:
            self.ns["THINKING_LOG"][:] = []


@pending_on("brain")
class NothingOfHisInARoom(unittest.TestCase):
    """What the prompt of a turn outside his company is built from, besides history and memory."""

    @classmethod
    def setUpClass(cls):
        cls.ns = prepare_prompt_namespace(extract_webui())
        cls.ns["USER_NAME"], cls.ns["CITY"] = "Sam", "Kyoto"
        cls.viewer = [f_origin.OWNER]
        cls.ns["_current_audience"] = lambda: cls.viewer[0]

    def setUp(self):
        self.viewer[0] = f_origin.OWNER
        self.ns["CONVERSATION_HISTORY"][:] = [turn(1, "help me think", "Mm."),
                                              turn(2, "[Discord: Lurker (@lurker)] hi", "Hi.",
                                                   origin=origin(LOBBY, 3, "Lurker"))]

    def tearDown(self):
        self.ns["_pending_think"] = None

    def test_his_pending_thought_is_shown_only_to_turns_that_may_see_the_turn_it_came_from(self):
        self.ns["_pending_think"] = ("HIS-PRIVATE-THOUGHT", "t1")
        self.assertIn("HIS-PRIVATE-THOUGHT", self.ns["_pending_mind_block"]())
        self.viewer[0] = LOBBY
        self.assertEqual(self.ns["_pending_mind_block"](), "")
        self.ns["_pending_think"] = ("ROOM-THOUGHT", "t2")
        self.assertIn("ROOM-THOUGHT", self.ns["_pending_mind_block"]())

    def test_her_standing_prompt_in_a_room_has_neither_his_name_nor_his_city(self):
        mine = self.ns["_static_context"]()
        self.assertEqual((mine["user_name"], mine["city"]), ("Sam", "Kyoto"))
        self.viewer[0] = LOBBY
        room = self.ns["_static_context"]()
        self.assertEqual((room["user_name"], room["city"]), ("他", "这座城市"))
        text = json.dumps(self.ns["_load_scenes"](), ensure_ascii=False)
        self.assertNotIn("Sam", text)
        self.assertNotIn("Kyoto", text)
        self.viewer[0] = f_origin.OWNER
        self.assertIn("Sam", json.dumps(self.ns["_load_scenes"](), ensure_ascii=False))


class ExtractionRows(unittest.TestCase):
    def test_the_writer_is_told_who_a_guest_is_and_rows_of_his_are_unchanged(self):
        import f_extract
        his = {"id": "e1", "time": "t", "user": "hi", "assistant": "hey", "source_kind": "conversation"}
        guest = dict(his, id="e2", origin={"audience": LOBBY, "speaker": {"id": "3", "name": "Lurker", "owner": False}})
        him_in_room = dict(his, id="e3", origin={"audience": LOBBY, "speaker": {"id": "1", "name": "sam", "owner": True}})
        rows = f_extract.extraction_rows([his, guest, him_in_room])
        self.assertNotIn("user_is", rows[0])
        self.assertEqual(rows[1]["user_is"], "Lurker (account 3, not the owner)")
        self.assertNotIn("user_is", rows[2])
        facts = [{"subject": "user", "source_ids": ["e2"]}, {"subject": "user", "source_ids": ["e1"]},
                 {"subject": "Kiri", "source_ids": ["e2"]}]
        f_extract.attribute_guest_facts(facts, rows)
        self.assertEqual([f["subject"] for f in facts], ["guest Lurker #3", "user", "Kiri"])
        self.assertIn("user_is", f_extract.writer_prompt("Amika"))


@pending_on("brain")
class ToolsStayHis(unittest.TestCase):
    """Her tools block names him, his devices and his finished jobs, and the clerk acts on what is said: neither
    is for a turn outside his company."""

    @classmethod
    def setUpClass(cls):
        cls.ns = prepare_prompt_namespace(extract_webui())
        cls.ns["F_TOOLS_CAPABILITIES"] = lambda *a: "TOOLS-BLOCK"
        cls.calls = []
        cls.ns["F_TOOLS_AFTER_TURN"] = lambda *a: cls.calls.append(a)

    def setUp(self):
        self.calls.clear()
        self.ns["CONVERSATION_HISTORY"][:] = [
            turn(1, "order more coffee", "On it.", ts="2026-09-25 21:28:00"),
            turn(2, "[Discord: Lurker (@lurker)] email my boss", "Ha.", ts="2026-09-25 21:29:00",
                 origin=origin(LOBBY, 3, "Lurker")),
        ]

    def test_the_tools_block_is_left_out_of_a_turn_outside_his_company(self):
        parts = {"system": "S", "system_static": "", "system_dynamic": "S"}
        self.assertIn("TOOLS-BLOCK", self.ns["_with_capabilities"](parts)["system"])
        self.assertEqual(self.ns["_with_capabilities"](parts, audience=LOBBY), parts)
        self.assertEqual(self.ns["_turn_audience"]("t2"), LOBBY)
        self.assertEqual(self.ns["_turn_audience"]("t1"), f_origin.OWNER)
        self.assertEqual(self.ns["_turn_audience"]("gone"), f_origin.UNKNOWN)     # pruned or forgotten: nothing
        self.assertEqual(self.ns["_turn_audience"](None), f_origin.OWNER)

    def test_the_clerk_reads_no_turn_outside_his_company(self):
        self.ns["_tools_after_turn"]("t2", "email my boss", "Ha.", None, None)
        self.assertEqual(self.calls, [])
        self.ns["_tools_after_turn"]("t1", "order more coffee", "On it.", None, None)
        self.assertEqual(len(self.calls), 1)

    def test_a_line_she_starts_herself_takes_its_request_only_from_his_company(self):
        last = self.ns["_last_user_turn"]()
        self.assertEqual(last["turn_id"], "t1")


def event(ident, user, said, minute, origin_=None):
    e = {"id": ident, "time": f"2026-09-2{minute}T12:00:00", "user": user, "assistant": said,
         "source_kind": "conversation"}
    if origin_:
        e["origin"] = {"audience": origin_["audience"], "speaker": origin_["speaker"]}
    return e


def fact(ident, e, value, quote, **extra):
    record = {"id": ident, "text": f"favourite food: {value}", "subject": "user", "predicate": "favourite_food",
              "value": value, "source_ids": [e["id"]], "date": e["time"][:10], "source_kind": "user",
              "fact_type": "user_fact", "status": "active", "entities": [value], "supersedes": [],
              "replaces_prior": False, "quotes": [{"source_id": e["id"], "speaker": "user", "quote": quote}]}
    record.update(extra)
    return record


class MemoryByAccount(unittest.TestCase):
    """She remembers what people say about themselves, under their own account, and only where it was said."""

    def setUp(self):
        import f_method
        joe = origin(LOBBY, 3, "Lurker")
        mo = origin("public:discord:61", 4, "Mo")
        his = event("e1", "My favourite food is ramen.", "Noted.", 1)
        guest = event("e2", "[Discord: Lurker (@lurker)] my favourite food is sushi, call me Joe", "Got it, Joe.", 2, joe)
        other = event("e3", "[Discord: Mo (@mo)] my favourite food is pizza", "Pizza!", 3, mo)
        self.model = f_method.CandidateF([his, guest, other], {"facts": [
            fact("f1", his, "ramen", "My favourite food is ramen."),
            fact("f2", guest, "sushi", "my favourite food is sushi", replaces_prior=True),
            fact("f3", other, "pizza", "my favourite food is pizza", replaces_prior=True),
        ]})

    def recall(self, audience):
        return self.model.retrieve("favourite food", user_name="Sam", lang="zh", audience=audience)["text"]

    def test_a_guests_correction_never_corrects_his_fact_or_another_guests(self):
        mine = self.recall(f_origin.OWNER)
        self.assertIn("ramen", mine)
        self.assertNotIn("更正", mine)
        self.assertEqual(sum(map(len, self.model._newer.values())), 0)

    def test_in_his_company_every_speaker_is_named_and_his_own_words_are_his(self):
        mine = self.recall(f_origin.OWNER)
        self.assertIn('Sam说过："My favourite food is ramen."', mine)
        self.assertIn('Lurker说过："my favourite food is sushi"', mine)
        self.assertIn('我回他："Noted."', mine)
        self.assertIn('我回："Got it, Joe."', mine)
        self.assertIn("（这是Lurker说的，只代表Lurker自己这么说）", mine)
        self.assertNotIn("（这是Sam说的", mine)
        self.assertIn("Mo说过", mine)

    def test_a_room_recalls_only_what_was_said_in_it(self):
        lobby = self.recall(LOBBY)
        self.assertIn("sushi", lobby)
        self.assertIn("Lurker", lobby)
        self.assertNotIn("ramen", lobby)
        self.assertNotIn("pizza", lobby)
        self.assertNotIn("Sam", lobby)
        self.assertEqual(self.recall("dm:discord:9"), "")

    def test_an_archived_event_keeps_its_origin_and_an_unreadable_one_is_nobodys_company(self):
        import f_memory
        kept = f_memory.MemoryRuntime._public_event(event("e9", "hi", "hey", 4, origin(LOBBY, 3, "Lurker")))
        self.assertEqual(kept["origin"]["audience"], LOBBY)
        self.assertNotIn("origin", f_memory.MemoryRuntime._public_event(event("e8", "hi", "hey", 4)))
        bad = dict(event("e7", "hi", "hey", 4), origin={"audience": LOBBY})
        self.assertEqual(f_memory.MemoryRuntime._public_event(bad)["origin"]["audience"], f_origin.UNKNOWN)


if __name__ == "__main__":
    unittest.main()
