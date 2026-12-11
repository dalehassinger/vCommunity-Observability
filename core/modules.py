"""Discover and validate Observability modules.

A module is a folder with module.yaml or module.json (the shared format in core/modkit,
see docs/modules/). The manifest is language-neutral: collectors are .py or .ps1 scripts,
and API routes and dashboards are declared as data so most modules need no web code.

Modules come from three places, later ones winning for the same id:
  built-in    /app/modules in the image (the repo's modules/ folder)
  extra       /modules (./extra-modules), dropped in by hand, as before
  installed   the active version of each zip installed on the Modules page
              (./modules-installed/observability), checked against its hash list and
              signature at every start
"""

from __future__ import annotations

import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


from .modkit import manifest as modkit_manifest
from .modkit import install as modkit_install
from .modkit import trust as modkit_trust

log = logging.getLogger("vco.modules")

IDENT = re.compile(r"^[a-z][a-z0-9_]*$")
SLUG = re.compile(r"^[a-z][a-z0-9-]*$")
COLUMN_TYPES = {"text": "TEXT", "integer": "INTEGER", "real": "REAL"}
INTERPRETERS = {".py": "python", ".ps1": "powershell"}


@dataclass
class Collector:
    name: str
    script: Path
    language: str
    interval_minutes: int
    timeout_seconds: int
    connections: list[str]
    tables: list[str]


@dataclass
class Service:
    """A long-running script the core keeps alive while its module is on (a syslog
    listener, a message-queue consumer...). Unlike a collector it is not scheduled: the
    core starts it, restarts it when it exits, and stops it when the module is switched
    off or vCommunity Observability is paused. .py or .ps1, like collectors."""
    name: str
    script: Path
    language: str
    restart_seconds: int = 5


@dataclass
class Module:
    name: str
    version: str
    description: str
    path: Path
    manifest: dict[str, Any]
    collectors: list[Collector]
    tables: dict[str, dict[str, Any]]
    api: list[dict[str, Any]]
    dashboards: list[dict[str, Any]]
    exports: list["Export"] = field(default_factory=list)
    services: list[Service] = field(default_factory=list)
    # Optional Python file with register(app, ctx): extra pages and JSON routes for
    # modules that need more than read-only queries (search, forms). See core/extensions.py.
    web: Path | None = None
    enabled: bool = True
    settings: dict[str, Any] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    # From the shared manifest (core/modkit): display name, app, os, license, permissions...
    info: modkit_manifest.ModuleInfo | None = None
    origin: str = "built-in"          # built-in | extra | installed
    trust: modkit_trust.TrustReport | None = None

    @property
    def title(self) -> str:
        return self.info.name if self.info else self.name

    @property
    def runs_code(self) -> bool:
        return self.info.runs_code if self.info else True

    @property
    def available(self) -> bool:
        return self.enabled and not self.problems

    @property
    def languages(self) -> list[str]:
        return sorted({c.language for c in self.collectors} | {s.language for s in self.services})


@dataclass
class Export:
    """A file a module can produce on demand (XLSX, CSV, a report...).

    The script reads the module's SQLite file (VCO_DB, opened read-only) and
    writes the file to VCO_OUTPUT_FILE. URL query parameters arrive as JSON in
    VCO_PARAMS and can be used in the filename as {name}.
    """
    name: str
    title: str
    script: Path
    language: str
    filename: str
    media_type: str
    timeout_seconds: int
    params: list[str]


class ManifestError(ValueError):
    pass


def _check_sql(sql: str, where: str) -> None:
    head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
    if head not in {"SELECT", "WITH"}:
        raise ManifestError(f"{where}: only SELECT/WITH queries are allowed")


def parse_manifest(folder: Path) -> Module:
    folder = folder.resolve()
    try:
        info = modkit_manifest.load(folder, default_app="observability")
    except modkit_manifest.ManifestError as e:
        raise ManifestError(str(e)) from None
    if not info.for_app("observability"):
        raise ManifestError(f"made for the {info.app} app")
    # Parts live under provides: (older manifests had them at the top level).
    data = info.provides
    name = info.id

    tables: dict[str, dict[str, Any]] = {}
    for tname, tdef in (data.get("tables") or {}).items():
        if not IDENT.match(tname):
            raise ManifestError(f"table '{tname}' is not a valid identifier")
        cols = tdef.get("columns") or {}
        for cname, ctype in cols.items():
            if not IDENT.match(cname) or ctype not in COLUMN_TYPES:
                raise ManifestError(f"table {tname}: bad column {cname}: {ctype}")
        mode = tdef.get("mode", "snapshot")
        if mode not in {"snapshot", "append"}:
            raise ManifestError(f"table {tname}: mode must be snapshot or append")
        indexes = []
        for ix in tdef.get("indexes") or []:
            ix = [ix] if isinstance(ix, str) else list(ix)
            for cname in ix:
                if cname not in cols and cname != "collected_at":
                    raise ManifestError(f"table {tname}: index column {cname} is not a column")
            if ix:
                indexes.append(ix)
        tables[tname] = {**tdef, "mode": mode, "columns": cols, "indexes": indexes}

    collectors: list[Collector] = []
    for c in data.get("collectors") or []:
        script = folder / c["script"]
        lang = INTERPRETERS.get(script.suffix.lower())
        if lang is None:
            raise ManifestError(f"collector {c['name']}: script must be .py or .ps1")
        if not script.exists():
            raise ManifestError(f"collector {c['name']}: {c['script']} not found")
        for t in c.get("tables", []):
            if t not in tables:
                raise ManifestError(f"collector {c['name']}: unknown table {t}")
        collectors.append(
            Collector(
                name=c["name"],
                script=script,
                language=lang,
                interval_minutes=int(c.get("interval_minutes", 15)),
                timeout_seconds=int(c.get("timeout_seconds", 300)),
                connections=list(c.get("connections", [])),
                tables=list(c.get("tables", [])),
            )
        )

    api = data.get("api") or []
    for route in api:
        if not str(route.get("path", "")).startswith("/"):
            raise ManifestError(f"api path {route.get('path')} must start with /")
        if "query" in route:
            _check_sql(route["query"], f"api {route['path']}")
        elif route.get("table") not in tables:
            raise ManifestError(f"api {route['path']}: needs a known table or a query")

    dashboards = data.get("dashboards") or []
    for dash in dashboards:
        if not SLUG.match(dash.get("slug", "")):
            raise ManifestError(f"dashboard slug '{dash.get('slug')}' is invalid")
        if dash.get("template"):
            # Custom page: a Jinja template shipped in the module's templates/
            # folder, fed by named read-only queries. For layouts the widget
            # grid can't express (trees, object pages, tabs).
            if not (folder / "templates" / dash["template"]).is_file():
                raise ManifestError(f"dashboard {dash['slug']}: templates/{dash['template']} not found")
            for qname, sql in (dash.get("queries") or {}).items():
                if not IDENT.match(qname):
                    raise ManifestError(f"dashboard {dash['slug']}: bad query name {qname}")
                _check_sql(sql, f"dashboard {dash['slug']} query {qname}")
            continue
        for w in dash.get("widgets", []):
            if w.get("type") not in {"kpi", "bar", "table"}:
                raise ManifestError(f"dashboard {dash['slug']}: unknown widget {w.get('type')}")
            _check_sql(w.get("query", ""), f"dashboard {dash['slug']}")

    exports: list[Export] = []
    for e in data.get("exports") or []:
        if not IDENT.match(str(e.get("name", ""))):
            raise ManifestError(f"export '{e.get('name')}' must be a lowercase identifier")
        script = folder / str(e.get("script", ""))
        lang = INTERPRETERS.get(script.suffix.lower())
        if lang is None or not script.is_file():
            raise ManifestError(f"export {e['name']}: script must be an existing .py or .ps1 file")
        exports.append(Export(
            name=e["name"], title=e.get("title", e["name"]), script=script, language=lang,
            filename=str(e.get("filename", f"{name}-{e['name']}")),
            media_type=str(e.get("media_type", "application/octet-stream")),
            timeout_seconds=int(e.get("timeout_seconds", 120)),
            params=[str(p) for p in e.get("params", [])],
        ))

    services: list[Service] = []
    for sv in data.get("services") or []:
        if not IDENT.match(str(sv.get("name", ""))):
            raise ManifestError(f"service '{sv.get('name')}' must be a lowercase identifier")
        script = folder / str(sv.get("script", ""))
        lang = INTERPRETERS.get(script.suffix.lower())
        if lang is None or not script.is_file():
            raise ManifestError(f"service {sv['name']}: script must be an existing .py or .ps1 file")
        services.append(Service(name=sv["name"], script=script, language=lang,
                                restart_seconds=max(1, int(sv.get("restart_seconds", 5)))))

    web = None
    if data.get("web"):
        web = folder / str(data["web"])
        if web.suffix != ".py" or not web.is_file():
            raise ManifestError(f"web: {data['web']} must be an existing .py file")

    return Module(
        name=name,
        version=info.version,
        description=info.description,
        path=folder,
        manifest=info.raw,
        collectors=collectors,
        tables=tables,
        api=api,
        dashboards=dashboards,
        exports=exports,
        services=services,
        web=web,
        enabled=info.enabled_by_default,
        info=info,
    )


def module_folders(base: Path) -> list[Path]:
    return sorted({m.parent for n in modkit_manifest.MANIFEST_NAMES for m in base.glob(f"*/{n}")})


def discover(dirs: list[Path], overrides: dict[str, dict[str, Any]], *, installed: Path | None = None,
             keys_dir: Path | None = None, policy: str = "allow") -> dict[str, Module]:
    """Built-in and extra folders first (dirs, in order), then installed zips."""
    found: dict[str, Module] = {}
    sources: list[tuple[Path, str]] = []
    for i, base in enumerate(dirs):
        if base.is_dir():
            origin = "built-in" if i == 0 else "extra"
            sources += [(f, origin) for f in module_folders(base)]
    if installed is not None:
        sources += [(f, "installed") for f in modkit_install.active_folders(installed)]
    host = modkit_manifest.host_os()
    for folder, origin in sources:
        try:
            mod = parse_manifest(folder)
        except Exception as exc:  # a broken module must not stop the others
            log.error("skipping module in %s: %s", folder, exc)
            continue
        mod.origin = origin
        if origin == "installed":
            mod.trust = modkit_trust.check(folder, keys_dir)
            ok, why = modkit_trust.allowed(mod.trust, mod.runs_code, policy)
            if not ok:
                log.error("not loading %s %s: %s", mod.name, mod.version, why)
                mod.problems.append(why)
            if modkit_install.is_disabled(installed, mod.name):
                mod.enabled = False
        else:
            mod.trust = modkit_trust.TrustReport("built-in" if origin == "built-in" else "unsigned")
        mod.problems += modkit_manifest.problems_here(mod.info, "observability", os_name=host) if mod.info else []
        if mod.name in found:
            # Later folders (the mounted /modules volume, then installed zips) override
            # built-in copies, which is how a patched module is dropped in.
            log.info("module %s overridden by %s", mod.name, folder)
        override = overrides.get(mod.name) or {}
        if "enabled" in override:
            mod.enabled = bool(override["enabled"])
        defaults = {s["key"]: s.get("default") for s in (mod.info.settings if mod.info else []) if "default" in s}
        mod.settings = {**defaults, **(override.get("settings") or {})}
        if "powershell" in mod.languages + [e.language for e in mod.exports] and not shutil.which("pwsh"):
            mod.problems.append("PowerShell (pwsh) is not installed; use the core-pwsh image")
        found[mod.name] = mod
    if found:
        infos = {m.name: m.info for m in found.values() if m.info}
        for mid, probs in modkit_manifest.check_requires(infos).items():
            found[mid].problems += probs
    return found
