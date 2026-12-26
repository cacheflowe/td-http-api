"""Running a request: the browser gate, dispatch with its error mapping and undo block, follow mode,
the slow-call cooldown and the request log. Shared by plain HTTP and /mcp."""
import json
import re
import time
import traceback

import bridge_state
from bridge_core import (
	BridgeError, MethodNotAllowedError, _add_to_response, _comp_par, _first_param, _get_network_editor_pane,
	_header, _layout_mode, _ok_json, _suggest, _touched_ops,
)
from bridge_layout import _auto_tidy, _new_ops_since, _op_ids, _unstack
from bridge_setup import _route_root
from bridge_state import _LOG_EPOCH, _REQUEST_LOG, _REQUEST_LOG_MAX, _ROUTES, _TOUCHED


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
