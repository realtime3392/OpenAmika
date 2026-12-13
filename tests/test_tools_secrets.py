"""The helpers' keys stay in the brain (brain/f_tools.py: _public_config, _restore_secrets, _hider).

GET /api/build_f/tools hands the Tools page tools.json with each value that is or may be a key replaced by
__OPENAMIKA_KEEP_SECRET__: every header; an env or autostart env value whose name says key, token, secret, password,
auth… or whose value looks like a key; env written as a list or a string; anything under such a name elsewhere in a
server's entry; any top-level field OpenAmika does not read. The other env values (an address, instructions, a session
name) show as they are. POST /api/build_f/tools/config puts the saved value back wherever that placeholder returns (the
same place in the file). Saving the page unchanged writes what saving the file itself would, a value typed over the
placeholder replaces it, and a placeholder with nothing saved behind it (a renamed server, a copied key, a header whose
URL changed) is refused. No other part of a Tools answer carries a hidden value. Offline: tools.json in a temp
folder, nothing connected or started.
"""
from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "brain") not in sys.path:
    sys.path.insert(0, str(ROOT / "brain"))

import f_tools  # noqa: E402
import iot_disclaimer  # noqa: E402

KEEP = "__OPENAMIKA_KEEP_SECRET__"
SAVED = {
    "enabled": True, "clerk_role": "surface", "limits": {"max_calls_per_turn": 3},
    "mcpServers": {
        "hermes": {"enabled": False, "command": "python", "args": ["-m", "openamika_agents", "hermes"],
                   "cwd": "../servers/openamika-agents",
                   "env": {"HERMES_URL": "http://127.0.0.1:8642", "HERMES_API_KEY": "hermes-key-1234567890"},
                   "kind": "agent",
                   "autostart": {"command": "%LOCALAPPDATA%/hermes/bin/hermes.exe", "args": ["gateway"],
                                 "cwd": "%LOCALAPPDATA%/hermes", "env": {"HERMES_GATEWAY_TOKEN": "autostart-token-4567"}},
                   "persona_note": "你电脑上的小帮手"},
        "home-assistant": {"enabled": False, "url": "http://homeassistant.local:8123/mcp_server/sse",
                           "headers": {"Authorization": "Bearer ha-token-abcdef"}},
        "nanomuse": {"enabled": False, "command": "python", "args": ["-m", "openamika_agents", "nanomuse"],
                     "kind": "agent", "autostart": "C:/Nanomuse/venv/Scripts/nanomuse.exe serve"},
    },
}
SECRETS = ("hermes-key-1234567890", "autostart-token-4567", "ha-token-abcdef")


class QuietHub:
    """Stands in for f_tools.HUB: nothing is connected, discovered or started."""

    def __init__(self):
        self.status, self.tools = {}, {}

    def disconnect(self, name):
        self.status.pop(name, None)


@pytest.fixture
def page(tmp_path, monkeypatch):
    """The brain's tool routes on a Flask test app, with SAVED as config/tools.json in a temp folder."""
    from flask import Flask, jsonify, request
    path = tmp_path / "tools.json"
    monkeypatch.setattr(f_tools, "CONFIG_PATH", path)
    monkeypatch.setattr(f_tools, "_cfg_sig", None)
    monkeypatch.setattr(f_tools, "_cfg_cache", None)
    monkeypatch.setattr(f_tools, "_ensure_health_thread", lambda: None)
    monkeypatch.setattr(f_tools, "_kick_health", lambda: None)
    monkeypatch.setattr(f_tools, "_g", {})
    monkeypatch.setattr(f_tools, "HUB", QuietHub())
    monkeypatch.delenv(iot_disclaimer.ENV_VAR, raising=False)
    path.write_text(json.dumps(SAVED), "utf-8")
    app = Flask("tools-secrets-under-test")
    f_tools.install_tools({"app": app, "request": request, "jsonify": jsonify})
    client = app.test_client()

    class Page:
        disk = staticmethod(lambda: json.loads(path.read_text("utf-8")))

        @staticmethod
        def write(doc):
            """tools.json written by hand (the brain reads it again on its next look)."""
            path.write_text(json.dumps(doc, ensure_ascii=False), "utf-8")
            f_tools._cfg_sig = None

        @staticmethod
        def get():
            response = client.get("/api/build_f/tools")
            assert response.status_code == 200
            return response

        @staticmethod
        def save(config):
            return client.post("/api/build_f/tools/config", json={"config": config},
                               headers={"X-Build-F-Action": "tools-config"})

        @staticmethod
        def test(server):
            return client.post("/api/build_f/tools/test", json={"server": server},
                               headers={"X-Build-F-Action": "tools-test"})

        @staticmethod
        def post(route, body, action):
            """A click on the page: one of the brain's POST routes, as the gateway sends it."""
            return client.post(route, json=body, headers={"X-Build-F-Action": action})
    return Page


def test_the_page_gets_the_names_but_no_secret_value(page):
    response = page.get()
    body = response.get_data(as_text=True)
    assert not [secret for secret in SECRETS if secret in body]
    config = response.get_json()["config"]
    hermes, assistant = config["mcpServers"]["hermes"], config["mcpServers"]["home-assistant"]
    assert hermes["env"] == {"HERMES_URL": "http://127.0.0.1:8642", "HERMES_API_KEY": KEEP}     # an address shows
    assert hermes["autostart"]["env"] == {"HERMES_GATEWAY_TOKEN": KEEP}
    assert assistant["headers"] == {"Authorization": KEEP}
    # everything else is as saved: the raw editor and the cards still edit the real document
    for name, saved in SAVED["mcpServers"].items():
        shown = config["mcpServers"][name]
        for key in set(saved) - {"env", "headers", "autostart"}:
            assert shown[key] == saved[key], (name, key)
    assert {k: v for k, v in hermes["autostart"].items() if k != "env"} == \
        {k: v for k, v in SAVED["mcpServers"]["hermes"]["autostart"].items() if k != "env"}
    assert config["mcpServers"]["nanomuse"]["autostart"] == SAVED["mcpServers"]["nanomuse"]["autostart"]
    assert "env" not in response.get_json()["servers"]["hermes"]["autostart"]        # the cards' own view
    assert page.disk() == SAVED                                                        # reading changes nothing


def test_saving_the_page_unchanged_keeps_every_key(page):
    f_tools.CONFIG_PATH.chmod(0o644)                         # as a umask leaves it
    shown = page.get().get_json()["config"]
    response = page.save(shown)
    assert response.status_code == 200
    assert page.disk() == SAVED
    if f_tools.os.name != "nt":                              # the helpers' keys: only her user may read them
        assert f_tools.CONFIG_PATH.stat().st_mode & 0o777 == 0o600
    body = response.get_data(as_text=True)                  # the answer to a save is masked the same way
    assert not [secret for secret in SECRETS if secret in body] and KEEP in body
    # the page's usual edits (a switch, a policy, a note) leave the keys alone too
    edited = copy.deepcopy(shown)
    edited["mcpServers"]["hermes"]["persona_note"] = "新的说明"
    edited["mcpServers"]["home-assistant"]["tools"] = {"list_lights": "auto"}
    assert page.save(edited).status_code == 200
    disk = page.disk()
    assert disk["mcpServers"]["hermes"]["env"] == SAVED["mcpServers"]["hermes"]["env"]
    assert disk["mcpServers"]["hermes"]["autostart"]["env"] == SAVED["mcpServers"]["hermes"]["autostart"]["env"]
    assert disk["mcpServers"]["home-assistant"]["headers"] == SAVED["mcpServers"]["home-assistant"]["headers"]
    assert disk["mcpServers"]["hermes"]["persona_note"] == "新的说明"


def test_a_value_typed_over_the_placeholder_replaces_it(page):
    config = page.get().get_json()["config"]
    config["mcpServers"]["hermes"]["env"]["HERMES_API_KEY"] = "a-new-hermes-key"
    config["mcpServers"]["hermes"]["autostart"]["env"]["EXTRA"] = "typed-here"
    config["mcpServers"]["home-assistant"]["headers"]["Authorization"] = "Bearer a-new-token"
    del config["mcpServers"]["hermes"]["env"]["HERMES_URL"]                  # a key taken out is dropped
    assert page.save(config).status_code == 200
    disk = page.disk()["mcpServers"]
    assert disk["hermes"]["env"] == {"HERMES_API_KEY": "a-new-hermes-key"}
    assert disk["hermes"]["autostart"]["env"] == {"HERMES_GATEWAY_TOKEN": "autostart-token-4567", "EXTRA": "typed-here"}
    assert disk["home-assistant"]["headers"] == {"Authorization": "Bearer a-new-token"}


def test_a_placeholder_with_nothing_saved_behind_it_is_refused(page):
    shown = page.get().get_json()["config"]
    renamed = copy.deepcopy(shown)
    renamed["mcpServers"]["hermes2"] = renamed["mcpServers"].pop("hermes")
    new_key = copy.deepcopy(shown)
    new_key["mcpServers"]["hermes"]["env"]["OTHER_KEY"] = KEEP
    new_autostart_key = copy.deepcopy(shown)
    new_autostart_key["mcpServers"]["hermes"]["autostart"]["env"]["OTHER_TOKEN"] = KEEP
    copied_header = copy.deepcopy(shown)
    copied_header["mcpServers"]["lights"] = {"url": "http://homeassistant.local:8123/mcp_server/sse",
                                             "headers": {"Authorization": KEEP}, "enabled": False}
    # (a renamed server's error names the first of its kept values, the page's JSON being in key order)
    for config, where in ((renamed, "hermes2 autostart env HERMES_GATEWAY_TOKEN"), (new_key, "hermes env OTHER_KEY"),
                          (new_autostart_key, "hermes autostart env OTHER_TOKEN"), (copied_header, "lights headers Authorization")):
        response = page.save(config)
        assert response.status_code == 400, where
        error = response.get_json()["error"]
        assert error.startswith(where) and "no saved value" in error and KEEP in error, error
    assert page.disk() == SAVED                                              # nothing written


def test_a_saved_header_is_kept_only_for_its_url(page):
    config = page.get().get_json()["config"]
    config["mcpServers"]["home-assistant"]["url"] = "https://elsewhere.example/mcp"
    response = page.save(config)
    assert response.status_code == 400 and "URL changed" in response.get_json()["error"]
    assert page.disk() == SAVED
    config["mcpServers"]["home-assistant"]["headers"]["Authorization"] = "Bearer typed-for-the-new-url"
    assert page.save(config).status_code == 200
    saved = page.disk()["mcpServers"]["home-assistant"]
    assert saved["url"] == "https://elsewhere.example/mcp" and saved["headers"] == {"Authorization": "Bearer typed-for-the-new-url"}


def test_a_changed_command_keeps_its_env(page):
    """env goes to a program on this PC: moving the program keeps its keys (a header's URL is another matter)."""
    config = page.get().get_json()["config"]
    config["mcpServers"]["hermes"]["command"] = "C:/Python311/python.exe"
    config["mcpServers"]["hermes"]["autostart"]["command"] = "D:/hermes/bin/hermes.exe"
    assert page.save(config).status_code == 200
    disk = page.disk()["mcpServers"]["hermes"]
    assert disk["env"] == SAVED["mcpServers"]["hermes"]["env"]
    assert disk["autostart"]["env"] == SAVED["mcpServers"]["hermes"]["autostart"]["env"]


def test_the_tools_page_explains_the_placeholder():
    assert f_tools._KEEP_SECRET == KEEP
    note = (ROOT / "ui" / "tools.html").read_text(encoding="utf-8")                 # the note under the raw editor
    assert KEEP in note and "every header" in note and "args or a URL shows here as it is" in note
    docs = (ROOT / "docs" / "TOOLS.md").read_text(encoding="utf-8")
    assert KEEP in docs and "keep keys in `env` or" in docs


# ───────────────────────────── tools.json written by hand ─────────────────────────────

# Every value with PLANTED in it must reach the page as the placeholder, every other one as it is.
HAND = {
    "enabled": True, "clerk_role": "surface", "limits": {"max_calls_per_turn": 3, "api_key": "PLANTED-limits-key"},
    "mcpServers": {
        "hermes": {
            "enabled": False, "command": "python", "args": ["-m", "openamika_agents", "hermes", "--note", "an-arg"],
            "cwd": "../servers/openamika-agents", "kind": "agent", "persona_note": "你电脑上的小帮手",
            "env": {
                "HERMES_URL": "http://127.0.0.1:8642",                                   # what the owner reads again
                "HERMES_INSTRUCTIONS": "You are working for Amika, an AI companion. Keep answers short.",
                "HERMES_SESSION": "openamika", "HERMES_SURFACE_BROWSER": "0", "HERMES_MODEL": "z-ai/glm-5",
                "COUNT": 5,
                "HERMES_API_KEY": "PLANTED-name-key",                                    # its name says so
                "X-Session-Token": "PLANTED-name-token", "apiKey": "PLANTED-name-camel",
                "DB_PASSWORD": "PLANTED-name-password", "client_secret": "PLANTED-name-secret",
                "MIRROR": "https://user:PLANTED-url-userinfo@mirror.example/",            # its value says so
                "CALLBACK": "https://hooks.example/notify?sig=PLANTED-url-query",
                "SOMETHING": "PLANTEDxRUNxOFxTWENTYxFOURxCHARS",
                "MODEL_KEYLESS": "sk-or-v1-PLANTEDabcdef0123456789",
                "NOTE": "send Bearer PLANTEDbearer123 along",
                "HA_LLAT": "eyJhbGciOiJIUzI1NiJ9.eyJQTEFOVEVEIjoxfQ.PLANTED-jwt-signature-part",
                "API_KEYS": "PLANTED-plural,second", "ACCESSTOKEN": "PLANTED-joined",
            },
            "autostart": {"command": "%LOCALAPPDATA%/hermes/bin/hermes.exe", "args": ["gateway"],
                          "env": {"API_SERVER_KEY": "PLANTED-autostart-key", "HERMES_HOME": "C:/Users/me/hermes"},
                          "headers": {"X-Any": "PLANTED-autostart-header"}},
            "Env": {"API_KEY": "PLANTED-Env-key", "MODE": "PLANTED-Env-mode"},           # shapes OpenAmika does not read
            "ENV": {"TOKEN": "PLANTED-ENV-token"},
            "api_key": "PLANTED-entry-field",
            "auth": {"user": "PLANTED-auth-user", "pass": "PLANTED-auth-pass"},
            "tools": {"get_token": "auto", "read_secret": "confirm",                      # policies are never hidden
                      "not_a_policy": "PLANTED-tools-value"},                              # anything else is
        },
        "listenv": {"enabled": False, "command": "x", "env": ["API_KEY=PLANTED-list-key", "MODE=PLANTED-list-mode"]},
        "strenv": {"enabled": False, "command": "x", "env": "API_KEY=PLANTED-string-env"},
        "remote": {"enabled": False, "url": "https://mcp.example/sse?id=written-in-the-url",
                   "headers": {"Authorization": "Bearer PLANTED-header-auth", "X-Plain": "PLANTED-header-plain"},
                   "requestInit": {"headers": {"Authorization": "Bearer PLANTED-requestinit"}}},
    },
    "inputs": [{"id": "PLANTED-inputs-id", "value": "PLANTED-inputs-value"}],                # fields OpenAmika does not read
    "servers": {"vscode-style": {"env": {"API_KEY": "PLANTED-top-servers"}}},
}


def leaves(node, path=()):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from leaves(value, path + (key,))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from leaves(value, path + (index,))
    else:
        yield path, node


def planted(text):
    return sorted(set(re.findall(r"PLANTED[\w-]*", text)))


def test_which_names_and_values_count_as_secret():
    for name in ("HERMES_API_KEY", "X-Api-Key", "apiKey", "Authorization", "HTTPAuth", "client_secret", "DB_PASS",
                 "NANOMUSE_TOKEN_FILE", "api.key", "Cookie", "BEARER", "x-credentials",
                 "API_KEYS", "TOKENS", "MAX_TOKENS", "PASSWORDS", "SESSION_COOKIES", "ACCESSTOKEN", "PRIVATEKEY",
                 "SECRETKEY", "MYPASSWORD", "clientsecret", "OPENAI_APIKEYS"):
        assert f_tools._name_says_secret(name), name
    for name in ("HERMES_URL", "HERMES_SESSION", "HERMES_INSTRUCTIONS", "HERMES_SURFACE_BROWSER", "HOTKEY",
                 "keyboard", "monkey", "authorName", "passthrough", "OAUTH_CLIENT_ID", "BYPASS", ""):
        assert not f_tools._name_says_secret(name), name
    for value in ("https://user:pw@host/", "https://host/?token=1", "https://host/#access_token=1",
                  "see https://maps.example/?q=1 first", "sk-or-v1-abcdefabcdefabcdef12", "hf_abcdefghijklmnopq",
                  "Bearer abcdefgh", "basic dXNlcjpwYXNz", "abcdefghijklmnopqrstuvwx", "  abcdefghijklmnopqrstuvwx  ",
                  # a bot token's shape, written in pieces so that no scanner takes the sample for a real one
                  "MTIzNDU2Nzg5MDEyMzQ1Njc4" + ".GhIjKl." + "abcdefghijklmnopqrstuvwxyz01234",
                  "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
                  "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlLXBhcnQ"):           # a JSON Web Token
        assert f_tools._looks_secret(value), value
    for value in ("http://127.0.0.1:8642", "https://host/path/", "openamika", "z-ai/glm-5", "0", "",
                  "You are working for Amika, an AI companion.", "abcdefghijklmnopqrstuvw",
                  "C:/Users/me/AppData/Local/hermes", "%LOCALAPPDATA%\\hermes\\bin\\hermes.exe gateway",
                  "homeassistant.local.example.org"):
        assert not f_tools._looks_secret(value), value


def test_a_hand_written_config_shows_nothing_planted(page):
    page.write(HAND)
    response = page.get()
    assert planted(response.get_data(as_text=True)) == []
    shown = response.get_json()["config"]
    expected = dict(leaves(HAND))
    got = dict(leaves(shown))
    assert set(got) == set(expected)                 # the same document, names and all: only values are hidden
    for path, value in expected.items():
        if isinstance(value, str) and "PLANTED" in value:
            assert got[path] == KEEP, path
        else:
            assert got[path] == value, path
    # what docs/TOOLS.md promises the owner can read again
    env = shown["mcpServers"]["hermes"]["env"]
    assert env["HERMES_URL"] == "http://127.0.0.1:8642" and env["HERMES_SESSION"] == "openamika"
    assert env["HERMES_INSTRUCTIONS"].startswith("You are working for Amika")
    assert shown["mcpServers"]["remote"]["url"] == HAND["mcpServers"]["remote"]["url"]     # an address shows, as said
    assert page.disk() == HAND


def test_saving_a_hand_written_config_unchanged_writes_what_the_file_itself_would(page):
    page.write(HAND)
    assert page.save(copy.deepcopy(HAND)).status_code == 200        # the file as it is, every value typed out
    as_typed = page.disk()
    page.write(HAND)
    response = page.save(page.get().get_json()["config"])          # what the page holds, placeholders and all
    assert response.status_code == 200 and planted(response.get_data(as_text=True)) == []
    assert page.disk() == as_typed
    # and once more from the save's own answer, as the page does after a save
    assert page.save(response.get_json()["config"]).status_code == 200 and page.disk() == as_typed
    hermes = as_typed["mcpServers"]["hermes"]
    assert hermes["env"]["HERMES_API_KEY"] == "PLANTED-name-key" and hermes["env"]["MIRROR"].startswith("https://user:")
    assert hermes["env"]["COUNT"] == "5" and hermes["autostart"]["env"]["API_SERVER_KEY"] == "PLANTED-autostart-key"
    assert hermes["tools"] == {"get_token": "auto", "read_secret": "confirm"}
    assert as_typed["mcpServers"]["remote"]["headers"] == HAND["mcpServers"]["remote"]["headers"]
    # the shapes OpenAmika does not read are not written, as before
    assert not {"Env", "ENV", "api_key", "auth"} & set(hermes) and "env" not in as_typed["mcpServers"]["listenv"]
    assert "requestInit" not in as_typed["mcpServers"]["remote"] and not {"inputs", "servers"} & set(as_typed)


def test_a_value_typed_over_a_placeholder_anywhere_replaces_only_that_value(page):
    page.write(HAND)
    shown = page.get().get_json()["config"]
    edited = copy.deepcopy(shown)
    edited["mcpServers"]["hermes"]["env"]["MIRROR"] = "https://mirror.example/"
    edited["mcpServers"]["hermes"]["env"]["HERMES_URL"] = "http://127.0.0.1:9000"
    edited["mcpServers"]["remote"]["headers"]["X-Plain"] = "typed-header"
    assert page.save(edited).status_code == 200
    hermes, remote = page.disk()["mcpServers"]["hermes"], page.disk()["mcpServers"]["remote"]
    assert hermes["env"]["MIRROR"] == "https://mirror.example/" and hermes["env"]["HERMES_URL"] == "http://127.0.0.1:9000"
    assert hermes["env"]["HERMES_API_KEY"] == "PLANTED-name-key" and hermes["env"]["CALLBACK"].endswith("PLANTED-url-query")
    assert remote["headers"] == {"Authorization": "Bearer PLANTED-header-auth", "X-Plain": "typed-header"}


def test_a_placeholder_where_nothing_is_saved_is_refused_in_any_shape(page):
    page.write(HAND)
    shown = page.get().get_json()["config"]
    cases = (
        (lambda c: c["mcpServers"]["hermes"]["Env"].__setitem__("NEW_KEY", KEEP), "hermes Env NEW_KEY"),
        (lambda c: c["mcpServers"]["listenv"]["env"].append(KEEP), "listenv env 2"),
        (lambda c: c["mcpServers"]["strenv"].__setitem__("env", {"API_KEY": KEEP}), "strenv env API_KEY"),
        (lambda c: c["mcpServers"]["remote"].__setitem__("token", KEEP), "remote token"),
        (lambda c: c["mcpServers"].__setitem__("copy", copy.deepcopy(c["mcpServers"]["remote"])), "copy headers"),
    )
    for mutate, where in cases:
        config = copy.deepcopy(shown)
        mutate(config)
        response = page.save(config)
        assert response.status_code == 400, where
        error = response.get_json()["error"]
        assert error.startswith(where) and "no saved value" in error, error
    changed_url = copy.deepcopy(shown)                         # a header is kept only for the URL it was saved with
    changed_url["mcpServers"]["remote"]["url"] = "https://elsewhere.example/sse"
    response = page.save(changed_url)
    assert response.status_code == 400 and "URL changed" in response.get_json()["error"]
    assert page.disk() == HAND


def test_a_document_read_before_a_save_can_be_saved_again(page):
    """The example file's "_readme" is a field OpenAmika does not read: a save drops it. The copy of the document that a
    page read before that save still has it, hidden, and is saved again all the same (it was refused: nothing is
    saved behind that placeholder any more)."""
    page.write({**SAVED, "_readme": "what each part of this file is for"})
    shown = page.get().get_json()["config"]
    assert shown["_readme"] == KEEP
    assert page.save(shown).status_code == 200
    assert page.disk() == SAVED                                # the field is gone, every key is kept
    assert page.save(shown).status_code == 200                 # the same document once more
    assert page.disk() == SAVED
    assert page.save({**shown, "extra": KEEP}).status_code == 200      # and any other field that is not read
    assert page.disk() == SAVED


def test_no_other_part_of_a_tools_answer_carries_a_hidden_value(page, monkeypatch):
    """A helper may repeat its own key or address in an error: the health, the errors, the log and the dialogue show
    "(hidden)" in its place, and the Test button's answer too."""
    from collections import deque
    page.write(HAND)
    monkeypatch.setattr(f_tools, "_HEALTH", {"hermes": {
        "ok": False, "reason": "unauthorized", "version": None, "at": 0,
        "detail": "PLANTED-name-key was refused by https://user:PLANTED-url-userinfo@mirror.example/"}})
    f_tools.HUB.status["remote"] = {"connected": False, "error": "401 with Bearer PLANTED-header-auth", "at": 0}
    f_tools.HUB.tools["hermes"] = [{"name": "ask", "description": "asks with PLANTED-name-password"}]
    monkeypatch.setattr(f_tools, "_LOG", deque([{"ts": 0, "server": "hermes", "tool": "ask", "ok": False,
                                                 "result": "echo PLANTED-autostart-key"},
                                                {"ts": 0, "server": "remote", "tool": "t", "ok": False,
                                                 "result": "token PLANTED-header-auth was refused"}]))
    monkeypatch.setattr(f_tools, "_DIALOGUE", deque([{"ts": 0, "who": "hermes", "kind": "error",
                                                      "text": "my key is PLANTEDxRUNxOFxTWENTYxFOURxCHARS"}]))
    response = page.get()
    body = response.get_data(as_text=True)
    assert planted(body) == [] and body.count("(hidden)") >= 7
    payload = response.get_json()
    assert payload["servers"]["hermes"]["health"]["detail"] == "(hidden) was refused by (hidden)"
    assert payload["servers"]["remote"]["error"] == "401 with (hidden)"        # the header's whole value
    assert payload["log"][-1]["result"] == "token (hidden) was refused"        # and its token without the scheme
    assert payload["servers"]["hermes"]["tools"][0]["description"] == "asks with (hidden)"
    # the page's own fields say what the config says: the limits with their placeholders, and only real policies
    assert payload["limits"] == {"max_calls_per_turn": 3, "api_key": KEEP} == payload["config"]["limits"]
    assert payload["servers"]["hermes"]["policies"] == {"get_token": "auto", "read_secret": "confirm"}
    assert payload["clerk_role"] == "surface"
    # what the page sends back is never rewritten: the start command and the note come as saved
    assert payload["servers"]["hermes"]["autostart"]["command"] == "%LOCALAPPDATA%/hermes/bin/hermes.exe"
    assert payload["servers"]["hermes"]["persona_note"] == "你电脑上的小帮手"

    def refuse(name, cfg):
        raise RuntimeError(f"{name} answered 401 for PLANTED-name-key")
    monkeypatch.setattr(f_tools.HUB, "connect", refuse, raising=False)
    tested = page.test("hermes")
    assert tested.status_code == 502 and tested.get_json()["error"] == "hermes answered 401 for (hidden)"


def test_the_answers_to_a_click_carry_no_hidden_value(page, monkeypatch):
    """Stop or answer a job, approve a job or a parked call, a smart-home switch or pairing: what a helper says back
    goes through the same scrub as the Tools page's GET."""
    page.write(HAND)
    job = {"server": "hermes", "job": "j1", "task": "a task", "state": "running", "turn_id": "", "step": None,
           "error": "PLANTED-name-key rejected", "started": 1, "updated": 1, "pending": None, "result": None}
    monkeypatch.setattr(f_tools, "_JOBS", {"j1": job})
    monkeypatch.setattr(f_tools, "_job_control",
                        lambda job, op, arguments, turn_id, quote="": ("stopped; it said PLANTED-name-key", True))
    monkeypatch.setattr(f_tools, "_relay", lambda *args, **kwargs: None)
    answers = [page.post("/api/build_f/tools/job", {"server": "hermes", "job": "j1", "action": "stop"}, "tools-job"),
               page.post("/api/build_f/tools/approve", {"server": "hermes", "job": "j1"}, "tools-approve")]
    for answer in answers:
        assert answer.get_json() == {"ok": True, "result": "stopped; it said (hidden)", "job": {**job, "error": "(hidden) rejected"}}
    monkeypatch.setattr(f_tools.HUB, "ensure_connected", lambda name, cfg: [], raising=False)
    calls = iter([("done, logged in with PLANTED-autostart-key", False), RuntimeError("hermes died printing PLANTED-name-key")])

    def call(name, tool, arguments, timeout):
        result = next(calls)
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(f_tools.HUB, "call", call, raising=False)
    for pid in ("p1", "p2"):
        f_tools._PENDING[pid] = {"id": pid, "server": "hermes", "tool": "ask", "arguments": {}, "ts": 0, "turn_id": ""}
    try:
        approved = page.post("/api/build_f/tools/approve", {"id": "p1"}, "tools-approve")
        assert approved.status_code == 200 and approved.get_json()["result"] == "done, logged in with (hidden)"
        failed = page.post("/api/build_f/tools/approve", {"id": "p2"}, "tools-approve")
        assert failed.status_code == 502 and failed.get_json()["error"] == "hermes died printing (hidden)"
    finally:
        f_tools._PENDING.clear()

    # the Smart home panel's switch and pairing, the statement taken as accepted
    doc = copy.deepcopy(HAND)
    doc["mcpServers"]["iot"] = {"enabled": True, "command": "python", "args": ["-m", "openamika_iot"]}
    page.write(doc)
    monkeypatch.setattr(f_tools, "iot_held", lambda *args, **kwargs: False)
    monkeypatch.setattr(f_tools, "refresh_iot_snapshot", lambda *args, **kwargs: None)
    replies = {"set_state": '{"ok": true, "feedback": "lamp on, broker said PLANTED-name-key"}',
               "permit_join": '{"ok": true, "note": "PLANTED-autostart-key"}', "discovery": '{"active": true}'}
    monkeypatch.setattr(f_tools.HUB, "call", lambda name, tool, arguments, timeout: (replies[tool], False), raising=False)
    switched = page.post("/api/build_f/iot/device", {"device": "lamp", "action": "on"}, "iot-device")
    assert switched.get_json()["result"] == {"ok": True, "feedback": "lamp on, broker said (hidden)"}
    paired = page.post("/api/build_f/iot/pairing", {"enable": True}, "iot-pairing")
    assert paired.get_json()["result"] == {"ok": True, "note": "(hidden)"}
    replies["set_state"] = "not json: PLANTED-name-key"
    refused = page.post("/api/build_f/iot/device", {"device": "lamp", "action": "on"}, "iot-device")
    assert refused.status_code == 502 and planted(refused.get_data(as_text=True)) == [], refused.get_json()


def test_odd_entries_are_hidden_whole():
    found = []
    public = f_tools._public_config({"mcpServers": {"odd": "PLANTED-entry", "list": ["PLANTED-a", 3]},
                                     "version": 2, "limits": {"api_key": "PLANTED-limit"}}, found)
    assert public == {"mcpServers": {"odd": KEEP, "list": [KEEP, KEEP]}, "version": KEEP, "limits": {"api_key": KEEP}}
    assert sorted(map(str, found)) == ["2", "3", "PLANTED-a", "PLANTED-entry", "PLANTED-limit"]
