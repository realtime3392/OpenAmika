"""Who may use the speech gateway (speech/api.py): this PC's own pages, the owner's devices over Tailscale Serve or a
reverse proxy of the owner's, and programs on this PC (the launcher and scripts send no Origin; the vision service's
socket client sends the gateway's own).

The gateway listens on 127.0.0.1, but every web page open in a browser on this PC can send requests there too. Two
kinds of page must get nothing:

- a page from another site: the browser names that site in the Origin header of a POST and of a WebSocket handshake
  (an HTML form posted to the gateway included), and says cross-site or same-site in Sec-Fetch-Site;
- a site that points a name of its own at 127.0.0.1 (DNS rebinding): the browser then takes the gateway for that site
  and sends that site's name as Host and in Origin, so "Origin equals this server" holds for it.

LocalGuard is an ASGI middleware in front of every route, HTTP and WebSocket alike:

- it answers a Host of localhost, 127.0.0.1 or ::1, or an IP address listed in OPENAMIKA_ALLOWED_HOSTS, at any port.
  A name whose address the network decides is answered only as a proxy in front of the gateway hands it on, that is
  when the Host names a port that is not the one the gateway listens on (a browser that reaches the gateway itself
  always names the gateway's own port; a Host without a port stands for 80 and 443): a Tailscale Serve name
  (*.ts.net) over https only, and a host name listed in OPENAMIKA_ALLOWED_HOSTS over http or https. Tailscale Serve
  (Tailscale_Serve_OpenAmika.bat, --https) hands a request on with X-Forwarded-Proto: https from 127.0.0.1, where
  uvicorn takes the scheme from it. Any other Host gets 400, with what to set up;
- it opens a WebSocket only without an Origin or with the gateway's own origin, whose scheme is the page's (http, or
  https when uvicorn took it from X-Forwarded-Proto), never the socket's own ws/wss. A default port (:443 with https,
  :80 with http) counts as none, in the Origin and in the Host: a Host that writes it out is handed on without it, so
  the routes' own same-origin rules compare it as a browser writes its Origin;
- it refuses a POST (every method but GET and HEAD) that names another origin (403), before its body is read. A route
  that changes something still applies its own, stricter rule;
- it refuses a GET or HEAD under /api/ (403) that a browser sends for a page of another site (Sec-Fetch-Site neither
  same-origin nor none, or an Origin that is not the gateway's own) or as a prefetch of the address itself
  (Sec-Purpose or Purpose without Sec-Fetch-Site: same-origin). Her pages ask same-origin, also while the browser
  prerenders one (then with Sec-Purpose), a program sends none of these, and an address typed in says none. Those
  routes are her settings and data, and many of them ask the brain, the voice server or the messengers service in
  turn;
- it refuses a body larger than max_body (413): before it is read when its size is declared, else as it arrives;
- every page it answers (text/html) may be shown in a frame by the gateway's own pages only (FRAME_HEADERS). A 304
  carries no type and the browser shows what it stored with this answer's headers, so every 304 carries them too.

OPENAMIKA_ALLOWED_HOSTS is an environment variable, set in the window before Start_OpenAmika.bat starts her: entries
separated by commas, each a host name ("amika.example.org"; a port written with it is ignored; a name in another
script is taken in its xn-- form, as the browser sends it), "*.example.org" for every name under example.org, or an
IP address, which matches only itself. An entry that is none of these (a URL, a path, a bare "*", ".example.org",
names separated by ";", a name with a space or "user@") is not used, and the gateway logs once at start what to write
instead.

A reverse proxy sets these headers itself, from 127.0.0.1: the browser's Host as it came, port included;
X-Forwarded-Proto with the browser's scheme (https when it ends TLS), never one that came with the request; and
X-Forwarded-For (speech/README.md). Otherwise her sockets and every change her pages send are refused. A proxy that
replaces the Host with 127.0.0.1 must at least send X-Forwarded-For, or every request through it counts as this PC's
own (pet_window.is_local). The gateway logs once when a request for one of this PC's names carries the Origin of a
page under another name.
"""
import ipaddress
import json
import logging
import os
import re
from urllib.parse import urlsplit

from starlette.exceptions import HTTPException

from pet_window import LOCAL_NAMES

ALLOWED_HOSTS_ENV = "OPENAMIKA_ALLOWED_HOSTS"
TAILSCALE_SUFFIX = ".ts.net"
DEFAULT_PORTS = {"http": 80, "ws": 80, "https": 443, "wss": 443}
# The largest request the gateway takes. The biggest a page sends is a stage photo (25 MB); a recording for
# /api/v1/asr is read into memory whole and recognised in one go, and 64 MB is about 35 minutes of 16 kHz WAV.
MAX_BODY_BYTES = 64 * 1024 * 1024
# The answers to a Host it does not take (400, text/plain): what the person must set up. The launcher's gateway
# listens on 127.0.0.1 only, so [::1] is not named, although a Host of ::1 is answered.
WRONG_HOST = ("OpenAmika answers only at localhost and 127.0.0.1. To open her pages under another name through a "
              f"reverse proxy of your own, set the environment variable {ALLOWED_HOSTS_ENV} to that name before "
              "Start_OpenAmika.bat starts her (speech/README.md).")
# The launcher's gateway listens on 127.0.0.1, so a browser reaches it at this PC's LAN address only when it was
# started by hand on 0.0.0.0.
WRONG_PORT = (f"OpenAmika answers a name in {ALLOWED_HOSTS_ENV} only through a reverse proxy, on a port other than "
              "her chat port (speech/README.md). A gateway started by hand on 0.0.0.0 (YUMEHA_HOST) is opened at "
              "this PC's IP address: list that address in the variable instead.")
WRONG_TAILSCALE = ("OpenAmika answers her Tailscale name only through Tailscale Serve over https, on a port other "
                   "than her chat port: Tailscale_Serve_OpenAmika.bat sets that up (tailscale serve --https=8447).")
FOREIGN_PAGE = "Use the OpenAmika page for this action."
# A change from a page under a name in OPENAMIKA_ALLOWED_HOSTS or a Tailscale name that reached the gateway under
# another address than the page's own: a reverse proxy that does not pass the browser's Host on as it came (nginx's
# $host leaves the port out), or ends TLS without saying so.
PROXIED_PAGE = ("This page reached OpenAmika under another address than its own. A reverse proxy must pass the "
                "browser's Host on as it came, port included, and send X-Forwarded-Proto: https from 127.0.0.1 when "
                "it ends TLS (speech/README.md).")
# Any page of another site that sends a request to this PC's address makes this line too, so it says what to check
# only for a proxy.
PROXY_NOTE = ("A request for this PC's own name carried the Origin of a page under another name. Without a reverse "
              "proxy in front of OpenAmika, nothing needs to change: it came from a page of another site. A reverse "
              "proxy must pass the browser's Host on as it came, port included (and send X-Forwarded-Proto: https "
              "from 127.0.0.1 when it ends TLS); one that replaces the Host with 127.0.0.1 must at least send "
              "X-Forwarded-For, or every request through it counts as this PC's own. Never clear the Origin header "
              "to make it work (speech/README.md). This is said once.")
# A host name in OPENAMIKA_ALLOWED_HOSTS as a browser sends it in Host: labels of letters, digits, "-" and "_"
# separated by dots (a trailing dot stays: "localhost." is another name), with "*." in front for every name under it.
HOST_NAME = re.compile(r"(\*\.)?[a-z0-9_-]+(\.[a-z0-9_-]+)*\.?")
# What her pages' own requests say in Sec-Fetch-Site (an address typed in or a bookmark says none); a program sends
# no such header.
OWN_FETCH_SITES = ("same-origin", "none")
# Sent with every page (text/html): only the gateway's own pages may show one in a frame, and none does, so no page of
# another site shows hers inside its own, where the person's clicks and keys would reach her buttons. The desktop pet
# shows the page as its window's own document, which no frame rule touches.
FRAME_HEADERS = ((b"content-security-policy", b"frame-ancestors 'self'"), (b"x-frame-options", b"SAMEORIGIN"))

# a child of api.py's logger, so its lines go where the gateway's own go (logs/speech.log under the launcher)
log = logging.getLogger("yumeha.local_guard")


def host_name(host):
    """The name in a Host header, lower-cased and without its port ("[::1]:53000" -> "::1"); None when it has none.
    A trailing dot stays: "localhost." is another name."""
    try:
        return urlsplit("//" + host).hostname if host else None
    except ValueError:
        return None


def is_address(name):
    """True for an IP address ("192.168.1.20", "fd00::1"): no DNS answer decides where it points."""
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def through_a_proxy(host, scope):
    """True when the Host names a port other than the one the gateway listens on (scope["server"]). A browser that
    reaches the gateway itself names the gateway's own port; Tailscale Serve and a reverse proxy hand the browser's
    Host on, with the port the browser used on them (none for 443 or 80, so a Host without a port stands for both).
    False when either port is not known or not valid."""
    try:
        listening = int((scope.get("server") or ())[1])
        port = urlsplit("//" + host).port
    except (IndexError, TypeError, ValueError):
        return False
    return listening not in (80, 443) if port is None else port != listening


def _allowed_entry(entry):
    """(name, None) for one usable entry of OPENAMIKA_ALLOWED_HOSTS, else (None, what to write instead)."""
    if "://" in entry:
        try:
            name = urlsplit(entry).hostname
        except ValueError:
            name = None
        return None, f"write the name only: {name}" if name else "write a host name, not an address of a page"
    if ";" in entry:
        return None, "separate the names with commas: " + ", ".join(p.strip() for p in entry.split(";") if p.strip())
    if "/" in entry:
        name = host_name(entry.split("/", 1)[0])
        return None, f"write the name only: {name}" if name else "write a host name, not a path"
    if "@" in entry:
        name = host_name(entry.rsplit("@", 1)[1])
        return None, f"write the name only: {name}" if name else "write a host name, *.example.org or an IP address"
    name = entry if is_address(entry) else host_name(entry)          # an IPv6 address with brackets or without
    if name and is_address(name):
        return str(ipaddress.ip_address(name)), None      # as a browser writes it in Host: "FD00:0::2" is "fd00::2"
    if name and not name.isascii():
        # the browser sends a name in another script in its xn-- form; a name whose letters the older rules of
        # Python's codec write otherwise than a browser (the German sharp s) is not guessed at
        try:
            ascii_name = name.encode("idna").decode("ascii")
            if ascii_name.encode("ascii").decode("idna") != name:
                return None, "write the name in its xn-- form, as the browser sends it"
            name = ascii_name
        except UnicodeError:
            return None, "write the name in its xn-- form, as the browser sends it"
    if name and HOST_NAME.fullmatch(name):
        return name, None
    if entry.startswith(("*", ".")):
        return None, "write *.example.org for every name under example.org"
    return None, "write a host name, *.example.org or an IP address"


def read_allowed_hosts(value=None):
    """(names, unusable) for OPENAMIKA_ALLOWED_HOSTS (None: read the variable). names: each usable entry lower-cased,
    a port written with it dropped; unusable: (entry, what to write instead) for every other one."""
    if value is None:
        value = os.environ.get(ALLOWED_HOSTS_ENV, "")
    names, unusable = [], []
    for entry in str(value).split(","):
        entry = entry.strip()
        if entry:
            name, advice = _allowed_entry(entry)
            if name:
                names.append(name)
            else:
                unusable.append((entry, advice))
    return tuple(names), tuple(unusable)


def allowed_extra_hosts(value=None):
    """The names OPENAMIKA_ALLOWED_HOSTS adds (read_allowed_hosts without what it does not use)."""
    return read_allowed_hosts(value)[0]


def listed(name, extra):
    """True for a name in `extra` ("*.example.org": a name under example.org, not example.org itself). An IP address
    matches only itself, never a "*." entry ("*.20" lists no address)."""
    if not name:
        return False
    if is_address(name):
        return str(ipaddress.ip_address(name)) in extra
    return any(name.endswith(entry[1:]) if entry.startswith("*.") else name == entry for entry in extra)


def host_allowed(name, extra=(), secure=False, proxied=False):
    """True for a name of this PC: a local one, or an IP address in `extra`, at any port; a Tailscale Serve name over
    https (secure) and a host name in `extra` over either scheme, each only when proxied (through_a_proxy)."""
    if not name:
        return False
    if name in LOCAL_NAMES or (is_address(name) and listed(name, extra)):
        return True
    return proxied and (listed(name, extra) or (secure and name.endswith(TAILSCALE_SUFFIX)))


def own_origin(scope, host):
    """The origin of the gateway's own pages, as this request reached it: https when the page came over https (a
    WebSocket's scheme is ws or wss), and the Host as the browser sent it."""
    return ("https" if scope.get("scheme") in ("https", "wss") else "http") + "://" + host


def origin_key(origin):
    """(scheme, host, port) of an origin, its default port filled in ("https://a.example" and "https://a.example:443"
    are one); None for anything that is not an http(s) origin ("null", a path, a broken port)."""
    try:
        parts = urlsplit(str(origin).strip().lower())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None \
            or parts.path or parts.query or parts.fragment:
        return None
    return parts.scheme, parts.hostname, port or DEFAULT_PORTS[parts.scheme]


def without_default_port(host, scheme):
    """The Host as a browser would write it: without ":443" when the request came over https or wss, or ":80" over
    http or ws."""
    suffix = f":{DEFAULT_PORTS.get(scheme)}"
    return host[:-len(suffix)] if host and scheme in DEFAULT_PORTS and host.endswith(suffix) else host


def other_site_fetch(headers):
    """True for a request a browser sends for a page of another site (Sec-Fetch-Site neither same-origin nor none) or
    as a prefetch of the address itself (Sec-Purpose or Purpose, unless Sec-Fetch-Site says same-origin). A prefetched
    or prerendered address says none, whichever page asked for it. A page of hers that the browser prerenders (one it
    expects the person to open: an address being typed, a bookmark under the pointer) sends Sec-Purpose with
    same-origin on every request it makes. Those are her page's own, and the page shows what they answered once the
    person opens it."""
    site = headers.get("sec-fetch-site")
    site = None if site is None else site.strip().lower()
    if site is not None and site not in OWN_FETCH_SITES:
        return True
    prefetch = headers.get("sec-purpose") is not None or headers.get("purpose") is not None
    return prefetch and site != "same-origin"


def _first_headers(scope):
    found = {}
    for name, value in scope.get("headers") or ():
        found.setdefault(name.decode("latin-1").lower(), value.decode("latin-1"))
    return found


def _with_host(scope, host):
    """scope with every Host header set to host."""
    encoded = host.encode("latin-1")
    return {**scope, "headers": [(name, encoded if name.lower() == b"host" else value)
                                 for name, value in scope.get("headers") or ()]}


def _pages_unframed(send):
    """send, with FRAME_HEADERS added to the start of every text/html response and of every 304 (a header the route
    set stays)."""
    async def sending(message):
        if message["type"] == "http.response.start":
            headers = list(message.get("headers") or ())
            names = {name.lower() for name, _ in headers}
            kind = next((value for name, value in headers if name.lower() == b"content-type"), b"")
            if kind.lower().startswith(b"text/html") or message.get("status") == 304:
                headers += [header for header in FRAME_HEADERS if header[0] not in names]
                message = {**message, "headers": headers}
        await send(message)
    return sending


async def _answer(send, status, text, content_type="application/json"):
    body = (json.dumps({"detail": text}) if content_type == "application/json" else text).encode("utf-8")
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", (content_type + "; charset=utf-8").encode("latin-1")),
                            (b"content-length", str(len(body)).encode("latin-1"))]})
    await send({"type": "http.response.body", "body": body})


class LocalGuard:
    """extra_hosts: the names allowed besides this PC's own, written as in OPENAMIKA_ALLOWED_HOSTS (None: read from
    that variable). An entry it does not use is logged here, once, as the app starts."""

    def __init__(self, app, extra_hosts=None, max_body=MAX_BODY_BYTES):
        self.app = app
        self.extra_hosts, unusable = read_allowed_hosts(extra_hosts)
        for entry, advice in unusable:
            # in quotes, not repr(): the services write what she heard or said with repr(), which the launcher's
            # diagnose filter takes out (tests/test_launch_diagnose_words.py)
            log.warning(f'{ALLOWED_HOSTS_ENV}: "{entry}" is not used: {advice}.')
        self.max_body = max_body
        self.too_large = f"Too large: the gateway takes at most {max_body // (1024 * 1024)} MB in one request."
        self.proxy_noted = False

    def wrong_host(self, name):
        """The 400 text for a Host it does not answer."""
        if listed(name, self.extra_hosts):
            return WRONG_PORT
        if name and name.endswith(TAILSCALE_SUFFIX):
            return WRONG_TAILSCALE
        return WRONG_HOST

    def note_proxy(self, name, origin):
        """Log PROXY_NOTE the first time a request for a local name carries the Origin of a page under another name."""
        if self.proxy_noted or name not in LOCAL_NAMES or not origin:
            return
        key = origin_key(origin)
        if key and key[1] not in LOCAL_NAMES:
            self.proxy_noted = True
            log.warning(PROXY_NOTE)

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = _first_headers(scope)
        host, origin = headers.get("host"), headers.get("origin")
        name = host_name(host)
        if not host_allowed(name, self.extra_hosts, scope.get("scheme") in ("https", "wss"),
                            through_a_proxy(host, scope)):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})      # before accept: uvicorn answers 403
            else:
                await _answer(send, 400, self.wrong_host(name), "text/plain")
            return
        self.note_proxy(name, origin)
        bare = without_default_port(host, scope.get("scheme"))
        if bare != host:
            scope = _with_host(scope, bare)
        page = origin_key(origin) if origin is not None else None
        foreign = origin is not None and page != origin_key(own_origin(scope, bare))
        if scope["type"] == "websocket":
            if foreign:
                await send({"type": "websocket.close", "code": 1008})
                return
            await self.app(scope, receive, send)
            return
        reading = scope.get("method") in ("GET", "HEAD")
        if foreign and not reading:
            # a page under a name the owner listed for a proxy, or under a Tailscale name: the address it reached the
            # gateway under is not the page's own (the proxy's Host or scheme), which the text names
            hers = page is not None and (listed(page[1], self.extra_hosts) or page[1].endswith(TAILSCALE_SUFFIX))
            await _answer(send, 403, PROXIED_PAGE if hers else FOREIGN_PAGE)
            return
        if reading and scope.get("path", "").startswith("/api/") and (foreign or other_site_fetch(headers)):
            await _answer(send, 403, FOREIGN_PAGE)
            return
        try:
            declared = int(headers.get("content-length", ""))
        except ValueError:
            declared = None
        if declared is not None and declared > self.max_body:
            await _answer(send, 413, self.too_large)
            return
        received = 0

        async def counted():
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body") or b"")
                if received > self.max_body:
                    raise HTTPException(status_code=413, detail=self.too_large)
            return message

        await self.app(scope, counted, _pages_unframed(send))
