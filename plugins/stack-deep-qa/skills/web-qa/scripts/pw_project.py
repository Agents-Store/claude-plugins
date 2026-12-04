"""The Playwright spec project of one run: `runs/<run>/web/project/` with `specs/` and `results/`.

`init` writes the browser policy, copies the fixture, the policy module and the config from `assets/` and links
`node_modules` to the provisioned `web-node` install. `test` runs one flow's spec through the guard at the
flow's class, up to N attempts; a flow above observe gets `sandbox.py reset` between attempts. It prints
`{"attempts": [{"n", "exit", "report", "log"}]}` and exits 0 when the attempts ran, whatever their result. When the
guard asks for an approval or refuses to start the spec, the loop stops and that exit code (3, 4 or 125) is
returned. Other exit codes: 2 usage, 4 a tool is not installed or the base URL is outside the scope, 5 bad state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import shutil
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import guard_argv, paths, read_json, write_json_atomic  # noqa: E402
import flows  # noqa: E402
from masking import mask_text  # noqa: E402
import origins  # noqa: E402
import provision  # noqa: E402

ASSETS = _HERE.parent / "assets"
ASSET_FILES = ("playwright.config.ts", "deep-qa-fixture.ts", "policy.ts")
META_SCHEMA = "deep-qa/web-project@1"
META_FILE = "project.json"
DEFAULT_ATTEMPTS = 3
MAX_ATTEMPTS = 10
ATTEMPT_TIMEOUT = 1800.0
MAX_LOG_BYTES = 262144
GUARD_CODES = (3, 4, 125)
NODE_TOOL, BROWSER_TOOL = "web-node", "playwright-chromium"
NODE_BIN = Path("node_modules") / ".bin" / "playwright"

RUNNER = provision.RUNNER            # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)


class Refused(Exception):
    """A command that cannot run: carries the exit code."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def _warn(text: str) -> None:
    sys.stderr.write("%s\n" % text)


def _web_dir(root: Path, run_id: str) -> Path:
    return paths.run_dir(root, run_id) / "web"


def _need_run(root: Path, run_id: str) -> Path:
    folder = paths.run_dir(root, run_id)
    if not folder.is_dir():
        raise Refused("no such run: %s" % run_id)
    return folder


def _node_install(environ: Mapping[str, str]) -> Path:
    try:
        lock = provision.load_lock()
        directory = provision.install_dir(NODE_TOOL, lock, environ)
    except (provision.IntegrityError, ValueError) as exc:
        raise Refused("tools.lock.json: %s" % exc, 5)
    if not (directory / NODE_BIN).is_file() or not (directory / "node_modules" / "@playwright" / "test").is_dir():
        raise Refused("%s is not installed: run provision.py install --tool %s --yes" % (NODE_TOOL, NODE_TOOL), 4)
    return directory


def _browsers_path(environ: Mapping[str, str]) -> Path:
    return provision.install_dir(BROWSER_TOOL, provision.load_lock(), environ)


# ---------------------------------------------------------------- init

def cmd_init(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    root = args.root_path
    _need_run(root, args.run)
    install = _node_install(environ)
    try:
        _policy_file, _config, policy = origins.write_policy(root, args.run, environ)
    except origins.StateError as exc:
        raise Refused(str(exc), 5)
    if not origins.allowed(policy, args.base):
        raise Refused("--base %s is outside the scope's browser origins" % args.base, 4)
    web = _web_dir(root, args.run)
    project = web / "project"
    (project / "specs").mkdir(parents=True, exist_ok=True)
    (project / "results").mkdir(exist_ok=True)
    for name in ASSET_FILES:
        shutil.copyfile(str(ASSETS / name), str(project / name))
    write_json_atomic(project / "package.json", {"private": True})
    link = project / "node_modules"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(install / "node_modules")
    write_json_atomic(web / META_FILE, {"schema": META_SCHEMA, "base_url": args.base})
    sys.stdout.write("%s\n" % project)
    return 0


# ---------------------------------------------------------------- test

def _meta(web: Path) -> dict:
    try:
        meta = read_json(web / META_FILE, None)
    except ValueError:
        raise Refused("web/%s is unreadable" % META_FILE, 5)
    if meta is None:
        raise Refused("this run has no spec project: run pw_project.py init first")
    if not isinstance(meta, dict) or meta.get("schema") != META_SCHEMA or not isinstance(meta.get("base_url"), str):
        raise Refused("web/%s is not %s" % (META_FILE, META_SCHEMA), 5)
    return meta


def _find_flow(run_dir: Path, flow_id: str) -> dict:
    try:
        document = flows.load(run_dir)
    except ValueError as exc:
        raise Refused(str(exc), 5)
    for flow in document["flows"]:
        if flow["id"] == flow_id:
            return flow
    raise Refused("no such flow: %s" % flow_id)


def _spec_path(flow: dict) -> str:
    spec = flow.get("spec") or "specs/%s.spec.ts" % flow["id"]
    if not isinstance(spec, str) or spec.startswith("/") or "\\" in spec:
        raise Refused("the flow's spec must be a path under specs/")
    parts = spec.split("/")
    if ".." in parts or parts[0] != "specs":
        raise Refused("the flow's spec must be a path under specs/")
    return spec


def _save_log(path: Path, out: str, err: str) -> None:
    text = mask_text("%s\n%s" % (out, err))
    path.write_bytes(text.encode("utf-8", "replace")[:MAX_LOG_BYTES])


def cmd_test(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    root = args.root_path
    run_dir = _need_run(root, args.run)
    web = _web_dir(root, args.run)
    project = web / "project"
    meta = _meta(web)
    if not project.is_dir():
        raise Refused("this run has no spec project: run pw_project.py init first")
    flow = _find_flow(run_dir, args.flow)
    if flow["surface"] != "web":
        raise Refused("flow %s is a %s flow, not a web flow" % (args.flow, flow["surface"]))
    attempts = args.attempts
    if attempts < 1 or attempts > MAX_ATTEMPTS:
        raise Refused("--attempts must be between 1 and %d" % MAX_ATTEMPTS)
    spec = _spec_path(flow)
    if not (project / spec).is_file():
        _warn("warning: %s does not exist yet" % spec)
    install = _node_install(environ)
    browsers = _browsers_path(environ)
    if not browsers.is_dir():
        _warn("warning: %s is not installed: run provision.py install --tool %s --yes" % (BROWSER_TOOL, BROWSER_TOOL))
    policy_file = web / origins.POLICY_FILE
    if not policy_file.is_file():
        raise Refused("this run has no browser policy: run pw_project.py init first")
    cls, base = flow["class"], meta["base_url"]
    sandboxed = (run_dir / "env.json").exists()
    if cls != "observe" and attempts > 1 and not sandboxed:
        _warn("warning: flow %s is %s and the run has no sandbox: its attempts share state" % (args.flow, cls))
    reset = [sys.executable, "-B", str(Path(provision.__file__).resolve().with_name("sandbox.py")),
             "--root", str(root), "reset", "--run", args.run]
    done: List[Dict[str, object]] = []
    code = 0
    for n in range(1, attempts + 1):
        if n > 1 and cls != "observe" and sandboxed:
            reset_code, _out, err = RUNNER(reset, env=dict(environ), cwd=str(root), timeout=ATTEMPT_TIMEOUT)
            if reset_code != 0:
                _warn("sandbox reset failed (exit %d): %s" % (reset_code, mask_text(err.strip()[-300:])))
                code = 4
                break
        report = project / "results" / ("%s-%d.json" % (args.flow, n))
        env = dict(environ)
        env.update({"DEEP_QA_POLICY": str(policy_file), "DEEP_QA_BASE_URL": base,
                    "PLAYWRIGHT_BROWSERS_PATH": str(browsers), "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report)})
        argv = guard_argv("--root", str(root), "run", "--target", base, "--class", cls, "--run", args.run,
                          "--flow", args.flow, "--surface", "web", "--", str(install / NODE_BIN), "test", spec,
                          "--config", str(project / "playwright.config.ts"))
        status, out, err = RUNNER(argv, env=env, cwd=str(project), timeout=ATTEMPT_TIMEOUT)
        log = project / "results" / ("%s-%d.log" % (args.flow, n))
        _save_log(log, out, err)
        done.append({"n": n, "exit": status, "report": str(report) if report.is_file() else None, "log": str(log)})
        if status in GUARD_CODES:
            _warn("the guard did not run the spec (exit %d): %s" % (status, mask_text(err.strip()[-300:])))
            code = status
            break
    sys.stdout.write(json.dumps({"attempts": done}, indent=2) + "\n")
    return code


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pw_project.py", description="The Playwright spec project of a run.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("init", help="create the spec project of a run")
    p.add_argument("--run", required=True)
    p.add_argument("--base", required=True, metavar="URL", help="the app's base URL, inside the scope")
    p.set_defaults(func=cmd_init)
    p = sub.add_parser("test", help="run one flow's spec through the guard")
    p.add_argument("--run", required=True)
    p.add_argument("--flow", required=True)
    p.add_argument("--attempts", type=int, default=DEFAULT_ATTEMPTS, metavar="N")
    p.set_defaults(func=cmd_test)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    args.root_path = root
    try:
        if not root.is_dir():
            raise Refused("--root is not a directory")
        paths.check_state_dir(root)
        return int(args.func(args, os.environ))
    except Refused as exc:
        _warn(str(exc))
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
