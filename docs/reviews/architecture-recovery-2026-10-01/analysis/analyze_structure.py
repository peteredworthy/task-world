"""Recover bounded architectural facts from the cached Python AST index.

Run from repository root with uv run python <this-file>. No application import,
database access, or Git mutation is involved. Dependency edges are potential
imports, never evidence of runtime calls. Test indicators are syntactic proxies.
"""
from __future__ import annotations

import ast
import hashlib
import gzip
import json
from collections import Counter, defaultdict
from pathlib import Path


def group(module: str) -> str:
    return module.split('.')[1] if module.startswith('orchestrator.') else module.split('.')[0]


def components(edges: dict[str, set[str]]) -> list[list[str]]:
    number = 0
    stack: list[str] = []
    active: set[str] = set()
    indices: dict[str, int] = {}
    low: dict[str, int] = {}
    found: list[list[str]] = []

    def visit(node: str) -> None:
        nonlocal number
        indices[node] = low[node] = number
        number += 1
        stack.append(node)
        active.add(node)
        for target in edges.get(node, set()):
            if target not in indices:
                visit(target)
                low[node] = min(low[node], low[target])
            elif target in active:
                low[node] = min(low[node], indices[target])
        if low[node] == indices[node]:
            part: list[str] = []
            while stack:
                target = stack.pop()
                active.remove(target)
                part.append(target)
                if target == node:
                    break
            found.append(sorted(part))

    for node in sorted(edges):
        if node not in indices:
            visit(node)
    return sorted(found, key=lambda part: (-len(part), part))


class ExtraFacts(ast.NodeVisitor):
    def __init__(self) -> None:
        self.type_depth = 0
        self.function_depth = 0
        self.import_context: dict[int, dict[str, bool]] = {}
        self.annotations: Counter[str] = Counter()
        self.broad_except: list[dict] = []
        self.sets: list[dict] = []
        self.param_uses: list[dict] = []
        self.tests: list[dict] = []

    def visit_If(self, node: ast.If) -> None:
        is_type = ast.unparse(node.test) in ('TYPE_CHECKING', 'typing.TYPE_CHECKING')
        self.visit(node.test)
        self.type_depth += is_type
        for child in node.body:
            self.visit(child)
        self.type_depth -= is_type
        for child in node.orelse:
            self.visit(child)

    def visit_Import(self, node: ast.Import) -> None:
        self.import_context[node.lineno] = {'type_only': bool(self.type_depth), 'local': bool(self.function_depth)}

    visit_ImportFrom = visit_Import

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.annotations[ast.unparse(node.annotation)] += 1
        self.generic_visit(node)

    def visit_Set(self, node: ast.Set) -> None:
        values = [ast.unparse(value) for value in node.elts]
        if any(any(word in value.lower() for word in ('completed', 'failed', 'cancelled', 'stopping', 'finalized', 'building', 'verifying')) for value in values):
            self.sets.append({'line': node.lineno, 'values': values})
        self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        broad = node.type is None or ast.unparse(node.type) in ('Exception', 'BaseException')
        if broad:
            self.broad_except.append({'line': node.lineno, 'type': ast.unparse(node.type) if node.type else 'bare', 'raises': any(isinstance(child, ast.Raise) for child in ast.walk(node))})
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        args = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
        for arg in args:
            if arg.annotation:
                text = ast.unparse(arg.annotation)
                self.annotations[text] += 1
                if text in ('GraphProjection', 'Run', 'RunModel', 'ExecutionAttemptValue'):
                    direct = sorted({child.attr for child in ast.walk(node) if isinstance(child, ast.Attribute) and isinstance(child.value, ast.Name) and child.value.id == arg.arg})
                    subscript = sum(isinstance(child, ast.Subscript) and isinstance(child.value, ast.Name) and child.value.id == arg.arg for child in ast.walk(node))
                    self.param_uses.append({'function': node.name, 'line': node.lineno, 'parameter': arg.arg, 'type': text, 'attributes': direct, 'subscripts': subscript})
        if node.name.startswith('test_'):
            assertions = [ast.unparse(child.test) for child in ast.walk(node) if isinstance(child, ast.Assert)]
            self.tests.append({'name': node.name, 'line': node.lineno, 'assertions': len(assertions), 'private_assertions': sum('._' in text for text in assertions), 'decorators': [ast.unparse(deco) for deco in node.decorator_list]})
        self.function_depth += 1
        self.generic_visit(node)
        self.function_depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef


def main() -> None:
    root = Path.cwd()
    destination = Path(__file__).resolve().parent
    index_path = destination / 'structural-index.json'
    index = json.loads(index_path.read_text() if index_path.exists() else gzip.decompress(index_path.with_suffix('.json.gz').read_bytes()))
    production = {name: rec for name, rec in index.items() if rec['path'].startswith('src/')}
    edges: dict[str, set[str]] = {name: set() for name in production}
    eager: dict[str, set[str]] = {name: set() for name in production}
    edge_evidence: list[dict] = []
    extras: dict[str, dict] = {}
    all_tests: list[dict] = []
    manifests: list[dict] = []
    for name, rec in index.items():
        source = (root / rec['path']).read_bytes()
        facts = ExtraFacts()
        facts.visit(ast.parse(source))
        extra = {'annotations': dict(facts.annotations), 'broad_except': facts.broad_except, 'state_sets': facts.sets, 'parameter_uses': facts.param_uses, 'test_functions': facts.tests}
        extras[name] = extra
        manifests.append({'path': rec['path'], 'sha256': hashlib.sha256(source).hexdigest(), 'bytes': len(source)})
        all_tests.extend({'path': rec['path'], **test} for test in facts.tests)
        if name not in production:
            continue
        for imp in rec['imports']:
            targets: set[str] = set()
            if imp['mod'] in production:
                targets.add(imp['mod'])
            child = imp['mod'] + '.' + (imp['name'] or '')
            if child in production:
                targets.add(child)
            context = facts.import_context.get(imp['line'], {'type_only': False, 'local': imp['local']})
            for target in targets - {name}:
                edge_evidence.append({'from': name, 'to': target, 'path': rec['path'], 'line': imp['line'], 'name': imp['name'], **context})
                if not context['type_only']:
                    edges[name].add(target)
                    if not context['local']:
                        eager[name].add(target)
    incoming: dict[str, set[str]] = defaultdict(set)
    for name, targets in edges.items():
        for target in targets:
            incoming[target].add(name)
    counts: dict[str, Counter] = defaultdict(Counter)
    for name, rec in production.items():
        counts[group(name)]['files'] += 1
        counts[group(name)]['lines'] += rec['loc']
        counts[group(name)]['functions'] += sum(definition['kind'] != 'class' for definition in rec['defs'])
        counts[group(name)]['classes'] += sum(definition['kind'] == 'class' for definition in rec['defs'])
        counts[group(name)]['local_imports'] += sum(imp['local'] for imp in rec['imports'])
    matrix: Counter[tuple[str, str]] = Counter()
    for name, targets in edges.items():
        for target in targets:
            if group(name) != group(target):
                matrix[group(name), group(target)] += 1
    # Python executes package __init__ files while importing a leaf module.
    # Include that effect for reachability, without inventing metric edges.
    reach_edges = {name: set(targets) for name, targets in edges.items()}
    for name in production:
        parts = name.split('.')
        reach_edges[name].update('.'.join(parts[:i]) for i in range(1, len(parts)) if '.'.join(parts[:i]) in production)
    entry = ['orchestrator.cli.main', 'orchestrator.api.app']
    seen: set[str] = set()
    pending = list(entry)
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        pending.extend(reach_edges.get(name, set()) - seen)
    src_only = {name: rec for name, rec in extras.items() if name in production}
    report = {
        'method': 'AST-derived potential Python import edges, with type-only imports excluded. Eager graph additionally excludes function-local imports. Public __init__ imports are included as written; no synthetic parent-package edges. Reachability is an upper bound from API/CLI imports, not function-call reachability. Script entry points and dynamic plugin paths need manual classification.',
        'entry_points': entry,
        'metrics': {'python_files': len(index), 'production_modules': len(production), 'production_lines': sum(rec['loc'] for rec in production.values()), 'test_files': sum(rec['path'].startswith('tests/') for rec in index.values()), 'test_functions': len(all_tests), 'routes': sum(len(rec['routes']) for rec in production.values()), 'cli_decorators': sum(len(rec['cli']) for rec in production.values()), 'potential_module_edges': sum(map(len, edges.values())), 'cross_package_module_edges': sum(matrix.values()), 'local_import_statements': sum(imp['local'] for rec in production.values() for imp in rec['imports']), 'broad_except_handlers': sum(len(rec['broad_except']) for rec in src_only.values()), 'broad_except_without_raise_in_handler': sum(not item['raises'] for rec in src_only.values() for item in rec['broad_except']), 'private_assertion_functions': sum(test['private_assertions'] > 0 for test in all_tests), 'patch_sites': sum(len(rec['patches']) for name, rec in index.items() if rec['path'].startswith('tests/')), 'sql_call_candidates': sum(len(rec['sql']) for rec in production.values())},
        'packages': [{'name': name, **counter} for name, counter in sorted(counts.items())],
        'matrix': [{'from': source, 'to': target, 'count': count} for (source, target), count in sorted(matrix.items())],
        'modules': [{'name': name, 'path': rec['path'], 'lines': rec['loc'], 'in': len(incoming[name]), 'out': len(edges[name]), 'group': group(name), 'import_reachable': name in seen} for name, rec in production.items()],
        'potential_cycles': [part for part in components(edges) if len(part) > 1],
        'eager_cycles': [part for part in components(eager) if len(part) > 1],
        'not_import_reached': sorted(set(production) - seen),
        'edge_evidence': edge_evidence,
        'routes': [{'module': name, 'path_file': rec['path'], **route} for name, rec in production.items() for route in rec['routes']],
        'cli': [{'module': name, 'path_file': rec['path'], **command} for name, rec in production.items() for command in rec['cli']],
        'object_parameters': [{'module': name, 'path': index[name]['path'], **use} for name, rec in src_only.items() for use in rec['parameter_uses']],
        'exceptions': [{'path': index[name]['path'], **item} for name, rec in src_only.items() for item in rec['broad_except']],
        'test_indicators': all_tests,
    }
    (destination / 'structure-summary.json').write_text(json.dumps(report, separators=(',', ':')))
    (destination / 'source-manifest.json').write_text(json.dumps(manifests, separators=(',', ':')))
    (destination / 'extra-ast-facts.json').write_text(json.dumps(extras, separators=(',', ':')))
    print(json.dumps(report['metrics'], indent=2))
    print('Largest potential cycle:', len(report['potential_cycles'][0]) if report['potential_cycles'] else 0)
    print('Largest eager cycle:', len(report['eager_cycles'][0]) if report['eager_cycles'] else 0)
    print('Not import-reached:', report['not_import_reached'])
    print('Highest fan-in:', sorted(report['modules'], key=lambda rec: -rec['in'])[:8])


if __name__ == '__main__':
    main()
