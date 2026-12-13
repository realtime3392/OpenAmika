"""servers/openamika-agents — adapters against fake Hermes / nanoMuse servers, plus one real MCP
stdio round trip through `python -m openamika_agents hermes`."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "servers" / "openamika-agents"
if str(BRIDGE) not in sys.path:
    sys.path.insert(0, str(BRIDGE))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from _agent_fakes import KEY, FakeHermes, FakeNanomuse  # noqa: E402
from openamika_agents.adapters import HermesAdapter, NanomuseAdapter  # noqa: E402
from openamika_agents.jobs import Job, JobStore  # noqa: E402
from openamika_agents.sse import iter_sse  # noqa: E402


def wait_for(predicate, timeout=8.0, step=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


@pytest.fixture(scope="module")
def hermes():
    fake = FakeHermes()
    yield fake
    fake.close()


@pytest.fixture(scope="module")
def nanomuse():
    fake = FakeNanomuse()
    yield fake
    fake.close()


def test_sse_reader_joins_data_and_skips_comments():
    lines = [": keepalive", "event: tool.started", 'data: {"a":', 'data: 1}', "", "data: plain", ""]
    assert list(iter_sse(lines)) == [("tool.started", '{"a":\n1}'), (None, "plain")]


# ───────────────────────────── Hermes ─────────────────────────────

def test_hermes_simple_task_reports_result(hermes):
    adapter = HermesAdapter(base_url=hermes.base, api_key=KEY, session_id="t", timeout_s=20)
    store = JobStore()
    job = store.start(adapter, "What is 2+2?")
    assert wait_for(lambda: job.terminal)
    assert job.state == "done"
    assert job.result == "The answer is 4"
    kinds = [e["kind"] for e in job.events]
    assert "progress" in kinds and kinds[-1] == "done"
    assert any("terminal" in e["text"] for e in job.events if e["kind"] == "progress")
    # "started" is the bridge's own step (internal: no bubble on the paper doll); Hermes's tool steps are its own
    assert all(bool(e.get("internal")) == (e["text"] == "started") for e in job.events if e["kind"] == "progress")
    snap = job.snapshot(cursor=0)
    assert snap["job"] == job.id and snap["cursor"] == len(job.events)
    assert job.snapshot(cursor=snap["cursor"])["events"] == []
    run = next(iter(hermes.runs.values()))
    assert run["session_id"] == "t"
    assert snap["usage"]["input_tokens"] == 1200 and snap["usage"]["output_tokens"] == 34 and snap["usage"]["runs"] == 1
    assert snap["usage"]["provider"] == "openrouter"


def test_hermes_usage_accumulates_over_continuations_and_names_the_model(hermes, monkeypatch):
    monkeypatch.setenv("HERMES_MODEL", "z-ai/glm-5")
    adapter = HermesAdapter(base_url=hermes.base, api_key=KEY, session_id="u", timeout_s=20)
    job = JobStore().start(adapter, "What is 2+2?")
    assert wait_for(lambda: job.terminal)
    first = job.handle["run_id"]
    adapter.answer(job, text="and 3+3?")
    assert wait_for(lambda: job.terminal and job.handle["run_id"] != first)
    usage = job.snapshot()["usage"]
    assert usage == {"provider": "openrouter", "model": "z-ai/glm-5", "input_tokens": 2400, "output_tokens": 68, "runs": 2}


def test_hermes_approval_relay_then_done(hermes):
    adapter = HermesAdapter(base_url=hermes.base, api_key=KEY, timeout_s=20)
    store = JobStore()
    job = store.start(adapter, "APPROVE: delete the old notes")
    assert wait_for(lambda: job.state == "waiting_approval")
    assert job.pending["kind"] == "approval" and job.pending["id"] == "p1"
    assert job.pending["generation"] == 1
    assert "old-notes" in job.pending["text"]
    assert adapter.answer(job, approved=True) == "ok"
    assert wait_for(lambda: job.terminal)
    assert job.state == "done" and job.result == "approved-done"


def test_hermes_denied_approval_fails_cleanly(hermes):
    adapter = HermesAdapter(base_url=hermes.base, api_key=KEY, timeout_s=20)
    job = JobStore().start(adapter, "APPROVE: wipe it")
    assert wait_for(lambda: job.state == "waiting_approval")
    adapter.answer(job, approved=False)
    assert wait_for(lambda: job.terminal)
    assert job.state == "failed" and "denied" in (job.error or "")


def test_hermes_stop_cancels(hermes):
    adapter = HermesAdapter(base_url=hermes.base, api_key=KEY, timeout_s=20)
    job = JobStore().start(adapter, "SLOW: count to a million")
    assert wait_for(lambda: job.handle.get("run_id"))
    assert adapter.stop(job) == "stopping"
    assert wait_for(lambda: job.terminal)
    assert job.state == "stopped"


def test_hermes_continue_after_done_starts_new_run(hermes):
    adapter = HermesAdapter(base_url=hermes.base, api_key=KEY, session_id="again", timeout_s=20)
    job = JobStore().start(adapter, "What is 2+2?")
    assert wait_for(lambda: job.terminal)
    first = job.handle["run_id"]
    assert adapter.answer(job, text="and 3+3?") == "continued"
    assert wait_for(lambda: job.terminal and job.handle["run_id"] != first)
    assert job.state == "done"
    assert hermes.runs[job.handle["run_id"]]["session_id"] == "again"


def test_hermes_final_question_keeps_the_job_open_until_answered(hermes):
    adapter = HermesAdapter(base_url=hermes.base, api_key=KEY, session_id="q", timeout_s=20)
    job = JobStore().start(adapter, "ASKCITY: find the nearest Chinese restaurant")
    assert wait_for(lambda: job.state == "waiting_question")
    assert job.pending["kind"] == "question" and job.pending["continuation"] is True
    assert job.pending["text"].endswith("Which city are you in?")
    assert job.result is None
    first = job.handle["run_id"]
    assert adapter.answer(job, text="Kyoto") == "continued"
    assert wait_for(lambda: job.terminal and job.handle["run_id"] != first)
    assert job.state == "done" and job.result.startswith("Golden Dragon")
    assert hermes.runs[job.handle["run_id"]]["session_id"] == "q"


def test_hermes_health_reports_online_and_bad_key(hermes):
    doc = HermesAdapter(base_url=hermes.base, api_key=KEY).health()
    assert doc["ok"] is True and doc["reason"] == "ok" and doc["version"] == "fake" and doc["url"] == hermes.base
    assert "online" in doc["detail"]
    bad = HermesAdapter(base_url=hermes.base, api_key="wrong").health()
    assert bad["ok"] is False and bad["reason"] == "unauthorized" and "API key" in bad["detail"]


def test_hermes_surface_helpers_pick_the_content_tab_and_find_the_devtools_port(tmp_path):
    from openamika_agents.adapters import hermes as hermes_mod
    targets = [{"type": "page", "url": "about:blank", "id": "a"},
               {"type": "page", "url": "https://www.google.com/maps/search/hot+pot", "id": "b"},
               {"type": "page", "url": "https://example.com/", "id": "c"},
               {"type": "service_worker", "url": "https://www.google.com/sw.js", "id": "d"}]
    assert hermes_mod._pick_content_target(targets)["id"] == "b"               # never the blank tab
    assert hermes_mod._pick_content_target(targets, "example.com")["id"] == "c"  # the URL just navigated to
    assert hermes_mod._pick_content_target([{"type": "page", "url": "about:blank", "id": "a"}]) is None
    assert hermes_mod._devtools_port(str(tmp_path)) is None
    old = tmp_path / "agent-browser-chrome-old"; old.mkdir()
    (old / "DevToolsActivePort").write_text("58001\n/devtools/browser/x", encoding="utf-8")
    new = tmp_path / "agent-browser-chrome-new"; new.mkdir()
    (new / "DevToolsActivePort").write_text("58099\n/devtools/browser/y", encoding="utf-8")
    os.utime(old / "DevToolsActivePort", (1, 1))
    assert hermes_mod._devtools_port(str(tmp_path)) == 58099                   # the newest browser wins
    assert hermes_mod._url_hint({"preview": {"url": "https://maps.app/x?q=1", "ok": True}}) == "https://maps.app/x?q=1"
    assert hermes_mod._url_hint({"preview": "clicked"}) is None


def test_hermes_rejects_bad_key(hermes):
    adapter = HermesAdapter(base_url=hermes.base, api_key="wrong", timeout_s=5)
    job = JobStore().start(adapter, "hello")
    assert wait_for(lambda: job.terminal)
    assert job.state == "failed" and "401" in (job.error or "")
    bad = adapter.health()
    assert "API_SERVER_KEY" in bad["detail"] and "%LOCALAPPDATA%\\hermes\\.env" in bad["detail"]   # where to look


def test_hermes_copied_home_falls_back_to_a_session_of_its_own(hermes):
    """A Hermes home copied from another machine refuses the sessions that machine made (409 profile_mismatch):
    the bridge continues in HERMES_SESSION-<host> once, says so, and health stays green with a note."""
    hermes.mismatch.add("copied")
    adapter = HermesAdapter(base_url=hermes.base, api_key=KEY, session_id="copied", timeout_s=20)
    job = JobStore().start(adapter, "What is 2+2?")
    assert wait_for(lambda: job.terminal)
    assert job.state == "done" and job.result == "The answer is 4"
    used = hermes.runs[job.handle["run_id"]]["session_id"]
    assert used.startswith("copied-") and adapter.session_id == used
    assert any("profile_mismatch" in e["text"] for e in job.events if e["kind"] == "progress")
    doc = adapter.health()
    assert doc["ok"] is True and "profile_mismatch" in (doc.get("note") or "") and used in doc["note"]
    hermes.mismatch.discard("copied")


def test_hermes_refusing_tasks_is_reported_by_health_until_one_is_taken(hermes):
    adapter = HermesAdapter(base_url=hermes.base, api_key=KEY, session_id="busy", timeout_s=20)
    hermes.refuse = (429, "concurrent_run_limit")
    try:
        job = JobStore().start(adapter, "What is 2+2?")
        assert wait_for(lambda: job.terminal)
        assert job.state == "failed" and "HTTP 429" in (job.error or "") and "concurrent_run_limit" in job.error
        doc = adapter.health()
        assert doc["ok"] is False and doc["reason"] == "refused" and "refused the last task" in doc["detail"]
    finally:
        hermes.refuse = None
    job = JobStore().start(adapter, "What is 2+2?")
    assert wait_for(lambda: job.terminal) and job.state == "done"
    assert adapter.health()["ok"] is True                                # a task it took clears it


# ───────────────────────────── nanoMuse ─────────────────────────────

def test_nanomuse_simple_task(nanomuse):
    adapter = NanomuseAdapter(base_url=nanomuse.base, token=KEY, timeout_s=20, poll_s=0.1)
    job = JobStore().start(adapter, "What is 2+2?")
    assert wait_for(lambda: job.terminal)
    assert job.state == "done" and job.result == "The answer is 4"
    assert any(e["kind"] == "progress" and "example.com" in e["text"] for e in job.events)
    # the bridge's own step is marked internal (the paper doll never says "sent"); nanoMuse's own steps are not
    steps = {e["text"]: e.get("internal") for e in job.events if e["kind"] == "progress"}
    assert steps["sent"] is True and steps["open example.com"] is None
    # one thread, reused
    assert len(nanomuse.threads) == 1
    job2 = JobStore().start(adapter, "again?")
    assert wait_for(lambda: job2.terminal)
    assert len(nanomuse.threads) == 1


def test_nanomuse_approval_card(nanomuse):
    adapter = NanomuseAdapter(base_url=nanomuse.base, token=KEY, timeout_s=20, poll_s=0.1)
    job = JobStore().start(adapter, "APPROVE: delete the old notes")
    assert wait_for(lambda: job.state == "waiting_approval")
    assert job.pending["kind"] == "approval" and "rm old-notes" in job.pending["text"]
    assert job.pending["risk"] == "sensitive"
    assert adapter.answer(job, approved=True) == "ok"
    assert wait_for(lambda: job.terminal)
    assert job.state == "done" and job.result == "approved-done"


def test_nanomuse_question_answered_by_text(nanomuse):
    adapter = NanomuseAdapter(base_url=nanomuse.base, token=KEY, timeout_s=20, poll_s=0.1)
    job = JobStore().start(adapter, "ASK: find a restaurant")
    assert wait_for(lambda: job.state == "waiting_question")
    assert "city" in job.pending["text"]
    assert adapter.answer(job, text="Kyoto") == "ok"
    assert wait_for(lambda: job.terminal)
    assert job.state == "done" and job.result == "Got it: Kyoto"


def test_nanomuse_health_reports_online_and_bad_token(nanomuse):
    doc = NanomuseAdapter(base_url=nanomuse.base, token=KEY).health()
    assert doc["ok"] is True and doc["reason"] == "ok" and doc["version"] == "fake"
    bad = NanomuseAdapter(base_url=nanomuse.base, token="wrong").health()
    assert bad["ok"] is False and bad["reason"] == "unauthorized" and "token" in bad["detail"]


def test_nanomuse_without_a_model_key_is_not_online(nanomuse):
    """Its settings say llm_ready false (no key for its model): every route still answers, but nothing can be done,
    so health says so instead of "online" and she never promises it anything."""
    nanomuse.llm_ready = False
    try:
        doc = NanomuseAdapter(base_url=nanomuse.base, token=KEY).health()
    finally:
        nanomuse.llm_ready = True
    assert doc["ok"] is False and doc["reason"] == "no_model"
    assert "vault set OPENROUTER_API_KEY" in doc["detail"] and "{{vault:OPENROUTER_API_KEY}}" in doc["detail"]


def test_nanomuse_error_notice_fails_the_job_instead_of_an_empty_success(nanomuse):
    adapter = NanomuseAdapter(base_url=nanomuse.base, token=KEY, timeout_s=20, poll_s=0.1)
    job = JobStore().start(adapter, "NOKEY: What is 2+2?")
    assert wait_for(lambda: job.terminal)
    assert job.state == "failed" and job.result is None
    assert job.error.startswith("The model provider refused the API key.") and "model key" in job.error
    # said once, as the failure: not first as a "working" step too
    told = [e["kind"] for e in job.events if "refused the API key" in e["text"]]
    assert told == ["failed"]


def test_nanomuse_error_notice_it_recovers_from_is_a_passing_step(nanomuse):
    adapter = NanomuseAdapter(base_url=nanomuse.base, token=KEY, timeout_s=20, poll_s=0.1)
    job = JobStore().start(adapter, "RECOVER: What is 2+2?")
    assert wait_for(lambda: job.terminal)
    assert job.state == "done" and job.result == "The answer is 4"
    told = [e["kind"] for e in job.events if "could not be reached" in e["text"]]
    assert told == ["progress"]


def test_nanomuse_finds_its_thread_again_after_it_was_deleted(nanomuse):
    adapter = NanomuseAdapter(base_url=nanomuse.base, token=KEY, thread_title="Deleted later", timeout_s=20, poll_s=0.1)
    job = JobStore().start(adapter, "What is 2+2?")
    assert wait_for(lambda: job.terminal) and job.state == "done"
    old = adapter._thread_id
    nanomuse.threads.pop(old)                        # the person deleted it in nanoMuse's own app
    job = JobStore().start(adapter, "What is 2+2?")
    assert wait_for(lambda: job.terminal)
    assert job.state == "done" and job.result == "The answer is 4" and adapter._thread_id not in (None, old)


def test_health_reports_an_agent_that_is_not_running():
    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()                                   # nobody listens here now
    doc = HermesAdapter(base_url=f"http://127.0.0.1:{port}", api_key=KEY).health()
    assert doc["ok"] is False and doc["reason"] == "unreachable" and "hermes gateway" in doc["detail"]
    doc = NanomuseAdapter(base_url=f"http://127.0.0.1:{port}", token=KEY).health()
    assert doc["ok"] is False and doc["reason"] == "unreachable" and "nanomuse serve" in doc["detail"]


def test_an_agents_address_is_named_by_scheme_host_and_port_only(hermes, nanomuse):
    """The brain shows the health answer (and a job's error) on the Tools page: what may be written into HERMES_URL or
    NANOMUSE_URL besides the address (a user name and password, a path, a query) never comes back in it."""
    import socket
    from openamika_agents.adapters.base import shown_url
    from openamika_agents.server import build_server

    assert shown_url("http://user:pw@127.0.0.1:8642/v1?token=x#y") == "http://127.0.0.1:8642"
    assert shown_url("https://[::1]:9/x") == "https://[::1]:9" and shown_url("http://Agent.Example/p") == "http://agent.example"
    for odd in ("", "not an address", "http://[::1", "http://host:notaport/"):
        assert shown_url(odd) == "its configured address", odd
    port = hermes.base.rsplit(":", 1)[1]
    assert HermesAdapter(base_url=hermes.base, api_key=KEY).health()["detail"] == f"Hermes fake online at http://127.0.0.1:{port}"
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    closed = sock.getsockname()[1]
    sock.close()
    extra = "user:PLANTED-password@127.0.0.1:{}/PLANTED-path?key=PLANTED-query"
    answers = [HermesAdapter(base_url="http://" + extra.format(closed), api_key=KEY).health(),
               NanomuseAdapter(base_url="http://" + extra.format(closed), token=KEY).health(),
               HermesAdapter(base_url="http://" + extra.format(port), api_key=KEY).health(),
               NanomuseAdapter(base_url="http://user:PLANTED-password@" + nanomuse.base[len("http://"):], token="wrong").health()]
    for doc in answers:
        assert "PLANTED" not in json.dumps(doc) and doc["url"].startswith("http://127.0.0.1:"), doc
    assert answers[0]["detail"].startswith(f"Hermes: nothing answers at http://127.0.0.1:{closed} (")
    with pytest.raises(Exception) as refused:                        # a job's error: nanoMuse refused the token
        NanomuseAdapter(base_url="http://user:PLANTED-password@" + nanomuse.base[len("http://"):], token="wrong")._get("/api/threads")
    assert "PLANTED" not in str(refused.value) and "HTTP 401" in str(refused.value)

    class Raising(HermesAdapter):
        def health(self):
            raise RuntimeError(f"cannot read {self.base}/health")
    server = build_server(Raising(base_url="http://" + extra.format(closed)))
    doc = json.loads(server._tool_manager.get_tool("health").fn())
    assert doc["detail"] == f"RuntimeError: cannot read http://127.0.0.1:{closed}/health"

    # a job's step and events: Hermes refuses the run's event stream, and the job goes on by polling
    import httpx

    def refusing_events(request):
        if request.url.path.endswith("/v1/runs"):
            return httpx.Response(200, json={"run_id": "r1"})
        if request.url.path.endswith("/events"):
            return httpx.Response(401, json={"error": "no"})
        return httpx.Response(200, json={"status": "failed", "error": "it stopped"})
    written = "http://user:PLANTED-password@127.0.0.1:8642/PLANTED-path"
    adapter = HermesAdapter(base_url=written, api_key=KEY, timeout_s=5, poll_s=0.05,
                            client=httpx.Client(transport=httpx.MockTransport(refusing_events)))
    job = Job("hermes", "a task")
    adapter.run(job)
    snapshot = json.dumps(job.snapshot())
    assert "PLANTED" not in snapshot and "user:" not in snapshot, snapshot
    assert "event stream closed: Hermes refused GET /v1/runs/r1/events: HTTP 401" in snapshot and job.state == "failed"

    class FailingStop(httpx.BaseTransport):
        def handle_request(self, request):
            raise httpx.ConnectError(f"cannot reach {request.url}")
    stopper = HermesAdapter(base_url=written, api_key=KEY,
                            client=httpx.Client(transport=FailingStop()))
    job = Job("hermes", "a task")
    job.handle["run_id"] = "r2"
    with pytest.raises(httpx.ConnectError):
        stopper.stop(job)
    assert "PLANTED" not in json.dumps(job.snapshot()) and "stop failed: cannot reach http://127.0.0.1:8642/v1" in json.dumps(job.snapshot())


def test_nanomuse_token_file_is_read_lazily(nanomuse, tmp_path, monkeypatch):
    token_file = tmp_path / "server_token"                 # does not exist yet: the server writes it on its first start
    monkeypatch.delenv("NANOMUSE_TOKEN", raising=False)
    monkeypatch.setenv("NANOMUSE_TOKEN_FILE", str(token_file))
    adapter = NanomuseAdapter(base_url=nanomuse.base)
    assert adapter.health()["reason"] == "unauthorized"
    token_file.write_text(KEY + "\n", encoding="utf-8")
    assert adapter.health()["ok"] is True


def test_nanomuse_stop(nanomuse):
    adapter = NanomuseAdapter(base_url=nanomuse.base, token=KEY, timeout_s=20, poll_s=0.1)
    job = JobStore().start(adapter, "SLOW: keep going")
    assert wait_for(lambda: job.handle.get("thread_id"))
    assert adapter.stop(job) == "stopped"
    assert job.state == "stopped"


# ───────────────────────────── MCP stdio round trip ─────────────────────────────

def test_mcp_stdio_roundtrip(hermes):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = {**os.environ, "HERMES_URL": hermes.base, "HERMES_API_KEY": KEY, "PYTHONIOENCODING": "utf-8"}
    params = StdioServerParameters(command=sys.executable, args=["-m", "openamika_agents", "hermes", "--settle", "0.2"],
                                   env=env, cwd=str(BRIDGE))

    async def scenario():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = {t.name: t for t in (await session.list_tools()).tools}
                assert set(tools) == {"ask", "status", "answer", "stop", "health"}
                assert "hermes" in (tools["ask"].description or "")
                health = json.loads((await session.call_tool("health", {})).content[0].text)
                assert health["ok"] is True and health["agent"] == "hermes" and health["reason"] == "ok"
                result = await session.call_tool("ask", {"task": "What is 2+2?"})
                doc = json.loads(result.content[0].text)
                job = doc["job"]
                for _ in range(80):
                    status = json.loads((await session.call_tool("status", {"job": job, "cursor": 0})).content[0].text)
                    if status["state"] in ("done", "failed"):
                        break
                    await asyncio.sleep(0.1)
                assert status["state"] == "done" and status["result"] == "The answer is 4"
                listing = json.loads((await session.call_tool("status", {})).content[0].text)
                assert listing["jobs"][0]["job"] == job
                unknown = json.loads((await session.call_tool("stop", {"job": "nope"})).content[0].text)
                assert "error" in unknown

    asyncio.run(scenario())


def test_job_store_keeps_recent_terminal_jobs():
    class Instant:
        name = "x"

        def run(self, job):
            job.set_state("done", result="ok")

    store = JobStore(keep=2)
    jobs = [store.start(Instant(), f"t{i}") for i in range(3)]
    assert wait_for(lambda: all(j.terminal for j in jobs))
    assert store.get(jobs[0].id) is None and store.get(jobs[2].id) is jobs[2]
    assert Job("x", "t").snapshot()["state"] == "running"
