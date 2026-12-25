"""`nuclei_cmd.py`: Nuclei in `-dast` mode on pinned, offline templates, behind the guard and the scanner network.

No test here touches a real Docker engine or a real Nuclei: a scripted runner answers every command, the templates folder is a
temporary one, and the egress proxy's `start` and `stop` are replaced by recorders."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import stat
from unittest import mock

from helpers import *  # noqa: F401,F403
import app_model
import common
import dast_import
import egress
import nuclei_cmd
import provision
import scanrun
import tools

RUN = "20261209-101500-abcd"
PORT = 49153
BASE = "http://127.0.0.1:%d" % PORT
TOKENS = {"DEEP_QA_ALICE_TOKEN": "tok-alice-example", "DEEP_QA_BOB_TOKEN": "tok-bob-example"}
LOCK = provision.load_lock()
IMAGE = provision.image_ref("nuclei", LOCK)
FIXTURES = PLUGIN / "tests/fixtures/nuclei"
FIXTURE = FIXTURES / "out.jsonl"
SCOPE = """version: 1
project: acme-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: local-ip
    kind: host
    match: 127.0.0.1
    env: local
    classes: [observe, mutate, active-scan]
    rate: {rps: 5, burst: 10}
  - id: slow
    kind: host
    match: slow.example.test
    env: staging
    classes: [observe, mutate, active-scan]
    rate: {rps: 0.5, burst: 2}
  - id: staging
    kind: host
    match: shop.example.test
    env: staging
    classes: [observe, mutate, active-scan]
    rate: {rps: 5, burst: 10}
roles:
  - name: alice
    token: ${DEEP_QA_ALICE_TOKEN}
  - name: bob
    token: ${DEEP_QA_BOB_TOKEN}
"""
SPEC = {"openapi": "3.0.3", "info": {"title": "t", "version": "1"},
        "servers": [{"url": "https://prod.example.test/api"}, {"url": "http://internal.example.test"}],
        "paths": {"/items": {"servers": [{"url": "https://elsewhere.example.test"}],
                             "get": {"servers": [{"url": "https://other.example.test"}],
                                     "parameters": [{"name": "q", "in": "query", "schema": {"type": "string"}}],
                                     "responses": {"200": {"description": "ok"}}}}}}
R = common.Pace(2)
GOOD_LOG = ("[INF] Templates loaded for current scan: 55\n[INF] Executing 55 signed templates from projectdiscovery/nuclei-templates\n"
            "[INF] Targets loaded for current scan: 4\n[INF] Scan completed in 1.2s. 3 matches found.\n")
# what Nuclei 3.11.1 printed when every request of a spec was skipped (a parameter with no value), with -sfv, exit 0 (read live)
SKIPPED_LOG = ("[INF] Templates loaded for current scan: 57\n[INF] Executing 57 signed templates from projectdiscovery/nuclei-templates\n"
               "[INF] Scan completed in 6.8ms. No results found.\n")


def allow_all():
    judge = mock.Mock()
    judge.decide.return_value = mock.Mock(verdict="allow", target_id="staging")
    return judge


def flags(argv):
    return {word: index for index, word in enumerate(argv) if word.startswith("-")}


class Argv(unittest.TestCase):
    def argv(self, **kw):
        args = dict(inputs=Path("/in/openapi.yaml"), input_mode="openapi", rate=R, proxy=None, secrets=None,
                    out=Path("/out/nuclei.jsonl"))
        args.update(kw)
        return nuclei_cmd.nuclei_argv(**args)

    def test_argv_is_offline_http_only_and_rate_limited(self):
        a = self.argv()
        for flag in ("-duc", "-ni", "-nc", "-dast", "-pt", "http", "-t", "/templates/dast", "-jsonl"):
            self.assertIn(flag, a)
        self.assertEqual(a[a.index("-rl") + 1], "2")                    # scope rps
        self.assertNotIn("-rld", a)                                     # whole requests per second need no window
        self.assertEqual(a[a.index("-pt") + 1], "http")
        self.assertEqual(a[a.index("-t") + 1], "/templates/dast")
        self.assertEqual(a[a.index("-l") + 1], "/in/openapi.yaml")
        self.assertEqual(a[a.index("-im") + 1], "openapi")
        self.assertEqual(a[a.index("-o") + 1], "/out/nuclei.jsonl")
        self.assertEqual(a[a.index("-s") + 1], "low,medium,high,critical")
        for flag, value in (("-c", "5"), ("-bulk-size", "5"), ("-pc", "5"), ("-timeout", "10"), ("-retries", "1")):
            self.assertEqual(a[a.index(flag) + 1], value, flag)
        # nothing that reaches out: no cloud, no remote template, no update, no AI, no browser, no code templates
        for never in ("-pd", "-cup", "-cloud-upload", "-auth", "-turl", "-template-url", "-wurl", "-workflow-url", "-ai", "-prompt",
                      "-headless", "-code", "-ut", "-update-templates", "-up", "-update", "-ud", "-dashboard", "-uc", "-tc",
                      "-tags", "-fuzz", "-rlm", "-proxy-internal", "-sa", "-fa"):
            self.assertNotIn(never, a)
        self.assertNotIn("-sf", a)
        self.assertNotIn("-proxy", a)
        self.assertNotIn("-bs", a)             # the guard's ledger hides the word after `-b` (curl's cookie flag): the long spelling stays readable

    def test_every_value_is_one_argument_and_none_is_shell_text(self):
        for word in self.argv(secrets=Path("/cfg/secrets.yaml"), proxy="http://qa-%s-egress:3128" % RUN):
            self.assertNotRegex(word, r"[;|&$`\n\s]")

    def test_the_rate_is_the_scopes_and_a_fraction_of_a_request_a_second_is_kept(self):
        # whole requests a second: `-rl N`, Nuclei's own default window is a second
        for rps in (1, 2, 5, 50):
            a = self.argv(rate=common.Pace(rps))
            self.assertEqual((a[a.index("-rl") + 1], "-rld" in a), (str(rps), False), rps)
        # 0.5 a second (30 a minute): one request every 2000 ms; never faster than the scope
        a = self.argv(rate=common.Pace(1, 30))
        self.assertEqual((a[a.index("-rl") + 1], a[a.index("-rld") + 1]), ("1", "2000ms"))
        # anything else: one request per window, the window rounded up so the pace is never above the scope's
        for per_minute in (7, 30, 42, 45, 59, 61, 90, 100, 119):
            rate = common.Pace(max(1, per_minute // 60), per_minute)
            a = self.argv(rate=rate)
            window_ms = int(a[a.index("-rld") + 1][:-2])
            self.assertEqual(a[a.index("-rl") + 1], "1")
            self.assertGreaterEqual(window_ms * per_minute, 60000, per_minute)         # at most `per_minute` requests a minute
            self.assertLess((window_ms - 1) * per_minute, 60000, per_minute)           # and not slower than it has to be
        self.assertNotIn("-rlm", self.argv(rate=common.Pace(1, 30)))                    # the per-minute flag is deprecated at the pin

    def test_staging_uses_the_proxy_flag(self):
        a = self.argv(proxy="http://qa-%s-egress:3128" % RUN)
        self.assertEqual(a[a.index("-proxy") + 1], "http://qa-%s-egress:3128" % RUN)
        self.assertNotIn("-proxy-internal", a)
        for bad in ("qa-x-egress:3128", "http://qa-x-egress", "http://u:p@qa-x-egress:3128", "http://a b:3128", "socks5://x:1080"):
            with self.assertRaises(ValueError, msg=bad):
                self.argv(proxy=bad)

    def test_the_secrets_file_is_passed_by_path_only(self):
        a = self.argv(secrets=Path("/cfg/secrets.yaml"))
        self.assertEqual(a[a.index("-sf") + 1], "/cfg/secrets.yaml")
        self.assertNotIn("-H", a)                                        # no header flag: a token never travels on argv
        self.assertNotIn("-V", a)

    def test_the_input_modes_are_the_ones_the_pin_reads(self):
        for mode in ("openapi", "swagger", "list"):
            self.assertEqual(self.argv(input_mode=mode)[self.argv(input_mode=mode).index("-im") + 1], mode)
        for bad in ("har", "postman", "burp", "jsonl", "yaml", ""):         # HAR and Postman are not inputs at 3.11.1; the rest need a proxy log
            with self.assertRaises(ValueError, msg=bad):
                self.argv(input_mode=bad)

    def test_a_replay_runs_one_template_on_one_url(self):
        url = "http://shop.example.test/rest/products/search?q=apple&lang=en"
        a = nuclei_cmd.nuclei_argv(url=url, template_id="error-based-sqli", rate=R, proxy=None, secrets=None, out=Path("/out/nuclei.jsonl"))
        self.assertEqual((a[a.index("-id") + 1], a[a.index("-u") + 1]), ("error-based-sqli", url))
        for flag in ("-duc", "-ni", "-nc", "-nh", "-dast", "-pt", "-t", "-jsonl", "-rl", "-bulk-size"):
            self.assertIn(flag, a)
        self.assertEqual(a[a.index("-t") + 1], "/templates/dast")                          # the template is looked up in the pinned dast folder only
        for flag in ("-l", "-im", "-s"):                                                    # no input list, no severity filter: the id picks the one template
            self.assertNotIn(flag, a)
        self.assertEqual(a.count("-id"), 1)
        self.assertEqual(a.count("-u"), 1)
        for never in ("-tags", "-etags", "-w", "-workflows", "-iserver", "-auth", "-turl"):
            self.assertNotIn(never, a)
        b = nuclei_cmd.nuclei_argv(url=url, template_id="error-based-sqli", rate=R, proxy="http://qa-%s-egress:3128" % RUN,
                                   secrets=Path("/cfg/secrets.yaml"), out=Path("/out/nuclei.jsonl"))
        self.assertEqual(b[b.index("-proxy") + 1], "http://qa-%s-egress:3128" % RUN)
        self.assertEqual(b[b.index("-sf") + 1], "/cfg/secrets.yaml")

    def test_a_replay_takes_a_plain_template_id_and_a_plain_url_and_not_both_modes(self):
        url = "http://shop.example.test/a?q=1"
        for bad in ("", "a,b", "a b", "a;b", "-x", "../x", "a/b", None, 7, "x" * 101, "a\n"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                nuclei_cmd.nuclei_argv(url=url, template_id=bad, rate=R, proxy=None, secrets=None, out=Path("/out/n.jsonl"))
        for bad in ("ftp://x.example.test/", "http://u:p@x.example.test/", "http://x.example.test/a#f", "http://x.example.test/a b", "", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                nuclei_cmd.nuclei_argv(url=bad, template_id="demo", rate=R, proxy=None, secrets=None, out=Path("/out/n.jsonl"))
        with self.assertRaises(ValueError):                                                 # a list and a URL are two inputs
            nuclei_cmd.nuclei_argv(url=url, template_id="demo", inputs=Path("/in/u.txt"), input_mode="list", rate=R, proxy=None,
                                   secrets=None, out=Path("/out/n.jsonl"))
        with self.assertRaises(ValueError):                                                 # a URL needs its template; a template id needs its URL
            nuclei_cmd.nuclei_argv(url=url, rate=R, proxy=None, secrets=None, out=Path("/out/n.jsonl"))
        with self.assertRaises(ValueError):
            nuclei_cmd.nuclei_argv(template_id="demo", rate=R, proxy=None, secrets=None, out=Path("/out/n.jsonl"))
        with self.assertRaises(ValueError):
            nuclei_cmd.nuclei_argv(rate=R, proxy=None, secrets=None, out=Path("/out/n.jsonl"))

    def test_the_container_paths_are_plain(self):
        for key, bad in (("inputs", Path("relative.json")), ("out", Path("/out/../etc/x")), ("secrets", Path("cfg/s.yaml")),
                         ("inputs", Path("/in/a b.json"))):
            with self.assertRaises(ValueError, msg=(key, bad)):
                self.argv(**{key: bad})


class Nuclei(unittest.TestCase):
    report = None

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE, "openapi.json": json.dumps(SPEC),
                                        "urls.txt": "%s/\n" % BASE})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        self.write_env()
        self.templates = make_project(self, {"nuclei-templates-10.5.4/dast/x.yaml": "id: demo\n"}) / "nuclei-templates-10.5.4"
        self.seen = []
        self.notes = []
        self.private = {}
        self.egress_calls = []
        self.order = []
        self.engine_rows = []
        self.guard_status = 0
        self.explode = False
        self.image = True
        self.report = None
        self.log = GOOD_LOG
        for stream in ("sys.stderr", "sys.stdout"):
            quiet = mock.patch(stream, io.StringIO())
            quiet.start()
            self.addCleanup(quiet.stop)

    def write_env(self):
        doc = {"schema": "deep-qa/env@1", "project": "qa-" + RUN, "compose_files": ["compose.yaml"], "seeds": [],
               "services": {"web": {"3000": PORT}}}
        (self.run_dir / "env.json").write_text(json.dumps(doc))

    def runner(self, argv, **kw):
        argv = list(argv)
        self.seen.append(argv)
        self.kw = kw
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0 if self.image else 1), "", ""
        if argv[:3] == ["docker", "ps", "-a"]:
            return 0, "\n".join(json.dumps(r) for r in self.engine_rows) + "\n", ""
        if argv[:2] == ["docker", "rm"]:
            self.order.append("rm")
            return 0, "", ""
        if any(w.endswith("qa_guard.py") for w in argv[:3]):
            self.guard_argv = argv
            for word in argv:
                if word.endswith(":/cfg/secrets.yaml:ro"):
                    path = Path(word.rsplit(":/cfg/secrets.yaml:ro", 1)[0])
                    self.private["file"] = (stat.S_IMODE(path.stat().st_mode), path.read_text(), path, stat.S_IMODE(path.parent.stat().st_mode))
            if "--env-file" in argv:
                self.private["env-file"] = True
            self.folder = next((Path(w.split(":")[0]) for w in argv if w.endswith(":/out:rw")), None)
            self.mounts = [w for w in argv if re.search(r":/(templates|in|cfg|out)(/[^:]*)?:r[ow]$", w)]
            if self.explode:
                raise OSError("the runner broke")
            if self.folder is not None:
                self.inputs = {p.name: p.read_text() for p in self.folder.iterdir() if p.is_file()}
                if self.report is not None and self.guard_status in (0, 124):
                    (self.folder / "nuclei.jsonl").write_text(self.report)
            return self.guard_status, self.log, "err"
        return 0, "", ""

    def main(self, *args, env=None, dry=False, judge=None):
        out = io.StringIO()
        fake_start = lambda root, run_id, allowed, **kw: (self.egress_calls.append(("start", run_id, list(allowed))) or
                                                          egress.Egress(egress.network_in(run_id), "http://%s:3128" % egress.proxy_name(run_id),
                                                                        egress.proxy_name(run_id)))
        fake_stop = lambda root, run_id, runner=None: (self.egress_calls.append(("stop", run_id)), self.order.append("stop")) and 0
        patches = [mock.patch.object(nuclei_cmd, "RUNNER", self.runner), mock.patch.object(scanrun.egress, "start", fake_start),
                   mock.patch.object(scanrun.egress, "stop", fake_stop), mock.patch.dict(os.environ, {**TOKENS, **(env or {})}),
                   mock.patch.object(scanrun.common, "note", lambda root, run, detail, *, surface: self.notes.append(dict(detail))),
                   mock.patch.object(provision, "release_path", lambda name, lock, environ: self.templates),
                   mock.patch("sys.stdout", out)]
        if judge is not None:
            patches.append(mock.patch.object(nuclei_cmd, "_judge", lambda root, run, flow=None: judge))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            rc = nuclei_cmd.main(["--root", str(self.root), *args, *(["--dry-run"] if dry else [])])
        return rc, out.getvalue()

    def nuclei(self, *extra, target=BASE + "/", mode=("--openapi", "openapi.json")):
        return ("nuclei", "--run", RUN, "--target", target, *(mode if "--urls" not in extra and "--openapi" not in extra else ()), *extra)

    def dry(self, *extra, target=BASE + "/", **kw):
        rc, out = self.main(*self.nuclei(*extra, target=target, **kw), dry=True)
        self.assertEqual(rc, 0, out)
        return json.loads(out)

    @staticmethod
    def tail(argv):
        return argv[argv.index("--") + 1:]

    def nuclei_args(self, argv):
        tail = self.tail(argv)
        return tail[tail.index(IMAGE) + 1:]

    def hold_scanner(self, tool="zap"):
        fd = scanrun._hold_scanner(self.root, RUN, tool)
        state = [fd]

        def let_go():
            if state:
                scanrun.locking.release(state.pop())
        self.addCleanup(let_go)
        return let_go

    def test_a_second_heavy_scanner_on_the_sandbox_route_is_refused_with_the_holder_named(self):          # plan 6, T8 (62)
        with mock.patch.object(scanrun, "_clock_hhmm", lambda: "17:05"):
            let_go = self.hold_scanner("zap")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc, _ = self.main(*self.nuclei())
        self.assertEqual(rc, 4)
        self.assertIn("another scanner (zap, started 17:05) holds this run; wait or stop it", err.getvalue())
        self.assertEqual([a for a in self.seen if any(w.endswith("qa_guard.py") for w in a[:3])], [])
        self.assertEqual(self.main(*self.nuclei(), dry=True)[0], 0)                       # a dry run takes no lock
        let_go()
        self.assertEqual(self.main(*self.nuclei())[0], 0)

    def test_the_lock_is_released_when_the_wrapper_ends_even_after_a_failure(self):                      # plan 6, T8 (62)
        for how, status, explode in (("a guard refusal", 125, False), ("a runner that raises", 0, True), ("a timeout", 124, False)):
            self.explode, self.guard_status = explode, status
            self.assertNotEqual(self.main(*self.nuclei())[0], 0, how)
            fd = scanrun._hold_scanner(self.root, RUN, "zap")
            scanrun.locking.release(fd)
        self.explode, self.guard_status = False, 0
        self.assertEqual(self.main(*self.nuclei())[0], 0)

    def run_ok(self, *extra, **kw):
        rc, out = self.main(*self.nuclei(*extra, **kw))
        self.assertEqual(rc, 0, out)
        return json.loads(out.strip().splitlines()[-1])

    # ---- the command

    def test_command_is_guarded_and_read_by_the_guard_as_nuclei_at_active_scan(self):
        argv = self.dry()
        self.assertTrue(argv[2].endswith("qa_guard.py"))
        self.assertEqual(argv[3:6], ["--root", str(self.root), "run"])
        self.assertEqual(argv[argv.index("--class") + 1], "active-scan")
        self.assertEqual(argv[argv.index("--surface") + 1], "security")
        self.assertEqual(argv[argv.index("--target") + 1], BASE + "/")
        self.assertEqual(tools.tool_of(self.tail(argv)), "nuclei")
        self.assertEqual(tools.required_class(self.tail(argv)), "active-scan")
        args = self.nuclei_args(argv)
        for flag in ("-duc", "-ni", "-nc", "-dast"):
            self.assertIn(flag, args)

    def test_the_container_is_hardened_labelled_and_has_a_home_outside_home(self):
        tail = " ".join(self.tail(self.dry()))
        for part in ("--read-only", "--cap-drop ALL", "--security-opt no-new-privileges", "--cpus 2", "--memory 4g",
                     "--memory-swap 4g", "--label deep-qa.run=" + RUN, "--label deep-qa.tool=nuclei", "--pull never",
                     "-e DO_NOT_TRACK=1", "-e HOME=/nuclei-home", "/nuclei-home:rw,noexec,nosuid", ":/out:rw"):
            self.assertIn(part, tail)
        for never in ("--privileged", "--network bridge", "--network host", "-v /" + "var/run", "docker.sock"):
            self.assertNotIn(never, tail)
        self.assertEqual(tail.count("--tmpfs"), 2)                        # /tmp and the home

    def test_local_goes_through_the_forwarder_with_no_proxy(self):
        argv = self.dry()
        tail = self.tail(argv)
        self.assertEqual(tail[tail.index("--network") + 1], "container:qa-%s-fwd" % RUN)
        self.assertNotIn("-proxy", self.nuclei_args(argv))
        self.assertEqual(self.main(*self.nuclei(), dry=True)[0], 0)
        self.assertEqual(self.egress_calls, [])
        self.assertEqual(self.main(*self.nuclei(target="http://127.0.0.1:1/"), dry=True)[0], 4)     # not a port of the sandbox
        self.assertEqual(self.main(*self.nuclei(target="http://localhost:%d/" % PORT), dry=True)[0], 0)

    def test_a_loopback_target_that_is_not_the_sandbox_is_never_scanned(self):
        (self.run_dir / "env.json").unlink()
        self.assertEqual(self.main(*self.nuclei(), dry=True)[0], 4)
        (self.run_dir / "env.json").write_text("{}")
        self.assertEqual(self.main(*self.nuclei(), dry=True)[0], 5)
        self.assertEqual([a for a in self.seen if a[:2] == ["docker", "run"]], [])

    def test_staging_uses_the_proxy_flag(self):
        judge = allow_all()
        rc, out = self.main(*self.nuclei(target="http://shop.example.test/"), dry=True, judge=judge)
        self.assertEqual(rc, 0)
        shown = json.loads(out)
        tail = self.tail(shown)
        self.assertEqual(tail[tail.index("--network") + 1], "qa-%s_egress_in" % RUN)
        self.assertEqual(self.egress_calls, [])                                            # a dry run starts nothing
        args = self.nuclei_args(shown)
        self.assertEqual(args[args.index("-proxy") + 1], "http://qa-%s-egress:3128" % RUN)
        rc, _ = self.main(*self.nuclei(target="http://shop.example.test/"), judge=judge)
        self.assertEqual(rc, 0)
        self.assertEqual([c[0] for c in self.egress_calls], ["start", "stop"])
        self.assertEqual(self.egress_calls[0][2], [egress.Allowed("shop.example.test", 80)])
        guard = self.guard_argv
        self.assertEqual(guard[guard.index("--target") + 1], "http://shop.example.test/")
        self.assertEqual(guard[guard.index("--network") + 1], "qa-%s_egress_in" % RUN)
        self.assertNotIn("container:", " ".join(guard))
        self.assertEqual(self.order, ["stop"])

    def test_a_staging_target_the_guard_does_not_allow_is_refused_before_anything_starts(self):
        judge = mock.Mock()
        judge.decide.return_value = mock.Mock(verdict="deny", target_id=None)
        rc, _ = self.main(*self.nuclei(target="http://shop.example.test/"), judge=judge)
        self.assertEqual(rc, 4)
        self.assertEqual(self.egress_calls, [])
        self.assertFalse([a for a in self.seen if "qa_guard.py" in " ".join(a[:3])])
        self.assertFalse((self.run_dir / "dast").exists())
        self.assertEqual(self.main(*self.nuclei(target="http://192.0.2.10/"), dry=True, judge=allow_all())[0], 4)      # an IP literal has no route

    def test_the_proxy_goes_even_when_the_run_fails_and_after_the_container(self):
        judge = allow_all()
        for code, rows in ((125, []), (124, [{"ID": "0123456789ab", "Names": "x", "Labels": "deep-qa.run=%s,deep-qa.tool=nuclei" % RUN}])):
            self.egress_calls.clear()
            self.order.clear()
            self.guard_status = code
            self.engine_rows = rows
            rc, _ = self.main(*self.nuclei(target="http://shop.example.test/"), judge=judge)
            self.assertEqual(rc, code)
            self.assertEqual([c[0] for c in self.egress_calls], ["start", "stop"])
            self.assertEqual(self.order, ["rm", "stop"] if rows else ["stop"])        # a network a container still uses cannot be removed

    # ---- the token

    def test_token_reaches_nuclei_in_a_private_secrets_file(self):
        self.run_ok("--role", "alice")
        mode, text, path, folder_mode = self.private["file"]
        self.assertEqual(mode, 0o600)
        self.assertEqual(folder_mode, 0o700)
        self.assertTrue(path.name.endswith(".yaml"))                                  # Nuclei refuses another extension
        self.assertEqual(text, 'static:\n  - type: bearertoken\n    domains:\n      - "127.0.0.1:%d"\n    token: "tok-alice-example"\n' % PORT)
        self.assertFalse(path.exists())                                                # removed when the run ends
        self.assertFalse(path.parent.exists())
        self.assertNotIn("tok-alice-example", json.dumps(self.seen))                  # on no command line
        self.assertEqual(self.nuclei_args(self.guard_argv)[self.nuclei_args(self.guard_argv).index("-sf") + 1], "/cfg/secrets.yaml")
        self.assertIn(str(path) + ":/cfg/secrets.yaml:ro", self.guard_argv)
        for found in self.folder.rglob("*"):
            if found.is_file():
                self.assertNotIn("tok-alice-example", found.read_text(errors="replace"), found.name)
        self.assertNotIn("--env-file", self.private)

    def test_the_secret_is_bound_to_the_target_host_and_port(self):
        judge = allow_all()
        self.main(*self.nuclei("--role", "bob", target="http://shop.example.test/"), judge=judge)
        self.assertIn('      - "shop.example.test"\n', self.private["file"][1])                # the default port is left out, as Nuclei does
        self.assertIn('token: "tok-bob-example"', self.private["file"][1])
        self.private.clear()
        self.main(*self.nuclei("--role", "bob", target="http://shop.example.test:8080/"), judge=judge)
        self.assertIn('      - "shop.example.test:8080"\n', self.private["file"][1])
        self.private.clear()
        self.assertEqual(self.main(*self.nuclei("--role", "nobody"))[0], 2)
        self.assertEqual(self.main(*self.nuclei("--role", "alice"), env={"DEEP_QA_ALICE_TOKEN": ""})[0], 2)
        self.assertEqual(self.private, {})

    def test_the_scheme_word_of_the_login_recipe_is_the_header_nuclei_sends_and_without_one_it_is_a_bearer_token(self):      # plan 6, B5
        want = 'static:\n  - type: header\n    domains:\n      - "127.0.0.1:%d"\n    headers:\n      - key: "Authorization"\n        value: "JWT tok-alice-example"\n' % PORT
        base = "http://127.0.0.1:%d/" % PORT
        self.assertEqual(nuclei_cmd.secrets_yaml("tok-alice-example", base, "JWT").decode(), want)
        self.assertIn("type: bearertoken", nuclei_cmd.secrets_yaml("tok", base).decode())
        self.assertIn("type: bearertoken", nuclei_cmd.secrets_yaml("tok", base, "Bearer").decode())
        common.write_login(self.run_dir, "alice", {"path": "/api/login", "fields": ["email"], "token_field": "token", "scheme": "JWT"})
        self.run_ok("--role", "alice")
        self.assertEqual(self.private["file"][1], want)
        self.private.clear()
        self.run_ok("--role", "bob")
        self.assertIn("type: bearertoken", self.private["file"][1])
        self.private.clear()
        self.main(*self.nuclei("--role", "alice"), env={"DEEP_QA_ALICE_TOKEN": 'a"b'})                          # a quote stays inside the one JSON string
        self.assertIn('value: "JWT a\\"b"', self.private["file"][1])

    def test_a_token_with_a_quote_or_a_backslash_stays_one_string(self):
        for token in ('a"b', "a\\b", "x: y # z", "a'b"):
            self.private.clear()
            self.main(*self.nuclei("--role", "alice"), env={"DEEP_QA_ALICE_TOKEN": token})
            line = [l for l in self.private["file"][1].splitlines() if l.startswith("    token: ")][0]
            self.assertEqual(json.loads(line[len("    token: "):]), token)

    def test_without_a_role_no_credential_file_exists(self):
        self.run_ok()
        self.assertNotIn("file", self.private)
        self.assertNotIn("-sf", self.nuclei_args(self.guard_argv))
        self.assertFalse([w for w in self.guard_argv if "/cfg" in w])

    def test_a_dry_run_shows_the_private_file_as_a_stand_in(self):
        shown = json.dumps(self.dry("--role", "alice"))
        self.assertIn("<private>", shown)
        self.assertNotIn("tok-alice-example", shown)
        self.assertEqual(self.private, {})

    # ---- the templates

    def test_templates_are_mounted_read_only_from_the_pinned_archive(self):
        self.run_ok()
        self.assertIn(str(self.templates) + ":/templates:ro", self.guard_argv)
        self.assertEqual(self.nuclei_args(self.guard_argv)[self.nuclei_args(self.guard_argv).index("-t") + 1], "/templates/dast")
        self.assertEqual([m for m in self.mounts if ":/templates" in m], [str(self.templates) + ":/templates:ro"])
        self.assertFalse([m for m in self.mounts if m.endswith(":rw") and "/templates" in m])

    def test_the_templates_come_from_the_lock_install_and_not_from_anywhere_else(self):
        # the real install path: the folder `provision.py install --tool nuclei-templates` makes, in the tools folder
        tools_dir = make_project(self, {})
        env = {"DEEP_QA_TOOLS_DIR": str(tools_dir)}
        folder = provision.install_dir("nuclei-templates", LOCK, env) / "nuclei-templates-10.5.4"
        (folder / "dast").mkdir(parents=True)
        provision._write_marker(folder.parent, "nuclei-templates", LOCK["tools"]["nuclei-templates"],
                                sha256=LOCK["tools"]["nuclei-templates"]["assets"]["linux-x86_64"]["sha256"])
        out = io.StringIO()
        with mock.patch.object(nuclei_cmd, "RUNNER", self.runner), mock.patch.dict(os.environ, {**TOKENS, **env}), mock.patch("sys.stdout", out), \
                mock.patch.object(scanrun.common, "note", lambda root, run, detail, *, surface: self.notes.append(dict(detail))):
            rc = nuclei_cmd.main(["--root", str(self.root), *self.nuclei()])
        self.assertEqual(rc, 0)
        self.assertIn(str(folder) + ":/templates:ro", self.guard_argv)

    def test_templates_that_are_not_installed_are_exit_4_with_the_command_to_run(self):
        err = io.StringIO()
        with mock.patch.object(nuclei_cmd, "RUNNER", self.runner), mock.patch.dict(os.environ, {**TOKENS, "DEEP_QA_TOOLS_DIR": str(make_project(self, {}))}), \
                mock.patch("sys.stderr", err):
            rc = nuclei_cmd.main(["--root", str(self.root), *self.nuclei()])
        self.assertEqual(rc, 4)
        self.assertIn("provision.py install --tool nuclei-templates", err.getvalue())
        self.assertFalse([a for a in self.seen if "qa_guard.py" in " ".join(a[:3])])
        self.assertFalse((self.run_dir / "dast").exists())

    def test_a_missing_image_is_a_clear_exit_4(self):
        self.image = False
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc, _ = self.main(*self.nuclei())
        self.assertEqual(rc, 4)
        self.assertIn("provision.py install --tool nuclei", err.getvalue())
        self.assertFalse([a for a in self.seen if "qa_guard.py" in " ".join(a[:3])])
        self.assertFalse((self.run_dir / "dast").exists())

    # ---- the inputs

    def test_the_spec_is_copied_with_servers_that_are_exactly_the_target(self):
        self.run_ok()
        written = json.loads(self.inputs["spec.json"])
        self.assertEqual(written["servers"], [{"url": BASE}])
        self.assertEqual(written["paths"]["/items"]["get"]["parameters"][0]["name"], "q")
        self.assertNotIn("servers", written["paths"]["/items"])
        self.assertNotIn("servers", written["paths"]["/items"]["get"])
        text = self.inputs["spec.json"]
        for gone in ("prod.example.test", "internal.example.test", "elsewhere.example.test", "other.example.test"):
            self.assertNotIn(gone, text)
        self.assertEqual(json.loads((self.root / "openapi.json").read_text()), SPEC)       # the project's own file is untouched
        self.assertIn(str(self.folder / "spec.json") + ":/in/spec.json:ro", self.guard_argv)
        args = self.nuclei_args(self.guard_argv)
        self.assertEqual((args[args.index("-l") + 1], args[args.index("-im") + 1]), ("/in/spec.json", "openapi"))

    def test_a_target_with_a_path_prefix_is_the_servers_url_without_a_trailing_slash(self):
        self.run_ok(target=BASE + "/api/")
        self.assertEqual(json.loads(self.inputs["spec.json"])["servers"], [{"url": BASE + "/api"}])

    # ---- an ordinary spec must be sendable (fix round 1, item 1)

    def written_spec(self, spec, **kw):
        (self.root / "api.json").write_text(json.dumps(spec))
        self.run_ok("--openapi", "api.json", mode=(), **kw)
        return json.loads(self.inputs["spec.json"])

    def test_a_path_parameter_with_no_example_gets_a_placeholder_by_type(self):
        spec = {"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": {"/items/{id}": {"parameters": [
                    {"name": "shared", "in": "query", "required": True, "schema": {"type": "string", "format": "uuid"}}],
                "get": {"parameters": [
                    {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}},
                    {"name": "flag", "in": "query", "required": True, "schema": {"type": "boolean"}},
                    {"name": "tags", "in": "query", "required": True, "schema": {"type": "array", "items": {"type": "string"}}},
                    {"name": "X-Trace", "in": "header", "required": True, "schema": {"type": "string", "minLength": 4}},
                    {"name": "when", "in": "query", "required": False, "schema": {"type": "string", "format": "date-time"}},
                    {"name": "mode", "in": "query", "required": True, "schema": {"type": "string", "enum": ["a", "b"]}},
                    {"name": "has", "in": "query", "required": True, "schema": {"type": "string", "default": "kept"}},
                    {"name": "ex", "in": "query", "required": True, "schema": {"type": "string", "example": "mine"}},
                    {"name": "own", "in": "query", "required": True, "example": "top-level", "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "ok"}}}}}}
        written = self.written_spec(spec)
        shared = written["paths"]["/items/{id}"]["parameters"][0]["schema"]
        self.assertEqual(shared["example"], nuclei_cmd.UUID_PLACEHOLDER)
        self.assertRegex(shared["example"], r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
        got = {p["name"]: p["schema"] for p in written["paths"]["/items/{id}"]["get"]["parameters"]}
        self.assertEqual(got["id"]["example"], 1)
        self.assertIs(got["flag"]["example"], True)
        self.assertEqual(got["tags"]["example"], ["1"])
        self.assertEqual(got["X-Trace"]["example"], "1111")                              # minLength is met
        self.assertEqual(got["when"]["example"], "2026-01-01T00:00:00Z")                  # an optional one is filled too: Nuclei skips none
        self.assertNotIn("example", got["mode"])                                           # an enum has its first value already
        self.assertEqual((got["has"]["default"], "example" in got["has"]), ("kept", False))
        self.assertEqual(got["ex"]["example"], "mine")
        self.assertEqual(got["own"]["example"], "top-level")                              # the parameter's own example is the schema's
        self.assertEqual(json.loads((self.root / "api.json").read_text()), spec)           # the project's file is untouched

    def test_a_referenced_parameter_and_schema_are_filled_where_they_are_used(self):
        spec = {"openapi": "3.0.3", "info": {"title": "t", "version": "1"},
                "components": {"parameters": {"Id": {"name": "id", "in": "path", "required": True, "schema": {"$ref": "#/components/schemas/Num"}}},
                               "schemas": {"Num": {"type": "integer", "minimum": 7}}},
                "paths": {"/items/{id}": {"get": {"parameters": [{"$ref": "#/components/parameters/Id"}, {"$ref": "http://elsewhere.example.test/p.json"},
                                                                   {"$ref": "#/components/parameters/Missing"}],
                                                  "responses": {"200": {"description": "ok"}}}}}}
        written = self.written_spec(spec)
        self.assertEqual(written["components"]["parameters"]["Id"]["schema"]["example"], 7)           # placed where the reference points
        self.assertIn("{'$ref': 'http://elsewhere.example.test/p.json'}", str(written["paths"]["/items/{id}"]["get"]["parameters"]))   # left alone, never fetched

    def test_a_security_requirement_is_removed_so_the_secrets_file_alone_supplies_the_header(self):
        spec = {"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "security": [{"bearerAuth": []}],
                "components": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"},
                                                   "key": {"type": "apiKey", "in": "header", "name": "X-Key"}}},
                "paths": {"/a": {"get": {"security": [{"key": []}], "responses": {"200": {"description": "ok"}}}},
                          "/b": {"post": {"security": [], "responses": {"200": {"description": "ok"}}}}}}
        written = self.written_spec(spec)
        self.assertNotIn("security", written)
        self.assertNotIn("security", written["paths"]["/a"]["get"])
        self.assertNotIn("security", written["paths"]["/b"]["post"])
        self.assertIn("bearerAuth", written["components"]["securitySchemes"])                # the schemes stay: they document the API
        self.run_ok("--openapi", "api.json", "--role", "alice", mode=())
        self.assertIn("bearertoken", self.private["file"][1])                                  # and the header comes from the secrets file

    def test_swagger_two_parameters_get_a_default(self):
        swagger = {"swagger": "2.0", "info": {"title": "t", "version": "1"}, "host": "prod.example.test", "security": [{"k": []}],
                   "paths": {"/items/{id}": {"get": {"parameters": [
                       {"name": "id", "in": "path", "required": True, "type": "integer"},
                       {"name": "q", "in": "query", "required": True, "type": "string", "enum": ["x"]},
                       {"name": "body", "in": "body", "required": True, "schema": {"type": "object"}}],
                       "responses": {"200": {"description": "ok"}}}}}}
        written = self.written_spec(swagger)
        params = {p["name"]: p for p in written["paths"]["/items/{id}"]["get"]["parameters"]}
        self.assertEqual(params["id"]["default"], 1)
        self.assertNotIn("default", params["q"])
        self.assertNotIn("default", params["body"])
        self.assertNotIn("security", written)

    def test_every_request_skipped_is_a_failed_run_not_a_clean_one(self):
        self.report = ""
        self.log = SKIPPED_LOG                                                            # exit 0, an empty file, no targets loaded
        self.run_ok()
        note = self.notes[-1]
        self.assertEqual((note["status"], note["exit"], note["results"]), ("failed", 0, 0))
        self.assertIn("loaded no target", note["error"])
        self.assertIn("a parameter with no value", note["error"])
        self.log = GOOD_LOG.replace("Targets loaded for current scan: 4", "Targets loaded for current scan: 0")
        self.run_ok()
        self.assertEqual(self.notes[-1]["status"], "failed")
        self.log = GOOD_LOG.replace("Templates loaded for current scan: 55", "Templates loaded for current scan: 0")
        self.run_ok()
        self.assertIn("no template", self.notes[-1]["error"])
        self.log = GOOD_LOG
        self.run_ok()
        self.assertEqual(self.notes[-1]["status"], "ran")

    def test_the_log_reasons_read_what_nuclei_prints(self):
        self.assertEqual(nuclei_cmd.log_reasons(GOOD_LOG), [])
        self.assertEqual(len(nuclei_cmd.log_reasons(SKIPPED_LOG)), 1)
        self.assertEqual(len(nuclei_cmd.log_reasons("")), 1)

    def test_a_swagger_two_spec_keeps_only_the_targets_host(self):
        swagger = {"swagger": "2.0", "info": {"title": "t", "version": "1"}, "host": "prod.example.test", "basePath": "/v1",
                   "schemes": ["https"], "paths": {"/items": {"get": {"responses": {"200": {"description": "ok"}}}}}}
        (self.root / "swagger.json").write_text(json.dumps(swagger))
        self.run_ok("--openapi", "swagger.json", mode=())
        written = json.loads(self.inputs["spec.json"])
        self.assertEqual((written["host"], written.get("basePath"), written["schemes"]), ("127.0.0.1:%d" % PORT, None, ["http"]))
        args = self.nuclei_args(self.guard_argv)
        self.assertEqual(args[args.index("-im") + 1], "swagger")
        self.assertNotIn("prod.example.test", self.inputs["spec.json"])

    def test_a_swagger_two_spec_under_a_path_prefix_keeps_the_prefix_of_the_target_only(self):
        swagger = {"swagger": "2.0", "info": {"title": "t", "version": "1"}, "host": "prod.example.test", "basePath": "/v1",
                   "schemes": ["https", "http"], "paths": {"/items": {"get": {"responses": {"200": {"description": "ok"}}}}}}
        (self.root / "swagger.json").write_text(json.dumps(swagger))
        self.run_ok("--openapi", "swagger.json", mode=(), target=BASE + "/api/")
        written = json.loads(self.inputs["spec.json"])
        self.assertEqual((written["host"], written["basePath"], written["schemes"]), ("127.0.0.1:%d" % PORT, "/api", ["http"]))

    def test_a_document_that_is_not_an_openapi_or_swagger_spec_is_refused(self):
        for name, text in (("a.json", "[]"), ("b.json", "{}"), ("c.json", '{"openapi": 3}'), ("d.json", "not json"), ("e.json", '{"paths": {}}')):
            (self.root / name).write_text(text)
            self.assertEqual(self.main(*self.nuclei("--openapi", name, mode=()))[0], 2, name)
        self.assertEqual([a for a in self.seen if "qa_guard.py" in " ".join(a[:3])], [])
        self.assertFalse((self.run_dir / "dast").exists())

    def test_a_yaml_spec_is_read_through_the_pinned_yq_and_written_as_json(self):
        (self.root / "api.yaml").write_text("openapi: 3.0.3\n")
        with mock.patch.object(app_model, "yaml_to_json", lambda path, run=None: SPEC):
            self.run_ok("--openapi", "api.yaml", mode=())
        self.assertEqual(json.loads(self.inputs["spec.json"])["servers"], [{"url": BASE}])
        with mock.patch.object(app_model, "yaml_to_json", side_effect=provision.NotInstalled("yq: the image is missing")):
            self.assertEqual(self.main(*self.nuclei("--openapi", "api.yaml", mode=()))[0], 4)
        with mock.patch.object(app_model, "yaml_to_json", side_effect=app_model.Exit(5, "bad yaml")):
            self.assertEqual(self.main(*self.nuclei("--openapi", "api.yaml", mode=()))[0], 5)

    def test_a_spec_or_list_outside_the_project_is_refused_and_nothing_starts(self):
        outside = make_project(self, {"openapi.json": json.dumps(SPEC), "urls.txt": BASE + "/\n"})
        (self.root / "link.json").symlink_to(outside / "openapi.json")
        for option, given in (("--openapi", str(outside / "openapi.json")), ("--openapi", "link.json"),
                              ("--openapi", "../" + outside.name + "/openapi.json"), ("--urls", str(outside / "urls.txt"))):
            self.assertEqual(self.main("nuclei", "--run", RUN, "--target", BASE + "/", option, given)[0], 2, given)
        self.assertEqual([a for a in self.seen if a[:2] == ["docker", "run"] or "qa_guard.py" in " ".join(a[:3])], [])
        self.assertFalse((self.run_dir / "dast").exists())

    def test_urls_list_holds_only_guarded_targets(self):
        lines = ["# the app model's pages", "", BASE + "/", BASE + "/search?q=a", BASE + "/search?q=a", BASE + "/api/items?id=1&x=2",
                 "http://127.0.0.1:%d/other-port" % (PORT + 1), "https://127.0.0.1:%d/https" % PORT, "http://prod.example.test/x?id=1",
                 "http://localhost:%d/name" % PORT]
        (self.root / "urls.txt").write_text("\n".join(lines) + "\n")
        out = self.run_ok("--urls", "urls.txt", mode=())
        kept = self.inputs["urls.txt"].splitlines()
        self.assertEqual(kept, [BASE + "/", BASE + "/search?q=a", BASE + "/api/items?id=1&x=2"])      # one origin, once each, queries kept
        for refused in ("prod.example.test", "localhost", str(PORT + 1), "https://"):
            self.assertNotIn(refused, self.inputs["urls.txt"])
        args = self.nuclei_args(self.guard_argv)
        self.assertEqual((args[args.index("-l") + 1], args[args.index("-im") + 1]), ("/in/urls.txt", "list"))
        self.assertEqual((out["input"], out["urls"], out["dropped"]), ("list", 3, 4))
        self.assertIn("prod.example.test", out["other_origins"][0] + "".join(out["other_origins"]))
        self.assertIn(str(self.folder / "urls.txt") + ":/in/urls.txt:ro", self.guard_argv)

    def test_a_fragment_is_cut_off_and_counted_not_refused(self):                           # fix round 1, item 7
        lines = [BASE + "/", BASE + "/#/basket", BASE + "/#/login", BASE + "/rest/x?id=1#/frag", BASE + "/rest/x?id=1",
                 "# a comment with a #hash", "http://prod.example.test/#/other"]
        (self.root / "urls.txt").write_text("\n".join(lines) + "\n")
        out = self.run_ok("--urls", "urls.txt", mode=())
        self.assertEqual(self.inputs["urls.txt"].splitlines(), [BASE + "/", BASE + "/rest/x?id=1"])        # the URL before the # stays, once
        self.assertEqual((out["urls"], out["fragments"], out["dropped"]), (2, 4, 1))
        found = nuclei_cmd.guarded_urls("%s/a#x\n%s/b\n" % (BASE, BASE), BASE + "/")
        self.assertEqual((found.kept, found.fragments, found.dropped), ([BASE + "/a", BASE + "/b"], 1, 0))
        self.assertEqual(nuclei_cmd.guarded_urls("%s/\n" % BASE, BASE + "/").fragments, 0)
        with self.assertRaises(ValueError):                                                    # a list of fragments only has no request
            nuclei_cmd.guarded_urls("# only a comment\n", BASE + "/")

    def test_a_list_of_staging_urls_keeps_the_proxy_pairs_only(self):
        (self.root / "urls.txt").write_text("http://shop.example.test/a?id=1\nhttp://shop.example.test:8080/b?id=2\nhttp://prod.example.test/c?id=3\n")
        rc, text = self.main(*self.nuclei("--urls", "urls.txt", mode=(), target="http://shop.example.test/"), judge=allow_all())
        self.assertEqual(rc, 0, text)
        self.assertEqual(self.inputs["urls.txt"].splitlines(), ["http://shop.example.test/a?id=1"])
        self.assertEqual(self.egress_calls[0][2], [egress.Allowed("shop.example.test", 80)])       # the proxy lets through the target's pair only

    def test_a_bad_line_in_the_list_is_a_usage_error_with_its_number(self):
        for bad in ("ftp://127.0.0.1/", "http://u:p@127.0.0.1:%d/" % PORT, BASE + '/a"b', "just words", BASE + "/a b"):
            (self.root / "urls.txt").write_text("%s/ok\n%s\n" % (BASE, bad))
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                rc, _ = self.main(*self.nuclei("--urls", "urls.txt", mode=()))
            self.assertEqual(rc, 2, bad)
            self.assertIn("line 2", err.getvalue())
            self.assertNotIn("u:p@", err.getvalue())
            self.assertIn("double quote", err.getvalue())              # the message names what is refused
        (self.root / "urls.txt").write_text("http://prod.example.test/a?x=1\n")
        self.assertEqual(self.main(*self.nuclei("--urls", "urls.txt", mode=()))[0], 2)               # nothing of the target's origin is left
        (self.root / "urls.txt").write_text("".join("%s/p%d?id=1\n" % (BASE, n) for n in range(nuclei_cmd.MAX_URLS + 1)))
        self.assertEqual(self.main(*self.nuclei("--urls", "urls.txt", mode=()))[0], 2)

    def test_exactly_one_input_is_required(self):
        self.assertEqual(self.main("nuclei", "--run", RUN, "--target", BASE + "/")[0], 2)
        self.assertEqual(self.main("nuclei", "--run", RUN, "--target", BASE + "/", "--openapi", "openapi.json", "--urls", "urls.txt")[0], 2)

    def test_a_target_is_a_plain_http_origin(self):
        for bad in ("127.0.0.1", "ftp://127.0.0.1/", "http://u:p@127.0.0.1:%d/" % PORT, BASE + "/?a=1", BASE + "/#x", "http://"):
            self.assertEqual(self.main(*self.nuclei(target=bad), dry=True)[0], 2, bad)

    # ---- the run folder

    def test_the_run_folder_holds_the_inputs_the_invocation_and_nothing_secret(self):
        out = self.run_ok("--role", "alice")
        folder = self.run_dir / "dast" / "nuclei" / "1"
        self.assertEqual(self.folder, folder)
        invocation = json.loads((folder / "invocation.json").read_text())
        self.assertEqual((invocation["tool"], invocation["target"], invocation["role"], invocation["route"], invocation["input"]),
                         ("nuclei", BASE + "/", "alice", "sandbox", "openapi"))
        self.assertEqual(invocation["rate_per_minute"], 300)
        self.run_ok()
        self.assertTrue((self.run_dir / "dast" / "nuclei" / "2" / "spec.json").is_file())
        self.assertEqual(out["out"], str(folder))

    def test_a_dry_run_creates_nothing(self):
        self.dry()
        self.dry("--urls", "urls.txt", mode=())
        self.assertFalse((self.run_dir / "dast").exists())
        self.assertEqual([a for a in self.seen if a[:3] == ["docker", "image", "inspect"]], [])
        self.assertEqual(self.notes, [])

    def test_the_runner_waits_a_little_longer_than_the_guard_and_the_guard_for_the_budget(self):
        self.main(*self.nuclei("--max-minutes", "7"))
        guard = self.guard_argv
        self.assertEqual(int(guard[guard.index("--timeout") + 1]), 7 * 60)
        self.assertEqual(self.kw["timeout"] - int(guard[guard.index("--timeout") + 1]), int(common.GUARD_SLACK))
        for bad in ("0", "241", "x"):
            self.assertEqual(self.main(*self.nuclei("--max-minutes", bad), dry=True)[0], 2, bad)

    # ---- the pace

    def set_local_rate(self, rps):
        text = SCOPE.replace("match: 127.0.0.1\n    env: local\n    classes: [observe, mutate, active-scan]\n    rate: {rps: 5, burst: 10}",
                             "match: 127.0.0.1\n    env: local\n    classes: [observe, mutate, active-scan]\n    rate: {rps: %s, burst: 10}" % rps)
        self.assertNotEqual(text, SCOPE)
        (self.root / ".deep-qa/scope.yml").write_text(text)

    def test_rates_of_a_half_and_of_two_requests_a_second_reach_the_command(self):
        self.set_local_rate("0.5")
        self.assertEqual(self.main(*self.nuclei(), dry=True)[0], 0)             # unlike ZAP, a scope under 1 a second is not refused
        args = self.nuclei_args(json.loads(self.main(*self.nuclei(), dry=True)[1]))
        self.assertEqual((args[args.index("-rl") + 1], args[args.index("-rld") + 1]), ("1", "2000ms"))
        self.set_local_rate("2")
        args = self.nuclei_args(json.loads(self.main(*self.nuclei(), dry=True)[1]))
        self.assertEqual(args[args.index("-rl") + 1], "2")
        self.assertNotIn("-rld", args)
        self.run_ok()
        self.assertEqual(json.loads((self.folder / "invocation.json").read_text())["rate_per_minute"], 120)

    def test_the_default_rate_of_a_target_without_one_is_used(self):
        text = SCOPE.replace("    rate: {rps: 5, burst: 10}\n  - id: slow", "  - id: slow", 1)
        self.assertNotEqual(text, SCOPE)
        (self.root / ".deep-qa/scope.yml").write_text(text)
        args = self.nuclei_args(json.loads(self.main(*self.nuclei(), dry=True)[1]))
        self.assertEqual(args[args.index("-rl") + 1], "2")                       # the guard's default

    # ---- what happens after

    def good_report(self):
        return FIXTURE.read_text()

    def test_the_ledger_note_of_a_run(self):
        self.report = self.good_report()
        out = self.run_ok()
        note = self.notes[-1]
        self.assertEqual(set(note), {"scanner", "status", "exit", "results", "seconds"})
        self.assertEqual((note["scanner"], note["status"], note["exit"], note["results"]), ("nuclei", "ran", 0, 5))
        self.assertIsInstance(note["seconds"], float)
        self.assertEqual((out["tool"], out["status"], out["exit"], out["results"]), ("nuclei", "ran", 0, 5))

    def test_a_run_with_no_findings_ran_and_one_with_no_output_file_or_a_crash_failed(self):
        self.report = ""
        self.run_ok()
        self.assertEqual((self.notes[-1]["status"], self.notes[-1]["results"]), ("ran", 0))        # an empty file is a scan that found nothing
        self.report = None
        self.run_ok()                                                   # a finished scan that wrote no file (Nuclei 3.11.1 always writes one)
        self.assertEqual((self.notes[-1]["status"], self.notes[-1]["results"]), ("ran", 0))
        self.log = "[INF] Templates loaded for current scan: 55\n"      # no scan at all and no file
        self.run_ok()
        self.assertEqual((self.notes[-1]["status"], self.notes[-1]["results"]), ("failed", 0))
        self.assertIn("no output file", self.notes[-1]["error"])
        self.log = GOOD_LOG
        self.report = ""
        self.guard_status = 1                                                                      # Nuclei's fatal exit
        self.run_ok()
        self.assertEqual((self.notes[-1]["status"], self.notes[-1]["exit"]), ("failed", 1))
        self.assertIn("Nuclei exited with 1", self.notes[-1]["error"])
        self.guard_status = 137
        self.run_ok()
        self.assertEqual(self.notes[-1]["status"], "failed")

    def test_every_attempt_leaves_a_ledger_note_and_its_own_status(self):
        want = {124: ("failed", "timeout", "timed out"), 125: ("refused", "refused", "refused"),
                126: ("failed", "failed", "could not be executed"), 127: ("failed", "failed", "not found")}
        for code, (note_status, shown_status, words) in want.items():
            self.notes.clear()
            self.guard_status = code
            rc, out = self.main(*self.nuclei())
            self.assertEqual(rc, code)
            note = self.notes[-1]
            self.assertEqual((note["scanner"], note["status"], note["exit"], note["results"]), ("nuclei", note_status, code, 0), code)
            self.assertIsInstance(note["seconds"], float)
            self.assertIn(words, note["error"], code)
            self.assertEqual(set(note) - {"error"}, {"scanner", "status", "exit", "results", "seconds"})
            summary = json.loads(out.strip().splitlines()[-1])
            self.assertEqual((summary["status"], summary["exit"]), (shown_status, code), code)

    # ---- what a run says about itself: the last counts, and what a timeout kept (plan 6, T4: 63, 85)

    def test_the_command_asks_for_periodic_statistics_and_nothing_else_new(self):
        args = self.nuclei_args(self.dry())
        self.assertIn("-stats", args)
        self.assertEqual(args[args.index("-si") + 1], str(nuclei_cmd.STATS_INTERVAL_SECONDS))
        for never in ("-sj", "-stats-json", "-mp", "-metrics-port", "-hps", "-http-stats"):
            self.assertNotIn(never, args)                                  # text statistics on stderr: no port, no extra capture

    def test_nuclei_prints_the_last_stats_and_a_timeout_says_how_many_partial_lines_exist(self):
        self.log = (FIXTURES / "log-with-stats.txt").read_text()
        self.report = self.good_report()
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            out = self.run_ok()
        self.assertEqual((out["templates"], out["requests"], out["errors"], out["results"]), (55, 331, 2, 5))      # the LAST line of the log, not the first
        self.assertIn("55 templates, 331 requests, 2 errors, 5 results", err.getvalue())
        self.assertNotIn("partial_results", out)                                              # a run that ended says nothing of partial lines
        self.assertEqual(set(self.notes[-1]), {"scanner", "status", "exit", "results", "seconds"})
        # a timeout keeps the lines Nuclei had written: 12 here, and 0 is said as 0
        self.guard_status = 124
        self.report = "".join(json.dumps({"template-id": "t%d" % n, "info": {"severity": "low"}}) + "\n" for n in range(12))
        rc, text = self.main(*self.nuclei())
        timed = json.loads(text.strip().splitlines()[-1])
        self.assertEqual((rc, timed["status"], timed["partial_results"], timed["requests"]), (124, "timeout", 12, 331))
        self.report = ""
        timed = json.loads(self.main(*self.nuclei())[1].strip().splitlines()[-1])
        self.assertEqual(timed["partial_results"], 0)
        self.assertIsInstance(timed["partial_results"], int)
        self.report = None                                                                     # no file at all: still 0, said as 0
        timed = json.loads(self.main(*self.nuclei())[1].strip().splitlines()[-1])
        self.assertEqual(timed["partial_results"], 0)

    def test_a_log_without_a_stats_line_gives_the_loaded_templates_and_says_the_rest_is_unknown(self):
        self.log = (FIXTURES / "log-without-stats.txt").read_text()
        self.report = self.good_report()
        out = self.run_ok()
        self.assertEqual((out["templates"], out["requests"], out["errors"]), (55, None, None))
        self.log = ""
        out = self.run_ok()
        self.assertEqual((out["templates"], out["requests"], out["errors"]), (None, None, None))

    def test_the_stats_reader_takes_the_last_line_and_ignores_text_that_is_not_one(self):
        read = nuclei_cmd.read_stats
        self.assertEqual(read((FIXTURES / "log-with-stats.txt").read_text()),
                         {"templates": 55, "requests": 331, "errors": 2, "requests_planned": None, "percent": None})
        self.assertEqual(read("[0:00:10] | Templates: 7 | Hosts: 1 | RPS: 0 | Matched: 0 | Errors: 0 | Requests: 5/5 (100%)"),
                         {"templates": 7, "requests": 5, "errors": 0, "requests_planned": None, "percent": None})
        self.assertEqual(read("Templates: many | Requests: lots"),
                         {"templates": None, "requests": None, "errors": None, "requests_planned": None, "percent": None})

    # ---- plan 6, lane security-dast: F4 (statistics lines of the real engine), F5/A1 (a list without parameters), A2 (array parameters)

    JSON_STATS_1 = ('{"duration":"0:00:20","errors":"2","hosts":"1","matched":"0","percent":"33","requests":"113","rps":"5",'
                    '"templates":"55","total":"340"}')
    JSON_STATS_2 = ('{"duration":"0:00:40","errors":"2","hosts":"1","matched":"0","percent":"97","requests":"331","rps":"8",'
                    '"templates":"55","total":"340"}')

    def test_json_statistics_lines_are_read(self):
        log = "[INF] Targets loaded for current scan: 4\n%s\n%s\n[INF] Scan completed in 41.2s. No results found.\n" % (
            self.JSON_STATS_1, self.JSON_STATS_2)
        self.assertEqual(nuclei_cmd.read_stats(log), {"templates": 55, "requests": 331, "errors": 2, "requests_planned": 340, "percent": 97})
        # integers are as good as digit strings, and only a line that starts with `{` and parses strictly counts
        self.assertEqual(nuclei_cmd.read_stats('{"templates":7,"requests":5,"errors":0,"total":9,"percent":55}'),
                         {"templates": 7, "requests": 5, "errors": 0, "requests_planned": 9, "percent": 55})
        self.assertEqual(nuclei_cmd.read_stats('{"templates":"many","requests":"lots","errors":"-1","percent":"x"}'),
                         {"templates": None, "requests": None, "errors": None, "requests_planned": None, "percent": None})
        self.assertEqual(nuclei_cmd.read_stats('{"templates":"7","requests":"5"}\n{"templates":"8","requests":"9"')["requests"], 5)    # a cut last line is no line
        # a log with garbage lines and a JSON line without `requests`: not known, which is not 0
        garbage = "[INF] Targets loaded for current scan: 4\n{not json\n[]\n{\"templates\":\"55\",\"errors\":\"1\"}\nnoise\n"
        self.assertEqual(nuclei_cmd.read_stats(garbage), {"templates": 55, "requests": None, "errors": 1, "requests_planned": None, "percent": None})

    def test_json_statistics_reach_the_printed_json_and_a_stop_before_the_end_is_said(self):
        self.log = "[INF] Targets loaded for current scan: 4\n%s\n%s\n" % (self.JSON_STATS_1, self.JSON_STATS_1.replace('"113"', '"120"'))
        self.report = self.good_report()
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            out = self.run_ok()
        self.assertEqual((out["templates"], out["requests"], out["errors"], out["requests_planned"], out["percent"]), (55, 120, 2, 340, 33))
        self.assertIn("55 templates, 120 requests of 340 planned, 2 errors", err.getvalue())
        self.assertIn("nuclei stopped at 33 percent of its requests: results cover only part of the plan", err.getvalue())
        # a run that reached 100 percent says nothing of the kind, and neither does a log with no percent
        self.log = "[INF] Targets loaded for current scan: 4\n%s\n" % self.JSON_STATS_2.replace('"97"', '"100"')
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            out = self.run_ok()
        self.assertEqual(out["percent"], 100)
        self.assertNotIn("stopped at", err.getvalue())
        self.log = GOOD_LOG
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            out = self.run_ok()
        self.assertEqual((out["requests_planned"], out["percent"]), (None, None))
        self.assertNotIn("stopped at", err.getvalue())

    def test_a_finished_scan_that_ends_below_100_percent_does_not_say_it_stopped(self):       # web-api-security-I3
        # the last statistics line comes every 20 seconds, so the one before a normal finish is usually below 100
        self.log = "[INF] Targets loaded for current scan: 4\n%s\n[INF] Scan completed in 41.2s. 3 matches found.\n" % self.JSON_STATS_2
        self.report = self.good_report()
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            out = self.run_ok()
        self.assertEqual(out["percent"], 97)                                                  # the number is still printed
        self.assertNotIn("stopped at", err.getvalue())

    def test_a_run_cut_by_the_time_limit_says_it_stopped_below_100_percent(self):             # web-api-security-I3
        self.log = "[INF] Targets loaded for current scan: 4\n%s\n" % self.JSON_STATS_1
        self.report = self.good_report()
        self.guard_status = 124
        err = io.StringIO()
        with mock.patch("sys.stderr", err), mock.patch("sys.stdout", io.StringIO()):
            rc, _ = self.main(*self.nuclei())
        self.assertEqual(rc, 124)
        self.assertIn("nuclei stopped at 33 percent of its requests", err.getvalue())

    def test_a_carriage_return_refreshed_line_gives_the_last_update(self):
        lines = ["[0:00:20] | Templates: 55 | Hosts: 4 | RPS: 9 | Matched: 1 | Errors: 0 | Requests: 180/340 (52%)",
                 "[0:00:30] | Templates: 55 | Hosts: 4 | RPS: 9 | Matched: 1 | Errors: 1 | Requests: 250/340 (73%)",
                 "[0:00:40] | Templates: 55 | Hosts: 4 | RPS: 8 | Matched: 3 | Errors: 2 | Requests: 331/340 (97%)"]
        found = nuclei_cmd.read_stats("[INF] Targets loaded for current scan: 4\n" + "\r".join(lines))
        self.assertEqual((found["templates"], found["requests"], found["errors"]), (55, 331, 2))
        mixed = nuclei_cmd.read_stats("\r".join([self.JSON_STATS_1, lines[0], self.JSON_STATS_2]))          # the last of either shape wins
        self.assertEqual((mixed["requests"], mixed["percent"]), (331, 97))

    def test_a_list_without_parameters_is_warned_about(self):
        (self.root / "urls.txt").write_text("".join("%s/page%d\n" % (BASE, n) for n in range(4)))
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            out = self.run_ok("--urls", "urls.txt", mode=())
        self.assertEqual((out["urls"], out["with_query"]), (4, 0))
        self.assertIn("only 0 of 4 URLs have a query string: Nuclei fuzzes parameters, so this run tests little; "
                      "list the pages of the app model with their parameters", err.getvalue())
        self.assertEqual(out["status"], "ran")                                       # status and exit code are unchanged
        (self.root / "urls.txt").write_text("%s/a?id=1\n%s/b?id=1\n%s/c?id=1\n%s/d\n" % (BASE, BASE, BASE, BASE))
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            out = self.run_ok("--urls", "urls.txt", mode=())
        self.assertEqual((out["urls"], out["with_query"]), (4, 3))
        self.assertNotIn("have a query string", err.getvalue())
        # below ten percent is warned about too; an OpenAPI input has no such field
        (self.root / "urls.txt").write_text("".join("%s/p%d\n" % (BASE, n) for n in range(19)) + BASE + "/q?id=1\n")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            out = self.run_ok("--urls", "urls.txt", mode=())
        self.assertEqual(out["with_query"], 1)
        self.assertIn("only 1 of 20 URLs have a query string", err.getvalue())
        self.assertNotIn("with_query", self.run_ok())

    def test_array_parameters_are_percent_encoded_and_the_origin_check_stays_on_the_host(self):
        text = "%s/items?ids[]=1&ids[]=2\n%s/m[0]/x?a[b]=1\nhttp://prod.example.test/y?a[]=1\n" % (BASE, BASE)
        found = nuclei_cmd.guarded_urls(text, BASE + "/")
        self.assertEqual(found.kept, [BASE + "/items?ids%5B%5D=1&ids%5B%5D=2", BASE + "/m%5B0%5D/x?a%5Bb%5D=1"])
        self.assertEqual((found.dropped, found.others, found.with_query), (1, ["http://prod.example.test"], 2))
        self.assertEqual(nuclei_cmd.guarded_urls("%s/a?x[]=1\n%s/a?x%%5B%%5D=1\n" % (BASE, BASE), BASE + "/").kept, [BASE + "/a?x%5B%5D=1"])
        for bad in ("http://[::1]:%d/a?x=1" % PORT, "http://127.0.0.1[:%d/a" % PORT, "http://127.0.0.1:%d[/a" % PORT):
            with self.assertRaises(ValueError, msg=bad):                            # a bracket in the host part is still no URL of ours
                nuclei_cmd.guarded_urls(bad + "\n", BASE + "/")
        # an end to end run writes the encoded form into the list Nuclei reads
        (self.root / "urls.txt").write_text("%s/items?ids[]=1\n" % BASE)
        out = self.run_ok("--urls", "urls.txt", mode=())
        self.assertEqual(self.inputs["urls.txt"].splitlines(), [BASE + "/items?ids%5B%5D=1"])
        self.assertEqual(out["urls"], 1)

    def test_a_refused_second_scanner_leaves_no_new_numbered_folder(self):                    # plan 6, T4, carried from T8
        self.assertEqual(self.main(*self.nuclei())[0], 0)
        self.assertEqual(sorted(p.name for p in (self.run_dir / "dast/nuclei").iterdir()), ["1"])
        fd = scanrun._hold_scanner(self.root, RUN, "zap")
        try:
            self.assertEqual(self.main(*self.nuclei())[0], 4)
        finally:
            scanrun.locking.release(fd)
        self.assertEqual(sorted(p.name for p in (self.run_dir / "dast/nuclei").iterdir()), ["1"])
        self.assertEqual(self.main(*self.nuclei())[0], 0)
        self.assertEqual(sorted(p.name for p in (self.run_dir / "dast/nuclei").iterdir()), ["1", "2"])

    def test_a_nuclei_timeout_removes_its_container_by_its_labels(self):                  # Review Focus 5
        self.guard_status = 124
        self.engine_rows = [{"ID": "0123456789ab", "Names": "quirky_nuclei", "Labels": "deep-qa.run=%s,deep-qa.tool=nuclei" % RUN}]
        rc, _ = self.main(*self.nuclei())
        self.assertEqual(rc, 124)
        listing = [a for a in self.seen if a[:3] == ["docker", "ps", "-a"]]
        self.assertEqual(len(listing), 1)
        self.assertIn("label=deep-qa.run=%s" % RUN, listing[0])
        self.assertIn("label=deep-qa.tool=nuclei", listing[0])
        self.assertEqual([a for a in self.seen if a[:2] == ["docker", "rm"]], [["docker", "rm", "-f", "0123456789ab"]])

    def test_a_runner_that_raises_still_removes_the_container_and_then_the_proxy(self):
        self.explode = True
        self.engine_rows = [{"ID": "0123456789ab", "Names": "x", "Labels": "deep-qa.run=%s,deep-qa.tool=nuclei" % RUN}]
        rc, _ = self.main(*self.nuclei(target="http://shop.example.test/"), judge=allow_all())
        self.assertEqual(rc, 5)
        self.assertEqual(self.order, ["rm", "stop"])

    def test_another_runs_container_and_a_normal_run_are_left_alone(self):
        self.guard_status = 124
        self.engine_rows = [{"ID": "aaaaaaaaaaaa", "Names": "x", "Labels": "deep-qa.run=20261209-101501-beef,deep-qa.tool=nuclei"},
                            {"ID": "bbbbbbbbbbbb", "Names": "y", "Labels": "deep-qa.run=%s,deep-qa.tool=zap" % RUN}]
        self.main(*self.nuclei())
        self.assertEqual([a for a in self.seen if a[:2] == ["docker", "rm"]], [])
        self.seen.clear()
        self.guard_status = 0
        self.main(*self.nuclei())
        self.assertEqual([a for a in self.seen if a[:2] == ["docker", "rm"] or a[:3] == ["docker", "ps", "-a"]], [])

    def test_nuclei_raw_request_is_masked(self):                                         # Review Focus 2
        self.report = self.good_report()
        self.run_ok("--role", "alice")
        raw = (self.folder / "nuclei.jsonl").read_text()
        self.assertNotIn("tok-alice-example", raw)         # the role's token is hidden by value in Nuclei's own file, wherever it appears
        self.assertIn("***", raw)
        done = dast_import.candidates("nuclei", self.folder, run_dir=self.run_dir)
        text = json.dumps(done)
        for found in (self.run_dir / "evidence/dast/nuclei").glob("*.json"):
            text += found.read_text()
        for secret in ("tok-alice-example", "demo-session-value", "Bearer tok"):
            self.assertNotIn(secret, text)
        self.assertGreater(len(done["candidates"]), 0)

    def test_nuclei_is_a_scan_network_tool_and_only_at_the_active_scan_class(self):
        self.assertIn("nuclei", provision.SCAN_NET_TOOLS)
        self.assertEqual(LOCK["tools"]["nuclei"]["class"], "active-scan")
        for argv in (self.dry(), self.dry("--role", "alice"), self.dry("--urls", "urls.txt", mode=())):
            self.assertEqual(argv[argv.index("--class") + 1], "active-scan")
            self.assertEqual(tools.required_class(self.tail(argv)), "active-scan")
            self.assertTrue(argv[2].endswith("qa_guard.py"))
            self.assertEqual(argv[argv.index("--target") + 1], BASE + "/")

    def test_a_secret_in_the_stderr_tail_of_a_failure_is_masked(self):
        self.guard_status = 125
        err = io.StringIO()
        original = self.runner

        def noisy(argv, **kw):
            code, out, e = original(argv, **kw)
            return (code, out, "denied: Authorization: Bearer tok-alice-example") if code == 125 else (code, out, e)
        with mock.patch.object(nuclei_cmd, "RUNNER", noisy), mock.patch.object(scanrun.common, "note", lambda r, i, d, *, surface: self.notes.append(dict(d))), \
                mock.patch.dict(os.environ, TOKENS), mock.patch("sys.stderr", err):
            nuclei_cmd.main(["--root", str(self.root), *self.nuclei("--role", "alice")])
        self.assertNotIn("tok-alice-example", err.getvalue())
        self.assertNotIn("tok-alice-example", json.dumps(self.notes))


if __name__ == "__main__":
    unittest.main()
