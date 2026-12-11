"""Hash list and offline signature of a module.

checksums.sha256 lists every file of the module (sha256sum format, sorted paths). The
author signs that file with an ed25519 SSH key:

    ssh-keygen -Y sign -f ~/.ssh/vcommunity_modules -n vcommunity-module checksums.sha256

which writes checksums.sha256.sig. A site trusts the public keys (*.pub) in its
trusted-keys folder. Verification uses `ssh-keygen -Y verify`, so it works offline; when
ssh-keygen is missing the signature is reported as "unverifiable", never as good.

Site policy for modules that are not signed by a trusted key (setting `unsigned`):
  allow      (default) install them; the Modules page marks them unsigned
  data-only  install unsigned modules only when they run no code
  deny       install signed modules only
A changed or missing file always fails, whatever the policy.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

HASH_FILE = "checksums.sha256"
SIG_FILE = "checksums.sha256.sig"
NAMESPACE = "vcommunity-module"
POLICIES = ("allow", "data-only", "deny")
SKIP_NAMES = {HASH_FILE, SIG_FILE, ".DS_Store", "Thumbs.db"}
SKIP_DIRS = {"__pycache__", ".git", ".pytest_cache", ".deps"}   # .deps = wheels installed from the zip


@dataclass
class TrustReport:
    status: str               # built-in | verified | unsigned | untrusted | bad-signature | changed | no-hashes | unverifiable
    signer: str = ""
    problems: list[str] = field(default_factory=list)

    @property
    def signed(self) -> bool:
        return self.status == "verified"

    @property
    def intact(self) -> bool:
        return self.status not in ("changed", "bad-signature")

    def label(self) -> str:
        return {"built-in": "Built in", "verified": f"Signed by {self.signer}", "unsigned": "Unsigned",
                "untrusted": "Signed by an unknown key", "bad-signature": "Signature does not match",
                "changed": "Files changed since signing", "no-hashes": "No hash list",
                "unverifiable": "Signature not checked (ssh-keygen missing)"}.get(self.status, self.status)


def module_files(folder: Path) -> list[Path]:
    out = []
    for p in sorted(folder.rglob("*")):
        rel = p.relative_to(folder)
        if any(part in SKIP_DIRS for part in rel.parts) or p.name in SKIP_NAMES or p.suffix == ".pyc":
            continue
        if p.is_file():
            out.append(p)
    return out


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 16), b""):
            h.update(block)
    return h.hexdigest()


def hash_list(folder: Path) -> str:
    folder = Path(folder)
    return "".join(f"{sha256(p)}  {p.relative_to(folder).as_posix()}\n" for p in module_files(folder))


def write_hash_list(folder: Path) -> Path:
    out = Path(folder) / HASH_FILE
    out.write_text(hash_list(folder), encoding="utf-8")
    return out


def check_hashes(folder: Path) -> list[str]:
    """[] when every file matches checksums.sha256 and no file was added."""
    folder = Path(folder)
    hf = folder / HASH_FILE
    if not hf.is_file():
        return [f"{HASH_FILE} is missing"]
    want: dict[str, str] = {}
    for line in hf.read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, _, rel = line.partition("  ")
            want[rel.strip()] = digest.strip().lower()
    have = {p.relative_to(folder).as_posix(): p for p in module_files(folder)}
    problems = []
    for rel, digest in want.items():
        p = have.get(rel)
        if p is None:
            problems.append(f"missing file {rel}")
        elif sha256(p) != digest:
            problems.append(f"changed file {rel}")
    problems += [f"file not in the hash list: {rel}" for rel in sorted(set(have) - set(want))]
    return problems


def _allowed_signers(keys_dir: Path, out: Path) -> int:
    n = 0
    lines = []
    for pub in sorted(Path(keys_dir).glob("*.pub")) if keys_dir and Path(keys_dir).is_dir() else []:
        for raw in pub.read_text(encoding="utf-8").splitlines():
            bits = raw.split()
            if len(bits) >= 2 and bits[0].startswith(("ssh-", "ecdsa-", "sk-")):
                lines.append(f'{pub.stem} namespaces="{NAMESPACE}" {bits[0]} {bits[1]}')
                n += 1
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return n


def check_signature(folder: Path, keys_dir: Path | None) -> TrustReport:
    folder = Path(folder)
    sig = folder / SIG_FILE
    if not sig.is_file():
        return TrustReport("unsigned")
    keygen = shutil.which("ssh-keygen")
    if not keygen:
        return TrustReport("unverifiable")
    with tempfile.TemporaryDirectory() as tmp:
        signers = Path(tmp) / "allowed_signers"
        if not _allowed_signers(keys_dir, signers):
            return TrustReport("untrusted", problems=["no trusted keys on this site"])
        r = subprocess.run([keygen, "-Y", "find-principals", "-s", str(sig), "-f", str(signers)],
                           capture_output=True, text=True, timeout=30)
        who = (r.stdout.strip().splitlines() or [""])[0]
        if r.returncode != 0 or not who:
            return TrustReport("untrusted", problems=["signed by a key that is not in trusted-keys"])
        with (folder / HASH_FILE).open("rb") as f:
            r = subprocess.run([keygen, "-Y", "verify", "-f", str(signers), "-I", who, "-n", NAMESPACE,
                                "-s", str(sig)], stdin=f, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return TrustReport("bad-signature", who, [r.stderr.strip() or "signature check failed"])
        return TrustReport("verified", who)


def check(folder: Path, keys_dir: Path | None) -> TrustReport:
    """Hash list first (a changed file always fails), then the signature."""
    folder = Path(folder)
    if not (folder / HASH_FILE).is_file():
        rep = TrustReport("no-hashes")
        if (folder / SIG_FILE).is_file():
            rep.problems.append(f"{SIG_FILE} without {HASH_FILE}")
            rep.status = "bad-signature"
        return rep
    problems = check_hashes(folder)
    if problems:
        return TrustReport("changed", problems=problems)
    return check_signature(folder, keys_dir)


def allowed(report: TrustReport, runs_code: bool, policy: str) -> tuple[bool, str]:
    """(may this module be installed / loaded under the site policy, why not)."""
    if not report.intact:
        return False, report.label() + (": " + "; ".join(report.problems[:3]) if report.problems else "")
    if report.status in ("built-in", "verified"):
        return True, ""
    policy = policy if policy in POLICIES else "allow"
    if policy == "deny":
        return False, f"{report.label()}: this site installs signed modules only (policy deny)"
    if policy == "data-only" and runs_code:
        return False, f"{report.label()} and runs code: this site allows unsigned modules only when they run no code (policy data-only)"
    return True, ""


def sign(folder: Path, key: Path) -> Path:
    """Write the hash list and sign it with an SSH private key (for authors, needs ssh-keygen)."""
    hf = write_hash_list(folder)
    sig = Path(folder) / SIG_FILE
    sig.unlink(missing_ok=True)
    subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", NAMESPACE, str(hf)],
                   check=True, capture_output=True, text=True, timeout=60)
    return sig
