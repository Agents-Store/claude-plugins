"""Regression tests from a run: the flows that passed become the project's own tests, on a local branch.

`plan` lists what would be copied (and, for an MCP server, what it generates: see below): the Playwright specs of passed web flows (with the helpers they import from `specs/`, those
helpers import in turn, and the fixture and the policy file, so the layout is kept and `../deep-qa-fixture` still resolves) into `<test dir>/deep-qa/`, the
Hurl flows whose newest report says `success: true` into `tests/hurl/deep-qa/`, and the Maestro flows of Android and iOS whose newest JUnit
case passed into `.maestro/deep-qa/` (with the subflows they run). What is copied is what ran: the private copy of the flows that `maestro_cmd.py test`
kept next to the report that passed them (`mobile/maestro/<n>/flows/`), read the way `maestro_cmd.Snapshot` reads it and checked again with
`maestro_cmd.check_flow`; a flow file of `mobile/flows/` that has changed since is refused ("edited since its run"). A flow that fails the check stays out,
and the plan's `refused` says why. `write` needs `--yes`, which the
agent passes only after the human agreed. It checks everything first, then creates the branch `deep-qa/<run>` in a
git worktree under `.deep-qa/codify/<run>`, copies the files (never over a file the project already has, never a
link, never a file with a secret value in it), commits, and logs `test.generated` once per test file. It never pushes, fetches,
resets or checks out anything in the main worktree, and never touches `package.json`: the human adds the dev
dependencies it prints. MCP: for the server of a run that has an inventory, `plan` generates `tests/deep_qa/test_mcp_<name>.py` (a Python server: the SDK client in memory, `pytest-asyncio`) or
`tests/deep-qa/mcp-<name>.test.ts` (a TypeScript one: `createMcpHandler` and a fetch-overriding `StreamableHTTPClientTransport`, vitest) with a `tools/list` hash snapshot, a plain and a wrong-typed call
per tool and a negative test for each confirmed probe finding (`mcp_codify.py`); a server in another language is listed under `mcp.unsupported` with the reason and nothing is written for it. The file
carries the spec revision of the run and its dev dependencies with their pinned versions, which `dev_dependencies` prints too. Exit codes: 0 ok, 1 git or the ledger failed after the checks (branch and worktree stay),
2 usage, 3 needs `--yes`, 4 refused or nothing to codify, 5 unreadable state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import os
import posixpath
import re
import shlex
import stat
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

_HERE = str(Path(__file__).resolve().parent)
_WEBQA = str(Path(__file__).resolve().parents[2] / "web-qa" / "scripts")
_MOBQA = str(Path(__file__).resolve().parents[2] / "mobile-qa" / "scripts")
_MCPQA = str(Path(__file__).resolve().parents[2] / "mcp-qa" / "scripts")
for _folder in (_HERE, _WEBQA, _MOBQA, _MCPQA):
    if _folder not in sys.path:
        sys.path.insert(0, _folder)

import app_model  # noqa: E402
import build_app  # noqa: E402
import cmdkit  # noqa: E402
import flows  # noqa: E402
import maestro_cmd  # noqa: E402
import mcp_codify  # noqa: E402
import mobile_results  # noqa: E402
import provision  # noqa: E402
import pw_project  # noqa: E402
from app_model import Exit  # noqa: E402
from common import guard_argv, paths, read_bounded_json  # noqa: E402
from masking import mask_text, mask_text_keep_refs  # noqa: E402
import secret_file  # noqa: E402
import secrets_scrub  # noqa: E402

BRANCH_PREFIX = "deep-qa/"
HURL_DIR = "tests/hurl/deep-qa"
MAESTRO_DIR = ".maestro/deep-qa"
MAESTRO_RUNS = "mobile/maestro"         # `maestro_cmd.py test` writes runs/<run>/mobile/maestro/<n>/report.xml
MAESTRO_FLOWS = "mobile/flows"
MCP_DIR = "mcp"                         # runs/<run>/mcp/ is where `mcp_cmd.py` and `mcp_probe.py` leave their files
MCP_GENERATED = "mcp/codify"            # the generated MCP test files, written into the run folder at `plan` so that `write` reads and checks them like any other source
MCP_DESTINATIONS = (mcp_codify.PY_DIR + "/", mcp_codify.TS_DIR + "/")      # where they land in the project: tests/deep_qa/test_mcp_<name>.py and tests/deep-qa/mcp-<name>.test.ts
DEFAULT_TEST_DIR = "e2e"
MAX_FILE_BYTES = 1048576
MAX_CONFIG_BYTES = 256 * 1024
MAX_REPORT_BYTES = 16 * 1024 * 1024
MAX_REPORT_DEPTH = 64
MAX_REPORTS = 1000
MAX_FILES = 200
STATE_FOLDER = ".deep-qa/codify"
FIXTURE = "deep-qa-fixture.ts"
POLICY = "policy.ts"
PROJECT = "web/project"
CONFIG_NAMES = ("playwright.config.ts", "playwright.config.js", "playwright.config.mjs", "playwright.config.cjs")
PINNED = ("@playwright/test", "@axe-core/playwright")
COMMIT_MESSAGE = "test(deep-qa): regression tests from run %s"

RUNNER = provision.RUNNER          # patchable, as in sandbox.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)
FLOW_READ = None                   # a test's reader of a Maestro flow file (its YAML documents); None is the pinned yq, as `maestro_cmd` reads it

_TEST_DIR_RE = re.compile(r"testDir\s*:\s*['\"]([^'\"]+)['\"]")
_HURL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,94}\.hurl", re.ASCII)
_REQUIRE_TRUE = "export const REQUIRE_POLICY = true"
_REQUIRE_FALSE = "export const REQUIRE_POLICY = false"


# ---------------------------------------------------------------- small helpers

def _say(obj: object) -> None:
    sys.stdout.write(json.dumps(obj, indent=2) + "\n")


def _git(root: Path, *args: str, timeout: float = 120.0) -> Tuple[int, str, str]:
    return RUNNER(["git", *args], cwd=str(root), timeout=timeout)


def _brief(text: str) -> str:
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return mask_text(first)[:300]


def _clean_rel(value: object) -> bool:
    """Whether `value` is a relative path that stays where it starts: no empty, `.` or `..` part, no leading `/`,
    backslash, colon or control character. Run files are untrusted input; flows.json is not validated on load."""
    return (isinstance(value, str) and 0 < len(value) <= 400 and not value.startswith("/") and "\\" not in value
            and ":" not in value and not any(ord(c) < 32 or ord(c) == 127 for c in value)
            and all(part not in ("", ".", "..") for part in value.split("/"))
            and posixpath.normpath(value) == value)


def _regular(base: Path, rel: str) -> Optional[Path]:
    """`base/rel` when `base`, every folder on the way and the file itself are real (no link), else None."""
    if not _clean_rel(rel):
        return None
    try:
        if not stat.S_ISDIR(os.lstat(str(base)).st_mode):
            return None
        current = Path(base)
        parts = rel.split("/")
        for index, part in enumerate(parts):
            current = current / part
            mode = os.lstat(str(current)).st_mode
            if stat.S_ISLNK(mode):
                return None
            if not (stat.S_ISREG(mode) if index == len(parts) - 1 else stat.S_ISDIR(mode)):
                return None
    except OSError:
        return None
    return current


def _listing(folder: Path) -> Optional[List[str]]:
    """The names in a real folder, sorted; None when it is missing, a link, or unreadable."""
    try:
        if not stat.S_ISDIR(os.lstat(str(folder)).st_mode):
            return None
        return sorted(os.listdir(str(folder)))
    except OSError:
        return None


# ---------------------------------------------------------------- the plan

def test_dir(root: Path) -> str:
    """The project's Playwright test folder, relative to `root`: `testDir` of the first config file, else `e2e`.
    An absolute value, one with `..`, `.` or empty parts, or one that is odd in any other way gives the default."""
    for name in CONFIG_NAMES:
        config = Path(root) / name
        if not config.is_file():
            continue
        try:
            with open(str(config), "rb") as handle:
                text = handle.read(MAX_CONFIG_BYTES).decode("utf-8", errors="replace")
        except OSError:
            return DEFAULT_TEST_DIR
        match = _TEST_DIR_RE.search(text)
        if match is None:
            return DEFAULT_TEST_DIR
        value = match.group(1)
        while value.startswith("./"):
            value = value[2:]
        value = value.rstrip("/")
        if (not value or len(value) > 200 or value.startswith("/") or "\\" in value or ":" in value
                or any(ord(c) < 32 or ord(c) == 127 for c in value)
                or any(part in ("", ".", "..") or part.lower() == ".git" for part in value.split("/"))):
            return DEFAULT_TEST_DIR
        return value
    return DEFAULT_TEST_DIR


def _passed_hurl(run_dir: Path, names: Sequence[str]) -> Tuple[Set[str], int]:
    """The flow files whose newest report names them with `success: true`, and how many folders or files were
    unusable. Reports are consulted newest first (the highest integer folder). A newest report that cannot be
    read stops the search: it might have named the flow, so an older pass must not decide for it."""
    skipped = 0
    folders = _listing(run_dir / "api" / "hurl") or []
    numbered = sorted((n for n in folders if re.fullmatch(r"[0-9]{1,9}", n)), key=int, reverse=True)
    skipped += len(folders) - len(numbered)
    wanted = set(names)
    decided: Dict[str, bool] = {}
    for count, number in enumerate(numbered):
        report = _regular(run_dir, "api/hurl/%s/report.json" % number)
        document: object = None
        if report is not None and count < MAX_REPORTS:
            try:
                document = read_bounded_json(report, MAX_REPORT_BYTES, MAX_REPORT_DEPTH)
            except (ValueError, OSError, RecursionError):
                document = None
        if not isinstance(document, list):
            skipped += 1
            break
        seen: Dict[str, bool] = {}
        for element in document[:MAX_REPORTS]:
            if not isinstance(element, dict) or not isinstance(element.get("filename"), str):
                continue
            name = element["filename"].replace("\\", "/").rsplit("/", 1)[-1]
            if name in wanted and name not in decided:
                seen[name] = seen.get(name, True) and element.get("success") is True
        decided.update(seen)
    return {name for name, ok in decided.items() if ok}, skipped


def _passed_maestro(run_dir: Path, names: Sequence[str]) -> Tuple[Dict[str, str], int]:
    """`{flow: the number of the run folder whose report passed it}` for the flows whose newest JUnit report that names them says they passed, and how many folders or files were unusable. Reports are consulted newest first
    (the highest integer folder under `mobile/maestro`). A newest report that is there but cannot be read stops the search: it might have named the flow, so
    an older pass must not decide for it. A folder with no report (a run that never reached one) names nothing and is passed over."""
    skipped = 0
    folders = _listing(run_dir / MAESTRO_RUNS) or []
    numbered = sorted((n for n in folders if re.fullmatch(r"[0-9]{1,9}", n)), key=int, reverse=True)
    skipped += len(folders) - len(numbered)
    wanted = set(names)
    decided: Dict[str, Tuple[bool, str]] = {}
    for count, number in enumerate(numbered):
        rel = "%s/%s/%s" % (MAESTRO_RUNS, number, mobile_results.REPORT_FILE)
        if not os.path.lexists(str(run_dir / rel)):
            skipped += 1
            continue
        outcomes: Optional[Dict[str, bool]] = None
        report = _regular(run_dir, rel)
        if report is not None and count < MAX_REPORTS:
            try:
                outcomes = mobile_results.flow_outcomes(report)
            except (ValueError, OSError):
                outcomes = None
        if outcomes is None:
            skipped += 1
            break
        for name, ok in outcomes.items():
            if name in wanted and name not in decided:
                decided[name] = (ok, number)
    return {name: number for name, (ok, number) in decided.items() if ok}, skipped


def _mobile_app(root: Path, run_id: str, surface: str) -> Tuple[str, object]:
    """`(the scope's app id for the surface, the scope)`; Exit 4 when the scope has none, or is not usable."""
    try:
        scope = cmdkit.need_scope(root)
        if surface == "android":
            return build_app.devstate.android_app(root, None), scope          # from the scope alone: the run's device may be an iOS simulator (a mixed scope), which `resolve_app` refuses
    except cmdkit.Stop as exc:
        raise Exit(5 if exc.code == 5 else 4, "a Maestro flow is read again before it is copied, and that needs the scope's %s app: %s" % (surface, exc.message))
    apps = [t for t in scope.targets if t.kind == "app" and t.platform == surface]
    if len(apps) != 1:
        raise Exit(4, "a Maestro flow is read again before it is copied, and that needs exactly one %s app target in scope.yml (it has %d)" % (surface, len(apps)))
    return apps[0].match, scope


def _same_as_now(run_dir: Path, rel: str, kept: bytes) -> Optional[str]:
    """None when `mobile/flows/<rel>` is, byte for byte, what the run kept; else the reason it is not."""
    gone = "edited since its run: %s/%s is gone, or is a link or not a regular file" % (MAESTRO_FLOWS, rel)
    if _regular(run_dir, "%s/%s" % (MAESTRO_FLOWS, rel)) is None:                 # no link on the way from the run folder
        return gone
    try:
        now = maestro_cmd._read_regular(run_dir / MAESTRO_FLOWS, run_dir / MAESTRO_FLOWS / rel)
    except maestro_cmd.Refused:
        return gone
    return None if now == kept else "edited since its run: %s/%s is not the file that ran" % (MAESTRO_FLOWS, rel)


def _checked_copy(root: Path, run_dir: Path, run_id: str, number: str, name: str, app: str, scope: object) -> Tuple[List[Tuple[str, bytes]], Optional[str]]:
    """`([(path below the flows folder, bytes)], None)` for the flow `name` and its subflows as run `number` ran them (`mobile/maestro/<number>/flows/`), read once through
    `maestro_cmd.Snapshot` (no link, regular files, at most `FLOW_LIMIT` bytes) and judged by `check_flow` on that very copy; `([], reason)` when it cannot be copied.
    Stop is `maestro_cmd`'s own for a reader that cannot run (no yq, a damaged lock) and ends the plan."""
    kept = "%s/%s/flows" % (MAESTRO_RUNS, number)
    if _regular(run_dir, "%s/%s.yaml" % (kept, name)) is None:
        return [], "the run kept no copy of this flow (%s/%s.yaml is missing, or a link)" % (kept, name)
    source = Path(os.path.realpath(str(run_dir / kept)))
    with secret_file.private_dir() as private:
        snapshot = maestro_cmd.Snapshot(run_id, source, private)
        if FLOW_READ is not None:
            snapshot.parse = FLOW_READ
        try:
            result = maestro_cmd.check_flow(source / (name + ".yaml"), root=root, run_id=run_id, app=app, scope=scope, read=snapshot.read)
            snapshot.verify()
        except maestro_cmd.Refused as exc:
            return [], mask_text(str(exc))[:300]
        found = []
        for rel in [name + ".yaml"] + list(result.subflows):
            if not _clean_rel(rel):
                return [], "it runs a subflow with an unusable path: %s" % mask_text(repr(rel))[:100]
            found.append((rel, (private / rel).read_bytes()))
    return found, None


def _mobile_files(root: Path, run_dir: Path, run_id: str, document: dict, add) -> Tuple[List[Dict[str, str]], int]:
    """`(refused, skipped)`: the Maestro flows of the run that passed, added with the subflows they run through `add`; the flows that passed but cannot be
    copied, each with its reason. A copied file is the one the passing run kept (`_checked_copy`), after `mobile/flows/` is shown to hold the same bytes."""
    refused: List[Dict[str, str]] = []
    chosen = [f for f in document["flows"] if f["surface"] in flows.MOBILE_SURFACES and f.get("spec") is not None]
    for flow in chosen:
        if not _clean_rel(flow["spec"]):
            raise Exit(4, "a flow names a spec path that is not a plain relative path: %s" % mask_text(repr(flow["spec"]))[:100])
    named: Dict[str, dict] = {}
    for flow in chosen:
        found = flows.MOBILE_SPEC_RE.fullmatch(flow["spec"])
        if found is None or ".." in found.group(1):
            refused.append({"flow": flow["id"], "reason": "its spec is not %s/<name>.yaml" % MAESTRO_FLOWS})
            continue
        named.setdefault(found.group(1), flow)
    if not named:
        return refused, 0
    passed, skipped = _passed_maestro(run_dir, sorted(named))
    contexts: Dict[str, Tuple[str, object]] = {}
    for name in sorted(passed):
        flow = named[name]
        surface = flow["surface"]
        if surface not in contexts:
            contexts[surface] = _mobile_app(root, run_id, surface)
        app, scope = contexts[surface]
        try:
            copy, reason = _checked_copy(root, run_dir, run_id, passed[name], name, app, scope)
        except cmdkit.Stop as exc:
            raise Exit(5 if exc.code == 5 else 4, "a Maestro flow could not be read again: %s" % _brief(exc.message))
        for rel, data in copy:
            reason = reason or _same_as_now(run_dir, rel, data)
        if reason is not None:
            refused.append({"flow": flow["id"], "reason": reason})
            continue
        kept = "%s/%s/flows" % (MAESTRO_RUNS, passed[name])
        for rel, data in copy:
            digest = hashlib.sha256(data).hexdigest()
            extra = {"surface": surface} if rel == name + ".yaml" else {}
            add("%s/%s" % (kept, rel), "%s/%s" % (MAESTRO_DIR, rel), sha256=digest, **extra)
    return refused, skipped


def _mcp_files(root: Path, run_dir: Path, run_id: str, add) -> Tuple[List[Dict[str, str]], List[str], Dict[str, str]]:
    """`(unsupported, notes, dev dependencies)` of the MCP source: the test files `mcp_codify.build` generates from the run's inventory and its confirmed probe findings, written under
    `runs/<run>/mcp/codify/` (never over a link) and added with the SHA-256 of what was written, so `write` checks that they did not change after the plan. A server in a language the generator has no
    test client for is `unsupported` with its reason and writes nothing."""
    built = mcp_codify.build(root, run_dir, run_id)
    folder = run_dir / MCP_GENERATED
    for dst, text in built.files:
        if not any(dst.startswith(prefix) for prefix in MCP_DESTINATIONS) or not _clean_rel(dst):
            raise Exit(4, "the MCP generator named a destination outside tests/deep_qa and tests/deep-qa: %s" % mask_text(repr(dst))[:100])
        name = dst.rsplit("/", 1)[-1]
        data = text.encode("utf-8")
        if os.path.lexists(str(folder)) and (os.path.islink(str(folder)) or not os.path.isdir(str(folder))):
            raise Exit(4, "%s is a link or not a folder" % MCP_GENERATED)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / name
        if target.is_symlink():
            raise Exit(4, "%s/%s is a link" % (MCP_GENERATED, name))
        target.write_bytes(data)
        add("%s/%s" % (MCP_GENERATED, name), dst, sha256=hashlib.sha256(data).hexdigest())
    return built.unsupported, built.notes, built.dev_dependencies


def plan(root: Path, run_id: str) -> dict:
    """What `write` would do: `{branch, worktree, files: [{src, dst}], dev_dependencies, skipped, refused, mcp: {unsupported, notes}}`. `src` is
    relative to the run folder, `dst` to the project root; a Maestro file's entry also holds the `sha256` of the bytes that were checked, a flow's its `surface`. `refused` lists the Maestro flows that passed
    and were not copied, each `{flow, reason}`. Raises Exit(2) for a run that does not exist."""
    root = Path(root)
    run_dir = app_model.need_run(root, run_id)
    try:
        document = flows.load(run_dir)
    except ValueError as exc:
        raise Exit(5, str(exc))
    base = test_dir(root) + "/deep-qa"
    files: List[Dict[str, str]] = []
    taken: Set[str] = set()

    def add(src: str, dst: str, **extra: str) -> None:
        if dst not in taken:
            taken.add(dst)
            files.append({"src": src, "dst": dst, **extra})

    chosen = [f["spec"] for f in document["flows"] if f["surface"] == "web" and f["status"] == "passed"
              and f.get("spec") is not None]
    for spec in chosen:
        if not _clean_rel(spec):
            raise Exit(4, "a passed flow names a spec path that is not a plain relative path: %s" % mask_text(repr(spec))[:100])
    specs = sorted({spec for spec in chosen if spec.startswith("specs/")})
    for spec in specs:
        add("%s/%s" % (PROJECT, spec), "%s/%s" % (base, spec))
        for helper in pw_project.spec_helpers(run_dir / PROJECT, spec):      # what the spec imports from specs/, kept as laid out
            add("%s/%s" % (PROJECT, helper), "%s/%s" % (base, helper))
    if specs:
        for name in (FIXTURE, POLICY):
            add("%s/%s" % (PROJECT, name), "%s/%s" % (base, name))

    skipped = 0
    listed = _listing(run_dir / "api" / "flows") or []
    names = []
    for name in listed:
        if not name.endswith(".hurl"):
            continue
        if _HURL_NAME_RE.fullmatch(name) is None or ".." in name:
            raise Exit(4, "api/flows holds a file with an unusable name: %s" % mask_text(repr(name))[:100])
        if _regular(run_dir, "api/flows/" + name) is None:
            skipped += 1
            continue
        names.append(name)
    passed, bad = _passed_hurl(run_dir, names)
    skipped += bad
    for name in names:
        if name in passed:
            add("api/flows/" + name, "%s/%s" % (HURL_DIR, name))

    refused, unreadable = _mobile_files(root, run_dir, run_id, document, add)
    skipped += unreadable
    unsupported, mcp_notes, mcp_pins = _mcp_files(root, run_dir, run_id, add)

    pins: Dict[str, str] = {}
    if specs:
        try:
            packages = provision.load_lock()["tools"]["web-node"]["packages"]
            pins = {name: packages[name] for name in PINNED}
        except (provision.IntegrityError, KeyError, TypeError) as exc:
            raise Exit(5, "tools.lock.json has no pins for %s (%s)" % (", ".join(PINNED), type(exc).__name__))
    pins.update(mcp_pins)
    branch = BRANCH_PREFIX + run_id
    return {"branch": branch, "worktree": str(root / STATE_FOLDER / run_id), "files": files,
            "dev_dependencies": pins, "skipped": skipped, "refused": refused, "mcp": {"unsupported": unsupported, "notes": mcp_notes}}


# ---------------------------------------------------------------- the checks of `write`

def _tracked(root: Path) -> Tuple[Set[str], Set[str]]:
    """Every path in HEAD, and every folder that holds one."""
    code, out, err = _git(root, "ls-tree", "-r", "-z", "--name-only", "HEAD")
    if code != 0:
        raise Exit(4, "cannot list HEAD: %s" % _brief(err))
    names = {n for n in out.split("\0") if n}
    folders: Set[str] = set()
    for name in names:
        parts = name.split("/")
        for i in range(1, len(parts)):
            folders.add("/".join(parts[:i]))
    return names, folders


def _check_repository(root: Path, branch: str, worktree: Path) -> None:
    code, out, _err = _git(root, "rev-parse", "--show-toplevel")
    if code != 0 or os.path.realpath(out.strip()) != os.path.realpath(str(root)):
        raise Exit(4, "the project root must be the top level of a git repository")
    code, _out, _err = _git(root, "rev-parse", "--verify", "--quiet", "HEAD")
    if code != 0:
        raise Exit(4, "the repository has no commit yet: commit once, then codify")
    code, _out, _err = _git(root, "rev-parse", "--verify", "--quiet", "refs/heads/" + branch)
    if code == 0:
        raise Exit(4, "the branch %s exists; remove it or use another run" % branch)
    if os.path.lexists(str(worktree)):
        raise Exit(4, "%s exists; remove it first" % STATE_FOLDER + "/" + worktree.name)


def _check_destinations(root: Path, files: Sequence[Dict[str, str]]) -> None:
    names, folders = _tracked(root)
    for item in files:
        dst = item["dst"]
        parts = dst.split("/")
        if dst in names or dst in folders or any("/".join(parts[:i]) in names for i in range(1, len(parts))):
            raise Exit(4, "%s is already in the project; codify never overwrites a file" % mask_text(dst))


def _read_sources(run_dir: Path, files: Sequence[Dict[str, str]]) -> Dict[str, bytes]:
    """The content to write for every destination, after the checks of a source: a regular file inside the run
    folder, small, UTF-8, holding no secret value. The fixture comes back with the policy requirement off."""
    project = secrets_scrub.root_of(run_dir)
    if project is None:                     # the secret values come from the project's scope: with no project there is nothing to check by
        raise Exit(4, "the run folder is not <project>/.deep-qa/runs/<run id>: codify cannot tell which secret values to look for")
    out: Dict[str, bytes] = {}
    for item in files:
        src = item["src"]
        path = _regular(run_dir, src)
        if path is None:
            raise Exit(4, "%s is missing, or is a link or not a regular file" % mask_text(src))
        with open(str(path), "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise Exit(4, "%s is larger than %d bytes" % (mask_text(src), MAX_FILE_BYTES))
        if "sha256" in item and hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise Exit(4, "%s changed after it was checked" % mask_text(src))
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise Exit(4, "%s is not UTF-8" % mask_text(src)) from None
        if mask_text_keep_refs(text) != text or secrets_scrub.holds_value(text, project):
            raise Exit(4, "%s holds a value that looks like a secret; write a reference such as ${VAR} instead"
                       % mask_text(src))
        if src.endswith("/" + FIXTURE):
            if text.count(_REQUIRE_TRUE) != 1:
                raise Exit(4, "%s must hold '%s' exactly once" % (mask_text(src), _REQUIRE_TRUE))
            text = text.replace(_REQUIRE_TRUE, _REQUIRE_FALSE)
        out[item["dst"]] = text.encode("utf-8")
    return out


# ---------------------------------------------------------------- commands

def _commands(worktree: str) -> List[str]:
    return ["git -C %s log -1 --stat" % shlex.quote(worktree), "git worktree remove %s" % shlex.quote(worktree)]


def _log_generated(root: Path, run_id: str, branch: str, files: Sequence[Dict[str, str]]) -> bool:
    """One `test.generated` entry per codified test file (a spec, a Hurl file or a Maestro flow, not the fixture, the policy or a subflow),
    with its surface and destination; True when every append worked."""
    ok = True
    for item in files:
        if item.get("surface") in flows.MOBILE_SURFACES:
            surface = item["surface"]
        elif item["src"].startswith(PROJECT + "/specs/") and ".spec." in posixpath.basename(item["src"]):
            surface = "web"
        elif item["dst"].startswith(HURL_DIR + "/"):
            surface = "api"
        elif item["dst"].startswith(MCP_DESTINATIONS):
            surface = "mcp"
        else:
            continue
        code, _out, _err = RUNNER(guard_argv("--root", str(root), "ledger", "append", "--run", run_id, "--event",
                                             "test.generated", "--surface", surface, "--detail",
                                             json.dumps({"path": item["dst"], "branch": branch})),
                                  cwd=str(root), timeout=60.0)
        ok = ok and code == 0
    return ok


def cmd_plan(args: argparse.Namespace) -> int:
    _say(plan(app_model._root(args), args.run))
    return 0


def cmd_write(args: argparse.Namespace) -> int:
    root = app_model._root(args)
    result = plan(root, args.run)
    files = result["files"]
    branch, worktree = result["branch"], Path(result["worktree"])
    if not files:
        reasons = "; ".join("%s: %s" % (u["target"], u["reason"]) for u in result["mcp"]["unsupported"])
        raise Exit(4, "no passed web flow with a spec, no passed Hurl flow, no passed Maestro flow and no MCP test: nothing to codify" + (" (%s)" % reasons if reasons else ""))
    if len(files) > MAX_FILES:
        raise Exit(4, "%d files is more than the %d codify copies at once" % (len(files), MAX_FILES))
    for item in files:                      # whatever flows.json or a report held, nothing leaves the run or the worktree
        if not (_clean_rel(item["src"]) and _clean_rel(item["dst"])):
            raise Exit(4, "refused: %s is not a plain relative path" % mask_text(repr(item["dst"]))[:100])
    if not args.yes:
        _say(dict(result, needs="--yes"))
        raise Exit(3, "write needs --yes, after the human agreed: it creates branch %s in a worktree and commits %d "
                      "files: %s" % (branch, len(files), ", ".join(f["dst"] for f in files)))

    run_dir = app_model.need_run(root, args.run)
    _check_repository(root, branch, worktree)
    _check_destinations(root, files)
    content = _read_sources(run_dir, files)

    code, _out, err = _git(root, "worktree", "add", "-b", branch, str(worktree), "HEAD")
    if code != 0:
        raise Exit(1, "git worktree add failed: %s" % _brief(err))
    left = "the worktree %s and the branch %s are left for you" % (worktree, branch)
    destinations = [f["dst"] for f in files]
    try:
        for dst in destinations:
            target = worktree / dst
            target.parent.mkdir(parents=True, exist_ok=True)
            inside = os.path.realpath(str(worktree))
            if os.path.commonpath([inside, os.path.realpath(str(target.parent))]) != inside:
                raise Exit(1, "%s would land outside the worktree; %s" % (mask_text(dst), left))
            with open(str(target), "xb") as handle:
                handle.write(content[dst])
    except OSError as exc:
        raise Exit(1, "cannot write %s (%s); %s" % (mask_text(dst), type(exc).__name__, left))
    code, _out, err = _git(worktree, "add", "--", *destinations)
    if code != 0:
        raise Exit(1, "git add failed: %s; %s" % (_brief(err), left))
    code, _out, err = _git(worktree, "commit", "-m", COMMIT_MESSAGE % args.run)
    if code != 0:
        raise Exit(1, "git commit failed: %s; %s" % (_brief(err), left))

    result["commands"] = _commands(str(worktree))
    _say(result)
    if not _log_generated(root, args.run, branch, files):
        raise Exit(1, "the tests are committed on %s but the ledger note could not be written" % branch)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="codify.py", description="Passed flows as the project's own tests, "
                                     "on a local branch in a worktree. Never pushes.", allow_abbrev=False)
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("plan", help="list the files that would be copied, and the dev dependencies to add")
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("write", help="create branch deep-qa/<run> in a worktree under .deep-qa/codify and commit",
                      allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--yes", action="store_true", help="the human agreed to the branch and the files")
    p.set_defaults(func=cmd_write)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    try:
        with secrets_scrub.active(app_model._root(args)):          # every writer below scrubs by the project's secret values
            return int(args.func(args))
    except Exit as exc:
        if exc.message:
            sys.stderr.write("codify: %s\n" % mask_text(exc.message)[:2000])
        return exc.code
    except (paths.StateDirError, ValueError) as exc:
        sys.stderr.write("codify: %s\n" % mask_text(str(exc))[:500])
        return 5
    except OSError as exc:
        sys.stderr.write("codify: cannot read state: %s\n" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
