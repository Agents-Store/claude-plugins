"""What the dynamic scanner wrappers (`zap_cmd.py`, `nuclei_cmd.py`) share: the route to a target, the container's cleanup and
the outcomes of a guarded run.

Every scanner container gets exactly one route to a target:

- a local target (a loopback address that is one of the run's sandbox ports) is reached through the run's forwarder,
  `--network container:qa-<run>-fwd`, with no proxy;
- any other host goes through the run's egress proxy: `egress.allowed_for` keeps the `host:port` pairs the guard allows for the
  action class, `egress.start` starts Squid for exactly those, and the container joins `qa-<run>_egress_in` with its own proxy
  setting pointing at `qa-<run>-egress:3128`.

`session` starts the proxy of a staging route, hands out the network, and in one `finally` removes the run's container of that
tool by its labels (when the run did not end by itself) and then the proxy with its two networks: a network that a container
still uses cannot be removed, so the order is part of the contract. Library module, no command line.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import contextlib
from pathlib import Path
from typing import Any, Dict, Iterator, Mapping, Optional, Sequence

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from masking import plain_text  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
import egress  # noqa: E402
import qa_guard  # noqa: E402
import sandbox  # noqa: E402
import static_scan  # noqa: E402

LOOPBACK_NAMES = (sandbox.LOOPBACK, "localhost")
GUARD_CODES = (124, 125, 126, 127)
# exit code -> (status printed, status of the ledger note, why)
GUARD_OUTCOMES = {124: ("timeout", "failed", "timed out"),
                  125: ("refused", "refused", "refused by the guard, or the container could not be started"),
                  126: ("failed", "failed", "the command could not be executed"),
                  127: ("failed", "failed", "the command was not found")}


class Route:
    """How the container reaches the target: `sandbox` (the run's forwarder) or `staging` (the egress proxy)."""

    def __init__(self, kind: str, network: str, proxy: Optional[str], allowed: Sequence["egress.Allowed"] = ()) -> None:
        self.kind, self.network, self.proxy, self.allowed = kind, network, proxy, list(allowed)


def judge_for(root: Path, run_id: str):
    """The guard's own judge for this run: what it allows is what the egress proxy lets through."""
    return qa_guard.Judge(root, qa_guard.load_state(root), run_id, None)


def choose_route(root: Path, run_id: str, scope: object, urls: Sequence[str], action_class: str, judge: Any) -> Route:
    """Where `urls` (the target first, then any others of the same origin) can be reached from: the sandbox when the target is
    a loopback port of the run's own sandbox, else the egress proxy for exactly the pairs `judge` allows for `action_class`.
    Stop 4 when there is no route; a loopback address that is not the sandbox's is never reached (it would be this host's)."""
    _scheme, host, port = cmdkit.origin_of(urls[0], "the target")
    if host in LOOPBACK_NAMES:
        try:
            ports = sandbox.published_ports(root, run_id)
        except sandbox.SandboxError as exc:
            raise Stop(5, str(exc))
        if ports is None or port not in ports:
            raise Stop(4, "active scans of a loopback address run only against a port of the run's own sandbox "
                          "(sandbox.py up first); this host's other services are not a target")
        return Route("sandbox", "container:" + sandbox.forwarder_name(run_id), None)
    allowed = egress.allowed_for(scope, list(urls), action_class, judge)
    if not any(a.host == host and a.port == port for a in allowed):
        raise Stop(4, "the guard does not allow %s for %s (an ownership proof, an approval or the scope's classes are "
                      "missing), or it is an IP literal, which the proxy never serves" % (plain_text(host, 80), action_class))
    return Route("staging", egress.network_in(run_id), "http://%s:%d" % (egress.proxy_name(run_id), egress.PORT), allowed)


class Session:
    """The network a scanner container joins, and the exit code of its guarded run once it ended (None until then)."""

    def __init__(self, network: str) -> None:
        self.network = network
        self.code: Optional[int] = None


@contextlib.contextmanager
def session(root: Path, run_id: str, route: Route, *, lock: dict, runner: Any, tool: str) -> Iterator[Session]:
    """Start the egress proxy of a staging route (Stop 4 when it does not start), yield a `Session`, and clean up.

    When the block ends without a result (`session.code` is None: the runner raised) or with the guard's timeout (124) the
    run's container of `tool` is removed by its labels first (it may still be scanning, and a network that a container uses
    cannot be removed); then the proxy and its networks go, whatever the result."""
    current = Session(route.network)
    proxy_started = False
    try:
        if route.kind == "staging":
            try:
                started = egress.start(root, run_id, route.allowed, lock=lock, runner=runner)
            except egress.EgressError as exc:
                raise Stop(4, "the egress proxy did not start: %s" % plain_text(str(exc), 300))
            proxy_started = True
            current.network = started.network
        yield current
    finally:
        if current.code is None or current.code == 124:
            sandbox.remove_tool_containers(root, run_id, runner, tool=tool)
        if proxy_started:
            egress.stop(root, run_id, runner)


def labels(run_id: str, tool: str) -> Dict[str, str]:
    return {sandbox.LABEL: run_id, sandbox.TOOL_LABEL: tool}


def guard_env(environ: Mapping[str, str]) -> Dict[str, str]:
    """The environment of the guard child: the caller's whole one, as the guard reads `${VAR}` of a scope `match` from it. The
    container gets only what `docker_argv` and the private file name."""
    env = dict(environ)
    env["DO_NOT_TRACK"] = "1"
    return env


def note(root: Path, run_id: str, detail: Mapping[str, object]) -> None:
    """The ledger note of one attempt, written through the guard; Stop with the guard's own code when it cannot be written."""
    try:
        static_scan._note(root, run_id, dict(detail))
    except static_scan.Stop as exc:
        raise Stop(exc.code, exc.message)
