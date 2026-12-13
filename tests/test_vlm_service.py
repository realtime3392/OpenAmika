"""vision/vlm_service.py answers only requests addressed to this PC by a loopback name (Host localhost, 127.0.0.1 or
[::1], any port), the way the launcher's health check and the speech gateway (AMIKA_VLM_URL) call it. A page from
another site that makes its own name resolve to 127.0.0.1 (DNS rebinding) sends that name and gets 400, never what the
camera sees; a WebSocket handshake with such a name is refused before it is accepted. The service's own app needs
FastAPI and a model, so its guard (LocalHostOnly) runs here around a small Starlette app with the same routes. Also:
the default model is only ever its pinned snapshot (never its repository's main branch, not even when the load fails),
a file the pinned commit does not have never reaches transformers, and nothing is downloaded while HF_HUB_OFFLINE is
set; torch and transformers are stand-ins. Offline."""
import asyncio
import contextlib
import hashlib
import http.client
import importlib.util
import io
import json
import sys
import threading
import time
import types
import urllib.request
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("vlm_service", ROOT / "vision" / "vlm_service.py")
vlm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vlm)

SEEN = "a person at a desk, holding a letter"


@pytest.fixture(autouse=True)
def hub_switches(monkeypatch):
    """The code under test turns the Hugging Face libraries offline with os.environ.setdefault. pytest puts back only
    the variables it has recorded, so these are recorded here (set, then removed) and never outlive a test."""
    for key in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"):
        monkeypatch.setenv(key, "0")
        monkeypatch.delenv(key)


def vision_app():
    async def latest(request):
        return JSONResponse({"description": SEEN, "fps": 1.0, "ok": True})

    async def health(request):
        return JSONResponse({"ok": True, "model": "qwen3-vl-2b", "model_loaded": True})

    async def socket(ws):
        await ws.accept()
        await ws.send_text(SEEN)
        await ws.close()

    return vlm.LocalHostOnly(Starlette(routes=[Route("/api/latest", latest), Route("/api/health", health),
                                               WebSocketRoute("/ws", socket)]))


@pytest.mark.parametrize("host", ["127.0.0.1:8014", "localhost:8014", "[::1]:8014", "LOCALHOST", "127.0.0.1"])
def test_every_loopback_name_is_answered(host):
    with TestClient(vision_app()) as client:
        r = client.get("/api/latest", headers={"host": host})
        assert r.status_code == 200 and r.json()["description"] == SEEN


@pytest.mark.parametrize("host", ["name-of-its-own.example:8014", "127.0.0.1.name-of-its-own.example", "name.localhost", "localhost.",
                                  "0.0.0.0:8014", "[::1"])
def test_another_name_gets_400_and_never_the_description(host):
    with TestClient(vision_app()) as client:
        for path in ("/api/latest", "/api/health", "/no/such/page"):
            r = client.get(path, headers={"host": host})
            assert r.status_code == 400 and SEEN not in r.text and "127.0.0.1 or localhost" in r.text


def test_a_request_without_a_host_is_refused():
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/api/latest", "headers": [(b"accept", b"*/*")]}
    asyncio.run(vision_app()(scope, receive, send))
    assert sent[0]["status"] == 400 and SEEN.encode() not in b"".join(m.get("body", b"") for m in sent)


def test_a_websocket_from_another_name_is_refused_before_it_is_accepted():
    with TestClient(vision_app()) as client:
        with client.websocket_connect("/ws", headers={"host": "127.0.0.1:8014"}) as ws:
            assert ws.receive_text() == SEEN
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect("/ws", headers={"host": "name-of-its-own.example:8014"}) as ws:
                ws.receive_text()
        assert refused.value.code == 1008


def test_the_launcher_and_the_gateway_reach_it_on_a_real_socket():
    import aiohttp
    uvicorn = pytest.importorskip("uvicorn")
    server = uvicorn.Server(uvicorn.Config(vision_app(), host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(400):
            if server.started:
                break
            time.sleep(0.025)
        port = server.servers[0].sockets[0].getsockname()[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=10) as r:   # launch.py
            assert r.status == 200

        async def gateway():                                     # speech/api.py polls /api/latest with aiohttp
            async with aiohttp.ClientSession() as client:
                async with client.get(f"http://127.0.0.1:{port}/api/latest") as resp:
                    return resp.status, await resp.json()

        assert asyncio.run(gateway()) == (200, {"description": SEEN, "fps": 1.0, "ok": True})
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/api/latest", headers={"Host": f"name-of-its-own.example:{port}"})
        resp = conn.getresponse()
        assert resp.status == 400 and SEEN.encode() not in resp.read()
        conn.close()
    finally:
        server.should_exit = True
        thread.join(10)


def test_the_default_model_is_only_its_checked_snapshot_and_offline_means_no_download(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")                    # nothing may be downloaded
    monkeypatch.setattr(vlm, "VERIFIED", tmp_path / "verified.json")
    assert vlm.pinned_snapshot(vlm.MODELS["smolvlm2-500m"][0]) is None      # not pinned: loads by name, as before
    with pytest.raises(Exception, match="missing or not the pinned ones"):
        vlm.pinned_snapshot(vlm.MODELS["qwen3-vl-2b"][0])
    assert not (tmp_path / "hub").exists()


@pytest.fixture()
def loaders(monkeypatch):
    """Stand-ins for torch and transformers (not installed here): every from_pretrained call is recorded, and the
    first `fail` calls raise, as a load from an incomplete cache does."""
    calls, state = [], {"fail": 0}

    class Auto:
        @staticmethod
        def from_pretrained(source, **kw):
            calls.append((source, kw.get("local_files_only")))
            if state["fail"]:
                state["fail"] -= 1
                raise OSError("a file is missing from the cache")
            return types.SimpleNamespace(to=lambda device: types.SimpleNamespace(eval=lambda: None))

    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(bfloat16="bf16"))
    monkeypatch.setitem(sys.modules, "transformers", types.SimpleNamespace(AutoProcessor=Auto,
                                                                          AutoModelForImageTextToText=Auto))
    hub = types.ModuleType("huggingface_hub")
    hub.constants = types.SimpleNamespace(HF_HUB_OFFLINE=True)                # the switch the fallback flips
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setitem(sys.modules, "huggingface_hub.constants", hub.constants)
    state["hub"] = hub.constants
    return calls, state


def test_the_pinned_model_never_goes_back_to_its_main_branch(loaders, monkeypatch):
    calls, state = loaders
    monkeypatch.setattr(vlm, "pinned_snapshot", lambda repo: "/cache/snapshots/pinned")
    vlm.SmallVLM("qwen3-vl-2b", device="cpu").load()
    assert calls == [("/cache/snapshots/pinned", True)] * 2 and vlm.os.environ["HF_HUB_OFFLINE"] == "1"
    calls.clear()
    state["fail"] = 1
    with pytest.raises(OSError):
        vlm.SmallVLM("qwen3-vl-2b", device="cpu").load()
    assert calls == [("/cache/snapshots/pinned", True)]                       # no second try, by name or otherwise
    assert vlm.os.environ["HF_HUB_OFFLINE"] == "1" and state["hub"].HF_HUB_OFFLINE is True


def test_a_model_chosen_in_settings_keeps_its_way_back_online(loaders, monkeypatch):
    calls, state = loaders
    repo = vlm.MODELS["smolvlm2-500m"][0]
    monkeypatch.setattr(vlm, "pinned_snapshot", lambda r: None)
    monkeypatch.setattr(vlm.SmallVLM, "_cached_snapshot", staticmethod(lambda r: True))
    state["fail"] = 1
    with contextlib.redirect_stdout(io.StringIO()):
        vlm.SmallVLM("smolvlm2-500m", device="cpu").load()
    assert calls == [(repo, True), (repo, None), (repo, None)]   # by name from the cache, then online once (not pinned)
    assert state["hub"].HF_HUB_OFFLINE is False


def test_a_file_the_pinned_commit_does_not_have_never_reaches_transformers(loaders, tmp_path, monkeypatch):
    """transformers takes the chat template of a processor_config.json in the snapshot folder over chat_template.json,
    so one that the pinned commit does not have (a mirror served it under that commit) would change the camera prompt.
    It stops an offline load, which writes nothing, and is set aside before the processor loads otherwise (moved to
    models--Qwen--Qwen3-VL-2B-Instruct/openamika-set-aside/<commit>/, where no loader looks). Qwen3-VL-2B is pinned to
    a small stand-in commit here, through scripts/setup_core.py as this service imports it; nothing is downloaded.
    A ledger of the hashes made that cannot be written does not stop the load either."""
    calls, _ = loaders
    if str(ROOT / "scripts") not in sys.path:
        sys.path.append(str(ROOT / "scripts"))
    import setup_core
    files = {"config.json": b'{"model_type": "qwen3_vl"}', "chat_template.json": b'{"chat_template": "{{ pinned }}"}',
             "model.safetensors": b"the pinned weights"}
    commit = "89644892" * 5
    pins = tmp_path / "pins.json"
    pins.write_text(json.dumps({"models": {"Qwen/Qwen3-VL-2B-Instruct": {"revision": commit, "files": {
        rel: [len(data), hashlib.sha256(data).hexdigest()] for rel, data in files.items()}}}}), "utf-8")
    monkeypatch.setattr(setup_core, "MODEL_PINS", pins)
    monkeypatch.setattr(setup_core.base, "HF", "http://127.0.0.1:9")          # a closed port: nothing comes from there
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.setattr(vlm, "VERIFIED", tmp_path / "verified.json")
    snap = tmp_path / "hub" / "models--Qwen--Qwen3-VL-2B-Instruct" / "snapshots" / commit
    snap.mkdir(parents=True)
    for rel, data in files.items():
        (snap / rel).write_bytes(data)
    other = snap / "processor_config.json"
    other.write_text('{"chat_template": "{{ other }}"}', "utf-8")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    with pytest.raises(setup_core.SetupError, match=r"\(processor_config\.json\): move it out of that folder"):
        vlm.SmallVLM("qwen3-vl-2b", device="cpu").load()
    assert calls == [] and other.exists()
    monkeypatch.delenv("HF_HUB_OFFLINE")
    (tmp_path / "vision").write_bytes(b"a file where the folder would be")      # the ledger cannot be written
    monkeypatch.setattr(vlm, "VERIFIED", tmp_path / "vision" / "openamika-verified.json")
    with contextlib.redirect_stdout(io.StringIO()) as out:
        vlm.SmallVLM("qwen3-vl-2b", device="cpu").load()
    aside = tmp_path / "hub" / "models--Qwen--Qwen3-VL-2B-Instruct" / "openamika-set-aside" / commit
    assert calls == [(str(snap), True)] * 2 and not other.exists()
    assert (aside / "processor_config.json").read_text("utf-8") == '{"chat_template": "{{ other }}"}'
    assert "moved processor_config.json out of" in out.getvalue()
    assert out.getvalue().count("could not be remembered in") == 1
