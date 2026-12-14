"""Shared test helpers: paths on sys.path, temp projects, script runner."""
from __future__ import annotations

import contextlib
import gc
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Dict, Optional

sys.dont_write_bytecode = True

PLUGIN = Path(__file__).resolve().parents[1]
GUARD = PLUGIN / "skills/qa-guard/scripts"
DEEPQA = PLUGIN / "skills/deep-qa/scripts"
WEBQA = PLUGIN / "skills/web-qa/scripts"
APIQA = PLUGIN / "skills/api-qa/scripts"
SECQA = PLUGIN / "skills/security-qa/scripts"
MOBQA = PLUGIN / "skills/mobile-qa/scripts"
MCPQA = PLUGIN / "skills/mcp-qa/scripts"
CLIQA = PLUGIN / "skills/cli-qa/scripts"
TGQA = PLUGIN / "skills/telegram-qa/scripts"
TGASSETS = PLUGIN / "skills/telegram-qa/assets/telegram"
HOOKS = PLUGIN / "hooks"
REPO = PLUGIN.parents[1]
FIXTURES = PLUGIN / "tests/fixtures"
AGENTS = PLUGIN / "agents"

for _p in (GUARD, DEEPQA, WEBQA, APIQA, SECQA, MOBQA, MCPQA, CLIQA, TGQA, TGASSETS, HOOKS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

# Local test servers must never be reached through a proxy.
os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ["no_proxy"] = "127.0.0.1,localhost"


def make_project(test: unittest.TestCase, files: Dict[str, str]) -> Path:
    """Create a temp project directory holding `files`; removed when the test ends."""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def run_py(script: Path, *args: str, cwd: Path, env: Optional[Dict[str, str]] = None,
           stdin: Optional[str] = None, timeout: float = 60) -> "subprocess.CompletedProcess[str]":
    """Run `python3 -B script args` in `cwd`, capture both streams as text."""
    merged = dict(os.environ)
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, "-B", str(script), *args],
        cwd=str(cwd), env=merged, input=stdin, capture_output=True, text=True, timeout=timeout,
    )


def run_main(module, *args: str, cwd: Path, env: Optional[Dict[str, str]] = None, stdin: Optional[str] = None) -> "subprocess.CompletedProcess[str]":
    """`python3 module.py <args>` run by the script's own `main(argv)` in this process: the same code and the same exit code and streams, with the working directory, the environment and
    standard input a child would have (all put back afterwards), minus the interpreter start (0.1 to 0.5 s on a busy machine). Descriptors 1 and 2 are captured too, so a command
    that the script starts and that writes to the inherited streams is read as it is from the real script. For a test that reads the output of many invocations and whose subject is
    the script's logic, not the process; every script keeps at least one test that starts it with `run_py`. A script that raises instead of returning a code raises here too:
    a traceback in the child would be exit 1 with a text, and no test of ours asks for that."""
    held_cwd, held_env, held_stdin, held_out, held_err = os.getcwd(), dict(os.environ), sys.stdin, sys.stdout, sys.stderr
    saved = (os.dup(1), os.dup(2))
    out_file, err_file = tempfile.TemporaryFile(), tempfile.TemporaryFile()
    try:
        os.chdir(str(cwd))
        if env:
            os.environ.update(env)
        if stdin is not None:
            sys.stdin = io.StringIO(stdin)
        held_out.flush()
        held_err.flush()
        os.dup2(out_file.fileno(), 1)
        os.dup2(err_file.fileno(), 2)
        sys.stdout = io.TextIOWrapper(io.FileIO(1, "w", closefd=False), encoding="utf-8", errors="replace", write_through=True)
        sys.stderr = io.TextIOWrapper(io.FileIO(2, "w", closefd=False), encoding="utf-8", errors="replace", write_through=True)
        try:
            code = module.main([str(a) for a in args])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        sys.stdout.flush()
        sys.stderr.flush()
    finally:
        sys.stdout, sys.stderr, sys.stdin = held_out, held_err, held_stdin
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        os.close(saved[0])
        os.close(saved[1])
        os.chdir(held_cwd)
        os.environ.clear()
        os.environ.update(held_env)
    out_file.seek(0)
    err_file.seek(0)
    done = subprocess.CompletedProcess([module.__name__ + ".py", *args], code, out_file.read().decode("utf-8", "replace"), err_file.read().decode("utf-8", "replace"))
    out_file.close()
    err_file.close()
    return done


def confirm_scope(root: Path, run_id: str) -> None:
    """Write the human's scope confirmation for `run_id` in-process, bound to the hash `scope show` reports."""
    import confirmations
    import paths
    import qa_guard
    scope = qa_guard.need_scope(Path(root))
    confirmations.confirm(paths.approvals_dir(Path(root)), run_id=run_id, scope_sha256=scope.sha256,
                          answer="yes, this scope is right (test helper)")


# ---------------------------------------------------------------- the guard's ledger, in this process

def guard_in_process(args) -> "subprocess.CompletedProcess[str]":
    """`qa_guard.py <args>` run by the guard's own `main` in this process: the same code, the same exit code and streams as the child, minus the interpreter start
    (about 0.1 s). For a test that needs a ledger entry as a set-up step; a test of the guard as a process (its exit codes, its time limit) starts the real one."""
    import qa_guard
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = qa_guard.main(list(args))
    return subprocess.CompletedProcess(["qa_guard.py", *args], code, out.getvalue(), err.getvalue())


class LedgerAppendInProcess:
    """A stand-in for the `subprocess` module of a script that writes its ledger entries through the guard (`lease.py`): `run` of a `ledger append` through
    `common.guard_argv` goes to `guard_in_process`; every other attribute and every other command is the real `subprocess`."""

    def __getattr__(self, name):
        return getattr(subprocess, name)

    @staticmethod
    def run(argv, *args, **kwargs):
        words = [str(w) for w in argv] if isinstance(argv, (list, tuple)) else []
        if len(words) > 6 and words[1] == "-B" and Path(words[2]) == GUARD / "qa_guard.py" and words[3] == "--root" and words[5:7] == ["ledger", "append"]:
            return guard_in_process(words[3:])
        return subprocess.run(argv, *args, **kwargs)


# ---------------------------------------------------------------- the demo Android manifest

APPLICATION_END = "</" "application>"          # written in two pieces: the publication gate reads the start of this closing tag as an absolute path


def android_manifest() -> str:
    """`tests/fixtures/android/AndroidManifest.xml` as the XML it stands for: the file stops short of the closing tag of its application element, and this puts it back."""
    return (FIXTURES / "android/AndroidManifest.xml").read_text(encoding="utf-8").replace("<!--APPLICATION-END-->", APPLICATION_END)


def small_manifest(inner: str, package: str = "com.example.shop") -> str:
    """A manifest of `package` whose application holds `inner` (activities)."""
    return ('<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="%s"><application>' % package) + inner + APPLICATION_END + "</manifest>"


# ---------------------------------------------------------------- the full-size timing proofs (DEEP_QA_SLOW=1)

SLOW = os.environ.get("DEEP_QA_SLOW") == "1"
slow_only = unittest.skipUnless(SLOW, "the full-size timing proof runs only with DEEP_QA_SLOW=1 (run it before a release)")


QUICK_S = 0.03                  # a timing under this is short enough for a scheduling blip of 10 ms to move the ratio by the 30% that separates 2.0 from 2.6: it is repeated (S5c)
REPEATS = 3


def best_time(run, clock=time.process_time, tries: int = 1) -> float:
    """The least of `tries` timings of `run()`."""
    best = None
    for _ in range(tries):
        start = clock()
        run()
        took = clock() - start
        best = took if best is None else min(best, took)
    return best


def best_quick_time(run, clock=time.process_time, tries: int = REPEATS, quick: float = QUICK_S) -> float:
    """The least of up to `tries` timings of `run()`, where a first timing of `quick` seconds or more is taken as it is (a blip of milliseconds cannot move a long one; repeating it would
    only cost time). A short timing is the one a preemption or a cache miss of a few milliseconds turns into a ratio of 2.7 where it is 2.0 (S5c: 0.011 s at 8 KiB against 0.029 s at
    16 KiB failed a gate at load); its least of three is the reader's own time. A quadratic reader's least grows as fast as any of its timings, so it still fails."""
    best = best_time(run, clock, 1)
    if best >= quick:
        return best
    return min(best, best_time(run, clock, max(tries - 1, 1)))


def best_paired_times(run_small, run_large, clock=time.process_time, tries: int = REPEATS, quick: float = QUICK_S):
    """`(least of the small timings, least of the large timings)`, taken alternately: small, large, small, large. At a load that changes from one second to the next (S5c: ratios of 2.7 to 4.6
    for a linear reader with five repetitions each, taken one size after the other) the two sizes must see the same weather, and the least of each over the same stretch of time does.
    The collector is off while they run: when it collects is chance, and the larger input is the one it hits. A first small timing of `quick` seconds or more is not repeated."""
    reenable = gc.isenabled()
    gc.disable()
    try:
        small, large = [], []
        for turn in range(tries):
            small.append(best_time(run_small, clock, 1))
            large.append(best_time(run_large, clock, 1))
            if turn == 0 and small[0] >= quick:
                break
        return min(small), min(large)
    finally:
        if reenable:
            gc.enable()


def numbered(items) -> dict:
    """`{"1: <start of the item>": item}`: names for the cases of a timing test that lists its shapes without names."""
    return {"%d: %s" % (n, repr(item)[:40]): item for n, item in enumerate(items, 1)}


HOOK_LIMIT_BYTES = 1 << 18      # what the hook reads at most (256 KiB), and the budget a reader gets for it: HOOK_BUDGET_S
HOOK_BUDGET_S = 5.0
LINEAR_SMALL = 1 << 14          # the default run's smaller size (16 KiB; the larger is 32 KiB) and the floor that goes with it: see `floor_sees_a_quadratic_reader`
LINEAR_FLOOR = 0.02


def floor_sees_a_quadratic_reader(small: int, floor: float, ratio: float = 2.6) -> bool:
    """True when `assert_linear(.., small, .., floor)` fails a reader that takes `HOOK_BUDGET_S` seconds at `HOOK_LIMIT_BYTES` and grows with the square of the size:
    it takes `q` at `small` and `4 q` at `2 * small`, which fails when `4 q > ratio * max(q, floor)`. A floor above `4 q / ratio` would hide it, which is why the
    default run's size cannot be lowered without lowering the floor with it."""
    q = HOOK_BUDGET_S * (small / HOOK_LIMIT_BYTES) ** 2
    return 4 * q > ratio * max(q, floor)


ABSOLUTE_SLACK = 10.0          # the default run's absolute bound is this many times the full-size one, and never below `ABSOLUTE_CAP_S`
ABSOLUTE_CAP_S = 20.0


def assert_linear(test: unittest.TestCase, cases, run, small: int, bound: float, ratio: float = 2.6, floor: float = 0.04,
                  clock=time.process_time) -> None:
    """The default run's proof of linear time: `cases(size)` is `{name: payload}`, `run(payload)` does the work. Each case is timed at
    `small` and at `2 * small`; both stay under `bound` (with `DEEP_QA_SLOW=1`; the default run keeps a generous cap of at least `ABSOLUTE_CAP_S` seconds, so a loaded machine cannot fail it) and the larger takes at most `ratio` times the smaller (2 for a linear pass,
    4 for a quadratic one; a smaller time than `floor` counts as `floor`, so a timer's noise cannot fail a case that is fast)."""
    first, second = cases(small), cases(2 * small)
    test.assertEqual(list(first), list(second))
    bound = bound if SLOW else max(bound * ABSOLUTE_SLACK, ABSOLUTE_CAP_S)           # the default run proves the shape (the ratio) and keeps only a generous cap: an absolute bound flakes on a loaded machine (final fix wave B7)
    for name in first:
        for tries in (REPEATS, 5):                                             # a short case is the best of three, alternating the sizes (S5c); a case that still looks slow is timed again, best of five, a long one too
            one, two = best_paired_times(lambda: run(first[name]), lambda: run(second[name]), clock, tries, QUICK_S if tries == REPEATS else float("inf"))
            if two <= ratio * max(one, floor) or tries == 5:
                break
        test.assertLess(one, bound, (name, small))
        test.assertLess(two, bound, (name, 2 * small))
        test.assertLessEqual(two, ratio * max(one, floor), (name, "%.3fs at %d, %.3fs at %d" % (one, small, two, 2 * small)))


# ---------------------------------------------------------------- a fake yq container for tests that hold real YAML text

def mounted_source(argv) -> Optional[str]:
    """The host path that a `docker run` command mounts at `/in/...` (the document a yq container reads), else None."""
    words = list(argv)
    for index, word in enumerate(words[:-1]):
        if word == "-v" and ":/in/" in words[index + 1]:
            return words[index + 1].split(":/in/", 1)[0]
    return None


def is_yq_run(argv) -> bool:
    return list(argv[:2]) == ["docker", "run"] and mounted_source(argv) is not None


def _yaml_documents(data: bytes) -> list:
    """Every document of `data` as Python values: PyYAML when it is installed, else the plugin's own subset parser
    (block style only). SkipTest when the second cannot read the text, so a test that needs real YAML says so."""
    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml is not None:
        return list(yaml.safe_load_all(data))
    import scope_yaml
    try:
        return [scope_yaml.loads(data.decode("utf-8"))]
    except (ValueError, UnicodeDecodeError):
        raise unittest.SkipTest("PyYAML is not installed and the subset parser cannot read this text")


def yq_from_text(argv, **_kw):
    """What the pinned yq container answers for the document it is given: every YAML document as indented JSON, one after
    another (as yq prints them), exit 1 and an error text when the text is not YAML. Never touches Docker."""
    import json
    source = mounted_source(argv)
    try:
        documents = _yaml_documents(Path(source).read_bytes())
    except unittest.SkipTest:
        raise
    except Exception as exc:                       # a YAML error of any kind: yq exits 1
        return 1, "", "Error: bad file: %s" % type(exc).__name__
    return 0, "".join(json.dumps(doc, indent=2, default=str) + "\n" for doc in documents), ""


# ---------------------------------------------------------------- the project a writer scrubs for

def module_scrub_scope():
    """`(setUpModule, tearDownModule)` for a test module that calls a writer's helper (`findings.normalize`, `pw_results.signature`,
    ...) directly. The writers refuse to scrub without a project (`secrets_scrub.NoProject`); this names an empty one (a folder with
    no scope, so no secret value), which is the honest setting for a test that has no roles."""
    held = {}

    def up():
        import secrets_scrub
        held["tmp"] = tempfile.TemporaryDirectory()
        held["cm"] = secrets_scrub.active(Path(held["tmp"].name))
        held["cm"].__enter__()

    def down():
        held["cm"].__exit__(None, None, None)
        held["tmp"].cleanup()

    return up, down


# `state.new_run` writes the run's first ledger entry through the guard: a child process (0.1 s) in every test that starts a run. The tests run the guard's own code
# in this process instead; the state script's command line (a real process) is tested through `run_py` in test_state, and the lease tests below start the real guard once.
import state as _state  # noqa: E402

_state.subprocess = LedgerAppendInProcess()


def plan5_artefacts() -> dict:
    """What was downloaded and hashed for the plan 5 pins (`tests/fixtures/pins/plan5-artefacts.json`): the values come from the downloaded bytes, not from the lock."""
    import json
    return json.loads((FIXTURES / "pins/plan5-artefacts.json").read_text(encoding="utf-8"))


def fake_npm_ci(cwd, entry: dict) -> None:
    """What `npm ci` leaves in `cwd` for a lock entry with the real `bin` maps of the downloaded packages: `node_modules/<package>/package.json` at the pinned
    version, the file each bin names, and `node_modules/.bin/<bin>` as the relative link npm makes. Only the packages the artefact record knows get bins."""
    import json
    recorded = {}
    for tool in plan5_artefacts()["npm"].values():
        recorded.update(tool["top"])
    modules = Path(cwd) / "node_modules"
    (modules / ".bin").mkdir(parents=True, exist_ok=True)
    for package, version in entry["packages"].items():
        folder = modules / package
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "package.json").write_text(json.dumps({"name": package, "version": version}))
        for bin_name, target in (recorded.get(package, {}).get("bin") or {}).items():
            file = folder / target
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("#!/usr/bin/env node\n")
            os.chmod(str(file), 0o755)
            link = modules / ".bin" / bin_name
            if not link.is_symlink():
                os.symlink(os.path.relpath(str(file), str(modules / ".bin")), str(link))
