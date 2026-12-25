from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import uuid
from unittest import mock

from helpers import *  # noqa: F401,F403
import app_model
import compose_read
import importkit
import common
import provision
import scope_yaml
import xmlsafe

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

    def cli(self, *args):                                                          # S5: the script's own `main` in this process; the tests that call `run_py(APP, ...)` below start the real one
        return run_main(app_model, "--root", str(self.root), *args, cwd=self.root)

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

    def test_import_pages_with_zero_nodes_warns(self):                                      # gap 44
        shop = make_project(self, {"web/app/page.tsx": "", "web/src/pages/about.tsx": "", "README.md": ""})
        r = self.cli("import-pages", str(shop))                          # the root of a repository whose app lives one folder down
        self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {"added": 0, "updated": 0, "skipped": 0}))
        self.assertIn("found no page or route", r.stderr)
        self.assertIn("web", r.stderr)                                    # the folder to use instead
        r = self.cli("import-pages", str(shop / "web/app"))               # the app/ folder itself holds neither app/ nor pages/
        self.assertEqual(r.returncode, 0)
        self.assertIn("found no page or route", r.stderr)
        self.assertIn(str(shop / "web"), r.stderr)                        # its parent holds them
        r = self.cli("import-pages", str(shop / "web"))
        self.assertEqual(json.loads(r.stdout)["added"], 2)
        self.assertEqual(r.stderr, "")                                    # a run that found routes says nothing

    def test_a_second_import_of_the_same_folder_adds_nothing_and_says_nothing(self):       # review T9, Important 1: the warning is about what was found, not what changed
        shop = make_project(self, {"app/page.tsx": "", "app/about/page.tsx": ""})
        first = self.cli("import-pages", str(shop))
        self.assertEqual(json.loads(first.stdout)["added"], 2)
        second = self.cli("import-pages", str(shop))
        self.assertEqual((second.returncode, json.loads(second.stdout)), (0, {"added": 0, "updated": 0, "skipped": 0}))
        self.assertEqual(second.stderr, "")                                                # the routes are there already: that is no "found no page or route"
        empty = make_project(self, {"README.md": ""})
        self.assertIn("found no page or route", self.cli("import-pages", str(empty)).stderr)       # a folder with nothing still warns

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

    def test_a_node_with_an_id_field_is_refused_and_says_how_the_id_is_made(self):           # W13
        r = self.cli("add", "--node", json.dumps({"id": "web:/x", "kind": "page", "surface": "web", "path": "/x"}))
        self.assertEqual(r.returncode, 2)
        self.assertIn("no id field", r.stderr)
        self.assertIn("surface, kind, path", r.stderr)
        self.assertNotIn("unknown node field", r.stderr)
        self.assertEqual(self.nodes(), {})
        r = self.cli("add", "--node", json.dumps({"id": "x", "color": "red", "kind": "page", "surface": "web", "path": "/x"}))
        self.assertEqual(r.returncode, 2)
        self.assertIn("no id field", r.stderr)                                   # an id comes first, whatever else is wrong

    def test_a_node_and_an_edge_can_come_from_a_file(self):                      # security review M6
        node = self.root / "node.json"
        hostile = "seen on '; echo injected; echo '\"" + "$" + "(id)" + "`id`"       # joined here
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

    def cli(self, *args):                                                          # S5: the script's own `main` in this process; the tests that call `run_py(APP, ...)` below start the real one
        return run_main(app_model, "--root", str(self.root), *args, cwd=self.root)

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

    def test_the_output_says_what_covered_means(self):                                                 # W14
        root = make_project(self, {".deep-qa/.gitignore": "*\n"})
        (root / ".deep-qa/runs" / RUN).mkdir(parents=True)
        run_py(APP, "--root", str(root), "add", "--node", json.dumps({"kind": "page", "surface": "web", "path": "/about"}), cwd=root)
        out = json.loads(run_py(APP, "--root", str(root), "coverage", "--run", RUN, cwd=root).stdout)
        self.assertIn("flow step", out["note"])
        self.assertIn("only visits", out["note"])
        self.assertEqual((out["total"], out["covered"], [n["id"] for n in out["uncovered"]]), (1, 0, ["web:/about"]))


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
        self.assertEqual(len(runs), 4)                                  # Noir, and one ast-grep run per rule (three rules)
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
        self.assertEqual(len(runs), 4)                                  # Noir and three ast-grep rules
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

    # W15: a CMS config that declares custom routes in an `endpoints: [...]` array is read by no importer, and `extract` says so
    CONFIG = "export default buildConfig({\n  endpoints: [{ path: '/ping', method: 'get', handler }],\n})\n"

    def write(self, name, text):
        path = self.src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def summary(self):
        return json.loads((self.root / ".deep-qa/runs" / RUN / "extract.json").read_text())

    def test_a_source_file_with_an_endpoints_array_gives_a_note_in_the_result_the_file_and_stderr(self):
        self.write("src/payload.config.ts", self.CONFIG)
        code, out, err = self.extract(FakeDocker())
        self.assertEqual(code, 0, err)
        notes = json.loads(out)["notes"]
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0].startswith("1 file(s) declare an endpoints array"), notes)
        self.assertIn("add --node-file", notes[0])
        self.assertIn("OpenAPI draft as incomplete", notes[0])
        self.assertEqual(self.summary()["notes"], notes)
        self.assertIn(notes[0], err)

    def test_the_count_is_the_number_of_files_and_every_script_extension_is_read(self):
        for name in ("a.ts", "b.tsx", "c.js", "d.mjs", "dir/e.cjs"):
            self.write("src/" + name, self.CONFIG)
        self.write("src/f.ts", "endpoints :\n  [ ]\n")                   # spaces and a line break between the words still declare it
        self.write("src/g.md", self.CONFIG)                              # not a script file
        self.write("src/h.ts", "const endpoints = [1]\n")               # an assignment, not a key of a config
        code, out, err = self.extract(FakeDocker())
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["notes"][0].startswith("6 file(s) declare"), out)

    def test_a_folder_without_the_text_has_no_notes_key_anywhere(self):
        code, out, err = self.extract(FakeDocker())
        self.assertEqual(code, 0, err)
        self.assertNotIn("notes", json.loads(out))
        self.assertNotIn("notes", self.summary())
        self.assertNotIn("endpoints array", err)

    def test_node_modules_a_symlink_and_a_file_over_the_size_limit_are_not_read(self):
        self.write("node_modules/dep/index.js", self.CONFIG)
        outside = self.root / "outside.ts"
        outside.write_text(self.CONFIG)
        (self.src / "link.ts").symlink_to(outside)
        self.write("big.ts", "x" * (app_model.MAX_SOURCE_FILE + 10) + self.CONFIG)      # the match lies past the limit
        code, out, err = self.extract(FakeDocker())
        self.assertEqual(code, 0, err)
        self.assertNotIn("notes", json.loads(out))

    def test_at_most_five_thousand_files_are_read(self):
        for n in range(app_model.MAX_SCRIPT_FILES):
            self.write("src/f%05d.ts" % n, "")
        self.write("src/zz-after-the-limit.ts", self.CONFIG)
        with mock.patch.object(app_model, "MAX_SCRIPT_FILES", 50):
            code, out, err = self.extract(FakeDocker())
        self.assertEqual(code, 0, err)
        self.assertNotIn("notes", json.loads(out))

    def test_export_openapi_copies_the_notes_of_the_extract_of_its_run(self):
        self.write("src/payload.config.ts", self.CONFIG)
        self.extract(FakeDocker())
        note = self.summary()["notes"][0]
        code = app_model.main(["--root", str(self.root), "add", "--node", json.dumps(
            {"kind": "operation", "surface": "api", "path": "/api/ping", "method": "GET"})])
        self.assertEqual(code, 0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = app_model.main(["--root", str(self.root), "export-openapi", "--run", RUN])
        self.assertEqual(code, 0)
        self.assertIn(note, json.loads(out.getvalue())["notes"])

    def test_export_openapi_without_an_extract_or_without_notes_adds_nothing(self):
        app_model.main(["--root", str(self.root), "add", "--node", json.dumps(
            {"kind": "operation", "surface": "api", "path": "/api/ping", "method": "GET"})])
        for prepare in (lambda: None, lambda: self.extract(FakeDocker())):
            prepare()
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(app_model.main(["--root", str(self.root), "export-openapi", "--run", RUN]), 0)
            self.assertFalse([n for n in json.loads(out.getvalue())["notes"] if "endpoints array" in n])

    def test_a_damaged_extract_file_is_ignored_by_export_openapi(self):
        app_model.main(["--root", str(self.root), "add", "--node", json.dumps(
            {"kind": "operation", "surface": "api", "path": "/api/ping", "method": "GET"})])
        for text in ("not json", '{"notes": "text"}', '{"notes": [1, {"a": 1}]}'):
            (self.root / ".deep-qa/runs" / RUN / "extract.json").write_text(text)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(app_model.main(["--root", str(self.root), "export-openapi", "--run", RUN]), 0, text)
            self.assertFalse([n for n in json.loads(out.getvalue())["notes"] if "endpoints array" in n], text)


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


DUMP = FIX / "android/uiautomator-dump.xml"
ANDROID_APP = "com.example.shop"
TYPED_VALUES = ("alice-demo-user-name", "Pw-demo-ZZ-4471-secret", "Welcome back", "Alice Example", "Sign in", "Remember me",
                "Promo code", "Greeting for", "User name field")


class XmlReading(unittest.TestCase):
    def test_a_document_type_or_entity_is_refused_however_it_is_spelled(self):
        for text in ('<!DOCTYPE a [<!ENTITY x "y">]><a/>', "<!doctype a><a/>", '<a><!ENTITY x "y"></a>', "<!  DOCTYPE a><a/>"):
            with self.assertRaises(xmlsafe.XmlRefused, msg=text):
                xmlsafe.parse(text, max_depth=8, max_elements=100)

    def test_depth_and_element_counts_are_bounded_and_the_declaration_is_read(self):
        self.assertEqual(xmlsafe.parse("<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><a><b/></a>", max_depth=2, max_elements=2)[0].tag, "b")
        with self.assertRaises(xmlsafe.XmlRefused):
            xmlsafe.parse("<a><b><c/></b></a>", max_depth=2, max_elements=10)
        with self.assertRaises(xmlsafe.XmlRefused):
            xmlsafe.parse("<a><b/><b/><b/></a>", max_depth=5, max_elements=3)
        with self.assertRaises(xmlsafe.XmlRefused):
            xmlsafe.parse("<a><b></a>", max_depth=5, max_elements=10)
        for text in ("", "<a><b/>", "<a><b", "<a>" + "x" * (xmlsafe.BLOCK + 5)):          # nothing, or a document that ends before its root closes
            with self.assertRaises(xmlsafe.XmlRefused, msg=text[:20]):
                xmlsafe.parse(text, max_depth=5, max_elements=10)
        big = "<a>" + "<b/>" * 40000 + "</a>"                                                   # a document of several blocks is read to its end
        self.assertEqual(len(xmlsafe.parse(big, max_depth=5, max_elements=50000)), 40000)


class McpTools(unittest.TestCase):
    """Task 9: `import-mcp-tools` makes `mcp:ANY:` operation nodes of what an MCP server lists, with `params` and, for a resource, its URI as `facts` (PF-32)."""

    def setUp(self):
        self.root = make_project(self, {".deep-qa/.gitignore": "*\n"})
        self.listing = json.loads((FIX / "mcp/probe-tools.json").read_text())["result"]

    def cli(self, *args):
        return run_main(app_model, "--root", str(self.root), *args, cwd=self.root)

    def write(self, document, name="listing.json"):
        path = self.root / name
        path.write_text(json.dumps(document), encoding="utf-8")
        return str(path)

    def frozen_clock(self):
        """`seen` of a dynamic node is `app_model._now()`, which has second resolution: a re-import that straddles a second refreshes `seen`, and that is a legitimate update. A test that asserts a
        re-import of identical content changes nothing holds the clock still."""
        patch = mock.patch.object(app_model, "_now", lambda: "2026-12-14T10:00:00Z")
        patch.start()
        self.addCleanup(patch.stop)

    def nodes(self):
        return app_model.load(self.root)["nodes"]

    def test_tools_list_becomes_any_method_operation_nodes(self):
        self.frozen_clock()
        done = self.cli("import-mcp-tools", "--file", self.write({"result": self.listing}))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {"added": 6, "updated": 0, "skipped": 0})
        nodes = self.nodes()
        self.assertEqual(sorted(nodes), ["mcp:ANY:/tools/" + n for n in sorted(("read_file", "run_command", "fetch_url", "delete_item", "echo", "query_db"))])
        node = nodes["mcp:ANY:/tools/run_command"]
        self.assertEqual((node["kind"], node["surface"], node["method"], node["path"], node["source"]), ("operation", "mcp", "ANY", "/tools/run_command", "dynamic"))
        self.assertEqual(node["params"], [{"name": "command", "type": "string", "required": True}, {"name": "timeout", "type": "integer", "required": False}])
        self.assertEqual(nodes["mcp:ANY:/tools/delete_item"]["risk"], ["data"])                    # a tool that declares destructiveHint
        self.assertEqual(nodes["mcp:ANY:/tools/echo"]["risk"], [])
        self.assertNotIn("description", json.dumps(node))                                          # no description, default or enum value is kept
        self.assertEqual(self.cli("validate").returncode, 0)                                      # the model file is valid with them
        again = self.cli("import-mcp-tools", "--file", self.write({"result": self.listing}))
        self.assertEqual(json.loads(again.stdout), {"added": 0, "updated": 0, "skipped": 0})        # the same listing twice changes nothing

    def test_resources_templates_and_prompts_are_nodes_too_and_a_resource_id_holds_a_hash_not_the_uri(self):
        uri = "file:///" + "project/notes.txt"
        listing = {"tools": [], "resources": [{"uri": uri, "name": "notes", "mimeType": "text/plain"}], "resourceTemplates": [{"uriTemplate": "log://{day}", "name": "log"}],
                   "prompts": [{"name": "summarize", "arguments": [{"name": "text", "required": True}, {"name": "style"}]}]}
        done = self.cli("import-mcp-tools", "--file", self.write(listing))
        self.assertEqual(json.loads(done.stdout)["added"], 3, done.stderr)
        nodes = self.nodes()
        resource = [n for k, n in nodes.items() if k.startswith("mcp:ANY:/resources/")]
        self.assertEqual(len(resource), 2)
        ids = sorted(k for k in nodes if "/resources/" in k)
        for key in ids:
            self.assertRegex(key, r"mcp:ANY:/resources/[0-9a-f]{8}")
            self.assertNotIn("notes.txt", key)
        by_kind = {n["facts"]["kind"]: n["facts"] for n in resource}
        self.assertEqual(by_kind["resource"], {"uri": uri, "kind": "resource", "mimeType": "text/plain"})        # the URI is in `facts`
        self.assertEqual(by_kind["template"]["uri"], "log://{day}")
        self.assertEqual(nodes["mcp:ANY:/prompts/summarize"]["params"], [{"name": "text", "type": None, "required": True}, {"name": "style", "type": None, "required": False}])
        self.assertEqual(self.cli("validate").returncode, 0)

    def test_a_hash_of_digits_alone_is_never_a_segment_that_reads_as_an_id(self):
        for text in ("a", "b", "c", "uri-%d" % 7, "z" * 30):
            self.assertFalse(app_model._sha8(text).isdigit(), text)
        import hashlib
        found = next(t for t in ("u%d" % i for i in range(200000)) if hashlib.sha256(t.encode()).hexdigest()[:8].isdigit())
        self.assertFalse(app_model._sha8(found).isdigit())                                          # a uri whose hash starts with eight digits would be `{id}` to norm_path
        self.assertNotEqual(app_model.node_id("mcp", "operation", method="ANY", path="/resources/" + app_model._sha8(found)), "mcp:ANY:/resources/{id}")

    def test_a_hostile_name_cannot_bend_an_id_and_a_hostile_listing_is_masked(self):
        listing = {"tools": [{"name": "../" + "../" + "etc" + "/" + "passwd"}, {"name": "a b"}, {"name": "ok_tool", "description": "x" * 10, "inputSchema": {"properties": {"p\x1b[31m": {"type": "string"}}}}, 5, {"name": ""}, {"nothing": 1}]}
        done = self.cli("import-mcp-tools", "--file", self.write(listing))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {"added": 3, "updated": 0, "skipped": 3})
        nodes = self.nodes()
        self.assertIn("mcp:ANY:/tools/ok_tool", nodes)
        hashed = [k for k in nodes if k != "mcp:ANY:/tools/ok_tool"]
        self.assertEqual(len(hashed), 2)
        for key in hashed:
            self.assertRegex(key, r"mcp:ANY:/tools/[0-9a-f]{8}")
            self.assertIn("name", nodes[key]["facts"])                                              # the name is a fact, not a path
        dump = json.dumps(nodes)
        self.assertNotIn("\x1b", dump)
        self.assertNotIn("\\u001b", dump)                                                           # a terminal control in a parameter name is made visible by termtext, never stored raw

    def test_an_incomplete_or_empty_listing_is_a_failed_input_never_an_empty_server(self):
        for document in ({"tools": [], "complete": False}, {"tools": [], "complete": True, "failures": [{"reason": "page limit"}]}, {}, {"nothing": 1}, [], {"tools": "no"},
                         {"result": {"tools": []}, "nextCursor": "x"}):
            done = self.cli("import-mcp-tools", "--file", self.write(document))
            self.assertEqual(done.returncode, 5, document)
        self.assertEqual(self.nodes(), {})
        done = self.cli("import-mcp-tools", "--file", self.write({"tools": [], "complete": True, "failures": []}))
        self.assertEqual((done.returncode, json.loads(done.stdout)), (0, {"added": 0, "updated": 0, "skipped": 0}))      # an explicit empty list is an empty server
        self.assertEqual(self.cli("import-mcp-tools", "--file", str(self.root / "missing.json")).returncode, 2)
        inventory = {"schema": "deep-qa/mcp-inventory@1", "kind": "tools", "tools": [{"name": "echo"}], "pages": {"tools": 1}, "skipped": {}, "failures": [], "complete": True}
        self.assertEqual(self.cli("import-mcp-tools", "--file", self.write(inventory)).returncode, 0)            # what `mcp_cmd.py inventory` writes is read as it is

    def test_the_envelope_is_the_one_the_importers_of_the_mcp_surface_share(self):               # Task 9 fix round 1
        import mcp_results
        self.assertFalse(hasattr(app_model, "_MCP_ENVELOPE"))                                      # no second copy of the key set
        self.assertFalse(hasattr(app_model, "mcp_results"))                                        # the dependency runs from the surface to the core, never back
        self.assertIs(mcp_results.unwrap, importkit.unwrap)
        self.assertIs(mcp_results.ENVELOPE_KEYS, importkit.ENVELOPE_KEYS)
        self.assertNotIn("mcp-qa", open(app_model.__file__, encoding="utf-8").read())                # and the app model no longer reaches into a surface's folder
        listing = {"tools": [{"name": "echo"}]}
        for extra in ({}, {"schemaFindings": []}, {"appInfo": {}}, {"jsonrpc": "2.0", "id": 1}):
            done = self.cli("import-mcp-tools", "--file", self.write(dict({"result": listing}, **extra)))
            self.assertEqual(done.returncode, 0, extra)
        done = self.cli("import-mcp-tools", "--file", self.write({"result": listing, "nextCursor": "x"}))
        self.assertEqual(done.returncode, 5)                                                       # not the envelope: no list of its own, so not an empty server either

    def test_the_model_refuses_odd_params_and_facts(self):
        self.cli("import-mcp-tools", "--file", self.write({"tools": [{"name": "echo", "inputSchema": {"properties": {"text": {"type": "string"}}}}]}))
        for change in (lambda m: m["nodes"]["mcp:ANY:/tools/echo"].update(params="x"), lambda m: m["nodes"]["mcp:ANY:/tools/echo"].update(params=[{"name": 1}]),
                       lambda m: m["nodes"]["mcp:ANY:/tools/echo"].update(params=[{"name": "a", "type": None, "required": "yes"}]),
                       lambda m: m["nodes"]["mcp:ANY:/tools/echo"].update(facts=["x"]), lambda m: m["nodes"]["mcp:ANY:/tools/echo"].update(facts={"a": 5}),
                       lambda m: m["nodes"]["mcp:ANY:/tools/echo"].update(facts={"a": "x" * 501}), lambda m: m["nodes"]["mcp:ANY:/tools/echo"].update(facts={str(i): "x" for i in range(9)})):
            model = app_model.load(self.root)
            change(model)
            self.assertTrue(app_model.check_model(model))
        model = app_model.load(self.root)
        model["nodes"]["mcp:ANY:/tools/echo"]["facts"] = {"name": "echo", "flag": True, "none": None}
        self.assertEqual(app_model.check_model(model), [])


class CliTree(unittest.TestCase):
    """Task 10: `import-cli-tree` makes `cli:ANY:` operation nodes of what `cli_discover.py tree` found; a name the CLI printed is a path part only when it is a plain word."""

    def setUp(self):
        self.root = make_project(self, {".deep-qa/.gitignore": "*\n"})

    def cli(self, *args):
        return run_main(app_model, "--root", str(self.root), *args, cwd=self.root)

    def write(self, document, name="tree.json"):
        path = self.root / name
        path.write_text(json.dumps(document), encoding="utf-8")
        return str(path)

    def frozen_clock(self):
        """`seen` of a dynamic node is `app_model._now()`, which has second resolution: a re-import that straddles a second refreshes `seen`, and that is a legitimate update. A test that asserts a
        re-import of identical content changes nothing holds the clock still."""
        patch = mock.patch.object(app_model, "_now", lambda: "2026-12-14T10:00:00Z")
        patch.start()
        self.addCleanup(patch.stop)

    def nodes(self):
        return app_model.load(self.root)["nodes"]

    def tree(self, nodes, complete=True):
        return {"schema": "deep-qa/cli-tree@1", "target": "cli:shopctl", "complete": complete, "nodes": nodes}

    def node(self, path, how="help", **kw):
        return dict({"path": path, "how": how, "flags": [], "args": [], "hidden": False, "desc": "", "usage": "", "notes": []}, **kw)

    def test_commands_become_any_method_operation_nodes_with_flags_and_arguments_as_params(self):
        self.frozen_clock()
        doc = self.tree([self.node([], flags=[{"names": ["-v", "--verbose"], "value": None, "desc": ""}], usage="shopctl [command]"),
                         self.node(["serve"], "probe", flags=[{"names": ["-p", "--port"], "value": "int"}, {"names": ["--tls-cert"], "value": "string"}],
                                   args=[{"name": "dir", "required": True}, {"name": "name", "required": False}], desc="Run the shop server", hidden=True),
                         self.node(["config", "get"], "static"), self.node(["login"], "help")])
        done = self.cli("import-cli-tree", "--file", self.write(doc))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {"added": 4, "updated": 0, "skipped": 0})
        nodes = self.nodes()
        self.assertEqual(sorted(nodes), ["cli:ANY:/", "cli:ANY:/config/get", "cli:ANY:/login", "cli:ANY:/serve"])
        serve = nodes["cli:ANY:/serve"]
        self.assertEqual((serve["kind"], serve["surface"], serve["method"], serve["path"], serve["source"]), ("operation", "cli", "ANY", "/serve", "dynamic"))
        self.assertEqual(serve["params"], [{"name": "-p", "type": "int", "required": False}, {"name": "--tls-cert", "type": "string", "required": False},
                                           {"name": "dir", "type": None, "required": True}, {"name": "name", "type": None, "required": False}])
        self.assertEqual(serve["facts"], {"how": "probe", "hidden": True, "command": "serve", "desc": "Run the shop server"})
        self.assertEqual(nodes["cli:ANY:/config/get"]["source"], "static")                       # a man page or a completion script is the project's own text
        self.assertEqual(nodes["cli:ANY:/config/get"]["facts"]["command"], "config get")
        self.assertEqual(nodes["cli:ANY:/login"]["risk"], ["auth"])                              # the path words carry the risk like any route
        self.assertEqual(nodes["cli:ANY:/"]["facts"], {"how": "help", "hidden": False})
        self.assertEqual(self.cli("validate").returncode, 0)
        again = self.cli("import-cli-tree", "--file", self.write(doc))
        self.assertEqual(json.loads(again.stdout), {"added": 0, "updated": 0, "skipped": 0})

    def test_a_name_the_cli_printed_never_bends_a_node_id(self):
        hostile = ["a/b", "..", "{id}", ":x", "[x]", "<x>", "12", "0123", "*", "x" * 90, "a b", "e\x1b]0;t\x07", "caf\u00e9", "-d", "-".join(("abcdef12", "1234", "1234", "1234", "abcdef123456")), "a;b", "%2e%2e", "x\ny"]
        doc = self.tree([self.node([], usage="x")] + [self.node(["serve", word]) for word in hostile])
        done = self.cli("import-cli-tree", "--file", self.write(doc))
        self.assertEqual(done.returncode, 0, done.stderr)
        nodes = self.nodes()
        self.assertEqual(len(nodes), 1 + len(hostile))                                           # none collapsed into another, none skipped
        for nid, node in nodes.items():
            if nid == "cli:ANY:/":
                continue
            self.assertRegex(nid, r"cli:ANY:/serve/[A-Za-z0-9._:-]{1,64}")                        # one more segment, a plain word
            self.assertEqual(node["path"].count("/"), 2, nid)
            self.assertNotIn(node["path"].rsplit("/", 1)[1], ("..", "{id}", "{x}"))
        hashed = [n for n in nodes.values() if re.fullmatch(r"/serve/[0-9a-f]{8}", n["path"])]
        self.assertEqual(len(hashed), len(hostile))                                              # not one of them is a plain word: every one is eight hex digits
        self.assertIn("cli:ANY:/serve/" + app_model._sha8("a/b"), nodes)
        self.assertEqual(nodes["cli:ANY:/serve/" + app_model._sha8("a/b")]["facts"]["command"], "serve a/b")      # the name is a fact, not a path
        self.assertIn("cli:ANY:/serve/" + app_model._sha8("12"), nodes)                          # a digits-only word would read as `{id}`
        self.assertNotIn("cli:ANY:/serve/{id}", nodes)
        self.assertEqual(self.cli("validate").returncode, 0)
        plain = self.node(["ok-name_1.2:x"])
        self.cli("import-cli-tree", "--file", self.write(self.tree([self.node([], usage="x"), plain]), "p.json"))
        self.assertIn("cli:ANY:/ok-name_1.2:x", self.nodes())

    def test_a_tree_that_says_nothing_is_exit_5_never_an_empty_cli(self):
        empty = self.tree([self.node([])], complete=False)
        done = self.cli("import-cli-tree", "--file", self.write(empty))
        self.assertEqual(done.returncode, 5)
        self.assertIn("not an empty CLI", done.stderr)
        self.assertEqual(self.nodes(), {})
        for bad in ({"schema": "other", "nodes": []}, {"schema": "deep-qa/cli-tree@1", "nodes": {}}, [], "x", {"schema": "deep-qa/cli-tree@1"}):
            self.assertEqual(self.cli("import-cli-tree", "--file", self.write(bad)).returncode, 5, bad)
        with_usage = self.tree([self.node([], usage="shopctl [flags]")], complete=False)               # an incomplete tree that did say something imports, and says it is incomplete
        done = self.cli("import-cli-tree", "--file", self.write(with_usage, "u.json"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("incomplete", done.stderr)
        complete_root = self.tree([self.node([])], complete=True)
        self.assertEqual(self.cli("import-cli-tree", "--file", self.write(complete_root, "c.json")).returncode, 0)

    def test_entries_that_cannot_be_nodes_are_skipped_and_counted(self):
        doc = self.tree([self.node([], usage="x"), self.node(["a"], "guess"), self.node(["a"] * 7), "text", {"path": "serve", "how": "help"}, self.node([3]), self.node([""]), self.node(["b"])])
        done = self.cli("import-cli-tree", "--file", self.write(doc))
        self.assertEqual(json.loads(done.stdout), {"added": 2, "updated": 0, "skipped": 6})
        flags = [{"names": ["--f%d" % i], "value": None} for i in range(app_model.MAX_PARAMS + 5)]
        self.cli("import-cli-tree", "--file", self.write(self.tree([self.node([], usage="x", flags=flags)]), "f.json"))
        node = self.nodes()["cli:ANY:/"]
        self.assertEqual(len(node["params"]), app_model.MAX_PARAMS)
        self.assertTrue(node["facts"]["params_cut"])

    def test_the_cli_text_is_masked_and_cleaned_before_it_reaches_the_model(self):
        secret = "pass" + "word=" + "hunter2" + "hunter2"
        doc = self.tree([self.node([], usage="x", desc="the \x1b]52;c;QUJD\x07tool %s" % secret), self.node(["serve"], desc="Run %s" % secret)])
        self.assertEqual(self.cli("import-cli-tree", "--file", self.write(doc)).returncode, 0)
        text = json.dumps(self.nodes())
        self.assertNotIn("hunter2hunter2", text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("QUJD", text)

    def test_the_real_script_imports_a_tree(self):
        done = run_py(APP, "--root", str(self.root), "import-cli-tree", "--file", self.write(self.tree([self.node([], usage="x")])), cwd=self.root)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["added"], 1)


class Android(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/.gitignore": "*\n"})
        self.manifest = self.root / "demo/AndroidManifest.xml"                    # the fixture, whole
        self.manifest.parent.mkdir()
        self.manifest.write_text(android_manifest(), encoding="utf-8")

    def cli(self, *args):                                                          # S5: the script's own `main` in this process; the tests that call `run_py(APP, ...)` below start the real one
        return run_main(app_model, "--root", str(self.root), *args, cwd=self.root)

    def model(self):
        return app_model.load(self.root)

    def nodes(self):
        return self.model()["nodes"]

    def import_manifest(self, path=None, *extra):
        r = self.cli("import-android-manifest", "--file", str(path or self.manifest), *extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    # ---- the manifest

    def test_manifest_activities_become_page_nodes_with_exposure_facts(self):
        self.assertEqual(self.import_manifest(), {"added": 5, "updated": 0, "skipped": 0})
        nodes = self.nodes()
        self.assertEqual(sorted(nodes), ["android:/Launcher", "android:/LoginActivity", "android:/MainActivity",
                                         "android:/com.example.lib.PickerActivity", "android:/ui.CheckoutActivity"])
        main = nodes["android:/MainActivity"]
        self.assertEqual((main["kind"], main["surface"], main["source"], main["exported"], main["package"], main["where"]),
                         ("page", "android", "static", True, ANDROID_APP, "AndroidManifest.xml"))
        self.assertEqual(main["links"], [{"scheme": "demoshop", "host": "cart"}, {"scheme": "demoshop", "host": "orders"}])   # the MAIN filter is no link
        login = nodes["android:/LoginActivity"]
        self.assertEqual((login["exported"], login["links"], login["risk"]), (False, [], ["auth"]))
        checkout = nodes["android:/ui.CheckoutActivity"]
        self.assertEqual(checkout["links"], [{"scheme": "demopay", "host": None}, {"scheme": "https", "host": "shop.example.test"}])
        self.assertEqual(checkout["risk"], ["payment"])
        self.assertIs(nodes["android:/com.example.lib.PickerActivity"]["exported"], False)       # no attribute, no filter
        self.assertIs(nodes["android:/Launcher"]["exported"], True)                              # an alias is an entry point as well
        self.assertEqual(self.model()["android"], {ANDROID_APP: {"usesCleartextTraffic": True, "debuggable": True}})
        self.assertEqual(app_model.check_model(self.model()), [])
        self.assertEqual(app_model.deep_links(self.model(), ANDROID_APP),
                         [("demopay", None), ("demoshop", "cart"), ("demoshop", "orders"), ("https", "shop.example.test")])
        self.assertEqual(app_model.deep_links(self.model(), "com.example.other"), [])

    def test_a_manifest_import_again_updates_what_the_manifest_says(self):
        self.import_manifest()
        changed = self.root / "AndroidManifest.xml"
        changed.write_text(self.manifest.read_text().replace('android:name=".LoginActivity" android:exported="false"',
                                                        'android:name=".LoginActivity" android:exported="true"')
                           .replace('android:usesCleartextTraffic="true"', 'android:usesCleartextTraffic="false"')
                           .replace('android:debuggable="true"', ""))
        self.assertEqual(self.import_manifest(changed), {"added": 0, "updated": 1, "skipped": 0})
        self.assertIs(self.nodes()["android:/LoginActivity"]["exported"], True)
        self.assertEqual(self.model()["android"][ANDROID_APP], {"usesCleartextTraffic": False, "debuggable": None})

    def test_a_dynamic_sighting_does_not_erase_the_manifest_facts(self):
        self.import_manifest()
        self.cli("add", "--node", json.dumps({"kind": "page", "surface": "android", "path": "/MainActivity", "source": "dynamic"}))
        main = self.nodes()["android:/MainActivity"]
        self.assertEqual((main["source"], main["exported"], len(main["links"])), ("both", True, 2))

    def test_a_manifest_with_an_entity_or_doctype_is_refused(self):         # no XML bombs
        bomb = '<?xml version="1.0"?>\n<!DOCTYPE manifest [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>\n<manifest package="com.example.shop"><application android:label="&b;"/></manifest>'
        for text in (bomb, '<manifest package="com.example.shop"><!ENTITY x "y"></manifest>', '<!doctype manifest><manifest package="com.example.shop"/>'):
            path = self.root / "bad.xml"
            path.write_text(text)
            r = self.cli("import-android-manifest", "--file", str(path))
            self.assertEqual(r.returncode, 5, text)
            self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.nodes(), {})
        self.assertNotIn("android", self.model())

    def test_a_manifest_that_is_big_deep_a_link_or_not_a_manifest_is_refused(self):
        path = self.root / "AndroidManifest.xml"
        path.write_text('<manifest package="com.example.shop">' + "<!-- %s -->" % ("x" * app_model.MAX_XML_BYTES) + "</manifest>")
        self.assertEqual(self.cli("import-android-manifest", "--file", str(path)).returncode, 5)
        path.write_text('<manifest package="com.example.shop">' + "<a>" * (app_model.MAX_XML_DEPTH + 2) + "</a>" * (app_model.MAX_XML_DEPTH + 2) + "</manifest>")
        self.assertEqual(self.cli("import-android-manifest", "--file", str(path)).returncode, 5)
        path.write_text('<hierarchy package="com.example.shop"/>')
        self.assertEqual(self.cli("import-android-manifest", "--file", str(path)).returncode, 5)
        path.write_text("not xml")
        self.assertEqual(self.cli("import-android-manifest", "--file", str(path)).returncode, 5)
        link = self.root / "link.xml"
        link.symlink_to(self.manifest)
        r = self.cli("import-android-manifest", "--file", str(link))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(self.cli("import-android-manifest", "--file", str(self.root / "missing.xml")).returncode, 2)
        self.assertEqual(self.nodes(), {})

    def test_a_manifest_without_a_package_needs_one_and_may_not_contradict_its_own(self):
        source = self.root / "AndroidManifest.xml"                          # a Gradle project's source manifest has no package attribute
        source.write_text(self.manifest.read_text().replace(' package="com.example.shop"', ""))
        r = self.cli("import-android-manifest", "--file", str(source))
        self.assertEqual(r.returncode, 2)
        self.assertIn("--package", r.stderr)
        self.assertEqual(self.nodes(), {})
        self.assertEqual(self.import_manifest(source, "--package", ANDROID_APP)["added"], 5)
        self.assertEqual(self.nodes()["android:/ui.CheckoutActivity"]["package"], ANDROID_APP)
        self.assertEqual(self.import_manifest(self.manifest, "--package", ANDROID_APP)["added"], 0)         # the manifest's own package, said again, is fine
        self.assertEqual(self.import_manifest(self.manifest)["updated"], 0)
        before = (self.root / ".deep-qa/app-model.json").read_text()
        for odd in ("com.example.other", "not a package", "1abc.def"):
            self.assertEqual(self.cli("import-android-manifest", "--file", str(self.manifest), "--package", odd).returncode, 2, odd)
        self.assertEqual((self.root / ".deep-qa/app-model.json").read_text(), before)                    # a refused import changed nothing

    def test_activity_names_are_resolved_against_the_package_and_hostile_ones_are_skipped(self):
        path = self.root / "AndroidManifest.xml"
        path.write_text(small_manifest('<activity android:name="Plain"/><activity android:name=".ui.Deep"/><activity android:name="com.example.shop.Full"/>'
                                       '<activity android:name="com.other.Foreign"/><activity android:name="Bad Name"/><activity android:name=".In$ner"/>'
                                       '<activity/><activity android:name="../x"/>'))
        self.assertEqual(self.import_manifest(path), {"added": 4, "updated": 0, "skipped": 4})
        self.assertEqual(sorted(self.nodes()), ["android:/Full", "android:/Plain", "android:/com.other.Foreign", "android:/ui.Deep"])

    def test_a_deep_link_filter_needs_the_view_action_and_a_scheme(self):
        path = self.root / "AndroidManifest.xml"
        path.write_text(small_manifest(
            '<activity android:name=".A" android:exported="true"><intent-filter><action android:name="android.intent.action.SEND"/>'
            '<data android:scheme="sendonly"/></intent-filter></activity>'
            '<activity android:name=".B" android:exported="true"><intent-filter><action android:name="android.intent.action.VIEW"/>'
            '<data android:host="hostonly"/></intent-filter></activity>'
            '<activity android:name=".C" android:exported="true"><intent-filter><action android:name="android.intent.action.VIEW"/>'
            '<data android:scheme="Mixed"/><data android:host="*.example.test"/></intent-filter></activity>'
            '<activity android:name=".D" android:exported="true"><intent-filter><action android:name="android.intent.action.VIEW"/>'
            '<data android:scheme="placeholder" android:host="${hostName}"/></intent-filter></activity>'))
        self.import_manifest(path)
        nodes = self.nodes()
        self.assertEqual((nodes["android:/A"]["links"], nodes["android:/B"]["links"]), ([], []))
        self.assertEqual(nodes["android:/C"]["links"], [{"scheme": "mixed", "host": "*.example.test"}])      # schemes compare in lower case
        self.assertEqual(nodes["android:/D"]["links"], [])                                                   # a host that is a placeholder makes the filter unknown

    # ---- the view hierarchy

    def import_dump(self, *extra, path=DUMP, screen="Login"):
        r = self.cli("import-hierarchy", "--file", str(path), "--screen", screen, *extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_hierarchy_dump_becomes_a_page_and_a_form_without_text_values(self):
        self.assertEqual(self.import_dump(), {"added": 2, "updated": 0, "skipped": 0})
        nodes = self.nodes()
        self.assertEqual(sorted(nodes), ["android:/Login", "android:/Login#form"])
        page, form = nodes["android:/Login"], nodes["android:/Login#form"]
        self.assertEqual((page["kind"], page["surface"], page["source"], form["kind"], form["form"]), ("page", "android", "dynamic", "form", "form"))
        self.assertEqual([e["id"] for e in page["elements"]], [ANDROID_APP + ":id/" + n for n in
                                                             ("content", "greeting", "username", "password", "sign_in", "remember")])
        username = next(e for e in page["elements"] if e["id"].endswith("/username"))
        self.assertEqual(username, {"id": ANDROID_APP + ":id/username", "class": "android.widget.EditText",
                                    "flags": ["clickable", "enabled", "focusable", "focused", "long-clickable"]})
        remember = next(e for e in page["elements"] if e["id"].endswith("/remember"))
        self.assertEqual(remember["flags"], ["checkable", "checked", "clickable", "enabled", "focusable"])
        self.assertEqual(form["fields"], [{"id": ANDROID_APP + ":id/username", "class": "android.widget.EditText", "password": False},
                                          {"id": ANDROID_APP + ":id/password", "class": "android.widget.EditText", "password": True},
                                          {"id": "", "class": "android.widget.EditText", "password": False}])
        self.assertEqual(form["risk"], ["auth"])                                    # a password field is an authentication form
        stored = json.dumps(self.model()) + (self.root / ".deep-qa/app-model.json").read_text()
        for value in TYPED_VALUES:
            self.assertNotIn(value, stored)
        for attribute in ("text", "content-desc", "bounds"):
            self.assertNotIn('"%s"' % attribute, stored)
        self.assertEqual(app_model.check_model(self.model()), [])

    def test_a_screen_without_an_editable_field_has_no_form_and_an_import_again_replaces_the_elements(self):
        self.import_dump()
        plain = self.root / "plain.xml"
        plain.write_text('<hierarchy rotation="0"><node class="android.widget.FrameLayout" resource-id="a:id/root" text="secret words" clickable="true"/></hierarchy>')
        self.assertEqual(self.import_dump(path=plain, screen="Home"), {"added": 1, "updated": 0, "skipped": 0})
        self.assertNotIn("android:/Home#form", self.nodes())
        self.assertEqual(self.import_dump(path=plain), {"added": 0, "updated": 1, "skipped": 0})       # Login again: the screen now has these elements only
        self.assertEqual([e["id"] for e in self.nodes()["android:/Login"]["elements"]], ["a:id/root"])
        self.assertEqual(self.nodes()["android:/Login#form"]["fields"][0]["id"], ANDROID_APP + ":id/username")      # the form node is a sighting, not erased

    def test_a_hierarchy_with_a_document_type_a_bad_screen_or_the_wrong_root_is_refused(self):
        path = self.root / "dump.xml"
        path.write_text('<!DOCTYPE hierarchy [<!ENTITY a "b">]><hierarchy><node class="x" text="&a;"/></hierarchy>')
        self.assertEqual(self.cli("import-hierarchy", "--file", str(path), "--screen", "Login").returncode, 5)
        path.write_text('<manifest package="com.example.shop"/>')
        self.assertEqual(self.cli("import-hierarchy", "--file", str(path), "--screen", "Login").returncode, 5)
        for screen in ("", "../x", "a b", "x" * 80, "-a", "Login#form"):
            self.assertEqual(self.cli("import-hierarchy", "--file", str(DUMP), "--screen", screen).returncode, 2, screen)
        self.assertEqual(self.nodes(), {})

    def test_hierarchy_elements_are_capped_and_odd_ids_are_skipped(self):
        many = "".join('<node class="android.widget.Button" resource-id="a:id/b%d"/>' % n for n in range(app_model.MAX_ELEMENTS + 10))
        path = self.root / "dump.xml"
        path.write_text('<hierarchy>%s<node class="android.widget.Button" resource-id="has space"/></hierarchy>' % many)
        counts = self.import_dump(path=path)
        self.assertEqual(counts["added"], 1)
        self.assertEqual(len(self.nodes()["android:/Login"]["elements"]), app_model.MAX_ELEMENTS)
        self.assertGreaterEqual(counts["skipped"], 11)

    def test_importing_through_a_function_gives_the_same_nodes(self):             # `device.py dump --screen` calls it
        counts = app_model.import_hierarchy(self.root, DUMP.read_text(), "Login")
        self.assertEqual(counts, {"added": 2, "updated": 0, "skipped": 0})
        with self.assertRaises(app_model.Exit) as raised:
            app_model.import_hierarchy(self.root, "<hierarchy/", "Login")
        self.assertEqual(raised.exception.code, 5)

    def test_model_check_rejects_odd_android_fields(self):
        self.import_manifest()
        self.import_dump()
        for change in (lambda m: m["nodes"]["android:/MainActivity"].update(exported="yes"),
                       lambda m: m["nodes"]["android:/MainActivity"].update(links=[{"scheme": 3, "host": None}]),
                       lambda m: m["nodes"]["android:/MainActivity"].update(links="x"),
                       lambda m: m["nodes"]["android:/MainActivity"].update(package=5),
                       lambda m: m["nodes"]["android:/Login"].update(elements=["x"]),
                       lambda m: m["nodes"]["android:/Login#form"].update(fields=[{"id": "a"}]),
                       lambda m: m.update(android={ANDROID_APP: {"debuggable": "true"}}),
                       lambda m: m.update(android=[])):
            model = self.model()
            change(model)
            self.assertTrue(app_model.check_model(model), model.get("android"))

    # ---- React Navigation

    def test_react_navigation_screens_are_found_by_the_ast_grep_rule(self):
        r = self.cli("import-astgrep", str(FIX / "astgrep/react-navigation.jsonl"))
        self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {"added": 3, "updated": 0, "skipped": 2}), r.stderr)
        nodes = self.nodes()
        self.assertEqual(sorted(nodes), ["android:/Home", "android:/Profile", "android:/Settings.Main"])
        self.assertEqual((nodes["android:/Home"]["kind"], nodes["android:/Home"]["source"], nodes["android:/Home"]["where"]),
                         ("page", "static", "src/App.tsx:12"))
        self.assertEqual(nodes["android:/Profile"]["risk"], [])
        r = self.cli("import-hierarchy", "--file", str(DUMP), "--screen", "Home")          # the same screen, seen on a device
        self.assertEqual(self.nodes()["android:/Home"]["source"], "both")

    def test_the_recorded_output_of_the_pinned_ast_grep_gives_the_four_literal_screen_names(self):          # Task 14, round 1: ast-grep 0.51.3 on a file with 4 literal names, a variable, a template and another element
        r = self.cli("import-astgrep", str(FIX / "astgrep/live/react-navigation.jsonl"))
        self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {"added": 4, "updated": 0, "skipped": 0}), r.stderr)
        self.assertEqual(sorted(self.nodes()), ["android:/Bare", "android:/Details", "android:/Home", "android:/Settings"])

    def test_the_react_navigation_rule_is_a_screen_name_attribute_of_a_screen_element(self):
        rule_file = DEEPQA.parent / "assets/ast-grep/react-navigation.yml"
        doc = scope_yaml.loads(rule_file.read_text())
        self.assertEqual((doc["id"], doc["language"]), ("react-navigation", "tsx"))
        rule = doc["rule"]
        self.assertEqual(rule["kind"], "string")
        inside = rule["inside"]
        self.assertEqual(inside["kind"], "jsx_attribute")
        text = json.dumps(doc)
        for needle in ("property_identifier", "^name$", "jsx_self_closing_element", "jsx_opening_element", "Screen$"):
            self.assertIn(needle, text)

    @slow_only
    def test_the_react_navigation_rule_matches_with_the_pinned_ast_grep(self):       # DEEP_QA_SLOW=1: runs the real binary, never in the default suite
        try:
            binary = provision.bin_path("ast-grep", "ast-grep", provision.load_lock(), os.environ)
        except provision.NotInstalled:
            self.skipTest("the pinned ast-grep is not installed")
        src = make_project(self, {"src/App.tsx": "export const A = () => (<Stack.Navigator><Stack.Screen name=\"Home\" component={Home} />"
                                                 "<Tab.Screen name='Feed' options={{ title: 'x' }}>{() => null}</Tab.Screen>"
                                                 "<Other name=\"Nope\" /></Stack.Navigator>);\n"})
        out = subprocess.run([str(binary), "scan", "-r", str(DEEPQA.parent / "assets/ast-grep/react-navigation.yml"), "--json=stream", str(src)],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode in (0, 1), True, out.stderr)
        self.assertEqual(sorted(json.loads(line)["text"] for line in out.stdout.splitlines() if line.strip()), ['"Home"', "'Feed'"])


DRAFT_FILE = ".deep-qa/runs/%s/api/openapi-from-model.json" % RUN
DRAFT_OPERATIONS = {("get", "/api/notes"), ("post", "/api/notes"), ("get", "/api/notes/{id}"), ("patch", "/api/notes/{id}"),
                    ("delete", "/api/notes/{id}"), ("get", "/api/health"), ("get", "/api/me"), ("post", "/api/notes/{id}/share")}
OPENAPI_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")


def json_keys(value) -> set:
    """Every key of every object nested in `value`."""
    if isinstance(value, dict):
        return set(value) | set().union(*(json_keys(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(json_keys(v) for v in value)) if value else set()
    return set()


def check_openapi_3(test: unittest.TestCase, document: dict) -> None:
    """The structure of OpenAPI 3.0.3 that a reader of a skeleton needs: version, info, paths, a declared required path
    parameter for every template variable, and at least one described response for every operation."""
    test.assertEqual(document["openapi"], "3.0.3")
    test.assertIsInstance(document["info"]["title"], str)
    test.assertIsInstance(document["info"]["version"], str)
    test.assertTrue(document["paths"])
    for path, item in document["paths"].items():
        test.assertTrue(path.startswith("/"), path)
        test.assertEqual(set(item) - {"parameters"} - set(OPENAPI_METHODS), set(), path)
        declared = [p["name"] for p in item.get("parameters", [])]
        test.assertEqual(sorted(re.findall(r"\{([^{}]+)\}", path)), sorted(declared), path)
        test.assertEqual(len(set(declared)), len(declared), path)
        for parameter in item.get("parameters", []):
            test.assertEqual((parameter["in"], parameter["required"], parameter["schema"]), ("path", True, {"type": "string"}))
        for method in set(item) & set(OPENAPI_METHODS):
            responses = item[method]["responses"]
            test.assertTrue(responses and all("description" in r for r in responses.values()), (path, method))


class DraftFromTheModel(unittest.TestCase):
    """`export-openapi`: a skeleton of the model's api operations for the role matrix, labelled as drafted (plan 6, B6)."""

    def setUp(self):
        self.root = make_project(self, {".deep-qa/.gitignore": "*\n", ".deep-qa/app-model.json": (FIX / "app-model/notes-model.json").read_text(),
                                        ".deep-qa/runs/%s/ledger.jsonl" % RUN: "{}\n"})
        self.run_dir = self.root / ".deep-qa/runs" / RUN

    def cli(self, *args):
        return run_main(app_model, "--root", str(self.root), *args, cwd=self.root)

    def export(self, *extra):
        r = self.cli("export-openapi", "--run", RUN, *extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout), json.loads((self.root / DRAFT_FILE).read_text())

    def test_export_writes_a_valid_openapi_3_document_with_the_demo_notes_operations_and_nothing_else(self):
        printed, document = self.export()
        check_openapi_3(self, document)
        found = {(m, path) for path, item in document["paths"].items() for m in item if m in OPENAPI_METHODS}
        self.assertEqual(found, DRAFT_OPERATIONS)                                        # the page, the MCP tool and the ANY operation are not in it
        self.assertEqual(set(document), {"openapi", "info", "paths", "x-deep-qa-draft", "x-deep-qa-sources", "x-deep-qa-security"})
        self.assertEqual(printed["out"], str(self.root / DRAFT_FILE))
        again = (self.root / DRAFT_FILE).read_bytes()
        self.export()
        self.assertEqual((self.root / DRAFT_FILE).read_bytes(), again)                    # the same model gives the same bytes
        self.assertEqual(json.loads(self.cli("show", "--json").stdout), json.loads((FIX / "app-model/notes-model.json").read_text()))   # the model is read, not changed

    def test_the_output_lists_the_counts_and_the_notes(self):
        printed, _document = self.export()
        self.assertEqual({k: printed[k] for k in ("operations", "skipped", "static", "dynamic", "spec", "security")},
                         {"operations": 8, "skipped": 1, "static": 6, "dynamic": 2, "spec": "drafted", "security": "none"})
        text = " ".join(printed["notes"])
        self.assertIn("an operation never seen is not tested", text)
        self.assertIn("no response schema", text)
        self.assertIn("ANY", text)                                                       # the skipped operation is named by its kind
        self.assertIn("--secure-all", text)                                              # with no security declared the matrix finds no leak

    def test_colon_bracket_and_brace_route_forms_become_one_required_string_path_parameter(self):
        for path in ("/api/a/:id", "/api/b/[id]", "/api/c/{id}", "/api/d/[...slug]", "/api/e/<id>", "/api/f/{id}/g/{id}", "/api/h/:noteId/items/:itemId"):
            r = self.cli("add", "--node", json.dumps({"kind": "operation", "surface": "api", "path": path, "method": "PUT"}))
            self.assertEqual(r.returncode, 0, (path, r.stderr))
        _printed, document = self.export()
        check_openapi_3(self, document)
        paths = document["paths"]
        for path in ("/api/a/{id}", "/api/b/{id}", "/api/c/{id}", "/api/e/{id}"):
            self.assertEqual(paths[path]["parameters"], [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}], path)
            self.assertIn("put", paths[path])
        self.assertEqual([p["name"] for p in paths["/api/d/{slug}"]["parameters"]], ["slug"])        # a catch-all is one parameter of that name
        self.assertEqual(paths["/api/f/{id}/g/{id_2}"]["parameters"][1]["name"], "id_2")              # a name is declared once per path
        self.assertEqual([p["name"] for p in paths["/api/h/{noteId}/items/{itemId}"]["parameters"]], ["noteId", "itemId"])

    def test_any_method_nodes_are_skipped_and_counted_not_expanded(self):
        printed, document = self.export()
        self.assertNotIn("/api/legacy", document["paths"])
        self.assertEqual(printed["skipped"], 1)
        self.cli("add", "--node", json.dumps({"kind": "operation", "surface": "api", "path": "/api/other", "method": "ANY"}))
        printed, document = self.export()
        self.assertEqual((printed["skipped"], printed["operations"]), (2, 8))
        self.assertFalse([p for p in document["paths"] if p in ("/api/legacy", "/api/other")])
        self.assertEqual(sum(len([m for m in item if m in OPENAPI_METHODS]) for item in document["paths"].values()), 8)

    def test_no_security_is_declared_without_secure_all_and_public_patterns_stay_open_with_it(self):
        _printed, plain = self.export()
        self.assertEqual(json_keys(plain) & {"security", "securitySchemes", "components"}, set())    # no requirement, no scheme
        self.assertEqual((plain["x-deep-qa-security"], "components" in plain), ("none", False))
        printed, secured = self.export("--secure-all", "--public", "^/api/health$", "--public", "^/api/me$")
        self.assertEqual(secured["x-deep-qa-security"], "declared by the tester")
        self.assertEqual(secured["components"], {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}})
        self.assertNotIn("security", secured)                                            # never a document-wide default: each operation says it
        for path, item in secured["paths"].items():
            for method in set(item) & set(OPENAPI_METHODS):
                if path in ("/api/health", "/api/me"):
                    self.assertNotIn("security", item[method], (method, path))
                else:
                    self.assertEqual(item[method]["security"], [{"bearerAuth": []}], (method, path))
        self.assertEqual((printed["secured"], printed["public"], printed["security"]), (6, 2, "declared by the tester"))
        self.assertIn("the tester", " ".join(printed["notes"]))
        _printed, again = self.export("--secure-all")                                    # the file is rewritten, not appended to
        self.assertEqual([p for p, item in again["paths"].items() if "security" not in item.get("get", {"security": 1})], [])

    def secured_methods(self, document):
        return {(m.upper(), path) for path, item in document["paths"].items() for m in set(item) & set(OPENAPI_METHODS)
                if "security" in item[m]}

    def test_public_can_name_a_method_and_a_bare_path_keeps_meaning_every_method(self):          # A1
        _printed, bare = self.export("--secure-all", "--public", "^/api/notes$")
        self.assertNotIn(("GET", "/api/notes"), self.secured_methods(bare))
        self.assertNotIn(("POST", "/api/notes"), self.secured_methods(bare))                      # every method of the path is public
        printed, one = self.export("--secure-all", "--public", "GET ^/api/notes$")
        secured = self.secured_methods(one)
        self.assertNotIn(("GET", "/api/notes"), secured)
        self.assertIn(("POST", "/api/notes"), secured)                                            # the write of the same path stays secured
        self.assertEqual((printed["secured"], printed["public"]), (7, 1))
        _printed, lower = self.export("--secure-all", "--public", "get ^/api/notes$", "--public", "Delete /api/notes/")
        secured = self.secured_methods(lower)
        self.assertNotIn(("GET", "/api/notes"), secured)
        self.assertNotIn(("DELETE", "/api/notes/{id}"), secured)
        self.assertIn(("PATCH", "/api/notes/{id}"), secured)
        self.assertIn(("GET", "/api/notes/{id}"), secured)

    def test_a_method_in_public_that_matches_no_operation_leaves_everything_secured(self):       # A1
        printed, document = self.export("--secure-all", "--public", "TRACE ^/api/notes$")
        self.assertEqual((printed["secured"], printed["public"]), (8, 0))
        self.assertEqual(len(self.secured_methods(document)), 8)

    def test_a_pattern_that_only_starts_with_a_word_is_still_a_whole_regular_expression(self):   # A1
        printed, _document = self.export("--secure-all", "--public", "^/api/notes$|^/api/me$")
        self.assertEqual(printed["public"], 3)                                                    # GET and POST /api/notes, GET /api/me
        r = self.cli("export-openapi", "--run", RUN, "--secure-all", "--public", "GET ")
        self.assertEqual(r.returncode, 2, r.stderr)                                               # a method with no path is not a pattern
        r = self.cli("export-openapi", "--run", RUN, "--secure-all", "--public", "GET (")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_a_route_the_model_marks_public_is_left_without_security_and_counted(self):          # A2
        self.cli("add", "--node", json.dumps({"kind": "operation", "surface": "api", "path": "/api/status", "method": "GET", "roles": ["public"]}))
        self.cli("add", "--node", json.dumps({"kind": "operation", "surface": "api", "path": "/api/status", "method": "POST"}))
        printed, document = self.export("--secure-all")
        secured = self.secured_methods(document)
        self.assertNotIn(("GET", "/api/status"), secured)
        self.assertIn(("POST", "/api/status"), secured)                                           # the mark belongs to one method of one route
        self.assertEqual((printed["public_marked"], printed["public"], printed["secured"]), (1, 1, 9))
        self.assertTrue([n for n in printed["notes"] if "marks public" in n and "1 operation" in n], printed["notes"])

    def test_the_count_of_marked_routes_leaves_out_those_public_already_names(self):             # A2
        self.cli("add", "--node", json.dumps({"kind": "operation", "surface": "api", "path": "/api/status", "method": "GET", "roles": ["alice", "public"]}))
        self.cli("add", "--node", json.dumps({"kind": "operation", "surface": "api", "path": "/api/ping", "method": "GET", "roles": ["public"]}))
        printed, document = self.export("--secure-all", "--public", "^/api/status$")
        self.assertEqual((printed["public_marked"], printed["public"]), (1, 2))                   # /api/ping by the mark, /api/status by the option
        self.assertNotIn(("GET", "/api/ping"), self.secured_methods(document))

    def test_without_secure_all_the_mark_changes_nothing_and_counts_zero(self):                  # A2
        self.cli("add", "--node", json.dumps({"kind": "operation", "surface": "api", "path": "/api/status", "method": "GET", "roles": ["public"]}))
        printed, document = self.export()
        self.assertEqual((printed["public_marked"], printed["public"]), (0, 0))
        self.assertEqual(self.secured_methods(document), set())
        self.assertFalse([n for n in printed["notes"] if "marks public" in n])

    def test_a_model_with_no_mark_prints_zero_and_no_note(self):                                 # A2
        printed, _document = self.export("--secure-all")
        self.assertEqual(printed["public_marked"], 0)
        self.assertFalse([n for n in printed["notes"] if "marks public" in n])

    def test_public_needs_secure_all_and_a_usable_pattern(self):
        for extra in (("--public", "^/api/health$"), ("--secure-all", "--public", "("), ("--secure-all", "--public", "x" * 300)):
            r = self.cli("export-openapi", "--run", RUN, *extra)
            self.assertEqual(r.returncode, 2, extra)
        self.assertFalse((self.root / DRAFT_FILE).exists())

    def test_the_draft_carries_the_marker_the_source_counts_and_no_response_schema_body_or_example(self):
        _printed, document = self.export("--secure-all")
        self.assertIs(document["x-deep-qa-draft"], True)
        self.assertEqual(document["x-deep-qa-sources"], {"static": 6, "dynamic": 2})
        for path, item in document["paths"].items():
            for method in set(item) & set(OPENAPI_METHODS):
                operation = item[method]
                self.assertEqual(operation["responses"], {"default": {"description": "not described"}}, (method, path))
                self.assertEqual(set(operation) - {"security"}, {"responses"}, (method, path))      # no body, no summary, no operation id, no tag
        text = json.dumps(document)
        for word in ("requestBody", "example", "content", "$ref", "operationId", "src/app"):          # and no `where` of the model leaks into it
            self.assertNotIn(word, text)
        self.assertEqual(text.count('"schema"'), len([p for item in document["paths"].values() for p in item.get("parameters", [])]))   # a schema only for a path parameter

    def test_a_node_seen_both_ways_counts_in_each_source(self):
        self.cli("add", "--node", json.dumps({"kind": "operation", "surface": "api", "path": "/api/health", "method": "GET", "source": "dynamic"}))
        printed, document = self.export()
        self.assertEqual(document["x-deep-qa-sources"], {"static": 6, "dynamic": 3})
        self.assertEqual(printed["operations"], 8)                                       # one operation, seen two ways

    def test_an_empty_model_exits_4_and_writes_no_file(self):
        for model in ((FIX / "app-model/empty-model.json").read_text(), None):
            if model is None:
                (self.root / ".deep-qa/app-model.json").unlink()                         # no model at all is an empty one
            else:
                (self.root / ".deep-qa/app-model.json").write_text(model)
            r = self.cli("export-openapi", "--run", RUN)
            self.assertEqual(r.returncode, 4, r.stderr)
            self.assertIn("no api operation in the model: run the importers first", r.stderr)
            self.assertFalse((self.run_dir / "api").exists())
        only = json.loads((FIX / "app-model/notes-model.json").read_text())
        only["nodes"] = {k: v for k, v in only["nodes"].items() if k == "api:ANY:/api/legacy"}      # ANY alone leaves no path
        (self.root / ".deep-qa/app-model.json").write_text(json.dumps(only))
        r = self.cli("export-openapi", "--run", RUN)
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertFalse((self.run_dir / "api").exists())

    def test_an_out_path_outside_the_allowed_folders_is_refused(self):
        self.export()
        keep = (self.root / DRAFT_FILE).read_bytes()
        (self.run_dir / "api/matrix").mkdir()
        (self.run_dir / "api/matrix/matrix.json").write_text("keep")
        (self.run_dir / "candidates").mkdir()
        (self.run_dir / "candidates/link.json").symlink_to(self.root / ".deep-qa/app-model.json")
        (self.run_dir / "api/folder.json").mkdir()
        for out in (self.root / "elsewhere.json", self.root / ".deep-qa/scope.yml", self.root / ".deep-qa/app-model.json",
                    self.run_dir / "ledger.jsonl", self.run_dir / "api/ledger.jsonl", self.run_dir / "report.md",
                    self.run_dir / "api/matrix/matrix.json", self.run_dir / "api/../ledger.jsonl", self.run_dir / "candidates/link.json",
                    self.run_dir / "api/folder.json", self.root / ".deep-qa/runs/other-run/api/x.json"):
            r = self.cli("export-openapi", "--run", RUN, "--out", str(out))
            self.assertEqual(r.returncode, 2, (str(out), r.stderr))
            self.assertIn("--out", r.stderr)
        self.assertFalse((self.root / "elsewhere.json").exists())
        self.assertEqual((self.run_dir / "api/matrix/matrix.json").read_text(), "keep")
        self.assertEqual((self.root / ".deep-qa/app-model.json").read_text(), (FIX / "app-model/notes-model.json").read_text())
        self.assertEqual((self.root / DRAFT_FILE).read_bytes(), keep)
        for out in (self.run_dir / "api/custom.json", self.run_dir / "candidates/draft.json", self.run_dir / "verify/draft.json"):
            self.assertEqual(self.cli("export-openapi", "--run", RUN, "--out", str(out)).returncode, 0, str(out))
            self.assertEqual(json.loads(out.read_text())["x-deep-qa-draft"], True)

    def test_out_in_api_replaces_only_an_earlier_draft_never_a_capture_or_a_foreign_file(self):
        self.export()
        api = self.run_dir / "api"
        (api / "device.har").write_text('{"log": {"entries": []}}')
        (api / "foreign.json").write_text('{"openapi": "3.0.3", "paths": {}}')
        (api / "false-marker.json").write_text('{"x-deep-qa-draft": false}')
        (api / "garbage.json").write_text("not json")
        (api / "custom.json").write_text(json.dumps({"x-deep-qa-draft": True, "paths": {"/old": {}}}))
        kept = {name: (api / name).read_bytes() for name in ("device.har", "foreign.json", "false-marker.json", "garbage.json")}
        for name in kept:
            r = self.cli("export-openapi", "--run", RUN, "--out", str(api / name))
            self.assertEqual(r.returncode, 2, (name, r.stderr))
            self.assertIn("--out", r.stderr)
            self.assertEqual((api / name).read_bytes(), kept[name], name)               # the bytes are unchanged
        self.assertEqual(self.cli("export-openapi", "--run", RUN, "--out", str(api / "custom.json")).returncode, 0)
        self.assertNotIn("/old", json.loads((api / "custom.json").read_text())["paths"])  # an earlier draft is overwritten
        self.assertEqual(self.cli("export-openapi", "--run", RUN, "--out", str(api / "fresh.json")).returncode, 0)   # a new name stays allowed
        self.export()                                                                    # the default file, itself an earlier draft, is rewritten

    def test_draft_path_names_every_parameter_form_and_refuses_a_stray_brace(self):
        self.assertEqual(app_model._draft_path("/a/{id}/b/{id}"), ("/a/{id}/b/{id_2}", ["id", "id_2"]))
        self.assertEqual(app_model._draft_path("/a/{slug*}"), ("/a/{slug}", ["slug"]))          # a catch-all loses its star
        self.assertEqual(app_model._draft_path("/a/{id:int}"), ("/a/{id}", ["id"]))             # a type after the colon is dropped
        self.assertEqual(app_model._draft_path("/a/{$$}"), ("/a/{param}", ["param"]))           # a name of only symbols has none left
        self.assertIsNone(app_model._draft_path("/a/{id"))
        self.assertIsNone(app_model._draft_path("/a/id}"))
        self.assertEqual(app_model._draft_path("/a/plain"), ("/a/plain", []))

    def test_a_draft_that_would_hold_a_role_secret_is_refused_and_nothing_is_written(self):
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE + "roles:\n  - name: alice\n    token: ${DEEP_QA_ALICE_TOKEN}\n")
        value = "tok-alice-" + "k7Q2x9Lm4Zr8"
        self.cli("add", "--node", json.dumps({"kind": "operation", "surface": "api", "path": "/api/reset/" + value, "method": "GET"}))
        with mock.patch.dict(os.environ, {"DEEP_QA_ALICE_TOKEN": value}):
            r = self.cli("export-openapi", "--run", RUN)
        self.assertEqual(r.returncode, 5, r.stderr)
        self.assertNotIn(value, r.stdout + r.stderr)
        self.assertFalse((self.root / DRAFT_FILE).exists())

    def test_the_run_must_exist_and_the_real_script_exports(self):
        self.assertEqual(self.cli("export-openapi", "--run", "20261204-101500-beef").returncode, 2)
        r = run_py(APP, "--root", str(self.root), "export-openapi", "--run", RUN, "--secure-all", cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["operations"], 8)
        self.assertEqual(json.loads((self.root / DRAFT_FILE).read_text())["x-deep-qa-security"], "declared by the tester")


class AppModelDocs(unittest.TestCase):
    """The reference says what a hand-written node holds, what `import-pages` reads, the loop for other stacks and what `coverage` counts."""

    REFERENCE = (PLUGIN / "skills/deep-qa/references/app-model.md").read_text(encoding="utf-8")
    EXPLORATION = (PLUGIN / "skills/web-qa/references/exploration.md").read_text(encoding="utf-8")
    NOTE = "covered means a flow step names the node; a page a spec only visits is not counted: add a step for it"

    def test_app_model_md_lists_the_node_fields_and_says_no_id_is_given(self):                       # W13
        self.assertIn("`kind, surface, path, method, form, source, roles, risk, seen, where`", self.REFERENCE)
        self.assertIn("surface, kind, path", self.REFERENCE)
        self.assertIn("no id field", self.REFERENCE)

    def test_app_model_md_says_import_pages_reads_only_nextjs_folders_and_gives_the_loop(self):        # W13
        sentences = re.split(r"(?<=[.:])\s+", " ".join(self.REFERENCE.split()))
        self.assertTrue([t for t in sentences if "import-pages" in t and "Next.js" in t and "`app/`, `src/app/`, `pages/` and `src/pages/`" in t])
        self.assertTrue([t for t in sentences if "add --node-file" in t and "loop" in t and "flows.py add" in " ".join(sentences)])
        self.assertIn("for f in", self.REFERENCE)

    def test_exploration_md_repeats_the_other_stack_loop_and_the_coverage_note(self):                 # W13, W14
        text = " ".join(self.EXPLORATION.split())
        self.assertIn("add --node-file", text)
        self.assertIn("import-pages", text)
        self.assertIn("Next.js", text)
        self.assertIn(self.NOTE, text)

    def test_app_model_md_has_the_coverage_note_after_the_run_paragraph(self):                       # W14
        text = " ".join(self.REFERENCE.split())
        self.assertGreater(text.index(self.NOTE), text.index("`coverage --run` lists the nodes"))

    def test_app_model_md_describes_the_endpoints_note_the_marked_public_count_and_the_method_form(self):   # W15, A1, A2
        text = " ".join(self.REFERENCE.split())
        self.assertIn("endpoints array", text)
        self.assertIn("`notes`", text)
        self.assertIn("treat the OpenAPI draft as incomplete", text)
        self.assertIn("`--public 'GET ^/api/health$'`", text)
        self.assertIn("`public_marked`", text)


if __name__ == "__main__":
    unittest.main()
