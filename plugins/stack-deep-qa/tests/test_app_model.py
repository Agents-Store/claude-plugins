from __future__ import annotations

import contextlib
import io
import json
import subprocess
import uuid
from unittest import mock

from helpers import *  # noqa: F401,F403
import app_model
import compose_read
import common
import provision
import scope_yaml

FIX = PLUGIN / "tests/fixtures"
APP = DEEPQA / "app_model.py"
RUN = "20261204-101500-abcd"
SCOPE = """version: 1
project: demo
targets:
  - id: shop
    kind: url
    match: "https://shop.example.test"
    env: local
    classes: [observe]
"""


class Model(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/.gitignore": "*\n"})

    def cli(self, *args):
        return run_py(APP, "--root", str(self.root), *args, cwd=self.root)

    def nodes(self):
        return app_model.load(self.root)["nodes"]

    def test_static_and_dynamic_sightings_merge_to_both(self):
        a = {"kind": "operation", "surface": "api", "source": "static", "method": "GET", "path": "/orders/{id}",
             "roles": ["user"], "risk": ["data"], "seen": "2026-12-04T10:00:00Z", "where": "src/orders.ts:12"}
        b = dict(a, source="dynamic", roles=["admin"], risk=["admin"], seen="2026-12-04T11:00:00Z", where=None)
        m = app_model.merge_node(a, b)
        self.assertEqual((m["source"], m["roles"], m["risk"], m["seen"], m["where"]),
                         ("both", ["admin", "user"], ["admin", "data"], "2026-12-04T11:00:00Z", "src/orders.ts:12"))

    def test_noir_import_is_tolerant(self):                                     # Review Focus 2
        self.assertEqual(self.cli("import-noir", str(FIX / "noir/endpoints.json")).returncode, 0)
        self.assertIn("api:GET:/api/orders/{id}", self.nodes())
        self.assertIn("api:POST:/api/orders", self.nodes())
        self.assertEqual(self.nodes()["api:GET:/api/orders/{id}"]["where"], "app/api/orders/route.ts:12")
        hostile = self.root / "bad.json"
        hostile.write_bytes(b'[{"url": "/a", "method": "GET"}, {"url": 5}, "x", {"method": "GET"}, ' + b"[" * 5000 + b"]")
        r = self.cli("import-noir", str(hostile))
        self.assertEqual(r.returncode, 5)
        hostile.write_bytes(b'[{"url": "/a", "method": "GET"}, {"url": 5}, "x", {"method": "GET"}]')
        r = self.cli("import-noir", str(hostile))
        self.assertEqual((r.returncode, json.loads(r.stdout)["skipped"]), (0, 3))

    def test_an_entry_with_an_unparseable_url_is_skipped_not_fatal(self):
        bad = self.root / "bad-url.json"
        bad.write_text('[{"url": "http://[bad", "method": "GET"}, {"url": "/a", "method": "GET"}]')
        r = self.cli("import-noir", str(bad))
        self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {"added": 1, "updated": 0, "skipped": 1}), r.stderr)
        self.assertEqual(list(self.nodes()), ["api:GET:/a"])

    def test_a_node_with_a_method_that_is_not_text_exits_two(self):
        for method in (5, ["GET"], {"a": 1}):
            r = self.cli("add", "--node", json.dumps({"kind": "operation", "surface": "api", "path": "/a", "method": method}))
            self.assertEqual(r.returncode, 2, method)
            self.assertNotIn("Traceback", r.stderr)

    def test_openapi_import_reads_paths_and_methods(self):
        self.cli("import-openapi", str(FIX / "openapi/shop.json"))
        ids = set(self.nodes())
        self.assertTrue({"api:GET:/products", "api:POST:/orders", "api:DELETE:/orders/{id}"} <= ids)
        self.assertNotIn("api:GET:/orders/{id}/parameters", ids)
        self.assertEqual(self.nodes()["api:POST:/orders"]["risk"], ["data", "payment"])

    def test_next_app_and_pages_routes(self):
        app = make_project(self, {"app/(shop)/products/[id]/page.tsx": "", "app/blog/[...slug]/page.tsx": "",
                                  "app/@modal/login/page.tsx": "", "app/api/orders/route.ts":
                                  "export async function GET() {}\nexport const POST = handler\n",
                                  "pages/account.tsx": "", "pages/_app.tsx": "", "pages/api/ping.ts": ""})
        self.cli("import-pages", str(app))
        ids = set(self.nodes())
        self.assertTrue({"web:/products/{id}", "web:/blog/{slug*}", "web:/login", "api:GET:/api/orders",
                         "api:POST:/api/orders", "web:/account", "api:ANY:/api/ping"} <= ids, ids)
        self.assertNotIn("web:/_app", ids)

    def test_intercepting_private_and_symlinked_routes_are_not_routes(self):
        app = make_project(self, {"src/app/(.)photo/page.tsx": "", "src/app/_lib/page.tsx": "", "src/app/page.tsx": "",
                                  "src/pages/index.tsx": "", "src/pages/blog/[id].tsx": "", "src/pages/404.tsx": "",
                                  "outside/secret/page.tsx": ""})
        (app / "src/app/linked").symlink_to(app / "outside")
        self.cli("import-pages", str(app))
        self.assertEqual(sorted(self.nodes()), ["web:/", "web:/blog/{id}"])

    def test_astgrep_rules_parse_with_the_subset_parser(self):
        for rule in sorted((DEEPQA.parent / "assets/ast-grep").glob("*.yml")):
            doc = scope_yaml.loads(rule.read_text())
            self.assertEqual((doc["id"], doc["language"] in ("typescript", "javascript", "tsx")), (rule.stem, True))
        self.cli("import-astgrep", str(FIX / "astgrep/payload.jsonl"))
        self.assertIn("api:GET:/api/products/{id}", self.nodes())

    def test_payload_rule_names_the_collection_type(self):               # LEDGER:181, live: a global and a block matched too
        rule = scope_yaml.loads((DEEPQA.parent / "assets/ast-grep/payload-collection.yml").read_text())
        inside = rule["rule"]["inside"]
        self.assertEqual(inside["kind"], "object")
        text = json.dumps(inside)
        # a Payload global or block has a slug and fields as well, and no REST route: only an object that is typed or placed
        # as a collection counts
        self.assertEqual(text.count("CollectionConfig"), 3)
        self.assertIn("collections", text)
        self.assertEqual(len(inside["all"][1]["any"]), 4)

    def test_astgrep_live_output_gives_collections_only(self):           # recorded from ast-grep 0.51.3 on the live demo source
        r = self.cli("import-astgrep", str(FIX / "astgrep/live/payload-collection.jsonl"))
        self.assertEqual(json.loads(r.stdout), {"added": 20, "updated": 0, "skipped": 0})     # four collections, five routes each
        r = self.cli("import-astgrep", str(FIX / "astgrep/live/directus-endpoint.jsonl"))
        self.assertEqual(json.loads(r.stdout), {"added": 2, "updated": 0, "skipped": 0})
        ids = set(self.nodes())
        self.assertIn("api:POST:/loyalty/points", ids)
        for slug in ("posts", "users", "media", "orders"):
            self.assertIn("api:GET:/api/%s" % slug, ids)
        for slug in ("header", "hero", "footer"):
            self.assertNotIn("api:GET:/api/%s" % slug, ids)

    def test_astgrep_payload_routes_and_directus_mount(self):
        r = self.cli("import-astgrep", str(FIX / "astgrep/payload.jsonl"))
        self.assertEqual(json.loads(r.stdout), {"added": 6, "updated": 0, "skipped": 1})   # the slug that is a variable
        ids = set(self.nodes())
        self.assertTrue({"api:GET:/api/products", "api:POST:/api/products", "api:PATCH:/api/products/{id}",
                         "api:DELETE:/api/products/{id}", "api:GET:/loyalty/ping"} <= ids, ids)
        self.assertEqual(self.nodes()["api:GET:/api/products"]["where"], "src/collections/Products.ts:10")
        # a Directus extension that declares its own id is mounted under it
        src = make_project(self, {"extensions/endpoints/loyalty/src/index.ts": "export default { id: 'points', handler: r => r }\n"})
        other = self.root / "other"
        other.mkdir()
        r = run_py(APP, "--root", str(other), "import-astgrep", str(FIX / "astgrep/payload.jsonl"), "--src", str(src),
                   cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("api:GET:/points/ping", app_model.load(other)["nodes"])

    def test_parallel_imports_keep_every_node(self):                            # Review Focus 5
        procs = [subprocess.Popen([sys.executable, "-B", str(APP), "--root", str(self.root), "add", "--node",
                                   json.dumps({"kind": "page", "surface": "web", "path": "/p%d" % i, "source": "dynamic"})],
                                  stdout=subprocess.DEVNULL) for i in range(8)]
        self.assertEqual([p.wait(60) for p in procs], [0] * 8)
        self.assertEqual(len([k for k in self.nodes() if k.startswith("web:/p")]), 8)

    def test_add_masks_text_and_refuses_unknown_kinds(self):
        self.assertEqual(self.cli("add", "--node", json.dumps({"kind": "widget", "surface": "web", "path": "/"})).returncode, 2)
        self.cli("add", "--node", json.dumps({"kind": "page", "surface": "web", "path": "/a",
                                              "where": "seen with token=abc123"}))
        self.assertNotIn("abc123", json.dumps(self.nodes()))

    def test_a_node_and_an_edge_can_come_from_a_file(self):                      # security review M6
        node = self.root / "node.json"
        hostile = "seen on '; echo injected; echo '\"$(id)`id`"
        node.write_text(json.dumps({"kind": "page", "surface": "web", "path": "/a", "source": "dynamic", "where": hostile}))
        r = self.cli("add", "--node-file", str(node))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("echo injected; echo", json.dumps(self.nodes()))
        node.write_text(json.dumps({"kind": "page", "surface": "web", "path": "/b"}))
        self.assertEqual(self.cli("add", "--node-file", str(node)).returncode, 0)
        edge = self.root / "edge.json"
        edge.write_text(json.dumps({"from": "web:/b", "to": "web:/b", "kind": "links"}))
        self.assertEqual(self.cli("add", "--edge-file", str(edge)).returncode, 0)
        self.assertEqual(len(app_model.load(self.root)["edges"]), 1)
        for args in (("--node-file", str(self.root / "missing.json")), ("--node-file", str(edge), "--edge-file", str(edge)),
                     ("--node-file", str(node), "--node", "{}")):
            self.assertEqual(self.cli("add", *args).returncode, 2, args)
        node.write_text("[1]")
        self.assertEqual(self.cli("add", "--node-file", str(node)).returncode, 2)
        node.write_text("x" * (app_model.MAX_ARGUMENT + 1))
        self.assertEqual(self.cli("add", "--node-file", str(node)).returncode, 2)

    def test_edges_join_existing_nodes_and_are_deduplicated(self):
        for path in ("/a", "/b"):
            self.cli("add", "--node", json.dumps({"kind": "page", "surface": "web", "path": path}))
        edge = json.dumps({"from": "web:/a", "to": "web:/b", "kind": "links"})
        self.assertEqual([self.cli("add", "--edge", edge).returncode for _ in range(2)], [0, 0])
        self.assertEqual(len(app_model.load(self.root)["edges"]), 1)
        bad = json.dumps({"from": "web:/a", "to": "web:/nope", "kind": "links"})
        self.assertEqual(self.cli("add", "--edge", bad).returncode, 2)
        role = json.dumps({"from": "web:/a", "to": "admin", "kind": "requires-role"})
        self.assertEqual(self.cli("add", "--edge", role).returncode, 0)
        self.assertEqual(self.cli("validate").returncode, 0)

    def test_validate_refuses_a_damaged_model(self):
        (self.root / ".deep-qa/app-model.json").write_text(json.dumps(
            {"schema": app_model.SCHEMA, "edges": [], "nodes": {"web:/x": {"kind": "page", "surface": "web", "path": "/y"}}}))
        self.assertEqual(self.cli("validate").returncode, 5)
        self.assertEqual(self.cli("show").returncode, 5)


class Grammar(unittest.TestCase):
    def test_ids(self):
        self.assertEqual(app_model.node_id("api", "operation", method="get", path="/orders/:id"), "api:GET:/orders/{id}")
        self.assertEqual(app_model.node_id("web", "page", path="/checkout/"), "web:/checkout")
        self.assertEqual(app_model.node_id("web", "form", path="/checkout", form="payment"), "web:/checkout#payment")
        for bad in (dict(surface="x", kind="page"), dict(surface="web", kind="form"), dict(surface="api", kind="operation")):
            with self.assertRaises(ValueError):
                app_model.node_id(path="/a", **bad)

    def test_norm_path(self):
        guid = str(uuid.UUID(int=7))
        cases = {"/a/:id": "/a/{id}", "/a/[id]/b": "/a/{id}/b", "/a/<id>": "/a/{id}", "/a/<int:id>": "/a/{id}",
                 "/a/[...slug]": "/a/{slug*}", "/a/[[...slug]]": "/a/{slug*}", "/a/:rest*": "/a/{rest*}",
                 "/orders/42/items": "/orders/{id}/items", "/p0": "/p0", "/p1999": "/p1999", "/v2/items": "/v2/items",
                 "/u/" + guid: "/u/{id}", "/a/{orderId}": "/a/{orderId}", "/a/b?x=1#f": "/a/b", "": "/", "//a//b/": "/a/b",
                 "https://shop.example.test/a/7": "/a/{id}", "/a/b;jsessionid=1/c": "/a/b/c"}
        for given, expected in cases.items():
            self.assertEqual(app_model.norm_path(given), expected, given)

    def test_risk_of(self):
        self.assertEqual(app_model.risk_of("GET", "/Login"), ["auth"])
        self.assertEqual(app_model.risk_of("DELETE", "/admin/orders/{id}"), ["admin", "data", "payment"])
        self.assertEqual(app_model.risk_of("GET", "/products"), [])
        self.assertEqual(app_model.risk_of(None, "/checkout"), ["payment"])


class BoundedJson(unittest.TestCase):
    def test_depth_is_counted_outside_strings_only(self):
        self.assertEqual(common.loads_bounded('{"a": "[[[[[[[[[["}', 2), {"a": "[[[[[[[[[["})
        self.assertEqual(common.loads_bounded('{"a": "\\"[[[["}', 2), {"a": '"[[[['})
        with self.assertRaises(ValueError):
            common.loads_bounded("[" * 65 + "]" * 65)
        self.assertEqual(common.loads_bounded("[" * 64 + "]" * 64), eval("[" * 64 + "]" * 64))

    def test_constants_bytes_and_encoding_are_refused(self):
        for text in ("[NaN]", "[Infinity]", "{"):
            with self.assertRaises(ValueError):
                common.loads_bounded(text)
        root = make_project(self, {"ok.json": '{"a": 1}'})
        self.assertEqual(common.read_bounded_json(root / "ok.json", 100, 4), {"a": 1})
        with self.assertRaises(ValueError):
            common.read_bounded_json(root / "ok.json", 3, 4)
        (root / "latin.json").write_bytes(b'"\xe9"')
        with self.assertRaises(ValueError):
            common.read_bounded_json(root / "latin.json")


class Har(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE, ".deep-qa/.gitignore": "*\n"})
        (self.root / ".deep-qa/runs" / RUN).mkdir(parents=True)

    def cli(self, *args):
        return run_py(APP, "--root", str(self.root), *args, cwd=self.root)

    def test_only_in_scope_dynamic_entries_are_kept(self):
        r = self.cli("import-har", str(FIX / "har/session.har"), "--run", RUN)
        self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {"added": 2, "updated": 0, "skipped": 2}), r.stderr)
        nodes = app_model.load(self.root)["nodes"]
        self.assertEqual(sorted(nodes), ["api:POST:/api/orders/{id}/pay", "web:/checkout"])   # no asset, no third party
        self.assertEqual((nodes["web:/checkout"]["source"], nodes["web:/checkout"]["seen"], nodes["web:/checkout"]["risk"]),
                         ("dynamic", "2026-12-04T10:00:00Z", ["payment"]))
        self.assertEqual(nodes["api:POST:/api/orders/{id}/pay"]["risk"], ["data", "payment"])

    def test_a_node_seen_statically_and_dynamically_becomes_both(self):
        self.cli("add", "--node", json.dumps({"kind": "page", "surface": "web", "path": "/checkout", "source": "static"}))
        r = self.cli("import-har", str(FIX / "har/session.har"), "--run", RUN)
        self.assertEqual(json.loads(r.stdout)["updated"], 1)
        self.assertEqual(app_model.load(self.root)["nodes"]["web:/checkout"]["source"], "both")

    def test_without_a_valid_scope_nothing_is_imported(self):
        scope = self.root / ".deep-qa/scope.yml"
        for text in (None, "version: 1\ntargets: nope\n"):
            scope.unlink() if text is None else scope.write_text(text)
            r = self.cli("import-har", str(FIX / "har/session.har"), "--run", RUN)
            self.assertEqual(r.returncode, 4, r.stderr)
            self.assertFalse((self.root / ".deep-qa/app-model.json").exists())

    def test_html_documents_are_pages_and_everything_else_is_an_operation(self):
        def entry(method, path, mime):
            return {"startedDateTime": "2026-12-04T10:00:00Z",
                    "request": {"method": method, "url": "https://shop.example.test" + path},
                    "response": {"status": 200, "content": {"mimeType": mime}}}
        har = self.root / "mixed.har"
        har.write_text(json.dumps({"log": {"entries": [
            entry("GET", "/docs", "text/html; charset=utf-8"), entry("POST", "/form", "text/html"),
            entry("GET", "/api/items", "application/json"), entry("GET", "/bare", "")]}}))
        r = self.cli("import-har", str(har), "--run", RUN)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(app_model.load(self.root)["nodes"]),
                         ["api:GET:/api/items", "api:GET:/bare", "api:POST:/form", "web:/docs"])

    def test_a_look_alike_host_is_not_in_scope(self):
        har = self.root / "alike.har"
        har.write_text(json.dumps({"log": {"entries": [
            {"request": {"method": "GET", "url": "https://shop.example.test.other.example/a"}, "response": {}},
            {"request": {"method": "GET", "url": "https://shop.example.test@other.example/b"}, "response": {}},
            {"request": {"method": "GET", "url": "http://[bad"}, "response": {}}]}}))
        r = self.cli("import-har", str(har), "--run", RUN)
        self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {"added": 0, "updated": 0, "skipped": 3}), r.stderr)

    def test_the_run_must_exist(self):
        r = self.cli("import-har", str(FIX / "har/session.har"), "--run", "20261204-101500-beef")
        self.assertEqual(r.returncode, 2)


class Coverage(unittest.TestCase):
    def test_uncovered_nodes_are_listed_highest_risk_first(self):
        root = make_project(self, {".deep-qa/.gitignore": "*\n"})
        (root / ".deep-qa/runs" / RUN).mkdir(parents=True)
        for path in ("/about", "/login", "/checkout", "/admin", "/docs"):
            run_py(APP, "--root", str(root), "add", "--node", json.dumps({"kind": "page", "surface": "web", "path": path}),
                   cwd=root)
        flow = {"id": "f1", "surface": "web", "role": "guest", "risk": ["auth"], "class": "observe", "title": "t",
                "steps": [{"node": "web:/checkout", "action": "open", "data": None}]}
        run_py(DEEPQA / "flows.py", "--root", str(root), "add", "--run", RUN, "--flow", json.dumps(flow), cwd=root)
        r = run_py(APP, "--root", str(root), "coverage", "--run", RUN, cwd=root)
        out = json.loads(r.stdout)
        self.assertEqual([n["id"] for n in out["uncovered"]], ["web:/login", "web:/admin", "web:/about", "web:/docs"])
        self.assertEqual((out["total"], out["covered"]), (5, 1))
        self.assertEqual(run_py(APP, "--root", str(root), "coverage", "--run", "20261204-101500-beef", cwd=root).returncode, 2)


class DamagedFlows(unittest.TestCase):
    def test_coverage_of_a_damaged_flows_file_is_exit_five(self):
        root = make_project(self, {".deep-qa/.gitignore": "*\n"})
        run_dir = root / ".deep-qa/runs" / RUN
        run_dir.mkdir(parents=True)
        run_py(APP, "--root", str(root), "add", "--node", json.dumps({"kind": "page", "surface": "web", "path": "/a"}), cwd=root)
        (run_dir / "flows.json").write_text(json.dumps({"schema": "deep-qa/flows@1", "flows": [
            {"id": "f1", "surface": "web", "role": "guest", "risk": [], "class": "observe", "title": "t", "status": "planned",
             "steps": [{"action": "open"}]}]}))
        r = run_py(APP, "--root", str(root), "coverage", "--run", RUN, cwd=root)
        self.assertEqual(r.returncode, 5)
        self.assertNotIn("Traceback", r.stderr)


class FakeDocker:
    """An injected runner: answers `docker image inspect` and records and serves the `docker run` of the scanners."""

    def __init__(self, present=("noir", "debian-slim")):
        self.calls = []
        self.present = present
        self.lock = provision.load_lock()

    def __call__(self, argv, *, cwd=None, timeout=0, env=None):
        self.calls.append(list(argv))
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0, "", "") if any(provision.image_ref(t, self.lock) == argv[3] for t in self.present) else (1, "", "no such image")
        out = next(argv[i + 1].split(":")[0] for i, a in enumerate(argv) if a == "-v" and argv[i + 1].endswith(":/out:rw"))\
            if any(a.endswith(":/out:rw") for a in argv) else None
        if out is not None:
            (Path(out) / "noir.json").write_text((FIX / "noir/endpoints.json").read_text())
            return 0, "", ""
        rule = next(a for a in argv if a.startswith("/rules/"))
        return 0, (FIX / "astgrep/payload.jsonl").read_text() if "payload" in rule else "", ""


class Extract(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/.gitignore": "*\n"})
        (self.root / ".deep-qa/runs" / RUN).mkdir(parents=True)
        self.src = make_project(self, {"app/page.tsx": "", "app/api/orders/route.ts": "export async function GET() {}\n"})
        self.tools = make_project(self, {})
        self.binary = self.tools / "ast-grep"
        self.binary.write_text("")

    def extract(self, runner, bin_path=None, tools=None):
        patches = [mock.patch.object(app_model, "RUNNER", runner),
                   mock.patch.object(provision, "bin_path", bin_path or (lambda *a, **k: self.binary))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        err = io.StringIO()
        out = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = app_model.main(["--root", str(self.root), "extract", "--src", str(self.src), "--run", RUN])
        return code, out.getvalue(), err.getvalue()

    def test_every_step_runs_in_a_container_with_no_network_and_a_read_only_source(self):
        fake = FakeDocker()
        code, out, err = self.extract(fake)
        self.assertEqual(code, 0, err)
        runs = [c for c in fake.calls if c[:2] == ["docker", "run"]]
        self.assertEqual(len(runs), 3)                                  # Noir, and one ast-grep run per rule
        src = str(Path(os.path.realpath(str(self.src))))
        for argv in runs:
            self.assertEqual(argv[argv.index("--network") + 1], "none")
            self.assertIn("%s:/src:ro" % src, argv)
            self.assertIn("--read-only", argv)
            self.assertFalse([a for a in argv if a in ("-P", "--probe", "--export", "--ai")
                              or a.startswith(("--probe", "--export", "--ai"))])
        noir = runs[0]
        self.assertEqual(noir[-7:], ["noir", "scan", "/src", "-f", "json", "-o", "/out/noir.json"])
        self.assertIn("/tools/ast-grep", runs[1][runs[1].index("--entrypoint") + 1])
        self.assertTrue(any(a.endswith(":/tools/ast-grep:ro") for a in runs[1]))
        self.assertTrue(any(a.endswith(":/rules:ro") for a in runs[1]))
        nodes = app_model.load(self.root)["nodes"]
        self.assertTrue({"api:GET:/api/orders/{id}", "api:GET:/api/products/{id}", "api:GET:/loyalty/ping", "web:/",
                         "api:GET:/api/orders"} <= set(nodes), sorted(nodes))
        self.assertEqual([s["status"] for s in json.loads(out)["steps"]], ["ok", "ok", "ok"])
        summary = json.loads((self.root / ".deep-qa/runs" / RUN / "extract.json").read_text())
        self.assertEqual(summary["schema"], app_model.EXTRACT_SCHEMA)

    def test_every_container_carries_the_run_label(self):                       # Review Focus 5, LEDGER:478
        fake = FakeDocker()
        code, _out, err = self.extract(fake)
        self.assertEqual(code, 0, err)
        runs = [c for c in fake.calls if c[:2] == ["docker", "run"]]
        self.assertEqual(len(runs), 3)                                  # Noir and two ast-grep rules
        for argv in runs:
            self.assertEqual(argv.count("--label"), 1, argv)
            self.assertEqual(argv[argv.index("--label") + 1], "deep-qa.run=" + RUN)
        self.assertEqual({"noir", "ast-grep"}, {("noir" if "noir" in c else "ast-grep") for c in runs})

    def test_tool_output_never_lands_in_the_source_tree(self):
        before = sorted(p for p in self.src.rglob("*"))
        self.extract(FakeDocker())
        self.assertEqual(sorted(self.src.rglob("*")), before)

    def test_a_missing_tool_skips_its_step_and_still_exits_zero(self):
        code, out, err = self.extract(FakeDocker(present=()))
        self.assertEqual(code, 0, err)
        self.assertIn("noir skipped", err)
        self.assertIn("ast-grep skipped", err)
        self.assertEqual([s["status"] for s in json.loads(out)["steps"]], ["skipped", "skipped", "ok"])
        self.assertIn("web:/", app_model.load(self.root)["nodes"])         # the Next.js step needs no tool

        def missing(*args, **kwargs):
            raise provision.NotInstalled("ast-grep: not installed")
        code, out, err = self.extract(FakeDocker(), bin_path=missing)
        self.assertEqual((code, [s["status"] for s in json.loads(out)["steps"]]), (0, ["ok", "skipped", "ok"]))
        self.assertIn("ast-grep skipped", err)

    def test_a_failing_tool_is_reported_and_the_other_steps_still_run(self):
        def runner(argv, **kwargs):
            if argv[:3] == ["docker", "image", "inspect"]:
                return 0, "", ""
            return 2, "", "boom token=abc123"
        code, out, err = self.extract(runner)
        self.assertEqual(code, 5)
        self.assertNotIn("abc123", out + err)
        self.assertEqual([s["status"] for s in json.loads(out)["steps"]], ["failed", "failed", "ok"])

    def test_the_run_and_the_source_must_exist(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(app_model.main(["--root", str(self.root), "extract", "--src", str(self.src), "--run",
                                             "20261204-101500-beef"]), 2)
            self.assertEqual(app_model.main(["--root", str(self.root), "extract", "--src", "/tmp/no-such-source-dir-7",
                                             "--run", RUN]), 2)


class SeveralDocuments(unittest.TestCase):
    """`yaml_to_json(..., max_documents=N)`: a file that is a sequence of documents by design (a Maestro flow: a header, `---`, its commands)."""

    def read(self, printed, **kw):
        root = make_project(self, {".deep-qa/.gitignore": "*\n", "flow.yaml": "appId: x\n"})

        def runner(argv, **kwargs):
            return (0, "", "") if argv[:3] == ["docker", "image", "inspect"] else (0, printed, "")
        with mock.patch.object(app_model, "RUNNER", runner):
            return app_model.yaml_to_json(root / "flow.yaml", RUN, **kw)

    def test_the_documents_of_a_file_are_a_list_up_to_the_limit(self):
        header, commands = '{\n  "appId": "x"\n}\n', '[\n  "launchApp",\n  {"tapOn": "Go"}\n]\n'
        self.assertEqual(self.read(header + commands, max_documents=2), [{"appId": "x"}, ["launchApp", {"tapOn": "Go"}]])
        self.assertEqual(self.read(header, max_documents=2), [{"appId": "x"}])
        self.assertEqual(self.read(header + commands + header, max_documents=3)[2], {"appId": "x"})
        with self.assertRaises(app_model.Exit) as raised:
            self.read(header + commands + header, max_documents=2)
        self.assertEqual(raised.exception.code, 5)
        self.assertIn("more than 2 documents", raised.exception.message)

    def test_the_default_is_still_exactly_one_document(self):
        self.assertEqual(self.read('{"openapi": "3.0.3"}\n'), {"openapi": "3.0.3"})
        with self.assertRaises(app_model.Exit) as raised:
            self.read('{"a": 1}\n{"b": 2}\n')
        self.assertIn("one document", raised.exception.message)
        with self.assertRaises(ValueError):
            self.read("{}", max_documents=0)
        with self.assertRaises(ValueError):
            self.read("{}", max_documents=True)

    def test_every_document_is_held_to_the_rules_of_the_single_one(self):
        deep = "[" * (common.MAX_JSON_DEPTH + 2) + "]" * (common.MAX_JSON_DEPTH + 2)
        cases = {"a repeated key": ('{"a": 1}\n{"b": 1, "b": 2}\n', "duplicate"), "too deep": ('{"a": 1}\n' + deep + "\n", "deep"),
                 "not JSON": ('{"a": 1}\nservices:\n', "could not be read"), "nothing": ("", "could not be read"),
                 "too large": ('{"a": 1}\n{"a": "' + "x" * (common.MAX_JSON_BYTES + 1) + '"}\n', "too large")}
        for label, (printed, word) in cases.items():
            with self.assertRaises(app_model.Exit, msg=label) as raised:
                self.read(printed, max_documents=2)
            self.assertEqual(raised.exception.code, 5, label)
            self.assertIn(word, raised.exception.message, label)


class OpenapiYaml(unittest.TestCase):
    def test_a_yaml_spec_is_converted_by_the_yq_image(self):
        root = make_project(self, {".deep-qa/.gitignore": "*\n", "spec.yaml": "openapi: 3.0.3\n"})
        seen = []

        def runner(argv, **kwargs):
            seen.append(argv)
            if argv[:3] == ["docker", "image", "inspect"]:
                return 0, "", ""
            return 0, (FIX / "openapi/shop.json").read_text(), ""
        with mock.patch.object(app_model, "RUNNER", runner), contextlib.redirect_stdout(io.StringIO()):
            code = app_model.main(["--root", str(root), "import-openapi", str(root / "spec.yaml")])
        self.assertEqual(code, 0)
        run = seen[-1]
        self.assertEqual((run[run.index("--network") + 1], run[-2:]), ("none", ["explode(.)", compose_read.YQ_DESTINATION]))
        for flag in ("--security-disable-file-ops", "--yaml-fix-merge-anchor-to-spec=true", "-p=yaml", "-o=json"):
            self.assertIn(flag, run)                                                       # the one hardened yq reader
        self.assertIn("api:GET:/products", app_model.load(root)["nodes"])
        with mock.patch.object(app_model, "RUNNER", lambda argv, **k: (1, "", "")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(app_model.main(["--root", str(root), "import-openapi", str(root / "spec.yaml")]), 4)

    def test_the_yq_container_carries_the_run_label_or_the_unscoped_one(self):          # Review Focus 5
        root = make_project(self, {".deep-qa/.gitignore": "*\n", "spec.yaml": "openapi: 3.0.3\n"})
        run_id = "20261204-101500-a1b2"
        for extra, label in (([], "deep-qa.run=unscoped"), (["--run", run_id], "deep-qa.run=" + run_id)):
            seen = []

            def runner(argv, **kwargs):
                seen.append(argv)
                return (0, "", "") if argv[:3] == ["docker", "image", "inspect"] else (0, (FIX / "openapi/shop.json").read_text(), "")
            with mock.patch.object(app_model, "RUNNER", runner), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(app_model.main(["--root", str(root), "import-openapi", str(root / "spec.yaml")] + extra), 0)
            run = seen[-1]
            labels = [run[i + 1] for i, word in enumerate(run) if word == "--label"]
            self.assertEqual([item for item in labels if item.startswith("deep-qa.run=")], [label])
            self.assertEqual(len(labels), 2)                                              # the run label and the call's own
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(app_model.main(["--root", str(root), "import-openapi", str(root / "spec.yaml"), "--run", "x y"]), 2)

    def test_a_yaml_spec_is_read_through_the_hardened_reader_with_its_own_size_cap(self):    # plan 3 task 2
        root = make_project(self, {".deep-qa/.gitignore": "*\n", "spec.yaml": "openapi: 3.0.3\n"})
        self.assertEqual(app_model.MAX_SPEC_BYTES, 8 * 1024 * 1024)
        (root / "spec.yaml").write_text("x: " + "a" * (app_model.MAX_SPEC_BYTES + 1) + "\n")
        seen = []

        def runner(argv, **kwargs):
            seen.append(argv)
            return (0, "", "") if argv[:3] == ["docker", "image", "inspect"] else (0, "{}", "")
        with mock.patch.object(app_model, "RUNNER", runner), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(app_model.main(["--root", str(root), "import-openapi", str(root / "spec.yaml")]), 5)
        self.assertIn("larger than %d bytes" % app_model.MAX_SPEC_BYTES, err.getvalue())
        self.assertEqual([c for c in seen if c[:2] == ["docker", "run"]], [])                 # refused before yq ran
        (root / "spec.yaml").write_text("openapi: 3.0.3\n")
        two = '{"openapi": "3.0.3"}\n{"openapi": "3.0.3"}\n'
        with mock.patch.object(app_model, "RUNNER", lambda argv, **k: (0, "", "") if argv[:3] == ["docker", "image", "inspect"] else (0, two, "")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(app_model.main(["--root", str(root), "import-openapi", str(root / "spec.yaml")]), 5)
        self.assertIn("one document", err.getvalue())

    def test_a_bad_lock_file_is_exit_five_not_four(self):
        root = make_project(self, {".deep-qa/.gitignore": "*\n", "spec.yaml": "openapi: 3.0.3\n"})

        def broken(*args, **kwargs):
            raise provision.IntegrityError("tools.lock.json is damaged")
        with mock.patch.object(provision, "load_lock", broken), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(app_model.main(["--root", str(root), "import-openapi", str(root / "spec.yaml")]), 5)


if __name__ == "__main__":
    unittest.main()
