"""Ask modules: everything Ask can be extended with, in the shared module format
(core/modkit, docs/modules/). A module's `provides` can hold:

  sources    knowledge source types (web site, PDF, OpenAPI...): a Python or PowerShell
             script, the contract in modules/source-markdown-repo/module.yaml
  tools      MCP servers: `transport: http` with a url (Ask calls it), or `transport: stdio`
             with `runs_on: host` (the Ask host agent on the computer starts it; it reads
             the module.json files itself, see ask/agent)
  prompts    saved prompts (the Saved prompts export format), added once to Saved prompts
  reports    report templates: a Jinja template in the module's templates/ folder, given the
             same data as the standard one (choose it on the Modules page)
  delivery   where scheduled prompt answers go: the four built in (email, webhook, Apple
             Notes, Obsidian) and script channels (`entry:`) that get the answer as JSON

Modules come from: the image (/app/modules, the repo's ask/modules), the extra folders
(/sources, ./ask-sources: old source.yaml plug-ins still work), and zips installed on the
Modules page (./modules-installed/ask, active version, hash list and signature checked).
Later ones win for the same id. On / off is kept in <installed>/.state.json, which the host
agent also reads, so a tools module switched off here is not started on the computer.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:                                   # the image copies core/modkit to /app/modkit
    import modkit                      # noqa: F401
except ImportError:                    # running from the repo
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core"))
    import modkit                      # noqa: F401
from modkit import PLATFORM_API, catalog, install, manifest, runner_client, trust, versions  # noqa: E402

log = logging.getLogger("ask.modules")
HERE = Path(__file__).resolve().parent
BUILTIN_DELIVERY = ("email", "webhook", "notes", "obsidian")
ENV_REF = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(?::-([^}]*))?\}")


def expand(value: str) -> str:
    """${NAME} and ${NAME:-default} from the environment (for tool URLs and arguments)."""
    return ENV_REF.sub(lambda m: os.environ.get(m.group(1)) or (m.group(2) or ""), str(value))


@dataclass
class AskModule:
    info: manifest.ModuleInfo
    origin: str                        # built-in | extra | installed
    trust: trust.TrustReport
    enabled: bool = True
    problems: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return self.info.id

    @property
    def available(self) -> bool:
        return self.enabled and not self.problems

    def view(self, versions_list: list[str] | None = None) -> dict[str, Any]:
        return {**self.info.summary(), "origin": self.origin, "trust": self.trust.status,
                "trust_label": self.trust.label(), "signed": self.trust.signed, "enabled": self.enabled,
                "available": self.available, "problems": self.problems, "versions": versions_list or [],
                "path": str(self.info.path)}


class Registry:
    def __init__(self, builtin: list[Path], extra: list[Path], installed: Path | None, *,
                 inbox: Path | None = None, keys_dir: Path | None = None, policy: str = "allow"):
        self.builtin, self.extra = [Path(p) for p in builtin], [Path(p) for p in extra]
        self.installed, self.inbox, self.keys_dir = installed, inbox, keys_dir
        self.policy = policy if policy in trust.POLICIES else "allow"
        self.mods: dict[str, AskModule] = {}
        self.inbox_results: list[dict[str, Any]] = []
        self.pending_restart = False
        self.loaded_at = 0.0

    # -- state shared with the host agent ------------------------------------------
    def _state_file(self) -> Path | None:
        return self.installed / ".state.json" if self.installed else None

    def _state(self) -> dict[str, Any]:
        f = self._state_file()
        try:
            return json.loads(f.read_text(encoding="utf-8")) if f and f.is_file() else {}
        except (OSError, ValueError):
            return {}

    def _write_state(self, **changes: Any) -> None:
        f = self._state_file()
        if not f:
            return
        st = {**self._state(), **changes}
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(st, indent=2) + "\n", encoding="utf-8")
        except OSError as e:
            log.error("cannot save module on/off in %s: %s", f, e)

    # -- loading ----------------------------------------------------------------
    def process_inbox(self) -> list[dict[str, Any]]:
        if self.inbox and self.installed:
            try:
                self.inbox_results = install.process_inbox(self.inbox, self.installed, app="ask", policy=self.policy,
                                                           keys_dir=self.keys_dir)
            except OSError as e:
                log.error("module inbox %s: %s", self.inbox, e)
        return self.inbox_results

    def _folders(self) -> list[tuple[Path, str, bool]]:
        out: list[tuple[Path, str, bool]] = []
        for group, origin in ((self.builtin, "built-in"), (self.extra, "extra")):
            for base in group:
                if not base.is_dir():
                    continue
                for d in sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith(".")):
                    if manifest.find_manifest(d):
                        out.append((d, origin, False))
                    elif (d / "source.yaml").is_file():
                        out.append((d, origin, True))
        if self.installed:
            out += [(d, "installed", False) for d in install.active_folders(self.installed)]
        return out

    def load(self) -> dict[str, AskModule]:
        mods: dict[str, AskModule] = {}
        off = set(self._state().get("off") or [])
        host = manifest.host_os()
        for folder, origin, legacy in self._folders():
            try:
                info = manifest.load_legacy_source(folder) if legacy else manifest.load(folder, default_app="ask")
            except Exception as e:  # a broken module must not stop the others
                log.error("skipping module in %s: %s", folder, e)
                continue
            if not info.for_app("ask"):
                continue
            if origin == "installed":
                rep = trust.check(folder, self.keys_dir)
            else:
                rep = trust.TrustReport("built-in" if origin == "built-in" else "unsigned")
            m = AskModule(info, origin, rep, enabled=info.enabled_by_default)
            ok, why = trust.allowed(rep, info.runs_code, self.policy)
            if not ok:
                m.problems.append(why)
            m.problems += manifest.problems_here(info, "ask", os_name=host)
            if info.id in off or (origin == "installed" and install.is_disabled(self.installed, info.id)):
                m.enabled = False
            elif info.id in set(self._state().get("on") or []):
                m.enabled = True
            if info.id in mods:
                log.info("module %s overridden by %s", info.id, folder)
            mods[info.id] = m
        for mid, probs in manifest.check_requires({k: v.info for k, v in mods.items()}).items():
            mods[mid].problems += probs
        # A module whose required module is off or blocked is off too (chains included).
        changed = True
        while changed:
            changed = False
            for m in mods.values():
                if not m.available:
                    continue
                for need in m.info.requires:
                    dep = mods.get(need)
                    if dep and not dep.available:
                        m.problems.append(f"needs {dep.info.name} ({need}), which is off or not usable here")
                        changed = True
                        break
        self.mods = mods
        self.loaded_at = time.time()
        # Blocked modules and the platform API, for people and tools that read the state file.
        self._write_state(blocked=sorted(m.id for m in mods.values() if m.problems), platform=PLATFORM_API)
        return mods

    def set_enabled(self, mid: str, on: bool) -> AskModule:
        m = self.mods.get(mid)
        if not m:
            raise KeyError(mid)
        st = self._state()
        off, on_list = set(st.get("off") or []), set(st.get("on") or [])
        (off.discard if on else off.add)(mid)
        (on_list.add if on else on_list.discard)(mid)
        self._write_state(off=sorted(off), on=sorted(on_list))
        m.enabled = on
        self.load()        # modules that need this one follow it on or off
        return self.mods.get(mid, m)

    def active(self) -> list[AskModule]:
        return [m for m in self.mods.values() if m.available]

    def parts(self, kind: str) -> list[tuple[AskModule, dict[str, Any]]]:
        out = []
        for m in self.active():
            for item in m.info.provides.get(kind) or []:
                if isinstance(item, dict):
                    out.append((m, item))
        return out

    # -- part types ---------------------------------------------------------------
    def sources(self) -> dict[str, Any]:
        """{source type name: indexer.Plugin} from every module that is on."""
        from .indexer import Plugin
        found: dict[str, Any] = {}
        for m, s in self.parts("sources"):
            try:
                p = Plugin(name=s["name"], title=s.get("title", s["name"]), description=s.get("description", ""),
                           folder=m.info.path, runtime=s.get("runtime", "python"), entry=s["entry"],
                           timeout=int(s.get("timeout_seconds", 900)), options=s.get("options") or [],
                           version=m.info.version, module=m.id)
            except (KeyError, TypeError, ValueError) as e:
                log.error("module %s: bad source %s: %s", m.id, s, e)
                continue
            found[p.name] = p
        return found

    def http_tools(self) -> str:
        """MCP servers Ask calls over HTTP, as mcp_http_servers lines (name=url)."""
        lines = []
        for m, t in self.parts("tools"):
            if t.get("transport", "http") == "http" and t.get("name") and t.get("url"):
                url = expand(t["url"]).strip()
                if url:
                    lines.append(f"{t['name']}={url}")
        return "\n".join(lines)

    def tool_modules(self) -> dict[str, str]:
        """{MCP server name: module id} for the Tools page."""
        return {t["name"]: m.id for m, t in self.parts("tools") if t.get("name")}

    def prompt_items(self) -> list[tuple[AskModule, dict[str, Any]]]:
        """Saved prompts from prompt packs: `prompts: [{...}]` inline items, or {file: x.json}
        pointing at a Saved prompts export inside the module."""
        out = []
        for m, p in self.parts("prompts"):
            if p.get("file"):
                f = (m.info.path / str(p["file"])).resolve()
                if m.info.path not in f.parents or not f.is_file():
                    log.error("module %s: prompts file %s not found", m.id, p["file"])
                    continue
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                except ValueError as e:
                    log.error("module %s: %s is not JSON: %s", m.id, p["file"], e)
                    continue
                out += [(m, it) for it in (data.get("items") if isinstance(data, dict) else data) or [] if isinstance(it, dict)]
            else:
                out.append((m, p))
        return out

    def report_templates(self) -> list[dict[str, Any]]:
        out = []
        for m, r in self.parts("reports"):
            t = m.info.path / "templates" / str(r.get("template") or "")
            if r.get("name") and t.is_file():
                out.append({"key": f"{m.id}:{r['name']}", "module": m.id, "name": r["name"],
                            "title": r.get("title") or r["name"], "description": r.get("description", ""),
                            "folder": t.parent, "template": t.name,
                            "css": (m.info.path / r["css"]) if r.get("css") and (m.info.path / r["css"]).is_file() else None})
            else:
                log.error("module %s: report template %s not found", m.id, r.get("template"))
        return out

    def delivery(self) -> list[dict[str, Any]]:
        """Delivery channels that are on: the four built-in ones (when their module is on) and
        script channels. Each: {name, title, module, builtin, entry, folder, runtime, timeout}."""
        out = []
        for m, d in self.parts("delivery"):
            name = str(d.get("name") or "")
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,40}", name):
                continue
            builtin = name in BUILTIN_DELIVERY and m.origin == "built-in" and not d.get("entry")
            if not builtin and not d.get("entry"):
                log.error("module %s: delivery %s needs an entry script", m.id, name)
                continue
            out.append({"name": name, "title": d.get("title") or name, "module": m.id, "builtin": builtin,
                        "entry": d.get("entry", ""), "folder": m.info.path, "runtime": d.get("runtime", "python"),
                        "timeout": int(d.get("timeout_seconds", 60)), "hint": d.get("hint", ""),
                        "origin": m.origin})
        return out

    def delivery_names(self) -> set[str]:
        return {d["name"] for d in self.delivery()}


def run_delivery(channel: dict[str, Any], payload: dict[str, Any], settings: dict[str, Any] | None = None) -> str:
    """Run a script delivery channel. The script gets the answer as JSON in ASK_DELIVERY
    (title, text, markdown, html, link, schedule, status, model) and its module settings in
    ASK_DELIVERY_SETTINGS, prints one line (or {"result": "..."}) and exits 0 when sent."""
    script = Path(channel["folder"]) / channel["entry"]
    pwsh = channel["runtime"] == "pwsh" or script.suffix.lower() == ".ps1"
    mine = {"ASK_DELIVERY": json.dumps(payload), "ASK_DELIVERY_SETTINGS": json.dumps(settings or {}),
            # the one Ask folder a delivery script may write to (not in the module runner)
            "ASK_DELIVERED_DIR": str((Path(os.environ.get("ASK_DATA_DIR") or "data") / "delivered").resolve())}
    runner_url = os.environ.get("ASK_RUNNER_URL", "")
    if channel.get("origin") == "installed" and runner_client.configured(runner_url):
        mine.pop("ASK_DELIVERED_DIR")
        res = runner_client.run(runner_url, app="ask", folder=Path(channel["folder"]), script=channel["entry"],
                                runtime="pwsh" if pwsh else "python", env=mine, timeout=channel["timeout"])
        r = subprocess.CompletedProcess([], res.get("returncode", 1), res.get("stdout", ""), res.get("stderr", ""))
        return _delivery_result(channel, r)
    cmd = ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(script)] if pwsh else [sys.executable, str(script)]
    # Installed (community) modules get only what they need, not Ask's own keys and tokens.
    if channel.get("origin") == "installed":
        env = {k: os.environ[k] for k in ("PATH", "LANG", "HOME", "TZ") if k in os.environ} | mine
    else:
        env = {**os.environ, **mine}
    deps = Path(channel["folder"]) / ".deps"
    if deps.is_dir():
        env["PYTHONPATH"] = str(deps) + os.pathsep + env.get("PYTHONPATH", "")
    try:
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=channel["timeout"], cwd=channel["folder"])
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{channel['title']}: no answer after {channel['timeout']} s") from None
    except FileNotFoundError as e:
        raise RuntimeError(f"{channel['title']}: cannot start {cmd[0]} ({e})") from None
    return _delivery_result(channel, r)


def _delivery_result(channel: dict[str, Any], r: subprocess.CompletedProcess) -> str:
    if r.returncode != 0:
        raise RuntimeError(f"{channel['title']}: " + ((r.stderr or r.stdout).strip().splitlines() or ["failed"])[-1][:300])
    out = r.stdout.strip()
    try:
        d = json.loads(out)
        out = str(d.get("result") or "") if isinstance(d, dict) else out
    except ValueError:
        out = (out.splitlines() or [""])[-1]
    return out or f"{channel['title']}: sent"


__all__ = ["AskModule", "Registry", "run_delivery", "expand", "PLATFORM_API", "catalog", "install", "manifest",
           "trust", "versions"]
