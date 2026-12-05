"""Who said a turn, and who may be told what was said in it.

A turn the messengers send carries an origin (messengers/service.py, Chat.origin): the speaker's account and
an audience. A turn with no origin is his, in his own company: the stage, his DMs, the local API.

The audience decides what a turn may see. His company ("owner") sees every turn. Any other audience, a
public place or a DM with someone who is not him, sees only the turns said in that same audience: what was
said in his DMs, on the stage or in another room never reaches it.
"""
import re

OWNER = "owner"
# An origin that arrived but could not be read: its turn sees nothing but other turns as unreadable.
UNKNOWN = "unknown"


def parse(raw):
    """The origin a client sent, checked at the door. None when none was sent (the turn is his)."""
    if raw is None:
        return None
    speaker = raw.get("speaker") if isinstance(raw, dict) else None
    audience = raw.get("audience") if isinstance(raw, dict) else None
    ident = speaker.get("id") if isinstance(speaker, dict) else None
    if (not isinstance(audience, str) or not audience.strip()
            or not isinstance(ident, (str, int)) or isinstance(ident, bool) or not str(ident).strip()):
        return {"platform": "", "audience": UNKNOWN, "speaker": {"id": "", "name": "", "owner": False}}
    name = speaker.get("name") if isinstance(speaker.get("name"), str) else ""
    platform = raw.get("platform") if isinstance(raw.get("platform"), str) else ""
    return {"platform": platform.strip()[:32], "audience": audience.strip()[:200],
            "speaker": {"id": str(ident).strip()[:64], "name": re.sub(r"[\s\[\]:：]+", " ", name).strip()[:64],
                        "owner": speaker.get("owner") is True}}


def audience(turn):
    return ((turn or {}).get("origin") or {}).get("audience") or OWNER


def audience_of(turn_id, find):
    """The audience of the turn with this id, found with find(turn_id). No id is his company (the stage, the
    idle rhythm with nothing to look back on); an id that is no longer in her history (pruned, discarded,
    forgotten while its prompt was being built) is UNKNOWN, which sees nothing."""
    if not turn_id:
        return OWNER
    turn = find(turn_id)
    return UNKNOWN if turn is None else audience(turn)


def visible(turn, viewer):
    """A turn said in `turn`'s audience may be shown to a turn in `viewer`. A turn whose origin could not be
    read sees nothing, and is shown only to his company."""
    return viewer == OWNER or (viewer != UNKNOWN and audience(turn) == viewer)


def speaker(turn):
    """The account that said a turn: {"id", "name", "owner"}, or None for him with no origin."""
    return ((turn or {}).get("origin") or {}).get("speaker")


def by_owner(turn):
    who = speaker(turn)
    return who is None or who.get("owner") is True


def speaker_name(turn, owner_name):
    """The name a turn's speaker goes by in her history. In his company he is owner_name; anywhere else
    everyone, him included, goes by the display name the room sees."""
    who = speaker(turn)
    if who is None or (who.get("owner") and audience(turn) == OWNER):
        return owner_name
    name = who.get("name") or ""
    if who.get("owner"):
        return name or "某人"
    if not name or name.casefold() in {str(owner_name or "").casefold(), "user", "the user", "用户", "他", "我"}:
        # someone who goes by his name (or by none) is still someone else
        return (name or "某人") + "（另一个人）"
    return name
