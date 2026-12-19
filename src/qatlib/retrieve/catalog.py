"""Offline search over immutable library snapshots and the active Lake project."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sqlite3
import tomllib
import zlib
from urllib.parse import quote

from .corpus import contained, git
from .index import tokens, fts_query

SCHEMA = """
CREATE TABLE IF NOT EXISTS manifest (id INTEGER PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS modules (lib TEXT, module TEXT, data TEXT, PRIMARY KEY(lib,module));
CREATE TABLE IF NOT EXISTS module_moves (
    lib TEXT, previous TEXT, module TEXT, PRIMARY KEY(previous,lib));
CREATE TABLE IF NOT EXISTS premise_chunks (
    lib TEXT, first_row INTEGER, contents BLOB, PRIMARY KEY(lib,first_row));
CREATE TABLE IF NOT EXISTS inventory (
    id INTEGER PRIMARY KEY, lib TEXT, fqn TEXT, short TEXT, module TEXT, kind TEXT,
    digest TEXT, data TEXT, UNIQUE(lib,fqn));
CREATE INDEX IF NOT EXISTS short_names_v1 ON inventory(short);
CREATE INDEX IF NOT EXISTS qualified_names_v1 ON inventory(fqn);
CREATE INDEX IF NOT EXISTS by_module ON inventory(lib,module);
CREATE TABLE IF NOT EXISTS facets (label TEXT, id INTEGER, PRIMARY KEY(label,id));
CREATE INDEX IF NOT EXISTS by_declaration ON facets(id);
CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(name,subject,body,claims,concepts,
    tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS edges (src INTEGER, dst INTEGER, kind TEXT, PRIMARY KEY(src,dst,kind));
CREATE INDEX IF NOT EXISTS reverse_edges ON edges(dst,kind);
CREATE TABLE IF NOT EXISTS checked (id INTEGER PRIMARY KEY, data TEXT);
"""


def dump(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, sort_keys=True)


def version(lib):
    return f"{lib['repository']}@{lib['commit']}:{lib['namespace']}"


class Vocabulary:
    """A sparse concept vector with a separate lexical channel for exact words."""

    def __init__(self, aliases):
        self.simple = {a: k for k, group in aliases.items() for a in group if a.isascii() and " " not in a}
        self.phrases = [(a, k) for k, group in aliases.items() for a in group if not a.isascii() or " " in a]

    def encode(self, text):
        s = text.casefold().replace("-", " ").replace("_", " ")
        words = [self.simple.get(t, t) for t in tokens(text) if t.isascii() and len(t) >= 2]
        words.extend(k for a, k in self.phrases if a in s)
        return list(dict.fromkeys(words))


def fields(row, vocab):
    name = row["fqn"].split(".")[-1]
    subject = " ".join(row["paths"] + row["labels"] + row["facets"])
    claims = " ".join(
        " ".join([c["paper_id"], *c.get("claims", []), c["title"],
                  *[r.get("statement", "") for r in c["references"]]]) for c in row["claims"])
    body = row["statement"] + " " + row["doc"]
    context = " ".join([name, subject, body, row["module"], claims])
    return (" ".join(tokens(name)), " ".join(tokens(subject + " " + row["module"])),
            " ".join(tokens(body)), " ".join(tokens(claims)), " ".join(vocab.encode(context)))


def add(db, lib, row, module, vocab, checksum):
    short = row["fqn"].rsplit(".", 1)[-1]
    labels = set(row["facets"] + module["domains"])
    if module["unit"]:
        labels.add(module["unit"])
    for path in row["paths"]:
        parts = path.split(".")
        labels.update(".".join(parts[:i]) for i in range(1, len(parts) + 1))
    for link in row["claims"]:
        labels.add(link["paper_id"])
        labels.update(link["paper_id"] + "/" + claim for claim in link.get("claims", []))
    ident = db.execute("INSERT INTO inventory(lib,fqn,short,module,kind,digest,data) VALUES(?,?,?,?,?,?,?)",
                       (lib, row["fqn"], short, row["module"], row["kind"], checksum, dump(row))).lastrowid
    db.execute("INSERT INTO terms(rowid,name,subject,body,claims,concepts) VALUES(?,?,?,?,?,?)",
               (ident, *fields(row, vocab)))
    db.executemany("INSERT INTO facets VALUES(?,?)", [(label, ident) for label in sorted(labels)])
    return ident


def remove(db, ident):
    db.execute("DELETE FROM terms WHERE rowid=?", (ident,))
    db.execute("DELETE FROM facets WHERE id=?", (ident,))
    db.execute("DELETE FROM inventory WHERE id=?", (ident,))


def load(db, stream, changed):
    """Replace records atomically. Never carry compiled edges across a snapshot change."""
    db.executescript(SCHEMA)
    meta = db.execute("SELECT data FROM manifest WHERE id=1").fetchone()
    if changed and not meta:
        raise ValueError("no existing catalog to update")
    old = json.loads(meta[0]) if meta else {}
    header, lib, module = None, None, None
    checksum, counts, updated = sha256(), Counter(), 0
    seen, matched = set(), set()
    db.execute("BEGIN IMMEDIATE")
    db.execute("DELETE FROM modules")
    db.execute("DELETE FROM module_moves")
    # Keep a sequential read path for large catalogs. Rebuild this small projection
    # even for unchanged declarations so a pre-existing catalog can be upgraded.
    db.execute("DELETE FROM premise_chunks")
    chunk, start = [], 0

    def flush():
        nonlocal start
        if chunk:
            packed = zlib.compress(dump(chunk).encode(), 1)
            db.execute("INSERT INTO premise_chunks VALUES (?,?,?)", (lib, start, packed))
            start += len(chunk)
            chunk.clear()

    for raw in stream:
        if len(chunk) >= 2048:
            flush()
        row = json.loads(raw)
        record = row.pop("record")
        if record == "end":
            if row["sha256"] != checksum.hexdigest() or counts != row["counts"] or stream.read(1):
                raise ValueError("invalid catalog checksum, counts or trailer")
            break
        checksum.update(raw.encode())
        counts[row.get("evidence", record)] += 1
        if header is None:
            if record != "header" or row["format"] != "qatlib-capabilities/v1":
                raise ValueError("unsupported catalog format")
            header = dict(**row, libraries={}, warnings=[], units=[])
            vocab = Vocabulary(row["aliases"])
            changed = changed and old.get("aliases") == row["aliases"]
            previous = {(lib, fqn): (ident, h) for lib, fqn, ident, h in
                        db.execute("SELECT lib,fqn,id,digest FROM inventory")}
        elif record == "library":
            flush()
            start = 0
            lib = version(row)
            if lib in header["libraries"] or not re.fullmatch(r"[a-f0-9]{40}", row["commit"]):
                raise ValueError("duplicate or invalid library")
            header["libraries"][lib] = row
            module = None
        elif record == "unavailable":
            header["warnings"].append(row["project"] + ": " + row["reason"])
        elif record == "unit":
            header["units"].append(row)
        elif record == "module" and lib:
            module = row
            if row["file"] != row["module"].replace(".", "/") + ".lean" or not re.fullmatch(
                    r"[\w']+(?:\.[\w']+)*", row["module"]):
                raise ValueError(f"invalid module: {row['module']}")
            namespace = header["libraries"][lib]["namespace"]
            if row["module"].split(".", 1)[0] != namespace:
                raise ValueError("module outside its declared library")
            previous_modules = row.get("previous_modules", [])
            if not isinstance(previous_modules, list):
                raise ValueError("previous_modules must be a list")
            for name in previous_modules:
                if (not isinstance(name, str) or name.partition(".")[0] != namespace
                        or not re.fullmatch(r"[\w']+(?:\.[\w']+)+", name)):
                    raise ValueError("invalid previous module")
                try:
                    db.execute("INSERT INTO module_moves VALUES(?,?,?)", (lib, name, row["module"]))
                except sqlite3.IntegrityError as exc:
                    raise ValueError(f"ambiguous previous module: {name}") from exc
            db.execute("INSERT INTO modules VALUES(?,?,?)", (lib, row["module"], dump(row)))
            if row["warning"]:
                header["warnings"].append(f"{row['module']}: {row['warning']}")
            module_key = dump(module)
            chunk.append([0, row["module"], row.get("unit"), row["imports"]])
        elif record == "declaration" and module and module["module"] == row["module"]:
            key = lib, row["fqn"]
            if key in seen:
                raise ValueError(f"ambiguous declaration {key}")
            seen.add(key)
            if row["evidence"] == "registry" and sha256(row["statement"].encode()).hexdigest() != row["statement_sha256"]:
                raise ValueError(f"type digest mismatch for {key}")
            if row["evidence"] == "registry":
                chunk.append([1, row["module"], row["fqn"], row["statement"]])
            digest = sha256((raw + module_key).encode()).hexdigest()
            ident, prior = previous.pop(key, (None, None))
            if changed and prior == digest:
                matched.add(ident)
                continue
            if ident is not None:
                remove(db, ident)
            add(db, lib, row, module, vocab, digest)
            updated += 1
        else:
            raise ValueError(f"invalid record order at {record}")
    else:
        raise ValueError("catalog was truncated")
    flush()
    if not header or not header["libraries"]:
        raise ValueError("empty catalog")
    if db.execute("SELECT 1 FROM module_moves m JOIN modules n ON m.lib=n.lib "
                  "AND m.previous=n.module LIMIT 1").fetchone():
        raise ValueError("a previous module is also active in the same snapshot")
    for ident, _ in previous.values():
        remove(db, ident)
    if not changed or checksum.hexdigest() != old.get("sha256"):
        db.execute("DELETE FROM edges")
        db.execute("DELETE FROM checked")
    header.update(sha256=checksum.hexdigest(), counts=counts, premise_projection=1)
    db.execute("INSERT OR REPLACE INTO manifest VALUES(1,?)", (dump(header),))
    db.commit()
    return dict(counts=counts, updated=updated, reused=len(matched), removed=len(previous),
                warnings=header["warnings"], sha256=header["sha256"])


def build(path, source, changed=False):
    path = path.expanduser().resolve()
    if any((p / ".git").exists() for p in path.parents):
        raise ValueError("keep the catalog outside source repositories")
    if path.exists() and not changed:
        raise ValueError("catalog already exists; use --changed or a new path")
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, source.open(encoding="utf-8") as stream:
        return load(db, stream, changed)


def availability(project, lib):
    namespace = lib["namespace"]
    config = tomllib.loads((project / "lakefile.toml").read_text(encoding="utf-8"))
    here = namespace in [item["name"] for item in config.get("lean_lib", [])]
    root = project
    accepted = {lib["commit"], lib["checkout"]}
    if not here:
        manifest_path = project / "lake-manifest.json"
        if not manifest_path.is_file():
            return "not-installed", None
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        matches = [p for p in manifest["packages"] if p["name"] == namespace]
        if not matches:
            return "external", None
        if len(matches) != 1 or matches[0].get("type") != "git" or matches[0].get("subDir"):
            return "unsupported-lock", None
        pin = matches[0].get("rev")
        if not isinstance(pin, str) or not re.fullmatch("[0-9a-f]{40}", pin) or pin not in accepted:
            return "version-mismatch", None
        accepted = {pin}  # the dependency's actual checkout must match the active lock exactly
        try:
            packages = contained(project, manifest.get("packagesDir", ".lake/packages"))
            root = contained(packages, namespace)
        except ValueError:
            return "unsupported-lock", None
        if root.is_symlink():
            return "unsupported-lock", None
    if not (root / ".git").exists():
        return "not-installed", None
    try:
        if Path(git(root, "rev-parse", "--show-toplevel").strip()).resolve() != root.resolve():
            return "unsupported-lock", None
        commit = git(root, "rev-parse", "HEAD").strip()
    except (OSError, ValueError):
        return "not-installed", None
    if commit not in accepted:
        return "stale", None
    lock, tc = root / "lake-manifest.json", root / "lean-toolchain"
    if (not lock.is_file() or not tc.is_file() or lock.is_symlink() or tc.is_symlink()
            or sha256(lock.read_bytes()).hexdigest() != lib["lock"]
            or tc.read_text().strip() != lib["toolchain"]):
        return "lock-changed", None
    return "installed", root

class Catalog:
    def __init__(self, path, project, *, write=False):
        self.db = sqlite3.connect(path.expanduser().resolve().as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True)
        self.project = project.resolve()
        self.meta = json.loads(self.db.execute("SELECT data FROM manifest WHERE id=1").fetchone()[0])
        self.vocab = Vocabulary(self.meta["aliases"])
        self.libs = self.meta["libraries"]
        self.migrations = self.meta.get("migrations", {})
        self.has_moves = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='module_moves'").fetchone() is not None
        self.state = {key: availability(self.project, lib) for key, lib in self.libs.items()}

    def close(self):
        self.db.close()

    def coverage(self):
        return dict(snapshot=self.meta["sha256"], project=self.project.name, counts=self.meta["counts"],
                    libraries=[dict(**lib, availability=self.state[key][0]) for key, lib in self.libs.items()],
                    inspected=self.db.execute("SELECT count(*) FROM checked").fetchone()[0],
                    warnings=self.meta["warnings"])

    def detail(self, ident):
        lib, raw, mod, checked = self.db.execute(
            "SELECT i.lib,i.data,m.data,c.data FROM inventory i JOIN modules m USING(lib,module) "
            "LEFT JOIN checked c ON c.id=i.id WHERE i.id=?", (ident,)).fetchone()
        row, module = json.loads(raw), json.loads(mod)
        state, root = self.state[lib]
        source = self.libs[lib]
        url = f"https://github.com/{source['repository']}/blob/{source['commit']}/{quote(module['file'])}"
        snippet = None
        if root:
            path = root / module["file"]
            if not path.is_file() or not path.resolve().is_relative_to(root) or path.is_symlink():
                state = "missing-source"
            else:
                data = path.read_bytes().replace(b"\r\n", b"\n")
                if sha256(data).hexdigest() != module["sha256"]:
                    state = "stale"
                elif row["line"]:
                    lines = data.decode().splitlines()
                    snippet = "\n".join(lines[row["line"] - 1:row["line"] + 10])
        if row["line"]:
            url += f"#L{row['line']}"
        if row["evidence"] == "private":
            state = "private"
        migration = self.migrations.get(row["fqn"])
        if migration and migration["repository"] != source["repository"]:
            migration = None
        if migration:
            current = self.db.execute("SELECT module FROM inventory WHERE lib=? AND fqn=?",
                                      (lib, migration["replacement"])).fetchone()
            migration = dict(**migration, available_in_snapshot=bool(current),
                             replacement_import="import " + current[0] if current else None)
        entry = "import " + row["module"]
        example = f"module\n{entry}\n\n#check @{row['fqn']}\n" if state == "installed" else None
        evidence = json.loads(checked) if checked else None
        return dict(**row, id=ident, library=source, migration=migration, availability=state, source=url, snippet=snippet,
                    import_command=entry if state != "private" else None, consumer=example,
                    unit=module["unit"], domains=module["domains"], semantic_layer=module["semantic"],
                    imports=module["imports"], compiled=evidence,
                    previous_modules=module.get("previous_modules", []),
                    applicability={"status": "candidate" if example else "unavailable"})

    def _scope(self, library, private=False):
        clause, params = [], []
        if library:
            if library == "@installed":
                keys = [key for key, (state, _) in self.state.items() if state == "installed"]
            else:
                keys = [key for key, row in self.libs.items() if library in (key, row["namespace"])]
            clause.append("i.lib IN (SELECT value FROM json_each(?))")
            params.append(dump(keys))
        if not private:
            clause.append("instr(i.fqn,'::')=0")
        return clause, params

    def _deprecated(self, lib, fqn):
        old = self.migrations.get(fqn)
        return old and self.libs[lib]["repository"] == old["repository"]

    def children(self, parent, library=None):
        """Enumerate navigable objects and laws without conflating tags and paths."""
        parts = parent.split(".")
        if not 2 <= len(parts) <= 4 or not all(parts):
            raise ValueError("choose a topic, object or operation")
        topics = self.meta["topics"]
        topic = ".".join(parts[:2])
        if topics and topic not in topics:
            raise ValueError("unknown topic")
        clause, params = self._scope(library)
        sql = ("SELECT i.lib, i.fqn, i.data FROM facets AS f JOIN inventory AS i ON i.id=f.id "
               "WHERE f.label=? AND " + " AND ".join(clause))
        children, reviewed, facets = Counter(), Counter(), Counter()
        count = 0
        def following(path):
            return ".".join(path.split(".")[:len(parts) + 1])

        for lib, fqn, data in self.db.execute(sql, (parent, *params)):
            if self._deprecated(lib, fqn):
                continue
            row = json.loads(data)
            matched = {path for path in row["paths"] if path == parent or path.startswith(parent + ".")}
            if not matched:
                continue
            count += 1
            if len(parts) < 4:
                children.update({following(path) for path in matched if path != parent})
                reviewed.update({following(path) for path in matched.intersection(row["reviewed"]) if path != parent})
            if len(parts) >= 3:
                facets.update(set(row["facets"]))
        branches = [dict(path=key, count=children[key], reviewed=reviewed[key])
                    for key in sorted(children, key=lambda k: (not reviewed[k], k))]
        return dict(snapshot=self.meta["sha256"], parent=parent, topic=topics.get(topic), library=library,
                    children=branches, facets=dict(sorted(facets.items())), count=count)

    def _module_targets(self, name):
        # A physical import is not a declaration rename or a mathematical topic.
        namespace, sep, _ = name.partition(".")
        if not sep:
            return []
        keys = [key for key, lib in self.libs.items() if lib["namespace"] == namespace]
        if not keys:
            return []
        targets = [(key, name) for key in keys if self.db.execute(
            "SELECT 1 FROM modules WHERE lib=? AND module=?", (key, name)).fetchone()]
        if self.has_moves:
            targets.extend(self.db.execute("SELECT lib,module FROM module_moves WHERE previous=?", (name,)))
        return targets

    def search(self, text, limit=10, filters=(), library=None, *, private=False, exact=False,
               exclude=(), offset=0):
        if not 1 <= limit <= 1000 or not 0 <= offset <= 2147483647:
            raise ValueError("limit must be between 1 and 1000 and offset a nonnegative 32-bit integer")
        words = self.vocab.encode(text)
        clause, params = self._scope(library, private)
        for prefix in exclude:
            if not re.fullmatch(r"[\w']+(?:\.[\w']+)*", prefix):
                raise ValueError("invalid excluded module prefix")
            clause.append("i.module != ? AND substr(i.module,1,length(?)+1) != ? || '.'")
            params.extend([prefix, prefix, prefix])
            if self.has_moves:
                clause.append("(i.lib,i.module) NOT IN (SELECT lib,module FROM module_moves "
                              "WHERE previous=? OR substr(previous,1,length(?)+1)=?||'.')")
                params.extend([prefix, prefix, prefix])
        bounds = []
        module_scope = ("(i.lib,i.module) IN (SELECT json_extract(value,'$[0]'),"
                        "json_extract(value,'$[1]') FROM json_each(?))")
        for label in filters:
            targets = self._module_targets(label)
            if targets:
                clause.append(module_scope)
                params.append(dump(targets))
                continue
            # The facet index is ordered by (label,id). Two seeks bound the
            # FTS posting lists without assuming that matching IDs are adjacent.
            low, high = self.db.execute(
                "SELECT (SELECT min(id) FROM facets WHERE label=?),"
                "       (SELECT max(id) FROM facets WHERE label=?)", (label, label)).fetchone()
            bounds.append((low, high) if low is not None else (1, 0))
            clause.append("i.id IN (SELECT id FROM facets WHERE label=?)")
            params.append(label)
        where = "".join(" AND " + condition for condition in clause)
        best = {}
        for ident, lib, fqn in self.db.execute(
                "SELECT i.id,i.lib,i.fqn FROM inventory i WHERE (i.fqn=? OR i.short=?)" + where,
                (text, text, *params)):
            best[ident] = (1000 if fqn == text else 500, lib, fqn, "exact")
        # Prefer an exact declaration, then resolve a current or previous import
        # path. Mixing a module request into broad token matching leaks unrelated hits.
        modules = self._module_targets(text) if not exact and not best and text not in self.migrations else []
        if modules:
            where += " AND " + module_scope
            params.append(dump(modules))
        facet_only = bool(modules) or (not exact and not text and bool(filters))
        if facet_only:
            # Sort before paging. Otherwise a prior revision can push a local
            # declaration off the first page. Redirect spellings are exact-only.
            installed = dump([key for key, (state, _) in self.state.items() if state == "installed"])
            deprecated = dump([[lib, name] for lib in self.libs for name in self.migrations
                               if self._deprecated(lib, name)])
            address = next((tag for tag in filters if "." in tag and "/" not in tag), "")
            sql = ("SELECT i.id,i.lib,i.fqn FROM inventory i WHERE 1" + where +
                   " AND (i.lib,i.fqn) NOT IN (SELECT json_extract(value,'$[0]'),"
                   " json_extract(value,'$[1]') FROM json_each(?)) "
                   "ORDER BY i.lib IN (SELECT value FROM json_each(?)) DESC, "
                   "EXISTS (SELECT 1 FROM json_each(i.data,'$.reviewed') "
                   "WHERE ?='' OR value=? OR substr(value,1,length(?)+1)=?||'.') DESC, "
                   "i.fqn,i.lib LIMIT ? OFFSET ?")
            for ident, lib, fqn in self.db.execute(sql, (*params, deprecated, installed, *([address] * 4), limit + 1, offset)):
                best[ident] = (1, lib, fqn, "module" if modules else "facet")
        elif not exact and text:
            query = fts_query(list(dict.fromkeys(tokens(text) + words))[:48], "OR")
            if query:
                scope = ""
                limits = []
                if bounds:
                    scope = " AND terms.rowid BETWEEN ? AND ?"
                    limits = [max(lo for lo, _ in bounds), min(hi for _, hi in bounds)]
                sql = ("SELECT i.id,i.lib,i.fqn,terms.name,terms.concepts,bm25(terms,10,3,1,2,4),i.kind,json_array_length(i.data,'$.reviewed') "
                       "FROM terms JOIN inventory i ON i.id=terms.rowid WHERE terms MATCH ?" + where +
                       scope + " ORDER BY 6 LIMIT 400")
                features = set(words)
                for ident, lib, fqn, name, vector, score, kind, reviewed in self.db.execute(sql, (query, *params, *limits)):
                    if ident in best or self._deprecated(lib, fqn):
                        continue
                    active = set(vector.split())
                    similarity = len(features & active) / math.sqrt(max(1, len(features) * len(active)))
                    hits = len(features & set(name.split()))
                    rank = 8 * similarity + hits + 2 * len(features & active) - score / 12
                    # Reviewed paths are an independent navigation prior, not proof evidence.
                    # Prefer statements of laws to bare definitions in mixed questions.
                    if len(features) > 1 and len(features & active) >= len(features) * 0.5:
                        rank += 3 if reviewed else 0
                        rank += 0.8 if kind in {"lemma", "theorem"} else 0
                    best[ident] = (rank, lib, fqn, "bm25+concept-cosine")
        def key(ident):
            score, lib, name, _ = best[ident]
            return -score, self.state[lib][0] != "installed", name, lib
        redirects = [dict(old=old, **record) for old, record in self.migrations.items()
                     if text in {old, old.rsplit(".", 1)[-1]}]
        for redirect in redirects:
            target = redirect["replacement"]
            for ident, lib in self.db.execute(
                    "SELECT i.id,i.lib FROM inventory i WHERE i.fqn=?" + where, (target, *params)):
                if self.libs[lib]["repository"] == redirect["repository"]:
                    best.setdefault(ident, (450, lib, target, "replacement"))
        page = list(best) if facet_only else sorted(best, key=key)[offset:]
        results = [dict(**self.detail(i), score=round(best[i][0], 5), match=best[i][3])
                   for i in page[:limit]]
        return dict(**self.coverage(), query=text, terms=words, filters=filters, excluded=exclude, results=results, migrations=redirects,
                    offset=offset, more=len(page) > limit, library=library,
                    outcome="candidates" if results else "no-hit-in-scope")
