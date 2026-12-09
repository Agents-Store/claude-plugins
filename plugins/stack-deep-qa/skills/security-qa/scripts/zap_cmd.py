"""OWASP ZAP through its Automation Framework: one plan, one container, behind the guard and the scanner network.

`zap_cmd.py zap --run R --target URL` writes a plan (`plan_yaml`) into `runs/<run>/dast/zap/<n>/`, mounts that folder at
`/zap/work` and runs `zap.sh -silent -notel -cmd -autorun` in the pinned image, as `provision.docker_argv` builds it
(read-only root, no capabilities, at most 4 CPUs and 6 GB, the run label `deep-qa.run=<run>` and `deep-qa.tool=zap`).
The plan always ends with two reports: `report.json` (the `traditional-json-plus` template, with every request and
response) and `report.sarif.json` (`sarif-json`). `dast_import.py` turns them into `DAST-` candidates.

The network is the control, the guard the door. The one `qa_guard.py run` carries `--target URL --class active-scan
--surface security` (ZAP is always `active-scan`: even a passive plan crawls), and the plan names that origin only: its
context, its OpenAPI import (`targetUrl` is the guarded target whatever the spec's `servers` say) and its GraphQL endpoint
(both must be on that origin). A plan holds one origin; another origin is another run. The container never gets `bridge`:

- a local target (a loopback address that is one of the run's sandbox ports) is reached through the run's forwarder,
  `--network container:qa-<run>-fwd`, with no proxy;
- any other host goes through the run's egress proxy: `egress.allowed_for` keeps the `host:port` pairs the guard allows
  for `active-scan`, `egress.start` starts Squid for exactly those, the container joins `qa-<run>_egress_in` and the plan's
  `env.proxy` points at `qa-<run>-egress:3128`. The proxy and its networks are removed when the run ends, whatever its result.

Pace: the scope's rate for the target (`common.rate_for`) sets the active scan's `threadPerHost` (1 or 2) and `delayInMs`
(never faster than the scope), and a global per-host cap of the Network add-on (`network.ratelimit`, whole requests per
second) backs it for every job, the spiders and the OpenAPI import included. That cap cannot go below 1 request a second, so
a target whose scope rate is under 1 a second is refused: exit 4, a ledger note `{"scanner": "zap", "status": "refused",
"skipped": reason}`, no plan and no container. Raise the rate of that target in scope.yml, or use Nuclei.

Secrets: ZAP reads its authentication header only from its process environment. `--role ROLE` puts
`ZAP_AUTH_HEADER_VALUE=Bearer <token>` and `ZAP_AUTH_HEADER_SITE=<target host>` into a private file (mode 0600, outside
`.deep-qa/`) that `docker run --env-file` reads; the file is removed when the run ends. Nothing secret is on a command line,
in the plan or in `invocation.json`. What the target echoed (a token in a response body) is hidden by value in the run's
folder after the run (`secrets_scrub.scrub_tree`).

No add-on is installed or updated (`-addonupdate`, `-addoninstall` are never passed), nothing calls home (`-silent -notel`),
and ZAP's exit code is plan health, not findings: 0 clean, 1 an error in the plan, 2 warnings. The ledger note of a run is
`{"scanner": "zap", "status", "exit", "results", "seconds"}` (`status` `failed` for no report or another exit code).
`--ajax` adds the AJAX spider, which needs Firefox in the image and an executable home folder (it unpacks a browser driver
there and runs it; with the usual `noexec` memory folder it finds no URL and reports no error): the home folder is
mounted `exec` for that run and for no other. It is off by default.

Exit codes: 0 the run finished (its own exit code is in the printed JSON), 2 usage, 4 the target has no route or the image is
missing, 5 bad state or a file that could not be cleaned of a secret, 124/125/126/127 as the guard reports them.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import json
import os
import re
import time
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import Rate, guarded, paths, rate_for, role_token, write_json_atomic  # noqa: E402
from masking import mask_text, plain_text  # noqa: E402
import dast_import  # noqa: E402
import egress  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import qa_guard  # noqa: E402
import sandbox  # noqa: E402
import secrets_scrub  # noqa: E402
from secret_file import private_file  # noqa: E402
import static_scan  # noqa: E402

ZAP_TOOL = "zap"
SURFACE = "security"
ACTION_CLASS = "active-scan"
MODES = ("baseline", "full")
DEFAULT_MINUTES = {"baseline": 10, "full": 30}
MAX_MINUTES = 240
WORK_DIR = "/zap/work"                  # not /zap/wrk: the guard reads `wrk` as the load tool of that name
SPEC_DIR = "/spec"
HOME_DIR = "/zap-home/.ZAP"
PLAN_NAME = "plan.yaml"
JSON_REPORT = "report"                  # the report job appends `.json`
SARIF_REPORT = "report.sarif"           # ... and `.json`: report.sarif.json
HEAP = "-Xmx3g"                         # the image sizes the heap from the host's memory, not the container's limit
CONTEXT = "target"
INVOCATION_SCHEMA = "deep-qa/dast-invocation@1"
AUTH_VALUE_ENV = "ZAP_AUTH_HEADER_VALUE"
AUTH_SITE_ENV = "ZAP_AUTH_HEADER_SITE"
LOOPBACK_NAMES = (sandbox.LOOPBACK, "localhost")
MIN_PER_MINUTE = 60                     # the Network add-on's cap is whole requests per second: a slower scope is refused (ruling E1)
PLAN_MARGIN_MINUTES = 5                 # the plan's hard stop is this long after its jobs' own caps
RUNNER_MARGIN_SECONDS = 180.0           # the runner waits this long after the plan's hard stop
MAX_SPEC_BYTES = 16 * 1024 * 1024
MAX_LOG_BYTES = 262144
PLAN_EXIT_CODES = (0, 1, 2)             # ZAP: clean, an error in the plan, warnings
GUARD_CODES = (124, 125, 126, 127)

RUNNER = provision.RUNNER               # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)

_PATH_CHARS_RE = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*", re.ASCII)
_HOST_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", re.ASCII)
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)
_PLAIN_RE = re.compile(r"[A-Za-z0-9_./-]+", re.ASCII)
_RESERVED = frozenset(("true", "false", "null", "yes", "no", "on", "off", "y", "n"))
_NUMBER_RE = re.compile(r"[-+]?[0-9][0-9._eE+-]*", re.ASCII)


class Stop(Exception):
    """A command that cannot go on: carries the exit code."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _warn(text: str) -> None:
    sys.stderr.write("%s\n" % text)


# ---------------------------------------------------------------- URLs

def _split(url: object, what: str) -> Tuple[str, str, Optional[int], str]:
    """`(scheme, host, port, path)` of a plain http(s) URL (user-info, query and fragment refused); ValueError otherwise.
    The host is lower case, the port is None when it is the scheme's default, the path starts with `/`."""
    if not isinstance(url, str) or not url or len(url) > 2000 or any(ord(c) < 33 or ord(c) > 126 for c in url) or "\"" in url \
            or "\\" in url:
        raise ValueError("%s is an http(s) URL of plain characters" % what)
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ValueError("%s is not a URL" % what) from None
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host or parts.username is not None or parts.password is not None \
            or parts.query or parts.fragment or "?" in url or "#" in url or "@" in parts.netloc \
            or _HOST_RE.fullmatch(host) is None:
        raise ValueError("%s is an http(s) URL with a host name or IPv4 address, and no user-info, query or fragment" % what)
    path = parts.path or "/"
    if _PATH_CHARS_RE.fullmatch(path) is None:
        raise ValueError("%s has a path with characters a plan cannot carry" % what)
    default = 443 if parts.scheme == "https" else 80
    return parts.scheme, host.lower(), None if port in (None, default) else port, path


def _origin(url: str, what: str) -> Tuple[str, str, int]:
    scheme, host, port, _path = _split(url, what)
    return scheme, host, port or (443 if scheme == "https" else 80)


def _show(scheme: str, host: str, port: Optional[int], path: str) -> str:
    return "%s://%s%s%s" % (scheme, host, ":%d" % port if port else "", path)


def _same_origin(url: str, target: str, what: str) -> str:
    """`url` normalised, when it is on the origin of `target`; ValueError otherwise."""
    if _origin(url, what) != _origin(target, "the target"):
        raise ValueError("%s must be on the target's own origin: the guard allows that origin and no other" % what)
    return _show(*_split(url, what))


# ---------------------------------------------------------------- the plan

def _scalar(value: object) -> str:
    """One YAML scalar in the plugin's strict subset: a plain token only when it cannot be read as another type."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    if _PLAIN_RE.fullmatch(text) and text.lower() not in _RESERVED and not _NUMBER_RE.fullmatch(text) \
            and not text.startswith("-"):
        return text
    return json.dumps(text)


class _Out:
    def __init__(self) -> None:
        self.lines: List[str] = []

    def add(self, depth: int, text: str) -> None:
        self.lines.append("  " * depth + text)

    def mapping(self, depth: int, values: Mapping[str, object], first_dash: bool = False) -> None:
        for number, (key, value) in enumerate(values.items()):
            lead = "- " if first_dash and number == 0 else ("  " if first_dash else "")
            self.add(depth, "%s%s: %s" % (lead, key, _scalar(value)))


def budget(mode: str, ajax: bool, minutes: Optional[int]) -> Dict[str, int]:
    """The caps of one plan, in minutes (`plan_seconds` in seconds): the jobs share `minutes`, and the plan's own hard stop
    comes `PLAN_MARGIN_MINUTES` after them, so it is never what ends a normal run (reports are the last job)."""
    if mode not in MODES:
        raise ValueError("mode is one of %s" % ", ".join(MODES))
    total = DEFAULT_MINUTES[mode] if minutes is None else minutes
    if isinstance(total, bool) or not isinstance(total, int) or not 1 <= total <= MAX_MINUTES:
        raise ValueError("the time budget is 1 to %d minutes" % MAX_MINUTES)
    spider = max(1, total // 5)
    ajax_minutes = max(1, total // 5) if ajax else 0
    passive = max(1, min(5, total // 10))
    active = max(1, total - spider - ajax_minutes - passive) if mode == "full" else 0
    spent = spider + ajax_minutes + passive + active
    return {"spider": spider, "ajax": ajax_minutes, "passive": passive, "active": active, "total": spent,
            "plan_seconds": (spent + PLAN_MARGIN_MINUTES) * 60}


def pacing(rate: Rate) -> Tuple[int, int]:
    """`(threads, delay in ms)` of the active scan: each thread waits `delay` between its requests, so the pace is
    `threads * 60000 / delay` a minute and never above the rate."""
    threads = 1 if rate.per_minute < 120 else 2
    return threads, -(-threads * 60000 // rate.per_minute)


def _proxy_parts(proxy: str) -> Tuple[str, int]:
    try:
        parts = urlsplit(proxy)
        port = parts.port
    except ValueError:
        raise ValueError("the proxy is http://host:port") from None
    if parts.scheme != "http" or not parts.hostname or port is None or parts.username is not None or parts.path not in ("", "/") \
            or parts.query or parts.fragment or _HOST_RE.fullmatch(parts.hostname) is None:
        raise ValueError("the proxy is http://host:port")
    return parts.hostname, port


def plan_yaml(targets: Sequence[str], *, mode: str, openapi: Optional[str], graphql: Optional[str], rate: Rate, auth: bool,
              proxy: Optional[str], ajax: bool = False, max_minutes: Optional[int] = None) -> str:
    """The Automation Framework plan for `targets`, which are URLs of one origin (ValueError for none or for several).

    `mode` is `baseline` (OpenAPI and GraphQL imports, spider, AJAX spider when `ajax`, passive-scan wait, reports) or `full`
    (plus an active scan). `openapi` is a container path (`/spec/<file>`) or a URL on the target's origin; `graphql` is the
    endpoint URL on that origin. `auth` sets the context's authentication method to `manual`: the header itself comes from
    ZAP's process environment. `proxy` is `http://host:port` of the egress proxy. Every job is capped by the time budget."""
    if mode not in MODES:
        raise ValueError("mode is one of %s" % ", ".join(MODES))
    if not isinstance(targets, (list, tuple)) or not targets:
        raise ValueError("a plan needs at least one target")
    urls = [_show(*_split(t, "a target")) for t in targets]
    for url in urls[1:]:
        _same_origin(url, urls[0], "a target")                  # one origin per plan, or the guard did not see the rest
    caps = budget(mode, ajax, max_minutes)
    threads, delay = pacing(rate)
    spider_threads = 1 if rate.per_minute < 120 else 2
    full = mode == "full"
    out = _Out()
    out.add(0, "env:")
    out.add(1, "contexts:")
    out.add(2, "- name: %s" % _scalar(CONTEXT))
    out.add(3, "urls:")
    for url in urls:
        out.add(4, "- %s" % _scalar(url))
    out.add(3, "includePaths:")
    for url in urls:
        out.add(4, "- %s" % _scalar(re.escape(url) + ".*"))
    if auth:
        out.add(3, "authentication:")
        out.add(4, "method: manual")
    out.add(1, "parameters:")
    out.mapping(2, {"failOnError": False, "failOnWarning": False, "continueOnFailure": True, "progressToStdout": True,
                    "maxDuration": caps["plan_seconds"]})
    if proxy is not None:
        host, port = _proxy_parts(proxy)
        out.add(1, "proxy:")
        out.mapping(2, {"hostname": host, "port": port})
    out.add(0, "jobs:")

    def job(kind: str, parameters: Mapping[str, object]) -> None:
        out.add(1, "- type: %s" % _scalar(kind))
        out.add(2, "parameters:")
        out.mapping(3, parameters)

    if openapi is not None:
        if isinstance(openapi, str) and openapi.startswith("/"):
            if _PATH_CHARS_RE.fullmatch(openapi) is None or ".." in openapi.split("/"):
                raise ValueError("a spec path is a plain container path")
            where = {"apiFile": openapi}
        else:
            where = {"apiUrl": _same_origin(openapi, urls[0], "the OpenAPI URL")}
        job("openapi", {**where, "targetUrl": urls[0], "context": CONTEXT})        # never the spec's own `servers`
    if graphql is not None:
        job("graphql", {"endpoint": _same_origin(graphql, urls[0], "the GraphQL endpoint"), "context": CONTEXT})
    job("spider", {"context": CONTEXT, "maxDuration": caps["spider"], "maxDepth": 5, "threadCount": spider_threads,
                   "parseRobotsTxt": True, "parseSitemapXml": True, "processForm": True, "postForm": full})
    if ajax:
        job("spiderAjax", {"context": CONTEXT, "maxDuration": caps["ajax"], "numberOfBrowsers": 1, "inScopeOnly": True,
                           "browserId": "firefox-headless"})
    job("passiveScan-wait", {"maxDuration": caps["passive"]})
    if full:
        job("activeScan", {"context": CONTEXT, "threadPerHost": threads, "delayInMs": delay,
                           "maxRuleDurationInMins": min(5, caps["active"]), "maxScanDurationInMins": caps["active"],
                           "maxAlertsPerRule": 25, "handleAntiCSRFTokens": False, "injectPluginIdInHeader": False,
                           "scanHeadersAllRequests": False})
    for template, name in (("traditional-json-plus", JSON_REPORT), ("sarif-json", SARIF_REPORT)):
        job("report", {"template": template, "reportDir": WORK_DIR, "reportFile": name, "reportTitle": "deep-qa ZAP",
                       "displayReport": False})
    return "\n".join(out.lines) + "\n"


def rate_limit_args(host: str, rate: Rate) -> List[str]:
    """`-config` pairs for the Network add-on's per-host cap: whole requests per second for every request ZAP sends to
    `host`, whatever the job. The add-on takes whole numbers only, so `cmd_zap` never runs a scope rate under 1 a second."""
    base = "network.ratelimit.rules.rule(0)."
    pairs = (("description", "deep-qa-scope-rate"), ("enabled", "true"), ("matchStr", host), ("regex", "false"),
             ("reqsPerSec", str(rate.rps)), ("groupBy", "HOST"))
    args: List[str] = []
    for key, value in pairs:
        args += ["-config", "%s%s=%s" % (base, key, value)]
    return args


def zap_args(rate: Rate, host: str) -> List[str]:
    """The command inside the container: ZAP silent, without telemetry, on its own home folder (the image's user may have no
    passwd entry), running the plan; no add-on is installed or updated."""
    return ["zap.sh", HEAP, "-silent", "-notel", "-cmd", "-dir", HOME_DIR, *rate_limit_args(host, rate),
            "-autorun", "%s/%s" % (WORK_DIR, PLAN_NAME)]


# ---------------------------------------------------------------- state, scope and the route

def _per_second(rate: Rate) -> str:
    return ("%.2f" % (rate.per_minute / 60.0)).rstrip("0").rstrip(".")


def _lock() -> dict:
    try:
        return provision.load_lock()
    except provision.IntegrityError as exc:
        raise Stop(5, "tools.lock.json: %s" % exc)


def _need_run(root: Path, run_id: str) -> Path:
    try:
        folder = paths.run_dir(root, run_id)
    except ValueError:
        raise Stop(2, "invalid run id")
    if not folder.is_dir():
        raise Stop(2, "no such run: start one with state.py new-run")
    return folder


def _scope(root: Path):
    try:
        return qa_guard.need_scope(root)
    except qa_guard.Exit as exc:
        raise Stop(exc.code, exc.message or "scope.yml is not usable")


def _judge(root: Path, run_id: str):
    """The guard's own judge for this run: what it allows is what the egress proxy lets through."""
    return qa_guard.Judge(root, qa_guard.load_state(root), run_id, None)


def _image_present(root: Path, lock: dict, environ: Mapping[str, str]) -> bool:
    code, _out, _err = RUNNER(["docker", "image", "inspect", provision.image_ref(ZAP_TOOL, lock)],
                              env=provision._env(environ), cwd=str(root), timeout=60.0)
    return code == 0


def _file_arg(root: Path, value: str) -> Path:
    path = (root / value).resolve()
    if not path.is_file():
        raise Stop(2, "--openapi is not a file or an http(s) URL: %s" % plain_text(value, 80))
    if path.stat().st_size > MAX_SPEC_BYTES:
        raise Stop(2, "--openapi is larger than %d bytes" % MAX_SPEC_BYTES)
    if _NAME_RE.fullmatch(path.name) is None:
        raise Stop(2, "--openapi has a name the container cannot take: rename %s" % plain_text(path.name, 60))
    return path


class _Route:
    """How the container reaches the target: `sandbox` (the run's forwarder) or `staging` (the egress proxy)."""

    def __init__(self, kind: str, network: str, proxy: Optional[str],
                 allowed: Sequence["egress.Allowed"] = ()) -> None:
        self.kind, self.network, self.proxy, self.allowed = kind, network, proxy, list(allowed)


def _route(root: Path, run_id: str, scope: object, urls: Sequence[str]) -> _Route:
    """Where `urls` (the target first, then the spec and GraphQL URLs, all on one origin) can be reached from: the sandbox
    when the target is a loopback port of the run's own sandbox, else the egress proxy for exactly the pairs the guard allows.
    Stop 4 when there is no route; a loopback address that is not the sandbox's is never reached (it would be this host's)."""
    scheme, host, port = _origin(urls[0], "the target")
    if host in LOOPBACK_NAMES:
        try:
            ports = sandbox.published_ports(root, run_id)
        except sandbox.SandboxError as exc:
            raise Stop(5, str(exc))
        if ports is None or port not in ports:
            raise Stop(4, "active scans of a loopback address run only against a port of the run's own sandbox "
                          "(sandbox.py up first); this host's other services are not a target")
        return _Route("sandbox", "container:" + sandbox.forwarder_name(run_id), None)
    allowed = egress.allowed_for(scope, list(urls), ACTION_CLASS, _judge(root, run_id))
    if not any(a.host == host and a.port == port for a in allowed):
        raise Stop(4, "the guard does not allow %s for %s (an ownership proof, an approval or the scope's classes are "
                      "missing), or it is an IP literal, which the proxy never serves" % (plain_text(host, 80), ACTION_CLASS))
    return _Route("staging", egress.network_in(run_id), "http://%s:%d" % (egress.proxy_name(run_id), egress.PORT), allowed)


# ---------------------------------------------------------------- the run folder

def _out_dir(run_dir: Path, create: bool) -> Tuple[int, Path]:
    """The next `runs/<run>/dast/zap/<n>/`; created only when `create` is set."""
    base = run_dir / "dast" / ZAP_TOOL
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


def _labels(run_id: str) -> Dict[str, str]:
    return {sandbox.LABEL: run_id, sandbox.TOOL_LABEL: ZAP_TOOL}


# ---------------------------------------------------------------- the command

def cmd_zap(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = _need_run(root, args.run)
    lock = _lock()
    try:
        urls = [_show(*_split(args.target, "--target"))]
        caps = budget(args.mode, args.ajax, args.max_minutes)
    except ValueError as exc:
        raise Stop(2, str(exc))
    target = urls[0]
    _scheme, host, _port = _origin(target, "--target")
    openapi: Optional[str] = None
    spec: Optional[Path] = None
    graphql: Optional[str] = None
    try:
        if args.openapi is not None:
            if args.openapi.startswith(("http://", "https://")):
                openapi = _same_origin(args.openapi, target, "--openapi")
                urls.append(openapi)
            else:
                spec = _file_arg(root, args.openapi)
                openapi = "%s/%s" % (SPEC_DIR, spec.name)
        if args.graphql is not None:
            graphql = _same_origin(args.graphql, target, "--graphql")
            urls.append(graphql)
    except ValueError as exc:
        raise Stop(2, str(exc))
    scope = _scope(root)
    rate = rate_for(scope, target)
    if rate.per_minute < MIN_PER_MINUTE:
        reason = ("the scope allows %s requests a second for %s, and ZAP's network rate limit holds whole requests per second: "
                  "below 1 a second the spiders and the OpenAPI import would outrun the scope. Instead, raise the rate of that target "
                  "in scope.yml to at least 1 request a second, or use Nuclei, which paces by the minute"
                  % (_per_second(rate), plain_text(host, 80)))
        if not args.dry_run:
            try:
                static_scan._note(root, args.run, {"scanner": ZAP_TOOL, "status": "refused", "skipped": reason})
            except static_scan.Stop as exc:
                raise Stop(exc.code, exc.message)
        raise Stop(4, "zap refused: " + reason)
    token = None
    if args.role:
        try:
            token = role_token(scope, args.role, environ)
        except ValueError as exc:
            raise Stop(2, plain_text(str(exc), 200))
    route = _route(root, args.run, scope, urls)
    dry = args.dry_run
    if not dry and not _image_present(root, lock, environ):
        raise Stop(4, "the zap image is missing: run provision.py install --tool zap (the human must agree)")
    try:
        text = plan_yaml([target], mode=args.mode, openapi=openapi, graphql=graphql, rate=rate, auth=token is not None,
                         proxy=route.proxy, ajax=args.ajax, max_minutes=args.max_minutes)
    except ValueError as exc:
        raise Stop(2, str(exc))
    runner_timeout = caps["plan_seconds"] + RUNNER_MARGIN_SECONDS
    n, folder = _out_dir(run_dir, create=not dry)
    mounts = [Mount(folder, WORK_DIR, "rw")]
    if spec is not None:
        mounts.insert(0, Mount(spec, openapi, "ro"))  # type: ignore[arg-type]
    private: Optional[bytes] = None
    if token is not None:
        private = ("%s=Bearer %s\n%s=%s\n" % (AUTH_VALUE_ENV, token, AUTH_SITE_ENV, host)).encode("utf-8")

    def build(env_file: Optional[Path], network: str) -> List[str]:
        command = provision.docker_argv(ZAP_TOOL, zap_args(rate, host), lock=lock, network=network, mounts=mounts,
                                        labels=_labels(args.run), env_file=env_file,
                                        exec_tmpfs=[lock["tools"][ZAP_TOOL]["home"]] if args.ajax else ())
        return guarded(root, target, ACTION_CLASS, args.run, SURFACE, runner_timeout, command)

    if dry:
        with private_file(b"", suffix=".env") as stand_in:         # an empty private file of the same kind, only to build the command
            shown = build(stand_in if private is not None else None, route.network)
        sys.stdout.write(json.dumps([w.replace(str(stand_in), "<private>") for w in shown]) + "\n")
        return 0
    (folder / PLAN_NAME).write_text(text, encoding="utf-8")
    write_json_atomic(folder / "invocation.json", {
        "schema": INVOCATION_SCHEMA, "tool": ZAP_TOOL, "mode": args.mode, "target": target, "route": route.kind,
        "openapi": args.openapi, "graphql": graphql, "role": args.role, "ajax": args.ajax, "minutes": caps["total"],
        "rate_per_minute": rate.per_minute})
    started = time.monotonic()
    proxy_started = False
    try:
        network = route.network
        if route.kind == "staging":
            try:
                started_proxy = egress.start(root, args.run, route.allowed, lock=lock, runner=RUNNER)
            except egress.EgressError as exc:
                raise Stop(4, "the egress proxy did not start: %s" % plain_text(str(exc), 300))
            proxy_started = True
            network = started_proxy.network
        with contextlib.ExitStack() as stack:
            env_file = stack.enter_context(private_file(private, suffix=".env")) if private is not None else None
            argv = build(env_file, network)
            code, out, err = RUNNER(argv, env=_guard_env(environ), cwd=str(root), timeout=runner_timeout)
    finally:
        if proxy_started:
            egress.stop(root, args.run, RUNNER)
    if code == 124:                 # the guard or the runner timed out: whatever ZAP container of this run still stands goes
        sandbox.remove_tool_containers(root, args.run, RUNNER, tool=ZAP_TOOL)
    seconds = round(time.monotonic() - started, 1)
    with secrets_scrub.active(root):
        cleaned = secrets_scrub.scrub_tree(folder, root)          # what the target echoed is hidden in ZAP's own files
        err_text = secrets_scrub.scrub(err)
        log = secrets_scrub.scrub("%s\n%s" % (out, err))
    (folder / "run.log").write_bytes(log.encode("utf-8", "replace")[:MAX_LOG_BYTES])
    secrets_scrub.note_removed(root, args.run, SURFACE, ZAP_TOOL, cleaned)
    if code in GUARD_CODES:
        if code == 125:
            _warn("zap did not run (exit 125): the guard refused it, or the Docker engine could not start the container: %s"
                  % mask_text(err_text.strip()[-300:]))
        else:
            _warn("the guard did not run zap (exit %d): %s" % (code, mask_text(err_text.strip()[-300:])))
        sys.stdout.write(json.dumps({"tool": ZAP_TOOL, "out": str(folder), "exit": code, "status": "not-run",
                                     **cleaned.to_json()}) + "\n")
        return code
    reasons: List[str] = []
    results = 0
    reported = (folder / (JSON_REPORT + ".json")).is_file()
    if not reported:
        reasons.append("no report file %s.json" % JSON_REPORT)
    if code not in PLAN_EXIT_CODES:
        reasons.append("ZAP exited with %d" % code)
    failed = bool(reasons)
    if not failed:
        try:
            results = dast_import.count_results(ZAP_TOOL, folder)
        except (ValueError, OSError) as exc:
            failed = True
            reasons.append("the report could not be read: %s" % plain_text(str(exc), 100))
    done: Dict[str, object] = {"scanner": ZAP_TOOL, "status": "failed" if failed else "ran", "exit": code,
                               "results": 0 if failed else results, "seconds": seconds}
    if failed:
        tail = secrets_scrub.scrub(err_text.strip()[-300:]) if err_text.strip() else ""
        done["error"] = "; ".join(reasons + ([tail] if tail else []))
    try:
        static_scan._note(root, args.run, done)
    except static_scan.Stop as exc:
        raise Stop(exc.code, exc.message)
    summary: Dict[str, object] = {"tool": ZAP_TOOL, "out": str(folder), **done, **cleaned.to_json()}
    if code in (1, 2):                                  # ZAP says what in the plan it did not like
        notes = dast_import.plan_notes(ZAP_TOOL, folder)
        if notes:
            summary["plan_notes"] = notes
    sys.stdout.write(json.dumps(summary) + "\n")
    if not cleaned.ok:
        _warn("zap left a file that could not be cleaned of a secret value: %s" % ", ".join(cleaned.failed[:3]))
        return 5
    return 0


def _guard_env(environ: Mapping[str, str]) -> Dict[str, str]:
    """The environment of the guard child: the caller's whole one, as the guard reads `${VAR}` of a scope `match` from it. The
    container gets only what `docker_argv` and the private file name."""
    env = dict(environ)
    env["DO_NOT_TRACK"] = "1"
    return env


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zap_cmd.py", description="OWASP ZAP through its Automation Framework.",
                                     allow_abbrev=False)
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("zap", help="run one ZAP plan against one target", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--target", required=True, metavar="URL", help="the origin to scan; the guard sees exactly this")
    p.add_argument("--openapi", metavar="FILE|URL", help="an OpenAPI file of the project, or a URL on the target's origin")
    p.add_argument("--graphql", metavar="URL", help="the GraphQL endpoint, on the target's origin")
    p.add_argument("--role", help="a role of scope.yml: ZAP sends its token as a Bearer header to the target host only")
    p.add_argument("--mode", choices=MODES, default="full", help="baseline: no active scan; full (default): with one")
    p.add_argument("--ajax", action="store_true", help="also run the AJAX spider (needs Firefox in the image)")
    p.add_argument("--max-minutes", type=int, metavar="N", help="time budget of the plan, 1 to %d (default %s)"
                   % (MAX_MINUTES, ", ".join("%s %d" % kv for kv in DEFAULT_MINUTES.items())))
    p.add_argument("--dry-run", action="store_true", help="print the guard command as JSON and create nothing")
    p.set_defaults(func=cmd_zap)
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
