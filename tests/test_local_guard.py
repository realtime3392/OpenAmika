"""Who may use the speech gateway: this PC's own pages, the owner's devices over Tailscale Serve or a reverse proxy,
and programs (speech/local_guard.py, in front of every route of speech/api.py), plus the routes that ask more than
that.

A page from another site, or a site that points a name of its own at 127.0.0.1 (DNS rebinding), gets nothing: no
answer under a name that is not this PC's, no WebSocket, no POST, no read under /api/. Offline: the real middleware
around a small Starlette app, through Starlette's TestClient and through uvicorn on an ephemeral 127.0.0.1 port; the
gateway's own routes are lifted out of speech/api.py by AST (the server itself needs the speech stack)."""
import ast
import asyncio
import copy
import http.client
import json
import logging
import os
import shutil
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import local_guard
import pet_window
from local_guard import LocalGuard

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "speech" / "api.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))
ENV = local_guard.ALLOWED_HOSTS_ENV
# the port the gateway listens on in these tests (its chat port); TestClient takes scope["server"] from the URL
GATEWAY_PORT = 53000
TAILNET = "pc.tail1234.ts.net:8447"
# what tailscaled adds when it hands a tailnet browser's request on to 127.0.0.1 (Tailscale_Serve_OpenAmika.bat)
SERVE_HEADERS = {"X-Forwarded-For": "100.101.102.103", "X-Forwarded-Proto": "https", "X-Forwarded-Host": TAILNET,
                 "Tailscale-User-Login": "someone@example.com"}


def gateway(**guard):
    """Pages, her data, a change (POST) and a dialog socket behind LocalGuard; .changes lists every POST body that got
    through, .reads every read of her data."""
    changes, reads = [], []

    async def page(request):
        return PlainTextResponse("her page")

    async def html_page(request):
        return HTMLResponse("<p>her settings</p>")

    async def stored_page(request):
        if request.headers.get("if-none-match") == '"v1"':
            return Response(status_code=304, headers={"etag": '"v1"'})
        return HTMLResponse("<p>her page</p>", headers={"etag": '"v1"'})

    async def data(request):
        reads.append(request.method)
        return JSONResponse({"her": "data"})

    async def change(request):
        body = await request.body()
        changes.append(body)
        return JSONResponse({"ok": True, "size": len(body)})

    async def origin_rule(request):
        # the same-origin rule of speech/api.py's own routes (_stage_require_same_origin and the others)
        return JSONResponse({"netloc": request.url.netloc,
                             "same_origin": request.headers.get("origin") == f"{request.url.scheme}://{request.url.netloc}"})

    async def dialog(ws):
        await ws.accept()
        await ws.send_text("ready")
        await ws.close()

    app = Starlette(routes=[Route("/use", page), Route("/health", page), Route("/setup", html_page),
                            Route("/ui/page.html", stored_page), Route("/api/data", data),
                            Route("/api/change", change, methods=["POST"]),
                            Route("/api/origin_rule", origin_rule, methods=["POST"]),
                            WebSocketRoute("/ws/dialog", dialog)],
                    middleware=[Middleware(LocalGuard, **guard)])
    app.changes, app.reads = changes, reads
    return app


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    app = gateway()
    with TestClient(app) as test_client:
        test_client.changes, test_client.reads = app.changes, app.reads
        yield test_client


def ask(client, method, base, path, headers=None, gateway_port=GATEWAY_PORT, **kwargs):
    """A request for a page at `base` (scheme://host[:port]) as it reaches the gateway, which listens on 127.0.0.1 at
    gateway_port: `base`'s scheme, and its host and port as Host. With the gateway's own port that is a browser
    straight at the gateway; with another port, or none, what Tailscale Serve or a reverse proxy in front of it hands
    on."""
    parts = urlsplit(base)
    return client.request(method, f"{parts.scheme}://127.0.0.1:{gateway_port}{path}",
                          headers={"host": parts.netloc, **(headers or {})}, **kwargs)


def _socket(client, base, path, headers):
    parts = urlsplit(base)
    scheme = {"http": "ws", "https": "wss"}[parts.scheme]
    return client.websocket_connect(f"{scheme}://127.0.0.1:{GATEWAY_PORT}{path}",
                                    headers={"host": parts.netloc, **headers})


def connected(client, base, path="/ws/dialog", **headers):
    """What the dialog socket for a page at `base` says first (sent as ask() sends a request)."""
    with _socket(client, base, path, headers) as ws:
        return ws.receive_text()


def refused(client, base, path="/ws/dialog", **headers):
    """The close code of a dialog socket that the guard turns down."""
    with pytest.raises(WebSocketDisconnect) as closed:
        with _socket(client, base, path, headers) as ws:
            ws.receive_text()
    return closed.value.code


def no_cors(response):
    return not any(name.lower().startswith("access-control-") for name in response.headers)


# ── the Host: this PC's names at any port; a name the network decides only as a proxy in front hands it on ──

def test_this_pcs_names_and_the_tailscale_name_get_her_pages(client):
    for base in ("http://127.0.0.1:53000", "http://localhost:53000", "http://[::1]:53000", "http://LocalHost:53000",
                 "http://localhost", "http://127.0.0.1:8080", f"https://{TAILNET}", "https://pc.tail1234.ts.net"):
        response = ask(client, "GET", base, "/use")
        assert response.status_code == 200 and response.text == "her page", base


def test_a_name_that_is_not_this_pcs_gets_400(client):
    for base in ("http://other.example", "http://other.example:53000", "http://localhost.:53000",
                 "http://localhost.other.example:53000", "http://127.0.0.1.nip.io:53000", "http://ts.net",
                 "https://pc.tail1234.ts.net.other.example:8447", "http://192.168.1.20:53000", "http://127.0.0.2:53000"):
        response = ask(client, "GET", base, "/use")
        assert response.status_code == 400 and response.text == local_guard.WRONG_HOST, base
        assert ask(client, "POST", base, "/api/change", {"Origin": base}, content=b"{}").status_code == 400, base
    assert client.changes == []
    # what to set up, and only the names the launcher's gateway is reached at (it listens on 127.0.0.1, not ::1)
    text = local_guard.WRONG_HOST
    assert "localhost and 127.0.0.1" in text and "::1" not in text
    assert f"environment variable {ENV}" in text and "before Start_OpenAmika.bat" in text


def test_a_tailscale_name_is_answered_over_https_only(client):
    """Tailscale Serve hands a request on over https (Tailscale_Serve_OpenAmika.bat maps it with --https): a ts.net
    name over plain http gets no page, no socket and no change, and the text says what is needed."""
    assert ask(client, "GET", f"https://{TAILNET}", "/use").status_code == 200
    for base in (f"http://{TAILNET}", "http://anything.ts.net:8447", "http://anything.ts.net"):
        response = ask(client, "GET", base, "/use")
        assert response.status_code == 400 and response.text == local_guard.WRONG_TAILSCALE, base
        assert ask(client, "POST", base, "/api/change", {"Origin": base}, content=b"{}").status_code == 400, base
        assert refused(client, base, origin=base) == 1008, base
        assert refused(client, base) == 1008, base
    assert client.changes == []
    text = local_guard.WRONG_TAILSCALE
    assert "Tailscale Serve over https" in text and "a port other than her chat port" in text
    assert "Tailscale_Serve_OpenAmika.bat" in text


def test_a_tailscale_name_at_the_gateways_own_port_is_not_answered(client):
    """A browser that reaches the gateway itself names the gateway's own port in Host; Tailscale Serve hands the
    browser's Host on with the Serve port, or none for 443. Over https or not, a ts.net name with the gateway's own
    port gets no page, no read, no change and no socket."""
    for base in ("https://anything.ts.net:53000", "https://pc.tail1234.ts.net:53000", "http://pc.tail1234.ts.net:53000"):
        for path in ("/use", "/api/data"):
            response = ask(client, "GET", base, path, {"Sec-Fetch-Site": "same-origin"})
            assert response.status_code == 400 and response.text == local_guard.WRONG_TAILSCALE, (base, path)
        assert ask(client, "POST", base, "/api/change", {"Origin": base}, content=b"{}").status_code == 400, base
        assert refused(client, base, origin=base) == 1008, base
    assert client.changes == [] and client.reads == []
    # a Host without a port stands for 443 and 80: not answered when the gateway itself listens there
    for port in (443, 80):
        assert ask(client, "GET", "https://pc.tail1234.ts.net", "/use", gateway_port=port).status_code == 400, port
        assert ask(client, "GET", f"https://{TAILNET}", "/use", gateway_port=port).status_code == 200, port


def test_another_port_than_the_gateways_own_is_what_a_proxy_hands_on():
    def at(port):
        return {"server": ("127.0.0.1", port)}

    assert local_guard.through_a_proxy("pc.tail1234.ts.net:8447", at(53000))
    assert local_guard.through_a_proxy("pc.tail1234.ts.net", at(53000))              # 443, or 80
    assert local_guard.through_a_proxy("[fd00::1]:8443", at(53000))
    assert not local_guard.through_a_proxy("pc.tail1234.ts.net:53000", at(53000))
    assert not local_guard.through_a_proxy("pc.tail1234.ts.net", at(443))
    assert not local_guard.through_a_proxy("pc.tail1234.ts.net", at(80))
    assert not local_guard.through_a_proxy("pc.tail1234.ts.net:99999", at(53000))     # not a port
    assert not local_guard.through_a_proxy("pc.tail1234.ts.net:8447", {})             # the gateway's port unknown
    assert not local_guard.through_a_proxy("pc.tail1234.ts.net:8447", {"server": None})
    assert not local_guard.through_a_proxy("pc.tail1234.ts.net:8447", {"server": ("/tmp/gateway.sock", None)})


def test_a_name_the_owner_allows_is_answered_through_a_proxy_over_http_too(monkeypatch):
    """A reverse proxy of the owner's own may hand requests on over plain http, under any name, a ts.net one too, on
    a port of its own. At the gateway's own port such a name is a browser straight at the gateway: not answered. An
    address in the list is answered at any port: no DNS answer decides where it points."""
    monkeypatch.setenv(ENV, "pc.tail1234.ts.net, amika.example.org, 192.168.1.20")
    app = gateway()
    with TestClient(app) as allowed:
        for base in (f"http://{TAILNET}", "http://amika.example.org", "https://amika.example.org:8443"):
            assert ask(allowed, "GET", base, "/use").status_code == 200, base
            assert connected(allowed, base, origin=base) == "ready", base
        assert ask(allowed, "GET", "http://other.tail1234.ts.net", "/use").status_code == 400
        for base in ("http://amika.example.org:53000", "https://amika.example.org:53000", "http://pc.tail1234.ts.net:53000"):
            response = ask(allowed, "GET", base, "/use")
            assert response.status_code == 400 and response.text == local_guard.WRONG_PORT, base
            assert ask(allowed, "POST", base, "/api/change", {"Origin": base}, content=b"{}").status_code == 400, base
            assert refused(allowed, base, origin=base) == 1008, base
        for base in ("http://192.168.1.20:53000", "http://192.168.1.20:8080"):
            assert ask(allowed, "GET", base, "/use").status_code == 200, base
            assert connected(allowed, base, origin=base) == "ready", base
    assert app.changes == []
    assert "a port other than her chat port" in local_guard.WRONG_PORT and "IP address" in local_guard.WRONG_PORT
    # the launcher's gateway listens on 127.0.0.1: a LAN address reaches only one started by hand on 0.0.0.0
    assert "started by hand on 0.0.0.0 (YUMEHA_HOST)" in local_guard.WRONG_PORT


def test_the_owner_may_allow_more_names(monkeypatch):
    monkeypatch.setenv(ENV, " amika.example.org, *.home.example:8443 ,,")
    with TestClient(gateway()) as allowed:
        for base in ("https://amika.example.org", "http://pc.home.example:9000", "https://a.b.home.example",
                     "http://localhost:53000", f"https://{TAILNET}"):
            assert ask(allowed, "GET", base, "/use").status_code == 200, base
        for base in ("https://home.example", "https://amika.example.org.other.example", "https://pages.example"):
            assert ask(allowed, "GET", base, "/use").status_code == 400, base
    assert local_guard.allowed_extra_hosts("A.example:1, [fd00::1]:9, *.Home.example, FD00::2") == \
        ("a.example", "fd00::1", "*.home.example", "fd00::2")
    assert local_guard.allowed_extra_hosts("") == ()


def test_an_entry_that_is_not_a_name_is_not_used_and_the_log_says_what_to_write(monkeypatch, caplog):
    value = "*., *, *.:8443, https://amika.example.org:8443/, amika.example.org/setup, a.example;b.example, [bad, ok.example"
    names, unusable = local_guard.read_allowed_hosts(value)
    assert names == ("ok.example",)
    advice = dict(unusable)
    assert advice["https://amika.example.org:8443/"] == "write the name only: amika.example.org"
    assert advice["amika.example.org/setup"] == "write the name only: amika.example.org"
    assert advice["a.example;b.example"] == "separate the names with commas: a.example, b.example"
    for entry in ("*.", "*", "*.:8443"):
        assert advice[entry] == "write *.example.org for every name under example.org", entry
    assert advice["[bad"] == "write a host name, *.example.org or an IP address"
    monkeypatch.setenv(ENV, value)
    with caplog.at_level(logging.WARNING, logger=local_guard.log.name):
        with TestClient(gateway()) as allowed:
            at_start = [record.getMessage() for record in caplog.records]
            # a browser keeps a trailing dot in Host: "*." would have let in every name that ends with one
            for base in ("http://rebound.other.example.:8443", "http://.:8443", "https://amika.example.org",
                         "http://https:8443", "http://a.example;b.example"):
                assert ask(allowed, "GET", base, "/use").status_code == 400, base
            assert ask(allowed, "GET", "http://ok.example:8443", "/use").status_code == 200
    assert len(at_start) == 7 and all(message.startswith(f"{ENV}: ") for message in at_start)
    assert f'{ENV}: "https://amika.example.org:8443/" is not used: write the name only: amika.example.org.' in at_start
    assert [record.getMessage() for record in caplog.records] == at_start          # at start only, not per request


def test_a_name_is_kept_as_a_browser_sends_it_and_an_address_matches_only_itself(caplog):
    """An entry is kept only in the form a browser sends in Host: letters, digits, "-" and "_" between dots, a name in
    another script in its xn-- form, an IPv6 address as a browser writes it ("fd00::2"). Every other entry is logged
    at start with what to write instead. An IP address matches only itself: a "*." entry never matches one."""
    value = (".example.org, amika example.org, \\\\amika, *.*.example.org, user@amika.example.org, straße.example, "
             "[FD00:0:0::2]:9, bücher.example, *.20")
    names, unusable = local_guard.read_allowed_hosts(value)
    assert names == ("fd00::2", "xn--bcher-kva.example", "*.20")
    advice = dict(unusable)
    assert advice[".example.org"] == advice["*.*.example.org"] == "write *.example.org for every name under example.org"
    assert advice["amika example.org"] == advice["\\\\amika"] == "write a host name, *.example.org or an IP address"
    assert advice["user@amika.example.org"] == "write the name only: amika.example.org"
    # Python's codec writes a sharp s as "ss", a browser does not: not guessed at
    assert advice["straße.example"] == "write the name in its xn-- form, as the browser sends it"
    with caplog.at_level(logging.WARNING, logger=local_guard.log.name):
        with TestClient(gateway(extra_hosts=value)) as allowed:
            assert len(caplog.records) == len(unusable) == 6
            assert ask(allowed, "GET", "http://[fd00::2]:53000", "/use").status_code == 200
            assert ask(allowed, "GET", "http://xn--bcher-kva.example:8443", "/use").status_code == 200
            for base in ("http://10.0.0.20:53000", "http://10.0.0.20:8443", "http://[fd00::20]:8443"):
                assert ask(allowed, "GET", base, "/use").status_code == 400, base
            assert ask(allowed, "GET", "http://pc.20:8443", "/use").status_code == 200      # a name under it is


# ── her pages: never in another site's frame ──

def test_her_pages_may_be_framed_by_her_own_pages_only(client):
    framing = {"content-security-policy": "frame-ancestors 'self'", "x-frame-options": "SAMEORIGIN"}
    for base in ("http://127.0.0.1:53000", "http://localhost:53000", f"https://{TAILNET}"):
        response = ask(client, "GET", base, "/setup", {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "cross-site"})
        assert response.status_code == 200 and response.headers["content-type"].startswith("text/html"), base
        assert {name: response.headers.get(name) for name in framing} == framing, base
        assert ask(client, "HEAD", base, "/setup").headers.get("x-frame-options") == "SAMEORIGIN", base
        # a 304 has no type: the browser shows the page it stored, with the headers of this answer
        again = ask(client, "GET", base, "/ui/page.html", {"If-None-Match": '"v1"', "Sec-Fetch-Dest": "iframe",
                                                           "Sec-Fetch-Site": "cross-site"})
        assert again.status_code == 304 and {name: again.headers.get(name) for name in framing} == framing, base
    # what is not a page (data, a text) carries no frame rule: it changes nothing there
    plain = ask(client, "GET", "http://127.0.0.1:53000", "/use")
    assert "x-frame-options" not in plain.headers and "content-security-policy" not in plain.headers


def asgi(app, scope_type="http", headers=(), method="GET", body=b""):
    """One request straight through the ASGI interface: a Host header no HTTP client sends, or a body that does not
    say its size."""
    path = "/ws/dialog" if scope_type == "websocket" else "/api/change" if method == "POST" else "/use"
    scope = {"type": scope_type, "path": path, "raw_path": path.encode(),
             "query_string": b"", "root_path": "", "headers": [(k.encode(), v.encode()) for k, v in headers],
             "scheme": "http" if scope_type == "http" else "ws", "client": ("127.0.0.1", 50000),
             "server": ("127.0.0.1", GATEWAY_PORT), "asgi": {"version": "3.0"}, "http_version": "1.1"}
    if scope_type == "http":
        scope["method"] = method
    sent, parts = [], [body]

    async def receive():
        if scope_type == "websocket":
            return {"type": "websocket.connect"}
        return {"type": "http.request", "body": parts.pop(0), "more_body": False} if parts else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent


def test_a_missing_or_broken_host_is_refused_too(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    app = gateway()
    for headers in ((), (("host", ""),), (("host", "[not-a-host"),), (("host", ":53000"),)):
        sent = asgi(app, headers=headers)
        assert sent[0]["type"] == "http.response.start" and sent[0]["status"] == 400, headers
        sent = asgi(app, "websocket", headers=headers)
        assert sent == [{"type": "websocket.close", "code": 1008}], headers


# ── WebSockets: a page of the gateway's own origin, or a program (no Origin) ──

def test_her_own_pages_and_programs_open_the_dialog_socket(client):
    for base in ("http://127.0.0.1:53000", "http://localhost:53000", "http://[::1]:53000"):
        assert connected(client, base, origin=base) == "ready", base
    assert connected(client, "http://localhost:53000", "/ws/dialog?pet=1", origin="http://localhost:53000") == "ready"
    assert connected(client, "http://127.0.0.1:53000") == "ready"                             # Python, no Origin
    # the Use page on a phone over Tailscale Serve: uvicorn took https from X-Forwarded-Proto, so the scheme is wss
    assert connected(client, f"https://{TAILNET}", origin=f"https://{TAILNET}") == "ready"
    # Serve on 443, and a proxy that writes the default port out in Host: a browser's Origin never has it
    for base in ("https://pc.tail1234.ts.net", "https://pc.tail1234.ts.net:443"):
        assert connected(client, base, origin="https://pc.tail1234.ts.net") == "ready", base


def test_a_page_from_another_site_cannot_open_a_socket(client):
    for origin in ("https://pages.example", "null", "http://127.0.0.1:8080", "http://localhost:53001",
                   "ws://127.0.0.1:53000", "https://127.0.0.1:53000", "http://127.0.0.1:53000.other.example",
                   "http://127.0.0.1:53000/", "http://someone@127.0.0.1:53000"):
        assert refused(client, "http://127.0.0.1:53000", origin=origin) == 1008, origin
    # a tailnet page over plain http does not match a socket that came over https, and the other way round
    assert refused(client, f"https://{TAILNET}", origin=f"http://{TAILNET}") == 1008
    assert refused(client, f"http://{TAILNET}", origin=f"https://{TAILNET}") == 1008


def test_dns_rebinding_cannot_open_a_socket(client):
    # the browser takes the gateway for the site: Host and Origin both name it, and they agree
    assert refused(client, "http://its-own-name.example:53000", origin="http://its-own-name.example:53000") == 1008
    assert refused(client, "http://its-own-name.example:53000") == 1008


# ── POSTs: a page from another site is refused before its body is read ──

def test_her_pages_and_programs_post_as_before(client):
    for base in ("http://127.0.0.1:53000", "http://localhost:53000", "http://[::1]:53000"):
        response = ask(client, "POST", base, "/api/change", {"Origin": base}, content=b'{"a": 1}')
        assert response.status_code == 200 and response.json() == {"ok": True, "size": 8}, base
    own = "http://127.0.0.1:53000"
    assert ask(client, "POST", own, "/api/change", content=b"{}").status_code == 200                # curl, a script
    # launch.py --wipe-memory: urllib with Origin set to the address it calls
    assert ask(client, "POST", own, "/api/change", {"Origin": own}, content=b"{}").status_code == 200
    assert ask(client, "POST", f"https://{TAILNET}", "/api/change", {"Origin": f"https://{TAILNET}"},
               content=b"{}").status_code == 200
    assert len(client.changes) == 6


def test_a_default_port_in_the_host_is_the_browsers_origin_all_the_same(client):
    """Tailscale Serve on 443 hands the browser's Host on without a port, and a proxy may write it out
    (Host $host:$server_port); a browser's Origin never has it. The guard, and the same-origin rule of the routes
    behind it (Origin == scheme://netloc), take the two for one: the Host goes on without the default port."""
    for host in ("pc.tail1234.ts.net", "pc.tail1234.ts.net:443"):
        response = ask(client, "POST", "https://" + host, "/api/origin_rule", {"Origin": "https://pc.tail1234.ts.net"},
                       content=b"{}")
        assert response.status_code == 200, host
        assert response.json() == {"netloc": "pc.tail1234.ts.net", "same_origin": True}, host
        assert connected(client, "https://" + host, origin="https://pc.tail1234.ts.net") == "ready", host
    with TestClient(gateway(extra_hosts="amika.example.org")) as allowed:
        response = ask(allowed, "POST", "http://amika.example.org:80", "/api/origin_rule",
                       {"Origin": "http://amika.example.org"}, content=b"{}")
        assert response.json() == {"netloc": "amika.example.org", "same_origin": True}
        # any other port stays, and must be the page's own
        response = ask(allowed, "POST", "https://amika.example.org:8443", "/api/origin_rule",
                       {"Origin": "https://amika.example.org"}, content=b"{}")
        assert response.status_code == 403
        response = ask(allowed, "POST", "https://amika.example.org:8443", "/api/origin_rule",
                       {"Origin": "https://amika.example.org:8443"}, content=b"{}")
        assert response.json() == {"netloc": "amika.example.org:8443", "same_origin": True}
    assert local_guard.origin_key("https://pc.tail1234.ts.net:443") == local_guard.origin_key("https://pc.tail1234.ts.net")
    assert local_guard.origin_key("http://a.example:80") == ("http", "a.example", 80)
    assert local_guard.origin_key("null") is None and local_guard.origin_key("http://a.example:x") is None


def test_a_page_from_another_site_cannot_post(client):
    for origin in ("https://pages.example", "null", "http://localhost:8080", "http://127.0.0.1:53000.other.example"):
        for content_type in ("text/plain", "multipart/form-data; boundary=x", "application/x-www-form-urlencoded"):
            response = ask(client, "POST", "http://127.0.0.1:53000", "/api/change",
                           {"Origin": origin, "Content-Type": content_type}, content=b"x" * 2048)
            assert response.status_code == 403 and no_cors(response), (origin, content_type)
            assert response.json() == {"detail": local_guard.FOREIGN_PAGE}
    assert client.changes == []
    # a page is no change: answered, but with no CORS header a page of another site cannot read it
    response = ask(client, "GET", "http://127.0.0.1:53000", "/use", {"Origin": "https://pages.example"})
    assert response.status_code == 200 and no_cors(response)
    preflight = ask(client, "OPTIONS", "http://127.0.0.1:53000", "/api/change", {
        "Origin": "https://pages.example", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,x-build-f-action"})
    assert preflight.status_code == 403 and no_cors(preflight)


def test_a_proxy_that_hides_the_pages_address_is_named(caplog):
    """A reverse proxy that replaces the Host with 127.0.0.1, or ends TLS without X-Forwarded-Proto: the page's
    origin is not the address the request reached the gateway under. Its changes are refused with a text that names
    the setting, and the gateway's log names the rule, once."""
    app = gateway(extra_hosts="amika.example.org")
    with caplog.at_level(logging.WARNING, logger=local_guard.log.name):
        with TestClient(app) as allowed:
            own = "http://127.0.0.1:53000"
            for headers in ({}, {"Origin": own}, {"Origin": "null"}, {"Origin": "http://localhost:53000"}):
                ask(allowed, "POST", own, "/api/change", headers, content=b"{}")
            assert caplog.records == []                       # her own names, or no page at all: nothing to say
            # the Host replaced with the gateway's own address
            response = ask(allowed, "POST", own, "/api/change", {"Origin": "https://amika.example.org"}, content=b"{}")
            assert response.status_code == 403 and response.json() == {"detail": local_guard.PROXIED_PAGE}
            # the Host passed on, TLS ended without X-Forwarded-Proto: the request counts as http
            response = ask(allowed, "POST", "http://amika.example.org:8443", "/api/change",
                           {"Origin": "https://amika.example.org:8443"}, content=b"{}")
            assert response.status_code == 403 and response.json() == {"detail": local_guard.PROXIED_PAGE}
            # a page under her Tailscale name, behind a proxy of the owner's that replaces the Host
            response = ask(allowed, "POST", own, "/api/change", {"Origin": f"https://{TAILNET}"}, content=b"{}")
            assert response.status_code == 403 and response.json() == {"detail": local_guard.PROXIED_PAGE}
            # a page under a name the owner did not list gets the usual text
            response = ask(allowed, "POST", own, "/api/change", {"Origin": "https://pages.example"}, content=b"{}")
            assert response.json() == {"detail": local_guard.FOREIGN_PAGE}
            assert ask(allowed, "GET", own, "/use", {"Origin": "https://amika.example.org"}).status_code == 200
    assert [record.getMessage() for record in caplog.records] == [local_guard.PROXY_NOTE]
    assert len(app.changes) == 2                              # the program's and the page's own, not "null" or localhost
    # nginx's $host leaves the port out: the text says the Host goes on as it came
    assert "pass the browser's Host on as it came, port included" in local_guard.PROXIED_PAGE
    # any page of another site makes the line too: it says what to check only for a proxy
    assert "Without a reverse proxy in front of OpenAmika, nothing needs to change" in local_guard.PROXY_NOTE
    for words in ("pass the browser's Host on as it came, port included", "X-Forwarded-Proto: https from 127.0.0.1",
                  "X-Forwarded-For", "counts as this PC's own", "Never clear the Origin header"):
        assert words in local_guard.PROXY_NOTE, words


# ── GETs under /api/: her settings and data, for her own pages and programs only ──

def test_a_page_from_another_site_reads_nothing_under_api(client):
    """A page of another site can still make the browser send a GET it cannot read the answer of (an image, a
    script, a prefetch). Under /api/ such a GET would reach her brain, her voice server or the messengers service: it
    is refused. Her pages ask same-origin, a program sends no Sec-Fetch-Site, an address typed in says none."""
    own = "http://127.0.0.1:53000"
    for headers in ({"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "image"}, {"Sec-Fetch-Site": "same-site"},
                    {"Sec-Fetch-Site": "CROSS-SITE"}, {"Sec-Fetch-Site": "something-else"},
                    {"Sec-Fetch-Site": "none", "Sec-Purpose": "prefetch"},
                    {"Sec-Fetch-Site": "none", "Sec-Purpose": "prefetch;prerender"}, {"Purpose": "prefetch"},
                    {"Sec-Fetch-Site": "cross-site", "Sec-Purpose": "prefetch"},
                    {"Origin": "https://pages.example"}, {"Origin": "null"}):
        for method in ("GET", "HEAD"):
            response = ask(client, method, own, "/api/data", headers)
            assert response.status_code == 403 and no_cors(response), (method, headers)
    assert client.reads == []
    for headers in ({}, {"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"}, {"Origin": own}):
        assert ask(client, "GET", own, "/api/data", headers).json() == {"her": "data"}, headers
    assert ask(client, "GET", f"https://{TAILNET}", "/api/data", {"Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert ask(client, "HEAD", own, "/api/data", {"Sec-Fetch-Site": "same-origin"}).status_code == 200
    # her pages themselves may be opened from anywhere (a link, a bookmark): they are not under /api/
    assert ask(client, "GET", own, "/use", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "document"}).status_code == 200
    assert len(client.reads) == 6


def test_a_page_of_hers_the_browser_prerenders_still_reads_under_api(client):
    """Chromium prerenders a page it expects the person to open (an address being typed, a bookmark under the
    pointer): every request that page makes says Sec-Purpose: prefetch;prerender with Sec-Fetch-Site: same-origin.
    Those are her own page's, and it shows what they answered once the person opens it. The prerendered or
    prefetched address itself says none, whichever page asked for it: under /api/ that stays refused."""
    for base in ("http://127.0.0.1:53000", "http://localhost:53000", f"https://{TAILNET}"):
        for method in ("GET", "HEAD"):
            for purpose in ({"Sec-Purpose": "prefetch;prerender"}, {"Sec-Purpose": "prefetch"}, {"Purpose": "prefetch"}):
                response = ask(client, method, base, "/api/data", {"Sec-Fetch-Site": "same-origin", **purpose})
                assert response.status_code == 200, (base, method, purpose)
    assert len(client.reads) == 18
    for headers in ({"Sec-Fetch-Site": "none", "Sec-Purpose": "prefetch;prerender"},
                    {"Sec-Fetch-Site": "none", "Sec-Purpose": "prefetch"}, {"Sec-Purpose": "prefetch;prerender"}):
        assert ask(client, "GET", "http://127.0.0.1:53000", "/api/data", headers).status_code == 403, headers
    assert len(client.reads) == 18


def test_a_body_over_the_limit_is_refused(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    app = gateway(max_body=1024)
    with TestClient(app) as small:
        assert ask(small, "POST", "http://127.0.0.1:53000", "/api/change", content=b"x" * 1024).status_code == 200
        response = ask(small, "POST", "http://127.0.0.1:53000", "/api/change", content=b"x" * 1025)
        assert response.status_code == 413 and response.json()["detail"].startswith("Too large")
    assert app.changes == [b"x" * 1024]
    # a body that does not say its size is counted as it arrives
    sent = asgi(app, method="POST", headers=(("host", "127.0.0.1:53000"),), body=b"x" * 2000)
    assert sent[0]["status"] == 413 and app.changes == [b"x" * 1024]
    sent = asgi(app, method="POST", headers=(("host", "127.0.0.1:53000"),), body=b"x" * 1000)
    assert sent[0]["status"] == 200 and app.changes[-1] == b"x" * 1000
    assert local_guard.MAX_BODY_BYTES == 64 * 1024 * 1024 and "64 MB" in LocalGuard(None).too_large


# ── the same rules under uvicorn, as the launcher starts the gateway (proxy headers from 127.0.0.1 trusted) ──

@contextmanager
def serving(app):
    """app under uvicorn on an ephemeral 127.0.0.1 port (scope["server"] is that port); yields the port."""
    uvicorn = pytest.importorskip("uvicorn")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    try:
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(10)


@pytest.fixture
def served(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    app = gateway(max_body=4096)
    with serving(app) as port:
        yield SimpleNamespace(port=port, app=app)


def raw(port, method, path, headers, body=None, chunked=False):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for name, value in headers.items():
        connection.putheader(name, value)
    if chunked:
        connection.putheader("Transfer-Encoding", "chunked")
        connection.endheaders()
        for start in range(0, len(body), 1000):
            piece = body[start:start + 1000]
            connection.send(b"%x\r\n%s\r\n" % (len(piece), piece))
        connection.send(b"0\r\n\r\n")
    else:
        if body is not None:
            connection.putheader("Content-Length", str(len(body)))
        connection.endheaders(body)
    response = connection.getresponse()
    status, text = response.status, response.read().decode("utf-8", "replace")
    connection.close()
    return status, text


def dialog_at(port, host, origin=None, headers=None):
    """What the dialog socket on 127.0.0.1:<port> says first, or the HTTP status of a refused handshake."""
    pytest.importorskip("websockets")
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect

    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    try:
        with connect(f"ws://{host}/ws/dialog", sock=sock, origin=origin, additional_headers=headers or {},
                     open_timeout=10, compression=None) as ws:
            return ws.recv(timeout=10)
    except InvalidStatus as error:
        return error.response.status_code


def test_under_uvicorn_the_socket_answers_only_her_pages_and_programs(served):
    own = f"127.0.0.1:{served.port}"
    assert dialog_at(served.port, own, origin=f"http://{own}") == "ready"
    assert dialog_at(served.port, own) == "ready"
    assert dialog_at(served.port, TAILNET, origin=f"https://{TAILNET}", headers=SERVE_HEADERS) == "ready"
    assert dialog_at(served.port, own, origin="https://pages.example") == 403
    assert dialog_at(served.port, own, origin="null") == 403
    assert dialog_at(served.port, f"its-own-name.example:{served.port}", origin=f"http://its-own-name.example:{served.port}") == 403
    plain = {name: value for name, value in SERVE_HEADERS.items() if name != "X-Forwarded-Proto"}
    assert dialog_at(served.port, TAILNET, origin=f"https://{TAILNET}", headers=plain) == 403   # not that page's socket
    # a ts.net name at the gateway's own port: a browser straight at it, with or without a forwarded scheme
    at_own_port = f"anything.ts.net:{served.port}"
    assert dialog_at(served.port, at_own_port, origin=f"http://{at_own_port}") == 403
    assert dialog_at(served.port, at_own_port) == 403
    assert dialog_at(served.port, at_own_port, origin=f"https://{at_own_port}", headers={"X-Forwarded-Proto": "https"}) == 403


def test_under_uvicorn_a_tailscale_name_at_the_gateways_own_port_is_not_answered(served):
    """Under uvicorn scope["server"] is the port it listens on. A request that adds X-Forwarded-Proto itself makes
    uvicorn take https, but the Host still names the gateway's own port: no page, no read, no change."""
    at_own_port = f"anything.ts.net:{served.port}"
    for headers in ({}, {"X-Forwarded-Proto": "https"}, {"X-Forwarded-Proto": "https", "Sec-Fetch-Site": "same-origin"}):
        for path in ("/use", "/api/data", "/health"):
            status, text = raw(served.port, "GET", path, {"Host": at_own_port, **headers})
            assert status == 400 and text == local_guard.WRONG_TAILSCALE, (path, headers)
        assert raw(served.port, "POST", "/api/change", {"Host": at_own_port, "Origin": f"https://{at_own_port}", **headers},
                   b"{}")[0] == 400
    assert served.app.changes == [] and served.app.reads == []
    # Tailscale Serve itself: the Serve port, or none for 443
    for host in (TAILNET, "pc.tail1234.ts.net"):
        assert raw(served.port, "GET", "/api/data", {**SERVE_HEADERS, "Host": host,
                                                     "Sec-Fetch-Site": "same-origin"}) == (200, '{"her":"data"}'), host


def test_under_uvicorn_a_listed_name_is_answered_through_a_proxy_only(monkeypatch):
    monkeypatch.setenv(ENV, "amika.example.org, 127.0.0.5")
    app = gateway()
    with serving(app) as port:
        assert raw(port, "GET", "/api/data", {"Host": "amika.example.org:8443", "X-Forwarded-For": "203.0.113.7",
                                              "X-Forwarded-Proto": "https"}) == (200, '{"her":"data"}')
        for headers in ({}, {"X-Forwarded-Proto": "https"}):
            status, text = raw(port, "GET", "/use", {"Host": f"amika.example.org:{port}", **headers})
            assert status == 400 and text == local_guard.WRONG_PORT, headers
            assert raw(port, "POST", "/api/change", {"Host": f"amika.example.org:{port}",
                                                     "Origin": f"http://amika.example.org:{port}", **headers}, b"{}")[0] == 400
            assert dialog_at(port, f"amika.example.org:{port}", origin=f"http://amika.example.org:{port}",
                             headers=headers) == 403
        assert raw(port, "GET", "/use", {"Host": f"127.0.0.5:{port}"}) == (200, "her page")    # an address
    assert app.changes == []


def test_under_uvicorn_the_vision_services_client_still_connects(served):
    websocket = pytest.importorskip("websocket")         # websocket-client, as vision/vlm_service.py uses it
    ws = websocket.create_connection(f"ws://127.0.0.1:{served.port}/ws/dialog", timeout=10)
    try:
        assert ws.recv() == "ready"                       # it sends Origin http://127.0.0.1:<port>: its own
    finally:
        ws.close()


def test_under_uvicorn_names_posts_and_sizes(served):
    own = f"127.0.0.1:{served.port}"
    assert raw(served.port, "GET", "/health", {"Host": own}) == (200, "her page")         # launch.py, pet.py
    status, text = raw(served.port, "GET", "/use", {"Host": f"its-own-name.example:{served.port}"})
    assert status == 400 and ENV in text
    assert raw(served.port, "GET", "/use", {"Host": TAILNET, **SERVE_HEADERS})[0] == 200
    assert raw(served.port, "GET", "/use", {"Host": TAILNET})[0] == 400                  # Serve always says https
    assert raw(served.port, "POST", "/api/change", {"Host": TAILNET, "Origin": f"https://{TAILNET}", **SERVE_HEADERS},
               b"{}")[0] == 200
    assert raw(served.port, "POST", "/api/change", {"Host": own, "Origin": "https://pages.example"}, b"{}")[0] == 403
    assert raw(served.port, "POST", "/api/change", {"Host": own}, b"x" * 4097)[0] == 413
    assert raw(served.port, "POST", "/api/change", {"Host": own}, b"x" * 5000, chunked=True)[0] == 413
    assert raw(served.port, "POST", "/api/change", {"Host": own}, b"x" * 3000, chunked=True)[0] == 200
    assert served.app.changes == [b"{}", b"x" * 3000]


# ── Tailscale_Serve_OpenAmika.bat: Serve over https, on a port other than her chat port ──

def serve_script(tmp_path, chat_port, serve_exit=0):
    """Tailscale_Serve_OpenAmika.bat, run in a folder of the test's own with a settings.json, and a stand-in tailscale
    that writes down how it was called. PATH holds only it and Windows' own folders, so no real tailscale can run."""
    if os.name != "nt":
        pytest.skip("a Windows batch file")
    her, tools = tmp_path / "her", tmp_path / "tools"
    her.mkdir()
    tools.mkdir()
    shutil.copy(ROOT / "Tailscale_Serve_OpenAmika.bat", her)
    (her / "settings.json").write_text(json.dumps({"chat_port": chat_port}), "utf-8")
    (tools / "tailscale.cmd").write_bytes(b'@echo off\r\necho %*>>"%FAKE_CALLS%"\r\n'
                                          b'if "%1"=="status" echo {"Self": {"DNSName": "pc.tail1234.ts.net."}}\r\n'
                                          b'if "%1"=="serve" exit /b %FAKE_SERVE_EXIT%\r\nexit /b 0\r\n')
    windows = os.environ.get("SystemRoot", r"C:\Windows")
    env = {name: value for name, value in os.environ.items() if name.upper() != "PATH"}
    env.update(PATH=os.pathsep.join([str(tools), windows + r"\System32", windows,
                                     windows + r"\System32\WindowsPowerShell\v1.0"]),
               FAKE_CALLS=str(tmp_path / "calls.txt"), FAKE_SERVE_EXIT=str(serve_exit))
    done = subprocess.run(["cmd.exe", "/d", "/c", str(her / "Tailscale_Serve_OpenAmika.bat")], cwd=her, env=env,
                          capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
    calls = tmp_path / "calls.txt"
    return done, calls.read_text().splitlines() if calls.exists() else []


def test_the_serve_script_maps_https_and_says_where_she_is(tmp_path):
    done, calls = serve_script(tmp_path, 53000)
    assert done.returncode == 0, done.stdout + done.stderr
    assert calls == ["serve --bg --https=8447 http://127.0.0.1:53000", "status --json"]
    assert "https://pc.tail1234.ts.net:8447/" in done.stdout
    assert "Keep Tailscale Funnel off for port 8447" in done.stdout            # Serve is for the owner's devices


def test_the_serve_script_turns_down_her_chat_port_and_changes_nothing(tmp_path):
    done, calls = serve_script(tmp_path, 8447)
    assert done.returncode == 1 and calls == [], done.stdout + done.stderr
    assert "only" in done.stdout and "a port other than her chat port" in done.stdout
    assert "Nothing was changed." in done.stdout


def test_the_serve_script_says_why_when_serve_fails(tmp_path):
    done, calls = serve_script(tmp_path, 53000, serve_exit=1)
    assert done.returncode == 1 and calls == ["serve --bg --https=8447 http://127.0.0.1:53000"], done.stderr
    assert "Serve failed. Is HTTPS enabled for your tailnet?" in done.stdout


# ── speech/api.py: the guard is in place, and the routes that ask more than it does ──

def functions():
    return {node.name: node for node in TREE.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def first_call(function):
    """The name of the first function a route calls (its first statement)."""
    for statement in function.body:
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
            continue                                           # the docstring
        node = statement.value if isinstance(statement, ast.Expr) else statement
        node = node.value if isinstance(node, ast.Await) else node
        return ast.unparse(node.func) if isinstance(node, ast.Call) else ast.unparse(statement)


def test_the_gateway_has_the_guard_and_no_cors():
    source = SOURCE.read_text(encoding="utf-8")
    assert "app.add_middleware(LocalGuard)" in source and "from local_guard import LocalGuard" in source
    assert "CORSMiddleware" not in source and "allow_origins" not in source
    assert 'app.mount("/static", TypedFiles(directory=str(STATIC_DIR), media_types=SFX_MEDIA_TYPES)' in source
    assert "docs_url=None, redoc_url=None, openapi_url=None" in source     # no page that loads a CDN's scripts
    routes = functions()
    for name in ("build_f_tools_config", "build_f_tools_test", "build_f_tools_start"):
        assert first_call(routes[name]) == "_tools_this_pc_only", name
    for name in ("voice_map_set", "voice_map_reset", "avatar_banks_set"):
        assert first_call(routes[name]) == "_stage_require_same_origin", name
    assert first_call(routes["ws_vlm_feed"]).startswith("if not pet_window.is_local(")


def lift(names, namespace):
    nodes = []
    for node in TREE.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            node = copy.deepcopy(node)
            node.decorator_list = []
            nodes.append(node)
        elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in node.targets):
            nodes.append(copy.deepcopy(node))
    exec(compile(ast.Module(nodes, type_ignores=[]), "<gateway routes>", "exec"), namespace)
    assert set(names) <= set(namespace)
    return namespace


class Refused(Exception):
    def __init__(self, status_code, detail=None, headers=None):
        self.status_code, self.detail = status_code, detail


# ── the voice adapter: only the Setup page changes it, and the voice is a name ──

class Voices:
    def __init__(self):
        self.saved, self.resets = [], 0

    def save_state(self, enabled, voice, partial_map):
        self.saved.append((enabled, voice, partial_map))

    def live_state(self):
        return True, "MekaHime_Amika", {}

    def reset_state(self):
        self.resets += 1


class Ask:
    """The Setup page's POST (ui/setup.js): same origin, so the browser sends the page's Origin."""

    def __init__(self, body=None, origin="http://127.0.0.1:53000"):
        self.url = SimpleNamespace(scheme="http", netloc="127.0.0.1:53000")
        self.headers = {"host": "127.0.0.1:53000", **({"origin": origin} if origin else {})}
        self.data = body

    async def json(self):
        return self.data


@pytest.fixture
def voice_routes():
    voices = Voices()
    ns = lift({"voice_map_set", "voice_map_reset", "_stage_require_same_origin", "VOICE_NAME_MAX"},
              {"voice_adapter": voices, "HTTPException": Refused, "Request": object})
    return SimpleNamespace(ns=ns, voices=voices)


def test_the_setup_page_saves_and_resets_her_voice(voice_routes):
    ns, voices = voice_routes.ns, voice_routes.voices
    for voice in ("MekaHime_Amika", "", None, "V" * ns["VOICE_NAME_MAX"]):
        answer = asyncio.run(ns["voice_map_set"](Ask({"enabled": True, "voice": voice, "map": {}})))
        assert answer["ok"] is True
    assert [saved[1] for saved in voices.saved] == ["MekaHime_Amika", "", None, "V" * 100]
    assert asyncio.run(ns["voice_map_reset"](Ask()))["ok"] is True and voices.resets == 1


def test_a_page_from_another_site_cannot_change_her_voice(voice_routes):
    ns, voices = voice_routes.ns, voice_routes.voices
    for origin in ("https://pages.example", "null", "http://localhost:53000", None):
        for call in (ns["voice_map_set"](Ask({"enabled": True, "voice": "NO_SUCH_VOICE"}, origin=origin)),
                     ns["voice_map_reset"](Ask(origin=origin))):
            with pytest.raises(Refused) as refusal:
                asyncio.run(call)
            assert refusal.value.status_code == 403, origin
    assert voices.saved == [] and voices.resets == 0


def test_the_voice_is_a_name_not_a_text(voice_routes):
    ns, voices = voice_routes.ns, voice_routes.voices
    for voice in ("V" * 101, "V" * 1_000_000, 123, ["MekaHime_Amika"], {"name": "x"}):
        with pytest.raises(Refused) as refusal:
            asyncio.run(ns["voice_map_set"](Ask({"enabled": True, "voice": voice})))
        assert refusal.value.status_code == 400
    assert voices.saved == []


# ── /ws/vlm_feed: the camera's frames and every sentence she speaks, for the vision service on this PC only ──

class Gone(Exception):
    pass


class FeedSocket:
    """A /ws/vlm_feed handshake as uvicorn hands it on; it leaves after the first message."""

    def __init__(self, ns, client="127.0.0.1", host="127.0.0.1:53000", origin="http://127.0.0.1:53000", **headers):
        self.ns, self.client, self.events, self.subscribers = ns, SimpleNamespace(host=client), [], None
        self.headers = {"host": host, **({"origin": origin} if origin else {}), **headers}

    async def accept(self):
        self.events.append("accept")

    async def close(self, code=1000):
        self.events.append(("close", code))

    async def send_text(self, text):
        self.events.append(("text", text))
        self.subscribers = len(self.ns["_vlm_subscribers"])
        raise Gone()

    async def send_bytes(self, data):
        raise Gone()


@pytest.fixture
def feed():
    quiet = SimpleNamespace(info=lambda *a: None, debug=lambda *a: None)
    return lift({"ws_vlm_feed"}, {"pet_window": pet_window, "asyncio": asyncio, "_ensure_vision_poller": lambda: None,
                                  "_vlm_subscribers": [], "logger": quiet, "WebSocketDisconnect": Gone,
                                  "_vision_prompt_message": lambda: '{"type": "prompt_update"}', "WebSocket": object})


def test_the_vision_service_on_this_pc_gets_the_feed(feed):
    for kwargs in ({}, {"origin": None}, {"host": "localhost:53000", "origin": "http://localhost:53000"}):
        ws = FeedSocket(feed, **kwargs)
        asyncio.run(feed["ws_vlm_feed"](ws))
        assert ws.events == ["accept", ("text", '{"type": "prompt_update"}')], kwargs
        assert ws.subscribers == 1 and feed["_vlm_subscribers"] == []


def test_no_other_device_or_name_gets_the_feed(feed):
    tailnet = dict(client="100.101.102.103", host=TAILNET, origin=f"https://{TAILNET}",
                   **{name.lower(): value for name, value in SERVE_HEADERS.items()})
    for kwargs in (tailnet, {"x-forwarded-for": "203.0.113.9"}, {"forwarded": "for=203.0.113.9"},
                   {"host": "its-own-name.example:53000", "origin": "http://its-own-name.example:53000"},
                   {"client": "192.168.1.20"}, {"client": None}):
        ws = FeedSocket(feed, **kwargs)
        asyncio.run(feed["ws_vlm_feed"](ws))
        assert ws.events == [("close", 1008)], kwargs                # closed before it was accepted: HTTP 403
    assert feed["_vlm_subscribers"] == []
