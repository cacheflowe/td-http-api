"""TouchDesigner documentation: /help (this install's offline docs) and /opinfo (operator types and
their parameters, from TDParameterHelp.json)."""
import difflib
import gzip
import html as _html
import json
import os
import re
import sys
import time
from html.parser import HTMLParser

import bridge_state
from bridge_core import (
	BridgeError, _bool_param, _cache_dir, _first_param, _offline_help_root, _ok_json, _ok_json_sorted,
	_par_help_path, _require_write_method, _suggest,
)


# ---------------------------------------------------------------------------
# /help: TouchDesigner's own offline docs (Samples/Learn/OfflineHelp, ~2,100 pages that ship with
# every install and match its build). Reading a page parses that one file on demand. Search uses an
# index built (or loaded from the per-build cache in _cache_dir()) on TD's main thread a few
# milliseconds per frame via run(). NOT a Python thread: a background indexing thread deadlocked TD
# (main thread and the worker both stuck, 0% CPU) on Nov 6, 2026. Index state lives on `sys` so a
# module reload doesn't start a second build.
# ---------------------------------------------------------------------------

_HELP_SKIP_TAGS = {'script', 'style', 'img', 'input', 'label', 'noscript'}
_HELP_BLOCK_TAGS = {'p', 'div', 'blockquote', 'dd', 'dt', 'table', 'ul', 'ol', 'dl', 'center'}
_HELP_VOID_TAGS = {'br', 'img', 'input', 'hr', 'meta', 'link', 'wbr'}
_HELP_SECTION_CAP = 30000
_HELP_URL = 'https://docs.derivative.ca/'
_HELP_FRAME_BUDGET = 0.006	# seconds of main-thread indexing work per frame
_HELP_INDEX_FORMAT = 1


class _HelpHTML(HTMLParser):
	"""MediaWiki page body -> [[level, heading, parts]] sections of compact Markdown-ish text."""

	def __init__(self):
		super().__init__(convert_charrefs=True)
		self.sections = [[1, 'Summary', []]]
		self.skip = 0	# depth inside skipped elements (toc, edit links, toggles, ...)
		self.stack = []	# per open tag: True if it started a skipped element
		self.heading = None	# [level, parts] while inside h1-h5
		self.pre = 0
		self.lists = 0

	def _out(self, s):
		(self.heading[1] if self.heading is not None else self.sections[-1][2]).append(s)

	def handle_starttag(self, tag, attrs):
		if tag in _HELP_VOID_TAGS:
			if tag == 'br' and not self.skip:
				self._out('\n')
			return
		a = dict(attrs)
		cls = a.get('class') or ''
		skipping = (tag in _HELP_SKIP_TAGS or a.get('id') == 'toc' or 'mw-editsection' in cls
			or 'mw-customtoggle' in cls or 'printfooter' in cls or 'catlinks' in cls)
		self.stack.append(skipping)
		if skipping:
			self.skip += 1
			return
		if self.skip:
			return
		if tag in ('h1', 'h2', 'h3', 'h4', 'h5'):
			self.heading = [int(tag[1]), []]
		elif tag == 'pre':
			self.pre += 1
			self._out('\n```\n')
		elif tag == 'code' and not self.pre:
			self._out('`')
		elif tag in ('b', 'strong'):
			self._out('**')
		elif tag in ('ul', 'ol'):
			self.lists += 1
			self._out('\n')
		elif tag == 'li':
			self._out('\n' + '  ' * max(self.lists - 1, 0) + '- ')
		elif tag == 'tr':
			self._out('\n|')
		elif tag in ('td', 'th'):
			self._out(' ')
		elif tag in _HELP_BLOCK_TAGS:
			self._out('\n')

	def handle_endtag(self, tag):
		if tag in _HELP_VOID_TAGS or not self.stack:
			return
		if self.stack.pop():
			self.skip -= 1
			return
		if self.skip:
			return
		if tag in ('h1', 'h2', 'h3', 'h4', 'h5') and self.heading is not None:
			level, parts = self.heading
			self.heading = None
			title = ' '.join(''.join(parts).split()).strip('# ')
			if title:
				self.sections.append([level, title, []])
		elif tag == 'pre':
			self.pre -= 1
			self._out('\n```\n')
		elif tag == 'code' and not self.pre:
			self._out('`')
		elif tag in ('b', 'strong'):
			self._out('**')
		elif tag in ('ul', 'ol'):
			self.lists -= 1
			self._out('\n')
		elif tag in ('td', 'th'):
			self._out(' |')
		elif tag in _HELP_BLOCK_TAGS:
			self._out('\n')

	def handle_data(self, data):
		if not self.skip:
			self._out(data if self.pre else re.sub(r'\s+', ' ', data))


def _help_tidy(text):
	out, in_code = [], False
	for line in text.split('\n'):
		if line.strip() == '```':
			in_code = not in_code
			out.append('```')
			continue
		if in_code:
			out.append(line.rstrip())
			continue
		line = line.strip().replace('** **', ' ').replace('``', '')
		if line not in ('-', '|', '**', '- **'):
			out.append(line)
	text = '\n'.join(out).replace(' -  - ', ' - ')
	text = re.sub(r'\n{3,}', '\n\n', text)
	text = re.sub(r'\n\n(?=\s*- )', '\n', text)	# MediaWiki wraps each <li> in its own <ul>
	text = re.sub(r'```\n+```\n?', '', text)
	return text.strip()


def _help_parse_page(raw):
	"""(title, [[level, heading, text]]) for one offline help page's HTML."""
	m = re.search(r'<title>(.*?)</title>', raw, re.S)
	title = _html.unescape(m.group(1)).replace(' - TouchDesigner Documentation', '').strip() if m else ''
	start = raw.find('<div class="mw-parser-output">')
	end = raw.find('class="printfooter"', start)
	p = _HelpHTML()
	p.feed(raw[start:end if end > 0 else None] if start >= 0 else raw)
	p.close()
	sections = []
	for level, heading, parts in p.sections:
		text = _help_tidy(''.join(parts))
		if text or level > 1:
			sections.append([level, heading, text])
	return title, sections


def _help_norm(s):
	return re.sub(r'[^a-z0-9]', '', s.lower())


def _help_names(root):
	"""{normalized name: page name} for every page in the offline help folder (cached per root)."""
	cache = getattr(sys, '_tdapi_help_names', None)
	if cache is None or cache[0] != root:
		names = {}
		if os.path.isdir(root):
			for f in os.listdir(root):
				if f.endswith('.htm'):
					names.setdefault(_help_norm(f[:-4]), f[:-4])
		cache = (root, names)
		sys._tdapi_help_names = cache
	return cache[1]


def _help_resolve(name, prefer_class=False):
	"""Page name for a loose reference ('noiseTOP', 'Noise TOP', 'OP' -> 'OP_Class', 'td.OP'), or
	raises BridgeError help_page_not_found with suggestions. prefer_class (the class= param) tries
	'<name>_Class' first: the offline help has stub pages like OP.htm and COMP.htm that would win."""
	names = _help_names(_offline_help_root())
	raw = re.sub(r'^td\.', '', (name or '').strip())
	key = _help_norm(raw.replace('.htm', ''))
	for k in ((key + 'class', key) if prefer_class else (key, key + 'class')):
		if k in names:
			return names[k]
	close = difflib.get_close_matches(key, list(names), n=6, cutoff=0.6)
	raise BridgeError(f"no help page '{name}'", code='help_page_not_found', status=404,
		suggestions=[names[k] for k in close] or None)


def _help_state():
	"""The shared index state for this TD build (survives module reloads)."""
	state = getattr(sys, '_tdapi_help_state', None)
	if state is None or state.get('build') != app.build:
		state = {'build': app.build, 'status': 'idle', 'done': 0, 'total': 0, 'pages': None, 'error': None}
		sys._tdapi_help_state = state
	return state


def _help_index_path():
	return f'{_cache_dir()}/help_index.json.gz'


def _help_start_index(rebuild=False):
	"""Start loading (from the per-build cache) or building the search index, a slice per frame.
	Idempotent: returns the shared state."""
	state = _help_state()
	if state['status'] in ('building', 'loading') or (state['status'] == 'ready' and not rebuild):
		return state
	root, cache = _offline_help_root(), _help_index_path()
	if not os.path.isdir(root):
		state.update(status='error', error=f'no offline help at {root}')
		return state
	state.update(done=0, total=0, pages={}, error=None, startedAt=time.time())
	if not rebuild and os.path.isfile(cache):
		try:
			fh = gzip.open(cache, 'rt', encoding='utf-8')
			header = json.loads(fh.readline())
			if header.get('build') == state['build'] and header.get('format') == _HELP_INDEX_FORMAT:
				state.update(status='loading', fh=fh, total=header.get('pages', 0))
				run(_help_step, delayFrames=1)
				return state
			fh.close()
		except (OSError, ValueError):
			pass	# unreadable or stale cache: rebuild it
	files = sorted(f for f in os.listdir(root) if f.endswith('.htm'))
	os.makedirs(os.path.dirname(cache), exist_ok=True)
	out = gzip.open(cache + '.tmp', 'wt', encoding='utf-8')
	out.write(json.dumps({'build': state['build'], 'format': _HELP_INDEX_FORMAT, 'pages': len(files)}) + '\n')
	state.update(status='building', files=files, root=root, out=out, total=len(files))
	run(_help_step, delayFrames=1)
	return state


def _help_step():
	"""One frame's slice of index loading/building (main thread, ~_HELP_FRAME_BUDGET), then reschedule."""
	state = getattr(sys, '_tdapi_help_state', None)
	if not state or state['status'] not in ('building', 'loading'):
		return
	deadline = time.perf_counter() + _HELP_FRAME_BUDGET
	try:
		if state['status'] == 'loading':
			fh = state['fh']
			while time.perf_counter() < deadline:
				line = fh.readline()
				if not line:
					fh.close()
					state.pop('fh', None)
					state.update(status='ready', source='cache')
					return
				entry = json.loads(line)
				state['pages'][entry['name']] = {'title': entry['title'], 'sections': entry['sections']}
				state['done'] += 1
		else:
			files, out = state['files'], state['out']
			while state['done'] < len(files) and time.perf_counter() < deadline:
				f = files[state['done']]
				state['done'] += 1
				try:
					with open(os.path.join(state['root'], f), encoding='utf-8-sig', errors='replace') as fh:
						title, sections = _help_parse_page(fh.read())
				except Exception:
					continue	# one bad page shouldn't sink the index
				state['pages'][f[:-4]] = {'title': title, 'sections': sections}
				out.write(json.dumps({'name': f[:-4], 'title': title, 'sections': sections}) + '\n')
			if state['done'] >= len(files):
				out.close()
				os.replace(_help_index_path() + '.tmp', _help_index_path())
				for k in ('out', 'files', 'root'):
					state.pop(k, None)
				state.update(status='ready', source='built')
				return
	except Exception as e:
		for k in ('fh', 'out'):
			h = state.pop(k, None)
			if h is not None:
				try:
					h.close()
				except Exception:
					pass
		state.update(status='error', error=f'{type(e).__name__}: {e}')
		return
	run(_help_step, delayFrames=1)


def _help_status(state=None):
	state = state or _help_state()
	out = {'status': state['status'], 'pages': len(_help_names(_offline_help_root())),
		'indexed': state['done'], 'total': state['total'], 'cacheFile': _help_index_path()}
	if state['status'] == 'building' and state['total']:
		elapsed = time.time() - state.get('startedAt', time.time())
		rate = state['done'] / elapsed if elapsed > 0 and state['done'] else 0
		out['retryAfter'] = max(1, round((state['total'] - state['done']) / rate)) if rate else 10
	if state.get('error'):
		out['error'] = state['error']
	return out


def _help_snippet(text, terms, width=220):
	low = text.lower()
	hits = [low.find(t) for t in terms if low.find(t) >= 0]
	at = min(hits) if hits else 0
	start = max(0, at - width // 3)
	snip = ' '.join(text[start:start + width].split())
	return ('…' if start else '') + snip + ('…' if start + width < len(text) else '')


def _help_stem(word):
	"""Crude suffix strip so instancing/instance, callbacks/callback match each other."""
	if len(word) > 4:
		for suffix in ('ing', 'ed', 'es', 'e', 's'):
			if word.endswith(suffix) and len(word) - len(suffix) >= 4:
				return word[:-len(suffix)]
	return word


def _help_search(query, limit):
	"""Rank pages for a query. Scoring: exact page-name match, then whole-word title matches, then how
	many query terms a section covers and how often they start a word there. Results whose best
	section is identical text (inherited class members repeated on every *_Class page) are collapsed."""
	raw_terms = [t for t in re.findall(r'[a-z0-9_]+', query.lower()) if t]
	terms = list(dict.fromkeys(_help_stem(t) for t in raw_terms))
	qnorm = _help_norm(query)
	names = _help_names(_offline_help_root())
	state = _help_state()
	results = []
	if state['status'] == 'ready' and terms:
		patterns = {t: re.compile(r'(?<![a-z0-9])' + re.escape(t)) for t in terms}
		for name, page in state['pages'].items():
			title_words = ({_help_stem(w) for w in re.findall(r'[a-z0-9]+', page['title'].lower())}
				| {_help_stem(w) for w in name.lower().split('_')})
			nnorm = _help_norm(name)
			page_score = 1000 if nnorm in (qnorm, qnorm + 'class') else 0
			title_hits = sum(t in title_words for t in terms)
			page_score += 60 * title_hits
			best = None
			for idx, (level, heading, text) in enumerate(page['sections']):
				low = text.lower()
				head_low = heading.lower()
				covered = 0
				count = 0
				for t in terms:
					in_head = t in head_low
					n = min(len(patterns[t].findall(low)), 8) if t in low else 0
					if n or in_head or t in title_words:
						covered += 1
					count += n + 15 * in_head
				if not covered:
					continue
				score = page_score + count + 40 * covered * covered // len(terms)
				if best is None or score > best[0]:
					best = (score, heading, text, idx)
			if best is None and page_score:
				best = (page_score, page['sections'][0][1] if page['sections'] else '', '', 0)
			if best is not None:
				section = _help_section_paths(page['sections'])[best[3]] if page['sections'] else best[1]
				results.append({'page': name, 'title': page['title'], 'section': section, 'score': best[0],
					'snippet': _help_snippet(best[2], terms)})
		results.sort(key=lambda r: -r['score'])
		seen = {}
		collapsed = []
		for r in results:
			key = (r['section'], r['snippet'])
			if key in seen and r['snippet']:
				seen[key]['alsoIn'] = seen[key].get('alsoIn', 0) + 1
				continue
			seen[key] = r
			collapsed.append(r)
		results = collapsed
	else:
		# Index not ready: match page names only (instant).
		for k, name in names.items():
			if qnorm and (qnorm == k or qnorm + 'class' == k):
				results.append({'page': name, 'score': 1000})
			elif raw_terms and all(t in k for t in raw_terms):
				results.append({'page': name, 'score': 100 - len(k)})
		results.sort(key=lambda r: -r['score'])
	return results[:limit]


def _help_section_paths(sections):
	"""'Parent/Child' path per (level, heading, text) section, so a heading repeated under different
	parents (OP_Class has 'General' under both Members and Methods) can be addressed. Level-1 headings
	(the page title / Summary) aren't used as parents."""
	paths, chain = [], []
	for lv, h, t in sections:
		chain = [(l, n) for l, n in chain if l < lv]
		paths.append('/'.join([n for l, n in chain if l >= 2] + [h]))
		chain.append((lv, h))
	return paths


def _help_pick_sections(sections, paths, want):
	"""Indexes of the sections a section= value selects: exact path, else exact heading, else
	substring of the path, each extended with the deeper-level subsections that follow it.
	An empty want selects everything."""
	if not want:
		return list(range(len(sections)))
	lows = [p.lower() for p in paths]
	heads = [h.lower() for lv, h, t in sections]
	hits = [i for i, p in enumerate(lows) if p == want] or [i for i, h in enumerate(heads) if h == want] or \
		[i for i, p in enumerate(lows) if want in p]
	picked = []
	for i in hits:
		j = i + 1
		while j < len(sections) and sections[j][0] > sections[i][0]:
			j += 1
		picked.extend(k for k in range(i, j) if k not in picked)
	return picked


def _help_page(name, prefer_class=False):
	"""(page, title, sections) from the index when ready, else parsed from the file now."""
	page = _help_resolve(name, prefer_class)
	state = _help_state()
	if state['status'] == 'ready' and page in state['pages']:
		entry = state['pages'][page]
		return page, entry['title'], entry['sections']
	with open(os.path.join(_offline_help_root(), page + '.htm'), encoding='utf-8-sig', errors='replace') as f:
		title, sections = _help_parse_page(f.read())
	return page, title, sections


def _help_par_entry(sections, par):
	"""The paragraph documenting parameter `par` (its line plus any menu items under it)."""
	needle = f'`{par.lower()}`'
	for level, heading, text in sections:
		if not heading.lower().startswith('parameters'):
			continue
		lines = text.split('\n')
		for i, line in enumerate(lines):
			if needle in line.lower() and not line.lstrip().startswith('- '):
				out = [line]
				for nxt in lines[i + 1:]:
					if nxt.lstrip().startswith('- '):
						out.append(nxt)
					else:
						break
				return heading, '\n'.join(out)
	return None, None


def _route_help(request, response, pars, **_):
	"""TouchDesigner docs from this install's offline help: q= searches, page= (or op=, class=)
	reads a page (summary + section list), &section= one section, &par= one parameter, &full=true
	everything. No args: status. POST reindex=true rebuilds the search index."""
	root = _offline_help_root()
	if not os.path.isdir(root):
		raise BridgeError("TD's offline help isn't installed with this TD, so /help is unavailable",
			code='help_unavailable', status=503, path=root)
	if _bool_param(pars, 'reindex', False):
		_require_write_method(request, '/help?reindex=true')
		_ok_json(response, _help_status(_help_start_index(rebuild=True)))
		return
	query = _first_param(pars, 'q')
	name = _first_param(pars, 'page') or _first_param(pars, 'op') or _first_param(pars, 'class')
	if query:
		state = _help_start_index()
		limit = max(1, min(int(_first_param(pars, 'limit', '10')), 50))
		result = {'query': query, 'results': _help_search(query, limit), 'index': _help_status(state)}
		if state['status'] != 'ready':
			result['note'] = ('the full-text index is still building, so these are page-name matches only; '
				'retry after index.retryAfter seconds for full-text results')
		_ok_json(response, result)
		return
	if not name:
		state = _help_state()
		_ok_json(response, {'root': root, 'index': _help_status(state), 'usage': [
			'/help?q=feedback loop', '/help?page=Noise_TOP', '/help?op=noiseTOP&section=Parameters',
			'/help?op=noiseTOP&par=period', '/help?class=OP&section=Methods/General', '/help?page=Noise_TOP&full=true']})
		return
	_help_start_index()	# warm the index for later searches
	page, title, sections = _help_page(name, prefer_class=not _first_param(pars, 'page') and not _first_param(pars, 'op'))
	paths = _help_section_paths(sections)
	out ={'page': page, 'title': title, 'url': _HELP_URL + page,
		'sections': [dict({'heading': h, 'level': lv, 'chars': len(t)}, **({'path': p} if p != h else {}))
			for p, (lv, h, t) in zip(paths, sections)]}
	par = _first_param(pars, 'par')
	section = _first_param(pars, 'section')
	if par:
		heading, text = _help_par_entry(sections, par)
		if text is None:
			raise BridgeError(f"no parameter '{par}' documented on {page}", code='help_par_not_found', status=404,
				page=page)
		out.update(section=heading, text=text)
	elif section or _bool_param(pars, 'full', False):
		want = re.sub(r'\s*[/>]\s*', '/', (section or '').strip().lower())
		picked = _help_pick_sections(sections, paths, want)
		if not picked:
			raise BridgeError(f"no section '{section}' on {page}", code='help_section_not_found', status=404,
				validValues=paths, hint='a heading matches its subsections too; Parent/Child picks one nested heading')
		text = '\n\n'.join(f'## {paths[i]}\n{sections[i][2]}' for i in picked if sections[i][2] or len(picked) == 1)
		cap = _HELP_SECTION_CAP * (2 if not want else 1)
		if len(text) > cap:
			out['truncated'] = True
			out['hint'] = 'narrow it down with section=<one heading> or par=<parameter name>'
			text = text[:cap]
		out['text'] = text
	else:
		summary = sections[0][2] if sections else ''
		out['summary'] = summary[:3000]
		out['hint'] = 'add section=<heading> (substring ok, e.g. Parameters), par=<name>, or full=true'
	_ok_json(response, out)


def _par_help():
	"""TD's own TDParameterHelp.json ({family: {opType: {summary, label, parameters}}}), cached.
	Gives every op type's parameters without creating a probe op."""
	if bridge_state._PAR_HELP is None:
		try:
			with open(_par_help_path(), encoding='utf-8') as f:
				bridge_state._PAR_HELP = json.load(f).get('help', {})
		except (OSError, ValueError):
			bridge_state._PAR_HELP = {}
	return bridge_state._PAR_HELP


def _all_op_types():
	return [t for fam in _par_help().values() for t in fam]


def _op_type_help(op_type):
	for fam in _par_help().values():
		if op_type in fam:
			return fam[op_type]
	return None


def _route_opinfo(request, response, pars, **_):
	"""Schema of an operator type (?opType=noiseTOP): summary and every parameter (name, label,
	type) from TD's own help file, OP-reference pars, and -- from a short-lived probe op, skip with
	probe=false -- wire input count and menu values (menus=true). summaries=true adds each par's
	help text."""
	opType = _first_param(pars, 'opType')
	if not opType:
		raise BridgeError("missing required 'opType' query parameter", code='missing_param', param='opType')
	help_entry = _op_type_help(opType)
	if help_entry is None and opType not in _all_op_types():
		raise BridgeError(f"unknown operator type '{opType}'", code='invalid_op_type',
			suggestions=_suggest(opType, _all_op_types()) or None)
	result = {'opType': opType}
	op_families = ('OP', 'COMP', 'TOP', 'CHOP', 'SOP', 'DAT', 'MAT', 'POP', 'Object', 'PanelCOMP')
	if help_entry:
		with_summaries = _bool_param(pars, 'summaries')
		result['summary'] = help_entry.get('summary', '')
		params = {}
		for name, info in (help_entry.get('parameters') or {}).items():
			entry = {'label': info.get('label'), 'type': info.get('parType')}
			if with_summaries and info.get('summary'):
				entry['summary'] = info['summary']
			params[name] = entry
		result['parameters'] = params
		result['opRefParams'] = [{'name': n, 'label': p['label'], 'allowMultiple': False}
			for n, p in params.items() if p['type'] in op_families]
	if _bool_param(pars, 'probe', True):
		# Wire inputs and live menu values aren't in the help file; read them from a probe op.
		try:
			dummy = op('/').create(opType, '_schema_probe')
		except Exception as e:
			raise BridgeError(f"cannot create operator of type '{opType}': {e}", code='invalid_op_type')
		try:
			result['wireInputCount'] = len(dummy.inputConnectors) if hasattr(dummy, 'inputConnectors') else 0
			if 'opRefParams' not in result:
				result['opRefParams'] = [{'name': p.name, 'label': p.label, 'allowMultiple': False}
					for p in dummy.pars('*') if p.isOP]
			if _bool_param(pars, 'menus'):
				result['menus'] = {p.name: list(p.menuNames or []) for p in dummy.pars('*') if p.isMenu and p.style == 'Menu'}
		finally:
			dummy.destroy()
	_ok_json_sorted(response, result)
