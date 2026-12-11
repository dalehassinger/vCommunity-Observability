"""Modules: the /modules page, its /ui/modules endpoints and the /api/modules REST API.

The registry lives in modules.py (and the shared format in core/modkit). Installing,
updating, rolling back and removing work on ./modules-installed/ask; a change takes effect
after "Restart to load" (the process stops and Docker starts it again)."""
from __future__ import annotations

import os
import re
import signal
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request

from .modules import PLATFORM_API, catalog, install, manifest, versions

SEEDS = """
CREATE TABLE IF NOT EXISTS module_seeds (
  module TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, added REAL NOT NULL,
  PRIMARY KEY (module, kind, name));
"""


def seed_prompts(db: Any, registry: Any, saved: Any) -> list[str]:
    """Add each prompt-pack prompt to Saved prompts once. A prompt the user deleted or renamed
    later is not added again; one with the same name as an existing prompt is left alone."""
    added: list[str] = []
    with db.conn() as c:
        c.executescript(SEEDS)
        done = {(r[0], r[1]) for r in c.execute("SELECT module, name FROM module_seeds WHERE kind='prompt'")}
    have = {r["name"].lower() for r in saved.list()}
    for m, item in registry.prompt_items():
        name = str(item.get("name") or "").strip()
        if not name or (m.id, name) in done:
            continue
        if name.lower() not in have:
            body = {k: item.get(k) for k in ("name", "prompt", "scope", "model", "urls", "tags") if k in item}
            from .saved import tag_list
            body["tags"] = tag_list(body.get("tags")) + ["module"]     # so they are easy to find
            try:
                saved.save(body)
                added.append(name)
                have.add(name.lower())
            except (ValueError, KeyError) as e:
                registry_log(f"module {m.id}: prompt {name!r} not added: {e}")
                continue
        with db.conn() as c:
            c.execute("INSERT OR IGNORE INTO module_seeds (module, kind, name, added) VALUES (?, 'prompt', ?, ?)",
                      (m.id, name, time.time()))
    return added


def registry_log(msg: str) -> None:
    import logging
    logging.getLogger("ask.modules").warning(msg)


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    page, require_admin, require_token = ctx.page, ctx.require_admin, ctx.require_token
    registry, cfg, db, settings = ctx.registry, ctx.cfg, ctx.db, ctx.settings

    def view() -> dict[str, Any]:
        items = []
        for m in registry.mods.values():
            vs = install.versions_of(cfg.installed_dir, m.id) if m.origin == "installed" and cfg.installed_dir else []
            items.append(m.view(vs))
        items.sort(key=lambda x: (x["origin"] != "built-in", x["name"].lower()))
        return {"platform_api": PLATFORM_API, "host_os": manifest.host_os(), "policy": registry.policy,
                "restart_needed": registry.pending_restart, "items": items,
                "report_templates": [{k: v for k, v in t.items() if k not in ("folder", "css")} for t in registry.report_templates()],
                "report_template": settings().get("report_template") or ""}

    def install_kw() -> dict[str, Any]:
        return {"app": "ask", "policy": registry.policy, "keys_dir": cfg.trusted_keys_dir}

    def installed_dir() -> Path:
        if not cfg.installed_dir:
            raise HTTPException(400, "No installed-modules folder is set (modules_installed in ask.yaml)")
        return cfg.installed_dir

    def install_body(data: bytes, filename: str) -> dict[str, Any]:
        if not data:
            raise HTTPException(400, "No file was sent")
        with tempfile.TemporaryDirectory() as tmp:
            z = Path(tmp) / (re.sub(r"[^\w.-]", "_", filename or "module.zip") or "module.zip")
            z.write_bytes(data)
            try:
                res = install.install_zip(z, installed_dir(), **install_kw())
            except (install.InstallError, ValueError, OSError) as e:
                raise HTTPException(400, str(e))
        registry.pending_restart = True
        return {**res.as_dict(), "restart_needed": True}

    def version_action(mid: str, action: str, version: str = "") -> dict[str, Any]:
        base = installed_dir()
        try:
            if action == "rollback":
                version = install.rollback(base, mid)
            elif action == "activate":
                install.activate(base, mid, version)
            elif action == "remove":
                install.remove(base, mid)
            else:
                raise HTTPException(404, "Unknown action")
        except install.InstallError as e:
            raise HTTPException(400, str(e))
        registry.pending_restart = True
        return {"id": mid, "action": action, "version": version, "restart_needed": True}

    def set_enabled(mid: str, on: bool) -> dict[str, Any]:
        try:
            m = registry.set_enabled(mid, on)
        except KeyError:
            raise HTTPException(404, "Unknown module")
        # Sources, tools and delivery channels are read from the registry each time, so
        # on / off works at once; prompt packs add their prompts now.
        if on:
            seed_prompts(db, registry, ctx.saved)
        return {"id": m.id, "enabled": m.enabled, "available": m.available}

    def catalog_view() -> dict[str, Any]:
        if not cfg.catalog:
            return {"catalog": "", "items": [], "error": ""}
        try:
            data = catalog.read(cfg.catalog)
        except Exception as e:  # missing file, no network at a dark site, bad JSON
            return {"catalog": cfg.catalog, "items": [], "error": str(e)}
        items = []
        for c in catalog.latest(data, "ask"):
            have = registry.mods.get(c["id"])
            items.append({**c, "installed": have.info.version if have else "",
                          "update": bool(have and versions.parse(c["version"]) > versions.parse(have.info.version))})
        return {"catalog": cfg.catalog, "name": data.get("name", ""), "items": items, "error": ""}

    def restart_later() -> None:
        def bye():
            time.sleep(1.0)
            registry_log("restarting to load module changes")
            os.kill(os.getpid(), signal.SIGTERM)
        threading.Thread(target=bye, daemon=True).start()

    # -- page and UI calls (token + same site) -----------------------------------------
    @app.get("/modules", include_in_schema=False)
    def modules_page(request: Request):
        return page(request, "modules.html", "/modules", mods=view(), inbox=registry.inbox_results,
                    installed_dir=cfg.installed_dir, inbox_dir=cfg.inbox_dir,
                    catalog=catalog_view() if request.query_params.get("catalog") else {"catalog": cfg.catalog, "items": None})

    @app.post("/ui/modules/install", include_in_schema=False, dependencies=[Depends(require_admin)])
    async def ui_install(request: Request, filename: str = "module.zip"):
        return install_body(await request.body(), filename)

    @app.post("/ui/modules/{mid}/enabled", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_enabled(mid: str, on: bool):
        return set_enabled(mid, on)

    @app.post("/ui/modules/{mid}/version/{action}", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_version(mid: str, action: str, version: str = ""):
        return version_action(mid, action, version)

    @app.post("/ui/modules/catalog/{mid}", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_catalog(mid: str):
        try:
            res = catalog.install_from_catalog(cfg.catalog, mid, installed_dir(), **install_kw())
        except (install.InstallError, ValueError, OSError) as e:
            raise HTTPException(400, str(e))
        registry.pending_restart = True
        return {**res.as_dict(), "restart_needed": True}

    @app.post("/ui/modules/report-template", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_report_template(body: dict):
        key = str(body.get("key") or "")
        if key and key not in {t["key"] for t in registry.report_templates()}:
            raise HTTPException(400, "No such report template (is its module on?)")
        if key:
            db.set_setting("report_template", key)
        else:
            db.delete_setting("report_template")
        return {"report_template": key}

    @app.post("/ui/modules/restart", include_in_schema=False, dependencies=[Depends(require_admin)])
    def ui_restart():
        restart_later()
        return {"restarting": True}

    # -- REST API ------------------------------------------------------------------
    @app.get("/api/modules", tags=["modules"], dependencies=[Depends(require_token)])
    def api_modules() -> dict[str, Any]:
        """Every Ask module: where it comes from, signed or not, runs code or not, its parts."""
        return view()

    @app.post("/api/modules/install", tags=["modules"], dependencies=[Depends(require_token)])
    async def api_install(request: Request, filename: str = "module.zip") -> dict[str, Any]:
        """Install or update a module: the body is the module zip. Restart to load it."""
        return install_body(await request.body(), filename)

    @app.put("/api/modules/{mid}/enabled", tags=["modules"], dependencies=[Depends(require_token)])
    def api_enabled(mid: str, enabled: bool) -> dict[str, Any]:
        """Turn a module on or off (works at once for sources, tools, prompts, reports, delivery)."""
        return set_enabled(mid, enabled)

    @app.post("/api/modules/{mid}/{action}", tags=["modules"], dependencies=[Depends(require_token)])
    def api_version(mid: str, action: str, version: str = "") -> dict[str, Any]:
        """rollback, activate?version=x.y.z or remove an installed module."""
        return version_action(mid, action, version)

    @app.get("/api/modules-catalog", tags=["modules"], dependencies=[Depends(require_token)])
    def api_catalog() -> dict[str, Any]:
        """The newest version of each Ask module in the catalog (module_catalog in ask.yaml)."""
        return catalog_view()

    @app.post("/api/restart", tags=["modules"], dependencies=[Depends(require_token)])
    def api_restart() -> dict[str, Any]:
        """Stop the app so Docker starts it again and it loads installed or removed modules."""
        restart_later()
        return {"restarting": True}
