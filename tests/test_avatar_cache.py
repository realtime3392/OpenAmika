"""Exercise the actual avatar routes without importing the GPU/speech stack."""
import ast
import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import pytest
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.testclient import TestClient

from avatar_cache import (AVATAR_MEDIA_TYPES, DROPPED_FILE_HEADERS, SFX_MEDIA_TYPES, FolderFiles, TypedFiles,
                          asset_response, model_response, plain_relative_path, versioned_reference)

ROOT = Path(__file__).resolve().parents[1]
SANDBOX = "default-src 'none'; sandbox"


def avatar_app(models_dir, static_dir=None):
    source = (ROOT / "speech/api.py").read_text(encoding="utf-8")
    wanted = {"_avatar_dir", "_avatar_document", "avatar_file", "_avatar_motion_entries", "avatar_motions",
              "_revalidate_page_assets"}
    namespace = dict(Path=Path, json=json, asyncio=asyncio, Request=Request, HTTPException=HTTPException,
                     logger=logging.getLogger(__name__), AVATAR_MODELS_DIR=models_dir, quote=quote,
                     asset_response=asset_response, model_response=model_response,
                     versioned_reference=versioned_reference, AVATAR_MEDIA_TYPES=AVATAR_MEDIA_TYPES,
                     DROPPED_FILE_HEADERS=DROPPED_FILE_HEADERS, plain_relative_path=plain_relative_path)
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in wanted:
            exec(ast.get_source_segment(source, node), namespace)

    async def file(request):
        return await namespace["avatar_file"](**request.path_params, request=request)

    async def motions(request):
        from starlette.responses import JSONResponse
        return JSONResponse(await namespace["avatar_motions"](**request.path_params))

    routes = [Route("/avatar_models/{model_id}/{file_path:path}", file),
              Route("/api/avatar/models/{model_id}/motions", motions)]
    if static_dir is not None:                    # speech/api.py's /static mount
        routes.append(Mount("/static", TypedFiles(directory=str(static_dir), media_types=SFX_MEDIA_TYPES)))
    return Starlette(routes=routes,
                     middleware=[Middleware(BaseHTTPMiddleware, dispatch=namespace["_revalidate_page_assets"])])


@pytest.fixture
def assets(tmp_path):
    model = tmp_path / "Model"
    model.mkdir()
    for name, content in {"body.moc3": b"model", "texture.png": b"texture", "idle.motion3.json": b"{}",
                          "smile.exp3.json": b"{}", "sound.wav": b"sound"}.items():
        (model / name).write_bytes(content)
    (model / "avatar.model3.json").write_text(json.dumps({"FileReferences": {
        "Moc": "body.moc3", "Textures": ["texture.png?quality=full#image"],
        "Motions": {"Idle": [{"File": "idle.motion3.json", "Sound": "sound.wav"}]}}}), encoding="utf-8")
    with TestClient(avatar_app(tmp_path)) as client:
        yield model, client


def manifest(client, headers=None):
    return client.get("/avatar_models/Model/avatar.model3.json", headers=headers)


def test_unchanged_assets_revalidate_without_sending_the_file(assets):
    _, client = assets
    url = "/avatar_models/Model/body.moc3"
    first = client.get(url)
    assert first.status_code == 200 and first.content == b"model"
    assert first.headers["cache-control"] == "private, no-cache"
    for headers in [{"If-None-Match": first.headers["etag"]},
                    {"If-None-Match": '"old", W/' + first.headers["etag"]},
                    {"If-None-Match": "*"}, {"If-Modified-Since": first.headers["last-modified"]}]:
        response = client.get(url, headers=headers)
        assert response.status_code == 304 and response.content == b""
        assert response.headers["etag"] == first.headers["etag"]
        assert "content-length" not in response.headers
    # A nonmatching ETag must win over a matching modification date.
    assert client.get(url, headers={"If-None-Match": '"old"',
                                   "If-Modified-Since": first.headers["last-modified"]}).status_code == 200
    assert client.get(url, headers={"If-Modified-Since": "invalid"}).status_code == 200


def test_versioned_assets_are_immutable_and_only_changed_files_get_new_urls(assets):
    model, client = assets
    first = manifest(client)
    refs = first.json()["FileReferences"]
    texture_url = "/avatar_models/Model/" + refs["Textures"][0]
    moc_url = "/avatar_models/Model/" + refs["Moc"]
    for url in (texture_url, moc_url):
        assert client.get(url).headers["cache-control"] == "private, max-age=31536000, immutable"
    assert "quality=full" in texture_url and texture_url.endswith("#image")
    # A timestamp-only change does not force a new download.
    stat = (model / "texture.png").stat()
    os.utime(model / "texture.png", ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000))
    assert manifest(client).headers["etag"] == first.headers["etag"]
    # Edit bytes at the same size, within the same second: nanosecond metadata invalidates the hash cache.
    (model / "texture.png").write_bytes(b"changed")
    os.utime(model / "texture.png", ns=(stat.st_atime_ns, stat.st_mtime_ns + 20_000_000))
    changed = manifest(client, {"If-None-Match": first.headers["etag"]})
    assert changed.status_code == 200
    changed_refs = changed.json()["FileReferences"]
    assert changed_refs["Textures"][0] != refs["Textures"][0]
    assert changed_refs["Moc"] == refs["Moc"]
    assert client.get("/avatar_models/Model/" + changed_refs["Textures"][0]).content == b"changed"
    assert client.get(texture_url).headers["cache-control"] == "private, no-cache"
    assert client.get("/avatar_models/Model/body.moc3?v=arbitrary").headers["cache-control"] == "private, no-cache"


def test_manifest_and_motion_registry_stay_current(assets):
    model, client = assets
    first = manifest(client)
    unchanged = manifest(client, {"If-None-Match": first.headers["etag"]})
    assert unchanged.status_code == 304 and not unchanged.content
    assert first.headers["cache-control"] == "private, no-cache"
    refs = first.json()["FileReferences"]
    for reference in [refs["Motions"]["Idle"][0]["File"], refs["Motions"]["Idle"][0]["Sound"],
                      refs["Expressions"][0]["File"]]:
        assert "?v=" in reference
    registry = client.get("/api/avatar/models/Model/motions")
    assert registry.headers["cache-control"] == "private, no-cache"
    assert all("?v=" in entry["path"] for entry in registry.json())
    (model / "new.exp3.json").write_text("{}")
    assert manifest(client, {"If-None-Match": first.headers["etag"]}).status_code == 200


def test_head_ranges_missing_files_and_path_boundaries(assets):
    model, client = assets
    url = "/avatar_models/Model/body.moc3"
    head = client.head(url)
    assert head.status_code == 200 and not head.content and head.headers["content-length"] == "5"
    partial = client.get(url, headers={"Range": "bytes=1-3", "If-Range": head.headers["etag"]})
    assert partial.status_code == 206 and partial.content == b"ode"
    assert client.get(url, headers={"Range": "bytes=1-3", "If-Range": '"old"'}).content == b"model"
    missing = client.get("/avatar_models/Model/missing.png")
    assert missing.status_code == 404 and missing.headers["cache-control"] == "no-store"
    (model / "missing.png").write_bytes(b"restored")
    assert client.get("/avatar_models/Model/missing.png").content == b"restored"
    (model.parent / "private.txt").write_text("private")
    assert client.get("/avatar_models/Model/%2e%2e/private.txt").status_code == 403
    assert versioned_reference("../private.txt", model, model) == "../private.txt"
    assert versioned_reference("https://example.com/image.png", model, model) == "https://example.com/image.png"


def test_injected_motions_and_bad_model_json_keep_existing_fallbacks(assets):
    model, client = assets
    (model / "avatar.model3.json").write_text("{}")
    assert "?v=" in manifest(client).json()["FileReferences"]["Motions"]["Idle"][0]["File"]
    (model / "avatar.model3.json").write_text("invalid")
    response = manifest(client)
    assert response.status_code == 200 and response.text == "invalid"
    assert "immutable" not in response.headers["cache-control"]
    assert response.headers["content-type"] == "application/json"


# ── a model folder may come from anywhere: only what the Live2D runtime loads is served, and never as a page ──

def data_only(response):
    return (response.headers.get("x-content-type-options") == "nosniff"
            and response.headers.get("content-security-policy") == SANDBOX
            and "access-control-allow-origin" not in response.headers)


def test_a_model_folder_serves_what_the_runtime_loads_as_those_types(assets):
    model, client = assets
    expected = {"body.moc3": "application/octet-stream", "texture.png": "image/png", "idle.motion3.json": "application/json",
                "smile.exp3.json": "application/json", "sound.wav": "audio/wav", "photo.jpg": "image/jpeg",
                "photo2.JPEG": "image/jpeg", "skin.webp": "image/webp", "voice.mp3": "audio/mpeg", "voice.ogg": "audio/ogg",
                "avatar.physics3.json": "application/json", "avatar.cdi3.json": "application/json", "banks.json": "application/json"}
    for name in expected:
        if not (model / name).exists():
            (model / name).write_bytes(b"{}")
    for name, media_type in expected.items():
        response = client.get("/avatar_models/Model/" + name, headers={"Origin": "https://elsewhere.example"})
        assert response.status_code == 200, name
        assert response.headers["content-type"].split(";")[0] == media_type, name
        assert data_only(response), name
    generated = manifest(client)
    assert generated.status_code == 200 and data_only(generated)


def test_a_page_or_anything_else_in_a_model_folder_answers_404(assets):
    model, client = assets
    pages = {"readme.html": b"<script>fetch('/api/build_f/tools/config')</script>", "page.htm": b"<script></script>",
             "pic.svg": b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>",
             "doc.xml": b"<x/>", "page.xhtml": b"<html xmlns='http://www.w3.org/1999/xhtml'/>", "run.js": b"1",
             "notes.txt": b"hello", "LICENSE": b"text", "editor.cmo3": b"cmo3", "page.html.": b"<p>"}
    for name, content in pages.items():
        try:
            (model / name).write_bytes(content)
        except OSError:                                  # Windows drops a trailing dot: nothing to serve then
            continue
        for method in (client.get, client.head):
            response = method("/avatar_models/Model/" + quote(name))
            assert response.status_code == 404, name
            assert response.headers["cache-control"] == "no-store" and data_only(response), name
            assert content not in response.content
    # the folder check still comes first: a path out of the folder is a 403, whatever its type
    (model.parent / "outside.html").write_text("<p>")
    escaped = client.get("/avatar_models/Model/%2e%2e/outside.html")
    assert escaped.status_code == 403 and data_only(escaped)


def test_a_link_named_like_a_texture_is_judged_by_what_it_points_to(assets):
    """A symbolic link where this account may make one (the GitHub runner can; Windows without Developer Mode skips).
    A link to a texture is served, so the link is followed at all and a 404 for the other is no broken link."""
    model, client = assets
    (model / "page.html").write_bytes(b"<script>1</script>")
    try:
        os.symlink(model / "page.html", model / "looks_like.png")
        os.symlink(model / "texture.png", model / "also_a_texture.png")
    except (OSError, NotImplementedError):
        pytest.skip("this account cannot make symbolic links")
    assert os.path.islink(model / "looks_like.png") and (model / "looks_like.png").read_bytes() == b"<script>1</script>"
    served = client.get("/avatar_models/Model/also_a_texture.png")
    assert served.status_code == 200 and served.content == b"texture"
    assert served.headers["content-type"] == "image/png" and data_only(served)
    refused = client.get("/avatar_models/Model/looks_like.png")
    assert refused.status_code == 404 and b"script" not in refused.content and data_only(refused)


def test_every_answer_from_a_model_folder_keeps_the_data_headers(assets):
    _, client = assets
    first = client.get("/avatar_models/Model/body.moc3")
    unchanged = client.get("/avatar_models/Model/body.moc3", headers={"If-None-Match": first.headers["etag"]})
    assert unchanged.status_code == 304 and data_only(unchanged)
    head = client.head("/avatar_models/Model/texture.png")
    assert head.status_code == 200 and data_only(head)
    for url in ("/avatar_models/Model/missing.png", "/avatar_models/Nobody/body.moc3"):
        assert data_only(client.get(url)), url


# ── a path Windows would read as a folder on another computer (\\name\share, //name/share) is never looked up ──

@pytest.fixture
def network_lookups(monkeypatch):
    """Every file-system lookup of a network path, recorded and answered here without reaching the OS: Windows would
    contact that computer to look the path up, so nothing leaves this PC even when a check is missing."""
    seen = []

    def network(path):
        try:
            text = os.fsdecode(path)
        except TypeError:                                # a file descriptor
            return False
        return text[:2] in ("\\\\", "//", "\\/", "/\\")

    def guarded(real, answer):
        def lookup(path, *args, **kwargs):
            if network(path):
                seen.append(os.fsdecode(path))
                return answer(path)
            return real(path, *args, **kwargs)
        return lookup

    def missing(path):
        raise FileNotFoundError(2, "a network path, not looked up by this test", os.fsdecode(path))

    monkeypatch.setattr(os.path, "realpath",
                        guarded(os.path.realpath, lambda path: os.path.normpath(os.fsdecode(path))))
    for name in ("exists", "isdir", "isfile", "islink"):
        monkeypatch.setattr(os.path, name, guarded(getattr(os.path, name), lambda path: False))
    monkeypatch.setattr(os, "stat", guarded(os.stat, missing))
    monkeypatch.setattr(os, "lstat", guarded(os.lstat, missing))
    return seen


def test_only_a_plain_path_inside_the_folder_counts_as_one():
    for text in ("texture.png", "Amika", "My Model", "textures/texture_00.png", "motions/idle.motion3.json"):
        assert plain_relative_path(text), text
    for text in (r"\\pc.example\share", "//pc.example/share", r"\\?\UNC\pc.example\share", "//?/UNC/pc.example/share",
                 r"\\.\UNC\pc.example\share", "/texture.png", r"\texture.png", r"sub\texture.png", "C:texture.png",
                 r"C:\texture.png", "texture.png:stream", "texture.png::$DATA", "/"):
        assert not plain_relative_path(text), text


def test_a_model_id_naming_another_computers_folder_is_turned_down_before_any_lookup(assets, network_lookups):
    _, client = assets
    for model_id in ("%5C%5Cpc.example%5Cshare", "%5C%5C%3F%5CUNC%5Cpc.example%5Cshare",
                     "%5C%5C.%5CUNC%5Cpc.example%5Cshare", "C:%5Cmodels", "Model:stream"):
        for url in (f"/avatar_models/{model_id}/texture.png", f"/api/avatar/models/{model_id}/motions"):
            response = client.get(url)
            assert network_lookups == [], url
            assert response.status_code == 400 and "Invalid model id." in response.text, url
    assert client.get("/api/avatar/models/Model/motions").status_code == 200


def test_a_file_path_naming_another_computers_folder_is_turned_down_before_any_lookup(assets, network_lookups):
    _, client = assets
    for path in ("%5C%5Cpc.example%5Cshare%5Cx.png", "//pc.example/share/x.png", "%2F%2Fpc.example%2Fshare%2Fx.png",
                 "%5C/pc.example/share/x.png", "/%5Cpc.example%5Cshare/x.png",
                 "%5C%5C%3F%5CUNC%5Cpc.example%5Cshare%5Cx.png", "sub%5C..%5Ctexture.png", "texture.png:stream",
                 "texture.png::$DATA", "C:texture.png"):
        for method in (client.get, client.head):
            response = method("/avatar_models/Model/" + path)
            assert network_lookups == [], path
            assert response.status_code == 400 and data_only(response), path
    assert client.get("/avatar_models/Model/texture.png").content == b"texture"


def test_a_model_file_naming_another_computers_folder_is_passed_on_without_a_lookup(assets, network_lookups):
    model, client = assets
    elsewhere = [r"\\pc.example\share\t.png", "%5C%5Cpc.example%5Cshare%5Ct.png", "%2F%2Fpc.example%2Fshare%2Ft.png",
                 r"..\Model\texture.png"]
    (model / "avatar.model3.json").write_text(json.dumps({"FileReferences": {
        "Moc": "body.moc3", "Textures": elsewhere + ["texture.png"], "Physics": r"\\pc.example\share\p.physics3.json",
        "Motions": {"Idle": [{"File": "idle.motion3.json", "Sound": r"\\pc.example\share\s.wav"}]},
        "Expressions": [{"Name": "smile", "File": "%5C%5Cpc.example%5Cshare%5Csmile.exp3.json"}]}}), encoding="utf-8")
    refs = manifest(client).json()["FileReferences"]
    assert network_lookups == []
    # passed on as written, without a version; the plain ones still get theirs
    assert refs["Textures"][:-1] == elsewhere
    assert refs["Physics"] == r"\\pc.example\share\p.physics3.json"
    assert refs["Motions"]["Idle"][0]["Sound"] == r"\\pc.example\share\s.wav"
    assert refs["Expressions"][0]["File"] == "%5C%5Cpc.example%5Cshare%5Csmile.exp3.json"
    versioned = (refs["Textures"][-1], refs["Moc"], refs["Motions"]["Idle"][0]["File"])
    assert all("?v=" in reference for reference in versioned)
    for reference in elsewhere:
        assert versioned_reference(reference, model, model) == reference
    assert network_lookups == []


# ── speech/static: the sound packs people drop into sfx/, as audio; nothing else there is served ──

@pytest.fixture
def static(tmp_path):
    folder = tmp_path / "static"
    (folder / "sfx").mkdir(parents=True)
    (folder / "sfx" / "Casual_Laugh_SFX.wav").write_bytes(b"RIFF....WAVE")
    (folder / "sfx" / "README.md").write_text("# Sound effects")
    (folder / "sfx" / "pack.html").write_text("<script>1</script>")
    (folder / "sfx" / "cover.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    (folder / "flow.html").write_text("<p>the map</p>")
    with TestClient(avatar_app(tmp_path / "models", static_dir=folder)) as client:
        yield client


def test_the_static_folder_serves_sound_packs_as_audio(static):
    sound = static.get("/static/sfx/Casual_Laugh_SFX.wav")
    assert sound.status_code == 200 and sound.content == b"RIFF....WAVE"
    assert sound.headers["content-type"] == "audio/wav" and data_only(sound)
    again = static.get("/static/sfx/Casual_Laugh_SFX.wav", headers={"If-None-Match": sound.headers["etag"]})
    assert again.status_code == 304 and data_only(again)


def test_the_static_folder_serves_nothing_else(static):
    for path in ("/static/sfx/pack.html", "/static/sfx/cover.svg", "/static/sfx/README.md", "/static/flow.html",
                 "/static/sfx/", "/static/sfx/missing.wav", "/static/sfx/%2e%2e/flow.html"):
        response = static.get(path)
        assert response.status_code == 404 and data_only(response), path
        assert b"script" not in response.content and b"the map" not in response.content, path
    assert static.post("/static/sfx/Casual_Laugh_SFX.wav").status_code == 405


def test_a_name_the_system_cannot_hold_answers_404_not_500(tmp_path, static):
    """Windows turns these names down with WinError 123, which StaticFiles answers with 500 (the sound packs' mount
    and the /ui mount both use FolderFiles)."""
    names = ("readme.html%3F.wav", "Casual_Laugh_SFX.wav%3F", "a%22b.wav", "a%3Cb%3E.wav", "x.css::$DATA.woff2")
    for name in names:
        for method in (static.get, static.head):
            response = method("/static/sfx/" + name)
            assert response.status_code == 404 and data_only(response), name
    (tmp_path / "ui").mkdir()
    (tmp_path / "ui" / "use.js").write_text("// her page")
    with TestClient(Starlette(routes=[Mount("/ui", FolderFiles(directory=str(tmp_path / "ui")))])) as client:
        assert client.get("/ui/use.js").text == "// her page"
        for name in names:
            assert client.get("/ui/" + name).status_code == 404, name
    assert "FolderFiles(directory=str(UI_DIR))" in (ROOT / "speech/api.py").read_text(encoding="utf-8")


# ── the stage backdrop (avatar/stage/): the photo the Setup page uploaded, as that image, and never a page ──

def stage_app(stage_dir):
    """speech/api.py's stage routes, lifted out of the source, around a stage folder of the test's own."""
    source = (ROOT / "speech/api.py").read_text(encoding="utf-8")
    wanted = {"_stage_bg_path", "_stage_state", "stage_get", "stage_background"}
    namespace = dict(Path=Path, Optional=Optional, json=json, HTTPException=HTTPException, FileResponse=FileResponse,
                     DROPPED_FILE_HEADERS=DROPPED_FILE_HEADERS, STAGE_DIR=stage_dir,
                     STAGE_CONF_PATH=stage_dir / "stage.json")
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in wanted:
            exec(ast.get_source_segment(source, node), namespace)
        elif isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "STAGE_IMAGE_TYPES" for t in node.targets):
            exec(ast.get_source_segment(source, node), namespace)

    async def background(request):
        return await namespace["stage_background"]()

    async def state(request):
        return JSONResponse(await namespace["stage_get"]())

    return Starlette(routes=[Route("/api/stage/background", background), Route("/api/stage", state)])


def test_the_stage_backdrop_is_the_uploaded_photo_and_never_a_page(tmp_path):
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "background.png").write_bytes(b"\x89PNG the photo")
    # files put there by hand: each sorts before .png, and each would open as a page or a drawing with scripts
    for name in ("background.html", "background.htm", "background.svg", "background.xhtml", "background.xml",
                 "background.js", "background.avif.html", "background.png.tmp"):
        (stage / name).write_text("<script>document.title = 'ran'</script>")
    (stage / "background.gif").mkdir()                       # a folder, not a photo
    with TestClient(stage_app(stage)) as client:
        photo = client.get("/api/stage/background")
        assert photo.status_code == 200 and photo.content == b"\x89PNG the photo"
        assert photo.headers["content-type"] == "image/png" and data_only(photo)
        assert client.get("/api/stage").json()["background"].startswith("/api/stage/background?v=")
        (stage / "background.png").unlink()
        gone = client.get("/api/stage/background")
        assert gone.status_code == 404 and b"script" not in gone.content
        assert client.get("/api/stage").json()["background"] is None
        # every type the upload takes, as that type
        for name, kind in (("background.jpg", "image/jpeg"), ("background.webp", "image/webp"),
                           ("background.avif", "image/avif"), ("background.PNG", "image/png")):
            (stage / name).write_bytes(b"the photo")
            answer = client.get("/api/stage/background")
            assert answer.status_code == 200 and answer.headers["content-type"] == kind and data_only(answer), name
            (stage / name).unlink()
