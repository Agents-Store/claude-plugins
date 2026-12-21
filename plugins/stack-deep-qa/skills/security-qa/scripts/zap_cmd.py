"""OWASP ZAP through its Automation Framework: one plan, one container, behind the guard and the scanner network.

`zap_cmd.py zap --run R --target URL` writes a plan (`plan_yaml`) into `runs/<run>/dast/zap/<n>/`, mounts that folder at
`/zap/work` and runs `zap.sh -silent -notel -cmd -autorun` in the pinned image, as `provision.docker_argv` builds it
(read-only root, no capabilities, at most 4 CPUs and 6 GB, the run label `deep-qa.run=<run>` and `deep-qa.tool=zap`).
The plan always ends with two reports: `report.json` (the `traditional-json-plus` template, with every request and
response) and `report.sarif.json` (`sarif-json`). `dast_import.py` turns them into `DAST-` candidates.

ZAP is a heavy scanner: `scanrun.session` holds `runs/<run>/scanner.lock` for the whole run on every route (sandbox included), and a second heavy
scanner of the run exits 4 ("another scanner (nuclei, started 17:05) holds this run; wait or stop it"); a dry run takes no lock.

The network is the control, the guard the door. The one `qa_guard.py run` carries `--target URL --class active-scan
--surface security` (ZAP is always `active-scan`: even a passive plan crawls), and the plan names that origin only: its
context, its OpenAPI import (`targetUrl` is the guarded target whatever the spec's `servers` say) and its GraphQL endpoint
(both must be on that origin). A plan holds one origin; another origin is another run. The container never gets `bridge`:

- a local target (a loopback address that is one of the run's sandbox ports) is reached through the run's forwarder,
  `--network container:qa-<run>-fwd`, with no proxy;
- any other host goes through the run's egress proxy: `egress.allowed_for` keeps the `host:port` pairs the guard allows
  for `active-scan`, `egress.start` starts Squid for exactly those, the container joins `qa-<run>_egress_in` and the plan's
  `env.proxy` points at `qa-<run>-egress:3128`. The proxy and its networks are removed when the run ends, whatever its result.

Pace: the scope's rate for the target (`common.pace_for`) sets the active scan's `threadPerHost` (1 or 2) and `delayInMs`
(never faster than the scope), and a global per-host cap of the Network add-on (`network.ratelimit`, whole requests per
second) backs it for every job, the spiders and the OpenAPI import included. That cap cannot go below 1 request a second, so
a target whose scope rate is under 1 a second is refused: exit 4, a ledger note `{"scanner": "zap", "status": "refused",
"skipped": reason}`, no plan and no container. Raise the rate of that target in scope.yml, or use Nuclei.

Secrets: ZAP reads its authentication header only from its process environment. `--role ROLE` puts
`ZAP_AUTH_HEADER_VALUE=Bearer <token>` and `ZAP_AUTH_HEADER_SITE=<target host>` into a private file (mode 0600, outside
`.deep-qa/`) that `docker run --env-file` reads; the file is removed when the run ends, SIGTERM and SIGHUP included (`cmdkit.run_main` unwinds on them; only SIGKILL
leaves it). Nothing secret is on a command line,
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
import re
import time
from pathlib import Path
from urllib.parse import urlsplit
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import Pace, guarded, image_present, pace_for, role_token, write_json_atomic  # noqa: E402
from masking import plain_text  # noqa: E402
import dast_import  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import scanrun  # noqa: E402
from secret_file import private_file  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, need_run as _need_run, need_scope as _scope  # noqa: E402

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
MIN_PER_MINUTE = 60                     # the Network add-on's cap is whole requests per second: a slower scope is refused
PLAN_MARGIN_MINUTES = 5                 # the plan's hard stop is this long after its jobs' own caps
RUNNER_MARGIN_SECONDS = 180.0           # the runner waits this long after the plan's hard stop
MAX_SPEC_BYTES = 16 * 1024 * 1024
PLAN_EXIT_CODES = (0, 1, 2)             # ZAP: clean, an error in the plan, warnings

RUNNER = provision.RUNNER               # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)

_PATH_CHARS_RE = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*", re.ASCII)
_PLAIN_RE = re.compile(r"[A-Za-z0-9_./-]+", re.ASCII)
_PLUGIN_ID_RE = re.compile(r"[0-9]{1,9}", re.ASCII)
_RESERVED = frozenset(("true", "false", "null", "yes", "no", "on", "off", "y", "n"))
_NUMBER_RE = re.compile(r"[-+]?[0-9][0-9._eE+-]*", re.ASCII)


# ---------------------------------------------------------------- URLs

_split, _origin, _show, _same_origin = cmdkit.split_url, cmdkit.origin_of, cmdkit.show_url, cmdkit.same_origin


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


def min_minutes(mode: str, ajax: bool) -> int:
    """The least time budget a plan can keep: every job it runs is capped at one minute at least (spider, passive-scan wait, the
    AJAX spider with `--ajax`, the active scan in `full` mode), so a smaller budget would spend more than it says."""
    if mode not in MODES:
        raise ValueError("mode is one of %s" % ", ".join(MODES))
    return 2 + (1 if ajax else 0) + (1 if mode == "full" else 0)


def budget(mode: str, ajax: bool, minutes: Optional[int]) -> Dict[str, int]:
    """The caps of one plan, in minutes (`plan_seconds` in seconds): the jobs share `minutes`, and the plan's own hard stop
    comes `PLAN_MARGIN_MINUTES` after them, so it is never what ends a normal run (reports are the last job). A budget below
    `min_minutes(mode, ajax)` is a ValueError naming that floor: the plan would spend the floor, not what was asked."""
    floor = min_minutes(mode, ajax)
    total = DEFAULT_MINUTES[mode] if minutes is None else minutes
    if isinstance(total, bool) or not isinstance(total, int) or not 1 <= total <= MAX_MINUTES:
        raise ValueError("the time budget is 1 to %d minutes" % MAX_MINUTES)
    if total < floor:
        raise ValueError("the time budget of a %s plan%s is at least %d minutes (each job is capped at one minute at least), not %d"
                         % (mode, " with the AJAX spider" if ajax else "", floor, total))
    spider = max(1, total // 5)
    ajax_minutes = max(1, total // 5) if ajax else 0
    passive = max(1, min(5, total // 10))
    active = max(1, total - spider - ajax_minutes - passive) if mode == "full" else 0
    spent = spider + ajax_minutes + passive + active
    return {"spider": spider, "ajax": ajax_minutes, "passive": passive, "active": active, "total": spent,
            "plan_seconds": (spent + PLAN_MARGIN_MINUTES) * 60}


def pacing(rate: Pace) -> Tuple[int, int]:
    """`(threads, delay in ms)` of the active scan: each thread waits `delay` between its requests, so the pace is
    `threads * 60000 / delay` a minute and never above the rate."""
    threads = 1 if rate.per_minute < 120 else 2
    return threads, -(-threads * 60000 // rate.per_minute)


def _job(out: "_Out", kind: str, parameters: Mapping[str, object]) -> None:
    out.add(1, "- type: %s" % _scalar(kind))
    out.add(2, "parameters:")
    out.mapping(3, parameters)


def _plan_env(out: "_Out", urls: Sequence[str], *, auth: bool, proxy: Optional[str], plan_seconds: int) -> None:
    """The `env` block every plan starts with: one context for `urls`, the plan's own limits, the egress proxy, and `jobs:`."""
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
                    "maxDuration": plan_seconds})
    if proxy is not None:
        host, port = cmdkit.proxy_parts(proxy)
        out.add(1, "proxy:")
        out.mapping(2, {"hostname": host, "port": port})
    out.add(0, "jobs:")


def _report_jobs(out: "_Out") -> None:
    """The two reports every plan ends with: the JSON one with requests and responses, and the SARIF one."""
    for template, name in (("traditional-json-plus", JSON_REPORT), ("sarif-json", SARIF_REPORT)):
        _job(out, "report", {"template": template, "reportDir": WORK_DIR, "reportFile": name, "reportTitle": "deep-qa ZAP",
                             "displayReport": False})


def plan_yaml(targets: Sequence[str], *, mode: str, openapi: Optional[str], graphql: Optional[str], rate: Pace, auth: bool,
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
    spider_threads = 1 if rate.per_minute < 120 else 2
    full = mode == "full"
    out = _Out()
    _plan_env(out, urls, auth=auth, proxy=proxy, plan_seconds=caps["plan_seconds"])
    job = lambda kind, parameters: _job(out, kind, parameters)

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
        job("activeScan", _active_parameters(rate, caps["active"]))
    _report_jobs(out)
    return "\n".join(out.lines) + "\n"


def _active_parameters(rate: Pace, minutes: int) -> Dict[str, object]:
    """The parameters of an active scan job: the scope's pace and a cap of `minutes` for the scan (a rule gets at most 5)."""
    threads, delay = pacing(rate)
    return {"context": CONTEXT, "threadPerHost": threads, "delayInMs": delay, "maxRuleDurationInMins": min(5, minutes),
            "maxScanDurationInMins": minutes, "maxAlertsPerRule": 25, "handleAntiCSRFTokens": False,
            "injectPluginIdInHeader": False, "scanHeadersAllRequests": False}


def replay_plan_yaml(url: object, plugin: object, *, rate: Pace, auth: bool, proxy: Optional[str], minutes: object) -> str:
    """The plan of a replay: one URL (with its query string), one request to it, and an active scan whose policy has every rule
    off but `plugin`, the rule that raised the candidate (`defaultThreshold: Off`; the rule at `Medium`, the threshold of a default
    scan, so it reports what the default scan would). No spider, no import, no AJAX spider: ZAP sends the one request that puts
    the URL into its site tree and attacks that node. The passive scanner reads the response, as in any plan (its alerts are
    other rules' and do not matter to a replay). The context holds the URL's path without its query string: ZAP's active scan finds
    nothing to attack in a context whose URL regex ends in a query (checked live on 2026-12-09: the scan ended in 0 seconds with no
    request, with the default policy too), while the requestor's one request, with the query, is in the tree under that path. `minutes` caps the run (1 to `MAX_MINUTES`; the passive wait takes 1 of them) and
    the reports are the same two as a scan's. ValueError for a URL that is not one plain http(s) URL, a plugin id that is not 1 to
    9 digits, a budget out of range or a bad proxy."""
    scheme, host, port, path = _split(url, "the URL", query=True)
    shown = _show(scheme, host, port, path)
    bare = _show(scheme, host, port, urlsplit(path).path or "/")      # the context holds the URL without its query (see below)
    if not isinstance(plugin, str) or _PLUGIN_ID_RE.fullmatch(plugin) is None:
        raise ValueError("a ZAP rule is its plugin id, 1 to 9 digits")
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= MAX_MINUTES:
        raise ValueError("the time budget is 1 to %d minutes" % MAX_MINUTES)
    active = max(1, minutes - 1)
    out = _Out()
    _plan_env(out, [bare], auth=auth, proxy=proxy, plan_seconds=(minutes + PLAN_MARGIN_MINUTES) * 60)
    out.add(1, "- type: requestor")
    out.add(2, "requests:")
    out.add(3, "- url: %s" % _scalar(shown))
    out.add(4, "method: GET")
    _job(out, "passiveScan-wait", {"maxDuration": 1})
    _job(out, "activeScan", _active_parameters(rate, active))
    out.add(2, "policyDefinition:")
    out.mapping(3, {"defaultStrength": "Medium", "defaultThreshold": "Off"})
    out.add(3, "rules:")
    out.mapping(4, {"id": int(plugin), "threshold": "Medium", "strength": "Medium"}, first_dash=True)
    _report_jobs(out)
    return "\n".join(out.lines) + "\n"


def auth_env(token: str, host: str) -> bytes:
    """The private environment file of a role run: ZAP reads its authentication header only from its process environment, and
    sends it to the hosts whose name contains `host`."""
    return ("%s=Bearer %s\n%s=%s\n" % (AUTH_VALUE_ENV, token, AUTH_SITE_ENV, host)).encode("utf-8")


def rate_limit_args(host: str, rate: Pace) -> List[str]:
    """`-config` pairs for the Network add-on's per-host cap: whole requests per second for every request ZAP sends to
    `host`, whatever the job. The add-on takes whole numbers only, so `cmd_zap` never runs a scope rate under 1 a second."""
    base = "network.ratelimit.rules.rule(0)."
    pairs = (("description", "deep-qa-scope-rate"), ("enabled", "true"), ("matchStr", host), ("regex", "false"),
             ("reqsPerSec", str(rate.rps)), ("groupBy", "HOST"))
    args: List[str] = []
    for key, value in pairs:
        args += ["-config", "%s%s=%s" % (base, key, value)]
    return args


def zap_args(rate: Pace, host: str) -> List[str]:
    """The command inside the container: ZAP silent, without telemetry, on its own home folder (the image's user may have no
    passwd entry), running the plan; no add-on is installed or updated."""
    return ["zap.sh", HEAP, "-silent", "-notel", "-cmd", "-dir", HOME_DIR, *rate_limit_args(host, rate),
            "-autorun", "%s/%s" % (WORK_DIR, PLAN_NAME)]


# ---------------------------------------------------------------- state, scope and the route

def _per_second(rate: Pace) -> str:
    return ("%.2f" % (rate.per_minute / 60.0)).rstrip("0").rstrip(".")


def _judge(root: Path, run_id: str, flow: Optional[str] = None):
    """The guard's own judge for this run: what it allows is what the egress proxy lets through."""
    return scanrun.judge_for(root, run_id, flow)


def _spec_file(root: Path, value: str) -> Path:
    """The OpenAPI file of the project that `--openapi` names (inside the project, a plain name the container can carry)."""
    path = cmdkit.file_arg(root, value, "--openapi", MAX_SPEC_BYTES)
    cmdkit.container_name(path, "--openapi")
    return path


def _route(root: Path, run_id: str, scope: object, urls: Sequence[str], flow: Optional[str] = None) -> scanrun.Route:
    """Where `urls` (the target first, then the spec and GraphQL URLs, all on one origin) can be reached from (`scanrun`)."""
    return scanrun.choose_route(root, run_id, scope, urls, ACTION_CLASS, _judge(root, run_id, flow))


# ---------------------------------------------------------------- the run folder

def _out_dir(run_dir: Path, create: bool) -> Tuple[int, Path]:
    """The next `runs/<run>/dast/zap/<n>/`; created only when `create` is set."""
    return cmdkit.out_dir(run_dir / "dast" / ZAP_TOOL, create)


def _labels(run_id: str) -> Dict[str, str]:
    return scanrun.labels(run_id, ZAP_TOOL)


# ---------------------------------------------------------------- the command

def cmd_zap(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    flow = cmdkit.flow_arg(getattr(args, "flow", None))
    run_dir = _need_run(root, args.run)
    lock = cmdkit.lock_or_stop()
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
                spec = _spec_file(root, args.openapi)
                openapi = "%s/%s" % (SPEC_DIR, spec.name)
        if args.graphql is not None:
            graphql = _same_origin(args.graphql, target, "--graphql")
            urls.append(graphql)
    except ValueError as exc:
        raise Stop(2, str(exc))
    scope = _scope(root)
    rate = pace_for(scope, target)
    if rate.per_minute < MIN_PER_MINUTE:
        reason = ("the scope allows %s requests a second for %s, and ZAP's network rate limit holds whole requests per second: "
                  "below 1 a second the spiders and the OpenAPI import would outrun the scope. Instead, raise the rate of that target "
                  "in scope.yml to at least 1 request a second, or use Nuclei, which paces by the minute"
                  % (_per_second(rate), plain_text(host, 80)))
        if not args.dry_run:
            scanrun.note(root, args.run, {"scanner": ZAP_TOOL, "status": "refused", "skipped": reason})
        raise Stop(4, "zap refused: " + reason)
    token = None
    if args.role:
        try:
            token = role_token(scope, args.role, environ)
        except ValueError as exc:
            raise Stop(2, plain_text(str(exc), 200))
    route = _route(root, args.run, scope, urls, flow)
    dry = args.dry_run
    if not dry and not image_present(root, ZAP_TOOL, lock, environ, RUNNER):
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
        private = auth_env(token, host)

    def build(env_file: Optional[Path], network: str) -> List[str]:
        command = provision.docker_argv(ZAP_TOOL, zap_args(rate, host), lock=lock, network=network, mounts=mounts,
                                        labels=_labels(args.run), env_file=env_file,
                                        exec_tmpfs=[lock["tools"][ZAP_TOOL]["home"]] if args.ajax else (), dry_run=dry)
        return guarded(root, target, ACTION_CLASS, args.run, SURFACE, runner_timeout, command, flow)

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
    with scanrun.session(root, args.run, route, lock=lock, runner=RUNNER, tool=ZAP_TOOL) as live:
        with contextlib.ExitStack() as stack:
            env_file = stack.enter_context(private_file(private, suffix=".env")) if private is not None else None
            argv = build(env_file, live.network)
            code, out, err = RUNNER(argv, env=scanrun.guard_env(environ), cwd=str(root), timeout=runner_timeout)
            live.code = code
    seconds = round(time.monotonic() - started, 1)
    return scanrun.finish(
        root, args.run, tool=ZAP_TOOL, label="ZAP", surface=SURFACE, folder=folder, code=code, out=out, err=err, seconds=seconds,
        ok_codes=PLAN_EXIT_CODES, count=lambda: dast_import.count_results(ZAP_TOOL, folder),
        reported=lambda where, log: (where / (JSON_REPORT + ".json")).is_file(), missing_text="no report file %s.json" % JSON_REPORT,
        timeout_note="zap timed out (exit 124): its container was removed",
        notes=lambda exit_code: dast_import.plan_notes(ZAP_TOOL, folder) if exit_code in (1, 2) else [])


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
    p.add_argument("--max-minutes", type=int, metavar="N",
                   help="time budget of the plan, 1 to %d (default %s); below the floor of the jobs it is refused (exit 2): %s"
                   % (MAX_MINUTES, ", ".join("%s %d" % kv for kv in DEFAULT_MINUTES.items()),
                      ", ".join("%s %d" % (m, min_minutes(m, False)) for m in MODES) + ", one more with --ajax"))
    p.add_argument("--flow", metavar="FLOW", help="the flow whose human approval lets a production target run (`qa_guard.py approve grant --flow`); without a granted one a production run stays refused")
    p.add_argument("--dry-run", action="store_true", help="print the guard command as JSON and create nothing")
    p.set_defaults(func=cmd_zap)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
