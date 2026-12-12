"""Rent a Scaleway Elastic Metal machine for the Android emulator, and delete it: a price shown first, a budget, a deletion
deadline armed before anything waits, a sweep for forgotten machines, and a cost record.

The emulator needs KVM and never runs on the machine of the agent; a run that tests an Android app rents a bare-metal
Linux machine, tests there and deletes it. This script spends the owner's money, so every choice leans to "deleted too
early" over "left running":

- `create` shows the price of the minimum term, the sum it reserves for the whole deadline and the Android SDK licence plan
  (`provision.py install --tool android-sdk` without `--yes`), and exits 3 until it is run again with `--yes`. A budget of
  `lease_budget_eur: 0` (the draft scope's) refuses every create (exit 4); the sum reserved is cumulative per run.
- Right after the machine is ordered, before anything waits, its deletion deadline is armed: a transient `systemd-run`
  timer where systemd exists (the key reaches it through a mode-0600 `EnvironmentFile`, never argv or the unit), else a
  detached sleeper. Any failure after the order (a wait that times out, an install that fails, SSH that never answers,
  a failed `prepare`, a signal) runs the delete path before the command ends.
- `delete` and `sweep` touch only machines that carry this plugin's tag and a run id (Elastic Metal) or a `deepqa-<run>-` name
  (Apple silicon has no tags). A server without them is refused, whatever its id.
- Elastic Metal is billed per started hour while the machine exists, even powered off; the cost record is
  `ceil(hours) x price + fee`, written to the ledger as `lease.created` (what is reserved) and `lease.deleted` (the actual).

Exit codes: 0 ok, 2 usage, 3 ask (consent missing), 4 refused or unavailable, 5 bad state or integrity.
Secrets: the key and the project id come from the environment only; no value is printed, written to `leases.json`, the
ledger or any argv. The state is `.deep-qa/leases.json` and `.deep-qa/leases/` (a mode-0700 folder holding the private known-hosts file of each
lease and the lock files; no secret). The deadline's environment file, which holds the key, is never inside the project (a Compose bind mount or a `COPY . .`
would hand it to the app under test): it lives in `${XDG_STATE_HOME:-~/.local/state}/deep-qa/leases/<hash of the project root>/<lease id>.env`, folders
0700 and the file 0600. Both files are removed when the machine is deleted.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import calendar
import contextlib
import io
import hashlib
import ipaddress
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import LockError, guard_argv, load_lock, paths, read_json, write_json_atomic  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
import ledger  # noqa: E402
from locking import LockTimeout, locked  # noqa: E402
from masking import plain_text  # noqa: E402
import provision  # noqa: E402
import scw_api  # noqa: E402
import sshopts  # noqa: E402
import secrets_scrub  # noqa: E402
import state as state_mod  # noqa: E402

PROVIDER = "scaleway"
KIND_METAL = "elastic-metal"
KIND_APPLE = "apple-silicon"
ZONES = ("fr-par-1", "fr-par-2", "nl-ams-1", "nl-ams-2")
APPLE_ZONES = ("fr-par-1", "fr-par-3")
TAG = "deep-qa"
NAME_PREFIX = "deepqa-"
SURFACES = ("android",)
CONSENT_SUBCOMMAND = "create"           # `create --yes` is the human's consent to the price and the licence; the hook's table says the same (Task 6)
DEFAULT_TTL_MINUTES = 240
TTL_RANGE = (30, 720)
POLL_S = 30.0                           # between two looks at a machine that is being installed
READY_TIMEOUT_S = 60 * 60
SSH_TIMEOUT_S = 15 * 60
DEADLINE_MARGIN_S = 300                 # the deadline fires this long before the end of the last reserved hour: the delete itself takes minutes, and a started hour is paid
RECOVER_WALL_S = 90.0                   # after an order with no clear answer: the whole look for the machine ends by the clock, whatever the API does
RECOVER_POLL_S = 10.0                   # between two looks
RECOVER_GET_TIMEOUT_S = 10.0            # each look is one attempt with this timeout (no retries that would stretch the bound)
DELETE_POLL_S = 10.0
DELETE_POLLS = 30
SLEEPER_RETRY_S = 60.0
SLEEPER_GIVE_UP_S = 24 * 3600.0         # a machine that is still there costs more than a process that sleeps: the sleeper keeps trying for a day
SSH_KEY_VAR = "DEEP_QA_SSH_KEY"
LEASE_FOLDER = "leases"
SECRET_FOLDER = Path("deep-qa") / "leases"   # under the state home, outside every project
REMOTE_DIR = "deep-qa-run"              # relative to the remote login's home
PREPARE_SKIP = ("android-image-34", "android-build")    # the fallback system image and the parts a React Native build asks for are fetched on demand, not on every lease
LEDGER_TIMEOUT_S = 60.0
BAD_STATES = ("error", "out_of_stock", "locked")
SCHEMA_SWEEP = "deep-qa/lease-sweep@1"

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)
_RUN_ID = r"\d{8}-\d{6}-[0-9a-f]{4}"
_RUN_TAG_RE = re.compile(r"run[:-](%s)" % _RUN_ID, re.ASCII)
_NAME_RE = re.compile(r"deepqa-(%s)-[a-z0-9]{4,12}" % _RUN_ID, re.ASCII)
_USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}", re.ASCII)
_ENV_KEYS = ("SCW_SECRET_KEY", "SCW_DEFAULT_PROJECT_ID")
_ENV_VALUE_RE = re.compile(r"[A-Za-z0-9._~-]{1,200}", re.ASCII)
_STAMP_RE = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z", re.ASCII)
_SHA_LINE_RE = re.compile(r"^\s*licence_sha256:\s*([0-9a-f]{64})\s*$", re.M)
MAX_UNITS = 100_000
_ARCH_WORDS = ("riscv", "arm", "aarch64", "ampere", "neoverse", "graviton", "th1520")

# ---------------------------------------------------------------- patchable seams (a test never touches the network, systemd or ssh)

Runner = Callable[..., Tuple[int, str, str]]
RUNNER: Runner = provision.run_command
OPENER: Optional[scw_api.Opener] = None
CLOCK: Callable[[], float] = time.time
SLEEP: Callable[[float], None] = time.sleep
RANDOM: Callable[[int], bytes] = os.urandom
MONOTONIC: Callable[[], float] = time.monotonic     # the look for a lost machine is bounded by this, so a clock set back cannot stretch it


def _has_systemd() -> bool:
    """True when this machine was booted with systemd as its init (a container that only ships the binaries is not): `systemctl is-system-running` answers a state."""
    if shutil.which("systemd-run") is None or shutil.which("systemctl") is None:
        return False
    try:
        done = subprocess.run(["systemctl", "is-system-running"], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.stdout.strip() in ("running", "degraded", "starting", "maintenance")


HAS_SYSTEMD: Callable[[], bool] = _has_systemd


def _unblock_signals() -> None:
    signal.pthread_sigmask(signal.SIG_SETMASK, ())


def _spawn(argv: Sequence[str], env: Mapping[str, str]) -> int:
    """Start the detached sleeper in its own session with no signal blocked (it is started inside the critical section of `create`, whose mask it would inherit)."""
    process = subprocess.Popen(list(argv), env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
                               preexec_fn=_unblock_signals if hasattr(signal, "pthread_sigmask") else None)
    return process.pid


class Held:
    """What `signals_blocked` hands to its block: whether a signal has arrived since the block began (noted by the handler, or pending behind the mask)."""

    def __init__(self, received: List[int], numbers: Sequence[int]) -> None:
        self._received = received
        self._numbers = frozenset(numbers)

    def arrived(self) -> bool:
        time.sleep(0.02)                                       # a signal the kernel gave to another thread reaches the noting handler a moment later; let it
        return bool(self._received) or (hasattr(signal, "sigpending") and bool(set(signal.sigpending()) & self._numbers))


@contextlib.contextmanager
def signals_blocked() -> Iterator[Held]:
    """Hold SIGINT, SIGTERM and SIGHUP back for the block, so that none is acted on until it ends. `create` holds this from before the order until the record is
    saved and the deadline is armed, so no signal can split an order from its deadline. The block gets a `Held`: `arrived()` says whether one came in already.

    Two layers, because either alone has a hole: the main thread's mask keeps the kernel from delivering to it, but a signal sent to the process can be taken by
    another thread, and Python then runs its handler in the main thread at once; so the handlers are also replaced by one that only notes the signal. When the
    block ends the old handlers come back first, the mask is lifted (a signal that stayed pending is raised now, by the old handler) and every distinct signal that
    was only noted is sent again to this process, so the old handlers raise them."""
    numbers = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    received: List[int] = []
    if not hasattr(signal, "pthread_sigmask") or threading.current_thread() is not threading.main_thread():
        yield Held(received, ())
        return

    def note(number: int, frame: object) -> None:
        received.append(number)
    handlers = {number: signal.getsignal(number) for number in numbers}
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set(numbers))
    try:
        for number in numbers:
            signal.signal(number, note)
        yield Held(received, numbers)
    finally:
        for number, handler in handlers.items():
            signal.signal(number, signal.SIG_DFL if handler is None else handler)
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        for number in dict.fromkeys(received):
            os.kill(os.getpid(), number)


SPAWN: Callable[[Sequence[str], Mapping[str, str]], int] = _spawn


BOOKKEEP_TIMEOUT_S = 60.0               # the child that closes the project's records may take this long, then it is killed: the deadline's outcome never waits longer


def _run_bookkeeping(argv: Sequence[str], env: Mapping[str, str]) -> int:
    """Run the bookkeeping child (it touches only the project, never the API or the key) and wait for it at most `BOOKKEEP_TIMEOUT_S`; a child that hangs on something
    in the project (a pipe in place of a file, a lock) is killed with everything it started. Its exit code is returned; nothing it does can fail the caller."""
    process = subprocess.Popen(list(argv), env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True, close_fds=True)
    try:
        return process.wait(timeout=BOOKKEEP_TIMEOUT_S)
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        process.wait()
        raise


BOOKKEEP: Callable[[Sequence[str], Mapping[str, str]], int] = _run_bookkeeping


def _push(tar_argv: Sequence[str], ssh_argv: Sequence[str], timeout: float, env: Mapping[str, str]) -> Tuple[int, str]:
    """`tar ... | ssh ...` with the allow-listed environment `env` (no `SCW_*`): the code of the failing end (0 when both ended well) and a short message."""
    with subprocess.Popen(list(tar_argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, env=dict(env)) as tar:
        try:
            sent = subprocess.run(list(ssh_argv), stdin=tar.stdout, capture_output=True, timeout=timeout, env=dict(env))
        except subprocess.TimeoutExpired:
            tar.kill()
            return 124, "the copy timed out"
        finally:
            if tar.stdout is not None:
                tar.stdout.close()
        tar_error = tar.stderr.read() if tar.stderr is not None else b""
        code = tar.wait()
    if code != 0:
        return code, "tar failed: %s" % plain_text(tar_error.decode("utf-8", "replace"), 200)
    if sent.returncode != 0:
        return sent.returncode, "the copy over ssh failed (exit %d)" % sent.returncode
    return 0, ""


PUSH: Callable[[Sequence[str], Sequence[str], float, Mapping[str, str]], Tuple[int, str]] = _push


def _licence_plan(lock: dict, environ: Mapping[str, str]) -> Tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = provision.install("android-sdk", lock, environ, provision.RUNNER, False)
    return code, out.getvalue()


LICENCE_PLAN: Callable[[dict, Mapping[str, str]], Tuple[int, str]] = _licence_plan


# ---------------------------------------------------------------- offers

@dataclass(frozen=True)
class Minimums:
    cpus: int = 6
    memory_gb: int = 32
    disks: Tuple[str, ...] = ("ssd", "nvme")


@dataclass(frozen=True)
class Offer:
    id: str
    name: str
    zone: str
    price_per_hour: float
    fee: float


def money(value: object) -> Optional[float]:
    """EUR of a Scaleway money object (`units` and `nanos`); None for anything else, so an offer in another currency is never picked."""
    if not isinstance(value, dict) or value.get("currency_code") != "EUR":
        return None
    units, nanos = value.get("units", 0), value.get("nanos", 0)
    if isinstance(units, bool) or isinstance(nanos, bool) or not isinstance(units, int) or not isinstance(nanos, int):
        return None
    if not 0 <= units <= MAX_UNITS or not 0 <= nanos <= 999_999_999:     # a price is not negative; nanos are the fraction of one unit
        return None
    return (units * 1_000_000_000 + nanos) / 1e9                         # an exact integer over a power of ten: one correctly rounded division


def _sum(items: object, key: str) -> Optional[int]:
    if not isinstance(items, list) or not items:
        return None
    total = 0
    for item in items:
        value = item.get(key) if isinstance(item, dict) else None
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        total += value
    return total


def _x86(raw: Mapping[str, Any]) -> bool:
    """The Android emulator in use is x86_64: an ARM or RISC-V offer is never a candidate."""
    words = [str(t).lower() for t in raw.get("tags") or [] if isinstance(t, str)]
    words += [str(c.get("name", "")).lower() for c in raw.get("cpus") or [] if isinstance(c, dict)]
    return not any(arch in word for word in words for arch in _ARCH_WORDS)


def pick_offer(offers: Sequence[Mapping[str, Any]], minimums: Minimums, *, os_by_zone: Optional[Mapping[str, str]] = None) -> Offer:
    """The cheapest `price_per_hour` among offers that are `enable`d, in stock (`low` or `available`), billed hourly, in EUR, x86, and
    have no GPU and meet `minimums` (cores summed over the CPUs, memory summed, every disk of a listed type). With `os_by_zone` an offer that lists that zone's
    OS among its `incompatible_os_ids` is left out. Ties go to the lower fee, then the zone order of `ZONES`, then the name.
    Stop 4 when none is left."""
    best: Optional[Tuple[Tuple[float, float, int, str], Offer]] = None
    for raw in offers:
        if not isinstance(raw, Mapping) or raw.get("enable") is not True or raw.get("stock") not in ("low", "available"):
            continue
        if raw.get("subscription_period", "hourly") != "hourly":
            continue
        zone, name, ident = raw.get("zone"), raw.get("name"), raw.get("id")
        if zone not in ZONES or not isinstance(name, str) or not isinstance(ident, str) or _ID_RE.fullmatch(ident) is None:
            continue
        price = money(raw.get("price_per_hour"))
        fee = money(raw.get("fee")) if "fee" in raw else 0.0
        if price is None or fee is None or price < 0 or fee < 0:
            continue
        cores, memory = _sum(raw.get("cpus"), "core_count"), _sum(raw.get("memories"), "capacity")
        disks = raw.get("disks")
        if cores is None or memory is None or cores < minimums.cpus or memory < minimums.memory_gb * 10 ** 9:
            continue
        wanted = tuple(d.lower() for d in minimums.disks)
        if not isinstance(disks, list) or not disks or not all(isinstance(d, dict) and str(d.get("type", "")).lower() in wanted for d in disks):
            continue
        if not _x86(raw) or raw.get("gpus"):                            # a GPU machine is never what an emulator needs
            continue
        if os_by_zone is not None and os_by_zone.get(zone) in (raw.get("incompatible_os_ids") or []):
            continue
        key = (price, fee, ZONES.index(zone), name)
        if best is None or key < best[0]:
            best = (key, Offer(ident, name, zone, price, fee))
    if best is None:
        raise Stop(4, "no offer in stock with at least %d cores, %d GB of memory and %s disks" % (
            minimums.cpus, minimums.memory_gb, "/".join(minimums.disks)))
    return best[1]


def min_term_eur(offer: Offer) -> float:
    """What the first started hour costs, paid in advance: `price_per_hour x 1 + fee`."""
    return offer.price_per_hour * 1 + offer.fee


def reserve_eur(offer: Offer, ttl_minutes: int, min_hours: int = 1) -> float:
    """What a lease can cost before its deadline deletes it: `ceil(ttl/60)` started hours (at least `min_hours`) at the hourly price, plus the fee."""
    return max(min_hours, math.ceil(ttl_minutes / 60)) * offer.price_per_hour + offer.fee


def tags_for(run_id: str, sep: str = ":") -> List[str]:
    """The tags of a machine: the plugin's and the run's. Whether Scaleway accepts a colon is UNVERIFIED (the live check decides);
    `sep="-"` is the fallback, and every reader accepts both."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return [TAG, "run%s%s" % (sep, run_id)]


def machine_name(run_id: str, rand: str) -> str:
    return "%s%s-%s" % (NAME_PREFIX, run_id, rand)


def run_of_tags(tags: object) -> Optional[str]:
    """The run id of a machine that carries the plugin's tag and a run tag, else None."""
    if not isinstance(tags, list) or TAG not in tags:
        return None
    for tag in tags:
        found = _RUN_TAG_RE.fullmatch(tag) if isinstance(tag, str) else None
        if found is not None:
            return found.group(1)
    return None


def run_of_name(name: object) -> Optional[str]:
    found = _NAME_RE.fullmatch(name) if isinstance(name, str) else None
    return found.group(1) if found is not None else None


def ours(kind: str, server: Mapping[str, Any]) -> Optional[str]:
    """The run id of a server that this plugin created, else None: tag and run tag for Elastic Metal, name for Apple silicon (no tags there)."""
    return run_of_tags(server.get("tags")) if kind == KIND_METAL else run_of_name(server.get("name"))


# ---------------------------------------------------------------- time

def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def parse_stamp(text: object) -> Optional[float]:
    found = _STAMP_RE.fullmatch(text) if isinstance(text, str) else None
    return float(calendar.timegm(time.strptime(found.group(1), "%Y-%m-%dT%H:%M:%S"))) if found is not None else None


# ---------------------------------------------------------------- state files

def leases_file(root: Path) -> Path:
    return paths.state_dir(root) / "leases.json"


def lease_dir(root: Path) -> Path:
    return paths.state_dir(root) / LEASE_FOLDER


def ensure_lease_dir(root: Path) -> Path:
    state_mod.init_state(root)
    folder = lease_dir(root)
    try:
        mode = os.lstat(str(folder)).st_mode
        if not stat.S_ISDIR(mode):
            raise Stop(5, "%s/%s is a symlink or not a folder" % (paths.STATE_DIR, LEASE_FOLDER))
    except FileNotFoundError:
        os.mkdir(str(folder), 0o700)
    os.chmod(str(folder), 0o700)
    return folder


def load_records(root: Path) -> List[dict]:
    try:
        data = read_json(leases_file(root), [])
    except ValueError:
        raise Stop(5, "leases.json is not valid JSON") from None
    if not isinstance(data, list) or not all(isinstance(e, dict) for e in data):
        raise Stop(5, "leases.json is malformed")
    return data


def save_record(root: Path, record: Mapping[str, Any]) -> None:
    ensure_lease_dir(root)
    with locked(leases_file(root)):
        rows = load_records(root)
        for index, row in enumerate(rows):
            if row.get("id") == record.get("id"):
                rows[index] = dict(record)
                break
        else:
            rows.append(dict(record))
        write_json_atomic(leases_file(root), rows)


def get_record(root: Path, lease_id: str, need_server: bool = False) -> dict:
    """The validated record of a lease. `need_server`: refuse (exit 4) one whose order had no clear answer and so has no server id yet."""
    if not isinstance(lease_id, str) or paths.ID_RE.fullmatch(lease_id) is None:
        raise Stop(2, "invalid lease id")
    for row in load_records(root):
        if row.get("id") == lease_id:
            return _checked(row, need_server)
    raise Stop(2, "no such lease: %s" % lease_id)


def _checked(rec: dict, need_server: bool = False) -> dict:
    """A record read from disk is untrusted: the fields that reach a path, an argv or a request are validated here. `server_id` may be None
    (an order that got no clear answer): the machine is then found by its exact `name`."""
    label = plain_text(rec.get("id"), 40)
    kind, zone = rec.get("kind"), rec.get("zone")
    if kind not in (KIND_METAL, KIND_APPLE) or zone not in (ZONES if kind == KIND_METAL else APPLE_ZONES):
        raise Stop(5, "lease %s has an unknown kind or zone" % label)
    sid, name = rec.get("server_id"), rec.get("name")
    if sid is not None and (not isinstance(sid, str) or _ID_RE.fullmatch(sid) is None):
        raise Stop(5, "lease %s has an invalid server id" % label)
    if name is not None and (not isinstance(name, str) or _NAME_RE.fullmatch(name) is None):
        raise Stop(5, "lease %s has an invalid name" % label)
    if sid is None and name is None:
        raise Stop(5, "lease %s has neither a server id nor a name" % label)
    if need_server and sid is None:
        raise Stop(4, "lease %s has no machine yet: its order got no clear answer, and its deletion deadline looks for the machine by name" % label)
    if rec.get("trusted_id") not in (None, True, False):
        raise Stop(5, "lease %s has an invalid trusted_id" % label)
    if not isinstance(rec.get("run_id"), str) or paths.RUN_ID_RE.fullmatch(rec["run_id"]) is None:
        raise Stop(5, "lease %s has an invalid run id" % label)
    return rec


_UNIT_SAFE_RE = re.compile(r"/[A-Za-z0-9._/+@=-]{1,400}", re.ASCII)      # a path a systemd `Environment=` can carry as it is (no blank, quote, `%` or `$`)


def state_base(environ: Mapping[str, str]) -> Path:
    """The folder of the user's own state, outside every project: `$XDG_STATE_HOME` when it is an absolute path (a relative one is ignored, as the standard says),
    else `$HOME/.local/state`. Resolved through links. Stop 4 when neither is usable: the key must never be written inside the project, where a Compose bind
    mount of the project or a `COPY . .` would hand it to the app under test."""
    given = environ.get("XDG_STATE_HOME", "")
    if given and os.path.isabs(given):
        base = given
    else:
        home = environ.get("HOME", "")
        if not home or not os.path.isabs(home) or not os.path.isdir(home):
            raise Stop(4, "refused: there is no place for the deadline's key file outside the project; set XDG_STATE_HOME to an absolute path "
                          "or make HOME a folder (the key must never be written inside the project)")
        base = os.path.join(home, ".local", "state")
    resolved = Path(os.path.realpath(base))
    if _UNIT_SAFE_RE.fullmatch(str(resolved)) is None:
        raise Stop(4, "refused: XDG_STATE_HOME (or HOME) resolves to a path with a blank, a quote or another character the deadline's unit cannot carry")
    return resolved


def _is_inside(folder: Path, project: Path) -> bool:
    """Whether `folder` is the project or below it, decided by file identity (`os.path.samefile`) on every existing level of `folder`, never by the text of
    the path: on a case-insensitive file system (macOS) the same folder has many spellings. A level that does not exist yet cannot be the project."""
    for level in (folder, *folder.parents):
        try:
            if os.path.samefile(str(level), str(project)):
                return True
        except OSError:
            continue
    return False


def secret_folder(root: Path, environ: Mapping[str, str]) -> Path:
    """Where this project's key files live: `<state home>/deep-qa/leases/<hash of the resolved project root>`. Stop 4 when that is inside the project."""
    project = Path(os.path.realpath(str(root)))
    folder = state_base(environ) / SECRET_FOLDER / hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:32]
    if _is_inside(folder, project):
        raise Stop(4, "refused: the state home is inside the project, and the deadline's key file would be in reach of the app under test "
                      "(a bind mount or a build context); point XDG_STATE_HOME outside the project")
    return folder


_HASH_RE = re.compile(r"[0-9a-f]{32}", re.ASCII)


def validated_key_file(given: str, lease_id: str, environ: Mapping[str, str]) -> Path:
    """The key file that a deadline was told to use (the path `create` wrote), after the checks that make it safe to read and to remove: an absolute path
    `<state home>/deep-qa/leases/<32 hex digits>/<lease id>.env`, whose folders are not links. Stop 2 for anything else, and nothing is touched. This is what lets
    a deadline run when the project is gone: it needs the state home and nothing in the project."""
    path = Path(given)
    if not path.is_absolute() or path.name != lease_id + ".env" or _HASH_RE.fullmatch(path.parent.name) is None:
        raise Stop(2, "the key file is not the lease's own: it must be <state home>/deep-qa/leases/<project hash>/<lease id>.env")
    wanted = state_base(environ) / SECRET_FOLDER / path.parent.name
    if os.path.realpath(str(path.parent)) != str(wanted) or os.path.realpath(str(path.parent.parent)) != str(wanted.parent):
        raise Stop(2, "the key file is not in the state home's folder for key files (or a folder on its way is a link)")
    return path


def ensure_secret_dir(root: Path, environ: Mapping[str, str]) -> Path:
    """`secret_folder`, created: every level of ours (`deep-qa`, `leases`, the project's hash) is a real folder, mode 0700 (Stop 5 for a link or a file)."""
    folder = secret_folder(root, environ)
    levels = [folder.parent.parent, folder.parent, folder]
    os.makedirs(str(levels[0].parent), mode=0o700, exist_ok=True)
    for level in levels:
        try:
            info = os.lstat(str(level))
        except FileNotFoundError:
            os.mkdir(str(level), 0o700)
            info = os.lstat(str(level))
        if not stat.S_ISDIR(info.st_mode):
            raise Stop(5, "%s is a link or not a folder: the deadline's key file is not kept there" % level.name)
        os.chmod(str(level), 0o700)
    return folder


def _env_path(root: Path, lease_id: str, environ: Mapping[str, str]) -> Path:
    return secret_folder(root, environ) / (lease_id + ".env")


def _hosts_path(root: Path, lease_id: str) -> Path:
    return lease_dir(root) / (lease_id + ".known_hosts")


def _write_private(path: Path, text: str) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(text)
    finally:
        if fd >= 0:
            os.close(fd)


_ENV_RULES = {
    "SCW_SECRET_KEY": _ENV_VALUE_RE, "SCW_DEFAULT_PROJECT_ID": _ENV_VALUE_RE,
    "DEEP_QA_LEASE": re.compile(r"[a-z0-9][a-z0-9-]{0,62}", re.ASCII),
    "DEEP_QA_LEASE_KIND": re.compile(r"elastic-metal|apple-silicon", re.ASCII),
    "DEEP_QA_LEASE_ZONE": re.compile(r"[a-z]{2}-[a-z]{3}-[0-9]", re.ASCII),
    "DEEP_QA_LEASE_RUN": re.compile(_RUN_ID, re.ASCII),
    "DEEP_QA_LEASE_NAME": _NAME_RE,
    "DEEP_QA_LEASE_SERVER": re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9._-]{0,99})?", re.ASCII),
    "DEEP_QA_LEASE_PRICE": re.compile(r"[0-9]{1,6}\.[0-9]{1,6}", re.ASCII),
    "DEEP_QA_LEASE_FEE": re.compile(r"[0-9]{1,6}\.[0-9]{1,6}", re.ASCII),
    "DEEP_QA_LEASE_CREATED": _STAMP_RE,
    "DEEP_QA_LEASE_DEADLINE": re.compile(r"(?:%s)?" % _STAMP_RE.pattern, re.ASCII),     # what the unproven net trusts instead of leases.json's deadline_at (empty: an older key file)
    "DEEP_QA_LEASE_HOURS": re.compile(r"[0-9]{1,3}", re.ASCII),
    "DEEP_QA_LEASE_TRUSTED": re.compile(r"[01]", re.ASCII),
    "DEEP_QA_LEASE_ROOT": re.compile(r"(?:[0-9a-f]{2}){0,1500}", re.ASCII),     # the project's root, hex of its UTF-8 path: where the bookkeeping child works (empty: nowhere)
}


def _root_hex(root: Path) -> str:
    raw = os.fsencode(str(root))
    return raw.hex() if len(raw) <= 1500 else ""


def _root_of(text: str) -> Optional[str]:
    """The project root a key file names, or None when there is none or it is not an absolute path."""
    try:
        path = os.fsdecode(bytes.fromhex(text))
    except ValueError:
        return None
    return path if path and os.path.isabs(path) and "\0" not in path else None


def write_env_file(root: Path, record: Mapping[str, Any], secret: str, project: str, environ: Mapping[str, str]) -> Path:
    """The deadline's environment, mode 0600 at a name derived from the lease id, in the user's state home and never in the project (replaced atomically, so it can be rewritten when the server id becomes
    known; removed by the delete path). It holds the key and the project id and also what the deadline needs to find the machine without `leases.json`:
    the lease id, kind, zone, run, name, server id (empty when unknown), price, fee, start and minimum hours."""
    values = {
        "SCW_SECRET_KEY": secret, "SCW_DEFAULT_PROJECT_ID": project, "DEEP_QA_LEASE": str(record["id"]), "DEEP_QA_LEASE_KIND": str(record["kind"]),
        "DEEP_QA_LEASE_ZONE": str(record["zone"]), "DEEP_QA_LEASE_RUN": str(record["run_id"]), "DEEP_QA_LEASE_NAME": str(record.get("name") or ""),
        "DEEP_QA_LEASE_SERVER": str(record.get("server_id") or ""), "DEEP_QA_LEASE_PRICE": "%.6f" % float(record.get("price_per_hour") or 0),
        "DEEP_QA_LEASE_FEE": "%.6f" % float(record.get("fee") or 0), "DEEP_QA_LEASE_CREATED": str(record.get("created_at")), "DEEP_QA_LEASE_DEADLINE": str(record.get("deadline_at") or ""),
        "DEEP_QA_LEASE_HOURS": str(int(record.get("min_hours") or 1)), "DEEP_QA_LEASE_TRUSTED": "1" if record.get("trusted_id") is True else "0",
        "DEEP_QA_LEASE_ROOT": _root_hex(root),
    }
    for name, value in values.items():
        if _ENV_RULES[name].fullmatch(value) is None:
            raise Stop(4, "the value of %s cannot be carried by an environment file" % name)
    folder = ensure_secret_dir(root, environ)
    path = folder / (str(record["id"]) + ".env")
    scratch = folder / (str(record["id"]) + ".env.new")
    _unlink(scratch)
    _unlink(folder / (str(record["id"]) + ".done"))             # a marker of an older lease with this id proves nothing about this one
    _unlink(folder / (str(record["id"]) + ".lost"))
    try:
        _write_private(scratch, "".join("%s=%s\n" % item for item in values.items()))
        os.replace(str(scratch), str(path))
    finally:
        _unlink(scratch)                                   # a crash between the write and the replace must not leave a file that holds the key
    return path


class KeyFileRefused(Stop):
    """The deadline's key file exists but is refused (not a plain file, or not mode 0600 and this user's): the deadline cannot run until a person fixes it."""


def read_env_file(path: Path) -> Dict[str, str]:
    """The known, well-formed lines of a deadline environment file. Stop 5 when it is not a plain file of this user with mode 0600 (it holds the key)."""
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise KeyFileRefused(5, "the deadline's environment file is not a plain file")
        if stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid():
            raise KeyFileRefused(5, "the deadline's environment file is not mode 0600 and owned by this user: it holds the key, so it is not read")
        text = os.read(fd, 8192).decode("utf-8", "replace")
    finally:
        os.close(fd)
    found: Dict[str, str] = {}
    for line in text.splitlines():
        name, _, value = line.partition("=")
        rule = _ENV_RULES.get(name)
        if rule is not None and rule.fullmatch(value):
            found[name] = value
    return found


def record_from_env(environ: Mapping[str, str], lease_id: str) -> Optional[dict]:
    """The lease record that a deadline's environment describes for `lease_id`, or None: what lets the deadline delete a machine when `leases.json` is gone or unreadable."""
    values = {name: environ.get(name, "") for name in _ENV_RULES if name.startswith("DEEP_QA_LEASE")}
    if values["DEEP_QA_LEASE"] != lease_id or any(_ENV_RULES[n].fullmatch(v) is None for n, v in values.items()):
        return None
    server = values["DEEP_QA_LEASE_SERVER"] or None
    return {"id": lease_id, "provider": PROVIDER, "kind": values["DEEP_QA_LEASE_KIND"], "zone": values["DEEP_QA_LEASE_ZONE"],
            "run_id": values["DEEP_QA_LEASE_RUN"], "server_id": server, "name": values["DEEP_QA_LEASE_NAME"],
            "price_per_hour": float(values["DEEP_QA_LEASE_PRICE"]), "fee": float(values["DEEP_QA_LEASE_FEE"]),
            "min_hours": int(values["DEEP_QA_LEASE_HOURS"]), "created_at": values["DEEP_QA_LEASE_CREATED"], "deleted_at": None,
            "deadline_at": values["DEEP_QA_LEASE_DEADLINE"] or None,
            "trusted_id": values["DEEP_QA_LEASE_TRUSTED"] == "1", "project_root": _root_of(values["DEEP_QA_LEASE_ROOT"]),
            "from_environment": True}


_FACTS = ("kind", "zone", "run_id", "server_id", "name")


def load_lease(root: Optional[Path], lease_id: str, environ: Mapping[str, str], key_file: Optional[Path],
               fallback: Optional[Mapping[str, Any]] = None) -> Tuple[dict, bool, bool, bool]:
    """What a delete works from: `(record, key_present, closed_in_record, vouched)`. The facts of the lease (kind, zone, run, name, server id) come from the key file in
    the state home first (or, when there is none, from the deadline's own environment, or from the facts a lost marker holds: what the key file said when the sleeper
    last read it), and only then from `leases.json`, which lives in the project where the app under test may write it: where the two disagree the vouched facts win,
    with a warning. `vouched` says that they came from the state home; facts that came from `leases.json` alone never clear a lost marker and never write a done
    marker. `closed_in_record` is only what `leases.json` says; a delete that still has its key file must not believe it. `root` is None (or a folder that is gone)
    when the project is gone: then only the state home speaks."""
    if paths.ID_RE.fullmatch(lease_id) is None:
        raise Stop(2, "invalid lease id")
    key_present = key_file is not None and os.path.lexists(str(key_file))
    facts: Optional[dict] = None
    if key_present:
        try:
            facts = record_from_env(read_env_file(key_file), lease_id)
        except Exception as exc:
            warn_line("the key file of %s cannot be used for the lease's facts (%s); leases.json is used, which the project could have changed: its facts clear no lost marker and write no done marker"
                      % (lease_id, getattr(exc, "message", type(exc).__name__)))
    else:
        facts = record_from_env(environ, lease_id)
        if facts is None and key_file is not None:
            facts = _lost_facts(key_file, lease_id)
    vouched = facts is not None
    stored: Optional[dict] = None
    stored_error: Optional[BaseException] = None
    if root is not None and Path(root).is_dir():
        try:
            stored = get_record(root, lease_id)
        except Exception as exc:                             # a damaged or unreadable leases.json is not a reason to stop
            stored_error = exc
    base = stored if stored is not None else (dict(fallback) if fallback is not None else None)
    if facts is not None and facts.get("from_lost_marker") and base is None:
        facts, vouched = None, False                         # a lost marker's facts carry no prices: with no record to take them from they cannot close anything
    if facts is None:
        if base is None:
            raise stored_error or Stop(2, "no such lease: the project is gone and no key file describes it")
        return _checked(dict(base)), key_present, bool(base.get("deleted_at")), False
    facts = _checked({k: v for k, v in facts.items() if k != "from_lost_marker"})
    merged = dict(base or {})
    differing = [name for name in _FACTS if base is not None and name in base and base.get(name) != facts.get(name)]
    if differing:
        warn_line("leases.json disagrees with the key file of %s about %s; the key file wins" % (lease_id, ", ".join(differing)))
    merged.update(facts)
    merged["deleted_at"] = base.get("deleted_at") if base is not None else None
    return merged, key_present, bool(merged["deleted_at"]), vouched


def _unlink(path: Path) -> None:
    try:
        os.unlink(str(path))
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------- the ledger

def log(root: Path, run_id: str, event: str, record: Mapping[str, Any], eur: float) -> None:
    """One `lease.created` or `lease.deleted` ledger entry through the guard, on the `android` surface, with `eur` and a detail with no secret."""
    if event not in ("lease.created", "lease.deleted"):
        raise ValueError("a lease event is lease.created or lease.deleted")
    detail = {k: record.get(k) for k in ("kind", "zone", "offer", "server_id", "deadline_at", "created_at", "deleted_at", "state")
              if record.get(k) is not None}
    detail["lease"] = record.get("id")
    argv = guard_argv("--root", str(root), "ledger", "append", "--run", run_id, "--event", event, "--surface", "android",
                      "--eur", "%.4f" % eur, "--detail", json.dumps(detail))
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=LEDGER_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Stop(5, "the guard did not write the ledger entry: %s" % type(exc).__name__)
    if done.returncode != 0:
        raise Stop(5, "the guard refused the ledger entry (exit %d): %s" % (done.returncode, plain_text(done.stderr.strip()[-200:], 200)))


def spent_eur(root: Path, run_id: str) -> float:
    """What this run's leases have cost or may still cost. Per lease the larger of two figures: the ledger's (the actual of its `lease.deleted` entry when
    there is one, else what its `lease.created` entry reserved) and the lease record's (`actual_eur` once deleted, else `estimated_eur`). So a ledger entry
    that failed to be written, or one that is wrong, never lowers what is counted."""
    run_dir = paths.run_dir(root, run_id)
    try:
        entries = ledger.read(run_dir / "ledger.jsonl")
    except (ValueError, OSError):
        raise Stop(5, "the run's ledger cannot be read") from None
    cost: Dict[str, float] = {}
    for entry in entries:
        if entry.get("event") not in ("lease.created", "lease.deleted"):
            continue
        eur = entry.get("eur")
        if isinstance(eur, bool) or not isinstance(eur, (int, float)) or not math.isfinite(eur):
            continue
        detail = entry.get("detail")
        key = detail.get("lease") if isinstance(detail, dict) and isinstance(detail.get("lease"), str) else "seq-%s" % entry.get("seq")
        if entry["event"] == "lease.created":
            cost.setdefault(key, float(eur))
        else:
            cost[key] = float(eur)
    for rec in load_records(root):
        figure = rec.get("actual_eur") if rec.get("deleted_at") else rec.get("estimated_eur")
        if rec.get("run_id") != run_id or not isinstance(rec.get("id"), str) or isinstance(figure, bool) \
                or not isinstance(figure, (int, float)) or not math.isfinite(figure) or figure < 0:
            continue
        cost[rec["id"]] = max(cost.get(rec["id"], 0.0), float(figure))
    return sum(cost.values())


# ---------------------------------------------------------------- credentials and the API

def need_credentials(environ: Mapping[str, str]) -> Tuple[scw_api.Client, str]:
    secret, project = environ.get("SCW_SECRET_KEY", ""), environ.get("SCW_DEFAULT_PROJECT_ID", "")
    if not secret or not project:
        raise Stop(4, "set SCW_SECRET_KEY and SCW_DEFAULT_PROJECT_ID (and SCW_ACCESS_KEY) for the separate Scaleway project")
    if _ENV_VALUE_RE.fullmatch(project) is None:
        raise Stop(4, "SCW_DEFAULT_PROJECT_ID holds characters a project id does not")
    try:
        return scw_api.Client(secret, opener=OPENER), project
    except ValueError as exc:
        raise Stop(4, str(exc))


def _api(call: Callable[[], dict]) -> dict:
    try:
        return call()
    except scw_api.ApiError as exc:
        raise Stop(4, "Scaleway: %s" % exc.message)


def list_offers(client: scw_api.Client, zones: Sequence[str]) -> Tuple[List[dict], List[str]]:
    """Every hourly offer of the zones, each with its `zone` set; and one message per zone that could not be read."""
    found: List[dict] = []
    errors: List[str] = []
    for zone in zones:
        try:
            page, seen = 1, 0
            while page <= 10:
                data = client.get("/baremetal/v1/zones/%s/offers" % zone, subscription_period="hourly", page=page, page_size=100)
                items = [o for o in data.get("offers", []) if isinstance(o, dict)]
                found.extend({**o, "zone": zone} for o in items)
                seen += len(items)
                total = data.get("total_count")
                if not items or not isinstance(total, int) or seen >= total:
                    break
                page += 1
        except scw_api.ApiError as exc:
            errors.append("%s: %s" % (zone, exc.message))
    return found, errors


def resolve_os(client: scw_api.Client, zone: str) -> Tuple[str, str]:
    """`(os id, login user)` of Ubuntu 24.04 in `zone`, from `GET /os`: the user is the OS record's own default, never a literal."""
    data = _api(lambda: client.get("/baremetal/v1/zones/%s/os" % zone, page_size=100))
    for item in data.get("os", []):
        if not isinstance(item, dict) or item.get("name") != "Ubuntu" or not str(item.get("version", "")).startswith("24.04"):
            continue
        if item.get("enabled") is not True or item.get("allowed") is not True or item.get("license_required"):
            continue
        user = (item.get("user") or {}).get("default_value") if isinstance(item.get("user"), dict) else None
        ident = item.get("id")
        if isinstance(ident, str) and _ID_RE.fullmatch(ident) and isinstance(user, str) and _USER_RE.fullmatch(user):
            return ident, user
    raise Stop(4, "Ubuntu 24.04 is not offered in %s" % zone)


def ssh_key_path(environ: Mapping[str, str]) -> str:
    value = environ.get(SSH_KEY_VAR, "")
    if not value or any(ord(c) < 32 or ord(c) == 127 for c in value) or value.startswith("-"):
        raise Stop(4, "set %s to the private key whose .pub is registered in the Scaleway project" % SSH_KEY_VAR)
    return value


def find_ssh_key(client: scw_api.Client, project: str, key: str) -> str:
    """The id of the project's SSH key whose public half equals `<key>.pub` (type and key; the comment is ignored), never a guessed name."""
    try:
        with open(key + ".pub", "r", encoding="utf-8") as handle:
            parts = handle.readline().split()
    except OSError:
        raise Stop(4, "cannot read %s.pub" % SSH_KEY_VAR) from None
    if len(parts) < 2:
        raise Stop(4, "%s.pub is not a public key" % SSH_KEY_VAR)
    data = _api(lambda: client.get("/iam/v1alpha1/ssh-keys", project_id=project, page_size=100))
    for item in data.get("ssh_keys", []):
        if not isinstance(item, dict) or item.get("disabled") or not isinstance(item.get("public_key"), str):
            continue
        if item["public_key"].split()[:2] == parts[:2] and isinstance(item.get("id"), str) and _ID_RE.fullmatch(item["id"]):
            return item["id"]
    raise Stop(4, "no SSH key of the Scaleway project matches %s.pub: register it first" % SSH_KEY_VAR)


# ---------------------------------------------------------------- one machine

def _server_path(kind: str, zone: str, server_id: Optional[str] = None) -> str:
    base = "/%s/zones/%%s/servers" % (scw_api.METAL if kind == KIND_METAL else scw_api.APPLE)
    if zone not in (ZONES if kind == KIND_METAL else APPLE_ZONES):
        raise ValueError("unknown zone")
    if server_id is None:
        return base % zone
    if not isinstance(server_id, str) or _ID_RE.fullmatch(server_id) is None:
        raise ValueError("invalid server id")
    return (base % zone) + "/" + server_id


def _ipv4(server: Mapping[str, Any]) -> Optional[str]:
    for item in server.get("ips") or []:
        if isinstance(item, dict) and item.get("version") in ("IPv4", "v4", "ipv4"):
            try:
                return str(ipaddress.IPv4Address(item.get("address")))
            except ValueError:
                continue
    return None


def wait_ready(client: scw_api.Client, rec: Mapping[str, Any], give_up_at: float) -> dict:
    """Poll until the machine is `ready`, its install `completed` and it has an IPv4 address; its failure states and the time limit end it."""
    start = CLOCK()
    while True:
        server = _api(lambda: client.get(_server_path(rec["kind"], rec["zone"], rec["server_id"])))
        status = server.get("status")
        install = server.get("install") if isinstance(server.get("install"), dict) else {}
        if status in BAD_STATES or install.get("status") == "error":
            raise Stop(4, "the machine did not come up (status %s, install %s)" % (plain_text(status, 30), plain_text(install.get("status"), 30)))
        if status == "ready" and install.get("status") == "completed" and _ipv4(server) is not None:
            return server
        if CLOCK() - start >= READY_TIMEOUT_S or CLOCK() >= give_up_at:
            raise Stop(4, "the machine was not ready in time (status %s, install %s)" % (plain_text(status, 30), plain_text(install.get("status"), 30)))
        SLEEP(POLL_S)


def _ssh_env(environ: Mapping[str, str]) -> Dict[str, str]:
    return {k: environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL") if k in environ}


def ssh_facts(rec: Mapping[str, Any], environ: Mapping[str, str], root: Path) -> Dict[str, str]:
    """What it takes to reach a lease's machine, as values and not as a command line: `address`, `user` (the login), `key` (the private key's path, `DEEP_QA_SSH_KEY`) and
    `known_hosts` (the lease's private file). Stop 5 for a record without a valid address or login, Stop 4 for no key. Every ssh command line of a lease, and the alias
    configuration of the traffic capture (`kvm.Host.alias_config`), is built from these."""
    ip, user = rec.get("ip"), rec.get("ssh_user")
    try:
        ip = str(ipaddress.IPv4Address(ip))
    except ValueError:
        raise Stop(5, "the lease has no valid address") from None
    if not isinstance(user, str) or _USER_RE.fullmatch(user) is None:
        raise Stop(5, "the lease has no valid login")
    return {"address": ip, "user": user, "key": ssh_key_path(environ), "known_hosts": str(_hosts_path(root, str(rec["id"])))}


def ssh_options(facts: Mapping[str, str], *, keepalive: int = 30, clear_forwards: bool = True) -> List[str]:
    """The ssh words that come before `--` for `facts`: no user configuration (`-F`), a private known-hosts file with `accept-new`, one key and no agent, the shared options of
    `sshopts` (`clear_forwards=False` is the tunnel's: it keeps the forwards it names itself) and the login."""
    return ["-F", os.devnull, "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "UserKnownHostsFile=%s" % facts["known_hosts"], "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
            "-o", "ServerAliveInterval=%d" % keepalive, "-o", "LogLevel=ERROR"] + sshopts.safe_options(forwards=not clear_forwards) + ["-i", facts["key"], "-l", facts["user"]]


def ssh_argv(rec: Mapping[str, Any], environ: Mapping[str, str], command: str, root: Path) -> List[str]:
    """`ssh` to the lease's machine (`ssh_facts`, `ssh_options`); the remote command is one string."""
    facts = ssh_facts(rec, environ, root)
    return ["ssh"] + ssh_options(facts) + ["--", facts["address"], command]


def wait_ssh(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], give_up_at: float) -> None:
    start, delay = CLOCK(), 10.0
    while True:
        code, _out, _err = RUNNER(ssh_argv(rec, environ, "true", root), env=_ssh_env(environ), cwd=None, timeout=60.0)
        if code == 0:
            return
        if CLOCK() - start >= SSH_TIMEOUT_S or CLOCK() >= give_up_at:
            raise Stop(4, "SSH never answered on the machine (last exit %d)" % code)
        SLEEP(delay)
        delay = min(delay * 2, 60.0)


# ---------------------------------------------------------------- the deadline

def _script() -> str:
    return str(Path(__file__).resolve())


def unit_name(lease_id: str) -> str:
    return "deepqa-lease-%s" % lease_id


def deadline_seconds(ttl_minutes: int) -> int:
    """How long after the order the machine is deleted at the latest: the `--ttl-minutes`, but at most `DEADLINE_MARGIN_S` before the end of the last
    hour that `reserve_eur` reserved, so the delete (which takes a few minutes) does not start a paid hour that was not reserved."""
    hours = math.ceil(ttl_minutes / 60)
    return max(60, min(ttl_minutes * 60, hours * 3600 - DEADLINE_MARGIN_S))


def _manager_env(environ: Mapping[str, str]) -> Dict[str, str]:
    return {k: environ[k] for k in ("PATH", "HOME", "LANG", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS") if k in environ}


def _lingering(environ: Mapping[str, str]) -> bool:
    """Whether this user's systemd manager keeps running after the last logout (`Linger=yes`): only then does a user timer survive a logout."""
    try:
        code, out, _err = RUNNER(["loginctl", "show-user", str(os.getuid()), "--property=Linger"], env=_manager_env(environ), cwd=None, timeout=15.0)
    except Exception:                                                  # a manager that cannot be asked is a manager that does not linger
        return False
    return code == 0 and out.strip() == "Linger=yes"


def _stop_stray_timer(lease_id: str, scope: Sequence[str], environ: Mapping[str, str]) -> None:
    """Stop the timer and service units of `lease_id` by their deterministic name, whether or not they exist: used when the manager failed after it may have
    created them. Best effort, it never raises. A stray that survives anyway is harmless: the delete command exits 0 for a lease that is already closed."""
    unit = unit_name(lease_id)
    try:
        RUNNER(["systemctl"] + list(scope) + ["stop", unit + ".timer", unit + ".service"], env=_manager_env(environ), cwd=None, timeout=30.0)
    except Exception:
        pass


def arm_deadline(root: Path, rec: Mapping[str, Any], env_file: Path, at: float, environ: Mapping[str, str]) -> str:
    """Arm the machine's deletion at epoch `at`. Where systemd runs: a transient system timer for root, or a transient user timer for a user who lingers, else
    a detached sleeper. The command line names no project. Returns `deadline_how` (`systemd-run:UNIT`, `systemd-run-user:UNIT` or `sleeper:PID`); Stop 4 when
    nothing could be armed (the caller deletes the machine then). The command line holds no key: the environment file does."""
    lease_id = str(rec["id"])
    base = str(state_base(environ))                                        # the unit and the sleeper do not inherit our environment: they are told where the state home is
    env = {**_manager_env(environ), "XDG_STATE_HOME": base}
    seconds = max(1, int(at - CLOCK()))
    command = [sys.executable, "-B", _script(), "delete", "--lease", lease_id, "--env-file", str(env_file)]      # no project: the deadline needs nothing in it
    if HAS_SYSTEMD():
        scopes = [("systemd-run", [])] if os.geteuid() == 0 else [("systemd-run-user", ["--user"])]      # a system timer would run as root in a user's folders: only root gets one
        for how, scope in scopes:
            if scope and not _lingering(environ):
                continue
            argv = ["systemd-run"] + scope + [
                "--quiet", "--collect", "--on-active=%ds" % seconds, "--timer-property=AccuracySec=1s", "--unit=%s" % unit_name(lease_id),
                "-p", "EnvironmentFile=-%s" % env_file, "-p", "Environment=XDG_STATE_HOME=%s" % base, "-p", "Restart=on-failure", "-p", "RestartSec=60"] + command
            try:
                code, _out, _err = RUNNER(argv, env=env, cwd=None, timeout=60.0)
            except BaseException as exc:                                   # the manager may have created the unit before it failed (a timeout, a cut connection)
                _stop_stray_timer(lease_id, scope, environ)                # so it is stopped by its name before anything else is armed: never two deadlines
                if not isinstance(exc, Exception):
                    raise
                code = 1                                                   # a manager that failed is a manager that did not arm: try the next way
            if code == 0:
                return "%s:%s" % (how, unit_name(lease_id))
    sleeper = [sys.executable, "-B", _script(), "deadline-sleeper", "--lease", lease_id,
               "--at", str(int(at)), "--env-file", str(env_file)]
    try:
        pid = SPAWN(sleeper, env)
    except Exception:
        raise Stop(4, "the deletion deadline could not be armed (no systemd timer, no sleeper)") from None
    return "sleeper:%d" % pid


def disarm_deadline(rec: Mapping[str, Any], environ: Mapping[str, str]) -> None:
    """Stop the deadline of a machine that is gone: the timer, or the sleeper (by PID, and only a process that is that lease's sleeper)."""
    how = str(rec.get("deadline_how") or "")
    lease_id = str(rec.get("id"))
    if how.startswith(("systemd-run:", "systemd-run-user:")):
        unit = unit_name(lease_id)
        # when the delete runs inside the timer's own service, stopping that service would stop this very process: only the timer is stopped
        units = [unit + ".timer"] + ([] if environ.get("INVOCATION_ID") else [unit + ".service"])
        scope = ["--user"] if how.startswith("systemd-run-user:") else []
        RUNNER(["systemctl"] + scope + ["stop"] + units, env=_manager_env(environ), cwd=None, timeout=30.0)
    elif how.startswith("sleeper:"):
        try:
            pid = int(how.split(":", 1)[1])
        except ValueError:
            return
        if pid <= 1 or pid == os.getpid() or pid == os.getppid():        # (the bookkeeping child must not stop the sleeper that is waiting for it)
            return
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as handle:
                words = handle.read().split(b"\0")
        except OSError:
            return
        if b"deadline-sleeper" in words and lease_id.encode("ascii", "replace") in words:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass


# ---------------------------------------------------------------- delete

def actual_eur(rec: Mapping[str, Any], now: float) -> float:
    created = parse_stamp(rec.get("created_at")) or now
    hours = max(int(rec.get("min_hours") or 1), math.ceil(max(0.0, now - created) / 3600.0) or 1)
    return hours * float(rec.get("price_per_hour") or 0) + float(rec.get("fee") or 0)


def _confirm_gone(client: scw_api.Client, kind: str, zone: str, server_id: str) -> bool:
    """After a DELETE: True once the machine is gone (404) or reports `deleting`; False when it still looks alive after the waits."""
    for _ in range(DELETE_POLLS):
        try:
            server = client.get(_server_path(kind, zone, server_id))
        except scw_api.ApiError as exc:
            if exc.status == 404:
                return True
            SLEEP(DELETE_POLL_S)
            continue
        if server.get("status") in ("deleting",):
            return True
        SLEEP(DELETE_POLL_S)
    return False


def _named(server: Mapping[str, Any], server_id: Optional[str], name: Optional[str], trusted: bool = False) -> bool:
    """A server that this lease's own record names: the id equals the record's `server_id` and the name equals the record's name exactly. `trusted`
    (set only when the answer to this command's own order came back with other tags and another name) accepts the id alone."""
    if not isinstance(server_id, str) or server.get("id") != server_id:
        return False
    return trusted or (bool(name) and server.get("name") == name)


def _remove_one(client: scw_api.Client, project: str, kind: str, zone: str, server_id: str, run_id: Optional[str],
                name: Optional[str], trusted: bool = False) -> Tuple[str, Optional[str]]:
    path = _server_path(kind, zone, server_id)
    try:
        server = client.get(path)
    except scw_api.ApiError as exc:
        if exc.status == 404:
            return "gone", None
        raise Stop(4, "cannot look at the machine before deleting it: %s" % exc.message)
    found = ours(kind, server)
    if found is None:
        if not _named(server, server_id, name, trusted):
            raise Stop(4, "refused: that server is not a machine of this plugin (its tag or name does not say so)")
    elif run_id is not None and found != run_id:
        raise Stop(4, "refused: that server belongs to another run")
    if server.get("project_id") != project:                       # an answer without a project id is refused too
        raise Stop(4, "refused: that server is not in the configured project")
    if kind == KIND_APPLE:
        until = parse_stamp(server.get("deletable_at"))
        if until is not None and until > CLOCK():
            try:
                client.patch(path, {"schedule_deletion": True})
            except scw_api.ApiError as exc:
                raise Stop(4, "cannot schedule the deletion: %s" % exc.message)
            return "scheduled", str(server.get("deletable_at"))
    try:
        client.delete(path)
    except scw_api.ApiError as exc:
        if exc.status == 404:
            return "gone", None
        raise Stop(4, "the machine could not be deleted: %s" % exc.message)
    if not _confirm_gone(client, kind, zone, server_id):
        raise Stop(4, "the machine was asked to go but still shows as alive")
    return "deleted", None


def _lookup_by_name(client: scw_api.Client, project: str, kind: str, zone: str, name: str, once: bool = False) -> List[str]:
    """The ids of the servers of the project in `zone` whose name is exactly `name` (an order whose answer was lost has no id to delete by). `once`: one
    attempt with a short timeout, for a caller that bounds the whole search by the clock."""
    query = {"project_id": project, "name": name, "page_size": 50}
    data = client.get_once(_server_path(kind, zone), timeout=RECOVER_GET_TIMEOUT_S, **query) if once else client.get(_server_path(kind, zone), **query)
    return [s["id"] for s in data.get("servers", []) if isinstance(s, dict) and s.get("name") == name and s.get("project_id") == project
            and isinstance(s.get("id"), str) and _ID_RE.fullmatch(s["id"]) is not None]


def remove_machine(client: scw_api.Client, project: str, kind: str, zone: str, server_id: Optional[str],
                   run_id: Optional[str], name: Optional[str] = None, trusted: bool = False) -> Tuple[str, Optional[str]]:
    """Delete one machine of this plugin. Returns `(state, deletable_at)`: `deleted`, `gone` (it was not there any more) or `scheduled`
    (an Apple machine inside its minimum lease: deletion is scheduled and the machine still exists). A server is the plugin's own when it carries the
    tag and a run id (Elastic Metal) or the `deepqa-<run>-` name (Apple silicon), or when its id and its exact name are the lease record's (`name`).
    Stop 4 for any other server, for another project or run, for an answer with no project id, and for a delete that failed. With no `server_id`
    the machine is looked for by its exact `name` (an order whose answer was lost)."""
    if server_id is None:
        if not name:
            raise Stop(4, "refused: neither a server id nor a name to look for")
        try:
            ids = _lookup_by_name(client, project, kind, zone, name)
        except scw_api.ApiError as exc:
            raise Stop(4, "cannot look for the machine by its name: %s" % exc.message)
        result: Tuple[str, Optional[str]] = ("gone", None)
        for ident in ids:
            result = _remove_one(client, project, kind, zone, ident, run_id, name, trusted)
        return result
    return _remove_one(client, project, kind, zone, server_id, run_id, name, trusted)


def _has_root(root: Optional[Path]) -> bool:
    return root is not None and Path(root).is_dir()


def _delete_lock_path(key_file: Optional[Path], lease_id: str) -> Optional[Path]:
    """The lock that keeps two deletes of one lease apart: beside the key file, in the state home, never in the project (a project can hold a lock forever)."""
    if key_file is None or not key_file.parent.is_dir():
        return None
    return key_file.parent / (lease_id + ".delete")


def _bookkeeping_env(environ: Mapping[str, str]) -> Dict[str, str]:
    env = {**_manager_env(environ), "XDG_STATE_HOME": str(state_base(environ))}
    if environ.get("INVOCATION_ID"):
        env["INVOCATION_ID"] = environ["INVOCATION_ID"]                     # so the child does not stop the service it belongs to
    return env


def _bookkeep(current: Mapping[str, Any], state: str, now: float, deletable_at: Optional[str], environ: Mapping[str, str]) -> None:
    """After the machine is gone, ask a child process with a time limit to do the project's side of it (the record, the ledger entry, the known-hosts file, the timer).
    Best effort and out of the deadline's way: whatever happens to the child, the caller's outcome is the one it already has. Only the child is told the project."""
    project = current.get("project_root")
    if not isinstance(project, str) or not os.path.isabs(project):
        return
    argv = [sys.executable, "-B", _script(), "--root", project, "bookkeep", "--lease", str(current["id"]), "--state", state, "--at", iso(now),
            "--actual-eur", "%.4f" % actual_eur(current, now)]
    if deletable_at:
        argv += ["--deletable-at", deletable_at]
    try:
        BOOKKEEP(argv, _bookkeeping_env(environ))
    except BaseException as exc:
        if not isinstance(exc, Exception):
            raise
        warn_line("the project's records of %s were not updated (%s); `lease.py sweep` closes them" % (current["id"], type(exc).__name__))


def delete_lease(root: Optional[Path], rec: dict, environ: Mapping[str, str], client: Optional[scw_api.Client] = None,
                 project: Optional[str] = None, key_file: Optional[Path] = None) -> str:
    """The delete path: remove the machine, close the record, write `lease.deleted` with the actual cost, remove the key file and the known-hosts file, stop the
    deadline. Idempotent: a closed record with no key file left and no lost marker returns `deleted` at once (with a lost marker and no facts of its own, a
    closed record is only the project's word: Stop 4, unless a valid done marker's server id answers 404). A key file that still exists, or a lost marker that holds
    facts, means the delete did not finish, so a closed record does not end it: the API is asked about the vouched facts, and a 404 confirms. Stop 4 when the machine
    is still there. Facts that came from `leases.json` alone delete what they name but write no done marker and clear no lost marker.

    Three phases, so that the project can never hold the state home's lock: (1) read everything from the project, and the key file, with no lock; (2) under the
    lock in the state home, and only there: delete the machine, then leave the marker and remove the key file (the lock is never held while a project file is
    opened); (3) after the lock is released, write the project (the record, the ledger entry, the timer, the known-hosts file).

    With a `root` (a command run in the project) the facts come from the state home first (the key file, else the lost marker's facts) and `leases.json` fills in the rest. With no `root` (the timer and the
    sleeper) nothing in the project is opened before the machine is deleted: the facts are the key file's, and the project's records are closed afterwards by a
    child process with a time limit (`_bookkeep`) that cannot change the outcome."""
    lease_id = str(rec["id"])
    if key_file is None and _has_root(root):
        try:
            key_file = _env_path(root, lease_id, environ)
        except Exception:
            key_file = None
    has_root = _has_root(root)
    current, key_present, closed, vouched = load_lease(root if has_root else None, lease_id, environ, key_file, fallback=rec)          # phase 1
    if closed and not key_present and not vouched:
        _settle_lost(key_file, current, environ, client, project)
        _cleanup_files(root, current, environ, key_file)
        return "deleted"
    if client is None or project is None:
        client, project = need_credentials(environ)
    guard = contextlib.ExitStack()
    lock_path = _delete_lock_path(key_file, lease_id)
    if lock_path is not None:
        try:
            guard.enter_context(locked(lock_path, timeout_s=DELETE_POLL_S * DELETE_POLLS + 120))
        except LockTimeout:
            raise                                           # another delete of this lease holds the lock: it is the one working, this one is tried again later
        except Exception as exc:                            # a lock that cannot be made must not stop the delete: DELETE is idempotent
            warn_line("the delete of %s runs without its lock (%s)" % (lease_id, getattr(exc, "message", type(exc).__name__)))
    with guard:                                             # phase 2: the machine, and the state home's files; no project file is opened in here
        finished = None
        if key_present and key_file is not None and not os.path.lexists(str(key_file)):
            finished = _read_marker(key_file, lease_id)     # another delete finished while this one waited for the lock: believed only on a valid marker
        if finished is not None:
            result, deletable_at, now = finished["state"], None, CLOCK()
        else:
            result, deletable_at = remove_machine(client, project, current["kind"], current["zone"], current.get("server_id"), current["run_id"],
                                                  current.get("name"), current.get("trusted_id") is True)
            now = CLOCK()
            if result != "scheduled" and key_file is not None:
                _cleanup_files(None, current, environ, key_file, outcome=result, now=now, vouched=vouched)
    if not has_root:                                        # phase 3 for the deadline: the project's side is a child's, after the fact
        _bookkeep(current, result, now, deletable_at, environ)
        return result
    if result == "scheduled":
        current["deletion_scheduled_at"] = iso(now)
        current["deletable_at"] = deletable_at
        _try_save(root, current)
        return "scheduled"
    if finished is not None:                                # the rival's delete finished: if its records are already closed there is nothing to write twice
        try:
            if get_record(root, lease_id).get("deleted_at"):
                _cleanup_files(root, current, environ, key_file)
                return "deleted"
        except Exception:
            pass
    if closed and result == "gone":                         # an honest closed record whose cleanup did not finish: the 404 confirms it, nothing is rewritten
        _cleanup_files(root, current, environ, key_file)
        return "deleted"
    current["deleted_at"] = iso(now)                        # (a record that said closed while the machine was alive is closed now, and the money is counted)
    current["state"] = result
    current["actual_eur"] = round(actual_eur(current, now), 4)
    _try_save(root, current)
    try:
        log(root, current["run_id"], "lease.deleted", current, current["actual_eur"])
    except Exception as exc:
        warn_line("the machine is deleted, but the ledger entry was not written: %s" % getattr(exc, "message", type(exc).__name__))
    try:
        disarm_deadline(current, environ)
    except Exception as exc:                                # the machine is gone: a deadline that cannot be stopped now finds a closed lease and ends
        warn_line("the machine is deleted, but its deadline could not be stopped (%s); it finds the lease closed and ends" % type(exc).__name__)
    _cleanup_files(root, current, environ, key_file)
    return result


def _try_save(root: Optional[Path], record: Mapping[str, Any]) -> None:
    """Close or update a record after the machine is dealt with: a state file that cannot be written is said, never a reason to leave the work half done."""
    if not _has_root(root):
        return                      # the project is gone: there is no record to keep
    try:
        save_record(root, record)
    except Exception as exc:        # a Stop, an OSError, a lock that timed out (LockTimeout is a RuntimeError)
        warn_line("leases.json could not be updated for %s: %s" % (record.get("id"), getattr(exc, "message", type(exc).__name__)))


def _marker_path(key_file: Path, lease_id: str) -> Path:
    return key_file.with_name(lease_id + ".done")


MARKER_STATES = ("deleted", "gone")


def _lost_path(key_file: Path, lease_id: str) -> Path:
    return key_file.with_name(lease_id + ".lost")


def _write_marker(key_file: Path, lease_id: str, outcome: str, now: float, server_id: str = "", kind: str = "", zone: str = "") -> None:
    """Leave the proof that this lease's delete finished: a small private file beside the key file (lease, outcome, time, the server id that was deleted and its kind and
    zone, so that a later settle asks about exactly that machine and not about what a record says).
    A deadline that comes back to find its key file gone can tell a finished lease from a lost key file by it, but only by a valid one (see `_read_marker`)."""
    path = _marker_path(key_file, lease_id)
    _unlink(path)
    _write_private(path, json.dumps({"lease": lease_id, "state": outcome, "at": iso(now), "server_id": server_id, "kind": kind, "zone": zone}) + "\n")


def _leave_lost(key_file: Path, lease_id: str, reason: str, facts: Optional[Mapping[str, Any]] = None) -> None:
    """A deadline that ends without having deleted the machine says so where a person looks: a private `<id>.lost` file in the state home's folder (lease, reason,
    time, and the facts the key file vouched when the sleeper last read it: kind, zone, run, name, server id). `sweep` and `doctor` report it loudly and
    `prune_finished` never removes it. It goes only with a completed delete, or a 404 for exactly those facts; a marker with no facts goes only with
    `lease.py forget`. Written through a temporary file and `os.replace`, so a marker that is already there is never lost to a write that fails. Best effort."""
    path = _lost_path(key_file, lease_id)
    scratch = key_file.with_name(lease_id + ".lost.new")
    try:
        folder = key_file.parent
        if not folder.is_dir():
            os.makedirs(str(folder), mode=0o700, exist_ok=True)
        body: Dict[str, Any] = {"lease": lease_id, "reason": reason, "at": iso(CLOCK())}
        if facts:
            body["facts"] = {name: facts.get(name) for name in _LOST_FACTS}
        _unlink(scratch)
        _write_private(scratch, json.dumps(body) + "\n")
        os.replace(str(scratch), str(path))
    except Exception as exc:
        warn_line("the lost marker of %s could not be written (%s)" % (lease_id, type(exc).__name__))
    finally:
        try:
            _unlink(scratch)
        except Exception:
            pass


_LOST_FACTS = ("kind", "zone", "run_id", "server_id", "name", "trusted_id")


def _vouched(env_file: Path, lease_id: str) -> Optional[dict]:
    """What the key file says about the machine right now (kind, zone, run, name, server id), or None when it cannot be read (gone, refused, damaged)."""
    try:
        facts = record_from_env(read_env_file(env_file), lease_id)
    except Exception:
        return None
    return None if facts is None else {name: facts.get(name) for name in _LOST_FACTS}


def _read_private_json(path: Path) -> Optional[dict]:
    """A small JSON object from a regular file of mode 0600 that is opened without following a link or waiting for a pipe, or None."""
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            return None
        data = json.loads(os.read(fd, 4096).decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    return data if isinstance(data, dict) else None


def _lost_facts(key_file: Path, lease_id: str) -> Optional[dict]:
    """The facts a lost marker holds (what the key file said when the sleeper last read it), or None when it holds none or they do not hold together. They stand in
    for a key file that is gone: they are the state home's word, not the project's."""
    data = _read_private_json(_lost_path(key_file, lease_id))
    facts = data.get("facts") if data is not None and data.get("lease") == lease_id else None
    if not isinstance(facts, dict):
        return None
    try:
        checked = _checked({"id": lease_id, **{name: facts.get(name) for name in _LOST_FACTS}})
    except Stop:
        return None
    return {**{name: checked.get(name) for name in _LOST_FACTS}, "id": lease_id, "provider": PROVIDER, "from_lost_marker": True}


def _read_marker(key_file: Path, lease_id: str) -> Optional[dict]:
    """The marker of a finished lease, or None. It counts only when it is a regular file of mode 0600 (opened without following a link or waiting for a pipe)
    that holds JSON with this lease's id, a known outcome, a time and the server id: anything else (an empty or broken file, another lease's, a link, a pipe,
    loose modes) is no proof."""
    data = _read_private_json(_marker_path(key_file, lease_id))
    if data is None or data.get("lease") != lease_id or data.get("state") not in MARKER_STATES \
            or parse_stamp(data.get("at")) is None or not isinstance(data.get("server_id"), str):
        return None
    return data


LOST_MARKER_STAYS = "a deadline could not run for lease %s and nothing proves its machine is gone: check the Scaleway console"


def _settle_lost(key_file: Optional[Path], current: Mapping[str, Any], environ: Mapping[str, str], client: Optional[scw_api.Client] = None,
                 project: Optional[str] = None) -> None:
    """A lease that `leases.json` calls closed, with no key file left, may still have a lost marker (its deadline could not run), and a marker with no facts of
    its own to aim a delete at. The record is the project's word and proves nothing, so the marker goes only when the API answers 404 for the server id of a valid
    done marker, asked in that marker's kind and zone (never the record's). Stop 4 when it stays: nothing is said to be deleted and nothing is erased; a person who
    has checked the console clears it with `lease.py forget`."""
    lease_id = str(current.get("id"))
    if key_file is None or not os.path.lexists(str(_lost_path(key_file, lease_id))):
        return
    marker = _read_marker(key_file, lease_id)
    server_id = marker.get("server_id") if marker is not None else None
    if server_id and marker.get("kind") and marker.get("zone"):
        try:
            if client is None or project is None:
                client, project = need_credentials(environ)
            client.get(_server_path(str(marker["kind"]), str(marker["zone"]), server_id))
        except scw_api.ApiError as exc:
            if exc.status == 404:
                _unlink(_lost_path(key_file, lease_id))
                return
        except Exception:
            pass                                             # no keys, an answer that is no answer: that proves nothing either
    raise Stop(4, LOST_MARKER_STAYS % lease_id)


def _cleanup_files(root: Optional[Path], rec: Mapping[str, Any], environ: Mapping[str, str], key_file: Optional[Path] = None,
                   outcome: Optional[str] = None, now: float = 0.0, vouched: bool = True) -> None:
    """Remove the key file (the path that was checked, or the one recomputed from the project root and the lease id: never a path read from a record), its
    scratch copy and, with a project, the known-hosts file; then the project's folder in the state home when it is empty (a marker or a lock file keeps it).
    With an `outcome` (a delete that completed, on facts the state home vouched for: `vouched`) the done marker is left first and the lost marker goes too; without
    one, or when the facts came from `leases.json` alone, no done marker is written and the lost marker stays whatever the project says (`_settle_lost` removes it
    on a 404 for a server id a done marker vouches for; `lease.py forget` is the person's way). The lock file is never removed here (it may be held): the next `create` or
    `sweep` removes stale ones."""
    lease_id = str(rec.get("id"))
    if paths.ID_RE.fullmatch(lease_id) is None:
        return
    wanted: List[Path] = []
    if key_file is None and _has_root(root):
        try:
            key_file = _env_path(root, lease_id, environ)
        except Exception as exc:
            warn_line("the key file of %s could not be located for removal (%s)" % (lease_id, getattr(exc, "message", type(exc).__name__)))
    proven = outcome is not None and vouched
    if outcome is not None and not vouched and key_file is not None and os.path.lexists(str(_lost_path(key_file, lease_id))):
        warn_line("the facts of this delete came from leases.json alone: no done marker was written and the lost marker of %s stays; "
                  "check the Scaleway console, then `lease.py forget --lease %s --yes`" % (lease_id, lease_id))
    if key_file is not None:
        if proven and key_file.parent.is_dir():
            try:
                _write_marker(key_file, lease_id, outcome, now, str(rec.get("server_id") or ""), str(rec.get("kind") or ""), str(rec.get("zone") or ""))
            except Exception as exc:
                warn_line("the marker that %s is finished could not be written (%s)" % (lease_id, getattr(exc, "message", type(exc).__name__)))
        wanted += [key_file, key_file.with_name(lease_id + ".env.new")]
    if _has_root(root):
        wanted.append(_hosts_path(root, lease_id))
    if key_file is not None and proven:
        wanted.append(_lost_path(key_file, lease_id))        # only a completed delete on vouched facts removes it: never a closed record, whoever wrote it
    for path in wanted:                                      # a file that stays is said; the others are still removed and the delete that worked still counts
        try:
            _unlink(path)
        except Exception as exc:
            warn_line("%s could not be removed (%s)" % (path.name, type(exc).__name__))
    if key_file is not None:
        try:
            os.rmdir(str(key_file.parent))                   # the last file of the project is gone: its empty folder goes too (a folder that is not empty stays)
        except OSError:
            pass


MARKER_MAX_AGE_S = 7 * 86400


def prune_finished(root: Path, environ: Mapping[str, str]) -> None:
    """Age out what finished deletes leave in this project's folder of the state home: markers older than seven days, and lock files that no key file needs and
    nobody holds; then the folder itself when it is empty. Best effort, never an error: `create` and `sweep` call it."""
    try:
        folder = secret_folder(root, environ)
        entries = list(os.scandir(str(folder)))
    except Exception:
        return
    now, real_now = CLOCK(), time.time()
    for entry in entries:
        name = entry.name
        try:
            if name.endswith(".done"):
                marker = _read_marker(folder / name, name[:-5]) or {}
                stamp = parse_stamp(marker.get("at"))
                age = (now - stamp) if stamp is not None else (real_now - entry.stat(follow_symlinks=False).st_mtime)
                if age > MARKER_MAX_AGE_S:
                    _unlink(folder / name)
            elif name.endswith(".delete.lock") and not os.path.lexists(str(folder / (name[:-12] + ".env"))):
                fd = os.open(str(folder / name), os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
                try:
                    if _nobody_holds(fd):
                        _unlink(folder / name)
                finally:
                    os.close(fd)
        except Exception:
            continue
    try:
        os.rmdir(str(folder))
    except OSError:
        pass


def _nobody_holds(fd: int) -> bool:
    """Whether nobody holds the lock behind `fd` (it is taken, and goes with the descriptor)."""
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except (ImportError, OSError):
        return False


def warn_line(text: str) -> None:
    cmdkit.warn(text)


def delete_or_shout(root: Path, rec: dict, environ: Mapping[str, str], client: scw_api.Client, project: str) -> bool:
    """The delete path of a failed create or prepare: it never raises. True when the machine is deleted; otherwise it says loudly that the machine
    may still be running (the deadline stays armed) and returns False. Anything that can go wrong is caught, not a list of what has been seen: an
    `Exception` of any type, and a `BaseException` too (a signal that lands inside the delete); that one is said and then raised again."""
    interrupted: Optional[BaseException] = None
    try:
        delete_lease(root, rec, environ, client, project)
        return True
    except Stop as exc:
        reason = exc.message
    except BaseException as exc:
        reason = "the delete path failed with %s" % type(exc).__name__
        if not isinstance(exc, Exception):
            interrupted = exc
    armed = ("its deletion deadline stays armed (%s)" % rec["deadline_how"]) if rec.get("deadline_how") else "NO deletion deadline is armed for it"
    warn_line("THE MACHINE MAY STILL BE RUNNING (lease %s, server %s): %s; %s; check the Scaleway console" % (rec.get("id"), rec.get("server_id"), reason, armed))
    if interrupted is not None:
        raise interrupted
    return False


def _failure(exc: "Stop", deleted: bool) -> "Stop":
    return Stop(exc.code, "%s; %s" % (exc.message, "the machine was deleted" if deleted else "the machine could NOT be deleted: see the warning above"))


# ---------------------------------------------------------------- create

def _plan_text(offer: Offer, ttl: int, deadline_s: int, budget: float, already: float, licence_text: str) -> str:
    reserve = reserve_eur(offer, ttl)
    lines = [
        "offer: %s in %s, EUR %.3f per hour plus EUR %.3f fee" % (offer.name, offer.zone, offer.price_per_hour, offer.fee),
        "minimum term (one started hour, paid in advance): EUR %.3f" % min_term_eur(offer),
        "reserved for this lease: EUR %.3f (%d minutes is %d started hours); budget EUR %.2f, already used or reserved in this run EUR %.3f"
        % (reserve, ttl, math.ceil(ttl / 60), budget, already),
        "the machine is billed per started hour while it exists, even powered off; it is deleted right after the tests, and by a deadline in %d minutes at the latest"
        % (deadline_s // 60),
    ]
    return "\n".join(lines) + "\n" + licence_text.rstrip("\n") + "\n"


def cmd_create(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    scope = cmdkit.need_scope(root)
    client, project = need_credentials(environ)
    key = ssh_key_path(environ)
    ttl = args.ttl_minutes
    if not TTL_RANGE[0] <= ttl <= TTL_RANGE[1]:
        raise Stop(2, "--ttl-minutes is between %d and %d" % TTL_RANGE)
    if args.zone is not None and args.zone not in ZONES:
        raise Stop(2, "--zone is one of %s" % ", ".join(ZONES))
    zones = (args.zone,) if args.zone else ZONES
    try:
        lock = load_lock()
    except LockError as exc:
        raise Stop(5, "tools.lock.json: %s" % exc)
    secret_folder(root, environ)                                      # refused at once when there is no place for the key outside the project
    code, plan = LICENCE_PLAN(lock, environ)
    found = _SHA_LINE_RE.search(plan)
    expected = (lock.get("tools", {}).get("android-sdk") or {}).get("licence_sha256")
    if code != 3 or found is None or found.group(1) != expected:
        raise Stop(5, "the Android SDK licence plan could not be read from provision.py, so it cannot be shown")
    licence_sha = found.group(1)

    offers, problems = list_offers(client, zones)
    if not offers:
        raise Stop(4, "no offers could be read%s" % ("; " + "; ".join(problems[:2]) if problems else ""))
    os_by_zone: Dict[str, Tuple[str, str]] = {}
    for zone in sorted({o["zone"] for o in offers}):
        try:
            os_by_zone[zone] = resolve_os(client, zone)
        except Stop:
            continue
    offers = [o for o in offers if o["zone"] in os_by_zone]           # a zone that does not offer the OS is not a candidate
    if not os_by_zone:
        raise Stop(4, "Ubuntu 24.04 is not offered in any zone that has offers")
    offer = pick_offer(offers, Minimums(), os_by_zone={z: v[0] for z, v in os_by_zone.items()})
    os_id, user = os_by_zone[offer.zone]
    reserve = reserve_eur(offer, ttl)
    deadline_s = deadline_seconds(ttl)
    budget = float(scope.lease_budget_eur)
    already = spent_eur(root, args.run)
    sys.stdout.write(_plan_text(offer, ttl, deadline_s, budget, already, plan))
    if reserve + already > budget + 1e-9:
        raise Stop(4, "refused: this lease would reserve EUR %.3f and the run has used EUR %.3f, over lease_budget_eur %.2f in scope.yml "
                      "(a budget of 0 refuses every create)" % (reserve, already, budget))
    if not args.yes:
        sys.stdout.write("not created: run again with --yes once the human has agreed to this price and to the Android SDK terms\n")
        return 3

    ensure_secret_dir(root, environ)                                  # the key's place outside the project, made before anything is ordered
    prune_finished(root, environ)                                     # and what finished deletes left there more than a week ago goes
    ssh_key_id = find_ssh_key(client, project, key)
    ensure_lease_dir(root)
    rand = RANDOM(4).hex()
    lease_id = "lease-%s" % rand
    name = machine_name(args.run, rand[:6])
    now = CLOCK()
    at = now + deadline_s
    record: Dict[str, Any] = {
        "id": lease_id, "provider": PROVIDER, "kind": KIND_METAL, "surface": args.surface, "zone": offer.zone, "run_id": args.run,
        "server_id": None, "name": name, "ip": None, "ssh_user": user, "offer": offer.name, "price_per_hour": offer.price_per_hour,
        "fee": offer.fee, "min_hours": 1, "ttl_minutes": ttl, "estimated_eur": round(reserve, 4), "created_at": iso(now),
        "deadline_at": iso(at), "deadline_how": None, "deleted_at": None, "licence_plan_shown": True,
        "licence_sha256": licence_sha, "known_hosts": str(_hosts_path(root, lease_id)),
    }
    body = {"offer_id": offer.id, "project_id": project, "name": name, "description": "deep-qa lease %s" % lease_id,
            "tags": tags_for(args.run), "protected": False,
            "install": {"os_id": os_id, "hostname": name, "ssh_key_ids": [ssh_key_id]}}
    # ---- the critical section: nothing here may be split by a signal, and nothing here waits or retries.
    # It runs from before the order until the record is saved and a deadline is armed (by the machine's id when the order answered, else by its name).
    # Only after a deadline exists may anything else that can fail or wait run: the tag check, the look for a lost machine, a delete, the waits.
    answer: Optional[dict] = None
    sid: Optional[str] = None
    mismatch = False
    cause = ""                      # why the order has no usable answer ("" when it has one)
    interrupted: Optional[BaseException] = None
    arm_error: Optional[Stop] = None
    deleted_unarmed = False         # the machine had to be deleted at once because no deadline could be armed for it
    cancelled = False               # a signal came in before the order was sent: nothing was ordered
    try:
        with locked(lease_dir(root) / "budget"):                            # taken before the signals are held, and kept until the section ends
            with signals_blocked() as held:
                if reserve + spent_eur(root, args.run) > budget + 1e-9:     # another create of this run ran while we asked
                    raise Stop(4, "refused: the run's budget was used up by another lease")
                if held.arrived():
                    cancelled = True                                        # right before the order: a signal was noted, so the order is not sent at all
                else:
                    try:
                        answer = client.post(_server_path(KIND_METAL, offer.zone), body)
                    except scw_api.ApiError as exc:
                        if exc.definite:
                            raise Stop(4, "Scaleway refused the order: %s" % exc.message)
                        cause = exc.message
                    except BaseException as exc:                             # not an API error: the order may have gone out; arm first, then say so
                        cause = "the order was interrupted (%s)" % type(exc).__name__
                        if not isinstance(exc, Exception):
                            interrupted = exc
                    # From here on the machine may exist: everything up to the end of the arm is one try, whatever it raises (a Stop, any Exception, a
                    # BaseException), so that nothing between the order's answer and the deadline can end the section with a machine and neither a delete nor a deadline.
                    found = answer.get("id") if isinstance(answer, dict) else None
                    sid = found if isinstance(found, str) and _ID_RE.fullmatch(found) is not None else None
                    record["server_id"] = sid
                    try:
                        if answer is not None and sid is None:
                            cause = "the order was answered without a server id"
                        if sid is not None and answer is not None:
                            try:
                                mismatch = ours(KIND_METAL, answer) != args.run and answer.get("name") != name
                            except Exception:
                                mismatch = True                              # an answer that cannot be read is not known to be ours: it is deleted after the arm
                            if mismatch:
                                record["trusted_id"] = True                  # we ordered this id: the deadline and `delete` may remove it although its tags are wrong
                        _arm_and_save(root, record, environ, project, at)
                    except Stop as exc:
                        arm_error = exc
                    except BaseException as exc:                             # a lock that timed out, a manager that failed, a signal, anything: no deadline is armed
                        arm_error = Stop(5, "the lease could not be recorded or its deadline armed (%s)" % type(exc).__name__)
                        if not isinstance(exc, Exception) and interrupted is None:
                            interrupted = exc
                    if arm_error is not None and sid is not None:
                        deleted_unarmed = delete_or_shout(root, record, environ, client, project)   # nothing is armed for it: the only thing left is to delete it now
        # ---- the signals are allowed again; one that came in meanwhile is raised here, with the deadline armed
        if cancelled:
            raise Stop(4, "stopped by a signal before the order was sent: nothing was ordered")
        if arm_error is not None:
            _reserve(root, record)                                          # whatever else failed, the reservation reaches the ledger or the record
            if sid is not None:
                if interrupted is not None:
                    raise interrupted
                raise Settled(arm_error.code, "%s; the machine %s" % (arm_error.message, "was deleted" if deleted_unarmed else "could NOT be deleted: see the warning above"))
        else:
            _announce_created(root, record)                                 # the reservation (when the machine is unknown a failed entry is only a warning)
        if sid is None:
            outcome = _find_lost_machine(root, client, project, record, environ, armed=bool(record.get("deadline_how")))
            if interrupted is not None:
                raise interrupted
            raise Settled(4, "the order got no clear answer (%s); %s" % (cause, outcome))
        if mismatch:
            deleted = delete_or_shout(root, record, environ, client, project)
            raise Settled(4, "the machine came back without this plugin's tag and run id and without the ordered name (tags %s); it %s"
                          % (plain_text(answer.get("tags") if answer else None, 80),
                             "was deleted" if deleted else "could NOT be deleted (its deadline stays armed): check the Scaleway console"))
        wait_ready(client, record, at)
        server = _api(lambda: client.get(_server_path(KIND_METAL, record["zone"], record["server_id"])))
        record["ip"] = _ipv4(server)
        _try_save(root, record)
        wait_ssh(root, record, environ, at)
    except Settled:
        raise
    except BaseException as exc:
        if record.get("server_id") is None:
            raise                                                           # nothing was ordered, or only a deadline that finds it by name holds
        deleted = delete_or_shout(root, record, environ, client, project)    # the record in memory: a damaged leases.json must not stop the delete
        if isinstance(exc, Stop):
            raise _failure(exc, deleted)
        raise
    sys.stdout.write(json.dumps({"schema": "deep-qa/lease-created@1", "lease": lease_id, "kind": KIND_METAL, "zone": offer.zone,
                                 "offer": offer.name, "deadline_at": record["deadline_at"], "estimated_eur": record["estimated_eur"],
                                 "next": "lease.py prepare --run %s --lease %s --surface %s" % (args.run, lease_id, args.surface)},
                                indent=2) + "\n")
    return 0


class Settled(Stop):
    """A failure of `create` that has already dealt with the machine and says exactly what holds."""


def _arm_and_save(root: Path, record: Dict[str, Any], environ: Mapping[str, str], project: str, at: float) -> None:
    """Write the deadline's environment file, arm the deadline, then save the record with its reservation (`estimated_eur`, which the budget counts).
    In this order: the deadline needs nothing but its own file, so a state file that cannot be written leaves it armed."""
    env_file = write_env_file(root, record, environ.get("SCW_SECRET_KEY", ""), project, environ)
    record["env_file"] = str(env_file)
    record["deadline_how"] = arm_deadline(root, record, env_file, at, environ)
    save_record(root, record)


def _reserve(root: Path, record: Dict[str, Any]) -> None:
    """The reservation of a lease whose arm failed: it reaches the record (when the arm failed before the record was saved) and the ledger, and nothing here can
    raise. A delete that succeeded has already closed the record, which is then left alone."""
    try:
        get_record(root, str(record["id"]))
    except Exception:
        _try_save(root, record)
    try:
        log(root, record["run_id"], "lease.created", record, float(record["estimated_eur"]))
    except Exception as exc:
        warn_line("the ledger entry of lease %s was not written (%s); the lease record still counts against the budget"
                  % (record["id"], getattr(exc, "message", type(exc).__name__)))


def _announce_created(root: Path, record: Dict[str, Any]) -> None:
    """The ledger entry that reserves the money. When the machine is known a failed entry is an error (the delete path runs); when it is not, only a warning."""
    try:
        log(root, record["run_id"], "lease.created", record, float(record["estimated_eur"]))
    except Stop as exc:
        if record.get("server_id") is not None:
            raise
        warn_line("the ledger entry of lease %s was not written (%s); the lease record still counts against the budget" % (record["id"], exc.message))


def _poll_for_machine(client: scw_api.Client, project: str, record: Mapping[str, Any]) -> Optional[str]:
    """The id of the machine of this lease, looked for by its exact name until `RECOVER_WALL_S` have passed by the clock: a machine just ordered can be listed
    late. Each look is one attempt with a short timeout, so the bound holds whatever the API does."""
    end = MONOTONIC() + RECOVER_WALL_S
    while True:
        try:
            ids = _lookup_by_name(client, project, KIND_METAL, record["zone"], record["name"], once=True)
        except scw_api.ApiError:
            ids = []
        if ids:
            return ids[0]
        remaining = end - MONOTONIC()
        if remaining <= 0:
            return None
        SLEEP(min(RECOVER_POLL_S, remaining))


def _find_lost_machine(root: Path, client: scw_api.Client, project: str, record: Dict[str, Any], environ: Mapping[str, str], armed: bool) -> str:
    """Look for the machine of an order that has no usable answer, and delete it if found. Runs after the deadline was armed (`armed`), so whatever happens
    here (a failed delete, a signal) leaves a deadline in charge. Returns a sentence that says exactly what holds."""
    try:
        found = _poll_for_machine(client, project, record)
    except Exception:
        found = None
    if found is None:
        if armed:
            return ("no machine of this lease was listed yet; a deletion deadline at %s looks for it by name and deletes it if it appears late"
                    % record["deadline_at"])
        return "no machine of this lease was listed and NO deletion deadline could be armed: check the Scaleway console for %s" % record["name"]
    record["server_id"] = found
    _try_save(root, record)
    try:                                                                  # the key file is the truth of a deadline: it learns the id, so that no record has to disagree with it
        write_env_file(root, record, environ.get("SCW_SECRET_KEY", ""), project, environ)
    except Exception as exc:
        warn_line("the key file of %s could not be updated with the machine that was found (%s)" % (record["id"], getattr(exc, "message", type(exc).__name__)))
    if delete_or_shout(root, record, environ, client, project):
        return "the machine that was ordered was found and deleted"
    return "the machine that was ordered was found but could NOT be deleted: see the warning above"


# ---------------------------------------------------------------- prepare

def _remote(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], command: str, timeout: float, what: str) -> None:
    code, _out, err = RUNNER(ssh_argv(rec, environ, command, root), env=_ssh_env(environ), cwd=None, timeout=timeout)
    if code != 0:
        raise Stop(4, "%s failed (exit %d)%s" % (what, code, ": " + plain_text(err.strip()[-200:], 200) if err.strip() else ""))


def prepare_tools(lock: dict, surface: str) -> List[str]:
    """The pinned tools a leased machine installs for `surface`: those the lock lists for it that are not containers (those run on the agent's machine)."""
    return [name for name, entry in lock["tools"].items()
            if surface in entry.get("surfaces", []) and entry.get("source") != "docker" and name not in PREPARE_SKIP]


def cmd_prepare(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rec = get_record(root, args.lease, need_server=True)
    if rec.get("run_id") != args.run:
        raise Stop(2, "that lease belongs to another run")
    if rec.get("deleted_at"):
        raise Stop(4, "that lease is already deleted")
    client, project = need_credentials(environ)
    try:
        lock = load_lock()
    except LockError as exc:
        raise Stop(5, "tools.lock.json: %s" % exc)
    skills = Path(__file__).resolve().parents[2]
    try:
        refusal = None
        sdk = (lock["tools"].get("android-sdk") or {}).get("licence_sha256")
        if rec.get("licence_plan_shown") is not True or not rec.get("licence_sha256") or rec["licence_sha256"] != sdk:
            refusal = ("refused: the Android SDK licence plan was not shown for this lease, or the licence changed since (create shows it with the price)")
        if refusal is not None:
            raise Stop(4, refusal)
        tools = prepare_tools(lock, args.surface)
        tar = ["tar", "-C", str(skills), "--exclude=__pycache__", "--exclude=evals", "--exclude=*.pyc", "-cf", "-", "deep-qa", "qa-guard"]
        push = ssh_argv(rec, environ, "mkdir -p %s && tar -xf - -C %s" % (REMOTE_DIR, REMOTE_DIR), root)
        code, message = PUSH(tar, push, 900.0, _ssh_env(environ))
        if code != 0:
            raise Stop(4, "copying the plugin to the machine failed: %s" % message)
        _remote(root, rec, environ, "bash %s/deep-qa/assets/lease/prepare-linux.sh" % REMOTE_DIR, 1800.0, "the machine's setup script")
        # a new login: the group a script adds is seen only by a session that starts after it
        _remote(root, rec, environ, "test -r /dev/kvm && test -w /dev/kvm", 60.0, "the check that /dev/kvm is readable and writable")
        for tool in tools:
            _remote(root, rec, environ, "cd %s/deep-qa/scripts && python3 -B provision.py install --tool %s --yes" % (REMOTE_DIR, shlex.quote(tool)),
                    3600.0, "installing %s" % tool)
    except BaseException as exc:
        deleted = delete_or_shout(root, rec, environ, client, project)          # the record in hand: a damaged leases.json must not stop the delete
        if isinstance(exc, Stop):
            raise _failure(exc, deleted)
        raise
    rec["prepared_at"] = iso(CLOCK())
    _try_save(root, rec)
    sys.stdout.write(json.dumps({"schema": "deep-qa/lease-prepared@1", "lease": args.lease, "tools": tools, "kvm": "rw"}, indent=2) + "\n")
    return 0


# ---------------------------------------------------------------- delete, sweep, status, offers

LOST_KEY_FILE = "no key file and no record that the delete finished: check the Scaleway console"


def _deadline_delete(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    """`delete --lease ID --env-file KEY`: the command of the timer's unit. It uses the key file and the state home and nothing in the project. A unit that fires
    when there is no key file and nothing in its own environment describes the lease ends quietly (exit 0) only if a marker proves that the delete finished; without
    one it fails (exit 5) and says that the key file is lost, because the machine may still be running."""
    key_file = validated_key_file(args.env_file, args.lease, environ)
    if not os.path.lexists(str(key_file)) and record_from_env(environ, args.lease) is None:
        marker = _read_marker(key_file, args.lease)
        if marker is None:                                                      # neither a key file nor the proof that the delete finished: this is a failure, said as one
            warn_line(LOST_KEY_FILE)
            return 5
        sys.stdout.write(json.dumps({"lease": args.lease, "state": marker["state"]}) + "\n")
        return 0
    rec, _present, _closed, _vouched = load_lease(None, args.lease, environ, key_file)
    client, project = need_credentials({**read_env_file(key_file), **environ} if os.path.lexists(str(key_file)) else environ)
    result = delete_lease(None, rec, environ, client, project, key_file)
    sys.stdout.write(json.dumps({"lease": args.lease, "state": result}) + "\n")
    return 0


def cmd_bookkeep(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    """The project's side of a deadline's delete, run as a child with a time limit: close the record (unless it already says the machine was gone), write the ledger
    entry, stop the timer, remove the known-hosts file. Each step is on its own: a failure is a warning, never a stop."""
    lease_id = args.lease
    try:
        rec = get_record(root, lease_id)
    except Exception as exc:
        warn_line("bookkeeping of %s: no record (%s)" % (lease_id, getattr(exc, "message", type(exc).__name__)))
        rec = None
    if rec is not None:
        if args.state == "scheduled":
            rec["deletion_scheduled_at"] = args.at
            rec["deletable_at"] = args.deletable_at
            _try_save(root, rec)
        elif not (rec.get("deleted_at") and args.state == "gone"):          # an honest closed record is left as it was
            rec["deleted_at"] = args.at
            rec["state"] = args.state
            rec["actual_eur"] = args.actual_eur
            _try_save(root, rec)
            try:
                log(root, rec["run_id"], "lease.deleted", rec, rec["actual_eur"])
            except Exception as exc:
                warn_line("the ledger entry was not written: %s" % getattr(exc, "message", type(exc).__name__))
        if args.state != "scheduled":
            try:
                disarm_deadline(rec, environ)
            except Exception as exc:
                warn_line("the deadline of %s could not be stopped (%s)" % (lease_id, type(exc).__name__))
    if args.state != "scheduled" and paths.ID_RE.fullmatch(lease_id):
        try:
            _unlink(_hosts_path(root, lease_id))
        except Exception as exc:
            warn_line("the known-hosts file of %s could not be removed (%s)" % (lease_id, type(exc).__name__))
    return 0


def cmd_delete(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    if (args.lease is None) == (args.server is None):
        raise Stop(2, "name one machine: --lease ID, or --server ID --yes for a tagged machine that leases.json does not know")
    if args.lease is not None and args.env_file:
        return _deadline_delete(args, environ)
    if args.lease is not None:
        key_file = None
        if key_file is None and _has_root(root):
            try:
                key_file = _env_path(root, args.lease, environ)
            except Exception:
                key_file = None
        rec, key_present, closed, vouched = load_lease(root, args.lease, environ, key_file)
        if closed and not key_present and not vouched:                                  # no key needed to see that a lease is closed: a deadline that fires late ends quietly (exit 0)
            _settle_lost(key_file, rec, environ)                        # (unless a lost marker says the deadline never ran: the record's word does not erase that)
            _cleanup_files(root, rec, environ, key_file)
            sys.stdout.write(json.dumps({"lease": args.lease, "state": "deleted"}) + "\n")
            return 0
        client, project = need_credentials(environ)
        result = delete_lease(root, rec, environ, client, project, key_file)
        sys.stdout.write(json.dumps({"lease": args.lease, "state": result}) + "\n")
        return 0
    client, project = need_credentials(environ)
    if not args.yes:
        raise Stop(3, "deleting a machine that no lease record names needs --yes: run `lease.py sweep` and check the list first")
    if args.zone is None:
        raise Stop(2, "--server needs --zone")
    kind = KIND_APPLE if args.zone in APPLE_ZONES and args.zone not in ZONES else KIND_METAL
    if args.kind:
        kind = args.kind
    result, _ = remove_machine(client, project, kind, args.zone, args.server, None)
    sys.stdout.write(json.dumps({"server": args.server, "state": result}) + "\n")
    return 0


def cmd_forget(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    """A person's explicit decision to drop a lost marker (the sleeper could not run and nothing else can say what became of the machine). Nothing is asked of the
    API and nothing is deleted: the machine may still be running, so it says so, and the person is told to check the console first."""
    if paths.ID_RE.fullmatch(args.lease) is None:
        raise Stop(2, "invalid lease id")
    if not args.yes:
        raise Stop(3, "forgetting a lost marker needs --yes: the machine may still be running, so check the Scaleway console first")
    key_file = _env_path(root, args.lease, environ)
    marker = _lost_path(key_file, args.lease)
    if not os.path.lexists(str(marker)):
        raise Stop(2, "no lost marker for lease %s" % args.lease)
    _unlink(marker)
    warn_line("the lost marker of %s is removed on your word: its machine may still be running, so check the Scaleway console" % args.lease)
    try:
        os.rmdir(str(key_file.parent))                       # the last file of the project is gone: its empty folder goes too
    except OSError:
        pass
    sys.stdout.write(json.dumps({"lease": args.lease, "state": "forgotten"}) + "\n")
    return 0


def remote_machines(client: scw_api.Client, project: str) -> Tuple[List[dict], List[str], List[Tuple[str, str]]]:
    """Every machine of this plugin in the project, read only: `(machines, errors, zones read in full)`. Elastic Metal by tag, Apple silicon by name."""
    machines: List[dict] = []
    errors: List[str] = []
    clean: List[Tuple[str, str]] = []
    for kind, zones in ((KIND_METAL, ZONES), (KIND_APPLE, APPLE_ZONES)):
        for zone in zones:
            try:
                page, seen, ok = 1, 0, True
                while page <= 10:
                    query: Dict[str, Any] = {"project_id": project, "page": page, "page_size": 100}
                    if kind == KIND_METAL:
                        query["tags"] = TAG
                    data = client.get(_server_path(kind, zone), **query)
                    items = [s for s in data.get("servers", []) if isinstance(s, dict)]
                    for server in items:
                        run = ours(kind, server)
                        ident = server.get("id")
                        if run is None or not isinstance(ident, str) or _ID_RE.fullmatch(ident) is None:
                            continue
                        if server.get("project_id") != project:        # no project id, no listing: only the configured project's machines count
                            continue
                        machines.append({"kind": kind, "zone": zone, "server_id": ident, "run_id": run,
                                         "name": plain_text(server.get("name"), 80), "status": plain_text(server.get("status"), 30),
                                         "created_at": server.get("created_at") if isinstance(server.get("created_at"), str) else None,
                                         "deletable_at": server.get("deletable_at") if isinstance(server.get("deletable_at"), str) else None})
                    seen += len(items)
                    total = data.get("total_count")
                    if not items or not isinstance(total, int) or seen >= total:
                        break
                    page += 1
                else:
                    ok = False
                if ok:
                    clean.append((kind, zone))
            except scw_api.ApiError as exc:
                errors.append("%s %s: %s" % (kind, zone, exc.message))
            except Exception as exc:                                       # a zone that fails in a way nobody listed does not hide the others
                errors.append("%s %s: %s" % (kind, zone, type(exc).__name__))
    return machines, errors, clean


def _known_machine(rec: Mapping[str, Any], server: Mapping[str, Any], now: float) -> dict:
    deadline = parse_stamp(rec.get("deadline_at"))
    return {"kind": rec["kind"], "zone": rec["zone"], "server_id": server["id"], "run_id": rec["run_id"], "name": plain_text(server.get("name"), 80),
            "status": plain_text(server.get("status"), 30), "created_at": server.get("created_at") if isinstance(server.get("created_at"), str) else None,
            "deletable_at": server.get("deletable_at") if isinstance(server.get("deletable_at"), str) else None,
            "lease": rec.get("id"), "state": "known", "overdue": bool(deadline is not None and now > deadline)}


def _effective(root: Path, environ: Mapping[str, str], rec: Mapping[str, Any]) -> Tuple[dict, bool]:
    """A record with its facts (kind, zone, run, name, server id) taken from the key file in the state home when there is a readable one: `leases.json` lives in
    the project, where the app under test may write it. The flag says whether the key file spoke."""
    lease_id = rec.get("id")
    if not isinstance(lease_id, str) or paths.ID_RE.fullmatch(lease_id) is None:
        return dict(rec), False
    try:
        facts = record_from_env(read_env_file(_env_path(root, lease_id, environ)), lease_id)
    except Exception:
        return dict(rec), False
    if facts is None:
        return dict(rec), False
    merged = dict(rec)
    merged.update({name: facts[name] for name in _FACTS + ("trusted_id",)})
    return merged, True


UNVOUCHED = ("machine %s carries this plugin's tag and no open lease record and no key file of this project names it: check the Scaleway console "
             "(`lease.py delete --server ID --zone ZONE --yes` deletes it)")
PAST_DEADLINE_GRACE_S = 900
PAST_DEADLINE = "lease %s is past its deadline with no proof it was deleted: check the Scaleway console"


def unproven_ids(root: Path, environ: Mapping[str, str]) -> List[str]:
    """The ids of the open records in `leases.json` whose deadline passed more than 15 minutes ago and that have no valid done marker in the state home: the net
    for any silent failure of a deadline (a sleeper that could not even write its lost marker). Names only; best effort (an unreadable file is no list)."""
    try:
        records = load_records(root)
    except Exception:
        return []
    now, found = CLOCK(), []
    for rec in records:
        ident = rec.get("id")
        if rec.get("deleted_at") or not isinstance(ident, str) or paths.ID_RE.fullmatch(ident) is None:
            continue
        key_file: Optional[Path] = None
        try:
            key_file = _env_path(root, ident, environ)
        except Exception:
            pass
        deadline = None
        if key_file is not None:
            try:                                          # the key file's deadline is the state home's word; leases.json's can be moved by the project
                deadline = parse_stamp(read_env_file(key_file).get("DEEP_QA_LEASE_DEADLINE"))
            except Exception:
                deadline = None
        if deadline is None:
            deadline = parse_stamp(rec.get("deadline_at"))
        if deadline is None or now <= deadline + PAST_DEADLINE_GRACE_S:
            continue
        proven = key_file is not None and _read_marker(key_file, ident) is not None
        if not proven:
            found.append(ident)
    return sorted(set(found))


def _key_file_machines(root: Path, environ: Mapping[str, str]) -> Tuple[set, set]:
    """The server ids and names that the key files of this project's folder in the state home name (a key file is the state home's word that the machine is ours)."""
    ids: set = set()
    names: set = set()
    try:
        entries = [e.name for e in os.scandir(str(secret_folder(root, environ))) if e.name.endswith(".env") and paths.ID_RE.fullmatch(e.name[:-4])]
    except Exception:
        return ids, names
    for name in entries:
        facts = _vouched(secret_folder(root, environ) / name, name[:-4])
        if facts is not None:
            ids.add(facts.get("server_id"))
            names.add(facts.get("name"))
    ids.discard(None)
    names.discard(None)
    return ids, names


def _lost_ids(root: Path, environ: Mapping[str, str]) -> List[str]:
    """The leases whose deadline left a lost marker in this project's folder of the state home (names only)."""
    try:
        return sorted(e.name[:-5] for e in os.scandir(str(secret_folder(root, environ)))
                      if e.name.endswith(".lost") and paths.ID_RE.fullmatch(e.name[:-5]) and e.is_file(follow_symlinks=False))
    except Exception:
        return []


def sweep_report(root: Path, environ: Mapping[str, str], client: Optional[scw_api.Client] = None,
                 project: Optional[str] = None) -> dict:
    """The list of this plugin's machines that exist at Scaleway, matched with `leases.json`: `known` (a live record names it, by id or by exact name)
    or `unknown` (none does), and each one's `overdue` flag (past its deadline). `gone` lists the live records whose machine a `GET` answered 404 for
    (a list that merely lacks a machine proves nothing). Read only."""
    effective = [_effective(root, environ, r) for r in load_records(root) if isinstance(r, dict) and not r.get("deleted_at")]
    records = [rec for rec, _verified in effective]
    verified_ids = {str(rec.get("id")) for rec, verified in effective if verified}
    result: Dict[str, Any] = {"schema": SCHEMA_SWEEP, "machines": [], "errors": [], "checked": False, "lost": _lost_ids(root, environ),
                              "unproven": unproven_ids(root, environ), "unvouched": []}
    if client is None or project is None:
        try:
            client, project = need_credentials(environ)
        except Stop as exc:
            result["skipped"] = exc.message                 # no keys: nothing at Scaleway can be searched
            result["local"] = sorted(str(r.get("id")) for r in records)
            return result
    machines, errors, clean = remote_machines(client, project)
    now = CLOCK()
    by_id = {r["server_id"]: r for r in records if isinstance(r.get("server_id"), str)}
    by_name = {r["name"]: r for r in records if isinstance(r.get("name"), str)}
    key_ids, key_names = _key_file_machines(root, environ)
    unvouched: List[str] = []
    for machine in machines:
        rec = by_id.get(machine["server_id"]) or by_name.get(machine["name"])
        deadline = parse_stamp(rec.get("deadline_at")) if rec else None
        machine.update(lease=rec.get("id") if rec else None, state="known" if rec else "unknown",
                       overdue=bool(deadline is not None and now > deadline))
        if rec is None and machine["server_id"] not in key_ids and machine["name"] not in key_names:
            unvouched.append(machine["server_id"])          # carries the plugin's tag, and neither an open record nor a key file of this project names it
    result["unvouched"] = sorted(unvouched)
    listed = {m["server_id"] for m in machines}
    gone: List[str] = []
    for rec in records:                                     # a record whose machine the list lacks: ask for it by id before saying it is gone
        if not isinstance(rec.get("server_id"), str) or rec["server_id"] in listed or (rec.get("kind"), rec.get("zone")) not in clean:
            continue
        try:
            server = client.get(_server_path(rec["kind"], rec["zone"], rec["server_id"]))
        except scw_api.ApiError as exc:
            if exc.status == 404:
                gone.append(str(rec.get("id")))
            else:
                errors.append("%s %s: %s" % (rec["kind"], rec["zone"], exc.message))
            continue
        except Exception as exc:
            errors.append("%s %s: %s" % (rec["kind"], rec["zone"], type(exc).__name__))
            continue
        if server.get("id") == rec["server_id"] and server.get("name") == rec.get("name") and server.get("project_id") == project:
            machines.append(_known_machine(rec, server, now))     # it exists but does not carry the tag the list filters on
    result.update(machines=machines, errors=errors, checked=not errors, gone=sorted(gone), gone_verified=sorted(set(gone) & verified_ids))
    return result


def cmd_sweep(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    prune_finished(root, environ)
    result = sweep_report(root, environ)
    failed = False
    if args.delete:
        client, project = need_credentials(environ)
        deleted = []
        for machine in result["machines"]:
            if machine["state"] != "known" or not machine["overdue"]:
                continue                                    # an unknown machine is deleted only by `delete --server ID --yes`
            try:                                            # one lease that fails, in any way, never keeps the next overdue machine from being deleted
                rec = get_record(root, machine["lease"])
                deleted.append({"lease": machine["lease"], "state": delete_lease(root, rec, environ, client, project)})
            except Exception as exc:
                failed = True
                deleted.append({"lease": machine["lease"], "error": _what(exc)})
        for lease_id in result.get("gone", []):               # a record whose machine is no longer there: close it
            try:
                rec = get_record(root, lease_id)
                if not rec.get("deleted_at"):
                    rec["deleted_at"] = iso(CLOCK())
                    rec["state"] = "gone"
                    rec["actual_eur"] = round(actual_eur(rec, CLOCK()), 4)
                    save_record(root, rec)
                    if lease_id in result.get("gone_verified", []):      # only the key file's own machine being gone proves it: the record's word alone closes the record, nothing more
                        _cleanup_files(root, rec, environ, outcome="gone", now=CLOCK())
                        disarm_deadline(rec, environ)
            except Exception as exc:
                result["errors"].append("closing %s: %s" % (lease_id, _what(exc)))
        result["deleted"] = deleted
        result["unproven"] = unproven_ids(root, environ)       # what this sweep just deleted left its marker
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    for lease_id in result.get("lost", []):
        warn_line("a deadline could not run for lease %s; check the Scaleway console" % lease_id)
    for lease_id in result.get("unproven", []):
        warn_line(PAST_DEADLINE % lease_id)
    for server_id in result.get("unvouched", []):
        warn_line(UNVOUCHED % server_id)
    if failed or result["errors"] or result.get("lost") or result.get("unproven") or result.get("unvouched") or (result.get("skipped") and result.get("local")):
        return 4
    return 0


def cmd_status(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rows = [r for r in load_records(root) if args.lease is None or r.get("id") == args.lease]
    if args.lease is not None and not rows:
        raise Stop(2, "no such lease: %s" % plain_text(args.lease, 40))
    shown = [{k: r.get(k) for k in ("id", "kind", "zone", "run_id", "offer", "estimated_eur", "actual_eur", "created_at", "deadline_at",
                                    "deadline_how", "deleted_at", "state", "prepared_at") if r.get(k) is not None} for r in rows]
    for row, record in zip(shown, rows):
        if record.get("server_id") is None and not record.get("deleted_at"):
            row["unresolved"] = "the order had no clear answer: no machine is known yet, and the deletion deadline looks for it by name"
    sys.stdout.write(json.dumps({"leases": shown}, indent=2) + "\n")
    return 0


def cmd_offers(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    client, _project = need_credentials(environ)
    zones = (args.zone,) if args.zone else ZONES
    if args.zone is not None and args.zone not in ZONES:
        raise Stop(2, "--zone is one of %s" % ", ".join(ZONES))
    offers, problems = list_offers(client, zones)
    chosen: Optional[Offer] = None
    try:
        chosen = pick_offer(offers, Minimums())
    except Stop:
        pass
    rows = []
    for raw in offers:
        price = money(raw.get("price_per_hour"))
        rows.append({"name": raw.get("name"), "zone": raw.get("zone"), "stock": raw.get("stock"), "enable": raw.get("enable"), "eur_per_hour": price})
    sys.stdout.write(json.dumps({"chosen": None if chosen is None else {"name": chosen.name, "zone": chosen.zone,
                                                                         "eur_per_hour": chosen.price_per_hour, "fee": chosen.fee,
                                                                         "minimum_term_eur": round(min_term_eur(chosen), 4)},
                                 "offers": rows, "errors": problems}, indent=2) + "\n")
    return 0 if chosen is not None else 4


def _what(exc: BaseException) -> str:
    """What may be said about a failure: a Stop's own message (written by this plugin, no secret), else only the type of the exception."""
    return exc.message if isinstance(exc, Stop) else type(exc).__name__


def _sleeper_turn(args: argparse.Namespace, environ: Mapping[str, str], env_file: Path) -> bool:
    """One try of the sleeper, all of it (the key file, the facts, the credentials, the delete): True when there is nothing more to do. The key file is the
    sleeper's whole truth: nothing in the project is read, and a closed record in it would change nothing."""
    values = read_env_file(env_file)
    merged = {**environ, **values}
    rec, _present, _closed, _vouched = load_lease(None, args.lease, merged, env_file)
    client, project = need_credentials(merged)
    return delete_lease(None, rec, merged, client, project, env_file) in ("deleted", "gone")


def _key_file_gone(env_file: Path, lease_id: str, facts: Optional[Mapping[str, Any]] = None) -> int:
    """The sleeper's key file is gone: 0 when a marker proves the delete finished, else 5 and a line that says the key file is lost (the lost marker holds the facts
    the sleeper last read from it, when it read it at all)."""
    if _read_marker(env_file, lease_id) is not None:
        return 0
    warn_line(LOST_KEY_FILE)
    _leave_lost(env_file, lease_id, "the key file was lost and no valid marker says the delete finished: the machine may still be running", facts)
    return 5


def cmd_deadline_sleeper(args: argparse.Namespace, root: Optional[Path], environ: Mapping[str, str]) -> int:
    """The detached sleeper of a lease on a machine without systemd: waits for the deadline, then runs the delete path, again every minute until it works (for a day).
    It needs only its own key file in the state home: it is given no project and opens nothing in one (a key file that is gone means the lease was finished).
    Every turn sits under `except Exception`: nothing that goes wrong in one turn (a lock that timed out, a file that is gone for a moment) may end the only process
    that is in charge of the machine."""
    env_file = validated_key_file(args.env_file, args.lease, environ)
    vouched = _vouched(env_file, args.lease)                                # what the key file says, as the sleeper last read it: a lost marker keeps it
    while CLOCK() < args.at:
        if not os.path.lexists(str(env_file)):
            return _key_file_gone(env_file, args.lease, vouched)
        vouched = _vouched(env_file, args.lease) or vouched
        SLEEP(min(POLL_S, max(1.0, args.at - CLOCK())))
    first = CLOCK()
    refused = False
    while True:
        if not os.path.lexists(str(env_file)):
            return _key_file_gone(env_file, args.lease, vouched)
        vouched = _vouched(env_file, args.lease) or vouched
        try:
            if _sleeper_turn(args, environ, env_file):
                return 0
        except KeyFileRefused as exc:                                       # it will be refused again next minute: say so at once, and go on trying (a person may fix the mode)
            warn_line("deadline delete of %s: %s" % (args.lease, exc.message))
            if not refused:
                refused = True
                _leave_lost(env_file, args.lease, "the key file is refused (not a plain file of mode 0600 owned by this user): the machine may still be running", vouched)
        except Exception as exc:
            warn_line("deadline delete of %s: %s" % (args.lease, _what(exc)))
        if CLOCK() - first >= SLEEPER_GIVE_UP_S:                            # a day of trying: a machine that is still there costs more than a process that sleeps
            _leave_lost(env_file, args.lease, "gave up after a day of trying: the machine may still be running", vouched)
            return 4
        SLEEP(SLEEPER_RETRY_S)


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lease.py", allow_abbrev=False,
                                     description="Rent a Scaleway Elastic Metal machine for the Android emulator, and delete it.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func: Callable, help_text: Optional[str]) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, allow_abbrev=False)
        p.set_defaults(func=func)
        return p

    add("offers", cmd_offers, "list the hourly offers and the one create would pick (read only)").add_argument("--zone", help="one of %s" % ", ".join(ZONES))
    p = add("create", cmd_create, "order a machine; exit 3 until --yes (the price and the SDK terms are shown first)")
    p.add_argument("--run", required=True)
    p.add_argument("--surface", choices=SURFACES, default="android")
    p.add_argument("--zone", help="one of %s (default: the cheapest in stock)" % ", ".join(ZONES))
    p.add_argument("--ttl-minutes", type=int, default=DEFAULT_TTL_MINUTES, help="the deletion deadline, %d to %d (default %d)" % (*TTL_RANGE, DEFAULT_TTL_MINUTES))
    p.add_argument("--yes", action="store_true", help="the human agreed to the price and to the Android SDK terms")
    p = add("status", cmd_status, "the lease records, without secrets")
    p.add_argument("--lease")
    p = add("prepare", cmd_prepare, "copy the plugin to the machine and install the surface's tools; deletes the machine when it fails")
    p.add_argument("--run", required=True)
    p.add_argument("--lease", required=True)
    p.add_argument("--surface", choices=SURFACES, required=True)
    p = add("delete", cmd_delete, "delete a lease's machine; --server ID --yes for a tagged machine no record names")
    p.add_argument("--lease")
    p.add_argument("--env-file", help=argparse.SUPPRESS)
    p.add_argument("--server")
    p.add_argument("--zone", help="the zone of --server")
    p.add_argument("--kind", choices=(KIND_METAL, KIND_APPLE), help="the kind of --server (default from the zone)")
    p.add_argument("--yes", action="store_true", help="the human checked the sweep list (only with --server)")
    p = add("forget", cmd_forget, "drop a lost marker after checking the Scaleway console (the machine may still be running); needs --yes")
    p.add_argument("--lease", required=True)
    p.add_argument("--yes", action="store_true", help="the human checked the console")
    p = add("sweep", cmd_sweep, "list this plugin's machines at Scaleway; --delete removes the overdue ones that a record names")
    p.add_argument("--delete", action="store_true")
    p = add("bookkeep", cmd_bookkeep, argparse.SUPPRESS)
    p.add_argument("--lease", required=True)
    p.add_argument("--state", choices=("deleted", "gone", "scheduled"), required=True)
    p.add_argument("--at", required=True)
    p.add_argument("--actual-eur", type=float, default=0.0)
    p.add_argument("--deletable-at")
    p = add("deadline-sleeper", cmd_deadline_sleeper, argparse.SUPPRESS)
    p.add_argument("--lease", required=True)
    p.add_argument("--at", type=int, required=True)
    p.add_argument("--env-file", required=True)
    return parser


def main(argv: Optional[Sequence[str]] = None, environ: Optional[Mapping[str, str]] = None) -> int:
    environ = os.environ if environ is None else environ
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    standalone = args.command == "deadline-sleeper" or (args.command == "delete" and args.lease is not None and bool(args.env_file))   # the deadline's two commands
    try:
        if standalone:                                       # no project: nothing in it is opened, locked or checked, so nothing in it can silence the deadline
            with cmdkit.unwind_on_signals():
                return int(args.func(args, None, environ))
        if not root.is_dir():
            raise Stop(2, "--root is not a directory")
        paths.check_state_dir(root)
        with cmdkit.unwind_on_signals(), secrets_scrub.active(root, environ):
            return int(args.func(args, root, environ))
    except Stop as exc:
        cmdkit.warn(exc.message)
        return exc.code
    except paths.StateDirError as exc:
        cmdkit.warn(str(exc))
        return 5
    except LockTimeout as exc:
        cmdkit.warn("another lease command holds the lock: %s" % exc)
        return 5
    except ValueError as exc:
        cmdkit.warn(str(exc))
        return 2
    except OSError as exc:
        cmdkit.warn("cannot read or write state: %s" % type(exc).__name__)
        return 5
    except Exception as exc:                  # anything else: a clean nonzero exit (the timer's service is started again), the type only, never a traceback that could hold a key
        cmdkit.warn("unexpected error: %s" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
