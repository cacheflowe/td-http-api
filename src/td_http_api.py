"""The td-http-api bridge: an HTTP server inside a TouchDesigner COMP, run by a Web Server DAT.
This is that DAT's Callbacks DAT. The bridge_*.py modules next to it are sibling DATs in the same
COMP; import them only at the top of a file (scripts/check_modules.py says why).

The startup DATs (execute_start, parexec_server) call start_server, on_project_save, refresh_labels,
copy_prompt and open_dashboard through this module, so keep importing them even though nothing here
uses them."""
import time

from bridge_dispatch import (
	_allow_loopback_cors, _cooldown_remaining, _dispatch, _error_response, _note_call_duration,
	_record_call, _request_blocked_reason, _route_logs, _skip_log,
)
from bridge_docs import (
	_route_context, _route_docs, _route_examples, _route_examples_refresh, _route_examples_tsv,
)
from bridge_edit import (
	_route_build, _route_bypass, _route_comment, _route_create, _route_custompars, _route_dat,
	_route_delete, _route_duplicate, _route_flag, _route_insert, _route_par, _route_pulse, _route_run,
	_route_wire,
)
from bridge_help import _route_help, _route_opinfo
from bridge_layout import _route_annotate, _route_layout, _route_move, _route_tidy
from bridge_mcp import _route_mcp
from bridge_media import _route_chop, _route_job, _route_sample, _route_snapshot
from bridge_network import (
	_route_bounds, _route_cookstats, _route_diff, _route_errors, _route_network, _route_network_mmd,
	_route_pars, _route_parsearch, _route_project, _route_select, _route_selected,
)
from bridge_schema import _route_routes, _route_schema
from bridge_setup import (
	_route_cache, _route_export_release, _route_health, _route_init, _route_reload, _route_save,
	_route_save_external_tox, _route_server_info, _route_smoketest, _route_ui, copy_prompt, on_project_save,
	open_dashboard, refresh_labels, setup_component, start_server,
)
from bridge_state import _ROUTES


# ---------------------------------------------------------------------------
# Route handlers - one function per URI, in the bridge_* modules. Each receives (request, response, pars)
# and writes statusCode / content-type / data into response. webServerDAT is
# passed only where needed (health, run).
# ---------------------------------------------------------------------------

# Dispatch table - maps URI → handler function. The dict itself is in bridge_state, so the schema,
# dispatch and MCP modules can read it without importing this file.
_ROUTES.clear()
_ROUTES.update({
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
	'/mcp':                  _route_mcp,
	'/ui':                   _route_ui,
})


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
