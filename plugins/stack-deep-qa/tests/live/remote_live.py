"""Helpers of the live remote-session test (`test_live_remote.py`): the cost gate, the step recorder, the port check of this machine, the fixture project, the command lines that run on
the leased machine, and a fake ssh seam that lets the same steps run with no machine at all.

Nothing here orders a machine, calls a cloud API or opens a port; the live test does that through `lease_harness.py`. Every function is unit-tested without a machine
(`test_remote_live_helpers.py`), and every command line of the live run is checked against the parser of the script it calls (`validate_all`) before a machine is ordered.

The pieces:

- `cap_eur`, `planned_minutes`, `cost_gate`, `estimate_eur`: the price rule. The test refuses to order unless hourly price x planned minutes (and the lease reserve, and the first started
  hour) stay at or under the cap, which defaults to EUR 2 and is never raised above it. The planned minutes are also the lease's deletion deadline, so the worst case is the plan.
- `Steps`: each step of the run is named, and a failure says which step failed.
- `process_tree`, `parse_listeners`, `Snapshot`: this machine's own sockets and containers labelled `deep-qa.*`, taken before and after; the run may add none.
- `build_project`, `scope_text`: the fixture project (`fixtures/remote_project`), with its Compose file made from the lock's pinned image, committed in its own git repository.
- `Commands`: every command line that runs on the leased machine (through `remote.py exec`), as lists of words.
- `FakeRemote`, `RemoteCli`: `remote.py` against a local shell standing in for the machine (the same seam `tests/test_remote.py` uses).
"""
from __future__ import annotations

import contextlib
import importlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple
from unittest import mock

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
PLUGIN = TESTS.parent
for _folder in (str(TESTS), str(HERE)):
    if _folder not in sys.path:
        sys.path.insert(0, _folder)

from helpers import DEEPQA, WEBQA, APIQA, MCPQA, TGQA, GUARD, run_main  # noqa: E402  (puts every script folder on sys.path)

import lease  # noqa: E402
import paths  # noqa: E402
import provision  # noqa: E402
import remote  # noqa: E402

FIXTURE = HERE / "fixtures" / "remote_project"
CAP_VAR = "DEEP_QA_LIVE_REMOTE_CAP_EUR"
MINUTES_VAR = "DEEP_QA_LIVE_REMOTE_MINUTES"
LOCAL_ONLY_VAR = "DEEP_QA_LIVE_LOCAL_ONLY"
CAP_MAX_EUR = 2.0                  # the owner's ceiling for this test: the variable may lower it, never raise it
DEFAULT_MINUTES = 90               # install of Docker, the pinned tools and Chromium, six checks, the pull, the delete: with room to spare
PURPOSE = "docker-host"
LABEL_KEYS = (provision.RUN_LABEL, provision.TOOL_LABEL)
TOOLS = ("python-slim", "yq", "debian-slim", "hurl", "node", "inspector", "web-node", "playwright-chromium")
CHROMIUM_LIBS = ("libnss3", "libatk1.0-0t64", "libatk-bridge2.0-0t64", "libcups2t64", "libdrm2", "libxkbcommon0", "libxcomposite1", "libxdamage1", "libxfixes3", "libxrandr2",
                 "libgbm1", "libpango-1.0-0", "libcairo2", "libasound2t64", "libx11-6", "libxcb1", "libxext6", "fonts-liberation")
LOOPBACK = ".".join(("127", "0", "0", "1"))
SERVICES = ("web", "api", "mcp", "miniapp")
MCP_NAME = "demo-http"
FIXTURE_TOOLS = ("echo", "total")      # the tools the http MCP fixture serves (`fixtures/remote_project/srv/fixture.py`)
GIT_ENV = {"GIT_AUTHOR_NAME": "Demo", "GIT_AUTHOR_EMAIL": "demo@example.test", "GIT_COMMITTER_NAME": "Demo", "GIT_COMMITTER_EMAIL": "demo@example.test",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}


class CostRefused(Exception):
    """The plan costs more than the cap: nothing is ordered."""


class StepFailed(AssertionError):
    """A step of the run failed; the message names it."""


# ---------------------------------------------------------------- the price rule

def cap_eur(environ: Mapping[str, str]) -> float:
    """The cap for this run in euro: EUR 2, lowered (never raised) by `DEEP_QA_LIVE_REMOTE_CAP_EUR`. A value that is not a positive number is refused, not ignored."""
    raw = (environ.get(CAP_VAR) or "").strip()
    if not raw:
        return CAP_MAX_EUR
    try:
        value = float(raw)
    except ValueError:
        raise CostRefused("%s is not a number" % CAP_VAR) from None
    if not math.isfinite(value) or value <= 0:
        raise CostRefused("%s must be a positive number" % CAP_VAR)
    return min(value, CAP_MAX_EUR)


def planned_minutes(environ: Mapping[str, str]) -> int:
    """The planned minutes of the lease (also its deletion deadline): `DEEP_QA_LIVE_REMOTE_MINUTES`, default 90, inside the lease's own range."""
    raw = (environ.get(MINUTES_VAR) or "").strip()
    if not raw:
        return DEFAULT_MINUTES
    if not raw.isdigit():
        raise CostRefused("%s is not a whole number of minutes" % MINUTES_VAR)
    low, high = lease.TTL_RANGE
    value = int(raw)
    if not low <= value <= high:
        raise CostRefused("%s must be %d to %d minutes" % (MINUTES_VAR, low, high))
    return value


def cost_gate(offer: Mapping[str, Any], minutes: int, cap: float) -> List[str]:
    """The lines the test prints before it orders, or `CostRefused`. Refused when any of these exceeds the cap: hourly price x planned minutes, the first started hour (and the fee)
    that is paid whatever the minutes, or the lease's own reserve (`ceil(minutes / 60)` started hours and the fee), which is what `lease.py` budgets."""
    try:
        price = float(offer["eur_per_hour"])
        fee = float(offer.get("fee") or 0.0)
    except (KeyError, TypeError, ValueError):
        raise CostRefused("the offer has no readable hourly price") from None
    if not math.isfinite(price) or price <= 0 or minutes <= 0:
        raise CostRefused("the offer or the plan has no usable price or minutes")
    planned = price * minutes / 60.0
    first_hour = price + fee
    reserve = lease.reserve_eur(lease.Offer("x", str(offer.get("name")), str(offer.get("zone")), price, fee), minutes)
    lines = ["offer: %s in %s at EUR %.3f per hour (fee EUR %.2f)" % (offer.get("name"), offer.get("zone"), price, fee),
             "plan: %d minutes: price x minutes = EUR %.3f, lease reserve EUR %.3f, first started hour EUR %.3f" % (minutes, planned, reserve, first_hour),
             "cap: EUR %.2f" % cap]
    worst = max(planned, first_hour, reserve)
    if worst > cap + 1e-9:
        raise CostRefused("refused: the plan can cost EUR %.3f, over the cap of EUR %.2f (%s)" % (worst, cap, "; ".join(lines[:2])))
    return lines


def estimate_eur(offer: Mapping[str, Any], elapsed_s: float) -> float:
    """What the machine cost for `elapsed_s` seconds of life: every started hour at the hourly price, plus the fee. An estimate: Scaleway's invoice is the figure."""
    price, fee = float(offer.get("eur_per_hour") or 0.0), float(offer.get("fee") or 0.0)
    return max(1, math.ceil(max(elapsed_s, 0.0) / 3600.0)) * price + fee


# ---------------------------------------------------------------- the steps

class Steps:
    """The named steps of one run. `with steps("create"):` prints the step, and any error inside it becomes a `StepFailed` that names it (with a short, cleaned tail)."""

    def __init__(self, hide: Sequence[str] = (), out: Callable[[str], None] = lambda text: sys.stderr.write(text + "\n"), clock: Callable[[], float] = time.monotonic) -> None:
        self.hide = [h for h in hide if h]
        self.out, self.clock = out, clock
        self.done: List[Tuple[str, bool, float]] = []

    def say(self, text: str) -> None:
        self.out("[remote-live] %s" % hide_values(text, self.hide))

    @contextlib.contextmanager
    def __call__(self, name: str) -> Iterator[None]:
        started = self.clock()
        self.say("step %s ..." % name)
        try:
            yield
        except StepFailed as exc:
            self._finish(name, False, started)
            raise StepFailed(hide_values(str(exc), self.hide)) from None
        except BaseException as exc:
            self._finish(name, False, started)
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise StepFailed("step '%s' failed: %s: %s" % (name, type(exc).__name__, tail(hide_values(str(exc), self.hide)))) from None
        self._finish(name, True, started)

    def _finish(self, name: str, ok: bool, started: float) -> None:
        took = self.clock() - started
        self.done.append((name, ok, took))
        self.say("step %s %s in %.0f s" % (name, "ok" if ok else "FAILED", took))

    def names(self) -> List[str]:
        return [name for name, _ok, _t in self.done]


def tail(text: str, limit: int = 500) -> str:
    text = (text or "").strip()
    return text[-limit:]


def hide_values(text: str, values: Sequence[str]) -> str:
    """`text` with each of `values` (the machine's address and login) replaced; the machine's own text never reaches a message unrewritten."""
    for value in values:
        if value:
            text = re.sub(r"(?<![A-Za-z0-9_.-])%s(?![A-Za-z0-9_-])" % re.escape(value), "<lease-host>" if re.fullmatch(r"[0-9.]+", value) else "<lease-user>", text)
    return text


def need(done: "subprocess.CompletedProcess[str]", step: str, *, ok: Sequence[int] = (0,)) -> "subprocess.CompletedProcess[str]":
    """`done` when its exit code is one of `ok`, else a `StepFailed` that names the step and the command's own error text."""
    if done.returncode not in ok:
        raise StepFailed("step '%s' failed: exit %s: %s" % (step, done.returncode, tail((done.stderr or "") + "\n" + (done.stdout or ""))))
    return done


def last_json(text: str) -> Dict[str, Any]:
    decoder = json.JSONDecoder()
    for found in reversed(list(re.finditer(r"^\{", text or "", re.M))):
        try:
            value, _end = decoder.raw_decode(text[found.start():])
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def _names_in(tools_text: str) -> List[str]:
    """The tool names of `inventory/tools.json` (`{"tools": [{"name": ...}]}`); an empty list for anything else."""
    try:
        document = json.loads(tools_text or "")
    except ValueError:
        return []
    items = document.get("tools") if isinstance(document, dict) else None
    return [str(item["name"]) for item in items if isinstance(item, dict) and isinstance(item.get("name"), str)] if isinstance(items, list) else []


def check_inventory(inventory: "subprocess.CompletedProcess[str]", tools_file: "subprocess.CompletedProcess[str]", expect: Sequence[str] = FIXTURE_TOOLS) -> List[str]:
    """The tool names of the inventory, or a `StepFailed` that says what it found. `mcp_cmd.py inventory` prints a JSON summary (status, counts, failures, the folder) and writes the names
    to `tools.json`: the names are read from that file (`tools_file` is the output of `cat` on it), never searched for in the summary."""
    summary = last_json(inventory.stdout)
    names = _names_in(tools_file.stdout) if tools_file.returncode == 0 else []
    missing = [name for name in expect if name not in names]
    problems = []
    if inventory.returncode != 0:
        problems.append("exit %s" % inventory.returncode)
    status = summary.get("status") or "unknown"
    if status != "ran":
        problems.append("the summary says it did not run")
    if summary.get("failures"):
        problems.append("failures: %s" % tail(json.dumps(summary["failures"]), 300))
    if tools_file.returncode != 0:
        problems.append("tools.json: exit %s: %s" % (tools_file.returncode, tail(tools_file.stderr or tools_file.stdout, 150)))
    if missing:
        problems.append("missing tools: %s" % ", ".join(missing))
    if problems:
        raise StepFailed("step 'mcp-inventory': the inventory does not name the fixture's tools (%s); status %s; found: %s; counts: %s; stderr: %s"
                         % ("; ".join(problems), status, ", ".join(names) or "none", json.dumps(summary.get("counts")), tail(inventory.stderr, 200) or "(empty)"))
    return names


def attempt_failure(step: str, what: str, done: "subprocess.CompletedProcess[str]", exit_code: Any) -> "StepFailed":
    """The failure of a fixture run whose own report said it did not pass: the exit it reported and the end of what the command printed (its report and log paths are in there)."""
    return StepFailed("step '%s': %s exited %s; command exit %s; output tail: %s" % (step, what, exit_code, done.returncode, tail((done.stdout or "") + "\n" + (done.stderr or ""), 400)))


# ---------------------------------------------------------------- this machine's ports and containers

def process_tree(ps_text: str, root_pid: int) -> Set[int]:
    """The pids of `root_pid` and all its descendants, from `ps -eo pid=,ppid=` text."""
    children: Dict[int, List[int]] = {}
    for line in (ps_text or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, queue = {root_pid}, [root_pid]
    while queue:
        for child in children.get(queue.pop(), []):
            if child not in found:
                found.add(child)
                queue.append(child)
    return found


def parse_listeners(ss_text: str) -> List[Tuple[str, Set[int]]]:
    """`(local address, owner pids)` of every listening socket in `ss -ltnp` text. A socket whose owner `ss` could not show has an empty set."""
    found: List[Tuple[str, Set[int]]] = []
    for line in (ss_text or "").splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0] != "LISTEN":
            continue
        found.append((parts[3], {int(p) for p in re.findall(r"pid=(\d+)", line)}))
    return found


def own_listeners(ss_text: str, pids: Set[int]) -> List[str]:
    """The listening sockets owned by a process of `pids`, sorted."""
    return sorted(address for address, owners in parse_listeners(ss_text) if owners & pids)


def labelled_ports(ps_json: str, run_id: Optional[str] = None) -> List[str]:
    """Names of the containers labelled `deep-qa.*` that publish a port, from `docker ps --format '{{json .}}'` text (one JSON object a line). With `run_id`, only those that carry
    this run's label (`deep-qa.run=<run_id>`): another session's sandbox on a shared server is not this run's."""
    found: List[str] = []
    for line in (ps_json or "").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            raise StepFailed("the container list of this machine could not be read") from None
        labels = str(row.get("Labels") or "")
        if run_id is not None:
            ours = ("%s=%s" % (provision.RUN_LABEL, run_id)) in labels.split(",")
        else:
            ours = any(label.split("=", 1)[0].startswith("deep-qa" + ".") for label in labels.split(","))
        if ours and "->" in str(row.get("Ports") or ""):
            found.append(str(row.get("Names") or "(unnamed)"))
    return sorted(found)


class Snapshot:
    """What this machine holds of ours: sockets owned by this process tree, containers labelled `deep-qa.*` that publish a port, the labelled objects, and the doctor's row.

    Scope (the server is shared with other sessions): the sockets are those of this test's own process tree; the containers and Docker objects are those that carry THIS run's label
    (`deep-qa.run=<run_id>`, which a tool container carries too), so another session's sandbox that starts or stops meanwhile changes nothing here (this test creates nothing
    on this machine, so any such object of this run is a leak). The doctor's `no_open_port` row is the one overall check: it must be `ok` before and still `ok` after."""

    def __init__(self, sockets: Sequence[str], publishing: Sequence[str], objects: Mapping[str, Sequence[str]], doctor: str) -> None:
        self.sockets, self.publishing, self.objects, self.doctor = sorted(sockets), sorted(publishing), {k: sorted(v) for k, v in objects.items()}, doctor

    def new_since(self, before: "Snapshot") -> List[str]:
        """What this snapshot holds that `before` did not: a socket or a publishing container is a port this run opened; a labelled object is one it left."""
        problems = ["socket %s" % s for s in self.sockets if s not in before.sockets]
        problems += ["container %s publishes a port" % c for c in self.publishing if c not in before.publishing]
        for kind, names in self.objects.items():
            problems += ["%s %s is left" % (kind, n) for n in names if n not in before.objects.get(kind, [])]
        if before.doctor == "ok" and self.doctor != "ok":          # a row that was not `ok` before (no engine to ask, say) is the preflight's to refuse, never a change this run made
            problems.append("the doctor's no_open_port row is %r, not 'ok'" % self.doctor)
        return problems


Ask = Callable[[Sequence[str]], Tuple[int, str]]


def ask_local(argv: Sequence[str]) -> Tuple[int, str]:
    try:
        done = subprocess.run(list(argv), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""
    return done.returncode, done.stdout


def take_snapshot(root: Path, ask: Ask = ask_local, pid: Optional[int] = None, which: Callable[[str], Optional[str]] = shutil.which, run_id: Optional[str] = None) -> Snapshot:
    """Read this machine: the process tree of `pid` (default this process), `ss -ltnp`, `docker ps` and the labelled objects (of `run_id` when given: see `Snapshot`). Reads only.
    `which` is how the doctor row finds `docker` (a test passes its own)."""
    me = os.getpid() if pid is None else pid
    _c, ps_text = ask(["ps", "-eo", "pid=,ppid="])
    tree = process_tree(ps_text, me)
    tree |= {me}
    code, ss_text = ask(["ss", "-ltnp"])
    sockets = own_listeners(ss_text, tree) if code == 0 else []
    code, ps_json = ask(["docker", "ps", "--format", "{{json .}}"])
    publishing = labelled_ports(ps_json, run_id) if code == 0 else []
    objects: Dict[str, List[str]] = {}
    for kind, args in (("container", ["docker", "ps", "-a", "--format", "{{.Names}}"]), ("network", ["docker", "network", "ls", "--format", "{{.Name}}"]),
                       ("volume", ["docker", "volume", "ls", "--format", "{{.Name}}"])):
        names: Set[str] = set()
        for key in (LABEL_KEYS if run_id is None else ("%s=%s" % (provision.RUN_LABEL, run_id),)):
            c, out = ask(args + ["--filter", "label=%s" % key])
            if c == 0:
                names |= {n for n in out.split() if n}
        objects[kind] = sorted(names)
    import doctor
    row = doctor._no_open_port_check(root, which, lambda argv: ask(argv), os.environ)
    return Snapshot(sockets, publishing, objects, row["status"])


# ---------------------------------------------------------------- signals

INTERRUPT_SIGNALS = tuple(getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name))


@contextlib.contextmanager
def signals_as_interrupts(signums: Sequence[int] = INTERRUPT_SIGNALS) -> Iterator[None]:
    """For the duration: SIGTERM and SIGHUP (a background run that is killed, or loses its terminal) become `KeyboardInterrupt`, so the `finally` of the live run still deletes the
    machine and sweeps. The previous handlers come back afterwards. Outside the main thread signals cannot be set: then nothing changes."""
    def raise_interrupt(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt()
    previous: Dict[int, Any] = {}
    try:
        for signum in signums:
            previous[signum] = signal.signal(signum, raise_interrupt)
    except ValueError:                                          # not the main thread
        pass
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextlib.contextmanager
def signals_held(signums: Sequence[int] = INTERRUPT_SIGNALS) -> Iterator[None]:
    """For the duration of the cleanup: the same signals are ignored, so a second kill cannot cut the delete short. The previous handlers come back afterwards."""
    previous: Dict[int, Any] = {}
    try:
        for signum in signums:
            previous[signum] = signal.signal(signum, signal.SIG_IGN)
    except ValueError:
        pass
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


# ---------------------------------------------------------------- the fixture project

def scope_text(budget: float) -> str:
    """The scope of the run: the leased machine's loopback (the sandbox's published ports) and the http MCP server of the fixture. Demo names only."""
    return "\n".join(["version: 1", "project: live-remote", "capability_level: L0", "lease_budget_eur: %s" % ("%g" % budget), "targets:",
                      "  - id: sandbox", "    kind: host", "    match: %s" % LOOPBACK, "    env: local", "    classes: [observe, mutate, active-scan]", "    rate: {rps: 50, burst: 100}",
                      "  - id: mcp-web", "    kind: mcp", "    match: %s" % MCP_NAME, "    env: local", "    classes: [observe, mutate, active-scan]", "    rate: {rps: 50, burst: 100}",
                      "    transport: http", "    service: mcp", "    port: 8080", "    path: /mcp", ""])


def compose_text(image: str) -> str:
    template = (FIXTURE / "compose.yml.tmpl").read_text(encoding="utf-8")
    if "{{PYTHON_IMAGE}}" not in template:
        raise StepFailed("the Compose template has no image placeholder")
    return template.replace("{{PYTHON_IMAGE}}", image)


def git(folder: Path, *args: str) -> str:
    env = dict(os.environ)
    env.update(GIT_ENV)
    done = subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main", *args], cwd=str(folder), env=env, capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise StepFailed("git %s failed: %s" % (args[0], tail(done.stderr)))
    return done.stdout.strip()


def build_project(dest: Path, image: Optional[str] = None) -> str:
    """Copy the fixture project into `dest` (an existing folder), write its Compose file from the lock's pinned `python-slim`, `git init` and commit; the commit id.
    Nothing travels as a template: `compose.yml.tmpl` stays behind."""
    image = image or provision.image_ref("python-slim", provision.load_lock())
    for item in sorted(FIXTURE.rglob("*")):
        rel = item.relative_to(FIXTURE)
        if item.is_dir() or item.name == "compose.yml.tmpl" or "__pycache__" in rel.parts:
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(item), str(target))
    (dest / "compose.yml").write_text(compose_text(image), encoding="utf-8")
    (dest / "flows").mkdir(exist_ok=True)
    for flow in (FLOW_WEB, FLOW_MINIAPP):
        (dest / "flows" / ("%s.json" % flow["id"])).write_text(json.dumps(flow, indent=2) + "\n", encoding="utf-8")
    (dest / ".gitignore").write_text(".deep-qa/\n", encoding="utf-8")
    git(dest, "init", "-q")
    git(dest, "add", "-A")
    git(dest, "commit", "-q", "-m", "fixture project")
    return git(dest, "rev-parse", "HEAD")


# ---------------------------------------------------------------- the command lines that run on the machine

def _script(skill: str, name: str) -> str:
    return "{PLUGIN}/skills/%s/scripts/%s" % (skill, name)


def _py(skill: str, name: str, *args: str) -> List[str]:
    return ["python3", _script(skill, name), *args]


FLOW_WEB = {"id": "web-fixture", "surface": "web", "role": "guest", "risk": [], "class": "observe", "title": "the fixture shop opens",
            "steps": [{"node": "web:/", "action": "open", "data": None}]}
FLOW_MINIAPP = {"id": "tg-miniapp-direct-link", "surface": "web", "role": "guest", "risk": [], "class": "mutate", "title": "the Mini App opens by direct link",
                "steps": [{"node": "web:/", "action": "open", "data": None}]}
NODE_ROOT = {"kind": "page", "surface": "web", "path": "/", "source": "dynamic"}


class Commands:
    """Every command line the live run sends through `remote.py exec`, as a list of words. `{PLUGIN}` is the plugin's folder on the machine (`remote.py` puts it in).
    Built from the remote run id; the ports of the sandbox are known only after `sandbox.py up`, so the builders that need one take it."""

    def __init__(self, run: str) -> None:
        self.run = run

    def install(self, tool: str) -> List[str]:
        return _py("deep-qa", "provision.py", "install", "--tool", tool, "--yes")

    def which(self, tool: str) -> List[str]:
        return _py("deep-qa", "provision.py", "which", "--tool", tool)

    def up(self) -> List[str]:
        return _py("deep-qa", "sandbox.py", "up", "--run", self.run, "--compose", "compose.yml")

    def ports(self) -> List[str]:
        return _py("deep-qa", "sandbox.py", "ports", "--run", self.run, "--json")

    def down(self) -> List[str]:
        return _py("deep-qa", "sandbox.py", "down", "--run", self.run)

    def add_node(self) -> List[str]:
        return _py("deep-qa", "app_model.py", "add", "--node", json.dumps(NODE_ROOT))

    def add_flow(self, name: str) -> List[str]:
        return _py("deep-qa", "flows.py", "add", "--run", self.run, "--file", "flows/%s.json" % name)

    def pw_init(self, base: str) -> List[str]:
        return _py("web-qa", "pw_project.py", "init", "--run", self.run, "--base", base)

    def pw_test(self, flow: str) -> List[str]:
        return _py("web-qa", "pw_project.py", "test", "--run", self.run, "--flow", flow, "--attempts", "1")

    def copy_spec(self, name: str) -> List[str]:
        return ["cp", "specs/%s" % name, ".deep-qa/runs/%s/web/project/specs/%s" % (self.run, name)]

    def hurl(self, base: str) -> List[str]:
        return _py("api-qa", "api_cmd.py", "hurl", "--run", self.run, "--target", base, "--file", "hurl/items.hurl")

    def mcp_up(self) -> List[str]:
        return _py("mcp-qa", "mcp_cmd.py", "up", "--run", self.run, "--target", "mcp:" + MCP_NAME)

    def mcp_inventory(self) -> List[str]:
        return _py("mcp-qa", "mcp_cmd.py", "inventory", "--run", self.run, "--target", "mcp:" + MCP_NAME)

    def mcp_tools_file(self) -> List[str]:
        """The file `mcp_cmd.py inventory` writes the tools to (it prints only a summary), as a path inside the project, built from the run id here and never from the machine's text."""
        return ["cat", ".deep-qa/runs/%s/mcp/inventory/tools.json" % self.run]

    def mcp_probe(self, klass: str) -> List[str]:
        return _py("mcp-qa", "mcp_probe.py", "run", "--run", self.run, "--class", klass, "--target", "mcp:" + MCP_NAME)

    def mcp_down(self) -> List[str]:
        return _py("mcp-qa", "mcp_cmd.py", "down", "--run", self.run)

    def miniapp_write(self, url: str, dry_run: bool = False) -> List[str]:
        return _py("telegram-qa", "tg_miniapp.py", "write-project", "--run", self.run, "--url", url, "--mode", "direct-link", "--out", "web/project", *(("--dry-run",) if dry_run else ()))

    def miniapp_collect(self) -> List[str]:
        return _py("telegram-qa", "tg_miniapp.py", "collect", "--run", self.run, "--flow", FLOW_MINIAPP["id"])

    def report(self) -> List[str]:
        return _py("deep-qa", "report.py", "build", "--run", self.run)

    def new_run(self, lease_id: str) -> List[str]:
        return _py("deep-qa", "state.py", "new-run", "--mode", "standard", "--lease", lease_id)

    def confirm(self) -> List[str]:
        return _py("qa-guard", "qa_guard.py", "scope", "confirm", "--run", self.run, "--answer", "yes, this scope is right (the live test plays the human)")

    def shell_check(self) -> List[str]:
        return ["bash", "-c", 'basename "$(getent passwd "$(id -un)" | cut -d: -f7)"']

    def chromium_libs(self) -> List[str]:
        return ["bash", "-c", 'dpkg-query -W -f="${Package}\\n" ' + " ".join(CHROMIUM_LIBS) + " 2>/dev/null; true"]

    def lib_check(self) -> List[str]:
        """The shared libraries that the installed Chromium builds (the full one and the headless shell a headless run starts) cannot find, one line each; empty when none is missing. The browsers
        are in the plugin's tools folder (`provision.py which` names it), not in the user's `~/.cache/ms-playwright`. No browser binary found is a failure (exit 3), never an empty answer."""
        script = ('dir="$(python3 "$DEEP_QA_PLUGIN/skills/deep-qa/scripts/provision.py" which --tool playwright-chromium)" || { echo "the Chromium install is not found" >&2; exit 3; }; '
                  'bins="$(find "$dir" -type f \\( -name chrome -o -name chrome-headless-shell \\) -perm -u+x)"; '
                  '[ -n "$bins" ] || { echo "no Chromium binary under $dir" >&2; exit 3; }; '
                  'missing="$(printf \'%s\\n\' "$bins" | while read -r f; do ldd "$f" 2>/dev/null | grep \'not found\'; done)"; printf \'%s\' "$missing"')
        return ["bash", "-c", script]

    def apt_libs(self) -> List[str]:
        """Install the system libraries Chromium needs, those the machine's package index knows (the names differ between Ubuntu releases). The login can sudo: the plugin's own setup does."""
        apt = "sudo -n env DEBIAN_FRONTEND=noninteractive apt-get"
        script = ("%s update -qq && pkgs=$(for p in %s; do apt-cache show \"$p\" >/dev/null 2>&1 && printf '%%s ' \"$p\"; done) && %s install -y -qq --no-install-recommends $pkgs"
                  % (apt, " ".join(CHROMIUM_LIBS), apt))
        return ["bash", "-c", script]

    def objects(self, kind: str) -> List[str]:
        """The Docker objects of the machine that carry a label of the plugin (names only; both labels, by key), as one bash line. `set -e`: a listing that fails fails the line
        (with `;` alone only the last call's exit code counted, and a failed first listing let the leftover check pass)."""
        verb = {"container": "ps -a", "network": "network ls", "volume": "volume ls"}[kind]
        field = "{{.Names}}" if kind == "container" else "{{.Name}}"
        return ["bash", "-c", "set -e; " + "; ".join("docker %s --format '%s' --filter label=%s" % (verb, field, key) for key in LABEL_KEYS)]

    def validated(self, base: str = "http://%s:40001" % LOOPBACK) -> List[Tuple[str, List[str]]]:
        """Every command line that goes through a plugin script, with a stand-in URL, in the order the run uses them (named for the failure message)."""
        flows = [("add-flow-web", self.add_flow("web-fixture")), ("add-flow-miniapp", self.add_flow("tg-miniapp-direct-link"))]
        return ([("install-" + t, self.install(t)) for t in TOOLS] + [("which-playwright", self.which("playwright-chromium")), ("new-run", self.new_run("lease-1a2b3c4d")), ("confirm", self.confirm()),
                ("up", self.up()), ("ports", self.ports()), ("add-node", self.add_node()), ("pw-init", self.pw_init(base))] + flows
                + [("pw-test-web", self.pw_test("web-fixture")), ("hurl", self.hurl(base)), ("mcp-up", self.mcp_up()), ("mcp-inventory", self.mcp_inventory()),
                   ("probe-auth", self.mcp_probe("auth-boundary")), ("probe-dns", self.mcp_probe("dns-rebinding")), ("mcp-down", self.mcp_down()), ("report", self.report()),
                   ("miniapp-write", self.miniapp_write(base)), ("miniapp-collect", self.miniapp_collect()), ("pw-test-miniapp", self.pw_test("tg-miniapp-direct-link")), ("down", self.down())])


def _script_path(word: str) -> Optional[Path]:
    match = re.fullmatch(r"\{PLUGIN\}/skills/([a-z-]+)/scripts/([a-z_]+\.py)", word)
    return PLUGIN / "skills" / match.group(1) / "scripts" / match.group(2) if match else None


def validate_argv(argv: Sequence[str]) -> None:
    """The command line `argv` (`python3 {PLUGIN}/skills/X/scripts/Y.py ...`) parsed by that script's own parser, never run: a wrong flag or a missing one raises `StepFailed`."""
    if len(argv) < 2 or argv[0] != "python3":
        raise StepFailed("not a plugin script command: %r" % (list(argv)[:2],))
    path = _script_path(argv[1])
    if path is None or not path.is_file():
        raise StepFailed("no such script: %s" % argv[1])
    module = importlib.import_module(path.stem)
    if Path(module.__file__ or "").resolve() != path.resolve():
        raise StepFailed("the module %s is not the script of that path" % path.stem)
    try:
        with open(os.devnull, "w") as sink, contextlib.redirect_stderr(sink):
            module.build_parser().parse_args(list(argv[2:]))
    except SystemExit as exc:
        raise StepFailed("%s refuses its arguments (usage error %s): %s" % (path.name, exc.code, " ".join(argv[2:])[:200])) from None


def validate_all(commands: Commands) -> List[str]:
    """Check every plugin-script command line of the live run against its parser; the names of the lines checked."""
    names: List[str] = []
    for name, argv in commands.validated():
        try:
            validate_argv(argv)
        except StepFailed as exc:
            raise StepFailed("step '%s': %s" % (name, exc)) from None
        names.append(name)
    return names


# ---------------------------------------------------------------- remote.py, with or without a machine

def parse_ports(text: str) -> Dict[str, int]:
    """`{service: host port}` for each of the four fixture services from the text `sandbox.py ports --json` printed (the container port 8080's published port)."""
    data = last_json(text)
    services = data.get("services") if isinstance(data.get("services"), dict) else {}
    found: Dict[str, int] = {}
    for name in SERVICES:
        mapping = services.get(name)
        port = mapping.get("8080") if isinstance(mapping, dict) else None
        if not isinstance(port, int) or not 1 <= port <= 65535:
            raise StepFailed("step 'ports': the sandbox published no port for service %s" % name)
        found[name] = port
    return found


class RemoteCli:
    """`remote.py` for one project. With a machine: one real process per command, as the agent runs it. Without: the same code in this process (`in_process=True`), against the fake seam."""

    def __init__(self, root: Path, environ: Mapping[str, str], lease_id: str, *, in_process: bool = False) -> None:
        self.root, self.environ, self.lease_id, self.in_process = root, dict(environ), lease_id, in_process

    def run(self, *args: str, timeout: float = 1800.0) -> "subprocess.CompletedProcess[str]":
        env = dict(self.environ)
        env.update(GIT_ENV)
        if self.in_process:
            return run_main(remote, "--root", str(self.root), *args, cwd=self.root, env=env)
        return subprocess.run([sys.executable, "-B", str(DEEPQA / "remote.py"), "--root", str(self.root), *args], cwd=str(self.root), env=env,
                              capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)

    def push(self, project: Path) -> "subprocess.CompletedProcess[str]":
        return self.run("push", "--lease", self.lease_id, "--project", str(project), "--state", timeout=1200.0)

    def exec(self, argv: Sequence[str], timeout: float = 1800.0) -> "subprocess.CompletedProcess[str]":
        return self.run("exec", "--lease", self.lease_id, "--", *argv, timeout=timeout)

    def status(self) -> "subprocess.CompletedProcess[str]":
        return self.run("status", "--lease", self.lease_id, timeout=300.0)

    def pull(self, run: str) -> "subprocess.CompletedProcess[str]":
        return self.run("pull", "--lease", self.lease_id, "--run", run, timeout=1200.0)


class FakeRemote:
    """A local shell standing in for the leased machine (the seam of `tests/test_remote.py`): `remote.SPAWN` and `lease.PUSH` run the remote command line in `/bin/bash -c` in a temp
    home, and the plugin is a git copy there. Writes a lease record for the project. Use as a context manager. It opens no port and starts no ssh."""

    LEASE = "lease-1a2b3c4d"

    def __init__(self, root: Path, run_id: str, environ: Optional[Mapping[str, str]] = None) -> None:
        self.root, self.run_id = root, run_id
        self.environ = {"DEEP_QA_SSH_KEY": str(root / "id_demo"), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        self.environ.update(environ or {})
        self.spawns: List[List[str]] = []
        self._stack = contextlib.ExitStack()
        self.home: Path = Path()

    def __enter__(self) -> "FakeRemote":
        tmp = tempfile.TemporaryDirectory()
        self._stack.callback(tmp.cleanup)
        base = Path(tmp.name)
        self.home = base / "home"
        self.home.mkdir()
        plugin = base / "plugin"
        for sub in ("skills/qa-guard", "skills/deep-qa/scripts"):
            shutil.copytree(str(PLUGIN / sub), str(plugin / sub), ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "evals"))
        (plugin / "README.md").write_text("demo plugin\n")
        git(plugin, "init", "-q")
        git(plugin, "add", "-A")
        git(plugin, "commit", "-q", "-m", "plugin")
        rec = {"id": self.LEASE, "provider": "scaleway", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "server_id": "srv-1", "name": "deepqa-%s-abcd" % self.run_id,
               "ip": "203.0.113.9", "ssh_user": "ubuntu", "purpose": PURPOSE, "engine": "ssh", "surface": "security", "created_at": "2026-12-18T10:00:00Z",
               "deadline_at": lease.iso(time.time() + 3600), "deleted_at": None, "prepared_at": "2026-12-18T10:20:00Z"}
        lease.save_record(self.root, rec)
        state_home = base / "state"
        state_home.mkdir()
        self.environ["XDG_STATE_HOME"] = str(state_home)                      # the key file of the state home vouches for the address of the record (`remote._vouched`)
        lease.write_env_file(self.root, {**rec, "price_per_hour": 0.077, "fee": 0.0, "min_hours": 1, "trusted_id": False}, "scw-secret-demo", "project-demo", self.environ)
        for patcher in (mock.patch.object(remote, "SPAWN", self.spawn), mock.patch.object(lease, "PUSH", self.push), mock.patch.object(remote, "PLUGIN_ROOT", plugin)):
            patcher.start()
            self._stack.callback(patcher.stop)
        return self

    def __exit__(self, *exc: object) -> None:
        self._stack.close()

    def _env(self) -> Dict[str, str]:
        return {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}

    def spawn(self, argv: Sequence[str], **kwargs: Any) -> "subprocess.Popen[bytes]":
        self.spawns.append(list(argv))
        assert argv[0] == "ssh", argv
        return subprocess.Popen(["/bin/bash", "-c", argv[-1]], cwd=str(self.home), env=self._env(), stdin=kwargs.get("stdin"), stdout=kwargs.get("stdout"), stderr=kwargs.get("stderr"))

    def push(self, tar_argv: Sequence[str], ssh_argv: Sequence[str], timeout: float, env: Mapping[str, str]) -> Tuple[int, str]:
        self.spawns.append(list(ssh_argv))
        producer = subprocess.Popen(list(tar_argv), stdout=subprocess.PIPE)
        try:
            done = subprocess.run(["/bin/sh", "-c", ssh_argv[-1]], stdin=producer.stdout, cwd=str(self.home), env=self._env(), capture_output=True)
        finally:
            producer.stdout.close()
            producer.wait()
        return (done.returncode, done.stderr.decode()[-200:]) if done.returncode else (0, "")

    def cli(self) -> RemoteCli:
        return RemoteCli(self.root, self.environ, self.LEASE, in_process=True)

    def core(self, steps: Steps, root: Path, work: Optional[Callable[[Session, Commands], None]] = None) -> Session:
        """`core_session` against this fake, without the login-shell step (see `core_session`). `work` is the stand-in for the engine part (`web_project_work`)."""
        return core_session(self.cli(), steps, root, self.LEASE, shell_check=False, work=work)

    def run_folder(self, run_id: str) -> Path:
        """The run's folder on the fake machine."""
        return self.home / "deep-qa-run" / self.LEASE / "project" / ".deep-qa" / "runs" / run_id

    def web_project_work(self, steps: Steps) -> Callable[[Session, Commands], None]:
        """The free half of the web fixture steps: the run folder of the fake machine gets the layout that `pw_project.py init` and a test leave (`write_web_project`), so the pull of the
        local-only seam meets what the live pull meets (a link to the provisioned install inside the run folder) and fails the same way."""
        def work(session: Session, commands: Commands) -> None:
            with steps("web-project"):
                write_web_project(self.run_folder(session.remote_run), self.home / "tools" / "web-node")
        return work


# ---------------------------------------------------------------- the layout the web steps leave in a run folder

def write_web_project(folder: Path, install: Path) -> None:
    """`runs/<run>/web/project` as `pw_project.py init` leaves it (the asset files, `package.json`, `specs/`, `results/`, the `project.json` of `web/`) with one spec and one result, and
    `node_modules` as a link to `install/node_modules`, a folder outside the run folder (the provisioned `web-node` install)."""
    import pw_project
    (install / "node_modules" / "pkg").mkdir(parents=True, exist_ok=True)
    (install / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n")
    project = folder / "web" / "project"
    (project / "specs").mkdir(parents=True, exist_ok=True)
    (project / "results").mkdir(exist_ok=True)
    for name in pw_project.ASSET_FILES:
        shutil.copyfile(str(pw_project.ASSETS / name), str(project / name))
    (project / "package.json").write_text('{"private": true}\n')
    (project / "specs" / "home.spec.ts").write_text("// demo spec\n")
    (project / "results" / "report.json").write_text("{}\n")
    (folder / "web" / pw_project.META_FILE).write_text('{"schema": "%s", "base_url": "http://%s:40001"}\n' % (pw_project.META_SCHEMA, LOOPBACK))
    link = project / "node_modules"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(install / "node_modules")


def links_under(folder: Path) -> List[str]:
    """Every symbolic link below `folder`, as paths relative to it (a pulled run holds none: the pull never creates one)."""
    found = []
    for here, dirs, files in os.walk(str(folder)):
        found.extend(os.path.relpath(os.path.join(here, name), str(folder)) for name in dirs + files if os.path.islink(os.path.join(here, name)))
    return sorted(found)


# ---------------------------------------------------------------- the deadline of a lease (a session that is killed after create ends deleted by it)

def check_deadline(rec: Mapping[str, Any], ttl_minutes: int, timer_active: Callable[[str], bool]) -> str:
    """The deadline armed at create: the record names how (`systemd-run:` or `sleeper:`), the deadline is exactly `lease.deadline_seconds(ttl)` after the order, and a systemd timer is active.
    What it returns names the way; a failure is a `StepFailed`. That the timer then deletes the machine is proven by `test_live_deadline.py` (the shortest lease, about 35 minutes, its own
    process); this test does not wait for it a second time."""
    how = str(rec.get("deadline_how") or "")
    if not how.startswith(("systemd-run:", "sleeper:")):
        raise StepFailed("step 'deadline': the lease has no deadline armed (deadline_how=%r)" % how.split(":")[0])
    created, deadline = lease.parse_stamp(rec.get("created_at")), lease.parse_stamp(rec.get("deadline_at"))
    if created is None or deadline is None or round(deadline - created) != lease.deadline_seconds(ttl_minutes):
        raise StepFailed("step 'deadline': the deadline is not %d s after the order" % lease.deadline_seconds(ttl_minutes))
    if how.startswith("systemd-run:") and not timer_active(lease.unit_name(str(rec.get("id")))):
        raise StepFailed("step 'deadline': the deadline timer of the lease is not active")
    return how.split(":")[0]


def survivors(machines: Sequence[Mapping[str, Any]], run_id: str) -> List[Mapping[str, Any]]:
    """What a sweep lists for this run. A killed session leaves exactly these behind; the next process finds them by the run's tags and deletes them (`LeaseSession.cleanup`)."""
    return [m for m in machines if isinstance(m, dict) and m.get("run_id") == run_id]


# ---------------------------------------------------------------- the steps that need only a shell and the plugin: the same code with a machine and with the fake seam

class Session:
    """What `core_session` returns."""

    def __init__(self) -> None:
        self.remote_run = ""
        self.pull: Dict[str, Any] = {}
        self.status: Dict[str, Any] = {}
        self.shell = ""


def core_session(cli: RemoteCli, steps: Steps, root: Path, lease_id: str, *, work: Optional[Callable[[Session, Commands], None]] = None, shell_check: bool = True) -> Session:
    """push, the login shell, the remote run and its confirmation, status, `work`, the report, pull: the part of RS2 to RS5 that needs no Docker. `work(session, commands)` is the
    engine part (the live run's fixtures); the fake seam passes none. `shell_check=False` leaves out the login-shell step: the fake seam's "machine" is this machine, whose account entry
    says nothing about a leased one (the fake runs `/bin/bash` itself), so only the live run checks it."""
    out = Session()
    base = Commands("")
    with steps("push"):
        need(cli.push(root), "push")
    if shell_check:
        with steps("login-shell"):
            lines = need(cli.exec(base.shell_check()), "login-shell").stdout.strip().splitlines()
            out.shell = lines[-1] if lines else ""
            if out.shell != "bash":
                raise StepFailed("step 'login-shell': the machine's login shell is %r, not bash (remote.py exec sends `exec -- WORDS`)" % out.shell)
    with steps("remote-run"):
        out.remote_run = str(last_json(need(cli.exec(base.new_run(lease_id)), "remote-run").stdout).get("run_id") or "")
        if paths.RUN_ID_RE.fullmatch(out.remote_run) is None:
            raise StepFailed("step 'remote-run': no run id came back")
    commands = Commands(out.remote_run)
    with steps("confirm-scope"):
        need(cli.exec(commands.confirm()), "confirm-scope")
    with steps("status"):
        out.status = last_json(need(cli.status(), "status").stdout)
    failures: List[StepFailed] = []
    if work is not None:
        try:
            work(out, commands)
        except StepFailed as exc:                                                                           # the report and the pull still run: what the run left is the evidence of the failure
            failures.append(exc)
    try:
        with steps("report"):
            need(cli.exec(commands.report()), "report")
    except StepFailed as exc:
        failures.append(exc)
    try:
        with steps("pull"):
            done = need(cli.pull(out.remote_run), "pull")
            out.pull = last_json(done.stdout)
            ledger_ok = bool(isinstance(out.pull.get("ledger"), dict) and out.pull["ledger"].get("ok"))
            if not (out.pull.get("complete") and ledger_ok):
                raise StepFailed("step 'pull': the pulled run is not complete or its ledger does not verify")
            folder = root / str(out.pull.get("dir") or "x")
            if not folder.is_dir() or not any(folder.rglob("report.md")):
                raise StepFailed("step 'pull': the pulled run has no report.md")
            skipped = out.pull.get("skipped") or []
            if skipped or out.pull.get("skipped_total"):                                                   # the pull leaves the derived folders out at the source: anything it had to skip is a new kind of entry
                raise StepFailed("step 'pull': the pull skipped %s entr%s that %s not a plain file or folder: %s" % (out.pull.get("skipped_total") or len(skipped), "y" if len(skipped) == 1 else "ies",
                                 "is" if len(skipped) == 1 else "are", ", ".join("%s (%s)" % (e.get("path"), e.get("kind")) for e in skipped[:5] if isinstance(e, dict)) or "?"))
            held = links_under(folder)
            if held:
                raise StepFailed("step 'pull': the pulled run holds a link (%s)" % ", ".join(held[:5]))
    except StepFailed as exc:
        failures.append(exc)
    if len(failures) == 1:
        raise failures[0]
    if failures:
        raise StepFailed("%d failures:\n%s" % (len(failures), "\n".join("- " + str(f) for f in failures)))
    return out


# ---------------------------------------------------------------- the engine part of the live run: the fixtures, on the machine's loopback

def make_work(cli: RemoteCli, steps: Steps) -> Callable[[Session, Commands], None]:
    """The part of the run that needs the machine's Docker: install the pinned tools, bring the sandbox up (its publisher opens ports on the machine's loopback only), the plugin's own web
    fixture (Playwright), the API fixture (Hurl), the http MCP fixture target and the Mini App page (a browser), then the sandbox down and a check that no Docker object of ours is left
    there. The sandbox goes down in a `finally`, whatever failed."""

    def ex(step: str, argv: Sequence[str], timeout: float = 1800.0, ok: Sequence[int] = (0,)) -> "subprocess.CompletedProcess[str]":
        return need(cli.exec(argv, timeout=timeout), step, ok=ok)

    def work(session: Session, cmds: Commands) -> None:
        with steps("install-tools"):
            for tool in TOOLS:
                ex("install-" + tool, cmds.install(tool), timeout=3600.0)
        with steps("chromium-libraries"):
            if ex("chromium-libraries", cmds.lib_check()).stdout.strip():
                ex("chromium-libraries-apt", cmds.apt_libs(), timeout=1800.0)
                left = ex("chromium-libraries", cmds.lib_check()).stdout.strip()
                if left:
                    raise StepFailed("step 'chromium-libraries': libraries are still missing: %s" % left[:300].replace("\n", "; "))
        up, failure = False, None
        try:
            with steps("sandbox-up"):
                ex("sandbox-up", cmds.up(), timeout=3600.0)
                up = True
            with steps("ports"):
                ports = parse_ports(ex("ports", cmds.ports()).stdout)
            base = {name: "http://%s:%d" % (LOOPBACK, port) for name, port in ports.items()}

            def web_fixture() -> None:
                with steps("web-fixture"):
                    ex("web-fixture-init", cmds.pw_init(base["web"]))
                    ex("web-fixture-spec", cmds.copy_spec("web-fixture.spec.ts"))
                    ex("web-fixture-node", cmds.add_node())
                    ex("web-fixture-flow", cmds.add_flow("web-fixture"))
                    ran = ex("web-fixture-test", cmds.pw_test("web-fixture"), timeout=900.0, ok=(0, 1))      # 1: the spec failed; the attempt below says it
                    attempt = (last_json(ran.stdout).get("attempts") or [{}])[0]
                    if attempt.get("exit") != 0:
                        raise attempt_failure("web-fixture", "the Playwright run", ran, attempt.get("exit"))

            def api_fixture() -> None:
                with steps("api-fixture"):
                    ran = ex("api-fixture", cmds.hurl(base["api"]), timeout=900.0)
                    reply = last_json(ran.stdout)
                    if reply.get("exit") != 0:
                        raise attempt_failure("api-fixture", "Hurl", ran, reply.get("exit"))

            def mcp_target() -> None:
                with steps("mcp-http-target"):
                    first: Optional[BaseException] = None
                    try:
                        ex("mcp-up", cmds.mcp_up(), timeout=900.0)
                        inventory = cli.exec(cmds.mcp_inventory(), timeout=900.0)                    # not `ex`: a failed inventory's summary says why, and the check prints it
                        check_inventory(inventory, cli.exec(cmds.mcp_tools_file(), timeout=120.0))
                        for klass in ("auth-boundary", "dns-rebinding"):
                            ex("mcp-probe-" + klass, cmds.mcp_probe(klass), timeout=900.0)
                    except BaseException as exc:
                        first = exc
                        raise
                    finally:
                        try:
                            ex("mcp-down", cmds.mcp_down(), timeout=600.0)
                        except StepFailed as down:
                            if first is None:
                                raise
                            if isinstance(first, StepFailed):                                         # the root cause stays first and is the error that goes on; the teardown's failure is added to it
                                first.args = ("%s; and mcp-down also failed: %s" % (first, down),)
                            else:
                                steps.say("mcp-down also failed: %s" % down)

            def mini_app() -> None:
                with steps("mini-app"):
                    ex("mini-app-write", cmds.miniapp_write(base["miniapp"]), timeout=600.0)
                    ex("mini-app-flow", cmds.add_flow("tg-miniapp-direct-link"))
                    ran = ex("mini-app-test", cmds.pw_test("tg-miniapp-direct-link"), timeout=900.0)
                    attempt = (last_json(ran.stdout).get("attempts") or [{}])[0]
                    if attempt.get("exit") != 0:
                        raise attempt_failure("mini-app", "the browser run", ran, attempt.get("exit"))
                    ex("mini-app-collect", cmds.miniapp_collect(), timeout=600.0)

            problems: List[str] = []
            for target_step in (web_fixture, api_fixture, mcp_target, mini_app):                      # independent of each other: one that fails does not hide the rest
                try:
                    target_step()
                except StepFailed as exc:
                    problems.append(str(exc))
            if problems:
                raise StepFailed("%d target step%s failed:\n- %s" % (len(problems), "" if len(problems) == 1 else "s", "\n- ".join(problems)))
        except BaseException as exc:
            failure = exc
            raise
        finally:
            if up:
                try:
                    with steps("sandbox-down"):
                        ex("sandbox-down", cmds.down(), timeout=900.0)
                        left = {kind: ex("objects-" + kind, cmds.objects(kind)).stdout.split() for kind in ("container", "network", "volume")}
                        found = ["%s %s" % (kind, name) for kind, names in left.items() for name in names]
                        counts = last_json(need(cli.status(), "status-after-down").stdout).get("containers") or {}
                        if found or counts.get("run") or counts.get("tool"):
                            raise StepFailed("step 'sandbox-down': Docker objects of ours are left on the machine: %s" % ", ".join(found[:8] or ["%s" % counts]))
                except StepFailed as exc:
                    if failure is None:
                        raise
                    steps.say("the sandbox cleanup also failed: %s" % exc)

    return work
