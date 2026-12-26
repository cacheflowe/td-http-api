"""Reading the project: network snapshots, diffs, project and UI state, errors, cook cost, parameter
search and catalogs. Everything here is read-only except /select, which sets the editor's selection."""
import fnmatch
import json
import re
import time

from bridge_core import (
	BridgeError, _bool_param, _bounds_of, _describe_par, _first_param, _get_current_network,
	_get_network_editor_pane, _node_summary, _nodes_in_comp, _ok_json, _ok_json_sorted, _ok_text,
	_op_error_state, _overlapping_pairs, _par_json_value, _require_write_method, _resolve_comp, _resolve_op,
)


# ---------------------------------------------------------------------------
# Network description
# ---------------------------------------------------------------------------

def _get_customized_pars(target):
	"""Return {parName: {mode, value, [expr]}} for params that differ from default, mirroring the params dialog's 'Show Custom Only' view."""
	result = {}
	for par in target.pars('*'):
		if par.isDefault or par.hidden:
			continue
		entry = _describe_par(par)
		del entry['name']
		result[par.name] = entry
	return result


_OP_EXPR_PATTERN = re.compile(r"\bop(?:ex)?\(\s*['\"]([^'\"]+)['\"]")


def _as_ref_op(candidate):
	"""Normalize a reference target to an OP. Despite Par.bindMaster being documented as OP-only,
	a parameter bound directly to another parameter (e.g. bindExpr = "op('other1').par.tx") returns
	that Par, not its owning OP - so any bare candidate.path lookup on it fails. Fall back to
	.owner when the candidate looks like a Par (has .owner, no .path of its own)."""
	if candidate is not None and not hasattr(candidate, 'path') and hasattr(candidate, 'owner'):
		candidate = candidate.owner
	return candidate


def _get_op_references(target):
	"""Return dashed-line style references from target to other ops: OP-type params, binds, exports,
	and op()/opex() calls found inside expression-mode parameters."""
	refs = []
	seen = set()

	def add(candidate, kind, par_name):
		candidate = _as_ref_op(candidate)
		if candidate is None or not candidate.valid or candidate is target:
			return
		key = (candidate.path, kind, par_name)
		if key in seen:
			return
		seen.add(key)
		refs.append({'from': target.path, 'to': candidate.path, 'kind': kind, 'par': par_name})

	for par in target.pars('*'):
		if par.hidden or par.isDefault:
			continue
		if par.isOP:
			vals = par.eval()
			for candidate in (vals if isinstance(vals, list) else ([vals] if vals else [])):
				add(candidate, 'opParam', par.name)
		if par.bindMaster:
			add(par.bindMaster, 'bind', par.name)
		if par.exportOP:
			add(par.exportOP, 'export', par.name)
		if par.mode.name == 'EXPRESSION' and par.expr:
			expr_root = target.parent() or target
			for m in _OP_EXPR_PATTERN.finditer(par.expr):
				add(expr_root.op(m.group(1)), 'expression', par.name)

	return refs


def _get_wires(nodes):
	"""Return wired (solid line) connections among the given nodes as {from, to, toInput} dicts."""
	node_paths = {n.path for n in nodes}
	wires = []
	for node in nodes:
		for idx, src in enumerate(node.inputs):
			if src is not None and src.path in node_paths:
				wires.append({'from': src.path, 'to': node.path, 'toInput': idx})
	return wires


def describe_network(comp=None, recursive=False):
	"""Build a lightweight structural map of a network: nodes, wired connections, dashed-line
	references, and customized (non-default) parameters. Node/wire/reference lists are sorted
	deterministically so repeated calls diff cleanly."""
	if comp is None:
		comp = _get_current_network()
	nodes = comp.findChildren(includeUtility=True) if recursive else _nodes_in_comp(comp)

	node_entries = []
	references = []
	for node in nodes:
		entry = {
			'path': node.path,
			'name': node.name,
			'opType': node.opType,
			'family': node.family,
			'nodeX': node.nodeX,
			'nodeY': node.nodeY,
			'nodeWidth': node.nodeWidth,
			'nodeHeight': node.nodeHeight,
		}
		if node.comment:
			entry['comment'] = node.comment
		if node.opType == 'annotateCOMP':
			entry['enclosedOPs'] = sorted(n.path for n in node.enclosedOPs)
		custom = _get_customized_pars(node)
		if custom:
			entry['customPars'] = custom
		node_entries.append(entry)
		references.extend(_get_op_references(node))

	node_entries.sort(key=lambda e: e['path'])
	references.sort(key=lambda r: (r['from'], r['to'], r['kind'], r['par']))
	wires = _get_wires(nodes)
	wires.sort(key=lambda w: (w['to'], w['toInput']))

	return {
		'root': comp.path,
		'nodes': node_entries,
		'wires': wires,
		'references': references,
	}


def _mermaid_id(path):
	return re.sub(r'\W', '_', path)


def network_to_mermaid(comp=None, recursive=False):
	"""Render describe_network() as a Mermaid flowchart: solid arrows for wires, dashed arrows for references."""
	data = describe_network(comp, recursive)
	lines = ['flowchart TD']
	for node in data['nodes']:
		node_id = _mermaid_id(node['path'])
		label = f"{node['name']}\\n[{node['opType']}]"
		if 'customPars' in node:
			label += f"\\nΔ{len(node['customPars'])}"
		lines.append(f'\t{node_id}["{label}"]')
	for wire in data['wires']:
		lines.append(f"\t{_mermaid_id(wire['from'])} --> {_mermaid_id(wire['to'])}")
	for ref in data['references']:
		lines.append(f"\t{_mermaid_id(ref['from'])} -.->|{ref['kind']}| {_mermaid_id(ref['to'])}")
	return '\n'.join(lines)


def _diff_nodes(before_nodes, after_nodes):
	before_by_path = {n['path']: n for n in before_nodes}
	after_by_path = {n['path']: n for n in after_nodes}
	added = sorted(set(after_by_path) - set(before_by_path))
	removed = sorted(set(before_by_path) - set(after_by_path))
	changed = []
	for path in sorted(set(before_by_path) & set(after_by_path)):
		b, a = before_by_path[path], after_by_path[path]
		node_changes = {}
		for key in ('nodeX', 'nodeY', 'nodeWidth', 'nodeHeight', 'opType', 'family', 'name'):
			if b.get(key) != a.get(key):
				node_changes[key] = {'before': b.get(key), 'after': a.get(key)}
		b_pars = b.get('customPars', {})
		a_pars = a.get('customPars', {})
		par_added = sorted(set(a_pars) - set(b_pars))
		par_removed = sorted(set(b_pars) - set(a_pars))
		par_changed = sorted(p for p in (set(a_pars) & set(b_pars)) if a_pars[p] != b_pars[p])
		if par_added or par_removed or par_changed:
			node_changes['customPars'] = {
				'added': {p: a_pars[p] for p in par_added},
				'removed': {p: b_pars[p] for p in par_removed},
				'changed': {p: {'before': b_pars[p], 'after': a_pars[p]} for p in par_changed},
			}
		if node_changes:
			changed.append({'path': path, 'changes': node_changes})
	return {'added': added, 'removed': removed, 'changed': changed}


def _diff_edges(before_edges, after_edges, key_fields):
	def key(e):
		return tuple(e[f] for f in key_fields)
	before_by_key = {key(e): e for e in before_edges}
	after_by_key = {key(e): e for e in after_edges}
	added = [after_by_key[k] for k in sorted(after_by_key.keys() - before_by_key.keys())]
	removed = [before_by_key[k] for k in sorted(before_by_key.keys() - after_by_key.keys())]
	return {'added': added, 'removed': removed}


def diff_networks(before, after):
	"""Structural diff between two describe_network() snapshots: added/removed/changed nodes,
	and added/removed wires and references. Both inputs must be full snapshot dicts, not paths."""
	return {
		'nodes': _diff_nodes(before.get('nodes', []), after.get('nodes', [])),
		'wires': _diff_edges(before.get('wires', []), after.get('wires', []), ('from', 'to', 'toInput')),
		'references': _diff_edges(before.get('references', []), after.get('references', []), ('from', 'to', 'kind', 'par')),
	}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

_COMPACT_STR = 120	# longest string value /network shows before cutting it


def _compact_value(v):
	if isinstance(v, str) and len(v) > _COMPACT_STR:
		return f'{v[:_COMPACT_STR]}...(+{len(v) - _COMPACT_STR} chars)'
	return v


def _compact_node(n):
	"""A node entry without what its path or type already say or the agent rarely needs:
	name/family (from path/opType) and size (/bounds, fields=, detail=full). Non-default pars become
	{par: value} with long strings cut; a par that isn't a plain constant is {mode, expr?} instead,
	and its evaluated value is left out (read it with /par)."""
	out = {k: n[k] for k in ('path', 'opType', 'nodeX', 'nodeY', 'comment', 'enclosedOPs') if k in n}
	pars = {}
	for name, p in (n.get('customPars') or {}).items():
		if p.get('mode') == 'CONSTANT':
			pars[name] = _compact_value(p.get('value'))
		else:
			e = {'mode': p.get('mode')}
			if 'expr' in p:
				e['expr'] = _compact_value(p['expr'])
			else:
				e['value'] = _compact_value(p.get('value'))
			pars[name] = e
	if pars:
		out['pars'] = pars
	return out


def _route_network(request, response, pars, **_):
	"""Nodes, wires, references and non-default pars of a COMP (default: the network open in the
	editor). recursive=true walks the subtree. limit/offset page the nodes (default limit 300).
	Nodes are compact by default (path, opType, position, `pars` of non-default values with long
	strings cut); detail=full gives every node the full entry (name, family, size, customPars with
	mode/value/expr). fields=name,opType,... picks entries from the full shape. overlaps=true lists
	overlapping node pairs, graph=true adds a topological order and cycle check over the wires."""
	comp = _resolve_comp(pars)
	recursive = _bool_param(pars, 'recursive')
	data = describe_network(comp, recursive)
	nodes = data['nodes']
	limit = int(_first_param(pars, 'limit', '300'))
	offset = int(_first_param(pars, 'offset', '0'))
	page = nodes[offset:offset + limit]
	shown = {n['path'] for n in page}
	data['totalNodes'] = len(nodes)
	data['offset'] = offset
	data['truncated'] = offset + len(page) < len(nodes)
	data['nodes'] = page
	if data['truncated'] or offset:
		data['wires'] = [w for w in data['wires'] if w['from'] in shown or w['to'] in shown]
		data['references'] = [r for r in data['references'] if r['from'] in shown]
	fields = _first_param(pars, 'fields')
	if fields:
		keep = {'path'} | {f.strip() for f in fields.split(',')}
		data['nodes'] = [{k: v for k, v in n.items() if k in keep} for n in data['nodes']]
	elif _first_param(pars, 'detail', 'compact') != 'full':
		data['nodes'] = [_compact_node(n) for n in data['nodes']]
	if _bool_param(pars, 'overlaps'):
		data['overlaps'] = _overlapping_pairs(comp or _get_current_network())
	if _bool_param(pars, 'graph'):
		names = [n['path'] for n in nodes]
		order, _, cycle, _ = _topo_layers(names, [(w['from'], w['to']) for w in data['wires']])
		data['graph'] = {'order': order, 'hasCycles': bool(cycle), 'cycleNodes': cycle}
	_ok_json_sorted(response, data)


def _route_project(request, response, pars, **_):
	"""Project and UI state in one call: name, folder, fps, build, frame, perform mode, and every
	pane (type, owner COMP, view position/zoom, current/selected ops)."""
	panes = []
	for p in ui.panes:
		entry = {'name': p.name, 'type': p.type.name, 'id': p.id}
		owner = getattr(p, 'owner', None)
		if owner is not None:
			entry['owner'] = owner.path
			entry['selected'] = [n.path for n in owner.selectedChildren]
			cur = owner.currentChild
			if cur is not None:
				entry['current'] = cur.path
		for attr in ('x', 'y', 'zoom'):
			if hasattr(p, attr):
				entry[attr] = round(float(getattr(p, attr)), 2)
		panes.append(entry)
	_ok_json(response, {
		'name': project.name, 'folder': project.folder, 'saveVersion': project.saveVersion,
		'build': app.build, 'version': app.version, 'cookRate': project.cookRate, 'realTime': project.realTime,
		'frame': absTime.frame, 'seconds': round(absTime.seconds, 3), 'performMode': ui.performMode,
		'currentPane': ui.panes.current.name if ui.panes.current else None, 'panes': panes,
	})


def _route_network_mmd(request, response, pars, **_):
	comp = _resolve_comp(pars)
	recursive = _bool_param(pars, 'recursive')
	_ok_text(response, network_to_mermaid(comp, recursive))


def _route_selected(request, response, pars, **_):
	comp_path = _first_param(pars, 'path')
	comp = _resolve_op(comp_path) if comp_path else _get_current_network()
	_ok_json(response, [_node_summary(n) for n in comp.selectedChildren])


def _route_select(request, response, pars, **_):
	"""Set the TD UI's node selection (and optionally home the network editor on it) so an
	agent can direct the user's attention to specific nodes - the write-side mirror of /selected."""
	_require_write_method(request, '/select')
	paths_param = _first_param(pars, 'paths') or _first_param(pars, 'path')
	if not paths_param:
		raise ValueError("missing required 'path' or 'paths' query parameter")
	nodes = [_resolve_op(p.strip()) for p in paths_param.split(',') if p.strip()]
	parent = nodes[0].parent()
	for child in _nodes_in_comp(parent):
		if child.selected:
			child.selected = False
	for n in nodes:
		n.selected = True
	nodes[0].current = True
	if _bool_param(pars, 'home', True):
		pane = _get_network_editor_pane()
		if pane is not None:
			pane.owner = parent
			pane.homeSelected(zoom=_bool_param(pars, 'zoom', True))
	_ok_json(response, [_node_summary(n) for n in nodes])


def _route_cookstats(request, response, pars, **_):
	"""Read-only cook-cost snapshot for a subtree, scan-style like /errors (path/family/recursive
	or an explicit paths list) instead of /health's fixed comma-separated 'nodes' list. Intended for
	client-side before/after diffing around a state change (call once, trigger the change, call again,
	diff the two responses) - deliberately does NOT sleep/wait server-side, since this callback runs
	on TD's main thread and a blocking sleep here would freeze the whole UI for its duration."""
	paths_param = _first_param(pars, 'paths') or _first_param(pars, 'path')
	family = _first_param(pars, 'family')
	if paths_param and not family and not _first_param(pars, 'recursive'):
		targets = [_resolve_op(p.strip()) for p in paths_param.split(',') if p.strip()]
	else:
		comp = _resolve_op(paths_param) if paths_param else _get_current_network()
		recursive = _bool_param(pars, 'recursive')
		nodes = comp.findChildren(includeUtility=True) if recursive else _nodes_in_comp(comp)
		if family:
			nodes = [n for n in nodes if n.family == family]
		targets = nodes
	stats = [{
		'path': n.path,
		'opType': n.opType,
		'totalCooks': n.totalCooks,
		'cpuCookTime': n.cpuCookTime,
		'gpuCookTime': n.gpuCookTime,
		'cookedThisFrame': n.cookedThisFrame,
	} for n in targets]
	_ok_json(response, {'sampledAt': time.time(), 'nodes': stats})


def _route_parsearch(request, response, pars, **_):
	"""Find parameters under a COMP by name, value or expression glob (case-insensitive):
	?path=/project1&name=*file*&value=*.mp4&expr=*absTime*&recursive=true&limit=100."""
	import fnmatch
	root = _resolve_op(_first_param(pars, 'path')) if _first_param(pars, 'path') else _get_current_network()
	name_glob = (_first_param(pars, 'name') or '').lower()
	value_glob = (_first_param(pars, 'value') or '').lower()
	expr_glob = (_first_param(pars, 'expr') or '').lower()
	if not (name_glob or value_glob or expr_glob):
		raise BridgeError("give at least one of name, value or expr (globs, e.g. value=*.mp4)", code='missing_param')
	limit = int(_first_param(pars, 'limit', '100'))
	nodes = root.findChildren(includeUtility=False) if _bool_param(pars, 'recursive', True) else _nodes_in_comp(root)
	matches, truncated = [], False
	for node in nodes:
		for par in node.pars('*'):
			if par.hidden:
				continue
			if name_glob and not (fnmatch.fnmatch(par.name.lower(), name_glob) or fnmatch.fnmatch(par.label.lower(), name_glob)):
				continue
			if expr_glob and not (par.expr and fnmatch.fnmatch(par.expr.lower(), expr_glob)):
				continue
			if value_glob:
				val = _par_json_value(par)
				if not fnmatch.fnmatch(str(val).lower(), value_glob):
					continue
			if len(matches) >= limit:
				truncated = True
				break
			entry = _describe_par(par)
			entry['path'] = node.path
			matches.append(entry)
		if truncated:
			break
	_ok_json(response, {'root': root.path, 'count': len(matches), 'truncated': truncated, 'matches': matches})


def _topo_layers(names, edges):
	"""Longest-path layering of a DAG given as names + (from, to) edges. Returns (order, column,
	cycle_nodes); nodes in feedback loops are placed right of their ranked inputs."""
	index = {n: i for i, n in enumerate(names)}
	succ = {n: [] for n in names}
	pred = {n: [] for n in names}
	indeg = {n: 0 for n in names}
	for a, b in dict.fromkeys(e for e in edges if e[0] in index and e[1] in index and e[0] != e[1]):
		succ[a].append(b)
		pred[b].append(a)
		indeg[b] += 1
	queue = sorted((n for n in names if indeg[n] == 0), key=index.get)
	work = dict(indeg)
	order = []
	while queue:
		u = queue.pop(0)
		order.append(u)
		for v in succ[u]:
			work[v] -= 1
			if work[v] == 0:
				queue.append(v)
		queue.sort(key=index.get)
	cycle = [n for n in names if n not in set(order)]
	col = {n: 0 for n in names}
	for u in order + cycle:
		for v in succ[u]:
			if v not in cycle or u not in cycle:
				col[v] = max(col[v], col[u] + 1)
	return order + cycle, col, cycle, pred


def _route_bounds(request, response, pars, **_):
	paths_param = _first_param(pars, 'paths')
	comp_path = _first_param(pars, 'path')
	if paths_param:
		targets = [_resolve_op(p.strip()) for p in paths_param.split(',') if p.strip()]
	else:
		comp = _resolve_op(comp_path) if comp_path else _get_current_network()
		targets = _nodes_in_comp(comp)
	if not targets:
		raise ValueError("no nodes found to compute bounds for")
	_ok_json(response, _bounds_of(targets))


def _route_errors(request, response, pars, **_):
	paths_param = _first_param(pars, 'paths')
	recursive = _bool_param(pars, 'recursive')
	if paths_param:
		# explicit targets: always return full state (errors AND clean), so a caller
		# checking "did my fix resolve this" gets an explicit confirmation, not silence.
		targets = [_resolve_op(p.strip()) for p in paths_param.split(',') if p.strip()]
		force = _bool_param(pars, 'force', True)
	else:
		comp_path = _first_param(pars, 'path')
		comp = _resolve_op(comp_path) if comp_path else _get_current_network()
		targets = comp.findChildren(includeUtility=True) if recursive else _nodes_in_comp(comp)
		# Network boxes are COMPs with their own internal ops; their errors are TD's business.
		targets = [n for n in targets if not any(a.OPType == 'annotateCOMP' for a in _ancestors(n, comp))]
		force = _bool_param(pars, 'force', False)
	if force:
		for n in targets:
			n.cook(force=True)
	results = [_op_error_state(n) for n in targets]
	if not paths_param and not _bool_param(pars, 'all'):
		results = [r for r in results if r['errors'] or r['warnings']]
	for r in results:
		_attach_compile_log(r)
	_ok_json(response, results)


def _ancestors(n, stop):
	"""Parents of n up to (not including) stop."""
	out, p = [], n.parent()
	while p is not None and p != stop and p.path != '/':
		out.append(p)
		p = p.parent()
	return out


def _attach_compile_log(result):
	"""GLSL ops report a bare 'compile error'; the actual shader log lives in their info DAT.
	Attach it so an agent can fix the shader without a second call."""
	if not (result['errors'] or result['warnings']):
		return
	n = op(result['path'])
	if n is None or not n.OPType.startswith('glsl'):
		return
	try:
		info = n.parent().create(infoDAT, '_tdapi_glsl_info')
		try:
			info.par.op = n
			info.cook(force=True)
			text = info.text.strip()
		finally:
			info.destroy()
		if text:
			result['compileLog'] = text[-4000:]
	except Exception as e:
		result['compileLog'] = f'(could not read the GLSL info log: {e})'


def _route_diff(request, response, pars, **_):
	_require_write_method(request, '/diff')
	body = request.get('data', '') or ''
	try:
		payload = json.loads(body)
	except Exception as e:
		raise ValueError(f"body must be JSON: {e}")
	before = payload.get('before')
	after = payload.get('after')
	if before is None or after is None:
		raise ValueError("body must be JSON with both 'before' and 'after' network snapshots (each a /network response)")
	_ok_json_sorted(response, diff_networks(before, after))


def _route_pars(request, response, pars, **_):
	"""GET /pars?path=<node> returns exhaustive parameter catalog for that node."""
	target = _resolve_op(_first_param(pars, 'path'))
	result = {}
	for par in target.pars('*'):
		entry = {
			'label': par.label,
			'page': par.page.name if hasattr(par, 'page') and par.page else None,
			'mode': par.mode.name,
			'default': _par_json_value(par) if par.isDefault else None,
		}
		if par.isOP:
			entry['isOP'] = True
		if par.isInt:
			entry['isInt'] = True
		elif par.isFloat:
			entry['isFloat'] = True
		elif par.isToggle:
			entry['isToggle'] = True
		elif par.isMenu:
			entry['isMenu'] = True
			try:
				entry['menuNames'] = par.menuNames
				entry['menuLabels'] = par.menuLabels
			except Exception:
				pass
		result[par.name] = entry
	_ok_json_sorted(response, result)
