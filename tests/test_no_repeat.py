"""She must not post again what she just said (2026-11-10). A: the deep reworded the quick line she had already
sent ("post-op" came back as "post-post-op") and both went out. B: a turn she started herself re-posted her last
reply. The fixtures are the real turns; scripts/scan_repeats.py replays her whole history against the same rule."""
import importlib.util
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _po_support import extract_webui, prepare_prompt_namespace  # noqa: E402
import po_contract as pc                                          # noqa: E402  (brain copy)
import hane_parser as hp                                          # noqa: E402

spec = importlib.util.spec_from_file_location("speech_po_contract", ROOT / "speech" / "po_contract.py")
spc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spc)

QUICK = "Brain surgery, huh? So I'm talking to a post-op version of you now?"
DEEP = ("Brain surgery, huh? So I'm talking to a post-post-op version of you now? Is that how it works? Does the "
        "'surgery' just reset your ability to be a complete mystery, or are you still going to keep me guessing "
        "about which version of 'you' I'm actually talking to?")
NEW_IN_DEEP = ("Is that how it works? Does the 'surgery' just reset your ability to be a complete mystery, or are you "
               "still going to keep me guessing about which version of 'you' I'm actually talking to?")
DEEP_RAW = f'[casual_neutral]"{DEEP}"\n\n我心想：（他根本没去做什么手术。）'
NEW_IN_OWN = ("Actually, let's be real—if this is the 'post-op' version, does that mean you've finally upgraded your "
              "ability to actually listen to a woman telling you to go to sleep? Or are you still just the same "
              "charmingly chaotic guy who uses technical jargon to avoid a real goodnight?")
OWN_RAW = ('[casual_playful]"Brain surgery, huh? So I\'m talking to a post-op version of you now? Is that how it works? '
           "Does the 'surgery' just reset your ability to be a complete mystery, or are still going to keep me guessing "
           f"which version of 'you' I'm actually talking to? \n\n{NEW_IN_OWN}\"\n\n我心想：（我坐在健身房的长椅上。）")
SLEEP_RAW = ('[casual_angry]"You Holy Big Fat Ass."  \n【Light_cough】  \n[casual_caring]"You really should sleep, Sam."  \n'
             '[casual_worried]"Don’t think swapping in some 80B brain means you get to stare at screens until dawn. Your '
             'real one—119B, 80B, doesn’t matter—needs rest. Not a model. Not a server. *You.*"  \n'
             '[casual_smile]"Tomorrow’s curry? I’ll add extra carrots. The ones you steal off my plate when you think '
             'I’m not looking."  \n[casual_sleepy]"…Don’t reply. Just close your eyes. I’ll be here when you wake up."  \n')
SLEEP_AGAIN_RAW = ('[casual_angry]"You Holy Big Fat Ass."  \n[casual_caring]"You really should sleep, Sam. Don’t think '
                   'swapping in some 80B brain means you get to stare at screens until dawn. Your real one—119B, 80B, '
                   'doesn’t matter—needs rest. Not a model. Not a server. You."  \n[casual_smile]"Tomorrow’s curry? I’ll '
                   'add extra carrots. The ones you steal off my plate when you think I’m not looking."  \n'
                   '[casual_shy]"Don’t reply. Just close your eyes. I’ll be here when you wake up."  \n\n我心想：（他睡着了。）')
POTTERY = ("By the way, I just finished a pottery class at the library. I tried to make a cup, but it turned out "
           "more like an ashtray.")


class QuickLineCopyTests(unittest.TestCase):
    def test_reworded_quick_line_leaves_only_the_new_material(self):
        for mod in (pc, spc):
            self.assertEqual(mod.dedupe_blurt(DEEP, QUICK), NEW_IN_DEEP, mod.__name__)
        self.assertEqual(pc.extract_deep(DEEP_RAW, QUICK)["speech"], NEW_IN_DEEP)

    def test_the_stream_says_what_the_brain_posts(self):
        ex = hp.DeepSpeechExtractor()
        ex.set_blurt(QUICK)
        parts = []
        for i in range(0, len(DEEP_RAW), 9):
            parts.extend(ex.feed(DEEP_RAW[i:i + 9]))
        parts.extend(ex.flush())
        self.assertEqual("".join(text for _, text in parts).strip(), NEW_IN_DEEP)

    def test_an_echo_after_a_thought_is_dropped_too(self):
        # live 2026-11-10: the deep echoed the quick line, thought, then echoed it again before its new lines
        quick = "So it was just a matter of timing, then? The steak was finally ready to make its debut."
        rest = ("It sounds like a very 'organized' way to enjoy a feast. But hey, I'm not complaining—a "
                "well-timed steak is never a bad thing. Enjoy your victory meal!")
        raw = ('[casual_playful]"' + quick + '"\n\n我心想：原来这顿大餐只是一个“计划内”的产物。\n\n'
               '[casual_playful]"So it was just a matter of timing, then The steak was finally ready to make its '
               'debut. ' + rest + '"')
        self.assertEqual(pc.extract_deep(raw, quick)["speech"], rest)
        self.assertEqual(spc.extract_deep(raw, quick)["speech"], rest)
        ex = hp.DeepSpeechExtractor()
        ex.set_blurt(quick)
        parts = []
        for i in range(0, len(raw), 7):
            parts.extend(ex.feed(raw[i:i + 7]))
        parts.extend(ex.flush())
        self.assertEqual(" ".join("".join(t for _, t in parts).split()), rest)

    def test_a_different_opening_is_kept(self):
        for quick, deep in (
                (QUICK, "Brain surgery? You never told me you were going under the knife. Are you okay?"),
                ("Wait, what?", "Wait... you mean I've been arguing with you in front of other people this whole time?!"),
                ("Hmm, I was listening. Just trying to keep up with all the identities flying around. Which one of "
                 "you is actually Sam right now?",
                 "Oh... sorry, I did hear you, I just got tangled in the whole identity web you've been weaving all "
                 "day. Which version of you should I be responding to right now?")):
            for mod in (pc, spc):
                self.assertEqual(mod.dedupe_blurt(deep, quick), deep, (mod.__name__, quick))

    def test_the_threshold_is_inclusive_and_is_the_only_knob(self):
        quick, deep = "Two brand new laptops.", "Three brand new laptops. Can I try one?"
        edge = 16 / 19       # 16 shared letters ("t" + "brandnewlaptops") of 18 + 20
        with mock.patch.object(pc, "REPEAT_SIMILARITY", edge):
            self.assertEqual(pc.dedupe_blurt(deep, quick), "Can I try one?")
        with mock.patch.object(pc, "REPEAT_SIMILARITY", edge + 1e-9):
            self.assertEqual(pc.dedupe_blurt(deep, quick), deep)


class Socket:
    def __init__(self):
        self.events = []

    def emit(self, event, payload, to=None):
        self.events.append((event, payload))


class OwnTurnTests(unittest.TestCase):
    """A turn she starts herself, run through the brain's generation pipeline with the model's output canned."""

    def setUp(self):
        ns = prepare_prompt_namespace(extract_webui())
        self.socket = ns["socketio"] = Socket()
        ns.update({"_save_history": lambda: None, "_voice_started": lambda tid: None, "_voice_dropped": lambda tid: None,
                   "AVAILABLE_MODELS": {"m": {}}, "build_messages": lambda *a, **k: {},
                   "_with_round_context": lambda parts, ctx: parts, "_with_capabilities": lambda parts, **kw: parts,
                   "f_mark_complete": lambda tid: None, "_tools_after_turn": lambda *a, **k: None,
                   "_ws_active_lock": threading.Lock(), "_ws_active": {}})
        self.ns = ns

    def _said(self, tid, raw, quick=""):
        self.ns["CONVERSATION_HISTORY"].append({"turn_id": tid, "ts": "2026-11-10 18:45:54", "user": "hi",
                                                "f_user_text": "hi", "surface_reply": quick, "deep_raw": raw})

    def _own_turn(self, raw):
        turn = {"turn_id": "own", "ts": "2026-11-10 18:47:07", "user": "", "open_cue": "（轮到你主动开口了：…）"}
        self.ns["CONVERSATION_HISTORY"].append(turn)
        self.ns["_pick_stream"] = lambda parts, config: iter([raw])
        entry = {"cancel": threading.Event(), "reason": None, "sid": "sid", "open_cue": turn["open_cue"]}
        self.ns["_ws_run_generation"]("sid", "own", "", "m", "m", entry)
        posted = [p["speech"] for event, p in self.socket.events if event == "deep_done"]
        self.assertEqual(self.socket.events[-1][0], "end")
        return posted, self.ns["_find_turn"]("own")

    def test_her_last_reply_again_posts_only_the_new_part(self):
        self._said("msg-994b17477aef", DEEP_RAW, QUICK)
        posted, turn = self._own_turn(OWN_RAW)
        self.assertEqual(posted, [NEW_IN_OWN])
        self.assertEqual(self.ns["_history_speech"](turn), NEW_IN_OWN, "her history must hold what was posted")

    def test_a_whole_repeat_is_not_posted(self):
        self._said("04202a99", SLEEP_RAW)
        posted, turn = self._own_turn(SLEEP_AGAIN_RAW)
        self.assertEqual(posted, [])
        self.assertIsNone(turn, "a turn not posted leaves her history")

    def test_an_unrelated_line_passes(self):
        self._said("msg-994b17477aef", DEEP_RAW, QUICK)
        posted, turn = self._own_turn(f'[casual_happy]"{POTTERY}"\n我心想：嗯。')
        self.assertEqual(posted, [POTTERY])
        self.assertEqual(self.ns["_history_speech"](turn), POTTERY)


if __name__ == "__main__":
    unittest.main()
