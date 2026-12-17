"""Shared helpers of the deep-qa scripts: where the guard lives, and JSON files that never half-write.

`qa-guard` is a sibling skill folder, so the guard is found relative to this file and works the
same in the Claude source and in every converted mirror. Importing this module puts the guard's
scripts on `sys.path` and re-exports `paths`.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, List, Mapping, Optional, Sequence

GUARD_SCRIPTS = Path(__file__).resolve().parents[2] / "qa-guard" / "scripts"
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_JSON_DEPTH = 64

if not GUARD_SCRIPTS.is_dir():
    sys.stderr.write("qa-guard skill missing next to deep-qa: install the whole plugin\n")
    sys.exit(2)

if str(GUARD_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(GUARD_SCRIPTS))

import paths  # noqa: E402,F401  (re-exported)
import qa_guard  # noqa: E402
from scope import DEFAULT_RATE, TargetError, match_targets  # noqa: E402

GUARD_CODES = qa_guard.GUARD_RANGE      # 124 timeout, 125 refusal, 126 not executable, 127 not found: the guard's own, nothing else


def guard_argv(*args: str) -> List[str]:
    """The command line that runs the guard with `args`."""
    return [sys.executable, "-B", str(GUARD_SCRIPTS / "qa_guard.py"), *args]


NOTE_GUARD_TIMEOUT = 60.0     # the guard's own `ledger append` is local and quick: this only stops a hung child


class LedgerNoteError(Exception):
    """The guard did not write a ledger note. `code` is the exit code a command should end with (5: the ledger is state the
    run cannot go on without); each caller turns this into its own stop type."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def note(root: Path, run_id: str, detail: Mapping[str, object], *, surface: Optional[str]) -> None:
    """Write one ledger `note` entry for `run_id`, through the guard, on `surface` (one of `paths.SURFACES`), or on none: `surface=None` is a note of the run's infrastructure (the sandbox's up, reset
    and down), which belongs to no surface and must not be counted as one.

    This is the one public way a scanner wrapper records what happened (`{"scanner", "status", "exit", "results", "seconds"}`
    and `error`): the report reads these notes by their `surface` and `scanner`. The detail travels as one JSON argument, never
    through a shell. ValueError for a surface that is not one of the plugin's; `LedgerNoteError` (code 5) when the guard cannot
    be run, times out or refuses the entry."""
    if surface is not None and (not isinstance(surface, str) or surface not in paths.SURFACES):
        raise ValueError("a ledger note names one of the surfaces: %s" % ", ".join(paths.SURFACES))
    argv = guard_argv("--root", str(root), "ledger", "append", "--run", run_id, "--event", "note",
                      *(("--surface", surface) if surface is not None else ()), "--detail", json.dumps(dict(detail)))
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=NOTE_GUARD_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LedgerNoteError(5, "the guard did not write the ledger note: %s" % type(exc).__name__)
    if done.returncode != 0:
        raise LedgerNoteError(5, "the guard refused the ledger note (exit %d): %s" % (done.returncode, done.stderr.strip()[-200:]))


class LockError(Exception):
    """`tools.lock.json` is missing, unreadable or inconsistent. A command turns this into its own stop (exit 5)."""


def load_lock() -> dict:
    """The parsed tools lock: the one loader every wrapper uses. `LockError` when it is damaged.

    `provision` imports this module, so it is imported here, inside the function: a top-level import would be a cycle."""
    import provision
    try:
        return provision.load_lock()
    except provision.IntegrityError as exc:
        raise LockError(str(exc)) from None


def image_present(root: Path, tool: str, lock: dict, environ: Mapping[str, str], runner: Any) -> bool:
    """Whether the pinned image of `tool` is on this machine's Docker engine; `runner` is the caller's patchable seam."""
    import provision
    code, _out, _err = runner(["docker", "image", "inspect", provision.image_ref(tool, lock)], env=provision._env(environ),
                              cwd=str(root), timeout=60.0)
    return code == 0


GUARD_SLACK = 30.0       # the guard's own timeout is this much under the runner's: the guard stops the tool, not the runner


def guarded(root: Path, target: str, cls: str, run_id: str, surface: str, timeout: float,
            command: Sequence[str], flow: Optional[str] = None) -> List[str]:
    """The guard command for `command`: `qa_guard.py run` at class `cls` for the one `target`, on `surface`.

    `--timeout` (a little under the runner's, `GUARD_SLACK`) makes the guard stop the process group, and so `docker run`
    forwards the stop to its container; killing the guard alone would leave the container scanning. Every wrapper that
    aims a tool at a target builds its command here, so the guard is the one door.

    `flow` (a name that `paths.FLOW_RE` accepts, else ValueError) becomes `--flow FLOW`: the guard then looks for the human's approval of that
    flow on that target and class, which a production active scan or write needs. It adds nothing else: without a granted approval the
    guard still asks (and refuses to run)."""
    if flow is not None and (not isinstance(flow, str) or paths.FLOW_RE.fullmatch(flow) is None):
        raise ValueError("invalid flow")
    return guard_argv("--root", str(root), "run", "--target", target, "--class", cls, "--run", run_id,
                      "--surface", surface, "--timeout", "%d" % max(1, int(timeout - GUARD_SLACK)),
                      *(("--flow", flow) if flow is not None else ()), "--", *command)


@dataclass(frozen=True)
class Pace:
    """How fast a tool may send requests to one target. Not the guard's `targets.Rate` (the scope's declared rps and burst):
    this is what a wrapper hands to a tool, computed from it by `pace_for`.

    `rps` is whole requests per second (at least 1) for a tool whose flag takes no less. `per_minute` is the exact pace:
    `Pace(5)` is 300 a minute, `pace_for` of a scope target at 0.7 requests a second is 42 a minute, and a tool that
    can pace itself by the minute or by a delay in milliseconds (`delay_ms`) uses those, so a rate below one request a
    second is never rounded up to a faster one."""
    rps: int
    per_minute: int = 0

    def __post_init__(self) -> None:
        if isinstance(self.rps, bool) or not isinstance(self.rps, int) or self.rps < 1:
            raise ValueError("a rate is a whole number of requests per second, at least 1")
        if self.per_minute == 0:
            object.__setattr__(self, "per_minute", self.rps * 60)
        if isinstance(self.per_minute, bool) or not isinstance(self.per_minute, int) or self.per_minute < 1:
            raise ValueError("requests per minute is a whole number, at least 1")

    @property
    def delay_ms(self) -> int:
        """The wait between two requests of one sender, rounded up so that the pace is never exceeded."""
        return -(-60000 // self.per_minute)


def pace_for(scope: object, url: str) -> Pace:
    """The pace the scope sets for `url`: the slowest rate of the scope targets that cover it (the guard's default when none
    does). Requests per minute is `int(rps * 60)`, at least 1."""
    try:
        rates = [t.rate.rps for t in match_targets(scope, url)]  # type: ignore[arg-type]
    except TargetError:
        rates = []
    per_minute = max(1, int(min(rates or [DEFAULT_RATE.rps]) * 60))
    return Pace(max(1, per_minute // 60), per_minute)


_ROLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", re.ASCII)
_VAR_REF_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}", re.ASCII)


def role_token(scope: object, name: str, environ: Mapping[str, str]) -> str:
    """The token of the role `name`: the `${VAR}` reference is read from the scope, the value from `environ`.
    ValueError (the command layers turn it into a usage error) names the role and the variable, never a value."""
    if _ROLE_RE.fullmatch(name) is None:
        raise ValueError("a role name holds letters, digits, '.', '_' and '-' only")
    role = next((r for r in scope.roles if r.get("name") == name), None)  # type: ignore[attr-defined]
    if role is None:
        raise ValueError("scope.yml has no role %s" % name[:60])
    reference = role.get("token")
    found = _VAR_REF_RE.fullmatch(reference) if isinstance(reference, str) else None
    if found is None:
        raise ValueError("role %s has no token: add token: ${VAR} to it in scope.yml" % name)
    value = environ.get(found.group(1), "")
    if not value:
        raise ValueError("role %s: the environment variable %s is not set" % (name, found.group(1)))
    if any(c in value for c in "\r\n\x00"):
        raise ValueError("role %s: %s holds a line break, which no header or file can carry" % (name, found.group(1)))
    return value


OUT_FOLDERS = ("candidates", "verify")
OUT_REFUSED_NAMES = ("ledger.jsonl", "env.json", "flows.json")


def confine_out(run_dir: Path, raw: str) -> Path:
    """The file an importer may write for `--out RAW`: inside `runs/<run>/candidates/` or `runs/<run>/verify/`.

    `raw` resolves against the current folder. Refused (ValueError, which the scripts turn into exit 2): a path whose
    parent folder, symlinks followed, is not one of the two folders or a plain folder below them, a name that is the
    run's `ledger.jsonl`, `env.json` or `flows.json`, an existing symlink, an existing folder.
    """
    base = os.path.realpath(str(run_dir))
    target = os.path.abspath(raw)
    parent = os.path.realpath(os.path.dirname(target))
    name = os.path.basename(target)
    inside = any(parent == os.path.join(base, folder) or parent.startswith(os.path.join(base, folder) + os.sep)
                 for folder in OUT_FOLDERS)
    if not inside or not name or name in OUT_REFUSED_NAMES or os.path.islink(target) or os.path.isdir(target):
        raise ValueError("--out must be a new or plain file inside runs/<run>/%s/ (never ledger.jsonl, env.json or "
                         "flows.json, a symlink or a folder)" % "/ or runs/<run>/".join(OUT_FOLDERS))
    return Path(os.path.join(parent, name))


def write_json_atomic(path: Path, data: object) -> None:
    """Write `data` as JSON next to `path`, flush it to disk, then rename it over `path`."""
    path = Path(path)
    text = json.dumps(data, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path, default: object) -> object:
    """The parsed file; `default` only when the file does not exist, ValueError for anything unreadable."""
    path = Path(path)
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return default
    if size > MAX_JSON_BYTES:
        raise ValueError("%s is larger than %d bytes" % (path.name, MAX_JSON_BYTES))
    try:
        return json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return default
    except (ValueError, RecursionError):
        raise ValueError("%s is not valid JSON" % path.name) from None


def _refuse_constant(name: str) -> object:
    raise ValueError("%s is not valid JSON" % name)


def loads_bounded(text: str, max_depth: int = MAX_JSON_DEPTH, object_pairs_hook: Optional[Callable] = None) -> object:
    """Parse JSON text that came from a tool or a target: brackets nested deeper than `max_depth` are refused
    before `json.loads` runs (one pass over the text, brackets inside strings do not count), and `NaN` and
    `Infinity` are refused. `object_pairs_hook` is passed to `json.loads`. ValueError for anything else that is not JSON."""
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > max_depth:
                raise ValueError("JSON nested deeper than %d levels" % max_depth)
        elif char in "]}":
            depth -= 1
    try:
        return json.loads(text, parse_constant=_refuse_constant, object_pairs_hook=object_pairs_hook)
    except RecursionError:
        raise ValueError("JSON nested too deeply") from None


def read_bounded_json(path: Path, max_bytes: int = MAX_JSON_BYTES, max_depth: int = MAX_JSON_DEPTH) -> object:
    """The parsed JSON file at `path`: at most `max_bytes` of strict UTF-8, nested at most `max_depth` levels.
    ValueError when it is larger, not UTF-8, too deep or not JSON; OSError when it cannot be read."""
    path = Path(path)
    with open(str(path), "rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("%s is larger than %d bytes" % (path.name, max_bytes))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("%s is not UTF-8" % path.name) from None
    try:
        return loads_bounded(text, max_depth)
    except ValueError as exc:
        raise ValueError("%s: %s" % (path.name, exc)) from None
