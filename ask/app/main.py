"""vCommunity Ask: chat with your own knowledge, answered by your local Ollama.

Run locally:   uvicorn app.main:create_app --factory --port 8081   (from the ask/ folder)
In Docker:     see ask/Dockerfile and the vco-ask service in docker-compose.yml"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import os
import re
import secrets
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, urlparse

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import Body, Depends, FastAPI, HTTPException, Request, Security
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.security import APIKeyHeader
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import __version__
from .links import follow_host
from .config import SETTINGS, coerce, load_config
from .db import DB
from .indexer import NAME_RE, Indexer
from .modules import Registry
from . import llm
from .ollama import OllamaError
from . import applenotes, control, obsidian, drawio, drawio_libs, hostfolders, mcp, mcp_http, rag, syslog_out, websearch, webusage
from .reports import Reports
from .perf import SAMPLE_SECONDS, Sampler
from .evalrun import MAX_PROMPTS, EvalRunner
from . import routes_modules, routes_saved, routes_schedules
from . import saved as saved_mod
from . import schedules as sched

HERE = Path(__file__).resolve().parent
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


def find_readme() -> Path | None:
    """The project README for the About page: /app/README.md in the image, the repo root otherwise."""
    for p in (os.environ.get("ASK_README"), HERE.parent / "README.md", HERE.parent.parent / "README.md"):
        if p and Path(p).is_file():
            return Path(p)
    return None
log = logging.getLogger("ask")
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
# File types each upload-capable source plug-in accepts on the Knowledge sources page.
UPLOAD_TYPES_BY_PLUGIN = {"spreadsheet": {".xlsx", ".csv"}, "pdf": {".pdf"}, "openapi": {".json", ".yaml", ".yml"}}
UPLOAD_TYPES = set().union(*UPLOAD_TYPES_BY_PLUGIN.values())
UPLOAD_DEFAULT_MODE = {"spreadsheet": "replace", "pdf": "keep", "openapi": "keep"}


def _check_spec(path: Path, filename: str) -> None:
    """An uploaded API spec must parse and look like OpenAPI / Swagger (paths + openapi or swagger)."""
    try:
        raw = path.read_text(encoding="utf-8-sig")
        if filename.lower().endswith(".json"):
            spec = json.loads(raw)
        else:
            import yaml
            spec = yaml.safe_load(raw)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"That file does not parse as {'JSON' if filename.lower().endswith('.json') else 'YAML'}: {str(e)[:160]}")
    if not isinstance(spec, dict) or not isinstance(spec.get("paths"), dict) or not (spec.get("openapi") or spec.get("swagger")):
        raise HTTPException(400, "That is not an OpenAPI or Swagger spec (it needs openapi or swagger, and paths)")
UPLOAD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()+-]{0,150}$")


def shared_dir() -> Path:
    """The first container's theme (app.css, Swagger UI). In the image it is copied to
    /app/shared; when run from the repo it is read from ../core/static."""
    for p in (os.environ.get("ASK_SHARED_DIR"), "/app/shared", HERE.parent.parent / "core" / "static"):
        if p and (Path(p) / "app.css").exists():
            return Path(p)
    raise RuntimeError("Theme not found: set ASK_SHARED_DIR to the folder holding app.css")


def interval_hours(value: Any) -> float:
    """Re-sync interval from a form or ask.yaml: empty = 24, 0 (or less) = never, else at least 0.25."""
    if value is None or str(value).strip() == "":
        return 24.0
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 24.0
    return 0.0 if v <= 0 else max(0.25, v)


def ago(ts: float | None) -> str:
    if not ts:
        return "never"
    s = int(time.time() - ts)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h ago"
    return f"{s // 86400} d ago"


def create_app() -> FastAPI:
    logging.basicConfig(level=os.environ.get("ASK_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    db = DB(cfg.data_dir / "ask.db")

    # Modules (modules.py): zips in the inbox install first, then every module loads.
    registry = Registry(cfg.modules_dirs, cfg.sources_dirs, cfg.installed_dir, inbox=cfg.inbox_dir,
                        keys_dir=cfg.trusted_keys_dir, policy=cfg.unsigned_policy)
    for row in registry.process_inbox():
        (log.info if row["ok"] else log.error)("module inbox %s: %s", row["zip"], row.get("error") or "installed")
    registry.load()
    mcp.HIDDEN_MODULES = lambda: {m.id for m in registry.mods.values() if not m.available}

    def settings() -> dict[str, Any]:
        merged = dict(cfg.defaults)
        for k, v in db.get_settings().items():
            if k in SETTINGS:
                try:
                    merged[k] = coerce(SETTINGS[k]["type"], v)
                except (TypeError, ValueError):
                    pass
        # MCP servers over HTTP: the ones typed on the MCP tools page, then those of tools
        # modules (a name typed on the page wins).
        user = merged.get("mcp_http_servers") or ""
        merged["mcp_http_user"] = user
        typed = {ln.split("=", 1)[0].strip() for ln in user.splitlines() if "=" in ln}
        extra = [ln for ln in registry.http_tools().splitlines() if ln.split("=", 1)[0].strip() not in typed]
        merged["mcp_http_servers"] = "\n".join([x for x in [user.strip()] if x] + extra)
        # The host agent is a macOS module: off, missing or on another OS = no agent at all.
        hm = registry.mods.get("mac-host-agent")
        if not (hm and hm.available):
            merged["agent_url"] = ""
        return merged

    def plugins():
        return registry.sources()

    indexer = Indexer(db, cfg.data_dir, plugins, settings)
    drawio.init(cfg.data_dir / "diagrams")
    upload_max = int(float(os.environ.get("ASK_UPLOAD_MAX_MB") or 200) * 1024 * 1024)

    def uploaded_files(name: str) -> list[dict[str, Any]]:
        d = indexer.upload_dir(name)
        if not d.is_dir():
            return []
        return [{"name": p.name, "size_mb": round(p.stat().st_size / 1048576, 1), "uploaded": ago(p.stat().st_mtime)}
                for p in sorted(d.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
                if p.is_file() and p.suffix.lower() in UPLOAD_TYPES]

    # Seed sources from ask.yaml once; after that the Sources page owns them.
    for src in cfg.sources:
        if src.get("name") and not db.get_source(src["name"]):
            db.upsert_source({**src, "origin": "config"})

    scheduler = BackgroundScheduler(timezone="UTC")
    sampler = Sampler(db, settings)
    # The sampler runs every 10 s; don't log "Running job ..." for every run.
    logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)

    def due_syncs() -> None:
        if not control.is_on("ask"):
            return          # Settings → Apps on / off: Ask is paused
        now = time.time()
        for s in db.list_sources():
            if not s["enabled"] or indexer.is_running(s["name"]):
                continue
            last = s.get("last_end") or 0
            if s["status"] == "never":
                indexer.start(s["name"])            # first sync of a new source, whatever its schedule
            elif s["sync_schedule"].get("frequency"):
                continue                            # set day and time: its own job (refresh_sync_jobs)
            # 0 hours = never re-sync on a schedule (only the first sync and "Sync now").
            elif s["interval_hours"] > 0 and now - last > s["interval_hours"] * 3600:
                indexer.start(s["name"])

    def scheduled_sync(name: str) -> None:
        if not control.is_on("ask"):
            return
        s = db.get_source(name)
        if s and s["enabled"] and not indexer.is_running(name):
            log.info("scheduled sync of %s (%s)", name, sched.sync_when(s))
            indexer.start(name)

    def refresh_sync_jobs() -> None:
        """One scheduler job per enabled source that re-syncs at a set day and time."""
        for job in scheduler.get_jobs():
            if job.id.startswith("source-sync-"):
                job.remove()
        for s in db.list_sources():
            sch = s["sync_schedule"]
            if not (s["enabled"] and sch.get("frequency")):
                continue
            try:
                scheduler.add_job(scheduled_sync, sched.trigger({**sch, "every_hours": 6}), args=[s["name"]],
                                  id=f"source-sync-{s['name']}", replace_existing=True, max_instances=1,
                                  coalesce=True, misfire_grace_time=3600)
            except Exception:  # noqa: BLE001 - a broken schedule must not stop the others
                log.exception("source %s: bad sync schedule %s", s["name"], sch)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Every 10 minutes: sync each enabled source whose interval has passed. The first
        # check runs 5 seconds after start, so a new install indexes without a click.
        scheduler.add_job(due_syncs, "interval", minutes=10, id="due-syncs",
                          next_run_time=datetime.now(timezone.utc) + timedelta(seconds=5))
        # Performance page: one sample of the container, Ollama and the host agent every 10 s.
        scheduler.add_job(sampler.sample, "interval", seconds=SAMPLE_SECONDS, id="perf-sample",
                          max_instances=1, coalesce=True, next_run_time=datetime.now(timezone.utc) + timedelta(seconds=2))
        # Scheduled prompts: one job per enabled schedule. Sources with a set sync time: one job each.
        schedules.register_all()
        refresh_sync_jobs()
        scheduler.start()
        yield
        scheduler.shutdown(wait=False)

    app = FastAPI(title="vCommunity Ask API", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None,
                  description="Questions answered from your own knowledge sources by a local Ollama model.")
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.mount("/shared", StaticFiles(directory=shared_dir()), name="shared")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals["asset_v"] = asset_version(HERE / "static", shared_dir())
    templates.env.globals["sync_when"] = sched.sync_when
    reports = Reports(cfg.data_dir / "reports", templates.env, shared_dir(), HERE / "static")
    rag.REPORTS = reports

    def report_template() -> dict[str, Any] | None:
        key = settings().get("report_template") or ""
        return next((t for t in registry.report_templates() if t["key"] == key), None) if key else None
    reports.template_for = report_template
    usage = webusage.Usage(db)
    webusage.RECORDER = usage.record
    webusage.MONTH_COST = usage.month_cost
    templates.env.filters["ago"] = ago

    # -- auth -----------------------------------------------------------------
    api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

    def token_ok(supplied: str) -> bool:
        return not cfg.api_tokens or any(secrets.compare_digest(supplied or "", t) for t in cfg.api_tokens)

    def supplied_token(request: Request, api_key: str | None) -> str:
        auth = request.headers.get("authorization", "")
        return auth[7:].strip() if auth.lower().startswith("bearer ") else (api_key or "")

    def require_token(request: Request, api_key: str | None = Security(api_key_header)) -> None:
        if not token_ok(supplied_token(request, api_key)):
            raise HTTPException(status_code=401, detail="Missing or invalid API token")

    def same_origin(request: Request) -> None:
        """The UI endpoints have no login (like the first container), so at least refuse
        requests that another web site's page sends from the user's browser."""
        origin = request.headers.get("origin")
        if origin and urlparse(origin).netloc != request.headers.get("host"):
            raise HTTPException(status_code=403, detail="Cross-site request refused")

    def require_admin(request: Request, api_key: str | None = Security(api_key_header)) -> None:
        same_origin(request)
        if not token_ok(supplied_token(request, api_key)):
            raise HTTPException(status_code=401, detail="Enter the API token (ASK_API_TOKEN in .env) to change this.")

    def source_examples() -> list[str]:
        return [e for s in db.list_sources() if s["enabled"] for e in s["examples"]]

    def example_questions(s: dict[str, Any]) -> list[str]:
        """New chat's example boxes: Settings -> Example questions, else the sources' examples."""
        own = [line.strip() for line in str(s.get("chat_examples") or "").splitlines() if line.strip()]
        return own or source_examples()

    # -- page helpers ---------------------------------------------------------
    def page(request: Request, name: str, active: str, **ctx: Any) -> HTMLResponse:
        s = settings()
        return templates.TemplateResponse(request, name, {
            "active": active, "chats": db.list_chats(max(1, min(200, int(s.get("recent_chats") or 10)))), "sources": db.list_sources(),
            "observability_url": follow_host(s["observability_url"], request.url.hostname) if control.is_on("observability") else "",
            "ask_paused": not control.is_on("ask"), "version": __version__,
            "auth": bool(cfg.api_tokens), "settings": s, "obsidian_ready": obsidian.configured(), **ctx})

    def scope_list(scope: Any) -> list[str] | None:
        """Source names a question may use. "All sources" leaves spreadsheet sources and
        disabled sources out: those are used only when picked by name. When every source picked
        by name is gone (deleted or renamed), the answer is [] = No sources (just the model),
        not All sources, so a question never searches sources nobody picked."""
        srcs = db.list_sources()
        if isinstance(scope, str):          # "isvara" or "isvara,vcrocs" (saved chats, /api/search)
            scope = [n.strip() for n in scope.split(",") if n.strip()]
        if not scope or "all" in scope:
            # "-" matches no source, so with only spreadsheet sources "All" searches nothing.
            return [s["name"] for s in srcs if s["plugin"] != "spreadsheet" and s.get("enabled", True)] or ["-"]
        names = [str(n) for n in scope]
        known = {s["name"] for s in srcs}
        return [n for n in names if n in known]

    def usable_scopes() -> set[str]:
        """Every Sources pick that can be used right now (the same chips the chat page shows)."""
        cfg = settings()
        names = {s["name"] for s in db.list_sources() if s.get("enabled", True)}
        names |= {sc for sc in websearch.SCOPES if websearch.status_of(cfg, sc)["available"]}
        names |= {"mcp:" + s["name"] for s in mcp.quick_servers(cfg["agent_url"], cfg["mcp_http_servers"])}
        return names

    def split_scope(scope: Any) -> tuple[list[str] | None, list[str]]:
        """The Sources menu value as (knowledge sources, MCP servers). "mcp:<server>" entries
        are MCP tools; with only those picked, no knowledge source is searched (an empty list)."""
        items = [n.strip() for n in scope.split(",")] if isinstance(scope, str) else [str(n) for n in (scope or [])]
        tools = [n[4:] for n in items if n.startswith("mcp:") and n[4:]]
        # "web:ollama" / "web:brave" / "web:fetch" = web tools, passed on with the MCP servers.
        tools += [s for s in websearch.SCOPES if s in items]
        rest = [n for n in items if n and n != "none" and not n.startswith(("mcp:", "web:"))]
        # "none" = No sources (just the model): no search at all ([] sources, no tools).
        if "none" in items and not rest:
            return [], tools
        if tools and not rest:
            return [], tools
        return scope_list(rest or "all"), tools

    # Answer quality test: replays saved prompts with the current settings (Settings page button).
    evaluator = EvalRunner(db, settings, scope_list)
    # Scheduled prompts: answered on a schedule and emailed (Scheduled prompts page).
    schedules = sched.Schedules(db, settings, split_scope, indexer, reports, scheduler)
    schedules.delivery = registry.delivery
    # Saved prompts: a prompt with its sources, asked again with one click.
    saved = saved_mod.Saved(db)

    # -- pages ----------------------------------------------------------------
    @app.get("/", include_in_schema=False)
    def home():
        return RedirectResponse("/chat")

    @app.get("/chat", response_class=HTMLResponse, include_in_schema=False)
    def chat_new(request: Request):
        s = settings()
        examples = example_questions(s)[:max(0, min(24, int(s.get("chat_examples_count", 6) or 0)))]
        return page(request, "chat.html", "/chat", chat=None, messages=[], examples=examples, stats=db.stats(),
                    mcp_servers=mcp.quick_servers(settings()["agent_url"], settings()["mcp_http_servers"]), web_search=websearch.status(settings()),
                    brave_search=websearch.brave_status(settings()), local_fetch=websearch.local_status(settings()))

    @app.get("/chat/{chat_id}", response_class=HTMLResponse, include_in_schema=False)
    def chat_page(request: Request, chat_id: str):
        chat = db.get_chat(chat_id)
        if not chat:
            return RedirectResponse("/chat")
        return page(request, "chat.html", f"/chat/{chat_id}", chat=chat, messages=db.messages(chat_id),
                    examples=[], stats=db.stats(), mcp_servers=mcp.quick_servers(settings()["agent_url"], settings()["mcp_http_servers"]),
                    web_search=websearch.status(settings()), brave_search=websearch.brave_status(settings()), local_fetch=websearch.local_status(settings()))

    @app.get("/sources", response_class=HTMLResponse, include_in_schema=False)
    def sources_page(request: Request):
        srcs = db.list_sources()
        for s in srcs:
            view = _source_view(s)
            s["status"], s["last_error"] = view["status"], view["last_error"]
            if s["plugin"] in UPLOAD_TYPES_BY_PLUGIN:
                s["uploads"] = uploaded_files(s["name"])
                s["upload_types"] = ",".join(sorted(UPLOAD_TYPES_BY_PLUGIN[s["plugin"]]))
                s["upload_mode"] = s["options"].get("uploads") or UPLOAD_DEFAULT_MODE[s["plugin"]]
            if s["plugin"] == "spreadsheet":
                st = db.get_state(s["name"])["state"]
                s["tables"] = [{"table": t["table"], "sheet": t["sheet"], "rows": t["rows"]} for t in st.get("tables") or []]
        pl = plugins()
        return page(request, "sources.html", "/sources", plugins=pl, stats=db.stats(), sources=srcs,
                    plugins_json={n: p.options for n, p in pl.items()}, weekdays=sched.WEEKDAYS,
                    sync_frequencies=sched.SYNC_FREQUENCIES, default_tz=sched.DEFAULT_TZ,
                    in_use={s["name"]: schedules.using_source(s["name"]) for s in srcs})

    @app.get("/sources/{name}", response_class=HTMLResponse, include_in_schema=False)
    def source_docs(request: Request, name: str):
        src = db.get_source(name)
        if not src:
            raise HTTPException(404, "Unknown source")
        return page(request, "source_docs.html", "/sources", src=src, docs=db.list_documents(name))

    @app.get("/doc/{row}", response_class=HTMLResponse, include_in_schema=False)
    def doc_page(request: Request, row: int):
        d = db.get_document(row)
        if not d:
            raise HTTPException(404, "Document not found")
        # Point relative image links at /files/<source>/<path>.
        base = os.path.dirname(d["path"])

        def fix(m: re.Match[str]) -> str:
            src = m.group(2)
            if re.match(r"^[a-z]+://", src) or src.startswith("/"):
                return m.group(0)
            p = os.path.normpath(os.path.join(base, src)).replace(os.sep, "/")
            return f"![{m.group(1)}]({rag.file_url(d['source'], p)})"
        body = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", fix, d["text"])
        linked = {}
        for t, ids in (d["links"] or {}).items():
            found = {x["doc_id"]: x for x in db.find_documents(d["source"], ids)}
            linked[t] = [{"doc_id": i, "row": found[i]["id"] if i in found else None,
                          "title": found[i]["title"] if i in found else i} for i in ids]
        return page(request, "doc.html", "/sources", doc=d, body=body, linked=linked)

    # -- HTML reports (made by report and dashboard questions) --------------------
    @app.get("/reports", response_class=HTMLResponse, include_in_schema=False)
    def reports_page(request: Request):
        return page(request, "reports.html", "/reports", reports=reports.list())

    @app.get("/reports/{rid}.html", include_in_schema=False)
    def report_file(rid: str, download: bool = False):
        p = reports.path(rid)
        if not p:
            raise HTTPException(404, "Report not found")
        meta = reports.meta(rid) or {}
        slug = re.sub(r"[^a-z0-9]+", "-", str(meta.get("title", rid)).lower()).strip("-")[:60] or rid
        headers = {
            # Everything the report needs is inside the file: no network access at all.
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                       "img-src data: blob:; font-src data:; base-uri 'none'; form-action 'none'",
            "X-Content-Type-Options": "nosniff",
        }
        if meta.get("kind") == "page":
            # Written by the model: run it in a sandbox (its own opaque origin, even when opened
            # in a tab), so its scripts can't read Ask's storage or call Ask. Pictures from https
            # are allowed; everything else stays blocked.
            headers["Content-Security-Policy"] = (
                "sandbox allow-scripts allow-popups allow-modals; default-src 'none'; script-src 'unsafe-inline'; "
                "style-src 'unsafe-inline'; img-src data: blob: https:; font-src data:; base-uri 'none'; form-action 'none'")
        if download:
            headers["Content-Disposition"] = f'attachment; filename="ask-report-{slug}.html"'
        return FileResponse(p, media_type="text/html; charset=utf-8", headers=headers)

    @app.get("/api/reports", tags=["reports"], dependencies=[Depends(require_token)])
    def api_reports():
        return {"reports": reports.list()}

    @app.post("/ui/reports/delete", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_reports_delete(body: dict = Body(...)):
        """Delete several reports: {"ids": [...]} or every report: {"all": true}."""
        ids = [r["id"] for r in reports.list()] if body.get("all") is True else body.get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise HTTPException(400, "Send ids (a list of report ids) or all: true")
        deleted = sum(1 for rid in ids if reports.delete(rid))
        return {"ok": True, "deleted": deleted}

    @app.post("/ui/reports/{rid}/delete", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_report_delete(rid: str):
        if not reports.delete(rid):
            raise HTTPException(404, "Report not found")
        return {"ok": True}

    # -- MCP tools ---------------------------------------------------------------
    def mcp_payload(fresh: bool) -> dict[str, Any]:
        s = settings()
        info = mcp.servers(s["agent_url"], fresh=fresh, http=s["mcp_http_servers"])
        policy = mcp.load_policy(s["mcp_tools"])
        for srv in info["servers"]:
            for t in srv.get("tools") or []:
                t["policy"] = mcp.policy_of(policy, srv["name"], t)
                t["read_only"] = mcp.read_only(t)
        return {**info, "agent_url": s["agent_url"], "agent_token_set": bool(os.environ.get("ASK_AGENT_TOKEN")),
                "http_servers": s["mcp_http_user"], "module_servers": registry.tool_modules(), "drawio_editor_url": s.get("drawio_editor_url") or "",
                "drawio_open": s.get("drawio_open") or "editor", "drawio_libs": drawio_libs.summary(),
                "max_rounds": s["mcp_max_rounds"], "result_chars": s["mcp_result_chars"]}

    @app.get("/tools", response_class=HTMLResponse, include_in_schema=False)
    def tools_page(request: Request):
        return page(request, "tools.html", "/tools")

    @app.get("/ui/mcp", include_in_schema=False)
    def ui_mcp(fresh: bool = False):
        return mcp_payload(fresh)

    @app.get("/api/mcp", tags=["mcp"], dependencies=[Depends(require_token)])
    def api_mcp():
        """MCP servers offered by the host agent, their tools and each tool's policy
        (allow, ask, off). Pick a server for a question with `"sources": ["mcp:<server>"]`
        on POST /api/ask; tools set to "ask" are refused there (they need the chat page)."""
        return mcp_payload(True)

    @app.post("/ui/mcp/policy", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_mcp_policy(body: dict = Body(...)):
        pol = {str(k): v for k, v in (body.get("policy") or {}).items() if v in mcp.POLICIES and "/" in str(k)}
        old = mcp.load_policy(settings()["mcp_tools"])
        old.update(pol)
        db.set_setting("mcp_tools", json.dumps(old, sort_keys=True))
        if "mcp_http_servers" in body:
            text = str(body.get("mcp_http_servers") or "").strip()
            _, bad = mcp_http.parse(text)
            if bad:
                raise HTTPException(400, "HTTP MCP servers: " + "; ".join(bad))
            if text == (cfg.defaults.get("mcp_http_servers") or ""):
                db.delete_setting("mcp_http_servers")
            else:
                db.set_setting("mcp_http_servers", text)
        if "drawio_editor_url" in body:
            url = str(body.get("drawio_editor_url") or "").strip()
            if url and not re.match(r"^https?://[^\s/]+", url):
                raise HTTPException(400, "draw.io editor URL: start it with http:// or https://")
            if url == (cfg.defaults.get("drawio_editor_url") or ""):
                db.delete_setting("drawio_editor_url")
            else:
                db.set_setting("drawio_editor_url", url)
        if body.get("drawio_open") not in (None, ""):
            mode = str(body["drawio_open"])
            if mode not in ("editor", "desktop"):
                raise HTTPException(400, "drawio_open: editor or desktop")
            if mode == (cfg.defaults.get("drawio_open") or "editor"):
                db.delete_setting("drawio_open")
            else:
                db.set_setting("drawio_open", mode)
        for key, lo, hi in (("mcp_max_rounds", 1, 20), ("mcp_result_chars", 1000, 200000)):
            if body.get(key) not in (None, ""):
                try:
                    v = int(body[key])
                except (TypeError, ValueError):
                    raise HTTPException(400, f"{key}: not a number")
                if not lo <= v <= hi:
                    raise HTTPException(400, f"{key}: use {lo} to {hi}")
                if v == cfg.defaults.get(key):
                    db.delete_setting(key)
                else:
                    db.set_setting(key, v)
        return {"ok": True}

    @app.post("/ui/mcp/{name}/reload", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_mcp_reload(name: str):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
            raise HTTPException(400, "Bad server name")
        try:
            return {"ok": True, "server": mcp.reload(settings()["agent_url"], name, settings()["mcp_http_servers"])}
        except Exception as e:  # noqa: BLE001 - shown on the page
            raise HTTPException(502, f"Reload failed: {e}")

    @app.post("/ui/mcp/confirm", include_in_schema=False)
    def ui_mcp_confirm(request: Request, body: dict = Body(...)):
        """Run or Cancel for a tool set to "ask". The key is sent only to the chat that asked."""
        same_origin(request)
        if not mcp.APPROVALS.answer(str(body.get("key") or ""), bool(body.get("run"))):
            raise HTTPException(404, "This question is no longer waiting (answered, stopped or timed out).")
        return {"ok": True}

    # -- performance -----------------------------------------------------------
    def perf_payload(hours: float) -> dict[str, Any]:
        s = settings()
        return {"now": sampler.last or sampler.sample(), "history": sampler.history(hours),
                "answers": sampler.answers(max(hours, 24.0)), "num_ctx": s["num_ctx"], "chat_model": s["chat_model"],
                "agent_url": s.get("agent_url") or "", "agent_token_set": bool(os.environ.get("ASK_AGENT_TOKEN")),
                "sample_seconds": SAMPLE_SECONDS, "web": usage.summary(s)}

    @app.get("/performance", response_class=HTMLResponse, include_in_schema=False)
    def performance_page(request: Request):
        return page(request, "performance.html", "/performance")

    @app.get("/ui/perf", include_in_schema=False)
    def ui_perf(request: Request, hours: float = 1.0):
        same_origin(request)
        obs = settings().get("observability_url") or ""
        return {**perf_payload(hours),
                "observability_url": follow_host(obs, request.url.hostname) if obs and control.is_on("observability") else ""}

    @app.get("/perf/container", include_in_schema=False)
    def perf_container():
        # Raw cgroup counters of this container for the dashboards' Performance page.
        # Numbers only (CPU time, memory, byte counts), so no token is needed.
        from .perf import container_raw
        raw = container_raw()
        try:
            raw["uptime"] = round(time.time() - Path("/proc/1").stat().st_mtime)
        except OSError:
            raw["uptime"] = None
        return {**raw, "app": "ask", "version": __version__}

    @app.get("/api/perf", tags=["performance"], dependencies=[Depends(require_token)])
    def api_perf(hours: float = 1.0):
        """Latest sample (container, Ollama, host agent), history (up to 24 h), recent answer speeds and
        `web`: web search usage made by Ask (this month and the last 30 days, estimated cost, Brave quota)."""
        return perf_payload(hours)

    @app.get("/about", response_class=HTMLResponse, include_in_schema=False)
    def about(request: Request):
        import platform
        readme = find_readme()
        return page(request, "about.html", "/about", repo=REPO_URL, counts=db.stats(),
                    readme=readme.read_text(encoding="utf-8") if readme else "",
                    python=platform.python_version())

    @app.get("/about/screenshots/{name}", include_in_schema=False)
    def about_screenshot(name: str):
        readme = find_readme()
        folder = readme.parent / "docs" / "screenshots" if readme else None
        if not folder or not re.fullmatch(r"[\w.-]+\.(png|jpe?g|gif|svg|webp)", name, re.I) or not (folder / name).is_file():
            raise HTTPException(404, "Not found")
        return FileResponse(folder / name)

    @app.get("/settings", response_class=HTMLResponse, include_in_schema=False)
    def settings_page(request: Request):
        overridden = set(db.get_settings())
        return page(request, "settings.html", "/settings", spec=SETTINGS, overridden=overridden,
                    obsidian_default=obsidian.default_path(), obsidian_root=obsidian.HOST_ROOT,
                    obsidian_vault_auto=os.path.basename(obsidian.HOST_VAULT or obsidian.HOST_ROOT),
                    defaults=cfg.defaults, config_path=str(cfg.path), web_key_set=bool(websearch.api_key()), brave_key_set=bool(websearch.brave_key()),
                    apps=control.status(), activity=syslog_out.status(settings()),
                    eval_runs=evaluator.runs(5), eval_running=evaluator.running,
                    eval_available=len(evaluator.candidates(MAX_PROMPTS)), eval_max=MAX_PROMPTS,
                    source_examples=source_examples(), local_folders=hostfolders.roots(),
                    host_home=hostfolders.host_home())

    # -- answer quality test ----------------------------------------------------
    @app.get("/eval/{rid}", response_class=HTMLResponse, include_in_schema=False)
    def eval_page(request: Request, rid: int, vs: int | None = None):
        run = evaluator.run(rid, vs)
        if not run:
            raise HTTPException(404, "Unknown test run")
        return page(request, "eval.html", "/settings", run=run, running=evaluator.running,
                    all_runs=[r for r in evaluator.runs(50) if r["id"] != rid and r["done"]])

    @app.get("/ui/eval/{rid}", include_in_schema=False)
    def ui_eval(rid: int):
        run = evaluator.run(rid)
        if not run:
            raise HTTPException(404, "Unknown test run")
        return {"id": rid, "status": run["status"], "done": run["done"], "total": run["total"]}

    @app.post("/ui/eval/run", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_eval_run(body: dict = Body(default={})):
        return _start_eval(body)

    @app.post("/ui/eval/stop", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_eval_stop():
        evaluator.stop()
        return {"ok": True}

    @app.post("/ui/eval/{rid}/delete", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_eval_delete(rid: int):
        evaluator.delete(rid)
        return {"ok": True}

    def _start_eval(body: dict) -> dict:
        if not control.is_on("ask"):
            raise HTTPException(503, "Ask is switched off (Settings, Apps on / off).")
        try:
            count = int(body.get("count") or 10)
        except (TypeError, ValueError):
            raise HTTPException(400, "count must be a number")
        try:
            rid = evaluator.start(count, bool(body.get("judge", True)), str(body.get("model") or ""),
                                  str(body.get("judge_model") or ""))
        except (RuntimeError, ValueError) as e:
            raise HTTPException(409, str(e))
        return {"ok": True, "id": rid, "url": f"/eval/{rid}"}

    @app.get("/api/eval/runs", tags=["answer quality test"], dependencies=[Depends(require_token)])
    def api_eval_runs(limit: int = 20):
        """Answer quality test runs, newest first, with their summaries."""
        return evaluator.runs(limit)

    @app.get("/api/eval/runs/{rid}", tags=["answer quality test"], dependencies=[Depends(require_token)])
    def api_eval_run(rid: int, vs: int | None = None):
        """One run: settings, summary, the previous run it is compared with, and every prompt
        (saved answer vs replay: speed, documents used, judge verdict, both answers). `vs`: the run
        to compare with (default: the previous finished run)."""
        run = evaluator.run(rid, vs)
        if not run:
            raise HTTPException(404, "Unknown test run")
        return run

    @app.post("/api/eval/runs", tags=["answer quality test"], dependencies=[Depends(require_token)])
    def api_eval_start(body: dict = Body(default={})):
        """Start a run: {"count": 10, "judge": true, "model": "gemma3:27b", "judge_model": "qwen3.8:27b-mlx"}.
        model / judge_model are optional (default: the saved Chat model; the judge defaults to the
        answering model; use one fixed judge to compare models). Replays the most recent saved prompts that
        were answered from knowledge sources, one at a time, in the background."""
        return _start_eval(body)

    @app.get("/ui/activity-log", include_in_schema=False)
    def ui_activity_status():
        """Where the activity log goes, and how many messages were sent or dropped."""
        return syslog_out.status(settings())

    @app.post("/ui/activity-log/test", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_activity_test(body: dict = Body(default={})):
        """Send one test message to the URL typed on the Settings page (saved or not)."""
        url = str(body.get("url") or "").strip() or settings()["activity_log_url"]
        return syslog_out.test({**settings(), "activity_log_url": url})

    @app.get("/docs", include_in_schema=False)
    def swagger():
        return get_swagger_ui_html(openapi_url="/openapi.json", title="vCommunity Ask API",
                                   swagger_js_url="/shared/vendor/swagger-ui/swagger-ui-bundle.js",
                                   swagger_css_url="/shared/vendor/swagger-ui/swagger-ui.css",
                                   swagger_favicon_url="/shared/vendor/swagger-ui/favicon-32x32.png",
                                   swagger_ui_parameters={"persistAuthorization": True})

    @app.get("/files/{source}/{path:path}", include_in_schema=False)
    def source_file(source: str, path: str):
        """Images from an indexed source (the diagrams the answers cite). Only image
        files inside that source's folder are served."""
        root = db.get_state(source).get("root")
        if not root:
            raise HTTPException(404)
        root_p = Path(root).resolve()
        f = (root_p / path).resolve()
        if root_p not in f.parents or not f.is_file():
            raise HTTPException(404)
        if f.suffix.lower() == ".pdf":
            # The PDFs of a pdf source, so a cited page opens in the browser (#page=N).
            src = db.get_source(source)
            if not src or src["plugin"] != "pdf":
                raise HTTPException(404)
            return FileResponse(f, media_type="application/pdf", content_disposition_type="inline",
                                headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "max-age=300"})
        if f.suffix.lower() not in IMAGE_TYPES:
            raise HTTPException(404)
        return FileResponse(f, headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
                                        "Cache-Control": "max-age=3600"})

    # -- draw.io diagrams (.drawio files from the draw.io MCP server, see drawio.py) --
    @app.get("/diagrams/{name}", include_in_schema=False)
    def diagram_file(name: str):
        f = drawio.path(name)
        if not f:
            raise HTTPException(404, "No such diagram")
        return FileResponse(f, media_type="application/vnd.jgraph.mxfile", filename=name,
                            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    @app.get("/diagrams/{name}/web", include_in_schema=False)
    def diagram_web(request: Request, name: str):
        """Open a saved diagram in the draw.io web editor (the local editor container when
        drawio_editor_url is set), with your shape libraries in its sidebar."""
        base = str(request.base_url).rstrip("/")
        editor = follow_host(settings().get("drawio_editor_url") or "", request.url.hostname)
        link = drawio.editor_link(name, editor, drawio_libs.files(), base)
        if not link:
            raise HTTPException(404, "No such diagram")
        return RedirectResponse(link, status_code=302)

    @app.get("/drawio-libs/{file}", include_in_schema=False)
    def drawio_library(file: str):
        """Your draw.io shape libraries, for the editor's sidebar (it fetches them cross-origin)."""
        if file not in drawio_libs.files():
            raise HTTPException(404, "No such library")
        return FileResponse(drawio_libs.DIR / file, media_type="application/xml",
                            headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store",
                                     "X-Content-Type-Options": "nosniff"})

    @app.post("/ui/diagrams/{name}/open", include_in_schema=False)
    def diagram_open(request: Request, name: str):
        """Open the diagram in draw.io Desktop on the Mac, through the host agent."""
        same_origin(request)
        f = drawio.path(name)
        if not f:
            raise HTTPException(404, "No such diagram")
        url = (settings().get("agent_url") or "").strip()
        if not url:
            raise HTTPException(409, "No host agent (Settings > Host agent URL), so the file is downloaded instead")
        try:
            r = requests.post(url.rstrip("/") + "/drawio/open", headers=mcp._headers(), timeout=20,
                              json={"name": name, "xml": f.read_text(encoding="utf-8")})
        except requests.RequestException as e:
            raise HTTPException(502, f"The host agent did not answer ({e.__class__.__name__})")
        if r.status_code == 404:
            raise HTTPException(409, "The host agent is older than 0.4.0: re-run the agent installer")
        try:
            d = r.json()
        except ValueError:
            d = {}
        if r.status_code != 200 or not d.get("ok"):
            raise HTTPException(502, d.get("error") or f"Host agent: HTTP {r.status_code}")
        return {"ok": True, "path": d.get("path", "")}

    @app.post("/ui/notes", include_in_schema=False)
    def ui_notes(request: Request, body: dict = Body(...)):
        """Save an answer as a new note in Apple Notes on the Mac, through the host agent."""
        same_origin(request)
        s = settings()
        if not s.get("notes_enabled", True):
            raise HTTPException(409, "Apple Notes is switched off in Settings")
        answer = str(body.get("answer") or "").strip()
        if not answer:
            raise HTTPException(400, "Nothing to save")
        question = " ".join(str(body.get("question") or "").split())
        title = (question[:80] + ("…" if len(question) > 80 else "")) if question else "vCommunity Ask answer"
        chat_id = str(body.get("chat_id") or "")
        link = (str(request.base_url).rstrip("/") + "/chat/" + quote(chat_id)) if re.match(r"^[\w-]{1,80}$", chat_id) else ""
        md = answer if not question else f"**Question:** {question}\n\n{answer}"
        try:
            result = applenotes.send(s.get("agent_url") or "", title, md, s.get("notes_folder") or "", link,
                                     "Saved from vCommunity Ask " + time.strftime("%Y-%m-%d %H:%M"))
        except RuntimeError as e:
            raise HTTPException(502, str(e))
        return {"ok": True, "result": result}

    @app.post("/ui/obsidian", include_in_schema=False)
    def ui_obsidian(request: Request, body: dict = Body(...)):
        """Save an answer as a new Markdown note in the Obsidian notes folder (setting obsidian_path)."""
        same_origin(request)
        s = settings()
        if not s.get("obsidian_enabled", True):
            raise HTTPException(409, "Obsidian is switched off in Settings")
        answer = str(body.get("answer") or "").strip()
        if not answer:
            raise HTTPException(400, "Nothing to save")
        question = " ".join(str(body.get("question") or "").split())
        title = (question[:80] + ("…" if len(question) > 80 else "")) if question else "vCommunity Ask answer"
        chat_id = str(body.get("chat_id") or "")
        link = (str(request.base_url).rstrip("/") + "/chat/" + quote(chat_id)) if re.match(r"^[\w-]{1,80}$", chat_id) else ""
        md = answer if not question else f"**Question:** {question}\n\n{answer}"
        try:
            d = obsidian.save(s, title, md, link, "Saved from vCommunity Ask " + time.strftime("%Y-%m-%d %H:%M"),
                              extra={"question": question} if question else None)
        except RuntimeError as e:
            raise HTTPException(502, str(e))
        return {"ok": True, **d}

    # -- UI endpoints (used by the pages) --------------------------------------
    @app.post("/ui/chat", include_in_schema=False)
    def ui_chat(request: Request, body: dict = Body(...)):
        same_origin(request)
        paused()
        question = (body.get("question") or "").strip()
        if not question:
            raise HTTPException(400, "Empty question")
        chat_id = body.get("chat_id") or ""
        scope = body.get("scope") or "all"
        if not chat_id or not db.get_chat(chat_id):
            title = str(body.get("title") or "").strip() or question     # a saved prompt's name
            chat_id = db.new_chat(title, ",".join(map(str, scope)) if isinstance(scope, list) else str(scope))
        docs, tools = split_scope(scope)
        cfg_now = settings()
        if str(body.get("model") or "").strip():    # a saved prompt's own model, for this answer only
            cfg_now = {**cfg_now, "chat_model": str(body["model"]).strip()}
        stream = rag.answer_stream(db, cfg_now, chat_id, question, docs, tools)
        try:
            saved_id = int(body.get("saved_id") or 0)
        except (TypeError, ValueError):
            saved_id = 0
        if saved_id:
            stream = count_saved_use(stream, saved_id)
        return StreamingResponse(stream,
                                 media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def count_saved_use(stream, saved_id: int):
        """Pass the answer through; a saved prompt's use is counted only when the answer
        finished (its "done" event), not when it failed or was stopped."""
        for part in stream:
            yield part
            if part.startswith("event: done\n"):
                try:
                    saved.used(saved_id)
                except Exception:   # a deleted prompt: nothing to count
                    pass

    @app.post("/ui/chats/delete", include_in_schema=False)
    def ui_delete_chats(request: Request, body: dict = Body(...)):
        """Delete several chats at once (the sidebar's Select mode)."""
        same_origin(request)
        ids = [i for i in (body.get("ids") or []) if isinstance(i, str)][:500]
        for cid in ids:
            db.delete_chat(cid)
        return {"ok": True, "deleted": len(ids)}

    @app.post("/ui/chats/{chat_id}/delete", include_in_schema=False)
    def ui_delete_chat(request: Request, chat_id: str):
        same_origin(request)
        db.delete_chat(chat_id)
        return {"ok": True}

    @app.get("/ui/ollama", include_in_schema=False)
    def ui_ollama(url: str = ""):
        """Settings page Test connection for Ollama (the URL in the form, saved or not)."""
        return llm.check(llm.OLLAMA, url or settings()["ollama_url"])

    @app.get("/ui/lmstudio", include_in_schema=False)
    def ui_lmstudio(url: str = ""):
        """Settings page Test connection for LM Studio."""
        return llm.check(llm.LMSTUDIO, url or settings()["lmstudio_url"])

    @app.get("/ui/llamacpp", include_in_schema=False)
    def ui_llamacpp(url: str = ""):
        """Settings page Test connection for llama.cpp (llama-server)."""
        return llm.check(llm.LLAMACPP, url or settings()["llamacpp_url"])

    @app.get("/ui/models", include_in_schema=False)
    def ui_models():
        """Every model of the providers that are on (model menus, saved and scheduled prompts)."""
        return llm.client(settings()).models()

    @app.get("/api/models", tags=["chat"], dependencies=[Depends(require_token)])
    def api_models():
        """Models Ask can use now, from Ollama, LM Studio and llama.cpp (whichever are turned on).
        LM Studio model names start with `lmstudio:`, llama.cpp ones with `llamacpp:`; use the name as is for `chat_model`,
        `embed_model` or a saved / scheduled prompt's model."""
        return llm.client(settings()).models()

    @app.get("/ui/folders", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_folders(path: str = "", hidden: bool = False):
        """Folder picker: the shared local folders, or the sub-folders of one (needs the API token,
        since it lists folder names on the computer)."""
        try:
            return hostfolders.browse(path, hidden)
        except LookupError as e:
            raise HTTPException(status_code=404, detail=str(e)) from None

    @app.get("/ui/sources", include_in_schema=False)
    def ui_sources():
        return {"sources": [_source_view(s) for s in db.list_sources()], "stats": db.stats()}

    def _source_view(s: dict[str, Any]) -> dict[str, Any]:
        status, error = s["status"], s["last_error"]
        if indexer.is_running(s["name"]):
            status = "running"
        elif status == "running":  # the app stopped during a sync
            status, error = "error", error or "The last sync was interrupted (app restarted). Press Sync now."
        return {"name": s["name"], "status": status, "progress": s["progress"], "docs": s["docs"],
                "chunks": s["chunks"], "last_ok": ago(s["last_ok"]), "last_error": error,
                "version": s["version"], "enabled": s["enabled"]}

    @app.post("/ui/settings", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_settings(body: dict = Body(...)):
        before = settings()
        errors = {}
        vals = body.get("values") or {}
        try:
            on_after = [bool(coerce("bool", vals.get(k, before.get(k)))) for k in ("ollama_enabled", "lmstudio_enabled", "llamacpp_enabled")]
        except (TypeError, ValueError):
            on_after = [True]
        if not any(on_after):
            return JSONResponse({"ok": False, "errors": {"ollama_enabled": "turn on Ollama, LM Studio or llama.cpp (at least one)"}},
                                status_code=400)
        # The chat and embedding models must come from a provider that stays on.
        on = dict(zip(llm.PROVIDERS, on_after))
        for key, what in (("chat_model", "chat"), ("embed_model", "embedding")):
            name = str(vals.get(key, before.get(key)) or "")
            p = llm.provider_of(name)
            if name and not on[p]:
                errors[key] = (f"{llm.bare(name)} is an {llm.LABELS[p]} model and {llm.LABELS[p]} is turned off. "
                               f"Pick {'an' if what[0] in 'aeiou' else 'a'} {what} model from "
                               + " or ".join(llm.LABELS[q] for q in llm.PROVIDERS if q != p and on[q]))
        if errors:
            return JSONResponse({"ok": False, "errors": errors}, status_code=400)
        for key, value in vals.items():
            if key not in SETTINGS:
                continue
            try:
                v = coerce(SETTINGS[key]["type"], value)
            except (TypeError, ValueError):
                errors[key] = "not a valid value"
                continue
            if key in ("ollama_url", "lmstudio_url", "llamacpp_url") and not re.match(r"^https?://[^\s/]+", str(v)):
                errors[key] = "a full http:// or https:// address, for example http://127.0.0.1:1234"
                continue
            if key == "web_budget" and not (0 <= v <= 100000):
                errors[key] = "use 0 (no budget) to 100000"
                continue
            if key == "chat_examples_count" and not (0 <= v <= 24):
                errors[key] = "use 0 (hide them) to 24"
                continue
            if key == "chat_examples":
                lines = [line.strip() for line in v.splitlines() if line.strip()]
                if len(lines) > 50 or any(len(line) > 300 for line in lines):
                    errors[key] = "at most 50 questions of up to 300 characters"
                    continue
                v = "\n".join(lines)
            if key == "recent_chats" and not (1 <= v <= 200):
                errors[key] = "use 1 to 200"
                continue
            if key in ("top_k", "history_turns", "source_min_chunks") and not (0 <= v <= 50):
                errors[key] = "use 0 to 50"
                continue
            if key == "activity_log_url" and v:
                try:
                    syslog_out.parse_url(v)
                except ValueError as e:
                    errors[key] = str(e)
                    continue
            if v == cfg.defaults.get(key):
                db.delete_setting(key)  # back to the default: keep the table clean
            else:
                db.set_setting(key, v)
        if errors:
            return JSONResponse({"ok": False, "errors": errors}, status_code=400)
        after = settings()
        reindex = before["embed_model"] != after["embed_model"]
        if reindex:
            # Vectors from two models cannot be compared: start again from empty.
            db.reset_index()
            for s in db.list_sources():
                if s["enabled"]:
                    indexer.start(s["name"], full=True)
        return {"ok": True, "reindex": reindex}

    @app.post("/ui/sources/save", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_source_save(body: dict = Body(...)):
        name = (body.get("name") or "").strip().lower()
        if not NAME_RE.match(name):
            raise HTTPException(400, "Name: lower-case letters, digits, - or _ (max 63)")
        plugin = plugins().get(body.get("plugin") or "")
        if not plugin:
            raise HTTPException(400, "Unknown source plug-in")
        options = {}
        for opt in plugin.options:
            v = (body.get("options") or {}).get(opt["key"], opt.get("default"))
            if opt.get("type") == "list" and isinstance(v, str):
                v = [x.strip() for x in v.splitlines() if x.strip()]
            if v not in (None, "", []):
                options[opt["key"]] = v
        examples = body.get("examples") or []
        if isinstance(examples, str):
            examples = [x.strip() for x in examples.splitlines() if x.strip()]
        is_new = db.get_source(name) is None
        sync_schedule = None                 # not in the body (older pages, API): keep the saved one
        if "sync_schedule" in body:
            sync_schedule, errs = sched.clean_sync_schedule(body.get("sync_schedule"))
            if errs:
                raise HTTPException(400, "Re-sync: " + " ".join(errs.values()))
        db.upsert_source({"name": name, "plugin": plugin.name, "title": body.get("title") or name,
                          "enabled": bool(body.get("enabled", True)),
                          "interval_hours": interval_hours(body.get("interval_hours")),
                          "options": options, "examples": examples[:6], "origin": "ui",
                          "sync_schedule": sync_schedule})
        refresh_sync_jobs()
        if body.get("sync_now", is_new):
            indexer.start(name, full=True)
        return {"ok": True, "name": name}

    def paused() -> None:
        if not control.is_on("ask"):
            raise HTTPException(503, "vCommunity Ask is paused. Turn it on in Settings (Apps on / off).")

    @app.post("/ui/apps", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_apps(body: dict = Body(...)):
        try:
            control.set_on(str(body.get("app") or ""), bool(body.get("on")), "ask")
        except control.ControlError as e:
            raise HTTPException(409, str(e))
        return control.status()

    @app.get("/api/apps", tags=["core"], dependencies=[Depends(require_token)])
    def api_apps():
        """Which parts are on: vCommunity Observability and vCommunity Ask (./control/apps.json,
        shared with the dashboards container)."""
        return control.status()

    @app.put("/api/apps/{name}", tags=["core"], dependencies=[Depends(require_token)])
    def api_app_set(name: str, on: bool):
        """Turn `observability` or `ask` on or off. Off pauses it; the container keeps running."""
        try:
            control.set_on(name, on, "ask")
        except control.ControlError as e:
            raise HTTPException(400 if name not in control.APPS else 409, str(e))
        return control.status()

    @app.post("/ui/sources/{name}/sync", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_source_sync(name: str, body: dict = Body(default={})):
        if not db.get_source(name):
            raise HTTPException(404, "Unknown source")
        paused()
        started = indexer.start(name, full=bool(body.get("full")))
        return {"ok": True, "started": started}

    @app.post("/ui/sources/{name}/enabled", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_source_enabled(name: str, body: dict = Body(...)):
        db.set_source_enabled(name, bool(body.get("enabled")))
        refresh_sync_jobs()
        return {"ok": True}

    @app.put("/ui/sources/{name}/files/{filename}", include_in_schema=False, dependencies=[Depends(require_admin)])
    async def ui_upload(name: str, filename: str, request: Request):
        """Upload one file to a spreadsheet (.xlsx, .csv), pdf (.pdf) or openapi (.json,
        .yaml, .yml) source (the raw file is the request body), then sync the source."""
        src = db.get_source(name)
        if not src or src["plugin"] not in UPLOAD_TYPES_BY_PLUGIN:
            raise HTTPException(404, "Uploads are for spreadsheet, PDF and API spec sources")
        types = UPLOAD_TYPES_BY_PLUGIN[src["plugin"]]
        filename = os.path.basename(filename).strip()
        if Path(filename).suffix.lower() not in types or not UPLOAD_NAME_RE.match(filename):
            raise HTTPException(400, f"Upload a {' or '.join(sorted(types))} file (letters, digits, spaces and . _ - ( ) in the name)")
        if int(request.headers.get("content-length") or 0) > upload_max:
            raise HTTPException(413, f"The file is larger than {upload_max // 1048576} MB (ASK_UPLOAD_MAX_MB)")
        folder = indexer.upload_dir(name)
        folder.mkdir(parents=True, exist_ok=True)
        part = folder / f".{filename}.part"
        size = 0
        try:
            with part.open("wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > upload_max:
                        raise HTTPException(413, f"The file is larger than {upload_max // 1048576} MB (ASK_UPLOAD_MAX_MB)")
                    f.write(chunk)
            if size == 0:
                raise HTTPException(400, "The file is empty")
            with part.open("rb") as f:
                head = f.read(4)
            if filename.lower().endswith(".xlsx") and head != b"PK\x03\x04":
                raise HTTPException(400, "That is not an .xlsx workbook (an .xls or .xlsm file? Save it as .xlsx)")
            if filename.lower().endswith(".pdf") and head != b"%PDF":
                raise HTTPException(400, "That is not a PDF file")
            if src["plugin"] == "openapi":
                _check_spec(part, filename)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        if (src["options"].get("uploads") or UPLOAD_DEFAULT_MODE[src["plugin"]]) == "replace":
            for old in folder.iterdir():
                if old.is_file() and old.suffix.lower() in types:
                    old.unlink()
        os.replace(part, folder / filename)
        indexer.start(name)
        return {"ok": True, "name": filename, "size": size}

    @app.post("/ui/sources/{name}/files/{filename}/delete", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_upload_delete(name: str, filename: str):
        f = indexer.upload_dir(name) / os.path.basename(filename)
        if not f.is_file():
            raise HTTPException(404, "No such uploaded file")
        f.unlink()
        indexer.start(name)
        return {"ok": True}

    @app.post("/ui/sources/{name}/delete", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_source_delete(name: str):
        if indexer.is_running(name):
            raise HTTPException(409, "A sync is running; try again when it finishes")
        used = schedules.using_source(name)
        if used:
            raise HTTPException(409, f'"{name}" is used by the scheduled prompt' + ("s " if len(used) > 1 else " ")
                                + ", ".join(f'"{u["name"]}"' for u in used)
                                + (". Change them" if len(used) > 1 else ". Change it")
                                + " to another source on the Scheduled prompts page, then delete the source.")
        db.delete_source(name)
        indexer.remove_workdir(name)
        refresh_sync_jobs()
        return {"ok": True}

    # -- REST API -------------------------------------------------------------
    # -- Scheduled prompts and Saved prompts: routes in routes_schedules.py / routes_saved.py --
    shared = SimpleNamespace(db=db, page=page, paused=paused, settings=settings, split_scope=split_scope,
                             usable_scopes=usable_scopes, require_admin=require_admin, require_token=require_token,
                             same_origin=same_origin,
                             schedules=schedules, saved=saved)
    shared.registry, shared.cfg = registry, cfg
    routes_schedules.register(app, shared)
    routes_saved.register(app, shared)
    routes_modules.register(app, shared)
    try:
        for name in routes_modules.seed_prompts(db, registry, saved):
            log.info("prompt pack: added saved prompt %r", name)
    except Exception:  # noqa: BLE001 - a bad prompt pack must not stop Ask
        log.exception("prompt packs")

    @app.get("/api/health", tags=["core"])
    def health():
        return {"status": "ok", "version": __version__, **db.stats()}

    @app.post("/api/ask", tags=["chat"], dependencies=[Depends(require_token)])
    def api_ask(body: dict = Body(..., examples=[{"question": "What does VM CPU Co-stop mean?", "sources": "all"}])):
        """Ask a question and wait for the whole answer. `sources`: "all", a source name or a
        list of names. Pass `chat_id` from a previous answer to ask a follow-up."""
        paused()
        question = (body.get("question") or "").strip()
        if not question:
            raise HTTPException(400, "Empty question")
        chat_id = body.get("chat_id") or ""
        if not chat_id or not db.get_chat(chat_id):
            s = body.get("sources") or "all"
            chat_id = db.new_chat(question, ",".join(map(str, s)) if isinstance(s, list) else str(s))
        docs, tools = split_scope(body.get("sources"))
        return rag.answer(db, settings(), chat_id, question, docs, tools)

    @app.get("/api/search", tags=["chat"], dependencies=[Depends(require_token)])
    def api_search(q: str, sources: str = "all"):
        """Retrieval only, no model answer: shows which chunks a question would get.
        `sources`: "all" (every source except spreadsheets), a name, or names separated by commas."""
        try:
            info: dict[str, Any] = {}
            scope = scope_list(sources)
            # [] = the picked sources are gone: nothing is searched (not every source).
            items = rag.retrieve(db, settings(), q, scope, info) if scope else []
        except OllamaError as e:
            raise HTTPException(502, str(e))
        return {"query": q, "fts": rag.fts_query(q), "results": rag.source_cards(items),
                "retrieval": info.get("retrieval")}

    @app.get("/api/chats", tags=["chat"], dependencies=[Depends(require_token)])
    def api_chats(limit: int = 50):
        return db.list_chats(limit)

    @app.get("/api/chats/{chat_id}", tags=["chat"], dependencies=[Depends(require_token)])
    def api_chat(chat_id: str):
        chat = db.get_chat(chat_id)
        if not chat:
            raise HTTPException(404, "Unknown chat")
        return {**chat, "messages": db.messages(chat_id)}

    @app.get("/api/sources", tags=["sources"], dependencies=[Depends(require_token)])
    def api_sources():
        return [{**_source_view(s), "title": s["title"], "plugin": s["plugin"], "options": s["options"],
                 "interval_hours": s["interval_hours"], "sync_schedule": s["sync_schedule"],
                 "resync": sched.sync_when(s)} for s in db.list_sources()]

    @app.post("/api/sources/{name}/sync", tags=["sources"], dependencies=[Depends(require_token)])
    def api_source_sync(name: str, full: bool = False):
        if not db.get_source(name):
            raise HTTPException(404, "Unknown source")
        paused()
        return {"started": indexer.start(name, full=full)}

    @app.get("/api/sources/{name}/documents", tags=["sources"], dependencies=[Depends(require_token)])
    def api_source_docs(name: str):
        return db.list_documents(name)

    app.state.db, app.state.indexer, app.state.settings = db, indexer, settings
    return app
