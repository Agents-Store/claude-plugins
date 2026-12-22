"""The header forwarder of an MCP call that presents a role's bearer token.

The pinned Inspector takes a header only as `--header "Name: value"` on its command line, and a command line is visible to every process on the machine (`ps` shows what runs inside a
container too). So the value never goes there. This forwarder runs inside the run's `python-slim` container `qa-<run>-authproxy`, in the network namespace of the endpoint (the run's
forwarder), reads the token from its own environment (`docker run -e NAME` passes the name; Docker takes the value from the calling process) and forwards every request that arrives on
`127.0.0.1:PORT` to `127.0.0.1:UPSTREAM` with `Authorization: <scheme> <token>` set (`--scheme`: `Bearer`, `JWT` or `Token`, the word of the role's login recipe; `Bearer` without one). The Inspector is pointed at the forwarder's port; nothing else about its call changes.

Per request it reads the head (the request line and the headers, at most `MAX_HEAD` bytes within `HEAD_SECONDS`), drops every `Authorization`, `Proxy-Authorization`, `Connection`,
`Proxy-Connection`, `Keep-Alive` and `Upgrade` header the caller sent, adds `Authorization: <scheme> <token>` and `Connection: close` (one request per connection, so every request passes
through here and none rides on an earlier one), sends the head and then pipes the bytes both ways until the upstream closes; the body goes through as it came. A header line that starts with
a space or a tab continues the line before it (the old folding), and goes with it. It listens on the loopback only, forwards to the loopback only, prints one JSON line `{"listening": PORT}` and nothing else (never a request, a
header or the token), and exits 2 at start when the variable is missing, its value cannot be a bearer token or the scheme word is not one of the three.

Standard library only, so it runs from a plain Python image. It starts no process and writes no file.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import asyncio
import json
import os
import re
import signal
from typing import List, Optional, Sequence, Tuple

LISTEN_HOST = "127.0.0.1"
UPSTREAM_HOST = "127.0.0.1"
MAX_HEAD = 64 * 1024
HEAD_SECONDS = 10.0
CONNECT_SECONDS = 10.0
CHUNK = 64 * 1024
MAX_TOKEN = 4096
_TOKEN_RE = re.compile(rb"[\x21-\x7e]{1,%d}" % MAX_TOKEN)
_ENV_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,63}", re.ASCII)
_DROPPED = frozenset((b"authorization", b"proxy-authorization", b"connection", b"proxy-connection", b"keep-alive", b"upgrade"))


SCHEMES = ("Bearer", "JWT", "Token")       # the same closed list as `common.SCHEMES` (this file runs alone in a plain Python image, so it cannot import it; a test holds them equal)


def scheme_from(word: str) -> bytes:
    """`word` as bytes when it is one of `SCHEMES`, spelled so; ValueError otherwise (a header value must never carry anything but one of the three words)."""
    if not isinstance(word, str) or word not in SCHEMES:
        raise ValueError("the scheme is one of %s" % ", ".join(SCHEMES))
    return word.encode("ascii")


def token_from(environ, name: str) -> bytes:
    """The token in `environ[name]` as bytes; ValueError (never naming the value) for a missing variable, an empty one, or one that cannot be a bearer token (printable ASCII without a space)."""
    if _ENV_RE.fullmatch(name) is None:
        raise ValueError("the variable name is capitals, digits and underscores")
    value = environ.get(name)
    if not value:
        raise ValueError("the variable %s is not set or is empty" % name)
    raw = value.encode("utf-8", "surrogateescape")
    if _TOKEN_RE.fullmatch(raw) is None:
        raise ValueError("the value of %s cannot be a bearer token (printable ASCII without a space, at most %d characters)" % (name, MAX_TOKEN))
    return raw


def rewrite_head(head: bytes, token: bytes, own_host: bytes = b"", upstream_host: bytes = b"", scheme: bytes = b"Bearer") -> bytes:
    """The request head (up to and including the blank line) with the caller's own authorization and connection headers removed and ours added. A `Host` that is the forwarder's own
    (`own_host`) becomes the endpoint's (`upstream_host`), so the server sees the host it would have seen without the forwarder; any other `Host` (a probe's foreign one) goes through."""
    lines: List[bytes] = head.split(b"\r\n")
    request_line, rest = lines[0], lines[1:]
    while rest and rest[-1] == b"":
        rest.pop()
    kept: List[bytes] = []
    skipping = False
    for line in rest:
        if line[:1] in (b" ", b"\t"):                          # a continuation line: it goes with the header above it
            if not skipping:
                kept.append(line)
            continue
        name, _sep, value = line.partition(b":")
        name = name.strip().lower()
        skipping = name in _DROPPED
        if name == b"host" and own_host and value.strip().lower() == own_host:
            line = b"Host: " + upstream_host
        if not skipping:
            kept.append(line)
    kept.append(b"Authorization: " + scheme + b" " + token)
    kept.append(b"Connection: close")
    return b"\r\n".join([request_line] + kept) + b"\r\n\r\n"


async def _read_head(reader: "asyncio.StreamReader") -> Tuple[bytes, bytes]:
    """`(head, rest)`: the bytes through the first blank line, and whatever was read after it; ValueError when the head is too long, the stream ends or no head arrives in time."""
    data = b""
    while b"\r\n\r\n" not in data:
        if len(data) > MAX_HEAD:
            raise ValueError("head too long")
        chunk = await asyncio.wait_for(reader.read(CHUNK), HEAD_SECONDS)
        if not chunk:
            raise ValueError("no head")
        data += chunk
    index = data.index(b"\r\n\r\n") + 4
    if index > MAX_HEAD:
        raise ValueError("head too long")
    return data[:index], data[index:]


async def _pipe(source: "asyncio.StreamReader", sink: "asyncio.StreamWriter") -> None:
    try:
        while True:
            chunk = await source.read(CHUNK)
            if not chunk:
                break
            sink.write(chunk)
            await sink.drain()
    except (ConnectionError, OSError, asyncio.CancelledError):
        pass
    finally:
        try:
            if sink.can_write_eof():
                sink.write_eof()
        except (ConnectionError, OSError, RuntimeError):
            pass


class Forwarder:
    def __init__(self, port: int, upstream_port: int, token: bytes, scheme: bytes = b"Bearer") -> None:
        self.upstream_port = upstream_port
        self.token = token
        self.scheme = scheme
        self.own_host = ("%s:%d" % (LISTEN_HOST, port)).encode("ascii")
        self.upstream_host = ("%s:%d" % (UPSTREAM_HOST, upstream_port)).encode("ascii")

    async def handle(self, reader: "asyncio.StreamReader", writer: "asyncio.StreamWriter") -> None:
        upstream_writer: Optional["asyncio.StreamWriter"] = None
        try:
            try:
                head, rest = await _read_head(reader)
                up_reader, upstream_writer = await asyncio.wait_for(asyncio.open_connection(UPSTREAM_HOST, self.upstream_port), CONNECT_SECONDS)
            except (ValueError, asyncio.TimeoutError, ConnectionError, OSError):
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            upstream_writer.write(rewrite_head(head, self.token, self.own_host, self.upstream_host, self.scheme) + rest)
            await upstream_writer.drain()
            outbound = asyncio.ensure_future(_pipe(reader, upstream_writer))
            await _pipe(up_reader, writer)                     # the answer is over when the upstream closes; whatever the client still sends is dropped
            outbound.cancel()
        except (ConnectionError, OSError):
            pass
        finally:
            for stream in (upstream_writer, writer):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass


async def serve(port: int, upstream_port: int, token: bytes, stop: "asyncio.Event", scheme: bytes = b"Bearer") -> None:
    forwarder = Forwarder(port, upstream_port, token, scheme)
    server = await asyncio.start_server(forwarder.handle, LISTEN_HOST, port)
    sys.stdout.write(json.dumps({"listening": server.sockets[0].getsockname()[1] if port == 0 else port}) + "\n")
    sys.stdout.flush()
    async with server:
        await stop.wait()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="header_proxy.py", allow_abbrev=False,
                                     description="Loopback forwarder that sets a bearer token from its own environment on every request. Runs inside the run's python-slim container.")
    parser.add_argument("--port", type=int, required=True, help="the loopback port to listen on (1-65535)")
    parser.add_argument("--upstream-port", type=int, required=True, help="the loopback port of the endpoint to forward to (1-65535)")
    parser.add_argument("--env", required=True, metavar="NAME", help="the environment variable that holds the token")
    parser.add_argument("--scheme", default="Bearer", metavar="WORD", help="the word before the token in the Authorization header: Bearer (default), JWT or Token")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    for value in (args.port, args.upstream_port):
        if not 1 <= value <= 65535:
            sys.stderr.write("a port is a number from 1 to 65535\n")
            return 2
    try:
        token = token_from(os.environ, args.env)
        scheme = scheme_from(args.scheme)
    except ValueError as exc:
        sys.stderr.write("%s\n" % exc)
        return 2
    loop = asyncio.new_event_loop()
    stop = asyncio.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(name, stop.set)
    try:
        loop.run_until_complete(serve(args.port, args.upstream_port, token, stop, scheme))
    except OSError as exc:
        sys.stderr.write("cannot listen: %s\n" % type(exc).__name__)
        return 4
    finally:
        loop.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
