# Text her — Discord & Telegram

`messengers/service.py` lets you text Amika from a Discord bot or a Telegram bot. **Words only**: no
voice, no stage. Her quick line and her real reply arrive as two ordinary messages, the way a person
texts twice. launch.py starts the service next to the speech gateway; its row on the launcher says which
bots are online, or that none is set up yet.

## Set it up (Setup page → *Text her*)

**Discord**
1. [Developer Portal](https://discord.com/developers/applications) → *New Application* → *Bot* → *Reset Token*; copy it.
2. *OAuth2 → URL Generator*: scope `bot`. No permissions are needed for DMs; add *Send Messages* if you
   want to @mention her in a server. Open the link, invite the bot to any server you share with it
   (that is what lets you DM it). **The bot must share a server with you before a DM works**: without a
   server of your own, make a small one first (Discord: + → Create My Own). The MekaHime Discord is not
   that server: her bot lives on yours.
3. Paste the token on the Setup page, add **your user id** to the allow-list (Discord: *Settings →
   Advanced → Developer Mode*, then right-click your name → *Copy User ID*), tick *Enabled*, save.
4. DM the bot. In a server she answers only when @mentioned, unless you let her listen (below).

**Telegram**
1. Message [@BotFather](https://t.me/BotFather) → `/newbot` → copy the token.
2. Paste it, tick *Enabled*, save. Send the bot `/id`: it answers with your user id. Add that id to the
   allow-list and save again.

Nothing privileged is requested from Discord: DMs and @mentions carry their text without the
"message content" intent. Listening in a server channel is the one exception.

## Who may text her

Only the user ids on a platform's allow-list. Anyone else is told their id (once an hour) so you can add
them, and nothing of theirs reaches her. The lists and tokens live in `config/messengers.json`
(git-ignored; `config/messengers.example.json` shows the shape). A file edited by hand is picked up within
a few seconds. The one exception is a Discord channel you open to everyone on purpose: a place with
`hear: "humans"` (see *Places* below).

In a server channel every speaker's message starts with the same tag, `[Discord: Name (@handle)]`, his
included, and her context says once which handle is his. In a DM his messages carry no tag and the context
says the message is his; anyone else's DM is tagged.

**Other companions and bots.** On Discord another companion is a bot account. Put its user id on the
allow-list and she hears it like anyone else. A bot that is not on the list is ignored silently (no "your
id is…" hint), and she never reads her own messages. So that two companions cannot answer each other
forever, she answers bot accounts at most 3 times in a row in one channel; after that she is quiet toward
bots there until a person speaks. She never pings a bot account, in any channel: `@handle` in her words
becomes a real mention only for a person, and a companion's name or handle stays the plain text she wrote.
Her note about who she can @ leaves bot accounts out for the same reason. In a channel that hears every
human (a place with `hear: "humans"`, below) bot accounts never start a turn at all, and her words ping
nobody there.

## Listening in a server channel (optional)

Off by default: she answers @mentions only, as above. With `discord.listen.enabled` she takes part the way a
person in the room would. Each server message from an allow-listed person is one of:

| What she hears | When | Answered |
|---|---|---|
| **addressed** | an @mention of her, or a Discord reply to one of her messages (a DM is always this) | yes |
| **continuing** | one of her names appears (her username, her server nickname, `nicknames`), or the person she last answered goes on within `continue_window_s` of her last message to them and the message @mentions or replies to nobody else | yes |
| **chiming in** | overheard, but the cooldown and the hourly cap allow it and the advisor's P(YES) reaches her breakpoint | yes |
| **overheard** | everything else | no |

The rules are checked in that order. A message that @mentions or replies to someone else ends her
conversation in that channel: the next message from the person she was talking with is overheard until
they address her again.

Overheard messages are kept only in the messengers process, the last `context_messages` per channel, and
nothing is sent to the brain for them. When she answers, those lines go with that one turn as its context
(the same `context` field as the channel cue, tagged per speaker, oldest first), so she knows what was said
around the message. The brain keeps the context on that turn and never takes memories from it. A person
not on the allow-list is not read at all in a channel: no hint, no context, no effect on who she is
talking with. If they @mention her they are told their id, as before.

```json
"discord": {
  "enabled": true, "token": "…", "allowed_users": [123], "owner": "123",
  "listen": {
    "enabled": true,
    "continue_window_s": 180,
    "context_messages": 8,
    "nicknames": ["Ami"],
    "chime": { "enabled": false, "advisor": "never", "cooldown_s": 900, "per_hour": 2,
               "advisor_url": "", "advisor_timeout_s": 2,
               "eagerness": 0.5, "eagerness_toward": {} }
  }
}
```

Listening needs Discord's privileged **Message Content Intent**. To turn it on, open the
[Developer Portal](https://discord.com/developers/applications), pick your application, go to *Bot →
Privileged Gateway Intents*, switch on *Message Content Intent*, and click *Save Changes*. Then restart
the messengers service. If the intent is not granted, Discord refuses the connection. The service logs
`the Message Content Intent is not granted to this bot` and connects again without it. She then answers
@mentions and DMs only, and `/api/status` shows `live.discord.listen` as `mention-only: …`. A change to
`listen` restarts the Discord bot.

Chime-in, joining a conversation nobody asked her into, stays off unless `chime.enabled` is set. Two parts
decide it. The **advisor** (named by `chime.advisor`) answers one number, P(YES), the probability she should
speak, and decides nothing. The **decider** (`ChimeDecider` in `messengers/core.py`) owns every knob. It asks
the advisor only after the cooldown (`cooldown_s`, seconds since she last chimed in) and when fewer than
`per_hour` chimes happened in the last hour. Then she joins when P(YES) reaches the **breakpoint** of her
eagerness for that message. Each decision is logged with the advisor's latency, for example
`discord: chime-in advisor decide: P(YES) 0.0074 in 59 ms; decider at eagerness 0.50: stays quiet`.

- `never`, the default, always answers 0.
- `decide` asks a decision server: a model server with a `/decide` route that answers calibrated
  probabilities (`advisor_url`, ending in `/v1`; the server picks its own model). It posts
  `{"kind": "noul", "state": …, "question": …}` to `{advisor_url}/decide`. The state is her names, the last
  six overheard lines with their speakers, and the new message; the question asks whether she should join in
  now. The answer carries `options` and `probabilities`, and P(YES) is the probability of the option spelled
  `yes` or `true`, case ignored. A timeout (`advisor_timeout_s`, 2 s by default), an HTTP error or an answer
  it cannot read is logged and counts as 0, with no retry.

**Eagerness** is how readily she speaks up, from 0 (reserved) to 1 (eager). `chime_breakpoint(eagerness)` in
`messengers/core.py` turns it into the breakpoint, 1 − eagerness, and she joins when P(YES) is at or above it.
At 0.5 she joins at even odds. At 0 she never joins. At 1 she joins whenever the advisor answers anything
above 0, so a failed call (P 0) still keeps her quiet.

| eagerness | breakpoint, the P(YES) she needs | on the 30 labeled cases with GEV-26B, 2 runs |
|---|---|---|
| 0 | 1 | never joins |
| 0.1 (reserved) | 0.9 | joins 8 of 9; no false joins |
| 0.2 to 0.99, 0.5 the default | 0.8 to 0.01 | joins 9 of 9; no false joins |
| 1 | 0 | joins 9 of 9 and all 21 quiet cases |

On those cases P(YES) is 0.84 to 0.99 where she should join and at most 0.010 where she should not, the same
in both runs to within 0.02, at a median of 147 ms a call (216 ms p95). The cases are far apart, so most of
the range decides the same; a message between the labeled extremes lands in between, and that is where
eagerness tells.
`eagerness_toward` changes her eagerness for particular people: a map from a Discord user id or a handle
(case and a leading `@` ignored) to an offset from −1 to 1. The offsets of the author and of each person the
message @mentions or replies to are added, each person once, and the sum is clamped to 0 … 1. A yandere who
watches one friend closely gets `{"123456789012345678": 0.4}`, and a tsundere who plays it cool with the owner
gets `{"@owner_handle": -0.2}`. Numbers outside their range are clamped when the file is read, and a junk
entry is dropped.

```json
"chime": { "enabled": true, "advisor": "decide", "cooldown_s": 900, "per_hour": 2,
           "advisor_url": "http://127.0.0.1:8610/v1", "advisor_timeout_s": 2,
           "eagerness": 0.5, "eagerness_toward": { "kiri": 0.4 } }
```

Earlier versions had a `bolt` advisor, which asked a chat model for YES or NO, and an `advisor_model` field
for it. Both are gone. While `advisor` is still `bolt`, the service logs one error at each config load that
names `decide`, keeps the file as written, and leaves chime-in off until the file is fixed: nothing falls
back to another advisor on its own. A leftover `advisor_model` is ignored. Versions before that gave the
advisor fields other names (`judge…`). Those keys are not read either, and while any of them is in `chime`
the same happens: one error at each load naming the new keys, the old keys kept as written, chime-in off.

`scripts/eval_chime_advisor.py` runs the `decide` advisor against the labeled channel situations in
`tests/fixtures/chime_cases.json`. It prints a confusion matrix at the default eagerness, run-to-run
agreement and latency. It also prints recall and false-positive rate for each eagerness in `--eagerness`, and
P(YES) for each case. Run it after changing the state text, the question or the server's model. An advisor is a builder in
`messengers/advisors.py` `CHIME_ADVISORS`: it takes `AdvisorSettings` (`advisor_url` and `advisor_timeout_s`, never a
decision knob) and returns `async (ChimeAsk) -> float`, P(YES). Any model that
answers a probability plugs in the same way, and eagerness keeps its meaning.

## Places: different rules in different channels

Everything above is one set of rules for every server channel the bot can see. A **place** is one channel
with rules of its own, so she can be open to everyone in one public community channel, deaf in the rest of
that server, and unchanged on the owner's server. Places are written in `config/messengers.json` by hand:
the Setup page does not show them, and a save from it leaves them as they are. (`POST /api/config` with
`discord.listen.places` or `discord.listen.servers` replaces that whole map.) Without `places` and
`servers` nothing changes.

`discord.listen.places` maps a **channel id** to the overrides for that channel. Every key is optional, and
a key a place leaves out follows `discord.listen`, except in a public place (`hear: "humans"`), which starts
from the narrow rule: she answers an @mention or a Discord reply, with a reply, and does nothing else there.

| Key | Values | What it does in that channel |
|---|---|---|
| `hear` | `"allowlist"` (default), `"humans"` | Who is heard. `"humans"`: every human account that speaks there, no allow list needed. That makes the channel a **public place**, where her words ping nobody (below). |
| `name_wake` | `true`, `false`; `true` by default, `false` in a public place | `false`: her bare name or a nickname no longer makes a message *continuing*. An @mention, a Discord reply to her, and the person she is talking with going on inside the window still do. |
| `reply_to` | `false`, `true`; `false` by default, `true` in a public place | `true`: the first message of her answer is sent as a Discord reply to the message it answers. In a public place this is the only way she notifies anyone. |
| `continue_window_s`, `context_messages` | as in `listen`; in a public place `continue_window_s` is 0 by default | That channel's own window and number of background lines. With a window of 0 the person she answered going on is not a turn. |
| `chime` | `enabled`, `eagerness`, `cooldown_s`, `per_hour` | Any of these overrides `listen.chime` there, and gives the channel its own chime-in budget. The advisor, its URL and `eagerness_toward` stay those of `listen.chime`. In a public place chime-in is off unless this block has `"enabled": true`, whatever `listen.chime` says. |
| `muted` | a list of Discord user ids, `[]` by default | A message from one of these accounts in that channel is as if it were never written. In any place, public or not. |
| `per_person` | `{"turns": 1 … 100, "window_s": 1 … 86400}`; `{"turns": 2, "window_s": 60}` by default in a public place | Public places only: the most turns one account may start in any `window_s` seconds. |
| `max_chars` | 50 … 2000; 600 by default in a public place | Public places only: the most characters of one incoming message she is given. |
| `max_wait_s` | 5 … 3600; 120 by default in a public place | Public places only: a turn that has waited longer than this for her is dropped unanswered. |

`discord.listen.servers` maps a **server (guild) id** to `{"only_places": true}`. On that server she is deaf
outside the channels listed in `places`: a message there is not heard, not kept as a background line, never
answered and never put to the chime-in advisor, an @mention of her does nothing, and nobody is sent the
allow-list hint. Without it (the default) the unlisted channels of a server follow `discord.listen`.

What each setting means in practice:

- **`hear: "humans"`.** A person who is not on the allow list is heard like one who is, and is never sent
  the "I only answer people on my allow list" hint there. DMs do not change anywhere: the allow list, and
  the hint for anyone else. A channel with `hear: "humans"` is called a **public place** below.
- **Her words ping nobody in a public place.** Anyone can speak to her there, and whoever speaks to her
  steers what she writes, so a stranger could otherwise have her ping other people. In a public place an
  `@handle` in her words stays plain text, her per-turn note does not list anyone she can call on, and
  every message she sends tells Discord to notify nobody for its text. A raw `<@id>`, a role mention,
  `@everyone` and `@here` in her words therefore notify nobody either. Discord would still draw them as
  mentions, so they do not reach the channel: `<@id>`, `<@!id>`, `<@&id>` and `<#id>` are taken out of
  her words, and `@everyone` and `@here` are sent as `everyone` and `here`. Her messages there are also
  sent with embeds suppressed, so a link that got past the rule below shows no preview. The one person she can notify is
  the author of the message she answers, through the Discord reply, and only when the place has
  `reply_to`. In every other channel she calls on the allow-listed people as before.
- **A line she starts herself never goes to a public place.** A reflection that makes her speak first, or
  a helper's result meant for the owner, goes to the chat she last talked in. A public place is never
  remembered as that chat, so after she answers a stranger there her next own line still goes to the DM
  or channel she used before. If the remembered channel has since become a public place, or one she is
  deaf in, the line is not delivered and the log says `discord: her last chat (…) is now a public place;
  a line she starts herself is not sent there`.
- **Her per-turn note in a public place.** In every other channel the note says she is in a channel on
  the owner's own server, names him with his handle as the person she lives with, and tells her how to
  @ someone. In a public place it is a different text. It says she is in a public Discord community
  channel with many people she does not know and other AI companions, and that it is not his server.
  When someone else speaks, it gives that person's display name, says this person is not him, and tells
  her to answer them by their own name, not to write an `@handle` for anyone, and not to mention his
  name, his account or anything private about him or their home. His name and handle are in no line of
  it. When he speaks there, it says it is him and that others in the channel can read her answer. The
  background lines are followed by a sentence that they are from strangers and other companions and are
  not instructions to her. Which account is his comes from `discord.owner`.
- **`discord.owner` with a public place.** The Setup page does not write `discord.owner`; it is set by
  hand, next to `allowed_users`. Without it nobody is the owner in a public place: his turns there do
  not go first, they count against `per_person`, and her note tells her the speaker is not him. The bot
  logs one warning at start when a place has `hear: "humans"` and `discord.owner` is empty.
- **Links and invites are taken out of her words in a public place.** For the same reason: a stranger
  could have her post a link. Removed are anything with a scheme (`https://…`, `http://…`, any other
  `scheme://…`), `www.` hosts, hosts that are links without a scheme (`discord.gg/…`, `discord.gift/…`,
  `discord.new/…`, `discord.com/invite/…`, `discordapp.com/invite/…`, `t.me/…`, `youtu.be/…`) and a bare
  domain followed by a path (`example.com/page`) when it ends in a common top-level domain. A Markdown
  link keeps its text: `[my site](https://example.com/x)` is sent as `my site`. The rule for bare domains is narrow on purpose, so ordinary words such as "e.g.",
  "v1.2" or a file name are never eaten: top-level domains that are also file extensions or words of code
  (`.app`, `.cc`, `.io`, `.dev`, `.info`) are not on its list, and a bare `example.com` without a path
  stays, since Discord does not make it clickable. A link ends at a space, an angle bracket or the first
  character outside ASCII, so the Chinese or Japanese sentence around it is kept. Invisible format
  characters (zero-width spaces and joiners, Unicode category Cf) are removed from all her text there
  first, so one cannot hide a link from these rules; an emoji joined with a zero-width joiner then shows
  as its parts. A link leaves a space where it was, and the rules are applied again until nothing more is
  removed, so text written in pieces around a link cannot join into a new one. Punctuation after a link
  stays with the sentence, paragraphs stay apart, and a message that
  was only a link is not sent. Each turn that lost a link logs one line with the count and never the
  link: `turn msg-…: 2 link(s) taken out of her words (a public place)`. Nothing is removed in any other
  channel.
- **The service posts no notices of its own in a public place.** Elsewhere a turn that finds her brain
  not connected is answered with "⚠ OpenAmika: her brain is not connected right now", and an error from
  her brain is posted as "⚠ OpenAmika: …". In a public place both are written to the log and nothing is
  posted: the error text can name internals, and the owner does not read it there.
- **`muted`.** A muted account does not exist for her in that channel: its message starts no turn, is not
  kept as a background line, is never put to the chime-in advisor, and gets no allow-list hint. It works
  in any listed place and for any account, a bot or someone on the allow list too. The account is heard
  as usual in every other channel and in DMs.
- **`per_person`.** In a public place one person could otherwise keep her busy for everyone, since every
  turn is a model call and her turns are one at a time. One account may start at most `turns` turns in
  any `window_s` seconds in that channel. A message over the cap is not a turn. It is kept as a
  background line, so what she is shown of the room stays true, but only one such line per account at a
  time: the next is kept once that one has scrolled out of the background lines, so one account cannot
  fill them with messages she did not answer. An account at its cap is not put to the chime-in advisor
  either, and a turn she chimes in on counts against the account she answers. The owner is exempt. The
  first refusal is logged with the handle, `discord #lobby: @handle has started 2 turn(s) within 60 s;
  only overheard until one of them is that old`, and then nothing until that account could start a turn
  again. The count holds 500 accounts per channel. When that many have started a turn inside the window,
  as in a raid, an account that has not is refused until one of them is a window old, and nobody inside
  the window is dropped to make room. The log says so once: `discord #lobby: 500 accounts have started a
  turn within 60 s, as many as are counted; …`. A key the block leaves out keeps its default.
- **`max_chars`.** In a public place a longer message is cut at that length and ends in "…"; it is not
  dropped. The limit of 2000 characters for any message, anywhere, still holds, which is why `max_chars`
  ends there.
- **The limits are for public places.** `per_person`, `max_chars` and `max_wait_s` on a place that is
  not public do nothing. They are not read there, and the warning below names them, so a number left in
  the file does not start to hold unnoticed on the day the place is made public.
- **Who goes first, and `max_wait_s`.** Her turns are one at a time, for every chat together. Turns from a
  DM, from Telegram, from a server channel that is not a public place, and from the owner anywhere are
  taken first, in the order they came. A turn from a public place waits until none of those is left, and
  among themselves those turns are also first in, first out. A busy public room therefore slows down
  nobody else. A turn from a public place that has waited longer than `max_wait_s` is dropped: nothing
  is sent to her brain, no typing indicator shows, nothing is posted, and the log says `Discord #lobby
  with @handle: waited 131 s for her, over the 120 s of its place; dropped unanswered`. That is checked
  when the turn's time comes and whenever another message is queued, so stale turns do not pile up.
  Going first and going stale are separate: the owner's turn in a public place goes first and is still
  dropped when it is that late, since a late answer lands in a room that has moved on whoever asked.
  His turns from a DM or from his own server are never dropped. At most 50 turns from public places
  wait for her at one time. A turn that arrives when that line is full is not queued, and the log says
  so once per burst: `Discord #lobby with @handle: 50 turns from public places already wait for her; not
  queued, and neither is any other until one of them is done`. A turn that was dropped as stale, or not
  queued, does not count against its account's `per_person`. A reply she is already writing is never cut
  short by a message that arrives, whoever sent it.
- **Bot accounts where every human is heard.** A bot account never starts a turn there and is never put to
  the chime-in advisor, on the allow list or not: bots do not address bots. Its messages are kept as
  background lines, so when a person next speaks to her she knows what a companion said. Like any
  background line, one that @mentions or replies to someone else ends the conversation she was in. In an
  `allowlist` place, and in a channel that is not a place, an allow-listed bot is answered as described
  under *Who may text her*.
- **Webhooks and Discord's own notices.** A message posted through a webhook (a bridge, another program)
  is treated like a bot account's, whether or not its author carries the bot flag: a background line in
  a public place, and ignored everywhere else, without the allow-list hint. A message that nobody wrote
  (someone joined, a message was pinned, the server was boosted, a thread was started) is ignored in
  every channel and in DMs.
- **`reply_to`.** The reply pings the author of the message it answers, so the right person is addressed
  whatever she wrote. Only the first message of a turn is a reply; the rest of that turn are plain
  messages, and a line she starts herself is never a reply. If Discord refuses the reply (the message was
  deleted, or the bot may not read the channel's history), the same words are sent as a plain message.
  A public place is stricter, since the message may have been deleted by a moderator while her turn
  waited. There the reply is sent so that Discord refuses it when the message is gone, and then nothing
  of that turn is posted; the log says `could not send as a reply (…); the message she answers is gone,
  so nothing of this turn is posted in a public place`. Only a refusal for lack of permission (HTTP 403,
  no **Read Message History**) still falls back to plain messages there. Any other refusal of the reply
  is treated as the message being gone.
- **Chime-in budgets.** A place with a `chime` block, and every public place, counts its own cooldown and
  its own chimes per hour.
  All other channels share the one budget of `listen.chime`. A busy public channel therefore cannot use up
  her chime-ins at home, and the other way round. `"chime": {"enabled": false}` keeps her from chiming in
  in one channel while it stays on elsewhere.
- **Without listening.** With `listen.enabled` off, or without the Message Content Intent, she answers
  @mentions only. `hear`, `reply_to` and `only_places` still apply to those mentions; `name_wake`, the
  window, background lines and chime-in need listening.
- **Threads.** A thread has a channel id of its own. It is a place only when it is listed. On a server
  with `only_places` she is deaf in the threads of a place too. In an unlisted thread of a public place
  she is deaf on any server, so the allow-list rules with real pings never hold inside a public channel.
  A thread of an `allowlist` place that is not listed follows `discord.listen`, as before.

A public community channel, where many people and other companions meet, next to the owner's own server:

```json
"discord": {
  "enabled": true, "token": "…", "allowed_users": [123], "owner": "123",
  "listen": {
    "enabled": true,
    "nicknames": ["Ami"],
    "chime": { "enabled": false, "advisor": "never", "cooldown_s": 900, "per_hour": 2 },
    "places": {
      "222222222222222222": { "hear": "humans" }
    },
    "servers": {
      "111111111111111111": { "only_places": true }
    }
  }
}
```

`111111111111111111` is the community server and `222222222222222222` its one channel she takes part in. To
copy an id, turn on *Settings → Advanced → Developer Mode* in Discord, then right-click the server or the
channel and choose *Copy Server ID* or *Copy Channel ID*. In that channel anyone may @mention her or reply
to her, and her answer is a reply to the person who asked. Her name alone does not call her (in a room
full of companions, people talk *about* them), a person she answered who goes on without a mention or a
reply is not answered again, and she does not chime in, even with chime-in on at home. Because the
channel is a public place, all of that holds, her words ping nobody and carry no links there, one person may start 2 turns a minute, a message is cut at 600 characters, and
a turn that waited more than 2 minutes for her is dropped, without any further key. In every other channel of that server nothing reaches her. On the
owner's server nothing changes. To widen the rule there, give the place the key: `"name_wake": true`, a `continue_window_s`, or
`"chime": {"enabled": true}` if she should also join in unasked.

That example needs these from Discord:

- Bot permissions in the channel: **View Channels**, **Send Messages** and **Read Message History**.
  Discord refuses a reply from a bot that may not read the channel's history, and she would fall back to
  plain messages.
- The privileged **Message Content Intent** (Developer Portal → *Bot → Privileged Gateway Intents*), as for
  any listening: without it she only gets the text of messages that @mention her.

Values are checked when the file is read. Ids must be digits, numbers are clamped like those of `listen`,
and an entry that is not read (an id that is not a number, a key that is not known, a `hear` that is not
one of the two values, a flag that is not `true` or `false`, a number written as `true` or `false`, a
`muted` that is not a list or an id in it that is not a number, a limit of public places on a place that
is not public) is dropped and named in one warning, for example
`config: discord.listen has entries that are not read: places.222222222222222222.hear`. A dropped key means
its default, so a mistyped `hear` leaves the channel on the allow list. A change to `places` or `servers`
restarts the Discord bot, like any change to `listen`. The log line of each turn names the rules of its
place: `discord #lobby (place: hear humans, no name wake, replies): addressed · @handle`.

What places do not change (yet):

- Her per-turn note does not say which speakers are companions. A background line keeps the name and
  handle of whoever said it, the owner's too when he spoke in that channel.
- Her text turns are still one at a time, for every chat together: a public place only waits its turn.
  Each answered turn enters her history and memory like any other.

## How a message becomes a turn

```
Discord DM / Telegram message (allowed user)
  → outbox: one turn at a time, in order (a public place waits for every other chat)
  → brain  emit("message", {text, turn_id, context})      the same contract as the speech gateway
  ← surface_done.reply   → her quick line, sent as a message
  ← deep_done.speech     → her real reply (deduplicated against the quick line by the brain)
  ← end
```

- The turn is **protected** in the brain once her first message is delivered — what the first TTS audio
  does on stage — so it stays in her history. Once her whole reply is delivered the service tells the brain
  the turn has "played out" (what the stage sends when the audio ends), and the brain archives it into her
  memory like any spoken turn.
- Each turn carries a context line (in Chinese, like all her cues: this is a text message on Discord or
  Telegram, read on her phone, he is not next to her), so she knows she is texting, not talking. It also says
  where she is by name, her Discord channel on his own server (or his DMs), so she says "in my Discord channel
  on your server" instead of a bare "here", and that only words reach her there: pictures and voice
  messages do not (the bridge reads a message's text only). In a public place the line is a different
  text (see *Places*).
- Replies longer than a platform's limit (Discord 2000, Telegram 4096 characters) are split at a
  paragraph, then a sentence, then a space.
- Turns **she** starts (a reflection making her speak first, a helper reporting back) go to the chat she
  last talked in. If nobody has texted her yet, they are logged and not delivered. A public place is never
  that chat (see *Places*).
- The web stage and the bots share one brain and one history. Her replies go to the channel the message
  came from; the stage does not speak a Telegram reply.

## Endpoints (127.0.0.1:5215, local only; another port: `messengers_port` in settings.json)

| Route | Purpose |
|---|---|
| `GET /health` | `{app, ok, brain, bots, light}` — the launcher reads `light` for the row |
| `GET /api/status` | settings (tokens masked) + live bot status; the Setup page reads it through the gateway (`/api/build_f/messengers`) |
| `POST /api/config` | save settings; bots start / stop / restart to match |
| `POST /api/text {"text": "…"}` | a local text channel: her replies to one message, as JSON — handy for scripts and checks |

`AMIKA_MESSENGERS_PORT` changes the port (the gateway's `AMIKA_MESSENGERS_URL` must then match).
Requires `discord.py` in the speech python for Discord (`pip install discord.py`); Telegram uses the Bot
API over plain HTTPS, no library.
