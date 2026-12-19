"""Serve job submission and owner-scoped lookup on a private Unix socket."""
import argparse
import errno
import socket
import stat
import threading
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socketserver
import sqlite3
from .queue import Queue, RequestError


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, *_):
        pass

    def respond(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if status in (429,503):
            self.send_header("Retry-After", "5")
        self.end_headers()
        self.wfile.write(body)

    def handle_job(self, submit):
        try:
            owner = self.headers.get("X-QAtlas-Subject")
            if not owner or len(owner) > 256:
                raise RequestError(401, "authenticated gateway subject required")
            queue = self.server.queue
            if submit and self.path == "/jobs":
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= queue.max_bytes + 65536:
                    raise RequestError(413, "invalid request size")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise RequestError(400, "expected a JSON object")
                job = queue.submit(
                    owner, body["key"], body["revision"], body["files"],
                    accepted_revisions=self.server.revisions,
                )
                self.respond(202, {"id":job})
            elif not submit and self.path.startswith("/jobs/"):
                self.respond(200, queue.get(owner, self.path[len("/jobs/"):]))
            else:
                raise RequestError(404, "unknown endpoint")
        except RequestError as error:
            self.respond(error.status, {"error": str(error)})
        except (KeyError, TypeError, ValueError, RecursionError):
            self.respond(400, {"error":"invalid request"})
        except sqlite3.OperationalError:
            self.respond(503, {"error":"verification queue unavailable"})

    def do_POST(self):
        self.handle_job(True)

    def do_GET(self):
        self.handle_job(False)


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    request_queue_size = 1200
    daemon_threads = True

    def __init__(self, path, queue, revisions):
        self.queue = queue
        self.revisions = frozenset(revisions)
        self.readers = threading.BoundedSemaphore(16)
        super().__init__(str(path), Handler)

    def process_request(self, request, address):
        self.readers.acquire()
        try:
            super().process_request(request, address)
        except BaseException:
            self.readers.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.readers.release()


def serve(path, queue, revisions):
    import fcntl

    # Serialize startup and reclaim only the abandoned socket of this service.
    # The directory belongs to the verification service account.
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists() or path.is_symlink():
            if not stat.S_ISSOCK(path.lstat().st_mode):
                raise ValueError("verification socket path is already in use")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(1)
                if probe.connect_ex(str(path)) != errno.ECONNREFUSED:
                    raise ValueError("verification socket is active")
            path.unlink()
        with Server(path, queue, revisions) as server:
            try:
                server.serve_forever()
            finally:
                path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--revision", action="append", required=True, help="installed Public Git SHA")
    args = parser.parse_args()
    # Only the trusted gateway may set the subject after authenticating a caller.
    os.umask(0o077)
    serve(args.socket, Queue(args.database), args.revision)


if __name__ == "__main__":
    main()
