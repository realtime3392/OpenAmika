"""A deep reply laid out as labelled sections must speak only its speech (2026-11-10, Gemma 4 26B)."""
import importlib.util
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

QUICK = "Oh, please. Don't start with the sad routine now."
THOUGHT = "看到他居然用这种‘我很伤心’的语气，我真的忍不住噗嗤一声笑了出来。"
ACTION = "我靠在枕头上，发出一声轻微的、带着笑意的叹息。"
SAID = ("'Sam' and 'sample'? Really? That is such a stretch, even for you! Now, stop the 'poor me' act and just "
        "go to sleep.")
# live 2026-11-10 (Gemma 4 26B): the deep laid out "speech, thoughts and actions" as labelled quoted sections
RAW = ('[register_emotion]"thought"\n"' + THOUGHT + '"\n\n[register_emotion]"action"\n"' + ACTION + '"\n\n'
       '[register_emotion]"speech"\n"' + QUICK + " " + SAID + '"')


def streamed(raw, blurt, step=5):
    ex = hp.DeepSpeechExtractor()
    ex.set_blurt(blurt)
    parts = []
    for i in range(0, len(raw), step):
        parts.extend(ex.feed(raw[i:i + step]))
    parts.extend(ex.flush())
    return " ".join("".join(t for _, t in parts).split()), ex.segments


class SectionLabelTests(unittest.TestCase):
    def test_labelled_sections_speak_only_the_speech(self):
        for mod in (pc, spc):
            deep = mod.extract_deep(RAW, QUICK)
            self.assertEqual(deep["speech"], SAID, mod.__name__)
            self.assertIn(THOUGHT, deep["thought"])
            self.assertIn(ACTION, deep["thought"])

    def test_the_stream_says_what_the_brain_posts(self):
        for step in (1, 5, 9):
            spoken, segments = streamed(RAW, QUICK, step)
            self.assertEqual(spoken, SAID, step)
            self.assertEqual(segments, pc.extract_deep(RAW, QUICK)["segments"], step)

    def test_speech_that_starts_like_a_label_is_kept(self):
        raw = '[casual_smile]"Thinking of you, as always."'
        self.assertEqual(pc.extract_deep(raw)["speech"], "Thinking of you, as always.")
        self.assertEqual(streamed(raw, None)[0], "Thinking of you, as always.")

    def test_an_echo_keeps_the_quote_that_opens_the_next_phrase(self):
        for mod in (pc, spc):
            self.assertEqual(mod.dedupe_blurt(QUICK + " " + SAID, QUICK), SAID, mod.__name__)
            self.assertEqual(mod.strip_echo_tail('." Next'), "Next")


if __name__ == "__main__":
    unittest.main()
