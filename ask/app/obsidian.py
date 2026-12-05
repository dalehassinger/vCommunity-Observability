"""Obsidian: Ask answers saved as Markdown notes in an Obsidian vault folder.

An Obsidian note is just a .md file, so Ask writes it straight into the folder (no host agent,
no Obsidian plug-in). docker-compose mounts one folder writable at /obsidian-rw:
OBSIDIAN_WRITE_ROOT in .env, default OBSIDIAN_VAULT (the vault itself). Setting obsidian_path
(Settings > Obsidian notes folder) is the Mac path of the folder notes go in; it can be changed
any time as long as it is inside that writable folder. Empty = "<OBSIDIAN_VAULT>/Notes".
Used by the "Save to Obsidian" button under answers and by scheduled prompts (Send to: Obsidian).

Ask only ever creates new .md files there: a note is never overwritten (a second note with the
same title gets " 2", " 3", ...), and the path can't leave the writable folder (.., links).
Setting obsidian_vault is the vault name for the "Open in Obsidian" link (empty = last folder
name of OBSIDIAN_VAULT)."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from urllib.parse import quote

ROOT = os.environ.get("ASK_OBSIDIAN_DIR", "/obsidian-rw")
# Host paths compose was given (empty when not set in .env).
HOST_ROOT = os.environ.get("ASK_OBSIDIAN_WRITE_HOST", "").strip().rstrip("/")
HOST_VAULT = os.environ.get("ASK_OBSIDIAN_VAULT_HOST", "").strip().rstrip("/")
HOST_HOME = os.environ.get("ASK_HOST_HOME", "").strip().rstrip("/")
DEFAULT_SUB = "Notes"

# Characters Obsidian (or macOS / Windows) won't take in a file name, or that break [[links]].
_BAD = re.compile(r'[\\/:*?"<>|#^\[\]\x00-\x1f]')


def configured() -> bool:
    """True when a writable folder is mounted (OBSIDIAN_WRITE_ROOT or OBSIDIAN_VAULT set)."""
    return bool(HOST_ROOT) and os.path.isdir(ROOT) and os.access(ROOT, os.W_OK)


def default_path() -> str:
    base = HOST_VAULT or HOST_ROOT
    return f"{base}/{DEFAULT_SUB}" if base else ""


def notes_path(cfg: dict) -> str:
    """The notes folder as a Mac path (the setting, else <vault>/Notes)."""
    p = (cfg.get("obsidian_path") or "").strip().rstrip("/")
    if p.startswith("~") and HOST_HOME:
        p = HOST_HOME + p[1:]
    return p or default_path()


def safe_name(title: str) -> str:
    name = _BAD.sub(" ", title or "")
    name = " ".join(name.split()).strip(" .")
    return name[:120].rstrip(" .") or "vCommunity Ask answer"


def to_container(host_path: str) -> tuple[Path, str]:
    """(folder in the container, path relative to the writable root) for a Mac path.
    A path relative to nothing (no leading /) counts from the writable root.
    Raises RuntimeError when it is outside the writable folder."""
    hp = (host_path or "").strip().rstrip("/")
    if not hp.startswith("/"):
        rel = hp
    elif hp == HOST_ROOT:
        rel = ""
    elif HOST_ROOT and hp.startswith(HOST_ROOT + "/"):
        rel = hp[len(HOST_ROOT) + 1:]
    else:
        raise RuntimeError(f"{host_path} is outside the folder Ask may write to ({HOST_ROOT or 'none set'}). "
                           "Pick a folder inside it, or set OBSIDIAN_WRITE_ROOT in .env and restart Ask.")
    parts = [x for x in rel.split("/") if x and x != "."]
    if any(x == ".." for x in parts):
        raise RuntimeError("The Obsidian notes folder can't contain '..'.")
    root = Path(ROOT)
    folder = root.joinpath(*parts) if parts else root
    # Follow any links that already exist: the result must still be inside the writable root.
    real_root = os.path.realpath(root)
    existing = folder
    while not existing.exists() and existing != root:
        existing = existing.parent
    real = os.path.realpath(existing)
    if real != real_root and not real.startswith(real_root + os.sep):
        raise RuntimeError("The Obsidian notes folder points outside the writable folder (a link?).")
    return folder, "/".join(parts)


def vault_link(cfg: dict, host_folder: str, name: str) -> str:
    """obsidian://open?vault=<name>&file=<path in vault, no .md>, or "" when not inside the vault."""
    vault_dir = HOST_VAULT or HOST_ROOT
    vault = (cfg.get("obsidian_vault") or "").strip() or os.path.basename(vault_dir)
    if not vault or not vault_dir:
        return ""
    if host_folder == vault_dir:
        rel = ""
    elif host_folder.startswith(vault_dir + "/"):
        rel = host_folder[len(vault_dir) + 1:]
    else:
        return ""
    path = "/".join(p for p in (rel, name[:-3] if name.endswith(".md") else name) if p)
    return "obsidian://open?vault=" + quote(vault, safe="") + "&file=" + quote(path, safe="")


def note_text(markdown: str, *, link: str = "", footer: str = "", tags: tuple[str, ...] = ("vcommunity-ask",),
              extra: dict | None = None) -> str:
    """YAML front matter (properties in Obsidian) + the answer Markdown + a small footer."""
    fm = ["---", "created: " + time.strftime("%Y-%m-%dT%H:%M:%S"), "source: vCommunity Ask"]
    if link:
        fm.append(f'ask_link: "{link}"')
    for k, v in (extra or {}).items():
        v = " ".join(str(v).split()).replace('"', "'")
        fm.append(f'{k}: "{v}"')
    if tags:
        fm.append("tags:")
        fm += [f"  - {t}" for t in tags]
    fm.append("---")
    body = (markdown or "").strip()
    tail = []
    if link:
        tail.append(f"[Open in vCommunity Ask]({link})")
    if footer:
        tail.append(footer)
    if tail:
        body += "\n\n---\n*" + " · ".join(tail) + "*"
    return "\n".join(fm) + "\n\n" + body + "\n"


def save(cfg: dict, title: str, markdown: str, link: str = "", footer: str = "", extra: dict | None = None) -> dict:
    """Write the note. Returns {"result", "path" (Mac path of the note), "open" (obsidian:// link)}.
    Raises RuntimeError with a plain reason."""
    if not HOST_ROOT:
        raise RuntimeError("No Obsidian vault: set OBSIDIAN_VAULT (or OBSIDIAN_WRITE_ROOT) in .env "
                           "and restart Ask (docker compose up -d).")
    if not os.path.isdir(ROOT):
        raise RuntimeError(f"The Obsidian folder is not mounted at {ROOT}; run docker compose up -d.")
    host_folder = notes_path(cfg)
    if not host_folder.startswith("/"):
        host_folder = f"{HOST_ROOT}/{host_folder}".rstrip("/")
    folder, _ = to_container(host_folder)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise RuntimeError(f"Can't make the folder {host_folder} ({e.strerror or e}). Is the mount read-only?") from None
    base = safe_name(title)
    text = note_text(markdown, link=link, footer=footer, extra=extra)
    for n in range(1, 200):
        name = base + (f" {n}" if n > 1 else "") + ".md"
        try:
            # "x": create only, never overwrite one of Dale's notes.
            with open(folder / name, "x", encoding="utf-8") as f:
                f.write(text)
            break
        except FileExistsError:
            continue
        except OSError as e:
            raise RuntimeError(f"Can't write the note ({e.strerror or e}). Is the mount read-only?") from None
    else:
        raise RuntimeError("Too many notes with this title already.")
    short = os.path.basename(host_folder) or host_folder
    return {"result": f"saved to Obsidian ({short}/{name})", "path": f"{host_folder}/{name}",
            "open": vault_link(cfg, host_folder, name)}
