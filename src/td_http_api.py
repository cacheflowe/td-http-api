"""The td-http-api bridge: an HTTP server inside a TouchDesigner COMP, run by a Web Server DAT.
This is that DAT's Callbacks DAT. The bridge_*.py modules next to it are sibling DATs in the same
COMP; import them only at the top of a file (scripts/check_modules.py says why)."""
import base64
import glob
import html as _html
import inspect
import json
import os
import re
import shutil
import sys
import time
import traceback

import bridge_state
from bridge_core import (
	BridgeError, MethodNotAllowedError, VERSION, _CACHE_FILES, _KNOWN_OP_FLAGS, _LAYOUT_MODES,
	_add_to_response, _body_json, _bool_param, _cache_dir, _cache_root, _comp_label, _comp_par,
	_first_param, _get_current_network, _get_network_editor_pane, _header, _layout_mode, _nodes_in_comp,
	_offline_help_root, _ok_json, _ok_text, _par_help_path, _require_write_method, _resolve_op, _short,
	_snippets_loader_path, _suggest, _touched_ops,
)
from bridge_docs import (
	_context_index, _route_context, _route_docs, _route_examples, _route_examples_refresh,
	_route_examples_tsv, _snippets_cache_path, context_summary,
)
from bridge_edit import (
	_route_build, _route_bypass, _route_comment, _route_create, _route_custompars, _route_dat,
	_route_delete, _route_duplicate, _route_flag, _route_insert, _route_par, _route_pulse, _route_run,
	_route_wire,
)
from bridge_help import _route_help, _route_opinfo
from bridge_layout import (
	_auto_tidy, _new_ops_since, _op_ids, _route_annotate, _route_layout, _route_move, _route_tidy, _unstack,
)
from bridge_media import _route_chop, _route_job, _route_sample, _route_snapshot
from bridge_network import (
	_route_bounds, _route_cookstats, _route_diff, _route_errors, _route_network, _route_network_mmd,
	_route_pars, _route_parsearch, _route_project, _route_select, _route_selected,
)
from bridge_state import _LOG_EPOCH, _REQUEST_LOG, _REQUEST_LOG_MAX, _TOUCHED


# These can create ops, so _dispatch() runs the overlap guard (bridge_layout) after them.
_NEW_OP_ROUTES = {'/create', '/build', '/insert', '/duplicate', '/run'}


# ---------------------------------------------------------------------------
# Request log, readable via GET /logs
# ---------------------------------------------------------------------------

def _log_request(entry):
	bridge_state._log_seq += 1
	entry['id'] = bridge_state._log_seq
	_REQUEST_LOG.append(entry)
	del _REQUEST_LOG[:-_REQUEST_LOG_MAX]


def _request_source(request):
	"""Who made the call: 'dashboard' (this bridge's /ui page), 'mcp', 'curl', or the client name."""
	if request.get('_source'):
		return request['_source']
	client = _header(request, 'X-TD-Client')
	if client:
		return str(client)[:24]
	agent = str(_header(request, 'User-Agent') or '')
	if agent.lower().startswith('curl'):
		return 'curl'
	if 'Mozilla' in agent:
		return 'browser'
	return agent.split('/')[0][:24] or 'unknown'


def _args_summary(pars, limit=90):
	out = {}
	for k, v in (pars or {}).items():
		v = v[0] if isinstance(v, list) and v else v
		v = str(v)
		out[k] = v if len(v) <= limit else v[:limit] + '…'
	return out


def _record_call(request, response, uri, pars, elapsed_ms, meta=None, tool=None):
	"""One activity-log entry: what was called, by whom, what it changed, how it ended."""
	meta = meta or {}
	status = response.get('statusCode')
	entry = {
		'ts': time.time(),
		'time': time.strftime('%H:%M:%S'),
		'method': request.get('method'),
		'uri': uri,
		'source': _request_source(request),
		'args': _args_summary(pars),
		'dataLen': len(request.get('data') or ''),
		'statusCode': status,
		'callbackElapsedMs': round(elapsed_ms, 2),
		'requestKeys': sorted(k for k in request.keys() if not str(k).startswith('_')),
	}
	if tool:
		entry['tool'] = tool
	if meta.get('undo'):
		entry['undo'] = meta['undo']
	if meta.get('touched'):
		entry['touched'] = meta['touched']
	if status and status >= 400:
		try:
			err = json.loads(response.get('data') or '{}')
			entry['code'] = err.get('code')
			entry['error'] = str(err.get('error', ''))[:240]
			if err.get('suggestions'):
				entry['suggestions'] = [str(s) for s in err['suggestions'][:5]]
		except (ValueError, TypeError):
			entry['error'] = str(response.get('data', ''))[:240]
	_log_request(entry)
	return entry


# ---------------------------------------------------------------------------
# Route handlers - one function per URI. Each receives (request, response, pars)
# and writes statusCode / content-type / data into response. webServerDAT is
# passed only where needed (health, run).
# ---------------------------------------------------------------------------

def _route_reload(request, response, pars, **_):
	"""Hot-reload project Python modules. Uses the project's own App.ReloadModules() when it has
	one (haxlib); otherwise reloads every imported module whose file is inside the project folder.
	(This route file itself reloads on its own when its synced file changes.)"""
	app_comp = getattr(op, 'App', None)
	if app_comp is not None and hasattr(app_comp, 'ReloadModules'):
		reloaded, skipped = app_comp.ReloadModules()
		_ok_json(response, {'reloaded': reloaded, 'skipped': skipped, 'via': 'op.App.ReloadModules'})
		return
	import importlib
	root = os.path.realpath(project.folder)
	reloaded, skipped = [], []
	for name, mod in list(sys.modules.items()):
		path = getattr(mod, '__file__', None)
		if not path or not os.path.realpath(path).startswith(root):
			continue
		try:
			importlib.reload(mod)
			reloaded.append(name)
		except Exception as e:
			skipped.append(f'{name}: {type(e).__name__}: {e}')
	_ok_json(response, {'reloaded': sorted(reloaded), 'skipped': skipped, 'via': 'project modules'})


def _route_save(request, response, pars, **_):
	"""Save the current project (.toe) to disk via project.save() -- the Ctrl+S equivalent.
	Does not touch external .tox files unless 'saveExternalToxs' is set -- see /save-external-tox
	for saving one specific external-tox-backed COMP without saving the whole project."""
	_require_write_method(request, '/save')
	# Always pass an explicit path: project.save() with none can open a modal Save As dialog
	# (e.g. an untitled project), which would block TD's main thread inside this callback.
	path = _first_param(pars, 'path') or f'{project.folder}/{project.name}'
	save_external_toxs = _bool_param(pars, 'saveExternalToxs', False)
	saved = project.save(path, saveExternalToxs=save_external_toxs)
	_ok_json(response, {
		'saved': bool(saved),
		'path': path,
		'saveExternalToxs': save_external_toxs,
	})


def _route_save_external_tox(request, response, pars, **_):
	"""Save one COMP's contents out to its own referenced external .tox file via
	COMP.saveExternalTox() -- independent of /save and its 'saveExternalToxs' flag, and
	independent of whether the COMP is currently flagged dirty. Intended for authoring/maintenance
	work on a specific external-tox-backed COMP (e.g. re-exporting a packaged drop-in tool after
	a code change) without saving the whole project."""
	_require_write_method(request, '/save-external-tox')
	path = _first_param(pars, 'path')
	if not path:
		raise ValueError("missing required 'path' query parameter (a COMP referencing an external .tox)")
	comp = _resolve_op(path)
	if not comp.isCOMP:
		raise ValueError(f"'{comp.path}' is not a COMP")
	_ok_json(response, _save_comp_tox(comp, _bool_param(pars, 'recursive', False)))


def _save_comp_tox(comp, recursive=False):
	"""Save a COMP to its External .tox path; returns {path, externaltox, recursive, saved, [via, note]}."""
	externaltox = comp.par.externaltox.eval() if hasattr(comp.par, 'externaltox') else ''
	if not externaltox:
		raise ValueError(f"'{comp.path}' has no external .tox configured (externaltox is blank)")
	count = comp.saveExternalTox(recurse=recursive)
	result = {'path': comp.path, 'externaltox': externaltox, 'recursive': recursive, 'saved': count}
	enabled = getattr(comp.par, 'enableexternaltox', None)
	if not count and enabled is not None and not enabled.eval():
		# TD's saveExternalTox() skips a COMP whose "Enable External .tox" is off (it lives embedded
		# in the .toe) and returns 0. The path is set, so write the file directly.
		full = externaltox if os.path.isabs(externaltox) else os.path.join(project.folder, externaltox)
		comp.save(full, createFolders=True)
		result.update({'saved': 1, 'via': 'COMP.save',
			'note': "Enable External .tox is off on this COMP, so it's embedded in the .toe; wrote the file directly"})
	return result


def on_project_save(comp):
	"""execute_start's onProjectPostSave: with Save Tox With Project on, re-save this COMP to its
	External .tox so the tox never lags the project (Ctrl+S in the dev project)."""
	par = getattr(comp.par, 'Savetoxwithproject', None)
	if par is None or not par.eval() or not comp.par.externaltox.eval():
		return
	try:
		result = _save_comp_tox(comp)
		print(f"[td_http_api] saved {result['externaltox']} with the project")
	except Exception as e:
		print(f'[td_http_api] could not save {comp.par.externaltox.eval()} with the project: {e}')


def _route_export_release(request, response, pars, webServerDAT, **_):
	"""Save a clean drop-in copy of this bridge COMP (default build/TdHttpApi-v<VERSION>.tox): file
	syncs, the external .tox path (value and expression), the dev-only Save Tox With Project toggle
	and post-save hook, and per-session state are removed in the saved file only, then restored
	here. Used by scripts/release.py."""
	_require_write_method(request, '/export-release')
	comp = webServerDAT.parent()
	output = _first_param(pars, 'output') or f'build/TdHttpApi-v{VERSION}.tox'
	full = (output if os.path.isabs(output) else os.path.join(project.folder, output)).replace('\\', '/')
	save_tox = getattr(comp.par, 'Savetoxwithproject', None)
	save_tox = save_tox.eval() if save_tox is not None else None
	dev = _package_dir(comp) is not None
	# Before the clears below: it refreshes the agent prompt, which the clears then blank.
	setup_component(comp, dev=False)
	ext = getattr(comp.par, 'externaltox', None)
	ext_state = (ext.mode, ext.expr) if ext is not None else None
	if ext is not None and ext.expr:
		ext.expr = ''
	# (par, original value). Order matters: sync off before the file is cleared, and restored in
	# reverse so the file is set again before sync is turned back on.
	changed = []

	def clear(par, value):
		if par is not None and par.eval() != value:
			changed.append((par, par.val))
			par.val = value

	cleared = []
	for dat in comp.findChildren(type=DAT, depth=1):
		if getattr(dat.par, 'file', None) is not None and dat.par.file.eval():
			cleared.append(dat.name)
			clear(getattr(dat.par, 'syncfile', None), False)
			clear(getattr(dat.par, 'loadonstart', None), False)
			clear(dat.par.file, '')
	clear(ext, '')
	clear(getattr(comp.par, 'Activeport', None), 0)
	clear(getattr(comp.par, 'Agentprompt', None), '(server not running)')
	clear(getattr(comp.par, 'Version', None), VERSION)
	# Per-session state that would otherwise ship: the viewer image (this app's port and label) and
	# the restart-pending stamp in COMP storage.
	pending = comp.fetch('_tdapi_restart_pending', None, search=False)
	comp.unstore('_tdapi_restart_pending')
	_update_viewer(comp, 0, '')
	try:
		comp.save(full, createFolders=True)
	finally:
		if pending is not None:
			comp.store('_tdapi_restart_pending', pending)
		for par, value in reversed(changed):
			if par.name != 'Version':
				par.val = value
		if ext_state is not None and ext_state[1]:
			ext.expr = ext_state[1]
			ext.mode = ext_state[0]	# setting expr switches the mode; keep the original
		setup_component(comp, dev=dev)
		if save_tox is not None and getattr(comp.par, 'Savetoxwithproject', None) is not None:
			comp.par.Savetoxwithproject = save_tox
	_ok_json(response, {
		'output': full,
		'version': VERSION,
		'bytes': os.path.getsize(full) if os.path.isfile(full) else 0,
		'unsyncedDATs': cleared,
	})


def _route_health(request, response, pars, webServerDAT, **_):
	node_paths = _first_param(pars, 'nodes')
	stats = []
	if node_paths:
		for p in node_paths.split(','):
			p = p.strip()
			n = op(p)
			if n is not None:
				stats.append({
					'path': n.path,
					'opType': n.opType,
					'cpuCookTime': n.cpuCookTime,
					'gpuCookTime': n.gpuCookTime,
					'totalCooks': n.totalCooks,
					'cookedThisFrame': n.cookedThisFrame,
					'cookedPreviousFrame': n.cookedPreviousFrame,
				})
	_ok_json(response, {
		'cookRate': project.cookRate,
		'realTime': project.realTime,
		'webServerCpuCookTime': webServerDAT.cpuCookTime,
		'webServerTotalCooks': webServerDAT.totalCooks,
		'nodes': stats,
	})


def _route_root(request, response, pars, webServerDAT, **_):
	"""Root endpoint - greet a brand-new agent and guide it through the onboarding sequence."""
	port = webServerDAT.par.port.eval()
	onboarding = f"""# TD HTTP API - Welcome

You are connected to a live TouchDesigner project over its HTTP bridge (this server, port {port}).

## Getting Started (Recommended Order)

1. **Read the core guide (short):**
   ```
   GET http://127.0.0.1:{port}/docs?name=td-http-api
   ```
   The rules and habits that keep the project safe. For detail, fetch one section of the reference
   (`/docs?name=td-http-api-reference&toc=true` lists them, `&section=<id>` returns one). Don't fetch
   plain `/docs`: it returns every doc at once (150 KB+).

2. **Inspect the Current Network:**
   ```
   GET http://127.0.0.1:{port}/network
   ```
   Understand what nodes, wires, and references exist in the actively displayed network.

3. **Discover Available Routes:**
   ```
   GET http://127.0.0.1:{port}/routes
   ```
   See every operation this server supports with one-line summaries.

4. **Validate Your Request Schema:**
   ```
   GET http://127.0.0.1:{port}/schema
   ```
   Machine-readable contracts for every route (methods, params, examples).

## Quick Links

- **Which app is this?** `GET /server-info` (label, project, port). Several TD apps may each run a
  bridge on ports 3031-3040.
- **Short orientation prompt:** `GET /init`
- **Build many nodes at once:** `POST /build` (JSON: ops, params, connections, auto layout)
- **Parameters:** `/par` (single or JSON batch set), `/pulse`, `/parsearch`, `/custompars`, `/opinfo`
- **Edit code:** `POST /dat?mode=edit` with JSON `{{"old": "...", "new": "..."}}`
- **See output:** `/snapshot` (any op; non-TOPs return a `/job`), `/sample` (pixel stats), `/chop`
- **TouchDesigner docs:** `GET /help?q=feedback` (search), `/help?op=noiseTOP&par=period` (one
  parameter), `/help?class=OP&section=Methods/General`. TD's own offline docs for this build.
- **Official example networks:** `GET /examples?q=...` (OP Snippets) or `GET /examples.tsv`
- **Health Status:** `GET /health`
- **Request Logs:** `GET /logs`
- **Network Mermaid Diagram:** `GET /network.mmd`
- **Run Arbitrary Python:** `POST /run` (advanced; read the `/docs?name=td-http-api` core first)
- **MCP:** the same routes as `td_*` tools at `POST /mcp`

Errors are JSON `{{error, code, ...}}` and usually carry `suggestions` or `validValues`. Every change
is one named undo step for the user.

---

**Pro Tip:** Start with `/docs?name=td-http-api`, then fetch reference sections as you need them.
"""
	_ok_text(response, onboarding)


def _route_server_info(request, response, pars, webServerDAT, **_):
	"""Identify the running bridge itself: the Web Server DAT, its Callbacks DAT, and whether
	that DAT is file-synced (edit-the-file-directly) or an embedded snapshot (needs /dat pushes
	to update route code). Generalizes the "find the webserver + callbacks DAT" /run probe that
	otherwise gets rewritten by hand every time this question comes up."""
	cb = webServerDAT.par.callbacks.eval()
	comp = webServerDAT.parent()
	first = getattr(comp.par, 'Port', None)
	count = getattr(comp.par, 'Portrange', None)
	info = {
		# Identity first: agents scanning the port range use these to pick the right app.
		'label': _comp_label(comp),
		'project': project.name,
		'projectFolder': project.folder,
		'build': app.build,
		'portRange': [first.eval(), first.eval() + count.eval() - 1] if first is not None and count is not None else None,
		'webserver': webServerDAT.path,
		'port': webServerDAT.par.port.eval(),
		'active': webServerDAT.par.active.eval(),
		'callbacksDAT': cb.path if cb else None,
		'callbacksFile': (cb.par.file.eval() if cb is not None and hasattr(cb.par, 'file') else None),
		'callbacksSyncFile': (cb.par.syncfile.eval() if cb is not None and hasattr(cb.par, 'syncfile') else None),
	}
	info['version'] = VERSION
	info['layoutMode'] = _layout_mode(comp)
	info['environment'], info['warnings'] = _environment()
	_ok_json(response, info)


def _route_cache(request, response, pars, **_):
	"""The bridge's per-machine cache (OP Snippets catalog, docs index), one folder per TD build under
	the user's TD preferences folder. GET lists it; POST clear=true deletes this build's folder
	(all=true: every build). Everything in it is rebuilt from the TD install on next use."""
	root = _cache_root()
	if _bool_param(pars, 'clear', False):
		_require_write_method(request, '/cache?clear=true')
		targets = [os.path.join(root, d) for d in os.listdir(root)] if _bool_param(pars, 'all', False) and \
			os.path.isdir(root) else [_cache_dir()]
		removed = []
		for t in targets:
			t = t.replace('\\', '/')
			if os.path.isdir(t) and os.path.dirname(t) == root:	# never delete outside the cache root
				shutil.rmtree(t)
				removed.append(t)
		bridge_state._SNIPPETS = None
		state = getattr(sys, '_tdapi_help_state', None)
		if state is not None and state['status'] not in ('building', 'loading'):
			del sys._tdapi_help_state
		_ok_json(response, {'removed': removed})
		return
	builds = []
	if os.path.isdir(root):
		for d in sorted(os.listdir(root)):
			folder = os.path.join(root, d)
			if os.path.isdir(folder):
				files = [{'name': f, 'bytes': os.path.getsize(os.path.join(folder, f)), 'about': _CACHE_FILES.get(f, '')}
					for f in sorted(os.listdir(folder))]
				builds.append({'build': d, 'current': d == str(app.build), 'files': files,
					'bytes': sum(f['bytes'] for f in files)})
	_ok_json(response, {'root': root, 'currentBuild': app.build, 'builds': builds})


def _environment():
	"""(environment dict, warnings list): what this bridge relies on in the local TD install."""
	def entry(path, kind='file'):
		ok = os.path.isfile(path) if kind == 'file' else os.path.isdir(path)
		return {'path': path, 'exists': ok}

	env = {
		'os': sys.platform,
		'python': sys.version.split()[0],
		'tdVersion': app.version,
		'tdBuild': app.build,
		'samplesFolder': entry(app.samplesFolder, 'dir'),
		'opSnippets': entry(_snippets_loader_path()),
		'offlineHelp': entry(_offline_help_root(), 'dir'),
		'parameterHelp': entry(_par_help_path()),
		'cacheDir': entry(_cache_dir(), 'dir'),
	}
	warnings = []
	if not env['opSnippets']['exists']:
		warnings.append('OP Snippets not found in this TD install: /examples is unavailable')
	if not env['parameterHelp']['exists']:
		warnings.append("TDParameterHelp.json not found: /opinfo and /build can't check parameter names")
	if not env['offlineHelp']['exists']:
		warnings.append("TD's offline help isn't installed: /help (TouchDesigner docs) is unavailable")
	else:
		state = getattr(sys, '_tdapi_help_state', None)
		env['helpIndex'] = {'status': state['status'] if state and state.get('build') == app.build else 'idle',
			'cacheFile': f'{_cache_dir()}/help_index.json.gz'}
	return env, warnings


def _route_init(request, response, pars, webServerDAT, **_):
	"""The agent-init prompt (the bridge COMP's prompt_agent_init DAT) with this instance's port
	filled in, so the one-line Agent Prompt par can stay short."""
	_ok_text(response, init_prompt_text(webServerDAT.parent(), webServerDAT.par.port.eval()))


def _route_smoketest(request, response, pars, webServerDAT, **_):
	"""Run a lightweight functionality smoketest for this running server instance.

	Default mode is read-only and non-destructive. Optional `writeTest=true` performs a
	create/destroy probe and therefore requires POST/PUT.
	"""
	write_test = _bool_param(pars, 'writeTest', False)
	if write_test:
		_require_write_method(request, '/smoketest?writeTest=true')
	checks = []

	def record(name, ok, detail):
		checks.append({'name': name, 'ok': bool(ok), 'detail': detail})

	# Route registration sanity for critical endpoints.
	required_routes = (
		'/network', '/errors', '/docs', '/routes', '/schema',
		'/examples', '/examples.tsv', '/examples-refresh', '/flag', '/par',
	)
	missing = [r for r in required_routes if r not in _ROUTES]
	record('routes_registered', len(missing) == 0, {'missing': missing})

	# Embedded docs presence (drop-in tox should include these).
	parent = webServerDAT.parent()
	doc_nodes = [n.name for n in _nodes_in_comp(parent) if n.isDAT and n.name.startswith('docs_')]
	record('embedded_docs_present', len(doc_nodes) >= 1, {'docs': sorted(doc_nodes)})

	# OP Snippets catalog: already cached for this TD build, or buildable from the install.
	cache = _snippets_cache_path()
	record('examples_catalog', os.path.isfile(cache) or os.path.isfile(_snippets_loader_path()), {
		'cached': os.path.isfile(cache),
		'cacheFile': cache,
		'loader': _snippets_loader_path(),
	})

	# TouchDesigner docs (/help) available from this install's offline help.
	help_root = _offline_help_root()
	record('help_docs', os.path.isdir(help_root), {'root': help_root})

	# Schema coverage sanity for critical documented routes.
	missing_schema = [r for r in ('/examples', '/examples.tsv', '/examples-refresh') if r not in _SCHEMA_OVERRIDES]
	record('schema_overrides_present', len(missing_schema) == 0, {'missing': missing_schema})

	# Basic runtime state sanity.
	record('runtime_state', project.realTime and project.cookRate > 0, {
		'realTime': project.realTime,
		'cookRate': project.cookRate,
	})

	# Optional write probe (create then destroy a temp node in the current network).
	if write_test:
		probe_name = '_smoketest_probe_null'
		probe_path = None
		try:
			comp = _get_current_network()
			probe = comp.op(probe_name)
			if probe is not None:
				probe.destroy()
			created = comp.create('nullCOMP', probe_name)
			probe_path = created.path
			created.destroy()
			record('write_probe_create_destroy', True, {'path': probe_path})
		except Exception as e:
			record('write_probe_create_destroy', False, {'path': probe_path, 'error': str(e)})

	passed = all(c['ok'] for c in checks)
	_ok_json(response, {
		'passed': passed,
		'checkCount': len(checks),
		'writeTest': write_test,
		'checks': checks,
	})


def _infer_methods(uri, fn, _seen=None):
	"""Best-effort HTTP method(s) for a route, derived from the handler's compiled bytecode rather
	than a hand-maintained table that can drift (or inspect.getsource(), which isn't reliable here --
	TD's DAT-based module loading doesn't expose normal readable source, so every write route came
	back misclassified as GET-only until this switched to co_names/co_consts). Every write-only route
	in this file gates on the shared _require_write_method() helper (POST/PUT); /par and /dat are
	dual-mode (GET always works, POST/PUT optionally, checked inline against the literal 'POST'
	rather than via that helper, which usually ends up folded into a tuple constant rather than a
	bare top-level one -- hence the nested-tuple flattening below); /delete checks its own method
	inline too (POST/DELETE). A route like /bypass that simply delegates to another route's handler
	(_route_flag) has no write-gate of its own to find, so this recurses one level into any other
	known handler referenced by name, with a visited-set guard against cycles."""
	if uri == '/delete':
		return ['POST', 'DELETE']
	if uri == '/smoketest':
		return ['GET', 'POST', 'PUT']
	if '_require_write_method' in fn.__code__.co_names:
		return ['POST', 'PUT']
	flat_consts = set()
	for c in fn.__code__.co_consts:
		if isinstance(c, tuple):
			flat_consts.update(c)
		else:
			flat_consts.add(c)
	if 'POST' in flat_consts:
		return ['GET', 'POST', 'PUT']
	_seen = _seen or set()
	_seen.add(fn)
	for name in fn.__code__.co_names:
		if name.startswith('_route_') and name in globals():
			callee = globals()[name]
			if callable(callee) and callee not in _seen:
				callee_methods = _infer_methods(uri, callee, _seen)
				if callee_methods != ['GET']:
					return callee_methods
	return ['GET']


def _route_routes(request, response, pars, **_):
	"""Live, code-derived API reference: every currently-registered route, its HTTP method(s),
	and a one-line summary pulled from its handler's docstring. Generated straight from _ROUTES
	and the running handlers at request time, so it always matches this exact server instance --
	unlike the prose in /docs, which documents intent and can drift from the code over time."""
	entries = []
	for uri, fn in sorted(_ROUTES.items()):
		doc = inspect.getdoc(fn)
		summary = doc.splitlines()[0] if doc else ''
		entries.append({'uri': uri, 'methods': _infer_methods(uri, fn), 'summary': summary})
	_ok_json(response, entries)


_SCHEMA_OVERRIDES = {
	'/flag': {
		'query': {
			'name': {
				'type': 'string',
				'required': True,
				'enum': sorted(_KNOWN_OP_FLAGS),
			},
			'value': {
				'type': 'boolean',
				'required': False,
				'default': True,
			},
			'path': {'type': 'string', 'required': False},
			'paths': {'type': 'csv<string>', 'required': False},
			'family': {'type': 'string', 'required': False},
			'recursive': {'type': 'boolean', 'required': False, 'default': False},
		},
		'response': {'type': 'array<object>', 'shape': {'path': 'string', '<flagName>': 'boolean'}},
		'examples': [
			{
				'method': 'POST',
				'query': 'path=/project1/TESTING&family=TOP&name=bypass&value=true',
				'description': 'Bypass all TOPs in a network root.',
			},
		],
	},
	'/par': {
		'query': {
			'path': {'type': 'string', 'required': True},
			'par': {'type': 'string', 'required': True},
			'value': {'type': 'string', 'required': False},
			'expr': {'type': 'string', 'required': False},
			'reset': {'type': 'boolean', 'required': False},
			'unbind': {'type': 'boolean', 'required': False},
			'paths': {'type': 'csv<string>', 'required': False},
			'pars': {'type': 'csv<string>', 'required': False},
			'includeMenus': {'type': 'boolean', 'required': False},
		},
		'rules': [
			"GET reads parameter state; batch read with paths=a,b&pars=t*,file.",
			"POST/PUT need 'value', 'expr', 'reset=true' or 'unbind=true' -- or a JSON batch body "
			"{\"set\": {\"<path>\": {\"<par>\": value | [tuplet] | {\"expr\"|\"bindExpr\"|\"reset\"|\"unbind\"|\"pulse\"}}}}.",
			"Strict menus accept a name, a label or an index; anything else returns invalid_menu_value with validValues.",
		],
		'response': {'type': 'object', 'shape': {'name': 'string', 'mode': 'string', 'value': 'any'}},
		'examples': [
			{
				'method': 'POST',
				'query': 'path=/project1/geo1&par=tx&value=1.5',
				'description': 'Set a numeric parameter value.',
			},
		],
	},
	'/dat': {
		'query': {
			'path': {'type': 'string', 'required': True},
			'mode': {'type': 'string', 'required': False, 'enum': ['replace', 'edit', 'rows', 'file']},
			'format': {'type': 'string', 'required': False, 'enum': ['json', 'raw']},
			'offset': {'type': 'integer', 'required': False},
			'limit': {'type': 'integer', 'required': False},
		},
		'rules': [
			"GET returns JSON (format=raw for bare text/CSV).",
			"POST mode=replace: body is the new content. mode=edit: JSON {old, new, replaceAll}. "
			"mode=rows: JSON {rows: [[...]]}. mode=file: JSON {file, text?}.",
		],
		'response': {'type': 'object'},
	},
	'/snapshot': {
		'query': {
			'path': {'type': 'string', 'required': True},
			'size': {'type': 'integer', 'required': False},
			'format': {'type': 'string', 'required': False, 'default': '.png'},
			'frames': {'type': 'integer', 'required': False},
			'interval': {'type': 'integer', 'required': False, 'default': 5},
			'delay': {'type': 'integer', 'required': False},
		},
		'rules': ["TOPs return image bytes now; other families (or frames/delay) return {jobId}: fetch /job?id=...&frame=0."],
		'response': {'type': 'image | object'},
	},
	'/sample': {
		'query': {
			'path': {'type': 'string', 'required': True},
			'grid': {'type': 'integer', 'required': False},
			'u': {'type': 'number', 'required': False},
			'v': {'type': 'number', 'required': False},
		},
		'response': {'type': 'object', 'shape': {'width': 'integer', 'height': 'integer', 'stats': 'object', 'grid': 'array'}},
	},
	'/job': {
		'query': {'id': {'type': 'string', 'required': True}, 'frame': {'type': 'integer', 'required': False}},
		'response': {'type': 'object | image'},
	},
	'/pulse': {
		'query': {'path': {'type': 'string', 'required': True}, 'par': {'type': 'string', 'required': True}},
		'response': {'type': 'object', 'shape': {'path': 'string', 'par': 'string', 'pulsed': 'boolean'}},
	},
	'/parsearch': {
		'query': {
			'path': {'type': 'string', 'required': False},
			'name': {'type': 'string', 'required': False},
			'value': {'type': 'string', 'required': False},
			'expr': {'type': 'string', 'required': False},
			'recursive': {'type': 'boolean', 'required': False, 'default': True},
			'limit': {'type': 'integer', 'required': False, 'default': 100},
		},
		'response': {'type': 'object', 'shape': {'root': 'string', 'count': 'integer', 'truncated': 'boolean', 'matches': 'array<object>'}},
	},
	'/context': {
		'query': {
			'name': {'type': 'string', 'required': False},
			'path': {'type': 'string', 'required': False},
			'refresh': {'type': 'boolean', 'required': False, 'default': False},
		},
		'rules': ['No args: index of the project\'s agent docs (files + README DATs). name= or path= returns one doc as text.',
			'Searches the project folder up to its repo root: known harness locations, then folders named skills/rules/prompts/agents.'],
		'response': {'type': 'object', 'shape': {'projectFolder': 'string', 'roots': 'array', 'docs': 'array', 'dats': 'array'}},
	},
	'/tidy': {
		'query': {
			'force': {'type': 'boolean', 'required': False, 'default': False},
			'parent': {'type': 'string', 'required': False},
			'paths': {'type': 'csv<string>', 'required': False},
			'dryRun': {'type': 'boolean', 'required': False, 'default': False},
			'gapX': {'type': 'number', 'required': False, 'default': 60},
			'gapY': {'type': 'number', 'required': False, 'default': 30},
			'satelliteColumns': {'type': 'integer', 'required': False, 'default': 3},
			'straighten': {'type': 'boolean', 'required': False, 'default': True},
			'gridLoose': {'type': 'boolean', 'required': False, 'default': True},
			'annotations': {'type': 'boolean', 'required': False, 'default': True},
			'home': {'type': 'boolean', 'required': False, 'default': False},
			'nodes': {'type': 'boolean', 'required': False, 'default': False},
		},
		'rules': ['nodes=true lists every moved op with its position (otherwise only when 12 or fewer moved).',
			'Without paths, lays out every op in parent (default: the open network) except the bridge COMP.',
			'With paths, lays out only those ops (and their satellites), anchored where they were; check overlaps[].',
			'Satellites = docked ops plus unwired DATs and MATs tied to exactly one op by an OP parameter or op() expression (a material sits under its geometry).',
			'A Render TOP, the geometry it renders and its camera and lights are laid out as one scene: geometry left, then camera and lights, then the Render TOP (renderRigs[]).'],
		'response': {'type': 'object', 'shape': {'parent': 'string', 'scope': 'string', 'ops': 'integer',
			'groups': 'integer', 'loose': 'integer', 'crossings': 'object', 'satellites': 'object',
			'moved': 'integer', 'nodes': 'array', 'overlaps': 'array'}},
		'examples': [
			{'method': 'POST', 'query': 'parent=/project1/scene', 'description': 'Tidy a whole network.'},
			{'method': 'GET', 'query': 'parent=/project1/scene&dryRun=true', 'description': 'Preview the plan.'},
		],
	},
	'/build': {
		'query': {},
		'rules': ["POST a JSON body: {parent, ops: [{name, type, params, x?, y?}], connections: [{from, to, input?}], "
			"autoLayout?, origin?, annotate?}. Safe to retry: same-name/same-type ops are reused."],
		'response': {'type': 'object', 'shape': {'created': 'array', 'reused': 'array', 'failed': 'array',
			'paramErrors': 'array', 'wired': 'array', 'failedWires': 'array', 'ok': 'boolean'}},
	},
	'/chop': {
		'query': {
			'path': {'type': 'string', 'required': True},
			'samples': {'type': 'integer', 'required': False, 'default': 100},
			'record': {'type': 'number', 'required': False},
			'prePulse': {'type': 'string', 'required': False},
		},
		'response': {'type': 'object'},
	},
	'/wire': {
		'query': {
			'path': {'type': 'string', 'required': True},
			'inputs': {'type': 'csv<string>', 'required': False, 'default': ''},
		},
		'response': {'type': 'object', 'shape': {'path': 'string', 'inputs': 'array<string|null>'}},
		'examples': [
			{
				'method': 'POST',
				'query': 'path=/project1/level1&inputs=/project1/noise1',
				'description': 'Connect one input to a TOP.',
			},
		],
	},
	'/insert': {
		'query': {
			'target': {'type': 'string', 'required': True},
			'opType': {'type': 'string', 'required': True},
			'name': {'type': 'string', 'required': False},
			'inputIndex': {'type': 'integer', 'required': False, 'default': 0},
			'viewer': {'type': 'boolean', 'required': False, 'default': True},
		},
		'response': {'type': 'object', 'shape': {'inserted': 'object', 'target': 'object'}},
		'examples': [
			{
				'method': 'POST',
				'query': 'target=/project1/null1&opType=noiseCHOP&name=noise_offset1',
				'description': 'Insert an operator upstream of target input 0.',
			},
		],
	},
	'/examples': {
		'query': {
			'q': {'type': 'string', 'required': False},
			'offset': {'type': 'integer', 'required': False, 'default': 0},
			'limit': {'type': 'integer', 'required': False, 'default': 50, 'min': 1, 'max': 500},
		},
		'response': {
			'type': 'object',
			'shape': {
				'source': 'string (memory | cache | built)',
				'cacheFile': 'string',
				'tdBuild': 'string',
				'columns': 'array<string>',
				'total': 'integer',
				'offset': 'integer',
				'limit': 'integer',
				'returned': 'integer',
				'rows': 'array<object>',
			},
		},
		'examples': [
			{
				'method': 'GET',
				'query': 'q=feedback&limit=10',
				'description': 'Search the OP Snippets catalog for feedback-related examples.',
			},
		],
	},
	'/examples.tsv': {
		'query': {
			'q': {'type': 'string', 'required': False},
		},
		'response': {
			'type': 'text/tab-separated-values',
			'shape': 'header row + tab-delimited data rows',
		},
		'examples': [
			{
				'method': 'GET',
				'query': 'q=feedback',
				'description': 'Export only matching rows as TSV.',
			},
		],
	},
	'/examples-refresh': {
		'query': {
			'q': {'type': 'string', 'required': False},
			'output': {'type': 'string', 'required': False, 'description': 'Also write a TSV copy here'},
		},
		'response': {
			'type': 'object',
			'shape': {'cacheFile': 'string', 'tdBuild': 'string', 'rows': 'integer', 'columns': 'integer',
				'output': 'string (only with output=)'},
		},
		'examples': [
			{
				'method': 'POST',
				'query': '',
				'description': 'Rebuild the catalog from this TD install.',
			},
		],
	},
	'/help': {
		'query': {
			'q': {'type': 'string', 'required': False, 'description': 'Search the docs (full text once the index is built)'},
			'page': {'type': 'string', 'required': False, 'description': 'Page to read: Noise_TOP, noiseTOP, "Noise TOP", OP_Class'},
			'op': {'type': 'string', 'required': False, 'description': 'Same as page, by operator type (noiseTOP)'},
			'class': {'type': 'string', 'required': False, 'description': 'Python class page (OP, td.Par, CHOP)'},
			'section': {'type': 'string', 'required': False, 'description': 'With page: a section and its subsections (substring ok, e.g. Parameters), or Parent/Child for one nested heading (Methods/General)'},
			'par': {'type': 'string', 'required': False, 'description': "With page: one parameter's entry (e.g. period)"},
			'full': {'type': 'boolean', 'required': False, 'default': False},
			'limit': {'type': 'integer', 'required': False, 'default': 10, 'min': 1, 'max': 50},
			'reindex': {'type': 'boolean', 'required': False, 'default': False, 'description': 'POST: rebuild the search index'},
		},
		'response': {
			'type': 'object',
			'shape': 'search: {query, results: [{page, title, section, score, snippet}], index}; '
				'page: {page, title, url, sections: [{heading, level, chars}], summary | text}',
		},
		'examples': [
			{'method': 'GET', 'query': 'q=feedback loop', 'description': 'Search the docs.'},
			{'method': 'GET', 'query': 'op=noiseTOP&par=period', 'description': "One parameter's documentation."},
			{'method': 'GET', 'query': 'class=OP&section=Methods/General', 'description': 'Part of a Python class page.'},
		],
	},
	'/smoketest': {
		'query': {
			'writeTest': {'type': 'boolean', 'required': False, 'default': False},
		},
		'rules': [
			"Default mode is read-only.",
			"If writeTest=true, request must use POST/PUT and performs a create/destroy probe.",
		],
		'response': {
			'type': 'object',
			'shape': {'passed': 'boolean', 'checkCount': 'integer', 'writeTest': 'boolean', 'checks': 'array<object>'},
		},
		'examples': [
			{'method': 'GET', 'query': '', 'description': 'Read-only pre-commit smoketest.'},
			{'method': 'POST', 'query': 'writeTest=true', 'description': 'Include write create/destroy probe.'},
		],
	},
}


def _route_schema(request, response, pars, webServerDAT, **_):
	"""Machine-readable API contract for this running server instance: route methods, one-line
	summaries, and (for selected high-risk write routes) explicit query param specs + examples.
	Designed for agent self-configuration and preflight validation so calls are correct on first try."""
	route_filter = _first_param(pars, 'route')
	include_examples = _bool_param(pars, 'examples', True)
	# No route and no examples flag: a compact index (summary + query par names per route).
	# route=/x gives that route's full spec; examples=true|false gives every route's.
	compact = not route_filter and _first_param(pars, 'examples') is None
	routes = {}
	for uri, fn in sorted(_ROUTES.items()):
		if route_filter and uri != route_filter:
			continue
		doc = inspect.getdoc(fn)
		summary = doc.splitlines()[0] if doc else ''
		if compact:
			override = _SCHEMA_OVERRIDES.get(uri) or {}
			routes[uri] = {'methods': _infer_methods(uri, fn), 'summary': _short(summary, 100),
				**({'query': sorted(override['query'])} if override.get('query') else {})}
			continue
		entry = {
			'methods': _infer_methods(uri, fn),
			'summary': summary,
			'request': {
				'query': {},
				'body': {'type': 'string', 'required': False},
			},
			'response': {'type': 'varies-by-route'},
		}
		override = _SCHEMA_OVERRIDES.get(uri)
		if override:
			entry['request']['query'] = dict(override.get('query', {}))
			entry['response'] = dict(override.get('response', entry['response']))
			if 'rules' in override:
				entry['rules'] = list(override['rules'])
			if include_examples and 'examples' in override:
				entry['examples'] = list(override['examples'])
		routes[uri] = entry
	if route_filter and not routes:
		raise ValueError(f"unknown route '{route_filter}'. try {_KNOWN_ROUTES}")
	_ok_json(response, {
		'version': '1.0.0',
		'generatedAt': time.time(),
		'server': {
			'webserver': webServerDAT.path,
			'port': webServerDAT.par.port.eval(),
		},
		'capabilities': {
			'discovery': ['/', '/docs', '/routes', '/schema'],
			'routeFilterQuery': 'route=/wire',
			'includeExamplesQuery': 'examples=true|false',
		},
		**({'note': 'Compact index. /schema?route=/tidy gives one route\'s full spec (params, rules, examples); '
			'/schema?examples=true gives every route\'s.'} if compact else {}),
		'routes': routes,
	})


# Structural writes that Layout Mode 'auto' follows with a tidy of the touched network.
_AUTO_TIDY_ROUTES = {'/create', '/build', '/insert', '/duplicate', '/wire'}


def _route_logs(request, response, pars, **_):
	"""Recent calls, oldest first: ?limit=50. since=<id> returns only newer entries;
	format=feed wraps them as {epoch, entries} (epoch changes when the module reloads)."""
	limit = int(_first_param(pars, 'limit', '50'))
	since = _first_param(pars, 'since')
	entries = [e for e in _REQUEST_LOG if since is None or e.get('id', 0) > int(since)]
	entries = entries[-limit:]
	if _first_param(pars, 'format') == 'feed':
		_ok_json(response, {'epoch': _LOG_EPOCH, 'entries': entries})
	else:
		_ok_json(response, entries)


# Dispatch table - maps URI → handler function.
_ROUTES = {
	'/network':              _route_network,
	'/network.mmd':          _route_network_mmd,
	'/selected':             _route_selected,
	'/select':               _route_select,
	'/insert':               _route_insert,
	'/reload':               _route_reload,
	'/save':                 _route_save,
	'/save-external-tox':    _route_save_external_tox,
	'/export-release':       _route_export_release,
	'/health':               _route_health,
	'/server-info':          _route_server_info,
	'/project':              _route_project,
	'/init':                 _route_init,
	'/docs':                 _route_docs,
	'/examples':             _route_examples,
	'/examples.tsv':         _route_examples_tsv,
	'/examples-refresh':     _route_examples_refresh,
	'/help':                 _route_help,
	'/cache':                _route_cache,
	'/smoketest':            _route_smoketest,
	'/routes':               _route_routes,
	'/schema':               _route_schema,
	'/cookstats':            _route_cookstats,
	'/snapshot':             _route_snapshot,
	'/chop':                 _route_chop,
	'/dat':                  _route_dat,
	'/par':                  _route_par,
	'/pulse':                _route_pulse,
	'/build':                _route_build,
	'/sample':               _route_sample,
	'/job':                  _route_job,
	'/parsearch':            _route_parsearch,
	'/custompars':           _route_custompars,
	'/pars':                 _route_pars,
	'/opinfo':               _route_opinfo,
	'/create':               _route_create,
	'/wire':                 _route_wire,
	'/duplicate':            _route_duplicate,
	'/comment':              _route_comment,
	'/bypass':               _route_bypass,
	'/flag':                 _route_flag,
	'/annotate':             _route_annotate,
	'/move':                 _route_move,
	'/layout':               _route_layout,
	'/tidy':                 _route_tidy,
	'/context':              _route_context,
	'/delete':               _route_delete,
	'/bounds':               _route_bounds,
	'/errors':               _route_errors,
	'/logs':                 _route_logs,
	'/run':                  _route_run,
	'/diff':                 _route_diff,
}

_KNOWN_ROUTES = ', '.join(sorted(_ROUTES))


# ---------------------------------------------------------------------------
# Component setup: port selection, label, viewer text, agent prompt
# ---------------------------------------------------------------------------
# Several TD apps can each run a bridge: every one starts at its Port par and takes the first
# free port within Port Range, so a second app opening the same .tox lands on 3032, and so on.
# Agents find them by scanning that range with /server-info (see /init).

DEFAULT_PORT = 3031
DEFAULT_PORT_RANGE = 10


def _port_free(port):
	"""True if nothing on this machine is listening on `port` (exclusive bind test)."""
	import socket
	s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
	try:
		if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):	# Windows: also fail if another socket shares the port
			s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
		s.bind(('127.0.0.1', port))
		return True
	except OSError:
		return False
	finally:
		s.close()


def _callbacks_dat(comp):
	"""The DAT holding this route code, whatever it's named: the Web Server DAT's Callbacks DAT
	(named td_http_api in current toxes, callbacks in older ones)."""
	ws = comp.op('webserver')
	dat = ws.par.callbacks.eval() if ws is not None else None
	return dat or comp.op('td_http_api') or comp.op('callbacks')


def _package_dir(comp):
	"""Project-relative folder of this bridge's source files, read from the callbacks DAT's own
	synced file ('src/td_http_api.py' -> 'src'). None for an embedded copy with no files."""
	cb = _callbacks_dat(comp)
	if cb is None or not getattr(cb.par, 'syncfile', None) or not cb.par.syncfile.eval():
		return None
	f = (cb.par.file.eval() or '').replace('\\', '/')
	return os.path.dirname(f) if f else None


def agent_prompt(port, label):
	"""One-line prompt to paste into an agent: points it at this bridge and its /init guide."""
	return (f"We're working on a live TouchDesigner project ('{label}') through the td-http-api bridge at "
		f"http://127.0.0.1:{port}. Start by fetching http://127.0.0.1:{port}/init and following it.")


# Tooltip text for every custom par on the bridge COMP (hover a par's name in TD to see it).
# setup_component() applies it, so edit it here.
PAR_HELP = {
	# TdHttpApi page
	'Label': ('A name for this TD app, shown in the COMP viewer and to agents (/server-info). Set it when '
		'several TD apps run the bridge at once, so you can tell your agent which one to use. '
		'Blank = the project file name.'),
	'Port': ('The first port the bridge tries (default 3031). If another app already uses it, the bridge '
		'takes the next free one. The port it actually got is shown in Active Port and in the viewer.'),
	'Portrange': 'How many ports to try, starting at Port (default 10, so ports 3031-3040).',
	'Restart': ('Stop the bridge and start it again on the first free port. Use it if the viewer says '
		'"stopped" or agents can\'t connect.'),
	'Activeport': ('Read-only. The port the bridge is listening on right now (0 = not running). Agents connect '
		'to http://127.0.0.1:<this port>.'),
	'Agentprompt': ('Read-only. A one-line message to paste into your coding agent (Claude Code, Codex, ...). '
		'It points the agent at this app\'s /init page, which explains how to work with the bridge. '
		'Copy Prompt copies the longer full version.'),
	'Copyprompt': ('Copy the full agent start-up prompt, with this app\'s port filled in, to the clipboard. '
		'Paste it as the first message to your coding agent.'),
	'Opendashboard': ('Open the bridge\'s web dashboard in your browser: a live feed of what agents are doing '
		'and what they changed, how the bridge works, and every route with a Try button.'),
	'Printlogs': ('Print one line to the Textport for every request an agent makes (route, status, time '
		'taken). For debugging; the dashboard shows the same activity.'),
	'Savetoxwithproject': ('When on, saving the project also saves this COMP to its External .tox file. For '
		'developing the bridge itself; leave it off otherwise. Release toxes have it off.'),
	'Version': 'Read-only. Which td-http-api release this COMP is.',
	# Agent page
	'Followflash': ('Briefly tint each node an agent changes (amber), then restore its color, so you can see '
		'what it touched. Not recorded in undo.'),
	'Flashtime': 'How long the Flash Changed Nodes tint lasts, in seconds.',
	'Followpan': ('Also move the network editor to the first node an agent changes. Off by default because '
		'it takes over your view.'),
	'Slowthreshold': ('Protects TD from being overloaded: after a request that took longer than this many '
		'seconds, the bridge refuses new requests for Cooldown seconds and tells the agent to retry '
		'later. 0 = off.'),
	'Cooldown': 'How many seconds the bridge refuses new requests after a slow one (see Slow Call Threshold).',
	'Confirmdelete': ('Ask you before an agent deletes operators. A dialog offers Delete, Bypass instead, or '
		'Keep, and the agent is told what you chose. Deletes inside Sandbox Path never ask.'),
	'Layoutmode': ("How agents treat this project's network layout. Agent Tidies: agents run /tidy after "
		'they edit a network. Auto Tidy After Edits: the bridge tidies every network an agent creates or '
		'wires ops in, in the same undo step. Keep My Layout: /tidy and /layout refuse unless you ask.'),
	'Sandboxpath': ('A COMP where agents can delete freely (tests, scratch builds), even with Confirm Agent '
		'Deletes on.'),
}


def _child_or_create(comp, op_type, name, x, y):
	"""comp's child `name`, created at (x, y) if missing. An existing node keeps its position: this
	runs on every export and restart, and must never rearrange the developer's layout."""
	node = comp.op(name)
	if node is None:
		node = comp.create(op_type, name)
		node.nodeX, node.nodeY = x, y
	return node


def _ensure_module_dats(comp):
	"""Give every src/bridge_*.py a file-synced Text DAT in the bridge COMP, which is what makes it
	importable. After adding a module file, run this before anything imports it. Does nothing in a
	packaged tox, where the modules are embedded."""
	pkg = _package_dir(comp)
	if pkg is None:
		return
	for path in sorted(glob.glob(os.path.join(project.folder, pkg, 'bridge_*.py'))):
		name = os.path.splitext(os.path.basename(path))[0]
		if comp.op(name) is not None:
			continue
		slot = len(comp.findChildren(name='bridge_*', type=textDAT, depth=1))
		dat = _child_or_create(comp, textDAT, name, -500 + 150 * (slot % 2), 125 - 125 * (slot // 2))
		dat.par.language = 'python'
		dat.par.file = (f'{pkg}/' if pkg else '') + os.path.basename(path)
		dat.par.syncfile = True


def setup_component(comp, dev=None):
	"""Create (or update) the bridge COMP's custom pars and its startup DATs. Idempotent.
	dev: include Save Tox With Project and its post-save hook, which only make sense while developing
	the bridge. Defaults to whether the route code is file-synced; /export-release passes False."""
	if dev is None:
		dev = _package_dir(comp) is not None
	page =next((p for p in comp.customPages if p.name == 'TdHttpApi'), None) or comp.appendCustomPage('TdHttpApi')

	def ensure(name, make, value=None):
		par = getattr(comp.par, name, None)
		if par is not None:
			return par
		par = make()[0]
		if value is not None:
			par.val = value	# before any clamp settings, which would pin a fresh 0 to the minimum
		return par

	p = ensure('Label', lambda: page.appendStr('Label', label='App Label'))
	p = ensure('Port', lambda: page.appendInt('Port', label='Port'), DEFAULT_PORT)
	p.default = DEFAULT_PORT
	p.normMin, p.normMax = 1024, 65535
	p.clampMin = p.clampMax = True
	p.min, p.max = 1024, 65535
	p = ensure('Portrange', lambda: page.appendInt('Portrange', label='Port Range'), DEFAULT_PORT_RANGE)
	p.default = DEFAULT_PORT_RANGE
	p.normMin, p.normMax = 1, 50
	p.clampMin = True
	p.min = 1
	p = ensure('Restart', lambda: page.appendPulse('Restart', label='Restart Server'))
	p = ensure('Activeport', lambda: page.appendInt('Activeport', label='Active Port'))
	p.readOnly = True
	p = ensure('Agentprompt', lambda: page.appendStr('Agentprompt', label='Agent Prompt'))
	p.readOnly = True
	p = ensure('Copyprompt', lambda: page.appendPulse('Copyprompt', label='Copy Prompt'))
	p = ensure('Opendashboard', lambda: page.appendPulse('Opendashboard', label='Open Dashboard'))
	old = getattr(comp.par, 'Exportagentkit', None)	# Export Agent Kit pulse, removed Nov 2026
	if old is not None:
		old.destroy()
	ensure('Printlogs', lambda: page.appendToggle('Printlogs', label='Print Logs'), False)
	if dev:
		ensure('Savetoxwithproject', lambda: page.appendToggle('Savetoxwithproject', label='Save Tox With Project'))
	elif getattr(comp.par, 'Savetoxwithproject', None) is not None:
		comp.par.Savetoxwithproject.destroy()
	p = ensure('Version', lambda: page.appendStr('Version', label='Version'))
	p.readOnly = True
	page.sort(*[n for n in ('Label', 'Port', 'Portrange', 'Restart', 'Activeport', 'Agentprompt', 'Copyprompt',
		'Opendashboard', 'Printlogs', 'Savetoxwithproject', 'Version') if getattr(comp.par, n, None) is not None])

	html = _child_or_create(comp, textDAT, 'dashboard_html', 300, -300)
	# While developing, the page is file-synced next to the route code (the saved .tox embeds the
	# text). Never override a file the developer already set; an embedded copy with no synced
	# route file keeps its embedded page.
	pkg = _package_dir(comp)
	if not html.par.file.eval() and pkg is not None:
		html.par.file = (f'{pkg}/' if pkg else '') + 'TdHttpApi_dashboard.html'
		html.par.syncfile = True

	old_follow = next((p for p in comp.customPages if p.name == 'Follow'), None)	# pre-release page name
	if old_follow is not None:
		old_follow.destroy()
	follow = next((p for p in comp.customPages if p.name == 'Agent'), None) or comp.appendCustomPage('Agent')
	p = ensure('Followflash', lambda: follow.appendToggle('Followflash', label='Flash Changed Nodes'), True)
	p.default = True
	p = ensure('Flashtime', lambda: follow.appendFloat('Flashtime', label='Flash Time (s)'), 0.8)
	p.default = 0.8
	p.normMin, p.normMax = 0.1, 3.0
	p.clampMin = True
	p.min = 0.1
	p = ensure('Followpan', lambda: follow.appendToggle('Followpan', label='Pan To Changes'), False)
	p = ensure('Slowthreshold', lambda: follow.appendFloat('Slowthreshold', label='Slow Call Threshold (s)'), 5.0)
	p.default = 5.0
	p.normMin, p.normMax = 0.0, 20.0
	p = ensure('Cooldown', lambda: follow.appendFloat('Cooldown', label='Cooldown (s)'), 1.0)
	p.default = 1.0
	p.normMin, p.normMax = 0.0, 10.0
	p = ensure('Confirmdelete', lambda: follow.appendToggle('Confirmdelete', label='Confirm Agent Deletes'), False)
	p = ensure('Sandboxpath', lambda: follow.appendStr('Sandboxpath', label='Sandbox Path'), '/project1/_agent_sandbox')
	p.default = '/project1/_agent_sandbox'
	p = ensure('Layoutmode', lambda: follow.appendMenu('Layoutmode', label='Layout Mode'))
	p.menuNames = list(_LAYOUT_MODES)
	p.menuLabels = ['Agent Tidies', 'Auto Tidy After Edits', 'Keep My Layout']
	p.default = 'agent'

	_ensure_module_dats(comp)

	# The startup DATs call into this module by the route-code DAT's actual name.
	cb = _callbacks_dat(comp)
	mod = f"op('{cb.name if cb is not None else 'td_http_api'}').module"
	start = _child_or_create(comp, executeDAT, 'execute_start', -150, 0)
	start.text = (
		"# Pick a free port and start the bridge -- see td_http_api.py start_server()\n"
		f"def onStart():\n\t{mod}.start_server(parent())\n\n"
		f"def onCreate():\n\t{mod}.start_server(parent())\n"
	)
	if dev:
		start.text += (
			"\n# Save Tox With Project: re-save this COMP's external .tox after every project save\n"
			f"def onProjectPostSave():\n\t{mod}.on_project_save(parent())\n"
		)
	start.par.start = True
	start.par.create = True
	if getattr(start.par, 'projectpostsave', None) is not None:	# builds before project save callbacks lack it
		start.par.projectpostsave = dev
	pe = _child_or_create(comp, parameterexecuteDAT, 'parexec_server', -150, -100)
	pe.text = (
		"# Port changes restart the bridge; Label only updates the viewer/prompt\n"
		"def onValueChange(par, prev):\n"
		f"\tm = {mod}\n"
		"\tif par.name == 'Label':\n\t\tm.refresh_labels(parent())\n"
		"\telse:\n\t\tm.start_server(parent())\n\n"
		"def onPulse(par):\n"
		f"\tm = {mod}\n"
		"\tif par.name == 'Copyprompt':\n\t\tm.copy_prompt(parent())\n"
		"\telif par.name == 'Opendashboard':\n\t\tm.open_dashboard(parent())\n"
		"\telse:\n\t\tm.start_server(parent())\n"
	)
	pe.par.op = comp
	pe.par.pars = 'Label Port Portrange Restart Copyprompt Opendashboard'
	pe.par.custom = True
	pe.par.builtin = False
	pe.par.valuechange = True
	pe.par.onpulse = True

	for name, text in PAR_HELP.items():
		par = getattr(comp.par, name, None)
		if par is not None:
			par.help = text

	refresh_labels(comp)


def refresh_labels(comp):
	"""Agent Prompt par + the COMP viewer (robot, :port, label), so a developer can tell an agent
	which running app is which."""
	port = getattr(comp.par, 'Activeport', None)
	port = port.eval() if port is not None else 0
	label = _comp_label(comp)
	if getattr(comp.par, 'Version', None) is not None and comp.par.Version.eval() != VERSION:
		comp.par.Version = VERSION
	if getattr(comp.par, 'Agentprompt', None) is not None:
		comp.par.Agentprompt = agent_prompt(port, label) if port else '(server not running)'
	_update_viewer(comp, port, label)


_VIEWER_WIDTH = 320
_VIEWER_HEIGHT = 260
_VIEWER_SIZE = _VIEWER_HEIGHT
_VIEWER_FONT = "'Segoe UI', 'Helvetica Neue', Helvetica, Arial, sans-serif"
_VIEWER_PRODUCT = 'td-http-api'
_VIEWER_COLORS = {
	'background': '#090D10',
	'surface': '#11191D',
	'surface_border': '#243239',
	'text': '#F2F5F4',
	'muted': '#91A0A5',
	'accent': '#48D7C2',
}


def viewer_svg(logo_svg, port, label, size=_VIEWER_SIZE, version=VERSION):
	"""Render the compact, rebrandable bridge card. The logo is supplied separately; product/version
	identify the tool, while App and Port describe this running instance."""
	s = size
	w = s * _VIEWER_WIDTH / _VIEWER_HEIGHT
	m = re.search(r'<svg\b([^>]*)>(.*)</svg>', logo_svg or '', re.S | re.I)
	logo = ''
	if m:
		vb = re.search(r'viewBox\s*=\s*"([^"]+)"', m.group(1))
		fill = re.search(r'\bfill\s*=\s*"([^"]*)"', m.group(1), re.I)
		fill_attr = f' fill="{_html.escape(fill.group(1), quote=True)}"' if fill else ''
		if vb is None:	# fall back to width/height for a logo without a viewBox
			w = re.search(r'\bwidth\s*=\s*"([\d.]+)', m.group(1))
			h = re.search(r'\bheight\s*=\s*"([\d.]+)', m.group(1))
			view_box = f'0 0 {w.group(1) if w else 100} {h.group(1) if h else 100}'
		else:
			view_box = vb.group(1)
		logo = (f'<svg x="{w * 0.14:.0f}" y="{s * 0.025:.0f}" width="{w * 0.72:.0f}" height="{s * 0.46:.0f}" '
			f'viewBox="{view_box}" preserveAspectRatio="xMidYMid meet"{fill_attr}>{m.group(2)}</svg>')
	short = label if len(label) <= 20 else label[:19] + '…'
	esc = _html.escape
	c = _VIEWER_COLORS
	port_text = str(port) if port else 'stopped'
	version_text = (f'<tspan fill="{c["accent"]}" font-size="{s * 0.052:.0f}" font-weight="500" '
		f'dx="{s * 0.025:.0f}">v{esc(version)}</tspan>') if version else ''
	rows = []
	for y, key, value, value_color in (
		(s * 0.76, 'App:', short, c['text']),
		(s * 0.89, 'Port:', port_text, c['accent']),
	):
		rows.append(
			f'<rect x="{w * 0.07:.0f}" y="{y - s * 0.0525:.1f}" width="{w * 0.86:.0f}" height="{s * 0.105:.0f}" '
			f'rx="{s * 0.025:.1f}" fill="{c["surface"]}" stroke="{c["surface_border"]}" stroke-width="{s / 256:.1f}"/>'
			f'<rect x="{w * 0.07:.0f}" y="{y - s * 0.032:.1f}" width="{w * 0.012:.0f}" height="{s * 0.064:.0f}" '
			f'rx="{s * 0.006:.1f}" fill="{c["accent"]}"/>'
			f'<text x="{w * 0.12:.0f}" y="{y + s * 0.016:.1f}" font-family="{_VIEWER_FONT}" '
			f'font-size="{s * 0.047:.1f}" fill="{c["muted"]}">{key}</text>'
			f'<text x="{w * 0.30:.0f}" y="{y + s * 0.016:.1f}" font-family="{_VIEWER_FONT}" '
			f'font-size="{s * 0.052:.1f}" font-weight="600" fill="{value_color}">{esc(value)}</text>'
		)
	# Self-contained on purpose: the palette SVG COMP applies its background color and fit-to-size
	# with JavaScript after load, which doesn't reliably run in a freshly loaded tox. So the image
	# paints its own background and fills the Web Render TOP at any resolution.
	return (f'<svg xmlns="http://www.w3.org/2000/svg" width="100%" height="100%" viewBox="0 0 {w:.0f} {s}">'
		f'<rect x="0" y="0" width="{w:.0f}" height="{s}" fill="{c["background"]}"/>'
		f'{logo}'
		f'<text x="{w / 2:.0f}" y="{s * 0.605:.0f}" text-anchor="middle" font-family="{_VIEWER_FONT}" '
		f'font-size="{s * 0.069:.1f}" font-weight="650" fill="{c["text"]}">{_VIEWER_PRODUCT}{version_text}</text>'
		f'<line x1="{w * 0.07:.0f}" y1="{s * 0.665:.0f}" x2="{w * 0.93:.0f}" y2="{s * 0.665:.0f}" '
		f'stroke="{c["surface_border"]}" stroke-width="{s / 256:.1f}"/>'
		f'{"".join(rows)}'
		'</svg>')


def _update_svg_viewer(comp, port, label):
	"""Point the COMP viewer at the SVG renderer with the replaceable logo and brand/session card.
	Returns False when either piece is missing, so the caller falls back to the Text TOPs."""
	svg_comp, logo = comp.op('SVG'), comp.op('text_logo_svg')
	if svg_comp is None or logo is None or getattr(svg_comp.par, 'File', None) is None:
		return False
	data = base64.b64encode(viewer_svg(logo.text, port, label).encode('utf-8')).decode('ascii')
	url = f'data:image/svg+xml;base64,{data}'
	for par_name, value in (('Outputresolution1', _VIEWER_WIDTH * 2), ('Outputresolution2', _VIEWER_HEIGHT * 2)):
		par = getattr(svg_comp.par, par_name, None)
		if par is not None and par.eval() != value:
			par.val = value
	if svg_comp.par.File.eval() != url:
		svg_comp.par.File = url
	out = svg_comp.op('out_SVG') or svg_comp
	if comp.par.opviewer.eval() != out:
		comp.par.opviewer = out
	return True


def _update_viewer(comp, port, label):
	"""COMP viewer: the SVG brand card when available, else the older Text TOP composition."""
	if _update_svg_viewer(comp, port, label):
		return
	robot = comp.op('text_robot')
	if robot is None:
		return
	robot.par.specdat = ''
	robot.par.text.expr = ''
	robot.par.text = '\U0001F916'
	robot.par.fontautosize = 'off'
	robot.par.fontsizexunit = 'pixels'
	robot.par.fontsizex = 150
	robot.par.alignx = 'center'
	robot.par.aligny = 'center'
	robot.par.positionunit = 'pixels'
	robot.par.positiony = 30	# leave the bottom third for the label

	text = _child_or_create(comp, textTOP, 'text_label', robot.nodeX, robot.nodeY - 150)
	text.par.resolutionw, text.par.resolutionh = robot.width or 256, robot.height or 256
	text.par.bgalpha = 0
	text.par.fontautosize = 'off'
	text.par.fontsizexunit = 'pixels'
	text.par.fontsizex = 26
	text.par.alignx = 'center'
	text.par.aligny = 'bottom'
	text.par.positionunit = 'pixels'
	text.par.positiony = 10
	short = label if len(label) <= 20 else label[:19] + '…'
	text.par.text = f"{':' + str(port) if port else 'stopped'}\n{short} · v{VERSION}"

	over = _child_or_create(comp, overTOP, 'over_viewer', robot.nodeX + 150, robot.nodeY - 75)
	over.inputConnectors[0].connect(text)
	over.inputConnectors[1].connect(robot)
	comp.par.opviewer = over


def init_prompt_text(comp, port):
	"""Full agent-init prompt (the prompt_agent_init DAT) with this instance's port filled in."""
	dat = comp.op('prompt_agent_init')
	text = dat.text if dat is not None else ''
	text = re.sub(r'\A---\n.*?\n---\n', '', text, flags=re.S)	# drop the skill frontmatter
	text = text.replace('127.0.0.1:3031', f'127.0.0.1:{port}')
	header = (f"You are connected to the TouchDesigner app '{_comp_label(comp)}' "
		f"(project {project.name}) on port {port}.\n\n")
	return header + text + '\n\n' + project_notes(comp, port)


_LAYOUT_MODE_NOTES = {
	'agent': ('Layout Mode: **Agent Tidies**. Run `/tidy` on every network you create, and after you wire or '
		'move ops; start any layout cleanup with it before placing anything by hand '
		'(scope it with `paths=` where the developer arranged things by hand).'),
	'auto': ('Layout Mode: **Auto Tidy After Edits**. The bridge tidies each network you create or wire ops in '
		'(`autoTidy` in the response), so you don\'t need to call `/tidy` after those.'),
	'keep': ('Layout Mode: **Keep My Layout**. Don\'t re-lay-out existing ops (`/tidy` and `/layout` refuse); '
		'give new ops explicit x/y in free space, or let `/build` place them.'),
}


def project_notes(comp, port):
	"""The project-specific end of the init prompt: layout mode and the project's own agent docs."""
	lines = ['## This project', '', _LAYOUT_MODE_NOTES[_layout_mode(comp)], '']
	summary = context_summary(comp)
	if summary:
		lines += [f'Project docs found by `/context` (read the ones relevant to the task with '
			f'`curl -s "http://127.0.0.1:{port}/context?name=<name>"`; skip any your harness already loaded; '
			'they override generic guidance where they disagree):', '', summary]
	else:
		lines.append('No project-local agent docs were found (`/context` lists AGENTS.md, CLAUDE.md, skills and '
			'rules folders, and README DATs).')
	return '\n'.join(lines) + '\n'


def copy_prompt(comp):
	port = comp.par.Activeport.eval() if getattr(comp.par, 'Activeport', None) is not None else 0
	if not port:
		ui.status = 'TdHttpApi: server not running, nothing copied'
		return
	ui.clipboard = init_prompt_text(comp, port)
	ui.status = f'TdHttpApi: agent prompt for port {port} copied to the clipboard'


def start_server(comp):
	"""Restart the bridge on the first free port in [Port, Port + Portrange). Deferred a frame at
	a time so it's safe to call from inside a request on this same server. onStart and onCreate
	both fire at project start, so a restart already pending absorbs the second call."""
	# A frame stamp, not a bool: storage is saved with the COMP, so a flag left set in a saved tox
	# (or by a restart that died) must not block every later start. Only a recent one counts.
	pending = comp.fetch('_tdapi_restart_pending', None, search=False)
	if isinstance(pending, int) and not isinstance(pending, bool) and 0 <= absTime.frame - pending < 30:
		return
	comp.store('_tdapi_restart_pending', absTime.frame)
	run(lambda: _stop_then_pick(comp), delayFrames=1)


def _stop_then_pick(comp):
	ws = comp.op('webserver')
	if ws is None:
		comp.unstore('_tdapi_restart_pending')
		return
	ws.par.active = False
	run(lambda: _pick_port_and_start(comp), delayFrames=2)	# let the socket close first


def _pick_port_and_start(comp):
	try:
		_pick_port_and_start_inner(comp)
	finally:
		comp.unstore('_tdapi_restart_pending')


def _pick_port_and_start_inner(comp):
	ws = comp.op('webserver')
	first = int(getattr(comp.par, 'Port', None) and comp.par.Port.eval() or DEFAULT_PORT)
	count = int(getattr(comp.par, 'Portrange', None) and comp.par.Portrange.eval() or DEFAULT_PORT_RANGE)
	port = next((p for p in range(first, first + max(count, 1)) if _port_free(p)), None)
	if port is None:
		print(f'[td_http_api] no free port in {first}-{first + count - 1}; server not started')
		if getattr(comp.par, 'Activeport', None) is not None:
			comp.par.Activeport = 0
	else:
		ws.par.port = port
		ws.par.active = True
		if getattr(comp.par, 'Activeport', None) is not None:
			comp.par.Activeport = port
		if port != first:
			print(f'[td_http_api] port {first} is taken; listening on {port}')
	refresh_labels(comp)


# ---------------------------------------------------------------------------
# Request gate (browser CSRF / DNS rebinding) and undo blocks
# ---------------------------------------------------------------------------

# The Web Server DAT binds 127.0.0.1, so only this machine can connect -- but that includes
# every web page open in a browser on it. Without a gate, any site could POST Python to /run
# with a no-cors fetch. Browsers always send Origin on cross-site POSTs and the attacker's
# hostname in Host after DNS rebinding; curl and agents send neither, so this costs CLI users
# nothing.
_LOOPBACK_NAMES = ('127.0.0.1', 'localhost', '::1')


def _host_part(value):
	"""'127.0.0.1:3031' / '[::1]:3031' / 'localhost' -> bare lowercase host name."""
	value = str(value).strip().lower()
	if value.startswith('['):
		return value[1:].split(']')[0]
	return value.rsplit(':', 1)[0] if value.count(':') == 1 else value


def _request_blocked_reason(request):
	"""Why this request must be refused, or None."""
	client = _host_part(request.get('clientAddress') or '127.0.0.1')
	if client not in _LOOPBACK_NAMES and not client.startswith('127.'):
		return f'client {client} is not on this machine'
	host = _header(request, 'Host')
	if host and _host_part(host) not in _LOOPBACK_NAMES:
		return f'Host header {host!r} is not a loopback address (possible DNS rebinding)'
	origin = _header(request, 'Origin')
	if origin is not None:
		origin_host = _host_part(re.sub(r'^[a-z][a-z0-9+.-]*://', '', str(origin).strip().lower()).split('/')[0])
		if origin_host not in _LOOPBACK_NAMES:
			return f'cross-origin request from {origin!r} (browser pages may not drive this bridge)'
	return None


# Routes that mutate the project get a named undo block, so Ctrl+Z in TD reverts an agent's
# change. Read-only POSTs (/diff, /errors, /select, ...) are left out so they don't add empty
# entries to the undo stack.
_UNDO_ROUTES = {
	'/par', '/dat', '/create', '/wire', '/insert', '/duplicate', '/comment',
	'/bypass', '/flag', '/annotate', '/move', '/layout', '/delete', '/run', '/pulse', '/custompars',
	'/build', '/tidy',
}


def _undo_name(request, uri, pars):
	target = _first_param(pars, 'path') or _first_param(pars, 'paths') or _first_param(pars, 'parent') or ''
	return f'Agent {uri} {target}'.strip()[:120]
# ---------------------------------------------------------------------------
# Follow mode: briefly flash the nodes an agent just changed (and optionally pan to them),
# so the person watching TD can see what the agent is doing.
# ---------------------------------------------------------------------------

_FLASH_COLOR = (1.0, 0.62, 0.1)


_FLASH_KEY = '_tdapi_flash'	# op storage: (original colour, restore time) -- survives module reloads


# Undo hygiene: script changes are only recorded inside an undo block or a callback, and a change
# made from a deferred run() is not recorded. So the flash and its restore both run deferred, and
# never touch ui.undo. (Toggling ui.undo.globalState looked like a way to suspend recording, but
# it is not that: it stayed False afterwards. Opening startBlock(enable=False) from a run() call
# left a block open that swallowed undo for ~20 minutes.)

def _follow(comp, ops):
	if not ops:
		return
	try:
		if _comp_par(comp, 'Followflash', True):
			hold = max(0.1, _comp_par(comp, 'Flashtime', 0.8))
			paths = [o.path for o in ops]
			run(_start_flash, paths, hold, delayFrames=1)
		if _comp_par(comp, 'Followpan', False):
			_pan_to(ops[0])
	except Exception as e:
		print(f'[td_http_api] follow failed: {e}')	# cosmetic only; never fail the request


def _start_flash(paths, hold):
	until = time.time() + hold
	for path in paths:
		o = op(path)
		if o is None or not o.valid:
			continue
		prev = o.fetch(_FLASH_KEY, None, search=False)
		o.store(_FLASH_KEY, (prev[0] if prev else tuple(o.color), until))
		o.color = _FLASH_COLOR
	run(_restore_flash, paths, delayMilliSeconds=int(hold * 1000) + 30)


def _restore_flash(paths):
	"""Put back each op's pre-flash colour once its hold time has passed (a newer flash on the
	same op extends it). State lives in op storage, not this module, which reloads on edit."""
	now = time.time()
	try:
		for path in paths:
			o = op(path)
			saved = o.fetch(_FLASH_KEY, None, search=False) if o is not None and o.valid else None
			if saved is None:
				continue
			color, until = saved
			if until > now + 0.01:
				continue
			if tuple(round(c, 2) for c in o.color) == tuple(round(c, 2) for c in _FLASH_COLOR):
				o.color = color	# unless something else recoloured it meanwhile
			o.unstore(_FLASH_KEY)
	except Exception as e:
		print(f'[td_http_api] flash restore failed: {e}')


def _pan_to(target):
	pane = _get_network_editor_pane()
	if pane is None or target.parent() is None:
		return
	if pane.owner != target.parent():
		pane.owner = target.parent()
	target.current = True
	pane.homeSelected(zoom=False)


# ---------------------------------------------------------------------------
# /mcp: the same routes as MCP tools (JSON-RPC 2.0 over streamable HTTP; single messages,
# plain JSON responses, no SSE, no sessions). curl access is unchanged.
# ---------------------------------------------------------------------------

_MCP_PROTOCOLS = ('2025-11-25', '2025-06-18', '2025-03-26')
_MCP_SKIP = {'/mcp', '/', '/network.mmd', '/examples.tsv', '/routes', '/schema', '/ui'}
_MCP_DESTRUCTIVE = {'/delete', '/run', '/dat', '/custompars', '/build', '/layout'}
# Dual-mode routes: these arguments mean "write", so the call goes out as POST.
_MCP_WRITE_ARGS = {'/par': ('value', 'expr', 'reset', 'unbind'), '/dat': ('mode',), '/smoketest': ('writeTest',)}

_MCP_INSTRUCTIONS = """You are connected to a live TouchDesigner app '{label}' (project {project}) through the
td-http-api bridge. Every td_* tool is one bridge route; arguments become its query parameters, and
`body` is the request body (an object is sent as JSON).

- Look before you change: td_network (one COMP; recursive=true for subtrees), td_errors, td_par / td_pars,
  td_custompars, td_dat, td_snapshot + td_job (images), td_sample (pixel stats), td_chop.
- {layout_note} td_tidy keeps helper DATs and materials under their ops and puts a scene's camera, lights and Render TOP right of its geometry; always use it before td_layout or hand placement.
- This project's own agent docs (instructions, skills, rules, README DATs): {context_note}
- Build with td_build (ops + params + connections + auto layout in one call; safe to retry). Set many
  parameters with td_par body {{"set": {{"<path>": {{"<par>": value}}}}}}. Edit code with td_dat mode=edit
  body {{"old", "new"}} rather than rewriting whole DATs.
- Errors come back with a `code` plus `suggestions` / `validValues`; use them instead of guessing.
- Each change is one named undo step the user can Ctrl+Z. Never call ui.undo.undo() yourself.
- td_run executes arbitrary Python on TD's main thread; prefer a dedicated tool when one exists, and
  never block (no sleeps or long loops) -- use background jobs (td_snapshot frames=, td_chop record=).
- TouchDesigner docs (operators, parameters, Python classes) come from this TD's own offline help:
  td_help q= to search, page= / op= / class= to read (section=, par= for one parameter). Use it
  instead of memory.
- Full guide: td_docs. Parameter names: td_pars or td_opinfo, never memory."""


def _mcp_context_note(comp):
	try:
		idx = _context_index(comp)
	except Exception:
		return 'td_context lists them.'
	names = [d['name'] for d in idx['docs'] + idx['dats']]
	if not names:
		return 'none found.'
	shown = ', '.join(names[:12]) + (f', +{len(names) - 12} more' if len(names) > 12 else '')
	return (f'{len(names)} found ({shown}). td_context lists them; td_context name=<name> reads one. '
		'Read the relevant ones; they override generic guidance.')


def _mcp_tool_name(uri):
	return 'td_' + re.sub(r'[^a-z0-9]+', '_', uri.strip('/').lower()).strip('_')


def _mcp_tools():
	tools = []
	for uri, fn in sorted(_ROUTES.items()):
		if uri in _MCP_SKIP:
			continue
		doc = inspect.getdoc(fn) or f'{uri} route.'
		methods = _infer_methods(uri, fn)
		props = {}
		for name, spec in (_SCHEMA_OVERRIDES.get(uri, {}).get('query') or {}).items():
			t = spec.get('type', 'string')
			props[name] = {'type': {'boolean': 'boolean', 'integer': 'integer', 'number': 'number'}.get(t, 'string')}
			if 'enum' in spec:
				props[name]['enum'] = spec['enum']
		props['body'] = {'description': 'Request body: JSON object/array (sent as JSON) or raw text. Implies POST.'}
		if methods != ['GET'] and 'GET' in methods:
			props['method'] = {'type': 'string', 'enum': ['GET', 'POST'],
				'description': 'Force GET (read) or POST (write). Default: POST when a body or write argument is given.'}
		read_only = methods == ['GET'] and uri not in _UNDO_ROUTES
		tools.append({
			'name': _mcp_tool_name(uri),
			'title': uri,
			'description': f'{doc}\n\nHTTP: {"/".join(methods)} {uri}. Other arguments are query parameters.',
			'inputSchema': {'type': 'object', 'properties': props, 'additionalProperties': True},
			'annotations': {'readOnlyHint': read_only, 'destructiveHint': uri in _MCP_DESTRUCTIVE,
				'idempotentHint': read_only or uri in ('/build', '/par'), 'openWorldHint': False},
		})
	return tools


def _mcp_call(webServerDAT, name, args):
	"""Run one route for tools/call. Returns an MCP CallToolResult."""
	uri = next((u for u in _ROUTES if _mcp_tool_name(u) == name and u not in _MCP_SKIP), None)
	if uri is None:
		return {'isError': True, 'content': [{'type': 'text', 'text': json.dumps({'error': f"unknown tool '{name}'",
			'code': 'unknown_tool', 'suggestions': _suggest(name, [_mcp_tool_name(u) for u in _ROUTES])})}]}
	args = dict(args or {})
	body = args.pop('body', None)
	method = args.pop('method', None)
	methods = _infer_methods(uri, _ROUTES[uri])
	if method is None:
		wants_write = body is not None or any(k in args for k in _MCP_WRITE_ARGS.get(uri, ()))
		method = 'POST' if (methods == ['POST', 'PUT'] or (wants_write and 'POST' in methods)) else 'GET'
	if isinstance(body, (dict, list)):
		body = json.dumps(body)
	query = {}
	for k, v in args.items():
		if isinstance(v, bool):
			v = 'true' if v else 'false'
		elif isinstance(v, (list, tuple)):
			v = ','.join(str(x) for x in v)
		elif isinstance(v, (dict,)):
			v = json.dumps(v)
		query[k] = str(v)
	retry = _cooldown_remaining(uri)
	if retry:
		return {'isError': True, 'content': [{'type': 'text', 'text': json.dumps({'error': 'bridge cooling down after a '
			'slow call; retry this exact call', 'code': 'cooldown', 'retryAfter': round(retry, 2)})}]}
	request = {'method': method, 'uri': uri, 'pars': query, 'data': body or '', 'clientAddress': '127.0.0.1',
		'_source': 'mcp'}
	response = {}
	start = time.time()
	meta = _dispatch(webServerDAT, request, response, uri, query)
	_note_call_duration(webServerDAT.parent(), uri, time.time() - start)
	_record_call(request, response, uri, query, (time.time() - start) * 1000, meta, tool=name)
	data = response.get('data', '')
	ctype = response.get('content-type', '') or ''
	is_error = (response.get('statusCode') or 200) >= 400
	if ctype.startswith('image/'):
		import base64
		return {'isError': is_error, 'content': [{'type': 'image', 'mimeType': ctype,
			'data': base64.b64encode(bytes(data)).decode('ascii')}]}
	if isinstance(data, (bytes, bytearray)):
		data = data.decode('utf-8', errors='replace')
	return {'isError': is_error, 'content': [{'type': 'text', 'text': str(data)}]}


def _route_mcp(request, response, pars, webServerDAT, **_):
	"""MCP endpoint (JSON-RPC 2.0): initialize, tools/list, tools/call, ping. Point an MCP client
	at http://127.0.0.1:<port>/mcp (transport: http). Every other route is a td_* tool."""
	if request['method'] != 'POST':
		raise MethodNotAllowedError('/mcp accepts POST only (no SSE stream)')
	ctype = (_header(request, 'Content-Type') or '').lower()
	if 'application/json' not in ctype:
		raise BridgeError('/mcp needs Content-Type: application/json', code='unsupported_media_type', status=415)
	msg = _body_json(request)
	request['_mcp_method'] = msg.get('method') if isinstance(msg, dict) else 'batch'
	if isinstance(msg, list):
		_ok_json(response, {'jsonrpc': '2.0', 'id': None,
			'error': {'code': -32600, 'message': 'JSON-RPC batches are not supported; send one message per request'}})
		return
	method, msg_id, params = msg.get('method'), msg.get('id'), msg.get('params') or {}
	if msg_id is None:	# notification (e.g. notifications/initialized): accepted, no body
		response['statusCode'] = 202
		response['statusReason'] = 'Accepted'
		response['data'] = ''
		return
	comp = webServerDAT.parent()
	try:
		if method == 'initialize':
			asked = params.get('protocolVersion')
			result = {
				'protocolVersion': asked if asked in _MCP_PROTOCOLS else _MCP_PROTOCOLS[0],
				'capabilities': {'tools': {'listChanged': False}},
				'serverInfo': {'name': 'td-http-api', 'title': f'TouchDesigner ({_comp_label(comp)})', 'version': VERSION},
				'instructions': _MCP_INSTRUCTIONS.format(label=_comp_label(comp), project=project.name,
					layout_note=_LAYOUT_MODE_NOTES[_layout_mode(comp)].replace('`/', '`td_').replace('**', ''),
					context_note=_mcp_context_note(comp)),
			}
		elif method == 'ping':
			result = {}
		elif method == 'tools/list':
			result = {'tools': _mcp_tools()}
		elif method == 'tools/call':
			result = _mcp_call(webServerDAT, params.get('name'), params.get('arguments'))
		elif method in ('resources/list', 'prompts/list', 'resources/templates/list'):
			result = {method.split('/')[0]: []} if method != 'resources/templates/list' else {'resourceTemplates': []}
		else:
			_ok_json(response, {'jsonrpc': '2.0', 'id': msg_id, 'error': {'code': -32601, 'message': f'method not found: {method}'}})
			return
	except Exception as e:
		_ok_json(response, {'jsonrpc': '2.0', 'id': msg_id, 'error': {'code': -32603, 'message': f'{type(e).__name__}: {e}'}})
		return
	_ok_json(response, {'jsonrpc': '2.0', 'id': msg_id, 'result': result})


def _route_ui(request, response, pars, webServerDAT, **_):
	"""The bridge dashboard: live activity feed, how-it-works overview and route reference. Open
	http://127.0.0.1:<port>/ui in a browser (or pulse Open Dashboard on the COMP)."""
	dat = webServerDAT.parent().op('dashboard_html')
	if dat is None or not dat.text.strip():
		raise BridgeError('dashboard_html DAT is missing; pulse Restart or run setup_component()', code='no_dashboard',
			status=404)
	response['statusCode'] = 200
	response['statusReason'] = 'OK'
	response['content-type'] = 'text/html; charset=utf-8'
	response['Cache-Control'] = 'no-store'
	response['data'] = dat.text


def open_dashboard(comp):
	import webbrowser
	port = _comp_par(comp, 'Activeport', 0)
	if not port:
		ui.status = 'TdHttpApi: server not running'
		return
	webbrowser.open(f'http://127.0.0.1:{port}/ui')


_ROUTES['/mcp'] = _route_mcp	# registered here: defined after the main dispatch table
_ROUTES['/ui'] = _route_ui
_KNOWN_ROUTES = ', '.join(sorted(_ROUTES))


# ---------------------------------------------------------------------------
# Dispatch: error mapping, undo, follow mode, slow-call cooldown
# ---------------------------------------------------------------------------

_STATUS_REASONS = {400: 'Bad Request', 403: 'Forbidden', 404: 'Not Found', 405: 'Method Not Allowed',
	409: 'Conflict', 429: 'Too Many Requests', 500: 'Internal Server Error'}


def _error_response(response, status, code, message, **details):
	"""Every error is JSON: {error, code, ...details}. `code` is stable for agents to branch on."""
	response['statusCode'] = status
	response['statusReason'] = _STATUS_REASONS.get(status, 'Error')
	response['content-type'] = 'application/json'
	body = {'error': message, 'code': code}
	body.update({k: v for k, v in details.items() if v is not None})
	response['data'] = json.dumps(body, default=str)


def _dispatch(webServerDAT, request, response, uri, pars):
	"""Run one route with the shared error contract, undo block and follow-mode highlight.
	Used by onHTTPRequest and by /mcp tools/call, so both behave identically."""
	handler = _route_root if uri in ('/', '') else _ROUTES.get(uri)
	if handler is None:
		_error_response(response, 404, 'unknown_route', f"unknown route '{uri}'",
			suggestions=_suggest(uri, list(_ROUTES)) or None, routes=sorted(_ROUTES))
		return
	mutating = uri in _UNDO_ROUTES and request.get('method') != 'GET'
	undo_open = False
	_TOUCHED.clear()
	try:
		if mutating:
			ui.undo.startBlock(_undo_name(request, uri, pars))
			undo_open = True
		ids_before = _op_ids() if mutating and uri in _NEW_OP_ROUTES else None
		handler(request, response, pars, webServerDAT=webServerDAT)
		ok = response.get('statusCode') == 200
		if ids_before is not None and ok:
			unstacked = _unstack(_new_ops_since(ids_before))
			if unstacked:
				_add_to_response(response, 'unstacked', unstacked)
		if mutating and uri in _AUTO_TIDY_ROUTES and ok and _layout_mode(webServerDAT.parent()) == 'auto':
			_auto_tidy(webServerDAT, response, pars)
	except MethodNotAllowedError as e:
		_error_response(response, 405, 'method_not_allowed', str(e))
	except BridgeError as e:
		_error_response(response, e.status, e.code, str(e), **e.details)
	except ValueError as e:
		_error_response(response, 400, 'bad_request', str(e))
	except Exception as e:
		tb = traceback.format_exc().strip().splitlines()
		_error_response(response, 500, 'internal_error', f'{type(e).__name__}: {e}', traceback=tb[-6:])
	finally:
		if undo_open:
			try:
				ui.undo.endBlock()
			except Exception:
				pass	# TD also closes dangling blocks at the end of the callback
	meta = {}
	if mutating and response.get('statusCode') == 200:
		meta['undo'] = _undo_name(request, uri, pars)
		touched = _touched_ops(pars)
		meta['touched'] = [o.path for o in touched]
		_follow(webServerDAT.parent(), touched)
	return meta


# Slow-call cooldown: after a call slower than the COMP's Slow Threshold, refuse new calls for
# Cooldown seconds with 429 + retryAfter instead of letting an agent queue more heavy work on
# TD's main thread. Status/identity routes are always answered.
_COOLDOWN_EXEMPT = {'/health', '/server-info', '/logs', '/init', '/', '/mcp', '/ui', '/schema'}	# /mcp checks per tool call


def _cooldown_remaining(uri):
	if uri in _COOLDOWN_EXEMPT:
		return 0.0
	return max(0.0, bridge_state._cooldown_until - time.time())


def _note_call_duration(comp, uri, seconds):
	threshold = getattr(comp.par, 'Slowthreshold', None)
	cooldown = getattr(comp.par, 'Cooldown', None)
	threshold = threshold.eval() if threshold is not None else 5.0
	cooldown = cooldown.eval() if cooldown is not None else 1.0
	if threshold > 0 and seconds > threshold and uri not in _COOLDOWN_EXEMPT:
		bridge_state._cooldown_until = time.time() + cooldown


def _skip_log(request, uri):
	"""Keep the activity log about real work: no dashboard polling, no MCP plumbing (tools/call
	logs the route it ran instead), no cross-port bridge scans."""
	if _request_source(request) == 'dashboard' and request.get('method') == 'GET':
		return True
	if uri in ('/ui', '/favicon.ico'):
		return True
	if uri == '/mcp' and request.get('_mcp_method') != 'initialize':
		return True
	if uri == '/server-info' and _header(request, 'Origin'):
		return True
	return False


def _allow_loopback_cors(request, response):
	origin = _header(request, 'Origin')
	if origin and not _request_blocked_reason(request):
		response['Access-Control-Allow-Origin'] = origin


# ---------------------------------------------------------------------------
# Web Server DAT callbacks
# ---------------------------------------------------------------------------

def onHTTPRequest(webServerDAT, request, response):
	callback_start = time.time()
	uri = request['uri']
	pars = request.get('pars', {})

	blocked = _request_blocked_reason(request)
	meta = None
	if blocked:
		_error_response(response, 403, 'forbidden_origin', f'request refused: {blocked}')
		print(f'[td_http_api] refused {request.get("method")} {uri}: {blocked}')
	else:
		retry_after = _cooldown_remaining(uri)
		if retry_after:
			_error_response(response, 429, 'cooldown',
				'the previous call was slow, so the bridge is pausing briefly to keep TD responsive. Retry this exact call.',
				retryAfter=round(retry_after, 2))
		else:
			meta = _dispatch(webServerDAT, request, response, uri, pars)
		if uri == '/server-info':
			_allow_loopback_cors(request, response)	# the dashboard scans sibling bridges on other ports

	callback_elapsed_ms = (time.time() - callback_start) * 1000
	_note_call_duration(webServerDAT.parent(), uri, callback_elapsed_ms / 1000.0)
	log_entry = None
	if not _skip_log(request, uri):
		log_entry = _record_call(request, response, uri, pars, callback_elapsed_ms, meta)
	if log_entry and getattr(parent().par, 'Printlogs', None) is not None and parent().par.Printlogs.eval():
		print(f"[td_http_api] {log_entry['method']} {uri} -> {log_entry['statusCode']} "
			f"(callback took {log_entry['callbackElapsedMs']}ms, requestKeys={log_entry['requestKeys']}, dataLen={log_entry['dataLen']})")

	return response


def onWebSocketOpen(webServerDAT, client, uri):
	return


def onWebSocketClose(webServerDAT, client):
	return


def onWebSocketReceiveText(webServerDAT, client, data):
	return


def onWebSocketReceiveBinary(webServerDAT, client, data):
	return


def onServerStart(webServerDAT):
	print(f'[td_http_api] server started: {webServerDAT.path}')
	return


def onServerStop(webServerDAT):
	print(f'[td_http_api] server stopped: {webServerDAT.path}')
	return
