"""The brain answers OpenAmika's own programs on this PC, not web pages.

The brain has no web pages. Its clients are programs on this PC: the speech gateway and the messengers service
(python-socketio's AsyncClient over aiohttp, WebSocket only), the gateway's HTTP calls (aiohttp) and the launcher
(urllib), all at http://127.0.0.1:<port>. None of them sends an Origin header, a Fetch Metadata header (Sec-Fetch-Site,
Sec-Fetch-Mode, Sec-Fetch-Dest, Sec-Fetch-User) or a prefetch header (Sec-Purpose, Purpose). A browser sends Origin
when a page fetches from another site, posts a form or opens a WebSocket, adds the Sec-Fetch-* headers to the requests
it makes, and marks a prefetch or prerender with Sec-Purpose or Purpose; a page whose own name was pointed at 127.0.0.1
(DNS rebinding) keeps that name in the Host header.

So the brain serves a request only when
  * it comes from this PC (REMOTE_ADDR is a loopback address),
  * its Host names this PC (localhost, 127.0.0.1 or [::1], any port),
  * it carries no Origin header, and
  * it carries none of those browser headers. The one exception is GET / with Sec-Fetch-Site: none and no Sec-Purpose
    or Purpose: the brain's address typed into a browser, which is redirected to her chat page.
Anything else gets 400 before a route or Socket.IO sees it.

A GET route must only read (or probe, like the Setup and Tools pages' checks, or connect a tool server that is
switched on and ask it what reads, like the Smart home panel's GET /api/build_f/iot); anything that changes something
is a POST.

webui.py wraps the whole app in LocalOnly after SocketIO(app), so /socket.io is covered as well as every route, gives
Socket.IO refuse_any_origin as its own origin rule (the same answer one layer further in) and offers Socket.IO over
WebSocket only. Standard library only.
"""
from __future__ import annotations

import ipaddress
import json
from urllib.parse import urlsplit

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# the prefetch and prerender marks; the Fetch Metadata headers are every HTTP_SEC_FETCH_* key
_PURPOSE_KEYS = ("HTTP_SEC_PURPOSE", "HTTP_PURPOSE")
_LOGGED_MAX = 50            # distinct refusals logged once each; a page that keeps trying does not fill the log


def host_is_local(host) -> bool:
    """True when a Host header names this PC: localhost, 127.0.0.1 or [::1], with any port or none. The name counts
    as sent (lower-cased), so "localhost." is another name. A missing or unparseable Host is not local."""
    if not host:
        return False
    try:
        return urlsplit("//" + host).hostname in LOCAL_HOSTS
    except ValueError:          # "[::1" and the like
        return False


def peer_is_local(address) -> bool:
    """True when the address a request came from (REMOTE_ADDR) is this PC's: a loopback address, IPv4 or IPv6, also
    written as an IPv4-mapped IPv6 address (a server listening on :: sees 127.0.0.1 as ::ffff:127.0.0.1)."""
    try:
        ip = ipaddress.ip_address(str(address or ""))
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return (mapped or ip).is_loopback


def refuse_any_origin(origin, environ=None) -> bool:
    """Socket.IO's cors_allowed_origins: no web page may open a connection to the brain (python-engineio calls this
    with each request's Origin). Never [] instead: an empty list turns Socket.IO's origin check off."""
    return False


def _typed_address(environ) -> bool:
    """GET / as a browser sends it for the brain's address typed in (or a bookmark): Sec-Fetch-Site none, and not a
    prefetch or prerender. The brain answers it with a redirect to her chat page and nothing else."""
    return (environ.get("REQUEST_METHOD") == "GET" and environ.get("PATH_INFO") == "/"
            and str(environ.get("HTTP_SEC_FETCH_SITE")).strip().lower() == "none"
            and not any(key in environ for key in _PURPOSE_KEYS))


def refusal(environ):
    """(why, what) when the brain does not serve this request, else None."""
    host = environ.get("HTTP_HOST")
    if not host_is_local(host):
        return ("The brain answers only requests addressed to this PC (localhost, 127.0.0.1 or [::1]).",
                f"Host {host[:80]!a}" if host else "no Host header")
    peer = environ.get("REMOTE_ADDR")
    if not peer_is_local(peer):
        # only with a HANE_HOST other than 127.0.0.1 set by hand: another machine reached the port
        return ("The brain answers only programs on this PC (the request came from another address).",
                f"from {str(peer)[:60]!a}" if peer else "no peer address")
    if "HTTP_ORIGIN" in environ:
        return ("The brain answers only OpenAmika's own programs, not web pages (the request carries an Origin header).",
                f"Origin {environ['HTTP_ORIGIN'][:80]!a}")
    marks = [key for key in environ if key.startswith("HTTP_SEC_FETCH_") or key in _PURPOSE_KEYS]
    if marks and not _typed_address(environ):
        # a request a browser made, for a page (an image, a link, a no-cors fetch) or ahead of one (a prefetch), even
        # without an Origin header; the log names the prefetch mark or Sec-Fetch-Site when there is one
        key = next((key for key in (*_PURPOSE_KEYS, "HTTP_SEC_FETCH_SITE") if key in environ), min(marks))
        return ("The brain answers only OpenAmika's own programs, not web pages (a browser sent this request).",
                f"{key[len('HTTP_'):].replace('_', '-').title()} {str(environ[key])[:40]!a}")
    return None


class LocalOnly:
    """WSGI middleware: a request refusal() names gets 400 and never reaches the app."""

    def __init__(self, app):
        self.app = app
        self._logged = set()

    def __call__(self, environ, start_response):
        refused = refusal(environ)
        if refused is None:
            return self.app(environ, start_response)
        why, what = refused
        if what not in self._logged and len(self._logged) < _LOGGED_MAX:
            self._logged.add(what)
            # ascii(): what a page sent is logged escaped, never as raw characters on the console
            print(f"[brain] refused a request for {environ.get('PATH_INFO', '')[:80]!a} ({what}): {why}")
        body = json.dumps({"ok": False, "error": why}).encode("utf-8")
        start_response("400 Bad Request", [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
        return [body]
