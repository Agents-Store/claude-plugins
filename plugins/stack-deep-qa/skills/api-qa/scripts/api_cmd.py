"""The command layer of the api-qa surface: Schemathesis, CATS, Hurl, and HAR to OpenAPI.

`schemathesis` and `cats` run only against the run's local Compose sandbox in this version: `--service` and `--port`
must name a port in `runs/<run>/env.json`, the container joins the run's forwarder (`container:qa-<run>-fwd`) and
reaches the app on the same loopback URL as the host. Staging and production come with plan 3 (exit 4). `hurl`
checks every file before it runs (`check_hurl`): a request may only address `{{base_url}}`, an `[Options]` key outside
`HURL_ALLOWED_OPTIONS`, a redefinition of `base_url` and a method outside `HURL_METHODS` are refused, and the class of
the guard call follows the methods. The checked bytes are copied into the run folder and that copy is mounted.
`har2openapi` touches no network: it runs mitmproxy2swagger in two passes and never passes `-e`, `--examples` or
`--headers`, which would copy bodies and headers that may hold tokens.

Every network action is `qa_guard.py run` at the class it needs. Roles come from `scope.yml`: only the `token`
reference is read there and its value comes from the environment, never from a file in the project. The value
reaches a tool in a mode-0600 file outside `.deep-qa/` (WFC auth file, Hurl secrets file), or, for CATS, in the
environment of the guard child; argv, `invocation.json` and every log carry names only. Each real run writes into
`runs/<run>/api/<tool>/<n>/` and starts with `invocation.json`. `--dry-run` prints the guard command as a JSON list
and creates nothing.

Every tool container carries the run label (`deep-qa.run=<run>`, as `sandbox.py` labels its own), the guard gets `--timeout` a
little under the runner's so a timeout stops the container, and a run that ends in exit 124 removes the run's tool containers.

Exit codes: 0 the tool ran (its own exit code is in the printed JSON), 2 usage, 3 / 4 / 124 / 125 / 126 / 127 the
guard did not run the tool, 4 also a refused Hurl file, an installed tool or sandbox that is missing, 5 bad state.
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

from common import guard_argv, paths, write_json_atomic  # noqa: E402
from masking import mask_text, mask_text_keep_refs, plain_text  # noqa: E402,F401
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import qa_guard  # noqa: E402
import sandbox  # noqa: E402
from scope import DEFAULT_RATE, TargetError, match_targets  # noqa: E402
import targets  # noqa: E402
from secret_file import private_file  # noqa: E402
import secrets_scrub  # noqa: E402

# Every fuzzer of `cats list --fuzzers` at 15.6.0 whose name holds `VeryLarge`, or `Large` with `Headers`, `Values`
# or `Strings`: they send payloads whose size is the attack, not the input.
PAYLOAD_BOMB_FUZZERS: Tuple[str, ...] = (
    "LargeNumberOfRandomAlphanumericHeaders", "LargeNumberOfRandomHeaders", "VeryLargeDecimalsInNumericFields",
    "VeryLargeIntegersInNumericFields", "VeryLargeStringsInFields", "VeryLargeStringsInHeaders",
    "VeryLargeUnicodeStringsInFields", "VeryLargeUnicodeStringsInHeaders")
HURL_METHODS = ("GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE")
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
SANDBOX_ONLY = "active scans run in the local sandbox in this version; staging and production come with plan 3"
PHASES = ("examples", "coverage", "fuzzing", "stateful")
# `qa_guard.py run` refuses with 125 only, and its executor adds 124, 126 and 127; every other code is the tool's own
# (Hurl: 3 a runtime error, 4 a failed assertion; Schemathesis, CATS: 1 failures found) and is a result, not a refusal
GUARD_CODES = (124, 125, 126, 127)

SCHEMATHESIS_TOOL, CATS_TOOL, HURL_TOOL, HAR_TOOL, CATS_IMAGE = "schemathesis", "cats", "hurl", "mitmproxy2swagger", \
    "debian-slim"
INVOCATION_SCHEMA = "deep-qa/api-invocation@1"
SCAN_TIMEOUT = 3600.0
HURL_TIMEOUT = 1800.0
HAR_TIMEOUT = 600.0
MAX_SPEC_BYTES = 16 * 1024 * 1024
MAX_HURL_BYTES = 1024 * 1024
MAX_HAR_BYTES = 256 * 1024 * 1024
MAX_LOG_BYTES = 262144
CONFIG_DIR, SPEC_DIR, OUT_DIR, IN_DIR, CATS_DIR = "/cfg", "/spec", "/out", "/in", "/tools/cats"
AUTH_ENV = "DQ_AUTH"
_PRIVATE = "/tmp/<private>"          # shown as <private> by --dry-run; never a real path

RUNNER = provision.RUNNER            # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)
_ROLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", re.ASCII)
_VAR_REF_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}", re.ASCII)
_CHECKS_RE = re.compile(r"(?:all|[a-z][a-z0-9_]*(?:,[a-z][a-z0-9_]*)*)", re.ASCII)
_OPERATION_RE = re.compile(r"[A-Z]+ /[^\s]{0,298}", re.ASCII)
_SPEC_PATH_RE = re.compile(r"/[^\s#]{0,300}", re.ASCII)
_REQUEST_PATH_RE = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/{}-]{0,300}", re.ASCII)
_BASE_VAR_RE = re.compile(r"\{\{[ \t]*base_url[ \t]*\}\}")
_REQUEST_LINE_RE = re.compile(r"[ \t]*([A-Z]+)[ \t]+(\S.*)")
_RESPONSE_LINE_RE = re.compile(r"[ \t]*HTTP(?:/[0-9.]+)?(?:[ \t]+(?:\*|[0-9]+))?[ \t]*(?:#.*)?")
_SECTION_LINE_RE = re.compile(r"[ \t]*\[([A-Za-z0-9]+)\][ \t]*(?:#.*)?")      # Hurl: `[Name]`, blanks, an optional comment
_OPTION_LINE_RE = re.compile(r"[ \t]*([A-Za-z0-9._-]+)[ \t]*:(.*)")
_REFERENCES_ONLY_RE = re.compile(r"\{\{[ \t]*[A-Za-z_][A-Za-z0-9_.-]*[ \t]*\}\}(?::\{\{[ \t]*[A-Za-z_][A-Za-z0-9_.-]*[ \t]*\}\})?")
_CAPTURE_BASE_RE = re.compile(r"[ \t]*base_url[ \t]*:")
_HEADER_LINE_RE = re.compile(r"[ \t]*[A-Za-z0-9_-]+[ \t]*:[ \t]")
_TEMPLATE_LINE_RE = re.compile(r"(\s*-\s+)(['\"]?)ignore:(.*?)\2\s*")


class Refused(Exception):
    """A Hurl file the guard's class model cannot cover: exit 4."""


class Stop(Exception):
    """A command that cannot go on: carries the exit code."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _warn(text: str) -> None:
    sys.stderr.write("%s\n" % text)


# ---------------------------------------------------------------- Hurl files

def check_hurl(text: str) -> str:
    """`observe` or `mutate` for a Hurl file that may run; `Refused` for one that may not.

    The file is read line by line, as Hurl reads it (a line ends at a line feed). A request line is a method, white
    space and a URL: the method must be in `HURL_METHODS` and the URL must be `{{base_url}}` followed by `/`, `?` or
    the end of the URL, so no absolute URL, scheme-relative URL, other variable or user-info host can reach a
    request. A section header is `[Name]`, blanks and an optional `#` comment, as in Hurl; any other line that starts
    with `[` is refused. An `[Options]` key outside `HURL_ALLOWED_OPTIONS`, a capture named `base_url`, a line that
    starts with `--` and a literal credential in a request header, `[BasicAuth]` or `[Cookies]` (every value there is a `{{name}}` reference, as the masker cannot tell a session id from a locale) are
    refused. The class is `mutate` when any method is not GET, HEAD or OPTIONS."""
    if not isinstance(text, str) or len(text) > MAX_HURL_BYTES:
        raise Refused("a Hurl file is at most %d bytes of text" % MAX_HURL_BYTES)
    if text.startswith(chr(0xFEFF)):
        text = text[1:]
    section: Optional[str] = None
    headers = False
    seen = False
    mutate = False
    for number, raw in enumerate(text.split("\n"), 1):
        line = raw[:-1] if raw.endswith("\r") else raw
        where = "line %d" % number
        if any(ord(c) < 32 and c != "\t" or ord(c) == 127 for c in line):
            raise Refused("%s holds a control character" % where)
        if line.strip().startswith("--"):
            raise Refused("%s looks like a command-line option: %s" % (where, plain_text(line.strip(), 60)))
        request = _REQUEST_LINE_RE.fullmatch(line)
        if _RESPONSE_LINE_RE.fullmatch(line) is not None:
            section, headers = None, False
        elif request is not None:
            method, rest = request.group(1), request.group(2)
            if method not in HURL_METHODS:
                raise Refused("%s: the method %s is not allowed" % (where, plain_text(method, 20)))
            _check_hurl_url(rest, where)
            seen, section, headers = True, None, True
            mutate = mutate or method not in HURL_OBSERVE_METHODS
        elif not line.strip():
            headers = False
        elif _SECTION_LINE_RE.fullmatch(line) is not None:
            section, headers = _SECTION_LINE_RE.fullmatch(line).group(1).lower(), False
        elif line.lstrip().startswith("["):                      # a malformed header would hide the lines under it
            raise Refused("%s: a line that starts with '[' is a section header: %s" % (where, plain_text(line.strip(), 60)))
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
        raise Stop(4, SANDBOX_ONLY)
    return "http://%s:%d" % (sandbox.LOOPBACK, host)


def _scope(root: Path):
    try:
        return qa_guard.need_scope(root)
    except qa_guard.Exit as exc:
        raise Stop(exc.code, exc.message or "scope.yml is not usable")


def _role_token(scope, name: str, environ: Mapping[str, str]) -> str:
    """The token of the role `name`: the `${VAR}` reference is read from the scope, the value from the environment.
    Stop 2 names the role and the variable, never a value."""
    if _ROLE_RE.fullmatch(name) is None:
        raise Stop(2, "a role name holds letters, digits, '.', '_' and '-' only")
    role = next((r for r in scope.roles if r.get("name") == name), None)
    if role is None:
        raise Stop(2, "scope.yml has no role %s" % plain_text(name, 60))
    reference = role.get("token")
    found = _VAR_REF_RE.fullmatch(reference) if isinstance(reference, str) else None
    if found is None:
        raise Stop(2, "role %s has no token: add token: ${VAR} to it in scope.yml" % name)
    value = environ.get(found.group(1), "")
    if not value:
        raise Stop(2, "role %s: the environment variable %s is not set" % (name, found.group(1)))
    if any(c in value for c in "\r\n\x00"):
        raise Stop(2, "role %s: %s holds a line break, which no header or file can carry" % (name, found.group(1)))
    return value


def _per_minute(scope, base: str) -> int:
    """Requests per minute a tool may send: the slowest rate of the scope targets that cover `base`."""
    try:
        rates = [t.rate.rps for t in match_targets(scope, base)]
    except TargetError:
        rates = []
    return max(1, int(min(rates or [DEFAULT_RATE.rps]) * 60))


# ---------------------------------------------------------------- files and folders

def _file_arg(root: Path, value: str, what: str, limit: int) -> Path:
    path = (root / value).resolve()
    if not path.is_file():
        raise Stop(2, "%s is not a file: %s" % (what, plain_text(value, 80)))
    if path.stat().st_size > limit:
        raise Stop(2, "%s is larger than %d bytes" % (what, limit))
    return path


def _container_name(path: Path, what: str) -> str:
    if _NAME_RE.fullmatch(path.name) is None:
        raise Stop(2, "%s has a name the container cannot take: rename %s" % (what, plain_text(path.name, 60)))
    return path.name


def _need_run(root: Path, run_id: str) -> Path:
    folder = paths.run_dir(root, run_id)
    if not folder.is_dir():
        raise Stop(2, "no such run: start one with state.py new-run")
    return folder


def _out_dir(run_dir: Path, tool: str, create: bool) -> Tuple[int, Path]:
    """The next `runs/<run>/api/<tool>/<n>/`; created only when `create` is set."""
    base = run_dir / "api" / tool
    taken = [int(p.name) for p in base.iterdir() if p.name.isdigit()] if base.is_dir() else []
    n = max(taken, default=0) + 1
    if create:
        os.makedirs(str(base), mode=0o755, exist_ok=True)
        while True:
            try:
                os.mkdir(str(base / str(n)), 0o755)
                break
            except FileExistsError:
                n += 1
    return n, base / str(n)


def _write_invocation(folder: Path, tool: str, **names: object) -> None:
    write_json_atomic(folder / "invocation.json", {"schema": INVOCATION_SCHEMA, "tool": tool, **names})


def _need_image(root: Path, tool: str, lock: dict, environ: Mapping[str, str]) -> None:
    code, _out, _err = RUNNER(["docker", "image", "inspect", provision.image_ref(tool, lock)],
                              env=provision._env(environ), cwd=str(root), timeout=60.0)
    if code != 0:
        raise Stop(4, "the %s image is missing: run provision.py install --tool %s (the human must agree)"
                   % (tool, tool))


def _lock() -> dict:
    try:
        return provision.load_lock()
    except provision.IntegrityError as exc:
        raise Stop(5, "tools.lock.json: %s" % exc)


# ---------------------------------------------------------------- running

class _Run:
    """One guarded tool run: the guard command and the places its private files go.

    `private` holds `(content, container path, suffix)`; `mounts` are the other mounts. `build(mounts)` returns the
    guard argv for the whole mount list, so a dry run and a real run share one construction."""

    def __init__(self, root: Path, args: argparse.Namespace, tool: str, folder: Path, env: Dict[str, str],
                 timeout: float) -> None:
        self.root, self.args, self.tool, self.folder, self.env, self.timeout = root, args, tool, folder, env, timeout


def _launch(run: _Run, mounts: Sequence[Mount], private: Sequence[Tuple[bytes, str, str]], build) -> int:
    """Create the private files, run the guard command `build(all mounts)`, remove the files, print the result."""
    import contextlib
    with contextlib.ExitStack() as stack:
        extra = []
        for content, dst, suffix in private:
            extra.append(Mount(stack.enter_context(private_file(content, suffix=suffix)), dst, "ro"))
        argv = build(list(mounts) + extra)
        code, out, err = RUNNER(argv, env=run.env, cwd=str(run.root), timeout=run.timeout)
    if code == 124:                       # the guard or the runner timed out: whatever container of this run still stands goes
        sandbox.remove_tool_containers(run.root, _run_of(run), RUNNER)
    with secrets_scrub.active(run.root):
        # what the target echoed (CATS and Hurl keep the token a 401 body repeats) is hidden in the tool's own files first
        cleaned = secrets_scrub.scrub_tree(run.folder, run.root)
        text = secrets_scrub.scrub("%s\n%s" % (out, err))
        err = secrets_scrub.scrub(err)
    (run.folder / "run.log").write_bytes(text.encode("utf-8", "replace")[:MAX_LOG_BYTES])
    secrets_scrub.note_removed(run.root, _run_of(run), "api", run.tool, cleaned)
    sys.stdout.write(json.dumps({"tool": run.tool, "out": str(run.folder), "exit": code, **cleaned.to_json()}) + "\n")
    if not cleaned.ok:
        _warn("%s left a file that could not be cleaned of a secret value: %s" % (run.tool, ", ".join(cleaned.failed[:3])))
        return 5
    if code in GUARD_CODES:
        if code == 125:       # the guard's refusal and `docker run`'s own exit for an engine error are the same number
            _warn("%s did not run (exit 125): the guard refused it, or the Docker engine could not start the container: %s"
                  % (run.tool, mask_text(err.strip()[-300:])))
        else:
            _warn("the guard did not run %s (exit %d): %s" % (run.tool, code, mask_text(err.strip()[-300:])))
        return code
    return 0


def _show(argv: Sequence[str]) -> None:
    sys.stdout.write(json.dumps([w.replace(_PRIVATE, "<private>") for w in argv]) + "\n")


def _guard_env(environ: Mapping[str, str], **extra: str) -> Dict[str, str]:
    """The environment of the guard child: the caller's whole one, as the guard reads `${VAR}` of a scope `match` from it.
    The guard is this plugin's own code; a container gets only the variables `docker_argv` names with `-e NAME`."""
    env = dict(environ)
    env["DO_NOT_TRACK"] = "1"
    env.update(extra)
    return env


def _run_labels(run_id: str) -> Dict[str, str]:
    """The label every tool container carries, as `sandbox.py` labels its own: `status` lists it and `down` removes it."""
    return {sandbox.LABEL: run_id}


def _run_of(run: "_Run") -> str:
    return str(getattr(run.args, "run"))


GUARD_SLACK = 30.0       # the guard's own timeout is this much under the runner's: the guard stops the tool, not the runner


def _guard(root: Path, target: str, cls: str, run_id: str, command: Sequence[str], timeout: float) -> List[str]:
    """The guard command for `command`. `--timeout` (a little under the runner's) makes the guard stop the process group,
    and so `docker run` forwards the stop to its container; killing the guard alone would leave the container scanning."""
    return guard_argv("--root", str(root), "run", "--target", target, "--class", cls, "--run", run_id,
                      "--surface", "api", "--timeout", "%d" % max(1, int(timeout - GUARD_SLACK)), "--", *command)


def _private_stand_ins(private: Sequence[Tuple[bytes, str, str]]) -> List[Mount]:
    return [Mount(Path(_PRIVATE), dst, "ro") for _content, dst, _suffix in private]


def _dispatch(run: _Run, mounts: Sequence[Mount], private: Sequence[Tuple[bytes, str, str]], build) -> int:
    if run.args.dry_run:
        _show(build(list(mounts) + _private_stand_ins(private)))
        return 0
    return _launch(run, mounts, private, build)


# ---------------------------------------------------------------- schemathesis

def cmd_schemathesis(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = _need_run(root, args.run)
    lock = _lock()
    base = _sandbox_base(root, args.run, args.service, args.port)
    scope = _scope(root)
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
    if args.spec is not None:
        spec = _file_arg(root, args.spec, "--spec", MAX_SPEC_BYTES)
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
    network = "container:" + sandbox.forwarder_name(args.run)

    def build(all_mounts: Sequence[Mount]) -> List[str]:
        command = provision.docker_argv(SCHEMATHESIS_TOOL, arguments, lock=lock, network=network, mounts=all_mounts,
                                        workdir=OUT_DIR, labels=_run_labels(args.run))
        return _guard(root, base + "/", "active-scan", args.run, command, SCAN_TIMEOUT)

    if not dry:
        _need_image(root, SCHEMATHESIS_TOOL, lock, environ)
        _write_invocation(folder, SCHEMATHESIS_TOOL, service=args.service, port=args.port, **where,
                          role=args.role, peers=peers)
    return _dispatch(_Run(root, args, SCHEMATHESIS_TOOL, folder, _guard_env(environ), SCAN_TIMEOUT),
                     mounts, private, build)


def _relative(root: Path, path: Path) -> str:
    """The path as a later `--spec` reads it: relative to the project inside it, absolute outside it."""
    try:
        return path.relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path)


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
    lock = _lock()
    base = _sandbox_base(root, args.run, args.service, args.port)
    scope = _scope(root)
    token = _role_token(scope, args.role, environ) if args.role else None
    spec = _file_arg(root, args.spec, "--spec", MAX_SPEC_BYTES)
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
    network = "container:" + sandbox.forwarder_name(args.run)

    def build(all_mounts: Sequence[Mount]) -> List[str]:
        command = provision.docker_argv(CATS_IMAGE, arguments, lock=lock, network=network, mounts=all_mounts,
                                        env_names=(AUTH_ENV,) if token is not None else (), workdir=OUT_DIR,
                                        labels=_run_labels(args.run))
        return _guard(root, base + "/", "active-scan", args.run, command, SCAN_TIMEOUT)

    env = _guard_env(environ)
    if token is not None and not dry:
        env[AUTH_ENV] = "Bearer " + token
    names = dict(service=args.service, port=args.port, spec=_relative(root, spec), role=args.role, peers=[])
    if not dry:
        _need_image(root, CATS_IMAGE, lock, environ)
        _write_invocation(folder, CATS_TOOL, **names)
    code = _dispatch(_Run(root, args, CATS_TOOL, folder, env, SCAN_TIMEOUT), mounts, [], build)
    if not dry and folder.is_dir():
        # CATS empties its report folder before it writes its own files (live run, CATS 15.6.0): write the invocation again
        _write_invocation(folder, CATS_TOOL, **names)
    return code


# ---------------------------------------------------------------- hurl

def _hurl_target(value: str) -> Tuple[str, str, int]:
    """`(base URL without a trailing slash, host, port)` of a Hurl target; Stop 2 for anything but a plain http(s)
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


def cmd_hurl(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = _need_run(root, args.run)
    lock = _lock()
    base, host, port = _hurl_target(args.target)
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
    token = _role_token(scope, args.role, environ) if args.role else None
    delay_ms = -(-60000 // _per_minute(scope, base))               # Hurl waits this long before each request
    env_state = _sandbox(root, args.run)
    on_sandbox = env_state is not None and host in (sandbox.LOOPBACK, "localhost") \
        and port in {h for ports in _host_ports(env_state).values() for h in ports.values()}
    network = "container:" + sandbox.forwarder_name(args.run) if on_sandbox else "bridge"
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
    arguments += ["%s/%s" % (IN_DIR, name) for _path, name, _data in files]

    def build(all_mounts: Sequence[Mount]) -> List[str]:
        command = provision.docker_argv(HURL_TOOL, arguments, lock=lock, network=network, mounts=all_mounts,
                                        workdir=OUT_DIR, labels=_run_labels(args.run))
        return _guard(root, args.target, cls, args.run, command, HURL_TIMEOUT)

    if not dry:
        _need_image(root, HURL_TOOL, lock, environ)
        _write_invocation(folder, HURL_TOOL, service=None, port=None, spec=[name for _p, name, _d in files],
                          role=args.role, peers=[], target=args.target, cls=cls)
    return _dispatch(_Run(root, args, HURL_TOOL, folder, _guard_env(environ), HURL_TIMEOUT), mounts, private, build)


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
    lock = _lock()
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

    def sandbox_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--service", required=True, help="a service of the run's sandbox")
        p.add_argument("--port", required=True, type=int, help="the service's container port, as sandbox.py ports lists it")

    p = command("schemathesis", "property-based API tests against the sandbox", cmd_schemathesis)
    sandbox_args(p)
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

    p = command("cats", "CATS contract fuzzing against the sandbox", cmd_cats)
    sandbox_args(p)
    p.add_argument("--spec", required=True, metavar="FILE", help="an OpenAPI file, relative to the project")
    p.add_argument("--role", help="a role of scope.yml: every request carries its token")
    p.add_argument("--paths", metavar="LIST", help="only these contract paths, comma-separated")
    p.add_argument("--dry-run", action="store_true", help="print the guard command as JSON and create nothing")

    p = command("hurl", "run checked Hurl files", cmd_hurl)
    p.add_argument("--target", required=True, metavar="URL", help="the origin the files call as {{base_url}}")
    p.add_argument("--file", required=True, action="append", metavar="FILE", help="a Hurl file; repeat for several")
    p.add_argument("--role", help="a role of scope.yml: its token is {{token}} in the files")
    p.add_argument("--dry-run", action="store_true", help="print the guard command as JSON and create nothing")

    p = command("har2openapi", "an OpenAPI draft from a HAR file, with no examples or headers", cmd_har2openapi)
    p.add_argument("--har", required=True, metavar="FILE")
    p.add_argument("--prefix", required=True, metavar="URL", help="the API's base URL as the HAR file saw it")
    p.add_argument("--keep", metavar="REGEX", help="paths to keep; the default is every path")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    try:
        if not root.is_dir():
            raise Stop(2, "--root is not a directory")
        paths.check_state_dir(root)
        with secrets_scrub.active(root):
            return int(args.func(args, root, os.environ))
    except Stop as exc:
        _warn(exc.message)
        return exc.code
    except Refused as exc:
        _warn(str(exc))
        return 4
    except paths.StateDirError as exc:
        _warn(str(exc))
        return 5
    except ValueError as exc:
        _warn(str(exc))
        return 2
    except OSError as exc:
        _warn("cannot read or write state: %s" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
