"""A production active scan or write is reachable through a granted approval (plan 3 task 14).

The guard asks (`approval-required`) for an action on a production target until the human has granted one for the flow, the target and
the class. The wrappers used to pass no flow, so every production run ended in exit 4 whatever the human granted. `--flow FLOW` on each
dynamic wrapper reaches the guard's judge and the guarded command; a missing, expired or foreign approval changes nothing, and neither
does a flow without one. No fake judge: the real `qa_guard.Judge` of a confirmed scope with an ownership proof judges real dry-run commands."""
from __future__ import annotations

import contextlib
import io
import json
import os
import time
from unittest import mock

from helpers import *  # noqa: F401,F403
import api_cmd
import approvals
import common
import dast_cmd
import nuclei_cmd
import ownership
import paths
import provision
import qa_guard
import role_matrix
import scanrun
import test_dast_cmd as dc
import zap_cmd

RUN = dc.RUN
PROD = "http://shop.example.test"
FLOW = "checkout"
OWNER_TOKEN = "deep-qa-example-token"
SCOPE = """version: 1
project: acme-shop
capability_level: L2
lease_budget_eur: 0
targets:
  - id: local-ip
    kind: host
    match: 127.0.0.1
    env: local
    classes: [observe, mutate, active-scan, exploit]
    rate: {rps: 5, burst: 10}
  - id: prod
    kind: host
    match: shop.example.test
    env: production
    classes: [observe, mutate, active-scan]
    rate: {rps: 5, burst: 10}
    ownership: {method: well-known, token: %s}
roles:
  - name: alice
    token: ${DEEP_QA_ALICE_TOKEN}
""" % OWNER_TOKEN


class ProductionApproval(dc.Replay):
    def setUp(self):
        super().setUp()
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)
        (self.root / "openapi.json").write_text((PLUGIN / "tests/fixtures/api/openapi.json").read_text())
        (self.root / "post.hurl").write_text((PLUGIN / "tests/fixtures/hurl/post.hurl").read_text())
        (self.root / "ok.hurl").write_text((PLUGIN / "tests/fixtures/hurl/ok.hurl").read_text())
        (self.root / "urls.txt").write_text(PROD + "/\n")
        confirm_scope(self.root, RUN)
        proof = ownership.Proof(target_id="prod", method="well-known", ok=True, checked_at=time.time(), match="shop.example.test",
                                token_sha256=ownership._sha256(OWNER_TOKEN), detail="test")
        ownership.save_proof(paths.cache_dir(self.root) / "ownership.json", proof)
        self.sha = qa_guard.need_scope(self.root).sha256

    def grant(self, cls="active-scan", flow=FLOW, run=RUN, target="prod"):
        return approvals.grant(paths.approvals_dir(self.root), run_id=run, target_id=target, action_class=cls, flow=flow,
                               answer="yes, this one flow on production", scope_sha256=self.sha)

    def dry(self, module, *args):
        """`(exit code, last printed JSON line or the whole output)` of `module.main` with `--dry-run` on the real judge."""
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for patch in (mock.patch.object(provision, "release_path", lambda name, lock, environ: self.templates),
                          mock.patch.dict(os.environ, dc.TOKENS), mock.patch("sys.stdout", out)):
                stack.enter_context(patch)
            rc = module.main(["--root", str(self.root), *args, "--dry-run"])
        text = out.getvalue().strip()
        return rc, (json.loads(text.splitlines()[-1]) if rc == 0 and text else text)

    def commands(self, *flow):
        """`{name: (module, args)}` of one production run of each dynamic wrapper, `flow` being `("--flow", "x")` or nothing."""
        cid = self.zap_candidate(oracle="zap-40018", uri=PROD + "/rest/search?q=a", param="q")
        return {
            "zap": (zap_cmd, ["zap", "--run", RUN, "--target", PROD + "/", *flow]),
            "nuclei": (nuclei_cmd, ["nuclei", "--run", RUN, "--target", PROD + "/", "--urls", "urls.txt", *flow]),
            "schemathesis": (api_cmd, ["schemathesis", "--run", RUN, "--target", PROD, "--spec", "openapi.json", *flow]),
            "cats": (api_cmd, ["cats", "--run", RUN, "--target", PROD, "--spec", "openapi.json", *flow]),
            "hurl": (api_cmd, ["hurl", "--run", RUN, "--target", PROD, "--file", "post.hurl", *flow]),
            "replay": (dast_cmd, ["replay", "--run", RUN, "--candidate", cid, *flow]),
        }

    @staticmethod
    def argv_of(printed):
        return printed["argv"] if isinstance(printed, dict) else printed

    # ---- the plumbing

    def test_the_judge_and_the_guarded_command_carry_the_flow(self):
        judge = scanrun.judge_for(self.root, RUN)
        self.assertIsNone(judge.flow)
        self.assertEqual(scanrun.judge_for(self.root, RUN, FLOW).flow, FLOW)
        base = common.guarded(self.root, PROD, "active-scan", RUN, "security", 100, ["tool"])
        self.assertNotIn("--flow", base)
        flowed = common.guarded(self.root, PROD, "active-scan", RUN, "security", 100, ["tool"], flow=FLOW)
        self.assertEqual(flowed[flowed.index("--flow") + 1], FLOW)
        self.assertLess(flowed.index("--flow"), flowed.index("--"))
        self.assertEqual(flowed[flowed.index("--") + 1:], ["tool"])
        with self.assertRaises(ValueError):
            common.guarded(self.root, PROD, "active-scan", RUN, "security", 100, ["tool"], flow="Not A Flow")

    def test_a_granted_approval_lets_the_judge_allow_and_nothing_else_changes(self):
        for cls in ("active-scan", "mutate"):
            self.assertEqual(scanrun.judge_for(self.root, RUN, FLOW).decide(PROD + "/", cls).reason, "approval-required", cls)
        self.grant("active-scan")
        flowed = scanrun.judge_for(self.root, RUN, FLOW)
        self.assertEqual((flowed.decide(PROD + "/", "active-scan").verdict, flowed.decide(PROD + "/", "active-scan").reason),
                         ("allow", "allowed"))
        self.assertEqual(flowed.decide(PROD + "/", "mutate").verdict, "ask")                       # another class: not granted
        self.assertEqual(scanrun.judge_for(self.root, RUN, "refund").decide(PROD + "/", "active-scan").verdict, "ask")    # another flow
        self.assertEqual(scanrun.judge_for(self.root, RUN).decide(PROD + "/", "active-scan").verdict, "ask")               # no flow
        self.assertEqual(scanrun.judge_for(self.root, "20261209-101500-abce", FLOW).decide(PROD + "/", "active-scan").verdict, "ask")
        self.assertEqual(flowed.decide("http://elsewhere.example.test/", "active-scan").verdict, "deny")                   # no scope, no approval
        self.assertEqual(flowed.decide(PROD + "/", "exploit").verdict, "deny")                      # the target does not list it

    # ---- every dynamic wrapper

    def test_without_a_flow_a_production_run_is_refused_as_before(self):
        self.grant("active-scan")
        self.grant("mutate")
        for name, (module, args) in self.commands().items():
            rc, shown = self.dry(module, *args)
            self.assertEqual(rc, 4, (name, shown))

    def test_a_flow_without_an_approval_changes_nothing(self):
        for name, (module, args) in self.commands("--flow", FLOW).items():
            rc, shown = self.dry(module, *args)
            self.assertEqual(rc, 4, (name, shown))
        self.grant("active-scan", flow="refund")                                                    # an approval of another flow
        self.grant("active-scan", target="local-ip")                                                # of another target
        for name, (module, args) in self.commands("--flow", FLOW).items():
            self.assertEqual(self.dry(module, *args)[0], 4, name)

    def test_a_granted_approval_lets_each_wrapper_run_and_the_guard_gets_the_flow(self):
        self.grant("active-scan")
        self.grant("mutate")
        judge = scanrun.judge_for(self.root, RUN, FLOW)
        for name, (module, args) in self.commands("--flow", FLOW).items():
            rc, shown = self.dry(module, *args)
            self.assertEqual(rc, 0, (name, shown))
            argv = self.argv_of(shown)
            guard = argv[:argv.index("--")]
            self.assertEqual(guard[guard.index("--flow") + 1], FLOW, name)
            # the real gate of the guard, with the same flow, lets the command through
            refusal = qa_guard._gate(judge, argv[argv.index("--") + 1:], guard[guard.index("--target") + 1], guard[guard.index("--class") + 1])[0]
            self.assertIsNone(refusal, (name, refusal))

    def test_the_guarded_command_without_a_flow_is_refused_by_the_gate(self):
        self.grant("active-scan")
        judge = scanrun.judge_for(self.root, RUN)
        refusal = qa_guard._gate(judge, ["tool"], PROD + "/", "active-scan")[0]
        self.assertEqual((refusal["verdict"], refusal["reason"]), ("ask", "approval-required"))

    def test_an_expired_or_foreign_approval_is_refused(self):
        granted = self.grant("active-scan")
        path = paths.approvals_dir(self.root) / (granted.id + ".json")
        document = json.loads(path.read_text())
        document["expires_at"] = approvals._fmt(int(time.time()) - 60)
        document["granted_at"] = approvals._fmt(int(time.time()) - 3600)
        path.write_text(json.dumps(document))
        for name, (module, args) in self.commands("--flow", FLOW).items():
            if name != "hurl":
                self.assertEqual(self.dry(module, *args)[0], 4, name)
        # a scope that changed after the grant voids it
        path.write_text(json.dumps({**json.loads(path.read_text()), "expires_at": approvals._fmt(int(time.time()) + 3600)}))
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE + "third_party:\n  - https://cdn.example.test\n")
        confirm_scope(self.root, RUN)
        self.assertEqual(self.dry(zap_cmd, "zap", "--run", RUN, "--target", PROD + "/", "--flow", FLOW)[0], 4)

    def test_a_bad_flow_is_a_usage_error_before_anything_else(self):
        for module, args in self.commands("--flow", "Not A Flow").values():
            self.assertEqual(self.dry(module, *args)[0], 2, args[0])
        self.assertEqual(self.dry(zap_cmd, "zap", "--run", RUN, "--target", PROD + "/", "--flow", "")[0], 2)

    def test_the_role_matrix_run_takes_the_flow_too(self):
        parser = role_matrix.build_parser()
        for sub in ("run", "check"):
            actions = [a for a in parser._subparsers._group_actions[0].choices[sub]._actions if "--flow" in a.option_strings]
            self.assertEqual(len(actions), 1, sub)


if __name__ == "__main__":
    unittest.main()
