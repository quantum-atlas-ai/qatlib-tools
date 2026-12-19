"""Read-only MCP tools over UTF-8, newline-delimited stdio JSON-RPC."""

from __future__ import annotations

from time import monotonic, sleep

from qatlib import distribution_version
from qatlib._errors import QueryInputError

from .literature import canonical_json, read_json
from .literature_query import (
    DEFAULT_LIMIT, DESCRIPTIONS, MAX_IDENTIFIER, MAX_LIMIT, MAX_TEXT, QUERY_FIELDS, VERSION_INPUT, execute,
)

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18")
MAX_MESSAGE_BYTES = 64 * 1024
MIN_TOOL_INTERVAL = 0.01
TOOLS = {"qatlib_lookup_paper": "lookup", "qatlib_search_interface": "search", "qatlib_check_errata": "audit"}


def _tools():
    fields = {
        "identifier": {"type": "string", "minLength": 1, "maxLength": MAX_IDENTIFIER, "pattern": r"\S"},
        "version": {"type": "string", "pattern": f"^{VERSION_INPUT}$"},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": DEFAULT_LIMIT},
    }
    for name, action in TOOLS.items():
        parameters = QUERY_FIELDS[action]
        properties = {key: fields.get(key, {"type": "string", "maxLength": MAX_TEXT, "pattern": r"\S"})
                      for key in (*parameters, "limit")}
        schema = {"type": "object", "properties": properties, "additionalProperties": False}
        if action == "search":
            schema["anyOf"] = [{"required": [key]} for key in parameters]
        else:
            schema["required"] = ["identifier"]
        yield {
            "name": name, "description": DESCRIPTIONS[action], "inputSchema": schema,
            "annotations": {"readOnlyHint": True, "destructiveHint": False,
                            "idempotentHint": True, "openWorldHint": False},
        }


def _error(code, message):
    return {"error": {"code": code, "message": message}}


def _result(data):
    return {"result": data}


def _valid_id(value):
    if type(value) is int:
        return True
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeError:
            return False
        return True
    return False


class _Session:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.initialized = False
        self.ready = False
        self.next_tool = 0.0

    def _request(self, method, params):
        if method == "ping":
            return _result({})
        if method == "initialize":
            if self.initialized:
                return _error(-32600, "Server is already initialized")
            version = params.get("protocolVersion")
            client = params.get("clientInfo")
            if (not isinstance(version, str) or not isinstance(params.get("capabilities"), dict)
                    or not isinstance(client, dict)
                    or any(not isinstance(client.get(key), str) for key in ("name", "version"))):
                return _error(-32602, "Invalid initialize parameters")
            self.initialized = True
            return _result({
                "protocolVersion": version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "qatlib-literature", "version": distribution_version()},
            })
        if method not in ("tools/list", "tools/call"):
            return _error(-32601, "Method not found")
        if not self.ready:
            return _error(-32000, "Complete initialization before calling tools")
        if method == "tools/list":
            if params.keys() - {"_meta"}:
                return _error(-32602, "Invalid tools list parameters")
            return _result({"tools": list(_tools())})

        name = params.get("name")
        arguments = params.get("arguments", {})
        if (params.keys() - {"name", "arguments", "_meta"} or not isinstance(name, str)
                or name not in TOOLS or not isinstance(arguments, dict)):
            return _error(-32602, "Unknown tool or invalid tool parameters")
        delay = self.next_tool - monotonic()
        if delay > 0:
            sleep(delay)
        self.next_tool = monotonic() + MIN_TOOL_INTERVAL
        try:
            data = execute(self.snapshot, TOOLS[name], arguments)
        except QueryInputError as error:
            return _result({"isError": True, "content": [{"type": "text", "text": str(error)}]})
        return _result({"structuredContent": data, "isError": False,
                        "content": [{"type": "text", "text": canonical_json(data).decode("utf-8").rstrip("\n")}]})

    def handle(self, message):
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)):
            return {"id": None, **_error(-32600, "Invalid request")}
        method = message["method"]
        params = message.get("params", {})
        if "id" not in message:
            if method == "notifications/initialized" and self.initialized and isinstance(params, dict):
                self.ready = True
            return None
        request_id = message["id"]
        if not _valid_id(request_id):
            return {"id": None, **_error(-32600, "Invalid request ID")}
        response = (self._request(method, params) if isinstance(params, dict)
                    else _error(-32602, "Request params must be an object"))
        return {"id": request_id, **response}


def serve(snapshot, reader, writer):
    """Process one pinned snapshot for the lifetime of the stdio connection."""
    session = _Session(snapshot)
    while line := reader.readline(MAX_MESSAGE_BYTES + 1):
        oversized = len(line) > MAX_MESSAGE_BYTES
        if oversized:
            response = {"id": None, **_error(-32700, "Message exceeds the 64 KiB stdio limit")}
        else:
            try:
                message = read_json(line)
            except (ValueError, RecursionError):
                response = {"id": None, **_error(-32700, "Invalid UTF-8 JSON")}
            else:
                response = session.handle(message)
        if response is not None:
            try:
                writer.write(canonical_json({"jsonrpc": "2.0", **response}))
                writer.flush()
            except BrokenPipeError:
                return
        if oversized:
            return
