"""The demo servers of the remote live test (`tests/live/test_live_remote.py`): four tiny HTTP servers of one file, Python standard library only. Demo data.

    python3 fixture.py web | api | mcp | miniapp        serves on port 8080 until it is stopped

- `web`: a one-page shop (`/`), the page of the plugin's web fixture run.
- `api`: a JSON API with three items (`/api/items`, `/api/items/<n>`), the target of the Hurl run.
- `mcp`: an MCP server over Streamable HTTP on `/mcp` (JSON replies only): two tools, `echo` and `total`. It accepts any `Host` and `Origin` and any token on purpose: it is the target the
  http probes (`auth-boundary`, `dns-rebinding`) are pointed at, and what they find in it is data.
- `miniapp`: the Mini App page (`miniapp/index.html`) and the endpoint it calls (`/api/me`).

The server runs in a Compose service of the sandbox, which publishes its port on the loopback of the leased machine only. `respond` is a pure function of the request, so the replies are
tested without a socket (`tests/live/test_remote_live.py`).
"""
from __future__ import annotations

import http.server
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 8080
LATEST = "2025-06-18"
KNOWN = ("2025-06-18", "2025-03-26", "2024-11-05")
ITEMS = [{"id": 1, "name": "anvil"}, {"id": 2, "name": "rope"}, {"id": 3, "name": "magnet"}]
TOOLS = [
    {"name": "echo", "description": "Return the text it was given.", "annotations": {"readOnlyHint": True, "destructiveHint": False},
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string", "maxLength": 200}}, "required": ["text"]}},
    {"name": "total", "description": "Give the sum of two whole numbers.", "annotations": {"readOnlyHint": True, "destructiveHint": False},
     "inputSchema": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"]}},
]
SHOP_PAGE = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Acme Fixture Shop</title></head>"
             "<body><h1>Acme Fixture Shop</h1><p id=\"count\">3 items</p><a href=\"/api/items\">items</a></body></html>")



def _json(status: int, value: object) -> "tuple[int, dict, bytes]":
    return status, {"Content-Type": "application/json"}, json.dumps(value).encode("utf-8")


def _rpc_result(ident: object, result: object) -> "tuple[int, dict, bytes]":
    return _json(200, {"jsonrpc": "2.0", "id": ident, "result": result})


def _rpc_error(ident: object, code: int, message: str) -> "tuple[int, dict, bytes]":
    return _json(200, {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}})


def mcp_reply(path: str, method: str, body: bytes) -> "tuple[int, dict, bytes]":
    if path != "/mcp":
        return _json(404, {"error": "not found"})
    if method != "POST":
        return 405, {"Allow": "POST", "Content-Type": "text/plain"}, b"POST only"
    try:
        message = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return _rpc_error(None, -32700, "parse error")
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _rpc_error(None, -32600, "invalid request")
    ident, name, params = message.get("id"), message.get("method"), message.get("params")
    params = params if isinstance(params, dict) else {}
    if ident is None:                                    # a notification: accepted, no body
        return 202, {}, b""
    if name == "initialize":
        asked = params.get("protocolVersion")
        return _rpc_result(ident, {"protocolVersion": asked if asked in KNOWN else LATEST, "capabilities": {"tools": {"listChanged": False}},
                                   "serverInfo": {"name": "acme-fixture-mcp", "version": "1.0.0"}})
    if name == "ping":
        return _rpc_result(ident, {})
    if name == "tools/list":
        return _rpc_result(ident, {"tools": TOOLS})
    if name == "tools/call":
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if params.get("name") == "echo" and isinstance(arguments.get("text"), str):
            return _rpc_result(ident, {"content": [{"type": "text", "text": arguments["text"]}], "isError": False})
        if params.get("name") == "total" and all(isinstance(arguments.get(k), int) and not isinstance(arguments.get(k), bool) for k in ("a", "b")):
            return _rpc_result(ident, {"content": [{"type": "text", "text": str(arguments["a"] + arguments["b"])}], "isError": False})
        return _rpc_result(ident, {"content": [{"type": "text", "text": "bad arguments"}], "isError": True})
    return _rpc_error(ident, -32601, "method not found")


def respond(kind: str, method: str, path: str, headers: "dict", body: bytes = b"") -> "tuple[int, dict, bytes]":
    """`(status, headers, body)` of one request to the server `kind`."""
    path = path.split("?", 1)[0]
    if path == "/favicon.ico":
        return 204, {}, b""
    if kind == "web":
        if method == "GET" and path == "/":
            return 200, {"Content-Type": "text/html; charset=utf-8"}, SHOP_PAGE.encode("utf-8")
        return _json(404, {"error": "not found"})
    if kind == "api":
        if method == "GET" and path == "/api/items":
            return _json(200, {"items": ITEMS})
        if method == "GET" and path.startswith("/api/items/"):
            wanted = path[len("/api/items/"):]
            found = [item for item in ITEMS if str(item["id"]) == wanted]
            return _json(200, found[0]) if found else _json(404, {"error": "no such item"})
        return _json(404, {"error": "not found"})
    if kind == "mcp":
        return mcp_reply(path, method, body)
    if kind == "miniapp":
        if method == "GET" and path == "/":
            with open(os.path.join(HERE, "miniapp", "index.html"), "rb") as handle:
                return 200, {"Content-Type": "text/html; charset=utf-8"}, handle.read()
        if method == "POST" and path == "/api/me":
            auth = headers.get("authorization") or headers.get("Authorization") or ""
            if auth.startswith("tma ") and len(auth) > 4:
                return _json(200, {"ok": True, "user_id": 1})
            return _json(401, {"ok": False})
        return _json(404, {"error": "not found"})
    return _json(404, {"error": "no such server"})


def make_handler(kind: str) -> type:
    class Handler(http.server.BaseHTTPRequestHandler):
        def handle_any(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(min(length, 1 << 20)) if length > 0 else b""
            status, headers, payload = respond(kind, self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        do_GET = do_POST = do_HEAD = do_PUT = do_DELETE = do_OPTIONS = handle_any

        def log_message(self, *args: object) -> None:
            pass
    return Handler


def main(argv: "list") -> int:
    if len(argv) != 2 or argv[1] not in ("web", "api", "mcp", "miniapp"):
        sys.stderr.write("usage: fixture.py web|api|mcp|miniapp\n")
        return 2
    http.server.ThreadingHTTPServer(("", PORT), make_handler(argv[1])).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
