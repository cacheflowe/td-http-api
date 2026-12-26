"""Changing the project: ops, wires, parameters, DAT text, flags, /build, /delete and /run."""
import io
import os
import re
import sys
import traceback

from bridge_core import (
	BridgeError, MethodNotAllowedError, _KNOWN_OP_FLAGS, _body_json, _body_text, _bool_param,
	_coerce_par_value, _comp_par, _describe_par, _first_param, _get_current_network, _get_par,
	_node_summary, _nodes_in_comp, _ok_json, _ok_text, _par_json_value, _require_write_method,
	_resolve_inputs, _resolve_op, _suggest, _touch,
)
from bridge_help import _all_op_types
from bridge_layout import _auto_place, _create_annotation, _move_node, _tidy_opts, _tidy_run


def _route_insert(request, response, pars, **_):
	"""Splice a new node into an existing connection: create opType, wire the current source of
	dest's input into it, and wire it into dest - shifting dest and everything to its right to
	make room. Identifies the connection by dest 'path' + 'input' index (default 0)."""
	_require_write_method(request, '/insert')
	dest = _resolve_op(_first_param(pars, 'path'))
	op_type = _first_param(pars, 'opType')
	if not op_type:
		raise ValueError("missing required 'opType' query parameter")
	input_index = int(_first_param(pars, 'input', '0'))
	parent = dest.parent()
	connectors = dest.inputConnectors
	if input_index >= len(connectors):
		raise ValueError(f"input index {input_index} out of range for '{dest.path}' ({len(connectors)} input connectors)")
	conns = connectors[input_index].connections
	src = conns[0].owner if conns else None
	orig_x, orig_y = dest.nodeX, dest.nodeY
	shift = 200
	for sib in _nodes_in_comp(parent):
		if sib.nodeX >= orig_x:
			sib.nodeX += shift
	name = _first_param(pars, 'name')
	new_node = parent.create(op_type, name) if name else parent.create(op_type)
	new_node.viewer = True
	new_node.nodeX = orig_x
	new_node.nodeY = orig_y
	if src is not None:
		new_node.setInputs([src])
	current_inputs = []
	for conn in dest.inputConnectors:
		c = conn.connections
		current_inputs.append(c[0].owner if c else None)
	current_inputs[input_index] = new_node
	dest.setInputs(current_inputs)
	_touch(new_node)
	_ok_json(response, {
		'inserted': _node_summary(new_node),
		'source': src.path if src else None,
		'dest': dest.path,
		'input': input_index,
	})


def _dat_file_path(dat):
	"""Absolute path of a file-synced DAT's file, or None if it isn't synced."""
	if not getattr(dat.par, 'syncfile', None) or not dat.par.syncfile.eval():
		return None
	rel = dat.par.file.eval()
	if not rel:
		return None
	return (rel if os.path.isabs(rel) else os.path.join(project.folder, rel)).replace('\\', '/')


def _write_dat_text(dat, text):
	"""Set a text DAT's content. For a file-synced DAT, write the file (keeping its line endings)
	and reload, instead of setting dat.text and relying on the sync-back -- that path once
	overwrote td_http_api.py with the repr() of its own bytes."""
	path = _dat_file_path(dat)
	if path is None:
		dat.text = text
		return None
	newline = '\n'
	if os.path.isfile(path):
		with open(path, 'rb') as f:
			newline = '\r\n' if b'\r\n' in f.read(65536) else '\n'
	normalized = text.replace('\r\n', '\n')
	with open(path, 'w', encoding='utf-8', newline=newline) as f:
		f.write(normalized)
	dat.par.loadonstartpulse.pulse()
	return path


def _project_relative_file(rel):
	"""Resolve a path for /dat file mode, refusing anything outside the project folder."""
	root = os.path.realpath(project.folder)
	full = os.path.realpath(rel if os.path.isabs(rel) else os.path.join(root, rel))
	if os.path.commonpath([root, full]) != root:
		raise BridgeError(f"'{rel}' is outside the project folder", code='path_outside_project', projectFolder=root)
	return full


def _route_dat(request, response, pars, **_):
	"""Read or edit a DAT. GET returns JSON (text, or table rows with offset/limit); format=raw gives
	the bare text. POST mode=replace (default: raw body = new content), mode=edit (JSON
	{old, new, replaceAll}), mode=rows (JSON {rows: [[...]]}) or mode=file (JSON {file, text?})."""
	target = _resolve_op(_first_param(pars, 'path'))
	if not target.isDAT:
		raise BridgeError(f"'{target.path}' is not a DAT (family={target.family})", code='wrong_family', family=target.family)
	if request['method'] in ('POST', 'PUT'):
		_dat_write(target, request, pars, response)
		return
	if _first_param(pars, 'format') == 'raw':
		_ok_text(response, target.csv if target.isTable else target.text)
		return
	info = {'path': target.path, 'opType': target.OPType, 'editable': target.isEditable}
	file_path = _dat_file_path(target)
	if file_path:
		info['syncFile'] = file_path
	if target.isTable:
		offset = int(_first_param(pars, 'offset', '0'))
		limit = int(_first_param(pars, 'limit', '500'))
		rows = [[c.val for c in target.row(r)] for r in range(offset, min(target.numRows, offset + limit))]
		info.update({'kind': 'table', 'numRows': target.numRows, 'numCols': target.numCols,
			'offset': offset, 'rows': rows, 'truncated': offset + len(rows) < target.numRows})
	else:
		text = target.text
		info.update({'kind': 'text', 'length': len(text), 'lines': text.count('\n') + 1 if text else 0, 'text': text})
	_ok_json(response, info)


def _dat_write(target, request, pars, response):
	if not target.isEditable:
		raise BridgeError(f"'{target.path}' is not editable (its content is generated)", code='not_editable')
	mode = _first_param(pars, 'mode', 'replace')
	result = {'path': target.path, 'mode': mode}
	if mode == 'replace':
		body = _body_text(request)
		if target.isTable:
			target.csv = body
		else:
			result['wroteFile'] = _write_dat_text(target, body)
		result['length'] = len(body)
	elif mode == 'edit':
		spec = _body_json(request)
		old, new = spec.get('old'), spec.get('new')
		if not isinstance(old, str) or not isinstance(new, str) or not old:
			raise BridgeError("mode=edit needs JSON {\"old\": \"...\", \"new\": \"...\"} with a non-empty old", code='invalid_edit')
		text = target.text.replace('\r\n', '\n')
		old_n, new_n = old.replace('\r\n', '\n'), new.replace('\r\n', '\n')
		count = text.count(old_n)
		if count == 0:
			raise BridgeError(f"'old' text not found in {target.path}", code='no_match',
				hint='Copy the exact text (whitespace included) from GET /dat; tabs vs spaces matter.')
		if count > 1 and not spec.get('replaceAll'):
			raise BridgeError(f"'old' text occurs {count} times in {target.path}", code='ambiguous_match', count=count,
				hint='Include more surrounding lines so it is unique, or pass "replaceAll": true.')
		text = text.replace(old_n, new_n) if spec.get('replaceAll') else text.replace(old_n, new_n, 1)
		result['wroteFile'] = _write_dat_text(target, text)
		result['replacements'] = count if spec.get('replaceAll') else 1
	elif mode == 'rows':
		if not target.isTable:
			raise BridgeError(f"mode=rows needs a table DAT; '{target.path}' is text", code='wrong_dat_kind')
		rows = (_body_json(request) or {}).get('rows')
		if not isinstance(rows, list) or not all(isinstance(r, list) for r in rows):
			raise BridgeError('mode=rows needs JSON {"rows": [[...], ...]}', code='invalid_rows')
		target.clear()
		for r in rows:
			target.appendRow([str(c) for c in r])
		result['numRows'] = target.numRows
	elif mode == 'file':
		spec = _body_json(request)
		rel = spec.get('file')
		if not rel:
			raise BridgeError('mode=file needs JSON {"file": "relative/path.py", "text": "..."}', code='missing_file')
		full = _project_relative_file(rel)
		if 'text' in spec:
			os.makedirs(os.path.dirname(full), exist_ok=True)
			with open(full, 'w', encoding='utf-8', newline='\n') as f:
				f.write(spec['text'])
		elif not os.path.isfile(full):
			raise BridgeError(f"'{rel}' doesn't exist; pass \"text\" to create it", code='file_not_found')
		target.par.file = os.path.relpath(full, project.folder).replace('\\', '/')
		target.par.syncfile = True
		ext = os.path.splitext(full)[1].lower()
		lang = {'.py': 'python', '.glsl': 'glsl', '.frag': 'glsl', '.vert': 'glsl', '.json': 'json',
			'.xml': 'xml', '.txt': 'text', '.md': 'text'}.get(ext)
		if lang and getattr(target.par, 'language', None) is not None:
			try:
				target.par.language = lang
			except Exception:
				pass
		target.par.loadonstartpulse.pulse()
		result.update({'file': target.par.file.eval(), 'syncFile': True})
	else:
		raise BridgeError(f"unknown mode '{mode}'", code='invalid_mode', validValues=['replace', 'edit', 'rows', 'file'])
	_touch(target)
	_ok_json(response, result)


# ---------------------------------------------------------------------------
# Parameters: single and batch get/set, pulse, search, custom parameter editing
# ---------------------------------------------------------------------------

def _describe_par_full(par, include_menus=False):
	entry = _describe_par(par)
	entry['label'] = par.label
	entry['style'] = par.style
	if not par.isDefault:
		entry['default'] = par.default if not par.isOP else None
	else:
		entry['isDefault'] = True
	if par.bindExpr:
		entry['bindExpr'] = par.bindExpr
	if include_menus and par.isMenu:
		entry['menuNames'] = list(par.menuNames)
		entry['menuLabels'] = list(par.menuLabels)
	return entry


def _set_one_par(target, name, spec):
	"""Apply one batch-set spec to target. spec is a value, a list (tuplet: 't': [1, 2, 3]), or a
	dict {value|expr|reset|unbind|pulse|bindExpr}. Returns list of par names touched."""
	if isinstance(spec, list):
		group = target.parGroup[name] if hasattr(target, 'parGroup') else None
		if group is None:
			raise BridgeError(f"'{name}' is not a parameter tuplet on '{target.path}' (lists set tuplets like t: [x, y, z])",
				code='not_a_tuplet', path=target.path, par=name,
				suggestions=_suggest(name, [g.name for g in target.parGroups]) or None)
		if len(spec) != len(group):
			raise BridgeError(f"'{name}' has {len(group)} components, got {len(spec)} values", code='wrong_tuplet_size',
				size=len(group))
		for p, v in zip(group, spec):
			p.val = _coerce_par_value(p, v)
		return [p.name for p in group]
	par = _get_par(target, name)
	if not isinstance(spec, dict):
		par.val = _coerce_par_value(par, spec)
		return [par.name]
	if spec.get('reset'):
		par.reset()
	elif spec.get('unbind'):
		if par.bindExpr:
			par.bindExpr = ''
		par.mode = ParMode.CONSTANT
	elif spec.get('pulse'):
		par.pulse()
	elif 'expr' in spec:
		par.expr = spec['expr']
		par.mode = ParMode.EXPRESSION
	elif 'bindExpr' in spec:
		par.bindExpr = spec['bindExpr']
		par.mode = ParMode.BIND
	elif 'value' in spec:
		par.val = _coerce_par_value(par, spec['value'])
	else:
		raise BridgeError(f"don't know how to apply {spec!r} to '{name}'", code='invalid_spec',
			validKeys=['value', 'expr', 'bindExpr', 'reset', 'unbind', 'pulse'])
	return [par.name]


def _route_par(request, response, pars, **_):
	"""Read or set parameters. Single: ?path&par (+ value/expr/reset/unbind on POST). Batch read:
	?paths=a,b&pars=t*,file (globs). Batch set: POST a JSON body {"set": {"<path>": {"<par>":
	value | [tuplet] | {"expr"|"bindExpr"|"reset"|"unbind"|"pulse"}}}} -- partial failures are
	reported per par, everything else is applied."""
	writing = request['method'] in ('POST', 'PUT')
	body = _body_text(request).strip() if writing else ''
	if writing and body.startswith('{'):
		spec = _body_json(request).get('set')
		if not isinstance(spec, dict):
			raise BridgeError('batch set needs JSON {"set": {"<op path>": {"<par>": <value>, ...}}}', code='invalid_batch')
		results, ok = {}, True
		for path, par_specs in spec.items():
			entry = {'set': [], 'errors': []}
			results[path] = entry
			try:
				target = _resolve_op(path)
			except BridgeError as e:
				entry['errors'].append({'error': str(e), 'code': e.code, **e.details})
				ok = False
				continue
			for name, value in (par_specs or {}).items():
				try:
					entry['set'].extend(_set_one_par(target, name, value))
				except BridgeError as e:
					entry['errors'].append({'par': name, 'error': str(e), 'code': e.code, **e.details})
					ok = False
				except Exception as e:
					entry['errors'].append({'par': name, 'error': f'{type(e).__name__}: {e}', 'code': 'set_failed'})
					ok = False
			_touch(target)
		_ok_json(response, {'ok': ok, 'results': results})
		return

	paths = _first_param(pars, 'paths')
	if paths and not writing:
		patterns = (_first_param(pars, 'pars') or '*').split(',')
		include_defaults = _bool_param(pars, 'includeDefaults')
		include_menus = _bool_param(pars, 'includeMenus')
		out = {}
		for path in [p.strip() for p in paths.split(',') if p.strip()]:
			target = _resolve_op(path)
			found = {}
			for pattern in patterns:
				for par in target.pars(pattern.strip()):
					if par.hidden or (par.isDefault and not include_defaults and pattern.strip() in ('*', '')):
						continue
					found[par.name] = _describe_par_full(par, include_menus)
			out[target.path] = found
		_ok_json(response, {'ops': out})
		return

	target = _resolve_op(_first_param(pars, 'path'))
	par_name = _first_param(pars, 'par')
	if not par_name:
		raise BridgeError("missing required 'par' query parameter", code='missing_param', param='par')
	if writing:
		expr = _first_param(pars, 'expr')
		raw_value = _first_param(pars, 'value')
		if _bool_param(pars, 'reset'):
			_set_one_par(target, par_name, {'reset': True})
		elif _bool_param(pars, 'unbind'):
			_set_one_par(target, par_name, {'unbind': True})
		elif expr is not None:
			_set_one_par(target, par_name, {'expr': expr})
		elif raw_value is not None:
			_set_one_par(target, par_name, {'value': raw_value})
		else:
			raise BridgeError("POST /par needs 'value', 'expr', 'reset=true' or 'unbind=true' (or a JSON batch body)",
				code='missing_param')
		_touch(target)
	par = _get_par(target, par_name)
	_ok_json(response, _describe_par_full(par, include_menus=_bool_param(pars, 'includeMenus')))


def _route_pulse(request, response, pars, **_):
	"""Pulse a pulse-style parameter (Reload, Resetpulse, custom pulse buttons): POST ?path&par."""
	_require_write_method(request, '/pulse')
	target = _resolve_op(_first_param(pars, 'path'))
	par = _get_par(target, _first_param(pars, 'par'))
	if not par.isPulse and not par.isMomentary:
		raise BridgeError(f"'{par.name}' is a {par.style} par, not a pulse", code='not_a_pulse', style=par.style)
	par.pulse()
	_touch(target)
	_ok_json(response, {'path': target.path, 'par': par.name, 'pulsed': True})


_CUSTOM_PAR_STYLES = ('Float', 'Int', 'Str', 'StrMenu', 'Menu', 'Toggle', 'Pulse', 'Momentary', 'Header',
	'XY', 'XYZ', 'XYZW', 'WH', 'UV', 'UVW', 'RGB', 'RGBA', 'File', 'FileSave', 'Folder', 'Python',
	'OP', 'COMP', 'Object', 'PanelCOMP', 'TOP', 'CHOP', 'SOP', 'MAT', 'DAT', 'POP')
_SIZED_STYLES = ('Float', 'Int')
_PAR_ATTRS = ('label', 'default', 'min', 'max', 'normMin', 'normMax', 'clampMin', 'clampMax', 'help',
	'readOnly', 'enable', 'menuNames', 'menuLabels', 'section', 'startSection')


def _custom_par_info(par):
	info = {'name': par.name, 'label': par.label, 'style': par.style, 'value': _par_json_value(par)}
	if par.isNumber:
		info.update({'default': par.default, 'min': par.min, 'max': par.max, 'normMin': par.normMin,
			'normMax': par.normMax, 'clampMin': par.clampMin, 'clampMax': par.clampMax})
	elif not par.isOP:
		info['default'] = par.default
	if par.isMenu:
		info['menuNames'] = list(par.menuNames)
		info['menuLabels'] = list(par.menuLabels)
	if par.help:
		info['help'] = par.help
	if par.readOnly:
		info['readOnly'] = True
	if par.mode.name == 'EXPRESSION':
		info['expr'] = par.expr
	return info


def _route_custompars(request, response, pars, **_):
	"""List or edit a COMP's custom parameters. GET ?path -> pages and pars. POST ?path with JSON
	{"actions": [{"action": "add"|"edit"|"delete"|"addpage"|"deletepage"|"renamepage"|"sort", ...}]}.
	Every action is validated before anything changes, so a bad batch leaves the COMP untouched."""
	comp = _resolve_op(_first_param(pars, 'path'))
	if not comp.isCOMP:
		raise BridgeError(f"'{comp.path}' is not a COMP; only COMPs have custom parameters", code='wrong_family')
	if request['method'] not in ('POST', 'PUT'):
		_ok_json(response, {'path': comp.path, 'pages': [
			{'page': pg.name, 'pars': [_custom_par_info(p) for p in pg.pars]} for pg in comp.customPages]})
		return
	actions = (_body_json(request) or {}).get('actions')
	if not isinstance(actions, list) or not actions:
		raise BridgeError('POST /custompars needs JSON {"actions": [...]}', code='invalid_actions')
	_validate_custom_actions(comp, actions)
	done = []
	for a in actions:
		done.append(_apply_custom_action(comp, a))
	_touch(comp)
	_ok_json(response, {'path': comp.path, 'applied': done,
		'pages': [{'page': pg.name, 'pars': [p.name for p in pg.pars]} for pg in comp.customPages]})


def _validate_custom_actions(comp, actions):
	pages = {pg.name for pg in comp.customPages}
	existing = {p.name for p in comp.customPars}
	errors = []
	for i, a in enumerate(actions):
		kind = a.get('action')
		name = a.get('name')
		where = f'actions[{i}] ({kind} {name or a.get("page", "")})'
		if kind == 'add':
			style = a.get('style')
			if style not in _CUSTOM_PAR_STYLES:
				errors.append({'at': where, 'code': 'invalid_style', 'error': f"style '{style}' is not a custom par style",
					'validValues': list(_CUSTOM_PAR_STYLES), 'suggestions': _suggest(style, _CUSTOM_PAR_STYLES) or None})
			if not name or not re.fullmatch(r'[A-Z][a-z0-9]*', name):
				errors.append({'at': where, 'code': 'invalid_name',
					'error': f"custom par names must be a capital letter then lowercase letters/digits (e.g. 'Speed', 'Port2'), got {name!r}"})
			elif name in existing and not a.get('replace'):
				errors.append({'at': where, 'code': 'par_exists', 'error': f"'{name}' already exists; use edit, or pass replace: true"})
			if not a.get('page'):
				errors.append({'at': where, 'code': 'missing_page', 'error': 'add needs a page (created if missing)'})
			if a.get('size') and style not in _SIZED_STYLES:
				errors.append({'at': where, 'code': 'invalid_size', 'error': 'size only applies to Float and Int'})
			existing.add(name)
			pages.add(a.get('page'))
		elif kind in ('edit', 'delete'):
			if name not in existing:
				errors.append({'at': where, 'code': 'par_not_found', 'error': f"no custom par '{name}'",
					'suggestions': _suggest(name, existing) or None})
			if kind == 'edit':
				unknown = [k for k in a if k not in ('action', 'name', 'value', 'expr') + _PAR_ATTRS]
				if unknown:
					errors.append({'at': where, 'code': 'invalid_field', 'error': f'unknown fields {unknown}',
						'validValues': list(_PAR_ATTRS) + ['value', 'expr']})
			else:
				existing.discard(name)
		elif kind in ('deletepage', 'renamepage', 'sort'):
			if a.get('page') not in pages:
				errors.append({'at': where, 'code': 'page_not_found', 'error': f"no custom page '{a.get('page')}'",
					'suggestions': _suggest(a.get('page'), pages) or None})
			if kind == 'renamepage' and not a.get('to'):
				errors.append({'at': where, 'code': 'missing_param', 'error': 'renamepage needs "to"'})
			if kind == 'sort' and not isinstance(a.get('order'), list):
				errors.append({'at': where, 'code': 'missing_param', 'error': 'sort needs "order": [par names]'})
			if kind == 'deletepage':
				pages.discard(a.get('page'))
			if kind == 'renamepage':
				pages.discard(a.get('page'))
				pages.add(a.get('to'))
		elif kind == 'addpage':
			if not a.get('page'):
				errors.append({'at': where, 'code': 'missing_page', 'error': 'addpage needs a page name'})
			pages.add(a.get('page'))
		else:
			errors.append({'at': where, 'code': 'invalid_action', 'error': f"unknown action {kind!r}",
				'validValues': ['add', 'edit', 'delete', 'addpage', 'deletepage', 'renamepage', 'sort']})
	if errors:
		raise BridgeError(f'{len(errors)} invalid action(s); nothing was changed', code='invalid_actions', errors=errors)


def _apply_par_attrs(par_group, a):
	for p in par_group:
		for attr in _PAR_ATTRS:
			if attr in a and attr not in ('menuNames', 'menuLabels'):
				setattr(p, attr, a[attr])
		# An agent's "min 0, max 10" means the slider range too, unless it set normMin/normMax.
		if 'min' in a and 'normMin' not in a and p.isNumber:
			p.normMin = a['min']
		if 'max' in a and 'normMax' not in a and p.isNumber:
			p.normMax = a['max']
		if 'menuNames' in a:
			p.menuNames = a['menuNames']
			p.menuLabels = a.get('menuLabels', a['menuNames'])
		elif 'menuLabels' in a:
			p.menuLabels = a['menuLabels']
	if 'value' in a:
		vals = a['value'] if isinstance(a['value'], list) else [a['value']] * len(par_group)
		for p, v in zip(par_group, vals):
			p.val = _coerce_par_value(p, v)
	if 'expr' in a:
		for p in par_group:
			p.expr = a['expr']


def _apply_custom_action(comp, a):
	kind = a['action']
	if kind in ('add', 'addpage'):
		page = next((pg for pg in comp.customPages if pg.name == a['page']), None) or comp.appendCustomPage(a['page'])
		if kind == 'addpage':
			return f"page {a['page']}"
		method = getattr(page, f"append{a['style']}")
		kwargs = {'label': a.get('label', a['name'])}
		if a['style'] in _SIZED_STYLES and a.get('size'):
			kwargs['size'] = int(a['size'])
		group = method(a['name'], replace=True, **kwargs)
		_apply_par_attrs(group, a)
		if 'default' in a and 'value' not in a:
			for p in group:
				p.val = p.default
		return f"added {a['name']} ({a['style']})"
	if kind == 'edit':
		group = comp.parGroup[a['name']]	# ParGroup has no truth value in TD; compare to None
		_apply_par_attrs(group if group is not None else [comp.par[a['name']]], a)
		return f"edited {a['name']}"
	if kind == 'delete':
		comp.par[a['name']].destroy()
		return f"deleted {a['name']}"
	page = next(pg for pg in comp.customPages if pg.name == a['page'])
	if kind == 'deletepage':
		page.destroy()
		return f"deleted page {a['page']}"
	if kind == 'renamepage':
		page.name = a['to']
		return f"renamed page {a['page']} -> {a['to']}"
	if kind == 'sort':
		page.sort(*a['order'])
		return f"sorted page {a['page']}"
	raise BridgeError(f'unknown action {kind}', code='invalid_action')


# ---------------------------------------------------------------------------
# /build: create + parameterize + wire + lay out many ops in one call
# ---------------------------------------------------------------------------

def _route_build(request, response, pars, webServerDAT=None, **_):
	"""Create, parameterize, wire and lay out many ops in one call. POST a JSON body:
	{"parent": "/project1/x", "ops": [{"name", "type", "params": {...}, "x", "y", "viewer",
	"comment", "flags": {...}}], "connections": [{"from", "to", "input": 0}], "autoLayout": true,
	"annotate": "Title"}. Ops that already exist with the same type are reused (params
	re-applied), so a retried build is safe. Partial failures are listed, not fatal."""
	_require_write_method(request, '/build')
	spec = _body_json(request)
	parent = _resolve_op(spec['parent']) if spec.get('parent') else _get_current_network()
	if not parent.isCOMP:
		raise BridgeError(f"'{parent.path}' is not a COMP", code='wrong_family')
	ops_spec = spec.get('ops') or []
	if not isinstance(ops_spec, list) or not all(isinstance(o, dict) and o.get('name') and o.get('type') for o in ops_spec):
		raise BridgeError('ops must be a list of {"name", "type", ...}', code='invalid_ops')
	connections = spec.get('connections') or []
	result = {'parent': parent.path, 'created': [], 'reused': [], 'failed': [], 'paramErrors': [],
		'wired': [], 'failedWires': []}
	built = {}
	for o in ops_spec:
		name, op_type = o['name'], o['type']
		existing = parent.op(name)
		try:
			if existing is not None:
				if existing.OPType != op_type:
					raise BridgeError(f"'{existing.path}' exists as {existing.OPType}, not {op_type}", code='type_mismatch',
						path=existing.path, existingType=existing.OPType)
				node = existing
				result['reused'].append(node.path)
			else:
				try:
					node = parent.create(op_type, name)
				except Exception as e:
					raise BridgeError(f"can't create '{op_type}': {e}", code='invalid_op_type',
						suggestions=_suggest(op_type, _all_op_types()) or None)
				node.viewer = o.get('viewer', True)
				result['created'].append(node.path)
			built[name] = node
		except BridgeError as e:
			result['failed'].append({'name': name, 'error': str(e), 'code': e.code, **e.details})
			continue
		for par_name, value in (o.get('params') or {}).items():
			try:
				_set_one_par(node, par_name, value)
			except BridgeError as e:
				result['paramErrors'].append({'op': node.path, 'par': par_name, 'error': str(e), 'code': e.code, **e.details})
			except Exception as e:
				result['paramErrors'].append({'op': node.path, 'par': par_name, 'error': f'{type(e).__name__}: {e}', 'code': 'set_failed'})
		if o.get('comment'):
			node.comment = o['comment']
		for flag, value in (o.get('flags') or {}).items():
			if flag in _KNOWN_OP_FLAGS:
				setattr(node, flag, bool(value))
			else:
				result['paramErrors'].append({'op': node.path, 'par': flag, 'code': 'invalid_flag',
					'error': f"unknown flag '{flag}'", 'validValues': sorted(_KNOWN_OP_FLAGS)})
		_touch(node)

	def lookup(ref):
		if ref in built:
			return built[ref]
		return parent.op(ref) or op(ref)

	edges = []
	for c in connections:
		src, dst = lookup(c.get('from')), lookup(c.get('to'))
		idx = int(c.get('input', 0))
		try:
			if src is None or dst is None:
				missing = c.get('from') if src is None else c.get('to')
				raise BridgeError(f"no op named '{missing}' in this build or in {parent.path}", code='op_not_found',
					suggestions=_suggest(missing, list(built) + [n.name for n in _nodes_in_comp(parent)]) or None)
			if idx >= len(dst.inputConnectors):
				raise BridgeError(f"'{dst.path}' has {len(dst.inputConnectors)} input(s); input {idx} doesn't exist",
					code='input_out_of_range', numInputs=len(dst.inputConnectors))
			dst.inputConnectors[idx].connect(src.outputConnectors[int(c.get('fromOutput', 0))])
			result['wired'].append({'from': src.path, 'to': dst.path, 'input': idx})
			edges.append((src.name, dst.name))
		except BridgeError as e:
			result['failedWires'].append({**c, 'error': str(e), 'code': e.code, **e.details})
		except Exception as e:
			result['failedWires'].append({**c, 'error': f'{type(e).__name__}: {e}', 'code': 'wire_failed'})

	# Layout: explicit x/y win. Newly created ops without x/y are auto-laid-out to the right of
	# what's already there; reused ops stay where they are, so a retried build doesn't drift.
	created = {n for n, node in built.items() if node.path in result['created']}
	needs_layout = [n for n in built if n in created and 'x' not in next(o for o in ops_spec if o['name'] == n)]
	if needs_layout and spec.get('autoLayout', True):
		others = [n for n in _nodes_in_comp(parent) if n.name not in created and n.OPType != 'annotateCOMP'
			and not getattr(n, 'dock', None)]
		origin = spec.get('origin') or ([max(n.nodeX + n.nodeWidth for n in others) + 200, max(n.nodeY for n in others)]
			if others else [0, 0])
		new_ops = [built[n] for n in needs_layout]
		skip = {webServerDAT.parent()} if webServerDAT is not None else set()
		layout = _tidy_run(parent, new_ops, skip, _tidy_opts({'annotations': 'false'}), strict=True,
			anchor=(origin[0], origin[1] + max(o.nodeHeight for o in new_ops)), touch=False)
		result['layout'] = {k: layout[k] for k in ('groups', 'loose', 'crossings', 'satellites')}
	for o in ops_spec:
		if o['name'] in built and 'x' in o:
			_move_node(built[o['name']], o['x'], o.get('y', 0))
	if spec.get('annotate') and built:
		title = spec['annotate']
		existing_box = next((a for a in parent.findChildren(type=annotateCOMP, depth=1, includeUtility=True)
			if a.par.Titletext.eval() == title), None)
		box = existing_box or _create_annotation(parent, list(built.values()), title=title)
		result['annotation'] = box.path
	result['ok'] = not (result['failed'] or result['paramErrors'] or result['failedWires'])
	_ok_json(response, result)


def _route_create(request, response, pars, **_):
	_require_write_method(request, '/create')
	parent_path = _first_param(pars, 'parent')
	parent = _resolve_op(parent_path) if parent_path else _get_current_network()
	if not parent.isCOMP:
		raise ValueError(f"'{parent.path}' is not a COMP, can't create children inside it")
	op_type = _first_param(pars, 'opType')
	if not op_type:
		raise ValueError("missing required 'opType' query parameter")
	inputs = _resolve_inputs(_first_param(pars, 'inputs'))
	name = _first_param(pars, 'name')
	new_node = parent.create(op_type, name) if name else parent.create(op_type)
	new_node.viewer = _bool_param(pars, 'viewer', True)
	x = _first_param(pars, 'x')
	y = _first_param(pars, 'y')
	if x is None and y is None:
		nx, ny = _auto_place(parent, inputs, exclude=new_node)
		new_node.nodeX = nx
		new_node.nodeY = ny
	else:
		if x is not None:
			new_node.nodeX = float(x)
		if y is not None:
			new_node.nodeY = float(y)
	if inputs:
		new_node.setInputs(inputs)
	_touch(new_node)
	_ok_json(response, _node_summary(new_node))


def _route_wire(request, response, pars, **_):
	_require_write_method(request, '/wire')
	target = _resolve_op(_first_param(pars, 'path'))
	inputs = _resolve_inputs(_first_param(pars, 'inputs'))
	target.setInputs(inputs)
	_ok_json(response, _node_summary(target))


def _route_duplicate(request, response, pars, **_):
	_require_write_method(request, '/duplicate')
	paths_param = _first_param(pars, 'paths') or _first_param(pars, 'path')
	if not paths_param:
		raise ValueError("missing required 'path' or 'paths' query parameter")
	sources = [_resolve_op(p.strip()) for p in paths_param.split(',') if p.strip()]
	parent_path = _first_param(pars, 'parent')
	target_parent = _resolve_op(parent_path) if parent_path else sources[0].parent()
	if not target_parent.isCOMP:
		raise ValueError(f"'{target_parent.path}' is not a COMP, can't create children inside it")
	if len(sources) == 1:
		name = _first_param(pars, 'name')
		copies = [target_parent.copy(sources[0], name=name) if name else target_parent.copy(sources[0])]
	else:
		copies = target_parent.copyOPs(sources)
	for n in copies:
		n.viewer = True
	dx = _first_param(pars, 'dx')
	dy = _first_param(pars, 'dy')
	x = _first_param(pars, 'x')
	y = _first_param(pars, 'y')
	if (dx is not None or dy is not None) and (x is not None or y is not None):
		raise ValueError("specify either absolute 'x'/'y' (single copy only) or relative 'dx'/'dy' (any count), not both")
	if dx is not None or dy is not None:
		ddx = float(dx) if dx is not None else 0.0
		ddy = float(dy) if dy is not None else 0.0
		for n in copies:
			n.nodeX += ddx
			n.nodeY += ddy
	elif x is not None or y is not None:
		if len(copies) != 1:
			raise ValueError("absolute 'x'/'y' positioning only supports duplicating a single 'path' - use 'dx'/'dy' for multiple")
		if x is not None:
			copies[0].nodeX = float(x)
		if y is not None:
			copies[0].nodeY = float(y)
	_touch(*copies)
	_ok_json(response, [_node_summary(n) for n in copies])


def _route_comment(request, response, pars, **_):
	_require_write_method(request, '/comment')
	paths_param = _first_param(pars, 'paths') or _first_param(pars, 'path')
	if not paths_param:
		raise ValueError("missing required 'path' or 'paths' query parameter")
	text = _first_param(pars, 'text')
	if text is None:
		raise ValueError("missing required 'text' query parameter (pass an empty string to clear)")
	targets = [_resolve_op(p.strip()) for p in paths_param.split(',') if p.strip()]
	for n in targets:
		n.comment = text
	_ok_json(response, [{'path': n.path, 'comment': n.comment} for n in targets])

def _route_flag(request, response, pars, **_):
	_require_write_method(request, '/flag')
	name = _first_param(pars, 'name')
	if not name:
		raise ValueError(f"missing required 'name' query parameter (one of: {', '.join(sorted(_KNOWN_OP_FLAGS))})")
	if name not in _KNOWN_OP_FLAGS:
		raise ValueError(f"unknown flag '{name}' - must be one of: {', '.join(sorted(_KNOWN_OP_FLAGS))}")
	value = _bool_param(pars, 'value', True)
	paths_param = _first_param(pars, 'paths') or _first_param(pars, 'path')
	family = _first_param(pars, 'family')
	# Disambiguate 'path' as a single explicit target (no family/recursive given) vs. a
	# scan root (family and/or recursive given) - mirrors /errors' path+recursive scan mode.
	if paths_param and not family and not _first_param(pars, 'recursive'):
		targets = [_resolve_op(p.strip()) for p in paths_param.split(',') if p.strip()]
	else:
		comp = _resolve_op(paths_param) if paths_param else _get_current_network()
		recursive = _bool_param(pars, 'recursive')
		nodes = comp.findChildren(includeUtility=True) if recursive else _nodes_in_comp(comp)
		if family:
			nodes = [n for n in nodes if n.family == family]
		targets = nodes
	if not targets:
		raise ValueError(f"no nodes found to set '{name}' on")
	for n in targets:
		setattr(n, name, value)
	_ok_json(response, [{'path': n.path, name: getattr(n, name)} for n in targets])


def _route_bypass(request, response, pars, **_):
	# Backward-compatible alias: /bypass is /flag pinned to name=bypass.
	pars = dict(pars)
	pars['name'] = 'bypass'
	_route_flag(request, response, pars)


def _route_delete(request, response, pars, webServerDAT, **_):
	if request['method'] not in ('POST', 'DELETE'):
		raise MethodNotAllowedError("/delete requires POST or DELETE")
	paths_param = _first_param(pars, 'paths') or _first_param(pars, 'path')
	if not paths_param:
		raise ValueError("missing required 'path' or 'paths' query parameter")
	targets = [_resolve_op(p.strip()) for p in paths_param.split(',') if p.strip()]
	bridge = webServerDAT.parent()
	sandbox = (_comp_par(bridge, 'Sandboxpath', '') or '').rstrip('/')
	in_sandbox = bool(sandbox) and all(n.path == sandbox or n.path.startswith(sandbox + '/') for n in targets)
	if _comp_par(bridge, 'Confirmdelete', False) and not in_sandbox:
		names = ', '.join(n.path for n in targets[:8]) + (' ...' if len(targets) > 8 else '')
		choice = ui.messageBox('Agent wants to delete', f'An agent asked to delete {len(targets)} operator(s):\n\n{names}',
			buttons=['Delete', 'Bypass instead', 'Keep'])
		if choice == 1:
			for n in targets:
				if hasattr(n, 'bypass'):
					n.bypass = True
			_ok_json(response, {'deleted': [], 'bypassed': [n.path for n in targets], 'userChoice': 'bypass'})
			return
		if choice != 0:
			raise BridgeError('the user declined this delete', code='delete_declined', status=409,
				hint='Ask the user before trying again.')
	deleted = [n.path for n in targets]
	for n in targets:
		n.destroy()
	_ok_json(response, {'deleted': deleted})


def _route_run(request, response, pars, webServerDAT, **_):
	_require_write_method(request, '/run')
	code = request.get('data', '') or ''
	if not code:
		raise ValueError("missing required script body inside POST/PUT data")
	old_stdout, old_stderr = sys.stdout, sys.stderr
	buf = io.StringIO()
	sys.stdout = sys.stderr = buf
	error = None
	try:
		exec(code, {'op': op, 'ops': ops, 'ui': ui, 'project': project, 'me': webServerDAT})
	except Exception:
		error = traceback.format_exc()
	finally:
		sys.stdout, sys.stderr = old_stdout, old_stderr
	result = {'output': buf.getvalue()}
	if error:
		result['error'] = error
	_ok_json(response, result)
