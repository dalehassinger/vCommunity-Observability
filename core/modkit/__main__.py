"""Command line for module authors and site admins.

    python -m core.modkit validate modules/datastore-capacity
    python -m core.modkit pack modules/datastore-capacity -o dist/modules [--key ~/.ssh/vcommunity_modules]
    python -m core.modkit verify dist/modules/datastore-capacity-1.0.0.zip --keys config/trusted-keys
    python -m core.modkit install some-module-1.0.0.zip --installed modules-installed/observability --app observability
    python -m core.modkit catalog-add catalog/catalog.json catalog/zips/some-module-1.0.0.zip
    python -m core.modkit catalog-check catalog/catalog.json --keys config/trusted-keys --require-signed
    python -m core.modkit keygen ~/.ssh/vcommunity_modules        (makes an ed25519 signing key)
(In the Ask image the package is `modkit`: python -m modkit ...)
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from . import PLATFORM_API, catalog, install, manifest, trust


def _folder_or_zip(p: str, tmp: Path) -> Path:
    path = Path(p)
    if path.is_file() and path.suffix == ".zip":
        with zipfile.ZipFile(path) as zf:
            install._safe_extract(zf, tmp)
        return install._module_root(tmp)
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="modkit", description=f"vCommunity module tools (platform {PLATFORM_API})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate", help="check a module folder or zip")
    v.add_argument("path")
    h = sub.add_parser("hash", help="write checksums.sha256 for a module folder")
    h.add_argument("folder")
    p = sub.add_parser("pack", help="hash (and sign) a module folder and zip it")
    p.add_argument("folder")
    p.add_argument("-o", "--out", default="dist/modules")
    p.add_argument("--key", help="SSH private key to sign with (ed25519)")
    c = sub.add_parser("verify", help="check the hash list and signature of a folder or zip")
    c.add_argument("path")
    c.add_argument("--keys", default="config/trusted-keys")
    i = sub.add_parser("install", help="install a module zip into an installed-modules folder")
    i.add_argument("zip")
    i.add_argument("--installed", required=True)
    i.add_argument("--app", required=True, choices=["observability", "ask"])
    i.add_argument("--policy", default="allow", choices=trust.POLICIES)
    i.add_argument("--keys", default="config/trusted-keys")
    i.add_argument("--force", action="store_true")
    a = sub.add_parser("catalog-add", help="add a module zip to a catalog.json")
    a.add_argument("catalog")
    a.add_argument("zip")
    cc = sub.add_parser("catalog-check", help="check a catalog folder (hashes, sizes, manifests, signatures)")
    cc.add_argument("catalog")
    cc.add_argument("--keys", default=None, help="trusted public keys folder")
    cc.add_argument("--require-signed", action="store_true")
    k = sub.add_parser("keygen", help="make an ed25519 signing key (private key + .pub)")
    k.add_argument("path")
    args = ap.parse_args(argv)

    if args.cmd == "keygen":
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-C", "vcommunity-modules", "-f", args.path], check=True)
        print(f"Public key: {args.path}.pub  (copy it into config/trusted-keys/ on each site)")
        return 0
    if args.cmd == "hash":
        print(trust.write_hash_list(Path(args.folder)))
        return 0
    if args.cmd == "pack":
        print(install.pack(Path(args.folder), Path(args.out), key=Path(args.key).expanduser() if args.key else None))
        return 0
    if args.cmd == "install":
        res = install.install_zip(Path(args.zip), Path(args.installed), app=args.app, policy=args.policy,
                                  keys_dir=Path(args.keys), force=args.force)
        print(json.dumps(res.as_dict(), indent=2))
        return 0
    if args.cmd == "catalog-check":
        probs = catalog.check(Path(args.catalog), Path(args.keys) if args.keys else None, args.require_signed)
        for line in probs:
            print("problem:", line)
        print("catalog OK" if not probs else f"{len(probs)} problem(s)")
        return 1 if probs else 0
    if args.cmd == "catalog-add":
        print(json.dumps(catalog.add(Path(args.catalog), Path(args.zip)), indent=2))
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        folder = _folder_or_zip(args.path, Path(tmp))
        info = manifest.load(folder)
        out = info.summary()
        if args.cmd == "verify":
            rep = trust.check(folder, Path(args.keys))
            out = {"id": info.id, "version": info.version, "trust": rep.status, "label": rep.label(),
                   "signer": rep.signer, "problems": rep.problems}
            print(json.dumps(out, indent=2))
            return 0 if rep.intact else 1
        print(json.dumps(out, indent=2))
        for w in info.warnings:
            print("warning:", w, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
