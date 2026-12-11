"""The module runner: a small container that runs the code of installed modules away from
the apps, with no credentials of its own (platform design, phase 4).

    python -m core.modkit.runner_server            (Observability image; compose profile "runner")

It listens on VCO_RUNNER_PORT (default 8090) and answers one call:

    POST /run   Authorization: Bearer <VCO_RUNNER_TOKEN>
    {"app": "observability"|"ask", "module": "<id>", "version": "1.0.0",
     "runtime": "python"|"pwsh", "script": "collect.py", "env": {...}, "timeout": 300,
     "output_file": true}
    -> {"returncode": 0, "stdout": "...", "stderr": "...", "output": "<VCO_OUTPUT_FILE text>"}

The module folder is <VCO_RUNNER_MODULES>/<app>/<id>/<version> (read-only mount of
modules-installed). Only installed modules can run here; the script must sit inside the
module folder. The process gets PATH, LANG, a temporary HOME and working copy, the module's
.deps on PYTHONPATH, and only the env the app sent: the app sends connection credentials
only for modules listed in VCO_RUNNER_CREDENTIALS. Standard library only.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(os.environ.get("VCO_RUNNER_MODULES", "/app/modules-installed"))
TOKEN = os.environ.get("VCO_RUNNER_TOKEN", "")
MAX_BODY = 8 * 1024 * 1024
MAX_OUT = 32 * 1024 * 1024
NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
BLOCKED_ENV = {"PATH", "HOME", "PYTHONPATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "PYTHONSTARTUP", "BASH_ENV", "ENV"}


class RunError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status


def module_folder(app: str, mid: str, version: str) -> Path:
    if app not in ("observability", "ask"):
        raise RunError(400, "app must be observability or ask")
    if not NAME.match(mid or "") or not NAME.match(version or "") or ".." in version:
        raise RunError(400, "bad module id or version")
    folder = (ROOT / app / mid / version).resolve()
    if ROOT.resolve() not in folder.parents or not folder.is_dir():
        raise RunError(404, f"{mid} {version} is not installed for {app}")
    if (ROOT / app / mid / "disabled").exists():
        raise RunError(409, f"{mid} is switched off")
    return folder


def run(req: dict) -> dict:
    folder = module_folder(str(req.get("app")), str(req.get("module")), str(req.get("version")))
    script = (folder / str(req.get("script") or "")).resolve()
    if folder not in script.parents or not script.is_file():
        raise RunError(400, "script must be a file inside the module folder")
    runtime = req.get("runtime") or ("pwsh" if script.suffix.lower() == ".ps1" else "python")
    timeout = max(1, min(int(req.get("timeout") or 300), 3600))
    extra = req.get("env") or {}
    if not isinstance(extra, dict):
        raise RunError(400, "env must be an object")
    with tempfile.TemporaryDirectory(prefix="vco-run-") as tmp:
        tmp_path = Path(tmp)
        work = tmp_path / "module"
        shutil.copytree(folder, work, symlinks=False)   # scripts may write next to themselves
        out_file = tmp_path / "output"
        out_file.touch()
        env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "LANG": "C.UTF-8",
               "HOME": str(tmp_path), "TMPDIR": str(tmp_path)}
        for k, v in extra.items():
            if ENV_NAME.match(str(k)) and k not in BLOCKED_ENV:
                env[k] = str(v)
        if (work / ".deps").is_dir():
            env["PYTHONPATH"] = str(work / ".deps")
        if req.get("output_file"):
            env["VCO_OUTPUT_FILE"] = str(out_file)
        rel = script.relative_to(folder)
        cmd = (["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(work / rel)] if runtime == "pwsh"
               else [sys.executable, str(work / rel)])
        try:
            p = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=timeout,
                               input=req.get("stdin"))
        except subprocess.TimeoutExpired:
            raise RunError(504, f"no answer after {timeout} s") from None
        except FileNotFoundError as e:
            raise RunError(500, f"cannot start {cmd[0]} ({e})") from None
        output = out_file.read_text(encoding="utf-8", errors="replace")[:MAX_OUT] if req.get("output_file") else ""
        return {"returncode": p.returncode, "stdout": p.stdout[-MAX_OUT:], "stderr": p.stderr[-20000:], "output": output}


class Handler(BaseHTTPRequestHandler):
    server_version = "vco-runner/1"

    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/run":
            return self._send(404, {"error": "not found"})
        auth = self.headers.get("Authorization", "")
        if not TOKEN or not hmac.compare_digest(auth, f"Bearer {TOKEN}"):
            return self._send(401, {"error": "bad or missing token"})
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return self._send(413, {"error": "body too large or empty"})
        try:
            req = json.loads(self.rfile.read(n))
            self._send(200, run(req if isinstance(req, dict) else {}))
        except RunError as e:
            self._send(e.status, {"error": str(e)})
        except (ValueError, OSError) as e:
            self._send(400, {"error": str(e)[:300]})

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("runner: " + (fmt % args) + "\n")


def main() -> None:
    if len(TOKEN) < 16:
        sys.exit("VCO_RUNNER_TOKEN must be set (at least 16 characters)")
    port = int(os.environ.get("VCO_RUNNER_PORT", "8090"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"module runner on :{port}, modules in {ROOT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
