"""Record what the bridge's routes answer, and compare two recordings. For refactors that must not
change behaviour: record before, record after, diff.

	python scripts/compare_routes.py record tmp/before.json [--port N]
	python scripts/compare_routes.py diff tmp/before.json tmp/after.json

Needs td-http-api.toe open in TouchDesigner. It works in /project1/_agent_sandbox, which must not
exist yet and is deleted afterwards. Values that differ on every run (times, frame numbers, job ids)
are masked. Routes it leaves alone, and why, are in NOT_CALLED.
"""
import argparse
import difflib
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from release import ROOT, find_bridge

SB = '/project1/_agent_sandbox'
NOT_CALLED = {
	'/save': 'writes the .toe',
	'/save-external-tox': 'writes the dev tox',
	'/export-release': 'writes build/; test the exported tox separately (docs/RELEASING.md)',
	'/reload': 'reloads the project modules being compared',
	'/examples-refresh': 'rebuilds the per-machine catalog',
	'/select': "moves the user's network editor",
}
# Keys whose values change from run to run. Masked by type, so a value turning into null still shows.
VOLATILE = {'time', 'generatedAt', 'frame', 'uptime', 'uptimeSeconds', 'epoch', 'id', 'jobId', 'waitSeconds', 'expectedSeconds',
	'created', 'finished', 'ms', 'durationMs', 'duration', 'cookTime', 'cpuCookTime', 'gpuCookTime', 'cookFrame',
	'cookedThisFrame', 'cookedPreviousFrame', 'totalCooks', 'cookAbsFrame', 'cpuMemory', 'gpuMemory', 'seconds', 'fps',
	'absFrame', 'cookRate', 'webServerCpuCookTime', 'webServerTotalCooks', 'sampledAt', 'ts', 'callbackElapsedMs'}


def q(uri, /, **args):
	return uri + ('?' + urllib.parse.urlencode(args) if args else '')


def rpc(method, **params):
	return 'POST', '/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}


def tool(name, /, **arguments):
	return rpc('tools/call', name=name, arguments=arguments)


# (method, path, body), in order: later calls use what earlier ones built.
CALLS = [
	('GET', '/', None), ('GET', '/health', None), ('GET', '/server-info', None), ('GET', '/project', None),
	('GET', '/init', None), ('GET', '/ui', None), ('GET', '/routes', None), ('GET', '/schema', None),
	('GET', q('/schema', examples='true'), None), ('GET', q('/schema', route='/par'), None), ('GET', '/smoketest', None),
	('GET', '/cache', None), ('GET', '/selected', None), ('GET', q('/nosuch'), None),
	('GET', '/docs', None), ('GET', q('/docs', list='true'), None), ('GET', q('/docs', name='td-http-api-reference', toc='true'), None),
	('GET', q('/docs', name='nosuch'), None), ('GET', '/context', None), ('GET', q('/context', name='CLAUDE'), None),
	('GET', q('/examples', q='feedback', limit=5), None), ('GET', q('/examples.tsv', q='feedback'), None),
	('GET', q('/help', q='feedback loop'), None), ('GET', q('/help', op='noiseTOP', par='period'), None),
	('GET', q('/help', **{'class': 'OP'}), None), ('GET', q('/help', op='nosuchTOP'), None), ('GET', '/help', None),
	('GET', q('/opinfo', opType='noiseTOP'), None), ('GET', q('/opinfo', opType='noizeTOP'), None),
	('POST', '/build', {'parent': SB, 'annotate': 'Chain', 'ops': [
		{'name': 'noise1', 'type': 'noiseTOP', 'params': {'period': 2, 'resolutionw': 64, 'resolutionh': 64, 'outputresolution': 'custom'}},
		{'name': 'level1', 'type': 'levelTOP', 'params': {'opacity': {'expr': '0.25 + 0.25'}, 'nosuchpar': 1}},
		{'name': 'out1', 'type': 'nullTOP', 'comment': 'end', 'flags': {'viewer': True}}, {'name': 'bad', 'type': 'nosuchTOP'}],
		'connections': [{'from': 'noise1', 'to': 'level1'}, {'from': 'level1', 'to': 'out1'}]}),
	('POST', q('/create', parent=SB, opType='constantCHOP', name='const1'), None),
	('POST', q('/create', parent=SB, opType='baseCOMP', name='base1'), None),
	('POST', q('/create', parent=SB, opType='textDAT', name='text1', x=900, y=-600), None),
	('POST', q('/create', parent=SB, opType='tableDAT', name='table1'), None),
	('POST', q('/create', parent=SB, opType='nullTOP', name='null1', inputs=f'{SB}/out1'), None),
	('POST', q('/create', parent=SB, opType='nosuchTOP'), None), ('GET', q('/create', parent=SB, opType='nullTOP'), None),
	('POST', q('/create', parent=SB, opType='nullTOP', name='stacked', x=900, y=-600), None),
	('POST', q('/insert', path=f'{SB}/null1', opType='blurTOP', name='blur1'), None),
	('POST', q('/wire', path=f'{SB}/stacked', inputs=f'{SB}/noise1'), None),
	('POST', q('/duplicate', path=f'{SB}/noise1', name='noise2'), None),
	('POST', q('/duplicate', paths=f'{SB}/noise1,{SB}/level1', dx=0, dy=-400), None),
	('GET', q('/par', path=f'{SB}/noise1', par='period'), None), ('GET', q('/par', path=f'{SB}/noise1', par='perod'), None),
	('POST', q('/par', path=f'{SB}/noise1', par='period', value=3), None),
	('POST', q('/par', path=f'{SB}/noise1', par='type', value='nosuch'), None),
	('POST', q('/par', path=f'{SB}/noise1', par='gain', expr='1 + 1'), None),
	('POST', q('/par', path=f'{SB}/noise1', par='gain', reset='true'), None),
	('POST', '/par', {'set': {f'{SB}/noise1': {'t': [1, 2, 3], 'mono': False}, f'{SB}/nosuch': {'x': 1}}}),
	('GET', q('/pars', path=f'{SB}/level1'), None), ('GET', q('/parsearch', path=SB, name='resolution*'), None),
	('POST', q('/pulse', path=f'{SB}/noise1', par='period'), None),
	('POST', q('/dat', path=f'{SB}/text1'), 'hello\nworld\n'), ('GET', q('/dat', path=f'{SB}/text1'), None),
	('POST', q('/dat', path=f'{SB}/text1', mode='edit'), {'old': 'world', 'new': 'there'}),
	('POST', q('/dat', path=f'{SB}/text1', mode='edit'), {'old': 'absent', 'new': 'x'}),
	('POST', q('/dat', path=f'{SB}/table1', mode='rows'), {'rows': [['a', 'b'], [1, 2]]}),
	('GET', q('/dat', path=f'{SB}/table1'), None), ('GET', q('/dat', path=f'{SB}/text1', format='raw'), None),
	('POST', q('/custompars', path=f'{SB}/base1'), {'actions': [
		{'action': 'add', 'page': 'Test', 'name': 'Speed', 'style': 'Float', 'default': 1, 'min': 0, 'max': 5}]}),
	('POST', q('/custompars', path=f'{SB}/base1'), {'actions': [{'action': 'add', 'page': 'T', 'name': 'bad', 'style': 'Flot'}]}),
	('GET', q('/custompars', path=f'{SB}/base1'), None),
	('POST', q('/comment', path=f'{SB}/noise1', text='source'), None),
	('POST', q('/flag', path=f'{SB}/noise1', name='viewer', value='false'), None),
	('POST', q('/flag', path=f'{SB}/noise1', name='veiwer'), None),
	('POST', q('/bypass', path=f'{SB}/blur1'), None),
	('POST', q('/annotate', paths=f'{SB}/noise2', title='Copy', parent=SB), None),
	('POST', q('/move', path=f'{SB}/const1', x=-500, y=-500), None),
	('POST', q('/move', paths=f'{SB}/const1,{SB}/table1', dx=-100, dy=0), None),
	('GET', q('/network', path=SB), None), ('GET', q('/network', path=SB, detail='full', recursive='true'), None),
	('GET', q('/network.mmd', path=SB), None), ('GET', q('/bounds', path=SB), None), ('GET', q('/errors', path=SB), None),
	('GET', q('/cookstats', path=SB), None), ('GET', q('/network', path=f'{SB}/nosuch'), None),
	('GET', q('/tidy', parent=SB, dryRun='true', nodes='true'), None), ('POST', q('/tidy', parent=SB, nodes='true'), None),
	('POST', q('/layout', parent=SB, horizontal='true'), None),
	('GET', q('/sample', path=f'{SB}/noise1', grid=2), None), ('GET', q('/snapshot', path=f'{SB}/noise1'), None),
	('GET', q('/snapshot', path=f'{SB}/noise1', frames=2), 'JOB'), ('GET', q('/chop', path=f'{SB}/const1'), None),
	('GET', q('/chop', path=f'{SB}/const1', record=0.1), 'JOB'), ('GET', q('/job', id='nosuch'), None),
	('POST', '/run', "print(op('" + SB + "').name)"), ('POST', '/run', 'print(1/0)'),
	('POST', '/diff', {'before': {'nodes': [{'path': '/a'}], 'wires': [], 'references': []},
		'after': {'nodes': [{'path': '/b'}], 'wires': [], 'references': []}}),
	('GET', q('/logs', limit=1), None),
	rpc('initialize', protocolVersion='2025-06-18', capabilities={}), rpc('ping'), rpc('tools/list'), rpc('nosuch'),
	tool('td_bounds', path=SB), tool('td_par', path=f'{SB}/noise1', par='period', value='4'),
	tool('td_flag', path=f'{SB}/noise1', name='viewer'), tool('td_help', op='noiseTOP', par='period'),
	tool('td_snapshot', path=f'{SB}/noise1'), tool('td_nosuch'), tool('td_dat', path=f'{SB}/nosuch'),
	('POST', q('/delete', path=f'{SB}/noise2'), None), ('POST', q('/delete', path=f'{SB}/nosuch'), None),
	('GET', q('/delete', path=f'{SB}/noise1'), None), ('GET', q('/network', path=SB), None),
]


def send(port, method, path, body=None, timeout=20):
	"""(status, content type, raw bytes); an HTTP error is an answer here, not an exception."""
	headers = {}
	if isinstance(body, dict):
		body, headers = json.dumps(body), {'Content-Type': 'application/json'}
	data = body.encode('utf-8') if body is not None else (b'' if method == 'POST' else None)
	req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', data=data, method=method, headers=headers)
	try:
		with urllib.request.urlopen(req, timeout=timeout) as r:
			return r.status, r.headers.get('Content-Type', ''), r.read()
	except urllib.error.HTTPError as e:
		return e.code, e.headers.get('Content-Type', ''), e.read()


def mask(value, key=None):
	if key in VOLATILE and isinstance(value, (int, float, str)):
		return f'<{type(value).__name__}>'
	if key == 'jobs':	# recent job ids, which outlive a recording
		return '<jobs>'
	if key == 'traceback':	# file names and line numbers move when code does
		return ['<traceback>', value[-1]] if value else value
	if isinstance(value, dict):
		return {k: mask(v, k) for k, v in value.items()}
	if isinstance(value, list):
		return [mask(v) for v in value]
	if isinstance(value, str):
		if key == 'text' and value[:1] in '{[':	# MCP wraps a route's JSON in a string
			try:
				return mask(json.loads(value))
			except ValueError:
				pass
		value = re.sub(r'File "[^"]*/(td_http_api|bridge_\w+)", line \d+', 'File <bridge>, line <n>', value)	# /run tracebacks
		return re.sub(r'\b(snapshot|chop)-\d+-\d+', r'\1-<job>', value)
	return value


def answer(status, ctype, raw):
	out = {'status': status, 'type': ctype}
	if raw[:4] == b'\x89PNG' or b'\0' in raw[:200]:
		out['binary'] = f'{len(raw)} bytes, sha1 {hashlib.sha1(raw).hexdigest()}'
		return out
	text = raw.decode('utf-8', 'replace')
	try:
		out['json'] = mask(json.loads(text))
	except ValueError:
		out['text'] = mask(text).splitlines()
	return out


def job_answer(port, raw):
	"""Wait for a background capture and return its final status."""
	job = json.loads(raw).get('jobId')
	deadline = time.time() + 10
	while job and time.time() < deadline:
		res = send(port, 'GET', q('/job', id=job))
		if json.loads(res[2]).get('status') != 'running':
			return answer(*res)
		time.sleep(0.1)
	return {'json': 'no job, or it did not finish in 10 s'}


def run_script(port, script):
	res = json.loads(send(port, 'POST', '/run', script)[2])
	if res.get('error'):
		sys.exit(f"[compare_routes] {res['error']}")
	return res['output'].strip()


def record(args):
	port, info = find_bridge(args.port)
	if os.path.normcase(os.path.normpath(info.get('projectFolder', ''))) != os.path.normcase(os.path.normpath(ROOT)):
		sys.exit(f"[compare_routes] port {port} is another project ({info.get('project')}); not touching it")
	if run_script(port, f"print(op('{SB}') is not None)") == 'True':
		sys.exit(f'[compare_routes] {SB} already exists; delete it first if nobody needs it')
	routes = {r['uri'] for r in json.loads(send(port, 'GET', '/routes')[2])}
	called = {p.split('?')[0] for _, p, _ in CALLS}
	missed = sorted(routes - called - set(NOT_CALLED))
	if missed:
		print('[compare_routes] warning: no call covers ' + ', '.join(missed))
	created = json.loads(send(port, 'POST', q('/create', parent='/project1', opType='baseCOMP', name='_agent_sandbox'))[2])
	if created.get('path') != SB:
		sys.exit(f'[compare_routes] could not create the sandbox: {created}')
	out, start = {}, time.time()
	try:
		for i, (method, path, body) in enumerate(CALLS):
			status, ctype, raw = send(port, method, path, None if body == 'JOB' else body)
			name = f'{i:03d} {method} {path}' + (f" {body['method']} {body['params'].get('name', '')}".rstrip() if path == '/mcp' else '')
			out[name] = answer(status, ctype, raw)
			if body == 'JOB':
				out[name]['job'] = job_answer(port, raw)
	finally:
		run_script(port, f"o = op('{SB}')\nif o: o.destroy()")
	os.makedirs(os.path.dirname(os.path.abspath(args.file)), exist_ok=True)
	with open(args.file, 'w', encoding='utf-8', newline='\n') as f:
		json.dump(out, f, indent=1)
	print(f'[compare_routes] {len(out)} answers from {len(called & routes)} of {len(routes)} routes in '
		f'{time.time() - start:.1f} s -> {args.file}')
	return 0


def diff(args):
	before, after = (json.load(open(f, encoding='utf-8')) for f in (args.before, args.after))
	changed = 0
	for name in list(before) + [n for n in after if n not in before]:
		a, b = before.get(name), after.get(name)
		if a == b:
			continue
		changed += 1
		lines = [json.dumps(x, indent=1).splitlines() if x is not None else [] for x in (a, b)]
		delta = [l for l in difflib.unified_diff(*lines, lineterm='', n=0) if not l.startswith(('---', '+++', '@@'))]
		print(f'\n{name}')
		print('\n'.join('  ' + l[:200] for l in delta[:args.lines]))
		if len(delta) > args.lines:
			print(f'  ... {len(delta) - args.lines} more lines')
	print(f'\n[compare_routes] {changed} of {len(before)} answers differ' if changed else
		f'[compare_routes] all {len(before)} answers match')
	return 1 if changed else 0


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	sub = ap.add_subparsers(dest='cmd', required=True)
	p = sub.add_parser('record', help='call the routes and save the answers')
	p.add_argument('file')
	p.add_argument('--port', type=int)
	p.set_defaults(func=record)
	p = sub.add_parser('diff', help='compare two recordings; exit 1 if they differ')
	p.add_argument('before')
	p.add_argument('after')
	p.add_argument('--lines', type=int, default=12, help='diff lines shown per answer')
	p.set_defaults(func=diff)
	args = ap.parse_args()
	sys.exit(args.func(args))


if __name__ == '__main__':
	main()
