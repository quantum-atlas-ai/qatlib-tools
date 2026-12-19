"""Preheat and restore content-verified doc-gen4 snapshots."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import gzip
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import tomllib
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener
from uuid import uuid4

from qatlib.env import supervisor
from qatlib.env.file_lock import locked_file
from qatlib.env.workspace import atomic_json
from qatlib.locations import qatlib_home
from qatlib.project.git import redirected_directory
from qatlib.project.http import NoRedirect


RECEIPT = ".qatlib-snapshot.json"
MAX_MANIFEST = 1024 * 1024
MAX_ARCHIVE = 2 * 1024**3
MAX_OUTPUT = 8 * 1024**3
CHUNK = 1024 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}")
PUBLIC_PATH = re.compile(rb"/(?:home|mnt|users|var/lib|private/var/folders)/|[a-z]:[\\/](?:users|documents and settings)[\\/]", re.I)
WINDOWS_DEVICE = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³])", re.I)


class SnapshotError(ValueError):
    def __init__(self, category, detail):
        super().__init__(detail)
        self.category = category


def _path(value):
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value:
        raise ValueError("unsafe snapshot path")
    parts = value.rstrip("/").split("/")
    if any(not part or part in {".", ".."} or part.endswith((".", " "))
           or re.search(r'[:<>?"|*\x00-\x1f]', part)
           or WINDOWS_DEVICE.fullmatch(part.split(".", 1)[0].rstrip(" "))
           for part in parts):
        raise ValueError("unsafe snapshot path")
    return PurePosixPath(*parts)


def _source(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in
                                         {"127.0.0.1", "::1", "localhost"})
            or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment):
        raise SnapshotError("snapshot_source", "specify a trusted HTTPS snapshot source without credentials or parameters")
    return url.rstrip("/")


def _fetch(url, *, optional=False):
    try:
        return build_opener(NoRedirect()).open(url, timeout=30)
    except HTTPError as error:
        code = error.code
        error.close()
        if code == 404 and optional:
            return None
        category = "snapshot_auth" if code in {401, 403} else "snapshot_incomplete" if code == 404 else "snapshot_transport"
        raise SnapshotError(category, f"snapshot source returned HTTP {code}") from None
    except (OSError, URLError):
        raise SnapshotError("snapshot_transport", "could not read the snapshot source") from None


def _manifest(path, source, snapshot, *, version=1):
    if path is not None:
        if not path.exists():
            return None
        stream = path.open("rb")
    else:
        stream = _fetch(f"{source}/{quote(snapshot)}/manifest.json", optional=True)
        if stream is None:
            return None
    try:
        with stream:
            data = _read_manifest(stream, snapshot, version)
        return data, _path(data["archive"])
    except (ValueError, HTTPException) as error:
        raise SnapshotError("snapshot_corrupt", f"invalid snapshot manifest: {error}") from error


def _read_manifest(stream, snapshot, version):
    content = stream.read(MAX_MANIFEST + 1)
    if len(content) > MAX_MANIFEST:
        raise ValueError("manifest exceeds size limit")
    data = json.loads(content)
    if (not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != version
            or data.get("kind") not in ("html", "analysis") or not _sha256(data.get("sha256"))
            or (version == 1 and data.get("snapshot") != snapshot)):
        raise ValueError("expected matching snapshot, schema, kind and SHA-256")
    archive = _path(data.get("archive"))
    if not archive.name.endswith((".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")):
        raise ValueError("unsupported archive format")
    if version == 2:
        alias = data.get("snapshot")
        if (data["archive"] != _object_key(data["sha256"])
                or not all(_sha256(data.get(key)) for key in ("fingerprint", "compatible"))
                or alias not in (data["fingerprint"], _latest_id(data))):
            raise ValueError("invalid content-addressed snapshot metadata")
    return data


def _sha256(value):
    return isinstance(value, str) and SHA256.fullmatch(value) is not None


def _archive_file(path):
    """Use Win32 extended-length paths for the two SHA-256 components on disk."""
    if os.name != "nt":
        return path
    absolute = path.absolute()
    value = str(absolute)
    if value.startswith("\\\\?\\") or len(value.encode("utf-16-le")) < 480:
        return path
    if not absolute.is_absolute() or ".." in absolute.parts or value.startswith("\\\\.\\"):
        raise SnapshotError("snapshot_target", "invalid long archive path")
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def _object_key(digest):
    return f"objects/sha256/{digest}.tar.gz"


def _checked_digest(stream, limit=MAX_ARCHIVE, out=None):
    total = 0
    actual = hashlib.sha256()
    for chunk in iter(lambda: stream.read(CHUNK), b""):
        total += len(chunk)
        if total > limit:
            raise SnapshotError("snapshot_corrupt", "snapshot archive exceeds size limit")
        actual.update(chunk)
        if out is not None:
            out.write(chunk)
    return actual.hexdigest()


def _download(archive, destination, *, digest, source, manifest, addressed):
    if source:
        url = f"{source}/{quote(archive.as_posix(), safe='/')}"
        stream = _fetch(f"{url}?sha256={digest}" if addressed else url)
    else:
        base = manifest.resolve().parent
        path = base.joinpath(*archive.parts)
        if not path.resolve().is_relative_to(base):
            raise SnapshotError("snapshot_corrupt", "archive escapes its manifest directory")
        path = _archive_file(path)
        if not path.is_file():
            raise SnapshotError("snapshot_incomplete", "archive identified by the manifest is missing")
        stream = path.open("rb")
    try:
        with stream, destination.open("xb") as out:
            actual = _checked_digest(stream, out=out)
    except HTTPException:
        raise SnapshotError("snapshot_transport", "snapshot archive transfer was interrupted") from None
    if actual != digest:
        raise SnapshotError("snapshot_corrupt", "snapshot archive SHA-256 mismatch")


def _unpack(archive, target):
    entries, files = {}, set()
    total = 0
    with tarfile.open(archive, "r:*") as bundle:
        for entry in bundle:
            if entry.name.rstrip("/") in {"", "."} and entry.isdir() and not entry.name.startswith("/"):
                continue
            name = entry.name.removeprefix("./")
            path = _path(name)
            if path.parts[0].casefold() == RECEIPT or not (entry.isdir() or entry.isreg()) or entry.issparse():
                raise ValueError("unsupported snapshot archive member")
            for parent in (*reversed(path.parents), path):
                if parent == PurePosixPath("."):
                    continue
                key = unicodedata.normalize("NFC", parent.as_posix()).casefold()
                previous = entries.setdefault(key, parent)
                if previous != parent:
                    raise ValueError("colliding snapshot archive paths")
            output = target.joinpath(*path.parts)
            if len(entries) > 1_000_000:
                raise ValueError("snapshot extraction exceeds entry limit")
            if entry.isdir():
                output.mkdir(parents=True, exist_ok=True)
                continue
            total += entry.size
            if total > MAX_OUTPUT:
                raise ValueError("snapshot extraction exceeds size limit")
            output.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(entry) as stream, output.open("xb") as out:
                shutil.copyfileobj(stream, out, 1024 * 1024)
            files.add(path)
    if not files:
        raise ValueError("snapshot archive is empty")


def restore(snapshot: str, target: Path, *, source=None, manifest=None, dry_run=False,
            identity=None, kind=None, latest=False) -> dict:
    """Trust an explicit local manifest or HTTPS origin and verify the archive SHA."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", snapshot):
        raise ValueError("invalid snapshot ID")
    if source is not None:
        source = _source(source)
    if source is None and manifest is None:
        raise ValueError("provide a trusted --manifest or --source")
    version = 2 if identity is not None else 1
    metadata = _manifest(manifest, source, snapshot, version=version)
    if metadata is None:
        return {"status": "miss", "snapshot": snapshot}
    data, archive = metadata
    if identity is not None and not _matches(data, identity, kind, latest):
        return {"status": "miss", "snapshot": snapshot, "reason": "identity_mismatch"}
    return _restore_archive(data, archive, target, source=source, manifest=manifest, dry_run=dry_run)


def _matches(data, identity, kind, latest):
    return (data["kind"] == kind and data["compatible"] == identity["compatible"]
            and data["snapshot"] == (_latest_id(identity) if latest else identity["fingerprint"])
            and (latest or data["fingerprint"] == identity["fingerprint"]))


def _restore_archive(data, archive, target, *, source, manifest=None, dry_run=False):
    expected = {key: data[key] for key in ("schema", "snapshot", "kind", "sha256")}
    if data["schema"] == 2:
        expected.update(fingerprint=data["fingerprint"], compatible=data["compatible"],
                        match="compatible" if data["snapshot"].startswith("latest-") else "exact")
    target = Path(os.path.abspath(target.expanduser()))
    _check_path(target)
    if dry_run:
        if target.exists():
            raise SnapshotError("snapshot_target", "snapshot destination is already occupied")
        return {"status": "planned", **expected, "target": str(target)}
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = target.parent / (".qatlib-docs-" + hashlib.sha256(os.fsencode(target)).hexdigest()[:24] + ".lock")
    if redirected_directory(lock):
        raise SnapshotError("snapshot_target", "snapshot lock path is redirected")
    with locked_file(lock):
        if target.exists() or redirected_directory(target):
            raise SnapshotError("snapshot_target", "snapshot destination is already occupied")
        with tempfile.TemporaryDirectory(prefix=".qatlib-docs-", dir=target.parent) as temporary:
            stage = Path(temporary)
            downloaded = stage / "snapshot.tar"
            if data["schema"] == 1 and source is not None:
                source = f"{source}/{quote(data['snapshot'])}"
            _download(archive, downloaded, digest=data["sha256"], source=source, manifest=manifest,
                      addressed=data["schema"] == 2)
            extracted = stage / "content"
            extracted.mkdir()
            try:
                _unpack(downloaded, extracted)
                if data["schema"] == 2 and data["kind"] == "analysis":
                    _validate_analysis(extracted, normalize=False)
            except (OSError, tarfile.TarError, ValueError, EOFError) as error:
                raise SnapshotError("snapshot_corrupt", f"invalid snapshot archive: {error}") from error
            atomic_json(extracted / RECEIPT, expected)
            extracted.rename(target)
    return {"status": "restored", **expected, "target": str(target)}


def _check_path(path):
    if any(redirected_directory(parent) for parent in (path, *path.parents)):
        raise SnapshotError("snapshot_target", "snapshot path traverses a redirected directory")


@dataclass(frozen=True)
class DocsSpec:
    namespace: str
    kind: str
    format: str
    inputs: tuple[str, ...]
    locks: tuple[str, ...]
    command: tuple[str, ...]
    forbidden: tuple[str, ...]

    @property
    def prefix(self):
        return f"docs/{self.namespace}/v2/{self.kind}"

    def source(self, base):
        return f"{_source(base)}/{self.prefix}"


def _strings(data, name, *, required=False):
    values = data.get(name, [])
    if (not isinstance(values, list) or (required and not values)
            or not all(isinstance(value, str) and value.strip() and "\0" not in value
                       and len(value.encode()) <= 4096 for value in values)):
        raise ValueError(f"docs configuration requires a valid {name} array")
    return tuple(values)


def load_spec(path):
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    namespace = data.get("namespace")
    if not isinstance(namespace, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9_-]{0,62}(?:/[a-z0-9][a-z0-9_-]{0,62})*", namespace):
        raise ValueError("docs configuration requires a lowercase path namespace")
    kind = data.get("kind")
    if kind not in ("analysis", "html"):
        raise ValueError("docs kind must be analysis or html")
    format_version = data.get("format")
    if not isinstance(format_version, str) or not format_version.strip():
        raise ValueError("docs configuration requires a format version")
    if data.keys() - {"namespace", "kind", "format", "inputs", "locks", "command", "forbidden"}:
        raise ValueError("unsupported docs configuration fields")
    inputs = _strings(data, "inputs", required=True)
    locks = _strings(data, "locks")
    for name in (*inputs, *locks):
        _path(name)
    return DocsSpec(namespace, kind, format_version, inputs, locks,
                    _strings(data, "command"), _strings(data, "forbidden"))


def _files(root, names):
    """Yield regular files and directories without allowing link traversal."""
    def visit(path):
        if redirected_directory(path):
            raise SnapshotError("snapshot_target", "snapshot tree contains a redirected path")
        if path.is_dir():
            yield path
            for child in sorted(path.iterdir()):
                yield from visit(child)
        elif path.is_file():
            yield path
        else:
            raise ValueError(f"missing or non-regular docs input: {path.relative_to(root)}")

    for name in sorted(set(names)):
        path = root / name
        _check_path(path.parent)
        yield from visit(path)


def _fingerprint(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=True, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def identity(project, spec):
    locks = sorted({"lean-toolchain", "lake-manifest.json", *spec.locks})
    lock_bytes = {}
    for name in locks:
        path = project / name
        _check_path(path)
        lock_bytes[name] = path.read_bytes()
    for name, content in lock_bytes.items():
        if PurePosixPath(name).name == "lean-toolchain" and not re.fullmatch(
                rb"(?:leanprover/lean4(?:-nightly)?:)?(?:v\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?|nightly-\d{4}-\d{2}-\d{2})",
                content.strip()):
            raise ValueError("documentation snapshots require an exact Lean version")
        if PurePosixPath(name).name == "lake-manifest.json":
            lock = json.loads(content)
            packages = lock.get("packages") if isinstance(lock, dict) else None
            if not isinstance(packages, list) or any(
                    not isinstance(pkg, dict)
                    or pkg.get("type") not in ("git", "path")
                    or (pkg["type"] == "git" and not re.fullmatch(
                        r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", str(pkg.get("rev"))))
                    for pkg in packages):
                raise ValueError("documentation snapshots require a locked Lake manifest")
    compatible = _fingerprint({"schema": 2, "format": spec.format, "namespace": spec.namespace,
                               "kind": spec.kind, "locks": {name: hashlib.sha256(raw).hexdigest()
                                                            for name, raw in lock_bytes.items()}})
    roots = [name for name in ("lakefile.lean", "lakefile.toml") if (project / name).exists()]
    source = {}
    for path in _files(project, (*spec.inputs, *roots)):
        if not path.is_file():
            continue
        name = path.relative_to(project).as_posix()
        if name not in source:
            with path.open("rb") as stream:
                source[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    exact = _fingerprint({"compatible": compatible, "inputs": source,
                          "command": spec.command, "forbidden": sorted(set(spec.forbidden))})
    return {"fingerprint": exact, "compatible": compatible}


def restore_configured(project, spec, target, *, base, manifest=None, dry_run=False, latest=False):
    if latest and spec.kind != "analysis":
        raise ValueError("only analysis snapshots have a compatible baseline")
    ids = identity(project, spec)
    snapshot = _latest_id(ids) if latest else ids["fingerprint"]
    return restore(snapshot, target, source=spec.source(base) if base else None,
                   manifest=manifest, dry_run=dry_run, identity=ids, kind=spec.kind, latest=latest)


def _latest_id(ids):
    return "latest-" + ids["compatible"]


def _validate_analysis(root, *, normalize):
    db, markers = root / "api-docs.db", root / "doc-data"
    if (not db.is_file() or not markers.is_dir() or not any(markers.iterdir())
            or {path.name for path in root.iterdir()} - {db.name, markers.name}):
        raise ValueError("analysis requires a checkpointed api-docs.db and doc-data markers")
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
            if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("analysis database failed quick_check")
            columns = [(row[1], row[2].upper(), row[3], row[4], row[5])
                       for row in connection.execute("PRAGMA table_info(modules)")]
            if columns != [("name", "TEXT", 0, None, 1), ("source_url", "TEXT", 0, None, 0)]:
                raise ValueError("unsupported doc-gen4 modules schema")
            for name, in connection.execute("SELECT name FROM sqlite_schema WHERE type = 'table'"):
                quoted = '"' + name.replace('"', '""') + '"'
                for foreign in connection.execute(f"PRAGMA foreign_key_list({quoted})"):
                    if foreign[6].upper() != "CASCADE":
                        raise ValueError("doc-gen4 module dependencies require cascading deletes")
            if connection.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("analysis database contains invalid foreign keys")
    except sqlite3.Error as error:
        raise ValueError("could not read analysis database") from error
    for marker in markers.rglob("*.trace"):
        with marker.open("rb") as stream:
            raw = stream.read(MAX_MANIFEST + 1)
        if len(raw) > MAX_MANIFEST:
            raise ValueError("analysis trace exceeds size limit")
        data = json.loads(raw)
        if (not isinstance(data, dict) or data.get("schemaVersion") != "2025-09-10"
                or not re.fullmatch(r"[0-9a-fA-F]{16}", str(data.get("depHash")))):
            raise ValueError("unsupported Lake analysis trace format")
        if normalize:
            atomic_json(marker, {key: data[key] for key in ("schemaVersion", "depHash")})
        elif set(data) != {"schemaVersion", "depHash"}:
            raise ValueError("analysis trace contains nonportable fields")


class PublicContent:
    """Scan the bytes actually sent to tar, including tokens split across reads."""

    def __init__(self, stream, forbidden, overlap_size):
        self.stream = stream
        self.forbidden = forbidden
        self.overlap = b""
        self.overlap_size = overlap_size

    def read(self, size):
        chunk = self.stream.read(size)
        text = self.overlap + chunk
        if self.forbidden.search(text):
            raise SnapshotError("snapshot_hygiene", "artifact contains a private URL or machine path")
        self.overlap = text[-self.overlap_size:]
        return chunk


def _pack(root, archive, project, spec):
    _check_path(root)
    paths = list(_files(root, [path.name for path in root.iterdir()]))
    if not any(path.is_file() for path in paths):
        raise SnapshotError("snapshot_corrupt", "builder produced an empty snapshot")
    if spec.kind == "analysis":
        _validate_analysis(root, normalize=True)
    tokens = [os.fsencode(token) for token in (*spec.forbidden, str(project), str(root))]
    patterns = [PUBLIC_PATH.pattern, *(re.escape(token) for token in tokens)]
    forbidden = re.compile(b"|".join(patterns), re.I)
    overlap_size = max(64, *(len(token) for token in tokens))
    names, output_size = set(), 0
    with archive.open("xb") as stream, gzip.GzipFile(
            filename="", mode="wb", fileobj=stream, compresslevel=1, mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w|") as bundle:
            for path in sorted(paths, key=lambda path: path.relative_to(root).as_posix()):
                name = path.relative_to(root).as_posix()
                key = unicodedata.normalize("NFC", name).casefold()
                if _path(name).parts[0].casefold() == RECEIPT or key in names:
                    raise ValueError("colliding or reserved snapshot path")
                names.add(key)
                if forbidden.search(os.fsencode(name)):
                    raise SnapshotError("snapshot_hygiene", "artifact path contains a private name")
                entry = bundle.gettarinfo(str(path), arcname=name)
                entry.mtime = entry.uid = entry.gid = 0
                entry.uname = entry.gname = ""
                entry.mode = 0o755 if entry.isdir() else 0o644
                if entry.isdir():
                    bundle.addfile(entry)
                elif entry.isreg() and path.stat().st_nlink == 1:
                    output_size += entry.size
                    if output_size > MAX_OUTPUT:
                        raise ValueError("snapshot output exceeds size limit")
                    with path.open("rb") as content:
                        bundle.addfile(entry, PublicContent(content, forbidden, overlap_size))
                else:
                    raise ValueError("unsupported snapshot member")


class R2Publisher:
    """Signed requests to an explicit R2 S3 target, without redirects."""

    def __init__(self, endpoint, bucket, prefix, key):
        endpoint = _source(endpoint)
        if urlsplit(endpoint).scheme != "https" or urlsplit(endpoint).path:
            raise ValueError("docs publication requires an HTTPS R2 account endpoint")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket):
            raise ValueError("docs publication requires a valid R2 bucket")
        self.base = f"{endpoint}/{bucket}/{prefix}"
        self.access, self.secret = key.split(":", 1)

    def _request(self, method, path, body=b"", *, content_type=None, sha=None, headers=None):
        from qatlib.env.r2_cache import sigv4_headers

        url = f"{self.base}/{path}"
        signed = sigv4_headers(method, url, body if isinstance(body, bytes) else b"",
                               content_type, self.access, self.secret,
                               payload_sha256=sha, extra_headers=headers)
        if method == "PUT":
            signed["Content-Length"] = str(len(body) if isinstance(body, bytes)
                                           else os.fstat(body.fileno()).st_size)
        request = Request(url, method=method, data=body if method == "PUT" else None, headers=signed)
        try:
            return build_opener(NoRedirect()).open(request, timeout=60)
        except HTTPError as error:
            status = error.code
            error.close()
            if (method == "GET" and status == 404) or (method == "PUT" and status == 412):
                return None
            category = "snapshot_auth" if status in (401, 403) else "snapshot_transport"
            raise SnapshotError(category, f"R2 {method} returned HTTP {status}") from None
        except (OSError, HTTPException):
            raise SnapshotError("snapshot_transport", f"R2 {method} failed") from None

    def manifest(self, snapshot):
        response = self._request("GET", f"{snapshot}/manifest.json")
        if response is None:
            return None, None
        try:
            with response:
                return _read_manifest(response, snapshot, 2), response.headers.get("ETag")
        except (ValueError, HTTPException):
            raise SnapshotError("snapshot_corrupt", "invalid R2 snapshot manifest") from None

    def put(self, path, body, *, content_type, sha=None, etag=None, cache_control):
        headers = {"cache-control": cache_control}
        headers.update({"if-match": etag} if etag else {"if-none-match": "*"})
        response = self._request("PUT", path, body, content_type=content_type, sha=sha, headers=headers)
        if response is None:
            return False
        with response:
            return True


def _verify_public_object(source, key, digest):
    try:
        with _fetch(f"{source}/{key}?sha256={digest}") as stream:
            if _checked_digest(stream) == digest:
                return
    except HTTPException:
        raise SnapshotError("snapshot_transport", "snapshot read-back was interrupted") from None
    raise SnapshotError("snapshot_corrupt", "public snapshot read-back SHA-256 mismatch")


def _publisher(project, spec, env, bucket, credential_scope):
    from qatlib.env import r2_cache

    if not credential_scope or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", credential_scope):
        raise ValueError("docs publication requires --credential-scope")
    variables = r2_cache.credential_variables(credential_scope, env, project=project)
    key_env = {**env, "QATLIB_CACHE_KEY_VARIABLES": json.dumps({credential_scope: list(variables)})}
    key = r2_cache.resolve_write_key(credential_scope, env=key_env)
    if not key:
        raise SnapshotError("snapshot_auth", "docs publication requires an R2 write credential")
    return R2Publisher(r2_cache.cache_endpoint(env), bucket or "", spec.prefix, key)


def _preflight(publisher, source):
    # A signed GET or HEAD can succeed for an R2 read-only token. Write a
    # disposable marker to prove PUT permission and validate the public mapping.
    body = uuid4().hex.encode()
    key = f"_preflight/{body.decode()}"
    if not publisher.put(key, body, content_type="application/octet-stream", cache_control="no-store"):
        raise SnapshotError("snapshot_conflict", "preflight marker already exists")
    _verify_public_object(source, key, hashlib.sha256(body).hexdigest())


def _read_existing(publisher, snapshot, ids, kind, *, latest=False):
    data, etag = publisher.manifest(snapshot)
    if data is not None and not _matches(data, ids, kind, latest):
        raise SnapshotError("snapshot_corrupt", "R2 snapshot identity differs from its key")
    return data, etag


def _build_candidate(project, spec, ids, env, slot, source, baseline):
    if not spec.command:
        raise ValueError("preheating requires a configured build command")
    with tempfile.TemporaryDirectory(prefix=".qatlib-docs-", dir=slot.parent) as temporary:
        stage = Path(temporary)
        restored = stage / "baseline"
        if baseline is not None:
            _restore_archive(baseline, _path(baseline["archive"]), restored, source=source)
        output = stage / "output"
        output.mkdir()
        child = {name: value for name, value in env.items()
                 if not re.fullmatch(r"LAKE_(?:[A-Z0-9_]+_)?CACHE_KEY|QATLIB_R2_.*|"
                                    r"AWS_.*|CLOUDFLARE_.*|CF_API_.*", name, re.I)}
        child.update(QATLIB_DOCS_OUTPUT=str(output),
                     QATLIB_DOCS_BASELINE=str(restored) if baseline is not None else "",
                     QATLIB_DOCS_FINGERPRINT=ids["fingerprint"])
        if supervisor.run(spec.command, cwd=project, env=child,
                          stdin=subprocess.DEVNULL, stdout=2).returncode:
            raise SnapshotError("snapshot_build", "documentation builder failed")
        if identity(project, spec) != ids:
            raise SnapshotError("snapshot_conflict", "documentation inputs changed during the build")
        candidate = stage / "candidate"
        candidate.mkdir()
        archive = stage / "snapshot.tar.gz"
        _pack(output, archive, project, spec)
        with archive.open("rb") as stream:
            digest = _checked_digest(stream)
        object_key = _object_key(digest)
        path = _archive_file(candidate / object_key)
        path.parent.mkdir(parents=True)
        archive.rename(path)
        atomic_json(candidate / "manifest.json", {"schema": 2, "snapshot": ids["fingerprint"],
                    "kind": spec.kind, "archive": object_key, "sha256": digest, **ids})
        candidate.rename(slot)


def _put_manifest(publisher, data, *, etag=None):
    path = f"{data['snapshot']}/manifest.json"
    return publisher.put(path, json.dumps(data, sort_keys=True).encode(),
                         content_type="application/json", etag=etag, cache_control="no-store")


def preheat(project, spec, env, *, base=None, bucket=None, credential_scope=None,
            advance=None, cold=False, local_only=False, dry_run=False):
    """Build once, retain the local candidate, then publish exact and optional latest."""
    if advance is not None and (spec.kind != "analysis" or local_only
                                or (advance != "missing" and not _sha256(advance))):
        raise ValueError("--advance-latest requires analysis publication and a previous fingerprint or 'missing'")
    ids = identity(project, spec)
    snapshot, latest_id = ids["fingerprint"], _latest_id(ids)
    storage = qatlib_home(env) / spec.prefix
    slot = storage / snapshot
    source = spec.source(base) if base else None
    plan = {"snapshot": snapshot, "kind": spec.kind, **ids,
            "prefix": spec.prefix, "candidate": str(slot)}
    if dry_run:
        return {"status": "planned", **plan, "publication": not local_only,
                "advance_latest": advance, "source": source, "bucket": bucket}

    publisher = latest = etag = exact = None
    if not local_only:
        if not source or not bucket:
            raise ValueError("docs publication requires --source and --bucket")
        publisher = _publisher(project, spec, env, bucket, credential_scope)
        _preflight(publisher, source)
        exact, _ = _read_existing(publisher, snapshot, ids, spec.kind)
        if advance is not None or (not cold and exact is None and spec.kind == "analysis"):
            latest, etag = _read_existing(publisher, latest_id, ids, spec.kind, latest=True)
        previous = latest["fingerprint"] if latest else "missing"
        if advance is not None and previous not in (advance, snapshot):
            raise SnapshotError("snapshot_conflict", "latest differs from the expected baseline")
        if advance is not None and latest is not None and not etag:
            raise SnapshotError("snapshot_conflict", "latest has no ETag for a conditional update")
    elif source is not None and not cold and spec.kind == "analysis" and not slot.exists():
        metadata = _manifest(None, source, latest_id, version=2)
        if metadata is not None and _matches(metadata[0], ids, spec.kind, True):
            latest = metadata[0]

    if exact is None:
        lock = storage / (snapshot + ".lock")
        _check_path(lock)
        _check_path(slot)
        with locked_file(lock):
            if not slot.exists():
                _build_candidate(project, spec, ids, env, slot, source, None if cold else latest)
            manifest = slot / "manifest.json"
            _check_path(manifest)
            metadata = _manifest(manifest, None, snapshot, version=2)
            if metadata is None or not _matches(metadata[0], ids, spec.kind, False):
                raise SnapshotError("snapshot_corrupt", "invalid local preheat candidate")
            data, archive = metadata
            path = _archive_file(slot.joinpath(*archive.parts))
            _check_path(path)
            with path.open("rb") as stream:
                if _checked_digest(stream) != data["sha256"]:
                    raise SnapshotError("snapshot_corrupt", "candidate archive SHA-256 mismatch")
                if publisher is not None:
                    stream.seek(0)
                    publisher.put(data["archive"], stream, content_type="application/gzip",
                                  sha=data["sha256"], cache_control="public, max-age=31536000, immutable")
    else:
        data = exact

    if publisher is None:
        return {"status": "built", **plan, "sha256": data["sha256"],
                "manifest": str(slot / "manifest.json")}
    _verify_public_object(source, data["archive"], data["sha256"])
    if identity(project, spec) != ids:
        raise SnapshotError("snapshot_conflict", "documentation inputs changed before publication")
    if exact is None and not _put_manifest(publisher, data):
        current, _ = _read_existing(publisher, snapshot, ids, spec.kind)
        if current != data:
            raise SnapshotError("snapshot_conflict", "a different exact snapshot already exists")
    latest_changed = False
    if advance is not None and (latest is None or latest["fingerprint"] != snapshot
                                or latest["sha256"] != data["sha256"]):
        pointer = {**data, "snapshot": latest_id, "revision": uuid4().hex}
        if not _put_manifest(publisher, pointer, etag=etag):
            raise SnapshotError("snapshot_conflict", "latest changed during preheat")
        latest_changed = True
    return {"status": "hit" if exact is not None else "published", **plan,
            "sha256": data["sha256"], "latest_updated": latest_changed}
