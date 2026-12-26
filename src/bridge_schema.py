"""The bridge describing itself: /routes and /schema, plus the method detection and query specs that
/mcp builds its tools from."""
import inspect
import time

from bridge_core import _KNOWN_OP_FLAGS, _bool_param, _first_param, _ok_json, _short
from bridge_state import _ROUTES


# Handlers whose bytecode misleads _infer_methods: they gate only part of what they do, or check the
# method their own way.
_FIXED_METHODS = {
	'/delete': ['POST', 'DELETE'],
	'/mcp': ['POST'],
	'/smoketest': ['GET', 'POST', 'PUT'],	# POST for writeTest=true
	'/help': ['GET', 'POST', 'PUT'],	# POST for reindex=true
	'/cache': ['GET', 'POST', 'PUT'],	# POST for clear=true
}


def _infer_methods(uri, fn, _seen=None):
	"""Best-effort HTTP method(s) for a route, derived from the handler's compiled bytecode rather
	than a hand-maintained table that can drift (or inspect.getsource(), which isn't reliable here --
	TD's DAT-based module loading doesn't expose normal readable source, so every write route came
	back misclassified as GET-only until this switched to co_names/co_consts). Every write-only route
	gates on the shared _require_write_method() helper (POST/PUT); /par and /dat are
	dual-mode (GET always works, POST/PUT optionally, checked inline against the literal 'POST'
	rather than via that helper, which usually ends up folded into a tuple constant rather than a
	bare top-level one -- hence the nested-tuple flattening below). Routes this can't read
	correctly are listed in _FIXED_METHODS. A route like /bypass that simply delegates to another route's handler
	(_route_flag) has no write-gate of its own to find, so this recurses one level into any other
	known handler referenced by name, with a visited-set guard against cycles."""
	if uri in _FIXED_METHODS:
		return list(_FIXED_METHODS[uri])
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
		if name.startswith('_route_') and name in fn.__globals__:	# the handler's own module
			callee = fn.__globals__[name]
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
		raise ValueError(f"unknown route '{route_filter}'. try {', '.join(sorted(_ROUTES))}")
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
