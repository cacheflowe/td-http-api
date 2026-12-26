"""/mcp: the bridge's routes as MCP tools."""
import base64
import inspect
import json
import re
import time

from bridge_core import (
	BridgeError, MethodNotAllowedError, VERSION, _body_json, _comp_label, _header, _layout_mode, _ok_json,
	_suggest,
)
from bridge_dispatch import _UNDO_ROUTES, _cooldown_remaining, _dispatch, _note_call_duration, _record_call
from bridge_docs import _context_index
from bridge_schema import _SCHEMA_OVERRIDES, _infer_methods
from bridge_setup import _LAYOUT_MODE_NOTES
from bridge_state import _ROUTES


# ---------------------------------------------------------------------------
# /mcp: the same routes as MCP tools (JSON-RPC 2.0 over streamable HTTP; single messages,
# plain JSON responses, no SSE, no sessions). curl access is unchanged.
# ---------------------------------------------------------------------------

_MCP_PROTOCOLS = ('2025-11-25', '2025-06-18', '2025-03-26')
_MCP_SKIP = {'/mcp', '/', '/network.mmd', '/examples.tsv', '/routes', '/schema', '/ui'}
_MCP_DESTRUCTIVE = {'/delete', '/run', '/dat', '/custompars', '/build', '/layout'}
# Dual-mode routes: these arguments mean "write", so the call goes out as POST.
_MCP_WRITE_ARGS = {'/par': ('value', 'expr', 'reset', 'unbind'), '/dat': ('mode',), '/smoketest': ('writeTest',),
	'/help': ('reindex',), '/cache': ('clear',)}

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
