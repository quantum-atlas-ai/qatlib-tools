"""Opt-in goal search, kernel replay and expression graph for trusted local projects."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from qatlib.lean.source import import_header, mask_comments
from .catalog import Catalog, dump

MARKER = re.compile(r"(?m)^([ \t]*)qatlib_goal[ \t]*$")
IDENT = re.compile(r"[\w']+(?:\.[\w']+)*")
AXIOMS = {"propext", "Classical.choice", "Quot.sound"}


@contextmanager
def _consumer_path(scratch, runner, slot):
    # A stable LSP document URI lets Lake keep the worker warm. Never overwrite a
    # user's file or race another request. Other clients get a private directory.
    if runner == "qatlib-lsp":
        path = scratch / f"QatlibDiscovery{slot}.lean"
        try:
            out = path.open("x", encoding="utf-8")
        except FileExistsError:
            pass
        else:
            try:
                with out:
                    yield path, out
            finally:
                path.unlink(missing_ok=True)
            return
    with TemporaryDirectory(prefix="proof-", dir=scratch) as folder:
        path = Path(folder) / "Consumer.lean"
        with path.open("x", encoding="utf-8") as out:
            yield path, out


def _lsp(project, path, timeout):
    # The service includes its diagnostic timeout in the worker identity. A
    # decreasing per-proof deadline here would restart the server on every step.
    # The client enforces the remaining wall budget independently below.
    command = ["qatlib-lsp", "check", str(path.relative_to(project)), "--project", ".",
               "--timeout", "120"]
    start = monotonic()
    try:
        proc = subprocess.run(command, cwd=project, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise TimeoutError("language service timed out") from error
    try:
        report = json.loads(proc.stdout)
    except ValueError as error:
        raise ValueError("invalid language service response: " + proc.stderr[-500:]) from error
    if report.get("error"):
        if "time" in report["error"].lower():
            raise TimeoutError(report["error"])
        raise ValueError(report["error"])
    messages = [d["message"] for d in report.get("diagnostics", [])]
    return dict(command=command, seconds=round(monotonic() - start, 4),
                code=proc.returncode if report.get("ok") else 1, output="\n".join(messages))


def probe(project, code, timeout, runner):
    """The staging and release CLIs both run Lake under local resource admission."""
    if timeout <= 0:
        raise TimeoutError("proof budget exhausted")
    scratch = project / ".lake"
    if not scratch.is_dir():
        raise ValueError("prepare the project and build the required modules before probing")
    # Switching the import header restarts Lean's document worker. Give the
    # metaprogram and its ordinary replay separate, reusable document URIs.
    slot = "Search" if "namespace QatlibSearch" in code else "Consumer"
    with _consumer_path(scratch, runner, slot) as (path, out):
        out.write(code)
        out.close()
        if runner == "qatlib-lsp":
            return _lsp(project, path, timeout)
        if runner == "qatlib-env":
            prefix = ["qatlib-env", "run", "--offline", "--no-prepare", "--jobs", "1",
                      "--lean-threads", "2", "--memory-budget", "8GiB"]
        else:
            prefix = [sys.executable, "-m", "qatlib", "run", "--memory-mib", "10240",
                      "--timeout", str(max(1, int(timeout)))]
        command = [*prefix, "--", "lake", "--no-build", "lean", str(path.relative_to(project))]
        start = monotonic()
        try:
            run = subprocess.run(command, cwd=project, text=True, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise TimeoutError("Lean timed out") from error
        return dict(command=[*command[:-1], "Consumer.lean"], seconds=round(monotonic() - start, 4),
                    code=run.returncode, output=run.stdout)


def events(run, prefix):
    return [json.loads(line[len(prefix):]) for line in run["output"].splitlines() if line.startswith(prefix)]


def transcript(run):
    prefixes = ("QATLIB_PATH ", "QATLIB_USED ", "QATLIB_REFERENCE ", "QATLIB_RESULT_PATH ", "QATLIB_TARGET ",
                "LOCAL_ADMISSION ", "LOCAL_CHECKPOINT ")
    body = "\n".join(line for line in run["output"].splitlines() if not line.startswith(prefixes))
    return {**run, "output": body[-4000:]}


def template(name):
    return Path(__file__).with_name(name + ".lean").read_text(encoding="utf-8")


def references(catalog, modules, timeout, runner):
    if not modules or any(not IDENT.fullmatch(m) or "." not in m for m in modules):
        raise ValueError("use one or more specific module names")
    local = {lib for lib, (s, _) in catalog.state.items() if s == "installed"}
    ids = {}
    for lib, name, ident in catalog.db.execute("SELECT lib,fqn,id FROM inventory"):
        if lib in local:
            if name in ids:
                raise ValueError("ambiguous installed declaration " + name)
            ids[name] = ident
    for module in modules:
        candidate = next((ident for lib, ident in catalog.db.execute(
            "SELECT lib,id FROM inventory WHERE module=? AND instr(fqn,'::')=0", (module,)) if lib in local), None)
        if candidate is None or catalog.detail(candidate)["availability"] != "installed":
            raise ValueError("module is absent, stale or not installed: " + module)
    header = "module\nimport Lean\n" + "".join(f"import all {m}\n" for m in modules)
    code = header + template("References").replace("__MODULES__", "#" + dump(modules))
    run = probe(catalog.project, code, timeout, runner)
    if run["code"]:
        raise ValueError("Lean expression inspection failed: " + transcript(run)["output"])
    seen, edges = set(), 0
    db = catalog.db
    with db:
        for row in events(run, "QATLIB_REFERENCE "):
            ident = ids.get(row["fqn"])
            if not ident:
                continue
            seen.add(row["module"])
            db.execute("INSERT OR REPLACE INTO checked VALUES(?,?)", (ident, dump(row)))
            db.execute("DELETE FROM edges WHERE src=?", (ident,))
            for kind, names in [("type", row["type_refs"]), (row["kind"], row["body_refs"] or [])]:
                for name in names:
                    if name in ids:
                        db.execute("INSERT OR IGNORE INTO edges VALUES(?,?,?)", (ident, ids[name], kind))
                        edges += 1
        if set(modules) != seen:
            raise ValueError(f"missing compiled evidence for {sorted(set(modules) - seen)}")
    return dict(**catalog.coverage(), modules=modules, edges=edges, verification=transcript(run))


def paths(cat, start, depth, reverse, kind, limit):
    if not 1 <= depth <= 10:
        raise ValueError("depth must be 1–10")
    left, right = ("dst", "src") if reverse else ("src", "dst")
    sql = f"SELECT {right},kind FROM edges WHERE {left}=?"
    if kind:
        sql += " AND kind=?"
    queue, visited, results = deque([(start, [])]), {start}, []
    while queue and len(results) < limit:
        here, path = queue.popleft()
        params = (here, kind) if kind else (here,)
        for there, edge in cat.db.execute(sql + " ORDER BY kind,2,1", params):
            if there in visited:
                continue
            visited.add(there)
            src, dst = (there, here) if reverse else (here, there)
            trail = path + [dict(source=src, destination=dst, kind=edge)]
            results.append(dict(path=trail, declaration=cat.detail(there)))
            if len(trail) < depth:
                queue.append((there, trail))
            if len(results) >= limit:
                break
    return results


def candidates(cat, source, query, names, branches, exclude):
    if names:
        rows = [r for name in names for r in cat.search(name, exact=True, exclude=exclude)["results"]]
    else:
        # Local binder names do not have to agree with the declaration.
        body = mask_comments(source).split(":= by")[0].rsplit("\nexample", 1)[-1]
        query = query or body.rsplit(" : ", 1)[-1]
        rows = cat.search(query, limit=min(100, 5 * branches), exclude=exclude)["results"]
    return [r for r in rows if r["availability"] == "installed" and IDENT.fullmatch(r["fqn"])
            and r["kind"] in ("theorem", "lemma", "def", "abbrev")][:branches]


def verified_axioms(output, name):
    expr = re.escape(name) + r"' depends on axioms: \[([^]]*)\]"
    found = re.search(expr, output)
    if found:
        names = {s.strip() for s in found[1].split(",") if s.strip()}
        return sorted(names), names <= AXIOMS
    return [], (name + "' does not depend on any axioms") in output


def solve(cat: Catalog, file, *, query="", names=(), branches=8, steps=1, attempts=100,
          timeout=120, runner="qatlib", exclude=()):
    if not (1 <= branches <= 50 and 1 <= steps <= 10 and 1 <= attempts <= 5000 and timeout > 0):
        raise ValueError("invalid search budget")
    start = monotonic()
    source = file.read_text(encoding="utf-8")
    # Run a trusted ordinary consumer. Do not silently change a user's theorem or
    # patch a source file, and do not let a commented-out marker count as success.
    masked = mask_comments(source)
    if len(MARKER.findall(masked)) != 1 or len(MARKER.findall(source)) != 1:
        raise ValueError("provide one standalone qatlib_goal tactic")
    if re.search(r"\b(?:sorry|admit|axiom|unsafe)\b|(?m:^\s*import\s+all\b)", masked):
        raise ValueError("use an ordinary consumer without placeholders or private imports")
    declarations = list(re.finditer(r"(?m)^[ \t]*(example|theorem\s+[\w']+)\b", masked))
    if len(declarations) != 1 or declarations[0].start() > MARKER.search(masked).start():
        raise ValueError("one named theorem or example is required")
    decl = declarations[0]
    name = "qatlibProof" if decl[1] == "example" else decl[1].split()[-1]
    if decl[1] == "example":
        source = source[:decl.start(1)] + "theorem " + name + source[decl.end(1):]
    imports, end = import_header(source)
    rows = candidates(cat, source, query, names, branches, exclude)
    report = dict(**cat.coverage(), excluded=exclude, results=rows, steps=[], status="unknown", closed=False,
                  budget=dict(branches=branches, steps=steps, attempts=attempts, seconds=timeout))
    if not rows:
        report["reason"] = "no installed candidate in scope"
        return report
    # Loading every lexically related module can dominate both the cold import
    # time and the warm LSP restart cost. Use the existing import header first
    # when the leading suggestion is already available. Preserve explicit hints.
    phases = [(rows, attempts)]
    local = [r for r in rows if r["module"] in imports]
    if not names and not query and attempts > 1 and 0 < len(local) < len(rows) and local[0] is rows[0]:
        first = min(2 * len(local) * steps, attempts // 2)
        phases = [(local, first), (rows, attempts - first)]
    history = []
    for group, count in phases:
        result = _attempt(cat, source, name, imports, end, group, steps, count, start, timeout, runner)
        history.append({key: result[key] for key in (
            "status", "reason", "extra_imports", "remaining", "seconds") if key in result} | {"attempts": count})
        if result["closed"] or monotonic() - start >= timeout:
            break
    report.update(result, phases=history)
    return report


def _attempt(cat, source, name, imports, end, rows, steps, attempts, start, timeout, runner):
    extra = sorted({r["module"] for r in rows} - set(imports))
    report = dict(steps=[], status="unknown", closed=False, extra_imports=extra)
    header = source[:end] + "\n" + "".join(f"import {m}\n" for m in extra)
    code = template("Search").replace("__NAMES__", "#" + dump([r["fqn"] for r in rows]))
    code = code.replace("__DEPTH__", str(steps)).replace("__ATTEMPTS__", str(attempts))
    try:
        run = probe(cat.project, header + "public import Lean\n" + code + "\n" + source[end:],
                    timeout - (monotonic() - start), runner)
        report["search"] = transcript(run)
        targets = events(run, "QATLIB_TARGET ")
        solutions = events(run, "QATLIB_RESULT_PATH ")
        partials = events(run, "QATLIB_PATH ")
        report["target"] = targets[0] if targets else None
        if run["code"] or not solutions:
            diagnostic = run["output"].casefold()
            if "maximum number of heartbeats" in diagnostic or "(deterministic) timeout" in diagnostic:
                report.update(status="timeout", reason="Lean heartbeat budget exhausted")
            elif partials and "no closing application within this budget" in run["output"]:
                trail = min(partials, key=lambda p: (len(p[-1]["after"]), -len(p)))
                report.update(status="partial", steps=trail, remaining=trail[-1]["after"],
                              reason="no closing route within budget")
            else:
                report["reason"] = ("no applicable step" if targets and
                                    "no closing application within this budget" in diagnostic
                                    else "consumer or environment failed")
            return report
        trail = solutions[-1]
        names_used = {word for step in trail for word in re.findall(r"[\w.']+", step["tactic"])}
        used = {r["module"] for r in rows if r["fqn"] in names_used}
        references = events(run, "QATLIB_USED ")
        # A simp step can discharge a goal without actually using its argument.
        # Require the selected candidate to occur in the elaborated proof too.
        report["used"] = sorted(names_used.intersection(references[-1])) if references else []
        add = "".join(f"import {m}\n" for m in sorted(used - set(imports)))
        original = source[:end] + "\n" + add + source[end:]
        proof = MARKER.sub(lambda m: "\n".join(m[1] + s["tactic"] for s in trail), original)
        proof += f"\n#print axioms {name}\n"
        replay = probe(cat.project, proof, timeout - (monotonic() - start), runner)
        axioms, trusted = verified_axioms(replay["output"], name)
        closed = replay["code"] == 0 and trusted and bool(used) and bool(report["used"]) and bool(trail) and not trail[-1]["after"]
        report.update(replay=transcript(replay), axioms=axioms, steps=trail, proof=proof, closed=closed,
                      status=("direct" if len(trail) == 1 else "composed") if closed else "unverified",
                      remaining=[] if closed else report["target"])
        if not closed:
            report["reason"] = ("candidate missing from proof term" if not report["used"]
                                else "consumer replay or axiom check failed")
        return report
    except TimeoutError as error:
        report.update(status="timeout", reason=str(error))
        return report
    finally:
        report["seconds"] = monotonic() - start
