"""The community catalog: catalog.json plus one zip per module version.

    {"catalog": 1, "name": "...", "updated": "2026-12-10T12:00:00Z",
     "modules": [{"id", "name", "description", "version", "platform", "app", "os",
                  "author", "license", "homepage", "runs_code", "parts", "permissions",
                  "zip": "zips/<id>-<version>.zip", "sha256": "...", "size": 1234,
                  "signed": true}]}

`zip` is relative to catalog.json (or a full https URL). A site with internet reads the
catalog from GitHub; a dark site reads the copy that New-OfflineBundle.ps1 -Catalog puts
in the bundle. Either way, install_from_catalog() checks the zip's sha256 against the
index before it installs it, and the module's own hash list and signature after.
"""

from __future__ import annotations

import datetime as _dt
import json
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from . import install, manifest, trust

CATALOG_VERSION = 1


def entry_from_zip(zip_path: Path, rel: str) -> dict[str, Any]:
    zip_path = Path(zip_path)
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(zip_path) as zf:
            install._safe_extract(zf, Path(tmp))
        root = install._module_root(Path(tmp))
        info = manifest.load(root)
        signed = (root / trust.SIG_FILE).is_file()
    s = info.summary()
    return {k: s[k] for k in ("id", "name", "description", "version", "platform", "app", "os", "author",
                              "license", "homepage", "runs_code", "parts", "permissions")} | {
        "zip": rel, "sha256": trust.sha256(zip_path), "size": zip_path.stat().st_size, "signed": signed}


def empty(name: str = "vCommunity modules") -> dict[str, Any]:
    return {"catalog": CATALOG_VERSION, "name": name, "updated": "", "modules": []}


def read(path_or_url: str | Path, timeout: float = 20) -> dict[str, Any]:
    s = str(path_or_url)
    if s.startswith(("https://", "http://")):
        with urllib.request.urlopen(s, timeout=timeout) as r:   # noqa: S310 (user-configured catalog URL)
            data = json.loads(r.read().decode("utf-8"))
    else:
        data = json.loads(Path(s).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("catalog") != CATALOG_VERSION:
        raise ValueError("not a vCommunity module catalog (catalog: 1)")
    return data


def add(catalog_path: Path, zip_path: Path) -> dict[str, Any]:
    """Add (or replace) a module version in catalog.json; the zip must sit under the
    catalog's folder (usually zips/)."""
    catalog_path = Path(catalog_path)
    data = read(catalog_path) if catalog_path.is_file() else empty()
    rel = Path(zip_path).resolve().relative_to(catalog_path.resolve().parent).as_posix()
    entry = entry_from_zip(zip_path, rel)
    mods = [m for m in data["modules"] if not (m["id"] == entry["id"] and m["version"] == entry["version"])]
    mods.append(entry)
    data["modules"] = sorted(mods, key=lambda m: (m["id"], [int(x) for x in m["version"].split(".")[:3] if x.isdigit()]))
    data["updated"] = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    catalog_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return entry


def check(catalog_path: Path, keys_dir: Path | None = None, require_signed: bool = False) -> list[str]:
    """Problems in a catalog folder (empty list = good): every entry's zip exists under the
    folder, its sha256 and size match, its manifest has the same id and version, its hash list
    matches, and (require_signed) a key in keys_dir signed it. Zips in the folder that no entry
    names are reported too. The catalog repository's GitHub workflow runs this."""
    catalog_path = Path(catalog_path)
    base = catalog_path.resolve().parent
    problems: list[str] = []
    try:
        data = read(catalog_path)
    except (OSError, ValueError) as e:
        return [f"{catalog_path}: {e}"]
    named = set()
    for m in data.get("modules", []):
        label = f"{m.get('id')} {m.get('version')}"
        rel = str(m.get("zip") or "")
        if rel.startswith(("https://", "http://")):
            continue
        z = (base / rel).resolve()
        if base not in z.parents or not z.is_file():
            problems.append(f"{label}: zip {rel} is missing")
            continue
        named.add(z)
        if trust.sha256(z) != m.get("sha256"):
            problems.append(f"{label}: sha256 of {rel} does not match catalog.json")
        if z.stat().st_size != m.get("size"):
            problems.append(f"{label}: size of {rel} does not match catalog.json")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                with zipfile.ZipFile(z) as zf:
                    install._safe_extract(zf, Path(tmp))
                root = install._module_root(Path(tmp))
                info = manifest.load(root)
                if (info.id, info.version) != (m.get("id"), m.get("version")):
                    problems.append(f"{label}: the zip holds {info.id} {info.version}")
                rep = trust.check(root, keys_dir)
                if rep.status in ("changed", "bad-signature", "no-hashes"):
                    problems.append(f"{label}: {rep.label()}")
                elif require_signed and rep.status != "verified":
                    problems.append(f"{label}: not signed by a trusted key ({rep.label()})")
        except (OSError, ValueError, zipfile.BadZipFile, manifest.ManifestError, install.InstallError) as e:
            problems.append(f"{label}: {e}")
    for z in base.rglob("*.zip"):
        if z.resolve() not in named:
            problems.append(f"{z.relative_to(base)} is not in catalog.json")
    return problems


def latest(data: dict[str, Any], app: str | None = None) -> list[dict[str, Any]]:
    """The newest version of each module (optionally only those for one app)."""
    from . import versions
    best: dict[str, dict[str, Any]] = {}
    for m in data.get("modules", []):
        if app and m.get("app") not in (app, "both"):
            continue
        cur = best.get(m["id"])
        if cur is None or versions.parse(m["version"]) > versions.parse(cur["version"]):
            best[m["id"]] = m
    return sorted(best.values(), key=lambda m: m["id"])


def fetch_zip(entry: dict[str, Any], base: str | Path, dest: Path, timeout: float = 60) -> Path:
    """Copy or download the entry's zip to dest and check its sha256."""
    src = str(entry["zip"])
    if not src.startswith(("https://", "http://")):
        b = str(base)
        src = (b.rsplit("/", 1)[0] + "/" + src) if b.startswith(("https://", "http://")) else str(Path(b).parent / src)
    dest = Path(dest)
    if src.startswith(("https://", "http://")):
        with urllib.request.urlopen(src, timeout=timeout) as r, dest.open("wb") as f:   # noqa: S310
            f.write(r.read())
    else:
        dest.write_bytes(Path(src).read_bytes())
    if trust.sha256(dest) != entry["sha256"]:
        dest.unlink(missing_ok=True)
        raise install.InstallError(f"{entry['id']} {entry['version']}: the zip does not match the catalog's sha256")
    return dest


def install_from_catalog(catalog: str | Path, mid: str, installed: Path, *, version: str | None = None,
                         **kw) -> install.Result:
    data = read(catalog)
    cands = [m for m in data["modules"] if m["id"] == mid and (version is None or m["version"] == version)]
    if not cands:
        raise install.InstallError(f"{mid} {version or ''} is not in the catalog".replace("  ", " "))
    from . import versions
    entry = max(cands, key=lambda m: versions.parse(m["version"]))
    with tempfile.TemporaryDirectory() as tmp:
        z = fetch_zip(entry, catalog, Path(tmp) / f"{mid}.zip")
        return install.install_zip(z, installed, **kw)
