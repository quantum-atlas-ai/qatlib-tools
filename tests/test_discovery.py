"""Contract tests for versioned discovery and explicit Lean evidence."""
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
import subprocess
from unittest.mock import patch

import pytest

from qatlib.cli import main
from qatlib.retrieve import catalog, replay
from tests._git_fixture import snapshot


def write_projection(file, rows):
    body = "".join(json.dumps(row) + "\n" for row in rows)
    counts = Counter(row.get("evidence", row["record"]) for row in rows)
    trailer = dict(record="end", sha256=sha256(body.encode()).hexdigest(), counts=counts)
    file.write_text(body + json.dumps(trailer) + "\n", encoding="utf-8")


@pytest.fixture
def example(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "lakefile.toml").write_text('name="Tiny"\n[[lean_lib]]\nname="Tiny"\n', encoding="utf-8")
    (root / "lake-manifest.json").write_bytes(b'{"packages":[]}')
    (root / "lean-toolchain").write_text("leanprover/lean4:v4.35.0", encoding="utf-8")
    source = root / "Tiny/Math.lean"
    source.parent.mkdir()
    source.write_bytes(b"module\npublic theorem Tiny.positive : 1 > 0 := by decide\n")
    commit = snapshot(root)
    rows = [
        dict(record="header", aliases={"positive": ["positivity", "正数"]}, topics={},
             format="qatlib-capabilities/v1"),
        dict(record="library", namespace="Tiny", repository="org/Tiny", commit=commit,
             checkout=commit, toolchain="leanprover/lean4:v4.35.0",
             lock=sha256((root / "lake-manifest.json").read_bytes()).hexdigest()),
        dict(record="module", module="Tiny.Math", file="Tiny/Math.lean", unit="Natural", semantic="Core",
             domains=["Discrete"], imports=["Tiny.Definition"], warning="",
             sha256=sha256(source.read_bytes()).hexdigest()),
    ]
    for name in ["positive", "other", "caller", "unused"]:
        statement = f"theorem {name} : 1 > 0"
        rows.append(dict(record="declaration", module="Tiny.Math", fqn="Tiny." + name,
                         kind="theorem", evidence="registry", line=2, reviewed=[], labels=[],
                         paths=["Math.Number.Nat.Bound"], facets=["numeral"],
                         doc="", variables=[], claims=[], statement=statement,
                         statement_sha256=sha256(statement.encode()).hexdigest()))
    db, file = tmp_path / "view.sqlite", tmp_path / "input.jsonl"
    write_projection(file, rows)
    catalog.build(db, file)
    return db, file, rows, root


def test_offline_and_stale(example, capsys):
    db, _, _, root = example
    args = ["retrieve", "search", "-C", str(root), "--db", str(db), "--json"]
    with patch.object(replay, "probe", side_effect=AssertionError("offline")):
        assert main([*args, "正数", "--filter", "Math.Number", "--filter", "numeral"]) == 0
        result = json.loads(capsys.readouterr().out)["data"]["results"][0]
        assert result["fqn"] == "Tiny.positive"
        assert result["import_command"] == "import Tiny.Math"
        assert result["applicability"]["status"] == "candidate"
        assert result["compiled"] is None
        assert main([*args, "Tiny.other"]) == 0
        assert json.loads(capsys.readouterr().out)["data"]["results"][0]["match"] == "exact"
    (root / "Tiny/Math.lean").write_bytes(b"module\n")
    with closing(catalog.Catalog(db, root)) as cat:
        hit = cat.search("Tiny.other")["results"][0]
        assert hit["availability"] == "stale" and not hit["consumer"]
        assert not cat.search("Tiny.other", filters=["absent"])["results"]


def test_versions_incremental_and_rollback(example):
    db, file, rows, root = example
    assert catalog.build(db, file, changed=True)["reused"] == 4
    rows.append({**rows[1], "commit": "b" * 40, "checkout": "b" * 40})
    rows.extend([rows[2], rows[3]])
    write_projection(file, rows)
    assert catalog.build(db, file, changed=True)["updated"] == 1
    file.write_text(file.read_text().splitlines(keepends=True)[0])
    with pytest.raises(ValueError, match="truncated"):
        catalog.build(db, file, changed=True)
    with closing(catalog.Catalog(db, root)) as cat:
        hits = cat.search("Tiny.positive", exact=True)["results"]
        assert [h["availability"] for h in hits] == ["installed", "stale"]
    rows[3]["statement"] = "theorem positive : False"
    write_projection(file, rows)
    with pytest.raises(ValueError, match="type digest"):
        catalog.build(db, file, changed=True)


def test_proof_reference_is_not_an_import_or_type(example, monkeypatch):
    db, _, _, root = example
    data = [
        dict(module="Tiny.Math", fqn="Tiny.caller", kind="proof",
             type_refs=["Tiny.other"], body_refs=["Tiny.positive"]),
        dict(module="Tiny.Math", fqn="Tiny.unused", kind="proof", type_refs=[], body_refs=None),
    ]
    result = dict(code=0, output="".join("QATLIB_REFERENCE " + json.dumps(row) + "\n" for row in data))
    monkeypatch.setattr(replay, "probe", lambda *args: result)
    with closing(catalog.Catalog(db, root, write=True)) as cat:
        replay.references(cat, ["Tiny.Math"], 1, "qatlib")
        ident = lambda name: cat.search("Tiny." + name, exact=True)["results"][0]["id"]
        hits = replay.paths(cat, ident("positive"), 1, True, "proof", 10)
        assert [row["declaration"]["fqn"] for row in hits] == ["Tiny.caller"]
        assert not replay.paths(cat, ident("other"), 1, True, "proof", 10)
        assert replay.paths(cat, ident("other"), 1, True, "type", 10)
        assert cat.detail(ident("unused"))["compiled"]["body_refs"] is None


@pytest.mark.parametrize("code,report,closed", [
    (0, "'qatlibProof' does not depend on any axioms", True),
    (0, "'qatlibProof' depends on axioms: [Classical.choice, Quot.sound]", True),
    (0, "'qatlibProof' depends on axioms: [extra]", False), (0, "", False), (1, "", False)])
def test_replay_is_required(example, code, report, closed):
    db, file, _, root = example
    file.write_text("module\nimport Tiny.Math\nexample : 1 > 0 := by\n  qatlib_goal\n")
    step = dict(tactic="apply Tiny.positive", before=["1 > 0"], after=[])
    search = dict(code=0, output='QATLIB_USED ["Tiny.positive"]\nQATLIB_RESULT_PATH ' + json.dumps([step]))
    with closing(catalog.Catalog(db, root)) as cat, patch.object(
            replay, "probe", side_effect=[search, dict(code=code, output=report)]) as invocation:
        result = replay.solve(cat, file, names=["Tiny.positive"])
        assert result["closed"] == closed
        assert "import Lean" not in invocation.call_args.args[1]
        assert "apply Tiny.positive" in result["proof"]


def test_timeout_and_missing_dependency(example):
    db, file, _, root = example
    file.write_text("module\nimport Tiny.Math\nexample : 1 > 0 := by\n  qatlib_goal\n")
    with closing(catalog.Catalog(db, root)) as cat, patch.object(
            replay, "probe", side_effect=TimeoutError("Lean timed out")):
        result = replay.solve(cat, file, names=["Tiny.positive"])
        assert not result["closed"] and result["status"] == "timeout"
        absent = replay.solve(cat, file, names=["Missing.exact"])
        assert not absent["closed"] and absent["status"] == "unknown"


def test_lsp_reuses_separate_documents_without_overwriting(example, monkeypatch):
    _, _, _, root = example
    scratch = root / ".lake"
    scratch.mkdir()
    paths = []

    def check(project, path, timeout):
        paths.append(path)
        return path.read_text(encoding="utf-8")

    monkeypatch.setattr(replay, "_lsp", check)
    for _ in range(2):
        assert replay.probe(root, "namespace QatlibSearch", 2, "qatlib-lsp") == "namespace QatlibSearch"
        assert replay.probe(root, "example", 2, "qatlib-lsp") == "example"
    assert paths[0] != paths[1]
    assert paths[:2] == paths[2:]
    assert not paths[0].exists()
    paths[0].write_text("existing")
    replay.probe(root, "namespace QatlibSearch", 2, "qatlib-lsp")
    assert paths[-1] != paths[0]
    assert paths[0].read_text() == "existing"


def test_holdout_removes_exact_matches_too(example):
    db, _, _, root = example
    with closing(catalog.Catalog(db, root)) as cat:
        for prefix in ["Tiny.Math", "Tiny"]:
            assert not cat.search("Tiny.positive", exclude=[prefix])["results"]
        assert cat.search("Tiny.positive", exclude=["Tiny.Ma"])["results"]


def test_known_alias_is_navigable_after_removal(example):
    db, file, rows, root = example
    rows[0]["migrations"] = {"Tiny.old": dict(replacement="Tiny.positive", since="2026-01-01",
                                              repository="org/Tiny", observed="a" * 40)}
    rows.append({**rows[3], "fqn": "Tiny.old", "doc": "positive"})
    write_projection(file, rows)
    catalog.build(db, file, changed=True)
    with closing(catalog.Catalog(db, root)) as cat:
        old, new = cat.search("Tiny.old", exact=True)["results"]
        assert old["migration"]["available_in_snapshot"]
        assert new["match"] == "replacement"
        assert not any(item["fqn"] == "Tiny.old" for item in cat.search("positive")["results"])
    write_projection(file, rows[:-1])
    catalog.build(db, file, changed=True)
    with closing(catalog.Catalog(db, root)) as cat:
        assert cat.search("Tiny.old", exact=True)["results"][0]["fqn"] == "Tiny.positive"


def test_lsp_deadlines_do_not_restart_service(example, monkeypatch):
    _, _, _, project = example
    requests = []

    def run(command, **kwargs):
        requests.append((command, kwargs["timeout"]))
        return subprocess.CompletedProcess(command, 0, stdout='{"ok":true,"diagnostics":[]}', stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    for budget in (85.2, 17.0):
        replay._lsp(project, project / "Probe.lean", budget)
    assert requests[0][0] == requests[1][0]
    assert [r[1] for r in requests] == [85.2, 17.0]


@pytest.mark.parametrize("output,status", [
    ("QATLIB_TARGET [\"⊢ P\"]\n(deterministic) timeout at whnf", "timeout"),
    ('QATLIB_TARGET ["⊢ P"]\nQATLIB_PATH [{"tactic":"apply Tiny.positive","after":["⊢ Q"]}]\n'
     'no closing application within this budget', "partial")])
def test_exhausted_and_partial_results_do_not_claim_success(example, output, status):
    db, file, _, root = example
    file.write_text("module\nimport Tiny.Math\nexample : 1 > 0 := by\n  qatlib_goal\n")
    with closing(catalog.Catalog(db, root)) as cat, patch.object(
            replay, "probe", return_value=dict(code=1, output=output)):
        result = replay.solve(cat, file, names=["Tiny.positive"])
        assert not result["closed"] and result["status"] == status
        if status == "partial":
            assert result["remaining"] == ["⊢ Q"]


def test_user_output_distinguishes_evidence_from_proof(example, capsys):
    db, _, _, root = example
    assert main(["retrieve", "inspect", "Tiny.positive", "-C", str(root), "--db", str(db)]) == 0
    output = capsys.readouterr().out
    assert "installed · registry" in output
    assert "import Tiny.Math" in output and "#check @Tiny.positive" in output
    assert "only inspected modules" in output

def test_simplification_must_not_take_credit_for_an_unused_theorem(example):
    db, file, _, root = example
    file.write_text("module\nimport Tiny.Math\nexample : 1 > 0 := by\n  qatlib_goal\n")
    step = dict(tactic="simpa using Tiny.positive", before=["1 > 0"], after=[])
    search = dict(code=0, output="QATLIB_USED []\nQATLIB_RESULT_PATH " + json.dumps([step]))
    passed = dict(code=0, output="'qatlibProof' does not depend on any axioms")
    with closing(catalog.Catalog(db, root)) as cat, patch.object(replay, "probe", side_effect=[search, passed]):
        result = replay.solve(cat, file, names=["Tiny.positive"])
        assert not result["closed"] and result["status"] == "unverified"
        assert result["reason"] == "candidate missing from proof term"


def test_bounded_fts_still_checks_exact_facets_after_an_update(example):
    db, file, rows, root = example
    for row in rows[3:]:
        row["doc"] = "positivity in the test fixture"
    rows[3]["facets"] = ["endpoint", "left"]
    rows[5]["facets"] = ["endpoint", "right"]
    write_projection(file, rows)
    catalog.build(db, file, changed=True)
    with closing(catalog.Catalog(db, root)) as cat:
        def matches(*filters):
            return {r["fqn"]: r["score"] for r in cat.search("正数", filters=filters)["results"]}
        all_scores = matches()
        assert matches("endpoint") == {k: all_scores[k] for k in ("Tiny.positive", "Tiny.caller")}
        assert matches("endpoint", "right") == {"Tiny.caller": all_scores["Tiny.caller"]}
        assert not matches("left", "right")
        assert not matches("absent")

@pytest.mark.parametrize("first_hit", [True, False])
def test_goal_tries_existing_imports_before_broadening(example, first_hit):
    db, file, _, root = example
    file.write_text("module\nimport Tiny.Math\nexample : 1 > 0 := by\n  qatlib_goal\n")
    rows = [dict(module="Tiny.Math", fqn="Tiny.positive"), dict(module="Tiny.Other", fqn="Tiny.later")]
    last = rows[0 if first_hit else 1]["fqn"]
    step = dict(tactic="apply " + last, before=["1 > 0"], after=[])
    success = dict(code=0, output="QATLIB_USED " + json.dumps([last]) + "\nQATLIB_RESULT_PATH " + json.dumps([step]))
    passed = dict(code=0, output="'qatlibProof' does not depend on any axioms")
    miss = dict(code=1, output='QATLIB_TARGET ["1 > 0"]\nno closing application within this budget')
    runs = [success, passed] if first_hit else [miss, success, passed]
    with closing(catalog.Catalog(db, root)) as cat, patch.object(replay, "candidates", return_value=rows), \
            patch.object(replay, "probe", side_effect=runs) as checks:
        result = replay.solve(cat, file, attempts=15)
        assert result["closed"] and result["used"] == [last]
        assert ("import Tiny.Other" in result["proof"]) == (not first_hit)
        assert "import Tiny.Other" not in checks.call_args_list[0].args[1]
        assert len(result["phases"]) == (1 if first_hit else 2)
        assert sum(item["attempts"] for item in result["phases"]) <= 15
        assert all(call.args[2] <= 120 for call in checks.call_args_list)


def test_hierarchy_intersections_review_and_paging(example, capsys):
    db, file, rows, root = example
    rows[4]["paths"] = ["Math.Number.Nat.Bound", "Math.Number.Nat.Inverse"]
    rows[6]["reviewed"] = rows[6]["paths"]
    rows.append(dict(rows[3], fqn="Tiny.Math::aux", evidence="private"))
    rows.append(dict(rows[3], fqn="Tiny.legacy"))
    rows[0]["migrations"] = {"Tiny.legacy": dict(repository="org/Tiny", replacement="Tiny.positive")}
    rows.extend([dict(rows[1], commit="b" * 40, checkout="b" * 40), rows[2], rows[3]])
    write_projection(file, rows)
    catalog.build(db, file, changed=True)
    with closing(catalog.Catalog(db, root)) as cat:
        assert cat.children("Math.Number")["count"] == 5
        assert cat.children("Math.Number", "unknown")["count"] == 0
        assert cat.children("Math.Number", "@installed")["children"] == [
            {"path": "Math.Number.Nat", "count": 4, "reviewed": 1}]
        laws = cat.children("Math.Number.Nat", "@installed")
        assert laws["facets"] == {"numeral": 4}
        assert [c["count"] for c in laws["children"]] == [4, 1]
        first = cat.search("", 2, ["Math.Number.Nat"], "@installed")
        second = cat.search("", 2, ["Math.Number.Nat"], "@installed", offset=2)
        assert first["more"] and not second["more"]
        assert first["results"][0]["fqn"] == "Tiny.unused"
        assert {r["fqn"] for r in first["results"] + second["results"]} == {
            "Tiny.positive", "Tiny.other", "Tiny.caller", "Tiny.unused"}
        exact = cat.search("Tiny.positive", library="@installed", exact=True)
        assert [r["availability"] for r in exact["results"]] == ["installed"]
        ranked = cat.search("Tiny.positive", library="@installed")["results"]
        assert ranked[0]["fqn"] == "Tiny.positive"
        assert all(r["availability"] == "installed" for r in ranked)
        with pytest.raises(ValueError):
            cat.search("", offset=-1)
    assert main(["retrieve", "search", "-C", str(root), "--db", str(db), "--children", "Math.Number.Nat",
                 "--library", "@installed", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["children"] == laws["children"]


def test_local_browser_rejects_stale_ids_and_private_declarations(example):
    from http.client import HTTPConnection
    from threading import Thread
    from qatlib.retrieve.browser import server

    db, file, rows, root = example
    rows.append(dict(rows[3], fqn="Tiny.Math::private", evidence="private"))
    write_projection(file, rows)
    catalog.build(db, file, changed=True)
    with closing(catalog.Catalog(db, root)) as cat:
        private_id = cat.search("Tiny.Math::private", private=True)["results"][0]["id"]
    with server(db, root, 0) as api:
        worker = Thread(target=api.serve_forever, daemon=True)
        worker.start()
        try:
            def get(path):
                with closing(HTTPConnection("127.0.0.1", api.server_port, timeout=10)) as conn:
                    conn.request("GET", path)
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
            code, data = get("/children?path=Math.Number")
            assert code == 200 and data["count"] == 4
            assert get(f"/inspect?id={private_id}")[0] == 404
            assert get("/inspect?id=99999999999999999999999")[0] == 404
            assert get("/search?offset=-1")[0] == 400
            assert get("/inspect?id=1&snapshot=wrong")[0] == 409
            rows[3]["doc"] = "new version"
            write_projection(file, rows)
            catalog.build(db, file, changed=True)
            assert get("/search?q=positive&snapshot=" + data["snapshot"])[0] == 409
        finally:
            api.shutdown()
            worker.join()


def test_comparison_keeps_binders_and_scoped_context(example, capsys):
    from qatlib.retrieve.comparison import signature
    db, file, rows, root = example
    a = dict(rows[3], evidence="source", statement="(p : Prop) : True")
    assert signature(a) != signature(dict(a, statement="{q : Prop} : True"))
    assert signature(a) != signature(dict(a, variables=["variable {p : Prop}"]))
    assert signature(a) != signature(dict(a, kind="def"))
    assert signature(dict(a, kind="abbrev", statement="(n : ℕ)")) is None
    assert signature(dict(a, kind="def", statement="(a : α) {x : α := a}")) is None
    assert signature(a) == signature(dict(a, statement="(p : Prop) :\n True"))
    assert signature(dict(a, evidence="private")) is None
    assert signature(rows[3]) == signature(rows[4])
    args = ["retrieve", "review", "-C", str(root), "--db", str(db), "--json"]
    with closing(catalog.Catalog(db, root, write=True)) as cat:
        ids = {r["fqn"]: r["id"] for r in cat.search("", filters=["numeral"])["results"]}
        with cat.db:
            cat.db.executemany("INSERT INTO edges VALUES (?,?,?)", [
                (ids["Tiny.caller"], ids["Tiny.positive"], "proof"),
                (ids["Tiny.unused"], ids["Tiny.positive"], "type")])
    assert main(args) == 0
    review = json.loads(capsys.readouterr().out)["data"]
    assert review["same_signature"] == 1
    group = review["candidates"][0]
    assert group["possible_redundant_declarations"] == 3
    assert group["entries"][0]["proof_users"] == 1
    assert group["entries"][0]["users"][0]["fqn"] == "Tiny.caller"
    assert main([*args, "--focus", "positive", "--focus", "other", "--focus", "absent"]) == 0
    focus = json.loads(capsys.readouterr().out)["data"]
    assert focus["missing"] == ["absent"]
    assert focus["comparison"]["total"] == 2
    assert focus["comparison"]["matching_signature_text"]


def test_premises_cli_and_imports(example, capsys):
    db, file, rows, root = example
    stmt = "theorem positive : Tiny.Natural.injective alpha"
    rows[3].update(statement=stmt, statement_sha256=sha256(stmt.encode()).hexdigest())
    write_projection(file, rows)
    catalog.build(db, file, changed=True)
    args = ["retrieve", "premises", "-C", str(root), "--db", str(db), "--json",
            "--library", "Tiny", "--context", "Tiny.Math", "Tiny.Natural.injective beta"]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)["data"]
    assert result["candidates"] == 4
    assert result["results"][0]["fqn"] == "Tiny.positive"
    assert result["results"][0]["applicability"]["status"] == "candidate"
    assert main([*args, "--exclude", "Tiny.Math"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["results"] == []
    with closing(catalog.Catalog(db, root)) as cat:
        from qatlib.retrieve.premises import recommend
        with pytest.raises(ValueError, match="unknown starting"):
            recommend(cat, stmt, "Tiny", context=["Tiny.Absent"])
        with pytest.raises(ValueError, match="revision"):
            recommend(cat, stmt, "Unknown")


def test_premises_leakage_and_scope():
    from qatlib.retrieve.premises import PremiseIndex, features, reachable
    owners = {"Transfer": "Math.Geometry"}
    assert features("theorem target : Test.Transfer.injective alpha", owners, "Test") == features(
        "lemma secret_name : Test.Transfer.injective alpha", owners, "Test")
    assert features("theorem target : Test.Transfer.injective alpha", owners, "Test")[2] == {
        "t:Math.Geometry", "u:Transfer"}
    assert reachable({"A":["B"], "B":["C"], "C":["A","Ext"]}, ["A"]) == {"A","B","C"}
    rows = [("zz", "A", "Test.Sample.alpha", None), ("aa", "B", "Test.Sample.alpha", None)]
    rows += [(f"b{i}", "C", "beta", None) for i in range(8)]
    index = PremiseIndex(rows, {}, "Test")
    results = index.rank("Test.Sample.alpha", contexts={"all":None, "local":{"A"}})
    assert [k for k,_ in results["words","all"]] == ["aa","zz"]
    assert [k for k,_ in results["symbols","local"]] == ["zz"]
    assert index.rank("absent")["topics","all"] == []
    with pytest.raises(ValueError, match="duplicate"):
        PremiseIndex(rows*2, {}, "Test")


def test_premise_cache_is_scoped_to_inventory_and_filter(example):
    from qatlib.retrieve.premises import recommend
    db, file, rows, root = example
    statement = "theorem positive : Tiny.Control.Hold"
    rows[3].update(statement=statement, statement_sha256=sha256(statement.encode()).hexdigest())
    write_projection(file, rows)
    catalog.build(db, file, changed=True)
    cache = db.with_name("premises.index")
    with closing(catalog.Catalog(db, root)) as cat:
        with pytest.raises(ValueError, match="outside source"):
            recommend(cat, statement, "Tiny", cache=root/"index")
        first = recommend(cat, statement, "Tiny", cache=cache)
        second = recommend(cat, statement, "Tiny", cache=cache)
        assert first["results"] == second["results"] and len(second["results"]) == 1
        assert second["cache_reused"] and not first["cache_reused"]
        with pytest.raises(ValueError, match="exclusions"):
            recommend(cat, statement, "Tiny", cache=cache, exclude=["Tiny.Math"])
        cache.write_bytes(cache.read_bytes()[:-3])
        with pytest.raises(ValueError, match="invalid premise"):
            recommend(cat, statement, "Tiny", cache=cache)


def test_premise_projection_matches_historical_and_incremental(example):
    from qatlib.retrieve.premises import _input
    import sqlite3
    db, file, rows, root = example
    with closing(catalog.Catalog(db, root)) as cat:
        key, = cat.libs
        before = sorted(_input(cat, key))
    assert len(before) == 5
    # A previous tool can refresh the manifest while leaving the extra table stale.
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE manifest SET data=json_remove(data,'$.premise_projection')")
        conn.execute("DELETE FROM premise_chunks")
        conn.commit()
    with closing(catalog.Catalog(db, root)) as cat:
        assert sorted(list(row) for row in _input(cat, key)) == before
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DROP TABLE premise_chunks")
        conn.commit()
    with closing(catalog.Catalog(db, root)) as cat:
        assert sorted(list(row) for row in _input(cat, key)) == before
    assert catalog.build(db, file, changed=True)["reused"] == 4
    with closing(catalog.Catalog(db, root)) as cat:
        assert sorted(_input(cat, key)) == before
    write_projection(file, rows[:-1])
    assert catalog.build(db, file, changed=True)["removed"] == 1
    with closing(catalog.Catalog(db, root)) as cat:
        assert len(list(_input(cat, key))) == 4


def test_current_and_previous_modules_remain_scoped_to_the_version(example, capsys):
    db, file, rows, root = example
    rows[2]["previous_modules"] = ["Tiny.Former"]
    rows += [{**rows[1], "commit": "b"*40, "checkout": "b"*40},
             {**rows[2], "module": "Tiny.Former", "file": "Tiny/Former.lean", "previous_modules": []},
             {**rows[3], "module": "Tiny.Former"}]
    write_projection(file, rows)
    catalog.build(db, file, changed=True)
    args = ["retrieve", "search", "-C", str(root), "--db", str(db), "--library", "@installed", "--json"]
    for query in (["Tiny.Former"], ["--filter", "Tiny.Former"], ["--filter", "Tiny.Math"]):
        assert main([*args, *query]) == 0
        hits = json.loads(capsys.readouterr().out)["data"]["results"]
        assert len(hits) == 4
        assert all(h["module"] == "Tiny.Math" and h["import_command"] == "import Tiny.Math" for h in hits)
        assert all(h["previous_modules"] == ["Tiny.Former"] and not h["migration"] for h in hits)
    with closing(catalog.Catalog(db, root)) as cat:
        page = cat.search("Tiny.Former", 2, ["numeral"], "@installed", offset=2)
        assert not page["more"] and len(page["results"]) == 2
        assert not cat.search("Tiny.Former", library="@installed", exclude=["Tiny.Math"])["results"]
        assert not cat.search("Tiny.Math", library="@installed", exclude=["Tiny.Former"])["results"]
        assert not cat.search("Tiny.Former", filters=["unknown"])["results"]
        assert not cat.search("Tiny.Former", exact=True)["results"]
        hits = cat.search("Tiny.Former", library=catalog.version(rows[-3]))["results"]
        assert [h["module"] for h in hits] == ["Tiny.Former"]
    rows[2].pop("previous_modules")
    write_projection(file, rows)
    catalog.build(db, file, changed=True)
    with closing(catalog.Catalog(db, root)) as cat:
        assert cat.search("", filters=["Tiny.Former"], library="@installed")["results"] == []


@pytest.mark.parametrize("invalid", [["Tiny.Math"], ["Tiny.Old","Tiny.Old"], ["Else.Old"], ["../Old"], "Tiny.Old"])
def test_module_redirect_requires_unambiguous_history(example, invalid):
    db, file, rows, root = example
    rows[2]["previous_modules"] = invalid
    write_projection(file, rows)
    with pytest.raises(ValueError, match="previous"):
        catalog.build(db, file, changed=True)
    with closing(catalog.Catalog(db, root)) as cat:
        assert len(cat.search("", filters=["Tiny.Math"])["results"]) == 4


def test_module_filter_reads_pre_migration_catalog_without_writing_it(example):
    db, file, rows, root = example
    with closing(catalog.sqlite3.connect(db)) as existing:
        existing.execute("DROP TABLE module_moves")
        existing.commit()
    before = sha256(db.read_bytes()).hexdigest()
    with closing(catalog.Catalog(db, root)) as cat:
        assert len(cat.search("Tiny.Math")["results"]) == 4
    assert sha256(db.read_bytes()).hexdigest() == before
    rows[2]["previous_modules"] = ["Tiny.Old"]
    write_projection(file, rows)
    catalog.build(db, file, changed=True)
    with closing(catalog.Catalog(db, root)) as cat:
        assert len(cat.search("", filters=["Tiny.Old"])["results"]) == 4


def test_lock_checkout_directory_and_actual_revision_are_authoritative(example):
    db, file, rows, root = example
    client = root.parent / "client"
    client.mkdir()
    (client / "lakefile.toml").write_text('name="Client"\n', encoding="utf-8")
    lock = client / "lake-manifest.json"
    lib = rows[1]
    pin = {"name":"Tiny","type":"git","rev":lib["commit"]}

    def status():
        return catalog.availability(client, lib)[0]

    assert status() == "not-installed"
    package_dir = client / "deps"
    package_dir.mkdir()
    root.rename(package_dir / "Tiny")
    lock.write_text(json.dumps(dict(packagesDir="deps",packages=[pin])),encoding="utf-8")
    assert status() == "installed"
    lib["checkout"] = "c"*40
    lock.write_text(json.dumps(dict(packagesDir="deps",packages=[dict(pin,rev=lib["checkout"])])),encoding="utf-8")
    assert status() == "stale"
    lock.write_text(json.dumps(dict(packagesDir="deps",packages=[pin,pin])),encoding="utf-8")
    assert status() == "unsupported-lock"
    lock.write_text(json.dumps(dict(packagesDir="../deps",packages=[pin])),encoding="utf-8")
    assert status() == "unsupported-lock"


def test_optional_import_suggestions_share_the_result_limit(example, capsys):
    from qatlib.retrieve.premises import recommend
    db, projection, rows, project = example
    stmt = "theorem positive : alpha"
    rows[3].update(statement=stmt, statement_sha256=sha256(stmt.encode()).hexdigest())
    rows.append(dict(rows[2], file="Tiny/Middle.lean", module="Tiny.Middle", imports=["Tiny.Math"]))
    rows.append(dict(rows[2], file="Tiny/New.lean", module="Tiny.New", imports=["Tiny.Middle", "External.X"]))
    for token in ("delta", "gamma"):
        stmt = "theorem " + token + " : " + token
        rows.append(dict(rows[3], module="Tiny.New", fqn="Tiny." + token, statement=stmt,
                         statement_sha256=sha256(stmt.encode()).hexdigest()))
    write_projection(projection, rows)
    catalog.build(db, projection, changed=True)
    base = ["retrieve", "premises", "-C", str(project), "--db", str(db), "--library", "Tiny",
            "--context", "Tiny.Math", "--view", "words", "--json", "--limit", "2", "alpha gamma delta"]
    assert main(base) == 0
    original = json.loads(capsys.readouterr().out)["data"]["results"]
    assert [r["fqn"] for r in original] == ["Tiny.positive"]
    assert "additional_modules" not in original[0]
    assert main([*base, "--suggest-imports"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    found = data["results"]
    assert [r["fqn"] for r in found] == ["Tiny.delta", "Tiny.positive"]
    assert [(r["in_context"], r["additional_modules"]) for r in found] == [(False, 2), (True, 0)]
    assert found[0]["import_command"] == "import Tiny.New"
    assert found[1]["score"] == original[0]["score"]
    with closing(catalog.Catalog(db, project)) as cat:
        with pytest.raises(ValueError, match="requires at least one --context"):
            recommend(cat, "alpha", "Tiny", suggest_imports=True)
        with pytest.raises(ValueError, match="unknown starting"):
            recommend(cat, "alpha", "Tiny", context=["Tiny.Absent"], suggest_imports=True)
        cache = db.with_name("context.idx")
        opts = dict(context=["Tiny.Math"], view="words", suggest_imports=True, cache=cache)
        first = recommend(cat, "delta gamma", "Tiny", **opts)
        assert [r["fqn"] for r in first["results"]] == ["Tiny.delta", "Tiny.gamma"]
        opts["context"] = ["Tiny.New", "Tiny.Math"]
        second = recommend(cat, "alpha delta gamma", "Tiny", **opts)
        assert second["cache_reused"] and len(second["results"]) == 3
        assert all(r["in_context"] and r["additional_modules"] == 0 for r in second["results"])
        assert recommend(cat, "absent", "Tiny", **opts)["outcome"] == "no-hit-in-scope"
        hidden = recommend(cat, "gamma", "Tiny", context=["Tiny.Math"], suggest_imports=True,
                           exclude=["Tiny.New"], view="words")
        assert not hidden["results"]


@pytest.mark.parametrize("inside,outside,limit,names", [
    ([], [], 5, []),
    ([("a", 1.)], [("b", 1.)], 1, ["a"]),
    ([("b", 1.)], [("a", 1.)], 1, ["a"]),
    ([("x", .9), ("y", .8), ("z", .7)], [("a", .1)], 3, ["x", "a", "y"]),
    ([("x", .2)], [("a", .9), ("b", .7), ("c", .4)], 6, ["a", "x", "b", "c"]),
])
def test_premise_interleaving_preserves_order(inside, outside, limit, names):
    from qatlib.retrieve.premises import _interleave
    assert [k for k, _ in _interleave(inside, outside, limit)] == names
