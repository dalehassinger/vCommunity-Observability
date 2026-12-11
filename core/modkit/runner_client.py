"""Client for the module runner (runner_server.py). Both apps use it when VCO_RUNNER_URL
(Observability) or ASK_RUNNER_URL (Ask) is set: the code of *installed* modules then runs in
the runner container instead of the app's own container. Built-in modules always run in the
app. Standard library only."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path


def configured(url: str | None) -> bool:
    return bool((url or "").strip()) and bool(os.environ.get("VCO_RUNNER_TOKEN"))


def wants_credentials(module_id: str) -> bool:
    """VCO_RUNNER_CREDENTIALS: comma list of module ids (or *) whose connection credentials
    the apps pass to the runner. Empty (default) = none."""
    allow = {x.strip() for x in os.environ.get("VCO_RUNNER_CREDENTIALS", "").split(",") if x.strip()}
    return "*" in allow or module_id in allow


def where(folder: Path) -> tuple[str, str]:
    """(id, version) of an installed module's version folder (<installed>/<id>/<version>)."""
    folder = Path(folder)
    return folder.parent.name, folder.name


def run(url: str, *, app: str, folder: Path, script: str, runtime: str, env: dict[str, str],
        timeout: int, output_file: bool = False, stdin: str | None = None) -> dict:
    mid, version = where(folder)
    body = json.dumps({"app": app, "module": mid, "version": version, "script": script, "runtime": runtime,
                       "env": env, "timeout": timeout, "output_file": output_file, "stdin": stdin}).encode()
    req = urllib.request.Request(url.rstrip("/") + "/run", data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {os.environ.get('VCO_RUNNER_TOKEN', '')}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout + 15) as r:   # noqa: S310 (configured runner URL)
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8")).get("error") or str(e)
        except ValueError:
            msg = str(e)
        raise RuntimeError(f"module runner: {msg}") from None
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"module runner at {url} did not answer ({e})") from None
