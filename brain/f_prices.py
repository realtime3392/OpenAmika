"""Prices per token: what a call may cost before it is made, what it did cost, and the rates the usage meter falls
back to.

Each transport knows its prices in its own way: OpenRouter from the reviewed catalog (and the charge it reports),
Model Studio from the reviewed table in config/pricing.json, a local server charges nothing. Three things are here:

- ``snapshot_rates(config)``: the meter's fallback rates for a role config, whatever its transport.
- A *published price*: a hosted OpenAI-compatible server may list its prices beside its models (xAI does, on
  ``GET /models``). ``published_price`` reads one row of such a list, ``price_bound`` gives the figure reserved
  before a call, and ``price_cost`` prices a finished call from its usage object.
- A *reviewed price*, for a hosted server that neither lists prices nor reports a charge (Google's Gemini API):
  ``reviewed_model`` finds it in config/hosted_prices.json. It is used as a published one is. It may have dated
  ``changes``: the provider announced other rates from a day on, and a call is priced at those of its own day.

Everything here is plain data and pure functions, in USD per million tokens, like the reviewed files. No I/O.
"""
import math
from datetime import date, timezone
from urllib.parse import urlsplit

# A published price in ticks per token: 10**10 ticks to the dollar (xAI), so 10**4 ticks per token is $1 a million.
TICKS_PER_TOKEN_TO_USD_PER_MILLION = 1 / 10 ** 4
RATES = ("input", "cache_read", "output")
LISTED = (*RATES, "cache_write")        # what an entry in a config file may name
_XAI_FIELDS = {"input": "prompt_text_token_price", "cache_read": "cached_prompt_text_token_price",
               "output": "completion_text_token_price"}
MAX_RATE = 100_000.0          # USD per million tokens; anything above is not a price
FRAMING_TOKENS = 4096         # reserved for a request's framing, beside its bytes, as the reviewed transports do


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _rate(value, scale=1.0):
    """A rate in USD per million tokens, or None when the value is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        rate = float(value) * scale
    except OverflowError:
        return None
    return rate if math.isfinite(rate) and 0 <= rate <= MAX_RATE else None


def _rates(row, fields, scale=1.0):
    rates = {name: _rate(row.get(field), scale) for name, field in fields.items()}
    if rates["input"] is None or rates["output"] is None:
        return None
    if rates["cache_read"] is None:
        rates["cache_read"] = rates["input"]          # no cheaper rate is listed for cached input
    return rates


def published_price(row):
    """The price in one row of a server's model list, or None when the row lists none.

    Known form: xAI's ``prompt_text_token_price``, ``cached_prompt_text_token_price`` and
    ``completion_text_token_price`` in ticks per token, with the same three ending ``_long_context`` for a prompt
    longer than ``long_context_threshold`` tokens."""
    if not isinstance(row, dict):
        return None
    price = _rates(row, _XAI_FIELDS, TICKS_PER_TOKEN_TO_USD_PER_MILLION)
    if price is None:
        return None
    above = _count(row.get("long_context_threshold"))
    long = _rates(row, {name: field + "_long_context" for name, field in _XAI_FIELDS.items()},
                  TICKS_PER_TOKEN_TO_USD_PER_MILLION)
    if above and long is not None:
        price["long_context"] = dict(long, above=above)
    return price


def _listed(entry):
    """The rates of an entry in a config file, or None, also when one of them is not a rate. ``cache_write`` is there
    only when the entry has one."""
    if any(name in entry and _rate(entry[name]) is None for name in LISTED):
        return None
    rates = _rates(entry, {name: name for name in RATES})
    if rates is not None and "cache_write" in entry:
        rates["cache_write"] = _rate(entry["cache_write"])
    return rates


def _changes(price, rows):
    """The dated changes of a price, in order of their day, each with all of its rates: a row names only the rates
    that change on that day. One without a valid day or rate is left out."""
    dated, changes, current = [], [], price
    for row in rows if isinstance(rows, list) else []:
        try:
            if any(name in row for name in LISTED):
                dated.append((date.fromisoformat(row["from"]).isoformat(), row))
        except (KeyError, TypeError, ValueError):
            pass
    for day, row in sorted(dated, key=lambda change: change[0]):
        rates = _listed({**current, **row})
        if rates is not None:
            current = {"from": day, **rates}
            changes.append(current)
    return changes


def clean_price(entry):
    """A price as saved in a config file, checked: the same shape, or None."""
    fields = {name: name for name in RATES}
    price = _listed(entry) if isinstance(entry, dict) else None
    if price is None:
        return None
    changes = _changes(price, entry.get("changes"))
    if changes:
        price["changes"] = changes
    long = entry.get("long_context")
    if isinstance(long, dict):
        rates, above = _rates(long, fields), _count(long.get("above"))
        if rates is not None and above:
            price["long_context"] = dict(rates, above=above)
    return price


def reviewed_model(table, base_url, name):
    """What the reviewed table (config/hosted_prices.json) holds for a model of the server at base_url: {"price",
    "thinking_tokens"}, or None. The server is matched by its host name, over https only. Google lists a model as
    "models/<name>"; the table has the bare name. ``thinking_tokens`` is the answer budget to add for a model that
    thinks before it answers and counts that against max_tokens: the model's own figure, else the server's, else 0."""
    parts = urlsplit(base_url)
    servers = table.get("servers") if isinstance(table, dict) else None
    server = servers.get(parts.hostname) if isinstance(servers, dict) and parts.scheme == "https" else None
    models = server.get("models") if isinstance(server, dict) else None
    entry = models.get(str(name or "").removeprefix("models/")) if isinstance(models, dict) else None
    price = clean_price(entry)
    if price is None:
        return None
    return {"price": price, "thinking_tokens": _count(entry.get("thinking_tokens", server.get("thinking_tokens"))) or 0}


def billed_tokens(usage):
    """(prompt, cached, output) token counts as a provider bills them, from an OpenAI-style usage object.

    Output is everything that is not prompt. Providers disagree on where thinking is counted: inside
    ``completion_tokens`` (OpenAI), beside it in ``completion_tokens_details.reasoning_tokens`` (xAI), or only in
    ``total_tokens`` (Google's OpenAI-compatible endpoint). ``total_tokens - prompt_tokens`` covers all three."""
    usage = usage if isinstance(usage, dict) else {}
    prompt = _count(usage.get("prompt_tokens")) or 0
    output = _count(usage.get("completion_tokens")) or 0
    total = _count(usage.get("total_tokens")) or 0
    details = usage.get("prompt_tokens_details")
    cached = _count(details.get("cached_tokens")) if isinstance(details, dict) else None
    return prompt, min(cached or 0, prompt), max(output, total - prompt)


def ceiling(price):
    """The dearest input and output rate of a price, whatever the day: {"input", "output"}."""
    tiers = [price] + price.get("changes", []) + ([price["long_context"]] if price.get("long_context") else [])
    return {"input": max(max(tier["input"], tier["cache_read"], tier.get("cache_write", 0)) for tier in tiers),
            "output": max(tier["output"] for tier in tiers)}


def _rates_at(price, at):
    """The rates in force at a time (an aware datetime; None: before any change). A change starts at midnight UTC."""
    day = at.astimezone(timezone.utc).date().isoformat() if at else ""
    return next((change for change in reversed(price.get("changes", [])) if change["from"] <= day), price)


def price_cost(price, usage, at=None):
    """(USD, basis) of a call made at a time, from its usage object. The basis goes into the receipt: the token counts
    and the rates that make the amount. No usage object here says how many tokens were written to a cache, so where
    writing has its own rate (``cache_write``) all input that was not read from the cache is booked at it."""
    prompt, cached, output = billed_tokens(usage)
    long = price.get("long_context")
    tier = long if long and prompt > long["above"] else _rates_at(price, at)
    cost = ((prompt - cached) * tier.get("cache_write", tier["input"]) + cached * tier["cache_read"] + output * tier["output"]) / 1e6
    return cost, {"prompt_tokens": prompt, "cached_tokens": cached, "output_tokens": output,
                  "usd_per_million": {name: tier[name] for name in LISTED if name in tier}}


def price_bound(price, body_bytes, max_tokens):
    """The figure to reserve before a call, by the rule of the reviewed transports: the request's bytes and its
    framing as prompt tokens (a token is at least a byte), the whole answer budget, the dearest rates listed, and a
    margin of 10 %. It is an estimate, not a ceiling: a model may be billed for thinking beyond ``max_tokens``."""
    rates = ceiling(price)
    return ((body_bytes + FRAMING_TOKENS) * rates["input"] + (max_tokens or 0) * rates["output"]) / 1e6 * 1.10 + 0.00001


# ------------------------------------------------------------------ the usage meter's fallback rates
# The meter uses them when a call ends without a usable cost, and f_settle for its estimate of a call that ended
# without usage. One function per transport.
def _free(config):
    # Local, or a server whose price is unknown here. A priced (zero) entry keeps the meter's budget gate satisfied.
    return {"input": 0.0, "output": 0.0, "cache_read": 0.0}


def _compat(config):
    price = config.get("price")
    if not price:
        return _free(config)
    # These rates are set once and the process may run over a dated change: the dearest of each.
    dated = [price] + price.get("changes", [])
    return {"input": max(rates.get("cache_write", rates["input"]) for rates in dated),
            **{name: max(rates[name] for rates in dated) for name in ("output", "cache_read")}}


def _alibaba(config):
    # Model Studio calls are priced by the transport from the reviewed list price and recorded as reported cost.
    # These snapshot rates (first tier, peak hours) are what the meter falls back to.
    base = config["price"]["base"]
    return {"input": base["input"], "output": max(base["output"], base.get("output_thinking", 0)),
            "cache_read": base.get("cache_read", base["input"])}


def _openrouter(config):
    # Maximum published rates are used only for conservative local estimates.
    # OR reported usage.cost is the independently recorded actual charge.
    rate = config["reservation_input_rate"]
    return {"input": rate, "output": config["max_price"]["completion"], "cache_read": rate,
            "cache_write_5m": rate, "cache_write_1h": rate}


_SNAPSHOT_RATES = {"ollama": _free, "openai_compat": _compat, "alibaba": _alibaba}


def snapshot_rates(config):
    """The usage meter's rates for a role config. One that names no transport is OpenRouter's."""
    return _SNAPSHOT_RATES.get(config.get("transport"), _openrouter)(config)
