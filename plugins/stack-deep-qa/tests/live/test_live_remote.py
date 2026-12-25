"""One remote session end to end, on one rented Docker host (plan 6, task 9), and the same steps with no machine.

It proves, in one lease of at most EUR 2: create, prepare (the Docker host's own setup), push and run (`remote.py push`, `exec`, `status`, `pull`); the plugin's own web fixture (the
Playwright fixture of web-qa against a demo shop) and API fixture (Hurl against a demo API); the http MCP fixture target (`mcp_cmd.py up`, `inventory` and the `auth-boundary`
and `dns-rebinding` probes: the checks that waited for a publisher since plan 5); the Mini App page in a browser (`tg_miniapp.py`, the stubbed Telegram client: the `@tma.js/sdk`
boot path stays pending, it is not run here); the report, the pull and the delete and sweep. Every server listens on the machine's loopback or on gateway-less networks there,
never on this machine. Before and after the run it checks that this machine opened no socket in this process tree, that no container of this run (label `deep-qa.run=<run id>`) publishes
a port here, that no Docker object of this run is left here (the server is shared: another session's objects are not compared) or any of ours on the machine, and that the doctor's
`no_open_port` row, the one overall check, is `ok` before and after. The after-check, the delete and the final sweep run whatever failed (the original error propagates, the after-check
problems are printed beside it), and SIGTERM and SIGHUP (a background run that is killed or loses its terminal) become `KeyboardInterrupt`, so a kill still runs them.

The live command, from `plugins/stack-deep-qa` (it orders a machine and spends money; the owner's yes comes first, and this is never part of a default run):

    DEEP_QA_LIVE=1 DEEP_QA_LIVE_LEASE=1 \\
    SCW_ACCESS_KEY=... SCW_SECRET_KEY=... SCW_DEFAULT_PROJECT_ID=... \\
    DEEP_QA_SSH_KEY=/path/to/private-key \\
    python3 -B -m unittest discover -s tests/live -p test_live_remote.py -v

`DEEP_QA_SSH_KEY` is a private key whose `.pub` is registered in the Scaleway project. Optional: `DEEP_QA_LIVE_REMOTE_MINUTES` (the planned minutes and the lease's deletion deadline, 30 to 720,
default 90), `DEEP_QA_LIVE_REMOTE_CAP_EUR` (lowers the cap of EUR 2, never raises it), `DEEP_QA_LIVE_ZONE`, `DEEP_QA_TOOLS_DIR`.

The price rule: before it orders, the test prints the offer's hourly price, the planned minutes and the cap, and refuses (a failure, nothing ordered) when price x minutes, the first
started hour or the lease's reserve is over the cap. The lease's own deadline (a systemd timer armed at create) is the planned minutes, so the worst case is the plan. At the end it
prints the elapsed minutes and a cost estimate (an estimate: Scaleway's invoice is the figure).

A session that is killed after create still ends deleted, three ways, each proved where it can be: the cleanup is registered before the order (`lease_harness.leased`, tested on fakes
in `test_lease_harness.py` and `test_remote_live_helpers.py`: an interrupt inside `create` still deletes); the deadline timer is armed and active (checked here, and its firing, the
machine gone at the deadline, is `test_live_deadline.py`: no second 35-minute wait); and a new process, which knows nothing of this one, finds the machine by the run's tags with
`lease.py sweep` and deletes it (checked here: the sweep of a fresh session lists the machine, as not overdue, before the delete; `test_lease.py` holds `sweep --delete` of an overdue one).

`DEEP_QA_LIVE=1 DEEP_QA_LIVE_LOCAL_ONLY=1` (development, free, no machine): the cost gate on a stand-in offer, every command line of the live run checked against the parser of its script,
the project, the scope and the flows, then push, the remote run, its confirmation, status, the report and pull against a local shell that stands in for the machine
(`remote_live.FakeRemote`; the login-shell check is live-only: that local shell says nothing of a leased one). Nothing is ordered, no ssh starts, no port opens. Without any variable every test here skips.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lease_harness as lh  # noqa: E402
import remote_live as rl  # noqa: E402

import state  # noqa: E402


def local_only() -> bool:
    return os.environ.get(lh.LIVE_ENV) == "1" and os.environ.get(rl.LOCAL_ONLY_VAR) == "1"


def local_checks(case: unittest.TestCase, root: Path, run_id: str) -> None:
    """The free half: everything that a plugin script can check about the live run's inputs without an engine or a port, run on this machine."""
    import api_cmd
    import app_model
    import flows
    import pw_project
    import tg_miniapp
    from helpers import run_main
    commands = rl.Commands(run_id)
    names = rl.validate_all(commands)
    case.assertEqual(len(names), len(commands.validated()))
    case.assertEqual(api_cmd.check_hurl((root / "hurl" / "items.hurl").read_text(encoding="utf-8")), "observe")
    case.assertEqual(pw_project.refused_token((root / "specs" / "web-fixture.spec.ts").read_text(encoding="utf-8")), None)
    done = run_main(app_model, *commands.add_node()[2:], cwd=root)
    case.assertEqual(done.returncode, 0, done.stderr)
    for flow in ("web-fixture", "tg-miniapp-direct-link"):
        done = run_main(flows, *commands.add_flow(flow)[2:], cwd=root)
        case.assertEqual(done.returncode, 0, (flow, done.stderr))
    done = run_main(tg_miniapp, *commands.miniapp_write("http://%s:40001" % rl.LOOPBACK, dry_run=True)[2:], cwd=root)        # the scope's host target covers the sandbox's dynamic port
    case.assertEqual(done.returncode, 0, done.stderr)
    case.assertEqual(json.loads(done.stdout.strip().splitlines()[-1])["dropped"], 0)


class RemoteLocalOnly(unittest.TestCase):
    def test_the_remote_steps_run_against_the_fake_ssh_seam(self):
        if not local_only():
            self.skipTest("development only: DEEP_QA_LIVE=1 DEEP_QA_LIVE_LOCAL_ONLY=1 runs the free half of the remote session")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        rl.build_project(root)
        state.init_state(root)
        run_id = state.new_run(root, "standard")
        lh.write_scope(root, run_id, rl.scope_text(rl.CAP_MAX_EUR))
        offer = {"name": "EM-DEMO-1", "zone": "fr-par-2", "eur_per_hour": 0.4, "fee": 0.0}
        for line in rl.cost_gate(offer, rl.DEFAULT_MINUTES, rl.CAP_MAX_EUR):
            sys.stderr.write("[remote-live] %s\n" % line)
        before = rl.take_snapshot(root, run_id=run_id)
        local_checks(self, root, run_id)
        steps = rl.Steps()
        with rl.FakeRemote(root, run_id) as fake:
            session = fake.core(steps, root, work=fake.web_project_work(steps))                       # the run folder holds the web project's layout, `node_modules` link included
        self.assertEqual(steps.names(), ["push", "remote-run", "confirm-scope", "status", "web-project", "report", "pull"])
        started = [word for argv in fake.spawns for word in argv if re.search(r"sandbox\.py|docker\s+(?:run|compose|create|start|exec)\b", word)]
        self.assertEqual(started, [])                                                      # local-only brings no sandbox and no container up (`status` only lists with `docker ps`): no port opens on this machine
        self.assertEqual((session.pull["left_out"], session.pull["skipped"]), (["web/project/node_modules"], []))
        pulled = root / session.pull["dir"]
        self.assertTrue((pulled / "web/project/specs/home.spec.ts").is_file())
        self.assertEqual(rl.links_under(pulled), [])
        after = rl.take_snapshot(root, run_id=run_id)
        self.assertEqual(after.new_since(before), [])
        sys.stderr.write("[remote-live] local-only run ok: %s (left out of the pull: %s)\n" % (", ".join(steps.names()), ", ".join(session.pull["left_out"]) or "nothing"))


def run_remote(session, steps: "rl.Steps", env) -> "rl.Session":
    """push, the remote run, the engine part and the pull, through `remote.py` against the leased machine."""
    cli = rl.RemoteCli(session.root, lh.tool_environment(env), str(session.lease_id))
    return rl.core_session(cli, steps, session.root, str(session.lease_id), work=rl.make_work(cli, steps))


def run_live(case: unittest.TestCase, session, env, offer, minutes: int, *, take=rl.take_snapshot, fresh=lh.LeaseSession, remote=run_remote) -> None:
    """The ordered run, given a session whose cleanup is already registered. Order: preflight, create, verify, deadline, prepare, remote; then, whatever happened, delete, the final sweep and
    the check of this machine (`take` is `rl.take_snapshot`; a test passes a fake). SIGTERM and SIGHUP become `KeyboardInterrupt` for the duration, so a kill still runs the cleanup, and the
    cleanup itself ignores them. After a failure the after-check problems go to stderr and the original error propagates; after a clean run they fail the test."""
    steps = rl.Steps()
    started = time.monotonic()
    ok = False
    outcome = {"left": []}
    problems = []
    with rl.signals_as_interrupts():
        before = take(session.root, run_id=session.run_id)
        try:
            with steps("preflight"):
                if before.doctor != "ok":
                    raise rl.StepFailed("step 'preflight': the doctor's no_open_port row is %r before the run" % before.doctor)
                first = session.sweep()
                if first.get("_exit") not in (0, None) or rl.survivors(first.get("machines", []), session.run_id):
                    raise rl.StepFailed("step 'preflight': the first sweep failed or already lists a machine of this run")
                sys.stderr.write("[remote-live] first sweep: %d machine(s) of this plugin listed, none of this run\n" % len(first.get("machines", [])))
            with steps("create"):
                session.create(minutes, env.get(lh.ZONE_VAR), purpose=rl.PURPOSE)
            steps.hide = session.forbidden_values()
            with steps("verify-ours"):
                session.verify_ours()
            with steps("deadline-armed"):
                way = rl.check_deadline(session.record(), minutes, session.timer_active)
                other = fresh(session.root, session.run_id, env)                                  # what a new process after a kill sees: only the records and the provider
                found = rl.survivors(other.sweep().get("machines", []), session.run_id)
                if len(found) != 1 or found[0].get("overdue"):
                    raise rl.StepFailed("step 'deadline-armed': a fresh sweep does not list the machine once, before its deadline")
                sys.stderr.write("[remote-live] deadline armed by %s; a fresh process finds the machine by the run's tags\n" % way)
            with steps("prepare"):
                session.prepare(rl.PURPOSE)
            result = remote(session, steps, env)
            sys.stderr.write("[remote-live] remote run %s pulled to %s\n" % (result.remote_run, result.pull.get("dir")))
            ok = True
        finally:
            with rl.signals_held():
                def deleted() -> None:
                    if session.delete() == "failed":
                        raise rl.StepFailed("step 'delete': the lease's delete failed (the final sweep still looks)")

                def swept() -> None:
                    outcome["left"] = session.sweep_until_clear()
                for name, action in (("delete", deleted), ("final-sweep", swept)):            # the final sweep runs whatever the delete did
                    try:
                        with steps(name):
                            action()
                    except Exception as exc:
                        problems.append(str(exc))
                if outcome["left"]:
                    problems.append("a machine of this run is still listed after the delete")
                try:
                    problems += take(session.root, run_id=session.run_id).new_since(before)       # also after a failure: this machine must be as it was
                except Exception as exc:
                    problems.append("the check of this machine after the run failed: %s" % exc)
                elapsed = time.monotonic() - started
                sys.stderr.write("[remote-live] elapsed %.1f minutes, cost estimate EUR %.2f (an estimate; the invoice is the figure)\n" % (elapsed / 60.0, rl.estimate_eur(offer, elapsed)))
                if not ok:                                                                    # an error is in flight: report beside it, never instead of it
                    for line in problems:
                        sys.stderr.write("[remote-live] after the failed run: %s\n" % line)
    if problems:
        case.fail("; ".join(problems))
    sys.stderr.write("[remote-live] this machine after the run: no new socket, no publishing container, no object of ours, doctor no_open_port ok\n")


class RemoteLive(unittest.TestCase):
    def test_one_remote_session_end_to_end(self):
        if local_only():
            self.skipTest("local-only mode orders nothing: the paid test is not run beside the fake-seam test")
        env = os.environ
        offer = lh.require_lease(self, env, purpose=rl.PURPOSE)             # skips without the environment or when nothing is in stock; reads only
        try:
            minutes, cap = rl.planned_minutes(env), rl.cap_eur(env)
            for line in rl.cost_gate(offer, minutes, cap):
                sys.stderr.write("[remote-live] %s\n" % line)
        except rl.CostRefused as exc:
            self.fail(str(exc))
        names = rl.validate_all(rl.Commands("20261219-000000-aaaa"))          # every command line parses, before anything is ordered
        sys.stderr.write("[remote-live] %d command lines checked against their parsers\n" % len(names))
        session = lh.leased(self, ttl_minutes=minutes, environ=env, purpose=rl.PURPOSE, budget=cap, scope=rl.scope_text(cap), project=lambda folder: rl.build_project(folder))
        run_live(self, session, env, offer, minutes)


if __name__ == "__main__":
    unittest.main()
