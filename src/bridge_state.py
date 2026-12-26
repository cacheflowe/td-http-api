"""In-memory state shared by the bridge's modules. It lives here, and this module imports none of
the others, so that editing any other module (which reloads it and everything that imports it)
doesn't lose it. Editing this file, or restarting TD, does.

Names that get reassigned (not just mutated) must be read and set as bridge_state.<name>: a
`from bridge_state import` copy would go stale. scripts/check_modules.py catches that."""
import time

_ROUTES = {}	# URI -> handler function, filled in by td_http_api.py when it loads

# Request log: a ring buffer, readable via GET /logs.
_REQUEST_LOG = []
_REQUEST_LOG_MAX = 300
_LOG_EPOCH = time.time()	# changes when this module reloads, so the dashboard knows ids restarted
_log_seq = 0				# reassigned

# Background capture jobs, by id. Results expire after _JOB_TTL seconds.
_JOBS = {}
_JOB_TTL = 120.0
_JOB_MAX_ACTIVE = 4

# Caches
_CONTEXT_CACHE = {}			# 'files' -> (time, roots, docs): rescans at most every few seconds
_SNIPPETS = None			# reassigned: {'build', 'header', 'records'}
_PAR_HELP = None			# reassigned: TD's TDParameterHelp.json

_TOUCHED = []				# ops a route explicitly reports as changed this call (see _touch)
_cooldown_until = 0.0		# reassigned
