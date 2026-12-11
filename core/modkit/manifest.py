"""Read and check a module manifest (module.yaml, module.yml or module.json).

Both apps call load() and get a ModuleInfo: the common fields every module has (id,
version, platform range, app, os, license, requires, runtime, permissions, settings) and
`provides`, the parts grouped by type. Each app then checks the parts it understands
(Observability: collectors, services, tables, api, dashboards, exports, web; Ask:
sources, tools, prompts, reports, delivery).

Older manifests still load: `name` as the id, `core_api: 1` instead of `platform`, and
parts at the top level instead of under `provides`. Ask's old `source.yaml` plug-ins
load as a module with one source (load_legacy_source).
"""

from __future__ import annotations

import json
import os
import platform as _platform
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import MANIFEST_NAMES, PLATFORM_API, versions

SLUG = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
APPS = ("observability", "ask", "both")
OSES = ("linux", "macos", "windows")
# Part types and the app that understands them.
PART_APPS = {
    "collectors": "observability", "services": "observability", "tables": "observability",
    "api": "observability", "dashboards": "observability", "exports": "observability",
    "web": "observability",
    "sources": "ask", "tools": "ask", "prompts": "ask", "reports": "ask", "delivery": "ask",
}
# Parts that run code (the Modules pages mark these modules "runs code").
CODE_PARTS = {"collectors", "services", "exports", "web", "sources", "delivery"}
LEGACY_TOP = ("collectors", "services", "tables", "api", "dashboards", "exports", "web")


class ManifestError(ValueError):
    pass


@dataclass
class ModuleInfo:
    id: str
    name: str
    version: str
    description: str
    path: Path
    manifest_file: str
    app: str
    platform: str
    os: list[str]
    author: str = ""
    license: str = ""
    homepage: str = ""
    requires: dict[str, str] = field(default_factory=dict)
    runtime: dict[str, Any] = field(default_factory=dict)
    permissions: dict[str, Any] = field(default_factory=dict)
    settings: list[dict[str, Any]] = field(default_factory=list)
    provides: dict[str, Any] = field(default_factory=dict)
    enabled_by_default: bool = True
    warnings: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def runs_code(self) -> bool:
        for part in CODE_PARTS:
            if self.provides.get(part):
                return True
        return any((t or {}).get("transport", "http") == "stdio" for t in self.provides.get("tools") or [])

    @property
    def parts(self) -> list[str]:
        return [k for k, v in self.provides.items() if v]

    def for_app(self, app: str) -> bool:
        return self.app in (app, "both")

    def summary(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "version": self.version, "description": self.description,
                "app": self.app, "platform": self.platform, "os": self.os, "author": self.author,
                "license": self.license, "homepage": self.homepage, "requires": self.requires,
                "runtime": self.runtime, "permissions": self.permissions, "parts": self.parts,
                "runs_code": self.runs_code, "warnings": self.warnings, "manifest": self.manifest_file}


def find_manifest(folder: Path) -> Path | None:
    for n in MANIFEST_NAMES:
        p = folder / n
        if p.is_file():
            return p
    return None


def read(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    except (ValueError, yaml.YAMLError) as e:
        raise ManifestError(f"{path.name} is not valid {'JSON' if path.suffix == '.json' else 'YAML'}: {e}") from None
    if not isinstance(data, dict):
        raise ManifestError(f"{path.name} must hold an object (key: value pairs)")
    return data


def host_os() -> str:
    """The OS of the computer the containers run on. Containers are always Linux inside, so
    VCO_HOST_OS wins; otherwise the host's home folder (VCO_HOST_HOME / ASK_HOST_HOME,
    passed in by docker-compose.yml) gives it away; outside a container, this machine."""
    v = (os.environ.get("VCO_HOST_OS") or "").strip().lower()
    if v in ("mac", "darwin", "osx"):
        v = "macos"
    if v in OSES:
        return v
    home = os.environ.get("VCO_HOST_HOME") or os.environ.get("ASK_HOST_HOME") or ""
    if home.startswith("/Users/"):
        return "macos"
    if re.match(r"^[A-Za-z]:[\\/]", home):
        return "windows"
    if home.startswith("/home/") or home == "/root":
        return "linux"
    s = _platform.system().lower()
    return {"darwin": "macos", "windows": "windows"}.get(s, "linux")


def _requires(raw: Any) -> dict[str, str]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return {str(k): str(v or "*") for k, v in raw.items()}
    out = {}
    for item in raw:
        bits = str(item).split(None, 1)
        out[bits[0]] = bits[1] if len(bits) > 1 else "*"
    return out


def normalize(data: dict[str, Any], path: Path, manifest_file: str, *, default_app: str = "") -> ModuleInfo:
    warnings: list[str] = []
    mid = str(data.get("id") or data.get("name") or "")
    if not SLUG.match(mid):
        raise ManifestError(f"id '{mid}' must be lowercase letters, digits and dashes (at most 63)")
    if not data.get("id"):
        warnings.append("uses name as its id; add id:")
    name = str(data.get("name") or mid) if data.get("id") else str(data.get("title") or mid)
    version = str(data.get("version") or "0.0.0")
    if not versions.is_version(version):
        raise ManifestError(f"version '{version}' is not a version like 1.2.0")

    spec = data.get("platform")
    if spec is None:
        if data.get("core_api") == 1:
            spec = ">=2.0 <3"
            warnings.append("uses core_api: 1; replace it with platform: \">=2.0 <3\"")
        else:
            raise ManifestError("platform: is missing (the platform API range, e.g. \">=2.0 <3\")")
    spec = str(spec)
    try:
        versions.satisfies(PLATFORM_API, spec)
    except ValueError as e:
        raise ManifestError(str(e)) from None

    app = str(data.get("app") or default_app or "")
    if app not in APPS:
        raise ManifestError(f"app must be one of {', '.join(APPS)}")
    oses = data.get("os") or []
    oses = [oses] if isinstance(oses, str) else [str(o).lower() for o in oses]
    oses = ["macos" if o in ("mac", "darwin") else o for o in oses]
    for o in oses:
        if o not in OSES:
            raise ManifestError(f"os '{o}' is not one of {', '.join(OSES)}")

    provides = dict(data.get("provides") or {})
    for key in LEGACY_TOP:
        if key in data and key not in provides:
            provides[key] = data[key]
    for key in provides:
        if key not in PART_APPS:
            warnings.append(f"unknown part type '{key}' is ignored")
        elif app != "both" and PART_APPS[key] != app:
            raise ManifestError(f"part '{key}' belongs to the {PART_APPS[key]} app, but app is {app}")

    settings = data.get("settings") or []
    if isinstance(settings, dict):     # old Observability style: plain defaults
        settings = [{"key": k, "default": v} for k, v in settings.items()]
    for s in settings:
        if not isinstance(s, dict) or not s.get("key"):
            raise ManifestError("each setting needs a key")

    return ModuleInfo(
        id=mid, name=name, version=version, description=str(data.get("description") or ""),
        path=path, manifest_file=manifest_file, app=app, platform=spec, os=oses,
        author=str(data.get("author") or ""), license=str(data.get("license") or ""),
        homepage=str(data.get("homepage") or ""), requires=_requires(data.get("requires")),
        runtime=dict(data.get("runtime") or {}), permissions=dict(data.get("permissions") or {}),
        settings=list(settings), provides=provides,
        enabled_by_default=bool(data.get("enabled_by_default", True)), warnings=warnings, raw=data,
    )


def load(folder: Path, *, default_app: str = "") -> ModuleInfo:
    folder = Path(folder).resolve()
    mf = find_manifest(folder)
    if mf is None:
        raise ManifestError(f"no {' / '.join(MANIFEST_NAMES)} in {folder}")
    return normalize(read(mf), folder, mf.name, default_app=default_app)


def load_legacy_source(folder: Path) -> ModuleInfo:
    """An Ask source.yaml plug-in (before modules) as a module with one source."""
    folder = Path(folder).resolve()
    data = read(folder / "source.yaml")
    src = {k: v for k, v in data.items() if k not in ("version",)}
    mod = {"id": f"source-{data.get('name', '')}", "name": data.get("title") or data.get("name"),
           "version": str(data.get("version") or "0.0.0"), "description": data.get("description", ""),
           "platform": ">=2.0 <3", "app": "ask", "provides": {"sources": [src]}}
    info = normalize(mod, folder, "source.yaml")
    info.warnings.append("old source.yaml plug-in; move it into a module.yaml")
    return info


def problems_here(info: ModuleInfo, app: str, *, os_name: str | None = None) -> list[str]:
    """Why this module can't run in this app on this computer ([] = it can)."""
    out = []
    if not info.for_app(app):
        out.append(f"made for the {info.app} app")
    if not versions.satisfies(PLATFORM_API, info.platform):
        out.append(f"needs platform {info.platform}; this platform is {PLATFORM_API}")
    host = os_name or host_os()
    if info.os and host not in info.os:
        out.append(f"made for {' / '.join(info.os)}; this computer runs {host}")
    return out


def check_requires(mods: dict[str, ModuleInfo]) -> dict[str, list[str]]:
    """{module id: [problems]} for requires that are missing or the wrong version."""
    out: dict[str, list[str]] = {}
    for m in mods.values():
        for rid, spec in m.requires.items():
            other = mods.get(rid)
            if other is None:
                out.setdefault(m.id, []).append(f"needs module {rid}")
            elif not versions.satisfies(other.version, spec):
                out.setdefault(m.id, []).append(f"needs {rid} {spec}; {other.version} is installed")
    return out
