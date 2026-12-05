"""A deep reply written as one JSON object of sections speaks only its speech (2026-11-10, Gemma 4 26B)."""
import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _po_support import extract_webui, prepare_prompt_namespace  # noqa: E402,F401
import po_contract as pc                                          # noqa: E402  (brain copy)
import hane_parser as hp                                          # noqa: E402

spec = importlib.util.spec_from_file_location("speech_po_contract", ROOT / "speech" / "po_contract.py")
spc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spc)

THOUGHT = "我看着屏幕上他那句带点挑衅又带点调皮的提问，忍不住轻笑出声。"
ACTION = "I lean back against my pillow, letting out a soft, amused breath."
LINES = ["Oh, is that the real question now?", "Now, go to bed. For real this time. Goodnight!"]
RAW = json.dumps({"thought": THOUGHT, "action": ACTION,
                  "speech": f'[casual_playful]"{LINES[0]}" [casual_smirking]"{LINES[1]}"'}, ensure_ascii=False, indent=2)


def streamed(raw, step):
    ex = hp.DeepSpeechExtractor()
    parts = []
    for i in range(0, len(raw), step):
        parts.extend(ex.feed(raw[i:i + step]))
    parts.extend(ex.flush())
    return " ".join("".join(t for _, t in parts).split()), ex.segments


class JsonReplyTests(unittest.TestCase):
    def test_json_sections_speak_only_the_speech(self):
        for mod in (pc, spc):
            deep = mod.extract_deep(RAW)
            self.assertEqual(deep["speech"], " ".join(LINES), mod.__name__)
            self.assertIn(THOUGHT, deep["thought"])
            self.assertIn(ACTION, deep["thought"])
            self.assertNotIn('"thought"', deep["thought"])

    def test_the_stream_says_what_the_brain_posts(self):
        for step in (1, 7):
            spoken, segments = streamed(RAW, step)
            self.assertEqual(spoken, " ".join(LINES), step)
            self.assertEqual(segments, pc.extract_deep(RAW)["segments"], step)

    def test_plain_speech_in_json_gets_the_default_tone(self):
        raw = json.dumps({"speech": "Goodnight, Sam.", "thought": "他终于要睡了。"}, ensure_ascii=False)
        deep = pc.extract_deep(raw)
        self.assertEqual(deep["speech"], "Goodnight, Sam.")
        self.assertEqual(deep["segments"][0]["tone"], pc.DEFAULT_EMOTION)

    def test_a_reply_that_is_not_json_is_unchanged(self):
        raw = '[casual_smile]"{curly} is fine."'
        self.assertEqual(pc.normalize_deep_raw(raw), raw)


if __name__ == "__main__":
    unittest.main()
