#!/usr/bin/env python3
"""What po_contract.REPEAT_SIMILARITY changes in her saved turns, so a threshold can be checked against real data.

    envs/brain/bin/python scripts/scan_repeats.py COPY.json [COPY.json ...] [--threshold 0.75] [--sweep]

Pass copies of brain/memories/conversations.json; they are only read. Turns from several files are merged by
turn_id in time order, then replayed the way the brain would have handled them:
  A  a turn with a quick line whose deep speech changes once reworded copies of the quick line are dropped
  B  a turn she started herself that repeats one of her last turns: not posted, or posted with only the new part
     (a turn not posted leaves the history, as it does live, so later turns are checked against what she said)
The brain's own code decides (po_contract, and webui's _unrepeated and _history_speech through the tests' webui
extractor). The script exits 1 when a turn in MUST_CATCH is left as it was.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from _po_support import extract_webui, prepare_prompt_namespace  # noqa: E402
import po_contract as pc  # noqa: E402

MUST_CATCH = {"msg-994b17477aef": "A", "5658d5c4-e1e3-41d7-b7c4-5758911946a4": "B",
              "7a1e5b9e-87e1-4b79-a0ef-117be7f9a877": "B"}


def load(paths):
    turns = {}
    for path in paths:
        for t in json.loads(Path(path).read_text(encoding="utf-8"))["turns"]:
            turns.setdefault(t["turn_id"], t)
    return sorted(turns.values(), key=lambda t: t.get("ts", ""))


def exact_rule_only(raw, quick):
    keep, pc.REPEAT_SIMILARITY = pc.REPEAT_SIMILARITY, 2.0     # above any ratio: no reworded copy is dropped
    try:
        return pc.extract_deep(raw, quick)["speech"]
    finally:
        pc.REPEAT_SIMILARITY = keep


def replay(turns, threshold):
    pc.REPEAT_SIMILARITY = threshold
    ns = prepare_prompt_namespace(extract_webui())
    history = ns["CONVERSATION_HISTORY"]
    a_rows, b_rows, quick_turns, own_turns = [], [], 0, 0
    for t in turns:
        t = {k: v for k, v in t.items() if k != "said_before"}
        history.append(t)
        raw, quick = t.get("deep_raw") or "", (t.get("surface_reply") or "").strip()
        if raw and quick:
            quick_turns += 1
            before, after = exact_rule_only(raw, quick), pc.extract_deep(raw, quick)["speech"]
            if before != after:
                a_rows.append({"turn": t, "quick": quick, "before": before, "after": after})
        if raw and t.get("open_cue"):
            own_turns += 1
            before = ns["_history_speech"](t)
            said, rest = ns["_unrepeated"](t["turn_id"], raw)
            if said is not None:
                b_rows.append({"turn": t, "said": said, "before": before, "after": rest})
                if rest:
                    t["said_before"] = said
                else:
                    history.remove(t)
    return a_rows, b_rows, quick_turns, own_turns


def short(text, n=170):
    text = " ".join((text or "").split())
    return repr(text if len(text) <= n else text[:n] + "…")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+", help="copies of conversations.json")
    ap.add_argument("--threshold", type=float, default=pc.REPEAT_SIMILARITY)
    ap.add_argument("--sweep", action="store_true", help="counts at thresholds 0.60 … 0.95 as well")
    args = ap.parse_args()
    turns = load(args.paths)
    a_rows, b_rows, quick_turns, own_turns = replay(turns, args.threshold)
    print(f"{len(turns)} turns from {len(args.paths)} file(s), threshold {args.threshold:.2f}")
    print(f"A: {len(a_rows)} of {quick_turns} turns with a quick line change")
    for r in a_rows:
        t = r["turn"]
        print(f"  A {t['turn_id']}  {t['ts']}\n      quick line: {short(r['quick'])}\n"
              f"      before:     {short(r['before'])}\n      after:      {short(r['after'])}")
    skipped = sum(1 for r in b_rows if not r["after"])
    print(f"B: {len(b_rows)} of {own_turns} turns she started herself change "
          f"({skipped} not posted, {len(b_rows) - skipped} posted with only the new part)")
    for r in b_rows:
        t = r["turn"]
        print(f"  B {t['turn_id']}  {t['ts']}  {'not posted' if not r['after'] else 'new part only'}\n"
              f"      repeats:    {short(r['said'])}\n      before:     {short(r['before'])}\n"
              f"      after:      {short(r['after'])}")
    if args.sweep:
        print("sweep: threshold  A  B(not posted)")
        for step in range(60, 100, 5):
            a, b, _, _ = replay(turns, step / 100)
            print(f"       {step / 100:.2f}      {len(a):<3}{len(b)}({sum(1 for r in b if not r['after'])})")
    changed = {r["turn"]["turn_id"]: "A" for r in a_rows} | {r["turn"]["turn_id"]: "B" for r in b_rows}
    present = {t["turn_id"] for t in turns}
    missed = [tid for tid, rule in MUST_CATCH.items() if tid in present and changed.get(tid) != rule]
    for tid in missed:
        print(f"MISSED: {tid} should change under rule {MUST_CATCH[tid]}")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
