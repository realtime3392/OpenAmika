"""Run the decide chime-in advisor against the labeled cases and report how the decider decides at each eagerness.

    envs/speech/bin/python scripts/eval_chime_advisor.py [--url http://127.0.0.1:8613/v1]
        [--runs 2] [--timeout 2] [--gap 0.3] [--cases tests/fixtures/chime_cases.json]
        [--eagerness 0,0.1,0.2,0.3,0.4,0.5,0.6,0.7,0.8,0.9,0.95,0.99,1]

Every case is asked once per run, one request at a time and --gap seconds apart, through the same ask_decide
the service uses. P(YES) does not depend on eagerness, so one pass is swept over every --eagerness value with
the service's own ChimeDecider. Prints a confusion matrix at the default eagerness (per run and over all calls),
run-to-run agreement, latency (median, p95, max), the calls that got no answer, the sweep (recall and
false-positive rate per eagerness), P(YES) per case, and each case the default gets wrong.
"""
import argparse
import asyncio
import dataclasses
import json
import math
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "messengers"))

from core import ChimeAsk, ChimeDecider, ChimeSettings, Said, chime_breakpoint  # noqa: E402
from advisors import ask_decide  # noqa: E402


def load_asks(path):
    data = json.loads(Path(path).read_text("utf-8"))
    people = {handle: {"id": i, "handle": handle, "name": name} for i, (handle, name) in enumerate(data["people"].items(), 1)}

    def said(row, at):
        return Said(people[row[0]], row[1], float(at))

    return [(case, ChimeAsk(tuple(data["names"]), tuple(said(r, i) for i, r in enumerate(case["lines"])),
                            said(case["said"], len(case["lines"])))) for case in data["cases"]]


def confusion(pairs):
    cells = {"TP": 0, "FP": 0, "FN": 0, "TN": 0}
    for label, join in pairs:
        cells[("T" if label == join else "F") + ("P" if join else "N")] += 1
    return cells


def rates(cells):
    return cells["TP"] / max(1, cells["TP"] + cells["FN"]), cells["FP"] / max(1, cells["FP"] + cells["TN"])


def percentile(values, q):
    """The nearest-rank percentile: the smallest value with at least q of the values at or below it."""
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(round(q * len(ordered), 9)) - 1))]


def latency(values):
    return f"median {statistics.median(values):.0f} ms, p95 {percentile(values, 0.95):.0f} ms, max {max(values):.0f} ms"


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8613/v1")
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=2.0)
    parser.add_argument("--gap", type=float, default=0.3)
    parser.add_argument("--cases", default=str(ROOT / "tests" / "fixtures" / "chime_cases.json"))
    parser.add_argument("--eagerness", default="0,0.1,0.2,0.3,0.4,0.5,0.6,0.7,0.8,0.9,0.95,0.99,1")
    args = parser.parse_args()
    settings = ChimeSettings(enabled=True, advisor="decide", advisor_url=args.url.rstrip("/"),
                             advisor_timeout_s=args.timeout)
    advisor = settings.advisor_settings
    sweep = [float(x) for x in args.eagerness.split(",")]
    asks = load_asks(args.cases)
    probe = await ask_decide(asks[0][1], advisor)
    if probe.error and probe.error != "timeout":
        sys.exit(f"the advisor server does not answer: {probe.error}")
    runs = []
    for _ in range(args.runs):
        results = []
        for case, ask in asks:
            await asyncio.sleep(args.gap)
            started = time.perf_counter()
            advice = await ask_decide(ask, advisor)
            results.append((advice, (time.perf_counter() - started) * 1000))
        runs.append(results)

    labels = [case["join"] for case, _ in asks]
    def decide(eagerness):
        decider = ChimeDecider(dataclasses.replace(settings, eagerness=eagerness))
        return [[decider.joins(v.p_yes, ask.said) for (v, _), (_, ask) in zip(results, asks)] for results in runs]

    joins = decide(settings.eagerness)
    print(f"{len(asks)} cases ({sum(labels)} join, {len(labels) - sum(labels)} stay quiet) x {args.runs} runs, "
          f"decide at {args.url}, timeout {args.timeout} s, default eagerness {settings.eagerness}")
    for n, (results, run) in enumerate(zip(runs, joins), 1):
        print(f"run {n}: {confusion(zip(labels, run))}  latency {latency([ms for _, ms in results])}")
    every = [(label, join) for run in joins for label, join in zip(labels, run)]
    cells = confusion(every)
    recall, fpr = rates(cells)
    print(f"all calls: {cells}  accuracy {(cells['TP'] + cells['TN']) / len(every):.2f}  "
          f"false-positive rate {fpr:.2f}  recall {recall:.2f}")
    agreed = sum(len({run[i] for run in joins}) == 1 for i in range(len(asks)))
    print(f"run-to-run agreement: {agreed}/{len(asks)} cases answered the same in every run")
    print(f"latency over all calls: {latency([ms for results in runs for _, ms in results])}")
    failed = [(asks[i][0]["id"], v.error) for results in runs for i, (v, _) in enumerate(results) if v.error]
    print(f"calls with no answer (P(YES) 0): {len(failed)}"
          + "".join(f"\n  {cid}: {error}" for cid, error in failed))

    print("\neagerness  breakpoint   TP FN FP TN  recall  FP rate")
    for eagerness in sweep:
        cut = chime_breakpoint(eagerness)
        cells = confusion((label, join) for run in decide(eagerness) for label, join in zip(labels, run))
        recall, fpr = rates(cells)
        print(f"{eagerness:9.2f}  {cut:10.2f}   "
              f"{cells['TP']:2} {cells['FN']:2} {cells['FP']:2} {cells['TN']:2}  {recall:6.2f}  {fpr:7.2f}")

    print("\nP(YES) per case, every run:")
    for i, (case, _) in enumerate(asks):
        ps = [runs[r][i][0].p_yes for r in range(len(runs))]
        print(f"  {'join ' if case['join'] else 'quiet'} {case['id']:34} "
              + "  ".join(f"{p:6.3f}" for p in ps))
    print(f"wrong at eagerness {settings.eagerness}:")
    for i, (case, _) in enumerate(asks):
        if any(run[i] != case["join"] for run in joins):
            print(f"  {case['id']}: labeled {'join' if case['join'] else 'quiet'}, "
                  f"P(YES) {[f'{runs[r][i][0].p_yes:.3f}' for r in range(len(runs))]}")


if __name__ == "__main__":
    asyncio.run(main())
