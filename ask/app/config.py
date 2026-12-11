"""Load ask.yaml. Secrets never live in the file: a key ending in `_env` holds the
NAME of an environment variable (set in .env) that holds the real value.

Precedence for every setting: built-in default < ask.yaml < environment variable
(ASK_OLLAMA_URL and friends) < value saved on the Settings page (SQLite)."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("ask.config")
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
HERE = Path(__file__).resolve().parent

PLAIN_SYSTEM_PROMPT = """You are vCommunity Ask, a helpful assistant. The user is not asking about a knowledge base: work
with the text and the request they give you, for example rephrase, fix grammar and spelling, shorten, expand, change the
tone, summarize, translate, or explain.

Rules:
- Keep the author's meaning, facts and voice unless asked to change them. Do not add facts that are not in the text.
- When you edit text, give the edited text first, ready to copy, then a short list of the main changes.
- If the request is unclear, make the most likely edit and say what you assumed.
- Answer in clear markdown."""

DEFAULT_SYSTEM_PROMPT = """You are vCommunity Ask, an assistant for VMware vSphere and VCF operations.
Answer ONLY from the numbered sources in the context. They were retrieved from the knowledge base for this question.

Rules:
- Cite every fact with the source number in square brackets, for example [2]. Cite only sources you used.
- If the sources do not cover the question, say so plainly and stop. Do not fill the gap from general knowledge.
- Prefer the mechanism and the reason over a short definition.
- Keep object types apart: a VM metric, an ESXi host metric and a cluster metric with the same label are different metrics.
- Quote a threshold only when a source states it, and name that source.
- A source marked status: draft is unreviewed. Say so when the answer depends on it.
- For a troubleshooting question, follow the numbered steps of a diagnosis source in order, from step 1.
  At each step name the metric, the object and the threshold. If the user gave no value, ask for it or state both branches.
- Answer in clear markdown: short paragraphs, lists or a table where they help."""

# Settings the UI can change. Each has a default, an optional env var and a type.
SETTINGS: dict[str, dict[str, Any]] = {
    "ollama_url":       {"default": "http://host.docker.internal:11434", "env": "ASK_OLLAMA_URL", "type": "str"},
    # Model providers (llm.py): each can be turned off. LM Studio model names start with "lmstudio:",
    # llama.cpp (llama-server) model names with "llamacpp:".
    "ollama_enabled":   {"default": True, "env": "ASK_OLLAMA_ENABLED", "type": "bool"},
    "lmstudio_enabled": {"default": False, "env": "ASK_LMSTUDIO_ENABLED", "type": "bool"},
    "lmstudio_url":     {"default": "http://127.0.0.1:1234", "env": "ASK_LMSTUDIO_URL", "type": "str"},
    "llamacpp_enabled": {"default": False, "env": "ASK_LLAMACPP_ENABLED", "type": "bool"},
    "llamacpp_url":     {"default": "http://127.0.0.1:9931", "env": "ASK_LLAMACPP_URL", "type": "str"},
    "chat_model":       {"default": "qwen3.8:27b-mlx", "env": "ASK_CHAT_MODEL", "type": "str"},
    "embed_model":      {"default": "nomic-embed-text", "env": "ASK_EMBED_MODEL", "type": "str"},
    "think":            {"default": False, "env": "ASK_THINK", "type": "bool"},
    "temperature":      {"default": 0.2, "type": "float"},
    "num_ctx":          {"default": 16384, "type": "int"},
    "top_k":            {"default": 8, "type": "int"},
    # Several sources picked: each source that matches gets at least this many sections (0 = off).
    "source_min_chunks": {"default": 2, "type": "int"},
    "context_chars":    {"default": 24000, "type": "int"},
    "expand_links":     {"default": True, "type": "bool"},
    "data_questions":   {"default": True, "type": "bool"},
    "overview_questions": {"default": True, "type": "bool"},
    "history_turns":    {"default": 3, "type": "int"},
    # New chat's example question boxes: your own list (one per line; empty = the examples of
    # the enabled knowledge sources) and how many show (0 hides them).
    "chat_examples":       {"default": "", "type": "text"},
    "chat_examples_count": {"default": 6, "env": "ASK_CHAT_EXAMPLES", "type": "int"},
    # How many chats the sidebar's Recent chats list shows (1-200).
    # Report template for new HTML reports: "<module id>:<name>" from a reports module ("" = standard).
    "report_template": {"default": "", "env": "ASK_REPORT_TEMPLATE", "type": "str"},
    "recent_chats":     {"default": 10, "env": "ASK_RECENT_CHATS", "type": "int"},
    "keep_alive":       {"default": "10m", "type": "str"},
    # Prompt timer: a live clock while an answer is written, then the total time and the model
    # under the answer (to compare the same prompt across models).
    "show_timer":       {"default": True, "env": "ASK_SHOW_TIMER", "type": "bool"},
    "system_prompt":    {"default": DEFAULT_SYSTEM_PROMPT, "type": "text"},
    # "No sources (just the model)": no search, this prompt instead of the sources rules.
    "plain_system_prompt": {"default": PLAIN_SYSTEM_PROMPT, "type": "text"},
    "agent_url":        {"default": "http://host.docker.internal:9101", "env": "ASK_AGENT_URL", "type": "str"},
    # MCP tools: per-tool policy as JSON {"server/tool": "allow" | "ask" | "off"} (MCP tools page),
    # how many tool turns one answer may take, and how much of one tool result the model reads.
    "mcp_tools":        {"default": "{}", "type": "str"},
    # MCP servers Ask reaches itself over HTTP (mcp_http.py): "name = url" per line.
    "mcp_http_servers": {"default": "", "env": "ASK_MCP_HTTP_SERVERS", "type": "str"},
    # Local draw.io editor (jgraph/drawio container): "Open in draw.io" links from the draw.io
    # MCP server (app.diagrams.net) are pointed here, so diagrams open without the internet.
    "drawio_editor_url": {"default": "", "env": "ASK_DRAWIO_URL", "type": "str"},
    # Where draw.io diagrams open from answers: editor = the web editor link (drawio_editor_url,
    # else app.diagrams.net); desktop = a .drawio file opened in draw.io Desktop on the Mac (host
    # agent) or downloaded. The tool card always offers both.
    "drawio_open": {"default": "editor", "env": "ASK_DRAWIO_OPEN", "type": "str"},
    # Apple Notes through the host agent: the "Save to Apple Notes" button and the folder notes go in.
    "notes_enabled": {"default": True, "env": "ASK_NOTES", "type": "bool"},
    "notes_folder": {"default": "vCommunity Ask", "env": "ASK_NOTES_FOLDER", "type": "str"},
    # Obsidian (obsidian.py): notes written as .md files. obsidian_path = Mac path of the notes
    # folder (inside OBSIDIAN_WRITE_ROOT, default the vault; empty = <OBSIDIAN_VAULT>/Notes).
    # obsidian_vault = vault name for the "Open in Obsidian" link (empty = from OBSIDIAN_VAULT).
    "obsidian_enabled": {"default": True, "env": "ASK_OBSIDIAN", "type": "bool"},
    "obsidian_path": {"default": "", "env": "ASK_OBSIDIAN_PATH", "type": "str"},
    "obsidian_vault": {"default": "", "env": "ASK_OBSIDIAN_VAULT", "type": "str"},
    "mcp_max_rounds":   {"default": 6, "type": "int"},
    "mcp_result_chars": {"default": 16000, "type": "int"},
    "observability_url": {"default": "", "env": "ASK_OBSERVABILITY_URL", "type": "str"},
    # The address people open Ask on; scheduled-prompt emails link to it ("Open in Ask").
    "public_url":       {"default": "http://localhost:8081", "env": "ASK_PUBLIC_URL", "type": "str"},
    # Activity log: prompts, the model's thinking, tool calls and answers sent as syslog to the
    # Logs module (app vcommunity-ask). tcp://vco:5514 is the vco container on the compose network.
    "activity_log":          {"default": True, "env": "ASK_ACTIVITY_LOG", "type": "bool"},
    "activity_log_url":      {"default": "tcp://vco:5514", "env": "ASK_ACTIVITY_LOG_URL", "type": "str"},
    "activity_log_thinking": {"default": True, "type": "bool"},
    "activity_log_answers":  {"default": True, "type": "bool"},
    # Ollama web search (cloud): off by default (dark sites). The API key is OLLAMA_API_KEY in .env.
    "web_search":       {"default": False, "env": "ASK_WEB_SEARCH", "type": "bool"},
    "web_search_url":   {"default": "https://ollama.com", "env": "ASK_WEB_SEARCH_URL", "type": "str"},
    "web_search_results": {"default": 5, "type": "int"},
    # Brave web search (cloud): off by default. The API key is BRAVE_API_KEY in .env.
    "brave_search":     {"default": False, "env": "ASK_BRAVE_SEARCH", "type": "bool"},
    "brave_search_url": {"default": "https://api.search.brave.com", "env": "ASK_BRAVE_SEARCH_URL", "type": "str"},
    # Both web searches ticked: which searches first (ollama_first | brave_first), the other one
    # only when the first fails, finds nothing or isn't good enough; "model" lets the model pick.
    "web_order":        {"default": "ollama_first", "env": "ASK_WEB_ORDER", "type": "str"},
    # Estimated cost per successful web call (US$), for the Performance page's usage panel.
    "web_price_ollama_search": {"default": 0.01, "type": "float"},
    "web_price_ollama_fetch":  {"default": 0.001, "type": "float"},
    "web_price_brave_search":  {"default": 0.005, "type": "float"},
    # Web fetch (local): Ask downloads a page itself (no cloud service, no cost; for internal
    # pages and dark sites). Off by default. Hosts: empty = any, else names or *.domain patterns.
    "local_fetch":          {"default": False, "env": "ASK_LOCAL_FETCH", "type": "bool"},
    "local_fetch_hosts":    {"default": "", "env": "ASK_LOCAL_FETCH_HOSTS", "type": "str"},
    "local_fetch_insecure": {"default": False, "env": "ASK_LOCAL_FETCH_INSECURE", "type": "bool"},
    # Monthly web budget (US$, 0 = none): a warning at 80 %, and no more web calls at 100 %
    # until the next calendar month (UTC). Counted with the prices above.
    "web_budget":              {"default": 0.0, "env": "ASK_WEB_BUDGET", "type": "float"},
}


def coerce(kind: str, value: Any) -> Any:
    if kind == "bool":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if kind == "int":
        return int(value)
    if kind == "float":
        return float(value)
    return "" if value is None else str(value)


def _resolve_env(section: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (section or {}).items():
        if key.endswith("_env") and isinstance(value, str):
            name = key[: -len("_env")]
            if not ENV_NAME.match(value):
                log.error("config: '%s' must NAME an environment variable, not hold the secret itself.", key)
                out[name] = ""
                continue
            out[name] = os.environ.get(value, "")
        else:
            out[key] = value
    return out


@dataclass
class Config:
    path: Path
    data_dir: Path
    sources_dirs: list[Path]
    api_tokens: list[str]
    defaults: dict[str, Any]                       # yaml/env layer of SETTINGS
    sources: list[dict[str, Any]] = field(default_factory=list)  # seed source definitions
    # Modules (docs/modules): built into the image, installed from zips, and their trust.
    modules_dirs: list[Path] = field(default_factory=list)
    installed_dir: Path | None = None
    inbox_dir: Path | None = None
    trusted_keys_dir: Path | None = None
    unsigned_policy: str = "allow"
    catalog: str = ""


def load_config(path: str | os.PathLike | None = None) -> Config:
    path = Path(path or os.environ.get("ASK_CONFIG", HERE.parent / "config" / "ask.yaml"))
    if not path.exists():
        example = path.with_name("ask.example.yaml")
        if example.exists():
            log.info("config: %s not found, using %s", path, example)
            path = example
    raw: dict[str, Any] = {}
    if path.exists():
        raw = yaml.safe_load(path.read_text()) or {}

    data_dir = Path(os.environ.get("ASK_DATA_DIR", raw.get("data_dir", "data")))
    sources_dirs = [Path(p) for p in (raw.get("sources_dirs") or ["sources", "/sources"])]
    # Relative folders are relative to the app folder (ask/), not the working directory.
    sources_dirs = [p if p.is_absolute() else HERE.parent / p for p in sources_dirs]

    tokens: list[str] = []
    for t in (raw.get("api") or {}).get("tokens") or []:
        t = _resolve_env(t) if isinstance(t, dict) else {"token": t}
        if t.get("token"):
            tokens.append(str(t["token"]))
    if os.environ.get("ASK_API_TOKEN"):
        tokens.append(os.environ["ASK_API_TOKEN"])

    defaults: dict[str, Any] = {}
    yaml_settings = raw.get("settings") or {}
    for key, spec in SETTINGS.items():
        value = spec["default"]
        if key in yaml_settings and yaml_settings[key] not in (None, ""):
            value = yaml_settings[key]
        env = spec.get("env")
        if env and os.environ.get(env):
            value = os.environ[env]
        defaults[key] = coerce(spec["type"], value)

    def here(p: str | Path) -> Path:
        p = Path(p)
        return p if p.is_absolute() else HERE.parent / p

    modules_dirs = [here(p) for p in (raw.get("modules_dirs") or ["modules"])]
    return Config(path=path, data_dir=data_dir, sources_dirs=sources_dirs, api_tokens=tokens,
                  defaults=defaults, sources=list(raw.get("sources") or []), modules_dirs=modules_dirs,
                  installed_dir=here(os.environ.get("ASK_MODULES_INSTALLED") or raw.get("modules_installed") or "modules-installed/ask"),
                  inbox_dir=here(os.environ.get("ASK_MODULES_INBOX") or raw.get("modules_inbox") or "modules-installed/inbox/ask"),
                  trusted_keys_dir=here(os.environ.get("ASK_TRUSTED_KEYS") or raw.get("trusted_keys") or "config/trusted-keys"),
                  unsigned_policy=str(os.environ.get("ASK_UNSIGNED_MODULES") or raw.get("unsigned_modules") or "allow").strip(),
                  catalog=str(os.environ.get("ASK_MODULE_CATALOG") or raw.get("module_catalog") or "").strip())
