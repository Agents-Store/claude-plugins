"""Run the CLI under test and keep what it did: one JSON file per run in `runs/<run>/cli/runs/<n>.json`, for `cli_results.py` to turn into candidates.

`run --run R --target cli:NAME [--timeout S] [--stdin FILE] [--expect-exit N] [--input benign|malformed|unknown] [--repeat N] -- ARGV...` runs the program once with the words after `--`;
`batch --run R --plan FILE` runs the happy-path set (`<command> --help` for every command of `runs/<run>/cli/tree.json`, expecting exit 0, then the examples of the plan file, each with the
exit it expects); `down --run R` removes the run's target containers by label.

Every run is the hardened call path of `cli_discover.py` (no second one): `target_run.argv` (a read-only root, no capability, no network, the project read-only, a non-root user, the scratch folder
`runs/<run>/cli/scratch` as the only writable mount), inside `qa_guard.py run --target cli:NAME --surface cli --class <class>`. The class is `observe` for `<command words> --help` and `--version`
(the same class the discovery uses), `mutate` for every other run. The scratch folder is emptied before and after a call by descriptor, only after `docker rm -f` was confirmed; a container that is not
confirmed gone blocks the next call and makes the run `not_cleaned`. `--dry-run` prints the guard commands (one JSON list a line) and changes nothing on disk.

What a run keeps (`schema: deep-qa/cli-run@1`): `argv`, `exit`, `signal` (`128 + n` is the signal `n`), `timed_out`, `stdout` and `stderr` (each read up to 64 KiB, cleaned by `termtext.clean`, then masked on
the parsed form), `counts` (what the sanitizer removed from the two streams: OSC 52, OSC 8 links, title and terminal queries, C1 controls...), `input_counts` (the same for the arguments and the
standard input: an output that only repeats them is an echo), `raw_sha256` (of each raw stream), `expect`, `input`, `status`. The raw bytes go only to `runs/<run>/cli/quarantine/` (mode 0600). A run
that was refused, could not be started, left a container behind or printed more than 64 KiB is a record with that `status`: an incomplete result, never a clean run.

`--repeat N` (1 to 5, default 2): a run that an oracle finds suspicious (`cli_results.suspects`) is run again in a fresh container up to N times in all, so that a candidate carries the same signature
twice (the plan-4 repeat rule); a run nobody finds suspicious runs once. The target's own exit codes 124 to 127 reach the host as 123 (the guard keeps the real one in its ledger), so 123 is never
read as the program's answer and `--expect-exit` takes 0 to 122.

Exit codes: 0 a record was written for a program that ran (read `status`), 2 usage, 4 refused, could not run or not cleaned, 5 bad state. `--dry-run` exits 4 when the runner refused a command.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import re
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import GUARD_CODES, GUARD_SLACK, guarded, loads_bounded, paths, write_json_atomic  # noqa: E402
import cli_discover  # noqa: E402
import cli_results  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
import importkit  # noqa: E402
from masking import plain_text  # noqa: E402
import scanrun  # noqa: E402
import target_run  # noqa: E402
import termtext  # noqa: E402

RUNNER: Any = None                    # patchable: runner(argv, *, env, cwd, timeout, ...) -> (code, out, err); None is `cli_discover.RUNNER`, which is `cli_discover.bounded_runner`

SURFACE = "cli"
SCANNER = "cli-run"
RUN_SCHEMA = cli_results.RUN_SCHEMA
PLAN_SCHEMA = "deep-qa/cli-plan@1"
OUT_LIMIT = 64 * 1024                 # bytes read of each stream; more is `too_large`
DEFAULT_TIMEOUT = 20.0
MAX_TIMEOUT = 120.0
MAX_STDIN = 1024 * 1024
MAX_WORDS = 64
MAX_WORD = 1024
DEFAULT_REPEAT = 2
MAX_REPEAT = 5
MAX_PLAN_BYTES = 256 * 1024
MAX_EXAMPLES = 100
MAX_BATCH = 300                       # runs of one batch (help runs and examples together)
BATCH_DEADLINE = 900.0                # seconds for every run of one batch together
HELP_WORDS = ("--help", "--version")
INPUTS = cli_results.INPUTS
EXPECT_MAX = 122


# ---------------------------------------------------------------- the pure parts

def check_argv(words: Sequence[Any]) -> List[str]:
    """The words of a run: 0 to 64 strings of at most 1024 characters with no NUL. ValueError otherwise (`target_run.argv` holds them to its own rules again)."""
    if isinstance(words, (str, bytes)):
        raise ValueError("argv is a list of words")
    found = list(words)
    if len(found) > MAX_WORDS or not all(isinstance(w, str) and len(w) <= MAX_WORD and "\x00" not in w for w in found):
        raise ValueError("a run has at most %d words of at most %d characters, with no NUL" % (MAX_WORDS, MAX_WORD))
    return found


def is_help(words: Sequence[str]) -> bool:
    """True for `<plain command words> --help` and `<plain command words> --version`: the one shape that is run at `observe`. `-h` is never one (it is `--host` in many CLIs)."""
    if not words or words[-1] not in HELP_WORDS:
        return False
    return all(cli_discover.WORD_RE.fullmatch(w) is not None and not w.startswith("-") for w in words[:-1])


def run_class(words: Sequence[str]) -> str:
    """`observe` for a help request, `mutate` for every other run: the class the guard is asked for."""
    return "observe" if is_help(words) else "mutate"


def read_stdin(root: Path, value: str) -> bytes:
    """The bytes of the project file `value` that is handed to the program as its standard input: at most `MAX_STDIN`. Stop 2 for a path that is outside the project (links in the folders on the way
    are followed, and the folder they lead to must be inside), is under the state folder `.deep-qa/` (the ledger, the scope and the approvals are no input of a program under test), is a link
    itself, is not a regular file or is longer than the limit. The file is opened once with `O_NOFOLLOW` and `O_NONBLOCK` and read for at most one byte over the limit: what is checked is
    what is read, and a file that grows after it was opened is cut, never read whole."""
    base = os.path.realpath(os.fspath(root))
    candidate = os.path.normpath(os.path.join(base, value))
    folder, name = os.path.split(candidate)
    real = os.path.realpath(folder)
    inside = real == base or real.startswith(base + os.sep)
    parts = os.path.relpath(real, base).split(os.sep) if inside else []
    if not name or not inside:
        raise Stop(2, "--stdin is outside the project: %s (keep the file inside the project folder; a link that leads out does not count)" % plain_text(value, 80))
    if (parts[:1] == [paths.STATE_DIR]) or (parts == ["."] and name == paths.STATE_DIR):
        raise Stop(2, "--stdin is under %s/, the state of the QA run: %s" % (paths.STATE_DIR, plain_text(value, 80)))
    try:
        fd = os.open(os.path.join(real, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        raise Stop(2, "--stdin is not a plain file of the project (a missing file and a link are both refused): %s" % plain_text(value, 80))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Stop(2, "--stdin is not a regular file: %s" % plain_text(value, 80))
        data = os.read(fd, MAX_STDIN + 1)
        while len(data) <= MAX_STDIN:                         # a regular file is read whole by one call; this only keeps the bound if the kernel returns less
            more = os.read(fd, MAX_STDIN + 1 - len(data))
            if not more:
                break
            data += more
    finally:
        os.close(fd)
    if len(data) > MAX_STDIN:
        raise Stop(2, "--stdin is larger than %d bytes" % MAX_STDIN)
    return data


def counts_of(*texts: Any) -> Dict[str, int]:
    """The non-zero counts `termtext` finds in the texts (bytes or text), added together: what the arguments and the standard input carried."""
    total: Dict[str, int] = {}
    for text in texts:
        for key, count in termtext.clean(text).counts.items():
            if count:
                total[key] = total.get(key, 0) + count
    return total


def merge_counts(*parts: Mapping[str, int]) -> Dict[str, int]:
    total: Dict[str, int] = {}
    for part in parts:
        for key, count in part.items():
            if count:
                total[key] = total.get(key, 0) + count
    return total


# ---------------------------------------------------------------- one call

@dataclass
class Outcome:
    """What one call said, before it is made a record: `status` is `ok`, `timeout`, `too_large`, `refused`, `failed`, `not_cleaned` or `not_run`."""
    status: str
    code: Optional[int] = None
    out: bytes = b""
    err: bytes = b""
    why: str = ""
    reason: str = ""
    seconds: float = 0.0
    over: Dict[str, bool] = field(default_factory=lambda: {"stdout": False, "stderr": False})
    raw: bytes = b""                      # the bytes as the runner returned them (at most one byte over the limit), for the quarantine file of the record's number


def _bytes(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    return (value or "").encode("utf-8", "surrogatepass") if isinstance(value, str) else b""


def _runner() -> Any:
    return RUNNER if RUNNER is not None else cli_discover.RUNNER


def target_command(ctx: "cli_discover.Ctx", words: Sequence[str], *, interactive: bool) -> List[str]:
    """The runner's `docker run` for the target with `words` after its own `run`. `-i` only when a standard input is handed in. ValueError or `target_run.Refused` for anything the runner refuses. On a
    dry run nothing is made on disk."""
    if not ctx.dry:
        ctx.scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    return target_run.argv(ctx.launch, list(words), root=ctx.root, run_id=ctx.run_id, lock=ctx.lock, name=target_run.name(ctx.run_id, ctx.role), network="none", scratch=ctx.scratch,
                           image=ctx.image, environ=ctx.environ, interactive=interactive, dry_run=ctx.dry)


def execute(ctx: "cli_discover.Ctx", words: Sequence[str], *, cls: str, timeout: float, stdin: Optional[bytes]) -> Outcome:
    """One run of the program: the guard command at class `cls`, through the runner with the 64 KiB and the time bound, the container removed (and confirmed) before the host touches the scratch
    folder, the folder emptied before and after. Never raises for what the program does."""
    try:
        command = target_command(ctx, words, interactive=stdin is not None)
    except (ValueError, target_run.Refused) as exc:
        ctx.refusals.append("the runner refused the command: %s" % plain_text(str(exc), 160))
        return Outcome("not_run", why=ctx.refusals[-1])
    guard = guarded(ctx.root, ctx.target, cls, ctx.run_id, SURFACE, timeout + GUARD_SLACK, command, ctx.flow)
    if ctx.dry:
        sys.stdout.write(json.dumps(guard) + "\n")
        return Outcome("not_run", why="dry run")
    if ctx.container_unconfirmed:                                   # an earlier removal failed: that container may still run and write, and the next one would take its name
        left = cli_discover._stop_container(ctx)
        left = None if left is None else "the container of an earlier call is still not confirmed gone (%s): nothing was cleared or started" % left
    else:
        left = None
    left = left or cli_discover._clear_scratch(ctx.scratch)
    if left is not None:
        return Outcome("not_cleaned", why="before the run: %s" % left)
    ctx.calls += 1
    began = time.monotonic()
    try:
        code, out, err = _runner()(guard, env=scanrun.guard_env(ctx.environ), cwd=str(ctx.root), timeout=timeout + GUARD_SLACK, stdin=stdin, limit=OUT_LIMIT, binary=True)
    except BaseException:
        cli_discover.settle(ctx)
        raise
    problem = cli_discover._stop_container(ctx)
    problem = problem or cli_discover._clear_scratch(ctx.scratch)
    seconds = round(time.monotonic() - began, 3)
    raw_out, raw_err = _bytes(out), _bytes(err)
    over = {"stdout": len(raw_out) > OUT_LIMIT, "stderr": len(raw_err) > OUT_LIMIT}
    outcome = Outcome("ok", code, raw_out[:OUT_LIMIT], raw_err[:OUT_LIMIT], seconds=seconds, over=over, raw=b"--- stdout\n" + raw_out + b"\n--- stderr\n" + raw_err + b"\n")
    if problem is not None:
        outcome.status, outcome.why = "not_cleaned", problem
    elif code == 124:
        outcome.status, outcome.why = "timeout", "no exit within %d seconds" % timeout
    elif code in GUARD_CODES:
        outcome.status = "refused" if code == 125 else "failed"
        outcome.why, outcome.reason = cli_discover._reason(termtext.clean(raw_err, limit=OUT_LIMIT).text, code)
    elif code == 123:
        outcome.status, outcome.why, outcome.reason = "failed", "the engine could not run the container, or the program exited 124 to 127 (the guard reports both as 123)", "engine"
    elif over["stdout"] or over["stderr"]:
        outcome.status, outcome.why = "too_large", "more than %d bytes on a stream" % OUT_LIMIT
    return outcome


def quarantine(ctx: "cli_discover.Ctx", n: int, raw: bytes) -> None:
    """The raw bytes of run number `n`, the only place they are kept: `runs/<run>/cli/quarantine/run-<n>.raw`, mode 0600, never printed. `n` is the number of the record
    (`store` reserves it with O_EXCL, so two invocations never share one): a file of an earlier invocation is never written over."""
    try:
        termtext.quarantine(ctx.cli_dir / "quarantine", "run-%d.raw" % n, raw)
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------- the record

def reserve(folder: Path) -> "tuple[int, Path]":
    """The next free `runs/<n>.json`, reserved with O_EXCL (two writers never share a number)."""
    folder.mkdir(parents=True, exist_ok=True)
    taken = [int(p.stem) for p in folder.iterdir() if re.fullmatch(r"\d{1,9}\.json", p.name)]
    n = max(taken, default=0) + 1
    while True:
        path = folder / ("%d.json" % n)
        try:
            os.close(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644))
            return n, path
        except FileExistsError:
            n += 1


def make_record(ctx: "cli_discover.Ctx", words: Sequence[str], outcome: Outcome, *, cls: str, kind: str, input_class: str, expect: Optional[int], timeout: float,
                stdin: Optional[bytes], group: str, attempt: int) -> Dict[str, Any]:
    """The `deep-qa/cli-run@1` document of one run, masked on its parsed form. Both streams are sanitized by `termtext.clean` (at most 64 KiB read) before anything is stored; a run that did not
    finish keeps no output (what a container that was not cleaned said is not trusted)."""
    finished = outcome.status in cli_results.FINISHED
    cleaned_out = termtext.clean(outcome.out, limit=OUT_LIMIT)
    cleaned_err = termtext.clean(outcome.err, limit=OUT_LIMIT)
    code = outcome.code if outcome.status == "ok" else (124 if outcome.status == "timeout" else None)
    record: Dict[str, Any] = {
        "schema": RUN_SCHEMA, "target": ctx.target, "argv": list(words), "kind": kind, "input": input_class, "class": cls, "group": group, "attempt": attempt, "status": outcome.status,
        "why": outcome.why, "exit": code, "signal": cli_results.signal_of(code) if outcome.status == "ok" else None, "timed_out": outcome.status == "timeout", "timeout": timeout,
        "seconds": outcome.seconds, "expect": expect,
        "stdout": cleaned_out.text[:OUT_LIMIT] if finished or outcome.status == "too_large" else "", "stderr": cleaned_err.text[:OUT_LIMIT] if finished or outcome.status == "too_large" else "",
        "counts": merge_counts(cleaned_out.counts, cleaned_err.counts) if finished else {},
        "input_counts": counts_of(" ".join(words), *([stdin] if stdin is not None else [])),
        "raw_sha256": {"stdout": cleaned_out.raw_sha256, "stderr": cleaned_err.raw_sha256}, "truncated": dict(outcome.over),
        "stdin_sha256": importkit.sha16(stdin.hex()) if stdin is not None else None}
    return importkit.mask_parsed(record, ctx.root)


def store(ctx: "cli_discover.Ctx", record: Dict[str, Any]) -> int:
    """Write the record as the next `runs/<n>.json`; its number."""
    n, path = reserve(ctx.cli_dir / "runs")
    record["n"] = n
    write_json_atomic(path, record)
    return n


# ---------------------------------------------------------------- run, with the repeat of a suspicious run

@dataclass
class Result:
    records: List[Dict[str, Any]] = field(default_factory=list)
    numbers: List[int] = field(default_factory=list)


def run_once(ctx: "cli_discover.Ctx", words: Sequence[str], *, kind: str, input_class: str, expect: Optional[int], timeout: float, stdin: Optional[bytes], repeat: int,
             cls: Optional[str] = None) -> Result:
    """One command, run once and again (in a fresh container each time) while an oracle finds it suspicious, up to `repeat` runs in all. Nothing is written on a dry run."""
    cls = cls or run_class(words)
    group = importkit.sha16("\x00".join(words), stdin.hex() if stdin is not None else "-", input_class)
    result = Result()
    attempt = 0
    while True:
        attempt += 1
        outcome = execute(ctx, words, cls=cls, timeout=timeout, stdin=stdin)
        if outcome.status == "not_run":
            return result
        record = make_record(ctx, words, outcome, cls=cls, kind=kind, input_class=input_class, expect=expect, timeout=timeout, stdin=stdin, group=group, attempt=attempt)
        number = store(ctx, record)
        if outcome.raw:
            quarantine(ctx, number, outcome.raw)
        result.numbers.append(number)
        result.records.append(record)
        if outcome.status not in cli_results.FINISHED or attempt >= repeat or not any(not s.get("echo") for s in cli_results.suspects(record)):
            return result


def summary(result: Result) -> Dict[str, Any]:
    last = result.records[-1] if result.records else {}
    found = sorted({s["oracle"] for r in result.records for s in cli_results.suspects(r) if not s.get("echo")})
    return {"runs": result.numbers, "status": last.get("status"), "exit": last.get("exit"), "signal": last.get("signal"), "timed_out": last.get("timed_out"), "suspect": found}


def _incomplete(result: Result) -> bool:
    return any(r.get("status") in cli_results.INCOMPLETE for r in result.records)


# ---------------------------------------------------------------- commands

def _context(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> "cli_discover.Ctx":
    ctx = cli_discover._prepare(args, root, environ)
    ctx.runner = _runner()
    if not ctx.dry:
        ctx.cli_dir.mkdir(parents=True, exist_ok=True)
        cli_discover._stop_container(ctx)       # a container that an earlier command left behind (it carries the one fixed name) is removed first; one that cannot be confirmed gone blocks every run below
    return ctx


def _timeout(args: argparse.Namespace) -> float:
    value = args.timeout if args.timeout is not None else DEFAULT_TIMEOUT
    if not 1 <= value <= MAX_TIMEOUT:
        raise Stop(2, "--timeout is 1 to %d seconds" % MAX_TIMEOUT)
    return float(value)


def _words(args: argparse.Namespace) -> List[str]:
    words = list(args.argv)
    if words[:1] == ["--"]:
        words = words[1:]
    try:
        return check_argv(words)
    except ValueError as exc:
        raise Stop(2, str(exc))


def cmd_run(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    timeout = _timeout(args)
    words = _words(args)
    if args.expect_exit is not None and not 0 <= args.expect_exit <= EXPECT_MAX:
        raise Stop(2, "--expect-exit is 0 to %d (the target's own 124 to 127 reach the host as 123)" % EXPECT_MAX)
    if not 1 <= args.repeat <= MAX_REPEAT:
        raise Stop(2, "--repeat is 1 to %d" % MAX_REPEAT)
    input_class = args.input or ("benign" if args.expect_exit is not None or is_help(words) else "unknown")
    if args.expect_exit is not None and input_class == "malformed":
        raise Stop(2, "--expect-exit documents a valid use of the program: it cannot go with --input malformed")
    stdin = read_stdin(root, args.stdin) if args.stdin else None
    ctx = _context(args, root, environ)
    began = time.monotonic()
    kind = "help" if is_help(words) else ("example" if args.expect_exit is not None else "run")
    try:
        result = run_once(ctx, words, kind=kind, input_class=input_class, expect=args.expect_exit, timeout=timeout, stdin=stdin, repeat=args.repeat)
    finally:
        if not ctx.dry:
            left = cli_discover.settle(ctx)
            if left is not None:
                warn("the target's container or scratch folder may be left behind: %s (cli_cmd.py down removes the run's containers by label)" % left)
    if ctx.dry:
        for text in ctx.refusals:
            warn(text)
        return 4 if ctx.refusals else 0
    bad = _incomplete(result)
    cmdkit.ledger_note(root, ctx.run_id, {"scanner": SCANNER, "status": "failed" if bad else "ran", "exit": 4 if bad else 0, "results": len(result.records),
                                         "seconds": round(time.monotonic() - began, 1), **({"error": "a run did not finish"} if bad else {})}, surface=SURFACE)
    sys.stdout.write(json.dumps({"tool": SCANNER, "out": str(ctx.cli_dir / "runs"), **summary(result)}) + "\n")
    if bad:
        warn("the run did not finish (%s): that is an incomplete result, not a clean run" % plain_text(str(result.records[-1].get("why")), 160))
        return 4
    return 0


def _plan_examples(root: Path, raw: str) -> List[Dict[str, Any]]:
    path = cmdkit.file_arg(root, raw, "--plan", MAX_PLAN_BYTES)
    try:
        document = loads_bounded(path.read_text(encoding="utf-8"), 16)
    except (ValueError, OSError, UnicodeError):
        raise Stop(2, "--plan is not JSON")
    if not isinstance(document, dict) or document.get("schema") != PLAN_SCHEMA or not isinstance(document.get("examples"), list):
        raise Stop(2, "--plan is a %s document: {\"schema\": \"%s\", \"examples\": [{\"argv\": [...], \"expect\": 0}]}" % (PLAN_SCHEMA, PLAN_SCHEMA))
    found: List[Dict[str, Any]] = []
    for item in document["examples"][:MAX_EXAMPLES]:
        if not isinstance(item, dict):
            raise Stop(2, "an example is an object with `argv`")
        try:
            words = check_argv(item.get("argv", []))
        except ValueError as exc:
            raise Stop(2, str(exc))
        expect = item.get("expect", 0)
        if not isinstance(expect, int) or isinstance(expect, bool) or not 0 <= expect <= EXPECT_MAX:
            raise Stop(2, "the `expect` of an example is an exit code of 0 to %d" % EXPECT_MAX)
        found.append({"argv": words, "expect": expect})
    if len(document["examples"]) > MAX_EXAMPLES:
        warn("the plan has more than %d examples: the first %d are run" % (MAX_EXAMPLES, MAX_EXAMPLES))
    return found


def help_commands(tree: Optional[Mapping[str, Any]]) -> List[List[str]]:
    """`<command path> --help` for every command of the tree whose words are all plain (a name that is not is never an argv word); the root first, in the order of the tree."""
    found: List[List[str]] = []
    for node in (tree or {}).get("nodes", []):
        path = node.get("path") if isinstance(node, dict) else None
        if isinstance(path, list) and len(path) <= cli_discover.MAX_DEPTH and all(isinstance(w, str) and cli_discover.WORD_RE.fullmatch(w) for w in path):
            found.append(list(path) + ["--help"])
    return found


def cmd_batch(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    timeout = _timeout(args)
    examples = _plan_examples(root, args.plan)
    ctx = _context(args, root, environ)
    try:
        tree = cli_discover.read_tree(ctx.run_dir)
    except ValueError as exc:
        raise Stop(5, plain_text(str(exc), 200))
    if tree is None:
        warn("the run has no tree.json (cli_discover.py tree): only the examples of the plan are run")
    jobs: List[Dict[str, Any]] = [{"argv": w, "expect": 0, "kind": "help"} for w in help_commands(tree)]
    jobs += [{"argv": e["argv"], "expect": e["expect"], "kind": "example"} for e in examples]
    if len(jobs) > MAX_BATCH:
        warn("the batch is cut at %d runs of %d" % (MAX_BATCH, len(jobs)))
    began = time.monotonic()
    done = bad = 0
    complete = True
    try:
        for job in jobs[:MAX_BATCH]:
            if time.monotonic() - began > BATCH_DEADLINE:
                complete = False
                warn("the batch stopped at its time limit (%d s): %d run(s) were not made" % (BATCH_DEADLINE, len(jobs[:MAX_BATCH]) - done))
                break
            if ctx.refused_in_a_row >= cli_discover.GIVE_UP_AFTER:
                complete = False
                warn("the target could not be run %d times in a row: the rest was not tried" % cli_discover.GIVE_UP_AFTER)
                break
            result = run_once(ctx, job["argv"], kind=job["kind"], input_class="benign", expect=job["expect"], timeout=timeout, stdin=None, repeat=args.repeat)
            done += 1
            for record in result.records[-1:]:
                if record["status"] in cli_results.INCOMPLETE:
                    bad += 1
                    ctx.refused_in_a_row += 1
                else:
                    ctx.refused_in_a_row = 0
    finally:
        if not ctx.dry:
            left = cli_discover.settle(ctx)
            if left is not None:
                warn("the target's container or scratch folder may be left behind: %s" % left)
    if ctx.dry:
        for text in ctx.refusals:
            warn(text)
        return 4 if ctx.refusals else 0
    failed = bad > 0 or not complete
    cmdkit.ledger_note(root, ctx.run_id, {"scanner": SCANNER, "status": "failed" if failed else "ran", "exit": 4 if failed else 0, "results": done,
                                         "seconds": round(time.monotonic() - began, 1), **({"error": "a run did not finish"} if failed else {})}, surface=SURFACE)
    sys.stdout.write(json.dumps({"tool": SCANNER, "out": str(ctx.cli_dir / "runs"), "runs": done, "incomplete": bad, "complete": complete, "examples": len(examples)}) + "\n")
    return 4 if failed else 0


def cmd_down(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    del run_dir
    removed = target_run.cleanup(root, args.run, _runner())
    sys.stdout.write(json.dumps({"tool": SCANNER, "removed": removed}) + "\n")
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cli_cmd.py", allow_abbrev=False, description="Run the CLI under test in the runner and keep each run for cli_results.py.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--run", required=True)
        p.add_argument("--timeout", type=float, metavar="S", help="seconds a run may take (default %d, at most %d)" % (DEFAULT_TIMEOUT, MAX_TIMEOUT))
        p.add_argument("--repeat", type=int, default=DEFAULT_REPEAT, metavar="N", help="runs in all of a command an oracle finds suspicious (default %d, at most %d)" % (DEFAULT_REPEAT, MAX_REPEAT))
        p.add_argument("--flow", help="the flow whose approval a production action needs")
        p.add_argument("--dry-run", action="store_true", help="print the guard commands (one JSON list per line) and run nothing")

    p = sub.add_parser("run", help="run the CLI once with the words after --", allow_abbrev=False)
    common(p)
    p.add_argument("--target", metavar="cli:NAME", help="the cli target of the confirmed scope (default: the only one)")
    p.add_argument("--stdin", metavar="FILE", help="a file of the project that is handed to the program as its standard input (at most 1 MiB)")
    p.add_argument("--expect-exit", type=int, metavar="N", help="a documented example: the exit it must end with (0 to %d); the input is then benign" % EXPECT_MAX)
    p.add_argument("--input", choices=INPUTS, help="benign: a valid use (a trace is then a defect); malformed: a bad argument (a trace is expected); unknown (default)")
    p.add_argument("argv", nargs=argparse.REMAINDER, help="-- ARGV...: the words after the program of the target")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("batch", help="run the happy-path set: every command's --help and the examples of a plan", allow_abbrev=False)
    common(p)
    p.add_argument("--target", metavar="cli:NAME", help="the cli target of the confirmed scope (default: the only one)")
    p.add_argument("--plan", required=True, metavar="FILE", help="a %s file of the project: {\"examples\": [{\"argv\": [...], \"expect\": 0}]}" % PLAN_SCHEMA)
    p.set_defaults(func=cmd_batch)
    p = sub.add_parser("down", help="remove the run's target containers by label", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_down)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {target_run.Refused: 4, target_run.StartFailed: 4})


if __name__ == "__main__":
    sys.exit(main())
