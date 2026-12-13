"""brain/embed_server.py answers OpenAmika's own programs, the way the launcher, the brain and brain/migrate_embeddings.py
call it: a request with an Origin header gets 403 and a POST /embed without a JSON body 415, and nothing is embedded
for either. Listening on this PC only it answers only a loopback name (Host localhost, 127.0.0.1 or [::1], any port):
a page from another site that makes its own name resolve to 127.0.0.1 (DNS rebinding) sends that name and gets 400.
Opened to other machines (--host 0.0.0.0) it answers any name, and still no Origin. The real HTTP server runs with a
stand-in encoder: no model is loaded. Also: the default model is only ever
the pinned snapshot folder, loaded offline, a pinned file that cannot be had stops the start before anything loads,
a file the pinned commit does not have never reaches the loader, and nothing is downloaded while HF_HUB_OFFLINE is
set; sentence-transformers is a stand-in. And --check says what it found in the pinned snapshot folder (not there,
an extra file, a pinned file missing) and whether a start can put it right, and the launcher's pre-flight row for it
is a warning online and a problem with HF_HUB_OFFLINE set. Offline."""
import contextlib
import hashlib
import http.client
import io
import json
import os
import subprocess
import sys
import threading
import types
import urllib.request
from pathlib import Path
from unittest import mock

import pytest
import requests

with mock.patch.dict(os.environ):       # its import sets two Hugging Face switches, for its own process: not for the
    import embed_server                 # tests that run after this file

ROOT = Path(__file__).resolve().parents[1]
EMBED = {"texts": ["hello there"], "task_type": "query"}


@pytest.fixture(autouse=True)
def hub_switches(monkeypatch):
    """The code under test turns the Hugging Face libraries offline with os.environ.setdefault. pytest puts back only
    the variables it has recorded, so these are recorded here (set, then removed) and never outlive a test."""
    for key in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"):
        monkeypatch.setenv(key, "0")
        monkeypatch.delenv(key)


class StandInEncoder:
    model_id, tag, dims, device, loaded_s = "BAAI/bge-m3", "bge-m3-d768", 4, "cpu", 0.0

    def __init__(self):
        self.calls = []

    def encode(self, texts, task_type):
        self.calls.append((list(texts), task_type))
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    def token_count(self, texts):
        return sum(len(t.split()) for t in texts)


@pytest.fixture()
def server():
    encoder = StandInEncoder()
    srv = embed_server.make_server(encoder, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield srv.server_address[1], encoder
    srv.shutdown()
    srv.server_close()


def ask(port, method, path, host, body=None, headers=None):
    """One request to 127.0.0.1:port with exactly this Host header (None: no Host header at all), a JSON body unless
    headers name another Content-Type (None there: no Content-Type at all)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        if host is not None:
            conn.putheader("Host", host)
        data = json.dumps(body).encode() if body is not None else b""
        for name, value in {"Content-Type": "application/json", **(headers or {})}.items():
            if value is not None:
                conn.putheader(name, value)
        conn.putheader("Content-Length", str(len(data)))
        conn.endheaders(data)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read() or b"{}")
    finally:
        conn.close()


def test_the_launcher_the_brain_and_the_migration_script_are_answered(server):
    port, encoder = server
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=10) as r:      # launch.py's health check
        assert r.status == 200 and json.loads(r.read())["ok"] is True
    r = requests.post(f"http://127.0.0.1:{port}/embed", json=EMBED, timeout=10)           # the brain (requests)
    assert r.status_code == 200 and r.json()["embeddings"] == [[1.0, 0.0, 0.0, 0.0]]
    req = urllib.request.Request(f"http://127.0.0.1:{port}/embed", data=json.dumps(EMBED).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})           # migrate_embeddings.py
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 200
    assert len(encoder.calls) == 2


@pytest.mark.parametrize("host", ["localhost:{port}", "127.0.0.1:{port}", "[::1]:{port}", "LocalHost", "127.0.0.1"])
def test_every_loopback_name_is_answered(server, host):
    port, encoder = server
    assert ask(port, "GET", "/health", host.format(port=port))[0] == 200
    status, body = ask(port, "POST", "/embed", host.format(port=port), EMBED)
    assert status == 200 and len(body["embeddings"]) == 1


@pytest.mark.parametrize("host", ["name-of-its-own.example:{port}", "127.0.0.1.name-of-its-own.example:{port}", "name.localhost",
                                  "localhost.", "0.0.0.0:{port}", "[::ffff:127.0.0.1]:{port}", "[::1", "", None])
def test_a_request_addressed_to_another_name_is_refused(server, host):
    port, encoder = server
    host = host.format(port=port) if host else host
    status, body = ask(port, "GET", "/health", host)
    assert status == 400 and "model" not in body
    status, body = ask(port, "POST", "/embed", host, EMBED)
    assert status == 400 and body["ok"] is False and "127.0.0.1 or localhost" in body["error"]
    assert encoder.calls == []                                   # nothing was embedded for it


@pytest.mark.parametrize("origin", ["https://pages.example", "null", "http://127.0.0.1:53000", ""])
def test_a_request_from_a_web_page_is_refused(server, origin):
    """A browser adds Origin to a page's form post and to its cross-site fetch, whatever the body; her programs never
    send one."""
    port, encoder = server
    local = f"127.0.0.1:{port}"
    for content_type in ("text/plain;charset=UTF-8", "application/x-www-form-urlencoded", "application/json"):
        status, body = ask(port, "POST", "/embed", local, EMBED, {"Origin": origin, "Content-Type": content_type})
        assert status == 403 and body["ok"] is False and "web pages" in body["error"], content_type
    status, body = ask(port, "GET", "/health", local, None, {"Origin": origin})
    assert status == 403 and "model" not in body
    assert encoder.calls == []


@pytest.mark.parametrize("content_type", ["text/plain", "text/plain;charset=UTF-8", "application/x-www-form-urlencoded",
                                          "multipart/form-data; boundary=x", "application/jsonp", None])
def test_a_body_that_is_not_json_is_refused(server, content_type):
    port, encoder = server
    status, body = ask(port, "POST", "/embed", f"127.0.0.1:{port}", EMBED, {"Content-Type": content_type})
    assert status == 415 and "application/json" in body["error"]
    assert encoder.calls == []
    status, body = ask(port, "POST", "/embed", f"127.0.0.1:{port}", EMBED, {"Content-Type": "Application/JSON; charset=utf-8"})
    assert status == 200 and len(encoder.calls) == 1


def test_only_an_address_other_machines_reach_opens_it_to_any_name():
    local = ("localhost", "127.0.0.1", "::1")
    assert embed_server.own_names("127.0.0.1") == (*local, "127.0.0.1")
    assert embed_server.own_names("127.0.0.2") == (*local, "127.0.0.2")
    for bind in ("0.0.0.0", "::", "192.168.1.20", " 10.0.0.5 "):
        assert embed_server.own_names(bind) is None, bind
    for bind in ("localhost", "embed-pc", "", "0.0.0.0.example"):          # not an address: the name check stays
        assert embed_server.own_names(bind) == local, bind


def test_opened_to_other_machines_it_answers_any_name_but_no_web_page():
    """A brain on another PC names the embedder by this PC's address or name (build_f.json embedding_url)."""
    encoder = StandInEncoder()
    srv = embed_server.make_server(encoder, "127.0.0.1", 0, names=embed_server.own_names("0.0.0.0"))
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        port = srv.server_address[1]
        for host in ("192.168.1.20:8011", "embed-pc:8011", "embed-pc.local", f"127.0.0.1:{port}"):
            assert ask(port, "GET", "/health", host)[0] == 200, host
            assert ask(port, "POST", "/embed", host, EMBED)[0] == 200, host
        assert len(encoder.calls) == 4
        status, _ = ask(port, "POST", "/embed", "embed-pc:8011", EMBED, {"Origin": "http://embed-pc:8011"})
        assert status == 403
        assert ask(port, "POST", "/embed", "embed-pc:8011", EMBED, {"Content-Type": "text/plain"})[0] == 415
        assert len(encoder.calls) == 4
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_default_model_is_only_its_checked_snapshot_and_offline_means_no_download(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")                    # nothing may be downloaded
    monkeypatch.setattr(embed_server, "VERIFIED", str(tmp_path / "verified.json"))
    assert embed_server.offline()
    assert embed_server.pinned_snapshot("intfloat/multilingual-e5-large") is None    # chosen in settings.json: by name
    with pytest.raises(Exception, match="missing or not the pinned ones"):
        embed_server.pinned_snapshot(embed_server.DEFAULT_MODEL)
    assert not (tmp_path / "hub").exists()


@pytest.fixture()
def st_loads(monkeypatch):
    """A stand-in for sentence_transformers (not installed here) that records how the model is loaded."""
    loads = []

    class SentenceTransformer:
        def __init__(self, source, **kw):
            loads.append((source, kw))

        def get_sentence_embedding_dimension(self):
            return 1024

    monkeypatch.setitem(sys.modules, "sentence_transformers", types.SimpleNamespace(SentenceTransformer=SentenceTransformer))
    return loads


def test_the_setup_check_loads_the_pinned_snapshot_folder_offline(st_loads, monkeypatch):
    monkeypatch.setattr(embed_server, "pinned_snapshot", lambda model_id, fetch=True: "/cache/snapshots/pinned")
    with contextlib.redirect_stdout(io.StringIO()) as out:
        assert embed_server.download("BAAI/bge-m3") == 0
    assert st_loads == [("/cache/snapshots/pinned", {"device": "cpu", "local_files_only": True})]
    assert embed_server.os.environ["HF_HUB_OFFLINE"] == "1" and "at its pinned commit" in out.getvalue()


def test_a_model_chosen_in_settings_still_loads_by_name(st_loads, monkeypatch):
    monkeypatch.setattr(embed_server, "pinned_snapshot", lambda model_id, fetch=True: None)
    with contextlib.redirect_stdout(io.StringIO()):
        assert embed_server.download("intfloat/multilingual-e5-large") == 0
    assert st_loads == [("intfloat/multilingual-e5-large", {"device": "cpu", "local_files_only": False})]


def test_a_pinned_file_that_cannot_be_had_stops_the_start_before_any_load(monkeypatch, capsys):
    def refuse(model_id, fetch=True):
        raise RuntimeError("tokenizer.json: SHA-256 mismatch")

    monkeypatch.setattr(embed_server, "pinned_snapshot", refuse)
    monkeypatch.setattr(embed_server, "LocalEncoder", lambda *a, **k: pytest.fail("the model was loaded anyway"))
    monkeypatch.setattr(sys, "argv", ["embed_server.py", "--port", "0"])
    assert embed_server.main() == 1
    assert "cannot be loaded at its pinned commit" in capsys.readouterr().out


def test_a_file_the_pinned_commit_does_not_have_never_reaches_the_loader(tmp_path, monkeypatch, capsys):
    """sentence-transformers loads a model.safetensors in the snapshot folder in place of the pinned weights. One that
    the pinned commit does not have (a mirror served it under that commit) stops an offline start, which writes
    nothing, and is set aside before the model loads otherwise (moved to models--BAAI--bge-m3/openamika-set-aside/
    <commit>/, where no loader looks). BAAI/bge-m3 is pinned to a small stand-in commit here, through
    scripts/setup_core.py as this server imports it; nothing is downloaded."""
    if str(ROOT / "scripts") not in sys.path:
        sys.path.append(str(ROOT / "scripts"))
    import setup_core
    files = {"config.json": b'{"model_type": "xlm-roberta"}', "pytorch_model.bin": b"the pinned weights"}
    commit = "5617a9f6" * 5
    pins = tmp_path / "pins.json"
    pins.write_text(json.dumps({"models": {"BAAI/bge-m3": {"revision": commit, "files": {
        rel: [len(data), hashlib.sha256(data).hexdigest()] for rel, data in files.items()}}}}), "utf-8")
    monkeypatch.setattr(setup_core, "MODEL_PINS", pins)
    monkeypatch.setattr(setup_core.base, "HF", "http://127.0.0.1:9")          # a closed port: nothing comes from there
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.setattr(embed_server, "VERIFIED", str(tmp_path / "verified.json"))
    snap = tmp_path / "hub" / "models--BAAI--bge-m3" / "snapshots" / commit
    snap.mkdir(parents=True)
    for rel, data in files.items():
        (snap / rel).write_bytes(data)
    (snap / "model.safetensors").write_bytes(b"other weights")
    loaded = []

    class Encoder:                                                # what the folder holds when the model loads
        def __init__(self, model_id, dims, dtype, device, max_length, tag, source=""):
            loaded.append((source, sorted(p.name for p in Path(source).iterdir())))
            self.loaded_s, self.native, self.model = 0.0, 1024, types.SimpleNamespace(max_seq_length=8192)

    monkeypatch.setattr(embed_server, "LocalEncoder", Encoder)
    monkeypatch.setattr(embed_server, "make_server", lambda *a: types.SimpleNamespace(serve_forever=lambda: None,
                                                                                   server_close=lambda: None))
    monkeypatch.setattr(sys, "argv", ["embed_server.py", "--port", "0"])
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    assert embed_server.main() == 1 and loaded == [] and (snap / "model.safetensors").exists()
    out = capsys.readouterr().out
    assert "(model.safetensors): move it out of that folder" in out and "nothing was downloaded or moved" in out
    assert not (tmp_path / "verified.json").exists()                  # an offline start writes nothing, not the ledger
    monkeypatch.delenv("HF_HUB_OFFLINE")
    assert embed_server.main() == 0 and not (snap / "model.safetensors").exists()
    assert loaded == [(str(snap), ["config.json", "pytorch_model.bin"])]
    aside = tmp_path / "hub" / "models--BAAI--bge-m3" / "openamika-set-aside" / commit / "model.safetensors"
    assert aside.read_bytes() == b"other weights" and f"moved model.safetensors out of {snap} to {aside}" in \
        capsys.readouterr().out
    assert (tmp_path / "verified.json").is_file()
    (tmp_path / "verified.json").unlink()                # offline, with nothing amiss: it loads, and writes nothing
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    assert embed_server.main() == 0 and loaded[-1][0] == str(snap) and not (tmp_path / "verified.json").exists()


BGE_FILES = {"config.json": b'{"model_type": "xlm-roberta"}', "pytorch_model.bin": b"the pinned weights"}
BGE_COMMIT = "5617a9f6" * 5


@pytest.fixture()
def pinned_bge(tmp_path, monkeypatch):
    """BAAI/bge-m3 pinned to a small stand-in commit (through scripts/setup_core.py, as this server imports it), the
    Hugging Face cache in tmp_path, nothing reachable to download from, and stand-ins for the libraries the check
    imports. Returns the snapshot folder, not made yet."""
    if str(ROOT / "scripts") not in sys.path:
        sys.path.append(str(ROOT / "scripts"))
    import setup_core as core
    pins = tmp_path / "pins.json"
    pins.write_text(json.dumps({"models": {"BAAI/bge-m3": {"revision": BGE_COMMIT, "files": {
        rel: [len(data), hashlib.sha256(data).hexdigest()] for rel, data in BGE_FILES.items()}}}}), "utf-8")
    monkeypatch.setattr(core, "MODEL_PINS", pins)
    monkeypatch.setattr(core.base, "HF", "http://127.0.0.1:9")          # a closed port: nothing comes from there
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.setattr(embed_server, "VERIFIED", str(tmp_path / "verified.json"))
    torch = types.SimpleNamespace(__version__="2.10.0+cu128", cuda=types.SimpleNamespace(is_available=lambda: True))
    for name, module in (("torch", torch), ("sentence_transformers", types.SimpleNamespace(__version__="5.1.0")),
                         ("transformers", types.SimpleNamespace(__version__="4.57.1"))):
        monkeypatch.setitem(sys.modules, name, module)
    return tmp_path / "hub" / "models--BAAI--bge-m3" / "snapshots" / BGE_COMMIT


def put(snap, state):
    """The snapshot folder in one of the states a check meets: not there, as pinned, with a file the pinned commit does
    not have (sentence-transformers would load it in place of the pinned weights), or with a pinned file missing."""
    if state == "no folder":
        return
    snap.mkdir(parents=True)
    for rel, data in BGE_FILES.items():
        if not (state == "a pinned file missing" and rel == "config.json"):
            (snap / rel).write_bytes(data)
    if state == "an extra file":
        (snap / "model.safetensors").write_bytes(b"other weights")


def check_line(capsys):
    assert embed_server.check("BAAI/bge-m3") == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1
    return out[0]


EXPECTED = {
    "no folder": ("BAAI/bge-m3 not cached yet: the first start downloads it (~2.3 GB for bge-m3)",
                  "BAAI/bge-m3 not cached yet: HF_HUB_OFFLINE is set, so the start cannot download it (~2.3 GB for "
                  "bge-m3)"),
    "an extra file": ("BAAI/bge-m3 is not as pinned in the Hugging Face cache, which the first start puts right: its "
                      "snapshot folder holds a file that the pinned commit does not have (model.safetensors)",
                      "BAAI/bge-m3 is not as pinned in the Hugging Face cache, and with HF_HUB_OFFLINE set the start "
                      "cannot put that right: its snapshot folder holds a file that the pinned commit does not have "
                      "(model.safetensors)"),
    "a pinned file missing": ("BAAI/bge-m3 is not as pinned in the Hugging Face cache, which the first start puts "
                              "right: 1 of its 2 pinned files is missing or not the pinned one (config.json; 29 bytes "
                              "to download)",
                              "BAAI/bge-m3 is not as pinned in the Hugging Face cache, and with HF_HUB_OFFLINE set the "
                              "start cannot put that right: 1 of its 2 pinned files is missing or not the pinned one "
                              "(config.json; 29 bytes to download)"),
}


def expected(state, offline):
    """The line for a state, online ('') or with the variable offline names set: the line names that one."""
    return EXPECTED[state][1].replace("HF_HUB_OFFLINE", offline) if offline else EXPECTED[state][0]


OFFLINE = pytest.mark.parametrize("offline", ["", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"],
                                  ids=["online", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"])


def test_the_words_name_each_offline_variable_that_is_set(monkeypatch):
    """The check's line and the launcher's rows say which variable keeps the start offline, so 'start her once
    without it' names what to take away."""
    from test_launch_preflight import launch
    for offline in (embed_server.offline, launch.hub_offline):
        assert offline() == ""
        monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
        assert offline() == "TRANSFORMERS_OFFLINE"
        monkeypatch.setenv("HF_HUB_OFFLINE", "yes")
        assert offline() == "HF_HUB_OFFLINE and TRANSFORMERS_OFFLINE"
        monkeypatch.delenv("HF_HUB_OFFLINE")
        monkeypatch.delenv("TRANSFORMERS_OFFLINE")
    for is_set in (embed_server.is_set, launch.is_set):
        assert is_set("HF_HUB_OFFLINE") == "HF_HUB_OFFLINE is set"
        assert is_set("HF_HUB_OFFLINE and TRANSFORMERS_OFFLINE") == "HF_HUB_OFFLINE and TRANSFORMERS_OFFLINE are set"


@OFFLINE
@pytest.mark.parametrize("state", sorted(EXPECTED))
def test_the_check_says_what_it_found_in_the_pinned_snapshot_and_writes_nothing(pinned_bge, capsys, monkeypatch,
                                                                                 state, offline):
    """--check (the launcher's pre-flight runs it) checks the snapshot folder as a start checks it. 'not cached yet'
    and the download of about 2.3 GB are for a folder that is not there at all; a folder with a file the pinned commit
    does not have, or with a pinned file missing, is named as it is (a start online sets the file aside, or downloads
    the one file). Each line says whether the start can put it right, which it cannot with HF_HUB_OFFLINE or
    TRANSFORMERS_OFFLINE set, and names the one that is set."""
    put(pinned_bge, state)
    if offline:
        monkeypatch.setenv(offline, "1")
    before = sorted(str(p) for p in pinned_bge.parent.parent.rglob("*")) if pinned_bge.exists() else []
    line = check_line(capsys)
    assert line == "embed_server check: torch 2.10.0+cu128 cuda=True; " + expected(state, offline)
    after = sorted(str(p) for p in pinned_bge.parent.parent.rglob("*")) if pinned_bge.exists() else []
    assert before == after and not (Path(embed_server.VERIFIED)).exists()       # nothing moved, fetched or written


def test_the_check_says_cached_for_the_pinned_snapshot_and_fails_on_a_pin_list_it_cannot_read(pinned_bge, capsys):
    put(pinned_bge, "as pinned")
    assert check_line(capsys).endswith(f"BAAI/bge-m3 cached at {pinned_bge}")
    sys.modules["setup_core"].MODEL_PINS.write_text("{", "utf-8")
    assert embed_server.check("BAAI/bge-m3") == 1
    out = capsys.readouterr().out
    assert out.startswith("embed_server check failed: ") and "cannot be read" in out


@OFFLINE
@pytest.mark.parametrize("state", sorted(EXPECTED))
def test_the_pre_flight_row_is_a_warning_online_and_a_problem_with_hf_hub_offline(pinned_bge, capsys, monkeypatch,
                                                                                  state, offline):
    """launch.py --check runs the check with the embedder's Python and shows its line. A start online puts the model
    right, so the row is a warning; the services inherit HF_HUB_OFFLINE (or TRANSFORMERS_OFFLINE) from the launcher,
    and then her start would stop on it, so the row is a problem that names the variable to take away."""
    from test_launch_preflight import example_cfg, launch
    put(pinned_bge, state)
    if offline:
        monkeypatch.setenv(offline, "1")
    line = check_line(capsys)
    assert line.endswith(expected(state, offline))
    run = launch.subprocess.run

    def embedder_python(cmd, **kw):                 # the line the check printed, as the embedder's Python prints it
        if any(str(part).endswith("embed_server.py") for part in cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout=line + "\n", stderr="")
        return run(cmd, **kw)

    monkeypatch.setattr(launch.subprocess, "run", embedder_python)
    monkeypatch.setattr(launch, "listeners", lambda: {})
    monkeypatch.setattr(launch, "bind_state", lambda port, host="127.0.0.1": "")
    cfg = example_cfg(pinned_bge.parents[3])
    emb = {**cfg["embedder"], "python": sys.executable}
    report = launch.preflight(cfg, emb, None, None, None, [], [], [], deep=True)
    level, detail = next((c["level"], c["detail"]) for c in report.checks if c["name"] == "embedder check")
    assert detail.startswith(line)
    if offline:
        assert level == "err" and detail.endswith(f"— run {launch.SETUP_CORE}, which puts that right, or start her "
                                                  f"once without {offline}")
    else:
        assert level == "warn" and detail.endswith(
            f"(or run {launch.SETUP_CORE} to " + ("download it now)" if state == "no folder" else "put that right now)"))


def test_a_ledger_that_cannot_be_written_does_not_stop_the_start(tmp_path, monkeypatch, capsys):
    """envs\\embed\\openamika-verified.json cannot be written (its folder is a file here; a read-only or full disk, or
    a file another program holds): every pinned file matched, so the model loads, and one line says so."""
    if str(ROOT / "scripts") not in sys.path:
        sys.path.append(str(ROOT / "scripts"))
    import setup_core
    files = {"config.json": b'{"model_type": "xlm-roberta"}', "pytorch_model.bin": b"the pinned weights"}
    commit = "5617a9f6" * 5
    pins = tmp_path / "pins.json"
    pins.write_text(json.dumps({"models": {"BAAI/bge-m3": {"revision": commit, "files": {
        rel: [len(data), hashlib.sha256(data).hexdigest()] for rel, data in files.items()}}}}), "utf-8")
    monkeypatch.setattr(setup_core, "MODEL_PINS", pins)
    monkeypatch.setattr(setup_core.base, "HF", "http://127.0.0.1:9")          # a closed port: nothing comes from there
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    (tmp_path / "embed").write_bytes(b"a file where the folder would be")
    monkeypatch.setattr(embed_server, "VERIFIED", str(tmp_path / "embed" / "openamika-verified.json"))
    snap = tmp_path / "hub" / "models--BAAI--bge-m3" / "snapshots" / commit
    snap.mkdir(parents=True)
    for rel, data in files.items():
        (snap / rel).write_bytes(data)
    loaded = []

    class Encoder:
        def __init__(self, model_id, dims, dtype, device, max_length, tag, source=""):
            loaded.append(source)
            self.loaded_s, self.native, self.model = 0.0, 1024, types.SimpleNamespace(max_seq_length=8192)

    monkeypatch.setattr(embed_server, "LocalEncoder", Encoder)
    monkeypatch.setattr(embed_server, "make_server", lambda *a: types.SimpleNamespace(serve_forever=lambda: None,
                                                                                   server_close=lambda: None))
    monkeypatch.setattr(sys, "argv", ["embed_server.py", "--port", "0"])
    assert embed_server.main() == 0 and loaded == [str(snap)]
    out = capsys.readouterr().out
    assert out.count("could not be remembered in") == 1 and "cannot be loaded" not in out
