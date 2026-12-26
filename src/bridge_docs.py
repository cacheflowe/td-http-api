"""What agents read: /docs (this tool's own skill docs), /context (the project's agent docs) and
/examples (TouchDesigner's OP Snippets catalog)."""
import csv
import glob
import hashlib
import io
import os
import re
import time

import bridge_state
from bridge_core import (
	BridgeError, _bool_param, _cache_dir, _first_param, _nodes_in_comp, _ok_json, _ok_text,
	_require_write_method, _short, _snippets_loader_path, _suggest,
)
from bridge_state import _CONTEXT_CACHE


_DOCS_PREAMBLE = """# TD HTTP API - Agent Onboarding

You are connected to a live TouchDesigner project over its HTTP bridge (this server, port {port}).
Below is the operating documentation for working with it: the HTTP route reference, client-side
workflow lessons, and idiomatic TouchDesigner network-building technique. Read the checklist and
the parts that match your task, not everything: each doc can be fetched on its own, by section.

Included docs (in order below): {names}

Fetch a single doc instead of all of them with `GET /docs?name=<docname>` (e.g. `td-http-api`; the
`docs_skill_` prefix is optional), or list available doc names with `GET /docs?list=true`. For one
doc, `&toc=true` returns its outline with section sizes and `&section=<id>` returns just that section.

For a live, code-accurate reference of every route this server currently supports (method + one-line
summary, generated straight from the running handlers rather than this prose), see `GET /routes`.
For a machine-readable contract of route methods/params/examples that agents can validate against,
see `GET /schema`.
"""


def _doc_outline(text):
	"""[{id, level, heading, start, end, bytes}] for each markdown heading outside code fences.
	A section runs to the next heading of the same or a higher level (so it includes its subsections)."""
	lines = text.split('\n')
	heads, fence = [], False
	for i, line in enumerate(lines):
		if line.lstrip().startswith('```'):
			fence = not fence
		m = None if fence else re.match(r'(#{1,6})\s+(.+?)\s*#*\s*$', line)
		if m:
			heads.append({'level': len(m.group(1)), 'heading': m.group(2), 'start': i})
	seen = {}
	for h, nxt in zip(heads, heads[1:] + [None]):
		end = len(lines)
		for later in heads:
			if later['start'] > h['start'] and later['level'] <= h['level']:
				end = later['start']
				break
		slug = re.sub(r'[^a-z0-9]+', '-', h['heading'].lower()).strip('-') or 'section'
		seen[slug] = seen.get(slug, 0) + 1
		h['id'] = slug if seen[slug] == 1 else f'{slug}-{seen[slug]}'
		h['end'] = end
		h['bytes'] = len('\n'.join(lines[h['start']:end]))
	return heads, lines


def _route_docs(request, response, pars, webServerDAT, **_):
	"""Serve the skill docs embedded alongside this server as sibling 'docs_*' Text DATs (per the
	packaged TdHttpApi.tox) - no filesystem access needed, works identically whether or not the
	project is file-synced. Intended as a one-shot onboarding URL: a brand-new agent hitting
	GET /docs with zero prior context gets everything it needs to start operating this bridge."""
	parent = webServerDAT.parent()
	all_docs = sorted(
		(n for n in _nodes_in_comp(parent) if n.isDAT and n.name.startswith('docs_')),
		key=lambda n: n.name,
	)
	if not all_docs:
		raise ValueError(
			f"no 'docs_*' DATs found alongside the Web Server DAT at '{parent.path}' - this route "
			"needs the packaged TdHttpApi.tox's embedded skill docs (missing in a from-scratch manual setup)"
		)
	if _bool_param(pars, 'list'):
		_ok_json(response, {'docs': [n.name for n in all_docs]})
		return
	name_filter = _first_param(pars, 'name')
	if name_filter:
		# Op names can't contain hyphens (TD forces docs_td-network-craft -> docs_td_network_craft),
		# so treat '-' and '_' as equivalent when matching a requested doc name against a DAT name.
		normalized_filter = name_filter.replace('-', '_')
		matches = [
			n for n in all_docs
			if n.name in (normalized_filter, f'docs_{normalized_filter}', f'docs_skill_{normalized_filter}')
		]
		if not matches:
			raise ValueError(f"no doc named '{name_filter}'. available: {', '.join(n.name for n in all_docs)}")
		docs_to_serve = matches
	else:
		docs_to_serve = all_docs
	sections = []
	if not name_filter:
		sections.append(_DOCS_PREAMBLE.format(
			port=webServerDAT.par.port.eval(),
			names=', '.join(n.name for n in all_docs),
		))
	toc, want = _bool_param(pars, 'toc'), _first_param(pars, 'section')
	if (toc or want) and len(docs_to_serve) == 1:
		n = docs_to_serve[0]
		heads, lines = _doc_outline(n.csv if n.isTable else n.text)
		if toc:
			_ok_json(response, {'doc': n.name, 'bytes': sum(len(l) + 1 for l in lines), 'sections': [
				{'id': h['id'], 'level': h['level'], 'heading': h['heading'], 'bytes': h['bytes']} for h in heads]})
			return
		key = re.sub(r'[^a-z0-9]+', '-', want.lower()).strip('-')
		hit = next((h for h in heads if h['id'] == key), None) or next((h for h in heads if key and key in h['id']), None)
		if hit is None:
			raise BridgeError(f"no section '{want}' in {n.name}", code='section_not_found',
				suggestions=_suggest(key, [h['id'] for h in heads]) or None, toc=f'/docs?name={name_filter}&toc=true')
		_ok_text(response, '\n'.join(lines[hit['start']:hit['end']]))
		return
	for n in docs_to_serve:
		text = n.csv if n.isTable else n.text
		sections.append(f"<!-- ===== {n.name} ===== -->\n\n{text}")
	_ok_text(response, '\n\n---\n\n'.join(sections))


# ---------------------------------------------------------------------------
# /context: the project's own agent docs. An agent's harness loads instructions and skills from
# the folder it was started in, which often isn't the TD project's folder (or there is none, over
# MCP). The bridge knows project.folder, so it indexes what's there in every harness's format, plus
# README-style DATs inside the .toe, and serves them on demand. Read-only; nothing is cached to disk.
# ---------------------------------------------------------------------------

# (glob relative to a root, kind, harness). Order = priority when the same text is in two places.
_CONTEXT_PATTERNS = (
	('AGENTS.md', 'instructions', 'agents'),
	('AGENT.md', 'instructions', 'agents'),
	('CLAUDE.md', 'instructions', 'claude'),
	('CLAUDE.local.md', 'instructions', 'claude'),
	('.claude/CLAUDE.md', 'instructions', 'claude'),
	('GEMINI.md', 'instructions', 'gemini'),
	('CONVENTIONS.md', 'instructions', 'aider'),
	('.github/copilot-instructions.md', 'instructions', 'copilot'),
	('.cursorrules', 'instructions', 'cursor'),
	('.windsurfrules', 'instructions', 'windsurf'),
	('.clinerules', 'instructions', 'cline'),
	('.junie/guidelines.md', 'instructions', 'junie'),
	('.ai/AGENTS.md', 'instructions', 'ai'),
	('.claude/skills/*/SKILL.md', 'skill', 'claude'),
	('.agents/skills/*/SKILL.md', 'skill', 'agents'),
	('.codex/skills/*/SKILL.md', 'skill', 'codex'),
	('.github/skills/*/SKILL.md', 'skill', 'copilot'),
	('.cursor/skills/*/SKILL.md', 'skill', 'cursor'),
	('.opencode/skills/*/SKILL.md', 'skill', 'opencode'),
	('.ai/skills/*/SKILL.md', 'skill', 'ai'),
	('.ai/skills/*.md', 'skill', 'ai'),
	('skills/*/SKILL.md', 'skill', 'agents'),
	('.github/instructions/*.instructions.md', 'rule', 'copilot'),
	('.cursor/rules/*.mdc', 'rule', 'cursor'),
	('.cursor/rules/*/*.mdc', 'rule', 'cursor'),
	('.windsurf/rules/*.md', 'rule', 'windsurf'),
	('.clinerules/*.md', 'rule', 'cline'),
	('.roo/rules/*.md', 'rule', 'roo'),
	('.roo/rules-*/*.md', 'rule', 'roo'),
	('.kiro/steering/*.md', 'rule', 'kiro'),
	('.continue/rules/*.md', 'rule', 'continue'),
	('.trae/rules/*.md', 'rule', 'trae'),
	('.claude/commands/*.md', 'prompt', 'claude'),
	('.claude/agents/*.md', 'agent', 'claude'),
	('.github/prompts/*.prompt.md', 'prompt', 'copilot'),
	('.github/agents/*.md', 'agent', 'copilot'),
	('.codex/prompts/*.md', 'prompt', 'codex'),
	('.gemini/commands/*.toml', 'prompt', 'gemini'),
	('.opencode/command/*.md', 'prompt', 'opencode'),
	('.opencode/agent/*.md', 'agent', 'opencode'),
	('.ai/prompts/*.md', 'prompt', 'ai'),
	('.ai/docs/*.md', 'doc', 'ai'),
)
# Fuzzy pass: any folder with one of these names (leading dot ignored) is treated as agent docs.
_CONTEXT_DIR_KINDS = {
	'skills': 'skill', 'skill': 'skill', 'rules': 'rule', 'steering': 'rule', 'instructions': 'rule',
	'prompts': 'prompt', 'commands': 'prompt', 'command': 'prompt', 'agents': 'agent', 'agent': 'agent',
	'agent-docs': 'doc', 'agent_docs': 'doc', 'ai-docs': 'doc', 'ai': 'doc',
}
_CONTEXT_EXTS = ('.md', '.mdc', '.markdown', '.txt', '.toml')
_CONTEXT_SKIP_DIRS = {'.git', 'node_modules', 'backup', 'build', 'dist', 'venv', '.venv', 'env', '__pycache__',
	'site-packages', '.idea', 'library', 'cache', '.cache', 'out', 'bin', 'obj', 'target', '.next', 'vendor'}
_CONTEXT_MAX_DOCS = 300
_CONTEXT_MAX_BYTES = 256 * 1024
_CONTEXT_FUZZY_DEPTH = 3
_CONTEXT_DAT_NAME = re.compile(r'^(readme|agents?|claude|skill|agent_?notes?|ai_?notes?|notes_?(for_)?agents?)(\d+|_.*)?$', re.I)
_CONTEXT_DAT_TAGS = {'agentdoc', 'agent-doc', 'agent_doc', 'agentdocs'}


def _context_roots():
	"""The project folder, then each parent up to the repo root (a folder with .git), at most 3
	levels up, so a .toe in a subfolder of a repo still finds the repo's agent docs."""
	folder = os.path.normpath(project.folder)
	roots = [folder]
	cur = folder
	for _ in range(3):
		if os.path.exists(os.path.join(cur, '.git')):
			return roots
		parent = os.path.dirname(cur)
		if not parent or parent == cur:
			break
		cur = parent
		roots.append(cur)
	return roots if os.path.exists(os.path.join(cur, '.git')) else [folder]


def _front_matter(text):
	"""(meta dict, body) from a leading --- YAML block (flat key: value lines only)."""
	m = re.match(r'\A﻿?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n', text, re.S)
	if not m:
		return {}, text
	meta = {}
	for line in m.group(1).splitlines():
		key, sep, val = line.partition(':')
		if sep and key and not key[0].isspace():
			meta[key.strip()] = val.strip().strip('"\'')
	return meta, text[m.end():]


def _first_line_summary(body):
	for line in body.splitlines():
		line = line.strip().lstrip('#').strip()
		if line and not line.startswith(('<!--', '```', '---')):
			return line[:200]
	return ''


def _context_doc(path, top, kind, harness, matched_by):
	try:
		size = os.path.getsize(path)
		with open(path, encoding='utf-8', errors='replace') as f:
			text = f.read(_CONTEXT_MAX_BYTES)
	except OSError:
		return None
	meta, body = _front_matter(text)
	base = os.path.basename(path)
	if base.upper() == 'SKILL.MD':
		default_name = os.path.basename(os.path.dirname(path))
	else:
		default_name = re.sub(r'(\.instructions|\.prompt)?\.(md|mdc|markdown|txt|toml)$', '', base, flags=re.I).lstrip('.')
	rel = os.path.relpath(path, top).replace('\\', '/')
	doc = {
		'name': meta.get('name') or default_name,
		'kind': kind,
		'harness': harness,
		'path': rel,
		'description': meta.get('description') or _first_line_summary(body),
		'bytes': size,
		'matchedBy': matched_by,
	}
	for key in ('alwaysApply', 'globs', 'applyTo'):
		if meta.get(key):
			doc[key] = meta[key]
	if size > _CONTEXT_MAX_BYTES:
		doc['truncated'] = True
	return doc, hashlib.sha1(body.strip().encode('utf-8', 'replace')).hexdigest()


def _context_scan(refresh=False):
	"""(roots, docs): the project's agent docs from known harness locations, then a fuzzy pass over
	folders named like skills/rules/prompts. Same text in two places is listed once, with alsoAt."""
	cached = _CONTEXT_CACHE.get('files')
	if cached and not refresh and time.time() - cached[0] < 5 and cached[1] == _context_roots():
		return cached[1], cached[2]
	roots = _context_roots()
	top = roots[-1]
	docs, by_hash, seen = [], {}, set()

	def add(path, kind, harness, matched_by):
		real = os.path.normcase(os.path.realpath(path))
		if real in seen or len(docs) >= _CONTEXT_MAX_DOCS or not os.path.isfile(path):
			return
		seen.add(real)
		made = _context_doc(path, top, kind, harness, matched_by)
		if made is None:
			return
		doc, digest = made
		if digest in by_hash:
			by_hash[digest].setdefault('alsoAt', []).append(doc['path'])
			return
		by_hash[digest] = doc
		docs.append(doc)

	for root in roots:
		for pattern, kind, harness in _CONTEXT_PATTERNS:
			for path in sorted(glob.glob(os.path.join(root, pattern))):
				add(path, kind, harness, 'known')
	# Fuzzy pass from the top root: folders named skills/rules/prompts/... up to the depth limit
	# (files in them, up to two levels down), plus any SKILL.md. A skill folder's other files are
	# its own references, not separate docs.
	skill_dirs = []
	for dirpath, dirnames, filenames in os.walk(top):
		rel = os.path.relpath(dirpath, top).replace('\\', '/')
		rel_parts = [] if rel == '.' else rel.split('/')
		dirnames[:] = [d for d in dirnames if d.lower() not in _CONTEXT_SKIP_DIRS
			and len(rel_parts) < _CONTEXT_FUZZY_DEPTH + 2]
		if any(fn.upper() == 'SKILL.MD' for fn in filenames):
			skill_dirs.append(dirpath + os.sep)
			add(os.path.join(dirpath, next(fn for fn in filenames if fn.upper() == 'SKILL.MD')), 'skill', 'unknown', 'fuzzy')
			continue
		if any((dirpath + os.sep).startswith(s) for s in skill_dirs):
			continue
		kind = None
		for i, part in enumerate(rel_parts):
			k = _CONTEXT_DIR_KINDS.get(part.lower().lstrip('.'))
			if k and i <= _CONTEXT_FUZZY_DEPTH and len(rel_parts) - i <= 3:
				kind = k
		if kind:
			for fn in sorted(filenames):
				if fn.lower().endswith(_CONTEXT_EXTS):
					add(os.path.join(dirpath, fn), kind, 'unknown', 'fuzzy')
		if len(docs) >= _CONTEXT_MAX_DOCS:
			break
	order = {'instructions': 0, 'rule': 1, 'skill': 2, 'agent': 3, 'prompt': 4, 'doc': 5}
	docs.sort(key=lambda d: (order.get(d['kind'], 9), d['path'].count('/'), d['path'].lower()))
	_CONTEXT_CACHE['files'] = (time.time(), roots, docs)
	return roots, docs


def _inside_a_bridge(o):
	"""True if o lives inside any td-http-api bridge COMP (one with the Agent Prompt par)."""
	p = o.parent()
	while p is not None and p.path != '/':
		if getattr(p.par, 'Agentprompt', None) is not None:
			return True
		p = p.parent()
	return False


def _context_dats(bridge):
	"""README-style DATs inside the project (names like README, AGENTS, agent_notes, or tagged
	'agentdoc'), outside the bridge itself. They travel with a COMP when it's reused as a tox."""
	found = []
	for root_name in ('/project1',) + tuple(c.path for c in op('/').children if c.path not in ('/project1', '/sys', '/ui', '/local')):
		root = op(root_name)
		if root is None or not root.isCOMP:
			continue
		for d in root.findChildren(key=lambda o: o.isDAT and bool(_CONTEXT_DAT_NAME.match(o.name)
				or _CONTEXT_DAT_TAGS & {t.lower() for t in o.tags})):
			if d.path == bridge.path or d.path.startswith(bridge.path + '/') or d.isTable:
				continue
			if _inside_a_bridge(d):
				continue	# another td-http-api bridge's own README, not project docs
			text = d.text or ''
			if not text.strip():
				continue
			meta, body = _front_matter(text)
			found.append({
				'name': meta.get('name') or d.name,
				'kind': 'dat',
				'path': d.path,
				'owner': d.parent().path,
				'description': meta.get('description') or _first_line_summary(body),
				'bytes': len(text),
			})
			if len(found) >= 100:
				return found
	return found


def _context_index(bridge, refresh=False):
	roots, docs = _context_scan(refresh)
	return {
		'projectFolder': project.folder,
		'roots': [r.replace('\\', '/') for r in roots],
		'docs': docs,
		'dats': _context_dats(bridge),
	}


def context_summary(bridge, limit=25):
	"""A few lines for /init and the MCP instructions: what project docs exist, or '' if none."""
	try:
		idx = _context_index(bridge)
	except Exception as e:
		print(f'[td_http_api] context scan failed: {e}')
		return ''
	entries = idx['docs'] + idx['dats']
	if not entries:
		return ''
	lines = []
	for d in entries[:limit]:
		where = d['path']
		desc = d.get('description') or ''
		desc = f" — {desc[:107] + '...' if len(desc) > 110 else desc}" if desc else ''
		lines.append(f"- `{d['name']}` ({d['kind']}, {where}){desc}")
	if len(entries) > limit:
		lines.append(f'- ...and {len(entries) - limit} more (see /context)')
	return '\n'.join(lines)


def _route_context(request, response, pars, webServerDAT, **_):
	"""This project's own agent docs: instruction files, skills, rules and prompts in every common
	harness's layout (AGENTS.md, CLAUDE.md, .claude/skills, .cursor/rules, .github/copilot-
	instructions.md, .windsurf, .clinerules, .kiro, GEMINI.md, ...) found in the TD project folder or
	up to its repo root, plus a fuzzy pass over folders named skills/rules/prompts, plus README-style
	DATs inside the .toe. No args: the index (name, kind, harness, path, short description; full=true keeps whole descriptions). name= or
	path= returns one doc's text. Read the ones relevant to your task; skip any your harness already
	loaded. Project docs take precedence over the bridge's generic guidance."""
	bridge = webServerDAT.parent()
	name = _first_param(pars, 'name')
	path = _first_param(pars, 'path')
	idx = _context_index(bridge, refresh=_bool_param(pars, 'refresh'))
	if not name and not path:
		if _bool_param(pars, 'full'):
			_ok_json(response, idx)
		else:	# the index only has to tell docs apart: short descriptions, no matchedBy
			cut = lambda d: {k: (_short(v, 110) if k == 'description' else v) for k, v in d.items() if k != 'matchedBy'}
			_ok_json(response, {**idx, 'docs': [cut(d) for d in idx['docs']], 'dats': [cut(d) for d in idx['dats']]})
		return
	entries = idx['docs'] + idx['dats']
	if path:
		want = path if path.startswith('/') else re.sub(r'^(\./)+', '', path.replace('\\', '/'))
		matches = [d for d in entries if d['path'] == want or want in d.get('alsoAt', [])]
	else:
		norm = lambda s: re.sub(r'[-_\s]+', '-', s.strip().lower())
		matches = [d for d in entries if norm(d['name']) == norm(name)]
	if not matches:
		raise BridgeError(f"no project doc {'at' if path else 'named'} '{path or name}'", code='doc_not_found',
			suggestions=_suggest(path or name, [d['path' if path else 'name'] for d in entries]) or None)
	if len(matches) > 1:
		raise BridgeError(f"'{name}' matches {len(matches)} docs; pass path= instead", code='ambiguous',
			candidates=[d['path'] for d in matches])
	doc = matches[0]
	if doc['kind'] == 'dat':
		d = op(doc['path'])
		text = d.text if d is not None else ''
	else:
		full = os.path.join(idx['roots'][-1], doc['path'])
		with open(full, encoding='utf-8', errors='replace') as f:
			text = f.read(_CONTEXT_MAX_BYTES)
	_ok_text(response, text)


# ---------------------------------------------------------------------------
# OP Snippets catalog (/examples): Derivative's curated example networks, one row each. Read from
# the snippetsChooser/allAlphaNumeric table inside the install's OPSnippetsOnDemand.tox (~2 s to
# load), then cached per TD build (see _cache_dir) and in memory.
# ---------------------------------------------------------------------------

_SNIPPET_COLUMNS = ('relpath', 'family', 'optype', 'label', 'topic', 'text')


def _snippets_cache_path():
	return f'{_cache_dir()}/op_snippets_catalog.tsv'


def _build_snippets_catalog():
	"""Load the install's OP Snippets browser into a throwaway COMP, copy its catalog table, write
	the per-build cache. Returns (header, records)."""
	loader = _snippets_loader_path()
	if not os.path.isfile(loader):
		raise BridgeError("OP Snippets aren't in this TD install, so there's no examples catalog",
			code='snippets_unavailable', status=503, loader=loader)
	probe = op('/').create(baseCOMP, '_tdapi_snippets_probe')
	try:
		probe.loadTox(loader)
		root = probe.children[0] if probe.children else None
		table = root.op('snippetsChooser/allAlphaNumeric') if root is not None else None
		if table is None:
			raise BridgeError('no catalog table (snippetsChooser/allAlphaNumeric) in OPSnippetsOnDemand.tox',
				code='snippets_unavailable', status=503, loader=loader)
		cols = [c.val for c in table.row(0)]
		header = [c for c in _SNIPPET_COLUMNS if c in cols]
		idx = [cols.index(c) for c in header]
		# Collapse whitespace so every example stays one greppable line.
		records = [{cols[i]: ' '.join(table[r, i].val.split()) for i in idx} for r in range(1, table.numRows)]
	finally:
		probe.destroy()
	path = _snippets_cache_path()
	os.makedirs(os.path.dirname(path), exist_ok=True)
	with open(path, 'w', encoding='utf-8', newline='') as f:
		f.write(_examples_tsv_text(records, header))
	return header, records


def _snippets_catalog(rebuild=False):
	"""(header, records, source) for the OP Snippets catalog; source is memory, cache or built."""
	if not rebuild and bridge_state._SNIPPETS is not None and bridge_state._SNIPPETS['build'] == app.build:
		return bridge_state._SNIPPETS['header'], bridge_state._SNIPPETS['records'], 'memory'
	path = _snippets_cache_path()
	if not rebuild and os.path.isfile(path):
		with open(path, encoding='utf-8', newline='') as f:
			rows = list(csv.reader(f, delimiter='\t'))
		header = rows[0] if rows else []
		records = [dict(zip(header, r + [''] * (len(header) - len(r)))) for r in rows[1:]]
		source = 'cache'
	else:
		header, records = _build_snippets_catalog()
		source = 'built'
	bridge_state._SNIPPETS = {'build': app.build, 'header': header, 'records': records}
	return header, records, source


def _filter_examples_records(records, pars):
	"""Apply optional text filter (`q`) over all record values."""
	query = (_first_param(pars, 'q') or '').strip().lower()
	if not query:
		return records
	return [rec for rec in records if query in ' '.join(str(v) for v in rec.values()).lower()]


def _route_examples(request, response, pars, **_):
	"""Search the OP Snippets catalog: Derivative's curated example networks, one row per example
	(relpath, family, optype, label, topic, text). Built from the local TD install on first use
	(~2 s), then cached per TD build."""
	header, records, source = _snippets_catalog()
	records = _filter_examples_records(records, pars)
	offset = int(_first_param(pars, 'offset', '0'))
	limit = int(_first_param(pars, 'limit', '20'))
	if offset < 0:
		offset = 0
	if limit < 1:
		limit = 1
	if limit > 500:
		limit = 500
	paged = records[offset:offset + limit]
	if not _bool_param(pars, 'fulltext'):	# rows are for picking; fulltext=true (or /examples.tsv) has the whole text
		paged = [{**r, 'text': _short(r.get('text', ''), 140)} for r in paged]
	_ok_json(response, {
		'source': source,
		'tdBuild': app.build,
		'columns': header,
		'total': len(records),
		'offset': offset,
		'limit': limit,
		'returned': len(paged),
		'rows': paged,
	})


def _examples_tsv_text(records, header):
	buf = io.StringIO()
	writer = csv.writer(buf, delimiter='\t', lineterminator='\n')
	writer.writerow(header)
	for rec in records:
		writer.writerow([rec.get(col, '') for col in header])
	return buf.getvalue()


def _route_examples_tsv(request, response, pars, **_):
	"""The OP Snippets catalog as TSV (optionally filtered by `q`), for grepping outside TD."""
	header, records, _source = _snippets_catalog()
	records = _filter_examples_records(records, pars)
	response['statusCode'] = 200
	response['statusReason'] = 'OK'
	response['content-type'] = 'text/tab-separated-values; charset=utf-8'
	response['data'] = _examples_tsv_text(records, header)


def _route_examples_refresh(request, response, pars, **_):
	"""Rebuild the OP Snippets catalog from this TD install, replacing the per-build cache.
	Optional `output` also writes a copy of the TSV there (relative to the project folder)."""
	_require_write_method(request, '/examples-refresh')
	header, records, _source = _snippets_catalog(rebuild=True)
	result = {'cacheFile': _snippets_cache_path(), 'tdBuild': app.build, 'rows': len(records),
		'columns': len(header)}
	output = _first_param(pars, 'output')
	if output:
		if not os.path.isabs(output):
			output = os.path.join(project.folder, output)
		output = output.replace('\\', '/')
		os.makedirs(os.path.dirname(output), exist_ok=True)
		with open(output, 'w', encoding='utf-8', newline='') as f:
			f.write(_examples_tsv_text(_filter_examples_records(records, pars), header))
		result['output'] = output
	_ok_json(response, result)
