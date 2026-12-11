"""FastAPI application: REST API for MP Builder plus the dashboard UI.

Everything the UI needs (CSS, no JS frameworks, no CDN) ships inside the image,
so the app works the same at connected and dark sites.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.security import APIKeyHeader
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import CORE_API, CORE_VERSION
from .config import Config, load_config
from .connections import LABELS, as_bool, fields_for, test_connection
from . import control, perfstat
from . import export_schedule as xs
from .modkit import PLATFORM_API
from .modkit import catalog as modkit_catalog
from .modkit import install as modkit_install
from .modkit import manifest as modkit_manifest
from .modkit import versions as modkit_versions
from .modules import Module, discover
from .runner import run_collector, run_export
from .services import ServiceManager
from .storage import Storage, utcnow
from .vcenters import mirror_primary, normalize_vcenter, valid_id

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("vco")
HERE = Path(__file__).parent
def asset_version(*folders: Path) -> str:
    """Short fingerprint of the static files (names, sizes, times). Added to script and
    stylesheet URLs as ?v=..., so browsers fetch new files after an update instead of
    running a cached copy."""
    import hashlib
    h = hashlib.sha1()
    for folder in folders:
        for p in sorted(Path(folder).rglob("*")):
            if p.is_file():
                st = p.stat()
                h.update(f"{p.relative_to(folder)}:{st.st_size}:{st.st_mtime_ns};".encode())
    return h.hexdigest()[:10]

REPO_URL = "https://github.com/dalehassinger/vCommunity-Observability"

# Apple HomeView Auto-cycle: seconds each page shows (Settings page, app_settings homeview.cycle_seconds).
HOMEVIEW_CYCLE_DEFAULT = 20
HOMEVIEW_CYCLE_MIN = 5
HOMEVIEW_CYCLE_MAX = 3600
# Apple HomeView pages in their default order (Settings page can reorder and hide them:
# app_settings homeview.order = comma list of ids, homeview.hidden = comma list of ids).
HOMEVIEW_PAGES = [("home", "Home"), ("lab", "Lab"), ("hosts", "Hosts"), ("vms", "VMs"), ("storage", "Storage"),
                  ("clusters", "Clusters"), ("health", "Health"), ("github", "GitHub"), ("ask", "Ask")]


def find_readme() -> Path | None:
    """README.md for the About page: /app/README.md in the image, the repo root otherwise."""
    for p in (os.environ.get("VCO_README"), HERE.parent / "README.md"):
        if p and Path(p).is_file():
            return Path(p)
    return None


class LazyQueries:
    """Named dashboard queries that run only when a template reads them, so a
    page can declare many queries (one per sheet, say) and pay for one."""

    def __init__(self, storage: Storage, module: str, queries: dict[str, str], errors: list[str]):
        self._storage, self._module, self._queries, self._errors = storage, module, queries, errors
        self._cache: dict[str, list[dict[str, Any]]] = {}

    def __getitem__(self, name: str) -> list[dict[str, Any]]:
        if name not in self._queries:
            raise KeyError(name)
        if name not in self._cache:
            try:
                self._cache[name] = self._storage.query(self._module, self._queries[name])
            except Exception as exc:
                self._cache[name] = []
                self._errors.append(f"{name}: {exc}")
        return self._cache[name]

    def __getattr__(self, name: str) -> list[dict[str, Any]]:
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None

    def __contains__(self, name: object) -> bool:
        return name in self._queries

    def get(self, name: str, default: Any = None) -> Any:
        return self[name] if name in self._queries else default

    def keys(self):
        return self._queries.keys()


class Core:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.storage = Storage(cfg.data_dir)
        # Zips dropped into the inbox are installed before the modules load.
        self.inbox_results: list[dict] = []
        self.pending_restart = False
        if cfg.inbox_dir and cfg.installed_dir:
            try:
                self.inbox_results = modkit_install.process_inbox(
                    cfg.inbox_dir, cfg.installed_dir, app="observability", policy=cfg.unsigned_policy,
                    keys_dir=cfg.trusted_keys_dir)
                for row in self.inbox_results:
                    (log.info if row["ok"] else log.error)("inbox %s: %s", row["zip"], row.get("error") or "installed")
            except OSError as e:
                log.error("module inbox %s: %s", cfg.inbox_dir, e)
        self.modules: dict[str, Module] = discover(
            cfg.modules_dirs, cfg.modules, installed=cfg.installed_dir, keys_dir=cfg.trusted_keys_dir,
            policy=cfg.unsigned_policy)
        self.scheduler = BackgroundScheduler(timezone="UTC")
        self.services = ServiceManager(cfg, self.modules)
        # Extra numbers for the Performance dashboard, added by module web extensions
        # (ctx.add_perf): name -> function returning a dict.
        self.perf_extras: dict[str, Any] = {}
        # One lock per collector: a manual "Run collectors now" and the scheduled run of the
        # same collector never overlap (both would write the same tables).
        self._run_locks: dict[tuple[str, str], threading.Lock] = {}
        self._run_locks_guard = threading.Lock()
        self.running: set[tuple[str, str]] = set()
        # Normalize vcenter to always expose instances[] (file may still be flat).
        if "vcenter" in cfg.connections:
            cfg.connections["vcenter"] = mirror_primary(normalize_vcenter(cfg.connections["vcenter"]))
        # Connection details as config.yaml/.env give them, kept for "Reset".
        self.file_connections = {
            k: ({**v, "instances": [dict(i) for i in v["instances"]]} if isinstance(v.get("instances"), list) else dict(v))
            for k, v in cfg.connections.items()
        }
        for name, values in self.storage.connection_settings().items():
            if name in cfg.connections and name != "vcenter":
                cfg.connections[name].update(values)
        # UI-managed vCenter list wins over config.yaml when any row was saved.
        ui_vcs = self.storage.vcenter_instances()
        if ui_vcs:
            cfg.connections["vcenter"] = mirror_primary([
                {**row, "enabled": bool(row.get("enabled", 1))} for row in ui_vcs
            ])
        elif "vcenter" in cfg.connections:
            # Flat field overlays from the old single-card Settings form still apply.
            saved_vc = self.storage.connection_settings().get("vcenter") or {}
            if saved_vc:
                flat = {**{k: v for k, v in cfg.connections["vcenter"].items() if k != "instances"}, **saved_vc}
                cfg.connections["vcenter"] = mirror_primary(normalize_vcenter(flat))
        intervals = self.storage.collector_intervals()
        # Precedence: module.yaml default < config.yaml < switch set in the UI/API.
        saved = self.storage.module_states()
        for mod in self.modules.values():
            if mod.name in saved:
                mod.enabled = saved[mod.name]
            for c in mod.collectors:
                c.interval_minutes = intervals.get((mod.name, c.name), c.interval_minutes)
            self.storage.ensure_schema(mod)
        self._apply_order(self.storage.module_order())

    def _apply_order(self, names: list[str]) -> None:
        """Reorder modules: saved order first, any new modules after, A-Z."""
        rank = {n: i for i, n in enumerate(names)}
        ordered = sorted(self.modules.values(), key=lambda m: (rank.get(m.name, len(rank)), m.name))
        self.modules = {m.name: m for m in ordered}

    def set_order(self, names: list[str]) -> None:
        self._apply_order(names)
        self.storage.set_module_order(list(self.modules))

    def move(self, name: str, step: int) -> None:
        names = list(self.modules)
        i = names.index(name)
        j = max(0, min(len(names) - 1, i + step))
        names.insert(j, names.pop(i))
        self.set_order(names)

    def start(self) -> None:
        # Jobs exist for every runnable module; disabled ones are skipped at run
        # time, so a module can be switched on or off without a restart.
        for mod in self.modules.values():
            if mod.problems:
                continue
            for c in mod.collectors:
                self.scheduler.add_job(
                    self._scheduled_run, "interval", minutes=c.interval_minutes,
                    args=[mod, c], id=f"{mod.name}:{c.name}", max_instances=1, coalesce=True,
                )
        for sched in self.storage.export_schedules():
            if sched["enabled"]:
                self.schedule_export(sched)
        self.scheduler.start()
        self.services.start()
        # First collection right away, in the background, so startup stays fast.
        threading.Thread(target=self.run_all, daemon=True).start()

    def _scheduled_run(self, mod: Module, c) -> None:
        # Settings → Apps on / off: a paused Observability collects nothing.
        if mod.available and control.is_on("observability"):
            self.run_one(mod, c)

    def run_one(self, mod: Module, c) -> dict:
        """Run one collector unless that collector is already running (then skip it)."""
        key = (mod.name, c.name)
        with self._run_locks_guard:
            lock = self._run_locks.setdefault(key, threading.Lock())
        if not lock.acquire(blocking=False):
            log.info("%s/%s is already running; this run is skipped", mod.name, c.name)
            return {"status": "running", "module": mod.name, "collector": c.name}
        self.running.add(key)
        try:
            return run_collector(self.cfg, self.storage, mod, c)
        finally:
            self.running.discard(key)
            lock.release()

    def is_running(self, mod: Module) -> bool:
        return any(m == mod.name for m, _ in self.running)

    def run_all(self) -> None:
        if not control.is_on("observability"):
            log.info("vCommunity Observability is paused (Settings): no collection")
            return
        for mod in self.modules.values():
            if mod.available:
                self.run_module(mod)

    def run_module(self, mod: Module) -> list[dict]:
        if not control.is_on("observability"):
            return []
        return [self.run_one(mod, c) for c in mod.collectors]

    def set_connection(self, name: str, values: dict[str, str]) -> None:
        self.storage.set_connection_settings(name, values)
        self.cfg.connections[name].update(values)
        log.info("connection %s updated from the UI (%s)", name, ", ".join(sorted(values)))

    def reset_connection(self, name: str) -> None:
        self.storage.reset_connection_settings(name)
        raw = self.file_connections.get(name, {})
        self.cfg.connections[name] = (
            {**raw, "instances": [dict(i) for i in raw["instances"]]}
            if isinstance(raw.get("instances"), list) else dict(raw)
        )
        log.info("connection %s reset to config.yaml", name)

    def apply_vcenters(self, instances: list[dict[str, Any]]) -> None:
        self.storage.set_vcenter_instances(instances)
        self.cfg.connections["vcenter"] = mirror_primary(instances)
        log.info("vCenter instances updated from the UI (%s)", ", ".join(i["id"] for i in instances))

    def upsert_vcenter(self, inst: dict[str, Any]) -> None:
        self.storage.upsert_vcenter_instance(inst)
        self.cfg.connections["vcenter"] = mirror_primary([
            {**row, "enabled": bool(row.get("enabled", 1))} for row in self.storage.vcenter_instances()
        ])
        log.info("vCenter instance %s saved", inst["id"])

    def delete_vcenter(self, vid: str) -> None:
        self.storage.delete_vcenter_instance(vid)
        rows = self.storage.vcenter_instances()
        if rows:
            self.cfg.connections["vcenter"] = mirror_primary([
                {**row, "enabled": bool(row.get("enabled", 1))} for row in rows
            ])
        else:
            raw = self.file_connections.get("vcenter", {})
            self.cfg.connections["vcenter"] = (
                {**raw, "instances": [dict(i) for i in raw["instances"]]}
                if isinstance(raw.get("instances"), list) else mirror_primary(normalize_vcenter(raw))
            )
        log.info("vCenter instance %s deleted", vid)

    def reset_vcenters(self) -> None:
        self.storage.reset_vcenter_instances()
        self.storage.reset_connection_settings("vcenter")
        raw = self.file_connections.get("vcenter", {})
        self.cfg.connections["vcenter"] = (
            {**raw, "instances": [dict(i) for i in raw["instances"]]}
            if isinstance(raw.get("instances"), list) else mirror_primary(normalize_vcenter(raw))
        )
        log.info("vCenter instances reset to config.yaml")

    def vcenter_list(self) -> list[dict[str, Any]]:
        return normalize_vcenter(self.cfg.connections.get("vcenter") or {})

    def set_interval(self, mod: Module, c, minutes: int) -> None:
        if minutes == c.interval_minutes:
            return
        c.interval_minutes = minutes
        self.storage.set_collector_interval(mod.name, c.name, minutes)
        job = self.scheduler.get_job(f"{mod.name}:{c.name}") if self.scheduler.running else None
        if job:
            job.reschedule("interval", minutes=minutes)
        log.info("%s/%s now runs every %d min", mod.name, c.name, minutes)

    # -- scheduled exports ------------------------------------------------------
    def schedule_export(self, sched: dict) -> None:
        self.scheduler.add_job(self.run_scheduled_export, xs.trigger(sched), args=[sched["id"]],
                               id=f"export:{sched['id']}", replace_existing=True, max_instances=1,
                               coalesce=True, misfire_grace_time=3600)

    def unschedule_export(self, sid: int) -> None:
        if self.scheduler.get_job(f"export:{sid}"):
            self.scheduler.remove_job(f"export:{sid}")

    def run_scheduled_export(self, sid: int) -> dict:
        import json
        sched = next((x for x in self.storage.export_schedules() if x["id"] == sid), None)
        if not sched:
            return {"status": "error", "message": "schedule not found"}
        mod = self.modules.get(sched["module"])
        exp = next((e for e in (mod.exports if mod else []) if e.name == sched["export"]), None)
        try:
            if not mod or not exp:
                raise RuntimeError(f"export {sched['module']}/{sched['export']} no longer exists")
            if not mod.available:
                raise RuntimeError(f"module {mod.name} is switched off")
            if not control.is_on("observability"):
                raise RuntimeError("vCommunity Observability is paused (Settings → Apps on / off)")
            params = json.loads(sched["params"] or "{}")
            body = run_export(self.cfg, self.storage, mod, exp, params)
            folder = xs.resolve_folder(sched["folder"])
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / xs.filename_for(exp.filename, params, sched["timezone"])
            tmp = target.with_name(target.name + ".part")
            tmp.write_bytes(body)
            tmp.replace(target)          # never leave a half-written file under the real name
            removed = xs.prune(folder, exp.filename, params, int(sched["keep"] or 0))
            msg = f"wrote {target.name} ({len(body) // 1024} KB)" + (f", removed {len(removed)} old" if removed else "")
            self.storage.record_export_run(sid, "ok", msg, str(target))
            log.info("scheduled export %s: %s", sid, msg)
            return {"status": "ok", "message": msg}
        except Exception as exc:
            self.storage.record_export_run(sid, "error", str(exc), None)
            log.error("scheduled export %s failed: %s", sid, exc)
            return {"status": "error", "message": str(exc)}

    def set_enabled(self, mod: Module, enabled: bool) -> None:
        mod.enabled = enabled
        self.storage.set_module_state(mod.name, enabled)
        log.info("module %s %s", mod.name, "enabled" if enabled else "disabled")
        if enabled and mod.available:
            threading.Thread(target=self.run_module, args=[mod], daemon=True).start()


def create_app(cfg: Config | None = None, start_scheduler: bool = True) -> FastAPI:
    core = Core(cfg or load_config())
    if not core.cfg.api_tokens:
        log.warning("No API tokens configured: the /api endpoints are open. Set api.tokens in config.yaml.")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_scheduler:
            core.start()
        yield
        core.services.stop()
        if core.scheduler.running:
            core.scheduler.shutdown(wait=False)

    # FastAPI's default Swagger UI loads from a CDN, which breaks at dark sites.
    # The built-in route is off; /docs below serves a vendored offline copy.
    app = FastAPI(
        title="vCommunity-Observability", version=CORE_VERSION,
        docs_url=None, redoc_url=None, lifespan=lifespan,
    )
    app.state.core = core
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals["asset_v"] = asset_version(HERE / "static")
    from .errors import explain

    def explain_error(message: str | None, module: str | None = None, collector: str | None = None) -> dict:
        """Plain-English collector error. For a vCenter collector the configured vCenter host
        stands in when the error text itself doesn't name the server."""
        host = ""
        mod = core.modules.get(module or "")
        if mod and any("vcenter" in c.connections for c in mod.collectors if not collector or c.name == collector):
            vc = core.cfg.connections.get("vcenter") or {}
            hosts = [i.get("host") for i in vc.get("instances") or [] if i.get("enabled", True) and i.get("host")]
            host = ", ".join(hosts)
        return explain(message, default_host=host)

    templates.env.filters["explain_error"] = explain_error
    # Sidebar link to the vCommunity Ask chat container (empty = no link).
    templates.env.globals["ask_url_config"] = os.environ.get("VCO_ASK_URL", "")
    # ask_url follows the host the browser used (see core/links.py), so the link to Ask
    # also works from another computer when VCO_ASK_URL says localhost.
    from jinja2 import pass_context
    from .links import follow_host

    @pass_context
    def _ask_url(ctx) -> str:
        req = ctx.get("request")
        return follow_host(templates.env.globals["ask_url_config"], req.url.hostname if req else None)

    templates.env.globals["ask_url_for"] = _ask_url
    # Apps on / off (shared with the Ask container through ./control/apps.json).
    templates.env.globals["control"] = control
    # Module templates are addressed as "<module>/<file>" and can extend base.html.
    from jinja2 import ChoiceLoader, FileSystemLoader, PrefixLoader
    templates.env.loader = ChoiceLoader([
        FileSystemLoader(HERE / "templates"),
        PrefixLoader({m.name: FileSystemLoader(m.path / "templates") for m in core.modules.values()}),
    ])

    @app.get("/docs", include_in_schema=False)
    def swagger_ui():
        return get_swagger_ui_html(
            openapi_url="/openapi.json", title="vCommunity-Observability API",
            swagger_js_url="/static/vendor/swagger-ui/swagger-ui-bundle.js",
            swagger_css_url="/static/vendor/swagger-ui/swagger-ui.css",
            swagger_favicon_url="/static/vendor/swagger-ui/favicon-32x32.png",
            swagger_ui_parameters={"persistAuthorization": True},
        )

    # -- API auth -----------------------------------------------------------
    # Declared as a security scheme so the Swagger UI "Authorize" button works.
    api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

    def require_token(request: Request, api_key: str | None = Security(api_key_header)) -> None:
        if not core.cfg.api_tokens:
            return
        supplied = api_key or ""
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
        if not any(secrets.compare_digest(supplied, t) for t in core.cfg.api_tokens):
            raise HTTPException(status_code=401, detail="Missing or invalid API token")

    # -- core API -------------------------------------------------------------
    @app.get("/api/core/health", tags=["core"])
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": CORE_VERSION, "core_api": CORE_API, "platform_api": PLATFORM_API, "time": utcnow()}

    @app.get("/api/core/modules", tags=["core"], dependencies=[Depends(require_token)])
    def list_modules() -> dict[str, Any]:
        runs = core.storage.last_runs()
        items = []
        for m in core.modules.values():
            items.append({
                "name": m.name, "title": m.title, "version": m.version, "enabled": m.enabled,
                "available": m.available, "problems": m.problems, "languages": m.languages,
                "origin": m.origin, "trust": m.trust.status if m.trust else "", "runs_code": m.runs_code,
                "license": m.info.license if m.info else "", "author": m.info.author if m.info else "",
                "os": m.info.os if m.info else [], "platform": m.info.platform if m.info else "",
                "permissions": m.info.permissions if m.info else {},
                "endpoints": [f"/api/{m.name}{r['path']}" for r in m.api],
                "collectors": [
                    {"name": c.name, "language": c.language, "interval_minutes": c.interval_minutes,
                     "last_run": runs.get((m.name, c.name))}
                    for c in m.collectors
                ],
            })
        return {"count": len(items), "platform_api": PLATFORM_API, "restart_needed": core.pending_restart, "items": items}

    # -- performance -------------------------------------------------------------
    # There is one Performance dashboard for both containers, on vCommunity Ask (it also has
    # the host, Ollama and answer speed). /performance here just opens it.
    @app.get("/performance", include_in_schema=False)
    def performance_page(request: Request):
        from .links import follow_host
        ask = follow_host(templates.env.globals.get("ask_url_config") or "", request.url.hostname)
        if not ask:
            raise HTTPException(404, "The Performance dashboard is on vCommunity Ask; set VCO_ASK_URL")
        return RedirectResponse(f"{ask.rstrip('/')}/performance", status_code=302)

    @app.get("/perf/container", include_in_schema=False)
    def perf_container() -> dict[str, Any]:
        # Raw cgroup counters of this container for Ask's Performance dashboard.
        # Numbers only (CPU time, memory, byte counts), so no token is needed.
        out = {**perfstat.container_raw(), "app": "observability", "version": CORE_VERSION}
        # Module extras, e.g. the Logs module's message rates and disk use ("logs": {...}).
        for name, fn in core.perf_extras.items():
            mod = core.modules.get(name)
            if mod and mod.available:
                try:
                    out[name] = fn()
                except Exception as exc:  # a module problem must not break the dashboard
                    out[name] = {"error": str(exc)}
        return out

    @app.get("/api/core/apps", tags=["core"], dependencies=[Depends(require_token)])
    def api_apps() -> dict[str, Any]:
        """Which parts are on: vCommunity Observability (collection, scheduled exports) and
        vCommunity Ask (chat, source syncs). Shared by both containers in ./control/apps.json."""
        return control.status()

    @app.put("/api/core/apps/{name}", tags=["core"], dependencies=[Depends(require_token)])
    def api_app_set(name: str, on: bool) -> dict[str, Any]:
        """Turn a part on or off: `observability` or `ask`. Off pauses it; the container keeps running."""
        try:
            control.set_on(name, on, "observability")
        except control.ControlError as e:
            raise HTTPException(400 if name not in control.APPS else 409, str(e))
        if name == "observability" and on:
            threading.Thread(target=core.run_all, daemon=True).start()
        return control.status()

    @app.put("/api/core/modules/{module}/enabled", tags=["core"], dependencies=[Depends(require_token)])
    def set_module_enabled(module: str, enabled: bool) -> dict[str, Any]:
        """Turn a module on or off. Remembered across restarts."""
        mod = core.modules.get(module)
        if not mod:
            raise HTTPException(404, "Unknown module")
        core.set_enabled(mod, enabled)
        return {"name": mod.name, "enabled": mod.enabled, "available": mod.available}

    @app.put("/api/core/modules/order", tags=["core"], dependencies=[Depends(require_token)])
    def set_module_order(names: list[str]) -> dict[str, Any]:
        """Set the menu order. Body: JSON list of module names, first = top.
        Modules not listed keep their place after the listed ones."""
        unknown = [n for n in names if n not in core.modules]
        if unknown:
            raise HTTPException(400, f"Unknown module(s): {', '.join(unknown)}")
        core.set_order(names)
        return {"order": list(core.modules)}

    # -- module API routes, declared in each module.yaml ------------------------
    def make_endpoint(mod: Module, route: dict[str, Any]):
        sql = route.get("query") or f"SELECT * FROM {route['table']}"

        def endpoint() -> dict[str, Any]:
            if not mod.available:
                raise HTTPException(404, f"Module {mod.name} is disabled")
            items = core.storage.query(mod.name, sql)
            stamps = [i["collected_at"] for i in items if i.get("collected_at")]
            return {
                "module": mod.name, "endpoint": route["path"],
                "collected_at": max(stamps) if stamps else None,
                "count": len(items), "items": items,
            }
        return endpoint

    for mod in core.modules.values():
        if mod.problems:
            continue
        for route in mod.api:
            app.add_api_route(
                f"/api/{mod.name}{route['path']}", make_endpoint(mod, route), methods=["GET"],
                tags=[mod.name], summary=route.get("description", route["path"]),
                dependencies=[Depends(require_token)],
                name=f"{mod.name}:{route['path']}",
            )

    # -- exports: files a module produces on demand (XLSX, CSV, reports) ----------
    def export_response(module: str, name: str, request: Request) -> Response:
        mod = core.modules.get(module)
        exp = next((e for e in (mod.exports if mod else []) if e.name == name), None)
        if not mod or not mod.available or not exp:
            raise HTTPException(404, "Export not found")
        params = {k: v for k, v in request.query_params.items() if k in exp.params}
        try:
            body = run_export(core.cfg, core.storage, mod, exp, params)
        except Exception as exc:
            log.error("%s export %s failed: %s", mod.name, exp.name, exc)
            raise HTTPException(500, f"Export failed: {exc}") from None
        fields = {"timestamp": utcnow().replace("-", "").replace(":", "").replace(" ", "-")}
        fields.update({k: re.sub(r"[^A-Za-z0-9._-]+", "_", v)[:60] for k, v in params.items()})
        try:
            filename = exp.filename.format(**fields)
        except (KeyError, IndexError, ValueError):
            filename = f"{mod.name}-{exp.name}"
        return Response(body, media_type=exp.media_type,
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.get("/export/{module}/{name}", include_in_schema=False)
    def export_ui(module: str, name: str, request: Request):
        # Download buttons on the dashboards: open to our own pages (like the dashboards
        # themselves); anything else (scripts, other sites) needs the API token when tokens exist.
        if core.cfg.api_tokens and not from_this_site(request) and not admin_ok(header_token(request)):
            raise HTTPException(status_code=401, detail="Missing or invalid API token")
        return export_response(module, name, request)

    for mod in core.modules.values():
        for exp in mod.exports:
            def make(m=mod, e=exp):
                def endpoint(request: Request) -> Response:
                    return export_response(m.name, e.name, request)
                return endpoint
            app.add_api_route(
                f"/api/{mod.name}/export/{exp.name}", make(), methods=["GET"], tags=[mod.name],
                summary=exp.title, dependencies=[Depends(require_token)],
                response_class=Response, name=f"{mod.name}:export:{exp.name}",
            )

    # -- UI ---------------------------------------------------------------------
    def nav() -> list[dict[str, Any]]:
        return [
            {"module": m.name, "slug": d["slug"], "title": d.get("title", d["slug"])}
            for m in core.modules.values() if m.available for d in m.dashboards
        ]

    # Dashboard tables and bar lists show this many rows (module.yaml `limit:` per widget),
    # with a "Show all" link (?all=<widget number>) up to WIDGET_ROWS_MAX. Keeps the page small
    # in a big environment, where SELECT * of VMs or snapshots can be thousands of rows.
    WIDGET_ROWS = {"table": 50, "bar": 25}
    WIDGET_ROWS_MAX = 5000

    def render_widget(mod: Module, w: dict[str, Any], show_all: bool = False) -> dict[str, Any]:
        out = {**w, "rows": [], "error": None, "more": False, "total": None}
        cap = None
        if w.get("type") in WIDGET_ROWS:
            cap = WIDGET_ROWS_MAX if show_all else int(w.get("limit") or WIDGET_ROWS[w["type"]])
        try:
            rows = core.storage.query(mod.name, w["query"], limit=None if cap is None else cap + 1)
        except Exception as exc:  # show the problem on the tile, keep the page up
            out["error"] = str(exc)
            return out
        if cap is not None and len(rows) > cap:
            rows = rows[:cap]
            out["more"] = True
            out["total"] = core.storage.count(mod.name, w["query"])
        out["rows"] = rows
        out["shown_all"] = show_all
        warn, crit = w.get("warn"), w.get("crit")

        def level(v: Any) -> str:
            if not isinstance(v, (int, float)) or warn is None:
                return ""
            if w.get("lower_is_worse"):
                return "crit" if crit is not None and v <= crit else "warn" if v <= warn else "ok"
            return "crit" if crit is not None and v >= crit else "warn" if v >= warn else "ok"

        if w["type"] == "kpi":
            v = next(iter(out["rows"][0].values())) if out["rows"] else None
            out["value"], out["level"] = v, level(v)
            if w.get("max") and isinstance(v, (int, float)):  # render as a ring gauge
                out["gauge"] = max(0.0, min(100.0, v / w["max"] * 100))
        elif w["type"] == "bar":
            values = [r.get("value") or 0 for r in out["rows"]]
            top = w.get("max") or (max(values) if values else 1) or 1
            out["bars"] = [
                {"label": r.get("label"), "value": r.get("value"),
                 "pct": max(0, min(100, (r.get("value") or 0) / top * 100)),
                 "level": level(r.get("value"))}
                for r in out["rows"]
            ]
        elif w["type"] == "table":
            out["columns"] = list(out["rows"][0].keys()) if out["rows"] else []
            hl = w.get("highlight") or {}
            out["hl_col"] = hl.get("column")
            if hl:
                warn, crit = hl.get("warn"), hl.get("crit")
                w = {**w, "lower_is_worse": hl.get("lower_is_worse")}
                out["levels"] = [level(r.get(hl["column"])) for r in out["rows"]]
        return out

    def home_target() -> str:
        """Where "/" goes: the configured home dashboard (DBH Insights by default) when it
        exists and its module is on, otherwise the Overview page."""
        target = (core.cfg.home or "").strip()
        parts = target.split("?")[0].strip("/").split("/")
        if len(parts) == 3 and parts[0] == "dash":
            mod = core.modules.get(parts[1])
            if mod and mod.available and any(d["slug"] == parts[2] for d in mod.dashboards):
                return target
        return "/overview"

    @app.get("/", include_in_schema=False)
    def home():
        return RedirectResponse(home_target(), status_code=302)

    @app.get("/overview", response_class=HTMLResponse, include_in_schema=False)
    def overview(request: Request):
        return templates.TemplateResponse(request, "home.html", {
            "nav": nav(), "modules": list(core.modules.values()),
            "runs": core.storage.last_runs(), "mock": core.cfg.mock, "active": "/overview",
        })

    @app.get("/dash/{module}/{slug}", response_class=HTMLResponse, include_in_schema=False)
    def dashboard(request: Request, module: str, slug: str):
        mod = core.modules.get(module)
        dash = next((d for d in (mod.dashboards if mod else []) if d["slug"] == slug), None)
        if not mod or not mod.available or not dash:
            raise HTTPException(404, "Dashboard not found")
        runs = core.storage.last_runs()
        if dash.get("template"):
            errors: list[str] = []
            data = LazyQueries(core.storage, mod.name, dash.get("queries") or {}, errors)
            mod_runs = [runs[(mod.name, c.name)] for c in mod.collectors if (mod.name, c.name) in runs]
            return templates.TemplateResponse(request, f"{mod.name}/{dash['template']}", {
                "nav": nav(), "mod": mod, "dash": dash, "data": data, "query_errors": errors,
                "q": dict(request.query_params), "mock": core.cfg.mock, "auth": bool(core.cfg.api_tokens),
                "active": f"/dash/{mod.name}/{slug}",
                "last_collected": max((r["finished_at"] for r in mod_runs if r["status"] == "ok"), default=None),
                "run_errors": [r for r in mod_runs if r["status"] != "ok"],
            })
        show = request.query_params.get("all", "")
        widgets = [render_widget(mod, w, show_all=str(i) == show) for i, w in enumerate(dash.get("widgets", []))]
        mod_runs = [runs[(mod.name, c.name)] for c in mod.collectors if (mod.name, c.name) in runs]
        return templates.TemplateResponse(request, "dashboard.html", {
            "nav": nav(), "mod": mod, "dash": dash, "widgets": widgets, "mock": core.cfg.mock,
            "active": f"/dash/{mod.name}/{slug}",
            "last_collected": max((r["finished_at"] for r in mod_runs if r["status"] == "ok"), default=None),
            "run_errors": [r for r in mod_runs if r["status"] != "ok"],
        })

    # -- Settings: connections and collection intervals -------------------------
    async def read_form(request: Request) -> dict[str, str]:
        # Plain url-encoded forms, parsed here so python-multipart isn't needed.
        from urllib.parse import parse_qs
        body = (await request.body()).decode("utf-8", "replace")
        return {k: v[-1] for k, v in parse_qs(body, keep_blank_values=True).items()}

    def admin_ok(token: str) -> bool:
        # The UI has no login yet, so changes need an API token when tokens exist.
        return not core.cfg.api_tokens or any(secrets.compare_digest(token or "", t) for t in core.cfg.api_tokens)

    def from_this_site(request: Request) -> bool:
        """True when the browser says the request comes from one of our own pages (or a typed
        URL / bookmark). Uses Sec-Fetch-Site, then Origin, then Referer; a request without any
        of them (curl, scripts) is not a UI request."""
        from urllib.parse import urlparse
        site = request.headers.get("sec-fetch-site")
        if site:
            return site in ("same-origin", "none")
        host = request.headers.get("host")
        for h in ("origin", "referer"):
            v = request.headers.get(h)
            if v:
                return urlparse(v).netloc == host
        return False

    def refuse_cross_site(request: Request) -> None:
        """UI changes: refuse a form another web site's page posts from the user's browser."""
        from urllib.parse import urlparse
        site = request.headers.get("sec-fetch-site")
        origin = request.headers.get("origin")
        if (site and site not in ("same-origin", "none")) or (origin and urlparse(origin).netloc != request.headers.get("host")):
            raise HTTPException(status_code=403, detail="Cross-site request refused")

    def header_token(request: Request) -> str:
        token = request.headers.get("x-api-key", "")
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        return token

    def modules_redirect(msg: str = "", ok: bool = True, anchor: str = "") -> RedirectResponse:
        from urllib.parse import urlencode
        q = ("?" + urlencode({"msg": msg, "ok": int(ok)})) if msg else ""
        return RedirectResponse(f"/modules{q}{'#' + anchor if anchor else ''}", status_code=303)

    async def modules_change_allowed(request: Request) -> bool:
        refuse_cross_site(request)
        form = await read_form(request)
        return admin_ok(form.get("token", "") or header_token(request))

    def denied(where: str = "") -> RedirectResponse:
        return settings_redirect("Not saved: enter a valid API token (the one in .env) to change settings.",
                                 False, f"#{where}" if where else "")

    def settings_redirect(msg: str, ok: bool = True, anchor: str = "", verified: bool = False) -> RedirectResponse:
        from urllib.parse import urlencode
        # The message is shown again inside the card it belongs to, next to the form.
        q = urlencode({"msg": msg, "ok": int(ok), "where": anchor.lstrip("#"), **({"verified": 1} if verified else {})})
        return RedirectResponse(f"/settings?{q}{anchor}", status_code=303)

    def export_form_defaults() -> dict[str, Any]:
        """The scheduled-export form shows the saved schedule, or sensible defaults."""
        current = next(iter(core.storage.export_schedules()), None)
        if current:
            import json
            params = json.loads(current["params"] or "{}")
            return {**current, "export": f"{current['module']}:{current['export']}",
                    **{f"param_{k}": v for k, v in params.items()}, "keep": str(current["keep"] or 0)}
        return {"export": "dbh-insights:xlsx", "folder": "dbh-insights", "frequency": "weekly", "weekday": "mon",
                "monthday": "1", "at_time": "06:00", "timezone": xs.default_timezone(), "keep": "12"}

    def schedule_view(x: dict[str, Any]) -> dict[str, Any]:
        import json
        mod = core.modules.get(x["module"])
        exp = next((e for e in (mod.exports if mod else []) if e.name == x["export"]), None)
        params = json.loads(x["params"] or "{}")
        return {**x, "when": xs.describe(x), "next": xs.next_run(x) if x["enabled"] else None,
                "folder_path": str(xs.resolve_folder(x["folder"])), "export_title": exp.title if exp else x["export"],
                "param_text": ", ".join(f"{k} {v}" for k, v in params.items())}

    def render_settings(request: Request, msg: str | None, ok: bool, where: str,
                        export_form: dict[str, Any] | None = None, verified: bool = False,
                        edit_vcenter: str | None = None):
        saved = core.storage.connection_settings()
        conns = []
        for name, conn in core.cfg.connections.items():
            if name == "vcenter":
                continue
            fields = fields_for(core.file_connections.get(name, conn))
            conns.append({
                "name": name, "values": conn, "fields": fields, "labels": LABELS,
                "from_ui": sorted(saved.get(name, {})), "password_set": bool(conn.get("password")),
                "verify": as_bool(conn.get("verify_ssl", False)),
                "used_by": [m.name for m in core.modules.values() if any(name in c.connections for c in m.collectors)],
            })
        vcenters = []
        for inst in core.vcenter_list():
            vcenters.append({
                **inst,
                "password_set": bool(inst.get("password")),
                "verify": as_bool(inst.get("verify_ssl", False)),
                "enabled": bool(inst.get("enabled", True)),
            })
        vc_used = [m.name for m in core.modules.values()
                   if any("vcenter" in c.connections for c in m.collectors)]
        editing = None
        if edit_vcenter == "__new__":
            editing = {"id": "", "label": "", "host": "", "user": "", "verify": False,
                       "enabled": True, "password_set": False, "is_new": True}
        elif edit_vcenter:
            editing = next((dict(v, is_new=False) for v in vcenters if v["id"] == edit_vcenter), None)
        return templates.TemplateResponse(request, "settings.html", {
            "nav": nav(), "connections": conns, "vcenters": vcenters, "vcenter_used_by": vc_used,
            "vcenters_from_ui": bool(core.storage.vcenter_instances()) or bool(saved.get("vcenter")),
            "edit_vcenter": editing, "modules": list(core.modules.values()), "mock": core.cfg.mock,
            "auth": bool(core.cfg.api_tokens), "msg": msg, "ok": ok, "where": where, "active": "/settings",
            "xf": export_form or export_form_defaults(), "verified": verified,
            "intervals_from_ui": core.storage.collector_intervals(),
            "schedules": [schedule_view(x) for x in core.storage.export_schedules()],
            "editing_export": export_form is not None or request.query_params.get("edit") == "1",
            "export_choices": [(m, e) for m in core.modules.values() for e in m.exports],
            "weekdays": xs.WEEKDAYS, "frequencies": xs.FREQUENCIES, "timezones": xs.timezone_names(),
            "default_tz": xs.default_timezone(), "exports_root": str(xs.exports_root()),
            "apps": control.status(),
            "homeview": "apple-homeview" in core.modules, "homeview_cycle": homeview_cycle_seconds(),
            "homeview_pages": homeview_page_rows(),
        })

    def homeview_layout() -> dict[str, list[str]]:
        """Page order and hidden pages for the Apple HomeView display (unknown ids dropped, new ones appended)."""
        ids = [i for i, _ in HOMEVIEW_PAGES]
        saved = [i for i in (core.storage.get_setting("homeview.order") or "").split(",") if i in ids]
        order = list(dict.fromkeys(saved)) + [i for i in ids if i not in saved]
        hidden = [i for i in (core.storage.get_setting("homeview.hidden") or "").split(",") if i in ids]
        return {"order": order, "hidden": hidden}
    core.homeview_layout = homeview_layout

    def homeview_page_rows() -> list[dict[str, Any]]:
        lay, labels = homeview_layout(), dict(HOMEVIEW_PAGES)
        return [{"id": i, "label": labels[i], "shown": i not in lay["hidden"]} for i in lay["order"]]

    def homeview_cycle_seconds() -> int:
        try:
            return int(core.storage.get_setting("homeview.cycle_seconds") or HOMEVIEW_CYCLE_DEFAULT)
        except ValueError:
            return HOMEVIEW_CYCLE_DEFAULT
    core.homeview_cycle_seconds = homeview_cycle_seconds

    @app.post("/settings/homeview", include_in_schema=False)
    async def save_homeview(request: Request):
        form = await read_form(request)
        if not admin_ok(form.get("token", "")):
            return denied("homeview")
        raw = str(form.get("cycle_seconds", "")).strip()
        try:
            seconds = int(raw)
        except ValueError:
            return settings_redirect(f"Not saved: '{raw}' is not a whole number of seconds.", False, "#homeview")
        if not HOMEVIEW_CYCLE_MIN <= seconds <= HOMEVIEW_CYCLE_MAX:
            return settings_redirect(f"Not saved: use {HOMEVIEW_CYCLE_MIN} to {HOMEVIEW_CYCLE_MAX} seconds.", False, "#homeview")
        # Page order (pos_<id> = position, from the up / down buttons) and which pages show (show_<id>).
        ids = [i for i, _ in HOMEVIEW_PAGES]
        if any(f"pos_{i}" in form for i in ids):
            def pos(i: str) -> float:
                try:
                    return float(form.get(f"pos_{i}", ""))
                except ValueError:
                    return 999 + ids.index(i)
            order = sorted(ids, key=lambda i: (pos(i), ids.index(i)))
            hidden = [i for i in ids if form.get(f"show_{i}") != "1"]
            if len(hidden) == len(ids):
                return settings_redirect("Not saved: keep at least one HomeView page shown.", False, "#homeview")
            core.storage.set_setting("homeview.order", ",".join(order))
            core.storage.set_setting("homeview.hidden", ",".join(hidden))
        core.storage.set_setting("homeview.cycle_seconds", str(seconds))
        return settings_redirect(f"Apple HomeView saved: Auto-cycle {seconds} seconds per page, page order and pages shown. "
                                 "Open screens pick it up within a minute.", True, "#homeview")

    @app.post("/settings/apps", include_in_schema=False)
    async def save_apps(request: Request):
        form = await read_form(request)
        if not admin_ok(form.get("token", "")):
            return denied("apps")
        before = control.load()
        try:
            for key in control.APPS:
                want = form.get(key) == "1"
                if before[key] != want:
                    control.set_on(key, want, "observability")
        except control.ControlError as e:
            return settings_redirect(f"Not saved: {e}", False, "#apps")
        now = control.load()
        if now["observability"] and not before["observability"]:
            threading.Thread(target=core.run_all, daemon=True).start()
        return settings_redirect("Saved: " + ", ".join(f"{t} {'on' if now[k] else 'off (paused)'}"
                                                        for k, t in control.APPS.items()) + ".", True, "#apps")

    @app.get("/settings", response_class=HTMLResponse, include_in_schema=False)
    def settings_page(request: Request):
        return render_settings(
            request, request.query_params.get("msg"), request.query_params.get("ok") != "0",
            request.query_params.get("where", ""), verified=request.query_params.get("verified") == "1",
            edit_vcenter=request.query_params.get("edit_vcenter"),
        )

    @app.post("/settings/connections/{name}", include_in_schema=False)
    async def save_connection(name: str, request: Request):
        if name == "vcenter":
            # Legacy single-card save: update/create the primary (first) instance.
            form = await read_form(request)
            if not admin_ok(form.get("token", "")):
                return denied("vcenters")
            current = core.vcenter_list()
            primary = dict(current[0]) if current else {"id": "default", "label": "vCenter", "enabled": True}
            primary["host"] = str(form.get("host", "")).strip()
            primary["user"] = str(form.get("user", "")).strip()
            primary["verify_ssl"] = "true" if form.get("verify_ssl") else "false"
            if form.get("password"):
                primary["password"] = str(form["password"])
            if not primary.get("label"):
                primary["label"] = primary["host"] or primary["id"]
            # Prefer the multi-instance table so a later Add works cleanly.
            others = [dict(i) for i in current[1:]]
            core.apply_vcenters([primary, *others])
            if form.get("action") == "test":
                ok, message = test_connection("vcenter", primary, core.cfg.mock)
                return settings_redirect(f"vcenter: saved. Test: {message}", ok, "#vcenters")
            return settings_redirect("vcenter: saved. Collectors use it from their next run.", True, "#vcenters")
        if name not in core.cfg.connections:
            raise HTTPException(404, "Unknown connection")
        form = await read_form(request)
        if not admin_ok(form.get("token", "")):
            return denied(name)
        values: dict[str, str] = {}
        for field in fields_for(core.file_connections.get(name, core.cfg.connections[name])):
            if field == "verify_ssl":
                values[field] = "true" if form.get("verify_ssl") else "false"
            elif field == "password":
                if form.get("password"):          # blank keeps the current password
                    values[field] = str(form["password"])
            elif field in form:
                values[field] = str(form[field]).strip()
        core.set_connection(name, values)
        if form.get("action") == "test":
            ok, message = test_connection(name, core.cfg.connections[name], core.cfg.mock)
            return settings_redirect(f"{name}: saved. Test: {message}", ok, f"#{name}")
        return settings_redirect(f"{name}: saved. Collectors use it from their next run.", True, f"#{name}")

    @app.post("/settings/connections/{name}/reset", include_in_schema=False)
    async def reset_connection(name: str, request: Request):
        if name == "vcenter":
            form = await read_form(request)
            if not admin_ok(form.get("token", "")):
                return denied("vcenters")
            core.reset_vcenters()
            return settings_redirect("vCenter: back to the values in config.yaml and .env.", True, "#vcenters")
        if name not in core.cfg.connections:
            raise HTTPException(404, "Unknown connection")
        form = await read_form(request)
        if not admin_ok(form.get("token", "")):
            return denied(name)
        core.reset_connection(name)
        return settings_redirect(f"{name}: back to the values in config.yaml and .env.", True, f"#{name}")

    @app.post("/settings/vcenters", include_in_schema=False)
    async def save_vcenter(request: Request):
        form = await read_form(request)
        if not admin_ok(form.get("token", "")):
            return denied("vcenters")
        is_new = form.get("is_new") == "1"
        vid = str(form.get("id", "")).strip()
        if not valid_id(vid):
            return settings_redirect(
                "vCenter id must start with a letter and use only letters, digits, _ or - (max 32).",
                False, "#vcenters",
            )
        existing_ids = {i["id"] for i in core.vcenter_list()}
        if is_new and vid in existing_ids:
            return settings_redirect(f"vCenter id '{vid}' already exists.", False, "#vcenters")
        if not is_new and vid not in existing_ids:
            return settings_redirect(f"Unknown vCenter id '{vid}'.", False, "#vcenters")
        inst = {
            "id": vid,
            "label": str(form.get("label", "")).strip() or str(form.get("host", "")).strip() or vid,
            "host": str(form.get("host", "")).strip(),
            "user": str(form.get("user", "")).strip(),
            "verify_ssl": "true" if form.get("verify_ssl") else "false",
            "enabled": form.get("enabled") != "0",
        }
        if form.get("password"):
            inst["password"] = str(form["password"])
        elif is_new:
            inst["password"] = ""
        # First write into the UI table: seed from current list so file instances are preserved.
        if not core.storage.vcenter_instances():
            seed = [dict(i) for i in core.vcenter_list() if i["id"] != vid]
            if seed:
                core.storage.set_vcenter_instances(seed)
        core.upsert_vcenter(inst)
        if form.get("action") == "test":
            saved = next(i for i in core.vcenter_list() if i["id"] == vid)
            ok, message = test_connection("vcenter", saved, core.cfg.mock)
            return settings_redirect(f"{vid}: saved. Test: {message}", ok, "#vcenters")
        return settings_redirect(f"{vid}: saved. Collectors use it from their next run.", True, "#vcenters")

    @app.post("/settings/vcenters/{vid}/delete", include_in_schema=False)
    async def delete_vcenter(vid: str, request: Request):
        form = await read_form(request)
        if not admin_ok(form.get("token", "")):
            return denied("vcenters")
        if len(core.vcenter_list()) <= 1:
            return settings_redirect("Keep at least one vCenter connection.", False, "#vcenters")
        if vid not in {i["id"] for i in core.vcenter_list()}:
            return settings_redirect(f"Unknown vCenter id '{vid}'.", False, "#vcenters")
        if not core.storage.vcenter_instances():
            seed = [dict(i) for i in core.vcenter_list() if i["id"] != vid]
            core.apply_vcenters(seed)
        else:
            core.delete_vcenter(vid)
        return settings_redirect(f"{vid}: removed.", True, "#vcenters")

    @app.post("/settings/vcenters/reset", include_in_schema=False)
    async def reset_vcenters(request: Request):
        form = await read_form(request)
        if not admin_ok(form.get("token", "")):
            return denied("vcenters")
        core.reset_vcenters()
        return settings_redirect("vCenter: back to the values in config.yaml and .env.", True, "#vcenters")

    @app.post("/settings/intervals", include_in_schema=False)
    async def save_intervals(request: Request):
        form = await read_form(request)
        if not admin_ok(form.get("token", "")):
            return denied("intervals")
        changed = 0
        for mod in core.modules.values():
            for c in mod.collectors:
                raw = form.get(f"{mod.name}:{c.name}")
                if raw is None or str(raw).strip() == "":
                    continue
                try:
                    minutes = int(str(raw))
                except ValueError:
                    return settings_redirect(f"{mod.name}/{c.name}: '{raw}' is not a whole number of minutes", False, "#intervals")
                if not 1 <= minutes <= 10080:
                    return settings_redirect(f"{mod.name}/{c.name}: use 1 to 10080 minutes (one week)", False, "#intervals")
                if minutes != c.interval_minutes:
                    core.set_interval(mod, c, minutes)
                    changed += 1
        return settings_redirect(f"Collection intervals saved ({changed} changed).", True, "#intervals")

    @app.post("/settings/exports", include_in_schema=False)
    async def save_export_schedule(request: Request):
        """Create the schedule, or update it if one exists. On a problem the page is
        shown again with what was typed, so nothing is lost."""
        import json
        form = await read_form(request)

        def again(message: str):
            return render_settings(request, message, False, "exports", {**form})
        if not admin_ok(form.get("token", "")):
            return again("Not saved: enter a valid API token (the one in .env).")
        module, _, name = form.get("export", "").partition(":")
        mod = core.modules.get(module)
        exp = next((e for e in (mod.exports if mod else []) if e.name == name), None)
        if not exp:
            return again("Not saved: pick an export.")
        params = {p: form.get(f"param_{p}", "").strip() for p in exp.params}
        missing = [p for p, v in params.items() if not v]
        if missing:
            return again(f"Not saved: {exp.title} needs {', '.join(missing)}.")
        values = {"module": module, "export": name, "params": json.dumps(params),
                  "folder": form.get("folder", "").strip(), "frequency": form.get("frequency", ""),
                  "weekday": form.get("weekday", ""), "monthday": form.get("monthday", ""),
                  "at_time": form.get("at_time", "").strip(), "timezone": form.get("timezone", "UTC"),
                  "keep": form.get("keep", "0").strip() or "0"}
        error = xs.validate(values)
        if error:
            return again(f"Not saved: {error}")
        values["keep"] = int(values["keep"])
        current = next(iter(core.storage.export_schedules()), None)
        if current:
            core.storage.update_export_schedule(current["id"], values)
            sid = current["id"]
        else:
            sid = core.storage.add_export_schedule(values)
        sched = next((x for x in core.storage.export_schedules() if x["id"] == sid), None)
        if sched and sched["enabled"] and core.scheduler.running:
            core.schedule_export(sched)
        problem = verify_export_schedule(sid, values)
        if problem:
            return again(f"Not saved: {problem}")
        return settings_redirect(f"{exp.title}: {xs.describe(sched)}.", True, "#exports", verified=True)

    def verify_export_schedule(sid: int, wanted: dict[str, Any]) -> str | None:
        """Read the schedule back from the database and check the scheduler has it.
        Returns what's wrong, or None when everything matches what was submitted."""
        stored = next((x for x in core.storage.export_schedules() if x["id"] == sid), None)
        if not stored:
            return "the schedule wasn't found in the database after saving."
        if len(core.storage.export_schedules()) != 1:
            return "more than one schedule is stored; expected exactly one."
        for key, value in wanted.items():
            if str(stored.get(key) if stored.get(key) is not None else "") != str(value):
                return f"the database has a different {key.replace('_', ' ')} ({stored.get(key)!r}) than was entered ({value!r})."
        if stored["enabled"] and core.scheduler.running and not core.scheduler.get_job(f"export:{sid}"):
            return "it's in the database but the scheduler didn't pick it up. Check the logs."
        return None

    @app.post("/settings/exports/{sid}/{action}", include_in_schema=False)
    async def export_schedule_action(sid: int, action: str, request: Request):
        form = await read_form(request)
        if not admin_ok(form.get("token", "")):
            return denied("exports")
        sched = next((x for x in core.storage.export_schedules() if x["id"] == sid), None)
        if not sched:
            raise HTTPException(404, "Unknown schedule")
        if action == "run":
            import asyncio
            result = await asyncio.to_thread(core.run_scheduled_export, sid)
            return settings_redirect(f"Export run: {result['message']}", result["status"] == "ok", "#exports")
        if action == "delete":
            core.unschedule_export(sid)
            core.storage.delete_export_schedule(sid)
            return settings_redirect("Schedule removed. Files already written were kept.", True, "#exports")
        if action == "toggle":
            enabled = not sched["enabled"]
            core.storage.set_export_schedule_enabled(sid, enabled)
            if enabled and core.scheduler.running:
                core.schedule_export({**sched, "enabled": 1})
            elif not enabled:
                core.unschedule_export(sid)
            return settings_redirect(f"Schedule {'resumed' if enabled else 'paused'}.", True, "#exports")
        raise HTTPException(404, "Unknown action")

    # -- Folder picker for the scheduled export (folders under the exports root) --
    @app.get("/settings/folders", include_in_schema=False)
    def list_folders(path: str = ""):
        from fastapi.responses import JSONResponse
        try:
            return xs.browse(path)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.post("/settings/folders", include_in_schema=False)
    async def new_folder(request: Request):
        from fastapi.responses import JSONResponse
        form = await read_form(request)
        if not admin_ok(form.get("token", "")):
            return JSONResponse({"error": "Enter a valid API token (the one in .env) to create folders."}, status_code=403)
        try:
            return xs.browse(xs.make_folder(form.get("path", ""), form.get("name", "")))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    # -- About: project summary and the README ------------------------------
    @app.get("/about", response_class=HTMLResponse, include_in_schema=False)
    def about(request: Request):
        import platform
        import shutil
        readme = find_readme()
        mods = list(core.modules.values())
        return templates.TemplateResponse(request, "about.html", {
            "nav": nav(), "mock": core.cfg.mock, "active": "/about",
            "readme": readme.read_text(encoding="utf-8") if readme else "",
            "version": CORE_VERSION, "core_api": CORE_API, "repo": REPO_URL,
            "modules_total": len(mods), "modules_ok": sum(1 for m in mods if m.available),
            "dashboards": len(nav()), "pwsh": bool(shutil.which("pwsh")),
            "python": platform.python_version(),
        })

    @app.get("/about/screenshots/{name}", include_in_schema=False)
    def about_screenshot(name: str):
        readme = find_readme()
        folder = readme.parent / "docs" / "screenshots" if readme else None
        if not folder or not re.fullmatch(r"[\w.-]+\.(png|jpe?g|gif|svg|webp)", name, re.I) or not (folder / name).is_file():
            raise HTTPException(404, "Not found")
        return FileResponse(folder / name)

    @app.get("/modules", response_class=HTMLResponse, include_in_schema=False)
    def modules_page(request: Request):
        return templates.TemplateResponse(request, "modules.html", {
            "nav": nav(), "modules": list(core.modules.values()),
            "runs": core.storage.last_runs(), "mock": core.cfg.mock,
            "auth": bool(core.cfg.api_tokens), "active": "/modules",
            "services": {(x["module"], x["name"]): x for x in core.services.statuses()},
            "running_mods": {m for m, _ in core.running}, "msg": request.query_params.get("msg"),
            "ok": request.query_params.get("ok") != "0",
            "platform_api": PLATFORM_API, "host_os": modkit_manifest.host_os(), "policy": core.cfg.unsigned_policy,
            "installed_dir": core.cfg.installed_dir, "inbox_dir": core.cfg.inbox_dir,
            "inbox_results": core.inbox_results, "pending_restart": core.pending_restart,
            "versions": {m.name: modkit_install.versions_of(core.cfg.installed_dir, m.name)
                         for m in core.modules.values() if m.origin == "installed" and core.cfg.installed_dir},
            "catalog": catalog_view() if request.query_params.get("catalog") else {"catalog": core.cfg.catalog, "items": None},
        })

    NO_TOKEN = "Not changed: enter a valid API token (the one in .env) at the top of this page."

    @app.post("/modules/{module}/run", include_in_schema=False)
    async def run_now(module: str, request: Request):
        mod = core.modules.get(module)
        if not mod or not mod.available:
            raise HTTPException(404, "Module not available")
        if not await modules_change_allowed(request):
            return modules_redirect(NO_TOKEN, False, mod.name)
        if not control.is_on("observability"):
            return settings_redirect("vCommunity Observability is paused, so nothing was collected. Turn it on here first.",
                                     False, "#apps")
        # In the background: the page comes back at once and shows "running" until it ends.
        threading.Thread(target=core.run_module, args=[mod], daemon=True).start()
        return modules_redirect(f"{mod.name}: collectors started. This page refreshes until they finish.", True, mod.name)

    @app.post("/modules/{module}/move", include_in_schema=False)
    async def move(module: str, request: Request, dir: str = "up"):
        if module not in core.modules:
            raise HTTPException(404, "Unknown module")
        if not await modules_change_allowed(request):
            return modules_redirect(NO_TOKEN, False, module)
        core.move(module, -1 if dir == "up" else 1)
        return RedirectResponse(f"/modules#{module}", status_code=303)

    @app.post("/modules/{module}/toggle", include_in_schema=False)
    async def toggle(module: str, request: Request):
        mod = core.modules.get(module)
        if not mod:
            raise HTTPException(404, "Unknown module")
        if not await modules_change_allowed(request):
            return modules_redirect(NO_TOKEN, False, mod.name)
        core.set_enabled(mod, not mod.enabled)
        return RedirectResponse(f"/modules#{mod.name}", status_code=303)

    # -- installing, updating and removing modules (core/modkit) --------------------
    # The zip is sent as the raw request body (no multipart parser needed) with the token
    # in X-API-Key. Routes and pages of a module are built at start, so a change takes
    # effect after "Restart to load": the process exits and Docker starts it again
    # (restart: unless-stopped in docker-compose.yml).
    def installed_dir() -> Path:
        if not core.cfg.installed_dir:
            raise HTTPException(400, "No installed-modules folder is set (modules_installed in config.yaml)")
        return core.cfg.installed_dir

    def install_kw() -> dict[str, Any]:
        return {"app": "observability", "policy": core.cfg.unsigned_policy, "keys_dir": core.cfg.trusted_keys_dir}

    def change_ok(request: Request) -> None:
        refuse_cross_site(request)
        if not admin_ok(header_token(request)):
            raise HTTPException(401, NO_TOKEN)

    def install_body(data: bytes, filename: str) -> dict[str, Any]:
        import tempfile
        if not data:
            raise HTTPException(400, "No file was sent")
        with tempfile.TemporaryDirectory() as tmp:
            z = Path(tmp) / (re.sub(r"[^\w.-]", "_", filename or "module.zip") or "module.zip")
            z.write_bytes(data)
            try:
                res = modkit_install.install_zip(z, installed_dir(), **install_kw())
            except (modkit_install.InstallError, ValueError, OSError) as e:
                raise HTTPException(400, str(e))
        core.pending_restart = True
        return {**res.as_dict(), "restart_needed": True}

    @app.post("/api/core/modules/install", tags=["core"], dependencies=[Depends(require_token)])
    async def api_install(request: Request, filename: str = "module.zip") -> dict[str, Any]:
        """Install or update a module: the body is the module zip. Checked against the hash
        list, the signature and the site policy (unsigned_modules). Restart to load it."""
        return install_body(await request.body(), filename)

    @app.post("/modules/install", include_in_schema=False)
    async def ui_install(request: Request, filename: str = "module.zip") -> dict[str, Any]:
        change_ok(request)
        return install_body(await request.body(), filename)

    def version_action(module: str, action: str, version: str = "") -> dict[str, Any]:
        base = installed_dir()
        try:
            if action == "rollback":
                version = modkit_install.rollback(base, module)
            elif action == "activate":
                modkit_install.activate(base, module, version)
            elif action == "remove":
                modkit_install.remove(base, module)
            else:
                raise HTTPException(404, "Unknown action")
        except modkit_install.InstallError as e:
            raise HTTPException(400, str(e))
        core.pending_restart = True
        return {"id": module, "action": action, "version": version, "restart_needed": True}

    @app.post("/api/core/modules/{module}/{action}", tags=["core"], dependencies=[Depends(require_token)])
    def api_version_action(module: str, action: str, version: str = "") -> dict[str, Any]:
        """rollback (to the previous installed version), activate?version=x.y.z, or remove
        (an installed module; built-in modules can only be switched off)."""
        return version_action(module, action, version)

    @app.post("/modules/{module}/version/{action}", include_in_schema=False)
    def ui_version_action(module: str, action: str, request: Request, version: str = "") -> dict[str, Any]:
        change_ok(request)
        return version_action(module, action, version)

    @app.get("/api/core/catalog", tags=["core"], dependencies=[Depends(require_token)])
    def api_catalog() -> dict[str, Any]:
        """The newest version of each Observability module in the catalog (module_catalog)."""
        return catalog_view()

    def catalog_view() -> dict[str, Any]:
        if not core.cfg.catalog:
            return {"catalog": "", "items": [], "error": ""}
        try:
            data = modkit_catalog.read(core.cfg.catalog)
        except Exception as e:  # missing file, no network at a dark site, bad JSON
            return {"catalog": core.cfg.catalog, "items": [], "error": str(e)}
        items = []
        for m in modkit_catalog.latest(data, "observability"):
            have = core.modules.get(m["id"])
            items.append({**m, "installed": have.version if have else "",
                          "update": bool(have and modkit_versions.parse(m["version"]) > modkit_versions.parse(have.version))})
        return {"catalog": core.cfg.catalog, "name": data.get("name", ""), "items": items, "error": ""}

    @app.post("/modules/catalog/{module}", include_in_schema=False)
    def ui_catalog_install(module: str, request: Request) -> dict[str, Any]:
        change_ok(request)
        try:
            res = modkit_catalog.install_from_catalog(core.cfg.catalog, module, installed_dir(), **install_kw())
        except (modkit_install.InstallError, ValueError, OSError) as e:
            raise HTTPException(400, str(e))
        core.pending_restart = True
        return {**res.as_dict(), "restart_needed": True}

    def restart_later() -> None:
        import signal
        def bye():
            time.sleep(1.0)
            log.warning("restarting to load module changes")
            os.kill(os.getpid(), signal.SIGTERM)
        threading.Thread(target=bye, daemon=True).start()

    @app.post("/api/core/restart", tags=["core"], dependencies=[Depends(require_token)])
    def api_restart() -> dict[str, Any]:
        """Stop the app so Docker starts it again and it loads installed or removed modules."""
        restart_later()
        return {"restarting": True}

    @app.post("/modules/restart", include_in_schema=False)
    def ui_restart(request: Request) -> dict[str, Any]:
        change_ok(request)
        restart_later()
        return {"restarting": True}

    # -- module web extensions (module.yaml `web:`) ------------------------------
    # A module that needs more than read-only queries (search boxes, forms, live data)
    # ships a Python file with register(app, ctx). ctx gives it the pieces of the core
    # it needs; see core/extensions.py.
    from .extensions import load_extension
    for mod in core.modules.values():
        if mod.web and not mod.problems:
            load_extension(app, core, mod, templates=templates, nav=nav, require_token=require_token,
                           admin_ok=admin_ok)

    return app
