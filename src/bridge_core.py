"""What every other bridge module builds on: errors, query and body parsing, finding ops and pars,
responses, background jobs, and the paths of the local TD install and per-build cache."""
import difflib
import json
import os
import re
import time

from bridge_state import _JOBS, _JOB_MAX_ACTIVE, _JOB_TTL, _TOUCHED

# The bridge's release version: shown in /server-info, MCP serverInfo, the Version par, release file
# names. scripts/release.py bumps it; edit it nowhere else.
VERSION = '0.6.0'

# ---------------------------------------------------------------------------
# Finding and describing ops
# ---------------------------------------------------------------------------

def _get_current_network():
	"""Return the COMP currently displayed in a Network Editor pane (prefers the active pane), falling back to project root."""
	current = ui.panes.current
	if current is not None and current.type.name == 'NETWORKEDITOR':
		return current.owner
	for p in ui.panes:
		if p.type.name == 'NETWORKEDITOR':
			return p.owner
	return op('/')


def _get_network_editor_pane():
	"""Return the NetworkEditor pane object itself (not its owner) - prefers the active pane."""
	current = ui.panes.current
	if current is not None and current.type.name == 'NETWORKEDITOR':
		return current
	for p in ui.panes:
		if p.type.name == 'NETWORKEDITOR':
			return p
	return None


def _nodes_in_comp(comp):
	return comp.findChildren(depth=1, includeUtility=True)


def _par_json_value(par):
	"""Serialize a parameter's evaluated value into something JSON-safe (OPs become their path)."""
	if par.isOP:
		vals = par.eval()
		if vals is None:
			return None
		if isinstance(vals, list):
			return [v.path for v in vals]
		return vals.path
	try:
		return par.eval()
	except Exception:
		return str(par.val)


def _describe_par(par):
	"""JSON-safe snapshot of a single parameter's current state: name, mode, evaluated value, and expr if applicable."""
	entry = {'name': par.name, 'mode': par.mode.name, 'value': _par_json_value(par)}
	if par.mode.name == 'EXPRESSION':
		entry['expr'] = par.expr
	return entry


# ---------------------------------------------------------------------------
# HTTP request helpers
# ---------------------------------------------------------------------------

class MethodNotAllowedError(Exception):
	pass


class BridgeError(ValueError):
	"""A 4xx with a stable machine-readable `code` and structured `details` (suggestions, valid
	values, counts) so an agent can fix its call without another round trip. Plain ValueErrors
	still work and become code 'bad_request'."""

	def __init__(self, message, code='bad_request', status=400, **details):
		super().__init__(message)
		self.code = code
		self.status = status
		self.details = {k: v for k, v in details.items() if v is not None}


def _suggest(name, candidates, n=5):
	"""Closest matches for a mistyped name (case-insensitive), most likely first."""
	import difflib
	if not name:
		return []
	lowered = {}
	for c in candidates:
		lowered.setdefault(str(c).lower(), c)
	hits = difflib.get_close_matches(str(name).lower(), list(lowered), n=n, cutoff=0.5)
	prefix = [c for low, c in lowered.items() if low.startswith(str(name).lower()) and lowered[low] not in hits]
	return [lowered[h] for h in hits] + prefix[:max(0, n - len(hits))]


def _get_par(target, name):
	"""target.par[name], or a BridgeError suggesting the nearest names (matching labels too, since
	agents often guess from the UI label: 'Font Size X' -> fontsizex)."""
	par = target.par[name] if name else None
	if par is not None:
		return par
	pars = target.pars('*')
	by_label = {p.label.lower().replace(' ', ''): p.name for p in pars}
	label_hit = by_label.get(str(name).lower().replace(' ', '').replace('_', ''))
	suggestions = ([label_hit] if label_hit else []) + _suggest(name, [p.name for p in pars])
	raise BridgeError(
		f"no parameter named '{name}' on '{target.path}' ({target.OPType})",
		code='par_not_found', path=target.path, opType=target.OPType,
		suggestions=list(dict.fromkeys(suggestions))[:5] or None,
		hint="GET /pars?path=<op> lists every parameter name, label and menu.")


def _first_param(pars, name, default=None):
	"""pars values may arrive as a list (repeated query params) or a bare string; normalize to a single value."""
	val = pars.get(name, default)
	if isinstance(val, list):
		return val[0] if val else default
	return val


def _bool_param(pars, name, default=False):
	val = _first_param(pars, name)
	if val is None:
		return default
	return val.lower() in ('1', 'true', 'yes')


def _resolve_comp(pars):
	path = _first_param(pars, 'path')
	if not path:
		return None  # let describe_network default to the currently open network
	target = op(path)
	if target is None:
		raise ValueError(f"no operator found at path '{path}'")
	return target


def _resolve_op(path):
	if not path:
		raise ValueError("missing required 'path' query parameter")
	target = op(path)
	if target is None:
		# Try to resolve utility nodes by looking up parent and finding child including utilities
		parent_path = os.path.dirname(path).replace('\\', '/')
		name = os.path.basename(path)
		parent = op(parent_path) if parent_path else None
		if parent is not None:
			found = parent.findChildren(name=name, depth=1, includeUtility=True)
			if found:
				target = found[0]
	if target is None:
		_raise_op_not_found(path)
	return target


def _raise_op_not_found(path, what='operator'):
	"""BridgeError for a bad path, suggesting siblings with similar names from the deepest
	existing ancestor."""
	path = str(path).rstrip('/')
	parent_path, _, name = path.rpartition('/')
	parent = op(parent_path or '/')
	while parent is None and parent_path:
		parent_path, _, name = parent_path.rpartition('/')
		parent = op(parent_path or '/')
	suggestions = None
	if parent is not None and getattr(parent, 'isCOMP', False):
		names = [c.name for c in parent.findChildren(depth=1, includeUtility=True)]
		suggestions = [f"{parent.path.rstrip('/')}/{s}" for s in _suggest(name, names)] or None
	raise BridgeError(f"no {what} found at path '{path}'", code='op_not_found', path=path,
		suggestions=suggestions,
		hint=None if suggestions else 'GET /network?path=<comp> lists what exists in a COMP.')


def _menu_value(par, raw):
	"""Validate a value for a strict menu par: a menu name, a label (case-insensitive) or an
	index all work; anything else is a BridgeError listing the valid choices."""
	names = list(par.menuNames)
	if raw in names:
		return raw
	labels = list(par.menuLabels)
	for n, l in zip(names, labels):
		bare_label = re.sub(r'\s*\(.*?\)\s*$', '', l).lower()	# 'Simplex 3D (GPU)' also matches 'Simplex 3D'
		if str(raw).lower() in (n.lower(), l.lower(), bare_label):
			return n
	if re.fullmatch(r'\d+', str(raw)) and int(raw) < len(names):
		return names[int(raw)]
	raise BridgeError(
		f"'{raw}' is not a valid value for menu '{par.name}' on '{par.owner.path}'",
		code='invalid_menu_value', path=par.owner.path, par=par.name,
		validValues=names, validLabels=labels, suggestions=_suggest(raw, names + labels) or None)


def _coerce_par_value(par, raw):
	"""Convert a raw value (query-string text, or a JSON scalar from a batch body) into whatever
	type the parameter actually expects. Strict menus are validated (StrMenu pars accept any
	text, as in the UI)."""
	if isinstance(raw, bool):
		raw = 'true' if raw else 'false'
	if par.isToggle:
		return str(raw).lower() in ('1', 'true', 'yes', 'on')
	if par.isMenu and par.style == 'Menu':
		return _menu_value(par, str(raw))
	try:
		if par.isInt:
			return int(float(raw))
		if par.isFloat:
			return float(raw)
	except (TypeError, ValueError):
		raise BridgeError(f"'{raw}' is not a number, but '{par.name}' on '{par.owner.path}' is a {par.style} par",
			code='invalid_value', path=par.owner.path, par=par.name, style=par.style)
	if par.isOP:
		if raw in ('', None):
			return None
		target = par.owner.op(raw) or op(raw)
		if target is None:
			_raise_op_not_found(raw, what=f"operator (for OP par '{par.name}')")
		return target
	return raw


def _resolve_inputs(raw):
	if not raw:
		return []
	result = []
	for p in raw.split(','):
		p = p.strip()
		if not p:
			continue
		target = op(p)
		if target is None:
			raise ValueError(f"no operator found at path '{p}' for input")
		result.append(target)
	return result


def _node_summary(n):
	return {
		'path': n.path, 'name': n.name, 'opType': n.opType, 'family': n.family,
		'nodeX': n.nodeX, 'nodeY': n.nodeY, 'nodeWidth': n.nodeWidth, 'nodeHeight': n.nodeHeight,
		'viewer': n.viewer,
	}


def _op_error_state(n):
	return {'path': n.path, 'name': n.name, 'opType': n.opType, 'errors': n.errors(), 'warnings': n.warnings()}


_IMAGE_MIME_TYPES = {
	'.png': 'image/png',
	'.jpg': 'image/jpeg',
	'.jpeg': 'image/jpeg',
	'.bmp': 'image/bmp',
	'.tif': 'image/tiff',
	'.tiff': 'image/tiff',
	'.exr': 'image/x-exr',
	'.dds': 'image/vnd-ms-dds',
}


def _bounds_of(nodes):
	"""Aggregate bounding box of a list of ops, in network-editor units. nodeX/nodeY anchor each
	node's left/bottom corner (TD convention), so the box extends right/up by width/height."""
	min_x = min(n.nodeX for n in nodes)
	min_y = min(n.nodeY for n in nodes)
	max_x = max(n.nodeX + n.nodeWidth for n in nodes)
	max_y = max(n.nodeY + n.nodeHeight for n in nodes)
	return {
		'minX': min_x, 'minY': min_y, 'maxX': max_x, 'maxY': max_y,
		'width': max_x - min_x, 'height': max_y - min_y,
		'count': len(nodes),
		'nodes': sorted(n.path for n in nodes),
	}


def _rects_overlap(x, y, w, h, n):
	return not (x + w <= n.nodeX or n.nodeX + n.nodeWidth <= x or y + h <= n.nodeY or n.nodeY + n.nodeHeight <= y)


def _add_to_response(response, key, value):
	"""Add a key to a JSON object response after the route wrote it."""
	try:
		data = json.loads(response.get('data') or 'null')
	except ValueError:
		return
	if isinstance(data, dict):
		data[key] = value
		response['data'] = json.dumps(data, default=str)


def _require_write_method(request, uri):
	if request['method'] not in ('POST', 'PUT'):
		raise MethodNotAllowedError(f"{uri} requires POST or PUT")


# ---------------------------------------------------------------------------
# Responses
# ---------------------------------------------------------------------------

def _ok_json(response, data):
	response['statusCode'] = 200
	response['statusReason'] = 'OK'
	response['content-type'] = 'application/json'
	response['data'] = json.dumps(data, separators=(',', ':'))

def _ok_json_sorted(response, data):
	response['statusCode'] = 200
	response['statusReason'] = 'OK'
	response['content-type'] = 'application/json'
	response['data'] = json.dumps(data, sort_keys=True, separators=(',', ':'))

def _ok_text(response, text):
	response['statusCode'] = 200
	response['statusReason'] = 'OK'
	response['content-type'] = 'text/plain'
	response['data'] = text


def _overlapping_pairs(comp):
	"""Pairs of sibling nodes whose tiles overlap in the editor (network boxes and docked ops
	excluded -- they overlap by design)."""
	nodes = [n for n in _nodes_in_comp(comp) if n.OPType != 'annotateCOMP' and not getattr(n, 'dock', None)]
	pairs = []
	for i, a in enumerate(nodes):
		for b in nodes[i + 1:]:
			if _rects_overlap(a.nodeX, a.nodeY, a.nodeWidth, a.nodeHeight, b):
				pairs.append([a.path, b.path])
	return pairs


# ---------------------------------------------------------------------------
# Local install + per-build cache. Anything derived from the user's TD install (the OP Snippets
# catalog, later the /help docs index) is built on first use and cached per TD build under the
# user's TD preferences folder -- never committed, never written into the user's project.
# ---------------------------------------------------------------------------

def _cache_dir():
	return f'{_cache_root()}/{app.build}'


def _cache_root():
	return f'{app.preferencesFolder}/TdHttpApi/cache'.replace('\\', '/')


# What each per-build cache file is, for /cache (and the skill's "The per-machine cache" section).
_CACHE_FILES = {
	'op_snippets_catalog.tsv': ('OP Snippets catalog behind /examples: one row per official example network '
		'(relpath, family, optype, label, topic, text), copied from the install\'s OPSnippetsOnDemand.tox. '
		'Built on the first /examples call on this TD build (~2 s).'),
	'help_index.json.gz': ('Search index behind /help: every offline help page as text sections (gzip, one '
		'JSON line per page). Built after the first /help call on this TD build (~40 s, a slice per frame); '
		'loaded on the first /help call of each later session (~2 s).'),
	'help_index.json.gz.tmp': 'The /help index while it is being built; renamed to help_index.json.gz when done.',
}


def _snippets_loader_path():
	return f'{app.samplesFolder}/Learn/OPSnippets/OPSnippetsOnDemand.tox'.replace('\\', '/')


def _offline_help_root():
	return f'{app.samplesFolder}/Learn/OfflineHelp/https.docs.derivative.ca'.replace('\\', '/')


def _par_help_path():
	config = getattr(app, 'configFolder', None) or os.path.join(app.installFolder, 'Config')
	return os.path.join(config, 'TDParameterHelp.json').replace('\\', '/')


def _short(text, n):
	"""text cut at a word boundary within n characters, with an ellipsis when it was cut."""
	text = ' '.join(str(text).split())
	if len(text) <= n:
		return text
	return text[:n].rsplit(' ', 1)[0].rstrip(' ,;:-') + '...'


# Every one of these is a plain Python attribute on OP ("Common Flags" in TD's own docs) -
# never a Par, so /par can never reach them. Keep this above schema overrides so enum generation
# works at module import time.
_KNOWN_OP_FLAGS = frozenset((
	'activeViewer', 'allowCooking', 'bypass', 'cloneImmune', 'current', 'display',
	'expose', 'lock', 'python', 'render', 'selected', 'showCustomOnly', 'showDocked',
	'viewer',
))


# ---------------------------------------------------------------------------
# Background jobs: multi-frame snapshots and CHOP recordings run across frames via run(),
# never blocking TD's main thread. Poll /job?id=... ; the jobs themselves are in bridge_state.
# ---------------------------------------------------------------------------

def _new_job(kind, expected_frames=1):
	now = time.time()
	for jid, j in list(_JOBS.items()):	# evict expired results
		if now - j['created'] > _JOB_TTL:
			del _JOBS[jid]
	active = [j for j in _JOBS.values() if j['status'] == 'running']
	if len(active) >= _JOB_MAX_ACTIVE:
		raise BridgeError(f'{len(active)} capture jobs are already running', code='capture_busy', status=429,
			retryAfter=1.0, jobs=[j['id'] for j in active])
	job_id = f'{kind}-{int(now * 1000) % 100000000}-{len(_JOBS)}'
	fps = project.cookRate or 60
	job = {'id': job_id, 'kind': kind, 'status': 'running', 'created': now, 'images': [], 'data': None,
		'mime': None, 'error': None, 'expectedSeconds': round(expected_frames / fps, 3)}
	_JOBS[job_id] = job
	return job


def _finish_job(job, data=None):
	if job['status'] == 'running':
		job['status'] = 'done'
		job['data'] = data
		job['finished'] = time.time()


def _fail_job(job, exc):
	if job['status'] == 'running':
		job['status'] = 'failed'
		job['error'] = f'{type(exc).__name__}: {exc}'


def _job_status(job):
	status = {'jobId': job['id'], 'kind': job['kind'], 'status': job['status']}
	if job['status'] == 'running':
		elapsed = time.time() - job['created']
		status['waitSeconds'] = round(max(0.05, job['expectedSeconds'] - elapsed + 0.05), 3)
	if job['images']:
		status['frames'] = len(job['images'])
		status['frameUrls'] = [f"/job?id={job['id']}&frame={i}" for i in range(len(job['images']))]
	if job['error']:
		status['error'] = job['error']
	if job.get('warning'):
		status['warning'] = job['warning']
	if job['status'] == 'done' and job['data'] is not None:
		status['result'] = job['data']
	return status


def _body_text(request):
	"""Request body as str (TD may hand it over as bytes)."""
	body = request.get('data', '') or ''
	if isinstance(body, (bytes, bytearray)):
		body = body.decode('utf-8')
	return body


def _body_json(request, required=True):
	body = _body_text(request).strip()
	if not body:
		if required:
			raise BridgeError('this call needs a JSON body', code='missing_body')
		return None
	try:
		return json.loads(body)
	except json.JSONDecodeError as e:
		raise BridgeError(f'body is not valid JSON: {e}', code='invalid_json')


_LAYOUT_MODES = ('agent', 'auto', 'keep')


def _layout_mode(comp):
	mode = _comp_par(comp, 'Layoutmode', 'agent')
	return mode if mode in _LAYOUT_MODES else 'agent'


def _comp_label(comp):
	par = getattr(comp.par, 'Label', None)
	# Default: project name without TD's save counter and extension ('haxlib.2563.toe' -> 'haxlib').
	return (par.eval() if par is not None else '') or re.sub(r'(\.\d+)?\.toe$', '', project.name)


def _header(request, name):
	"""Header value by case-insensitive name (TD exposes headers as request dict keys)."""
	lower = name.lower()
	for key, value in request.items():
		if isinstance(key, str) and key.lower() == lower:
			return value
	return None


def _touch(*ops):
	for o in ops:
		if o is not None:
			_TOUCHED.append(o)


def _touched_ops(pars):
	"""Ops changed by this call: whatever the route reported via _touch(), plus any op named in
	the usual path/paths/target query params."""
	found = list(_TOUCHED)
	for key in ('path', 'paths', 'target'):
		raw = _first_param(pars, key)
		for p in str(raw or '').split(','):
			o = op(p.strip()) if p.strip() else None
			if o is not None and o.valid:
				found.append(o)
	unique = {}
	for o in found:
		if o.valid and o.path not in unique and o.path != '/':
			unique[o.path] = o
	return list(unique.values())[:30]


def _comp_par(comp, name, default):
	par = getattr(comp.par, name, None)
	return par.eval() if par is not None else default
