# Modules (platform 2.0)

Every feature of vCommunity Observability and vCommunity Ask is a **module**: a folder (or a
zip of one) with a manifest, `module.yaml` or `module.json`, and the files it names. The
built-in features ship as modules, and community modules install the same way from a zip,
the inbox folder or the catalog, with no internet needed.

* Observability modules: `modules/<id>/` (collectors, tables, API, dashboards, exports, services, web pages).
* Ask modules: `ask/modules/<id>/` (knowledge sources, MCP tools, prompt packs, report templates, delivery channels).
* Shared code: `core/modkit/` (manifest, versions, hash lists and signatures, install, catalog, runner, CLI). The Ask image has it as `/app/modkit`.
* Schema: [`module.schema.json`](module.schema.json) (JSON Schema 2020-12; works for YAML too).

## Manifest

```yaml
id: datastore-capacity          # lowercase letters, digits, dashes; unique
name: Datastore capacity        # title on the Modules page
version: 1.0.0                  # semantic version of the module
platform: ">=2.0 <3"            # platform API range (this release is 2.0); also ^2.0, ~2.1, 2.x
app: observability              # observability | ask | both
os: [macos]                     # optional: only on these host OSes (linux, macos, windows)
author: Dale Hassinger
license: MIT
description: One line for the Modules page.
homepage: https://www.vcrocs.info
enabled_by_default: true        # false = installed but off until switched on
requires:                       # optional: other modules (id: version range)
  mac-host-agent: ">=1.0"
runtime:                        # informational: python / pwsh and what they need
  python: {}
permissions:                    # what the module reaches; shown on the Modules page
  connections: [vcenter]        # connection credentials it gets (Observability)
  network: [www.githubstatus.com]
  ports: [514/udp]
  files: [data/delivered]
settings:                       # defaults; Observability settings can be changed in config.yaml
  - {key: vcenters, default: []}
provides:                       # the parts, grouped by type
  collectors: [...]
```

`module.json` takes the same keys. Use JSON when the file is read by something without
PyYAML, such as the Mac host agent (all tools modules that run on the Mac are JSON).

**Part types**

| Part (`provides:`) | App | Runs code | What it is |
| --- | --- | --- | --- |
| `collectors` | Observability | yes | Scheduled Python or PowerShell scripts that write tables (see README, *Writing a module*) |
| `services` | Observability | yes | Always-running scripts (the Logs syslog listener) |
| `tables`, `api`, `dashboards` | Observability | no | SQLite tables, read-only REST queries, widget or template dashboards |
| `exports` | Observability | yes | Downloadable files built by a script |
| `web` | Observability | yes | `web.py` with `register(app, ctx)` for extra routes |
| `sources` | Ask | yes | Knowledge source types (the old `source.yaml` fields: name, title, entry, runtime, timeout_seconds, options) |
| `tools` | Ask | stdio only | MCP servers: `transport: http` with `url` (Ask calls it) or `transport: stdio` with `command`, `args`, `env`, `runs_on: host` (the Mac host agent runs it) |
| `prompts` | Ask | no | Saved prompts added once when the module is first on: inline items, or `{file: prompts.json}` (a Saved prompts export) |
| `reports` | Ask | no | Report templates: `{name, title, template, css}`; the template in `templates/` extends `report.html`. Pick one under Settings (**Report template**) or on the Modules page |
| `delivery` | Ask | yes | Channels for scheduled prompts: `{name, title, entry, runtime, timeout_seconds, hint}` |

`${NAME}` and `${NAME:-default}` in tool URLs, commands and arguments come from the
environment; `${MODULE_DIR}` is the module's folder (host agent).

**Older manifests still load.** `name:` as the id, `core_api: 1` instead of `platform`, and parts
at the top level instead of under `provides:` load with a warning on the Modules page.
Ask's old `source.yaml` plug-ins in a sources folder load as a module with one source.

## Delivery script contract

Ask runs the `entry` script (Python, or PowerShell for `.ps1` / `runtime: pwsh`) with:

| Variable | Content |
| --- | --- |
| `ASK_DELIVERY` | JSON: `title`, `subject`, `text`, `markdown`, `html`, `link`, `schedule`, `status`, `model`, `error` |
| `ASK_DELIVERY_SETTINGS` | The module's settings as JSON |
| `ASK_DELIVERED_DIR` | The one Ask folder it may write to (`data/delivered`); not set in the module runner |

It prints one line (or `{"result": "..."}`) and exits 0 when it delivered; a non-zero exit
shows as "not sent" with the last line of stderr. Example: `ask/modules/delivery-markdown-file`.
Installed (community) delivery scripts get only `PATH`, `LANG`, `HOME`, `TZ` and the variables
above, never Ask's own keys or tokens.

## Where modules come from

| Origin | Folder | Notes |
| --- | --- | --- |
| built-in | `modules/` (Observability), `ask/modules/` (Ask) in the image | Trusted, not hash-checked |
| extra | `/modules` (Observability, `./extra-modules`), `/sources` (Ask, `./ask-sources`) | Same id overrides the built-in copy (old way to patch one module) |
| installed | `modules-installed/<app>/<id>/<version>/` (volume `./modules-installed`) | From a zip, the inbox or the catalog; wins over both |

An installed module keeps up to **3 versions**. The `active` file names the one in use;
**Roll back** switches to the previous one, **Remove** deletes all of them. A `disabled` file
switches an installed module off. Changes take effect after **Restart to load** (the app stops
and Docker starts it again, `restart: unless-stopped`). On Ask, switching a module on or off
works at once; installing, updating and removing need the restart.

**Ways to install**

* Modules page → **Add or update a module** → pick the zip → **Install** (needs the API token).
* API: `curl -X POST -H "Authorization: Bearer $TOKEN" --data-binary @my-module-1.0.0.zip "http://localhost:8080/api/core/modules/install?filename=my-module-1.0.0.zip"` (Ask: `/api/modules/install`).
* Inbox: copy zips into `modules-installed/inbox/observability/` or `.../ask/`. They install at the next start; each moves to `done/` or `failed/` (with a `.txt` saying why), and the Modules page lists the results.
* Catalog: set `MODULE_CATALOG` in `.env` (a `catalog.json` path inside the container or an https URL). The Modules page lists the newest version of each module with **Install** or **Update**.

Python wheels in a module's `wheels/` folder are installed offline (`pip --no-index`) into
`.deps` inside the module and put on `PYTHONPATH` for its scripts.

## Trust: hash lists and signatures

`modkit pack` writes `checksums.sha256` (sha256 of every file) into the module and, with a key,
signs it as `checksums.sha256.sig` with `ssh-keygen -Y sign` (namespace `vcommunity-module`).
Both work offline. On install and at every start an installed module is checked:

| Status | Meaning |
| --- | --- |
| built-in | Shipped in the image |
| verified | Hash list matches and a key in `config/trusted-keys/*.pub` signed it |
| unsigned | Hash list matches, no signature |
| untrusted | Signed, but by a key this site does not trust |
| changed | A file differs from the hash list, or a file was added (always refused) |
| bad-signature | The signature does not match (always refused) |
| no-hashes | No hash list (refused for installed modules) |

The site policy (`UNSIGNED_MODULES` in `.env`, `unsigned_modules` in config.yaml) decides
about unsigned and untrusted modules: `allow` (default; such modules are labelled), `data-only`
(only modules that run no code) or `deny` (signed by a trusted key only).

## Command line (`modkit`)

From the repository (Python 3 with PyYAML; `ssh-keygen` for signing). In the Ask container use
`python -m modkit`.

```bash
python -m core.modkit validate modules/my-module             # manifest checks (folder or zip)
python -m core.modkit keygen ~/.ssh/vcommunity_modules          # ed25519 signing key + .pub
python -m core.modkit pack modules/my-module -o dist/modules --key ~/.ssh/vcommunity_modules
python -m core.modkit verify dist/modules/my-module-1.0.0.zip --keys config/trusted-keys
python -m core.modkit install dist/modules/my-module-1.0.0.zip --installed modules-installed/observability --app observability
python -m core.modkit catalog-add catalog/catalog.json catalog/zips/my-module-1.0.0.zip
python -m core.modkit catalog-check catalog/catalog.json --keys catalog/trusted-keys --require-signed
```

`scripts/New-OfflineBundle.ps1 -Modules <folders> [-SigningKey <key>] [-Catalog]` packs modules
into `dist/modules/` with the images, for dark sites.

## Catalog

`catalog/` is a template for the community catalog repository: `catalog.json` (`catalog: 1`),
`zips/`, `trusted-keys/` and a GitHub Actions workflow that runs `catalog-check` on every pull
request. See [`catalog/README.md`](../../catalog/README.md). Each entry carries the zip's sha256
and size; the apps check them before the module's own hash list and signature.

## Module runner (code modules in their own container)

With the compose profile `runner`, the code of **installed** modules (Observability collectors
and Ask delivery scripts) runs in the `vco-runner` container instead of the app:

```bash
# .env
RUNNER_URL=http://vco-runner:8090
RUNNER_TOKEN=<random, 32+ characters>
RUNNER_CREDENTIALS=            # module ids (or *) that may get connection credentials there
docker compose --profile runner up -d
```

The runner (`core/modkit/runner_server.py`, standard library) mounts `modules-installed`
read-only, runs each call in a temporary copy with a temporary HOME, has a read-only root file
system, no Linux capabilities and no app data, keys or `.env`. It gets only the variables the
app sends: a collector's settings and, only for modules listed in `RUNNER_CREDENTIALS`, the
connections it asked for. Built-in modules, exports, services, web pages and Ask sources still
run in the apps. A delivery script in the runner cannot write Ask files (no `ASK_DELIVERED_DIR`).

## Mac host agent and tools modules

Tools modules with `transport: stdio` and `runs_on: host` run on the Mac through the Ask host
agent. macOS does not let the agent read `~/Documents`, so the installers
(`ask/agent/install.sh`, `Install-AskAgent.ps1`) copy those modules (built-in and installed) to
`~/Library/Application Support/ask-host-agent/modules/`. Run the installer again after
installing or updating a tools module. Servers in `~/.config/ask-host-agent/mcp.json` win over a
module's server of the same name. Switching a tools module off on Ask's Modules page hides its
server in Ask at once.

## Built-in modules

Observability: `apple-homeview`, `datastore-capacity`, `dbh-impact`, `dbh-insights`, `dbh-topology`,
`github-status`, `host-health`, `logs`, `vcenter-inventory`.

Ask: `source-markdown-repo`, `source-web-site`, `source-spreadsheet`, `source-pdf`, `source-openapi`,
`source-x-posts`, `tools-drawio`, `tools-apple-reminders` (macOS), `tools-vcommunity-powershell`
(macOS), `mac-host-agent` (macOS), `delivery-email`, `delivery-webhook`, `delivery-apple-notes`
(macOS), `delivery-obsidian`, `delivery-markdown-file` (example, off), `reports-print-light`,
`prompts-vcf-diagrams`.
