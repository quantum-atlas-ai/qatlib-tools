"""Recover candidate lemmas from the printed type of a goal, without proof labels.

Only registered types enter the corpus. Every view uses the same document
frequencies. A supplied import context restricts the ranking after scoring.
"""
from __future__ import annotations

from array import array
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import gzip
import heapq
import json
import math
import re
import zlib

IDENT = re.compile(r"[^\W\d][\w']*(?:\.[^\W\d][\w']*)*")
HEADER = re.compile(r"^\s*(?:theorem|lemma)\s+[^\s:]+\s*:\s*")
VIEWS = ("words", "symbols", "topics")


def proposition(text):
    """Remove the statement header emitted by the compiled declaration exporter."""
    return HEADER.sub("", text, count=1).strip()


def features(statement, topics, namespace, owner=None):
    words, symbols, subjects = set(), set(), set()
    for item in IDENT.findall(proposition(statement)):
        parts = item.split(".")
        last = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", parts[-1])
        last = re.sub(r"([A-Z])([A-Z][a-z])", r"\1 \2", last)
        words.update("w:" + w for w in re.findall(r"[^\W_]+", last.casefold())
                     if len(w) > 1 and not w.isnumeric())
        if len(parts) > 1:
            symbols.add("s:" + item)
            if parts[0] == namespace:
                for unit in parts[1:-1]:
                    if unit in topics:
                        subjects.update(("u:" + unit, "t:" + topics[unit]))
    if owner in topics:
        subjects.update(("u:" + owner, "t:" + topics[owner]))
    return words, symbols, subjects


class PremiseIndex:
    """A sparse binary tf-idf index over one library revision."""

    def __init__(self, rows, topics, namespace):
        self.topics = topics
        self.namespace = namespace
        self.names, self.modules = [], []
        self.postings = defaultdict(lambda: array("I"))
        for index, (name, module, statement, owner) in enumerate(rows):
            self.names.append(name)
            self.modules.append(module)
            for group in features(statement, topics, namespace, owner):
                for tag in group:
                    self.postings[tag].append(index)
        n = len(self.names)
        if len(set(self.names)) != n:
            raise ValueError("duplicate premise FQN in selected library")
        self.postings = {key: value for key, value in self.postings.items() if len(value) <= max(1, n // 5)}
        self.weights = {key: (1 + math.log((n+1)/(len(value)+1)))**2 for key, value in self.postings.items()}
        sums = [0.] * n
        self.norms = []
        for prefixes in (("w:",), ("s:",), ("u:", "t:")):
            for key in sorted(self.postings):
                if key.startswith(prefixes):
                    for idx in self.postings[key]:
                        sums[idx] += self.weights[key]
            self.norms.append([math.sqrt(score) for score in sums])

    def rank(self, text, *, limit=10, contexts=None, views=VIEWS):
        """Return (name, score) pairs in each context. None permits the entire corpus."""
        if not 1 <= limit <= 1000 or not set(views) <= set(VIEWS):
            raise ValueError("invalid premise limit or representation")
        if not proposition(text):
            raise ValueError("supply a non-empty printed goal type")
        scopes = contexts if contexts is not None else {"all": None}
        scores = defaultdict(float)
        total = 0.
        rankings = {}
        for level, group in enumerate(features(text, self.topics, self.namespace)):
            for tag in sorted(group):
                if tag in self.weights:
                    weight = self.weights[tag]
                    total += weight
                    for i in self.postings[tag]:
                        scores[i] += weight
            view = VIEWS[level]
            if view not in views:
                continue
            norm = math.sqrt(total)
            lengths = self.norms[level]
            pairs = [(dot / (norm * lengths[idx]), idx) for idx, dot in scores.items()]
            for label, allowed in scopes.items():
                top = heapq.nsmallest(limit, ((-s, self.names[i]) for s, i in pairs
                                               if allowed is None or self.modules[i] in allowed))
                rankings[view, label] = [(name, -negative) for negative, name in top]
        return rankings


def reachable(graph, roots):
    """Follow local module edges, including the supplied imports themselves."""
    missing = set(roots) - graph.keys()
    if missing:
        raise ValueError(f"unknown starting modules: {sorted(missing)}")
    seen, pending = set(), list(roots)
    while pending:
        name = pending.pop()
        if name not in seen:
            seen.add(name)
            pending.extend(m for m in graph[name] if m in graph and m not in seen)
    return seen


def _cache_identity(cat, key, exclude):
    return [2, cat.meta["sha256"], key, sorted(set(exclude))]


def _store(path, identity, index, graph):
    # No row IDs or pickle. Row IDs can change on an incremental rebuild.
    if path.is_symlink() or any((p / ".git").exists() for p in path.resolve().parents):
        raise ValueError("keep the premise cache outside source repositories")
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as scratch:
        tmp = Path(scratch) / "index"
        data = json.dumps([identity, index.topics, graph, index.names, index.modules,
                           index.norms, index.weights, index.postings],
                          default=list, ensure_ascii=False, separators=(",", ":")).encode()
        tmp.write_bytes(sha256(data).hexdigest().encode() + b"\n" +
                        gzip.compress(data, compresslevel=1, mtime=0))
        path.hardlink_to(tmp)


def _load(path, identity, namespace):
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected a regular premise cache")
    try:
        digest, body = path.read_bytes().split(b"\n", 1)
        data = gzip.decompress(body)
        if sha256(data).hexdigest().encode() != digest:
            raise ValueError("checksum mismatch")
        key, topics, graph, names, modules, norms, weights, postings = json.loads(data)
    except (ValueError, EOFError, OSError, TypeError, zlib.error) as error:
        raise ValueError("invalid premise cache") from error
    if key != identity:
        raise ValueError("different snapshot, library or exclusions; choose a fresh premise cache")
    index = PremiseIndex([], topics, namespace)
    index.names, index.modules = names, modules
    index.norms, index.weights, index.postings = norms, weights, postings
    return index, graph


def _input(cat, key):
    # Earlier catalogs are readable without a rebuild. The projection is only a
    # cache of module and registry records from the same transaction.
    available = cat.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                               "AND name='premise_chunks'").fetchone()
    if available and cat.meta.get("premise_projection") == 1:
        for raw, in cat.db.execute("SELECT contents FROM premise_chunks WHERE lib=? ORDER BY first_row", (key,)):
            yield from json.loads(zlib.decompress(raw))
    else:
        for name, data in cat.db.execute("SELECT module,data FROM modules NOT INDEXED WHERE lib=?", (key,)):
            module = json.loads(data)
            yield 0, name, module.get("unit"), module["imports"]
        for row in cat.db.execute(
                "SELECT module,fqn,json_extract(data,'$.statement') FROM inventory NOT INDEXED "
                "WHERE lib=? AND json_extract(data,'$.evidence')='registry'", (key,)):
            yield (1, *row)


def _interleave(inside, outside, limit):
    """Preserve each ranking and alternate from the global winner under a single cap."""
    def order(hit):
        name, score = hit
        return -score, name

    a, b = inside, outside
    if b and (not a or order(b[0]) < order(a[0])):
        a, b = b, a
    for i in range(max(len(a), len(b))):
        for group in (a, b):
            if i < len(group):
                yield group[i]
                limit -= 1
                if not limit:
                    return


def recommend(cat, text, library, *, limit=10, exclude=(), context=(), view="symbols", cache=None,
              suggest_imports=False):
    if suggest_imports and not context:
        raise ValueError("--suggest-imports requires at least one --context module")
    matches = [key for key, row in cat.libs.items() if library in (key, row["namespace"])]
    if len(matches) != 1:
        raise ValueError("choose exactly one library revision by its key or unique namespace")
    key, = matches
    for prefix in exclude:
        if not re.fullmatch(r"[\w']+(?:\.[\w']+)*", prefix):
            raise ValueError("invalid excluded module prefix")
    identity = _cache_identity(cat, key, exclude)
    cache = cache.expanduser().absolute() if cache else None
    namespace = cat.libs[key]["namespace"]
    reused = cache is not None and cache.exists()
    if reused:
        index, graph = _load(cache, identity, namespace)
    else:
        graph, owners = {}, {}
        topics = {u["unit"]:u["topic"] for u in cat.meta["units"] if u.get("topic")
                  and any(m.startswith(namespace + ".") for m in u.get("modules", []))}

        def corpus():
            for kind, module, field, value in _input(cat, key):
                if kind == 0:
                    owners[module], graph[module] = field, value
                elif not any(module == prefix or module.startswith(prefix + ".") for prefix in exclude):
                    yield field, module, value, owners[module]

        index = PremiseIndex(corpus(), topics, namespace)
        if cache is not None:
            _store(cache, identity, index, graph)
    allowed = reachable(graph, context) if context else None
    scopes = {"query": allowed}
    if suggest_imports:
        scopes["outside"] = graph.keys() - allowed
    hits = index.rank(text, limit=limit, contexts=scopes, views=[view])
    ranked = hits[view, "query"]
    scope = "static import reachability only" if context else "registered library declarations"
    if suggest_imports:
        ranked = _interleave(ranked, hits[view, "outside"], limit)
        scope = "current imports and suggested additions"
    costs = {}
    results = []
    for name, score in ranked:
        found = cat.db.execute("SELECT id FROM inventory WHERE lib=? AND fqn=?", (key, name)).fetchone()
        if not found:
            raise ValueError("stale premise index")
        row = cat.detail(found[0])
        if (row["evidence"] != "registry" or row["module"] not in graph
                or (allowed is not None and not suggest_imports and row["module"] not in allowed)
                or any(row["module"] == p or row["module"].startswith(p + ".") for p in exclude)):
            raise ValueError("premise index scope drift")
        if suggest_imports:
            module = row["module"]
            if module not in costs:
                costs[module] = 0 if module in allowed else len(reachable(graph, [module]) - allowed)
            row = dict(row, in_context=module in allowed, additional_modules=costs[module])
        results.append(dict(**row, score=round(score, 8), match="type-" + view))
    return dict(**cat.coverage(), query=text, library=key, results=results, context=list(context),
                excluded=list(exclude), candidates=len(index.names), view=view, cache_reused=reused,
                scope=scope,
                outcome="candidates" if results else "no-hit-in-scope")
