"""Source-only candidates for the public imports of a Lean consumer."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Mapping, Iterable

from qatlib.lean.declarations import NAME, declaration_kinds, name_parts
from qatlib.lean.source import import_header, mask_comments

_IMPORT = re.compile(rf"(?:(public)\s+)?(?:(meta)\s+)?import\s+(?:(all)\s+)?({NAME})(?=\s|$)")
_DYNAMIC = re.compile(r"(?m)^\s*(?:@\[[^\]]*\]\s*|(?:public|private|local|scoped|meta|noncomputable)\s+)*"
                      r"(macro(?:_rules)?|syntax|elab(?:_rules)?|instance|export|notation|infix[lr]?|"
                      r"prefix|postfix|run_cmd|run_elab)\b")


@dataclass(frozen=True)
class ImportCone:
    imports: tuple[str, ...]
    closure: tuple[str, ...]
    missing_declarations: tuple[str, ...]
    missing_modules: tuple[str, ...]
    warnings: tuple[str, ...]
    basis: str = "source_heuristic"
    status: str = "unverified"


@dataclass(frozen=True)
class _Module:
    modern: bool
    edges: tuple[str, ...]
    public: tuple[str, ...]
    declarations: frozenset[tuple[str, ...]]
    warnings: frozenset[str]


def _module(source: str) -> _Module:
    try:
        masked = mask_comments(source, preserve_escaped_identifiers=True)
        _imports, end = import_header(source)
    except ValueError:
        return _Module(False, (), (), frozenset(), frozenset({"unsupported-header"}))
    header = masked[:end].lstrip("\ufeff")
    modern = bool(re.match(r"\s*module(?=\s|$)", header))
    edges, public = [], []
    kinds = {match[1] for match in _DYNAMIC.finditer(masked)}
    warnings = set()
    if kinds & {"instance"} or re.search(r"@\[[^\]]*\binstance\b", masked):
        warnings.add("instance-resolution")
    if kinds & {"export"}:
        warnings.add("re-export")
    if kinds - {"instance", "export"}:
        warnings.add("macro-or-notation")
    for entry in _IMPORT.finditer(header):
        visible, meta, all_names, name = entry.groups()
        edges.append(name)
        if meta or all_names:
            warnings.add("meta-or-private-import")
        elif visible or not modern:
            public.append(name)
    if tuple(edges) != tuple(_imports):
        warnings.add("unsupported-header")
        public.clear()
    if public:
        warnings.add("re-export")
    try:
        declarations = frozenset(declaration_kinds(source))
    except ValueError:
        warnings.add("dynamic-declarations")
        declarations = frozenset()
    return _Module(modern, tuple(_imports), tuple(public), declarations, frozenset(warnings))


def _walk(start: str, modules: Mapping[str, _Module], *, public=False) -> set[str]:
    visited, pending = set(), [start]
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        if name in modules:
            entry = modules[name]
            pending.extend(entry.public if public else entry.edges)
    return visited


def suggest_imports(sources: Mapping[str, str], declarations: Iterable[str],
                    *, module_consumer: bool = False) -> ImportCone:
    """Return an inclusion-minimal set of known provider modules.

    Sources are keyed by module name from the same locked corpus. Coverage
    follows public edges only. Explicit private imports still contribute to
    estimated load cost. Every suggestion needs a real consumer check.
    """
    requested = {name_parts(name): name for name in declarations}
    modules = {name: _module(source) for name, source in sources.items()}
    candidates = [name for name, entry in modules.items()
                  if entry.declarations & requested.keys() and (entry.modern or not module_consumer)]
    loaded = {name: _walk(name, modules) for name in candidates}
    coverage = {}
    for name in candidates:
        exposed = _walk(name, modules, public=True) & modules.keys()
        coverage[name] = requested.keys() & set().union(*(modules[dep].declarations for dep in exposed))
    selected, uncovered = [], set(requested)
    while available := [name for name in candidates if coverage[name] & uncovered]:
        chosen = min(available, key=lambda name: (-len(coverage[name] & uncovered), len(loaded[name]), name))
        selected.append(chosen)
        uncovered -= coverage[chosen]
    for name in reversed(selected[:]):
        if coverage[name].issubset(set().union(*(coverage[other] for other in selected if other != name))):
            selected.remove(name)
    closure = set().union(*(loaded[name] for name in selected))
    warnings = set().union(*(modules[name].warnings for name in closure & modules.keys()))
    if uncovered:
        warnings.add("declaration-coverage-incomplete")
        # An unindexed module may contain the generated or exported name.
        warnings.update(warning for entry in modules.values() for warning in entry.warnings)
    if any(sum(name in coverage[provider] for provider in selected) > 1 for name in requested):
        warnings.add("overlapping-public-providers")
    missing = closure - modules.keys()
    if missing:
        warnings.add("module-coverage-incomplete")
    if any(modules[name].modern and any(dep in modules and not modules[dep].modern
                                        for dep in modules[name].edges) for name in closure & modules.keys()):
        warnings.add("legacy-module-boundary")
    return ImportCone(tuple(selected), tuple(sorted(closure)),
                      tuple(sorted(requested[name] for name in uncovered)),
                      tuple(sorted(missing)), tuple(sorted(warnings)))
