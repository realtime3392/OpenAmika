"""OpenAmika messengers — the parts with no network in them.

Config (config/messengers.json: tokens, allow-lists, the last chat she talked in), her words as plain text,
splitting a long reply to a platform's message limit, what each brain event means for a text channel, and
how she hears a Discord server channel she listens in (addressed, continuing, overheard), and the rules of
one channel when discord.listen.places gives it its own (a place).
service.py wires these to the brain, Discord and Telegram; tests/test_messengers.py,
tests/test_messengers_listen.py and tests/test_messengers_places.py cover this file.
"""
from __future__ import annotations

import dataclasses
import enum
import json
import logging
import os
import re
import tempfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("messengers")

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "messengers.json"

PLATFORMS = ("discord", "telegram")
LIMITS = {"discord": 2000, "telegram": 4096}          # a platform's longest message
TITLES = {"discord": "Discord", "telegram": "Telegram"}
MAX_INCOMING = 2000                                   # longer messages are cut: a turn is a few sentences, not a file

# Her raw lines can still carry what the stage uses and a text message must not show: 【SFX】 sound tags,
# 【想想】 control markers, a leading （中文） language label and leaked [register_emotion] tags.
_SFX_RE = re.compile(r"【\s*[^】\n]{1,24}\s*】")
_TAG_RE = re.compile(r"\[\s*[A-Za-z][A-Za-z_\- ,]*?\s*(?:\d+(?:\.\d+)?\s*)?\]")
_LANG_TAG_RE = re.compile(r"^\s*[（(]\s*(?:中文|日本語|日语|English|英文|英语)\s*[）)]\s*")
_FIELD_LINE_RE = re.compile(r"^\s*(status|tone|mode|reply)\s*[:：]\s*", re.I)   # a leaked surface field line


# ───────────────────────────── config ─────────────────────────────
def default_config() -> dict:
    return {"discord": {"enabled": False, "token": "", "allowed_users": []},
            "telegram": {"enabled": False, "token": "", "allowed_users": []},
            "state": {"last_chat": None}}


def load_config(path: Path = CONFIG_PATH) -> dict:
    """The file merged over the defaults; a missing or broken file is the defaults (the service still runs,
    with nothing enabled, so the Setup page can fill it in)."""
    cfg = default_config()
    try:
        raw = json.loads(Path(path).read_text("utf-8-sig"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    for platform in PLATFORMS:
        block = raw.get(platform)
        if isinstance(block, dict):
            cfg[platform]["enabled"] = bool(block.get("enabled"))
            cfg[platform]["token"] = str(block.get("token") or "").strip()
            cfg[platform]["allowed_users"] = parse_ids(block.get("allowed_users"))
            if block.get("owner"):             # whose messages are simply "his"; everyone else is named to her
                cfg[platform]["owner"] = str(block["owner"]).strip()
            if platform == "discord" and isinstance(block.get("listen"), dict):
                cfg[platform]["listen"] = stored_listen(block["listen"])
                retired = retired_chime(block["listen"])
                if retired:
                    log.error(f"config: discord.listen.chime has the retired key(s) {', '.join(retired)}. Rename "
                              f"them to {', '.join(RETIRED_CHIME_KEYS[key] for key in retired)} in {path}. Until "
                              "then chime-in is off (advisor never).")
                advisor = retired_advisor(block["listen"])
                if advisor:
                    log.error(f"config: discord.listen.chime.advisor is {advisor!r}, which is gone. Set it to "
                              f"{RETIRED_CHIME_ADVISORS[advisor]!r} in {path} (see docs/MESSENGERS.md). Until then "
                              "chime-in is off (advisor never).")
                unread = unread_places(block["listen"])
                if unread:
                    log.warning(f"config: discord.listen has entries that are not read: {', '.join(unread[:20])} "
                                f"in {path}. Each falls back to its default (docs/MESSENGERS.md, Places).")
    state = raw.get("state")
    if isinstance(state, dict) and isinstance(state.get("last_chat"), dict):
        cfg["state"]["last_chat"] = dict(state["last_chat"])
    return cfg


def save_config(cfg: dict, path: Path = CONFIG_PATH) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".messengers-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(cfg, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def parse_ids(value) -> list:
    """User ids from a list or a "123, 456" string: positive integers, unique, sorted. Junk is dropped."""
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else re.split(r"[\s,;]+", str(value))
    out = set()
    for item in items:
        text = str(item).strip()
        if re.fullmatch(r"\d{1,20}", text) and int(text) > 0:
            out.add(int(text))
    return sorted(out)


def apply_update(cfg: dict, update: dict) -> dict:
    """A new config from the Setup page's form. Per platform: `enabled`, `allowed_users`, and `token` only
    when a non-empty one was typed (a blank field keeps the saved token; `clear_token` removes it).
    Discord also takes `listen`: only the fields given change (and only those in `listen.chime`), so the
    `places` and `servers` the Setup page does not show are kept as saved."""
    out = json.loads(json.dumps(cfg))
    for platform in PLATFORMS:
        block = update.get(platform) if isinstance(update, dict) else None
        if not isinstance(block, dict):
            continue
        target = out[platform]
        if "enabled" in block:
            target["enabled"] = bool(block["enabled"])
        if "allowed_users" in block:
            target["allowed_users"] = parse_ids(block["allowed_users"])
        token = str(block.get("token") or "").strip()
        if token:
            target["token"] = token
        if block.get("clear_token"):
            target["token"] = ""
        if platform == "discord" and isinstance(block.get("listen"), dict):
            saved = target.get("listen") or listen_block(ListenSettings())
            given = block["listen"]
            chime = {**saved["chime"], **given["chime"]} if isinstance(given.get("chime"), dict) else saved["chime"]
            target["listen"] = stored_listen({**saved, **given, "chime": chime})
        if not target["token"]:
            target["enabled"] = False      # nothing to connect with
    return out


def mask_token(token: str) -> str:
    token = str(token or "")
    return f"…{token[-4:]}" if len(token) >= 8 else ("set" if token else "")


def public_view(cfg: dict) -> dict:
    """The config as the Setup page may see it: tokens masked, the allow-lists as typed."""
    view = {}
    for platform in PLATFORMS:
        block = cfg.get(platform) or {}
        view[platform] = {"enabled": bool(block.get("enabled")), "token_present": bool(block.get("token")),
                          "token_hint": mask_token(block.get("token", "")),
                          "allowed_users": [str(i) for i in block.get("allowed_users") or []]}
    view["discord"]["listen"] = stored_listen((cfg.get("discord") or {}).get("listen"))
    view["last_chat"] = (cfg.get("state") or {}).get("last_chat")
    return view


# ───────────────────────────── her words ─────────────────────────────
def her_text(text: str) -> str:
    """One of her lines as a plain text message."""
    t = _LANG_TAG_RE.sub("", str(text or ""))
    t = _SFX_RE.sub(" ", t)
    t = _TAG_RE.sub(" ", t)
    t = t.replace("\\n", "\n")
    lines = []
    for line in t.splitlines():
        field = _FIELD_LINE_RE.match(line)
        if field:                                   # "reply: …" keeps its words; status/tone/mode lines are hers to keep
            line = line[field.end():] if field.group(1).lower() == "reply" else ""
        line = " ".join(line.split())
        if line:
            lines.append(line)
    return "\n".join(lines).strip()


def split_message(text: str, limit: int) -> list:
    """Pieces of at most `limit` characters, cut at a paragraph, then a sentence end, then a space."""
    text = str(text or "").strip()
    if not text:
        return []
    pieces = []
    while len(text) > limit:
        window = text[:limit]
        cut = -1
        for pattern in (r"\n\s*\n", r"\n", r"(?<=[。！？!?\.])\s", r"(?<=[，、,;；])\s?", r"\s"):
            hits = [m.end() for m in re.finditer(pattern, window)]
            hits = [h for h in hits if h >= limit // 3]
            if hits:
                cut = hits[-1]
                break
        if cut <= 0:
            cut = limit
        head, text = text[:cut].rstrip(), text[cut:].lstrip()
        if head:
            pieces.append(head)
    if text:
        pieces.append(text)
    return pieces


def incoming_text(text: str) -> str:
    """What the sender typed, as the brain gets it: trimmed, one message at most MAX_INCOMING characters."""
    text = " ".join(str(text or "").replace("\r", "\n").split("\n")).strip()
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text[:MAX_INCOMING]


def sender_tag(platform: str, sender: dict) -> str:
    """The name on a message that is not from him. It is part of the text, so her history and memory keep it
    and a quoted fact still shows who said it."""
    return f"[{TITLES.get(platform, platform)}: {sender['name']} (@{sender['handle']})]"


def discord_mentions(text: str, people: list) -> str:
    """@handle or @name in her words as a real Discord mention, for the people she may call on. A bot account
    is never one of them: its @handle stays the plain text she wrote. A handle wins over a display name
    spelled the same, since anyone can pick a display name."""
    names = {}
    for key in ("name", "handle"):
        for person in people or []:
            if person[key] and not person.get("is_bot"):
                names[person[key].lower()] = person["id"]
    if not names:
        return text
    pattern = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    return re.sub(rf"(?<![\w<@])@({pattern})(?![\w-])", lambda m: f"<@{names[m.group(1).lower()]}>", text, flags=re.I)


def turn_context(platform: str, sender: dict = None, people: list = None, owner: dict = None,
                 heard: tuple = (), addressed: str = "") -> str:
    """The per-turn context the brain weaves into her prompts: she is texting on her phone, he is not next
    to her (they live together; a text means he is out, or in another room). Chinese, like every other cue
    she reads; the brain also swaps her scene to the text-channel one when the message carries `channel`.
    Where she is, by name: her bot lives on HIS server (or in his DMs), never "here" (a user who read "send it
    to me through here" tried the MekaHime Discord instead of his own bot); and only words reach her there.
    sender: who wrote this one, when the platform says (owner=True is him). people: who she can call on.
    owner: in a server channel, him; she is told once which handle is his, and a speaker who is not him
    is said outright not to be him. heard: the recent server-channel lines (Said) that were not said to her.
    addressed: "mention" or "reply" when a server message pinged her or answered her. Her @ is cut from the
    text before she reads it, so without this line she cannot tell a ping from talk between other people."""
    where = {"discord": "你在他自己服务器上的 Discord 频道（或私信）里，提到这里就说“我在你服务器上的 Discord 频道”，别只说“这里”",
             "telegram": "在 Telegram 上和他的对话里"}.get(platform, f"在 {TITLES.get(platform, platform)} 上")
    text = (f"[渠道] 这条是在 {TITLES.get(platform, platform)} 上收到的文字消息（{where}）：你是在手机上看到的，"
            f"他现在不在你身边。这里只收得到文字，图片和语音到不了你这儿。用文字回——只写要说的话，不要动作描写、不要声效。")
    if owner and sender and str(sender.get("id")) != str(owner.get("id")):
        # Naming the speaker was not enough: she called a guest by his name, then pinged his handle while
        # answering the guest (22 of 108 replayed replies; 12 of 108 with the handle sentence).
        text += (f"\n[发言人] 这条不是他发的，是 {sender['name']}（@{sender['handle']}）发的：这个人不是他，是频道里的另一个人。"
                 "消息开头的方括号写的就是发言人。回应这个人本人，称呼时用这个人自己的名字，绝不要用他的名字来叫这个人；"
                 f"要点名这个人就写 @{sender['handle']}；回应这个人的时候，不要 @ 他的账号，也不要对着他说话；"
                 "也别把两个人说的事混在一起。")
    elif owner and sender:
        text += (f"\n[发言人] 这条是 {sender['name']}（@{sender['handle']}）发的，消息开头的方括号写的就是发言人。"
                 "回应这个人本人，别把不同的人说的事混在一起。")
    elif sender and sender.get("owner"):
        text += "\n[发言人] 这条是他本人发的。"
    elif sender:
        text += (f"\n[发言人] 这条不是他发的，是 {sender['name']}（@{sender['handle']}）发的，消息开头的方括号写的就是发言人。"
                 "回应这个人本人；别把这个人当成他，也别把两个人的事混在一起。")
    if addressed == "mention":
        text += "\n[对你说的] 这条消息里对方 @ 了你（那个 @ 已经从文字里拿掉了），是点名对你说的。"
    elif addressed == "reply":
        text += "\n[对你说的] 这条是对方直接回复你上一条消息的，是对你说的。"
    if owner:
        text += f"\n[在场的人] @{owner['handle']}（{owner['name']}）就是他本人，和你住在一起的那个人；频道里别的人都不是他。"
    people = [p for p in people or [] if not p.get("is_bot")]     # discord_mentions never pings a bot account
    if people:
        who = "、".join(f"@{p['handle']}（{p['name']}）" for p in people)
        text += f"\n[点名] 这个频道里想把话说给某个人时，写 @账号，对方才会收到提醒：{who}。需要的时候才用，不用每句都叫。"
    if heard:
        lines = "\n".join(f"{sender_tag(platform, s.author)} {s.text[:HEARD_LINE_CHARS]}" for s in heard)
        text += ("\n[频道里刚才的话] 这些是这个频道里刚才不是对你说的消息，你只是在旁边看到了（从早到晚）：\n"
                 f"{lines}\n只拿它们当背景，弄明白上面这条在接什么话；回应的是这条消息本身，不用逐条回应它们。")
    return text


# ───────────────────────────── listening in a server channel ─────────────────────────────
HEARD_LINE_CHARS = 300


class Heard(enum.Enum):
    """What one server-channel message from an author she hears is to her. Only OVERHEARD goes unanswered."""
    ADDRESSED = "addressed"        # an @mention of her or a Discord reply to one of her messages (a DM too)
    CONTINUING = "continuing"      # her name, or the person she is talking with going on inside the window
    CHIMING_IN = "chiming_in"      # overheard, but the chime-in decider let her join
    OVERHEARD = "overheard"

    @property
    def answered(self) -> bool:
        return self is not Heard.OVERHEARD


@dataclass(frozen=True)
class AdvisorSettings:
    """Where a model advisor such as "decide" asks: a decision server. It carries no decision knob."""
    url: str = ""
    timeout_s: float = 2.0


@dataclass(frozen=True)
class ChimeSettings:
    """discord.listen.chime. The advisor fields say which advisor answers P(YES) and where; every other field
    is a knob of ChimeDecider."""
    enabled: bool = False
    advisor: str = "never"         # a name in advisors.CHIME_ADVISORS
    cooldown_s: float = 900.0
    per_hour: int = 2
    advisor_url: str = ""          # a decision server, for a model advisor such as "decide"
    advisor_timeout_s: float = 2.0
    eagerness: float = 0.5         # 0 reserved … 1 eager; chime_breakpoint turns it into the P(YES) she needs
    eagerness_toward: dict = field(default_factory=dict)   # "<user id>" or "<handle>" -> offset, -1 … 1

    @property
    def advisor_settings(self) -> AdvisorSettings:
        return AdvisorSettings(self.advisor_url, self.advisor_timeout_s)


RETIRED_CHIME_KEYS = {"judge": "advisor", "judge_url": "advisor_url", "judge_model": "advisor_model",
                      "judge_timeout_s": "advisor_timeout_s"}
RETIRED_CHIME_ADVISORS = {"bolt": "decide"}


def chime_breakpoint(eagerness: float) -> float:
    """The probability she should speak, P(YES), that she needs before she joins: 1 - eagerness, with eagerness
    clamped to 0 … 1. 0.5 is even odds. Any advisor that answers P(YES) gets the same breakpoint."""
    return 1.0 - min(max(eagerness, 0.0), 1.0)


def _person_keys(person: dict) -> tuple:
    return str(person.get("id", "")), str(person.get("handle", "")).casefold()


def _eagerness_toward(raw) -> dict:
    """Keys are a Discord user id or a handle (a leading @ and case dropped); offsets clamped to -1 … 1;
    junk entries dropped; at most 50."""
    out = {}
    for key, value in (raw.items() if isinstance(raw, dict) else ()):
        key = str(key).strip().lstrip("@").casefold()
        offset = _bounded(value, None, -1.0, 1.0)
        if key and offset is not None and len(out) < 50:
            out[key] = offset
    return out


@dataclass(frozen=True)
class ListenSettings:
    enabled: bool = False
    continue_window_s: float = 180.0
    context_messages: int = 8
    nicknames: tuple = ()
    chime: ChimeSettings = field(default_factory=ChimeSettings)
    places: dict = field(default_factory=dict)     # "<channel id>" -> that channel's overrides (stored_places)
    servers: dict = field(default_factory=dict)    # "<guild id>" -> {"only_places": bool} (stored_servers)


def _bounded(value, default, low, high, kind=float):
    try:
        number = kind(value)
    except (TypeError, ValueError):
        return default
    if number != number:
        return default
    return min(max(number, low), high)


def listen_settings(raw) -> ListenSettings:
    """discord.listen from the config file or the Setup page: junk falls back to the default, numbers are
    clamped, nicknames are a list or a "a, b" string."""
    raw = raw if isinstance(raw, dict) else {}
    chime = raw.get("chime") if isinstance(raw.get("chime"), dict) else {}
    base, base_chime = ListenSettings(), ChimeSettings()
    names = raw.get("nicknames")
    names = names if isinstance(names, (list, tuple)) else re.split(r"[,，;；\n]+", str(names or ""))
    nicknames = tuple(dict.fromkeys(n for n in (" ".join(str(x).split()) for x in names) if n))[:20]
    advisor = str(chime.get("advisor") or base_chime.advisor).strip()
    if retired_chime(raw) or advisor in RETIRED_CHIME_ADVISORS:
        advisor = "never"
    return ListenSettings(
        enabled=bool(raw.get("enabled")),
        continue_window_s=_bounded(raw.get("continue_window_s"), base.continue_window_s, 0, 3600),
        context_messages=_bounded(raw.get("context_messages"), base.context_messages, 0, 50, int),
        nicknames=nicknames,
        chime=ChimeSettings(enabled=bool(chime.get("enabled")),
                            advisor=advisor,
                            cooldown_s=_bounded(chime.get("cooldown_s"), base_chime.cooldown_s, 0, 86400),
                            per_hour=_bounded(chime.get("per_hour"), base_chime.per_hour, 0, 60, int),
                            advisor_url=str(chime.get("advisor_url") or "").strip().rstrip("/"),
                            advisor_timeout_s=_bounded(chime.get("advisor_timeout_s"), base_chime.advisor_timeout_s,
                                                       0.1, 30),
                            eagerness=_bounded(chime.get("eagerness"), base_chime.eagerness, 0.0, 1.0),
                            eagerness_toward=_eagerness_toward(chime.get("eagerness_toward"))),
        places=stored_places(raw.get("places")),
        servers=stored_servers(raw.get("servers")))


def listen_block(settings: ListenSettings) -> dict:
    """discord.listen as a dict. `places` and `servers` are left out while empty, so a config without them
    is saved and shown as it was before they existed."""
    block = dataclasses.asdict(settings)
    block["nicknames"] = list(settings.nicknames)
    for key in ("places", "servers"):
        if not block[key]:
            del block[key]
    return block


def retired_chime(raw) -> dict:
    """The retired keys of discord.listen.chime that are present, with their values as written."""
    chime = raw.get("chime") if isinstance(raw, dict) else None
    return {key: chime[key] for key in RETIRED_CHIME_KEYS if key in chime} if isinstance(chime, dict) else {}


def retired_advisor(raw) -> str:
    """discord.listen.chime.advisor when it names an advisor that is gone, else ""."""
    chime = raw.get("chime") if isinstance(raw, dict) else None
    advisor = str(chime.get("advisor") or "").strip() if isinstance(chime, dict) else ""
    return advisor if advisor in RETIRED_CHIME_ADVISORS else ""


def stored_listen(raw) -> dict:
    """discord.listen as the service keeps and saves it. Retired chime keys and a retired advisor name are kept
    as written, so a save never drops them, and listen_settings turns chime-in off while any is present."""
    block = listen_block(listen_settings(raw))
    block["chime"].update(retired_chime(raw))
    if retired_advisor(raw):
        block["chime"]["advisor"] = retired_advisor(raw)
    return block


# ───────────────────────────── places: one channel's own rules ─────────────────────────────
HEAR_MODES = ("allowlist", "humans")       # who is heard in a place: the allow list, or every human account
PLACE_NUMBERS = {"continue_window_s": (0, 3600, float), "context_messages": (0, 50, int)}
PLACE_CHIME_NUMBERS = {"eagerness": (0.0, 1.0, float), "cooldown_s": (0, 86400, float), "per_hour": (0, 60, int)}
MAX_PLACES, MAX_SERVERS = 200, 50


def _snowflake(key) -> str:
    """A Discord channel or guild id as a config key: digits. "" for anything else."""
    key = str(key).strip()
    return key if re.fullmatch(r"\d{1,20}", key) and int(key) > 0 else ""


def _numbers(entry: dict, limits: dict) -> dict:
    """The keys of `limits` that `entry` gives a number for, clamped."""
    given = {key: _bounded(entry.get(key), None, low, high, kind) for key, (low, high, kind) in limits.items()}
    return {key: number for key, number in given.items() if number is not None}


def stored_places(raw) -> dict:
    """discord.listen.places as the service keeps and saves it: "<channel id>" -> the overrides that channel
    gives, and only those, so a key a place leaves out keeps following discord.listen. Dropped: an entry that
    is not {…} under a channel id, a key that is not known, and a value that is not of its kind (a `hear`
    outside HEAR_MODES, a flag that is not true or false). Numbers are clamped as in listen_settings.
    unread_places names what was dropped."""
    places = {}
    for key, entry in (raw.items() if isinstance(raw, dict) else ()):
        key = _snowflake(key)
        if not key or not isinstance(entry, dict) or key in places or len(places) >= MAX_PLACES:
            continue
        place = {}
        if isinstance(entry.get("hear"), str) and entry["hear"] in HEAR_MODES:
            place["hear"] = entry["hear"]
        place.update({flag: entry[flag] for flag in ("name_wake", "reply_to") if isinstance(entry.get(flag), bool)})
        place.update(_numbers(entry, PLACE_NUMBERS))
        if isinstance(entry.get("chime"), dict):
            chime = {"enabled": entry["chime"]["enabled"]} if isinstance(entry["chime"].get("enabled"), bool) else {}
            chime.update(_numbers(entry["chime"], PLACE_CHIME_NUMBERS))
            if chime:
                place["chime"] = chime
        places[key] = place
    return places


def stored_servers(raw) -> dict:
    """discord.listen.servers as kept and saved: "<guild id>" -> {"only_places": true or false}."""
    servers = {}
    for key, entry in (raw.items() if isinstance(raw, dict) else ()):
        key = _snowflake(key)
        if key and isinstance(entry, dict) and key not in servers and len(servers) < MAX_SERVERS:
            servers[key] = {"only_places": entry["only_places"]} if isinstance(entry.get("only_places"), bool) else {}
    return servers


def unread_places(raw) -> list:
    """What of discord.listen.places and .servers is not read, as paths ("places.123.hear"), for the log. A
    mistyped `hear` leaves that channel on the allow list, where a stranger who @mentions her is sent the
    allow-list hint in front of everyone, so whoever wrote the file should hear of it."""
    raw, unread = raw if isinstance(raw, dict) else {}, []
    for name, stored in (("places", stored_places), ("servers", stored_servers)):
        given = raw.get(name)
        if not isinstance(given, dict):
            unread += [name] if given is not None else []
            continue
        kept = stored(given)
        for key, entry in given.items():
            key = str(key).strip()
            if key not in kept or not isinstance(entry, dict):
                unread.append(f"{name}.{key}")
                continue
            for field_name, value in entry.items():
                if field_name not in kept[key]:
                    unread.append(f"{name}.{key}.{field_name}")
                elif field_name == "chime":
                    unread += [f"{name}.{key}.chime.{k}" for k in value if k not in kept[key]["chime"]]
    return unread


@dataclass(frozen=True)
class Place:
    """The rules of one server channel: discord.listen with that channel's entry in listen.places laid over
    it. A channel without an entry gets Place(listen): the rules of discord.listen and the allow list, as
    before there were places."""
    listen: ListenSettings = field(default_factory=ListenSettings)   # window, context lines, chime as they hold here
    listed: bool = False           # the channel has an entry in listen.places
    hear: str = "allowlist"        # "humans": every human account speaking here is heard, no allow list needed
    name_wake: bool = True         # her bare name or a nickname makes a message "continuing"
    reply_to: bool = False         # her first message of a turn is a Discord reply to the message it answers
    own_chime: bool = False        # it has chime overrides, so it paces its chime-ins by itself
    deaf: bool = False             # not a place, on a server with only_places: nothing said here exists for her

    @property
    def note(self) -> str:
        """For the log line of a turn: the rules that applied, "" in a channel without an entry."""
        if not self.listed:
            return ""
        return (f" (place: hear {self.hear}{'' if self.name_wake else ', no name wake'}"
                f"{', replies' if self.reply_to else ''})")


def place_for(listen: ListenSettings, channel_id, guild_id=None) -> Place:
    """The rules of a server channel. Only the channel itself counts: a thread has its own id, so it is a
    place only when it is listed too."""
    entry = listen.places.get(str(channel_id))
    if entry is None:
        return Place(listen, deaf=bool(listen.servers.get(str(guild_id), {}).get("only_places")))
    here = dataclasses.replace(listen, chime=dataclasses.replace(listen.chime, **entry.get("chime", {})),
                               **{key: entry[key] for key in PLACE_NUMBERS if key in entry})
    return Place(here, listed=True, hear=entry.get("hear", "allowlist"), name_wake=entry.get("name_wake", True),
                 reply_to=entry.get("reply_to", False), own_chime="chime" in entry)


def present_people(sender: dict, lines=(), owner: dict = None) -> list:
    """Who she may call on in a place that hears every human: the owner, the sender and whoever wrote the
    room's recent lines, each once. The rest of the allow list is left out (they may never have been in
    that channel), and so is every bot account."""
    people = {}
    for person in (owner, sender, *(said.author for said in lines)):
        if person and not person.get("is_bot"):
            people.setdefault(person["id"], person)
    return list(people.values())


@dataclass(frozen=True)
class Said:
    """One server-channel message from an author she hears, as the classifier needs it."""
    author: dict                   # {id, handle, name, is_bot}
    text: str
    at: float
    mentions_her: bool = False
    replies_to_her: bool = False
    to_others: bool = False        # it @mentions, or replies to, someone other than her
    others: tuple = ()             # those people, {id, handle, name}, as far as Discord says who they are


@dataclass(frozen=True)
class Thread:
    """Who she is talking with in a channel, and when she last spoke with them."""
    author: int
    at: float


def names_her(text: str, names) -> bool:
    """One of her names in the text, case ignored; a Latin name must stand as a word ("Ami" is not "Amiga")."""
    return any(name and re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text, re.I)
               for name in names)


class Room:
    """One server channel as she hears it: who she is talking with, and the last few lines not said to her.
    The lines live only here, in the messengers process; they reach the brain only as the context of a
    turn she answers."""

    def __init__(self, settings: ListenSettings):
        self.settings = settings
        self.thread = None
        self.lines = deque(maxlen=settings.context_messages)

    def classify(self, said: Said, names) -> Heard:
        if said.mentions_her or said.replies_to_her:
            return Heard.ADDRESSED
        if names_her(said.text, names):
            return Heard.CONTINUING
        thread = self.thread
        if (thread and not said.to_others and thread.author == said.author["id"]
                and said.at - thread.at <= self.settings.continue_window_s):
            return Heard.CONTINUING
        return Heard.OVERHEARD

    def record(self, said: Said, heard: Heard) -> None:
        if heard.answered:
            self.thread = Thread(said.author["id"], said.at)
            return
        if said.to_others:
            self.thread = None
        self.lines.append(said)

    def spoke(self, author_id: int, at: float) -> None:
        """She sent a message in this channel answering author_id."""
        self.thread = Thread(author_id, at)

    def transcript(self) -> tuple:
        return tuple(self.lines)


class ChimeDecider:
    """Whether she joins a conversation nobody asked her into. Pacing: a cooldown and a cap per rolling hour,
    checked before the advisor is asked. Then the advisor's P(YES) against the breakpoint of her eagerness
    for that message."""

    def __init__(self, settings: ChimeSettings):
        self.settings = settings
        self.times = deque()

    def open(self, now: float) -> bool:
        while self.times and now - self.times[0] >= 3600:
            self.times.popleft()
        if not self.settings.enabled or len(self.times) >= self.settings.per_hour:
            return False
        return not self.times or now - self.times[-1] >= self.settings.cooldown_s

    def record(self, now: float) -> None:
        self.times.append(now)

    def eagerness_for(self, said: Said) -> float:
        """The base eagerness plus the offset of the author and of each person the message @mentions or replies
        to, each person counted once, clamped to 0 … 1."""
        toward, offset = self.settings.eagerness_toward, 0.0
        for person in dict.fromkeys(_person_keys(p) for p in (said.author, *said.others)):
            offset += next((toward[k] for k in person if k in toward), 0.0)
        return min(max(self.settings.eagerness + offset, 0.0), 1.0)

    def joins(self, p_yes: float, said: Said) -> bool:
        """P(YES) at or above the breakpoint. Eagerness 0 never joins and a P(YES) of 0 (an advisor that could
        not answer) never does either, whatever her eagerness."""
        eagerness = self.eagerness_for(said)
        return eagerness > 0 and p_yes > 0 and p_yes >= chime_breakpoint(eagerness)


@dataclass(frozen=True)
class ChimeAsk:
    """What a chime-in advisor (advisors.py) sees: her names, the lines before, and the overheard message. It
    answers P(YES), how likely it is she should join; ChimeDecider decides."""
    names: tuple
    lines: tuple
    said: Said


# ───────────────────────────── brain events ─────────────────────────────
TERMINAL_EVENTS = ("end", "error", "dropped")     # dropped: the brain discarded the turn unfinished


def she_answers(data: dict) -> bool:
    """Whether the surface_done of a turn means she will say something: a quick line, or a think mode that
    hands the turn to her deep layer. A say turn with no reply is her choosing not to answer (a message that
    was not for her, or one left unfinished), and nothing follows it but the turn's end."""
    data = data or {}
    return bool(her_text(data.get("reply"))) or str(data.get("mode") or "") in ("think", "say+think")


def replies_from(event: str, data: dict) -> list:
    """Her message(s) carried by one brain event. surface_done carries her quick line, deep_done her real
    reply (already deduplicated against the quick line by the brain); an error is told as a system line."""
    data = data or {}
    if event == "surface_done":
        text = her_text(data.get("reply"))
        return [text] if text else []
    if event == "deep_done":
        text = her_text(data.get("speech"))
        return [text] if text else []
    if event == "error":
        message = " ".join(str(data.get("message") or "the brain reported an error").split())
        return [f"⚠ OpenAmika: {message[:300]}"]
    return []


# ───────────────────────────── status ─────────────────────────────
def light(brain_connected: bool, bots: dict) -> dict:
    """The launcher's light for this service: {level: ok|warn|err, detail}. `bots` is
    {platform: {enabled, connected, name, error}}."""
    if not brain_connected:
        return {"level": "err", "detail": "not linked to the brain — is it up?"}
    enabled = {p: s for p, s in bots.items() if s.get("enabled")}
    if not enabled:
        return {"level": "warn", "detail": "no bot set up — Setup page → Text her"}
    broken = [f"{TITLES[p]}: {s['error']}" for p, s in enabled.items() if s.get("error")]
    if broken:
        return {"level": "err", "detail": " · ".join(broken)}
    waiting = [TITLES[p] for p, s in enabled.items() if not s.get("connected")]
    if waiting:
        return {"level": "warn", "detail": "connecting… " + ", ".join(waiting)}
    names = [f"{TITLES[p]} {s.get('name') or 'bot'}" for p, s in enabled.items()]
    return {"level": "ok", "detail": "ready · " + " · ".join(names)}
