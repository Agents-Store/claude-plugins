from __future__ import annotations

import json
import subprocess

from helpers import *  # noqa: F401,F403
import app_model
import flows

RUN = "20261204-101500-abcd"
FLOWS = DEEPQA / "flows.py"


def flow(i, risk, node="web:/checkout", data=None):
    return {"id": "f%d" % i, "surface": "web", "role": "guest", "risk": risk, "class": "mutate",
            "title": "flow %d" % i, "steps": [{"node": node, "action": "open", "data": data}]}


class Flows(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        (self.root / ".deep-qa/runs" / RUN).mkdir(parents=True)
        app_model.save(self.root, {"schema": app_model.SCHEMA, "edges": [], "nodes": {
            "web:/checkout": {"kind": "page", "surface": "web", "path": "/checkout", "source": "static",
                              "roles": [], "risk": ["payment"], "seen": None, "where": None}}})

    def cli(self, *args):                                                          # S5: the script's own `main` in this process; `process` below starts the real one
        return run_main(flows, "--root", str(self.root), *args, cwd=self.root)

    def process(self, *args):
        return run_py(FLOWS, "--root", str(self.root), *args, cwd=self.root)

    def test_the_script_runs_as_a_process_with_its_streams_and_exit_codes(self):   # S5: the process boundary of `flows.py`, kept
        self.assertEqual(self.process("add", "--run", RUN, "--flow", json.dumps(flow(1, []))).returncode, 0)
        shown = self.process("show", "--run", RUN, "--flow", "f1")
        self.assertEqual((shown.returncode, json.loads(shown.stdout)["id"]), (0, "f1"))
        self.assertEqual(self.process("add", "--run", RUN, "--flow", json.dumps(flow(2, [], node="web:/nope"))).returncode, 2)
        (self.root / ".deep-qa/runs" / RUN / "flows.json").write_text("{not json")
        damaged = self.process("list", "--run", RUN)
        self.assertEqual(damaged.returncode, 5)
        self.assertNotIn("Traceback", damaged.stderr)
        self.assertEqual(self.process("--no-such-option").returncode, 2)

    def add(self, f):
        return self.cli("add", "--run", RUN, "--flow", json.dumps(f))

    def test_flow_steps_must_reference_existing_nodes(self):
        self.assertEqual(self.cli("add", "--run", RUN, "--flow", json.dumps(flow(1, [], node="web:/nope"))).returncode, 2)

    def test_a_flow_can_come_from_a_file(self):                                   # security review M6
        path = self.root / "flow.json"
        hostile = flow(7, [], data={"note": "x'; echo injected; echo '\"$(id)`id`"})
        path.write_text(json.dumps(hostile))
        r = self.cli("add", "--run", RUN, "--file", str(path))
        self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {"id": "f7"}), r.stderr)
        stored = json.loads(self.cli("show", "--run", RUN, "--flow", "f7").stdout)
        self.assertIn("echo injected; echo", json.dumps(stored))
        self.assertEqual(self.cli("add", "--run", RUN, "--file", str(path), "--flow", json.dumps(flow(8, []))).returncode, 2)
        self.assertEqual(self.cli("add", "--run", RUN).returncode, 2)
        self.assertEqual(self.cli("add", "--run", RUN, "--file", str(self.root / "missing.json")).returncode, 2)
        path.write_text("[1]")
        self.assertEqual(self.cli("add", "--run", RUN, "--file", str(path)).returncode, 2)
        path.write_text("x" * (flows.MAX_ARGUMENT + 1))
        self.assertEqual(self.cli("add", "--run", RUN, "--file", str(path)).returncode, 2)

    def test_flows_are_listed_by_risk(self):
        for i, risk in enumerate((["admin"], [], ["payment"], ["auth"], ["data"])):
            self.assertEqual(self.cli("add", "--run", RUN, "--flow", json.dumps(flow(i, risk))).returncode, 0)
        order = [f["risk"] for f in json.loads(self.cli("list", "--run", RUN, "--json").stdout)]
        self.assertEqual(order, [["auth"], ["payment"], ["data"], ["admin"], []])

    def test_flow_data_with_a_secret_is_refused(self):
        r = self.cli("add", "--run", RUN, "--flow", json.dumps(flow(1, [], data={"password": "pw-example-1"})))
        self.assertEqual(r.returncode, 2)
        ok = self.cli("add", "--run", RUN, "--flow", json.dumps(flow(2, [], data={"password": "${DEEP_QA_USER_PASSWORD}"})))
        self.assertEqual(ok.returncode, 0)

    def test_a_literal_next_to_a_reference_is_still_refused(self):
        data = {"user": "jane", "password": "${DEEP_QA_USER_PASSWORD}", "token": "literal-secret-1"}
        self.assertEqual(self.add(flow(1, [], data=data)).returncode, 2)
        self.assertEqual(self.add(flow(2, [], data=dict(data, token="${DEEP_QA_TOKEN}"))).returncode, 0)

    def test_the_run_file_holds_the_schema_and_the_flows(self):
        self.add(flow(1, ["payment"]))
        doc = json.loads((self.root / ".deep-qa/runs" / RUN / "flows.json").read_text())
        self.assertEqual((doc["schema"], [f["id"] for f in doc["flows"]]), (flows.SCHEMA, ["f1"]))
        self.assertEqual((doc["flows"][0]["status"], doc["flows"][0]["result"], doc["flows"][0]["spec"]), ("planned", None, None))
        self.assertEqual(flows.load(self.root / ".deep-qa/runs" / RUN)["flows"][0]["id"], "f1")

    def test_invalid_flows_are_refused(self):
        bad = [dict(flow(1, []), id="Bad Id"), dict(flow(1, []), surface="nope"), dict(flow(1, []), **{"class": "nope"}),
               dict(flow(1, []), risk=["fame"]), dict(flow(1, []), steps=[]), dict(flow(1, []), status="done"),
               dict(flow(1, []), extra=1), dict(flow(1, []), spec="../x")]
        for f in bad:
            self.assertEqual(self.add(f).returncode, 2, f)
        self.assertEqual(self.add(flow(1, [])).returncode, 0)
        self.assertEqual(self.add(flow(1, [])).returncode, 2)                  # the id is taken
        self.assertEqual(self.cli("add", "--run", "20261204-101500-beef", "--flow", json.dumps(flow(2, []))).returncode, 2)

    def test_the_add_errors_name_the_bad_value(self):                                          # W12
        def refusal(f):
            r = self.add(f)
            self.assertEqual(r.returncode, 2, r.stdout)
            return r.stderr
        risk = refusal(dict(flow(1, []), risk=["fame", "payment"]))
        self.assertIn('risk word "fame" is not one of auth, payment, data, admin', risk)
        self.assertIn("risk word", refusal(dict(flow(1, []), risk=["x" * 90])))
        self.assertNotIn("x" * 50, refusal(dict(flow(1, []), risk=["x" * 90])))                 # cut to 40 characters
        role = refusal(dict(flow(1, []), role="Bad Role"))
        self.assertIn('role is a short name of letters, digits, \'.\', \'_\' and \'-\': got "Bad Role"', role)
        steps = [{"node": "web:/checkout", "action": "open", "data": None}, {"node": "web:/missing", "action": "open", "data": None}]
        missing = refusal(dict(flow(1, []), steps=steps))
        self.assertIn('step 2 names the node "web:/missing", which is not in the app model', missing)       # counted from 1
        self.assertIn("(add it with app_model.py add --node-file or an importer first)", missing)
        self.assertIn("step 1 ", refusal(dict(flow(1, []), steps=[{"node": "web:/missing"}])))
        long = refusal(dict(flow(1, []), steps=[{"node": "web:/" + "n" * 200}]))
        self.assertNotIn("n" * 90, long)                                                         # cut to 80 characters
        secret = "abcdef123456"
        self.assertNotIn(secret, refusal(dict(flow(1, []), steps=[{"node": "web:/x?token=" + secret}])))   # a secret value is masked
        self.assertNotIn(secret, refusal(dict(flow(1, []), risk=["token=" + secret])))
        self.assertNotIn(secret, refusal(dict(flow(1, []), role="token=" + secret)))

    def test_set_help_lists_the_statuses(self):                                                  # W12
        helped = self.cli("set", "--help")
        for name in flows.STATUSES:
            self.assertIn(name, helped.stdout)
        flat = " ".join(helped.stdout.split())
        self.assertIn("a finding id, or `spec defect: <short reason>` when the spec was wrong", flat)

    def test_set_changes_status_result_and_spec(self):
        self.add(flow(1, []))
        r = self.cli("set", "--run", RUN, "--flow", "f1", "--status", "failed", "--result", "got token=abc123",
                     "--spec", "specs/f1.spec.ts")
        self.assertEqual(r.returncode, 0, r.stderr)
        shown = json.loads(self.cli("show", "--run", RUN, "--flow", "f1").stdout)
        self.assertEqual((shown["status"], shown["spec"]), ("failed", "specs/f1.spec.ts"))
        self.assertNotIn("abc123", shown["result"])
        self.assertEqual(self.cli("set", "--run", RUN, "--flow", "f1", "--status", "nope").returncode, 2)
        self.assertEqual(self.cli("set", "--run", RUN, "--flow", "zz", "--status", "passed").returncode, 2)
        self.assertEqual(self.cli("show", "--run", RUN, "--flow", "zz").returncode, 2)
        self.assertEqual([f["id"] for f in json.loads(self.cli("list", "--run", RUN, "--status", "failed", "--json").stdout)], ["f1"])

    def test_android_flow_with_a_mobile_spec_validates_and_a_web_spec_path_does_not(self):
        app_model.save(self.root, {"schema": app_model.SCHEMA, "edges": [], "nodes": dict(app_model.load(self.root)["nodes"], **{
            "android:/Login": {"kind": "page", "surface": "android", "path": "/Login", "source": "dynamic",
                               "roles": [], "risk": ["auth"], "seen": None, "where": None}})})

        def mobile(fid, spec, surface="android", node="android:/Login"):
            return dict(flow(1, ["auth"], node=node), id=fid, surface=surface, spec=spec)
        ok = self.add(mobile("login", "mobile/flows/login.yaml"))
        self.assertEqual((ok.returncode, json.loads(ok.stdout)), (0, {"id": "login"}), ok.stderr)
        self.assertEqual(self.add(mobile("login-ios", "mobile/flows/login-ios.yaml", surface="ios")).returncode, 0)
        shown = json.loads(self.cli("show", "--run", RUN, "--flow", "login").stdout)
        self.assertEqual((shown["surface"], shown["spec"]), ("android", "mobile/flows/login.yaml"))
        for n, spec in enumerate(("specs/login.spec.ts", "web/project/specs/login.spec.ts", "mobile/flows/../login.yaml", "mobile/flows/Login.yaml",
                                  "mobile/flows/a/b.yaml", "mobile/flows/login.yml", "mobile/other/login.yaml", "mobile/flows/.yaml",
                                  "mobile/flows/a..b.yaml", "/mobile/flows/login.yaml", "mobile\\flows\\login.yaml", "mobile/flows/login.yaml/", "mobile/flows/")):
            r = self.add(mobile("bad%d" % n, spec))
            self.assertEqual(r.returncode, 2, spec)
        self.assertEqual(self.add(mobile("nospec", None)).returncode, 0)                     # a mobile flow may have no spec yet
        self.assertEqual(self.add(mobile("nonode", "mobile/flows/nonode.yaml", node="android:/Nowhere")).returncode, 2)     # every step names a node of the model
        self.assertEqual(self.add(dict(flow(2, []), id="web-flow", spec="specs/checkout.spec.ts")).returncode, 0)          # a web flow is as before
        # `set --spec` judges the spec by the flow's own surface
        self.assertEqual(self.cli("set", "--run", RUN, "--flow", "nospec", "--status", "passed", "--spec", "specs/x.spec.ts").returncode, 2)
        self.assertEqual(json.loads(self.cli("show", "--run", RUN, "--flow", "nospec").stdout)["status"], "planned")        # a refused change changed nothing
        self.assertEqual(self.cli("set", "--run", RUN, "--flow", "nospec", "--status", "passed", "--spec", "mobile/flows/nospec.yaml").returncode, 0)
        self.assertEqual(json.loads(self.cli("show", "--run", RUN, "--flow", "nospec").stdout)["spec"], "mobile/flows/nospec.yaml")
        self.assertEqual(self.cli("set", "--run", RUN, "--flow", "web-flow", "--status", "passed", "--spec", "specs/other.spec.ts").returncode, 0)

    def test_a_telegram_flow_spec_path_validates_and_a_web_spec_path_does_not(self):          # plan 5, task 16
        app_model.save(self.root, {"schema": app_model.SCHEMA, "edges": [], "nodes": dict(app_model.load(self.root)["nodes"], **{
            "web:/shop": {"kind": "page", "surface": "web", "path": "/shop", "source": "dynamic", "roles": [], "risk": [], "seen": None, "where": None}})})

        def telegram(fid, spec):
            return dict(flow(1, [], node="web:/shop"), id=fid, surface="telegram", role="alice", spec=spec)
        ok = self.add(telegram("miniapp", "telegram/flows/miniapp.yaml"))
        self.assertEqual((ok.returncode, json.loads(ok.stdout)), (0, {"id": "miniapp"}), ok.stderr)
        self.assertEqual(json.loads(self.cli("show", "--run", RUN, "--flow", "miniapp").stdout)["spec"], "telegram/flows/miniapp.yaml")
        for n, spec in enumerate(("specs/miniapp.spec.ts", "web/project/specs/miniapp.spec.ts", "mobile/flows/miniapp.yaml", "telegram/flows/../x.yaml", "telegram/flows/Mini.yaml",
                                  "telegram/flows/a/b.yaml", "telegram/flows/x.yml", "telegram/other/x.yaml", "telegram/flows/.yaml", "telegram/flows/a..b.yaml",
                                  "/telegram/flows/x.yaml", "telegram\\flows\\x.yaml", "telegram/flows/x.yaml/", "telegram/flows/")):
            self.assertEqual(self.add(telegram("bad%d" % n, spec)).returncode, 2, spec)
        self.assertEqual(self.add(telegram("nospec", None)).returncode, 0)
        # a web flow may not use a telegram path, and `set --spec` judges by the flow's own surface
        self.assertEqual(self.add(dict(flow(2, []), id="web-flow", spec="telegram/flows/x.yaml")).returncode, 0)             # a web flow's spec is "a relative path as before"
        self.assertEqual(self.cli("set", "--run", RUN, "--flow", "nospec", "--status", "passed", "--spec", "specs/x.spec.ts").returncode, 2)
        self.assertEqual(self.cli("set", "--run", RUN, "--flow", "nospec", "--status", "passed", "--spec", "mobile/flows/x.yaml").returncode, 2)
        self.assertEqual(json.loads(self.cli("show", "--run", RUN, "--flow", "nospec").stdout)["status"], "planned")
        self.assertEqual(self.cli("set", "--run", RUN, "--flow", "nospec", "--status", "passed", "--spec", "telegram/flows/nospec.yaml").returncode, 0)

    def test_a_damaged_flows_file_is_exit_five_not_a_traceback(self):
        good = dict(flow(1, []), status="planned")
        damaged = [{k: v for k, v in good.items() if k != "class"}, {k: v for k, v in good.items() if k != "title"},
                   dict(good, steps=[{"action": "open", "data": None}]), dict(good, steps=["x"]), dict(good, surface="nope"),
                   dict(good, risk=["fame"])]
        path = self.root / ".deep-qa/runs" / RUN / "flows.json"
        for bad in damaged:
            path.write_text(json.dumps({"schema": flows.SCHEMA, "flows": [bad]}))
            for args in (("list", "--run", RUN), ("list", "--run", RUN, "--json"), ("show", "--run", RUN, "--flow", "f1"),
                         ("set", "--run", RUN, "--flow", "f1", "--status", "passed"), ("add", "--run", RUN, "--flow",
                                                                                      json.dumps(flow(2, [])))):
                r = self.cli(*args)
                self.assertEqual(r.returncode, 5, (bad, args, r.stderr))
                self.assertNotIn("Traceback", r.stderr)
        path.write_text(json.dumps({"schema": flows.SCHEMA, "flows": [good]}))
        self.assertEqual(self.cli("list", "--run", RUN).returncode, 0)

    def test_parallel_flow_updates_keep_every_flow(self):                       # Review Focus 5
        for i in range(6):
            self.cli("add", "--run", RUN, "--flow", json.dumps(flow(i, [])))
        procs = [subprocess.Popen([sys.executable, "-B", str(FLOWS), "--root", str(self.root), "set", "--run", RUN,
                                   "--flow", "f%d" % i, "--status", "passed"]) for i in range(6)]
        self.assertEqual([p.wait(60) for p in procs], [0] * 6)
        flows_ = json.loads(self.cli("list", "--run", RUN, "--json").stdout)
        self.assertEqual(sorted(f["status"] for f in flows_), ["passed"] * 6)

    def test_parallel_adds_keep_every_flow(self):
        procs = [subprocess.Popen([sys.executable, "-B", str(FLOWS), "--root", str(self.root), "add", "--run", RUN,
                                   "--flow", json.dumps(flow(i, []))], stdout=subprocess.DEVNULL) for i in range(6)]
        self.assertEqual([p.wait(60) for p in procs], [0] * 6)
        self.assertEqual(len(json.loads(self.cli("list", "--run", RUN, "--json").stdout)), 6)


if __name__ == "__main__":
    unittest.main()
