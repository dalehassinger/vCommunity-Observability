#!/usr/bin/env python3
"""Ask host agent: performance numbers of the machine that runs Ollama and LM Studio, for the
Performance page of vCommunity Ask.

Runs on the host (macOS; Linux works too, with fewer numbers), outside Docker. Python 3.9+
standard library only, so nothing to install and it works offline. Ask polls
  GET /metrics   JSON (needs the token: "Authorization: Bearer <token>" or "X-API-Key")
  GET /health    {"ok": true} (no token)
A background thread samples every few seconds, so a request never waits for the tools.

macOS sources (no sudo): top (CPU), vm_stat + sysctl (memory, pressure, swap), ioreg
(GPU utilization and memory), netstat (network), ps (CPU and memory of Ollama's and LM Studio's own processes), and
macmon (https://github.com/vladkens/macmon, MIT) for temperature and power if installed.

MCP bridge: the MCP servers listed in ~/.config/ask-host-agent/mcp.json (or --mcp-config;
plus the stdio tools of Ask modules (modules/ next to this script, copied there by the
installers; see --modules-dir);
the same format as an .mcp.json file) run here, on the host, and Ask calls their tools:
  GET  /mcp[?wait=0]           servers, their tools and errors (starts them when needed;
                               wait=0 answers at once and starts them in the background)
  POST /mcp/<server>/call      {"tool": "...", "arguments": {...}}
  POST /mcp/<server>/reload    restart the server and list its tools again
A server restarts by itself when its script (or a .ps1 next to it) or the config changes.

draw.io Desktop (0.4.0): POST /drawio/open {"name": "<file>.drawio", "xml": "..."} saves a
diagram Ask made into ~/Documents/vCommunity-Ask/Diagrams (--diagrams-dir) and opens it with
`open -a draw.io` (--drawio-app), so "Open in draw.io Desktop" in the chat opens the app.

Apple Notes (0.5.0): POST /notes/create {"title": "...", "html": "<p>...</p>", "folder": "vCommunity Ask"}
makes a new note in Notes (default account; the folder is created when missing) with
osascript. macOS asks once to let the agent control Notes.

  python3 ask-host-agent.py --token-file ~/.config/ask-host-agent/token [--port 9101]

Install it as a LaunchAgent with ask/agent/Install-AskAgent.ps1 or install.sh."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "0.7.0"
MAC = sys.platform == "darwin"


def run(cmd: list, timeout: float = 8) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def sysctl(name: str) -> str:
    return run(["sysctl", "-n", name], 3).strip()


def lan_ip() -> str:
    """This computer's current network address (the one its default route uses), so Ask can
    put a link that works from other computers in its emails. A laptop's address changes with
    the network, so it is read again for every sample. "" when there is no network."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("10.255.255.255", 1))     # UDP: picks the route, sends nothing
            ip = sk.getsockname()[0]
        if ip and not ip.startswith(("127.", "0.")):
            return ip
    except OSError:
        pass
    if MAC:
        m = re.search(r"interface:\s*(\S+)", run(["route", "-n", "get", "default"], 3))
        ip = run(["ipconfig", "getifaddr", m.group(1)], 3).strip() if m else ""
        if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip):
            return ip
    return ""


def num(s, kind=float):
    try:
        return kind(s)
    except (TypeError, ValueError):
        return None


# -- parsers (kept separate so they can be tested without a Mac) ------------------
def parse_top_cpu(text: str) -> dict | None:
    """Last 'CPU usage: 7.89% user, 10.52% sys, 81.57% idle' line of `top -l 2`."""
    m = re.findall(r"CPU usage:\s*([\d.]+)% user,\s*([\d.]+)% sys,\s*([\d.]+)% idle", text or "")
    if not m:
        return None
    u, s, i = (float(x) for x in m[-1])
    return {"pct": round(100 - i, 1), "user_pct": u, "sys_pct": s}


def parse_vm_stat(text: str, total: int | None) -> dict | None:
    """vm_stat pages -> bytes, laid out like Activity Monitor: used = app + wired + compressed."""
    m = re.search(r"page size of (\d+) bytes", text or "")
    if not m:
        return None
    page = int(m.group(1))
    p = {k.strip().lower(): int(v) for k, v in re.findall(r'^"?([^:"]+)"?:\s+(\d+)\.?\s*$', text, re.M)}
    get = lambda *names: next((p[n] for n in names if n in p), 0)
    wired = get("pages wired down") * page
    compressed = get("pages occupied by compressor") * page
    anon, purge = get("anonymous pages"), get("pages purgeable")
    app = (anon - purge) * page if anon else get("pages active") * page
    cached = (get("file-backed pages") + purge) * page
    out = {"total": total, "used": app + wired + compressed, "app": app, "wired": wired,
           "compressed": compressed, "cached": cached, "free": get("pages free") * page}
    if total:
        out["used_pct"] = round(out["used"] / total * 100, 1)
    return out


def parse_swap(text: str) -> dict:
    """sysctl vm.swapusage: 'total = 2048.00M  used = 1060.50M  free = 987.50M  (encrypted)'."""
    unit = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30}
    out = {}
    for k, v, u in re.findall(r"(total|used|free) = ([\d.]+)([KMG])", text or ""):
        out[k] = int(float(v) * unit[u])
    return {"swap_total": out.get("total"), "swap_used": out.get("used")}


def parse_ioreg_gpu(text: str) -> dict | None:
    """ioreg IOAccelerator PerformanceStatistics (Apple Silicon and most Macs)."""
    m = re.search(r'"PerformanceStatistics"\s*=\s*\{([^}]*)\}', text or "")
    if not m:
        return None
    stats = {k: int(v) for k, v in re.findall(r'"([^"]+)"=(\d+)', m.group(1))}
    pct = stats.get("Device Utilization %", stats.get("GPU Activity(%)"))
    if pct is None:
        return None
    return {"pct": pct, "renderer_pct": stats.get("Renderer Utilization %"), "tiler_pct": stats.get("Tiler Utilization %"),
            "mem_used": stats.get("In use system memory"), "mem_alloc": stats.get("Alloc system memory")}


def parse_netstat(text: str) -> tuple[int, int]:
    """netstat -ibn: per-interface <Link#n> rows; bytes counted from the right (Ibytes, Obytes)."""
    rx = tx = 0
    for line in (text or "").splitlines()[1:]:
        f = line.split()
        # en* only: Wi-Fi and Ethernet. Bridges (Docker VM), tunnels and AWDL would count traffic twice.
        if len(f) < 8 or not f[2].startswith("<Link") or not f[0].startswith("en"):
            continue
        try:
            rx += int(f[-5]); tx += int(f[-2])
        except ValueError:
            continue
    return rx, tx


def is_ollama(comm: str) -> bool:
    return "ollama" in os.path.basename(comm).lower()


def is_lmstudio(comm: str) -> bool:
    """LM Studio's processes: the app and its helpers (/Applications/LM Studio.app/...), the model
    engines it starts from ~/.lmstudio/ (llama.cpp and MLX runners), and its headless daemon and CLI
    (llmster, lms). macOS `ps -o comm` shows the whole path, Linux only the name."""
    c = comm.lower()
    base = os.path.basename(c)
    return ("lm studio" in c or "/.lmstudio/" in c or "/.cache/lm-studio/" in c
            or base in ("lms", "llmster") or base.startswith(("lm-studio", "lmstudio")))


def is_llamacpp(comm: str) -> bool:
    """llama.cpp's own server (llama-server, or llama-swap / llamafile in front of it), not the
    llama.cpp engine LM Studio runs from ~/.lmstudio/ (that one counts as LM Studio)."""
    c = comm.lower()
    if is_lmstudio(c):
        return False
    base = os.path.basename(c)
    return base.startswith(("llama-server", "llama-swap", "llamafile")) or base == "server" and "llama" in c


def parse_ps(text: str, match=is_ollama) -> dict:
    """ps -Ao pid=,%cpu=,rss=,comm= -> CPU and memory of the processes `match` picks
    (Ollama's server and model runners by default)."""
    cpu = rss = n = 0
    for line in (text or "").splitlines():
        f = line.split(None, 3)
        if len(f) == 4 and match(f[3]):
            cpu += num(f[1]) or 0; rss += (num(f[2], int) or 0) * 1024; n += 1
    return {"cpu_pct": round(cpu, 1), "rss": rss, "processes": n}


def parse_macmon(text: str) -> dict:
    """One `macmon pipe` JSON line -> power (W) and temperature (C)."""
    try:
        d = json.loads((text or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {}
    t = d.get("temp") or {}
    out = {"power": {"cpu_w": d.get("cpu_power"), "gpu_w": d.get("gpu_power"), "ane_w": d.get("ane_power"),
                     "total_w": d.get("all_power") or d.get("sys_power")},
           "temp": {"cpu_c": t.get("cpu_temp_avg"), "gpu_c": t.get("gpu_temp_avg")}}
    g = d.get("gpu_usage")
    if isinstance(g, list) and len(g) == 2:
        out["gpu_pct_macmon"] = round(g[1] * 100, 1) if g[1] <= 1 else g[1]
    return out


# -- collectors ------------------------------------------------------------------
class Collector:
    def __init__(self, interval: float):
        self.interval = interval
        self.data: dict = {"sampled": None}
        self.static = self._static()
        self._net = None
        self._cpu = None
        self.lock = threading.Lock()

    def _static(self) -> dict:
        h = {"name": socket.gethostname(), "os": f"{platform.system()} {platform.release()}", "arch": platform.machine()}
        if MAC:
            h["os"] = "macOS " + run(["sw_vers", "-productVersion"], 3).strip()
            h["model"] = sysctl("hw.model")
            h["chip"] = sysctl("machdep.cpu.brand_string")
            h["cores"] = {"total": num(sysctl("hw.ncpu"), int), "p": num(sysctl("hw.perflevel0.logicalcpu"), int),
                          "e": num(sysctl("hw.perflevel1.logicalcpu"), int)}
            h["mem_total"] = num(sysctl("hw.memsize"), int)
        else:
            h["cores"] = {"total": os.cpu_count()}
            m = re.search(r"MemTotal:\s+(\d+)", open("/proc/meminfo").read()) if os.path.exists("/proc/meminfo") else None
            h["mem_total"] = int(m.group(1)) * 1024 if m else None
            try:
                h["chip"] = re.search(r"model name\s*:\s*(.+)", open("/proc/cpuinfo").read()).group(1).strip()
            except (OSError, AttributeError):
                pass
        return h

    def _cpu_linux(self) -> dict | None:
        try:
            f = [int(x) for x in open("/proc/stat").readline().split()[1:]]
        except (OSError, ValueError):
            return None
        idle, total = f[3] + (f[4] if len(f) > 4 else 0), sum(f)
        prev, self._cpu = self._cpu, (idle, total)
        if not prev or total == prev[1]:
            return None
        return {"pct": round((1 - (idle - prev[0]) / (total - prev[1])) * 100, 1)}

    def _mem_linux(self) -> dict | None:
        try:
            mi = {k: int(v) * 1024 for k, v in re.findall(r"^(\w+):\s+(\d+) kB", open("/proc/meminfo").read(), re.M)}
        except OSError:
            return None
        total, avail = mi.get("MemTotal"), mi.get("MemAvailable", mi.get("MemFree"))
        used = total - avail if total and avail is not None else None
        return {"total": total, "used": used, "cached": mi.get("Cached"),
                "used_pct": round(used / total * 100, 1) if used is not None and total else None,
                "pressure_pct": round(used / total * 100, 1) if used is not None and total else None,
                "swap_total": mi.get("SwapTotal"), "swap_used": (mi.get("SwapTotal", 0) - mi.get("SwapFree", 0)) or 0}

    def collect(self) -> dict:
        t = time.time()
        d: dict = {"agent": "ask-host-agent", "version": VERSION, "host": self.static, "errors": [],
                   "lan_ip": lan_ip()}
        try:
            d["load"] = [round(x, 2) for x in os.getloadavg()]
        except OSError:
            d["load"] = None
        if MAC:
            d["cpu"] = parse_top_cpu(run(["top", "-l", "2", "-n", "0", "-s", "1"], 10))
            mem = parse_vm_stat(run(["vm_stat"], 5), self.static.get("mem_total")) or {}
            level = num(sysctl("kern.memorystatus_level"), int)
            if level is not None:
                mem["pressure_pct"] = 100 - level        # macOS: % of memory that is NOT free for use
            mem.update(parse_swap(sysctl("vm.swapusage")))
            d["memory"] = mem or None
            d["gpu"] = parse_ioreg_gpu(run(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"], 5))
            net = parse_netstat(run(["netstat", "-ibn"], 5))
            mm = shutil.which("macmon") or next((p for p in ("/opt/homebrew/bin/macmon", "/usr/local/bin/macmon") if os.path.exists(p)), None)
            if mm:
                extra = parse_macmon(run([mm, "pipe", "-s", "1", "-i", "500"], 10))
                d["power"], d["temp"] = extra.get("power"), extra.get("temp")
                if not d["gpu"] and extra.get("gpu_pct_macmon") is not None:
                    d["gpu"] = {"pct": extra["gpu_pct_macmon"]}
            else:
                d["power"] = d["temp"] = None
        else:
            d["cpu"] = self._cpu_linux()
            d["memory"] = self._mem_linux()
            d["gpu"] = None
            d["power"] = d["temp"] = None
            try:
                rows = open("/proc/net/dev").read().splitlines()[2:]
                f = [r.split(":", 1) for r in rows]
                net = (sum(int(x[1].split()[0]) for x in f if x[0].strip() != "lo"),
                       sum(int(x[1].split()[8]) for x in f if x[0].strip() != "lo"))
            except (OSError, ValueError, IndexError):
                net = (0, 0)
        prev, self._net = self._net, (t, net)
        d["net"] = None
        if prev and t > prev[0]:
            d["net"] = {"rx_bps": max(0, round((net[0] - prev[1][0]) / (t - prev[0]))),
                        "tx_bps": max(0, round((net[1] - prev[1][1]) / (t - prev[0])))}
        disk_path = "/System/Volumes/Data" if os.path.isdir("/System/Volumes/Data") else "/"
        du = shutil.disk_usage(disk_path)
        d["disk"] = {"path": disk_path, "total": du.total, "used": du.used, "free": du.free,
                     "used_pct": round(du.used / du.total * 100, 1)}
        ps = run(["ps", "-Ao", "pid=,%cpu=,rss=,comm="], 5)
        ncpu = (self.static.get("cores") or {}).get("total") or os.cpu_count() or 1
        for key, match in (("ollama", is_ollama), ("lmstudio", is_lmstudio), ("llamacpp", is_llamacpp)):
            d[key] = parse_ps(ps, match)
            d[key]["cpu_pct_of_host"] = round(d[key]["cpu_pct"] / ncpu, 1)
        for k in ("cpu", "memory"):
            if not d.get(k):
                d["errors"].append(f"{k} not available")
        d["sampled"] = t
        d["sample_seconds"] = round(time.time() - t, 2)
        return d

    def loop(self) -> None:
        while True:
            try:
                d = self.collect()
                with self.lock:
                    self.data = d
            except Exception as e:  # keep serving the last good sample
                with self.lock:
                    self.data = {**self.data, "errors": [f"sample failed: {e}"]}
            time.sleep(self.interval)


# -- MCP bridge ------------------------------------------------------------------------
# Runs the MCP servers listed in an .mcp.json style file (stdio servers only: a command,
# its args and env) on this machine and passes Ask's tool calls to them. The server's own
# script stays where it is, so it can be edited in place; when the script (or the config
# file) changes, the server is restarted on the next request.
MCP_PROTOCOL = "2025-06-18"
EXTRA_PATH = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/local/microsoft/powershell/7", "/usr/bin", "/bin"]


class McpServer:
    def __init__(self, name: str, spec: dict):
        self.name = name
        self.spec = spec
        self.proc = None
        self.lock = threading.Lock()          # start/stop
        self.wlock = threading.Lock()         # writes to stdin
        self.waiters: dict = {}               # id -> [Event, response]
        self.next_id = 0
        self.tools: list = []
        self.info: dict = {}
        self.error = ""
        self.stderr: list = []
        self.started = None
        self.starting = False
        self.watch: dict = {}                 # file -> mtime when started

    # files whose change means "restart": arguments that are existing files (the .ps1)
    def _watched(self) -> dict:
        out = {}
        for a in [self.spec.get("command", "")] + list(self.spec.get("args") or []):
            if isinstance(a, str) and a.endswith((".ps1", ".psm1", ".py", ".js", ".sh")) and os.path.isfile(a):
                try:
                    out[a] = os.path.getmtime(a)
                except OSError:
                    pass
                # helper files dot-sourced next to the script (MCP-ToolSupport.ps1 and friends)
                folder = os.path.dirname(a)
                try:
                    for f in os.listdir(folder):
                        p = os.path.join(folder, f)
                        if f.endswith((".ps1", ".psm1")) and p != a and os.path.isfile(p):
                            out[p] = os.path.getmtime(p)
                except OSError:
                    pass
        return out

    def changed(self) -> bool:
        return bool(self.watch) and self._watched() != self.watch

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            try:
                p.stdin.close()
            except OSError:
                pass
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()
        for w in list(self.waiters.values()):
            w[1] = {"error": {"code": -32000, "message": "MCP server stopped"}}
            w[0].set()
        self.waiters.clear()

    def start(self) -> None:
        self.stop()
        self.error, self.stderr = "", []
        cmd = self.spec.get("command") or ""
        env = dict(os.environ)
        env["PATH"] = os.pathsep.join([env.get("PATH", "")] + EXTRA_PATH)
        env.update({str(k): str(v) for k, v in (self.spec.get("env") or {}).items()})
        exe = shutil.which(cmd, path=env["PATH"]) or cmd
        args = [str(a) for a in (self.spec.get("args") or [])]
        script = next((a for a in args if os.path.isfile(a)), None)
        cwd = self.spec.get("cwd") or (os.path.dirname(script) if script else None)
        self.watch = self._watched()
        try:
            self.proc = subprocess.Popen([exe] + args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, cwd=cwd, env=env, text=True, bufsize=1,
                                         encoding="utf-8", errors="replace")
        except OSError as e:
            self.proc = None
            self.error = f"Cannot start {cmd}: {e}"
            raise RuntimeError(self.error)
        self.started = time.time()
        threading.Thread(target=self._read_out, args=(self.proc,), daemon=True).start()
        threading.Thread(target=self._read_err, args=(self.proc,), daemon=True).start()
        init = self.request("initialize", {"protocolVersion": MCP_PROTOCOL, "capabilities": {},
                                           "clientInfo": {"name": "vcommunity-ask-host-agent", "version": VERSION}}, 90)
        self.info = init.get("serverInfo") or {}
        self.notify("notifications/initialized")
        self.tools = (self.request("tools/list", {}, 60).get("tools")) or []
        self.error = ""

    def _read_out(self, proc) -> None:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.stderr = (self.stderr + [f"(stdout, not JSON) {line[:300]}"])[-40:]
                continue
            w = self.waiters.get(msg.get("id")) if isinstance(msg, dict) else None
            if w:
                w[1] = msg
                w[0].set()
        if self.proc is proc:
            code = proc.poll()
            self.error = self.error or f"MCP server exited (code {code})"
            for w in list(self.waiters.values()):
                w[1] = {"error": {"code": -32000, "message": self.error}}
                w[0].set()

    def _read_err(self, proc) -> None:
        for line in proc.stderr:
            self.stderr = (self.stderr + [line.rstrip()[:500]])[-40:]

    def _send(self, msg: dict) -> None:
        if not self.running():
            raise RuntimeError(self.error or "MCP server is not running")
        with self.wlock:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})})

    def request(self, method: str, params: dict, timeout: float) -> dict:
        with self.wlock:
            self.next_id += 1
            rid = self.next_id
        w = [threading.Event(), None]
        self.waiters[rid] = w
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            if not w[0].wait(timeout):
                try:
                    self.notify("notifications/cancelled", {"requestId": rid, "reason": "timeout"})
                except (RuntimeError, OSError):
                    pass
                raise TimeoutError(f"{method} took longer than {int(timeout)} s")
        finally:
            self.waiters.pop(rid, None)
        msg = w[1] or {}
        if msg.get("error"):
            raise RuntimeError(msg["error"].get("message") or str(msg["error"]))
        return msg.get("result") or {}

    def needs_start(self) -> bool:
        return not self.running() or self.changed()

    def ensure(self) -> None:
        with self.lock:
            if self.needs_start():
                self.starting = True
                try:
                    self.start()
                except (RuntimeError, TimeoutError, OSError) as e:
                    self.error = str(e)
                    self.tools = []
                    self.stop()
                    raise RuntimeError(self.error)
                finally:
                    self.starting = False

    def ensure_soon(self) -> None:
        """Start in the background (for quick listings)."""
        if self.needs_start() and not self.starting:
            self.starting = True

            def go():
                try:
                    self.ensure()
                except RuntimeError:
                    pass
            threading.Thread(target=go, daemon=True).start()

    def view(self) -> dict:
        return {"name": self.name, "running": self.running(), "starting": self.starting, "error": self.error,
                "command": " ".join([str(self.spec.get("command", ""))] + [str(a) for a in self.spec.get("args") or []]),
                "server": self.info, "tools": self.tools, "stderr": self.stderr[-15:],
                "started": self.started, "changed": self.changed(), "module": self.spec.get("module", "")}


HERE = os.path.dirname(os.path.abspath(__file__))
ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def default_modules_dirs() -> list:
    """Where tools modules are: modules/ next to this script (the installers copy the Ask
    modules that have stdio tools there, because macOS may not let the agent read
    ~/Documents), or ask/modules when the agent runs from the repository."""
    return [d for d in (os.path.join(HERE, "modules"), os.path.join(os.path.dirname(HERE), "modules")) if os.path.isdir(d)]


def host_os() -> str:
    s = platform.system().lower()
    return {"darwin": "macos", "windows": "windows"}.get(s, "linux")


def _expand(value, module_dir: str) -> str:
    v = str(value).replace("${MODULE_DIR}", module_dir)
    v = ENV_REF.sub(lambda m: os.environ.get(m.group(1)) or (m.group(2) or ""), v)
    return os.path.expanduser(v)


def _read_manifest(folder: str):
    """module.json (always) or module.yaml (when PyYAML is installed) of a module folder."""
    for name in ("module.json", "module.yaml", "module.yml"):
        f = os.path.join(folder, name)
        if not os.path.isfile(f):
            continue
        try:
            if name.endswith(".json"):
                return json.load(open(f, encoding="utf-8")), f
            import yaml  # noqa: PLC0415 - optional on the host
            return yaml.safe_load(open(f, encoding="utf-8")), f
        except ImportError:
            return None, f
        except (OSError, ValueError) as e:
            print(f"module {folder}: {e}", file=sys.stderr, flush=True)
            return None, f
    return None, None


def module_folders(dirs: list) -> list:
    """Module folders under each dir: plain folders, or for an installed module (<id>/active
    names the version) the active version's folder."""
    out = []
    for base in dirs:
        if not os.path.isdir(base):
            continue
        for name in sorted(os.listdir(base)):
            d = os.path.join(base, name)
            if name.startswith(".") or not os.path.isdir(d):
                continue
            act = os.path.join(d, "active")
            if os.path.isfile(act):
                v = open(act, encoding="utf-8").read().strip()
                if v and os.path.isdir(os.path.join(d, v)):
                    out.append(os.path.join(d, v))
            else:
                out.append(d)
    return out


def module_servers(dirs: list) -> dict:
    """stdio MCP servers from Ask modules (`provides: tools:` with transport stdio and
    runs_on host): {name: spec}. Modules made for another OS are left out. Switching a
    module off on Ask's Modules page hides its server in Ask (Ask filters by "module")."""
    specs: dict = {}
    for folder in module_folders(dirs):
        m, _ = _read_manifest(folder)
        if not isinstance(m, dict) or m.get("app") not in ("ask", "both"):
            continue
        oses = m.get("os") or []
        oses = [oses] if isinstance(oses, str) else oses
        if oses and host_os() not in oses:
            continue
        for t in (m.get("provides") or {}).get("tools") or []:
            if not isinstance(t, dict) or t.get("transport", "http") != "stdio" or t.get("runs_on", "host") != "host":
                continue
            if not t.get("name") or not t.get("command"):
                continue
            specs[t["name"]] = {"type": "stdio", "command": _expand(t["command"], folder),
                                "args": [_expand(a, folder) for a in t.get("args") or []],
                                "env": {k: _expand(v, folder) for k, v in (t.get("env") or {}).items()},
                                "module": str(m.get("id") or "")}
    return specs


def _has_host_tools(m) -> bool:
    return isinstance(m, dict) and any(
        isinstance(t, dict) and t.get("transport", "http") == "stdio" and t.get("runs_on", "host") == "host"
        for t in (m.get("provides") or {}).get("tools") or [])


def copy_tool_modules(src_dirs: list, dest: str) -> list:
    """Copy the module folders that have stdio host tools from src_dirs into dest (the
    installers use this: dest is modules/ next to the installed agent). Each copy replaces the
    old one; modules no longer offered are removed from dest. Returns the module ids copied."""
    import shutil  # noqa: PLC0415
    os.makedirs(dest, exist_ok=True)
    copied = []
    for folder in module_folders(src_dirs):
        m, _ = _read_manifest(folder)
        if not _has_host_tools(m):
            continue
        mid = str(m.get("id") or os.path.basename(folder))
        target = os.path.join(dest, mid)
        if os.path.isdir(target):
            shutil.rmtree(target)
        shutil.copytree(folder, target, ignore=shutil.ignore_patterns(".deps", "__pycache__", "*.pyc"))
        if mid not in copied:
            copied.append(mid)
    for name in os.listdir(dest):
        d = os.path.join(dest, name)
        if os.path.isdir(d) and name not in copied and not name.startswith("."):
            shutil.rmtree(d)
    return copied


class McpHub:
    """The servers of one config file plus those of tools modules. Both are read again when
    they change; a server in the config file wins over a module's server of the same name."""

    def __init__(self, path: str, modules_dirs: list | None = None):
        self.path = path
        self.mtime = None
        self.servers: dict = {}
        self.error = ""
        self.lock = threading.Lock()
        self.modules_dirs = modules_dirs if modules_dirs is not None else default_modules_dirs()

    def _signature(self):
        files = [self.path]
        for folder in module_folders(self.modules_dirs):
            files += [os.path.join(folder, n) for n in ("module.json", "module.yaml", "module.yml")]
        out = []
        for f in files:
            try:
                out.append((f, os.path.getmtime(f)))
            except OSError:
                pass
        return tuple(out)

    def load(self) -> None:
        with self.lock:
            sig = self._signature()
            if sig == self.mtime:
                return
            self.mtime = sig
            specs = {}
            self.error = ""
            if os.path.isfile(self.path):
                try:
                    raw = json.load(open(self.path, encoding="utf-8"))
                    specs = raw.get("mcpServers") or raw.get("servers") or {}
                except (OSError, ValueError) as e:
                    self.error = f"Cannot read {self.path}: {e}"
                    return
            specs = {**module_servers(self.modules_dirs), **specs}
            for name in list(self.servers):
                if name not in specs or specs[name] != self.servers[name].spec:
                    self.servers.pop(name).stop()
            for name, spec in specs.items():
                if not isinstance(spec, dict) or spec.get("type", "stdio") != "stdio" or not spec.get("command"):
                    continue
                if name not in self.servers:
                    self.servers[name] = McpServer(name, spec)

    def list(self, wait: bool = True) -> dict:
        """wait=False answers at once (servers that need a start get one in the background)."""
        self.load()
        out = []
        for s in self.servers.values():
            if wait:
                try:
                    s.ensure()
                except RuntimeError:
                    pass
            else:
                s.ensure_soon()
            out.append(s.view())
        return {"config": self.path, "error": self.error, "servers": out}

    def get(self, name: str) -> McpServer:
        self.load()
        s = self.servers.get(name)
        if not s:
            raise KeyError(name)
        return s


NOTES_SCRIPT = """on run argv
  set noteTitle to item 1 of argv
  set folderName to item 2 of argv
  set noteBody to read (POSIX file (item 3 of argv)) as «class utf8»
  tell application "Notes"
    set acc to default account
    if not (exists folder folderName of acc) then make new folder at acc with properties {name:folderName}
    set n to make new note at folder folderName of acc with properties {name:noteTitle, body:noteBody}
    return id of n
  end tell
end run"""


def note_body(title: str, html: str) -> str:
    """Notes shows the first line of the body as the note's title, so the body starts with it."""
    from html import escape
    return f"<h1>{escape(title)}</h1>{html}"


def create_note(title: str, html: str, folder: str) -> tuple[bool, str]:
    """Make the note with osascript; the body goes through a temporary file (no quoting trouble,
    no argument length limit). Returns (ok, note id or error)."""
    import tempfile
    fd, path = tempfile.mkstemp(prefix="ask-note-", suffix=".html")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(note_body(title, html))
        r = subprocess.run(["osascript", "-e", NOTES_SCRIPT, title, folder, path],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"osascript failed: {e}"
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()[:300]
        if "-1743" in err or "not allowed" in err.lower():
            err = ("macOS did not allow the agent to control Notes. Allow it in System Settings > "
                   "Privacy & Security > Automation (python3 > Notes), then try again. (" + err + ")")
        return False, err
    return True, r.stdout.strip()


def make_handler(collector: Collector, token: str, hub: "McpHub | None" = None,
                 diagrams_dir: str = os.path.expanduser("~/Documents/vCommunity-Ask/Diagrams"),
                 drawio_app: str = "draw.io"):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"ask-host-agent/{VERSION}"

        def log_message(self, fmt, *args):  # quiet: Ask polls every 10 seconds
            pass

        def _send(self, code: int, body: dict) -> None:
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            auth = self.headers.get("Authorization", "")
            supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else self.headers.get("X-API-Key", "")
            if hmac.compare_digest(supplied.encode(), token.encode()):
                return True
            self._send(401, {"error": "missing or wrong token"})
            return False

        def do_POST(self):
            if self.path.split("?")[0] == "/drawio/open":
                return self._drawio_open()
            if self.path.split("?")[0] == "/notes/create":
                return self._notes_create()
            # MCP bridge: POST /mcp/<server>/call {"tool", "arguments", "timeout"} and /mcp/<server>/reload
            parts = self.path.split("?")[0].strip("/").split("/")
            if len(parts) != 3 or parts[0] != "mcp" or parts[2] not in ("call", "reload"):
                return self._send(404, {"error": "not found"})
            if not self._authorized():
                return
            if hub is None:
                return self._send(404, {"error": "no MCP config"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 4_000_000)) or b"{}") if n else {}
                srv = hub.get(parts[1])
            except KeyError:
                return self._send(404, {"error": f"unknown MCP server {parts[1]}"})
            except ValueError:
                return self._send(400, {"error": "body is not JSON"})
            if parts[2] == "reload":
                with srv.lock:
                    srv.stop()
                try:
                    srv.ensure()
                except RuntimeError:
                    pass
                return self._send(200, srv.view())
            tool, args = body.get("tool"), body.get("arguments") or {}
            if not isinstance(tool, str) or not isinstance(args, dict):
                return self._send(400, {"error": "tool (string) and arguments (object) are needed"})
            t0 = time.time()
            try:
                srv.ensure()
                res = srv.request("tools/call", {"name": tool, "arguments": args},
                                  float(body.get("timeout") or 180))
                return self._send(200, {"ok": True, "result": res, "ms": int((time.time() - t0) * 1000)})
            except (RuntimeError, TimeoutError, OSError) as e:
                return self._send(200, {"ok": False, "error": str(e), "ms": int((time.time() - t0) * 1000)})

        def _drawio_open(self):
            # POST /drawio/open {"name": "<file>.drawio", "xml": "<mxfile ...>"}: save the diagram in
            # the diagrams folder and open it in draw.io Desktop (macOS `open`).
            if not self._authorized():
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 20_000_000)) or b"{}") if n else {}
            except ValueError:
                return self._send(400, {"error": "body is not JSON"})
            name, xml = str(body.get("name") or ""), str(body.get("xml") or "")
            if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,120}\.drawio$", name) or not xml.lstrip().startswith("<"):
                return self._send(400, {"error": "name (<file>.drawio) and xml are needed"})
            try:
                os.makedirs(diagrams_dir, exist_ok=True)
                path = os.path.join(diagrams_dir, name)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(xml)
            except OSError as e:
                return self._send(500, {"error": f"cannot write {diagrams_dir}: {e}"})
            if sys.platform != "darwin":
                return self._send(200, {"ok": False, "error": "draw.io Desktop is opened on macOS only", "path": path})
            for cmd in (["open", "-a", drawio_app, path], ["open", path]):
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
                except (OSError, subprocess.TimeoutExpired) as e:
                    err = str(e)
                    continue
                if r.returncode == 0:
                    return self._send(200, {"ok": True, "path": path, "app": cmd[2] if len(cmd) > 3 else "default"})
                err = (r.stderr or r.stdout).strip()[:300]
            return self._send(200, {"ok": False, "path": path,
                                    "error": f"draw.io Desktop could not be opened ({err}). Is it installed in /Applications?"})

        def _notes_create(self):
            # POST /notes/create {"title", "html", "folder"}: a new note in Apple Notes.
            if not self._authorized():
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 5_000_000)) or b"{}") if n else {}
            except ValueError:
                return self._send(400, {"error": "body is not JSON"})
            title = " ".join(str(body.get("title") or "").split())[:200]
            html = str(body.get("html") or "")
            folder = " ".join(str(body.get("folder") or "vCommunity Ask").split())[:80] or "vCommunity Ask"
            if not title or not html.strip():
                return self._send(400, {"error": "title and html are needed"})
            if not MAC:
                return self._send(200, {"ok": False, "error": "Apple Notes is on macOS only"})
            ok, out = create_note(title, html, folder)
            return self._send(200, {"ok": True, "id": out, "folder": folder} if ok else {"ok": False, "error": out})

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/health":
                return self._send(200, {"ok": True, "version": VERSION, "mcp": hub is not None})
            if path == "/mcp":
                if not self._authorized():
                    return
                wait = "wait=0" not in (self.path.split("?") + [""])[1]
                return self._send(200, hub.list(wait) if hub else {"config": "", "error": "", "servers": []})
            if path != "/metrics":
                return self._send(404, {"error": "not found"})
            if not self._authorized():
                return
            with collector.lock:
                data = dict(collector.data)
            data["age_seconds"] = round(time.time() - data["sampled"], 1) if data.get("sampled") else None
            return self._send(200, data)

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description="Performance agent for vCommunity Ask")
    ap.add_argument("--port", type=int, default=int(os.environ.get("ASK_AGENT_PORT", 9101)))
    ap.add_argument("--bind", default=os.environ.get("ASK_AGENT_BIND", "0.0.0.0"),
                    help="Address to listen on. 0.0.0.0 so the Docker VM can reach it; the token protects it.")
    ap.add_argument("--token-file", default=os.path.expanduser("~/.config/ask-host-agent/token"))
    ap.add_argument("--interval", type=float, default=5.0, help="Seconds between samples")
    ap.add_argument("--once", action="store_true", help="Print one sample as JSON and exit (for testing)")
    ap.add_argument("--mcp-config", default=os.environ.get("ASK_AGENT_MCP_CONFIG", os.path.expanduser("~/.config/ask-host-agent/mcp.json")),
                    help="An .mcp.json style file of MCP servers to offer to Ask (stdio servers: command, args, env)")
    ap.add_argument("--diagrams-dir", default=os.environ.get("ASK_AGENT_DIAGRAMS", os.path.expanduser("~/Documents/vCommunity-Ask/Diagrams")),
                    help="Where diagrams from Ask are saved before draw.io Desktop opens them")
    ap.add_argument("--drawio-app", default=os.environ.get("ASK_AGENT_DRAWIO_APP", "draw.io"),
                    help="The draw.io Desktop app name for `open -a`")
    ap.add_argument("--modules-dir", action="append", default=None,
                    help="Folders of Ask modules whose stdio tools run here (default: modules/ next to "
                         "this script, filled by the installers). Repeat for more.")
    ap.add_argument("--copy-modules", metavar="DEST",
                    help="Copy the modules of --modules-dir that have stdio host tools into DEST and exit (used by the installers)")
    ap.add_argument("--mcp-list", action="store_true",
                    help="Start the MCP servers of --mcp-config, print their tools and errors, and exit (for testing)")
    a = ap.parse_args()
    if a.copy_modules:
        ids = copy_tool_modules(a.modules_dir or [], a.copy_modules)
        print("Tools modules copied to " + a.copy_modules + ": " + (", ".join(ids) or "none"))
        return
    if a.mcp_list:
        hub = McpHub(a.mcp_config, a.modules_dir)
        d = hub.list()
        print(f"MCP config: {d['config']}" + (f"  ERROR: {d['error']}" if d["error"] else ""))
        if not d["servers"]:
            print("No stdio MCP servers in it.")
        for s in d["servers"]:
            print(f"\n{s['name']}: {'running' if s['running'] else 'NOT running'}  ({s['command']})")
            if s["error"]:
                print(f"  error: {s['error']}")
            for t in s["tools"]:
                ro = (t.get("annotations") or {}).get("readOnlyHint")
                print(f"  - {t['name']}{'' if ro else '  (changes things)'}: {(t.get('description') or '').strip()[:90]}")
            if s["stderr"] and (s["error"] or not s["tools"]):
                print("  stderr:\n    " + "\n    ".join(s["stderr"]))
        for s in hub.servers.values():
            s.stop()
        return
    c = Collector(a.interval)
    if a.once:
        c.collect()
        time.sleep(1)
        print(json.dumps(c.collect(), indent=2))
        return
    token = os.environ.get("ASK_AGENT_TOKEN", "")
    if not token and os.path.exists(a.token_file):
        token = open(a.token_file).read().strip()
    if len(token) < 16:
        sys.exit(f"No token (at least 16 characters): set ASK_AGENT_TOKEN or write one to {a.token_file}")
    threading.Thread(target=c.loop, daemon=True).start()
    srv = ThreadingHTTPServer((a.bind, a.port), make_handler(c, token, McpHub(a.mcp_config, a.modules_dir), a.diagrams_dir, a.drawio_app))
    print(f"ask-host-agent {VERSION} on {a.bind}:{a.port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
