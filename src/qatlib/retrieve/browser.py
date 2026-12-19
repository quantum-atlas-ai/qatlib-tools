"""Loopback-only read-only interface to the local discovery catalog."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
from urllib.parse import parse_qs, urlsplit

from .catalog import Catalog
from .replay import paths


def server(path, project, port):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Queries can contain private statements.

        def response(self, data, mime="application/json", status=200):
            if mime == "application/json":
                data = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.headers.get("Host") not in {f"127.0.0.1:{self.server.server_port}",
                                                f"localhost:{self.server.server_port}"}:
                return self.response({"error": "local catalog only"}, status=403)
            target = urlsplit(self.path)
            files = {"/": ("index.html", "text/html"), "/index.js": ("index.js", "text/javascript"),
                     "/index.css": ("index.css", "text/css")}
            if target.path in files:
                name, mime = files[target.path]
                return self.response(Path(__file__).with_name(name).read_bytes(), mime)
            try:
                params = parse_qs(target.query, max_num_fields=12)
                with closing(Catalog(path, project)) as cat:
                    # Each response, including its IDs and graph, must describe
                    # one snapshot even if another process refreshes the index.
                    cat.db.execute("BEGIN")
                    snapshot = json.loads(cat.db.execute("SELECT data FROM manifest WHERE id=1").fetchone()[0])["sha256"]
                    if snapshot != cat.meta["sha256"] or params.get("snapshot", [snapshot])[0] != snapshot:
                        return self.response({"error": "索引已更新，请刷新页面。"}, status=409)
                    library = params.get("library", [None])[0]
                    if target.path == "/topics":
                        return self.response(dict(topics=cat.meta["topics"], coverage=cat.coverage()))
                    if target.path == "/children":
                        return self.response(cat.children(params["path"][0], library))
                    if target.path == "/search":
                        return self.response(cat.search(params.get("q", [""])[0][:512], limit=20,
                                                        filters=params.get("filter", []), library=library,
                                                        offset=int(params.get("offset", ["0"])[0])))
                    if target.path == "/inspect":
                        ident = int(params["id"][0])
                        if not 0 < ident < 2**63 or not cat.db.execute(
                                "SELECT 1 FROM inventory WHERE id=? AND instr(fqn,'::')=0", (ident,)).fetchone():
                            return self.response({"error": "unknown declaration"}, status=404)
                        return self.response(dict(entry=cat.detail(ident),
                                                  references=paths(cat, ident, 1, False, None, 20),
                                                  uses=paths(cat, ident, 1, True, "proof", 20)))
                return self.response({"error": "unknown route"}, status=404)
            except (ValueError, KeyError, OSError, sqlite3.Error) as error:
                return self.response({"error": str(error)}, status=400)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def serve(path, project, port):
    with server(path, project, port) as http:
        print(f"http://127.0.0.1:{http.server_port}/", flush=True)
        try:
            http.serve_forever()
        except KeyboardInterrupt:
            pass
    return {"port": http.server_port}
