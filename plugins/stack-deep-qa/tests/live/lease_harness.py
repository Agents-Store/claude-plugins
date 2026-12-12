"""The live harness of the leased Android run: one rented Elastic Metal machine for one test class, deleted whatever happens.

This spends the owner's money, so every choice leans to "deleted too early" over "left running":

- `require_lease(test)` skips unless `DEEP_QA_LIVE=1`, `DEEP_QA_LIVE_LEASE=1`, the three `SCW_*` names and the private key `${DEEP_QA_SSH_KEY}` (with its `.pub`)
  are set, and an offer that meets the minimums is in stock (`lease.py offers`, read only).
- `leased(owner)` builds the project (a confirmed scope that carries the lease budget, one run) and registers the cleanup BEFORE anything is ordered: `LeaseSession.cleanup`
  deletes the machine of this run and then runs a sweep that must find nothing of this run. `owner` is the test class (`addClassCleanup`: it also runs when `setUpClass`
  fails after the order) or one test (`addCleanup`). A delete that is not a `tearDownClass` line cannot be skipped by an error in the class's set-up.
- Only machines of this session are ever acted on: the first paid step after the order checks that the machine passes `lease.ours()` (the colon tags) and the list API's name
  filter (`LeaseSession.verify_ours`), and the sweep looks only at the run id of this session. A server that this session did not order (the owner's own machines among them)
  is never listed, stopped, changed or deleted here.
- Values never reach a file or a message: the credentials are read from the environment and handed only to `lease.py` (the tools of the run get none of them), and the
  address, login and key of the machine are used and never shown (`LeaseSession.ssh` returns the remote text; recorded text goes through `record.rewrite`).

Development only: `DEEP_QA_LIVE_KEEP=<an empty or existing session folder>` keeps the project and the machine between runs of the class, so a fix can be tried on the same
machine without a second prepare. The class then does not delete the machine; `DEEP_QA_LIVE_FINISH=1` makes it delete. The machine's own deadline stays armed in both cases.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
PLUGIN = TESTS.parent
for _folder in (str(TESTS), str(HERE)):
    if _folder not in sys.path:
        sys.path.insert(0, _folder)

from helpers import DEEPQA, MOBQA, FIXTURES  # noqa: E402  (puts every script folder on sys.path)

import confirmations  # noqa: E402
import lease  # noqa: E402
import paths  # noqa: E402
import qa_guard  # noqa: E402
import scw_api  # noqa: E402
import state  # noqa: E402

LIVE_ENV = "DEEP_QA_LIVE"
LEASE_ENV = "DEEP_QA_LIVE_LEASE"
SCW_NAMES = ("SCW_ACCESS_KEY", "SCW_SECRET_KEY", "SCW_DEFAULT_PROJECT_ID")
SSH_KEY_VAR = lease.SSH_KEY_VAR
KEEP_VAR = "DEEP_QA_LIVE_KEEP"
FINISH_VAR = "DEEP_QA_LIVE_FINISH"
TTL_VAR = "DEEP_QA_LIVE_TTL_MINUTES"
ZONE_VAR = "DEEP_QA_LIVE_ZONE"
DEFAULT_TTL_MINUTES = 180            # the owner's ceiling for a lease: about three hours
LEASE_PY = DEEPQA / "lease.py"
CREATE_TIMEOUT_S = 75 * 60.0         # create waits for the install of the OS and for ssh
PREPARE_TIMEOUT_S = 75 * 60.0
DELETE_TIMEOUT_S = 25 * 60.0
WATCH_TICK_S = 10.0
BUDGET_MARGIN_EUR = 1.0              # the scope's budget for the run: the reserve of one lease plus this
TIMER_SUFFIX = ".timer"
DELETING_WAIT_S = 300.0              # a delete the API accepted leaves the list within minutes; `deleting` is waited for, anything else is not
DELETING_POLL_S = 10.0

CommandResult = Tuple[int, str, str]
Runner = Callable[[Sequence[str], Mapping[str, str], float], CommandResult]


# ---------------------------------------------------------------- the seams (a unit test replaces them; nothing here is patched by name)

def _run(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> CommandResult:
    done = subprocess.run(list(argv), env=dict(env), capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    return done.returncode, done.stdout, done.stderr


def _timer_active(unit: str) -> bool:
    """True when `systemctl is-active <unit>.timer` says active (a read only question to the init system of this machine)."""
    try:
        done = subprocess.run(["systemctl", "is-active", unit + TIMER_SUFFIX], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.stdout.strip() == "active"


def _client(environ: Mapping[str, str]) -> Tuple[scw_api.Client, str]:
    """The read only Scaleway client of this session: its key only ever reads here (lease.py makes every write)."""
    return lease.need_credentials(environ)


# ---------------------------------------------------------------- what the environment must hold

def missing_environment(environ: Mapping[str, str]) -> List[str]:
    """Names (never values) of what a live lease run still needs; empty when it can start."""
    found: List[str] = []
    if environ.get(LIVE_ENV) != "1":
        found.append("%s=1" % LIVE_ENV)
    if environ.get(LEASE_ENV) != "1":
        found.append("%s=1" % LEASE_ENV)
    found.extend(name for name in SCW_NAMES if not environ.get(name))
    key = environ.get(SSH_KEY_VAR, "")
    if not key:
        found.append(SSH_KEY_VAR)
    elif not (os.path.isfile(key) and os.path.isfile(key + ".pub")):
        found.append("%s (a private key with its .pub)" % SSH_KEY_VAR)
    return found


def lease_environment(environ: Mapping[str, str]) -> Dict[str, str]:
    """What `lease.py` gets: the credentials and the key path, and the little a command needs to run. Nothing else of the caller's environment."""
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "DEEP_QA_TOOLS_DIR", "TMPDIR") + SCW_NAMES + (SSH_KEY_VAR,)
    found = {name: environ[name] for name in keep if name in environ}
    found.update({name: value for name, value in environ.items() if name.startswith("DQ_LIVE_")})       # the demo accounts of the run's roles: made by the test, never real
    return found


def tool_environment(environ: Mapping[str, str]) -> Dict[str, str]:
    """What the tools of the run get: no Scaleway name at all (the machine is reached through the key path and the lease record only)."""
    base = lease_environment(environ)
    for name in SCW_NAMES:
        base.pop(name, None)
    return base


_OFFER: Dict[str, Optional[dict]] = {}


def require_lease(test: Union[unittest.TestCase, type], environ: Optional[Mapping[str, str]] = None, runner: Optional[Runner] = None) -> dict:
    """Skip `test` (raise `unittest.SkipTest`) unless a live lease run may start; returns the chosen offer (`lease.py offers`, read only) otherwise."""
    env = os.environ if environ is None else environ
    gaps = missing_environment(env)
    if gaps:
        raise unittest.SkipTest("a live lease run needs: %s" % ", ".join(gaps))
    cache_key = "offer"
    if runner is None and cache_key in _OFFER and _OFFER[cache_key] is not None:
        return dict(_OFFER[cache_key])                              # one question per process
    run = runner or _run
    code, out, _err = run([sys.executable, "-B", str(LEASE_PY), "offers"], lease_environment(env), 180.0)
    data = last_json(out)
    chosen = data.get("chosen")
    if code != 0 or not isinstance(chosen, dict):
        raise unittest.SkipTest("no Elastic Metal offer that meets the minimums is in stock")
    if runner is None:
        _OFFER[cache_key] = dict(chosen)
    return dict(chosen)


# ---------------------------------------------------------------- the scope of an Android run

def scope_text(*, budget: float, apps: Sequence[Tuple[str, str]], backend_port: Optional[int] = None, roles: Sequence[str] = ()) -> str:
    """The scope of the live Android run: the sandbox's loopback (a `host` target, which also covers the app's backends), one `app` target for each `(id, package)` of `apps`
    (the first one talks to the sandbox's backend on `backend_port`), the budget. `roles` are names whose values come from `DQ_LIVE_USER_<NAME>` and `DQ_LIVE_PASS_<NAME>`."""
    loopback = ".".join(("127", "0", "0", "1"))
    lines = ["version: 1", "project: live-android", "capability_level: L0", "lease_budget_eur: %s" % ("%g" % budget),
             "targets:",
             "  - id: sandbox", "    kind: host", "    match: %s" % loopback, "    env: local", "    classes: [observe, mutate, active-scan]",
             "    rate: {rps: 50, burst: 100}"]
    for number, (target_id, package) in enumerate(apps):
        lines += ["  - id: %s" % target_id, "    kind: app", "    match: %s" % package, "    env: local", "    platform: android",
                  "    classes: [observe, mutate, active-scan]", "    rate: {rps: 50, burst: 100}"]
        if number == 0 and backend_port is not None:
            lines.append("    backends: [http://%s:%d]" % (loopback, backend_port))
    if roles:
        lines.append("roles:")
        for name in roles:
            lines += ["  - name: %s" % name.lower(), "    username: ${DQ_LIVE_USER_%s}" % name.upper(), "    password: ${DQ_LIVE_PASS_%s}" % name.upper()]
    return "\n".join(lines) + "\n"


def write_scope(root: Path, run_id: str, text: str) -> None:
    """Write the scope and confirm it for the run: the human's step, played by the harness."""
    (root / paths.STATE_DIR / "scope.yml").write_text(text, encoding="utf-8")
    scope = qa_guard.need_scope(root)
    confirmations.confirm(paths.approvals_dir(root), run_id=run_id, scope_sha256=scope.sha256,
                          answer="yes, this scope is right (live harness plays the human)")


# ---------------------------------------------------------------- timings

class Timings:
    """What the order cost in time, read from outside (the watcher polls; `lease.py` is not changed)."""

    def __init__(self) -> None:
        self.started = 0.0
        self.ordered_seen: Optional[float] = None       # the lease record names the machine and its deadline
        self.armed_seen: Optional[float] = None         # the deadline's timer was asked for and answered `active` (None when it never answered)
        self.ready_seen: Optional[float] = None         # the API says ready with the install completed
        self.ours_seen: Optional[float] = None          # the first read only check that the machine is ours (tags, name, project, the name filter) answered yes
        self.ours_failure: Optional[str] = None         # or why it did not
        self.finished = 0.0                              # `create` returned: ssh answers

    def seconds(self) -> Dict[str, Optional[float]]:
        def span(a: Optional[float], b: Optional[float]) -> Optional[float]:
            return None if a is None or b is None else round(b - a, 1)
        return {"create_total_s": span(self.started, self.finished), "order_to_ready_s": span(self.started, self.ready_seen),
                "ready_to_ssh_s": span(self.ready_seen, self.finished), "armed_before_ready": (self.armed_seen is not None and (
                    self.ready_seen is None or self.armed_seen <= self.ready_seen)),
                "ours_checked_before_ready": (self.ours_seen is not None and (self.ready_seen is None or self.ours_seen <= self.ready_seen)),
                "ours_failure": self.ours_failure}


# ---------------------------------------------------------------- the session

class LeaseSession:
    """A temporary project with a run and, once `create` has run, one rented machine of that run."""

    def __init__(self, root: Path, run_id: str, environ: Mapping[str, str], *, runner: Optional[Runner] = None, client: Optional[Callable[[], Tuple[Any, str]]] = None,
                 timer_active: Optional[Callable[[str], bool]] = None, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        self.root, self.run_id = root, run_id
        self.environ = dict(environ)
        self.runner: Runner = runner or _run
        self._client = client or (lambda: _client(lease_environment(self.environ)))
        self.timer_active = timer_active or _timer_active
        self.clock, self.sleep = clock, sleep
        self.lease_id: Optional[str] = None
        self.timings = Timings()
        self.created_at: Optional[float] = None
        self.deleted = False
        self.keep = False                       # development: the class does not delete the machine
        self.kept_folder: Optional[Path] = None
        self.log: List[str] = []
        self.attached = False
        self.extras: Dict[str, Any] = {}        # what a class wants to remember across the runs of a development session (timings, the offer): plain values

    # ---- plain commands
    def lease_cmd(self, *args: str, timeout: float = 600.0) -> CommandResult:
        return self.runner([sys.executable, "-B", str(LEASE_PY), "--root", str(self.root), *args], lease_environment(self.environ), timeout)

    def script(self, path: Path, *args: str, timeout: float = 900.0, extra_env: Optional[Mapping[str, str]] = None) -> CommandResult:
        """One of the plugin's own scripts for this project, as the agent would run it (the tools' environment: no Scaleway name)."""
        env = tool_environment(self.environ)
        env.update(extra_env or {})
        return self.runner([sys.executable, "-B", str(path), "--root", str(self.root), *args], env, timeout)

    def note(self, text: str) -> None:
        self.log.append(text)
        sys.stderr.write("[lease-harness] %s\n" % text)

    # ---- the records
    def records(self) -> List[dict]:
        try:
            data = json.loads(lease.leases_file(self.root).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []

    def record(self) -> dict:
        """The record of this session's lease. Only a record of this run counts."""
        for rec in self.records():
            if rec.get("run_id") == self.run_id and (self.lease_id is None or rec.get("id") == self.lease_id):
                return rec
        return {}

    # ---- create, with the watcher
    def create(self, ttl_minutes: int, zone: Optional[str] = None) -> dict:
        """`lease.py create --yes` (the human's consent to the price and the licence plan, played by the harness; the owner's task is the consent), watched from outside:
        the first moment the record names the machine, whether its deadline timer answers `active`, and when the API says `ready`. Returns the JSON `create` printed."""
        args = ["create", "--run", self.run_id, "--ttl-minutes", str(ttl_minutes), "--yes"] + (["--zone", zone] if zone else [])
        stop = threading.Event()
        watcher = threading.Thread(target=self._watch, args=(stop,), daemon=True)
        self.timings.started = self.clock()
        self.created_at = time.time()
        watcher.start()
        try:
            code, out, err = self.lease_cmd(*args, timeout=CREATE_TIMEOUT_S)
        finally:
            self.timings.finished = self.clock()
            stop.set()
            watcher.join(timeout=60.0)
        created = last_json(out)
        if code != 0 or not created.get("lease"):
            raise AssertionError("lease.py create failed (exit %d): %s" % (code, _tail(err or out)))
        self.lease_id = str(created["lease"])
        if self.timings.ready_seen is None:
            self.timings.ready_seen = self.timings.finished           # the machine was ready by the time ssh answered, whatever the watcher saw
        return created

    def _watch(self, stop: threading.Event) -> None:
        """Read only: the record, the timer and the server's status, until `create` returns."""
        client = None
        while not stop.is_set():
            try:
                rec = self.record()
                if rec.get("server_id") and rec.get("deadline_how") and self.timings.ordered_seen is None:
                    self.timings.ordered_seen = self.clock()
                    unit = lease.unit_name(str(rec["id"]))
                    if self.timings.armed_seen is None and self.timer_active(unit):
                        self.timings.armed_seen = self.clock()
                if rec.get("server_id") and self.timings.ours_seen is None and self.timings.ours_failure is None:
                    try:                                         # as soon as the machine has an id and before anything is done on it by this harness
                        self.verify_ours()
                        self.timings.ours_seen = self.clock()
                    except AssertionError as exc:
                        self.timings.ours_failure = str(exc)[:200]
                if rec.get("server_id") and self.timings.ready_seen is None:
                    if client is None:
                        client = self._client()[0]
                    server = client.get(lease._server_path(rec["kind"], rec["zone"], rec["server_id"]))
                    install = server.get("install") if isinstance(server.get("install"), dict) else {}
                    if server.get("status") == "ready" and install.get("status") == "completed":
                        self.timings.ready_seen = self.clock()
            except Exception:                                    # a failed look is no failure of the run: the next tick looks again
                pass
            stop.wait(WATCH_TICK_S)

    # ---- the first paid step: is the machine ours?
    def verify_ours(self) -> Dict[str, Any]:
        """Read only. The created machine passes `lease.ours()` with the colon tags for this run, carries the ordered name, and the list API's name filter finds it."""
        rec = self.record()
        if not rec.get("server_id"):
            raise AssertionError("the lease record names no machine")
        client, project = self._client()
        server = client.get(lease._server_path(rec["kind"], rec["zone"], rec["server_id"]))
        if lease.ours(rec["kind"], server) != self.run_id:
            raise AssertionError("the created machine does not pass lease.ours() for this run (tags %s)" % (server.get("tags"),))
        if server.get("project_id") != project or server.get("name") != rec.get("name"):
            raise AssertionError("the created machine is not the ordered one (project or name differ)")
        found = lease._lookup_by_name(client, project, rec["kind"], rec["zone"], str(rec["name"]))
        if rec["server_id"] not in found:
            raise AssertionError("the list API's name filter does not find the created machine")
        return {"tags": list(server.get("tags") or []), "name_prefix": str(server.get("name", ""))[:7], "zone": rec["zone"], "offer": rec.get("offer"),
                "status": server.get("status"), "found_by_name": True}

    def prepare(self) -> dict:
        code, out, err = self.lease_cmd("prepare", "--run", self.run_id, "--lease", str(self.lease_id), "--surface", "android", timeout=PREPARE_TIMEOUT_S)
        if code != 0:
            raise AssertionError("lease.py prepare failed (exit %d): %s" % (code, _tail(err or out)))
        return last_json(out)

    # ---- on the machine
    def ssh(self, command: str, timeout: float = 300.0) -> CommandResult:
        """One command on the machine through the lease's own ssh line. Its text is the machine's: use it, never print or commit it unrewritten."""
        argv = lease.ssh_argv(self.record(), lease_environment(self.environ), command, self.root)
        return self.runner(argv, {k: v for k, v in lease_environment(self.environ).items() if k in ("PATH", "HOME", "LANG", "LC_ALL")}, timeout)

    def forbidden_values(self) -> List[str]:
        """The address and the login of the machine: nothing committed may hold them."""
        rec = self.record()
        return [str(v) for v in (rec.get("ip"), rec.get("ssh_user")) if v]

    # ---- the end
    def sweep(self) -> dict:
        code, out, _err = self.lease_cmd("sweep", timeout=300.0)
        data = last_json(out)
        data["_exit"] = code
        return data

    def sweep_machines(self) -> List[dict]:
        """The machines of THIS session's run that the sweep lists (never another run's)."""
        return [m for m in self.sweep().get("machines", []) if isinstance(m, dict) and m.get("run_id") == self.run_id]

    def sweep_until_clear(self, wait_s: float = DELETING_WAIT_S) -> List[dict]:
        """The machines of this run that are still listed after `wait_s`: a machine the API reports as `deleting` (a delete it accepted) is given that time to leave the list; any
        other status is left at once."""
        deadline = self.clock() + wait_s
        while True:
            left = self.sweep_machines()
            if not left or any(m.get("status") != "deleting" for m in left) or self.clock() >= deadline:
                return left
            self.sleep(DELETING_POLL_S)

    def delete(self) -> str:
        """Delete this session's lease (`lease.py delete --lease`), then, when machines of this run still exist, each of them by id with `--yes` (they carry this run's tags:
        `lease.py` refuses any other). Returns the state the delete printed."""
        state_word = "none"
        if self.lease_id is not None:
            code, out, err = self.lease_cmd("delete", "--lease", self.lease_id, timeout=DELETE_TIMEOUT_S)
            state_word = _state_of(out) if code == 0 else "failed"
            if code != 0:
                self.note("delete --lease exited %d: %s" % (code, _tail(err or out, 200)))
        for machine in self.sweep_machines():
            code, out, err = self.lease_cmd("delete", "--server", str(machine.get("server_id")), "--zone", str(machine.get("zone")), "--yes", timeout=DELETE_TIMEOUT_S)
            state_word = _state_of(out) if code == 0 else "failed"
            if code != 0:
                self.note("delete --server exited %d: %s" % (code, _tail(err or out, 200)))
        if state_word != "failed":
            self.deleted = True
        return state_word

    def cleanup(self) -> None:
        """Registered before the order. Delete, then a sweep by tag that must find nothing of this run. A development session (`keep`) does neither."""
        if self.keep:
            self.note("development session kept: the machine is NOT deleted by this run; its own deadline stays armed")
            return
        failure: Optional[str] = None
        try:
            self.delete()
        except BaseException as exc:                              # whatever failed, the sweep below still looks
            failure = "delete raised %s" % type(exc).__name__
        left = self.sweep_until_clear()
        if left:
            for machine in left:                                   # one more try, by id
                self.lease_cmd("delete", "--server", str(machine.get("server_id")), "--zone", str(machine.get("zone")), "--yes", timeout=DELETE_TIMEOUT_S)
            left = self.sweep_until_clear()
        if left:
            raise AssertionError("a machine of this run is still there after the delete: %s" % ", ".join(str(m.get("server_id")) for m in left))
        if failure:
            raise AssertionError(failure)


def last_json(text: str) -> Dict[str, Any]:
    """The last JSON object a command printed. `lease.py create` prints the price and the licence plan first and its answer after them, so a whole-text parse never works."""
    decoder = json.JSONDecoder()
    for found in reversed(list(re.finditer(r"^\{", text or "", re.M))):
        try:
            value, _end = decoder.raw_decode(text[found.start():])
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def _tail(text: str, limit: int = 600) -> str:
    text = (text or "").strip()
    return text[-limit:]


def _state_of(out: str) -> str:
    data = last_json(out)
    return str(data.get("state")) if data else "unknown"


# ---------------------------------------------------------------- building a session

def _build_project(root: Path, scope: str) -> str:
    os.chmod(str(root), 0o755)
    state.init_state(root)
    run_id = state.new_run(root, "standard")
    write_scope(root, run_id, scope)
    return run_id


def leased(owner: Union[unittest.TestCase, type], *, apps: Sequence[Tuple[str, str]], ttl_minutes: Optional[int] = None, environ: Optional[Mapping[str, str]] = None,
           runner: Optional[Runner] = None, client: Optional[Callable[[], Tuple[Any, str]]] = None, offers: Optional[Runner] = None,
           budget: Optional[float] = None) -> LeaseSession:
    """`require_lease`, the project and the run, and the cleanup registered BEFORE the order. The caller then runs `session.create(ttl)` and `session.prepare()`.

    `owner` is a test class (in `setUpClass`: `addClassCleanup`) or a test (`addCleanup`). Cleanups run last in, first out: the folder's removal is registered first so
    it runs after the delete and the sweep."""
    env = dict(os.environ if environ is None else environ)
    offer = require_lease(owner, env, offers)
    add = owner.addClassCleanup if isinstance(owner, type) else owner.addCleanup
    keep_folder = env.get(KEEP_VAR)
    reuse = False
    if keep_folder:
        folder = Path(keep_folder)
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(str(folder), 0o700)
        root = folder / "project"
        reuse = (root / paths.STATE_DIR / "scope.yml").is_file() and (folder / "session.json").is_file()
        root.mkdir(exist_ok=True)
    else:
        root = Path(tempfile.mkdtemp(prefix="deep-qa-lease-"))
        add(shutil.rmtree, str(root), True)                      # first registered, last run: the project outlives the delete
    ttl = int(ttl_minutes or int(env.get(TTL_VAR) or DEFAULT_TTL_MINUTES))
    reserve = lease.reserve_eur(lease.Offer("x", str(offer.get("name")), str(offer.get("zone")), float(offer.get("eur_per_hour") or 1.0), float(offer.get("fee") or 0.0)), ttl)
    cap = budget if budget is not None else round(reserve + BUDGET_MARGIN_EUR, 2)
    if reuse:
        meta = json.loads((Path(keep_folder) / "session.json").read_text(encoding="utf-8"))
        session = LeaseSession(root, str(meta["run_id"]), env, runner=runner, client=client)
        session.lease_id = meta.get("lease_id")
        session.extras = dict(meta.get("extras") or {})
        session.attached = True
    else:
        run_id = _build_project(root, scope_text(budget=cap, apps=apps))
        session = LeaseSession(root, run_id, env, runner=runner, client=client)
    if keep_folder:
        session.keep = env.get(FINISH_VAR) != "1"
        session.kept_folder = Path(keep_folder)
    add(session.cleanup)                                          # BEFORE the order: a failed set-up that already ordered a machine still deletes it
    return session


def save_keep(session: LeaseSession) -> None:
    """Development only: remember the run and the lease so that the next run of the class attaches instead of ordering."""
    if session.kept_folder is None:
        return
    target = session.kept_folder / "session.json"
    target.write_text(json.dumps({"run_id": session.run_id, "lease_id": session.lease_id, "extras": session.extras}), encoding="utf-8")
    os.chmod(str(target), 0o600)


# ---------------------------------------------------------------- recorded outputs

def rewrite_recorded(session: Optional[LeaseSession], text: str) -> str:
    """The demo-safe form of a recorded output: the machine's address and login (read from its record, never printed) become `192.0.2.1` and `demo-user` first, then `record.rewrite`
    does the rest; AssertionError when either value is still there afterwards (a case or an encoding the substitution did not know)."""
    import record as recorder
    values = session.forbidden_values() if session is not None else []
    for value in values:
        if value:
            text = re.sub(r"(?<![A-Za-z0-9_.-])%s(?![A-Za-z0-9_-])" % re.escape(value), "192.0.2.1" if re.fullmatch(r"[0-9.]+", value) else "demo-user", text)
    cleaned = recorder.rewrite(text)
    for value in values:
        if value and value in cleaned:
            raise AssertionError("a recorded output still holds the machine's address or login")
    return cleaned


def record_output(session: Optional[LeaseSession], tool: str, name: str, text: str) -> Path:
    """Keep `text` as the fixture `fixtures/<tool>/live/<name>` (through `record.rewrite`) when `DEEP_QA_LIVE_RECORD=1`; always checks it first."""
    import record as recorder
    cleaned = rewrite_recorded(session, text)
    if os.environ.get("DEEP_QA_LIVE_RECORD") != "1":
        return Path()
    destination = FIXTURES / tool / "live" / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(cleaned, encoding="utf-8")
    return destination
