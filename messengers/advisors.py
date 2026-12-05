"""Chime-in advisors: how likely it is she should join a server-channel conversation nobody asked her into.

CHIME_ADVISORS maps a `discord.listen.chime.advisor` name to a builder: it takes the AdvisorSettings (where to
ask, never a decision knob) and returns the advisor, `async (ChimeAsk) -> float`, P(YES) from 0 to 1. An
advisor decides nothing: core.ChimeDecider asks it only once the cooldown and the hourly cap allow, and
compares P(YES) with the breakpoint of her eagerness for that message. `decide` posts the situation and a
yes/no question to a decision server's /decide route and reads P(YES) from the probabilities it answers. A
timeout, an error or an answer it cannot read is 0, with no retry. scripts/eval_chime_advisor.py measures it
against the labeled cases in tests/fixtures/chime_cases.json.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

import aiohttp

from core import HEARD_LINE_CHARS, AdvisorSettings, ChimeAsk

log = logging.getLogger("messengers")

PROMPT_LINES = 6
QUESTION = ("Should she join in with a reply now? "
            "Yes if the newest message talks about her, asks the whole room a question, or asks for help or opinions "
            "on something she could help with. "
            "No if it is people making plans, talking to one particular person, answering each other, a one-line "
            "reaction or joke, or a goodbye.")
_YES = ("yes", "true")


@dataclass(frozen=True)
class Advice:
    p_yes: float
    error: str = ""     # what went wrong: "timeout", "ClientConnectorError: …", "no yes probability in …"


def _line(said) -> str:
    return f"{said.author['name']} (@{said.author['handle']}): {' '.join(said.text.split())[:HEARD_LINE_CHARS]}"


def chime_state(ask: ChimeAsk) -> str:
    names = {}
    for name in ask.names:
        names[name.casefold()] = name
    who = " / ".join(names.values()) or "the companion"
    before = "\n".join(_line(s) for s in ask.lines[-PROMPT_LINES:]) or "(nothing)"
    return (f"{who} is an AI companion in this Discord channel. She lives with the owner of this server and hangs "
            "out here with him and his friends. People here call her by name, or \"the bot\", \"the AI\" or \"she\". "
            "She enjoys talking about AI, models and the tech she runs on.\n\n"
            f"Recent messages, oldest first:\n{before}\n\n"
            f"Newest message, nobody @mentioned her:\n{_line(ask.said)}")


def p_yes_from(data) -> float:
    """P(YES) from a /decide answer: the probability aligned with the option spelled yes or true, case ignored.
    Raises ValueError for any other shape or a number outside 0 … 1."""
    try:
        options = [str(option).strip().casefold() for option in data["options"]]
        p_yes = float(data["probabilities"][next(i for i, option in enumerate(options) if option in _YES)])
    except (TypeError, KeyError, IndexError, ValueError, StopIteration):
        raise ValueError(f"no yes probability in {str(data)[:120]}") from None
    if not 0.0 <= p_yes <= 1.0:        # NaN fails this too
        raise ValueError(f"P(YES) {p_yes} is not a probability")
    return p_yes


async def ask_decide(ask: ChimeAsk, settings: AdvisorSettings) -> Advice:
    if not settings.url:
        return Advice(0.0, "advisor_url is not set")
    body = {"kind": "noul", "state": chime_state(ask), "question": QUESTION}
    try:
        async with asyncio.timeout(settings.timeout_s):
            async with aiohttp.ClientSession() as session:
                async with session.post(f"{settings.url}/decide", json=body) as response:
                    response.raise_for_status()
                    data = await response.json(content_type=None)
        return Advice(p_yes_from(data))
    except TimeoutError:
        return Advice(0.0, "timeout")
    except Exception as error:
        return Advice(0.0, f"{type(error).__name__}: {str(error)[:160]}")


def decide_advisor(settings: AdvisorSettings):
    async def advise(ask: ChimeAsk) -> float:
        result = await ask_decide(ask, settings)
        if result.error:
            log.warning(f"discord: the decide advisor got no answer ({result.error}), P(YES) 0")
        return result.p_yes
    return advise


async def never_chime(ask: ChimeAsk) -> float:
    return 0.0


CHIME_ADVISORS = {"never": lambda settings: never_chime, "decide": decide_advisor}
