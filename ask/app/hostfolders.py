"""Local folders: folders of the computer that runs Ask, mounted read-only into the container.

Ask runs in a container, so a path on the computer (a Mac path such as /Users/you/Documents/notes)
does not exist inside it. docker-compose.yml mounts a few folders once:

  ASK_SHARE_1 .. ASK_SHARE_4 (.env)   ->  /host/1 .. /host/4   (shared roots, e.g. ~/Documents, iCloud)
  OBSIDIAN_VAULT (.env)               ->  /obsidian
  ./ask-knowledge                     ->  /knowledge
  ./exports                           ->  /exports

Any folder under a shared root can then be picked in the UI (Knowledge sources -> Browse) or typed
as the computer's path: to_container() turns it into the path inside the container before a plug-in
runs. Sources keep the path as typed, so they read the same as on the computer.
"""
from __future__ import annotations

import os
import posixpath
from pathlib import Path
from typing import Any

SLOTS = 4                  # ASK_SHARE_1 .. ASK_SHARE_4, mounted at /host/1 .. /host/4
MAX_DIRS = 1000            # folders listed at once by browse()
KINDS = {"md": (".md", ".markdown"), "pdf": (".pdf",), "spec": (".json", ".yaml", ".yml"),
         "sheet": (".xlsx", ".xlsm", ".csv")}


def _clean(p: str | None) -> str:
    p = (p or "").strip().strip('"').strip("'").strip()
    if len(p) > 1:
        p = p.rstrip("/")
    return p


def host_home() -> str:
    """The user's home folder on the computer (compose passes ${HOME} as ASK_HOST_HOME)."""
    return _clean(os.environ.get("ASK_HOST_HOME"))


def roots() -> list[dict[str, Any]]:
    """The mounted folders: label, host path ('' = only known by its container path), container path,
    whether it exists in the container, and how it is set up."""
    out: list[dict[str, Any]] = []
    for n in range(1, SLOTS + 1):
        host = _clean(os.environ.get(f"ASK_SHARE_{n}"))
        if host:
            out.append({"key": f"share{n}", "label": os.path.basename(host) or host, "host": host,
                        "container": f"/host/{n}", "setting": f"ASK_SHARE_{n}"})
    vault = _clean(os.environ.get("OBSIDIAN_VAULT"))
    if vault:
        out.append({"key": "obsidian", "label": "Obsidian vault", "host": vault, "container": "/obsidian",
                    "setting": "OBSIDIAN_VAULT"})
    out.append({"key": "knowledge", "label": "ask-knowledge (in the repo)", "host": "", "container": "/knowledge",
                "setting": "./ask-knowledge"})
    out.append({"key": "exports", "label": "Dashboard exports", "host": "", "container": "/exports",
                "setting": "./exports"})
    for r in out:
        r["exists"] = Path(r["container"]).is_dir()
        r["path"] = r["host"] or r["container"]   # what the UI shows and saves
    return out


def _expand(p: str) -> str:
    p = _clean(p)
    home = host_home()
    if home and (p == "~" or p.startswith("~/")):
        p = home + p[1:]
    return p


def _under(p: str, prefix: str) -> str | None:
    """The rest of p below prefix ('' when equal), or None when p is not under it."""
    if p == prefix:
        return ""
    if p.startswith(prefix + "/"):
        return p[len(prefix):]
    return None


def to_container(p: str | None) -> str:
    """A path as typed (computer path, ~/..., or container path) -> the path inside the container.
    Paths that no shared root covers are returned unchanged (cleaned)."""
    p = _expand(p or "")
    if not p:
        return p
    best = None
    for r in roots():
        if r["host"]:
            rest = _under(p, r["host"])
            if rest is not None and (best is None or len(r["host"]) > len(best[0])):
                best = (r["host"], r["container"] + rest)
    return best[1] if best else p


def to_display(container_path: str) -> str:
    """A container path -> the computer's path when its root has one (for the UI)."""
    c = _clean(container_path)
    for r in roots():
        rest = _under(c, r["container"])
        if rest is not None:
            return (r["host"] or r["container"]) + rest
    return c


def _root_of(container_path: str) -> dict[str, Any] | None:
    real = os.path.realpath(container_path)
    for r in roots():
        base = os.path.realpath(r["container"])
        if real == base or real.startswith(base.rstrip("/") + "/"):
            return r
    return None


def explain_missing(p: str) -> str:
    """Why a folder can't be read, for error messages."""
    shown = _clean(p)
    c = to_container(p)
    if c != _expand(p):
        return (f"'{shown}' is under a shared folder but does not exist in the container ({c}). Check the spelling, "
                "and that the files are downloaded (iCloud can keep them only in the cloud).")
    looks_host = shown.startswith(("/Users/", "~", "/home/", "/Volumes/")) or ":\\" in shown
    if looks_host:
        return (f"'{shown}' is a path on your computer that no shared folder covers. Ask runs in a container and only "
                "sees folders mounted into it: add the folder (or one above it) as ASK_SHARE_1..4 in .env, run "
                "docker compose up -d vco-ask, then pick it with Browse. Settings -> Local folders lists what is shared.")
    return (f"'{shown}' does not exist in the container. Use Browse to pick a folder, or see Settings -> Local folders "
            "for the shared folders.")


def browse(path: str | None = None, show_hidden: bool = False) -> dict[str, Any]:
    """Folders for the picker. No path: the roots. Else the sub-folders of path (computer or container
    path), which must be inside one of the roots."""
    if not _clean(path):
        return {"path": "", "parent": None, "roots": roots(), "dirs": [], "files": {}}
    c = to_container(path)
    root = _root_of(c) if os.path.isdir(c) else None
    if not root:
        raise LookupError(explain_missing(path or "") if not os.path.isdir(c)
                          else f"'{_clean(path)}' is not inside a shared folder (Settings -> Local folders).")
    dirs, files = [], {k: 0 for k in KINDS}
    truncated = False
    try:
        entries = sorted(os.scandir(c), key=lambda e: e.name.lower())
    except PermissionError:
        raise LookupError(f"'{_clean(path)}' can't be read in the container (permission denied). On a Mac, give "
                          "Rancher Desktop or Docker Desktop access in System Settings -> Privacy & Security.") from None
    for e in entries:
        if e.name.startswith(".") and not show_hidden:
            continue
        try:
            if e.is_dir():
                if len(dirs) >= MAX_DIRS:
                    truncated = True
                    continue
                dirs.append({"name": e.name, "path": to_display(posixpath.join(c, e.name))})
            elif e.is_file():
                low = e.name.lower()
                for k, exts in KINDS.items():
                    if low.endswith(exts):
                        files[k] += 1
        except OSError:
            continue
    real_c, real_root = os.path.realpath(c), os.path.realpath(root["container"])
    parent = None if real_c == real_root else to_display(posixpath.dirname(c))
    return {"path": to_display(c), "container": c, "root": root, "parent": parent, "dirs": dirs, "files": files,
            "truncated": truncated}
