# td-http-api: agent bridge for TouchDesigner

This repo is where the **TdHttpApi** bridge is developed: an HTTP server inside a TouchDesigner
COMP that gives AI agents read/write access to a live TD project. It offers REST routes, an MCP
endpoint (`/mcp`), and a dashboard (`/ui`). It moved here from haxlib in November 2026. haxlib (and
any other project) consumes the packaged `.tox`.

Read **[skills/td-http-api.md](skills/td-http-api.md)** (the short core) before changing anything, and the sections of **[skills/td-http-api-reference.md](skills/td-http-api-reference.md)** that match your task. Together they are the full route
reference and the record of what was learned building it. The roadmap is `TODO_http_bridge.md`: a local,
gitignored file that may not exist in your checkout.

## Layout

| Path | What |
|---|---|
| `src/td_http_api.py` | The Callbacks DAT: the route table and the web server callbacks. Route code is in the modules below; search for `_route_<name>` and read only the module you need |
| `src/bridge_state.py` | In-memory state (log, jobs, caches). Imports no other module, so it survives edits elsewhere |
| `src/bridge_core.py` | Shared helpers: errors, params, finding ops, responses, jobs, and `VERSION` |
| `src/bridge_network.py` | Reading the project: `/network`, `/errors`, `/bounds`, `/diff`, `/pars`, `/parsearch`, `/project`, `/select` |
| `src/bridge_layout.py` | Where ops go: `/tidy`, `/layout`, `/move`, `/annotate`, auto-placing, the overlap guard |
| `src/bridge_help.py` | `/help` and `/opinfo` |
| `src/bridge_docs.py` | `/docs`, `/context`, `/examples` |
| `src/bridge_media.py` | `/snapshot`, `/sample`, `/chop`, `/job` |
| `src/bridge_edit.py` | Changing the project: `/create`, `/build`, `/insert`, `/wire`, `/par`, `/custompars`, `/dat`, `/flag`, `/delete`, `/run` |
| `src/bridge_schema.py` | `/routes`, `/schema` and their query specs, method detection |
| `src/bridge_setup.py` | The COMP itself: custom pars, startup DATs, ports, viewer card, prompt; `/server-info`, `/init`, `/health`, `/smoketest`, `/cache`, `/ui`, saving and exporting |
| `src/bridge_dispatch.py` | Running a request: browser gate, errors, undo, follow mode, cooldown, `/logs` |
| `src/bridge_mcp.py` | `/mcp` |
| `src/TdHttpApi.tox` | The dev tox (file paths still set). Re-saved on every project save (Save Tox With Project), or with `/save-external-tox?path=/project1/TdHttpApi` |
| `src/TdHttpApi_dashboard.html` | The `/ui` dashboard (vanilla JS, no external resources) |
| `src/TdHttpApi_README.md` | The user-facing README embedded in the tox |
| `skills/` | Agent docs embedded in the tox and served at `/docs`: `td-http-api.md` (short core), `td-http-api-reference.md` (full reference, fetched by section), `td-network-craft.md`, `td-common-mistakes.md`, `td-process-testing.md` (restarting TD, fresh-process tests; the agent writes its own launcher per platform); `td-agent-init.md` is the prompt served at `/init` |
| `scripts/release.py` | Release: bump `VERSION`, export `build/TdHttpApi-vX.Y.Z.tox`, roll the changelog, tag + `gh release` |
| `CHANGELOG.md` | Add notes under **Unreleased** as you change things |
| `docs/RELEASING.md` | The release process, local and GitHub |
| `build/` | Release output (gitignored; attached to GitHub releases) |
| `td-http-api.toe` | Dev project: `/project1/TdHttpApi` with every DAT file-synced to the files above |

## Working on the live bridge

- **Find the right port first.** Several TD apps can run a bridge at once (3031–3040). This dev project's
  bridge reports `"label": "td-http-api"` from `GET /server-info`. While haxlib is also open, haxlib usually
  has 3031 and this one 3032. Never test against another app's bridge.
- **Edits to `src/*.py` go live immediately.** Every module's DAT is file-synced, so it and whatever imports it
  reload on save, including the server you're talking through.
  - Keep each edit syntactically valid.
  - Run `python scripts/check_modules.py`.
  - A new route: write `_route_x` in the module it belongs to, then add it to the table in `td_http_api.py`.
  - Import a bridge module only at the top of a file, never inside a function (TD would resolve it from the
    caller, possibly to another bridge's copy), and never in a circle: state, then core, then features, then main
    (`check_modules.py` checks all of this).
  - New module: write `src/bridge_x.py`, call `op('/project1/TdHttpApi/bridge_setup').module._ensure_module_dats(op('/project1/TdHttpApi'))`
    through `/run` to give it a DAT, and only then import it. The DAT lands in the next slot of the
    COMP's **Modules** box; grow the box to fit it.
  - Editing `bridge_state.py` resets the activity log and background jobs; other edits don't.
- **Never push route code through `/dat`** on the synced callbacks DAT. Edit the file.
- **`/run` scripts**: write them to `tmp/` with the Write tool (shell heredocs mangle backslashes), POST with
  `curl --data-binary @tmp/x.py`, and delete them afterwards.
- **Test in a sandbox COMP** (e.g. `/project1/_agent_sandbox`, the default Sandbox Path) and delete it when done.
- **Undo rules** (learned the hard way, details in the skill):
  - Never call `ui.undo.undo()`.
  - Never open `ui.undo.startBlock(..., enable=False)` from a deferred `run()`.
  - Don't toggle `ui.undo.globalState`.
- **After changing behaviour**, update `skills/td-http-api-reference.md` (route tables and prose; the core only changes for rules every agent needs), the README, the
  TODO and `CHANGELOG.md` (Unreleased). Then re-save the dev tox so its embedded copies match.
- **Nothing machine-specific gets committed or embedded.** Anything read from the local TD install
  (the OP Snippets catalog, later the `/help` docs index) is built on first use and cached per TD
  build under `app.preferencesFolder/TdHttpApi/cache/<build>/` (`_cache_dir()`; `GET /cache`).
- **No Python threads for heavy work inside TD.** A background indexing thread deadlocked TD on
  Nov 6, 2026. Slice the work across frames with `run(..., delayFrames=1)` (see `_help_step`). If the tox gains a new
  way of writing files, add it to "What the tox writes to disk" in the skill.
- **Drop-in check**: `POST /export-release`, then `loadTox` the result into `/project1/_agent_sandbox`
  (it starts on the next free port), check `/smoketest` and `/examples` there, and destroy it.

## Checks

- `GET /smoketest` must pass.
- `python scripts/check_modules.py`: undefined names, plus the import rules for DAT modules (its docstring lists them).
- For a refactor that must not change behaviour: `python scripts/compare_routes.py record tmp/before.json`, make
  the change, record `tmp/after.json`, then `diff` the two. It covers 48 of the 54 routes, in a sandbox COMP.
- Dashboard JS: extract the `<script>` and run `node --check`. Screenshot with headless Chrome:
  `chrome --headless=new --window-size=1280,800 --virtual-time-budget=3000 --screenshot=out.png "http://127.0.0.1:<port>/ui#routes"`.
- MCP: `curl -X POST -H "Content-Type: application/json" -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' http://127.0.0.1:<port>/mcp`.
- In Git Bash, `curl -o /dev/null -w "%{size_download}"` reports 0 bytes for fine responses. Save binary
  responses to a real file to check them.

## TouchDesigner docs

Ask the running bridge: `GET /help?q=...`, `/help?op=noiseTOP&par=period`, `/help?class=OP`. It serves
TD's own offline docs for the running build (see "TouchDesigner docs: `/help`" in the skill). Query it
rather than relying on memory.

## Style

Tabs, PascalCase classes / snake_case functions, f-strings, `[td_http_api]` log prefix, comments only for a
non-obvious *why*. Errors raised to agents use `BridgeError(message, code=..., **details)`, never bare text.
