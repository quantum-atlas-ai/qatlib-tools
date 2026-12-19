"""Canonical, digest-pinned literature snapshots and their local storage."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
from urllib.parse import quote, unquote, urlsplit

from qatlib._atomic import install_directory
from qatlib._errors import QueryInputError, SnapshotUnavailable
from qatlib.lean.declarations import name_parts

SCHEMA_VERSION = 1
GENERATOR_VERSION = "1"
INDEX_NAME = "index.jsonl"
MANIFEST_NAME = "manifest.json"
MAX_INDEX_BYTES = 16 * 1024 * 1024
MAX_CURATION_BYTES = 24 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024
MAX_RECORD_BYTES = 128 * 1024
MAX_PAPERS = 10000
MAX_ITEMS = 1000

DIGEST = re.compile(r"[a-f0-9]{64}")
ARXIV = re.compile(r"(?P<id>[0-9]{4}\.[0-9]{4,5}|[a-z][a-z0-9.-]*/[0-9]{7})(?P<version>v[1-9][0-9]{0,8})?")
VERSION = re.compile(r"v[1-9][0-9]{0,8}")
DOI = re.compile(r"10\.[0-9]{4,}/[^\s?#]+")
KEY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]*")
SOURCE_FIELDS = {"schema_version", "source_commit", "source_repository", "source_date",
                 "lean_toolchain", "dependency_lock_sha256", "scope"}
MANIFEST_FIELDS = SOURCE_FIELDS | {"generator_version", "record_count", "sha256", "snapshot_id"}
COVERAGE = {"mapped", "partial_support", "restricted", "unmapped"}


class SnapshotConflict(ValueError):
    """Export would overwrite an existing filesystem entry."""

    category = "snapshot_conflict"


def digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def canonical_json(value) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                       allow_nan=False) + "\n").encode("utf-8")


def _unique_keys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


def _invalid_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def read_json(data: bytes):
    return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)


def parse_identifier(value: str) -> tuple[str, str | None, str]:
    """Return the normalized lookup key, exact arXiv version, and identifier kind."""
    text = value.strip().casefold()
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError("invalid control character in paper identifier")
    arxiv = False
    doi = False
    if text.startswith(("https://arxiv.org/abs/", "https://arxiv.org/pdf/")):
        path = urlsplit(text).path
        text = path.split("/", 2)[2].removesuffix(".pdf")
        arxiv = True
    elif text.startswith("arxiv:"):
        text = text.removeprefix("arxiv:")
        arxiv = True
    elif text.startswith(("doi:", "https://doi.org/", "https://dx.doi.org/")):
        text = text.removeprefix("doi:").removeprefix("https://doi.org/").removeprefix("https://dx.doi.org/")
        doi = True
    text = unquote(text, errors="strict").casefold()
    if text.startswith("10.48550/arxiv."):
        text = text.removeprefix("10.48550/arxiv.")
        arxiv = True
    match = ARXIV.fullmatch(text)
    if match and (arxiv or not doi):
        return "arxiv:" + match["id"], match["version"], "arxiv"
    if arxiv:
        raise ValueError("invalid arXiv identifier")
    if DOI.fullmatch(text):
        return "doi:" + text, None, "doi"
    if doi or not KEY.fullmatch(text):
        raise ValueError("invalid paper identifier")
    return "paper:" + text, None, "paper"


def _object(value, fields, label):
    if not isinstance(value, dict) or value.keys() != fields:
        raise ValueError(f"invalid fields for {label}")


def _text(value, label, *, length=4096, pattern=None):
    if (not isinstance(value, str) or not value.strip() or len(value) > length
            or pattern is not None and not pattern.fullmatch(value)):
        raise ValueError(f"invalid {label}")
    return value


def _list(value, label, *, minimum=0, maximum=MAX_ITEMS):
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ValueError(f"invalid number of {label}")
    return value


def _texts(value, label, *, minimum=0, pattern=None, length=4096, ordered=False):
    texts = [_text(item, label, pattern=pattern, length=length)
             for item in _list(value, label, minimum=minimum)]
    if ordered:
        return texts
    if len(set(texts)) != len(texts):
        raise ValueError(f"duplicate {label}")
    return sorted(texts, key=lambda text: (text.casefold(), text))


def _date(value, label):
    value = _text(value, label, length=10)
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError(f"invalid {label}")


def _validate_header(value):
    if type(value["schema_version"]) is not int or value["schema_version"] != SCHEMA_VERSION:
        raise ValueError("unsupported literature schema_version")
    _text(value["source_commit"], "source_commit", pattern=re.compile(r"[a-f0-9]{40}"))
    parts = _text(value["source_repository"], "source_repository", length=256, pattern=re.compile(
        r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")).split("/")
    if any(part in (".", "..") for part in parts[-2:]):
        raise ValueError("invalid source_repository")
    _text(value["dependency_lock_sha256"], "dependency_lock_sha256", pattern=DIGEST)
    _date(value["source_date"], "source_date")
    _text(value["lean_toolchain"], "lean_toolchain", length=256)
    _text(value["scope"], "scope")


def _https(value):
    url = _text(value, "evidence URL", length=2048)
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+/[^\s\\]*", url):
        raise ValueError("invalid evidence URL")
    return url


def _versioned(rows, label):
    versions = {}
    for row in rows:
        version = _text(row["version"], "arXiv version", pattern=VERSION)
        if version in versions:
            raise ValueError(f"duplicate {label} version")
        versions[version] = row
    return dict(sorted(versions.items(), key=lambda item: int(item[0][1:])))


def _normalize_sources(paper):
    for row in _list(paper["sources"], "arXiv sources"):
        _object(row, {"version", "url", "sha256"}, "arXiv source")
    versions = _versioned(paper["sources"], "arXiv source")
    for version, row in versions.items():
        if row["url"] != f"https://arxiv.org/pdf/{paper['arxiv_id']}{version}":
            raise ValueError("source URL must identify the exact arXiv version")
        _text(row["sha256"], "arXiv PDF digest", pattern=DIGEST)
    paper["sources"] = list(versions.values())
    return versions


def _coverage(value):
    if _text(value, "coverage", length=32) not in COVERAGE:
        raise ValueError("invalid coverage")


def _normalize_interface(row):
    _object(row, {"fqn", "module", "path", "line", "source_hash", "source_signature", "variable_context",
                  "type", "coverage", "machine_scope", "assumptions", "proof_audit", "semantic_review",
                  "concepts", "oracle", "resource_fields", "success_event", "probability", "consumers"},
            "Lean interface")
    for key in ("fqn", "module"):
        name_parts(_text(row[key], key, length=512))
    _text(row["path"], "Lean source path", length=512, pattern=re.compile(r"(?:[\w.-]+/)*[\w.-]+\.lean"))
    if any(part in (".", "..") for part in row["path"].split("/")):
        raise ValueError("Lean source path must stay in the source repository")
    if type(row["line"]) is not int or not 1 <= row["line"] <= 2**31 - 1:
        raise ValueError("invalid Lean source line")
    _text(row["source_hash"], "Lean source hash", pattern=DIGEST)
    _text(row["source_signature"], "Lean source signature", length=16384)
    _text(row["machine_scope"], "machine scope")
    _coverage(row["coverage"])
    if row["type"] is not None or any(row[key] != "not_attested" for key in ("proof_audit", "semantic_review")):
        raise ValueError("literature v1 only supports source signatures and unattested interfaces")
    for key in ("assumptions", "concepts", "oracle", "resource_fields", "consumers"):
        row[key] = _texts(row[key], key)
    for url in row["consumers"]:
        _https(url)
    row["variable_context"] = _texts(row["variable_context"], "variable context", ordered=True)
    for key in ("success_event", "probability"):
        if row[key] is not None:
            _text(row[key], key)


def _normalize_claim(row, versions, interfaces):
    _object(row, {"id", "version", "locators", "summary", "coverage", "interfaces"}, "claim")
    version = _text(row["version"], "claim version", pattern=VERSION)
    row["interfaces"] = _texts(row["interfaces"], "claim interfaces", length=512)
    if version not in versions or set(row["interfaces"]) - interfaces:
        raise ValueError("claim must reference an indexed arXiv version and declared interfaces")
    row["locators"] = _texts(row["locators"], "claim locators", minimum=1)
    _text(row["summary"], "claim summary")
    _coverage(row["coverage"])


def _normalize_erratum(row, versions, interfaces):
    _object(row, {"id", "kind", "affected", "fixed_in", "summary", "evidence",
                  "correction_fqn", "checked_on", "supersedes"}, "erratum")
    _text(row["kind"], "erratum kind")
    _text(row["summary"], "erratum summary")
    location_versions = {}
    for field in ("affected", "fixed_in"):
        for location in _list(row[field], field, minimum=int(field == "affected")):
            _object(location, {"version", "locators"}, "erratum location")
            location["locators"] = _texts(location["locators"], "erratum locators", minimum=1)
        location_versions[field] = _versioned(row[field], field)
        row[field] = list(location_versions[field].values())
    affected, fixed = location_versions["affected"], location_versions["fixed_in"]
    if (affected.keys() | fixed.keys()) - versions.keys() or (
            fixed and int(next(reversed(affected))[1:]) >= int(next(iter(fixed))[1:])):
        raise ValueError("erratum repairs must come after affected versions in the indexed texts")
    if row["correction_fqn"] is not None and _text(row["correction_fqn"], "correction FQN") not in interfaces:
        raise ValueError("erratum correction must reference a declared interface")
    for evidence in _list(row["evidence"], "erratum evidence", minimum=1):
        _object(evidence, {"kind", "summary", "url"}, "erratum evidence")
        if _text(evidence["kind"], "evidence kind") not in {"counterexample", "repair", "public_revision"}:
            raise ValueError("invalid erratum evidence kind")
        _text(evidence["summary"], "evidence summary")
        _https(evidence["url"])
    row["evidence"].sort(key=canonical_json)
    row["supersedes"] = _texts(row["supersedes"], "superseded IDs", pattern=KEY)
    _date(row["checked_on"], "erratum checked_on")


def _normalize(papers):
    identities = {}
    record_ids = set()
    for paper in _list(papers, "papers", maximum=MAX_PAPERS):
        _object(paper, {"paper_id", "arxiv_id", "dois", "aliases", "title", "sources", "claims",
                        "interfaces", "errata"}, "paper")
        _text(paper["paper_id"], "paper ID", pattern=KEY, length=256)
        arxiv_id = _text(paper["arxiv_id"], "arXiv ID", pattern=ARXIV, length=256)
        if ARXIV.fullmatch(arxiv_id)["version"]:
            raise ValueError("paper arXiv ID must be unversioned")
        _text(paper["title"], "title")
        paper["aliases"] = _texts(paper["aliases"], "aliases", pattern=KEY, length=256)
        paper["dois"] = _texts(paper["dois"], "DOIs", pattern=DOI, length=256)
        for identifier in [f"arxiv:{arxiv_id}", paper["paper_id"], *paper["aliases"],
                           *("doi:" + doi for doi in paper["dois"])]:
            key, version, kind = parse_identifier(identifier)
            if version or kind == "arxiv" and key != f"arxiv:{arxiv_id}":
                raise ValueError("paper identifiers must refer to their own unversioned arXiv work")
            other = identities.setdefault(key, paper)
            if other is not paper:
                raise ValueError("identifier maps to multiple papers")
        versions = _normalize_sources(paper)
        interfaces = set()
        for row in _list(paper["interfaces"], "Lean interfaces"):
            _normalize_interface(row)
            if row["fqn"] in interfaces:
                raise ValueError("duplicate Lean interface")
            interfaces.add(row["fqn"])
        for field, normalize in (("claims", _normalize_claim), ("errata", _normalize_erratum)):
            for row in _list(paper[field], field):
                normalize(row, versions, interfaces)
                record_id = _text(row["id"], "record ID", pattern=KEY, length=256)
                if record_id in record_ids:
                    raise ValueError("duplicate claim or erratum ID")
                record_ids.add(record_id)
            paper[field].sort(key=lambda row: row["id"])
        paper["interfaces"].sort(key=lambda row: row["fqn"])
    return sorted(papers, key=lambda paper: paper["arxiv_id"]), identities


def source_link(manifest, interface):
    path = quote(interface["path"], safe="/")
    return f"{manifest['source_repository']}/blob/{manifest['source_commit']}/{path}#L{interface['line']}"


def _bounded_read(path: Path, limit: int) -> bytes:
    original = path.lstat()
    if not stat.S_ISREG(original.st_mode) or getattr(original, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"{path.name} must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        current = os.fstat(handle.fileno())
        if not stat.S_ISREG(current.st_mode) or not os.path.samestat(original, current):
            raise ValueError(f"{path.name} changed before reading")
        content = handle.read(limit + 1)
    if len(content) > limit:
        raise ValueError(f"{path.name} exceeds the {limit}-byte limit")
    return content


def _directory(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("snapshot path must be a directory")


def _index_bytes(papers) -> bytes:
    lines = [canonical_json(paper) for paper in papers]
    if any(len(line) > MAX_RECORD_BYTES for line in lines) or sum(map(len, lines)) > MAX_INDEX_BYTES:
        raise ValueError("literature index exceeds its record or size limit")
    return b"".join(lines)


def _pin(value, label):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise QueryInputError(f"{label} must be 64 lowercase hexadecimal characters")


def export_snapshot(source: Path, output: Path, *, curation_sha256: str) -> dict:
    """Verify the approved curation bytes and exclusively install both artifacts."""
    _pin(curation_sha256, "curation SHA-256")
    try:
        content = _bounded_read(source, MAX_CURATION_BYTES)
        if digest(content) != curation_sha256:
            raise ValueError("curation bytes differ from the trusted SHA-256")
        data = read_json(content)
        _object(data, SOURCE_FIELDS | {"papers"}, "curation")
        _validate_header(data)
        papers, _ = _normalize(data["papers"])
        index = _index_bytes(papers)
        manifest = {key: data[key] for key in SOURCE_FIELDS}
        manifest.update(generator_version=GENERATOR_VERSION, record_count=len(papers), sha256=digest(index))
        manifest["snapshot_id"] = digest(canonical_json(manifest))
        manifest_bytes = canonical_json(manifest)
        if len(manifest_bytes) > MAX_MANIFEST_BYTES:
            raise ValueError("literature manifest exceeds its size limit")
    except (OSError, ValueError, RecursionError) as error:
        raise QueryInputError(f"cannot export literature curation: {error}") from error

    def existing():
        try:
            _directory(output)
            if (_bounded_read(output / MANIFEST_NAME, MAX_MANIFEST_BYTES) == manifest_bytes
                    and _bounded_read(output / INDEX_NAME, MAX_INDEX_BYTES) == index):
                return manifest
        except (OSError, ValueError):
            pass
        raise SnapshotConflict(f"snapshot destination already exists with different content: {output}")

    try:
        output.lstat()
    except FileNotFoundError:
        pass
    else:
        return existing()
    with TemporaryDirectory(prefix=".qatlib-literature-", dir=output.parent) as temporary:
        staged = Path(temporary) / "snapshot"
        staged.mkdir(mode=0o700)
        for name, data in ((INDEX_NAME, index), (MANIFEST_NAME, manifest_bytes)):
            with (staged / name).open("xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        try:
            install_directory(staged, output)
        except FileExistsError:
            return existing()
    return manifest


@dataclass(frozen=True)
class Snapshot:
    _manifest: dict
    _papers: list[dict]
    _identities: dict[str, dict]


def load_snapshot(directory: Path, *, snapshot_id: str) -> Snapshot:
    """Read a bounded local snapshot and verify it against an independent pin."""
    _pin(snapshot_id, "snapshot ID")
    try:
        _directory(directory)
        manifest_bytes = _bounded_read(directory / MANIFEST_NAME, MAX_MANIFEST_BYTES)
        manifest = read_json(manifest_bytes)
        _object(manifest, MANIFEST_FIELDS, "manifest")
        if manifest_bytes != canonical_json(manifest):
            raise ValueError("manifest is not canonical JSON")
        identity = {key: value for key, value in manifest.items() if key != "snapshot_id"}
        if manifest["snapshot_id"] != digest(canonical_json(identity)) or manifest["snapshot_id"] != snapshot_id:
            raise ValueError("manifest identity differs from the trusted snapshot ID")
        _validate_header(manifest)
        if manifest["generator_version"] != GENERATOR_VERSION:
            raise ValueError("unsupported literature generator_version")
        count = manifest["record_count"]
        if type(count) is not int or not 0 <= count <= MAX_PAPERS:
            raise ValueError("invalid manifest record_count")
        index = _bounded_read(directory / INDEX_NAME, MAX_INDEX_BYTES)
        if manifest["sha256"] != digest(index):
            raise ValueError("index does not match its manifest digest")
        if index.count(b"\n") != count or (index and not index.endswith(b"\n")):
            raise ValueError("index record count or line endings differ from manifest")
        lines = index.split(b"\n")[:-1]
        if any(len(line) >= MAX_RECORD_BYTES for line in lines):
            raise ValueError("index record exceeds its size limit")
        papers, identities = _normalize([read_json(line) for line in lines])
        if len(papers) != count or _index_bytes(papers) != index:
            raise ValueError("index is not canonical JSONL")
        return Snapshot(manifest, papers, identities)
    except (OSError, ValueError, RecursionError) as error:
        raise SnapshotUnavailable(f"literature snapshot unavailable: {error}") from error
