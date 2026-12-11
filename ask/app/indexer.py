"""Source plug-ins and the indexer.

A source type comes from a module (modules.py): `provides: sources:` in its module.yaml,
plus a Python or PowerShell script (see
modules/source-markdown-repo/module.yaml for the contract). The indexer runs the script,
splits each changed document into chunks by '## ' heading, embeds the chunks
with the Ollama embedding model and stores them in SQLite (FTS5 + sqlite-vec)."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from . import control, hostfolders
from .db import DB, IndexReset
from . import llm
from .ollama import OllamaError

log = logging.getLogger("ask.indexer")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
MAX_CHUNK_CHARS = 3500
EMBED_BATCH = 16
SAVE_BATCH = 25     # embedded documents saved per transaction


@dataclass
class Plugin:
    name: str
    title: str
    description: str
    folder: Path
    runtime: str
    entry: str
    timeout: int
    options: list[dict[str, Any]] = field(default_factory=list)
    version: str = ""
    module: str = ""          # the module that provides this source type (Modules page)

    def command(self) -> list[str]:
        script = str(self.folder / self.entry)
        if self.runtime == "pwsh":
            return ["pwsh", "-NoProfile", "-NonInteractive", "-File", script]
        return [sys.executable, script]


def discover_plugins(dirs: list[Path]) -> dict[str, Plugin]:
    """Later folders win, so a plug-in dropped into /sources overrides the built-in one."""
    found: dict[str, Plugin] = {}
    for d in dirs:
        if not d.is_dir():
            continue
        for manifest in sorted(d.glob("*/source.yaml")):
            try:
                m = yaml.safe_load(manifest.read_text()) or {}
                p = Plugin(name=m["name"], title=m.get("title", m["name"]), description=m.get("description", ""),
                           folder=manifest.parent, runtime=m.get("runtime", "python"), entry=m["entry"],
                           timeout=int(m.get("timeout_seconds", 900)), options=m.get("options") or [],
                           version=str(m.get("version", "")))
                found[p.name] = p
            except Exception as e:
                log.error("bad source plug-in %s: %s", manifest, e)
    return found


# -- chunking ----------------------------------------------------------------
def chunk_markdown(text: str) -> list[dict[str, Any]]:
    """Split on '## ' headings (not inside code fences). The '# Title' intro is kept
    with the first section when it has no text of its own. Long sections are split
    on blank lines."""
    sections: list[tuple[str, list[str]]] = [("", [])]
    fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
        if not fence and line.startswith("## "):
            sections.append((line[3:].strip(), [line]))
        else:
            sections[-1][1].append(line)
    # Merge a title-only intro into the next section.
    intro_body = "\n".join(l for l in sections[0][1] if not l.startswith("# ")).strip()
    if len(sections) > 1 and not intro_body:
        sections = sections[1:]
    out: list[dict[str, Any]] = []
    for heading, lines in sections:
        body = "\n".join(lines).strip()
        if not body:
            continue
        for part in _split_long(body):
            out.append({"ord": len(out), "heading": heading, "text": part})
    return out


CHUNK_OVERLAP = 200   # characters repeated across a hard cut, so no sentence is lost at the seam


def _pieces(text: str, limit: int) -> list[tuple[str, str]]:
    """Cut text into (piece, joiner) pieces of at most `limit` characters, at the gentlest
    break that works: blank lines, then line breaks, then sentence ends, and only then a
    hard cut (with a small overlap). No text is dropped."""
    if len(text) <= limit:
        return [(text, "\n\n")]
    for sep, joiner in ((r"\n\s*\n", "\n\n"), (r"\n", "\n"), (r"(?<=[.!?])\s+", " ")):
        parts = [p for p in re.split(sep, text) if p.strip()]
        if len(parts) > 1:
            out: list[tuple[str, str]] = []
            for p in parts:
                out += [(q, joiner if j == "\n\n" else j) for q, j in _pieces(p, limit)]
            return out
    step = limit - CHUNK_OVERLAP
    return [(text[i:i + limit], "") for i in range(0, len(text) - CHUNK_OVERLAP, step)]


def _split_long(body: str) -> list[str]:
    """Sections longer than MAX_CHUNK_CHARS become several chunks of at most that size.
    Pieces are packed back together up to the limit, so most chunks stay close to it."""
    if len(body) <= MAX_CHUNK_CHARS:
        return [body]
    parts, cur = [], ""
    for piece, joiner in _pieces(body, MAX_CHUNK_CHARS):
        if cur and len(cur) + len(piece) > MAX_CHUNK_CHARS:
            parts.append(cur.strip())
            cur = ""
        cur += piece + joiner
    if cur.strip():
        parts.append(cur.strip())
    # A '## heading' line left on its own (the text after it was cut): join it to the next
    # chunk when that fits, otherwise drop it. Every chunk keeps its heading anyway.
    if len(parts) > 1 and "\n" not in parts[0] and parts[0].startswith("#") and len(parts[0]) < 200:
        first = parts.pop(0)
        if len(first) + 1 + len(parts[0]) <= MAX_CHUNK_CHARS:
            parts[0] = first + "\n" + parts[0]
    return parts


def embed_text(doc: dict[str, Any], chunk: dict[str, Any], prefix: str) -> str:
    """What gets embedded: the file title and id first, so a chunk is understood
    without its neighbours (the isvara contract asks for this)."""
    head = f"{doc.get('title') or doc['id']} ({doc['id']})"
    if chunk["heading"]:
        head += f" > {chunk['heading']}"
    return f"{prefix}{head}\n{chunk['text']}"


def embed_prefixes(model: str) -> tuple[str, str]:
    """Task prefixes some embedding models are trained with (document, query)."""
    m = llm.bare(model).lower()
    if m.startswith("nomic-embed") or (llm.provider_of(model) != llm.OLLAMA and "nomic-embed" in m):
        return "search_document: ", "search_query: "
    if "mxbai-embed" in m:
        return "", "Represent this sentence for searching relevant passages: "
    return "", ""


# -- indexer -----------------------------------------------------------------
class Indexer:
    def __init__(self, db: DB, data_dir: Path, plugins: Callable[[], dict[str, Plugin]],
                 settings: Callable[[], dict[str, Any]]):
        self.db = db
        self.data_dir = data_dir
        self.plugins = plugins
        self.settings = settings
        self._locks: dict[str, threading.Lock] = {}
        self._again: dict[str, bool] = {}  # sync requested while one was running: run again after it (value = full)

    def workdir(self, name: str) -> Path:
        return self.data_dir / "sources" / name

    def upload_dir(self, name: str) -> Path:
        """Files uploaded on the Knowledge sources page (the spreadsheet and pdf plug-ins read them)."""
        return self.data_dir / "uploads" / name

    def is_running(self, name: str) -> bool:
        lock = self._locks.get(name)
        return bool(lock and lock.locked())

    def start(self, name: str, full: bool = False) -> bool:
        """Run a sync in a background thread. False when one is already running, or when
        Ask is paused (Settings → Apps on / off)."""
        if not control.is_on("ask"):
            return False
        lock = self._locks.setdefault(name, threading.Lock())
        if lock.locked():
            if full:
                self._again[name] = True
            return False
        threading.Thread(target=self.sync, args=(name, full), daemon=True, name=f"sync-{name}").start()
        return True

    def sync(self, name: str, full: bool = False) -> None:
        lock = self._locks.setdefault(name, threading.Lock())
        if not lock.acquire(blocking=False):
            return
        t0 = time.time()
        try:
            self.db.set_state(name, status="running", progress="starting", last_start=t0, last_error="")
            self._sync(name, full)
            self.db.set_state(name, status="ok", last_end=time.time(), last_ok=time.time())
            log.info("sync %s done in %.1fs", name, time.time() - t0)
        except IndexReset:
            # The embedding model changed while this sync ran: main.py asked for a full
            # sync again (self._again), which starts as soon as this one lets go.
            log.info("sync %s stopped: index reset for a new embedding model", name)
            self._again.setdefault(name, True)
            self.db.set_state(name, status="running", progress="restarting for the new embedding model")
        except Exception as e:
            log.exception("sync %s failed", name)
            self.db.set_state(name, status="error", progress="", last_end=time.time(), last_error=str(e)[:2000])
        finally:
            lock.release()
            if name in self._again:
                self.start(name, full=self._again.pop(name))

    def _sync(self, name: str, full: bool) -> None:
        src = self.db.get_source(name)
        if not src:
            raise RuntimeError(f"unknown source {name}")
        plugin = self.plugins().get(src["plugin"])
        if not plugin:
            raise RuntimeError(f"source plug-in '{src['plugin']}' not found")
        generation = self.db.generation  # before reading the model: a reset after this stops the sync
        cfg = self.settings()
        ollama = llm.client(cfg)
        model = cfg["embed_model"]
        prev = self.db.get_state(name)
        # Re-embed everything if the embedding model changed since this source was indexed.
        if prev["state"].get("embed_model") not in (None, model):
            full = True

        self.db.set_state(name, progress="fetching")
        work = self.workdir(name)
        work.mkdir(parents=True, exist_ok=True)
        options = dict(src["options"] or {})
        # A path on the computer (or ~/...) under a shared folder -> its path inside the container.
        if isinstance(options.get("path"), str) and options["path"].strip():
            options["path"] = hostfolders.to_container(options["path"])
        env = {**os.environ, "ASK_SOURCE_OPTIONS": json.dumps(options),
               "ASK_SOURCE_WORKDIR": str(work), "ASK_SOURCE_NAME": name,
               "ASK_SOURCE_UPLOAD_DIR": str(self.upload_dir(name)),
               "ASK_SOURCE_STATE": json.dumps({} if full else prev["state"])}
        if full:
            env["ASK_SOURCE_FULL"] = "1"
        # The plug-in may stop early on its own (web-site does) and return what it has.
        env["ASK_SOURCE_TIME_LIMIT"] = str(plugin.timeout)
        # Wheels that came in the module's zip (installed into its .deps folder).
        deps = plugin.folder / ".deps"
        if deps.is_dir():
            env["PYTHONPATH"] = str(deps) + os.pathsep + env.get("PYTHONPATH", "")
        try:
            p = subprocess.run(plugin.command(), env=env, capture_output=True, text=True, timeout=plugin.timeout,
                               cwd=plugin.folder)
        except subprocess.TimeoutExpired as e:
            err = e.stderr.decode("utf-8", "replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
            tail = "\n".join(err.strip().splitlines()[-3:])
            raise RuntimeError(f"plug-in {plugin.name} ran longer than its limit of {plugin.timeout // 60} min "
                               f"(timeout_seconds of the source module) and was stopped; nothing was changed"
                               + (f". Last log lines: {tail}" if tail else "")) from None
        for line in p.stderr.splitlines()[-30:]:
            log.info("[%s] %s", name, line)
        if p.returncode != 0:
            tail = "\n".join(p.stderr.strip().splitlines()[-5:])
            raise RuntimeError(f"plug-in exited with {p.returncode}: {tail}")
        try:
            out = json.loads(p.stdout)
        except ValueError as e:
            raise RuntimeError(f"plug-in did not print one JSON object: {e}; output starts {p.stdout[:200]!r}")

        state = {**(out.get("state") or {}), "embed_model": model}
        if out.get("unchanged"):
            self.db.set_state(name, progress="no changes", version=str(out.get("version", "")),
                              root=str(out.get("root", "")), state=state)
            return

        docs = out.get("documents") or []
        existing = self.db.doc_hashes(name)
        changed = [d for d in docs if full or existing.get(d["id"], (0, ""))[1] != d["hash"]]
        gone = sorted(set(existing) - {d["id"] for d in docs})
        doc_prefix, _ = embed_prefixes(model)
        log.info("sync %s: %d documents, %d changed, %d removed", name, len(docs), len(changed), len(gone))

        self.db.delete_documents(name, gone)
        # Embedded documents are saved SAVE_BATCH at a time, in one transaction each, so a sync
        # commits a few dozen times instead of once per file. No transaction is open while
        # Ollama embeds, so chat writes never wait on it. A failure saves what was embedded.
        pending: list[tuple[dict[str, Any], list[dict[str, Any]], list[list[float]]]] = []

        def flush() -> None:
            # The vector table is checked (and created) inside save_documents, under the write
            # lock; a reset of the index since this sync started raises IndexReset there.
            if pending:
                self.db.save_documents(name, pending, generation=generation)
                pending.clear()

        try:
            for i, doc in enumerate(changed, 1):
                self.db.set_state(name, progress=f"embedding {i}/{len(changed)}")
                chunks = chunk_markdown(doc.get("text", ""))
                if not chunks:
                    continue
                vectors: list[list[float]] = []
                texts = [embed_text(doc, c, doc_prefix) for c in chunks]
                for b in range(0, len(texts), EMBED_BATCH):
                    try:
                        vectors += ollama.embed(model, texts[b:b + EMBED_BATCH], keep_alive=cfg["keep_alive"])
                    except OllamaError as e:
                        raise RuntimeError(f"embedding with '{model}' failed: {e}") from e
                pending.append((doc, chunks, vectors))
                if len(pending) >= SAVE_BATCH:
                    flush()
        except IndexReset:
            raise
        except BaseException:
            try:
                flush()                 # keep the documents already embedded
            except Exception:
                log.exception("sync %s: could not save the last embedded documents", name)
            raise
        flush()
        self.db.set_state(name, progress=f"{len(changed)} updated, {len(gone)} removed",
                          version=str(out.get("version", "")), root=str(out.get("root", "")), state=state)

    def remove_workdir(self, name: str) -> None:
        shutil.rmtree(self.workdir(name), ignore_errors=True)
        shutil.rmtree(self.upload_dir(name), ignore_errors=True)
