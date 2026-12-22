"""The command layer of the api-qa surface: Schemathesis, CATS, Hurl, and HAR to OpenAPI.

`schemathesis` and `cats` take `(--service S --port P | --target URL)`. `--service` and `--port` name a port in
`runs/<run>/env.json` of the run's own Compose sandbox. `--target` is an http(s) origin: the run's own sandbox when it is one of
that sandbox's published loopback ports, otherwise a host the guard allows for the action (`active-scan`), which is reached only
through the run's egress proxy (`scanrun.choose_route`). Every scanner container gets exactly one route to its target:

- the run's sandbox: `--network container:qa-<run>-fwd`, the app at the same loopback URL as the host, no proxy;
- a staging or production host: `--network qa-<run>_egress_in` (an internal network, no route and no host-side gateway) and the
  tool's own proxy option (`PROXY_FLAGS`), pointing at `qa-<run>-egress:3128`; Squid allows the `host:port` pairs the guard allowed
  and nothing else. A tool with no such option is refused for staging (exit 4) before anything starts. No tool gets `bridge`.

`hurl` takes `--target` the same way: the run's sandbox through the forwarder, anything else through the proxy. A loopback address
that is not a port of the sandbox is refused (exit 4), as is a host the guard does not allow. `hurl` checks every file before it runs
(`check_hurl`): a request may only address `{{base_url}}`, an `[Options]` key outside
`HURL_ALLOWED_OPTIONS`, a redefinition of `base_url` and a method outside `HURL_METHODS` are refused, and the class of
the guard call follows the methods. The checked bytes are copied into the run folder and that copy is mounted.
Every file argument (`--spec`, `--file`, `--har`) must lie inside the project once its links are followed (`cmdkit.file_arg`; exit 2
otherwise): a file from elsewhere is copied into the project first.
`har2openapi` touches no network: it runs mitmproxy2swagger in two passes and never passes `-e`, `--examples` or
`--headers`, which would copy bodies and headers that may hold tokens.

Every network action is `qa_guard.py run` at the class it needs, so ownership proof, approvals and the scope's classes are the
guard's decision and nothing here relaxes them. Roles come from `scope.yml`: only the `token`
reference is read there and its value comes from the environment, never from a file in the project. The value
reaches a tool in a mode-0600 file outside `.deep-qa/` (WFC auth file, Hurl secrets file), or, for CATS, in the
environment of the guard child; argv, `invocation.json` and every log carry names only. Each real run writes into
`runs/<run>/api/<tool>/<n>/` and starts with `invocation.json` (`service` and `port`, or `target`). `--dry-run` prints the guard
command as a JSON list and creates and starts nothing.

Every tool container carries the run and tool labels (`deep-qa.run=<run>`, `deep-qa.tool=<tool>`, as `sandbox.py` labels its own), the
guard gets `--timeout` a little under the runner's so a timeout stops the container, and a run that ends in exit 124, or in which the
runner raised, removes the run's container of that tool before the egress proxy and its networks go (`scanrun.session`).

A `--spec` that is a skeleton drafted from the app model (`app_model.py export-openapi`: `x-deep-qa-draft: true` at the top level of a JSON document) is labelled:
`schemathesis` writes `"spec_kind": "drafted"` into `invocation.json` and prints `"spec": "drafted"`, and every later result says so; `cats` refuses it (exit 4), since it has no response schema.

Exit codes: 0 the tool ran (its own exit code is in the printed JSON), 2 usage, 3 / 4 / 124 / 125 / 126 / 127 the
guard did not run the tool, 4 also a refused Hurl file, a target with no route, a tool with no proxy option, an installed tool or
sandbox that is missing, a drafted skeleton given to `cats`, a `cats` run that exited non-zero and wrote no report (the message names the
first failing line of its log), 5 bad state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import re
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import GUARD_CODES, guarded, loads_bounded, paths, pace_for, role_token, write_json_atomic  # noqa: E402
from masking import mask_text, mask_text_keep_refs, plain_text  # noqa: E402,F401
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import qa_guard  # noqa: E402,F401
import sandbox  # noqa: E402
import scanrun  # noqa: E402
import targets  # noqa: E402
from scope import TargetError  # noqa: E402
from secret_file import private_file  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, container_name as _container_name, file_arg as _file_arg  # noqa: E402,F401
from cmdkit import need_run as _need_run, need_scope as _scope, warn as _warn  # noqa: E402,F401
import secrets_scrub  # noqa: E402

# Every fuzzer of `cats list --fuzzers` at 15.6.0 whose name holds `VeryLarge`, or `Large` with `Headers`, `Values`
# or `Strings`: they send payloads whose size is the attack, not the input.
PAYLOAD_BOMB_FUZZERS: Tuple[str, ...] = (
    "LargeNumberOfRandomAlphanumericHeaders", "LargeNumberOfRandomHeaders", "VeryLargeDecimalsInNumericFields",
    "VeryLargeIntegersInNumericFields", "VeryLargeStringsInFields", "VeryLargeStringsInHeaders",
    "VeryLargeUnicodeStringsInFields", "VeryLargeUnicodeStringsInHeaders")
# TRACE is allowed since plan 6 task 11 (it is a `mutate` method, like every one that is not a read): a Schemathesis failure can be a
# TRACE request, and its replay has to send that method. CONNECT stays refused (ruling M09).
HURL_METHODS = ("GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE", "TRACE")
HURL_OBSERVE_METHODS = ("GET", "HEAD", "OPTIONS")
# Every key the `[Options]` section of Hurl 8.1.0 accepts (`packages/hurl_core/src/parser/option.rs` at the tag, the match on
# the option name), and the ones that cannot send traffic anywhere but the target or write a file. Every other key is refused:
# a redirect (`location`), a new destination (`proxy`, `connect-to`, `resolve`, `unix-socket`), a new base (`variable`), a file
# written or read (`output`, `cacert`, `cert`, `key`, `netrc*`), a credential or header in the file (`user`, `header`, `aws-sigv4`),
# the pace or count (`delay`, `repeat`, `retry*`), a log that prints headers (`verbose*`), a weaker TLS check (`insecure`).
HURL_ALL_OPTIONS = (
    "aws-sigv4", "cacert", "cert", "compressed", "connect-to", "connect-timeout", "delay", "digest", "fail-with-body",
    "insecure", "header", "http1.0", "http1.1", "http2-prior-knowledge", "http2", "http3", "ipv4", "ipv6", "key",
    "limit-rate", "location", "location-trusted", "max-redirs", "max-time", "negotiate", "netrc", "netrc-file",
    "netrc-optional", "no-header", "no-jsonpath-coercion", "ntlm", "output", "path-as-is", "pinnedpubkey", "proxy",
    "repeat", "resolve", "retry", "retry-interval", "skip", "tls-max", "tls-min", "unix-socket", "user", "variable",
    "verbose", "verbosity", "very-verbose")
HURL_ALLOWED_OPTIONS = (
    "compressed", "connect-timeout", "fail-with-body", "http1.0", "http1.1", "http2", "http2-prior-knowledge", "http3",
    "ipv4", "ipv6", "limit-rate", "max-redirs", "max-time", "no-header", "no-jsonpath-coercion", "skip", "tls-max", "tls-min")
HURL_REFUSED_OPTIONS = tuple(key for key in HURL_ALL_OPTIONS if key not in HURL_ALLOWED_OPTIONS)
NO_SANDBOX_PORT = ("the run's own sandbox publishes no such service port (sandbox.py up, then sandbox.py ports); "
                   "a staging or production host is passed as --target URL")
# The sections Hurl 8.1.0 accepts, by where they stand (a request has its sections before its body, a response has its own); the names are
# case-sensitive. `[BasicAuth]` is read by the parser though its error message does not list it.
HURL_REQUEST_SECTIONS = ("Query", "Form", "Multipart", "Cookies", "Options", "BasicAuth")
HURL_RESPONSE_SECTIONS = ("Captures", "Asserts")
_HURL_SECTION_NAMES = tuple(name.lower() for name in HURL_REQUEST_SECTIONS + HURL_RESPONSE_SECTIONS)
ACTIVE_SCAN = "active-scan"
PHASES = ("examples", "coverage", "fuzzing", "stateful")


def _host_port_flags(proxy: str) -> List[str]:
    host, port = cmdkit.proxy_parts(proxy)
    return ["--proxyHost", host, "--proxyPort", str(port)]


# The proxy option of each tool that may run against a host that is not the run's sandbox: the arguments that point it at the egress
# proxy `http://qa-<run>-egress:3128`. Read at the pins (see the references):
# - Schemathesis 4.34.4: `--proxy URL`, "Set the proxy for all network requests" (`src/schemathesis/cli/options.py` `PROXY`); the schema
#   fetch takes it too (`config/_projects.py` `schema_request_kwargs`, `proxies`).
# - CATS 15.6.0: `--proxyHost` and `--proxyPort` (`src/main/java/com/endava/cats/args/AuthArguments.java`; an HTTP `Proxy` handed to the
#   OkHttp client in `io/ServiceCaller.java`).
# - Hurl 8.1.0: `-x, --proxy <[PROTOCOL://]HOST[:PORT]>` (`docs/manual/hurl.md`; `packages/hurl/src/cli/options/commands.rs` `proxy()`).
# A tool that is not in this table has no proxy option and is refused for staging: the internal network gives it no route anyway.
PROXY_FLAGS = {
    "schemathesis": lambda proxy: ["--proxy", proxy],
    "cats": _host_port_flags,
    "hurl": lambda proxy: ["--proxy", proxy],
}
# `GUARD_CODES` (`common`): `qa_guard.py run` refuses with 125 only, and its executor adds 124, 126 and 127; every other code is the tool's own (a tool's own
# 124 to 127, `docker run`'s 125 for an engine error among them, is reported as `scanrun.TOOL_RESERVED`, 123)
# (Hurl: 3 a runtime error, 4 a failed assertion; Schemathesis, CATS: 1 failures found) and is a result, not a refusal

SCHEMATHESIS_TOOL, CATS_TOOL, HURL_TOOL, HAR_TOOL, CATS_IMAGE = "schemathesis", "cats", "hurl", "mitmproxy2swagger", \
    "debian-slim"
CATS_REPORTS = ("Test*.json", "cats-summary-report.json")    # what CATS writes when it ran; a non-zero exit with none of them is a failed run (exit 4), with them a result
INVOCATION_SCHEMA = "deep-qa/api-invocation@1"
SCAN_TIMEOUT = 3600.0
HURL_TIMEOUT = 1800.0
HAR_TIMEOUT = 600.0
MAX_SPEC_BYTES = 16 * 1024 * 1024
DRAFT_MARKER = "x-deep-qa-draft"                  # `app_model.py export-openapi` writes it: the document is a skeleton, not the app's contract
SPEC_KIND_DRAFTED = "drafted"                     # what `invocation.json` (`spec_kind`) and every summary say about a run that used one
MAX_HURL_BYTES = 1024 * 1024
MAX_HAR_BYTES = 256 * 1024 * 1024
MAX_LOG_BYTES = 262144
CONFIG_DIR, SPEC_DIR, OUT_DIR, IN_DIR, CATS_DIR = "/cfg", "/spec", "/out", "/in", "/tools/cats"
AUTH_ENV = "DQ_AUTH"
_PRIVATE = "/tmp/<private>"          # shown as <private> by --dry-run; never a real path

RUNNER = provision.RUNNER            # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)
_CHECKS_RE = re.compile(r"(?:all|[a-z][a-z0-9_]*(?:,[a-z][a-z0-9_]*)*)", re.ASCII)
_OPERATION_RE = re.compile(r"[A-Z]+ /[^\s]{0,298}", re.ASCII)
_SPEC_PATH_RE = re.compile(r"/[^\s#]{0,300}", re.ASCII)
_REQUEST_PATH_RE = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/{}-]{0,300}", re.ASCII)
_BASE_VAR_RE = re.compile(r"\{\{[ \t]*base_url[ \t]*\}\}")
_REQUEST_LINE_RE = re.compile(r"[ \t]*([A-Z]+)[ \t]+(\S.*)")
# Hurl 8.1.0 reads a response line as `HTTP`, an optional version from this list, blanks, and a status or `*`: a bare `HTTP`, `HTTP/2`
# or `HTTP/2.0 200` is a parse error there (checked against the pinned image, see references/hurl.md)
_RESPONSE_LINE_RE = re.compile(r"[ \t]*HTTP(?:/(?:1\.0|1\.1|2|3))?[ \t]+(?:\*|[0-9]+)[ \t]*(?:#.*)?")
_HTTP_START_RE = re.compile(r"[ \t]*HTTP(?:[/ \t#]|$)")            # anything else that opens like a response line
# Hurl: `[Name]`, blanks, an optional comment; leading blanks are spaces and tabs only, and the name is letters and digits with no blank
# inside the brackets
_SECTION_LINE_RE = re.compile(r"[ \t]*\[([A-Za-z0-9]+)\][ \t]*(?:#.*)?")
_SECTION_OPENING_RE = re.compile(r"\s*\[\s*([A-Za-z0-9]+)")        # how a line that is no clean header may still open like one
# A body of `file,<path>;`, a `name: file,<path>;` part of [Multipart] or [Form] and a `file,<path>;` predicate value in [Asserts]: Hurl reads
# the file named (the pinned image is given no --file-root, so it answers "Unauthorized file access" outside the file's own folder, and a
# file inside the run folder, the private role token file included, would be sent to the target); the plugin's Hurl runs do not support
# file values at all. A key may hold an escaped colon (`a\:b: file,...`), so the part and the predicate are matched anywhere in the line
# of those sections, not after one key shape; a quote or a word character before `file` (a JSON string, `profile,`) is no file value
_FILE_BODY_RE = re.compile(r"[ \t]*file[ \t]*,", re.I)
_FILE_VALUE_RE = re.compile(r"(?<![\w\"'`])file[ \t]*,", re.I)
_FILE_SECTIONS = ("multipart", "form", "asserts", "captures")
# the first characters of a body that follows a section's entries (a JSON object, XML, a backtick string, `base64,` or `hex,`):
# Hurl 8.1.0 tries a body before an entry, after `[Options]`, `[Cookies]` and `[BasicAuth]` too, with or without a blank line between.
# `{{` is no body: Hurl reads `{{name}}: value` as a cookie, so it stays an entry and is checked as one
_BODY_START_RE = re.compile(r"[ \t]*(?:\{(?!\{)|[<`]|(?:base64|hex)[ \t]*,)", re.I)
_OPTION_LINE_RE = re.compile(r"[ \t]*([A-Za-z0-9._-]+)[ \t]*:(.*)")
_REFERENCES_ONLY_RE = re.compile(r"\{\{[ \t]*[A-Za-z_][A-Za-z0-9_.-]*[ \t]*\}\}(?::\{\{[ \t]*[A-Za-z_][A-Za-z0-9_.-]*[ \t]*\}\})?")
_CAPTURE_BASE_RE = re.compile(r"[ \t]*base_url[ \t]*:")
_HEADER_LINE_RE = re.compile(r"[ \t]*[A-Za-z0-9_-]+[ \t]*:[ \t]")
_TEMPLATE_LINE_RE = re.compile(r"(\s*-\s+)(['\"]?)ignore:(.*?)\2\s*")


class Refused(Exception):
    """A Hurl file the guard's class model cannot cover: exit 4."""


# ---------------------------------------------------------------- Hurl files

def check_hurl(text: str) -> str:
    """`observe` or `mutate` for a Hurl file that may run; `Refused` for one that may not.

    The file is read line by line, as Hurl reads it (a line ends at a line feed). A request line is a method, white
    space and a URL: the method must be in `HURL_METHODS` and the URL must be `{{base_url}}` followed by `/`, `?` or
    the end of the URL, so no absolute URL, scheme-relative URL, other variable or user-info host can reach a
    request. A response line is `HTTP`, an optional version, and a status or `*`, as in Hurl 8.1.0.

    A section header is `[Name]`, blanks and an optional `#` comment, as in Hurl; the name must be one that Hurl accepts at that
    place (`HURL_REQUEST_SECTIONS` after a request line, `HURL_RESPONSE_SECTIONS` after a response line). A line that starts with
    `[` and is no clean header is a body line (a JSON array body such as `[{"id": 1}]`) when a request or a response is open,
    unless it opens like a header (`[Options`, `[ Options ]`, `[Options]x`): that is refused, so no header can hide the lines under
    it; before the first request it is refused whatever it holds. Hurl tries a section only where a body starts, so once a body is
    open a line such as `[3]` is a body line, while `[3]` as the first line of a body is refused (Hurl refuses it too); a line
    that holds a section name stays a header wherever it stands. A request line is read wherever it stands, body or not (Hurl
    starts a new entry at one). The file may still be refused by Hurl itself (it parses a whole file before it sends the first
    request); this function only decides what the plugin lets through. A body of `file,<path>;`, a `file,<path>;` value in `[Multipart]`,
    `[Form]`, `[Asserts]` or `[Captures]` (whatever the key spelling) are refused everywhere (the plugin's Hurl runs do not support file bodies). After the entries of `[Options]`, `[Cookies]` or
    `[BasicAuth]` a line that starts a body (`_BODY_START_RE`) ends the entries instead of being read as one.

    An `[Options]` key outside `HURL_ALLOWED_OPTIONS`, a capture named `base_url`, a line that starts with `--` and a literal
    credential in a request header, `[BasicAuth]` or `[Cookies]` (every value there is a `{{name}}` reference, as the masker cannot
    tell a session id from a locale) are refused. The class is `mutate` when any method is not GET, HEAD or OPTIONS."""
    if not isinstance(text, str) or len(text) > MAX_HURL_BYTES:
        raise Refused("a Hurl file is at most %d bytes of text" % MAX_HURL_BYTES)
    if text.startswith(chr(0xFEFF)):
        text = text[1:]
    section: Optional[str] = None
    place: Optional[str] = None             # None before the first request, then "request" or "response"
    headers = False
    body = False                            # a body is open: its lines (a nested `[3]`) are not section headers
    seen = False
    mutate = False
    for number, raw in enumerate(text.split("\n"), 1):
        line = raw[:-1] if raw.endswith("\r") else raw
        where = "line %d" % number
        if any(ord(c) < 32 and c != "\t" or ord(c) == 127 for c in line):
            raise Refused("%s holds a control character" % where)
        if line.strip().startswith("--"):
            raise Refused("%s looks like a command-line option: %s" % (where, plain_text(line.strip(), 60)))
        if _FILE_BODY_RE.match(line) or (section in _FILE_SECTIONS and _FILE_VALUE_RE.search(line)):
            raise Refused("%s: file bodies and file parts (file,<path>;) are not supported by the plugin's Hurl runs: %s"
                          % (where, plain_text(line.strip(), 60)))
        request = _REQUEST_LINE_RE.fullmatch(line)
        if _RESPONSE_LINE_RE.fullmatch(line) is not None:
            section, headers, place, body = None, False, "response", False
        elif _HTTP_START_RE.match(line) is not None:
            raise Refused("%s: a response line is HTTP, an optional version (HTTP/1.0, HTTP/1.1, HTTP/2, HTTP/3), blanks and a status "
                          "or *: %s" % (where, plain_text(line.strip(), 60)))
        elif request is not None:
            method, rest = request.group(1), request.group(2)
            if method not in HURL_METHODS:
                raise Refused("%s: the method %s is not allowed" % (where, plain_text(method, 20)))
            _check_hurl_url(rest, where)
            seen, section, headers, place, body = True, None, True, "request", False
            mutate = mutate or method not in HURL_OBSERVE_METHODS
        elif not line.strip():
            headers = False
        elif _SECTION_LINE_RE.fullmatch(line) is not None and \
                (not body or _SECTION_LINE_RE.fullmatch(line).group(1).lower() in _HURL_SECTION_NAMES):
            name = _SECTION_LINE_RE.fullmatch(line).group(1)
            valid = {"request": HURL_REQUEST_SECTIONS, "response": HURL_RESPONSE_SECTIONS}.get(place or "", ())
            if name not in valid:               # an unknown or lower-case name, or one from the other side: Hurl refuses it too
                raise Refused("%s: Hurl does not accept [%s] %s; accepted there: %s"
                              % (where, plain_text(name, 30), "before the first request" if place is None else "here",
                                 ", ".join("[%s]" % item for item in valid) or "none"))
            section, headers, body = name.lower(), False, False
        elif line.lstrip().startswith("["):
            opening = _SECTION_OPENING_RE.match(line)
            if opening is not None and opening.group(1).lower() in _HURL_SECTION_NAMES:    # a malformed header would hide the lines under it
                raise Refused("%s: a line that opens like a section header is a section header: %s" % (where, plain_text(line.strip(), 60)))
            if place is None:
                raise Refused("%s: a line that starts with '[' is a section header or a body, and no request is open: %s"
                              % (where, plain_text(line.strip(), 60)))
            section, headers, body = None, False, True      # a body line (a JSON array): its lines are not options or headers
        elif section in ("options", "basicauth", "cookies") and _BODY_START_RE.match(line) is not None:
            section, headers, body = None, False, True     # the body that follows the section's entries, not one of them
        elif section == "options":
            if line.lstrip().startswith("#"):
                continue
            option = _OPTION_LINE_RE.fullmatch(line)
            key = option.group(1) if option else ""
            if key not in HURL_ALLOWED_OPTIONS:                  # Hurl keys are case-sensitive: `Location` is no key
                raise Refused("%s: the option %s is not allowed in [Options]; allowed: %s"
                              % (where, plain_text(key or line.strip(), 40), ", ".join(HURL_ALLOWED_OPTIONS)))
        elif section == "captures" and _CAPTURE_BASE_RE.match(line):
            raise Refused("%s: a capture may not be named base_url" % where)
        elif section in ("basicauth", "cookies"):
            if line.lstrip().startswith("#"):
                continue
            entry = _OPTION_LINE_RE.fullmatch(line)                    # a literal name, a colon, a value
            value = entry.group(2).strip() if entry else ""
            plain = "%s: %s" % (entry.group(1), value) if entry else ""  # `sid : x` is `sid: x` to Hurl, not to the masker
            if section == "cookies" and ":" in value:                  # only [BasicAuth] takes {{user}}:{{password}}
                entry = None
            if entry is None or _REFERENCES_ONLY_RE.fullmatch(value) is None or mask_text_keep_refs(plain) != plain:
                raise Refused("%s: every line of [%s] is a literal name and a {{reference}}: use {{token}}"
                              % (where, "BasicAuth" if section == "basicauth" else "Cookies"))
        elif headers and _HEADER_LINE_RE.match(line):
            if mask_text_keep_refs(line) != line:
                raise Refused("%s: a request header holds a literal credential: use {{token}}" % where)
        elif not line.lstrip().startswith("#"):
            headers = False
            body = body or (place is not None and section is None)     # a line no rule above owns, with no section open: the body
    if not seen:
        raise Refused("the file holds no request")
    return "mutate" if mutate else "observe"


def _check_hurl_url(rest: str, where: str) -> None:
    found = _BASE_VAR_RE.match(rest)
    if found is None:
        raise Refused("%s: a request URL starts with {{base_url}}: %s" % (where, plain_text(rest.split(None, 1)[0], 60)))
    tail = rest[found.end():].split(None, 1)[0] if rest[found.end():][:1] not in ("", " ", "\t") else ""
    if tail and tail[0] not in "/?":
        raise Refused("%s: {{base_url}} is followed by '/', '?' or nothing" % where)
    if "@" in tail.split("/", 1)[0]:
        raise Refused("%s: a request URL carries user-info" % where)
    try:
        targets.check_path(re.split(r"[?#]", tail, 1)[0])          # the scope's own rule: no dot segment, encoded separator or `;`
    except TargetError as exc:
        raise Refused("%s: the request path %s" % (where, exc))


# ---------------------------------------------------------------- the sandbox, roles and the scope

def _sandbox(root: Path, run_id: str) -> Optional[dict]:
    """The run's sandbox state; None when the run has none (or it is stopped); Stop 5 when the file is damaged."""
    try:
        env = sandbox.load_env(root, run_id)
    except sandbox.SandboxError as exc:
        if exc.code == 5:
            raise Stop(5, str(exc))
        return None
    return None if env.get("stopped_at") else env


def _host_ports(env: Mapping[str, object]) -> Dict[str, Dict[str, int]]:
    services = env.get("services")
    result: Dict[str, Dict[str, int]] = {}
    if not isinstance(services, dict):
        raise Stop(5, "env.json holds no services")
    for name, ports in services.items():
        if not isinstance(ports, dict):
            raise Stop(5, "env.json: the ports of a service are not a mapping")
        for target, host in ports.items():
            if isinstance(host, bool) or not isinstance(host, int) or not 0 < host < 65536:
                raise Stop(5, "env.json: a published port is not a port number")
        result[str(name)] = {str(t): int(h) for t, h in ports.items()}
    return result


def _sandbox_base(root: Path, run_id: str, service: str, port: int) -> str:
    """The loopback URL of a sandbox service port; Stop 4 when the run has no such port."""
    env = _sandbox(root, run_id)
    host = _host_ports(env).get(service, {}).get(str(port)) if env is not None else None
    if host is None:
        raise Stop(4, NO_SANDBOX_PORT)
    return "http://%s:%d" % (sandbox.LOOPBACK, host)


def _judge(root: Path, run_id: str, flow: Optional[str] = None):
    """The guard's own judge for this run: what it allows is what the egress proxy lets through (patchable in tests)."""
    return scanrun.judge_for(root, run_id, flow)


class Aim:
    """Where one tool run is pointed: the URL the tool is given (`base`, no trailing slash), the route its container takes to it
    (`scanrun.Route`: the run's forwarder, or the egress proxy), and what `invocation.json` records (`service` and `port`, or `target`)."""

    def __init__(self, base: str, route: "scanrun.Route", service: Optional[str] = None, port: Optional[int] = None,
                 target: Optional[str] = None) -> None:
        self.base, self.route, self.service, self.port, self.target = base, route, service, port, target

    @property
    def names(self) -> Dict[str, object]:
        return {"service": self.service, "port": self.port, "target": self.target}

    def proxy_arguments(self, tool: str) -> List[str]:
        """The tool's own arguments that point it at the egress proxy: none for the run's sandbox, `PROXY_FLAGS[tool]` for a
        staging route. Stop 4 for a tool with no proxy option (refused before anything starts)."""
        if self.route.proxy is None:
            return []
        flags = PROXY_FLAGS.get(tool)
        if flags is None:
            raise Stop(4, "%s has no proxy option, so it cannot be sent to a host outside the run's sandbox: its container would have "
                          "no route (use the run's own sandbox, or another tool)" % tool)
        try:
            return list(flags(self.route.proxy))
        except ValueError as exc:
            raise Stop(5, "the egress proxy address is not usable: %s" % plain_text(str(exc), 120))


def _aim_target(root: Path, run_id: str, scope, value: str, action_class: str, flow: Optional[str] = None) -> Aim:
    """The route to `--target`: the run's sandbox (a loopback port it publishes) or the egress proxy for a host the guard allows
    for `action_class`. Stop 2 for a value that is no plain http(s) origin, 4 for a target with no route."""
    base, _host, _port = target_origin(value)
    route = scanrun.choose_route(root, run_id, scope, [base + "/"], action_class, _judge(root, run_id, flow))
    return Aim(base, route, target=value)


def _aim(root: Path, args: argparse.Namespace, scope, action_class: str) -> Aim:
    """Where `schemathesis` and `cats` aim: `--service` and `--port` (the run's sandbox) or `--target`."""
    target = getattr(args, "target", None)
    if target is not None:
        if args.port is not None:
            raise Stop(2, "--port goes with --service; --target is the whole address")
        return _aim_target(root, args.run, scope, target, action_class, cmdkit.flow_arg(getattr(args, "flow", None)))
    if args.service is None or args.port is None:
        raise Stop(2, "--service and --port go together (or pass --target URL)")
    base = _sandbox_base(root, args.run, args.service, args.port)
    return Aim(base, scanrun.Route("sandbox", "container:" + sandbox.forwarder_name(args.run), None), args.service, args.port)


def _role_token(scope, name: str, environ: Mapping[str, str]) -> str:
    """The token of the role `name` (`common.role_token`); Stop 2 names the role and the variable, never a value."""
    try:
        return role_token(scope, name, environ)
    except ValueError as exc:
        raise Stop(2, plain_text(str(exc), 200))


def _per_minute(scope, base: str) -> int:
    """Requests per minute a tool may send: the pace `common.pace_for` finds for `base` (the slowest covering target)."""
    return pace_for(scope, base).per_minute


# ---------------------------------------------------------------- files and folders

def _out_dir(run_dir: Path, tool: str, create: bool) -> Tuple[int, Path]:
    """The next `runs/<run>/api/<tool>/<n>/`; created only when `create` is set."""
    return cmdkit.out_dir(run_dir / "api" / tool, create)


def _write_invocation(folder: Path, tool: str, **names: object) -> None:
    write_json_atomic(folder / "invocation.json", {"schema": INVOCATION_SCHEMA, "tool": tool, **names})


def is_drafted(spec: Optional[Path]) -> bool:
    """Whether the JSON document at `spec` is a skeleton drafted from the app model (`x-deep-qa-draft: true` at its top level). Only a
    JSON document is recognised, read with the same byte cap as every spec; a YAML one, one over the cap, one that does not parse and
    one served by the target (`spec` None) are not, because the marker cannot be read there."""
    if spec is None or spec.suffix.lower() != ".json":
        return False
    try:
        with open(str(spec), "rb") as source:
            data = source.read(MAX_SPEC_BYTES + 1)
        if len(data) > MAX_SPEC_BYTES:
            return False
        document = loads_bounded(data.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(document, dict) and document.get(DRAFT_MARKER) is True


def _need_image(root: Path, tool: str, lock: dict, environ: Mapping[str, str]) -> None:
    code, _out, _err = RUNNER(["docker", "image", "inspect", provision.image_ref(tool, lock)],
                              env=provision._env(environ), cwd=str(root), timeout=60.0)
    if code != 0:
        raise Stop(4, "the %s image is missing: run provision.py install --tool %s (the human must agree)"
                   % (tool, tool))


# ---------------------------------------------------------------- running

class _Run:
    """One guarded tool run: the guard command and the places its private files go.

    `private` holds `(content, container path, suffix)`; `mounts` are the other mounts. `build(mounts)` returns the
    guard argv for the whole mount list, so a dry run and a real run share one construction."""

    def __init__(self, root: Path, args: argparse.Namespace, tool: str, folder: Path, env: Dict[str, str],
                 timeout: float, summary=None, reports: Sequence[str] = ()) -> None:
        self.root, self.args, self.tool, self.folder, self.env, self.timeout = root, args, tool, folder, env, timeout
        self.summary = summary          # called with the folder after the scrub: the keys it returns join the printed line
        self.reports = tuple(reports)   # globs of the files the tool writes when it ran: a non-zero exit with none of them is a failed run, not a result


def _launch(run: _Run, mounts: Sequence[Mount], private: Sequence[Tuple[bytes, str, str]], build,
            live: Optional["scanrun.Session"] = None) -> int:
    """Create the private files, run the guard command `build(all mounts)`, remove the files, print the result. `live` is the
    session of the run's route: it learns the guard's exit code, so a runner that raised leaves the container to be removed."""
    import contextlib
    with contextlib.ExitStack() as stack:
        extra = []
        for content, dst, suffix in private:
            extra.append(Mount(stack.enter_context(private_file(content, suffix=suffix)), dst, "ro"))
        argv = build(list(mounts) + extra)
        code, out, err = RUNNER(argv, env=run.env, cwd=str(run.root), timeout=run.timeout)
        if live is not None:
            live.code = code
    if code == 124:                       # the guard or the runner timed out: whatever container of this run still stands goes
        sandbox.remove_tool_containers(run.root, _run_of(run), RUNNER)
    with secrets_scrub.active(run.root):
        # what the target echoed (CATS and Hurl keep the token a 401 body repeats) is hidden in the tool's own files first
        cleaned = secrets_scrub.scrub_tree(run.folder, run.root)
        text = secrets_scrub.scrub("%s\n%s" % (out, err))
        err = secrets_scrub.scrub(err)
        extra = run.summary(run.folder) if run.summary is not None else {}
    (run.folder / "run.log").write_bytes(text.encode("utf-8", "replace")[:MAX_LOG_BYTES])
    secrets_scrub.note_removed(run.root, _run_of(run), "api", run.tool, cleaned)
    sys.stdout.write(json.dumps({"tool": run.tool, "out": str(run.folder), "exit": code, **cleaned.to_json(), **extra}) + "\n")
    if extra.get("coverage") == "reduced":
        import api_results
        _warn(api_results.coverage_warning(extra["answers"]))
    if not cleaned.ok:
        _warn("%s left a file that could not be cleaned of a secret value: %s" % (run.tool, ", ".join(cleaned.failed[:3])))
        return 5
    if code in GUARD_CODES:
        if code == 125:       # the guard keeps 125 for its own refusal: `docker run`'s engine error arrives as 123
            _warn("%s did not run (exit 125): the guard refused it: %s" % (run.tool, mask_text(err.strip()[-300:])))
        else:
            _warn("the guard did not run %s (exit %d): %s" % (run.tool, code, mask_text(err.strip()[-300:])))
        return code
    if code == scanrun.TOOL_RESERVED:
        _warn("%s exited with 123: the tool, or `docker run` (an engine error), exited with a code of 124 to 127, which the guard keeps for "
              "itself; the ledger has the real code: %s" % (run.tool, mask_text(err.strip()[-300:])))
    if run.reports and code != 0 and not any(list(run.folder.glob(pattern)) for pattern in run.reports):
        _warn("%s failed (exit %d) and wrote no report: %s" % (run.tool, code, mask_text(_first_failing_line(secrets_scrub.scrub(text)))))
        return 4
    return 0


_FAILING_LINE_RE = re.compile(r"error|fatal|exception|cannot|can't|unable|illegal|not support|unsupported|failed|denied|no such", re.IGNORECASE)


def _first_failing_line(log: str, limit: int = 200) -> str:
    """The first line of a tool's log that says what went wrong (an error word), else its first non-empty line; clipped. The caller scrubs and masks it."""
    lines = [line.strip() for line in log.splitlines() if line.strip()]
    if not lines:
        return "the log is empty"
    return plain_text(next((line for line in lines if _FAILING_LINE_RE.search(line)), lines[0]), limit)


def _show(argv: Sequence[str]) -> None:
    sys.stdout.write(json.dumps([w.replace(_PRIVATE, "<private>") for w in argv]) + "\n")


def _guard_env(environ: Mapping[str, str], **extra: str) -> Dict[str, str]:
    """The environment of the guard child: the caller's whole one, as the guard reads `${VAR}` of a scope `match` from it.
    The guard is this plugin's own code; a container gets only the variables `docker_argv` names with `-e NAME`."""
    env = dict(environ)
    env["DO_NOT_TRACK"] = "1"
    env.update(extra)
    return env


def _run_labels(run_id: str, tool: str) -> Dict[str, str]:
    """The labels every tool container carries, as `sandbox.py` labels its own: `status` lists it, `down` removes it, and the tool
    label lets `scanrun.session` remove this tool's container alone."""
    return scanrun.labels(run_id, tool)


def _run_of(run: "_Run") -> str:
    return str(getattr(run.args, "run"))


def _guard(root: Path, target: str, cls: str, run_id: str, command: Sequence[str], timeout: float,
           flow: Optional[str] = None) -> List[str]:
    """The guard command for `command` on the `api` surface (`common.guarded`)."""
    return guarded(root, target, cls, run_id, "api", timeout, command, cmdkit.flow_arg(flow))


def _private_stand_ins(private: Sequence[Tuple[bytes, str, str]]) -> List[Mount]:
    return [Mount(Path(_PRIVATE), dst, "ro") for _content, dst, _suffix in private]


def _dispatch(run: _Run, mounts: Sequence[Mount], private: Sequence[Tuple[bytes, str, str]], build, route: "scanrun.Route",
              lock: dict) -> int:
    """A dry run shows the command; a real run starts the egress proxy of a staging route, runs it with the route's network,
    and cleans up whatever the result (`scanrun.session`: the tool's container first, then the proxy and its networks).
    `build(all mounts, network)` is the guard command for that network."""
    if run.args.dry_run:
        _show(build(list(mounts) + _private_stand_ins(private), route.network))
        return 0
    with scanrun.session(run.root, _run_of(run), route, lock=lock, runner=RUNNER, tool=run.tool) as live:
        return _launch(run, mounts, private, lambda all_mounts: build(all_mounts, live.network), live)


# ---------------------------------------------------------------- schemathesis

def cmd_schemathesis(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = _need_run(root, args.run)
    lock = cmdkit.lock_or_stop()
    scope = _scope(root)
    aim = _aim(root, args, scope, ACTIVE_SCAN)
    base = aim.base
    proxy_arguments = aim.proxy_arguments(SCHEMATHESIS_TOOL)
    peers = [p for p in (args.peers or "").split(",") if p]
    if args.peers is not None and (len(peers) < 2 or len(set(peers)) != len(peers)):
        raise Stop(2, "--peers names at least two different roles")
    roles = list(dict.fromkeys(([args.role] if args.role else []) + peers))
    tokens = {name: _role_token(scope, name, environ) for name in roles}
    phases = [p for p in (args.phases or "").split(",") if p]
    if args.phases is not None and (not phases or any(p not in PHASES for p in phases)):
        raise Stop(2, "--phases is a comma-separated list of: %s" % ", ".join(PHASES))
    if args.checks is not None and _CHECKS_RE.fullmatch(args.checks) is None:
        raise Stop(2, "--checks is a comma-separated list of check names")
    if args.max_examples is not None and args.max_examples < 1:
        raise Stop(2, "--max-examples is at least 1")
    operations = list(dict.fromkeys(args.operation or []))
    if any(_OPERATION_RE.fullmatch(o) is None for o in operations):
        raise Stop(2, "--operation is 'METHOD /path', as the candidates name routes")
    mounts: List[Mount] = []
    drafted = False
    if args.spec is not None:
        spec = _file_arg(root, args.spec, "--spec", MAX_SPEC_BYTES)
        drafted = is_drafted(spec)
        name = _container_name(spec, "--spec")
        mounts.append(Mount(spec, "%s/%s" % (SPEC_DIR, name), "ro"))
        location, where = "%s/%s" % (SPEC_DIR, name), {"spec": _relative(root, spec)}
    else:
        if _SPEC_PATH_RE.fullmatch(args.spec_path) is None:
            raise Stop(2, "--spec-path is a path that starts with '/'")
        location, where = base + args.spec_path, {"spec_path": args.spec_path}
    dry = args.dry_run
    n, folder = _out_dir(run_dir, SCHEMATHESIS_TOOL, create=not dry)
    private: List[Tuple[bytes, str, str]] = []
    if roles:
        document = {"auth": [{"name": r, "fixedHeaders": [{"name": "Authorization", "value": "Bearer " + tokens[r]}]}
                             for r in roles]}
        private.append((json.dumps(document).encode("utf-8"), CONFIG_DIR + "/auth.json", ".json"))
    if peers:
        toml = '[auth.wfc]\npath = "%s/auth.json"\npeers = [%s]\n' % (CONFIG_DIR, ", ".join(json.dumps(p) for p in peers))
        if not dry:
            (folder / "schemathesis.toml").write_text(toml, encoding="utf-8")
        mounts.append(Mount(folder / "schemathesis.toml", CONFIG_DIR + "/schemathesis.toml", "ro"))
    mounts.append(Mount(folder, OUT_DIR, "rw"))
    arguments: List[str] = ["--config-file", CONFIG_DIR + "/schemathesis.toml"] if peers else []
    arguments += ["run", location, "-u", base, "--report", "json,ndjson,junit", "--report-dir", OUT_DIR,
                  "--rate-limit", "%d/m" % _per_minute(scope, base)]
    if roles and not peers:
        arguments += ["--auth-wfc", CONFIG_DIR + "/auth.json"]
    if args.role:
        arguments += ["--auth-wfc-user", args.role]
    for flag, value in (("--phases", args.phases), ("--checks", args.checks), ("--max-examples", args.max_examples),
                        ("--seed", args.seed)):
        if value is not None:
            arguments += [flag, str(value)]
    for operation in operations:
        arguments += ["--include-name", operation]
    arguments += proxy_arguments

    def build(all_mounts: Sequence[Mount], network: str) -> List[str]:
        command = provision.docker_argv(SCHEMATHESIS_TOOL, arguments, lock=lock, network=network, mounts=all_mounts,
                                        workdir=OUT_DIR, labels=_run_labels(args.run, SCHEMATHESIS_TOOL), dry_run=dry)
        return _guard(root, base + "/", ACTIVE_SCAN, args.run, command, SCAN_TIMEOUT, getattr(args, "flow", None))

    if not dry:
        _need_image(root, SCHEMATHESIS_TOOL, lock, environ)
        kind = {"spec_kind": SPEC_KIND_DRAFTED} if drafted else {}
        _write_invocation(folder, SCHEMATHESIS_TOOL, **aim.names, **where, role=args.role, peers=peers, **kind)
        _record_document(spec if args.spec is not None else None, folder)
    return _dispatch(_Run(root, args, SCHEMATHESIS_TOOL, folder, _guard_env(environ), SCAN_TIMEOUT, _schemathesis_summary(args, drafted)),
                     mounts, private, build, aim.route, lock)


def _record_document(spec: Optional[Path], folder: Path) -> None:
    """Keep a JSON spec the run ran against as `openapi.json` in its tool folder, so that `api_results.py candidates` can tell a 5xx the
    document declares from a failure. A copy that is already there is replaced, never kept: it is a document that some other run used,
    and `declared_5xx` would read it as this run's. A YAML spec is not converted, one the target serves (`--spec-path`, `spec` None)
    is not fetched and a JSON one over `MAX_SPEC_BYTES` is not copied: the folder then holds no `openapi.json`, and the reader says
    `openapi_document: not recorded` and declares nothing. The spec is read with the same byte cap as the reader."""
    target = folder / "openapi.json"
    try:
        os.unlink(str(target))                        # a file or a link (the link, not what it points at)
    except FileNotFoundError:
        pass
    except OSError:
        return                                        # a folder or a file that cannot be removed: the reader says `unreadable`
    if spec is None or spec.suffix.lower() != ".json":
        return
    with open(str(spec), "rb") as source:
        data = source.read(MAX_SPEC_BYTES + 1)
    if len(data) > MAX_SPEC_BYTES:
        return
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def _schemathesis_summary(args: argparse.Namespace, drafted: bool = False):
    """The tally a Schemathesis run prints when it ends (`answers` and `coverage`, read from the NDJSON of its own folder), so the
    share of 429 is in the result and not only in `run.log`. A seeded run is a replay, and it also prints `verdict`,
    `counts_as_attempt` and `failure_recorded` (`api_results.replay_verdict`): a replay that was mostly answered 429 is
    `inconclusive: rate limited` and no attempt, never a "not reproduced". A run of a drafted skeleton (`drafted`) also prints
    `"spec": "drafted"`, whether or not the run recorded an answer: it checked no response against a schema."""
    def summary(folder: Path) -> Dict[str, object]:
        import api_results                          # imported here: api_results imports this module for the Hurl gate
        found = api_results.answer_tally(folder)
        label: Dict[str, object] = {"spec": SPEC_KIND_DRAFTED} if drafted else {}
        if found is None:
            return label
        out: Dict[str, object] = {**label, "answers": found["answers"], "coverage": found["coverage"]}
        if args.seed is not None:
            out.update(api_results.replay_verdict(found["answers"], found["failed"]))
        return out
    return summary


def _relative(root: Path, path: Path) -> str:
    """The path as a later `--spec` reads it: relative to the project (`_file_arg` has already refused a file outside it)."""
    return path.relative_to(root.resolve()).as_posix()


# ---------------------------------------------------------------- cats

def _cats_dir(lock: dict, environ: Mapping[str, str], dry: bool) -> Path:
    """The folder of the installed CATS binary. A dry run shows the place the binary will be even before it is there."""
    try:
        return provision.release_path(CATS_TOOL, lock, environ).parent
    except (provision.NotInstalled, provision.IntegrityError) as exc:
        if not dry:
            raise Stop(4, "cats is not installed: run provision.py install --tool cats (the human must agree)")
        return provision.install_dir(CATS_TOOL, lock, environ)


def cmd_cats(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = _need_run(root, args.run)
    lock = cmdkit.lock_or_stop()
    scope = _scope(root)
    aim = _aim(root, args, scope, ACTIVE_SCAN)
    base = aim.base
    proxy_arguments = aim.proxy_arguments(CATS_TOOL)
    token = _role_token(scope, args.role, environ) if args.role else None
    spec = _file_arg(root, args.spec, "--spec", MAX_SPEC_BYTES)
    if is_drafted(spec):                            # before any folder is made or any image is looked for: nothing runs
        raise Stop(4, "CATS needs response schemas: a drafted skeleton has none (use a real spec, or Schemathesis, which runs and is labelled drafted)")
    name = _container_name(spec, "--spec")
    paths_list = [p for p in (args.paths or "").split(",") if p]
    if args.paths is not None and (not paths_list or any(_REQUEST_PATH_RE.fullmatch(p) is None for p in paths_list)):
        raise Stop(2, "--paths is a comma-separated list of paths that start with '/'")
    dry = args.dry_run
    cats_dir = _cats_dir(lock, environ, dry)
    n, folder = _out_dir(run_dir, CATS_TOOL, create=not dry)
    mounts = [Mount(cats_dir, CATS_DIR, "ro"), Mount(spec, "%s/%s" % (SPEC_DIR, name), "ro"),
              Mount(folder, OUT_DIR, "rw")]
    arguments = [CATS_DIR + "/cats", "-c", "%s/%s" % (SPEC_DIR, name), "-s", base, "--profile", "security",
                 "--skipFuzzers", ",".join(PAYLOAD_BOMB_FUZZERS), "--maxRequestsPerMinute",
                 str(_per_minute(scope, base)), "-o", OUT_DIR, "--reportFormat", "JUNIT", "--no-checkUpdate"]
    if paths_list:
        arguments += ["--paths", ",".join(paths_list)]
    if token is not None:
        arguments += ["-H", "Authorization=$$" + AUTH_ENV]
    arguments += proxy_arguments

    def build(all_mounts: Sequence[Mount], network: str) -> List[str]:
        command = provision.docker_argv(CATS_IMAGE, arguments, lock=lock, network=network, mounts=all_mounts,
                                        env_names=(AUTH_ENV,) if token is not None else (), workdir=OUT_DIR,
                                        labels=_run_labels(args.run, CATS_TOOL), dry_run=dry)
        return _guard(root, base + "/", ACTIVE_SCAN, args.run, command, SCAN_TIMEOUT, getattr(args, "flow", None))

    env = _guard_env(environ)
    if token is not None and not dry:
        env[AUTH_ENV] = "Bearer " + token
    names = dict(**aim.names, spec=_relative(root, spec), role=args.role, peers=[])
    if not dry:
        _need_image(root, CATS_IMAGE, lock, environ)
        _write_invocation(folder, CATS_TOOL, **names)
    code = _dispatch(_Run(root, args, CATS_TOOL, folder, env, SCAN_TIMEOUT, reports=CATS_REPORTS), mounts, [], build, aim.route, lock)
    if not dry and folder.is_dir():
        # CATS empties its report folder before it writes its own files (live run, CATS 15.6.0): write the invocation again
        _write_invocation(folder, CATS_TOOL, **names)
    return code


# ---------------------------------------------------------------- hurl

def target_origin(value: str) -> Tuple[str, str, int]:
    """`(base URL without a trailing slash, host, port)` of a `--target`; Stop 2 for anything but a plain http(s)
    origin."""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise Stop(2, "--target is not a URL")
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None \
            or parts.password is not None or parts.query or parts.fragment:
        raise Stop(2, "--target is an http(s) URL without user-info, query or fragment")
    return value.rstrip("/"), parts.hostname, port or (443 if parts.scheme == "https" else 80)


def on_sandbox(root: Path, run_id: str, host: str, port: int) -> bool:
    """Whether `host:port` is a published port of the run's own, running sandbox: a loopback host and one of the host ports of
    `env.json`. Stop 5 when `env.json` is damaged. Writes against a target are allowed only when this is true."""
    env_state = _sandbox(root, run_id)
    return env_state is not None and host in (sandbox.LOOPBACK, "localhost") \
        and port in {h for ports in _host_ports(env_state).values() for h in ports.values()}


def cmd_hurl(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = _need_run(root, args.run)
    lock = cmdkit.lock_or_stop()
    target_origin(args.target)
    files: List[Tuple[Path, str, bytes]] = []
    cls = "observe"
    for item in args.file:
        path = _file_arg(root, item, "--file", MAX_HURL_BYTES)
        name = _container_name(path, "--file")
        if any(name == other for _p, other, _b in files):
            raise Stop(2, "two --file names are the same: %s" % name)
        data = path.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise Stop(2, "%s is not UTF-8" % name)
        try:
            kind = check_hurl(text)
        except Refused as exc:
            raise Stop(4, "%s is refused: %s" % (name, exc))
        cls = "mutate" if kind == "mutate" else cls
        files.append((path, name, data))
    scope = _scope(root)
    aim = _aim_target(root, args.run, scope, args.target, cls,
                      cmdkit.flow_arg(getattr(args, "flow", None)))     # the sandbox's forwarder or the egress proxy, never `bridge`
    base = aim.base
    proxy_arguments = aim.proxy_arguments(HURL_TOOL)
    token = _role_token(scope, args.role, environ) if args.role else None
    delay_ms = -(-60000 // _per_minute(scope, base))               # Hurl waits this long before each request
    dry = args.dry_run
    n, folder = _out_dir(run_dir, HURL_TOOL, create=not dry)
    inputs = folder / "in"
    if not dry:
        os.mkdir(str(inputs), 0o755)
        for _path, name, data in files:
            (inputs / name).write_bytes(data)                      # the bytes that were checked are the bytes that run
    mounts = [Mount(inputs / name, "%s/%s" % (IN_DIR, name), "ro") for _path, name, _data in files]
    mounts.append(Mount(folder, OUT_DIR, "rw"))
    private: List[Tuple[bytes, str, str]] = []
    arguments = ["--test", "--jobs", "1", "--variable", "base_url=" + base, "--delay", str(delay_ms),
                 "--report-json", OUT_DIR]
    if token is not None:
        private.append((("token=%s\n" % token).encode("utf-8"), CONFIG_DIR + "/secrets.env", ".env"))
        arguments += ["--secrets-file", CONFIG_DIR + "/secrets.env"]
    arguments += proxy_arguments
    arguments += ["%s/%s" % (IN_DIR, name) for _path, name, _data in files]

    def build(all_mounts: Sequence[Mount], network: str) -> List[str]:
        command = provision.docker_argv(HURL_TOOL, arguments, lock=lock, network=network, mounts=all_mounts,
                                        workdir=OUT_DIR, labels=_run_labels(args.run, HURL_TOOL), dry_run=dry)
        return _guard(root, args.target, cls, args.run, command, HURL_TIMEOUT, getattr(args, "flow", None))

    if not dry:
        _need_image(root, HURL_TOOL, lock, environ)
        # `paths` are the project paths of the files, in the order of `spec`: two flow files of one name in different folders get
        # different candidate ids (`api_results` keys a failed assert by path and line)
        _write_invocation(folder, HURL_TOOL, **aim.names, spec=[name for _p, name, _d in files],
                          paths=[_relative(root, path) for path, _n, _d in files],
                          role=args.role, peers=[], cls=cls)
    return _dispatch(_Run(root, args, HURL_TOOL, folder, _guard_env(environ), HURL_TIMEOUT), mounts, private, build,
                     aim.route, lock)


# ---------------------------------------------------------------- HAR to OpenAPI

def _keep_templates(text: str, keep: Optional["re.Pattern[str]"]) -> Tuple[str, int, int]:
    """Turn `- ignore:<path>` into `- <path>` inside `x-path-templates` for every path that `keep` matches."""
    lines, inside, kept, ignored = [], False, 0, 0
    for line in text.split("\n"):
        if line.startswith("x-path-templates:"):
            inside = True
        elif inside and line and not line[0].isspace() and line[0] not in "-#":
            inside = False
        found = _TEMPLATE_LINE_RE.fullmatch(line.rstrip("\r")) if inside else None
        if found is not None:
            if keep is None or keep.search(found.group(3)):
                line = "%s%s%s%s" % (found.group(1), found.group(2), found.group(3), found.group(2))
                kept += 1
            else:
                ignored += 1
        lines.append(line)
    return "\n".join(lines), kept, ignored


def cmd_har2openapi(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = _need_run(root, args.run)
    lock = cmdkit.lock_or_stop()
    har = _file_arg(root, args.har, "--har", MAX_HAR_BYTES)
    try:
        prefix = urlsplit(args.prefix)
        valid = prefix.scheme in ("http", "https") and prefix.hostname and prefix.username is None \
            and not prefix.query and not prefix.fragment
    except ValueError:
        valid = False
    if not valid:
        raise Stop(2, "--prefix is an http(s) URL without user-info, query or fragment")
    keep = None
    if args.keep is not None:
        if len(args.keep) > 200:
            raise Stop(2, "--keep is a regular expression of at most 200 characters")
        try:
            keep = re.compile(args.keep)
        except re.error:
            raise Stop(2, "--keep is not a regular expression")
    try:
        binary = provision.bin_path(HAR_TOOL, HAR_TOOL, lock, environ)
    except (provision.NotInstalled, provision.IntegrityError):
        raise Stop(4, "mitmproxy2swagger is not installed: run provision.py install --tool mitmproxy2swagger "
                      "(the human must agree)")
    out_dir = run_dir / "api"
    os.makedirs(str(out_dir), mode=0o755, exist_ok=True)
    out = out_dir / "openapi-from-har.yml"
    # Never `-e`, `--examples`, `-hd` or `--headers`: they copy bodies and headers, which may hold tokens.
    command = [str(binary), "-i", str(har), "-o", str(out), "-p", args.prefix, "-f", "har"]
    env = provision._env(environ)
    for number in (1, 2):
        code, _stdout, err = RUNNER(command, env=env, cwd=str(out_dir), timeout=HAR_TIMEOUT)
        if code != 0 or not out.is_file():
            _warn("mitmproxy2swagger failed (exit %d) in pass %d: %s" % (code, number, secrets_scrub.scrub(err.strip()[-300:])))
            return 5
        if number == 1:
            text, kept, ignored = _keep_templates(out.read_text(encoding="utf-8"), keep)
            out.write_text(text, encoding="utf-8")
    outcome, _why = secrets_scrub.scrub_file(out, root)         # the draft names paths only, but a path may hold a value
    if outcome in ("removed", "failed"):
        _warn("the OpenAPI draft held a secret value and was removed" if outcome == "removed"
              else "the OpenAPI draft holds a secret value that could not be removed")
        return 5
    sys.stdout.write(json.dumps({"tool": HAR_TOOL, "out": str(out), "kept": kept, "ignored": ignored}) + "\n")
    return 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="api_cmd.py", description="API engines behind the guard.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name: str, help: str, func) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help, allow_abbrev=False)
        p.add_argument("--run", required=True)
        p.set_defaults(func=func)
        return p

    def aim_args(p: argparse.ArgumentParser) -> None:
        where = p.add_mutually_exclusive_group(required=True)
        where.add_argument("--target", metavar="URL", help="an http(s) origin: a port of the run's sandbox, or a host the guard allows "
                           "(reached through the egress proxy)")
        where.add_argument("--service", help="a service of the run's sandbox (with --port)")
        p.add_argument("--port", type=int, help="the service's container port, as sandbox.py ports lists it (with --service)")
        p.add_argument("--flow", metavar="FLOW", help="the flow whose human approval lets a production target run (`qa_guard.py approve grant --flow`); without a granted one a production run stays refused")

    p = command("schemathesis", "property-based API tests against the sandbox or a staging host", cmd_schemathesis)
    aim_args(p)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--spec", metavar="FILE", help="an OpenAPI file, relative to the project")
    group.add_argument("--spec-path", metavar="PATH", help="where the app serves its schema, such as /openapi.json")
    p.add_argument("--role", help="a role of scope.yml: every request carries its token")
    p.add_argument("--peers", metavar="A,B", help="two or more roles whose objects must stay private to each other")
    p.add_argument("--phases", metavar="LIST", help="examples, coverage, fuzzing, stateful")
    p.add_argument("--checks", metavar="LIST", help="check names, such as object_level_authorization")
    p.add_argument("--max-examples", type=int, metavar="N")
    p.add_argument("--seed", type=int, metavar="N")
    p.add_argument("--operation", action="append", metavar="NAME", help="'METHOD /path'; repeat for several")
    p.add_argument("--dry-run", action="store_true", help="print the guard command as JSON and create nothing")

    p = command("cats", "CATS contract fuzzing against the sandbox or a staging host", cmd_cats)
    aim_args(p)
    p.add_argument("--spec", required=True, metavar="FILE", help="an OpenAPI file, relative to the project")
    p.add_argument("--role", help="a role of scope.yml: every request carries its token")
    p.add_argument("--paths", metavar="LIST", help="only these contract paths, comma-separated")
    p.add_argument("--dry-run", action="store_true", help="print the guard command as JSON and create nothing")

    p = command("hurl", "run checked Hurl files against the sandbox or a staging host", cmd_hurl)
    p.add_argument("--target", required=True, metavar="URL", help="the origin the files call as {{base_url}}: a port of the run's "
                   "sandbox, or a host the guard allows (reached through the egress proxy)")
    p.add_argument("--file", required=True, action="append", metavar="FILE", help="a Hurl file; repeat for several")
    p.add_argument("--role", help="a role of scope.yml: its token is {{token}} in the files")
    p.add_argument("--flow", metavar="FLOW", help="the flow whose human approval lets a production target run (`qa_guard.py approve grant --flow`); without a granted one a production run stays refused")
    p.add_argument("--dry-run", action="store_true", help="print the guard command as JSON and create nothing")

    p = command("har2openapi", "an OpenAPI draft from a HAR file, with no examples or headers", cmd_har2openapi)
    p.add_argument("--har", required=True, metavar="FILE")
    p.add_argument("--prefix", required=True, metavar="URL", help="the API's base URL as the HAR file saw it")
    p.add_argument("--keep", metavar="REGEX", help="paths to keep; the default is every path")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {Refused: 4})


if __name__ == "__main__":
    sys.exit(main())
