"""Nuclei in `-dast` mode on pinned, offline templates: one container, behind the guard and the scanner network.

`nuclei_cmd.py nuclei --run R --target URL (--openapi FILE | --urls FILE)` writes the input Nuclei fuzzes into
`runs/<run>/dast/nuclei/<n>/`, mounts that folder at `/out`, the pinned templates at `/templates` (read-only) and runs the
pinned image's `nuclei -duc -ni -nc -nh -dast -pt http -t /templates/dast ... -jsonl -o /out/nuclei.jsonl`, as
`provision.docker_argv` builds it (read-only root, no capabilities, at most 2 CPUs and 4 GB, the run label `deep-qa.run=<run>` and
`deep-qa.tool=nuclei`). `dast_import.py` turns `nuclei.jsonl` into `DAST-` candidates.

The templates are the pinned `nuclei-templates` release (`provision.py install --tool nuclei-templates --yes`, a sha256-checked
archive unpacked once). `-duc` stops the update check and the template install, `-ni` turns off the interactsh server (no
out-of-band callback leaves Docker), `-pt http` runs HTTP templates only (the other protocols do not use the proxy), and no flag
that fetches a template, uploads a result or calls an AI service is ever passed.

The network is the control, the guard the door. The one `qa_guard.py run` carries `--target URL --class active-scan --surface
security`, and Nuclei is given that origin and no other:

- `--openapi FILE` is a copy of the project's OpenAPI 3 or Swagger 2 document whose `servers` (or `host`, `basePath` and
  `schemes`) are exactly the guarded target; the servers of the original, of a path and of an operation never reach Nuclei,
  which sends every request to the server a spec names. A YAML spec is read through the pinned yq container and written as JSON.
- `--urls FILE` is a list of URLs, one per line (an app model's pages, with their query strings: they are what Nuclei fuzzes);
  only the URLs on the target's own origin are written to the list Nuclei reads. The others are dropped and counted, and their
  origins are printed so another run can name them as its target: one guarded run per origin.

The container never gets `bridge`. A local target (a loopback address that is one of the run's sandbox ports) is reached through
the run's forwarder, `--network container:qa-<run>-fwd`, with no proxy. Any other host goes through the run's egress proxy for
exactly the `host:port` pairs the guard allows for `active-scan`: the container joins `qa-<run>_egress_in` and Nuclei's `-proxy`
points at `qa-<run>-egress:3128`. A redirect to another host, or a request that ignores the proxy, finds no route. The proxy and
its networks are removed when the run ends, whatever its result (`scanrun.session`).

Pace: the scope's rate for the target (`common.pace_for`). `-rl N` is N requests per second; a rate that is not a whole number
of requests a second is `-rl 1 -rld <window>ms`, one request per window, the window rounded up so that the pace is never above the
scope's (a window limiter lets `N` requests through at once and then waits, so a window of one request keeps the pace even).
`-rlm` is deprecated at the pin and never used. Unlike ZAP, Nuclei honours a scope rate under 1 request a second.

Secrets: `--role ROLE` writes the role's token into a private file (mode 0600, in its own 0700 folder outside `.deep-qa/`) in the
format Nuclei 3.11.1 documents for authenticated scans, `static: [{type: bearertoken, domains: [<host[:port]>], token}]`, mounted
read-only at `/cfg/secrets.yaml` and passed as `-sf`. The domain is the target's `host:port` (the default port left out, as Nuclei
matches it), so the token goes to the target and to no other host. The file is removed when the run ends; the token is on no
command line, in no input file and not in `invocation.json`. What the target echoed (a token in a response body) is hidden by value
in the run's folder after the run (`secrets_scrub.scrub_tree`).

The ledger note of a run is `{"scanner": "nuclei", "status", "exit", "results", "seconds"}` (`status` `ran`, `failed` for no
output file or an exit code other than 0, or `refused`). Nuclei exits 0 when it finishes, with or without findings, and 1 on a fatal
error. Every attempt leaves a note: the guard's 124 (the time budget, `--max-minutes`) is `failed`, 125 (the guard refused, or
the engine could not start the container) is `refused`, 126 and 127 are `failed`.

Exit codes: 0 the run finished (its own exit code is in the printed JSON), 2 usage, 4 the target has no route, the image or the
templates are missing, 5 bad state or a file that could not be cleaned of a secret, 124/125/126/127 as the guard reports them.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import copy
import json
import re
import time
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import GUARD_SLACK, Pace, guarded, pace_for, read_bounded_json, role_token, write_json_atomic  # noqa: E402
from masking import mask_text, plain_text  # noqa: E402
import app_model  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, need_run as _need_run, need_scope as _scope, warn as _warn  # noqa: E402
import dast_import  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import scanrun  # noqa: E402
import secrets_scrub  # noqa: E402
from secret_file import private_file  # noqa: E402

NUCLEI_TOOL = "nuclei"
TEMPLATES_TOOL = "nuclei-templates"
SURFACE = "security"
ACTION_CLASS = "active-scan"
INPUT_MODES = ("openapi", "swagger", "list")
TEMPLATES_DIR = "/templates"
TEMPLATES_ARG = "/templates/dast"
IN_DIR = "/in"
SECRETS_PATH = "/cfg/secrets.yaml"
OUT_DIR = "/out"
JSONL = "nuclei.jsonl"
SPEC_FILE = "spec.json"
LIST_FILE = "urls.txt"
SEVERITIES = "low,medium,high,critical"
DEFAULT_MINUTES = 20
MAX_MINUTES = 240
MAX_SPEC_BYTES = 16 * 1024 * 1024
MAX_LIST_BYTES = 1024 * 1024
MAX_URLS = 500
MAX_OTHER_ORIGINS = 5
MAX_LOG_BYTES = 262144
RUN_EXIT_CODES = (0,)                   # Nuclei: 0 it finished (findings or none), 1 a fatal error
GUARD_CODES, GUARD_OUTCOMES = scanrun.GUARD_CODES, scanrun.GUARD_OUTCOMES
INVOCATION_SCHEMA = "deep-qa/dast-invocation@1"
HTTP_VERBS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")

RUNNER = provision.RUNNER               # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)

_CONTAINER_PATH_RE = re.compile(r"/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*", re.ASCII)


# ---------------------------------------------------------------- the command inside the container

def _container_path(path: object, what: str) -> str:
    text = str(path)
    if _CONTAINER_PATH_RE.fullmatch(text) is None or ".." in text.split("/"):
        raise ValueError("%s is a plain absolute container path" % what)
    return text


def rate_flags(rate: Pace) -> List[str]:
    """`-rl`/`-rld` for the scope's pace. Whole requests a second are `-rl N` (the window is Nuclei's default second); anything
    else is one request per window of `rate.delay_ms` milliseconds, the window rounded up so that the pace never exceeds the
    scope's. Nuclei's limiter lets `-rl` requests through at once per window (ratelimit v0.0.88, `Limiter`), so a window of one
    request is what keeps a slow pace even; `-rlm` is deprecated at 3.11.1 and not used."""
    if rate.per_minute % 60 == 0:
        return ["-rl", str(rate.per_minute // 60)]
    return ["-rl", "1", "-rld", "%dms" % rate.delay_ms]


def nuclei_argv(*, inputs: Path, input_mode: str, rate: Pace, proxy: Optional[str], secrets: Optional[Path], out: Path) -> List[str]:
    """The arguments after the image (its entrypoint is `nuclei`). `inputs`, `secrets` and `out` are container paths; `proxy` is
    `http://host:port` of the run's egress proxy, or None for the forwarder's namespace; `secrets` is None without a role."""
    if input_mode not in INPUT_MODES:
        raise ValueError("the input mode is one of %s (HAR and Postman are not inputs at 3.11.1)" % ", ".join(INPUT_MODES))
    args = ["-duc", "-ni", "-nc", "-nh", "-dast", "-pt", "http", "-t", TEMPLATES_ARG, "-s", SEVERITIES,
            "-c", "5", "-bulk-size", "5", "-pc", "5", "-timeout", "10", "-retries", "1", *rate_flags(rate),
            "-l", _container_path(inputs, "the input file"), "-im", input_mode]
    if proxy is not None:
        host, port = cmdkit.proxy_parts(proxy)
        args += ["-proxy", "http://%s:%d" % (host, port)]
    if secrets is not None:
        args += ["-sf", _container_path(secrets, "the secrets file")]
    return args + ["-jsonl", "-o", _container_path(out, "the output file")]


# ---------------------------------------------------------------- the inputs

def guarded_spec(document: object, target: str) -> Tuple[dict, str]:
    """`(a copy of the OpenAPI 3 or Swagger 2 document that aims at `target` only, the Nuclei input mode)`; ValueError when the
    document is neither. Nuclei sends each request to a server the spec names, so the servers of the original, of every path
    and of every operation are removed and replaced by the guarded target, never merged with it."""
    if not isinstance(document, dict):
        raise ValueError("the spec is a JSON or YAML object")
    scheme, host, port, path = cmdkit.split_url(target, "the target")
    copied = copy.deepcopy(document)
    base = path.rstrip("/")
    version = copied.get("openapi")
    if isinstance(version, str) and version.startswith("3."):
        copied["servers"] = [{"url": cmdkit.show_url(scheme, host, port, base)}]
        mode = "openapi"
    elif isinstance(copied.get("swagger"), str) and copied["swagger"].startswith("2."):
        copied["host"] = "%s%s" % (host, ":%d" % port if port else "")
        if base:
            copied["basePath"] = base
        else:
            copied.pop("basePath", None)              # kin-openapi turns `/` into a server URL that ends in a slash
        copied["schemes"] = [scheme]
        mode = "swagger"
    else:
        raise ValueError("the spec is an OpenAPI 3 or a Swagger 2 document (it has no `openapi: 3.x` or `swagger: 2.x`)")
    if not isinstance(copied.get("paths"), dict):
        raise ValueError("the spec has no `paths` object")
    for item in copied["paths"].values():
        if isinstance(item, dict):
            item.pop("servers", None)
            for verb in HTTP_VERBS:
                if isinstance(item.get(verb), dict):
                    item[verb].pop("servers", None)
    return copied, mode


def guarded_urls(text: str, target: str) -> Tuple[List[str], int, List[str]]:
    """`(URLs on the target's origin, how many were dropped, the origins of the dropped ones)` of a list, one URL per line.

    A blank line and a `#` comment are skipped; a line that is not a plain http(s) URL (user-info, a fragment, a quote, a space) is
    a ValueError that names its line; a URL is normalised, kept once, and kept only when its scheme, host and port are the
    target's: the guard was asked about that origin and no other. At most `MAX_URLS` are kept."""
    wanted = cmdkit.origin_of(target, "the target")
    kept: List[str] = []
    dropped = 0
    others: List[str] = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            parts = cmdkit.split_url(line, "line %d" % number, query=True)
        except ValueError:
            raise ValueError("line %d of the list is not a plain http(s) URL (no user-info, fragment, space or quote): %s"
                             % (number, plain_text(mask_text(line), 60))) from None
        url = cmdkit.show_url(*parts)
        if cmdkit.origin_of(url, "line %d" % number, query=True) != wanted:
            dropped += 1
            origin = cmdkit.show_url(parts[0], parts[1], parts[2], "")
            if origin not in others and len(others) < MAX_OTHER_ORIGINS:
                others.append(origin)
            continue
        if url not in kept:
            kept.append(url)
        if len(kept) > MAX_URLS:
            raise ValueError("the list holds more than %d URLs of the target: split it" % MAX_URLS)
    if not kept:
        raise ValueError("no URL of the list is on the target's own origin")
    return kept, dropped, others


def secrets_yaml(token: str, target: str) -> bytes:
    """The secrets file of Nuclei 3.11.1 for one bearer token and one domain (`host`, or `host:port` when the port is not the
    scheme's default, which is how Nuclei matches it). Strings are JSON strings, which YAML reads as written."""
    _scheme, host, port, _path = cmdkit.split_url(target, "the target")
    domain = "%s%s" % (host, ":%d" % port if port else "")
    return ("static:\n  - type: bearertoken\n    domains:\n      - %s\n    token: %s\n"
            % (json.dumps(domain), json.dumps(token))).encode("utf-8")


# ---------------------------------------------------------------- state, scope and the route

def _lock() -> dict:
    try:
        return provision.load_lock()
    except provision.IntegrityError as exc:
        raise Stop(5, "tools.lock.json: %s" % exc)


def _judge(root: Path, run_id: str):
    """The guard's own judge for this run: what it allows is what the egress proxy lets through."""
    return scanrun.judge_for(root, run_id)


def _route(root: Path, run_id: str, scope: object, urls: Sequence[str]) -> scanrun.Route:
    return scanrun.choose_route(root, run_id, scope, urls, ACTION_CLASS, _judge(root, run_id))


def _image_present(root: Path, lock: dict, environ: Mapping[str, str]) -> bool:
    code, _out, _err = RUNNER(["docker", "image", "inspect", provision.image_ref(NUCLEI_TOOL, lock)],
                              env=provision._env(environ), cwd=str(root), timeout=60.0)
    return code == 0


def _templates_folder(lock: dict, environ: Mapping[str, str], dry: bool) -> Path:
    """The folder the pinned templates archive unpacked to (checked: the marker, the sha256 and the folder). A dry run only shows
    the command, so it takes the folder where the install would put it."""
    try:
        return provision.release_path(TEMPLATES_TOOL, lock, environ)
    except provision.NotInstalled as exc:
        if not dry:
            raise Stop(4, "the Nuclei templates are not installed (%s): run provision.py install --tool %s --yes (the human must agree)"
                       % (plain_text(str(exc), 120), TEMPLATES_TOOL))
    return provision.release_target(TEMPLATES_TOOL, lock, environ)


def _read_spec(root: Path, run_id: str, value: str) -> dict:
    path = cmdkit.file_arg(root, value, "--openapi", MAX_SPEC_BYTES)
    try:
        if path.suffix.lower() in (".yml", ".yaml"):
            document = app_model.yaml_to_json(path, run_id)
        else:
            document = read_bounded_json(path, MAX_SPEC_BYTES)
    except provision.NotInstalled as exc:
        raise Stop(4, str(exc))
    except provision.IntegrityError as exc:
        raise Stop(5, "tools.lock.json: %s" % exc)
    except app_model.Exit as exc:
        raise Stop(exc.code, exc.message)
    except (ValueError, OSError) as exc:
        raise Stop(2, "--openapi: %s" % plain_text(mask_text(str(exc)), 160))
    if not isinstance(document, dict):
        raise Stop(2, "--openapi is a JSON or YAML object")
    return document


# ---------------------------------------------------------------- the command

def _out_dir(run_dir: Path, create: bool) -> Tuple[int, Path]:
    """The next `runs/<run>/dast/nuclei/<n>/`; created only when `create` is set."""
    return cmdkit.out_dir(run_dir / "dast" / NUCLEI_TOOL, create)


def cmd_nuclei(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = _need_run(root, args.run)
    lock = _lock()
    try:
        target = cmdkit.show_url(*cmdkit.split_url(args.target, "--target"))
    except ValueError as exc:
        raise Stop(2, str(exc))
    minutes = args.max_minutes
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= MAX_MINUTES:
        raise Stop(2, "the time budget is 1 to %d minutes" % MAX_MINUTES)
    _scheme, host, _port = cmdkit.origin_of(target, "--target")
    # the input first: a bad file is a usage error before anything is asked of Docker
    dropped, others = 0, []                                             # type: Tuple[int, List[str]]
    if args.openapi is not None:
        try:
            spec, mode = guarded_spec(_read_spec(root, args.run, args.openapi), target)
        except ValueError as exc:
            raise Stop(2, "--openapi: %s" % plain_text(str(exc), 200))
        text = json.dumps(spec, separators=(",", ":"))
        if len(text.encode("utf-8")) > MAX_SPEC_BYTES:
            raise Stop(2, "--openapi: the spec is larger than %d bytes once its servers are replaced" % MAX_SPEC_BYTES)
        input_name, count = SPEC_FILE, None
    else:
        path = cmdkit.file_arg(root, args.urls, "--urls", MAX_LIST_BYTES)
        try:
            kept, dropped, others = guarded_urls(path.read_text(encoding="utf-8", errors="strict"), target)
        except UnicodeDecodeError:
            raise Stop(2, "--urls is not UTF-8 text")
        except ValueError as exc:
            raise Stop(2, "--urls: %s" % plain_text(str(exc), 200))
        text, mode, input_name, count = "\n".join(kept) + "\n", "list", LIST_FILE, len(kept)
    scope = _scope(root)
    rate = pace_for(scope, target)
    token = None
    if args.role:
        try:
            token = role_token(scope, args.role, environ)
        except ValueError as exc:
            raise Stop(2, plain_text(str(exc), 200))
    route = _route(root, args.run, scope, [target])
    dry = args.dry_run
    if not dry and not _image_present(root, lock, environ):
        raise Stop(4, "the nuclei image is missing: run provision.py install --tool %s --yes (the human must agree)" % NUCLEI_TOOL)
    templates = _templates_folder(lock, environ, dry)
    n, folder = _out_dir(run_dir, create=not dry)
    mounts = [Mount(templates, TEMPLATES_DIR, "ro"), Mount(folder / input_name, "%s/%s" % (IN_DIR, input_name), "ro"),
              Mount(folder, OUT_DIR, "rw")]
    private: Optional[bytes] = secrets_yaml(token, target) if token is not None else None

    def build(secret_file: Optional[Path], network: str) -> List[str]:
        command_mounts = list(mounts)
        if secret_file is not None:
            command_mounts.append(Mount(secret_file, SECRETS_PATH, "ro"))
        inside = nuclei_argv(inputs=Path("%s/%s" % (IN_DIR, input_name)), input_mode=mode, rate=rate, proxy=route.proxy,
                             secrets=Path(SECRETS_PATH) if secret_file is not None else None, out=Path("%s/%s" % (OUT_DIR, JSONL)))
        command = provision.docker_argv(NUCLEI_TOOL, inside, lock=lock, network=network, mounts=command_mounts,
                                        labels=scanrun.labels(args.run, NUCLEI_TOOL))
        return guarded(root, target, ACTION_CLASS, args.run, SURFACE, minutes * 60 + GUARD_SLACK, command)

    if dry:
        with private_file(b"", suffix=".yaml") as stand_in:        # an empty private file of the same kind, only to build the command
            shown = build(stand_in if private is not None else None, route.network)
        sys.stdout.write(json.dumps([w.replace(str(stand_in), "<private>") for w in shown]) + "\n")
        return 0
    (folder / input_name).write_text(text, encoding="utf-8")
    write_json_atomic(folder / "invocation.json", {
        "schema": INVOCATION_SCHEMA, "tool": NUCLEI_TOOL, "mode": "dast", "target": target, "route": route.kind, "input": mode,
        "urls": count, "role": args.role, "minutes": minutes, "rate_per_minute": rate.per_minute})
    started = time.monotonic()
    with scanrun.session(root, args.run, route, lock=lock, runner=RUNNER, tool=NUCLEI_TOOL) as live:
        with contextlib.ExitStack() as stack:
            secret_file = stack.enter_context(private_file(private, suffix=".yaml")) if private is not None else None
            argv = build(secret_file, live.network)
            code, out, err = RUNNER(argv, env=scanrun.guard_env(environ), cwd=str(root), timeout=minutes * 60 + GUARD_SLACK)
            live.code = code
    seconds = round(time.monotonic() - started, 1)
    with secrets_scrub.active(root):
        cleaned = secrets_scrub.scrub_tree(folder, root)          # what the target echoed is hidden in Nuclei's own files
        err_text = secrets_scrub.scrub(err)
        log = secrets_scrub.scrub("%s\n%s" % (out, err))
    (folder / "run.log").write_bytes(log.encode("utf-8", "replace")[:MAX_LOG_BYTES])
    secrets_scrub.note_removed(root, args.run, SURFACE, NUCLEI_TOOL, cleaned)
    extra: Dict[str, object] = {"input": mode, "urls": count, "dropped": dropped, "other_origins": others}
    if code in GUARD_CODES:
        # every attempt is a note, so the report never shows Nuclei as never tried: a timeout and a command that would not start
        # failed, the guard's 125 (or the engine's, the same number) is a refusal
        shown, note_status, why = GUARD_OUTCOMES[code]
        tail = mask_text(err_text.strip()[-300:])
        if code == 124:
            _warn("nuclei timed out (exit 124, the budget was %d minutes): its container was removed" % minutes)
        elif code == 125:
            _warn("nuclei did not run (exit 125): the guard refused it, or the Docker engine could not start the container: %s" % tail)
        else:
            _warn("the guard did not run nuclei (exit %d): %s" % (code, tail))
        refusal: Dict[str, object] = {"scanner": NUCLEI_TOOL, "status": note_status, "exit": code, "results": 0,
                                      "seconds": seconds, "error": why + ("; " + tail if tail and code != 124 else "")}
        scanrun.note(root, args.run, refusal)
        sys.stdout.write(json.dumps({"tool": NUCLEI_TOOL, "out": str(folder), "exit": code, "status": shown, **extra,
                                     **cleaned.to_json()}) + "\n")
        return code
    reasons: List[str] = []
    results = 0
    reported = (folder / JSONL).is_file()
    if not reported:
        reasons.append("no output file %s" % JSONL)
    if code not in RUN_EXIT_CODES:
        reasons.append("Nuclei exited with %d" % code)
    failed = bool(reasons)
    if not failed:
        try:
            results = dast_import.count_results(NUCLEI_TOOL, folder)
        except (ValueError, OSError) as exc:
            failed = True
            reasons.append("the output could not be read: %s" % plain_text(str(exc), 100))
    done: Dict[str, object] = {"scanner": NUCLEI_TOOL, "status": "failed" if failed else "ran", "exit": code,
                               "results": 0 if failed else results, "seconds": seconds}
    if failed:
        tail = secrets_scrub.scrub(err_text.strip()[-300:]) if err_text.strip() else ""
        done["error"] = "; ".join(reasons + ([tail] if tail else []))
    scanrun.note(root, args.run, done)
    sys.stdout.write(json.dumps({"tool": NUCLEI_TOOL, "out": str(folder), **done, **extra, **cleaned.to_json()}) + "\n")
    if dropped:
        _warn("%d URL(s) of the list are not on the target's origin and were not scanned: run again with --target %s"
              % (dropped, " or ".join(others) if others else "their origin"))
    if not cleaned.ok:
        _warn("nuclei left a file that could not be cleaned of a secret value: %s" % ", ".join(cleaned.failed[:3]))
        return 5
    return 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nuclei_cmd.py", description="Nuclei DAST on pinned, offline templates.", allow_abbrev=False)
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("nuclei", help="run Nuclei -dast against one target", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--target", required=True, metavar="URL", help="the origin to scan; the guard sees exactly this")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--openapi", metavar="FILE", help="an OpenAPI 3 or Swagger 2 file inside the project (JSON, or YAML through "
                                                         "yq); its servers are replaced by the target")
    group.add_argument("--urls", metavar="FILE", help="a list of URLs inside the project, one per line, with their query strings; "
                                                      "only the target's own origin is scanned")
    p.add_argument("--role", help="a role of scope.yml: Nuclei sends its token as a Bearer header to the target's host only")
    p.add_argument("--max-minutes", type=int, default=DEFAULT_MINUTES, metavar="N",
                   help="time budget, 1 to %d (default %d); the guard stops the container after it" % (MAX_MINUTES, DEFAULT_MINUTES))
    p.add_argument("--dry-run", action="store_true", help="print the guard command as JSON and create nothing")
    p.set_defaults(func=cmd_nuclei)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
