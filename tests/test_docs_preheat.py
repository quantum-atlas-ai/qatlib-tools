import hashlib
import io
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import sqlite3
import sys
import tarfile
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest

from qatlib.cli import main
from qatlib.env import docs_snapshot, r2_cache


SOURCE = "https://read.example"
ENDPOINT = "https://account.r2.cloudflarestorage.com"
KEY = "sample-access-id:sample-secret-value"
PREFIX = "/docs/example/library/v2/analysis/"

BUILDER = """\
from pathlib import Path
import json
import os
import shutil
import sqlite3

assert "LAKE_LIBRARY_CACHE_KEY" not in os.environ
assert "LAKE_CACHE_KEY" not in os.environ
root = Path(os.environ["QATLIB_DOCS_OUTPUT"])
baseline = os.environ["QATLIB_DOCS_BASELINE"]
if baseline:
    shutil.copyfile(Path(baseline) / "api-docs.db", root / "api-docs.db")
with sqlite3.connect(root / "api-docs.db") as db:
    db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, source_url TEXT)")
    db.execute("INSERT OR REPLACE INTO modules VALUES ('Library', 'https://example.org/Library.lean')")
    if baseline:
        db.execute("INSERT INTO modules VALUES ('Warm', 'https://example.org/Warm.lean')")
markers = root / "doc-data"
markers.mkdir()
(markers / "Library.doc").write_text("fixture")
(markers / "Library.doc.trace").write_text(json.dumps({
    "schemaVersion": "2025-09-10",
    "depHash": "1234567890abcdef",
    "inputs": ["/" + "/".join(("home", "internal", "path"))],
}))
"""


def make_project(project):
    project.mkdir()
    (project / "lean-toolchain").write_text("leanprover/lean4:v4.35.0\n")
    (project / "lake-manifest.json").write_text('{"packages":[]}')
    (project / "docbuild").mkdir()
    (project / "docbuild/lake-manifest.json").write_text(json.dumps({
        "packages": [{"type": "git", "name": "doc-gen4", "rev": "a" * 40}]
    }))
    (project / "Library").mkdir()
    (project / "Library/Main.lean").write_text("module\npublic theorem pass : True := trivial\n")
    (project / "builder.py").write_text(BUILDER)
    (project / "docs.toml").write_text(
        'namespace = "example/library"\nkind = "analysis"\nformat = "docgen-4.35-test"\n'
        'inputs = ["Library", "builder.py"]\nlocks = ["docbuild/lake-manifest.json"]\n'
        f'command = {json.dumps([sys.executable, "builder.py"])}\n'
        'forbidden = ["private-library"]\n'
    )
    return project


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("QATLIB_HOME", str(tmp_path / "qatlib-home"))
    monkeypatch.setenv("QATLIB_R2_KEY_FILE", str(tmp_path / "absent-secrets"))
    monkeypatch.setenv("QATLIB_R2_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("QATLIB_CACHE_KEY_VARIABLES", "{}")
    monkeypatch.delenv("LAKE_CACHE_KEY", raising=False)
    monkeypatch.delenv("LAKE_LIBRARY_CACHE_KEY", raising=False)
    monkeypatch.delenv("QATLIB_DOCS_SOURCE", raising=False)
    return make_project(tmp_path / "project")


def spec(project):
    return docs_snapshot.load_spec(project / "docs.toml")


def preheat(project, *args):
    return main(["cache", "preheat-docs", "--project", str(project), "--config", "docs.toml", "--json", *args])


def publish(project, *args):
    return preheat(project, "--source", SOURCE, "--bucket", "docs-bucket", "--credential-scope", "library", *args)


def restore(project, target, *args):
    return main(["cache", "restore-docs", "--project", str(project), "--config", "docs.toml",
                 "--to", str(target), "--json", *args])


class Reply(io.BytesIO):
    def __init__(self, data, headers=None):
        super().__init__(data)
        self.headers = headers or {}


class Store:
    def __init__(self):
        self.objects = {}
        self.requests = []
        self.deny_writes = False
        self.break_archive_get = False
        self.race_latest = False

    def open(self, request, timeout):
        signed = not isinstance(request, str)
        url = urlsplit(request.full_url if signed else request)
        key = url.path.removeprefix("/docs-bucket") if signed else url.path
        verb = request.method if signed else "GET"
        headers = {key.lower(): value for key, value in request.header_items()} if signed else {}
        self.requests.append((verb, key, signed, headers, url.query))
        if signed:
            assert url.hostname == "account.r2.cloudflarestorage.com"
            assert KEY.split(":")[1] not in str(headers)
        else:
            assert url.hostname == "read.example"
        old = self.objects.get(key)
        etag = '"' + hashlib.md5(old).hexdigest() + '"' if old is not None else None

        def fail(status):
            raise HTTPError(url.geturl(), status, "fixture", None, io.BytesIO())

        if verb == "GET":
            if old is None:
                fail(404)
            assert signed or "/manifest.json" in key or url.query
            if not signed and self.break_archive_get and "/objects/" in key:
                return Reply(b"corrupted transfer")
            return Reply(old, {"ETag": etag})
        if self.deny_writes:
            fail(403)
        if self.race_latest and "/latest-" in key:
            fail(412)
        if (headers.get("if-none-match") == "*" and etag is not None
                or "if-match" in headers and headers["if-match"] != etag):
            fail(412)
        condition = "if-match" if "if-match" in headers else "if-none-match"
        assert condition in headers["authorization"].split("SignedHeaders=")[1].split(",")[0]
        body = request.data if isinstance(request.data, bytes) else request.data.read()
        assert len(body) == int(headers["content-length"])
        assert hashlib.sha256(body).hexdigest() == headers["x-amz-content-sha256"]
        self.objects[key] = body
        return Reply(b"")


@pytest.fixture
def store(monkeypatch):
    store = Store()
    monkeypatch.setattr(docs_snapshot, "build_opener", lambda *_: store)
    return store


def test_fingerprint_tracks_real_source_and_lock_bytes(project, tmp_path):
    original = docs_snapshot.identity(project, spec(project))
    other = make_project(tmp_path / "other")
    (other / "Library/Main.lean").touch()
    assert docs_snapshot.identity(other, spec(other)) == original

    source = other / "Library/Main.lean"
    source.write_text(source.read_text().replace("public ", ""))
    changed = docs_snapshot.identity(other, spec(other))
    assert changed["fingerprint"] != original["fingerprint"]
    assert changed["compatible"] == original["compatible"]
    (other / "Library/Added.lean").write_text("module\n")
    added = docs_snapshot.identity(other, spec(other))
    assert added["fingerprint"] != changed["fingerprint"]
    (other / "docbuild/lake-manifest.json").write_text('{"packages":[]}')
    locked = docs_snapshot.identity(other, spec(other))
    assert locked["compatible"] != added["compatible"]
    (other / "lean-toolchain").write_text("leanprover/lean4:v4.35.1\n")
    assert docs_snapshot.identity(other, spec(other))["compatible"] != locked["compatible"]


@pytest.mark.parametrize("input_path, invalid, diagnostic", [
    ("lean-toolchain", "leanprover/lean4:stable", "exact Lean version"),
    ("lake-manifest.json", '{"packages":[{"type":"git","rev":"main"}]}', "locked Lake manifest"),
])
def test_rejects_floating_toolchain_and_dependency(project, capsys, input_path, invalid, diagnostic):
    (project / input_path).write_text(invalid)
    assert preheat(project, "--dry-run") == 1
    assert diagnostic in json.loads(capsys.readouterr().out)["detail"]


def test_missing_key_and_write_denial_precede_builder(project, tmp_path, capsys, monkeypatch, store):
    assert publish(project) == 1
    error = json.loads(capsys.readouterr().out)
    assert error["category"] == "snapshot_auth" and store.requests == []
    assert not (tmp_path / "qatlib-home").exists()
    monkeypatch.setenv("LAKE_LIBRARY_CACHE_KEY", KEY)
    store.deny_writes = True
    assert publish(project) == 1
    result = capsys.readouterr()
    assert KEY not in result.out + result.err and KEY.split(":")[1] not in result.out + result.err
    assert json.loads(result.out)["category"] == "snapshot_auth"
    assert [request[0] for request in store.requests] == ["PUT"]
    assert not (tmp_path / "qatlib-home").exists()


def test_dry_runs_do_not_open_keys_write_or_launch(project, tmp_path, capsys, monkeypatch, store):
    ids = docs_snapshot.identity(project, spec(project))
    snapshot = ids["fingerprint"]
    digest = "0" * 64
    store.objects[PREFIX + f"{snapshot}/manifest.json"] = json.dumps({
        "schema": 2, "snapshot": snapshot, "kind": "analysis", **ids,
        "archive": f"objects/sha256/{digest}.tar.gz", "sha256": digest,
    }).encode()

    def unexpected(*args, **kwargs):
        pytest.fail("read-only operation reached credential lookup or build")

    monkeypatch.setattr(r2_cache, "resolve_write_key", unexpected)
    monkeypatch.setattr(docs_snapshot.supervisor, "run", unexpected)
    before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}
    assert publish(project, "--dry-run") == 0
    assert json.loads(capsys.readouterr().out)["status"] == "planned"
    assert store.requests == []
    target = tmp_path / "fresh/analysis"
    assert restore(project, target, "--source", SOURCE, "--dry-run") == 0
    assert json.loads(capsys.readouterr().out)["status"] == "planned"
    assert [(verb, signed) for verb, _, signed, _, _ in store.requests] == [("GET", False)]
    assert {path.relative_to(tmp_path) for path in tmp_path.rglob("*")} == before


def test_publish_then_exact_restore_hit_and_miss(project, tmp_path, capsys, monkeypatch, store):
    monkeypatch.setenv("LAKE_LIBRARY_CACHE_KEY", KEY)
    assert publish(project, "--advance-latest", "missing") == 0
    published = json.loads(capsys.readouterr().out)
    assert published["latest_updated"]
    archive = PREFIX + f"objects/sha256/{published['sha256']}.tar.gz"
    exact = PREFIX + f"{published['snapshot']}/manifest.json"
    latest = PREFIX + f"latest-{published['compatible']}/manifest.json"
    relevant = [(verb, key) for verb, key, _, _, _ in store.requests
                if key == archive or verb == "PUT" and key in (exact, latest)]
    assert relevant == [("PUT", archive), ("GET", archive), ("PUT", exact), ("PUT", latest)]

    def unexpected(*args, **kwargs):
        pytest.fail("exact warm hit should not invoke the builder")

    monkeypatch.setattr(docs_snapshot.supervisor, "run", unexpected)
    assert publish(project, "--advance-latest", "missing") == 0
    assert json.loads(capsys.readouterr().out)["status"] == "hit"

    monkeypatch.setattr(r2_cache, "resolve_write_key", unexpected)
    target = tmp_path / "restored"
    assert restore(project, target, "--source", SOURCE) == 0
    assert json.loads(capsys.readouterr().out)["match"] == "exact"
    trace = json.loads((target / "doc-data/Library.doc.trace").read_text())
    assert trace == {"schemaVersion": "2025-09-10", "depHash": "1234567890abcdef"}
    assert (target / "api-docs.db").is_file()
    (project / "Library/Main.lean").write_text("module\n")
    assert restore(project, tmp_path / "miss", "--source", SOURCE) == 69
    assert json.loads(capsys.readouterr().out)["status"] == "miss"
    assert restore(project, tmp_path / "compatible", "--source", SOURCE, "--latest") == 0
    assert json.loads(capsys.readouterr().out)["match"] == "compatible"
    assert not (tmp_path / "miss").exists()
    newer = docs_snapshot.identity(project, spec(project))
    store.objects[PREFIX + newer["fingerprint"] + "/manifest.json"] = store.objects[exact]
    assert restore(project, tmp_path / "mismatch", "--source", SOURCE) == 69
    assert json.loads(capsys.readouterr().out)["reason"] == "identity_mismatch"


def test_warm_build_reuses_db_and_cas_refuses_race(project, tmp_path, capsys, monkeypatch, store):
    monkeypatch.setenv("LAKE_LIBRARY_CACHE_KEY", KEY)
    assert publish(project, "--advance-latest", "missing") == 0
    first = json.loads(capsys.readouterr().out)
    key = PREFIX + f"latest-{first['compatible']}/manifest.json"
    pointer = store.objects[key]
    (project / "Library/Second.lean").write_text("module\npublic def second := 2\n")
    assert publish(project, "--advance-latest", "missing") == 1
    assert json.loads(capsys.readouterr().out)["category"] == "snapshot_conflict"
    store.race_latest = True
    assert publish(project, "--advance-latest", first["fingerprint"]) == 1
    assert json.loads(capsys.readouterr().out)["category"] == "snapshot_conflict"
    assert store.objects[key] == pointer
    cas = [headers["if-match"] for verb, path, _, headers, _ in store.requests
           if verb == "PUT" and path == key and "if-match" in headers]
    assert cas == ['"' + hashlib.md5(pointer).hexdigest() + '"']
    target = tmp_path / "warm"
    assert restore(project, target, "--source", SOURCE) == 0
    assert json.loads(capsys.readouterr().out)["match"] == "exact"
    with sqlite3.connect(target / "api-docs.db") as db:
        assert db.execute("SELECT name FROM modules ORDER BY name").fetchall() == [("Library",), ("Warm",)]
    store.race_latest = False
    assert publish(project, "--advance-latest", first["fingerprint"]) == 0
    assert json.loads(capsys.readouterr().out)["latest_updated"]


def test_failed_public_readback_preserves_candidate_and_withholds_manifest(
        project, capsys, monkeypatch, store):
    monkeypatch.setenv("LAKE_LIBRARY_CACHE_KEY", KEY)
    store.break_archive_get = True
    assert publish(project, "--advance-latest", "missing") == 1
    assert json.loads(capsys.readouterr().out)["category"] == "snapshot_corrupt"
    assert not any(path.endswith("manifest.json") for path in store.objects)

    def unexpected(*args, **kwargs):
        pytest.fail("retry discarded the verified local candidate")

    monkeypatch.setattr(docs_snapshot.supervisor, "run", unexpected)
    store.break_archive_get = False
    assert publish(project, "--advance-latest", "missing") == 0
    assert json.loads(capsys.readouterr().out)["latest_updated"]


@pytest.mark.parametrize("payload", [
    "https://github.com/org/PRIVATE-LIBRARY",
    PurePosixPath("/", "home", "ci", "build", "source").as_posix(),
    str(PureWindowsPath("C:/", "Users", "builder", "checkout")),
])
def test_hygiene_blocks_artifact_before_manifest(project, capsys, monkeypatch, store, payload):
    monkeypatch.setenv("LAKE_LIBRARY_CACHE_KEY", KEY)
    builder = project / "builder.py"
    builder.write_text(builder.read_text() + f'(markers / "private.doc").write_text({payload!r})\n')
    assert publish(project) == 1
    assert json.loads(capsys.readouterr().out)["category"] == "snapshot_hygiene"
    assert all("/_preflight/" in path for path in store.objects)


@pytest.mark.parametrize("malformed", [b"non-sqlite content", b""])
def test_correct_checksum_cannot_hide_invalid_database(project, tmp_path, capsys, store, malformed):
    ids = docs_snapshot.identity(project, spec(project))
    snapshot = ids["fingerprint"]
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as bundle:
        for name, payload in (("api-docs.db", malformed), ("doc-data/Library.doc", b"marker")):
            entry = tarfile.TarInfo(name)
            entry.size = len(payload)
            bundle.addfile(entry, io.BytesIO(payload))
    body = archive.getvalue()
    digest = hashlib.sha256(body).hexdigest()
    key = f"objects/sha256/{digest}.tar.gz"
    store.objects[PREFIX + key] = body
    store.objects[PREFIX + f"{snapshot}/manifest.json"] = json.dumps({
        "schema": 2, "snapshot": snapshot, "kind": "analysis", **ids,
        "archive": key, "sha256": digest,
    }).encode()
    target = tmp_path / "invalid"
    assert restore(project, target, "--source", SOURCE) == 1
    assert json.loads(capsys.readouterr().out)["category"] == "snapshot_corrupt"
    assert not target.exists()


def test_local_candidate_restore_is_credential_free(project, tmp_path, capsys, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("local preheat contacted R2")

    monkeypatch.setattr(r2_cache, "resolve_write_key", unexpected)
    monkeypatch.setattr(docs_snapshot, "build_opener", unexpected)
    assert preheat(project, "--local-only") == 0
    result = json.loads(capsys.readouterr().out)
    manifest = Path(result["manifest"])
    assert manifest.is_relative_to(tmp_path / "qatlib-home")
    target = tmp_path / "restored"
    assert restore(project, target, "--manifest", str(manifest)) == 0
    assert json.loads(capsys.readouterr().out)["sha256"] == result["sha256"]


def test_html_snapshot_is_portable_and_deterministic(project, tmp_path, capsys, monkeypatch):
    other = make_project(tmp_path / "other")
    digests = []
    for root in (project, other):
        config = root / "docs.toml"
        config.write_text(config.read_text().replace('kind = "analysis"', 'kind = "html"'))
        (root / "builder.py").write_text(
            "import os\nfrom pathlib import Path\n"
            "root = Path(os.environ['QATLIB_DOCS_OUTPUT']) / 'doc'\n"
            "root.mkdir()\n(root / 'index.html').write_bytes(b'<h1>API</h1>')\n"
        )
        monkeypatch.setenv("QATLIB_HOME", str(root / "qatlib-state"))
        assert preheat(root, "--local-only") == 0
        result = json.loads(capsys.readouterr().out)
        digests.append(result["sha256"])
        target = root / "restored"
        assert restore(root, target, "--manifest", result["manifest"]) == 0
        assert json.loads(capsys.readouterr().out)["kind"] == "html"
        assert (target / "doc/index.html").read_bytes() == b"<h1>API</h1>"
    assert digests[0] == digests[1]
