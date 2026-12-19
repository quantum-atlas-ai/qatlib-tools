"""The optional object companion is offline and selects the exact project lock."""
import gzip
import hashlib
import json

import pytest

from qatlib._errors import IndexUnavailable, QueryInputError
from qatlib.cli import main
from qatlib.retrieve.objects import query


def store(root):
    (root/"unit").mkdir()
    routes = [
        ["Qatlib.Example.gate", "def", "unit/A", "Qatlib.Foundations.Algebraic.Matrix.A.Basic", 12],
        ["Qatlib.Example.gateAux", "def", "unit/A", "Qatlib.Foundations.Algebraic.Matrix.A.Basic", 14],
    ]
    rows = [{"fqn": n, "kind": k, "module": m, "owner": o, "type": "Nat",
             "note": "phase gate", "used_by": {"type_refs": ["T"]}} for n, k, o, m, _ in routes]
    def write(key, data):
        raw = json.dumps(data).encode()
        (root/(key+".json.gz")).write_bytes(gzip.compress(raw))
        return hashlib.sha256(raw).hexdigest()
    header = {"format": "qatlib.objects.v1", "code": "a"*40, "metadata": "b"*40,
              "namespace": "Qatlib", "names_sha256": write("names", routes)}
    header["owners"] = {"unit/A": {"sha256": write("unit/A", {
        "declarations": rows, "owner": "unit/A", "code": "a"*40, "metadata": "b"*40})}}
    (root/"index.json").write_text(json.dumps(header))
    return routes


def test_readable_exact_import_and_ownership(tmp_path):
    items = store(tmp_path)
    first = query(tmp_path, "a"*40, "gate", limit=1)["results"][0]
    assert first["fqn"] == items[0][0] and first["import"] == "import " + items[0][3]
    assert first["applicability"] == "unchecked" and first["used_by"]["type_refs"] == ["T"]
    assert len(query(tmp_path, "a"*40, "phase", owner="unit/A")["results"]) == 2
    with pytest.raises(IndexUnavailable):
        query(tmp_path, "b"*40, "gate")
    with pytest.raises(QueryInputError):
        query(tmp_path, "a"*40, "gate", owner="../A")
    (tmp_path/"unit/A.json.gz").write_bytes(gzip.compress(b"{}"))
    with pytest.raises(IndexUnavailable):
        query(tmp_path, "a"*40, "gate")


def test_objects_cli_honours_project_lock(tmp_path, capsys):
    store(tmp_path)
    (tmp_path/"lakefile.toml").write_text('name = "Demo"')
    for rev, code in [("a", 0), ("b", 69)]:
        (tmp_path/"lake-manifest.json").write_text(json.dumps({"packages":[{"name":"Qatlib", "rev":rev*40}]}))
        assert main(["retrieve", "objects", "gate", "-C", str(tmp_path), "--objects", str(tmp_path),
                     "--limit", "1", "--json"]) == code
        result = json.loads(capsys.readouterr().out)
        if code == 0:
            assert result["results"][0]["fqn"] == "Qatlib.Example.gate"
        else:
            assert not result.get("results")
