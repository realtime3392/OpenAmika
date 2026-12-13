"""Local embedding service for the Amika memory (Build F / PromptOptimized clone).

Serves BAAI/bge-m3 (fp16, CLS pooling, no prompts) cut to 768 dimensions, the drop-in chosen by
Amika_Embedding_Experiment (results.md 2026-10-04: 15 ms per query on the RTX 5090, 33/83 battery-thread
records reach the prompt vs Gemini's 32, hybrid R@8 0.961). Vectors: model output -> L2 normalise ->
truncate to --dims -> L2 normalise again, exactly as the experiment's embed_with_model.py did.

Runs with a Python that has torch + sentence-transformers (brain/requirements-embedder.txt).
Standard library only otherwise, so it needs no FastAPI. Started by launch.py before the brain.

    python -X utf8 embed_server.py --port 8011                       # serve
    python -X utf8 embed_server.py --check                           # imports + cached weights, no load
    python -X utf8 embed_server.py --download                        # fetch the weights now (scripts/setup_core.py)

API (JSON):
    GET  /health                -> {"ok": true, "model", "tag", "dims", "device", "loaded_s", "requests"}
    POST /embed  {"texts": [...], "task_type": "query"|"document"}
                                -> {"model": tag, "dims": 768, "embeddings": [[...], ...],
                                    "usage": {"prompt_tokens": n, "completion_tokens": 0, "total_tokens": n}, "ms": elapsed}
The brain meters each call as provider "local", priced at zero in config/pricing.json.

It answers OpenAmika's own programs, the way the launcher (GET /health), the brain and migrate_embeddings.py (POST
/embed with a JSON body) call it, and none of them sends an Origin header: a request that carries one (a browser adds
it to a web page's form post or cross-site fetch) gets 403, and a POST /embed whose Content-Type is not
application/json gets 415. Listening on this computer only (the default --host 127.0.0.1, or another loopback
address), it also answers only requests that name it localhost, 127.0.0.1, [::1] or that address, any port; any other
Host gets 400, so a page whose own name was pointed at 127.0.0.1 (DNS rebinding) is turned away. --host 0.0.0.0 or this
PC's address on a network opens it to other machines on purpose (a brain on another PC): they name it as they like,
and GET /health and POST /embed answer any request that carries no Origin header, from any machine that reaches the
port. A host name given as --host keeps the name check.

The default model, BAAI/bge-m3, is pinned: scripts/default_models.manifest.json names its commit and the size and
SHA-256 of every file sentence-transformers reads. This server loads exactly that snapshot of the Hugging Face cache,
offline, after checking it with scripts/setup_core.py (standard library only), which first downloads and checks what
is missing or different (unless HF_HUB_OFFLINE or TRANSFORMERS_OFFLINE is set): a pinned file whose bytes differ is
deleted and downloaded again. A file or folder there that the commit does not have (a model.safetensors, say, which sentence-transformers
would load in place of the pinned weights) is moved out of it first, into
models--BAAI--bge-m3/openamika-set-aside/<commit>/ (moved, not deleted: the cache is shared); offline, it stops the
start instead, and nothing is written (not even the ledger of the hashes made). A model chosen in settings.json
instead (embedder.model) is not pinned: it loads by name, from its repository's main branch; "baai/bge-m3" and other
spellings the Hub takes for the same repository are the pinned model.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The pinned files' hashes already made, remembered by size and modification time in the file the setup keeps for
# this environment (envs/embed), so a start after the setup does not hash 2.3 GB again.
VERIFIED = os.path.join(ROOT, "envs", "embed", "openamika-verified.json")
LOCAL_NAMES = ("localhost", "127.0.0.1", "::1")      # the Host names this server answers, with any port


def own_names(bind: str):
    """The Host names a request may give the server started with --host `bind` (the voice server's rule): this PC's
    loopback names and, for another loopback address (127.0.0.2), that address too. None for an address other machines
    reach (0.0.0.0, ::, this PC's address on a network): opened to them on purpose, it answers any name. A --host that
    is not an address (localhost, a host name) keeps the name check, so a spelling read the wrong way never opens it."""
    bind = str(bind or "").strip().lower()
    try:
        loopback = ipaddress.ip_address(bind).is_loopback
    except ValueError:
        return LOCAL_NAMES
    return (*LOCAL_NAMES, bind) if loopback else None


def local_host(value, names=LOCAL_NAMES) -> bool:
    """True when a request's Host header names this PC by one of `names` (any port): localhost, 127.0.0.1 or [::1].
    A page from another site that makes its own name resolve to 127.0.0.1 sends that name instead; a request without
    a Host is refused too."""
    if not value:
        return False
    try:
        return urllib.parse.urlsplit("//" + value).hostname in names
    except ValueError:
        return False


def offline() -> str:
    """Which of HF_HUB_OFFLINE and TRANSFORMERS_OFFLINE tell the Hugging Face libraries to stay offline, read as they
    read them ('HF_HUB_OFFLINE', 'TRANSFORMERS_OFFLINE', 'HF_HUB_OFFLINE and TRANSFORMERS_OFFLINE'; '' for neither):
    then nothing is downloaded here either, and a line names the variable that is set."""
    return " and ".join(key for key in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
                        if os.environ.get(key, "").strip().upper() in ("1", "ON", "YES", "TRUE"))


def is_set(names: str) -> str:
    """'HF_HUB_OFFLINE is set', 'HF_HUB_OFFLINE and TRANSFORMERS_OFFLINE are set' (names as offline gives them)."""
    return f"{names} {'are' if ' and ' in names else 'is'} set"


def setup_core():
    """scripts/setup_core.py (standard library only), which checks and fetches the pinned models for the setup and for
    this server alike, and finds the Hugging Face cache."""
    scripts = os.path.join(ROOT, "scripts")
    if scripts not in sys.path:
        sys.path.append(scripts)
    import setup_core as core
    return core


def pinned_snapshot(model_id: str, fetch: bool = True):
    """The snapshot folder of the default model at the commit OpenAmika pins, every file in it checked against its
    pinned size and SHA-256, and nothing else in it that a loader may read (a file or folder the commit does not
    have); with fetch (and not offline), that is set aside and what is missing or different is downloaded first and
    checked the same way; without, nothing is written. None for a model without a pin. Raises when a pinned file is
    missing or different and cannot be downloaded, or when something the commit does not have is there and stays
    (without fetch, or it cannot be moved). scripts/setup_core.py does it, so the setup and this server check the same
    files the same way."""
    found = setup_core().pinned_snapshot(model_id, Path(VERIFIED), fetch=fetch and not offline())
    return str(found[0]) if found else None


def cached_snapshot(repo: str) -> bool:
    """Is a snapshot of `repo` in the local Hugging Face cache? A plain filesystem check, made before the
    Hub libraries are imported (they read HF_HUB_OFFLINE at import time). The cache is where the setup put the model:
    setup_core.hub_cache finds it as huggingface_hub does (HF_HUB_CACHE, HUGGINGFACE_HUB_CACHE, HF_HOME,
    XDG_CACHE_HOME, else ~/.cache/huggingface/hub)."""
    return setup_core().hf_cached(repo) is not None

DEFAULT_MODEL = "BAAI/bge-m3"
DEFAULT_TAG = "bge-m3-d768"
DEFAULT_DIMS = 768
MAX_TEXTS = 256
MAX_CHARS = 20000


def log(message: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), "[embed]", message, flush=True)


def finish(vectors, dims: int):
    """L2-normalise, truncate to `dims`, normalise again. Pure Python; rejects non-finite or zero vectors."""
    out = []
    for vec in vectors:
        vec = [float(x) for x in vec]
        if dims > len(vec):
            raise ValueError(f"dims {dims} exceeds the model's native {len(vec)}")
        norm = math.sqrt(sum(x * x for x in vec))
        if not math.isfinite(norm) or norm == 0:
            raise ValueError("non-finite or zero vector")
        vec = [x / norm for x in vec[:dims]]
        norm = math.sqrt(sum(x * x for x in vec))
        if not math.isfinite(norm) or norm == 0:
            raise ValueError("non-finite or zero vector after truncation")
        out.append([x / norm for x in vec])
    return out


class LocalEncoder:
    """sentence-transformers wrapper; one GPU, so encodes are serialised."""

    def __init__(self, model_id: str, dims: int, dtype: str, device: str, max_length: int, tag: str,
                 source: str = ""):
        import torch
        from sentence_transformers import SentenceTransformer
        self.torch = torch
        self.model_id, self.dims, self.tag, self.device = model_id, dims, tag, device
        td = {"fp16": torch.float16, "bf16": torch.bfloat16, "fp32": torch.float32}[dtype]
        t0 = time.perf_counter()
        # source: the pinned snapshot folder of the default model, loaded as it is (model_id stays its name)
        self.model = SentenceTransformer(source or model_id, device=device, model_kwargs={"torch_dtype": td},
                                         local_files_only=bool(source))
        self.model.to(td)
        self.model.eval()
        limit = self.model.max_seq_length or max_length
        self.model.max_seq_length = min(max_length, limit)
        self.native = int(self.model.get_sentence_embedding_dimension() or 0)
        self.loaded_s = time.perf_counter() - t0
        self.lock = threading.Lock()
        if self.native and self.native < dims:
            raise RuntimeError(f"{model_id} produces {self.native} dims, fewer than the configured {dims}")
        self.encode(["warm-up"], "query")

    def encode(self, texts, task_type: str):
        with self.lock:
            with self.torch.inference_mode():
                out = self.model.encode(list(texts), batch_size=32, convert_to_tensor=True,
                                        normalize_embeddings=False, show_progress_bar=False)
            raw = out.float().cpu().tolist()
        return finish(raw, self.dims)

    def token_count(self, texts) -> int:
        ids = self.model.tokenizer(list(texts), add_special_tokens=True, truncation=True,
                                   max_length=self.model.max_seq_length)["input_ids"]
        return sum(len(x) for x in ids)


_BY_BIND = object()


def make_server(encoder, host: str, port: int, names=_BY_BIND) -> ThreadingHTTPServer:
    """HTTP server bound to `encoder` (anything with .encode(texts, task_type), .token_count(texts),
    .model_id, .tag, .dims, .device, .loaded_s). Tests inject a fake encoder. names: the Host names it answers,
    own_names(host) unless given (None: any name), so a test can bind 127.0.0.1 and answer as an open server."""
    started = time.time()
    counter = {"requests": 0, "errors": 0}
    names = own_names(host) if names is _BY_BIND else names

    class Handler(BaseHTTPRequestHandler):
        server_version = "amika-embed/1"

        def log_message(self, fmt, *args):   # keep the console for our own lines
            pass

        def _send(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _refuse(self, code: int, error: str) -> bool:
            try:        # read a small body first: closing on unread data resets the connection before the answer
                length = int(self.headers.get("Content-Length") or 0)
                if 0 < length <= 1 << 20:
                    self.rfile.read(length)
            except (ValueError, OSError):
                pass
            self._send(code, {"ok": False, "error": error})
            return True

        def _foreign(self) -> bool:
            """Answer a request that is not one of OpenAmika's programs': 400 when it names the server by a name it
            does not answer (see own_names, local_host), 403 when it carries an Origin header (a web page's)."""
            if names is not None and not local_host(self.headers.get("Host"), names):
                return self._refuse(400, "this server answers requests to 127.0.0.1 or localhost only")
            if "Origin" in self.headers:
                return self._refuse(403, "this server answers OpenAmika's own programs, not web pages "
                                         "(the request carries an Origin header)")
            return False

        def do_GET(self):
            if self._foreign():
                return
            if self.path.split("?")[0] != "/health":
                return self._send(404, {"ok": False, "error": "unknown path"})
            self._send(200, {"ok": True, "model": encoder.model_id, "tag": encoder.tag, "dims": encoder.dims,
                             "device": encoder.device, "loaded_s": round(float(encoder.loaded_s), 2),
                             "uptime_s": round(time.time() - started, 1), **counter})

        def do_POST(self):
            if self._foreign():
                return
            if self.path.split("?")[0] != "/embed":
                return self._send(404, {"ok": False, "error": "unknown path"})
            # a web page's form post or no-cors fetch can send only text/plain, form or multipart bodies
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                counter["errors"] += 1
                self._refuse(415, "POST /embed takes a JSON body (Content-Type: application/json)")
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except (ValueError, UnicodeDecodeError):
                counter["errors"] += 1
                return self._send(400, {"ok": False, "error": "body must be JSON"})
            texts = data.get("texts") if isinstance(data, dict) else None
            task_type = str((data or {}).get("task_type") or "document")
            if (not isinstance(texts, list) or not texts or len(texts) > MAX_TEXTS
                    or any(not isinstance(t, str) or not t.strip() or len(t) > MAX_CHARS for t in texts)):
                counter["errors"] += 1
                return self._send(400, {"ok": False, "error": f"texts must be 1..{MAX_TEXTS} non-empty strings of at most {MAX_CHARS} chars"})
            if task_type not in ("query", "document"):
                counter["errors"] += 1
                return self._send(400, {"ok": False, "error": "task_type must be query or document"})
            t0 = time.perf_counter()
            try:
                vectors = encoder.encode(texts, task_type)
                tokens = int(encoder.token_count(texts))
            except Exception as exc:  # the brain blocks the job and reports; never crash the server
                counter["errors"] += 1
                log(f"embed failed: {type(exc).__name__}: {exc}")
                return self._send(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            counter["requests"] += 1
            self._send(200, {"model": encoder.tag, "dims": encoder.dims, "embeddings": vectors,
                             "usage": {"prompt_tokens": tokens, "completion_tokens": 0, "total_tokens": tokens},
                             "ms": round((time.perf_counter() - t0) * 1000.0, 1)})

    return ThreadingHTTPServer((host, port), Handler)


def check(model_id: str) -> int:
    """Imports and cached weights only; no model is loaded, nothing is downloaded, moved or written. The default
    model's snapshot folder is checked as a start checks it (pinned_snapshot without fetch). One line, the last, says
    what was found: 'cached at' it; 'not cached yet' when its snapshot folder is not there at all (or a model chosen
    in settings.json is not in the cache); 'not as pinned' and what is amiss (a file the commit does not have, a pinned
    file missing or different) when the folder is there but not as its commit has it. Each of the last two says
    whether the start can put that right: online it downloads the model, or sets aside and downloads what is amiss;
    with HF_HUB_OFFLINE or TRANSFORMERS_OFFLINE set it cannot, and the line names the one that is set (launch.py's
    pre-flight then shows the row as a problem). A pin list that cannot be read fails the check, as it fails the
    start."""
    try:
        import torch
        import sentence_transformers
        import transformers
    except ImportError as exc:
        print(f"embed_server check failed: {exc}")
        return 1
    versions = f"torch {torch.__version__} cuda={torch.cuda.is_available()}"
    if os.path.isdir(model_id):
        path = model_id
    else:
        core, off = setup_core(), offline()
        try:
            path = pinned_snapshot(model_id, fetch=False)      # the default model: its pinned files, checked
            if path is None:
                from huggingface_hub import snapshot_download
                path = snapshot_download(model_id, local_files_only=True)
        except core.NotAsPinned as exc:
            if not exc.missing_folder:              # what to expect first: the launcher cuts a long line at its end
                print(f"embed_server check: {versions}; {model_id} is not as pinned in the Hugging Face cache, "
                      + (f"and with {off} set the start cannot put that right" if off else
                         "which the first start puts right") + f": {exc.brief}")
                return 0
            print(f"embed_server check: {versions}; {model_id} not cached yet: "
                  + (f"{is_set(off)}, so the start cannot download it" if off else
                     "the first start downloads it") + " (~2.3 GB for bge-m3)")
            return 0
        except core.SetupError as exc:              # the pin list cannot be read: the start stops on it too
            print(f"embed_server check failed: {exc}")
            return 1
        except Exception as exc:
            # a model chosen in settings.json, not in the cache: the first start downloads it, later starts run offline
            print(f"embed_server check: {versions}; {model_id} not cached yet ({type(exc).__name__}): "
                  + (f"{is_set(off)}, so the start cannot download it" if off else
                     "the first start downloads it"))
            return 0
    print(f"embed_server check: torch {torch.__version__} cuda={torch.cuda.is_available()} "
          f"sentence-transformers {sentence_transformers.__version__} transformers {transformers.__version__}; "
          f"{model_id} cached at {path}")
    return 0


def download(model_id: str) -> int:
    """Put the model into the Hugging Face cache now, with the same loader the server uses (on the CPU, nothing is
    served), so the first start does not wait for it. scripts/setup_core.py runs this offline, after it downloaded and
    checked the pinned files of the default model: then this only checks that they load. A second run only re-checks."""
    t0 = time.perf_counter()
    try:
        path = None if os.path.isdir(model_id) else pinned_snapshot(model_id)
        if path:
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer(path or model_id, device="cpu", local_files_only=bool(path))
        dims = getattr(model, "get_embedding_dimension", None) or model.get_sentence_embedding_dimension
        native = int(dims() or 0)
    except Exception as exc:  # noqa: BLE001  (reported in one line for the setup summary)
        print(f"embed_server download failed: {type(exc).__name__}: {str(exc)[:300]}", flush=True)
        return 1
    print(f"embed_server download: {model_id} is in the Hugging Face cache"
          + (f" at its pinned commit ({path})" if path else "")
          + f" ({native} dims, {time.perf_counter() - t0:.0f} s)", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--tag", default=DEFAULT_TAG, help="name recorded in the ledger / vector marker")
    ap.add_argument("--dims", type=int, default=DEFAULT_DIMS)
    ap.add_argument("--dtype", default="fp16", choices=["fp16", "bf16", "fp32"])
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--max-length", type=int, default=1024)
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address: 127.0.0.1 answers this PC's own names only; 0.0.0.0 or this PC's network "
                         "address opens it to other machines, by any name (a request with an Origin is refused either way)")
    ap.add_argument("--port", type=int, default=8011)
    ap.add_argument("--check", action="store_true", help="verify imports and cached weights, then exit")
    ap.add_argument("--download", action="store_true", help="download the weights into the Hugging Face cache, then exit")
    args = ap.parse_args()
    if args.check:
        return check(args.model)
    if args.download:
        return download(args.model)
    try:
        snapshot = None if os.path.isdir(args.model) else pinned_snapshot(args.model)
    except Exception as exc:  # noqa: BLE001  (a pinned file that cannot be had, or something the commit does not have)
        log(f"{args.model} cannot be loaded at its pinned commit: {type(exc).__name__}: {exc}"
            + (f" ({is_set(offline())}, so nothing was downloaded or moved)" if offline() else ""))
        return 1
    if snapshot or os.path.isdir(args.model) or cached_snapshot(args.model):
        # weights are local (the pinned snapshot, every file checked): never ask the Hub (a reset connection during a
        # HEAD request used to kill the load)
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
    else:
        log(f"{args.model} is not in the Hugging Face cache yet: downloading it once (not pinned: a model chosen in "
            "settings.json)")
    log(f"loading {args.model} ({args.dtype}, {args.device}, dims {args.dims}, max_length {args.max_length})"
        + (f" from {snapshot}" if snapshot else ""))
    encoder = LocalEncoder(args.model, args.dims, args.dtype, args.device, args.max_length, args.tag,
                           source=snapshot or "")
    log(f"loaded in {encoder.loaded_s:.1f}s; native dims {encoder.native}; max_seq_length {encoder.model.max_seq_length}")
    server = make_server(encoder, args.host, args.port)
    log(f"serving http://{args.host}:{args.port} (GET /health, POST /embed)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
