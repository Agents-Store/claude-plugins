"""The guard reads the run's own egress proxy on a wrapped command's argv as infrastructure, not as a target (ruling J1).

No fake judge: the real `qa_guard.Judge` of a confirmed scope with a cached ownership proof judges real dry-run commands of
Schemathesis, Hurl, Nuclei and dalfox, each of which names `http://qa-<run>-egress:3128` through its own proxy option."""
from __future__ import annotations

import contextlib
import io
import json
import os
import time
from unittest import mock

from helpers import *  # noqa: F401,F403
import api_cmd
import dast_cmd
import nuclei_cmd
import ownership
import paths
import provision
import qa_guard
import scanrun
import test_dast_cmd as dc

RUN = dc.RUN
OTHER = "20261209-101500-abce"
PROXY = "http://qa-%s-egress:3128" % RUN
STAGING = "http://shop.example.test"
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
  - id: staging
    kind: host
    match: shop.example.test
    env: staging
    classes: [observe, mutate, active-scan, exploit]
    rate: {rps: 5, burst: 10}
    ownership: {method: well-known, token: %s}
roles:
  - name: alice
    token: ${DEEP_QA_ALICE_TOKEN}
""" % OWNER_TOKEN


class OwnProxy(dc.Replay):
    def setUp(self):
        super().setUp()
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)
        (self.root / "openapi.json").write_text((PLUGIN / "tests/fixtures/api/openapi.json").read_text())
        (self.root / "ok.hurl").write_text((PLUGIN / "tests/fixtures/hurl/ok.hurl").read_text())
        (self.root / "urls.txt").write_text(STAGING + "/\n")
        confirm_scope(self.root, RUN)
        proof = ownership.Proof(target_id="staging", method="well-known", ok=True, checked_at=time.time(), match="shop.example.test",
                                token_sha256=ownership._sha256(OWNER_TOKEN), detail="test")
        ownership.save_proof(paths.cache_dir(self.root) / "ownership.json", proof)
        self.judge = scanrun.judge_for(self.root, RUN)

    # ---- the real dry-run commands of the four tools

    def _dry(self, module, *args):
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for patch in (mock.patch.object(provision, "release_path", lambda name, lock, environ: self.templates),
                          mock.patch.dict(os.environ, dc.TOKENS), mock.patch("sys.stdout", out)):
                stack.enter_context(patch)
            rc = module.main(["--root", str(self.root), *args, "--dry-run"])
        self.assertEqual(rc, 0, out.getvalue())
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def commands(self):
        """`{tool: guard argv}` of a staging run of each tool, as the wrappers build them."""
        found = {
            "schemathesis": self._dry(api_cmd, "schemathesis", "--run", RUN, "--target", STAGING, "--spec", "openapi.json"),
            "hurl": self._dry(api_cmd, "hurl", "--run", RUN, "--target", STAGING, "--file", "ok.hurl"),
            "nuclei": self._dry(nuclei_cmd, "nuclei", "--run", RUN, "--target", STAGING + "/", "--urls", "urls.txt"),
        }
        cid = self.dalfox_candidate(uri=STAGING + "/search?q=probe")
        found["dalfox"] = self._dry(dast_cmd, "replay", "--run", RUN, "--candidate", cid)["argv"]
        return found

    @staticmethod
    def gate(judge, argv):
        cut = argv.index("--")
        guard = argv[:cut]
        return qa_guard._gate(judge, argv[cut + 1:], guard[guard.index("--target") + 1], guard[guard.index("--class") + 1])[0]

    def test_staging_commands_that_name_the_proxy_pass_the_real_gate(self):
        for tool, argv in self.commands().items():
            tail = argv[argv.index("--") + 1:]
            self.assertIn(PROXY, tail, tool)                                       # the proxy is on the command line, as a URL
            self.assertIsNone(self.gate(self.judge, argv), tool)
        # the same command carrying a URL that is out of scope stays refused
        argv = self.commands()["schemathesis"] + ["--header", "X-Next: http://elsewhere.example.test/"]
        refusal = self.gate(self.judge, argv)
        self.assertEqual((refusal["reason"], refusal["argument"]), ("argv-out-of-scope", "http://elsewhere.example.test/"))

    def test_a_trailing_slash_is_the_one_variation_that_is_allowed(self):
        argv = self.commands()["hurl"]
        self.assertIsNone(self.gate(self.judge, [PROXY + "/" if w == PROXY else w for w in argv]))

    def test_near_misses_of_the_proxy_are_still_targets(self):
        base = self.commands()["schemathesis"]
        misses = {
            "another run": "http://qa-%s-egress:3128" % OTHER,
            "another port": "http://qa-%s-egress:3129" % RUN,
            "no port": "http://qa-%s-egress" % RUN,
            "https": "https://qa-%s-egress:3128" % RUN,
            "a path": PROXY + "/x",
            "two slashes": PROXY + "//",
            "user-info": "http://u:p@qa-%s-egress:3128" % RUN,
            "a query": PROXY + "?a=1",
            "a fragment": PROXY + "#x",
            "upper-case host": "http://QA-%s-EGRESS:3128" % RUN,
            "upper-case scheme": "HTTP://qa-%s-egress:3128" % RUN,
            "another host": "http://qa-%s-proxy:3128" % RUN,
        }
        for name, url in misses.items():
            refusal = self.gate(self.judge, [url if w == PROXY else w for w in base])
            self.assertIsNotNone(refusal, name)
            self.assertEqual(refusal["reason"], "argv-out-of-scope", name)
        # it is the proxy of THIS run: a guard run without a run id, or with another one, skips nothing
        for run_id in (None, OTHER):
            judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), run_id, None)
            refusal = self.gate(judge, base)
            self.assertIsNotNone(refusal, run_id)

    def test_the_proxy_is_not_a_target_for_the_scope_either(self):
        self.assertEqual(qa_guard._own_egress_proxy(RUN), (PROXY, PROXY + "/"))
        for bad in (None, "", "x", RUN + "\n", "../" + RUN):
            self.assertEqual(qa_guard._own_egress_proxy(bad), (), bad)
