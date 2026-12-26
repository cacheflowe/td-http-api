"""Where ops go: placing new ones, the overlap guard, /move, /annotate, /layout and /tidy."""
import fnmatch
import json

from bridge_core import (
	BridgeError, _bool_param, _bounds_of, _first_param, _get_current_network, _get_network_editor_pane,
	_layout_mode, _node_summary, _nodes_in_comp, _ok_json, _overlapping_pairs, _rects_overlap,
	_require_write_method, _resolve_op, _touch, _touched_ops,
)
from bridge_network import _get_op_references


def _move_node(node, x, y):
	"""Move an op and keep its docked ops (e.g. a rampTOP's keys table, a GLSL TOP's shader DATs)
	at the same offset, as dragging it in the editor does."""
	dx, dy = x - node.nodeX, y - node.nodeY
	node.nodeX, node.nodeY = x, y
	for d in getattr(node, 'docked', None) or []:
		d.nodeX += dx
		d.nodeY += dy


def _create_annotation(parent, nodes, title='', body='', mode='networkbox', pad=40, title_height=30):
	"""Create an annotateCOMP sized to enclose the given nodes' bounding box (plus padding, and
	extra headroom for the title bar), with encloseops on so moving it later drags the group with it."""
	box = _bounds_of(nodes)
	annotation = parent.create('annotateCOMP')
	annotation.viewer = True
	annotation.nodeX = box['minX'] - pad
	annotation.nodeY = box['minY'] - pad
	annotation.nodeWidth = box['width'] + 2 * pad
	annotation.nodeHeight = box['height'] + 2 * pad + title_height
	annotation.par.Mode = mode
	if title:
		annotation.par.Titletext = title
	if body:
		annotation.par.Bodytext = body
	annotation.par.encloseops = True
	return annotation


def _auto_place(parent, inputs, exclude=None, width=130, height=90, pad_x=70, pad_y=20):
	"""Placement for a new node when x/y aren't given: to the right of (and vertically averaged
	with) its inputs, following dataflow left-to-right; falls back to right of existing siblings
	if there are no inputs. Nudges down to clear any overlap with existing nodes in the comp."""
	siblings = [n for n in _nodes_in_comp(parent) if n is not exclude]
	if inputs:
		x = max(n.nodeX + n.nodeWidth for n in inputs) + pad_x
		y = sum(n.nodeY for n in inputs) / len(inputs)
	elif siblings:
		x = max(n.nodeX + n.nodeWidth for n in siblings) + pad_x
		y = min(n.nodeY for n in siblings)
	else:
		x, y = 0, 0
	attempts = 0
	while attempts < 50 and any(_rects_overlap(x, y, width, height, n) for n in siblings):
		y -= height + pad_y
		attempts += 1
	return x, y


# ---------------------------------------------------------------------------
# Overlap guard: a new op must never land on top of an existing one (a bare COMP.create() puts it
# at 0,0, often right on the bridge COMP). Routes that can create ops snapshot the op ids first;
# afterwards each new op that overlaps a sibling is moved down to the first free spot.
# ---------------------------------------------------------------------------

def _user_roots():
	return [c for c in op('/').children if c.name not in ('sys', 'ui', 'local')]


def _user_ops():
	"""Every op outside TD's own roots. A root can be any family; only COMPs have findChildren()."""
	return [o for r in _user_roots() for o in [r] + (list(r.findChildren()) if r.isCOMP else [])]


def _op_ids():
	return {o.id for o in _user_ops()}


def _new_ops_since(before):
	return [o for o in _user_ops() if o.id not in before]


def _tile_box(n):
	"""(x, y, w, h) around an op and its docked ops, which move with it."""
	tiles = [n] + [d for d in (getattr(n, 'docked', None) or []) if d.valid]
	x0, y0 = min(t.nodeX for t in tiles), min(t.nodeY for t in tiles)
	x1 = max(t.nodeX + t.nodeWidth for t in tiles)
	y1 = max(t.nodeY + t.nodeHeight for t in tiles)
	return x0, y0, x1 - x0, y1 - y0


def _unstack(new_ops, gap=30):
	"""Move each new op (with its docked ops) straight down until it overlaps nothing. Returns
	[{path, from, to}] for the ops it moved."""
	new_set = {o for o in new_ops if o.valid}
	settled, moved = set(), []
	for n in sorted(new_set, key=lambda o: o.id):
		if getattr(n, 'dock', None) is not None or n.OPType == 'annotateCOMP' or n.parent() is None:
			continue
		own = {n} | set(getattr(n, 'docked', None) or [])
		obstacles = [s for s in _nodes_in_comp(n.parent()) if s not in own and s.OPType != 'annotateCOMP'
			and (s not in new_set or s in settled or (getattr(s, 'dock', None) is not None and s.dock in settled))]
		x, y, w, h = _tile_box(n)
		dy, tries = 0, 0
		while tries < 80 and any(_rects_overlap(x, y - dy, w, h, s) for s in obstacles):
			dy += h + gap
			tries += 1
		settled.add(n)
		if dy:
			start = (n.nodeX, n.nodeY)
			_move_node(n, n.nodeX, n.nodeY - dy)
			moved.append({'path': n.path, 'from': [round(start[0]), round(start[1])], 'to': [round(n.nodeX), round(n.nodeY)]})
	return moved


def _route_annotate(request, response, pars, **_):
	_require_write_method(request, '/annotate')
	paths_param = _first_param(pars, 'paths')
	if not paths_param:
		raise ValueError("missing required 'paths' query parameter (nodes to enclose)")
	nodes = [_resolve_op(p.strip()) for p in paths_param.split(',') if p.strip()]
	parent_path = _first_param(pars, 'parent')
	parent = _resolve_op(parent_path) if parent_path else nodes[0].parent()
	if not parent.isCOMP:
		raise ValueError(f"'{parent.path}' is not a COMP, can't create children inside it")
	title = _first_param(pars, 'title', '') or ''
	body = _first_param(pars, 'body', '') or ''
	mode = _first_param(pars, 'mode', 'networkbox') or 'networkbox'
	if mode not in ('networkbox', 'annotate', 'comment'):
		raise ValueError(f"invalid mode '{mode}'. Must be 'networkbox', 'annotate', or 'comment'")
	pad = float(_first_param(pars, 'pad', '40'))
	annotation = _create_annotation(parent, nodes, title=title, body=body, mode=mode, pad=pad)
	_ok_json(response, _node_summary(annotation))


def _route_move(request, response, pars, **_):
	_require_write_method(request, '/move')
	paths_param = _first_param(pars, 'paths') or _first_param(pars, 'path')
	if not paths_param:
		raise ValueError("missing required 'path' or 'paths' query parameter")
	targets = [_resolve_op(p.strip()) for p in paths_param.split(',') if p.strip()]
	dx = _first_param(pars, 'dx')
	dy = _first_param(pars, 'dy')
	x = _first_param(pars, 'x')
	y = _first_param(pars, 'y')
	if (dx is not None or dy is not None) and (x is not None or y is not None):
		raise ValueError("specify either absolute 'x'/'y' or relative 'dx'/'dy', not both")
	# Docked ops (a GLSL TOP's shader DATs, a ramp's keys) follow their host, as in the editor;
	# one that's also listed explicitly is only moved once.
	listed = {n.path for n in targets}
	movers = [n for n in targets if not (getattr(n, 'dock', None) is not None and n.dock.path in listed)]
	if dx is not None or dy is not None:
		ddx = float(dx) if dx is not None else 0.0
		ddy = float(dy) if dy is not None else 0.0
		for n in movers:
			_move_node(n, n.nodeX + ddx, n.nodeY + ddy)
	else:
		if x is None and y is None:
			raise ValueError("must supply 'x'/'y' (absolute) or 'dx'/'dy' (relative)")
		if len(targets) != 1:
			raise ValueError("absolute 'x'/'y' positioning only supports a single 'path' - use 'paths' with 'dx'/'dy' to shift a group")
		n = targets[0]
		_move_node(n, float(x) if x is not None else n.nodeX, float(y) if y is not None else n.nodeY)
	summaries = []
	for n in targets:
		s = _node_summary(n)
		own = {n} | set(getattr(n, 'docked', None) or [])
		hits = [o.path for o in _nodes_in_comp(n.parent()) if o not in own and o.OPType != 'annotateCOMP'
			and getattr(o, 'dock', None) is None and _rects_overlap(n.nodeX, n.nodeY, n.nodeWidth, n.nodeHeight, o)]
		if hits:
			s['overlapsWith'] = hits	# an explicit move isn't corrected, but the caller should fix it
		summaries.append(s)
	_ok_json(response, summaries)


def _route_layout(request, response, pars, webServerDAT=None, **_):
	"""Lay out operators via COMP.layout() -- the Python equivalent of TouchDesigner's Shift+L
	'Layout Nodes' command: a plain line or grid in wire order. Prefer /tidy, which follows the
	data flow and keeps helper DATs under their ops. Returns the updated node summaries."""
	_require_write_method(request, '/layout')
	if webServerDAT is not None:
		_require_layout_allowed(webServerDAT.parent(), pars, '/layout')
	paths_param = _first_param(pars, 'paths')
	parent_param = _first_param(pars, 'parent')
	horizontal = _bool_param(pars, 'horizontal') if _first_param(pars, 'horizontal') is not None else None
	vertical = _bool_param(pars, 'vertical') if _first_param(pars, 'vertical') is not None else None
	grid_rows_raw = _first_param(pars, 'gridRows')
	grid_rows = int(grid_rows_raw) if grid_rows_raw else 0

	modes_given = sum(1 for m in (horizontal, vertical, grid_rows) if m)
	if modes_given > 1:
		raise ValueError("specify only one of 'horizontal', 'vertical', or 'gridRows'")

	if paths_param:
		targets = [_resolve_op(p.strip()) for p in paths_param.split(',') if p.strip()]
		if not targets:
			raise ValueError("no valid operators found in 'paths'")
		parent = _resolve_op(parent_param) if parent_param else targets[0].parent()
	else:
		targets = None  # let COMP.layout() default to laying out all of parent's children
		parent = _resolve_op(parent_param) if parent_param else _get_current_network()

	if not parent.isCOMP:
		raise ValueError(f"'{parent.path}' is not a COMP, can't layout its children")

	if horizontal:
		layout_kwargs = {'horizontal': True}
	elif vertical:
		layout_kwargs = {'vertical': True}
	elif grid_rows:
		layout_kwargs = {'gridRows': grid_rows}
	else:
		layout_kwargs = {'horizontal': True}  # default: arrange left-to-right along the wiring

	if targets is not None:
		parent.layout(targets, **layout_kwargs)
		result_nodes = targets
	else:
		parent.layout(**layout_kwargs)
		result_nodes = _nodes_in_comp(parent)

	_ok_json(response, {
		'parent': parent.path,
		'mode': next(iter(layout_kwargs)),
		'count': len(result_nodes),
		'nodes': [_node_summary(n) for n in sorted(result_nodes, key=lambda n: n.path)],
	})


# ---------------------------------------------------------------------------
# /tidy: graph-aware layout of an existing network
# ---------------------------------------------------------------------------
# A layered (Sugiyama-style) layout, left to right by data flow:
# - columns: longest path from the sources, compacted so each op sits just before its nearest
#   consumer (_tidy_columns); wires that skip columns get lane points
# - order within columns: barycenter passes plus sifting, scored by a Fenwick crossing count
# - heights: each column is fit exactly (isotonic regression) to its wires' other ends, a few
#   passes back and forth, so chains come out straight wherever spacing allows
# - groups: ops joined by wires or by a shared network box; stacked in their current order, with
#   the box refit around them; unwired ops go in family rows underneath
# Unlike TD's Shift+L, each op is laid out together with its satellites: docked ops (a GLSL
# TOP's shader DATs, a Ramp's keys) and unwired DATs that belong to exactly one op through an OP
# parameter or op() expression (a Script CHOP's callbacks DAT, a CHOP Execute watching one CHOP).
# Satellites sit in rows under their host, and the spacing makes room for them. A material used by
# one geometry is a satellite too. A Render TOP and the geometry, camera and lights it names are
# joined by layout-only edges (_tidy_rig_edges), so the rig lands right of the geometry.

_TIDY_LIST_MAX = 12	# /tidy lists moved ops (with positions) only up to this many, unless nodes=true
_TIDY_GAP_X = 60
_TIDY_GAP_Y = 30
_TIDY_SAT_GAP = 30	# TD's own docking gap: docked DATs sit 120 below a 90-high host, 160 apart
_TIDY_REF_KINDS = ('opParam', 'expression')


class _TidyLane:
	"""Invisible point where a wire passes through a column it skips."""


def _tidy_satellites(parent, skip):
	"""{satellite: host} for ops in parent that belong under another op: docked ops, and unwired
	DATs tied to exactly one sibling by an OP parameter or op() expression (in either direction)."""
	children = [n for n in _nodes_in_comp(parent) if n.OPType != 'annotateCOMP' and n not in skip]
	inset = set(children)
	sat_of = {}
	for n in children:
		host = getattr(n, 'dock', None)
		if host is not None and host in inset:
			sat_of[n] = host
	# unwired DATs, and materials: a material sits under the one geometry that uses it
	candidates = {n for n in children if (n.isDAT or n.family == 'MAT') and n not in sat_of
		and not any(n.inputs) and not n.outputs}
	partners = {n: set() for n in candidates}
	owns = set()
	for n in children:
		for r in _get_op_references(n):
			if r['kind'] not in _TIDY_REF_KINDS:
				continue
			t = op(r['to'])
			if t is None or t not in inset or t == n:
				continue
			owns.add((n, t))
			if n in candidates:
				partners[n].add(t)
			if t in candidates:
				partners[t].add(n)
	for c in candidates:
		if len(partners[c]) != 1:
			continue
		h = next(iter(partners[c]))
		if h in candidates and partners[h] == {c}:
			# two unwired DATs tied only to each other: the one holding the reference is the host
			if (c, h) in owns and ((h, c) not in owns or c.name < h.name):
				continue
		sat_of[c] = h
	flat = {}
	for s, h in sat_of.items():
		hops = 0
		while h in sat_of and hops < 20:
			h, hops = sat_of[h], hops + 1
		if h not in sat_of and h != s:
			flat[s] = h
	return flat


_TIDY_RIG_PARS = (('geometry', 'geometryCOMP'), ('camera', 'cameraCOMP'), ('lights', 'lightCOMP'))


def _tidy_render_refs(top, parname, optype):
	"""Ops of `optype` that a Render TOP's `parname` names: space-separated names, wildcards or paths."""
	pars = top.pars(parname)
	if not pars:
		return []
	val = pars[0].eval()
	found = []
	for v in (val if isinstance(val, (list, tuple)) else [val]):
		if hasattr(v, 'OPType'):	# OP parameters evaluate to ops
			found.append(v)
		elif isinstance(v, str):	# a name, wildcard or path pattern
			for tok in v.split():
				if tok.startswith('/'):
					o = op(tok)
					found.extend([o] if o is not None else [])
				else:
					found.extend(c for c in top.parent().children if fnmatch.fnmatchcase(c.name, tok))
	return [o for o in found if o.OPType == optype]


def _tidy_rig_edges(hosts):
	"""Layout-only edges (not wires) that make a 3D scene read left to right: geometry, then its
	camera and lights, then the Render TOP. The rig (camera, lights, Render TOP) lands to the right of
	the geometry, with each material already under its geometry as a satellite. Returns
	(edges, rigs) with rigs = {render path: [member names]}."""
	host_set = set(hosts)
	edges, rigs = set(), {}
	for r in hosts:
		if r.OPType != 'renderTOP':
			continue
		geos, cams, lights = ([o for o in _tidy_render_refs(r, p, t) if o in host_set] for p, t in _TIDY_RIG_PARS)
		rig = cams + [l for l in lights if l not in cams]
		for g in geos:
			for c in rig or [r]:
				edges.add((g, c))
		for c in rig:
			edges.add((c, r))
		if geos or rig:
			rigs[r.path] = [o.name for o in geos + rig]
	return {e for e in edges if e[0] != e[1]}, rigs


def _tidy_footprint(host, sats, sat_cols, gap):
	"""The box a host takes up with its satellites in rows of sat_cols below it. Extents are
	measured from the host's centre (the wire anchor): 'above' up, 'below' down."""
	offsets, depth, width = [], 0, host.nodeWidth
	for i in range(0, len(sats), sat_cols):
		row = sats[i:i + sat_cols]
		x = 0
		for s in row:
			offsets.append((s, x, -(depth + gap + s.nodeHeight)))
			x += s.nodeWidth + gap
		width = max(width, x - gap)
		depth += gap + max(s.nodeHeight for s in row)
	return {'w': width, 'above': host.nodeHeight / 2, 'below': host.nodeHeight / 2 + depth, 'offsets': offsets}


def _tidy_crossings(columns, lsucc):
	"""Wire crossings between each pair of neighbouring columns. Wires are taken in order of their
	left end; one crosses every earlier wire whose right end is lower, counted with a Fenwick tree."""
	total = 0
	for ci in range(len(columns) - 1):
		slot = {o: i for i, o in enumerate(columns[ci + 1])}
		size = len(columns[ci + 1])
		tree = [0] * (size + 1)
		seen = 0
		for a in columns[ci]:
			for p in sorted(slot[b] for b in lsucc[a]):
				i, at_or_above = p + 1, 0
				while i > 0:
					at_or_above += tree[i]
					i -= i & -i
				total += seen - at_or_above
				i = p + 1
				while i <= size:
					tree[i] += 1
					i += i & -i
				seen += 1
	return total


def _tidy_barycenter_pass(columns, nbrs, order):
	"""Sort each column in `order` by the mean slot of its neighbours in the column just visited.
	Ops with no neighbours there keep their current slot; ties keep the current order."""
	for ci, ref_ci in order:
		slot = {o: i for i, o in enumerate(columns[ref_ci])}
		here = {o: i for i, o in enumerate(columns[ci])}

		def key(o):
			ys = [slot[n] for n in nbrs[o] if n in slot]
			return (sum(ys) / len(ys) if ys else here[o], here[o])
		columns[ci].sort(key=key)


def _tidy_sift(columns, lsucc, lpred, max_size=150):
	"""Sifting: each op in turn tries every slot in its column and keeps the one with the fewest
	crossings against both neighbouring columns. Uses a pairwise cost table, so a move costs one
	pass down the column."""
	for ci, col in enumerate(columns):
		if len(col) < 2 or len(col) > max_size:
			continue
		left = {o: i for i, o in enumerate(columns[ci - 1])} if ci > 0 else {}
		right = {o: i for i, o in enumerate(columns[ci + 1])} if ci + 1 < len(columns) else {}
		ends = {o: ([left[n] for n in lpred[o] if n in left], [right[n] for n in lsucc[o] if n in right]) for o in col}
		cost = {}	# (u, v): crossings between u's and v's wires when u sits above v
		for u in col:
			for v in col:
				if u is not v:
					cost[(u, v)] = (sum(1 for a in ends[u][0] for b in ends[v][0] if a > b)
						+ sum(1 for a in ends[u][1] for b in ends[v][1] if a > b))
		for o in list(col):
			rest = [v for v in col if v is not o]
			total = sum(cost[(o, v)] for v in rest)	# o in the top slot
			best_k, best_total = 0, total
			for k, v in enumerate(rest, 1):
				total += cost[(v, o)] - cost[(o, v)]
				if total < best_total:
					best_k, best_total = k, total
			rest.insert(best_k, o)
			col[:] = rest


def _tidy_order(columns, lsucc, lpred, sweeps):
	"""Reorder the columns in place to reduce wire crossings: barycenter passes alternating left to
	right and right to left, each followed by sifting; the best order seen wins. Returns
	(crossings before, after)."""
	start = best_x = _tidy_crossings(columns, lsucc)
	best = [list(c) for c in columns]
	n = len(columns)
	for it in range(sweeps):
		if best_x == 0:
			break
		if it % 2 == 0:
			_tidy_barycenter_pass(columns, lpred, [(c, c - 1) for c in range(1, n)])
		else:
			_tidy_barycenter_pass(columns, lsucc, [(c, c + 1) for c in range(n - 2, -1, -1)])
		_tidy_sift(columns, lsucc, lpred)
		x = _tidy_crossings(columns, lsucc)
		if x < best_x:
			best, best_x = [list(c) for c in columns], x
	columns[:] = best
	return start, best_x


_TIDY_FAMILY_ORDER = ('COMP', 'TOP', 'CHOP', 'POP', 'SOP', 'MAT', 'DAT')
_TIDY_LANE_WEIGHT = 4	# how hard a long wire's ends pull toward its lane (see _tidy_layered)
_TIDY_BOX_PAD = 30
_TIDY_GROUP_GAP = 3	# rows of gap_y between stacked groups
_TIDY_MIN_WRAP_TILES = 4


def _tidy_acyclic(hosts, edges):
	"""(edges without the back edges a depth-first walk finds, back edges). Wiring loops would
	otherwise leave their ops unranked; dropping one edge per loop lets them be layered."""
	succ = {o: [] for o in hosts}
	for a, b in edges:
		succ[a].append(b)
	state, back = {}, set()
	for start in sorted(hosts, key=lambda o: (o.nodeX, -o.nodeY)):
		if start in state:
			continue
		state[start] = 1
		stack = [(start, iter(succ[start]))]
		while stack:
			n, it = stack[-1]
			nxt = next(it, None)
			if nxt is None:
				state[n] = 2
				stack.pop()
			elif state.get(nxt) == 1:
				back.add((n, nxt))
			elif nxt not in state:
				state[nxt] = 1
				stack.append((nxt, iter(succ[nxt])))
	return [e for e in edges if e not in back], back


def _tidy_columns(group, succ, pred):
	"""Column per op, from 0: longest path from the sources, then (right to left) each op moves up to
	just before its nearest consumer. A source ends up next to what it feeds and a dead end next to
	its input, so no wire is longer than it has to be. Edges must be acyclic."""
	indeg = {o: len(pred[o]) for o in group}
	queue = [o for o in group if not indeg[o]]
	order = []
	while queue:
		o = queue.pop()
		order.append(o)
		for s in succ[o]:
			indeg[s] -= 1
			if not indeg[s]:
				queue.append(s)
	col = {o: 0 for o in group}
	for o in order:
		for s in succ[o]:
			col[s] = max(col[s], col[o] + 1)
	for o in reversed(order):
		if succ[o]:
			col[o] = min(col[s] for s in succ[o]) - 1
	base = min(col.values())
	return {o: c - base for o, c in col.items()}


def _tidy_fit_column(column, want, weight, ext, gap):
	"""Anchor y for each item of a column (top to bottom) as close to `want` as possible in weighted
	least squares, keeping the order and `gap` between footprints. Exact: substituting
	z = y + (spacing above) turns the constraints into "z never increases", which is isotonic
	regression, solved by pooling adjacent violators."""
	shift = [0.0]
	for i in range(1, len(column)):
		shift.append(shift[-1] + ext[column[i - 1]][1] + ext[column[i]][0] + gap)
	blocks = []	# [mean, weight, count]
	for i, o in enumerate(column):
		blocks.append([want[o] + shift[i], weight[o], 1])
		while len(blocks) > 1 and blocks[-2][0] < blocks[-1][0]:
			m2, w2, c2 = blocks.pop()
			m1, w1, c1 = blocks.pop()
			blocks.append([(m1 * w1 + m2 * w2) / (w1 + w2), w1 + w2, c1 + c2])
	z = [m for m, _, c in blocks for _ in range(c)]
	return {o: z[i] - shift[i] for i, o in enumerate(column)}


def _tidy_layered(group, succ, pred, geo, gap_x, gap_y, straighten, stats):
	"""{host: (left x, anchor y)} for the wired ops of one group, in group-local coordinates. The
	anchor is the host's centre; its satellites hang below (geo extents)."""
	col = _tidy_columns(group, succ, pred)
	ncols = max(col.values()) + 1
	lsucc = {o: [] for o in group}
	lpred = {o: [] for o in group}
	ext = {o: (geo[o]['above'], geo[o]['below']) for o in group}
	seed = {o: o.nodeY + o.nodeHeight / 2 for o in group}	# current height: the first column order
	lanes = []
	for a in group:
		for b in succ[a]:
			prev, span = a, col[b] - col[a]
			for step in range(1, span):	# a wire skipping columns gets a lane point in each
				d = _TidyLane()
				lsucc[d], lpred[d], ext[d] = [], [], (7, 7)
				seed[d] = seed[a] + (seed[b] - seed[a]) * step / span
				lanes.append((d, col[a] + step))
				lsucc[prev].append(d)
				lpred[d].append(prev)
				prev = d
			lsucc[prev].append(b)
			lpred[b].append(prev)
	columns = [[] for _ in range(ncols)]
	for o in group:
		columns[col[o]].append(o)
	for d, c in lanes:
		columns[c].append(d)
	for c in columns:
		c.sort(key=lambda o: -seed[o])

	before, after = _tidy_order(columns, lsucc, lpred, sweeps=24 if len(lsucc) < 600 else 6)
	stats['crossingsBefore'] += before
	stats['crossingsAfter'] += after

	xs, x = [], 0
	for c in columns:
		xs.append(x)
		x += max((geo[o]['w'] for o in c if o in geo), default=0) + gap_x

	cy = {}
	for c in columns:
		y = 0
		for o in c:
			cy[o] = y - ext[o][0]
			y = cy[o] - ext[o][1] - gap_y
	if straighten:
		# Each pass moves every column to the least-squares fit of its wires' other ends. TD draws a
		# long wire straight between its ends, not through its lane points, so lane links weigh more:
		# the ends line up with the lane and the wire runs through the space it kept free.
		def link(o, n):
			return _TIDY_LANE_WEIGHT if isinstance(o, _TidyLane) or isinstance(n, _TidyLane) else 1
		for it in range(12):
			for c in (range(ncols) if it % 2 == 0 else range(ncols - 1, -1, -1)):
				want, weight = {}, {}
				for o in columns[c]:
					nb = [(cy[n], link(o, n)) for n in lpred[o] + lsucc[o]]
					total = sum(w for _, w in nb)
					want[o] = sum(y * w for y, w in nb) / total if total else cy[o]
					weight[o] = max(total, 1)
				cy.update(_tidy_fit_column(columns[c], want, weight, ext, gap_y))
	return {o: (xs[col[o]], cy[o]) for o in group}


def _tidy_flow(ops, geo, wrap, gap_x, gap_y, by_family):
	"""{op: (left x, anchor y)} packing ops into rows from (0, 0) downward, wrapping at `wrap`.
	by_family: one run of rows per family (COMPs, TOPs, CHOPs, ...), each sorted by name;
	otherwise reading order of their current positions."""
	if by_family:
		rank = {f: i for i, f in enumerate(_TIDY_FAMILY_ORDER)}
		fams = {}
		for o in ops:
			fams.setdefault(o.family, []).append(o)
		runs = [sorted(fams[f], key=lambda o: o.name) for f in sorted(fams, key=lambda f: (rank.get(f, 99), f))]
	else:
		runs = [sorted(ops, key=lambda o: (-o.nodeY, o.nodeX))]
	pos, top = {}, 0.0
	for run in runs:
		row, x = [], 0.0
		for o in run + [None]:
			w = geo[o]['w'] if o is not None else 0
			if row and (o is None or x + w > wrap):
				for r, rx in row:
					pos[r] = (rx, top - geo[r]['above'])
				top -= max(geo[r]['above'] + geo[r]['below'] for r, _ in row) + gap_y
				row, x = [], 0.0
			if o is not None:
				row.append((o, x))
				x += w + gap_x
	return pos


def _tidy_extent(local, geo):
	"""(min x, max x, top, bottom) of group-local {host: (x, anchor y)} positions."""
	return (min(x for x, _ in local.values()),
		max(x + geo[o]['w'] for o, (x, _) in local.items()),
		max(y + geo[o]['above'] for o, (_, y) in local.items()),
		min(y - geo[o]['below'] for o, (_, y) in local.items()))


def _tidy_plan(hosts, edges, geo, opts, boxes=(), anchor=None):
	"""(targets {host: (nodeX, nodeY)}, group_of {host: group}, stats).
	Groups are ops joined by wires or by sharing a network box. Each group's wired ops get a layered
	layout; its unwired box members go in rows under them. Groups stack top to bottom in their
	current order, with room for their boxes; ops on their own go in family rows underneath, wrapped
	to the layout's width. The layout's top-left is `anchor` (x, top y), or the hosts' current one."""
	gap_x, gap_y = opts['gap_x'], opts['gap_y']
	stats = {'crossingsBefore': 0, 'crossingsAfter': 0}
	layered, back = _tidy_acyclic(hosts, edges)
	stats['loops'] = len(back)
	succ = {o: [] for o in hosts}
	pred = {o: [] for o in hosts}
	for a, b in layered:
		succ[a].append(b)
		pred[b].append(a)

	root = {o: o for o in hosts}

	def find(o):
		while root[o] != o:
			root[o] = root[root[o]]
			o = root[o]
		return o

	def join(a, b):
		ra, rb = find(a), find(b)
		if ra != rb:
			root[ra] = rb
	for a, b in edges:
		join(a, b)
	boxed = set()
	for _, members in boxes:
		members = [m for m in members if m in root]
		boxed.update(members)
		for m in members[1:]:
			join(members[0], m)
	members_of = {}
	for o in hosts:
		members_of.setdefault(find(o), []).append(o)
	groups = [g for g in members_of.values() if len(g) > 1 or g[0] in boxed]
	loose = [g[0] for g in members_of.values() if len(g) == 1 and g[0] not in boxed]
	groups.sort(key=lambda g: (-max(o.nodeY + o.nodeHeight for o in g), min(o.nodeX for o in g)))

	if anchor is not None:
		left, cursor = anchor
	else:	# the current top-left, box frames included, so tidying a tidy layout changes nothing
		frames = [a for a, _ in boxes if a is not None]
		left = min([o.nodeX for o in hosts] + [a.nodeX for a in frames])
		cursor = max([o.nodeY + o.nodeHeight for o in hosts] + [a.nodeY + a.nodeHeight for a in frames])
	min_wrap = _TIDY_MIN_WRAP_TILES * (130 + gap_x)
	targets, group_of, widest = {}, {}, 0
	for gi, g in enumerate(groups):
		wired = [o for o in g if succ[o] or pred[o]]
		local = _tidy_layered(wired, succ, pred, geo, gap_x, gap_y, opts['straighten'], stats) if wired else {}
		rest = [o for o in g if o not in local]
		if rest:
			if local:
				x0, x1, _, bottom = _tidy_extent(local, geo)
				wrap, dy = max(x1 - x0, min_wrap), bottom - gap_y
			else:
				x0, wrap, dy = 0, min_wrap, 0
			for o, (x, y) in _tidy_flow(rest, geo, wrap, gap_x, gap_y, by_family=False).items():
				local[o] = (x0 + x, dy + y)
		x0, x1, top, bottom = _tidy_extent(local, geo)
		g_boxes = [(a, m) for a, m in boxes if any(o in local for o in m)]
		title = max((_tidy_box_title(a) for a, _ in g_boxes), default=0)
		pad = _TIDY_BOX_PAD if g_boxes else 0
		gx, gtop = left + pad, cursor - (pad + title)
		for o, (x, y) in local.items():
			group_of[o] = gi
			targets[o] = (round(gx + x - x0), round(gtop - (top - y) - o.nodeHeight / 2))
		widest = max(widest, x1 - x0 + 2 * pad)
		cursor = gtop - (top - bottom) - pad - gap_y * _TIDY_GROUP_GAP
	if loose and opts['grid_loose']:
		for o, (x, y) in _tidy_flow(loose, geo, max(widest, min_wrap), gap_x, gap_y, by_family=True).items():
			targets[o] = (round(left + x), round(cursor + y - o.nodeHeight / 2))
	for o in loose:
		group_of[o] = 'loose'
		targets.setdefault(o, (o.nodeX, o.nodeY))
	stats['groups'] = len(groups)
	stats['loose'] = len(loose)
	return targets, group_of, stats


def _tidy_box_title(a):
	par = getattr(getattr(a, 'par', None), 'Titleheight', None)
	return par.eval() if par is not None else 30


def _tidy_center_inside(o, a):
	cx, cy = o.nodeX + o.nodeWidth / 2, o.nodeY + o.nodeHeight / 2
	return a.nodeX <= cx <= a.nodeX + a.nodeWidth and a.nodeY <= cy <= a.nodeY + a.nodeHeight


def _tidy_box_members(a, pool, sat_of):
	"""Hosts in `pool` that network box `a` holds: TD's enclosedOPs when it has any, otherwise
	ops whose centre is inside the box. A satellite counts as its host."""
	inside = [o for o in (getattr(a, 'enclosedOPs', None) or []) if o.valid]
	if not inside:
		inside = [o for o in _nodes_in_comp(a.parent()) if o.OPType != 'annotateCOMP' and _tidy_center_inside(o, a)]
	return {sat_of.get(o, o) for o in inside} & pool


def _tidy_box_fit(a, members, targets, geo):
	"""(x, y, w, h) for box `a` wrapped around its members' new footprints, title bar included."""
	x0 = min(targets[o][0] for o in members)
	x1 = max(targets[o][0] + geo[o]['w'] for o in members)
	y0 = min(targets[o][1] + o.nodeHeight / 2 - geo[o]['below'] for o in members)
	y1 = max(targets[o][1] + o.nodeHeight for o in members)
	p = _TIDY_BOX_PAD
	return (round(x0 - p), round(y0 - p), round(x1 - x0 + 2 * p), round(y1 - y0 + 2 * p + _tidy_box_title(a)))


def _tidy_note_follow(a, candidates, targets):
	"""(x, y, w, h) for a box that holds no ops (a text note): it keeps its offset from the nearest
	op, so it stays beside what it describes. None if that op isn't being moved."""
	if not candidates:
		return None
	cx, cy = a.nodeX + a.nodeWidth / 2, a.nodeY + a.nodeHeight / 2
	near = min(candidates, key=lambda o: (o.nodeX + o.nodeWidth / 2 - cx) ** 2 + (o.nodeY + o.nodeHeight / 2 - cy) ** 2)
	if near not in targets:
		return None
	dx, dy = targets[near][0] - near.nodeX, targets[near][1] - near.nodeY
	return (round(a.nodeX + dx), round(a.nodeY + dy), a.nodeWidth, a.nodeHeight)


def _require_layout_allowed(comp, pars, route):
	"""Layout Mode 'keep' means the developer arranges this project by hand: re-layout routes
	refuse unless the caller passes force=true (because the developer asked for it)."""
	if _layout_mode(comp) == 'keep' and not _bool_param(pars, 'force'):
		raise BridgeError(f"{route} is off: this project's Layout Mode is 'Keep My Layout'. Leave the layout "
			"alone, or pass force=true only if the developer asked for it.", code='layout_kept', status=409,
			layoutMode='keep')


def _tidy_opts(pars):
	return {
		'gap_x': float(_first_param(pars, 'gapX') or _TIDY_GAP_X),
		'gap_y': float(_first_param(pars, 'gapY') or _TIDY_GAP_Y),
		'sat_cols': max(1, int(_first_param(pars, 'satelliteColumns') or 3)),
		'straighten': _bool_param(pars, 'straighten', True),
		'grid_loose': _bool_param(pars, 'gridLoose', True),
		'annotations': _bool_param(pars, 'annotations', True),
	}


def _tidy_run(parent, listed, skip, opts, dry=False, strict=False, anchor=None, touch=True):
	"""Plan (and unless dry, apply) a tidy of `parent`, or of just the `listed` ops. Returns the
	result dict /tidy serves. strict: a listed satellite whose host isn't listed is laid out on its
	own instead of pulling its host in (used by /build, which must not move existing ops)."""
	sat_of = _tidy_satellites(parent, skip)
	if listed and strict:
		listed_set = set(listed)
		sat_of = {s: h for s, h in sat_of.items() if s not in listed_set or h in listed_set}
	everyone = [n for n in _nodes_in_comp(parent) if n.OPType != 'annotateCOMP' and n not in skip and n not in sat_of]
	if listed:
		wanted = {sat_of.get(o, o) for o in listed}
		hosts = [n for n in everyone if n in wanted]
	else:
		hosts = everyone
	if not hosts:
		raise BridgeError(f'nothing to tidy in {parent.path}', code='nothing_to_tidy')
	host_set = set(hosts)
	sats = {h: [] for h in hosts}
	for s, h in sat_of.items():
		if h in host_set:
			sats[h].append(s)
	for h in hosts:
		sats[h].sort(key=lambda s: (s.dock is None, s.nodeX, -s.nodeY))
	geo = {h: _tidy_footprint(h, sats[h], opts['sat_cols'], _TIDY_SAT_GAP) for h in hosts}

	canon = {h: h for h in hosts}
	edges = set()
	for o in hosts + [s for h in hosts for s in sats[h]]:
		dst = canon.get(sat_of.get(o, o))
		conns = list(o.inputConnectors) + list(getattr(o, 'inputCOMPConnectors', None) or [])
		for conn in conns:
			for link in conn.connections:
				src = canon.get(sat_of.get(link.owner, link.owner))
				if src is not None and dst is not None and src != dst:
					edges.add((src, dst))
	rig_edges, rigs = _tidy_rig_edges(hosts)
	edges |= rig_edges

	# Network boxes: a box holding ops keeps them in one group and is refit around them (in a
	# scoped tidy, only boxes whose ops are all being tidied). A box holding no ops is a note: it
	# follows the op nearest to it.
	boxes, notes = [], []
	if opts['annotations']:
		pool = set(everyone)
		for a in (n for n in _nodes_in_comp(parent) if n.OPType == 'annotateCOMP'):
			members = _tidy_box_members(a, pool, sat_of)
			if not members:
				notes.append(a)
			elif members <= host_set:
				boxes.append((a, members))

	targets, group_of, stats = _tidy_plan(hosts, edges, geo, opts, boxes, anchor=anchor)

	sat_targets = {}
	for h in hosts:
		hx, hy = targets[h]
		for s, dx, dy in geo[h]['offsets']:
			sat_targets[s] = (round(hx + dx), round(hy + dy))

	ann_targets = {a: _tidy_box_fit(a, m, targets, geo) for a, m in boxes}
	placed = {**targets, **sat_targets}
	for a in notes:
		box = _tidy_note_follow(a, everyone + list(sat_of), placed)
		if box is not None:
			ann_targets[a] = box

	plan = list(targets.items()) + list(sat_targets.items())
	moved = [(o, x, y) for o, (x, y) in plan if (round(o.nodeX), round(o.nodeY)) != (x, y)]
	moved += [(a, *box) for a, box in ann_targets.items()
		if (a.nodeX, a.nodeY, a.nodeWidth, a.nodeHeight) != box]
	if not dry:
		for o, (x, y) in plan:
			_move_node(o, x, y)	# hosts first; their docked ops are then placed by the satellite pass
		for a, (x, y, w, h) in ann_targets.items():
			a.nodeX, a.nodeY, a.nodeWidth, a.nodeHeight = x, y, w, h
		if touch:
			_touch(*[m[0] for m in moved])
	moved_paths = {m[0].path for m in moved}
	result = {
		'parent': parent.path,
		'scope': 'paths' if listed else 'all',
		'dryRun': dry,
		'ops': len(hosts),
		'groups': stats['groups'],
		'loose': stats['loose'],
		'loops': stats['loops'],
		'crossings': {'before': stats['crossingsBefore'], 'after': stats['crossingsAfter']},
		'satellites': {h.path: [s.name for s in sats[h]] for h in hosts if sats[h]},
		'renderRigs': rigs,
		'moved': len(moved),
		'nodes': [{'path': m[0].path, 'x': m[1], 'y': m[2], **({'w': m[3], 'h': m[4]} if len(m) == 5 else {})}
			for m in sorted(moved, key=lambda m: m[0].path)],
	}
	if not dry:
		result['overlaps'] = [p for p in _overlapping_pairs(parent) if p[0] in moved_paths or p[1] in moved_paths]
	return result


def _route_tidy(request, response, pars, webServerDAT, **_):
	"""Tidy a network's layout by data flow: wired chains become left-to-right columns with fewer
	crossings and straight wires, separate chains stack top to bottom, unwired ops go into a grid
	underneath, and each op's docked ops and own unwired DATs (shader, callbacks, keys, execute DATs)
	sit in rows below it. Network boxes are refit. Use it after creating, wiring or moving ops,
	unless the developer wants their layout kept (Layout Mode 'keep' refuses without force=true).
	Scope with `paths` to tidy part of a network; `dryRun=true` returns the plan without moving
	anything. One undo step."""
	dry = _bool_param(pars, 'dryRun')
	if not dry:
		_require_write_method(request, '/tidy')
		_require_layout_allowed(webServerDAT.parent(), pars, '/tidy')
	listed = [_resolve_op(p.strip()) for p in (_first_param(pars, 'paths') or '').split(',') if p.strip()]
	parent_param = _first_param(pars, 'parent')
	parent = _resolve_op(parent_param) if parent_param else (listed[0].parent() if listed else _get_current_network())
	if not parent.isCOMP:
		raise BridgeError(f"'{parent.path}' is not a COMP", code='wrong_family')
	stray = [o.path for o in listed if o.parent() != parent]
	if stray:
		raise BridgeError(f'paths must all be children of {parent.path}', code='mixed_parents', paths=stray)
	result = _tidy_run(parent, listed, {webServerDAT.parent()}, _tidy_opts(pars), dry=dry)	# the bridge never moves
	if not dry and len(result['nodes']) > _TIDY_LIST_MAX and not _bool_param(pars, 'nodes'):
		# after a tidy the agent needs the counts and overlaps, not every new coordinate
		result['nodesOmitted'] = len(result.pop('nodes'))
		result['hint'] = 'nodes=true lists every moved op with its new position; GET /bounds has positions too'
	if not dry and _bool_param(pars, 'home'):
		pane = _get_network_editor_pane()
		if pane is not None and pane.owner == parent:
			pane.home()
	result['layoutMode'] = _layout_mode(webServerDAT.parent())
	_ok_json(response, result)


def _auto_tidy(webServerDAT, response, pars):
	"""Layout Mode 'auto': after a structural write, tidy each network it touched, inside the same
	undo step, and report it in the response as autoTidy[]."""
	bridge = webServerDAT.parent()
	parents = {}
	for o in _touched_ops(pars):
		p = o.parent()
		if p is not None and p != bridge and not p.path.startswith(bridge.path + '/'):
			parents[p.path] = p
	done = []
	for p in parents.values():
		try:
			r = _tidy_run(p, [], {bridge}, _tidy_opts({}), touch=False)
			done.append({'parent': p.path, 'moved': r['moved'], 'overlaps': r['overlaps']})
		except BridgeError:
			pass	# nothing to tidy
		except Exception as e:
			done.append({'parent': p.path, 'error': f'{type(e).__name__}: {e}'})
	try:
		data = json.loads(response.get('data') or 'null')
		if isinstance(data, dict):
			data['autoTidy'] = done
			response['data'] = json.dumps(data, default=str)
	except ValueError:
		pass
