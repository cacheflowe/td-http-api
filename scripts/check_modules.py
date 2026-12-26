"""Static checks for the bridge's Python modules (src/*.py). Standard library only; TD not needed.

	python scripts/check_modules.py [folder]

Each module is a DAT inside the bridge COMP, and TouchDesigner imports DATs by its own rules
(tested on build 2025.33550), so this fails on:
	- a sibling import inside a function: TD resolves it from the caller, so it fails or silently
	  returns another bridge's copy of the module
	- circular imports: TD refuses to compile them
	- a module not named bridge_*: a DAT shadows any library module of the same name
	- importing a sibling's name that doesn't exist, or one that gets rebound with `global` (the
	  importer keeps the old value; use module.name instead), or reassigning an imported one
	- names that are neither defined, imported, built in nor a TouchDesigner global
"""
import ast
import builtins
import glob
import os
import symtable
import sys

MAIN = 'td_http_api'
# What TD puts in every DAT's globals and the bridge uses. Operator types (noiseTOP) match by suffix.
TD_GLOBALS = {'op', 'ops', 'ui', 'project', 'app', 'me', 'mod', 'run', 'parent', 'absTime', 'tdu', 'ParMode',
	'root', 'debug', 'td', 'OP', 'COMP', 'TOP', 'CHOP', 'SOP', 'DAT', 'MAT', 'POP'}
FAMILIES = ('COMP', 'TOP', 'CHOP', 'SOP', 'DAT', 'MAT', 'POP')
MODULE_ATTRS = {'__file__', '__name__', '__doc__'}
# Called by the Web Server DAT and by the startup DATs that setup_component() writes.
MAIN_EXPORTS = {'onHTTPRequest', 'onWebSocketOpen', 'onWebSocketClose', 'onWebSocketReceiveText',
	'onWebSocketReceiveBinary', 'onServerStart', 'onServerStop', 'start_server', 'on_project_save',
	'refresh_labels', 'copy_prompt', 'open_dashboard', 'setup_component'}


def is_td_global(name):
	return name in TD_GLOBALS or (name.endswith(FAMILIES) and name[0].islower())


def top_level_names(table):
	"""Names bound at module level, including ones only assigned through `global` in a function."""
	names = {s.get_name() for s in table.get_symbols() if s.is_assigned() or s.is_imported() or s.is_namespace()}
	for t in walk_tables(table):
		names |= {s.get_name() for s in t.get_symbols() if s.is_declared_global() and s.is_assigned()}
	return names


def walk_tables(table):
	for child in table.get_children():
		yield child
		yield from walk_tables(child)


def sibling_imports(tree, modules):
	"""(node, sibling module, [(name, alias)] or None, inside a function?) for each sibling import."""
	found = []

	def visit(node, in_function):
		for child in ast.iter_child_nodes(node):
			if isinstance(child, ast.Import):
				found.extend((child, a.name, None, in_function) for a in child.names if a.name in modules)
			elif isinstance(child, ast.ImportFrom) and child.module in modules:
				found.append((child, child.module, [a.name for a in child.names], in_function))
			visit(child, in_function or isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)))

	visit(tree, False)
	return found


def rebound_names(modules):
	"""{module: names rebound after load}: by `global` in the module, or `module.name = ...` elsewhere."""
	out = {m: set() for m in modules}
	for m, (tree, _) in modules.items():
		aliases = {a.asname or a.name: a.name for n in ast.walk(tree) if isinstance(n, ast.Import)
			for a in n.names if a.name in modules}
		for n in ast.walk(tree):
			if isinstance(n, ast.Global):
				out[m].update(n.names)
			elif (isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store) and isinstance(n.value, ast.Name)
					and n.value.id in aliases):
				out[aliases[n.value.id]].add(n.attr)
	return out


def find_cycle(graph):
	done, path = set(), []

	def visit(m):
		if m in path:
			return path[path.index(m):] + [m]
		if m in done:
			return None
		path.append(m)
		for dep in sorted(graph[m]):
			cycle = visit(dep)
			if cycle:
				return cycle
		path.pop()
		done.add(m)
		return None

	return next((c for c in map(visit, sorted(graph)) if c), None)


def check(folder):
	problems, modules, tables = [], {}, {}
	for path in sorted(glob.glob(os.path.join(folder, '*.py'))):
		name = os.path.splitext(os.path.basename(path))[0]
		with open(path, encoding='utf-8') as f:
			source = f.read()
		try:
			modules[name] = (ast.parse(source, path), path)
		except SyntaxError as e:
			return [f'{path}:{e.lineno}: {e.msg}'], modules
		tables[name] = symtable.symtable(source, path, 'exec')
		if name != MAIN and not name.startswith('bridge_'):
			problems.append(f'{path}: module names must start with bridge_')
	if MAIN not in modules:
		return problems + [f'{folder}: no {MAIN}.py'], modules

	names = {m: top_level_names(t) for m, t in tables.items()}
	rebound = rebound_names(modules)
	graph = {m: set() for m in modules}
	for m, (tree, path) in modules.items():
		own_globals = {x for n in ast.walk(tree) if isinstance(n, ast.Global) for x in n.names}
		for node, dep, imported, in_function in sibling_imports(tree, modules):
			graph[m].add(dep)
			where = f'{path}:{node.lineno}'
			if in_function:
				problems.append(f'{where}: import of {dep} inside a function; move it to the top of the file')
			for n in imported or ():
				if n == '*':
					problems.append(f"{where}: 'from {dep} import *' hides what is used; name the imports")
				elif n not in names[dep]:
					problems.append(f'{where}: {dep} has no {n}')
				elif n in own_globals:
					problems.append(f"{where}: {n} is reassigned here with `global`, which {dep} never sees; set {dep}.{n}")
				elif n in rebound[dep]:
					problems.append(f'{where}: {n} is rebound at run time, so this copy goes stale; use {dep}.{n}')
		aliases = {a.asname or a.name: a.name for n in tree.body if isinstance(n, ast.Import)
			for a in n.names if a.name in modules}
		for n in ast.walk(tree):
			if (isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in aliases
					and n.attr not in names[aliases[n.value.id]]):
				problems.append(f'{path}:{n.lineno}: {aliases[n.value.id]} has no {n.attr}')
		used = {s.get_name() for t in [tables[m], *walk_tables(tables[m])] for s in t.get_symbols()
			if s.is_referenced() and (s.is_global() or t is tables[m])}
		lines = {}
		for n in ast.walk(tree):
			if isinstance(n, ast.Name):
				lines.setdefault(n.id, n.lineno)
		for n in sorted(used - names[m] - MODULE_ATTRS - set(dir(builtins))):
			if not is_td_global(n):
				problems.append(f'{path}:{lines.get(n, 1)}: undefined name {n}')
	cycle = find_cycle(graph)
	if cycle:
		problems.append('circular import: ' + ' -> '.join(cycle))
	for n in sorted(MAIN_EXPORTS - names[MAIN]):
		problems.append(f'{modules[MAIN][1]}: must define or import {n} (called by the bridge COMP\'s DATs)')
	return problems, modules


def main():
	folder = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src')
	problems, modules = check(os.path.normpath(folder))
	for p in problems:
		print(p)
	print(f"[check_modules] {len(modules)} module(s): " + (f'{len(problems)} problem(s)' if problems else 'ok'))
	return 1 if problems else 0


if __name__ == '__main__':
	sys.exit(main())
