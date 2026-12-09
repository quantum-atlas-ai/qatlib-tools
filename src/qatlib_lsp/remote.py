"""Submit exact Dev source groups to the authenticated remote Qatlib verifier.

This is a queue-based build/audit, not the local persistent LSP daemon. No
Lake compilation or credentials are executed locally by this client.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import uuid

from qatlib_search.lean_source import imports

DEFAULT_URL = "https://lean-lsp.qatlas.chenzhaoyun.com"
AUTH_HOST = "https://qatlas.chenzhaoyun.com"
PATH_RE = re.compile(r"(?:[A-Za-z][A-Za-z0-9_]*/)*[A-Za-z][A-Za-z0-9_]*\.lean")
SHA_RE = re.compile(r"[0-9a-f]{40}")
JOB_RE = re.compile(r"[a-f0-9]{32}")
MAX_BYTES = 1 << 20


class RemoteError(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RemoteError("verifier redirects are not accepted")


def normalize_url(url: str) -> str:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
        or parsed.query or parsed.fragment or parsed.path not in ("", "/")):
        raise RemoteError("expected an HTTPS verifier origin without credentials, query or path")
    return url.rstrip("/")


def pinned_public(project: Path) -> str:
    try:
        lock = json.loads((project / "lake-manifest.json").read_text())
        entries = [p for p in lock["packages"] if p["name"] == "Qatlib"]
        revision = entries[0]["rev"]
    except (OSError, KeyError, IndexError, ValueError, TypeError) as error:
        raise RemoteError("the project must lock the exact Public Qatlib revision") from error
    if len(entries) != 1 or not isinstance(revision,str) or not SHA_RE.fullmatch(revision):
        raise RemoteError("invalid or ambiguous Qatlib revision lock")
    return revision


def source_group(project: Path, files: list[str], namespace: str) -> dict[str, str]:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", namespace):
        raise RemoteError("unsupported local Lean namespace")
    project = project.resolve()
    queue = list(files)
    result: dict[str, str] = {}
    while queue:
        arg = queue.pop()
        path = Path(arg)
        if path.is_absolute() or ".." in path.parts:
            raise RemoteError("use repository-relative Lean paths")
        relative = path.as_posix()
        if not PATH_RE.fullmatch(relative) or not (
            relative.startswith(namespace + "/") or relative == namespace + ".lean"):
            raise RemoteError(f"source is outside the selected local Lean namespace: {relative}")
        if relative in result:
            continue
        resolved = project / relative
        if not resolved.resolve().is_relative_to(project) or resolved.is_symlink() or not resolved.is_file():
            raise RemoteError(f"missing or unsafe required source: {relative}")
        if resolved.stat().st_size > MAX_BYTES:
            raise RemoteError(f"source exceeds the verifier payload limit: {relative}")
        try:
            # Bytes are the actual development file, with no newline normalization.
            text = resolved.read_bytes().decode("utf-8")
            required = imports(text)
        except (OSError, UnicodeError, ValueError) as error:
            raise RemoteError(f"cannot read Lean import header: {relative}: {error}") from error
        result[relative] = text
        for module in required:
            if module == namespace or module.startswith(namespace + "."):
                queue.append(module.replace(".", "/") + ".lean")
        if len(encode_files(result)) > MAX_BYTES:
            raise RemoteError("local import closure exceeds the verifier's 1 MiB source limit")
    if not result:
        raise RemoteError("no Lean source files selected")
    return dict(sorted(result.items()))


def encode_files(files: dict[str, str]) -> bytes:
    return json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def credential(base: str, environ: dict[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    token = env.get("QATLIB_VERIFIER_PAT", "").strip()
    if not token:
        if base != DEFAULT_URL:
            raise RemoteError("an alternate verifier origin requires explicit QATLIB_VERIFIER_PAT")
        try:
            token = subprocess.check_output(
                ["qatlas", "auth", "token", "--server-url", AUTH_HOST],
                text=True, stderr=subprocess.DEVNULL, timeout=15).strip()
        except (OSError, subprocess.SubprocessError) as error:
            raise RemoteError("no verifier PAT available; use the existing QAtlas CLI login") from error
    if not re.fullmatch(r"qat_[A-Za-z0-9_-]{16,256}", token):
        raise RemoteError("invalid verifier PAT format")
    return token


class Client:
    def __init__(self, base: str, *, opener=None):
        self.base = normalize_url(base)
        self.opener = opener or urllib.request.build_opener(NoRedirect())

    def request(self, path: str, token: str | None = None, body=None, *, timeout=15):
        headers = {"Accept": "application/json", "User-Agent": "qatlib-lsp-remote"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            with self.opener.open(req, timeout=timeout) as response:
                raw = response.read(2 * MAX_BYTES)
                return response.status, json.loads(raw), response.headers
        except urllib.error.HTTPError as error:
            try:
                body = json.loads(error.read(65536))
            except (ValueError, OSError):
                body = {}
            return error.code, body, error.headers
        except (OSError, ValueError) as error:
            raise RemoteError(f"verifier transport error: {type(error).__name__}") from error

    def check(self, files: dict[str, str], revision: str, token: str, *, timeout: float,
              fresh: bool=False, sleep=time.sleep, monotonic=time.monotonic) -> dict:
        if not SHA_RE.fullmatch(revision):
            raise RemoteError("expected exact 40-character Public Git revision")
        if timeout <= 0:
            raise RemoteError("verification timeout must be positive")
        status, health, _ = self.request("/healthz")
        if (status != 200 or not isinstance(health,dict) or health.get("status") != "ready"
            or not isinstance(health.get("revision"),str) or not SHA_RE.fullmatch(health["revision"])):
            raise RemoteError("remote verifier is not ready with a valid Public revision")
        effective = health["revision"]
        if effective != revision:
            status, alias, _ = self.request("/api/verifier/revisions/" + revision)
            if (status != 200 or not isinstance(alias,dict) or alias.get("supported") is not True
                or alias.get("requested_revision") != revision or alias.get("effective_revision") != effective
                or alias.get("active_revision") != effective):
                raise RemoteError(f"remote snapshot does not support expected Public revision {revision}")
        digest = hashlib.sha256(encode_files(files)).hexdigest()
        key = "lsp-" + hashlib.sha256((revision + digest + (uuid.uuid4().hex if fresh else "")).encode()).hexdigest()
        deadline = monotonic() + timeout
        path = "/api/verifier/jobs"
        def retryable(path, body=None):
            while monotonic() < deadline:
                remaining = deadline - monotonic()
                status, data, headers = self.request(path, token, body, timeout=max(0.1,min(15,remaining)))
                if status not in (429,503):
                    return status,data
                try: delay = max(1,min(10,float(headers.get("Retry-After",5))))
                except (TypeError,ValueError): delay=5
                sleep(min(delay,max(0,deadline-monotonic())))
            raise RemoteError("remote verifier timed out waiting for admission")
        status, data = retryable(path, {"key":key,"revision":revision,"files":files})
        job = data.get("id","") if isinstance(data,dict) else ""
        if status != 202 or not isinstance(job,str) or not JOB_RE.fullmatch(job):
            raise RemoteError(f"verifier rejected submission (HTTP {status})")
        if (effective!=revision or "effective_revision" in data) and (
            data.get("requested_revision")!=revision or data.get("effective_revision")!=effective):
            raise RemoteError("submission resolved to a different verifier revision")
        while monotonic() < deadline:
            status, data = retryable(path + "/" + job)
            if status != 200 or not isinstance(data,dict):
                raise RemoteError(f"verifier job {job} unavailable (HTTP {status})")
            if data.get("revision") != effective or data.get("digest") != digest:
                raise RemoteError("remote result has a different source or snapshot identity")
            state = data.get("state")
            if state in ("passed","failed","error"):
                result = data.get("result") or {}
                if not isinstance(result,dict):
                    raise RemoteError("malformed terminal verifier result")
                if state == "passed" and (
                    result.get("digest") != digest or result.get("exit_code") != 0
                    or not isinstance(result.get("image"),str)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}",result["image"])
                    or "AXIOM_AUDIT_OK" not in result.get("diagnostic","")):
                    raise RemoteError("verifier claimed success without exact image/source identity and actual axiom audit output")
                return {"status":state,"job_id":job,"revision":effective,"requested_revision":revision,"effective_revision":effective,"source_digest":digest,
                        "files":sorted(files),"result":result}
            if state not in ("queued","running"):
                raise RemoteError(f"unexpected verifier job state: {state}")
            sleep(min(2,max(0,deadline-monotonic())))
        raise RemoteError(f"remote verifier job {job} still pending at timeout; inspect it instead of resubmitting")


def main(argv=None):
    parser=argparse.ArgumentParser(prog="qatlib-lsp remote-check",description=__doc__)
    parser.add_argument("files",nargs="+",help="repository-relative Lean source paths; local imports are included")
    parser.add_argument("--project",type=Path,default=Path("."))
    parser.add_argument("--namespace",default="QatlibDev")
    parser.add_argument("--base-url",default=DEFAULT_URL)
    parser.add_argument("--timeout",type=float,default=360)
    parser.add_argument("--fresh",action="store_true",help="submit a new job even for identical source")
    args=parser.parse_args(argv)
    try:
        base=normalize_url(args.base_url)
        try:
            commit=subprocess.check_output(
                ["git","-C",str(args.project),"rev-parse","HEAD"],text=True,stderr=subprocess.DEVNULL).strip()
        except (OSError,subprocess.SubprocessError):
            commit=None
        files=source_group(args.project,args.files,args.namespace)
        revision=pinned_public(args.project)
        result=Client(base).check(files,revision,credential(base),timeout=args.timeout,fresh=args.fresh)
        result["worktree_commit"]=commit
        result["file_sha256"]={name:hashlib.sha256(text.encode()).hexdigest() for name,text in files.items()}
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0 if result["status"]=="passed" else 1 if result["status"]=="failed" else 2
    except RemoteError as error:
        print(json.dumps({"status":"unavailable","error":str(error)},ensure_ascii=False))
        return 2
