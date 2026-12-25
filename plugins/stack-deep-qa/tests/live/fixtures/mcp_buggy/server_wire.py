"""A tiny demo MCP server whose only defect is on the wire: the input schema of its one tool is not a JSON object schema (`type` is `array`), so the listing does not fit the schema of the spec.

It is written by hand over the standard streams (no SDK, which would refuse to send such a message) and exists for one live question of the plugin: does `mcp-proxy` pass the message on as it
is, so that the conformance suite's `wire-schema-valid` check fails through the bridge, or does the proxy repair or refuse it? It speaks the stateful wire (2025-11-25) only. Demo data only.
"""
import json
import sys

TOOLS = [{"name": "echo", "description": "Return the text it was given.", "inputSchema": {"type": "array"}}]


def reply(request_id, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    try:
        message = json.loads(line)
    except ValueError:
        continue
    method, request_id = message.get("method"), message.get("id")
    if request_id is None:
        continue
    if method == "initialize":
        reply(request_id, {"protocolVersion": message.get("params", {}).get("protocolVersion", "2025-11-25"), "capabilities": {"tools": {"listChanged": False}},
                           "serverInfo": {"name": "acme-wire", "version": "1.0.0"}})
    elif method == "tools/list":
        reply(request_id, {"tools": TOOLS})
    elif method == "ping":
        reply(request_id, {})
    else:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "method not found"}}) + "\n")
        sys.stdout.flush()
