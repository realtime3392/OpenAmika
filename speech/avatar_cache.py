"""The files people drop into OpenAmika's folders, served as data for her pages and never as a page: Live2D models
(avatar/models/, with browser caching; no model bytes are kept in server memory) and sound packs (speech/static/sfx/).
FolderFiles, the folder mount the sound packs' TypedFiles builds on, serves her pages' own files (ui/) too.
"""
import hashlib
import os
from email.utils import parsedate_to_datetime
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.staticfiles import NotModifiedResponse, StaticFiles

# A model folder may come from anywhere, with any file in it. It serves only what the Cubism 4 runtime and the Use
# page load from it, as these types: every *.json (model3, moc metadata, physics, pose, display info, user data,
# motions, expressions, banks), the .moc3, the textures and the motions' sounds. Anything else answers 404.
AVATAR_MEDIA_TYPES = {".json": "application/json", ".moc3": "application/octet-stream", ".png": "image/png",
                      ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".wav": "audio/wav",
                      ".mp3": "audio/mpeg", ".ogg": "audio/ogg"}
# speech/static holds the sound packs (ui/use.js fetches the .wav files /sfx_manifest lists); /flow reads flow.html
# itself.
SFX_MEDIA_TYPES = {".wav": "audio/wav"}
# On every response from those folders: the browser keeps to the type given here (no guessing a page out of a file),
# and a file opened on its own gets no origin and no scripts. Neither changes how the pages load them.
DROPPED_FILE_HEADERS = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"}


def plain_relative_path(text):
    r"""True for a plain path inside a folder: forward slashes only, no drive, no leading slash. Windows also reads a
    backslash as a separator, a colon as a drive or a file's stream, and \\name\share or //name/share as a folder on
    another computer, which it would contact just to look the path up. A model id, a
    file path in a URL or a reference in a model file that is not plain is turned down before it is joined to a folder,
    so no lookup leaves this PC."""
    return "\\" not in text and ":" not in text and not PureWindowsPath(text).anchor


def _identity(stat):
    return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino


@lru_cache(maxsize=2048)
def _digest(path, identity):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    if _identity(path.stat()) != identity:
        raise OSError("Avatar asset changed while hashing")
    return digest.hexdigest()


def _asset_info(path):
    stat = path.stat()
    return stat, _digest(path, _identity(stat))


def versioned_reference(reference, parent, model_dir):
    """Stamp local references only, preserving existing query parameters and fragments."""
    if not isinstance(reference, str) or not reference:
        return reference
    parts = urlsplit(reference)
    if parts.scheme or parts.netloc or parts.path.startswith("/"):
        return reference
    path = unquote(parts.path)
    if not plain_relative_path(path):        # passed on as written, never looked up
        return reference
    try:
        target = (parent / path).resolve()
        if model_dir.resolve() not in target.parents:
            return reference
        _, version = _asset_info(target)
    except (OSError, ValueError):
        return reference
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "v"]
    query.append(("v", version))
    return urlunsplit(parts._replace(query=urlencode(query)))


def _not_modified(request, response):
    # If-None-Match takes precedence, including when it does NOT match.
    tags = request.headers.get("if-none-match")
    if tags is not None:
        return any(tag.strip() == "*" or tag.strip().removeprefix("W/") == response.headers["etag"]
                   for tag in tags.split(","))
    since = request.headers.get("if-modified-since")
    modified = response.headers.get("last-modified")
    if since and modified:
        try:
            return parsedate_to_datetime(since) >= parsedate_to_datetime(modified)
        except (TypeError, ValueError, OverflowError):
            pass
    return False


def _conditional(request, response):
    if _not_modified(request, response):
        return Response(status_code=304, headers={key: value for key, value in response.headers.items()
                                                 if key in ("etag", "last-modified", "cache-control")})
    return response


def model_response(document, request):
    # The generated document also changes when any referenced file changes.
    response = JSONResponse(document, headers={"Cache-Control": "private, no-cache"})
    response.headers["etag"] = '"' + hashlib.sha256(response.body).hexdigest() + '"'
    return _conditional(request, response)


async def asset_response(path: Path, request, media_type=None):
    stat, version = await run_in_threadpool(_asset_info, path)
    # Old/unversioned URLs must revalidate; never cache new bytes forever under an old version.
    policy = "private, max-age=31536000, immutable" if request.query_params.get("v") == version else "private, no-cache"
    response = FileResponse(path, stat_result=stat, media_type=media_type,
                            headers={"Cache-Control": policy, "ETag": '"' + version + '"'})
    return _conditional(request, response)


class FolderFiles(StaticFiles):
    """A StaticFiles mount that answers 404 for a name this system cannot hold (on Windows "a?.wav" or
    "a.css::$DATA.woff2" make the lookup fail with WinError 123), where StaticFiles answers 500. A file it may not
    read still answers as StaticFiles has it (401)."""

    def lookup_path(self, path):
        try:
            return super().lookup_path(path)
        except PermissionError:
            raise
        except OSError:
            return "", None


class TypedFiles(FolderFiles):
    """A StaticFiles mount that serves only the file types in media_types ({".wav": "audio/wav"}), as those types,
    whatever the system would guess from the name; any other file answers 404."""

    def __init__(self, *, media_types, **kwargs):
        super().__init__(**kwargs)
        self.media_types = dict(media_types)

    def file_response(self, full_path, stat_result, scope, status_code=200):
        media_type = self.media_types.get(os.path.splitext(str(full_path))[1].lower())
        if media_type is None:
            raise HTTPException(status_code=404)
        response = FileResponse(full_path, status_code=status_code, stat_result=stat_result, media_type=media_type)
        if self.is_not_modified(response.headers, Headers(scope=scope)):
            return NotModifiedResponse(response.headers)
        return response
