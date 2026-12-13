"""Her voice server (vendor/tts-engine/main.py), listening on this computer only, answers only requests that name it
localhost, 127.0.0.1 or [::1] (or the loopback address it listens on), its Socket.IO handshake included: a page that
makes its own name lead to 127.0.0.1 (DNS rebinding) gets 400. Its callers keep working: the speech gateway (Socket.IO
over a WebSocket, GET /ping), the launcher and setup_tts.py. Opened to other machines with --host 0.0.0.0, the names
they use are answered, and a request with an Origin header (a browser's WebSocket handshake or POST) gets 403 unless
--cors. Socket.IO is served over WebSocket only, in every mode.

Offline and without its heavy modules: main.py imports only the standard library at the top (torch and GPT-SoVITS
load inside the engine), and the real Server.run() runs here with a stand-in engine that is still loading, on a free
port of 127.0.0.1 whatever --host says, so no test opens a port to the network."""
import argparse
import asyncio
import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

aiohttp = pytest.importorskip("aiohttp")
socketio = pytest.importorskip("socketio")
from aiohttp import web  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("openamika_voice_server", ROOT / "vendor" / "tts-engine" / "main.py")
voice = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = voice                 # its dataclasses look their module up while it loads
_spec.loader.exec_module(voice)

PAGE = "https://pages.example"                  # a site open in the browser while she runs


class StillLoading:
    """The voice engine while its model loads (about 20 s on a GPU): /ping answers 503 "loading"."""
    state, error = "loading", ""

    def __init__(self):
        self.release = threading.Event()

    def load(self, character):
        self.release.wait(30)
        raise RuntimeError("stand-in engine: there is no model here")


@pytest.fixture
def ports(monkeypatch):
    """run() listens where --host says; here every site gets a free port of 127.0.0.1, listed once it is up."""
    up = []

    class OnThisComputer(web.TCPSite):
        def __init__(self, runner, host=None, port=None, **kwargs):
            super().__init__(runner, "127.0.0.1", 0, **kwargs)
            self.of_runner = runner

        async def start(self):
            await super().start()
            up.append(self.of_runner.addresses[0][1])

    monkeypatch.setattr(web, "TCPSite", OnThisComputer)
    monkeypatch.setattr(voice.LOG, "disabled", True)       # the stand-in's failed start-up is expected
    return up


def run_server(ports, scenario, host="127.0.0.1", cors=False):
    """scenario(port, server) while the real Server.run() serves, with its engine still loading."""
    server = object.__new__(voice.Server)
    server.args = argparse.Namespace(host=host, port=8002, character=None, cors=cors, no_warmup=True,
                                     speakers_dir=Path("Speakers"))
    server.speakers = {"MekaHime_Amika": object()}
    server.engine, server.pool = StillLoading(), ThreadPoolExecutor(1)
    server.clients, server._tasks, server.pending, server.sio = set(), set(), 0, None

    async def main():
        running = asyncio.create_task(server.run())
        while not ports:
            if running.done():
                running.result()                # it stopped before it listened: say why
            await asyncio.sleep(0.01)
        try:
            return await scenario(ports[-1], server)
        finally:
            server.engine.release.set()
            assert await asyncio.wait_for(running, 10) == 1     # the stand-in never finishes loading

    try:
        return asyncio.run(main())
    finally:
        server.pool.shutdown(wait=False)


async def get(port, path, host, **headers):
    async with aiohttp.ClientSession() as session:
        async with session.get(f"http://127.0.0.1:{port}{path}", headers={"Host": host, **headers}) as response:
            return response.status


async def handshake(port, host, origin=None):
    """The status that answers a Socket.IO WebSocket handshake, as a browser sends it: 101 when it is accepted."""
    lines = ["GET /socket.io/?EIO=4&transport=websocket HTTP/1.1", f"Host: {host}", "Upgrade: websocket",
             "Connection: Upgrade", "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==", "Sec-WebSocket-Version: 13"]
    if origin:
        lines.append(f"Origin: {origin}")
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
    await writer.drain()
    status = int((await reader.readline()).split()[1])
    writer.close()
    return status


def urllib_status(url):
    """GET as the launcher's health check and setup_tts.py's self-test send it (urllib)."""
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def test_its_callers_reach_it_by_this_computers_names(ports):
    async def scenario(port, server):
        pings = [await get(port, "/ping", host) for host in
                 (f"127.0.0.1:{port}", f"localhost:{port}", f"LocalHost:{port}", f"[::1]:{port}", "127.0.0.1")]
        pings.append(await asyncio.to_thread(urllib_status, f"http://127.0.0.1:{port}/ping"))
        pages = (await get(port, "/", f"127.0.0.1:{port}"),
                 await handshake(port, f"127.0.0.1:{port}"))
        client = socketio.AsyncClient(reconnection=False)        # the speech gateway's TTSClient, as it connects
        await client.connect(f"http://127.0.0.1:{port}", transports=["websocket"])
        gateway = (client.connected, len(server.clients))
        await client.disconnect()
        return pings, pages, gateway

    pings, pages, gateway = run_server(ports, scenario)
    assert pings == [503] * 6                   # answered by /ping itself: "loading", what the launcher waits through
    assert pages == (200, 101) and gateway == (True, 1)


def test_socketio_is_served_over_websocket_only(ports):
    """HTTP long-polling and its JSONP form are not served, under any name and in any mode: every client in the repo
    connects with transports=["websocket"] (tests/test_brain_local_only.py checks their code)."""
    async def scenario(port, server):
        out = {}
        for query in ("EIO=4&transport=polling", "EIO=4&transport=polling&j=0", "EIO=3&transport=polling&b64=1"):
            out[query] = await get(port, "/socket.io/?" + query, f"127.0.0.1:{port}")
        default = socketio.AsyncClient(reconnection=False)       # python-socketio's default: polling first
        try:
            await default.connect(f"http://127.0.0.1:{port}", wait_timeout=3)
            out["default transports"] = "connected"
        except (socketio.exceptions.ConnectionError, RuntimeError):
            out["default transports"] = "refused"
        return out, server.sio.eio.transports, len(server.clients)

    for host in ("127.0.0.1", "0.0.0.0"):
        ports.clear()                           # run_server waits for this run's own port
        out, transports, clients = run_server(ports, scenario, host=host)
        assert transports == ["websocket"] and clients == 0, host
        assert out == {"EIO=4&transport=polling": 400, "EIO=4&transport=polling&j=0": 400,
                       "EIO=3&transport=polling&b64=1": 400, "default transports": "refused"}, host


def test_a_name_that_is_not_this_computers_is_refused_before_any_handler(ports):
    async def scenario(port, server):
        rebound = f"its-own-name.example:{port}"
        out = {"ping": await get(port, "/ping", rebound),
               "characters": await get(port, "/api/characters", rebound),
               "polling": await get(port, "/socket.io/?EIO=4&transport=polling", rebound, Origin=f"http://{rebound}"),
               "websocket": await handshake(port, rebound, origin=f"http://{rebound}"),
               "trailing dot": await get(port, "/ping", f"localhost.:{port}"),
               "nip.io": await handshake(port, f"127.0.0.1.nip.io:{port}", origin=f"http://127.0.0.1.nip.io:{port}")}
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /ping HTTP/1.0\r\n\r\n")                  # no Host at all
        await writer.drain()
        answer = await reader.read()            # HTTP/1.0: the answer ends when the connection closes
        writer.close()
        out["no Host"] = int(answer.split()[1])
        return out, answer.partition(b"\r\n\r\n")[2], len(server.clients)

    out, said, clients = run_server(ports, scenario)
    assert out == dict.fromkeys(out, 400) and clients == 0
    assert said == b"This server answers only to this computer's own names (localhost, 127.0.0.1).\n"


def test_socketio_keeps_its_own_origin_check(ports):
    """A page from another site that calls the server at 127.0.0.1 sends a name of this computer, so the name check lets
    it through; Socket.IO's default policy (same origin only, unless --cors) still turns it away, as before."""
    async def scenario(port, server):
        return await handshake(port, f"127.0.0.1:{port}", origin=PAGE), len(server.clients)

    assert run_server(ports, scenario) == (400, 0)


def test_cors_for_local_testing_still_refuses_a_rebound_name(ports):
    async def scenario(port, server):
        return (await handshake(port, f"its-own-name.example:{port}", origin=f"http://its-own-name.example:{port}"),
                await handshake(port, f"127.0.0.1:{port}", origin=PAGE))

    assert run_server(ports, scenario, cors=True) == (400, 101)      # --cors lets other origins in, not other names


def test_opened_to_other_machines_their_names_are_answered(ports):
    """--host 0.0.0.0: the speech gateway of another PC calls it by its address or name. (Here it still listens on
    127.0.0.1; the names are what the other machines would send.)"""
    async def scenario(port, server):
        pings = [await get(port, "/ping", host) for host in ("192.168.1.20:8002", "voice-pc:8002", "voice-pc.local")]
        client = socketio.AsyncClient(reconnection=False)        # that PC's TTSClient, which sends no Origin
        await client.connect(f"http://127.0.0.1:{port}", transports=["websocket"],
                             headers={"Host": "192.168.1.20:8002"})
        gateway = (client.connected, len(server.clients))
        await client.disconnect()
        return pings, await handshake(port, "voice-pc:8002"), gateway

    pings, websocket, gateway = run_server(ports, scenario, host="0.0.0.0")
    assert pings == [503, 503, 503] and websocket == 101 and gateway == (True, 1)


def test_opened_to_other_machines_a_web_page_is_still_refused(ports):
    """Any name reaches it then, a page's own name that leads to this PC (DNS rebinding) too, and Socket.IO's own check
    would let such a page in: its Origin matches the Host it sends. A browser adds Origin to every WebSocket handshake
    and POST, and the server's own programs send none, so a request that carries one is refused before any handler."""
    async def scenario(port, server):
        rebound = f"its-own-name.example:{port}"
        polling = f"http://127.0.0.1:{port}/socket.io/?EIO=4&transport=polling"
        async with aiohttp.ClientSession() as session:
            page = socketio.AsyncClient(reconnection=False, http_session=session)    # what the browser sends for it
            with pytest.raises(socketio.exceptions.ConnectionError):
                await page.connect(f"http://127.0.0.1:{port}", transports=["websocket"], wait_timeout=3,
                                   headers={"Host": rebound, "Origin": f"http://{rebound}"})
            # a polling GET to the page's own origin carries no Origin, but polling is not served: no session opens
            async with session.get(polling, headers={"Host": rebound}) as response:
                opened = response.status
            joining = {"Host": rebound, "Origin": f"http://{rebound}", "Content-Type": "text/plain;charset=UTF-8"}
            async with session.post(f"{polling}&sid=whatever", data="40", headers=joining) as response:
                joined = response.status
        out = {"websocket": await handshake(port, rebound, origin=f"http://{rebound}"),
               "polling": joined,
               "another site": await handshake(port, "192.168.1.20:8002", origin=PAGE),
               "null": await handshake(port, "192.168.1.20:8002", origin="null"),
               "fetch": await get(port, "/api/characters", "192.168.1.20:8002", Origin=PAGE)}
        return out, opened, len(server.clients)

    out, opened, clients = run_server(ports, scenario, host="0.0.0.0")
    assert out == dict.fromkeys(out, 403) and opened == 400 and clients == 0


def test_cors_opened_to_other_machines_lets_web_pages_in(ports):
    """--cors with --host 0.0.0.0, to try a page against a voice server on another PC: pages are let in on purpose."""
    async def scenario(port, server):
        return await handshake(port, "192.168.1.20:8002", origin=PAGE)

    assert run_server(ports, scenario, host="0.0.0.0", cors=True) == 101


def test_on_another_loopback_address_its_callers_name_it_by_that_address(ports):
    """--host 127.0.0.2 is this computer only too; a caller reaches it by that address alone, so it is answered."""
    async def scenario(port, server):
        return (await get(port, "/ping", "127.0.0.2:8002"), await handshake(port, "127.0.0.2:8002"),
                await get(port, "/ping", f"127.0.0.1:{port}"),
                await handshake(port, f"its-own-name.example:{port}", origin=f"http://its-own-name.example:{port}"))

    assert run_server(ports, scenario, host="127.0.0.2") == (503, 101, 503, 400)


@pytest.mark.parametrize("bind", ["localhost", "LocalHost", "localhost.", "127.1", "voice-pc"])
def test_a_host_that_is_not_an_address_keeps_the_name_check(ports, bind):
    """Only an address opens it to other machines: a name given as --host (or a spelling such as 127.1) leaves this
    computer's own names the only ones answered, so a --host read the wrong way never turns the check off."""
    async def scenario(port, server):
        return (await get(port, "/ping", f"localhost:{port}"),
                await handshake(port, f"its-own-name.example:{port}", origin=f"http://its-own-name.example:{port}"))

    assert run_server(ports, scenario, host=bind) == (503, 400)


LOCAL = {"localhost", "127.0.0.1", "::1"}


@pytest.mark.parametrize("bind,names", [("127.0.0.1", LOCAL), ("localhost", LOCAL), ("LOCALHOST", LOCAL),
                                        ("::1", LOCAL), ("127.0.0.2", LOCAL | {"127.0.0.2"}),
                                        (" 127.0.0.2 ", LOCAL | {"127.0.0.2"}), ("localhost.", LOCAL), ("127.1", LOCAL),
                                        ("voice-pc", LOCAL), ("", LOCAL), ("0.0.0.0", None), ("::", None),
                                        ("192.168.1.20", None), ("fe80::1", None)])
def test_own_names(bind, names):
    got = voice.own_names(bind)
    assert (None if got is None else set(got)) == names


@pytest.mark.parametrize("host,local", [("127.0.0.1:8002", True), ("localhost:8002", True), ("LOCALHOST", True),
                                        ("[::1]:8002", True), ("localhost.:8002", False), ("127.0.0.2:8002", False),
                                        ("its-own-name.example:8002", False), ("", False), (None, False), ("[::1", False)])
def test_local_name(host, local):
    assert voice.local_name(host) is local


@pytest.mark.parametrize("host,local", [("127.0.0.2:8002", True), ("127.0.0.2", True), ("127.0.0.1:8002", True),
                                        ("127.0.0.3:8002", False), ("its-own-name.example:8002", False)])
def test_local_name_on_another_loopback_address(host, local):
    assert voice.local_name(host, voice.own_names("127.0.0.2")) is local
