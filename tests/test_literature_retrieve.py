from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Barrier

import pytest

from qatlib._errors import QueryInputError, SnapshotUnavailable
from qatlib.cli import main
from qatlib.retrieve import literature
from qatlib.retrieve import literature_query
from qatlib.retrieve.literature import canonical_json, digest, export_snapshot, load_snapshot
from qatlib.retrieve.literature_mcp import MAX_MESSAGE_BYTES, serve
from qatlib.retrieve.literature_query import execute

ARXIV_ID = "2411.00001"
SINCE = "2025-01-01"
FQN = "Example.Phase.corrected"
DOI = "10.1234/Example"


@pytest.fixture
def curation():
    return {
        "schema_version": 1,
        "source_repository": "https://github.com/example/lean-project",
        "source_commit": "a" * 40,
        "source_date": SINCE,
        "lean_toolchain": "leanprover/lean4:v4.35.0",
        "dependency_lock_sha256": "b" * 64,
        "scope": "Synthetic demonstration, limited to v1 and v2.",
        "papers": [{
            "paper_id": "PhasePaper",
            "arxiv_id": ARXIV_ID,
            "title": "A phase example",
            "aliases": ["Phase25", "CitationKey"],
            "dois": [DOI, f"10.48550/arXiv.{ARXIV_ID}"],
            "sources": [{"version": version, "url": f"https://arxiv.org/pdf/{ARXIV_ID}{version}", "sha256": digit * 64}
                        for version, digit in (("v2", "c"), ("v1", "d"))],
            "claims": [{"id": "phase-v2", "version": "v2", "locators": ["Eq. (7.1)", "Theorem 3"],
                        "summary": "A restricted phase correction.", "coverage": "restricted", "interfaces": [FQN]}],
            "interfaces": [{
                "fqn": FQN, "module": "Example.Phase", "path": "Example/Phase.lean", "line": 15,
                "source_hash": "e" * 64, "source_signature": "(θ : ℝ) : Prop",
                "variable_context": ["variable (I : Type)", "variable [Fintype I]"],
                "type": None, "coverage": "restricted", "machine_scope": "Phase contribution.",
                "assumptions": ["A scalar phase", "A finite index"], "proof_audit": "not_attested",
                "semantic_review": "not_attested", "concepts": ["phase", "correction"],
                "oracle": ["selector"], "resource_fields": ["queryCount"], "success_event": None,
                "probability": None, "consumers": [],
            }],
            "errata": [{
                "id": "phase-erratum", "kind": "phase correction", "summary": "The revision adds a phase.",
                "affected": [{"version": "v1", "locators": ["Eq. (7.1)", "Eq. (9)"]}],
                "fixed_in": [{"version": "v2", "locators": ["Eq. (8)"]}],
                "evidence": [{"kind": "public_revision", "summary": "See the revised equation.",
                              "url": f"https://arxiv.org/pdf/{ARXIV_ID}v2#page=2"}],
                "correction_fqn": FQN, "checked_on": SINCE, "supersedes": [],
            }],
        }],
    }


def _curation(path, data):
    content = canonical_json(data)
    path.write_bytes(content)
    return digest(content)


@pytest.fixture
def exported(tmp_path, curation):
    source = tmp_path / "curation.json"
    trust = _curation(source, curation)
    location = tmp_path / "snapshot"
    manifest = export_snapshot(source, location, curation_sha256=trust)
    return source, trust, location, manifest


def _loaded(exported):
    _, _, location, manifest = exported
    return load_snapshot(location, snapshot_id=manifest["snapshot_id"])


def _options(exported):
    _, _, location, manifest = exported
    return ["--snapshot", str(location), "--snapshot-id", manifest["snapshot_id"]]


def test_export_bytes_are_canonical_and_semantic_order_is_stable(exported, curation, tmp_path):
    source, trust, first, manifest = exported
    expected = {file.name: file.read_bytes() for file in first.iterdir()}
    assert expected.keys() == {"index.jsonl", "manifest.json"}
    assert expected["manifest.json"] == canonical_json(manifest)
    assert manifest["sha256"] == digest(expected["index.jsonl"])
    assert manifest["snapshot_id"] == digest(canonical_json({k: v for k, v in manifest.items() if k != "snapshot_id"}))
    assert expected["index.jsonl"].endswith(b"\n") and b"\r" not in expected["index.jsonl"]
    assert export_snapshot(source, first, curation_sha256=trust) == manifest

    # Set-like fields may arrive in either order. Lean variable context is ordered.
    paper = curation["papers"][0]
    for key in ("aliases", "dois", "sources"):
        paper[key].reverse()
    paper["claims"][0]["locators"].reverse()
    paper["interfaces"][0]["concepts"].reverse()
    reordered = tmp_path / "reordered.json"
    pin = _curation(reordered, curation)
    second = tmp_path / "second"
    assert pin != trust
    assert export_snapshot(reordered, second, curation_sha256=pin) == manifest
    assert {file.name: file.read_bytes() for file in second.iterdir()} == expected
    interface = execute(_loaded(exported), "search", {"text": FQN})["results"][0]
    assert interface["variable_context"] == paper["interfaces"][0]["variable_context"]


@pytest.mark.parametrize("filename", ["index.jsonl", "manifest.json"])
def test_corruption_is_snapshot_unavailable(exported, filename, capsys):
    _, _, location, _ = exported
    target = location / filename
    target.write_bytes(target.read_bytes() + b" ")
    with pytest.raises(SnapshotUnavailable):
        _loaded(exported)
    assert main(["retrieve", "literature", "lookup", ARXIV_ID, *_options(exported), "--json"]) == 69
    report = json.loads(capsys.readouterr().out)
    assert report["schema"] == 1 and report["category"] == "snapshot_unavailable"


def _reseal(location, manifest, index):
    manifest = {**manifest, "sha256": digest(index)}
    manifest.pop("snapshot_id", None)
    manifest["snapshot_id"] = digest(canonical_json(manifest))
    (location / "index.jsonl").write_bytes(index)
    (location / "manifest.json").write_bytes(canonical_json(manifest))
    return manifest["snapshot_id"]


def test_independent_pin_rejects_consistent_replacement(exported):
    source, trust, location, manifest = exported
    forged = (location / "index.jsonl").read_bytes().replace(b"A phase example", b"Another paper")
    forged_id = _reseal(location, {**manifest, "source_repository": "https://github.com/example/other"}, forged)
    with pytest.raises(SnapshotUnavailable, match="trusted snapshot ID"):
        _loaded(exported)
    assert execute(load_snapshot(location, snapshot_id=forged_id), "lookup",
                   {"identifier": ARXIV_ID})["results"][0]["title"] == "Another paper"

    source.write_bytes(source.read_bytes() + b" ")
    destination = location.parent / "changed"
    with pytest.raises(QueryInputError, match="trusted SHA-256"):
        export_snapshot(source, destination, curation_sha256=trust)
    assert not destination.exists()


@pytest.mark.parametrize("change", ["duplicate_key", "bad_version", "unsafe_path", "ambiguous_id",
                                   "wrong_arxiv_doi", "false_attestation", "bad_record_version"])
def test_invalid_curation_does_not_stage(tmp_path, curation, change):
    paper = curation["papers"][0]
    if change == "bad_version":
        paper["sources"][0]["url"] = f"https://arxiv.org/pdf/{ARXIV_ID}v42"
    elif change == "unsafe_path":
        paper["interfaces"][0]["path"] = "../Phase.lean"
    elif change == "ambiguous_id":
        other = deepcopy(paper)
        other.update(arxiv_id="2411.00002", sources=[], claims=[], errata=[])
        other["dois"] = [DOI.lower()]
        curation["papers"].append(other)
    elif change == "wrong_arxiv_doi":
        paper["dois"] = ["10.48550/arxiv.2411.00002"]
    elif change == "false_attestation":
        paper["interfaces"][0]["proof_audit"] = "passed"
    elif change == "bad_record_version":
        paper["claims"][0]["version"] = "v30"
    content = canonical_json(curation)
    if change == "duplicate_key":
        content = content.replace(b'"schema_version":1', b'"schema_version":1,"schema_version":1')
    source = tmp_path / "curation.json"
    source.write_bytes(content)
    with pytest.raises(QueryInputError):
        export_snapshot(source, tmp_path / "snapshot", curation_sha256=digest(content))
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("malformed", ["noncanonical", "duplicate_key", "schema", "count", "oversized"])
def test_resealed_but_invalid_snapshots_are_rejected(exported, malformed, monkeypatch):
    _, _, location, manifest = exported
    index = (location / "index.jsonl").read_bytes()
    if malformed == "noncanonical":
        index = index.replace(b'"aliases":', b'"aliases": ')
    elif malformed == "duplicate_key":
        index = index.replace(b'"aliases":', b'"aliases":[],"aliases":')
    elif malformed == "schema":
        manifest = {**manifest, "schema_version": 2}
    elif malformed == "count":
        manifest = {**manifest, "record_count": 2}
    else:
        monkeypatch.setattr(literature, "MAX_INDEX_BYTES", len(index) - 1)
    pin = _reseal(location, manifest, index)
    with pytest.raises(SnapshotUnavailable):
        load_snapshot(location, snapshot_id=pin)


def test_exact_source_and_locator_scope(exported):
    snapshot = _loaded(exported)

    def query(action, identifier, **kwargs):
        return execute(snapshot, action, {"identifier": identifier, **kwargs})

    for identifier in (ARXIV_ID, f"arXiv:{ARXIV_ID}", "phase25", f"https://doi.org/{DOI.lower()}"):
        result = query("lookup", identifier)
        assert result["status"] == "MATCH"
        assert result["known_versions"] == ["v1", "v2"]
        assert result["results"][0]["selected_source"] is None
        assert result["results"][0]["claims"] == []

    for identifier in (f"https://arxiv.org/abs/{ARXIV_ID}v2", f"https://arxiv.org/pdf/{ARXIV_ID}v2.pdf#page=2",
                       f"https://doi.org/10.48550/arxiv.{ARXIV_ID}v2", "CitationKey"):
        row = query("lookup", identifier, version="2")["results"][0]
        assert row["selected_source"]["url"] == f"https://arxiv.org/pdf/{ARXIV_ID}v2"
        assert row["selected_source"]["sha256"] == "c" * 64
        assert row["claims"][0]["id"] == "phase-v2"
        assert row["interfaces"][0]["proof_audit"] == "not_attested"

    assert query("lookup", DOI, version="v2")["status"] == "SOURCE_VERSION_UNKNOWN"
    assert query("audit", DOI, version="v2")["status"] == "SOURCE_VERSION_UNKNOWN"
    assert query("audit", ARXIV_ID)["status"] == "SOURCE_VERSION_UNKNOWN"
    assert query("lookup", f"{ARXIV_ID}v3")["status"] == "SOURCE_VERSION_UNKNOWN"
    assert query("lookup", "2588.00001v1")["status"] == "NO_MATCH"
    with pytest.raises(QueryInputError, match="different arXiv revisions"):
        query("lookup", f"{ARXIV_ID}v1", version="V2")
    with pytest.raises(QueryInputError, match="arXiv revision"):
        query("lookup", ARXIV_ID, version="latest")
    affected = query("audit", f"{ARXIV_ID}v1", locator="Equation 7.1", limit=1)["results"][0]
    assert affected["disposition"] == "AFFECTED" and affected["matched_locator"] == "Eq. (7.1)"
    assert query("audit", f"{ARXIV_ID}v1", locator="Equation 71")["status"] == "NO_MATCH"
    fixed = query("audit", f"{ARXIV_ID}v2", locator="eq. 8")["results"][0]
    assert fixed["disposition"] == "FIXED_IN"
    assert fixed["correction_url"].endswith("/Example/Phase.lean#L15")
    assert fixed["source"]["version"] == "v2"


def test_concurrent_writers_install_once_without_staging_residue(tmp_path, curation, monkeypatch):
    source = tmp_path / "curation.json"
    trust = _curation(source, curation)
    destination = tmp_path / "target"
    ready = Barrier(2)
    install = literature.install_directory

    def race(staged, target):
        ready.wait(timeout=10)
        install(staged, target)

    monkeypatch.setattr(literature, "install_directory", race)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writers = [pool.submit(export_snapshot, source, destination, curation_sha256=trust) for _ in range(2)]
        manifests = [writer.result(timeout=15) for writer in writers]
    assert manifests[0] == manifests[1]
    load_snapshot(destination, snapshot_id=manifests[0]["snapshot_id"])
    assert set(tmp_path.iterdir()) == {source, destination}


def test_noncooperating_writer_cannot_be_overwritten(tmp_path, curation, monkeypatch):
    source = tmp_path / "curation.json"
    trust = _curation(source, curation)
    destination = tmp_path / "target"
    install = literature.install_directory

    def race(staged, target):
        target.mkdir()
        install(staged, target)

    monkeypatch.setattr(literature, "install_directory", race)
    with pytest.raises(literature.SnapshotConflict):
        export_snapshot(source, destination, curation_sha256=trust)
    assert list(destination.iterdir()) == []
    assert set(tmp_path.iterdir()) == {source, destination}


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
def test_failed_or_interrupted_export_leaves_no_partial_snapshot(tmp_path, curation, monkeypatch, error):
    source = tmp_path / "curation.json"
    trust = _curation(source, curation)
    destination = tmp_path / "target"
    fsync = os.fsync
    synced = []

    def fail_after_index(fd):
        if synced:
            raise error("interrupted before manifest was committed")
        fsync(fd)
        synced.append(fd)

    with monkeypatch.context() as patch:
        patch.setattr(literature.os, "fsync", fail_after_index)
        with pytest.raises(error):
            export_snapshot(source, destination, curation_sha256=trust)
    assert list(tmp_path.iterdir()) == [source]
    assert export_snapshot(source, destination, curation_sha256=trust)["record_count"] == 1


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_cli_signal_cleans_staging(tmp_path, curation, monkeypatch, capsys, signum):
    source = tmp_path / "curation.json"
    trust = _curation(source, curation)
    destination = tmp_path / "target"
    handler = signal.getsignal(signum)
    monkeypatch.setattr(literature.os, "fsync", lambda _: signal.raise_signal(signum))
    result = main(["retrieve", "literature", "export", str(source), "--curation-sha256", trust,
                   "--to", str(destination), "--json"])
    assert result == 128 + signum
    assert json.loads(capsys.readouterr().out)["category"] == "cancelled"
    assert signal.getsignal(signum) == handler
    assert list(tmp_path.iterdir()) == [source]


def test_limit_applies_to_lookup_and_every_nested_result_list(tmp_path, curation):
    paper = curation["papers"][0]
    second_fqn = "Example.Phase.related"
    paper["interfaces"].append({**paper["interfaces"][0], "fqn": second_fqn})
    paper["claims"][0]["interfaces"].append(second_fqn)
    paper["claims"].append({**paper["claims"][0], "id": "phase-other"})
    paper["errata"].append({**paper["errata"][0], "id": "phase-other-erratum"})
    source = tmp_path / "curation.json"
    trust = _curation(source, curation)
    destination = tmp_path / "target"
    manifest = export_snapshot(source, destination, curation_sha256=trust)
    snapshot = load_snapshot(destination, snapshot_id=manifest["snapshot_id"])

    def limited(value):
        if isinstance(value, dict):
            for item in value.values():
                limited(item)
        elif isinstance(value, list):
            assert len(value) <= 1
            for item in value:
                limited(item)

    lookup = execute(snapshot, "lookup", {"identifier": f"{ARXIV_ID}v2", "limit": 1})
    search = execute(snapshot, "search", {"text": second_fqn, "limit": 1})
    audit = execute(snapshot, "audit", {"identifier": f"{ARXIV_ID}v2", "limit": 1})
    for result in (lookup, search, audit):
        limited({"results": result["results"], "known_versions": result["known_versions"]})
        assert result["truncated"]
    assert lookup["total"] == 1
    assert lookup["results"][0]["selected_source"]["version"] == "v2"
    assert search["total"] == audit["total"] == 2
    assert search["status"] == "RELATED_ONLY" and search["results"][0]["fqn"] == second_fqn

    lookup["results"][0]["claims"][0]["summary"] = "edited"
    assert execute(snapshot, "lookup", {"identifier": f"{ARXIV_ID}v2"})["results"][0]["claims"][0]["summary"] != "edited"


@pytest.mark.parametrize("limit", [False, "1", 0, 101, 2.5])
def test_query_limit_validation(exported, limit):
    with pytest.raises(QueryInputError, match="limit"):
        execute(_loaded(exported), "lookup", {"identifier": ARXIV_ID, "limit": limit})


def test_query_result_byte_budget(exported, monkeypatch):
    snapshot = _loaded(exported)
    arguments = {"text": FQN}
    result = execute(snapshot, "search", arguments)
    assert result["total"] == 1 and not result["truncated"]
    monkeypatch.setattr(literature_query, "MAX_RESULTS_BYTES", 32)
    result = execute(snapshot, "search", arguments)
    assert result["status"] == "RELATED_ONLY"
    assert result["total"] == 1 and not result["results"] and result["truncated"]


def _rpc(method, request_id=None, **params):
    request = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        request["id"] = request_id
    if params:
        request["params"] = params
    return canonical_json(request)


def _start(version="2025-06-18"):
    return (_rpc("initialize", 1, protocolVersion=version, capabilities={}, clientInfo={"name": "test", "version": "1"})
            + _rpc("notifications/initialized"))


def test_cli_and_stdio_mcp_share_results_across_all_tools(exported, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cases = (
        ("lookup", [f"{ARXIV_ID}v2", "--limit", "1"], "qatlib_lookup_paper",
         {"identifier": f"{ARXIV_ID}v2", "limit": 1}),
        ("search", ["phase", "--oracle", "selector"], "qatlib_search_interface", {"text": "phase", "oracle": "selector"}),
        ("audit", [f"{ARXIV_ID}v1", "--locator", "Eq. (7.1)"], "qatlib_check_errata",
         {"identifier": f"{ARXIV_ID}v1", "locator": "Eq. (7.1)"}),
    )
    request = _start() + _rpc("tools/list", 2)
    cli_results = []
    for index, (cli_action, args, tool, arguments) in enumerate(cases, 3):
        request += _rpc("tools/call", index, name=tool, arguments=arguments)
        assert main(["retrieve", "literature", cli_action, *args, *_options(exported), "--json"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["schema"] == 1 and report["command"] == f"retrieve literature {cli_action}"
        cli_results.append(report["data"])
    before = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*"))
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "qatlib", "retrieve", "literature", "serve-mcp", *_options(exported)],
        input=request, capture_output=True, check=True, timeout=15, env={**os.environ, "PYTHONUTF8": "1"})
    assert proc.stderr == b""
    responses = list(map(json.loads, proc.stdout.splitlines()))
    assert [row["id"] for row in responses] == [1, 2, 3, 4, 5]
    assert responses[0]["result"]["protocolVersion"] == "2025-06-18"
    tools = responses[1]["result"]["tools"]
    assert {tool["name"] for tool in tools} == {case[2] for case in cases}
    assert all(tool["annotations"]["readOnlyHint"] for tool in tools)
    for message, cli in zip(responses[2:], cli_results):
        result = message["result"]
        assert not result["isError"]
        assert result["structuredContent"] == cli
        assert json.loads(result["content"][0]["text"]) == cli
    assert sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*")) == before


def test_stdio_rejects_invalid_calls_and_oversized_input(exported):
    reader = io.BytesIO(_rpc("tools/list", 1) + b"{oops}\n" + _start("unsupported")
                        + _rpc("tools/call", 2, name="qatlib_export")
                        + _rpc("tools/call", 3, name="qatlib_lookup_paper",
                               arguments={"identifier": ARXIV_ID, "snapshot": "other"})
                        + _rpc("tools/call", 4, name="qatlib_search_interface", arguments={"text": "w" * 2049})
                        + _rpc("ping", "ok") + b" " * (MAX_MESSAGE_BYTES + 1) + _rpc("ping", "ignored"))
    writer = io.BytesIO()
    serve(_loaded(exported), reader, writer)
    responses = list(map(json.loads, writer.getvalue().splitlines()))
    assert responses[0]["error"]["code"] == -32000
    assert responses[1]["error"]["code"] == -32700
    assert responses[2]["result"]["protocolVersion"] == "2025-11-25"
    assert responses[3]["error"]["code"] == -32602
    assert responses[4]["result"]["isError"] and responses[5]["result"]["isError"]
    assert responses[6]["id"] == "ok" and responses[6]["result"] == {}
    assert responses[7]["error"]["code"] == -32700 and len(responses) == 8


def test_missing_snapshot_exits_69_before_stdio_handshake(exported, tmp_path):
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "qatlib", "retrieve", "literature", "serve-mcp",
         "--snapshot", str(tmp_path / "missing"), "--snapshot-id", exported[3]["snapshot_id"]],
        input=_start(), capture_output=True, timeout=15)
    assert proc.returncode == 69 and proc.stdout == b""
    assert b"snapshot_unavailable" in proc.stderr
    invalid = subprocess.run(
        [sys.executable, "-B", "-m", "qatlib", "retrieve", "literature", "serve-mcp", "--json"],
        capture_output=True, timeout=15)
    assert invalid.returncode == 2 and invalid.stdout == b""


def test_loaded_queries_do_not_access_files_network_or_processes(exported, monkeypatch):
    snapshot = _loaded(exported)

    def unexpected(*args, **kwargs):
        raise AssertionError("unexpected I/O")

    import socket

    monkeypatch.setattr(Path, "open", unexpected)
    monkeypatch.setattr(os, "open", unexpected)
    monkeypatch.setattr(socket, "socket", unexpected)
    monkeypatch.setattr(subprocess, "Popen", unexpected)
    assert execute(snapshot, "search", {"concept": "phase"})["status"] == "RELATED_ONLY"
    assert execute(snapshot, "lookup", {"identifier": f"{ARXIV_ID}v1"})["status"] == "MATCH"
    assert execute(snapshot, "audit", {"identifier": f"{ARXIV_ID}v1"})["status"] == "MATCH"
