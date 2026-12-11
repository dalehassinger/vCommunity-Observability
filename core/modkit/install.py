"""Install, update, roll back and remove module zips, with no internet.

Layout of the installed-modules folder (a volume, so it survives image updates):

    <installed>/<id>/<version>/...   one folder per version (the old ones stay for rollback)
    <installed>/<id>/active          the version in use (a one-line text file)
    <installed>/<id>/disabled        present = the module stays off

A zip holds the module folder: its files at the root of the zip, or inside one top
folder. Python wheels in wheels/ are installed into the version's .deps folder with
`pip install --no-index` (never from the internet); PowerShell modules saved with
Save-PSResource go in psmodules/. The runners add both to the module's paths.

The inbox folder takes zips dropped in by hand or by a script: process_inbox() installs
each one and moves it to inbox/done/ or inbox/failed/ (with a .txt that says why).
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import manifest, trust, versions

MAX_FILES = 5000
MAX_BYTES = 500 * 1024 * 1024
KEEP_VERSIONS = 3


class InstallError(RuntimeError):
    pass


@dataclass
class Result:
    id: str
    version: str
    path: Path
    trust: trust.TrustReport
    runs_code: bool
    activated: bool
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"id": self.id, "version": self.version, "path": str(self.path), "trust": self.trust.status,
                "trust_label": self.trust.label(), "runs_code": self.runs_code, "activated": self.activated,
                "notes": self.notes}


def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    infos = zf.infolist()
    if len(infos) > MAX_FILES:
        raise InstallError(f"the zip holds more than {MAX_FILES} files")
    if sum(i.file_size for i in infos) > MAX_BYTES:
        raise InstallError(f"the zip unpacks to more than {MAX_BYTES // (1024 * 1024)} MB")
    for info in infos:
        name = PurePosixPath(info.filename.replace("\\", "/"))
        if name.is_absolute() or ".." in name.parts or (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise InstallError(f"unsafe path in zip: {info.filename}")
        target = dest.joinpath(*name.parts)
        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, target.open("wb") as out:
            shutil.copyfileobj(src, out)


def _module_root(tmp: Path) -> Path:
    if manifest.find_manifest(tmp):
        return tmp
    dirs = [d for d in tmp.iterdir() if d.is_dir() and d.name != "__MACOSX"]
    if len(dirs) == 1 and manifest.find_manifest(dirs[0]):
        return dirs[0]
    raise InstallError("no module.yaml or module.json at the top of the zip")


def active_version(installed: Path, mid: str) -> str | None:
    f = Path(installed) / mid / "active"
    v = f.read_text(encoding="utf-8").strip() if f.is_file() else ""
    return v if v and (Path(installed) / mid / v).is_dir() else None


def versions_of(installed: Path, mid: str) -> list[str]:
    d = Path(installed) / mid
    if not d.is_dir():
        return []
    vs = [p.name for p in d.iterdir() if p.is_dir() and versions.is_version(p.name)]
    return sorted(vs, key=versions.parse, reverse=True)


def active_folders(installed: Path) -> list[Path]:
    """The folder of the active version of every installed module."""
    out = []
    base = Path(installed)
    if not base.is_dir():
        return out
    for d in sorted(base.iterdir()):
        if d.is_dir() and not d.name.startswith("."):
            v = active_version(base, d.name)
            if v:
                out.append(d / v)
    return out


def is_disabled(installed: Path, mid: str) -> bool:
    return (Path(installed) / mid / "disabled").exists()


def _install_wheels(folder: Path) -> list[str]:
    wheels = folder / "wheels"
    if not wheels.is_dir() or not any(wheels.glob("*.whl")):
        return []
    target = folder / ".deps"
    r = subprocess.run([sys.executable, "-m", "pip", "install", "--no-index", "--find-links", str(wheels),
                        "--target", str(target), "--no-compile", "--disable-pip-version-check", "--quiet",
                        *[str(w) for w in sorted(wheels.glob("*.whl"))]],
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise InstallError("installing the module's wheels failed: " + (r.stderr.strip().splitlines() or ["?"])[-1])
    return [f"installed {len(list(wheels.glob('*.whl')))} wheel(s) from the zip"]


def install_zip(zip_path: Path, installed: Path, *, app: str, policy: str = "allow",
                keys_dir: Path | None = None, activate: bool = True, force: bool = False,
                os_name: str | None = None) -> Result:
    installed = Path(installed)
    installed.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=installed, prefix=".tmp-") as tmp:
        tmp = Path(tmp)
        try:
            with zipfile.ZipFile(zip_path) as zf:
                _safe_extract(zf, tmp)
        except zipfile.BadZipFile:
            raise InstallError("not a zip file") from None
        root = _module_root(tmp)
        info = manifest.load(root)
        bad = manifest.problems_here(info, app, os_name=os_name)
        if bad:
            raise InstallError(f"{info.id} {info.version}: " + "; ".join(bad))
        rep = trust.check(root, keys_dir)
        ok, why = trust.allowed(rep, info.runs_code, policy)
        if not ok:
            raise InstallError(f"{info.id} {info.version}: {why}")
        dest = installed / info.id / info.version
        if dest.exists():
            if not force:
                raise InstallError(f"{info.id} {info.version} is already installed")
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(root), str(dest))
    notes = _install_wheels(dest)
    if activate:
        (installed / info.id / "active").write_text(info.version + "\n", encoding="utf-8")
    _prune(installed, info.id)
    return Result(info.id, info.version, dest, rep, info.runs_code, activate, notes)


def _prune(installed: Path, mid: str) -> None:
    act = active_version(installed, mid)
    for v in versions_of(installed, mid)[KEEP_VERSIONS:]:
        if v != act:
            shutil.rmtree(Path(installed) / mid / v, ignore_errors=True)


def activate(installed: Path, mid: str, version: str) -> None:
    if version not in versions_of(installed, mid):
        raise InstallError(f"{mid} {version} is not installed")
    (Path(installed) / mid / "active").write_text(version + "\n", encoding="utf-8")


def rollback(installed: Path, mid: str) -> str:
    """Switch to the newest version older than the active one; returns it."""
    act = active_version(installed, mid)
    older = [v for v in versions_of(installed, mid) if act and versions.parse(v) < versions.parse(act)]
    if not older:
        raise InstallError(f"{mid} has no older version to roll back to")
    activate(installed, mid, older[0])
    return older[0]


def set_disabled(installed: Path, mid: str, disabled: bool) -> None:
    f = Path(installed) / mid / "disabled"
    if disabled:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.touch()
    else:
        f.unlink(missing_ok=True)


def remove(installed: Path, mid: str) -> None:
    d = Path(installed) / mid
    if not d.is_dir():
        raise InstallError(f"{mid} is not installed")
    shutil.rmtree(d)


def process_inbox(inbox: Path, installed: Path, **kw) -> list[dict]:
    """Install every *.zip in the inbox; returns one dict per zip."""
    inbox = Path(inbox)
    out = []
    if not inbox.is_dir():
        return out
    for z in sorted(inbox.glob("*.zip")):
        try:
            res = install_zip(z, installed, **kw)
            dest_dir, row = inbox / "done", {"zip": z.name, "ok": True, **res.as_dict()}
        except Exception as e:  # one bad zip must not stop the others
            dest_dir, row = inbox / "failed", {"zip": z.name, "ok": False, "error": str(e)}
        dest_dir.mkdir(exist_ok=True)
        target = dest_dir / z.name
        target.unlink(missing_ok=True)
        shutil.move(str(z), str(target))
        if not row["ok"]:
            (dest_dir / (z.stem + ".txt")).write_text(row["error"] + "\n", encoding="utf-8")
        out.append(row)
    return out


def pack(folder: Path, out_dir: Path, *, key: Path | None = None) -> Path:
    """Zip a module folder as <id>-<version>.zip, after writing its hash list (and signing
    it when key is given)."""
    folder = Path(folder).resolve()
    info = manifest.load(folder)
    if key:
        trust.sign(folder, key)
    else:
        trust.write_hash_list(folder)
        (folder / trust.SIG_FILE).unlink(missing_ok=True)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{info.id}-{info.version}.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in trust.module_files(folder) + [folder / trust.HASH_FILE, folder / trust.SIG_FILE]:
            if p.is_file():
                zf.write(p, f"{info.id}/{p.relative_to(folder).as_posix()}")
    return out
