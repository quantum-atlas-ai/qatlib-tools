"""SQLite-backed verification jobs. Owner names come from a trusted gateway."""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time
import uuid


class RequestError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def encode_files(files):
    if not isinstance(files, dict) or not files:
        raise RequestError(400, "expected a nonempty mapping from module paths to Lean source")
    for path, text in files.items():
        if (not isinstance(path, str) or not re.fullmatch(r"(?:[A-Za-z][A-Za-z0-9_]*/)*[A-Za-z][A-Za-z0-9_]*\.lean", path)
                or not isinstance(text, str)):
            raise RequestError(400, "invalid Lean source path or content")
    # The same set of paths and bytes has one identity, independent of upload order.
    try:
        return json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    except UnicodeEncodeError as error:
        raise RequestError(400, "source must be valid UTF-8") from error


class Queue:
    def __init__(self, db: Path, *, capacity=1200, per_owner=1000, max_bytes=1048576):
        if not 0 < per_owner <= capacity or max_bytes < 1:
            raise ValueError("invalid queue limits")
        self.db, self.capacity, self.per_owner, self.max_bytes = db, capacity, per_owner, max_bytes
        with self.connection() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_key TEXT NOT NULL,
                    revision TEXT NOT NULL, digest TEXT NOT NULL, files BLOB NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', attempt INTEGER NOT NULL DEFAULT 0,
                    lease TEXT, deadline REAL, result TEXT, UNIQUE(owner, request_key));
                CREATE INDEX IF NOT EXISTS jobs_state_owner ON jobs(state, owner);
                CREATE TABLE IF NOT EXISTS turns (owner TEXT PRIMARY KEY, last_turn INTEGER NOT NULL);
            """)

    @contextmanager
    def connection(self):
        c = sqlite3.connect(self.db, isolation_level=None, timeout=15)
        c.row_factory = sqlite3.Row
        try:
            c.execute("PRAGMA synchronous=FULL")
            yield c
        finally:
            c.close()

    def submit(self, owner, key, revision, files, *, accepted_revisions=None):
        if not isinstance(owner, str) or not owner or not isinstance(key, str) or not 1 <= len(key) <= 128:
            raise RequestError(400, "missing owner or invalid idempotency key")
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise RequestError(400, "expected an exact Git revision")
        data = encode_files(files)
        if len(data) > self.max_bytes:
            raise RequestError(413, "source bundle exceeds byte limit")
        digest = sha256(data).hexdigest()
        with self.connection() as c:
            c.execute("BEGIN IMMEDIATE")
            old = c.execute("SELECT id,digest,revision FROM jobs WHERE owner=? AND request_key=?", (owner,key)).fetchone()
            if old:
                if (old["digest"],old["revision"]) != (digest,revision):
                    raise RequestError(409, "idempotency key already names another input")
                return old["id"]
            if accepted_revisions is not None and revision not in accepted_revisions:
                raise RequestError(422, "revision is not accepting new jobs")
            active = "state IN ('queued','running')"
            if c.execute(f"SELECT count(*) FROM jobs WHERE {active} AND owner=?", (owner,)).fetchone()[0] >= self.per_owner:
                raise RequestError(429, "owner queue is full")
            if c.execute(f"SELECT count(*) FROM jobs WHERE {active}").fetchone()[0] >= self.capacity:
                raise RequestError(503, "verification queue is full")
            job = uuid.uuid4().hex
            c.execute("INSERT INTO jobs(id,owner,request_key,revision,digest,files) VALUES(?,?,?,?,?,?)",
                      (job,owner,key,revision,digest,data))
            c.commit()
            return job

    def get(self, owner, job):
        with self.connection() as c:
            row = c.execute("SELECT id,revision,digest,state,attempt,result FROM jobs WHERE id=? AND owner=?",
                            (job,owner)).fetchone()
        if not row:
            raise RequestError(404, "job not found")
        return {**dict(row), "result": json.loads(row["result"]) if row["result"] else None}

    def claim(self, *, lease_seconds, revision=None):
        if not 0 < lease_seconds <= 86400:
            raise ValueError("invalid lease duration")
        with self.connection() as c:
            c.execute("BEGIN IMMEDIATE")
            now = time.time()
            c.execute("UPDATE jobs SET state='queued',lease=NULL,deadline=NULL WHERE state='running' AND deadline<=?", (now,))
            row = c.execute("""SELECT j.* FROM jobs j LEFT JOIN turns t ON t.owner=j.owner
                WHERE j.state='queued' AND (? IS NULL OR j.revision=?)
                ORDER BY coalesce(t.last_turn,0),j.rowid LIMIT 1""", (revision, revision)).fetchone()
            if row is None:
                c.commit()
                return None
            lease = secrets.token_hex(16)
            c.execute("UPDATE jobs SET state='running',attempt=attempt+1,lease=?,deadline=? WHERE id=?",
                      (lease, now+lease_seconds, row["id"]))
            c.execute("""INSERT OR REPLACE INTO turns(owner,last_turn)
                SELECT ?,coalesce(max(last_turn),0)+1 FROM turns""", (row["owner"],))
            c.commit()
            return {"id":row["id"], "revision":row["revision"], "digest":row["digest"],
                    "files":json.loads(row["files"]), "lease":lease, "attempt":row["attempt"]+1}

    def finish(self, job, lease, state, result):
        if state not in ("passed","failed","error"):
            raise ValueError("invalid terminal state")
        payload = json.dumps(result, ensure_ascii=False, allow_nan=False)
        with self.connection() as c:
            c.execute("BEGIN IMMEDIATE")
            changed = c.execute("""UPDATE jobs SET state=?,result=?,files=x'',lease=NULL,deadline=NULL
                WHERE id=? AND state='running' AND lease=? AND deadline>?""",
                (state,payload,job,lease,time.time())).rowcount
            c.commit()
            return changed == 1
