"""`role_matrix.py`: operations from an OpenAPI document, owners recorded by the agent, and the cells that derive from them.

No test here touches a real Docker engine: a YAML spec goes through a fake yq container that answers from the file's text."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sys
from unittest import mock

from helpers import *  # noqa: F401,F403
import api_cmd
import api_results
import app_model
import egress
import findings
import role_matrix
import sandbox
import scanrun
import secrets_scrub
from masking import mask_text_keep_refs

RUN = "20261209-110000-abcd"
TOKENS = {"DEEP_QA_ALICE_TOKEN": "tok-alice-example-1234", "DEEP_QA_BOB_TOKEN": "tok-bob-example-5678"}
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
roles:
  - name: alice
    token: ${DEEP_QA_ALICE_TOKEN}
  - name: bob
    token: ${DEEP_QA_BOB_TOKEN}
"""
SPEC_YAML = (FIXTURES / "openapi/matrix.yaml").read_text(encoding="utf-8")
ORDER_OBJECT = "/orders/{}"


def fake_runner(argv, **kwargs):
    if list(argv[:3]) == ["docker", "image", "inspect"]:
        return 0, "", ""
    return yq_from_text(argv, **kwargs)


class Project(unittest.TestCase):
    scope = SCOPE
    extra_files = {}

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": self.scope, "api/matrix.yaml": SPEC_YAML, **self.extra_files})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        for patch in (mock.patch.dict(os.environ, TOKENS), mock.patch.object(app_model, "RUNNER", fake_runner)):
            patch.start()
            self.addCleanup(patch.stop)
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = role_matrix.main(["--root", str(self.root)] + list(args))
        return code, out.getvalue(), err.getvalue()

    def build(self, spec="api/matrix.yaml", *extra):
        code, out, err = self.cli("build", "--run", RUN, "--spec", spec, *extra)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def own(self, role, operation, object_id):
        code, out, err = self.cli("own", "--run", RUN, "--role", role, "--operation", operation, "--id", object_id)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def matrix(self):
        return json.loads((self.run_dir / "api/matrix/matrix.json").read_text(encoding="utf-8"))

    def write_matrix(self, data):
        (self.run_dir / "api/matrix/matrix.json").write_text(json.dumps(data), encoding="utf-8")


class PartialSpec(Project):
    """Plan 6, A2: `build` warns when the spec lists few operations next to the routes of the run's app model (a spec that covers part
    of the app). `matrix.yaml` holds 9 operations: 6 with an object parameter and 3 collection routes."""

    def write_model(self, count):
        nodes = dict(app_model.make_node("operation", "api", "/r%d/{id}" % i, method="GET", source="static") for i in range(count))
        app_model.save(self.root, {"schema": app_model.SCHEMA, "edges": [], "nodes": nodes})

    def build_spec(self, spec="api/matrix.yaml"):
        code, out, err = self.cli("build", "--run", RUN, "--spec", spec)
        self.assertEqual(code, 0, err)
        return json.loads(out), err

    def test_a_spec_with_few_operations_next_to_a_big_model_warns_naming_both_counts(self):
        self.write_model(40)
        summary, err = self.build_spec()
        self.assertIn("9 operations", err)
        self.assertIn("40 api routes", err)
        self.assertIn("part of the app", err)
        self.assertEqual(summary["warnings"], [err.strip()])                         # the same sentence is in the printed document
        self.assertEqual(summary["operations"], 6)                                   # nothing else about the build changed

    def test_the_threshold_is_under_half_of_the_models_routes(self):
        for routes, warns in ((18, False), (19, True)):                              # 9 operations: 9 * 2 < 19, not 9 * 2 < 18
            self.write_model(routes)
            summary, err = self.build_spec()
            self.assertEqual("warnings" in summary, warns, routes)
            self.assertEqual("part of the app" in err, warns, routes)
        reference = (PLUGIN / "skills/api-qa/references/role-matrix.md").read_text(encoding="utf-8")
        self.assertIn("fewer than half", reference)

    def test_no_model_an_unreadable_model_or_a_drafted_spec_gives_no_warning(self):
        summary, err = self.build_spec()                                              # no app model at all
        self.assertNotIn("warnings", summary)
        self.assertEqual(err, "")
        (self.root / ".deep-qa/app-model.json").write_text("{not json", encoding="utf-8")
        summary, err = self.build_spec()
        self.assertNotIn("warnings", summary)
        self.assertEqual(err, "")
        self.write_model(40)
        drafted = self.root / "api/draft.json"                                        # a skeleton drafted from the model is the model's own routes
        drafted.write_text(json.dumps({"openapi": "3.0.3", "info": {"title": "d", "version": "draft"}, "x-deep-qa-draft": True,
                                       "paths": {"/r0/{id}": {"get": {"responses": {"default": {"description": "x"}}}}}}), encoding="utf-8")
        summary, err = self.build_spec("api/draft.json")
        self.assertNotIn("warnings", summary)
        self.assertEqual(err, "")


class Operations(Project):
    def test_operations_with_object_parameters_become_rows(self):      # path params only; collection routes skipped
        summary = self.build()
        rows = {r["id"]: r for r in self.matrix()["operations"]}
        self.assertEqual(sorted(rows), ["DELETE /orders/{id}", "GET /notes/{id}", "GET /orders/{id}", "GET /orders/{id}/invoice",
                                        "GET /products/{sku}", "GET /users/{userId}/orders/{orderId}"])
        self.assertEqual(rows["GET /orders/{id}"], {"id": "GET /orders/{id}", "method": "GET", "path": "/orders/{id}",
                                                    "params": ["id"], "secured": True, "body": False})
        self.assertEqual(rows["GET /users/{userId}/orders/{orderId}"]["params"], ["userId", "orderId"])
        for collection in ("GET /health", "GET /orders", "POST /orders"):
            self.assertNotIn(collection, rows)
        self.assertEqual((summary["collections_left_out"], summary["multi_parameter_rows_without_cells"]), (3, 1))

    def test_secured_comes_from_the_operation_then_the_document(self):
        self.build()
        rows = {r["id"]: r["secured"] for r in self.matrix()["operations"]}
        self.assertTrue(rows["GET /orders/{id}"])                    # the document's requirement
        self.assertFalse(rows["GET /products/{sku}"])                # an empty list: public
        self.assertFalse(rows["GET /notes/{id}"])                    # a list with an empty requirement: anonymous accepted
        document = {"paths": {"/a/{id}": {"get": {}, "post": {"security": [{"k": []}]}}}}
        rows = {r["id"]: r["secured"] for r in role_matrix.operations_of(document)[0]}
        self.assertEqual(rows, {"GET /a/{id}": False, "POST /a/{id}": True})        # no requirement anywhere: public

    def test_a_json_spec_is_read_without_yq(self):
        spec = {"openapi": "3.0.3", "paths": {"/orders/{id}": {"get": {"security": [{"b": []}]}}}}
        (self.root / "api/spec.json").write_text(json.dumps(spec), encoding="utf-8")
        with mock.patch.object(app_model, "RUNNER", side_effect=AssertionError("yq must not run for JSON")):
            self.build("api/spec.json")
        self.assertEqual([r["id"] for r in self.matrix()["operations"]], ["GET /orders/{id}"])

    def test_hostile_paths_and_security_values(self):
        paths = {"/a/{id}/../x": {"get": {}}, "/b/{id": {"get": {}}, "/c/{a}/{a}": {"get": {}}, "/d/{id}": {"get": "no"},
                 "/e/{id};x": {"get": {}}, "/f/{id}": {"get": {}}, "no-slash/{id}": {"get": {}}}
        rows, counts = role_matrix.operations_of({"paths": paths})
        self.assertEqual([r["id"] for r in rows], ["GET /f/{id}"])
        self.assertEqual(counts["invalid"], 6)
        for bad in ({"paths": {"/a/{id}": {"get": {"security": "all"}}}}, {"paths": {}, "security": [1]},
                    {"paths": {"/a/{id}": {"get": {"security": [{"k": []}, "x"]}}}}):
            with self.assertRaises(role_matrix.Stop) as raised:
                role_matrix.operations_of(bad)
            self.assertEqual(raised.exception.code, 5)
        for bad in ({}, [], {"paths": []}):
            with self.assertRaises(role_matrix.Stop):
                role_matrix.operations_of(bad)

    def test_the_operation_count_is_bounded(self):
        paths = {"/r%d/{id}" % i: {"get": {}} for i in range(5)}
        with mock.patch.object(role_matrix, "MAX_OPERATIONS", 4), self.assertRaises(role_matrix.Stop) as raised:
            role_matrix.operations_of({"paths": paths})
        self.assertEqual(raised.exception.code, 5)

    def test_one_object_for_every_operation_on_the_same_resource(self):
        self.assertEqual({role_matrix.object_key(p) for p in ("/orders/{id}", "/orders/{orderId}", "/orders/{id}/invoice")},
                         {ORDER_OBJECT})
        self.assertEqual(role_matrix.object_key("/files/{name}.json"), "/files/{}.json")
        self.assertEqual(role_matrix.object_key("/users/{u}/orders/{o}/items"), "/users/{}/orders/{}")

    def test_a_spec_outside_the_project_or_missing_is_a_usage_error(self):
        outside = make_project(self, {"spec.json": "{}"})
        for spec in (str(outside / "spec.json"), "api/none.yaml"):
            code, _out, err = self.cli("build", "--run", RUN, "--spec", spec)
            self.assertEqual(code, 2, spec)
        self.assertIn("outside the project", self.cli("build", "--run", RUN, "--spec", str(outside / "spec.json"))[2])
        self.assertFalse((self.run_dir / "api/matrix").exists())

    def test_bad_documents_end_with_exit_5(self):
        (self.root / "api/bad.json").write_text("{not json", encoding="utf-8")
        (self.root / "api/nopaths.json").write_text('{"openapi": "3.0.3"}', encoding="utf-8")
        for spec in ("api/bad.json", "api/nopaths.json"):
            self.assertEqual(self.cli("build", "--run", RUN, "--spec", spec)[0], 5, spec)

    def test_an_unknown_run_is_a_usage_error(self):
        code, _out, err = self.cli("build", "--run", "20261209-110000-ffff", "--spec", "api/matrix.yaml")
        self.assertEqual(code, 2)
        self.assertIn("no such run", err)


class Cells(Project):
    def setUp(self):
        super().setUp()
        self.build()
        self.own("alice", "GET /orders/{id}", "1001")
        self.own("bob", "GET /orders/{id}", "1002")

    def cells(self, **want):
        return [c for c in self.matrix()["cells"] if all(c[k] == v for k, v in want.items())]

    def test_cells_cover_role_by_operation_by_foreign_object(self):   # every role, plus anonymous, against every owned object
        matrix = self.matrix()
        self.assertEqual(matrix["roles"], ["alice", "bob", "anonymous"])
        order_ops = ["DELETE /orders/{id}", "GET /orders/{id}", "GET /orders/{id}/invoice"]
        seen = {(c["operation"], c["actor"], c["owner"]) for c in matrix["cells"] if c["object"] == ORDER_OBJECT}
        self.assertEqual(seen, {(op, actor, owner) for op in order_ops for actor in matrix["roles"] for owner in ("alice", "bob")})
        self.assertEqual(len(matrix["cells"]), 3 * 3 * 2)             # nothing is owned under /notes, /products or /users yet
        self.assertEqual(len({c["id"] for c in matrix["cells"]}), len(matrix["cells"]))
        for cell in matrix["cells"]:
            self.assertRegex(cell["id"], r"^M-[0-9a-f]{8}$")
            self.assertEqual(set(cell), {"id", "operation", "actor", "object", "owner", "expect"})

    def test_owner_cells_expect_allow_and_others_deny(self):
        for cell in self.cells():
            if cell["actor"] == cell["owner"]:
                self.assertEqual(cell["expect"], "allow", cell)
            else:
                self.assertEqual(cell["expect"], "deny", cell)       # the other role and anonymous alike
        self.assertEqual(self.cells(operation="DELETE /orders/{id}", actor="bob", owner="alice")[0]["expect"], "deny")
        self.assertEqual(self.cells(operation="GET /orders/{id}", actor="anonymous", owner="bob")[0]["expect"], "deny")
        self.assertEqual(self.cells(operation="GET /orders/{id}", actor="alice", owner="alice")[0]["expect"], "allow")

    def test_public_operations_expect_success(self):                   # Review Focus 3: no security requirement -> allow for everyone
        self.own("alice", "GET /products/{sku}", "sku-1")
        self.own("bob", "GET /notes/{id}", "7")
        public = self.cells(operation="GET /products/{sku}") + self.cells(operation="GET /notes/{id}")
        self.assertEqual(len(public), 3 + 3)
        self.assertEqual({c["expect"] for c in public}, {"allow"})
        self.assertIn("anonymous", {c["actor"] for c in public})
        self.assertEqual({c["expect"] for c in self.cells(operation="GET /orders/{id}", actor="anonymous")}, {"deny"})

    def test_cell_ids_do_not_change_with_the_object_id_or_a_rebuild(self):
        before = {(c["operation"], c["actor"], c["owner"]): c["id"] for c in self.matrix()["cells"]}
        self.own("alice", "GET /orders/{id}", "2001")
        self.build()
        after = {(c["operation"], c["actor"], c["owner"]): c["id"] for c in self.matrix()["cells"]}
        self.assertEqual(before, after)
        digest = hashlib.sha256(b"GET /orders/{id}|bob|/orders/{}|alice").hexdigest()[:8]
        self.assertEqual(self.cells(operation="GET /orders/{id}", actor="bob", owner="alice")[0]["id"], "M-" + digest)

    def test_an_id_collision_takes_the_next_counter(self):
        class Fixed:
            def __init__(self, data):
                self.data = data

            def hexdigest(self):
                return ("a" * 64) if not self.data.endswith((b"|1", b"|2")) else hashlib.sha256(self.data).hexdigest()
        stub = mock.Mock(sha256=Fixed)
        operations = [{"id": "GET /x/{id}", "method": "GET", "path": "/x/{id}", "params": ["id"], "secured": True}]
        owners = [{"object": "/x/{}", "id": "1", "role": "alice"}]
        with mock.patch.object(role_matrix, "hashlib", stub):
            cells = role_matrix.derive_cells(operations, ["alice", "bob", "anonymous"], owners)
        self.assertEqual(len({c["id"] for c in cells}), 3)
        self.assertEqual(cells[0]["id"], "M-aaaaaaaa")

    def test_an_operation_with_several_parameters_has_no_cells(self):
        code, _out, err = self.cli("own", "--run", RUN, "--role", "alice", "--operation",
                                   "GET /users/{userId}/orders/{orderId}", "--id", "5")
        self.assertEqual(code, 2)
        self.assertIn("2 path parameters", err)
        self.assertEqual(self.cells(operation="GET /users/{userId}/orders/{orderId}"), [])

    def test_the_cell_bound_is_enforced(self):
        with mock.patch.object(role_matrix, "MAX_CELLS", 18):
            code, _out, err = self.cli("own", "--run", RUN, "--role", "alice", "--operation", "GET /notes/{id}", "--id", "7")
        self.assertEqual(code, 2)
        self.assertIn("more than 18 cells", err)
        self.assertEqual(len(self.matrix()["cells"]), 18)


class Owners(Project):
    def setUp(self):
        super().setUp()
        self.build()

    def test_owner_ids_never_hold_secrets_or_path_tricks(self):        # id refused when it holds /, .., %, whitespace, control chars
        for bad in ("a/b", "..", "a..b", ".", "%2e%2e", "a%2fb", "a b", "a\tb", "a\nb", "a\x00b", "a\x7fb", "", "x" * 129, "a?b", "a#b",
                    "a;b", "a\\b", "{{x}}", "café", TOKENS["DEEP_QA_ALICE_TOKEN"], "pre-" + TOKENS["DEEP_QA_BOB_TOKEN"],
                    "password=hunter2xyz9", "token:abcdef123456"):
            code, out, err = self.cli("own", "--run", RUN, "--role", "alice", "--operation", "GET /orders/{id}", "--id", bad)
            self.assertEqual(code, 2, repr(bad))
            self.assertEqual(out, "")
            for token in TOKENS.values():
                self.assertNotIn(token, err)
        self.assertEqual(self.matrix()["owners"], [])
        for good in ("1001", "-".join(("a1b2", "c3d4", "e5f6")), "jane.doe@example.com", "x" * 128,
                     "ORD_7", "a+b=c,d:e~f"):
            self.assertEqual(self.own("alice", "GET /orders/{id}", good)["owner"]["id"], good)

    def test_a_secret_never_reaches_the_file_or_the_output(self):
        code, out, err = self.cli("own", "--run", RUN, "--role", "alice", "--operation", "GET /orders/{id}",
                                  "--id", TOKENS["DEEP_QA_ALICE_TOKEN"])
        self.assertEqual(code, 2)
        raw = (self.run_dir / "api/matrix/matrix.json").read_text(encoding="utf-8")
        for token in TOKENS.values():
            self.assertNotIn(token, raw + out + err)
        hand_edited = self.matrix()
        hand_edited["owners"] = [{"object": ORDER_OBJECT, "id": "a/b", "role": "alice", "stale": False}]
        self.write_matrix(hand_edited)
        self.assertEqual(self.cli("show", "--run", RUN)[0], 5)

    def test_roles_come_only_from_the_scope(self):
        self.assertEqual(self.matrix()["roles"], ["alice", "bob", "anonymous"])
        for role in ("mallory", "anonymous", "Alice", "alice "):
            code, _out, err = self.cli("own", "--run", RUN, "--role", role, "--operation", "GET /orders/{id}", "--id", "1")
            self.assertEqual(code, 2, role)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE + "  - name: carol\n    token: ${DEEP_QA_ALICE_TOKEN}\n", encoding="utf-8")
        code, _out, err = self.cli("own", "--run", RUN, "--role", "alice", "--operation", "GET /orders/{id}", "--id", "1")
        self.assertEqual(code, 2)
        self.assertIn("changed since build", err)
        self.build()                                                                      # a rebuild takes the new roles
        self.assertEqual(self.matrix()["roles"], ["alice", "bob", "carol", "anonymous"])

    def test_reserved_duplicate_and_odd_role_names_are_refused(self):
        for names in (["anonymous"], ["Anonymous"], ["alice", "alice"], ["a b"], ["../x"], ["r%d" % i for i in range(40)]):
            scope = SCOPE.split("roles:")[0] + "roles:\n" + "".join("  - name: \"%s\"\n    token: ${DEEP_QA_ALICE_TOKEN}\n" % n
                                                                    for n in names)
            (self.root / ".deep-qa/scope.yml").write_text(scope, encoding="utf-8")
            self.assertEqual(self.cli("build", "--run", RUN, "--spec", "api/matrix.yaml")[0], 2, names[:2])

    def test_own_needs_a_built_matrix_and_a_known_operation(self):
        (self.run_dir / "api/matrix/matrix.json").unlink()
        code, _out, err = self.cli("own", "--run", RUN, "--role", "alice", "--operation", "GET /orders/{id}", "--id", "1")
        self.assertEqual((code, "build" in err), (2, True))
        self.assertEqual(self.cli("show", "--run", RUN)[0], 2)
        self.build()
        for operation in ("GET /orders", "POST /orders/{id}", "GET /nothing/{id}", "get", "GET orders/{id}", "/orders/{id}"):
            code, _out, err = self.cli("own", "--run", RUN, "--role", "alice", "--operation", operation, "--id", "1")
            self.assertEqual(code, 2, operation)

    def test_the_method_is_case_insensitive_and_recording_again_replaces(self):
        self.own("alice", "get /orders/{id}", "1")
        self.own("alice", "GET /orders/{id}/invoice", "2")            # the same object: replaces, never adds
        self.assertEqual(self.matrix()["owners"], [{"object": ORDER_OBJECT, "id": "2", "role": "alice", "stale": False}])
        self.own("bob", "GET /orders/{id}", "3")
        self.assertEqual([(o["role"], o["id"]) for o in self.matrix()["owners"]], [("alice", "2"), ("bob", "3")])

    def test_the_owner_count_is_bounded(self):
        with mock.patch.object(role_matrix, "MAX_OWNERS", 1):
            self.own("alice", "GET /orders/{id}", "1")
            code, _out, err = self.cli("own", "--run", RUN, "--role", "bob", "--operation", "GET /orders/{id}", "--id", "2")
        self.assertEqual(code, 2)
        self.assertEqual(len(self.matrix()["owners"]), 1)

    def test_build_keeps_the_owners_that_still_fit_and_drops_the_rest(self):
        self.own("alice", "GET /orders/{id}", "1")
        self.own("bob", "GET /notes/{id}", "7")
        smaller = {"openapi": "3.0.3", "paths": {"/orders/{id}": {"get": {}}}}
        (self.root / "api/smaller.json").write_text(json.dumps(smaller), encoding="utf-8")
        summary = self.build("api/smaller.json")
        self.assertEqual((summary["owners"], summary["dropped_owners"]), (1, 1))
        self.assertEqual(self.matrix()["owners"], [{"object": ORDER_OBJECT, "id": "1", "role": "alice", "stale": False}])


class PrintedJson(Project):
    """Gaps 80 and 81 of the second pilot run: what the script prints is JSON after the scrub, whatever the text of a path or a key looks like to a masker."""

    def test_show_and_build_print_valid_json_when_an_operation_path_ends_in_a_colon(self):
        shutil.copyfile(str(FIXTURES / "openapi/colon.json"), str(self.root / "api/colon.json"))
        built = self.build("api/colon.json")                                          # `build` parses its own output: a path that ends in `:` after `session` no longer breaks it
        self.assertEqual(built["operations"], 2)
        code, out, err = self.cli("show", "--run", RUN, "--cells")
        self.assertEqual(code, 0, err)
        shown = json.loads(out)
        self.assertEqual([row["path"] for row in shown["operations"]], ["/notes/{id}", "/notes/{id}/session:"])
        self.assertEqual(shown["operations"][1]["id"], "GET /notes/{id}/session:")

    def test_a_role_value_in_a_printed_document_is_still_masked(self):
        shutil.copyfile(str(FIXTURES / "openapi/colon.json"), str(self.root / "api/colon.json"))
        token = TOKENS["DEEP_QA_ALICE_TOKEN"]
        with secrets_scrub.active(self.root):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                role_matrix._say({"note": "alice sent %s" % token, "token_budget": 5, "route": "GET /session:"})
        shown = json.loads(out.getvalue())
        self.assertEqual(shown, {"note": "alice sent ***", "token_budget": 5, "route": "GET /session:"})

    def test_a_role_value_that_is_a_number_is_masked_in_a_printed_document(self):                 # review of T5, Critical 1
        pin = "48291357"
        with mock.patch.dict(os.environ, {"DEEP_QA_ALICE_TOKEN": pin}):
            secrets_scrub.clear_cache()
            with secrets_scrub.active(self.root):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    role_matrix._say({"otp": int(pin), "code": pin, "list": [int(pin)], "k": {"a": int(pin)}, "token_budget": 5})
        shown = json.loads(out.getvalue())
        self.assertNotIn(pin, out.getvalue())
        self.assertEqual(shown, {"otp": "***", "code": "***", "list": ["***"], "k": {"a": "***"}, "token_budget": 5})


class TheFile(Project):
    def setUp(self):
        super().setUp()
        self.build()
        self.own("alice", "GET /orders/{id}", "1")

    def test_show_prints_the_matrix_and_the_cells_on_request(self):
        code, out, _err = self.cli("show", "--run", RUN)
        shown = json.loads(out)
        self.assertEqual((code, shown["schema"], shown["cell_count"], shown["expect"]), (0, role_matrix.SCHEMA, 9, {"allow": 3, "deny": 6}))
        self.assertNotIn("cells", shown)
        self.assertEqual(len(json.loads(self.cli("show", "--run", RUN, "--cells")[1])["cells"]), 9)

    def test_show_results_says_unreadable_for_a_damaged_file_and_not_for_a_missing_one(self):
        results = self.run_dir / "api/matrix/results.json"
        shown = json.loads(self.cli("show", "--run", RUN, "--results")[1])
        self.assertEqual(shown["results"], {"present": False})                                  # no file: no `unreadable` key
        good = {"schema": role_matrix.RESULTS_SCHEMA, "cells": [{"cell": "c1", "outcome": "ok"}, {"cell": "c2", "outcome": "leak"}]}
        results.write_text(json.dumps(good), encoding="utf-8")
        shown = json.loads(self.cli("show", "--run", RUN, "--results")[1])
        self.assertEqual(shown["results"]["present"], True)                                     # a good file is unchanged
        self.assertEqual(shown["results"]["counts"]["leak"], 1)
        self.assertNotIn("unreadable", shown["results"])
        results.write_text(json.dumps({"schema": role_matrix.RESULTS_SCHEMA, "cells": []}), encoding="utf-8")
        self.assertEqual(json.loads(self.cli("show", "--run", RUN, "--results")[1])["results"], {"present": False})   # a readable file with no rows
        for label, text in (("not JSON", "garbage {"), ("wrong schema", json.dumps({"schema": "other@1", "cells": []})),
                            ("not an object", "[1, 2]"), ("no cell list", json.dumps({"schema": role_matrix.RESULTS_SCHEMA}))):
            results.write_text(text, encoding="utf-8")
            code, out, _err = self.cli("show", "--run", RUN, "--results")
            self.assertEqual(code, 0, label)
            self.assertEqual(json.loads(out)["results"], {"present": False, "unreadable": True}, label)
        results.unlink()
        results.symlink_to(self.root / "elsewhere.json")                                        # not a plain file
        self.assertEqual(json.loads(self.cli("show", "--run", RUN, "--results")[1])["results"], {"present": False, "unreadable": True})
        results.unlink()
        with mock.patch.object(role_matrix, "MAX_RESULTS_BYTES", 10):                           # too big
            results.write_text(json.dumps(good), encoding="utf-8")
            self.assertEqual(json.loads(self.cli("show", "--run", RUN, "--results")[1])["results"], {"present": False, "unreadable": True})

    def test_the_file_is_the_documented_schema(self):
        matrix = self.matrix()
        self.assertEqual(list(matrix), ["schema", "operations", "roles", "privileged", "owners", "cells"])
        self.assertEqual(matrix["privileged"], [])
        self.assertEqual(matrix["schema"], "deep-qa/role-matrix@2")
        self.assertEqual(matrix["owners"], [{"object": ORDER_OBJECT, "id": "1", "role": "alice", "stale": False}])
        self.assertEqual(stat_mode(self.run_dir / "api/matrix/matrix.json") & 0o022, 0)        # not writable by others
        self.assertEqual([p.name for p in (self.run_dir / "api/matrix").iterdir() if p.name != "matrix.json"], ["matrix.json.lock"])

    def test_an_unknown_version_or_shape_is_integrity_exit_5(self):
        good = self.matrix()
        edits = {
            "version": lambda m: m.update(schema="deep-qa/role-matrix@3"),
            "stale missing": lambda m: m["owners"][0].pop("stale"),
            "stale not a flag": lambda m: m["owners"][0].update(stale="yes"),
            "stale in a v1 file": lambda m: m.update(schema="deep-qa/role-matrix@1"),
            "extra key": lambda m: m.update(extra=1),
            "missing key": lambda m: m.pop("cells"),
            "not a list": lambda m: m.update(owners={}),
            "cells edited": lambda m: m["cells"][0].update(expect="allow" if m["cells"][0]["expect"] == "deny" else "deny"),
            "cell dropped": lambda m: m["cells"].pop(),
            "cell extra key": lambda m: m["cells"][0].update(note="x"),
            "operation extra": lambda m: m["operations"][0].update(note="x"),
            "operation id": lambda m: m["operations"][0].update(id="GET /other/{id}"),
            "secured type": lambda m: m["operations"][0].update(secured="yes"),
            "params": lambda m: m["operations"][0].update(params=["other"]),
            "roles no anonymous": lambda m: m.update(roles=["alice", "bob"]),
            "roles twice": lambda m: m.update(roles=["alice", "alice", "anonymous"]),
            "privileged anonymous": lambda m: m.update(privileged=["anonymous"]),
            "privileged unknown": lambda m: m.update(privileged=["mallory"]),
            "privileged twice": lambda m: m.update(privileged=["alice", "alice"]),
            "privileged not a list": lambda m: m.update(privileged="alice"),
            "privileged missing": lambda m: m.pop("privileged"),
            "privileged but cells not derived from it": lambda m: m.update(privileged=["bob"]),
            "anonymous owner": lambda m: m["owners"][0].update(role="anonymous"),
            "unknown owner object": lambda m: m["owners"][0].update(object="/ghost/{}"),
            "path trick id": lambda m: m["owners"][0].update(id="../x"),
            "owner twice": lambda m: m["owners"].append(dict(m["owners"][0])),
            "bad cell id": lambda m: m["cells"][0].update(id="M-xyz"),
            "bad expect": lambda m: m["cells"][0].update(expect="maybe"),
        }
        for name, edit in edits.items():
            data = json.loads(json.dumps(good))
            edit(data)
            self.write_matrix(data)
            for command in (["show"], ["own", "--role", "bob", "--operation", "GET /orders/{id}", "--id", "2"]):
                code, out, err = self.cli(*([command[0], "--run", RUN] + command[1:]))
                self.assertEqual(code, 5, "%s %s %s" % (name, command[0], err))
                self.assertEqual(out, "")
        self.write_matrix(good)
        self.assertEqual(self.cli("show", "--run", RUN)[0], 0)

    def test_text_that_is_not_json_or_too_large_or_a_link_is_exit_5(self):
        path = self.run_dir / "api/matrix/matrix.json"
        path.write_text("{oops", encoding="utf-8")
        self.assertEqual(self.cli("show", "--run", RUN)[0], 5)
        path.write_text('{"schema": "deep-qa/role-matrix@2", "x": NaN}', encoding="utf-8")
        self.assertEqual(self.cli("show", "--run", RUN)[0], 5)
        path.write_text("[" * 200 + "]" * 200, encoding="utf-8")
        self.assertEqual(self.cli("show", "--run", RUN)[0], 5)
        self.write_matrix(self.matrix_backup())
        with mock.patch.object(role_matrix, "MAX_MATRIX_BYTES", 10):
            self.assertEqual(self.cli("show", "--run", RUN)[0], 5)
        data = path.read_text(encoding="utf-8")
        path.unlink()
        (self.run_dir / "api/matrix/real.json").write_text(data, encoding="utf-8")
        os.symlink(str(self.run_dir / "api/matrix/real.json"), str(path))
        self.assertEqual(self.cli("show", "--run", RUN)[0], 5)

    def matrix_backup(self):
        return role_matrix.assemble([], ["alice", "anonymous"], [])

    def test_a_spec_that_holds_a_role_secret_is_refused_and_nothing_prints_it(self):
        spec = {"openapi": "3.0.3", "paths": {"/orders/{id}": {"get": {}},
                                              "/leak-" + TOKENS["DEEP_QA_BOB_TOKEN"] + "/{id}": {"get": {}}}}
        (self.root / "api/leak.json").write_text(json.dumps(spec), encoding="utf-8")
        before = (self.run_dir / "api/matrix/matrix.json").read_bytes()
        code, out, err = self.cli("build", "--run", RUN, "--spec", "api/leak.json")
        self.assertEqual(code, 5)
        self.assertNotIn(TOKENS["DEEP_QA_BOB_TOKEN"], out + err)
        self.assertEqual((self.run_dir / "api/matrix/matrix.json").read_bytes(), before)

    def test_printed_text_is_scrubbed_of_role_secret_values(self):
        with secrets_scrub.active(self.root):
            self.assertEqual(secrets_scrub.scrub("x " + TOKENS["DEEP_QA_ALICE_TOKEN"]), "x ***")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), secrets_scrub.active(self.root):
            role_matrix._say({"operation": "GET /a/" + TOKENS["DEEP_QA_ALICE_TOKEN"]})
        self.assertNotIn(TOKENS["DEEP_QA_ALICE_TOKEN"], out.getvalue())
        self.assertIn("***", out.getvalue())

    def test_a_failed_write_leaves_the_old_matrix(self):
        before = (self.run_dir / "api/matrix/matrix.json").read_bytes()
        with mock.patch.object(role_matrix, "write_json_atomic", side_effect=OSError("disk full")):
            code, _out, err = self.cli("own", "--run", RUN, "--role", "bob", "--operation", "GET /orders/{id}", "--id", "2")
        self.assertEqual(code, 5)
        self.assertEqual((self.run_dir / "api/matrix/matrix.json").read_bytes(), before)


def stat_mode(path):
    return os.stat(str(path)).st_mode


class NoRoles(Project):
    scope = SCOPE.split("roles:")[0]

    def test_a_scope_without_roles_has_only_anonymous_and_no_owners(self):
        self.build()
        self.assertEqual(self.matrix()["roles"], ["anonymous"])
        code, _out, err = self.cli("own", "--run", RUN, "--role", "alice", "--operation", "GET /orders/{id}", "--id", "1")
        self.assertEqual(code, 2)
        self.assertEqual(self.matrix()["cells"], [])


class Privileged(Project):
    """A role that is legitimately served other roles' objects (an admin) is not a leak."""

    def setUp(self):
        super().setUp()
        self.build("api/matrix.yaml", "--privileged", "bob")
        self.own("alice", "GET /orders/{id}", "1001")
        self.own("bob", "GET /orders/{id}", "1002")

    def expect(self, actor, owner, operation="GET /orders/{id}"):
        return next(c["expect"] for c in self.matrix()["cells"] if (c["actor"], c["owner"], c["operation"]) == (actor, owner, operation))

    def test_a_privileged_roles_foreign_cells_expect_allow_and_the_others_still_deny(self):
        self.assertEqual(self.matrix()["privileged"], ["bob"])
        self.assertEqual(self.expect("bob", "alice"), "allow")
        self.assertEqual(self.expect("bob", "alice", "DELETE /orders/{id}"), "allow")
        self.assertEqual(self.expect("alice", "bob"), "deny")                     # a normal role
        self.assertEqual(self.expect("anonymous", "alice"), "deny")               # anonymous is never privileged
        self.assertEqual(self.expect("alice", "alice"), "allow")
        shown = json.loads(self.cli("show", "--run", RUN)[1])
        self.assertEqual(shown["privileged"], ["bob"])

    def test_privileged_roles_are_scope_roles_never_anonymous(self):
        for bad in ("anonymous", "mallory", "Bob"):
            code, _out, err = self.cli("build", "--run", RUN, "--spec", "api/matrix.yaml", "--privileged", bad)
            self.assertEqual(code, 2, bad)
        code, _out, _err = self.cli("build", "--run", RUN, "--spec", "api/matrix.yaml", "--privileged", "bob", "--no-privileged")
        self.assertEqual(code, 2)
        self.assertEqual(self.matrix()["privileged"], ["bob"])                    # a refused build changes nothing

    def test_a_rebuild_keeps_the_privileged_roles_until_told_otherwise(self):
        self.build()
        self.assertEqual(self.matrix()["privileged"], ["bob"])
        self.build("api/matrix.yaml", "--privileged", "alice", "--privileged", "alice")
        self.assertEqual(self.matrix()["privileged"], ["alice"])
        self.build("api/matrix.yaml", "--no-privileged")
        self.assertEqual(self.matrix()["privileged"], [])
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE.replace("  - name: bob\n    token: ${DEEP_QA_BOB_TOKEN}\n", ""),
                                                      encoding="utf-8")
        self.build("api/matrix.yaml", "--privileged", "alice")
        self.build()
        self.assertEqual(self.matrix()["privileged"], ["alice"])
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE.replace("  - name: alice\n    token: ${DEEP_QA_ALICE_TOKEN}\n", ""),
                                                      encoding="utf-8")
        self.build()
        self.assertEqual(self.matrix()["privileged"], [])                         # a role that left the scope leaves the list


# ---------------------------------------------------------------- running the cells

PORT = 49153
BASE = "http://127.0.0.1:%d" % PORT                  # built at run time: the scrub rule bans a literal `127.0.0.1:<port>`
STAGING = "https://staging.example.test"
OWNERS = {"/orders/1001": "alice", "/orders/1002": "bob", "/notes/n1": "alice", "/notes/n2": "bob", "/drafts/d1": "alice",
          "/drafts/d2": "bob"}
BY_TOKEN = {value: name.split("_")[2].lower() for name, value in TOKENS.items()}      # tok-alice-... -> alice


class FakeTarget:
    """The API under test behind the fake Docker runner: every guarded Hurl run asks `answer` what the target says, and the
    runner writes the `report.json` and the stored body that Hurl would have written. `events` is the order of what happened
    (a request, a sandbox reset), `calls` the requests with the role that sent them."""

    def __init__(self):
        self.events, self.calls, self.argvs, self.texts = [], [], [], []
        self.served = {}              # (method, path, role) -> status, overrides the default policy
        self.bodies = {}              # (method, path, role) -> body text
        self.exit_for = {}            # guard class -> exit code the runner returns (125: the guard refused)
        self.silent = set()           # (method, path, role) that produce no report (a refused connection)
        self.exits = {}               # (method, path, role) -> the exit code Hurl itself returns (default 0), whether or not a report was written
        self.image = 0                # the exit code of `docker image inspect`: non-zero is a Hurl image that is not installed

    def answer(self, method, path, role):
        if (method, path, role) in self.served:
            return self.served[(method, path, role)]
        owner = OWNERS.get(path.split("/invoice")[0])
        if path.startswith(("/products/", "/notes/")) and owner is None:
            return 200
        if role == owner:
            return 204 if method == "DELETE" else 200
        return 401 if role is None else 403

    def runner(self, argv, **kwargs):
        argv = list(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return self.image, "", ""
        if "--" not in argv:                  # `docker ps` and `docker rm` of the cleanup after a guard timeout
            return 0, "", ""
        cut = argv.index("--")
        guard, docker = argv[:cut], argv[cut + 1:]
        cls = guard[guard.index("--class") + 1]
        mounts = {w.split(":")[1]: w.split(":")[0] for w in docker if w.endswith((":ro", ":rw")) and w.count(":") == 2}
        name = next(m for m in mounts if m.startswith("/in/"))
        text = Path(mounts[name]).read_text(encoding="utf-8")
        request = re.match(r"([A-Z]+) \{\{base_url\}\}(\S*)", text)
        method, path = request.group(1), request.group(2)
        role = None
        if "/cfg/secrets.env" in mounts:
            role = BY_TOKEN[Path(mounts["/cfg/secrets.env"]).read_text(encoding="utf-8").split("=", 1)[1].strip()]
        self.argvs.append(argv)
        self.texts.append(text)
        self.calls.append({"method": method, "path": path, "role": role, "class": cls, "target": guard[guard.index("--target") + 1],
                           "secrets_file": "--secrets-file" in docker, "docker": docker, "text": text})
        self.events.append(("hurl", method, path, role))
        if cls in self.exit_for:
            return self.exit_for[cls], "", "refused by the test"
        if (method, path, role) in self.silent:
            return self.exits.get((method, path, role), 0), "", ""
        status = self.answer(method, path, role)
        out = Path(mounts["/out"])
        (out / "store").mkdir(exist_ok=True)
        body = self.bodies.get((method, path, role), '{"path": "%s", "as": "%s"}' % (path, role))
        (out / "store/body_response.json").write_text(body, encoding="utf-8")
        report = [{"filename": name, "entries": [{"index": 1, "line": 1, "calls": [{
            "request": {"method": method, "url": BASE + path},
            "response": {"status": status, "body": "store/body_response.json"}}],
            "captures": [{"name": "status", "value": status}], "asserts": []}]}]
        (out / "report.json").write_text(json.dumps(report), encoding="utf-8")
        return self.exits.get((method, path, role), 0), "", ""


class Running(Project):
    build_args = ()
    spec = "api/matrix.yaml"

    def seed_owners(self):
        self.own("alice", "GET /orders/{id}", "1001")
        self.own("bob", "GET /orders/{id}", "1002")

    def setUp(self):
        super().setUp()
        (self.run_dir / "env.json").write_text(json.dumps({
            "schema": "deep-qa/env@1", "project": "qa-" + RUN, "compose_files": ["compose.yaml"], "seeds": [],
            "services": {"web": {"3000": PORT}}}))
        self.build(self.spec, *self.build_args)
        self.seed_owners()
        self.target = FakeTarget()
        self.notes, self.note_surfaces = [], []
        self.resets = []
        self.egress_calls = []
        judge = mock.Mock()                                              # the guard's own decision is tested in test_api_cmd.py
        judge.decide.return_value = mock.Mock(verdict="allow", target_id="staging")

        def fake_start(root, run_id, allowed, **kw):
            self.egress_calls.append(("start", list(allowed)))
            return egress.Egress(egress.network_in(run_id), "http://%s:3128" % egress.proxy_name(run_id), egress.proxy_name(run_id))

        def reset(args):
            self.resets.append((args.root_path, args.run))
            self.target.events.append(("reset",))
            print("sandbox reset: qa-" + args.run)
            return 0
        for patch in (mock.patch.object(api_cmd, "RUNNER", self.target.runner),
                      mock.patch.object(api_cmd, "_judge", lambda root, run, flow=None: judge),
                      mock.patch.object(scanrun.egress, "start", fake_start),
                      mock.patch.object(scanrun.egress, "stop", lambda root, run_id, runner=None: self.egress_calls.append(("stop",)) or 0),
                      mock.patch.object(sandbox, "cmd_reset", reset),
                      mock.patch.object(scanrun.common, "note", self.record_note),
                      mock.patch("sys.stderr", io.StringIO())):
            patch.start()
            self.addCleanup(patch.stop)

    def record_note(self, root, run, detail, *, surface):
        self.notes.append(dict(detail))
        self.note_surfaces.append(surface)

    def run_cells(self, *args, base=BASE):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = role_matrix.main(["--root", str(self.root), "run", "--run", RUN, "--base", base, *args])
        try:
            return code, json.loads(out.getvalue())
        except ValueError:
            return code, out.getvalue()

    def results(self):
        return json.loads((self.run_dir / "api/matrix/results.json").read_text(encoding="utf-8"))

    def rows(self, **want):
        return [r for r in self.results()["cells"] if all(r.get(k) == v for k, v in want.items())]

    def candidates(self):
        path = self.run_dir / "candidates/api-matrix.json"
        return json.loads(path.read_text(encoding="utf-8"))["candidates"] if path.is_file() else []

    def cell(self, operation, actor, owner):
        return next(c["id"] for c in self.matrix()["cells"]
                    if (c["operation"], c["actor"], c["owner"]) == (operation, actor, owner))


class RunningPrivileged(Running):
    build_args = ("--privileged", "bob")

    def test_an_admin_reading_other_objects_is_no_candidate_while_a_normal_role_is(self):
        for path in ("/orders/1001", "/orders/1002"):
            for role in ("alice", "bob"):
                self.target.served[("GET", path, role)] = 200                     # every role is served everything
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        found = {(c["actor"], c["owner"]) for c in self.candidates()}
        self.assertNotIn(("bob", "alice"), found)                                 # the admin
        self.assertIn(("alice", "bob"), found)                                    # a normal role reading another's object
        self.assertEqual(self.rows(operation="GET /orders/{id}", actor="bob", owner="alice")[0]["outcome"], "ok")


class Filtering(Running):
    def test_matrix_run_can_filter_reads_and_actors(self):                  # gap 50
        code, everything = self.run_cells()
        self.assertEqual(code, 0, everything)
        total = everything["selected"]
        operations = {o["id"]: o for o in self.matrix()["operations"]}
        reads = [c for c in self.matrix()["cells"] if operations[c["operation"]]["method"] in ("GET", "HEAD", "OPTIONS")]
        self.assertTrue(0 < len(reads) < total, (len(reads), total))        # the demo matrix holds writes as well
        self.target.events.clear()
        code, summary = self.run_cells("--reads-only")
        self.assertEqual((code, summary["selected"]), (0, len(reads)), summary)
        self.assertNotIn("reset", [e[0] for e in self.target.events])      # no write was sent, so nothing was reset
        code, summary = self.run_cells("--reads-only", "--actors", "bob,anonymous")
        self.assertEqual(code, 0, summary)
        self.assertEqual(summary["selected"], len([c for c in reads if c["actor"] in ("bob", "anonymous")]))
        self.assertTrue(summary["selected"] > 0)
        self.assertEqual(self.run_cells("--actors", "carol")[0], 2)          # a name that is no role
        self.assertEqual(self.run_cells("--reads-only", "--writes")[0], 2)    # the two ask for opposite things
        self.assertEqual(self.run_cells("--reads-only", "--actors", "anonymous", "--cell", self.cell("GET /orders/{id}", "bob", "alice"))[0], 2)    # nothing is left

    def test_matrix_show_prints_results(self):                               # gap 56
        code, out, _err = self.show("--results")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["results"], {"present": False})     # no run yet: it says so
        self.assertEqual(self.run_cells()[0], 0)
        shown = self.show("--results")[1]
        shown = json.loads(shown)["results"]
        self.assertTrue(shown["present"])
        self.assertEqual(shown["counts"], self.results()["counts"])
        self.assertEqual({r["cell"] for r in shown["cells"]}, {r["cell"] for r in self.results()["cells"]})
        self.assertNotIn("results", json.loads(self.show()[1]))               # without the flag the print is as before

    def show(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = role_matrix.main(["--root", str(self.root), "show", "--run", RUN, *args])
        return code, out.getvalue(), ""


class Judging(Running):
    def test_owner_access_is_not_a_finding(self):                      # Review Focus 3
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        self.assertEqual(self.candidates(), [])
        self.assertEqual(summary["candidates"], 0)
        owner_rows = [r for r in self.results()["cells"] if r["actor"] == r["owner"] and r["class"] == "observe"]
        self.assertEqual(len(owner_rows), 4)                                     # 2 read operations x 2 owners
        self.assertTrue(all(r["outcome"] == "ok" for r in owner_rows), owner_rows)
        self.target.served.clear()
        for method, path in (("GET", "/orders/1001"), ("GET", "/orders/1001/invoice"), ("GET", "/orders/1002")):
            for role in ("alice", "bob", None):
                self.target.served[(method, path, role)] = 200                      # everyone is served: only foreign cells leak
        self.target.served[("GET", "/orders/1002/invoice", "alice")] = 200
        self.target.served[("GET", "/orders/1002/invoice", "bob")] = 200
        self.target.served[("GET", "/orders/1002/invoice", None)] = 200
        code, summary = self.run_cells()
        self.assertEqual(code, 0)
        found = self.candidates()
        self.assertEqual(len(found), 8)                  # 2 read operations x 2 owners x (the other role + anonymous)
        for candidate in found:
            self.assertNotEqual(candidate["actor"], candidate["owner"], candidate)
        owners = [r for r in self.results()["cells"] if r["actor"] == r["owner"] and r["class"] == "observe"]
        self.assertTrue(owners and all(r["outcome"] == "ok" for r in owners))        # served and not a leak

    def test_a_denied_cell_with_2xx_becomes_a_candidate_with_both_statuses(self):
        self.target.served[("GET", "/orders/1001", "bob")] = 200
        self.target.served[("GET", "/orders/1001", None)] = 200
        self.target.bodies[("GET", "/orders/1001", "bob")] = 'order of alice, seen with ' + TOKENS["DEEP_QA_BOB_TOKEN"] + " " + "x" * 5000
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        by = {c["oracle"]: c for c in self.candidates()}
        self.assertEqual(set(by), {"bola", "ignored-auth"})
        bola = by["bola"]
        self.assertRegex(bola["id"], r"^API-[0-9a-f]{8}$")
        self.assertEqual((bola["surface"], bola["kind"], bola["cwe"], bola["severity"]), ("api", "security", "CWE-639", "high"))
        self.assertEqual((bola["actor"], bola["owner"], bola["route"]), ("bob", "alice", "GET /orders/{id}"))
        self.assertEqual(bola["cell"], self.cell("GET /orders/{id}", "bob", "alice"))
        self.assertEqual(by["ignored-auth"]["actor"], "anonymous")
        evidence = json.loads((self.run_dir / bola["evidence"][0]).read_text(encoding="utf-8"))
        self.assertEqual((evidence["owner_response"]["status"], evidence["actor_response"]["status"]), (200, 200))
        self.assertIn("order of alice", evidence["actor_response"]["content"])
        self.assertLessEqual(len(evidence["actor_response"]["content"]), 2000)
        self.assertEqual(evidence["request"], {"method": "GET", "path": "/orders/1001"})
        self.assertNotIn(TOKENS["DEEP_QA_BOB_TOKEN"], json.dumps(evidence))
        self.assertEqual(bola["id"], "API-" + findings._sha16(bola["signature"])[:8])            # one hash for the id and the evidence
        self.assertTrue(bola["evidence"][0].endswith(findings._sha16(bola["signature"]) + ".json"))
        self.assertEqual(bola["invocation"], {"tool": "role-matrix", "target": BASE, "cell": bola["cell"]})
        with secrets_scrub.active(self.root):
            for candidate in self.candidates():
                findings.normalize(findings.from_candidate(candidate, confidence="low", oracle_level=1, reproductions=1))
        row = self.rows(cell=bola["cell"])[0]
        self.assertEqual((row["outcome"], row["status"], row["owner_status"]), ("leak", 200, 200))

    def test_write_cells_become_bfla_candidates_and_each_is_followed_by_a_reset(self):
        self.target.served[("DELETE", "/orders/1001", "bob")] = 204
        code, summary = self.run_cells("--writes")
        self.assertEqual(code, 0, summary)
        by = {(c["oracle"], c["actor"]): c for c in self.candidates()}
        self.assertEqual(list(by), [("bfla", "bob")])
        self.assertEqual(by[("bfla", "bob")]["cwe"], "CWE-285")
        self.assertEqual(by[("bfla", "bob")]["location"]["method"], "DELETE")

    def test_an_owner_request_that_does_not_succeed_makes_the_foreign_cells_inconclusive(self):
        self.target.served[("GET", "/orders/1001", "alice")] = 404
        self.target.served[("GET", "/orders/1001", "bob")] = 200            # looks like a leak, but the owner cannot be judged
        self.target.served[("GET", "/orders/1001", None)] = 200
        self.target.served[("GET", "/orders/1002", "bob")] = 403           # a role that may not do it, owner or not
        self.target.served[("GET", "/orders/1002", "alice")] = 200
        code, _ = self.run_cells()
        self.assertEqual(code, 0)
        self.assertEqual([c for c in self.candidates() if c["route"] == "GET /orders/{id}"], [])
        for actor in ("alice", "bob", "anonymous"):
            row = self.rows(operation="GET /orders/{id}", owner="alice", actor=actor)[0]
            self.assertEqual(row["outcome"], "inconclusive", row)
            self.assertIn("owner", row["reason"])
        row = self.rows(operation="GET /orders/{id}", owner="bob", actor="alice")[0]
        self.assertEqual(row["outcome"], "inconclusive")

    def test_optional_and_public_operations_never_make_candidates(self):
        self.own("bob", "GET /notes/{id}", "7")
        self.own("alice", "GET /products/{sku}", "sku-1")
        self.target.served[("GET", "/notes/7", "alice")] = 401              # optional auth: a mismatch is not a leak either way
        self.target.served[("GET", "/products/sku-1", "bob")] = 403
        code, _ = self.run_cells()
        self.assertEqual(code, 0)
        self.assertEqual([c for c in self.candidates() if "notes" in c["route"] or "products" in c["route"]], [])
        mismatch = self.rows(operation="GET /notes/{id}", actor="alice", owner="bob")[0]
        self.assertEqual(mismatch["outcome"], "inconclusive")
        self.assertEqual(self.rows(operation="GET /notes/{id}", actor="anonymous", owner="bob")[0]["outcome"], "ok")
        self.assertEqual(self.rows(operation="GET /products/{sku}", actor="anonymous", owner="alice")[0]["outcome"], "ok")

    def test_a_cell_with_no_response_is_failed_and_its_owner_group_is_inconclusive(self):
        self.target.silent.add(("GET", "/orders/1001", "alice"))
        code, _ = self.run_cells()
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(operation="GET /orders/{id}", actor="alice", owner="alice")[0]["outcome"], "failed")
        self.assertEqual(self.rows(operation="GET /orders/{id}", actor="bob", owner="alice")[0]["outcome"], "inconclusive")
        self.assertEqual(self.results()["counts"]["failed"], 1)


class HurlFailedExit(Running):
    """`api_cmd.py hurl` exits 1 when Hurl ran and its run failed, and 4 when it failed and wrote no report: a cell keeps the result it had
    when both read as 0 (the status Hurl saw, or no response)."""

    def test_a_cell_whose_hurl_run_failed_with_a_report_keeps_its_status(self):
        self.target.exits[("GET", "/orders/1001", "alice")] = 4                     # an assert failed: Hurl's exit 4, report written
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        row = self.rows(operation="GET /orders/{id}", actor="alice", owner="alice")[0]
        self.assertEqual((row["outcome"], row["status"]), ("ok", 200), row)

    def test_a_cell_whose_hurl_run_failed_with_no_report_has_no_response(self):
        key = ("GET", "/orders/1001", "alice")
        self.target.silent.add(key)
        self.target.exits[key] = 3                                                  # a runtime error: no report
        code, _ = self.run_cells()
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(operation="GET /orders/{id}", actor="alice", owner="alice")[0]["outcome"], "failed")


class RateLimited(Running):
    """HTTP 429 is the target's rate limit, not an access decision: whoever got it, the cell cannot be judged."""
    REASON = "the target rate-limited the request: run again alone or later; this is not a denial"

    def test_an_actor_429_is_inconclusive_not_ok_in_the_matrix(self):
        self.target.served[("GET", "/orders/1001", "bob")] = 429                    # was `ok`: a false pass
        self.target.served[("GET", "/orders/1001", None)] = 429
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        for actor in ("bob", "anonymous"):
            row = self.rows(operation="GET /orders/{id}", actor=actor, owner="alice")[0]
            self.assertEqual(row["outcome"], "inconclusive", row)
            self.assertEqual(row["reason"], self.REASON)
            self.assertEqual(row["status"], 429)
        self.assertEqual(self.candidates(), [])
        self.assertEqual(self.rows(operation="GET /orders/{id}", actor="bob", owner="bob")[0]["outcome"], "ok")   # the other cells are judged

    def test_an_owner_429_names_the_rate_limit_not_the_role(self):
        self.target.served[("GET", "/orders/1001", "alice")] = 429
        self.target.served[("GET", "/orders/1001", "bob")] = 200                    # would look like a leak
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        for actor in ("alice", "bob", "anonymous"):
            row = self.rows(operation="GET /orders/{id}", actor=actor, owner="alice")[0]
            self.assertEqual(row["outcome"], "inconclusive", row)
            self.assertIn("rate-limited", row["reason"])
            self.assertNotIn("the role may not perform", row["reason"])
            self.assertNotIn("did not succeed", row["reason"])
        self.assertEqual([c for c in self.candidates() if c["route"] == "GET /orders/{id}" and c["owner"] == "alice"], [])

    def test_a_cell_that_expects_allow_and_got_429_is_rate_limited_not_a_mismatch(self):
        self.own("bob", "GET /notes/{id}", "7")                                     # an operation with optional authentication
        self.target.served[("GET", "/notes/7", "alice")] = 429
        code, _ = self.run_cells()
        self.assertEqual(code, 0)
        row = self.rows(operation="GET /notes/{id}", actor="alice", owner="bob")[0]
        self.assertEqual((row["outcome"], row["reason"]), ("inconclusive", self.REASON))


class JudgingRates(unittest.TestCase):
    """`judge` and `judge_write`: a 429 from the owner, the actor or the existence read comes first, over every other reason."""
    REASON = "the target rate-limited the request: run again alone or later; this is not a denial"
    deny = {"actor": "bob", "owner": "alice", "expect": "deny"}
    own = {"actor": "alice", "owner": "alice", "expect": "allow"}

    def test_a_read_answered_429_by_either_side_is_inconclusive(self):
        for cell, status, owner in ((self.deny, 429, 200), (self.deny, 200, 429), (self.deny, 429, 429), (self.own, 429, None),
                                    (dict(self.deny, expect="allow"), 429, 200)):
            self.assertEqual(role_matrix.judge(cell, status, owner), ("inconclusive", self.REASON), (cell, status, owner))
        self.assertEqual(role_matrix.judge(self.own, 429, None, needs_body=True)[1], self.REASON)         # over the body hint too

    def test_a_write_answered_429_or_after_a_429_existence_read_is_inconclusive(self):
        for status, existence in ((429, 200), (200, 429), (204, 429), (429, 404)):
            self.assertEqual(role_matrix.judge_write(self.deny, status, existence, True), ("inconclusive", self.REASON), (status, existence))
        self.assertEqual(role_matrix.judge_write(self.deny, 429, None, False), ("inconclusive", self.REASON))
        self.assertEqual(role_matrix.judge_write(self.deny, 429, 200, True, needs_body=True)[1], self.REASON)
        self.assertEqual(role_matrix.judge_write(dict(self.deny, expect="allow"), 429, 200, True), ("inconclusive", self.REASON))

    def test_every_other_answer_is_judged_as_before(self):
        self.assertEqual(role_matrix.judge(self.deny, 403, 200)[0], "ok")
        self.assertEqual(role_matrix.judge(self.deny, 200, 200)[0], "leak")
        self.assertIn("gone before the request", role_matrix.judge_write(self.deny, 204, 404, True)[1])


class Rerunning(Running):
    """A rerun that sent nothing, or could not judge, never erases an earlier judgement."""

    def leak_cell(self):
        self.target.served[("DELETE", "/orders/1001", "bob")] = 204
        code, _ = self.run_cells("--writes")
        self.assertEqual(code, 0)
        cell = self.cell("DELETE /orders/{id}", "bob", "alice")
        self.assertEqual([c["cell"] for c in self.candidates()], [cell])
        return cell

    def assert_kept(self, cell, attempt):
        row = self.rows(cell=cell)[0]
        self.assertEqual((row["outcome"], row["status"]), ("leak", 204), row)
        self.assertEqual(row["last_attempt"]["outcome"], attempt)
        self.assertEqual([c["cell"] for c in self.candidates()], [cell])
        evidence = json.loads((self.run_dir / self.candidates()[0]["evidence"][0]).read_text(encoding="utf-8"))
        self.assertEqual(evidence["actor_response"]["status"], 204)

    def test_a_rerun_of_a_write_leak_without_writes_keeps_the_result_and_the_candidate(self):
        cell = self.leak_cell()
        self.seed_owners()                                                  # the write run left the ids stale: record them again
        code, summary = self.run_cells("--cell", cell)                     # no --writes: the cell is skipped
        self.assertEqual(code, 0)
        self.assertEqual(summary["this_run"]["skipped"], 2)                 # the cell and its owner's cell
        self.assert_kept(cell, "skipped")
        code, _ = self.run_cells("--writes", "--cell", cell, base=STAGING)  # not the sandbox: skipped again
        self.assert_kept(cell, "skipped")

    def test_a_rerun_the_guard_refuses_or_that_gets_no_response_keeps_the_result(self):
        cell = self.leak_cell()
        self.seed_owners()
        self.target.exit_for["mutate"] = 125
        code, _ = self.run_cells("--writes", "--cell", cell)
        self.assertEqual(code, 125)
        self.assert_kept(cell, "blocked")
        self.target.exit_for.clear()
        self.target.silent.add(("DELETE", "/orders/1001", "bob"))
        self.seed_owners()
        code, _ = self.run_cells("--writes", "--cell", cell)
        self.assertEqual(code, 0)
        self.assert_kept(cell, "failed")                                     # the owner's cell was served, the actor's got nothing

    def test_an_engine_error_of_a_cell_is_a_failed_cell_and_not_a_blocked_class(self):    # plan 3: 125 of `docker run` arrives as 123
        cell = self.leak_cell()
        self.seed_owners()
        self.target.exit_for["mutate"] = scanrun.TOOL_RESERVED
        code, summary = self.run_cells("--writes", "--cell", cell)
        self.assertEqual(code, 0)                                            # the matrix ran; the cell did not get an answer
        self.assert_kept(cell, "failed")
        self.assertEqual(self.rows(outcome="blocked"), [])
        self.assertEqual(summary["this_run"].get("blocked", 0), 0)
        # no class is blocked: the next write cell is tried, as it would be after any failed request
        self.assertGreaterEqual(len([c for c in self.target.calls if c["class"] == "mutate"]), 1)
        self.target.exit_for.clear()
        self.seed_owners()                                                   # the cell that was sent was followed by a reset
        before = len([c for c in self.target.calls if c["class"] == "mutate"])
        code, _ = self.run_cells("--writes", "--cell", cell)
        self.assertEqual(code, 0)
        self.assertGreater(len([c for c in self.target.calls if c["class"] == "mutate"]), before)
        self.assertEqual(self.rows(cell=cell)[0]["outcome"], "leak")

    def test_a_rerun_that_the_target_rate_limited_keeps_the_result_and_the_candidate(self):
        cell = self.leak_cell()
        self.seed_owners()
        self.target.served[("DELETE", "/orders/1001", "bob")] = 429          # a per-key limit hit on the rerun
        code, _ = self.run_cells("--writes", "--cell", cell)
        self.assertEqual(code, 0)
        self.assert_kept(cell, "inconclusive")
        self.assertEqual(self.rows(cell=cell)[0]["last_attempt"]["reason"], role_matrix.RATE_LIMITED_REASON)
        self.assertEqual(self.results()["counts"]["leak"], 1)
        self.target.served[("DELETE", "/orders/1001", "bob")] = 403          # a real refusal still replaces the leak
        self.seed_owners()
        self.run_cells("--writes", "--cell", cell)
        self.assertEqual(self.rows(cell=cell)[0]["outcome"], "ok")
        self.assertEqual(self.candidates(), [])

    def test_a_rate_limited_rerun_over_a_row_that_judged_nothing_keeps_that_row_and_adds_last_attempt(self):    # T3 minor: the intended merge
        limited = {"cell": "M-00000001", "outcome": "inconclusive", "reason": role_matrix.RATE_LIMITED_REASON}
        for earlier in ({"cell": "M-00000001", "outcome": "skipped", "reason": "write cells need --writes"},
                        {"cell": "M-00000001", "outcome": "blocked", "reason": "the guard refused the class"},
                        {"cell": "M-00000001", "outcome": "inconclusive", "reason": "the owner's own request did not succeed"}):
            row = role_matrix._merge_rows([earlier], {"M-00000001": limited})["M-00000001"]
            self.assertEqual((row["outcome"], row["reason"]), (earlier["outcome"], earlier["reason"]), earlier)    # the earlier row stays
            self.assertEqual(row["last_attempt"], {"outcome": "inconclusive", "reason": role_matrix.RATE_LIMITED_REASON})
        row = role_matrix._merge_rows([], {"M-00000001": limited})["M-00000001"]                                  # a cell with no earlier row takes it
        self.assertEqual(row, limited)

    def test_a_rerun_whose_owner_was_rate_limited_keeps_the_result_too(self):
        cell = self.leak_cell()
        self.seed_owners()
        self.target.served[("GET", "/orders/1001", "alice")] = 429             # the existence read of the object
        self.run_cells("--writes", "--cell", cell)
        self.assertEqual(self.rows(cell=cell)[0]["outcome"], "leak")
        self.assertEqual([c["cell"] for c in self.candidates()], [cell])

    def test_a_full_run_that_ends_blocked_merges_instead_of_replacing(self):
        cell = self.leak_cell()
        self.seed_owners()
        rows = len(self.results()["cells"])
        self.target.exit_for["mutate"] = 125
        self.target.exit_for["observe"] = 125
        code, _ = self.run_cells("--writes")
        self.assertEqual(code, 125)
        self.assertEqual(len(self.results()["cells"]), rows)
        self.assertEqual(self.rows(cell=cell)[0]["outcome"], "leak")
        self.assertEqual([c["cell"] for c in self.candidates()], [cell])
        for row in self.results()["cells"]:                  # judged, or left alone by the first run because its owner was stale
            self.assertTrue(row["outcome"] in ("ok", "leak", "inconclusive") or row["reason"] == STALE_REASON, row)

    def test_a_real_judgement_still_replaces_the_earlier_one(self):
        cell = self.leak_cell()
        self.seed_owners()
        self.target.served[("DELETE", "/orders/1001", "bob")] = 403
        self.run_cells("--writes", "--cell", cell)
        self.assertEqual(self.rows(cell=cell)[0]["outcome"], "ok")
        self.assertNotIn("last_attempt", self.rows(cell=cell)[0])
        self.assertEqual(self.candidates(), [])

    def test_rows_of_cells_that_no_longer_exist_are_dropped(self):
        self.leak_cell()
        (self.root / "api/smaller.json").write_text(json.dumps({"openapi": "3.0.3", "paths": {"/orders/{id}": {"get": {}}}}), encoding="utf-8")
        self.build("api/smaller.json")
        self.own("alice", "GET /orders/{id}", "1001")
        self.own("bob", "GET /orders/{id}", "1002")
        self.run_cells("--cell", self.cell("GET /orders/{id}", "bob", "alice"))
        ids = {c["id"] for c in self.matrix()["cells"]}
        self.assertTrue({r["cell"] for r in self.results()["cells"]} <= ids)
        self.assertEqual(self.candidates(), [])


class Judgement5xx(Running):
    def test_a_denied_cell_answered_with_a_server_error_is_inconclusive_with_the_status(self):
        self.target.served[("GET", "/orders/1001", "bob")] = 500
        self.target.served[("GET", "/orders/1001", None)] = 503
        code, _ = self.run_cells()
        self.assertEqual(code, 0)
        for actor, status in (("bob", 500), ("anonymous", 503)):
            row = self.rows(operation="GET /orders/{id}", owner="alice", actor=actor)[0]
            self.assertEqual((row["outcome"], row["status"]), ("inconclusive", status))
            self.assertIn(str(status), row["reason"])
        self.assertEqual(self.candidates(), [])
        self.assertEqual(self.rows(operation="GET /orders/{id}", owner="alice", actor="bob")[0]["outcome"], "inconclusive")
        cell = {"actor": "bob", "owner": "alice", "expect": "deny"}
        self.assertEqual(role_matrix.judge(cell, 403, 200), ("ok", ""))
        self.assertEqual(role_matrix.judge(cell, 404, 200)[0], "ok")
        self.assertEqual(role_matrix.judge(cell, 302, 200)[0], "ok")
        self.assertEqual(role_matrix.judge(cell, 500, 200)[0], "inconclusive")
        self.assertEqual(role_matrix.judge(cell, 200, 200)[0], "leak")


def hurl_but_reads(answer):
    """`api_cmd.cmd_hurl` that sends a read file as usual and answers `answer` for a write file (the read of the object that
    precedes a write cell is sent first)."""
    real = api_cmd.cmd_hurl

    def hurl(args, root, environ):
        if Path(args.file[0]).read_text(encoding="utf-8").startswith("GET "):
            return real(args, root, environ)
        return answer
    return hurl


class Failing(Running):
    """Every path leaves what was judged, a note, and (for check) one JSON object; a sent write is always reset."""

    def test_a_stop_after_a_write_was_sent_still_resets_the_sandbox(self):
        write = self.cell("DELETE /orders/{id}", "bob", "alice")
        for patch in (mock.patch.object(api_cmd, "cmd_hurl", hurl_but_reads(5)),                       # a file that could not be cleaned
                      mock.patch.object(api_cmd, "cmd_hurl", hurl_but_reads(0))):                      # printed no run folder
            with patch:
                self.resets.clear()
                self.seed_owners()                                         # the earlier write left the ids stale
                code, summary = self.run_cells("--writes", "--cell", write)
            self.assertEqual(code, 5, summary)
            self.assertEqual(len(self.resets), 1)                         # the first write cell: sent, then reset, then the run stopped
            self.assertEqual(self.notes[-1]["status"], "failed")
            self.assertTrue(self.results()["cells"])
        self.resets.clear()
        self.seed_owners()
        with mock.patch.object(api_cmd, "cmd_hurl", lambda *a, **k: 5):
            code, summary = self.run_cells("--cell", self.cell("GET /orders/{id}", "bob", "alice"))
        self.assertEqual(code, 5)
        self.assertEqual(self.resets, [])                                 # a read cell never resets

    def test_a_reset_that_fails_after_a_stop_is_reported_with_it(self):
        def broken(args):
            raise sandbox.Exit(4, "compose down failed")
        with mock.patch.object(api_cmd, "cmd_hurl", hurl_but_reads(5)), mock.patch.object(sandbox, "cmd_reset", broken):
            code, summary = self.run_cells("--writes", "--cell", self.cell("DELETE /orders/{id}", "bob", "alice"))
        self.assertEqual(code, 4)
        self.assertIn("reset", summary["stopped"])
        self.assertIn("exit 5", summary["stopped"])

    def test_the_stop_of_a_write_check_resets_and_leaves_json_and_a_note(self):
        cell = self.cell("DELETE /orders/{id}", "bob", "alice")
        out = io.StringIO()
        with mock.patch.object(api_cmd, "cmd_hurl", hurl_but_reads(5)), contextlib.redirect_stdout(out):
            code = role_matrix.main(["--root", str(self.root), "check", "--run", RUN, "--base", BASE, "--cell", cell, "--writes"])
        self.assertEqual(code, 5)
        self.assertEqual(len(self.resets), 1)
        result = json.loads(out.getvalue())
        self.assertEqual((result["completed"], result["reproduced"]), (False, False))
        self.assertIn("exit 5", result["reason"])
        note = self.notes[-1]
        self.assertEqual((note["scanner"], note["status"], note["replay"]), ("role-matrix", "failed", True))

    def test_reset_sandbox_maps_every_failure_to_reset_failed(self):
        for error in (sandbox.Exit(4, "compose down failed"), sandbox.SandboxError("no sandbox"), OSError("disk"),
                      RuntimeError("boom"), ValueError("bad")):
            def broken(args, error=error):
                raise error
            with mock.patch.object(sandbox, "cmd_reset", broken):
                with self.assertRaises(role_matrix.ResetFailed) as raised:
                    role_matrix.reset_sandbox(self.root, RUN)
            self.assertIn("reset failed", str(raised.exception))
        self.assertIsNone(role_matrix.reset_sandbox(self.root, RUN))

    def test_an_error_in_the_middle_of_a_run_keeps_the_rows_judged_so_far(self):
        real = role_matrix._Cells.play
        seen = []

        def play(self_, cell):
            seen.append(cell["id"])
            if len(seen) == 3:
                raise OSError("disk full")
            return real(self_, cell)
        with mock.patch.object(role_matrix._Cells, "play", play):
            code, _ = self.run_cells()
        self.assertEqual(code, 5)
        rows = self.results()["cells"]
        self.assertEqual(len([r for r in rows if r["outcome"] != "skipped"]), 3)       # the two that were sent and the one that raised
        self.assertEqual(len(rows), len(self.matrix()["cells"]))                       # plan 6, A1: the cells it never reached are counted too
        self.assertTrue([r for r in rows if r["outcome"] == "skipped" and "ended early" in r["reason"]])
        note = self.notes[-1]
        self.assertEqual((note["scanner"], note["status"], note["exit"]), ("role-matrix", "failed", 5))
        self.assertIn("OSError", note["error"])
        self.assertNotIn("disk full", json.dumps(note))
        seen.clear()

        def interrupt(self_, cell):
            seen.append(cell["id"])
            if len(seen) == 2:
                raise KeyboardInterrupt()
            return real(self_, cell)
        with mock.patch.object(role_matrix._Cells, "play", interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cells()
        self.assertTrue(self.results()["cells"])
        self.assertIn("KeyboardInterrupt", self.notes[-1]["error"])


class CheckingEverywhere(Running):
    def setUp(self):
        super().setUp()
        self.target.served[("GET", "/orders/1001", "bob")] = 200
        self.cell_id = self.cell("GET /orders/{id}", "bob", "alice")

    def check(self, *args, cell=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = role_matrix.main(["--root", str(self.root), "check", "--run", RUN, "--base", BASE, "--cell", cell or self.cell_id, *args])
        try:
            return code, json.loads(out.getvalue())
        except ValueError:
            return code, out.getvalue()

    def test_a_guard_timeout_or_failure_is_a_json_object_a_note_and_the_guards_code(self):
        for code, status, note_status in ((124, "timeout", "failed"), (126, "failed", "failed"), (125, "refused", "refused"),
                                          (127, "failed", "failed")):
            self.target.exit_for = {"observe": code}
            got, result = self.check()
            self.assertEqual(got, code)
            self.assertEqual((result["completed"], result["reproduced"], result["status"]), (False, False, status))
            self.assertTrue(result["reason"])
            note = self.notes[-1]
            self.assertEqual((note["scanner"], note["status"], note["exit"], note["replay"]), ("role-matrix", note_status, code, True))
            self.assertIn("error", note)

    def test_a_failed_reset_after_a_write_check_is_json_a_note_and_exit_4(self):
        def broken(args):
            raise sandbox.Exit(4, "compose down failed")
        cell = self.cell("DELETE /orders/{id}", "bob", "alice")
        self.target.served[("DELETE", "/orders/1001", "bob")] = 204
        with mock.patch.object(sandbox, "cmd_reset", broken):
            code, result = self.check("--writes", cell=cell)
        self.assertEqual(code, 4)
        self.assertEqual((result["completed"], result["reproduced"]), (False, False))
        self.assertIn("reset", result["reason"])
        self.assertEqual((self.notes[-1]["status"], self.notes[-1]["exit"]), ("failed", 4))

    def test_check_refuses_a_cell_whose_owner_id_was_recorded_again(self):
        self.run_cells()
        self.assertEqual(len(self.candidates()), 1)
        code, result = self.check()
        self.assertEqual((code, result["reproduced"]), (0, True))           # the same object: fine
        self.own("alice", "GET /orders/{id}", "2001")                        # another object under the same cell id
        self.target.calls.clear()
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = role_matrix.main(["--root", str(self.root), "check", "--run", RUN, "--base", BASE, "--cell", self.cell_id])
        self.assertEqual(code, 2)
        self.assertEqual(self.target.calls, [])
        self.assertIn("run --cell", err.getvalue())
        self.target.served[("GET", "/orders/2001", "bob")] = 200
        self.target.served[("GET", "/orders/2001", "alice")] = 200
        self.run_cells("--cell", self.cell_id)                               # the run replaces the evidence with the new object
        code, result = self.check()
        self.assertEqual((code, result["reproduced"]), (0, True))
        self.assertEqual([c["path"] for c in self.target.calls[-2:]], ["/orders/2001", "/orders/2001"])

    def test_check_refuses_evidence_that_cannot_be_read(self):
        self.run_cells()
        evidence = self.run_dir / self.candidates()[0]["evidence"][0]
        evidence.write_text("{not json", encoding="utf-8")
        self.target.calls.clear()
        with contextlib.redirect_stderr(io.StringIO()):
            code, _ = self.check()
        self.assertEqual(code, 2)
        self.assertEqual(self.target.calls, [])


class Sending(Running):
    def test_anonymous_cells_send_no_credential(self):                  # no Authorization line, no --role, no secrets file
        code, _ = self.run_cells()
        self.assertEqual(code, 0)
        anonymous = [c for c in self.target.calls if c["role"] is None]
        self.assertEqual(len(anonymous), 4)                              # 2 read operations x 2 owners (the writes were skipped)
        for call in anonymous:
            self.assertNotIn("Authorization", call["text"], call)
            self.assertFalse(call["secrets_file"], call)
            self.assertFalse(any(w.endswith("/cfg/secrets.env:ro") for w in call["docker"]), call)
        for call in self.target.calls:
            if call["role"] is not None:
                self.assertIn("Authorization: Bearer {{token}}\n", call["text"])
                self.assertTrue(call["secrets_file"])
                self.assertNotIn(TOKENS["DEEP_QA_ALICE_TOKEN"], call["text"])
        for folder in sorted((self.run_dir / "api/hurl").iterdir()):
            info = json.loads((folder / "invocation.json").read_text(encoding="utf-8"))
            files = (folder / "in").iterdir()
            text = next(files).read_text(encoding="utf-8")
            self.assertEqual(info["role"] is None, "Authorization" not in text, info)

    def test_every_cell_is_one_guarded_hurl_run_at_its_class(self):
        code, summary = self.run_cells("--writes")
        self.assertEqual(code, 0)
        # every cell is one run, but bob's write group is stale after the first reset (3 cells, not sent), and each of the 2 foreign
        # writes of alice's group is preceded by the owner's read of the object (2 more runs)
        self.assertEqual(summary["counts"]["skipped"], 3)
        self.assertEqual(len(self.target.calls), len(self.matrix()["cells"]) - 3 + 2)
        for call in self.target.calls:
            self.assertEqual(call["class"], "observe" if call["method"] == "GET" else "mutate", call)
            self.assertEqual(call["target"], BASE)
            self.assertIn("--label", call["docker"])                    # the run label of every tool container
            self.assertIn("deep-qa.run=" + RUN, call["docker"])
            self.assertEqual(api_cmd.check_hurl(call["text"]), call["class"])
        self.assertTrue(self.target.argvs[0][2].endswith("qa_guard.py"))
        self.assertEqual(sorted(summary["counts"]), ["blocked", "failed", "inconclusive", "leak", "ok", "skipped"])

    def test_a_reset_follows_every_write_cell(self):                    # sandbox.py reset after each POST/PUT/PATCH/DELETE cell
        code, summary = self.run_cells("--writes")
        self.assertEqual(code, 0, summary)
        events = self.target.events
        writes = [i for i, e in enumerate(events) if e[0] == "hurl" and e[1] != "GET"]
        self.assertEqual(len(writes), 3)                                 # DELETE /orders/{id} on alice's object: 3 actors; bob's group is stale
        for i in writes:
            self.assertEqual(events[i + 1], ("reset",), events[i:i + 2])
        self.assertEqual(len(self.resets), len(writes))
        self.assertEqual(self.resets[0], (self.root.resolve(), RUN))
        self.assertEqual(events.count(("reset",)), 3)                    # and never after a read
        self.assertIn("ran on the run's own sandbox", summary["writes"])
        stale = self.rows(outcome="skipped")
        self.assertEqual(len(stale), 3)
        self.assertEqual({r["reason"] for r in stale}, {STALE_REASON})
        self.assertEqual({(r["operation"], r["owner"]) for r in stale}, {("DELETE /orders/{id}", "bob")})
        # web-api-security-M2: the summary counts the groups that were left out and prints the exact `own` command that makes each runnable again
        self.assertEqual(summary["stale_groups_skipped"], 1)
        note = next(n for n in summary["notes"] if "stale" in n and "own" in n)
        self.assertIn("1 group of cells was not sent", note)
        self.assertIn("role_matrix.py own --run %s --role bob --operation 'DELETE /orders/{id}' --id <ID>" % RUN, note)
        self.assertNotIn("alice", note)

    def test_write_cells_need_the_sandbox_and_the_writes_flag(self):    # staging: read cells only (call made for the owner)
        code, summary = self.run_cells()
        self.assertEqual(code, 0)
        self.assertEqual([c for c in self.target.calls if c["method"] != "GET"], [])
        self.assertEqual(self.resets, [])
        skipped = self.rows(outcome="skipped")
        self.assertEqual(len(skipped), 6)
        self.assertIn("--writes", skipped[0]["reason"])
        self.assertIn("skipped", summary["writes"])
        self.target.calls.clear()
        code, summary = self.run_cells("--writes", base=STAGING)
        self.assertEqual(code, 0, summary)
        self.assertEqual([c for c in self.target.calls if c["method"] != "GET"], [])           # not the run's own sandbox
        self.assertTrue(self.target.calls and all(c["target"] == STAGING for c in self.target.calls))
        for argv in self.target.argvs[-len(self.target.calls):]:                          # every read cell goes through the egress proxy
            tail = argv[argv.index("--") + 1:]
            self.assertEqual(tail[tail.index("--network") + 1], "qa-%s_egress_in" % RUN)
            self.assertEqual(tail[tail.index("--proxy") + 1], "http://qa-%s-egress:3128" % RUN)
            self.assertNotIn("bridge", " ".join(tail))
        self.assertEqual([c[0] for c in self.egress_calls], ["start", "stop"] * len(self.target.calls))
        self.assertTrue(all(c[1] == [egress.Allowed("staging.example.test", 443)] for c in self.egress_calls if c[0] == "start"))
        self.assertEqual(self.resets, [])
        self.assertIn("read cells only", summary["writes"])
        self.assertIn("sandbox", self.rows(outcome="skipped")[0]["reason"])
        self.assertEqual(len(self.rows(outcome="skipped")), 6)

    def test_a_failed_reset_stops_the_run(self):
        def broken(args):
            raise sandbox.Exit(4, "docker compose down failed")
        with mock.patch.object(sandbox, "cmd_reset", broken):
            code, _ = self.run_cells("--writes")
        self.assertEqual(code, 4)
        sent = [c for c in self.target.calls if c["method"] != "GET"]
        self.assertEqual(len(sent), 1)                                   # nothing runs after the state may have changed
        ran = [r for r in self.results()["cells"] if r["class"] == "mutate" and r["outcome"] not in ("skipped", "blocked")]
        self.assertEqual(len(ran), 1)                                    # recorded, then the run stopped
        last = self.notes[-1]
        self.assertEqual((last["scanner"], last["status"], last["exit"]), ("role-matrix", "failed", 4))
        self.assertIn("reset", last["error"])

    def test_the_guard_refusing_a_class_blocks_the_rest_of_that_class_only(self):
        self.target.exit_for["mutate"] = 125
        code, summary = self.run_cells("--writes")
        self.assertEqual(code, 125)
        self.assertEqual(len([c for c in self.target.calls if c["class"] == "mutate"]), 1)      # then the class is blocked
        self.assertEqual(len(self.rows(outcome="blocked")), 6)
        self.assertEqual(len([r for r in self.results()["cells"] if r["class"] == "observe" and r["outcome"] in ("ok", "inconclusive")]), 12)
        self.assertEqual(self.resets, [])                                # nothing was sent, nothing to reset
        last = self.notes[-1]
        self.assertEqual((last["scanner"], last["status"], last["exit"]), ("role-matrix", "refused", 125))

    def test_the_ledger_note_of_a_run(self):
        code, summary = self.run_cells()
        self.assertEqual(code, 0)
        note = self.notes[-1]
        self.assertEqual(set(note), {"scanner", "status", "exit", "results", "seconds"})
        self.assertEqual((note["scanner"], note["status"], note["exit"], note["results"]), ("role-matrix", "ran", 0, 0))
        self.assertIsInstance(note["seconds"], (int, float))
        self.assertEqual(set(self.note_surfaces), {"api"})                # the matrix counts against the api surface
        self.target.served[("GET", "/orders/1001", "bob")] = 200
        self.run_cells()
        self.assertEqual(self.notes[-1]["results"], 1)                   # the number of candidates

    def test_a_missing_hurl_image_stops_the_run_and_keeps_what_was_judged(self):
        calls = []

        def image(argv, **kwargs):
            if argv[:3] == ["docker", "image", "inspect"]:
                calls.append(1)
                return (0 if len(calls) <= 2 else 1), "", ""
            return self.target.runner(argv, **kwargs)
        with mock.patch.object(api_cmd, "RUNNER", image):
            code, summary = self.run_cells()
        self.assertEqual(code, 4)
        self.assertEqual(len(self.target.calls), 2)
        rows = self.results()["cells"]
        self.assertEqual(len([r for r in rows if r["outcome"] != "skipped"]), 3)       # the two that ran and the one that stopped the run
        self.assertEqual(len([r for r in rows if r["outcome"] == "failed"]), 1)
        self.assertEqual(len(rows), len(self.matrix()["cells"]))                       # plan 6, A1: the cells it never reached are counted, with the reason
        self.assertTrue([r for r in rows if r["outcome"] == "skipped" and "stopped before" in r["reason"]])
        self.assertIn("stopped", summary)
        note = self.notes[-1]
        self.assertEqual((note["status"], note["exit"]), ("failed", 4))

    def test_a_role_without_a_token_ends_before_anything_is_sent(self):         # plan 6, R8: when the user names the role with --actors
        with mock.patch.dict(os.environ, {"DEEP_QA_BOB_TOKEN": ""}):
            code, _ = self.run_cells("--actors", "alice,bob")
        self.assertEqual(code, 2)
        self.assertEqual(self.target.calls, [])
        self.assertFalse((self.run_dir / "api/matrix/results.json").exists())

    def test_cell_selection_runs_the_owner_with_the_foreign_cell_and_merges_results(self):
        self.target.served[("GET", "/orders/1001", "bob")] = 200
        self.run_cells()
        before = {r["cell"]: r for r in self.results()["cells"]}
        self.assertEqual(len(self.candidates()), 1)
        self.target.calls.clear()
        cell = self.cell("GET /orders/{id}", "bob", "alice")
        code, summary = self.run_cells("--cell", cell)
        self.assertEqual(code, 0)
        self.assertEqual(sorted((c["role"], c["path"]) for c in self.target.calls),
                         [("alice", "/orders/1001"), ("bob", "/orders/1001")])
        self.assertEqual(len(self.results()["cells"]), len(before))      # the other rows stay
        self.assertEqual(len(self.candidates()), 1)
        self.target.served[("GET", "/orders/1001", "bob")] = 403
        self.run_cells("--cell", cell)
        self.assertEqual(self.candidates(), [])                          # it no longer leaks
        for bad in ("M-zzzzzzzz", "M-00000000", "GET"):
            self.assertEqual(self.run_cells("--cell", bad)[0], 2, bad)

    def test_nothing_secret_reaches_the_output_or_the_files(self):
        self.target.bodies[("GET", "/orders/1001", "bob")] = "token " + TOKENS["DEEP_QA_BOB_TOKEN"]
        self.target.served[("GET", "/orders/1001", "bob")] = 200
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            role_matrix.main(["--root", str(self.root), "run", "--run", RUN, "--base", BASE])
        blob = out.getvalue() + (self.run_dir / "api/matrix/results.json").read_text(encoding="utf-8") + \
            (self.run_dir / "candidates/api-matrix.json").read_text(encoding="utf-8")
        for path in (self.run_dir / "evidence").rglob("*.json"):
            blob += path.read_text(encoding="utf-8")
        for token in TOKENS.values():
            self.assertNotIn(token, blob)

    def test_a_bad_base_is_a_usage_error(self):
        for base in ("ftp://x.example.test", "http://user:pw@x.example.test", "not a url", "http://x.example.test/?a=1"):
            self.assertEqual(self.run_cells(base=base)[0], 2, base)
        self.assertEqual(self.target.calls, [])


class Coverage(Running):
    def test_a_run_and_show_say_which_operations_got_no_cells(self):    # a green matrix must not read as full coverage
        code, summary = self.run_cells()
        self.assertEqual(code, 0)
        coverage = summary["coverage"]
        self.assertEqual((coverage["operations"], coverage["with_cells"]), (6, 3))
        without = {row["operation"]: row["why"] for row in coverage["without_cells"]}
        self.assertIn("path parameters", without["GET /users/{userId}/orders/{orderId}"])
        self.assertIn("no owner", without["GET /products/{sku}"])
        self.assertIn("no owner", without["GET /notes/{id}"])
        shown = json.loads(self.cli("show", "--run", RUN)[1])
        self.assertEqual(shown["coverage"], coverage)
        reference = (PLUGIN / "skills/api-qa/references/role-matrix.md").read_text(encoding="utf-8")
        for needle in ("coverage", "--privileged", "last_attempt", "5xx", "recorded the owner's id again"):
            self.assertIn(needle, reference.lower() if needle == "coverage" else reference, needle)

    def test_coverage_counts_grow_with_the_owners(self):
        self.own("bob", "GET /notes/{id}", "7")
        coverage = json.loads(self.cli("show", "--run", RUN)[1])["coverage"]
        self.assertEqual(coverage["with_cells"], 4)
        self.assertNotIn("GET /notes/{id}", [r["operation"] for r in coverage["without_cells"]])


class TokenlessRoles(Running):
    """Plan 6, R8 and A1: a scope role with no token (a cookie-session role has none) is left out of a run with the default actors
    and counted, and every cell that did not run is a `skipped` row with its reason."""
    scope = SCOPE + "  - name: carol\n    token: ${DEEP_QA_CAROL_TOKEN}\n"

    def setUp(self):
        patch = mock.patch.dict(BY_TOKEN, {"tok-carol-example-9012": "carol"})                  # the fake target knows the token a test gives her
        patch.start()
        self.addCleanup(patch.stop)
        super().setUp()

    def seed_owners(self):
        super().seed_owners()
        self.own("carol", "GET /orders/{id}", "1003")

    def involving(self, role):
        return {c["id"] for c in self.matrix()["cells"] if role in (c["actor"], c["owner"])}

    def test_a_role_with_no_token_is_left_out_and_named(self):
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        self.assertEqual({c["role"] for c in self.target.calls}, {"alice", "bob", None})        # carol sent nothing, and nothing of hers was read
        self.assertNotIn("/orders/1003", {c["path"] for c in self.target.calls})
        note = next(n for n in summary["notes"] if n.startswith("roles with no token left out of this run"))
        self.assertIn("carol", note)
        self.assertIn("cookie-session", note)
        self.assertEqual(summary["coverage"]["roles_left_out"], ["carol"])
        left = self.involving("carol")
        self.assertTrue(left)
        rows = {r["cell"]: r for r in self.results()["cells"]}
        for cell in left:                                                                       # R8 with A1: each one is counted, with the reason
            self.assertEqual(rows[cell]["outcome"], "skipped", rows[cell])
            self.assertIn("carol", rows[cell]["reason"])
            self.assertIn("no token", rows[cell]["reason"])
        self.assertGreaterEqual(self.results()["counts"]["skipped"], len(left))

    def test_an_explicit_actor_with_no_token_still_stops(self):
        for actors in ("carol", "alice,carol"):
            code, _ = self.run_cells("--actors", actors)
            self.assertEqual(code, 2, actors)
            self.assertEqual(self.target.calls, [])
        self.assertFalse((self.run_dir / "api/matrix/results.json").exists())

    def test_all_roles_without_a_token_is_exit_2(self):
        with mock.patch.dict(os.environ, {"DEEP_QA_ALICE_TOKEN": "", "DEEP_QA_BOB_TOKEN": ""}):
            code, _ = self.run_cells()
        self.assertEqual(code, 2)
        self.assertEqual(self.target.calls, [])
        self.assertFalse((self.run_dir / "api/matrix/results.json").exists())
        self.assertIn("no cell can run", sys.stderr.getvalue())

    def test_the_summary_says_how_many_cells_ran_out_of_how_many_and_that_the_matrix_is_incomplete(self):     # A1
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        total = len(self.matrix()["cells"])
        counts = self.results()["counts"]
        self.assertEqual(sum(counts.values()), total)                                           # every cell has a row: none is lost
        ran = counts["ok"] + counts["leak"] + counts["inconclusive"]
        self.assertEqual(summary["cells"], {"in_matrix": total, "selected": total, "ran": ran, "not_run": total - ran})
        self.assertLess(ran, total)
        note = next(n for n in summary["notes"] if "incomplete" in n)
        self.assertIn("%d of %d cells ran" % (ran, total), note)
        self.assertEqual(counts["skipped"], total - ran)                                        # the write cells (no --writes) and carol's cells
        self.assertEqual(summary["counts"], counts)

    def test_a_complete_matrix_does_not_say_it_is_incomplete(self):
        with mock.patch.dict(os.environ, {"DEEP_QA_CAROL_TOKEN": "tok-carol-example-9012"}):
            code, summary = self.run_cells("--reads-only")
        self.assertEqual(code, 0, summary)
        self.assertFalse([n for n in summary["notes"] if "left out" in n])
        self.assertNotIn("roles_left_out", summary["coverage"])
        reads = [c for c in self.matrix()["cells"] if self.matrix()["operations"] and
                 next(o for o in self.matrix()["operations"] if o["id"] == c["operation"])["method"] == "GET"]
        self.assertEqual(summary["cells"]["selected"], len(reads))
        self.assertEqual(summary["cells"]["in_matrix"], len(self.matrix()["cells"]))            # the reads-only run is still short of the write cells
        self.assertIn("incomplete", " ".join(summary["notes"]))

    def test_cells_the_run_stopped_before_are_skipped_with_the_reason(self):                    # A1: any other cause the code has
        self.target.image = 1                                                                   # a missing Hurl image stops the run at the first cell
        with mock.patch.dict(os.environ, {"DEEP_QA_CAROL_TOKEN": "tok-carol-example-9012"}):
            code, summary = self.run_cells("--reads-only")
        self.assertEqual(code, 4, summary)
        counts = self.results()["counts"]
        self.assertEqual(counts["failed"], 1)
        self.assertEqual(sum(counts.values()), len([c for c in self.matrix()["cells"]
                                                    if next(o for o in self.matrix()["operations"] if o["id"] == c["operation"])["method"] == "GET"]))
        stopped = [r for r in self.results()["cells"] if r["outcome"] == "skipped"]
        self.assertTrue(stopped)
        self.assertTrue(all("stopped" in r["reason"] for r in stopped), stopped)


class Checking(Running):
    def setUp(self):
        super().setUp()
        self.target.served[("GET", "/orders/1001", "bob")] = 200
        self.cell_id = self.cell("GET /orders/{id}", "bob", "alice")

    def check(self, *args, cell=None, base=BASE):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = role_matrix.main(["--root", str(self.root), "check", "--run", RUN, "--base", base,
                                     "--cell", cell or self.cell_id, *args])
        try:
            return code, json.loads(out.getvalue())
        except ValueError:
            return code, out.getvalue()

    def test_check_needs_the_actor_and_the_owner(self):
        code, result = self.check()
        self.assertEqual(code, 0)
        self.assertTrue(result["reproduced"])
        self.assertTrue(result["completed"])
        self.assertEqual([(c["role"], c["path"]) for c in self.target.calls], [("bob", "/orders/1001"), ("alice", "/orders/1001")])
        self.assertEqual((result["actor_status"], result["owner_status"]), (200, 200))
        self.target.served[("GET", "/orders/1001", "bob")] = 403                    # the actor is denied now
        code, result = self.check()
        self.assertEqual((code, result["reproduced"], result["completed"]), (0, False, True))
        self.target.served[("GET", "/orders/1001", "bob")] = 200
        self.target.served[("GET", "/orders/1001", "alice")] = 404                  # the owner cannot be served: no finding
        code, result = self.check()
        self.assertEqual((code, result["reproduced"], result["completed"], result["owner_status"]), (0, False, True, 404))

    def test_check_that_got_no_answer_from_the_actor_did_not_complete(self):
        self.target.silent.add(("GET", "/orders/1001", "bob"))
        code, result = self.check()
        self.assertEqual((result["reproduced"], result["completed"]), (False, False))
        self.assertEqual(len(self.target.calls), 1)                                  # the owner is not asked: nothing to compare

    def test_check_refuses_cells_that_cannot_be_a_finding(self):
        own = self.cell("GET /orders/{id}", "alice", "alice")
        self.own("bob", "GET /notes/{id}", "7")
        public_cell = self.cell("GET /notes/{id}", "alice", "bob")
        for cell in (own, public_cell, "M-00000000", "not-a-cell"):
            code, _ = self.check(cell=cell)
            self.assertEqual(code, 2, cell)
        self.assertEqual(self.target.calls, [])

    def test_check_of_a_write_cell_needs_the_flag_and_resets_after_each_request(self):
        self.target.served[("DELETE", "/orders/1001", "bob")] = 204
        cell = self.cell("DELETE /orders/{id}", "bob", "alice")
        code, _ = self.check(cell=cell)
        self.assertEqual(code, 4)
        self.assertEqual(self.target.calls, [])
        code, result = self.check("--writes", cell=cell)
        self.assertEqual((code, result["reproduced"]), (0, True))
        self.assertEqual(self.target.events, [("hurl", "GET", "/orders/1001", "alice"),             # the existence check comes first
                                              ("hurl", "DELETE", "/orders/1001", "bob"), ("reset",),
                                              ("hurl", "DELETE", "/orders/1001", "alice"), ("reset",)])
        self.target.events.clear()
        code, result = self.check("--writes", cell=cell, base=STAGING)               # never off the sandbox
        self.assertEqual(code, 4)
        self.assertEqual(self.target.events, [])

    def test_check_through_the_replay_of_a_matrix_candidate(self):
        self.run_cells()
        candidate = self.candidates()[0]
        out = api_results.replay(candidate, run_dir=self.run_dir)
        argv = out["argv"]
        self.assertEqual(argv[:2], [sys.executable, "-B"])
        self.assertTrue(argv[2].endswith("role_matrix.py"))
        parsed = role_matrix.build_parser().parse_args(argv[3:])
        self.assertEqual((parsed.command, parsed.run, parsed.base, parsed.cell, parsed.writes),
                         ("check", RUN, BASE, candidate["cell"], False))
        for bad in (dict(candidate, invocation=dict(candidate["invocation"], cell="M-xyz")),
                    dict(candidate, invocation=dict(candidate["invocation"], target="ftp://x.example.test")),
                    dict(candidate, invocation=dict(candidate["invocation"], target="http://u:p@x.example.test"))):
            with self.assertRaises(ValueError):
                api_results.replay(bad, run_dir=self.run_dir)
        write = dict(candidate, route="DELETE /orders/{id}", oracle="bfla")
        self.assertIn("--writes", api_results.replay(write, run_dir=self.run_dir)["argv"])

WRITE_FIXTURES = FIXTURES / "api/matrix-write"
STALE_REASON = "owner ids are stale after a reset: record them again with `own`"


class NotesApi(Running):
    """The demo notes API of plan 6 (T2): `/notes/{id}` (read, replace, delete) owned by alice (`n1`) and bob (`n2`), and
    `/drafts/{id}`, which has no read operation."""
    spec = "api/notes.json"
    extra_files = {"api/notes.json": (WRITE_FIXTURES / "openapi.json").read_text(encoding="utf-8")}

    def seed_owners(self):
        self.own("alice", "GET /notes/{id}", "n1")
        self.own("bob", "GET /notes/{id}", "n2")

    def delete_cell(self, actor, owner="alice"):
        return self.cell("DELETE /notes/{id}", actor, owner)

    def sent(self, method, path, role="*"):
        return [c for c in self.target.calls if c["method"] == method and c["path"] == path and (role == "*" or c["role"] == role)]

    def run_group(self, *actors, owner="alice"):
        args = []
        for actor in actors:
            args += ["--cell", self.delete_cell(actor, owner)]
        return self.run_cells("--writes", *args)


class WriteGroups(NotesApi):
    """A write cell is judged on an object that was alive when it was sent."""

    def test_a_foreign_delete_on_a_missing_object_is_inconclusive_not_ok(self):
        self.target.served[("GET", "/notes/n1", "alice")] = 404                    # the object is gone before the request
        code, summary = self.run_group("bob")
        self.assertEqual(code, 0, summary)
        row = self.rows(cell=self.delete_cell("bob"))[0]
        self.assertEqual(row["outcome"], "inconclusive", row)
        self.assertIn("gone", row["reason"])
        self.assertIn("missing", row["reason"])
        self.assertEqual(row["owner_status"], 404)                                 # the existence read's answer
        self.assertEqual(self.sent("DELETE", "/notes/n1", "bob"), [])               # nothing is sent to an object that is not there
        self.assertEqual(self.candidates(), [])

    def test_a_foreign_delete_on_a_live_object_that_is_served_is_a_leak(self):
        self.target.served[("DELETE", "/notes/n1", "bob")] = 204
        self.target.served[("DELETE", "/notes/n1", "alice")] = 404                 # the owner's own write is not needed for the verdict
        code, summary = self.run_group("bob")
        self.assertEqual(code, 0, summary)
        found = self.candidates()
        self.assertEqual([(c["oracle"], c["actor"], c["owner"]) for c in found], [("bfla", "bob", "alice")])
        row = self.rows(cell=self.delete_cell("bob"))[0]
        self.assertEqual((row["outcome"], row["status"], row["owner_status"]), ("leak", 204, 200))
        evidence = json.loads((self.run_dir / found[0]["evidence"][0]).read_text(encoding="utf-8"))
        self.assertEqual((evidence["owner_response"]["status"], evidence["actor_response"]["status"]), (200, 204))
        owner_row = self.rows(cell=self.delete_cell("alice"))[0]
        self.assertEqual(owner_row["outcome"], "inconclusive")                     # judged on its own, after the foreign cell
        self.assertEqual(self.target.calls[-1]["role"], "alice")                   # the owner's own cell is sent last
        self.assertEqual(self.target.calls[-1]["method"], "DELETE")

    def test_a_foreign_delete_on_a_live_object_that_is_refused_is_ok(self):
        for status in (403, 404):
            self.target.served[("DELETE", "/notes/n1", "bob")] = status
            code, summary = self.run_group("bob")
            self.assertEqual(code, 0, summary)
            row = self.rows(cell=self.delete_cell("bob"))[0]
            self.assertEqual((row["outcome"], row["status"], row["owner_status"]), ("ok", status, 200), row)
            self.assertEqual(self.candidates(), [])
            self.own("alice", "GET /notes/{id}", "n1")                              # a reset left the ids stale

    def test_the_owner_write_runs_after_the_foreign_writes_of_its_group(self):
        code, summary = self.run_group("bob", "anonymous")
        self.assertEqual(code, 0, summary)
        self.assertEqual(self.target.events, [
            ("hurl", "GET", "/notes/n1", "alice"), ("hurl", "DELETE", "/notes/n1", "bob"), ("reset",),
            ("hurl", "GET", "/notes/n1", "alice"), ("hurl", "DELETE", "/notes/n1", None), ("reset",),
            ("hurl", "DELETE", "/notes/n1", "alice"), ("reset",)])
        self.assertEqual([self.rows(cell=self.delete_cell(a))[0]["outcome"] for a in ("alice", "bob", "anonymous")],
                         ["ok", "ok", "ok"])

    def test_owners_are_stale_after_a_reset_and_the_next_cell_is_not_sent(self):
        self.assertEqual([o["stale"] for o in self.matrix()["owners"]], [False, False])
        code, summary = self.run_group("bob")
        self.assertEqual(code, 0, summary)
        self.assertEqual([o["stale"] for o in self.matrix()["owners"]], [True, True])           # every owner, not only alice
        shown = json.loads(self.cli("show", "--run", RUN)[1])
        self.assertEqual([o["stale"] for o in shown["owners"]], [True, True])
        sent = len(self.target.calls)
        other = self.delete_cell("alice", owner="bob")                              # the next group: bob's object
        read = self.cell("GET /notes/{id}", "alice", "bob")
        code, summary = self.run_cells("--writes", "--cell", other, "--cell", read)
        self.assertEqual(code, 0, summary)
        self.assertEqual(len(self.target.calls), sent)                              # no request was made
        for cell in (other, read):
            row = self.rows(cell=cell)[0]
            self.assertEqual((row["outcome"], row["reason"]), ("skipped", STALE_REASON))
            self.assertIsNone(row["status"])
        self.assertEqual(summary["this_run"]["skipped"], 4)                         # the two cells and the two owner cells

    def test_own_clears_the_stale_flag(self):
        self.run_group("bob")
        self.assertEqual([o["stale"] for o in self.matrix()["owners"]], [True, True])
        self.own("alice", "GET /notes/{id}", "n1")
        flags = {o["role"]: o["stale"] for o in self.matrix()["owners"]}
        self.assertEqual(flags, {"alice": False, "bob": True})                      # only that owner's flag
        sent = len(self.target.calls)
        code, summary = self.run_cells("--cell", self.cell("GET /notes/{id}", "bob", "alice"))
        self.assertEqual(code, 0, summary)
        self.assertGreater(len(self.target.calls), sent)                            # alice's object is trusted again

    def test_a_v1_matrix_loads_and_is_written_as_v2(self):
        old = json.loads((WRITE_FIXTURES / "matrix.json").read_text(encoding="utf-8"))
        self.assertEqual(old["schema"], "deep-qa/role-matrix@1")
        self.assertTrue(all("stale" not in o for o in old["owners"]))
        self.assertEqual(role_matrix.validate(old)["schema"], "deep-qa/role-matrix@1")          # the old file is still valid
        self.write_matrix(old)
        shown = json.loads(self.cli("show", "--run", RUN)[1])
        self.assertEqual([o["stale"] for o in shown["owners"]], [False, False])
        self.assertEqual(self.matrix()["schema"], "deep-qa/role-matrix@1")                      # reading does not rewrite it
        self.own("alice", "GET /notes/{id}", "n1")
        written = self.matrix()
        self.assertEqual(written["schema"], "deep-qa/role-matrix@2")
        self.assertEqual([(o["role"], o["stale"]) for o in written["owners"]], [("alice", False), ("bob", False)])
        self.assertEqual(role_matrix.validate(written)["schema"], role_matrix.SCHEMA)

    def test_a_v2_matrix_with_a_missing_or_wrong_stale_flag_is_refused(self):
        for edit in (lambda m: m["owners"][0].pop("stale"), lambda m: m["owners"][0].update(stale="yes")):
            data = self.matrix()
            edit(data)
            self.write_matrix(data)
            self.assertEqual(self.cli("show", "--run", RUN)[0], 5)
        data = json.loads((WRITE_FIXTURES / "matrix.json").read_text(encoding="utf-8"))
        data["owners"][0]["stale"] = False                                          # a v1 file has no such key
        self.write_matrix(data)
        self.assertEqual(self.cli("show", "--run", RUN)[0], 5)

    def test_an_object_with_no_read_operation_has_no_existence_check(self):
        self.own("alice", "DELETE /drafts/{id}", "d1")
        self.own("bob", "DELETE /drafts/{id}", "d2")
        cell = self.cell("DELETE /drafts/{id}", "bob", "alice")
        self.target.served[("DELETE", "/drafts/d1", "bob")] = 404
        code, summary = self.run_cells("--writes", "--cell", cell)
        self.assertEqual(code, 0, summary)
        row = self.rows(cell=cell)[0]
        self.assertEqual(row["outcome"], "inconclusive", row)                       # a 404 is never a denial here
        self.assertIn("no read operation", row["reason"])
        self.assertEqual([c["method"] for c in self.target.calls], ["DELETE", "DELETE"])        # no existence read was sent
        self.own("alice", "DELETE /drafts/{id}", "d1")
        self.target.served[("DELETE", "/drafts/d1", "bob")] = 403
        self.run_cells("--writes", "--cell", cell)
        self.assertEqual(self.rows(cell=cell)[0]["outcome"], "ok")
        self.own("alice", "DELETE /drafts/{id}", "d1")
        self.target.served[("DELETE", "/drafts/d1", "bob")] = 204
        self.run_cells("--writes", "--cell", cell)
        self.assertEqual(self.rows(cell=cell)[0]["outcome"], "leak")


class WriteChecks(NotesApi):
    def check(self, *args, cell=None, base=BASE):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = role_matrix.main(["--root", str(self.root), "check", "--run", RUN, "--base", base,
                                     "--cell", cell or self.delete_cell("bob"), *args])
        try:
            return code, json.loads(out.getvalue())
        except ValueError:
            return code, out.getvalue()

    def test_check_reproduces_a_leak_without_needing_the_owner_to_succeed_afterwards(self):
        self.target.served[("DELETE", "/notes/n1", "bob")] = 204
        self.target.served[("DELETE", "/notes/n1", "alice")] = 404                  # the owner's later answer is evidence only
        code, result = self.check("--writes")
        self.assertEqual(code, 0, result)
        self.assertTrue(result["reproduced"])
        self.assertTrue(result["completed"])
        self.assertEqual((result["actor_status"], result["owner_status"], result["existence_status"]), (204, 404, 200))
        self.assertEqual(self.target.events, [("hurl", "GET", "/notes/n1", "alice"), ("hurl", "DELETE", "/notes/n1", "bob"), ("reset",),
                                              ("hurl", "DELETE", "/notes/n1", "alice"), ("reset",)])

    def test_check_does_not_reproduce_when_the_existence_read_fails(self):
        self.target.served[("DELETE", "/notes/n1", "bob")] = 204
        self.target.served[("GET", "/notes/n1", "alice")] = 404
        code, result = self.check("--writes")
        self.assertEqual(code, 0, result)
        self.assertFalse(result["reproduced"])
        self.assertIn("object missing", result["reason"])
        self.assertEqual(result["existence_status"], 404)
        self.assertEqual(self.sent("DELETE", "/notes/n1"), [])                      # nothing is sent to an object that is not there
        self.assertEqual([e for e in self.target.events if e[0] == "reset"], [])

    def test_check_of_a_write_cell_on_an_object_with_no_read_operation_says_it_was_not_checked(self):
        self.own("alice", "DELETE /drafts/{id}", "d1")
        cell = self.cell("DELETE /drafts/{id}", "bob", "alice")
        self.target.served[("DELETE", "/drafts/d1", "bob")] = 204
        code, result = self.check("--writes", cell=cell)
        self.assertEqual(code, 0, result)
        self.assertTrue(result["reproduced"])
        self.assertIs(result["existence_checked"], False)
        self.assertEqual([e[1] for e in self.target.events if e[0] == "hurl"], ["DELETE", "DELETE"])



class RateLimitedWrites(NotesApi):
    """A write group and a write check under a rate limit: nothing is called gone, denied or reproduced on a 429."""
    REASON = "the target rate-limited the request: run again alone or later; this is not a denial"
    check = WriteChecks.check

    def test_an_existence_read_answered_429_names_the_rate_limit_not_a_missing_object(self):
        self.target.served[("GET", "/notes/n1", "alice")] = 429
        code, summary = self.run_group("bob")
        self.assertEqual(code, 0, summary)
        row = self.rows(cell=self.delete_cell("bob"))[0]
        self.assertEqual((row["outcome"], row["reason"], row["owner_status"]), ("inconclusive", self.REASON, 429))
        self.assertNotIn("missing", row["reason"])
        self.assertEqual(self.sent("DELETE", "/notes/n1", "bob"), [])               # nothing is sent while the object cannot be read

    def test_a_foreign_write_answered_429_is_inconclusive_and_no_denial(self):
        self.target.served[("DELETE", "/notes/n1", "bob")] = 429
        code, summary = self.run_group("bob")
        self.assertEqual(code, 0, summary)
        row = self.rows(cell=self.delete_cell("bob"))[0]
        self.assertEqual((row["outcome"], row["reason"], row["status"]), ("inconclusive", self.REASON, 429))
        self.assertEqual(self.candidates(), [])

    def test_the_owner_write_answered_429_is_inconclusive(self):
        self.target.served[("DELETE", "/notes/n1", "alice")] = 429
        code, summary = self.run_group("bob")
        self.assertEqual(code, 0, summary)
        self.assertEqual(self.rows(cell=self.delete_cell("alice"))[0]["reason"], self.REASON)

    def test_check_with_an_existence_read_answered_429_says_rate_limited_not_object_missing(self):
        self.target.served[("DELETE", "/notes/n1", "bob")] = 204
        self.target.served[("GET", "/notes/n1", "alice")] = 429
        code, result = self.check("--writes")
        self.assertEqual(code, 0, result)
        self.assertFalse(result["reproduced"])
        self.assertFalse(result["completed"])                                        # neither reproduced nor refuted: no attempt
        self.assertIn("rate-limited", result["reason"])
        self.assertNotIn("object missing", result["reason"])
        self.assertEqual(self.sent("DELETE", "/notes/n1"), [])

    def test_check_with_an_actor_429_is_not_a_non_reproduction(self):
        self.target.served[("DELETE", "/notes/n1", "bob")] = 429
        code, result = self.check("--writes")
        self.assertEqual((code, result["reproduced"], result["completed"]), (0, False, False))
        self.assertIn("rate-limited", result["reason"])

    def test_a_read_check_with_a_429_from_the_actor_or_the_owner_does_not_complete(self):
        for who in ("bob", "alice"):
            self.target.served.clear()
            self.target.served[("GET", "/notes/n1", "bob")] = 200
            self.target.served[("GET", "/notes/n1", who)] = 429
            cell = self.cell("GET /notes/{id}", "bob", "alice")
            code, result = self.check(cell=cell)
            self.assertEqual((code, result["reproduced"], result["completed"]), (0, False, False), who)
            self.assertIn("rate-limited", result["reason"])


class CheckOwnerStep(NotesApi):
    """`check` of a write cell: the owner's own write comes last and is evidence only, so a guard that refuses it must not take away
    what the actor's request already proved; and `--body` reaches the actor's request."""
    check = WriteChecks.check

    def refuse_after_the_actor(self, code=125):
        original = self.target.answer

        def answer(method, path, role):
            status = original(method, path, role)
            if (method, role) == ("DELETE", "bob"):
                self.target.exit_for["mutate"] = code            # the owner's own write that follows is refused by the guard
            return status
        self.target.answer = answer

    def test_check_keeps_reproduced_when_the_guard_refuses_the_owner_step(self):
        self.target.served[("DELETE", "/notes/n1", "bob")] = 204
        self.refuse_after_the_actor()
        code, result = self.check("--writes")
        self.assertEqual(code, 0, result)
        self.assertIs(result["reproduced"], True)
        self.assertIs(result["completed"], True)
        self.assertEqual((result["actor_status"], result["owner_status"], result["existence_status"]), (204, None, 200))
        self.assertIn("owner", result["owner_note"])
        self.assertIn("125", result["owner_note"])                             # why the owner step did not run
        self.assertNotIn("reason", result)

    def test_check_that_did_not_reproduce_is_also_complete_when_the_owner_step_is_refused(self):
        self.target.served[("DELETE", "/notes/n1", "bob")] = 403
        self.refuse_after_the_actor()
        code, result = self.check("--writes")
        self.assertEqual((code, result["reproduced"], result["completed"]), (0, False, True), result)
        self.assertIn("owner_note", result)

    def test_check_without_a_refusal_has_no_owner_note(self):
        self.target.served[("DELETE", "/notes/n1", "bob")] = 204
        code, result = self.check("--writes")
        self.assertEqual((code, result["reproduced"], result["completed"]), (0, True, True))
        self.assertNotIn("owner_note", result)

    def test_a_guard_refusal_of_the_actor_step_still_ends_the_check_with_its_code(self):
        self.target.exit_for["mutate"] = 125
        code, result = self.check("--writes")
        self.assertEqual(code, 125, result)
        self.assertEqual((result["reproduced"], result["completed"]), (False, False))
        self.assertNotIn("owner_note", result)

    def test_check_sends_the_body_with_the_actor_and_none_with_the_existence_read(self):
        path = self.run_dir / "bodies" / "note.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text((WRITE_FIXTURES / "body-note.json").read_text(encoding="utf-8"), encoding="utf-8")
        cell = self.cell("PUT /notes/{id}", "bob", "alice")
        self.target.served[("PUT", "/notes/n1", "bob")] = 200
        code, result = self.check("--writes", "--body", "PUT /notes/{id}=%s" % path, cell=cell)
        self.assertEqual(code, 0, result)
        self.assertTrue(result["reproduced"])
        texts = {(c["method"], c["role"]): c["text"] for c in self.target.calls}
        body = json.dumps(json.loads(path.read_text(encoding="utf-8")), separators=(",", ":"))
        self.assertNotIn("Content-Type", texts[("GET", "alice")])                 # the existence read has no body
        self.assertIn(body, texts[("PUT", "bob")])                                # the actor's write carries it
        self.assertIn(body, texts[("PUT", "alice")])                              # and so does the owner's own, last
        code, result = self.check("--writes", cell=cell)                          # without --body the PUT goes out empty
        self.assertEqual(code, 0, result)
        self.assertNotIn("Content-Type", [c["text"] for c in self.target.calls if (c["method"], c["role"]) == ("PUT", "bob")][-1])


class Bodies(NotesApi):
    """`--body OPERATION_ID=FILE`: a write cell is sent with the body, and a rejection as invalid says to give one."""

    def body_file(self, name="note.json", text=None):
        path = self.run_dir / "bodies" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text if text is not None else (WRITE_FIXTURES / "body-note.json").read_text(encoding="utf-8"), encoding="utf-8")
        return path

    def put_cell(self, actor, owner="alice"):
        return self.cell("PUT /notes/{id}", actor, owner)

    def test_a_write_cell_uses_the_given_body_and_the_gate_still_refuses_a_literal_credential(self):
        path = self.body_file()
        code, summary = self.run_cells("--writes", "--cell", self.put_cell("bob"), "--body", "PUT /notes/{id}=%s" % path)
        self.assertEqual(code, 0, summary)
        puts = self.sent("PUT", "/notes/n1")
        self.assertEqual([c["role"] for c in puts], ["bob", "alice"])
        for call in puts:
            self.assertIn('Content-Type: application/json\n{"text":"hello from the demo notes API"}\nHTTP *', call["text"])
            self.assertEqual(api_cmd.check_hurl(call["text"]), "mutate")
        self.assertEqual([c for c in self.target.calls if c["method"] == "GET"][0]["text"].count("Content-Type"), 0)
        self.target.calls.clear()
        literal = "Bearer " + "abcdefghijklmnopqrstuvwxyz" + "0123456789"
        bad = self.body_file("bad.json", json.dumps({"text": "Authorization: " + literal}))
        code, out = self.run_cells("--writes", "--cell", self.put_cell("bob"), "--body", "PUT /notes/{id}=%s" % bad)
        self.assertEqual(code, 4, out)
        self.assertEqual(self.target.calls, [])
        secret = self.body_file("secret.json", json.dumps({"text": TOKENS["DEEP_QA_BOB_TOKEN"]}))
        code, out = self.run_cells("--writes", "--cell", self.put_cell("bob"), "--body", "PUT /notes/{id}=%s" % secret)
        self.assertEqual(code, 4, out)
        self.assertEqual(self.target.calls, [])
        for text in (out if isinstance(out, str) else json.dumps(out), sys.stderr.getvalue()):
            self.assertNotIn(literal, text)
            self.assertNotIn(TOKENS["DEEP_QA_BOB_TOKEN"], text)

    def test_a_body_is_a_json_file_in_the_run_folder_for_a_write_operation(self):
        outside = self.root / "outside.json"
        outside.write_text('{"text": "x"}', encoding="utf-8")
        inside = self.body_file()
        notjson = self.body_file("text.json", "not json")
        code, out = self.run_cells("--writes", "--cell", self.put_cell("bob"), "--body", "PUT /notes/{id}=%s" % inside)   # the good case
        self.assertEqual(code, 0, out)
        self.seed_owners()
        self.target.calls.clear()
        cases = ["PUT /notes/{id}=%s" % outside,                                    # not in the run folder
                 "PUT /notes/{id}=%s" % notjson,                                    # not JSON
                 "PUT /notes/{id}=%s" % (self.run_dir / "bodies/missing.json"),
                 "GET /notes/{id}=%s" % inside,                                     # a read has no body
                 "PATCH /notes/{id}=%s" % inside,                                   # not an operation of the matrix
                 "no-equals-sign"]
        for item in cases:
            self.target.calls.clear()
            code, out = self.run_cells("--writes", "--body", item)
            self.assertEqual(code, 2, (item, out))
            self.assertEqual(self.target.calls, [])
        code, _ = self.run_cells("--body", "PUT /notes/{id}=%s" % inside, "--body", "PUT /notes/{id}=%s" % inside)
        self.assertEqual(code, 2)                                                   # one body per operation

    def inputs_file(self, name="note.json", text=None, folder="inputs"):
        """A body file under `.deep-qa/<folder>/`: `inputs` is where `remote.py put` leaves a file of the controller."""
        path = self.root / ".deep-qa" / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if text is not None else (WRITE_FIXTURES / "body-note.json").read_text(encoding="utf-8"), encoding="utf-8")
        return path

    def test_a_body_file_in_the_inputs_folder_is_accepted(self):                    # plan 6, R9: `remote.py put` fills this folder
        path = self.inputs_file()
        for value in (str(path), ".deep-qa/inputs/note.json"):                       # absolute, and relative to the project as `put` prints it
            self.target.calls.clear()
            self.seed_owners()
            code, summary = self.run_cells("--writes", "--cell", self.put_cell("bob"), "--body", "PUT /notes/{id}=%s" % value)
            self.assertEqual(code, 0, summary)
            puts = self.sent("PUT", "/notes/n1")
            self.assertEqual([c["role"] for c in puts], ["bob", "alice"], value)
            for call in puts:
                self.assertIn('Content-Type: application/json\n{"text":"hello from the demo notes API"}\nHTTP *', call["text"])
        bad = self.inputs_file("secret.json", json.dumps({"text": TOKENS["DEEP_QA_BOB_TOKEN"]}))     # every other check stays
        self.target.calls.clear()
        code, out = self.run_cells("--writes", "--cell", self.put_cell("bob"), "--body", "PUT /notes/{id}=%s" % bad)
        self.assertEqual(code, 4, out)
        self.assertEqual(self.target.calls, [])
        text = self.inputs_file("text.json", "not json")
        self.assertEqual(self.run_cells("--writes", "--body", "PUT /notes/{id}=%s" % text)[0], 2)

    def test_a_body_file_elsewhere_is_still_refused(self):
        elsewhere = self.inputs_file("note.json", folder="other")                    # inside the project, outside both folders
        nested = self.inputs_file("deeper/note.json")                                # `inputs/` holds files directly, not folders of them
        for path in (elsewhere, nested, self.root / "outside.json"):
            if not path.exists():
                path.write_text('{"text": "x"}', encoding="utf-8")
            sys.stderr.truncate(0)
            sys.stderr.seek(0)
            code, out = self.run_cells("--writes", "--cell", self.put_cell("bob"), "--body", "PUT /notes/{id}=%s" % path)
            self.assertEqual(code, 2, (path, out))
            self.assertEqual(self.target.calls, [])
            message = sys.stderr.getvalue()
            self.assertIn("run folder", message)                                     # the error names both folders
            self.assertIn(".deep-qa/inputs/", message)

    def test_a_link_out_of_the_inputs_folder_is_refused(self):
        outside = self.root / "outside.json"
        outside.write_text('{"text": "x"}', encoding="utf-8")
        link = self.root / ".deep-qa/inputs/link.json"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(outside)
        code, out = self.run_cells("--writes", "--cell", self.put_cell("bob"), "--body", "PUT /notes/{id}=%s" % link)
        self.assertEqual(code, 2, out)
        self.assertEqual(self.target.calls, [])
        self.assertIn(".deep-qa/inputs/", sys.stderr.getvalue())
        folder_link = self.root / ".deep-qa/inputs/folder"                           # a linked folder does not smuggle a file in either
        folder_link.symlink_to(self.root / "api")
        (self.root / "api/body.json").write_text('{"text": "x"}', encoding="utf-8")
        code, out = self.run_cells("--writes", "--cell", self.put_cell("bob"), "--body", "PUT /notes/{id}=%s" % (folder_link / "body.json"))
        self.assertEqual(code, 2, out)
        self.assertEqual(self.target.calls, [])

    def test_a_400_owner_cell_without_a_body_says_to_give_one(self):
        self.target.served[("PUT", "/notes/n1", "alice")] = 400
        code, summary = self.run_cells("--writes", "--cell", self.put_cell("alice"))
        self.assertEqual(code, 0, summary)
        row = self.rows(cell=self.put_cell("alice"))[0]
        self.assertEqual(row["outcome"], "inconclusive")
        self.assertIn("rejected as invalid", row["reason"])
        self.assertIn("--body", row["reason"])
        self.own("alice", "GET /notes/{id}", "n1")
        self.target.served[("PUT", "/notes/n1", "alice")] = 422
        self.run_cells("--writes", "--cell", self.put_cell("alice"))
        self.assertIn("--body", self.rows(cell=self.put_cell("alice"))[0]["reason"])
        self.own("alice", "GET /notes/{id}", "n1")                                  # with a body the hint is not given again
        self.body_file()
        self.run_cells("--writes", "--cell", self.put_cell("alice"), "--body", "PUT /notes/{id}=%s" % (self.run_dir / "bodies/note.json"))
        self.assertNotIn("--body", self.rows(cell=self.put_cell("alice"))[0]["reason"])

    def test_a_foreign_write_rejected_as_invalid_without_a_body_is_not_a_denial(self):
        self.target.served[("PUT", "/notes/n1", "bob")] = 422                       # validation may run before the access check
        code, summary = self.run_cells("--writes", "--cell", self.put_cell("bob"))
        self.assertEqual(code, 0, summary)
        row = self.rows(cell=self.put_cell("bob"))[0]
        self.assertEqual(row["outcome"], "inconclusive", row)
        self.assertIn("--body", row["reason"])


class BodyHint(NotesApi):
    """The hint "give a body with `--body`" is for an operation that takes one: a DELETE (no requestBody in the document) answered 422
    says nothing about a missing body."""

    def operation_rows(self):
        return {r["id"]: r for r in self.matrix()["operations"]}

    def test_the_matrix_records_which_operations_declare_a_body(self):
        rows = self.operation_rows()
        self.assertEqual({k: r["body"] for k, r in rows.items()},
                         {"GET /notes/{id}": False, "PUT /notes/{id}": True, "DELETE /notes/{id}": False, "DELETE /drafts/{id}": False})
        document = json.loads((WRITE_FIXTURES / "openapi.json").read_text(encoding="utf-8"))
        document["paths"]["/notes/{id}"]["delete"]["parameters"] = [{"name": "payload", "in": "body", "schema": {"type": "object"}}]
        document["paths"]["/drafts/{id}"]["delete"]["parameters"] = [{"name": "tag", "in": "query", "schema": {"type": "string"}}]
        by_id = {r["id"]: r["body"] for r in role_matrix.operations_of(document)[0]}
        self.assertTrue(by_id["DELETE /notes/{id}"])                          # an OpenAPI 2 style body parameter counts
        self.assertFalse(by_id["DELETE /drafts/{id}"])                        # a query parameter does not

    def test_a_foreign_delete_answered_422_without_a_body_is_not_told_to_give_one(self):
        self.target.served[("DELETE", "/notes/n1", "bob")] = 422
        code, summary = self.run_group("bob")
        self.assertEqual(code, 0, summary)
        row = self.rows(cell=self.delete_cell("bob"))[0]
        self.assertNotIn("--body", row["reason"])
        self.assertEqual(row["outcome"], "inconclusive", row)                   # validation may run before the access check
        self.assertIn("before deciding access (HTTP 422)", row["reason"])
        self.assertIn("not a denial", row["reason"])
        self.assertIn("check the route by hand", row["reason"])

    def test_a_write_with_no_body_answered_400_or_422_is_never_ok_and_never_a_leak(self):
        deny = {"actor": "bob", "owner": "alice", "expect": "deny"}
        for status in (400, 422):
            for takes in (True, False):
                outcome, reason = role_matrix.judge_write(deny, status, 200, True, needs_body=takes, no_body=True)
                self.assertEqual(outcome, "inconclusive", (status, takes))
                self.assertEqual("--body" in reason, takes, (status, takes, reason))
        self.assertEqual(role_matrix.judge_write(deny, 422, 200, True, no_body=False)[0], "ok")   # a body was sent: as before
        # the contract: `needs_body` only picks the wording of a no-body rejection, so on its own (a body was sent) it changes nothing
        self.assertEqual(role_matrix.judge_write(deny, 422, 200, True, needs_body=True, no_body=False)[0], "ok")
        self.assertIn("needs_body", role_matrix.judge_write.__doc__)
        self.assertIn("only when `no_body`", role_matrix.judge_write.__doc__)

    def test_an_owner_delete_answered_422_does_not_ask_for_a_body_either(self):
        self.target.served[("DELETE", "/notes/n1", "alice")] = 422
        code, summary = self.run_group("bob")
        self.assertEqual(code, 0, summary)
        row = self.rows(cell=self.delete_cell("alice"))[0]
        self.assertEqual(row["outcome"], "inconclusive")
        self.assertNotIn("--body", row["reason"])
        self.assertIn("HTTP 422", row["reason"])

    def test_a_write_that_declares_a_body_still_gets_the_hint(self):
        self.target.served[("PUT", "/notes/n1", "bob")] = 422
        code, summary = self.run_cells("--writes", "--cell", self.cell("PUT /notes/{id}", "bob", "alice"))
        self.assertEqual(code, 0, summary)
        self.assertIn("--body", self.rows(cell=self.cell("PUT /notes/{id}", "bob", "alice"))[0]["reason"])

    def test_a_matrix_written_before_the_key_falls_back_to_post_put_and_patch(self):
        path = role_matrix.matrix_path(self.run_dir)
        document = json.loads(path.read_text(encoding="utf-8"))
        for row in document["operations"]:
            del row["body"]
        path.write_text(json.dumps(document), encoding="utf-8")
        role_matrix.validate(json.loads(path.read_text(encoding="utf-8")))       # the key is optional
        self.target.served[("DELETE", "/notes/n1", "bob")] = 422
        self.target.served[("PUT", "/notes/n1", "bob")] = 422
        self.run_cells("--writes", "--cell", self.delete_cell("bob"))
        self.assertNotIn("--body", self.rows(cell=self.delete_cell("bob"))[0]["reason"])
        self.seed_owners()                                                       # the reset marked the owners stale
        self.run_cells("--writes", "--cell", self.cell("PUT /notes/{id}", "bob", "alice"))
        self.assertIn("--body", self.rows(cell=self.cell("PUT /notes/{id}", "bob", "alice"))[0]["reason"])

    def test_the_body_key_is_a_bool_when_present(self):
        document = self.matrix()
        document["operations"][0]["body"] = "yes"
        with self.assertRaises(role_matrix.Stop):
            role_matrix.validate(document)
        document["operations"][0]["body"] = True
        document["operations"][0]["extra"] = 1
        with self.assertRaises(role_matrix.Stop):
            role_matrix.validate(document)


class JudgingWrites(unittest.TestCase):
    """`judge_write`: a foreign write is judged only on an object that was there."""
    deny = {"actor": "bob", "owner": "alice", "expect": "deny"}

    def test_the_object_that_was_not_there_is_never_judged(self):
        for existence in (404, 410, 500, None):
            for status in (200, 204, 403, 404):
                outcome, reason = role_matrix.judge_write(self.deny, status, existence, True)
                self.assertEqual(outcome, "inconclusive", (existence, status))
                self.assertIn("gone before the request", reason)

    def test_a_live_object_decides_by_the_answer(self):
        table = {200: "leak", 204: "leak", 403: "ok", 401: "ok", 404: "ok", 410: "ok", 302: "ok", 500: "inconclusive"}
        for status, outcome in table.items():
            self.assertEqual(role_matrix.judge_write(self.deny, status, 200, True)[0], outcome, status)

    def test_without_an_existence_check_a_missing_object_is_never_a_denial(self):
        self.assertEqual(role_matrix.judge_write(self.deny, 404, None, False)[0], "inconclusive")
        self.assertEqual(role_matrix.judge_write(self.deny, 410, None, False)[0], "inconclusive")
        self.assertEqual(role_matrix.judge_write(self.deny, 403, None, False)[0], "ok")
        self.assertEqual(role_matrix.judge_write(self.deny, 204, None, False)[0], "leak")

    def test_a_cell_that_expects_allow_is_never_a_leak(self):
        allow = dict(self.deny, expect="allow")
        self.assertEqual(role_matrix.judge_write(allow, 204, 200, True)[0], "ok")
        self.assertEqual(role_matrix.judge_write(allow, 403, 200, True)[0], "inconclusive")


class Responses(unittest.TestCase):
    def test_hurl_response_reads_the_status_and_a_masked_excerpt(self):
        tmp = make_project(self, {})
        scrub = secrets_scrub.active(tmp)
        scrub.__enter__()
        self.addCleanup(scrub.__exit__, None, None, None)
        (tmp / "store").mkdir()
        (tmp / "store/b.txt").write_text("x" * 5000, encoding="utf-8")
        (tmp / "report.json").write_text(json.dumps([{"entries": [{"calls": [
            {"response": {"status": 302}}, {"response": {"status": 200, "body": "store/b.txt"}}]}]}]), encoding="utf-8")
        got = api_results.hurl_response(tmp)
        self.assertEqual((got["status"], len(got["excerpt"])), (200, 2000))
        for name in ("../report.json", os.sep + "body.txt", "store/none.txt", ""):
            (tmp / "report.json").write_text(json.dumps([{"entries": [{"calls": [
                {"response": {"status": 200, "body": name}}]}]}]), encoding="utf-8")
            self.assertEqual(api_results.hurl_response(tmp), {"status": 200, "excerpt": ""}, name)
        (tmp / "report.json").write_text("{", encoding="utf-8")
        self.assertEqual(api_results.hurl_response(tmp), {"status": None, "excerpt": ""})
        (tmp / "report.json").write_text(json.dumps([{"entries": [{"calls": [{"request": {}}]}]}]), encoding="utf-8")
        self.assertEqual(api_results.hurl_response(tmp)["status"], None)
        self.assertEqual(api_results.hurl_response(tmp / "missing"), {"status": None, "excerpt": ""})


NOTES_MODEL = FIXTURES / "app-model/notes-model.json"
DRAFT_PATH = ".deep-qa/runs/%s/api/openapi-from-model.json" % RUN


def drafted(**options):
    """The skeleton `app_model.py export-openapi` writes for the demo notes model, as text."""
    document, _counts = app_model.draft_openapi(json.loads(NOTES_MODEL.read_text(encoding="utf-8")), **options)
    return json.dumps(document)


class DraftedBuild(Project):
    """A matrix built from the skeleton of the app model (plan 6, B6): the label and the tester's claim travel with it."""
    extra_files = {".deep-qa/app-model.json": NOTES_MODEL.read_text(encoding="utf-8")}

    def export(self, *extra):
        r = run_main(app_model, "--root", str(self.root), "export-openapi", "--run", RUN, *extra, cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_role_matrix_build_accepts_the_exported_file_and_its_summary_says_drafted(self):
        self.export("--secure-all", "--public", "^/api/health$")
        summary = self.build(DRAFT_PATH)
        self.assertEqual((summary["spec"], summary["spec_security"]), ("drafted", "declared by the tester"))
        self.assertIn("no response schemas", " ".join(summary["spec_notes"]))
        self.assertIn("declared by the tester", " ".join(summary["spec_notes"]))
        self.assertEqual((summary["operations"], summary["collections_left_out"]), (4, 4))       # four rows with an id; notes, health, me and the collection
        matrix = self.matrix()
        self.assertEqual((matrix["spec_kind"], matrix["spec_security"]), ("drafted", "declared by the tester"))
        self.assertEqual(sorted(r["id"] for r in matrix["operations"]),
                         ["DELETE /api/notes/{id}", "GET /api/notes/{id}", "PATCH /api/notes/{id}", "POST /api/notes/{id}/share"])
        self.assertTrue(all(r["secured"] and r["body"] is False for r in matrix["operations"]))      # the draft declares no request body
        self.own("alice", "GET /api/notes/{id}", "n1")                                             # a later command keeps the label
        self.own("bob", "GET /api/notes/{id}", "n2")
        self.assertEqual(self.matrix()["spec_kind"], "drafted")
        self.assertEqual({c["expect"] for c in self.matrix()["cells"] if c["actor"] != c["owner"]}, {"deny"})
        code, out, _err = self.cli("show", "--run", RUN)
        shown = json.loads(out)
        self.assertEqual((code, shown["spec"], shown["spec_security"]), (0, "drafted", "declared by the tester"))
        self.build("api/matrix.yaml")                                                               # a real spec afterwards: no label
        self.assertFalse({"spec_kind", "spec_security"} & set(self.matrix()))
        self.assertNotIn("spec", json.loads(self.cli("show", "--run", RUN)[1]))

    def test_a_draft_with_no_security_says_that_no_leak_can_be_found(self):
        self.export()
        summary = self.build(DRAFT_PATH)
        self.assertEqual((summary["spec"], summary["spec_security"]), ("drafted", "none"))
        self.assertIn("no leak can be found", " ".join(summary["spec_notes"]))
        self.assertIn("--secure-all", " ".join(summary["spec_notes"]))
        self.own("alice", "GET /api/notes/{id}", "n1")
        self.own("bob", "GET /api/notes/{id}", "n2")
        self.assertEqual({c["expect"] for c in self.matrix()["cells"]}, {"allow"})

    def write_draft(self, name, **changes):
        document = json.loads(drafted(secure_all=changes.pop("secure_all", False)))
        document.update(changes)
        (self.root / name).write_text(json.dumps(document), encoding="utf-8")
        return name

    def test_the_security_statement_is_derived_from_the_parsed_operations_and_not_from_the_files_text(self):       # plan 6, B5 (B6 minor)
        lying = self.write_draft("api/says-secured.json", **{"x-deep-qa-security": "declared by the tester"})       # no operation requires a credential
        summary = self.build(lying)
        self.assertEqual((summary["spec"], summary["spec_security"]), ("drafted", "none"))
        self.assertIn("no leak can be found", " ".join(summary["spec_notes"]))
        self.assertEqual(self.matrix()["spec_security"], "none")
        modest = self.write_draft("api/says-none.json", secure_all=True, **{"x-deep-qa-security": "none"})        # every operation requires one
        summary = self.build(modest)
        self.assertEqual((summary["spec"], summary["spec_security"]), ("drafted", "declared by the tester"))
        self.assertEqual(self.matrix()["spec_security"], "declared by the tester")

    def test_drafted_of_reads_the_secured_flags_of_the_rows_and_one_secured_row_is_enough(self):
        document = {"x-deep-qa-draft": True, "x-deep-qa-security": "whatever"}
        rows = [{"secured": False}, {"secured": True}]
        self.assertEqual(role_matrix.drafted_of(document, rows), {"spec_kind": "drafted", "spec_security": "declared by the tester"})
        self.assertEqual(role_matrix.drafted_of(document, [{"secured": False}])["spec_security"], "none")
        self.assertEqual(role_matrix.drafted_of(document, [])["spec_security"], "none")
        self.assertIsNone(role_matrix.drafted_of({"paths": {}}, rows))
        self.assertIsNone(role_matrix.drafted_of({"x-deep-qa-draft": "true"}, rows))
        self.assertIsNone(role_matrix.drafted_of([], rows))

    def test_the_two_value_sets_of_the_security_statement_are_one(self):                  # plan 6, B5 (B6 minor): a drift would drop the label silently
        self.assertEqual(set(role_matrix.DRAFT_SECURITY), set(api_results.DRAFT_SECURITY_NOTES))
        self.assertEqual(set(role_matrix.DRAFT_SECURITY), {app_model.DRAFT_SECURITY_TESTER, app_model.DRAFT_SECURITY_NONE})
        self.assertEqual(len(role_matrix.DRAFT_SECURITY), 2)

    def test_a_matrix_whose_spec_label_is_damaged_is_refused(self):
        self.export("--secure-all")
        self.build(DRAFT_PATH)
        for damage in ({"spec_kind": "real"}, {"spec_security": "everything"}, {"spec_security": None}):
            data = self.matrix()
            data.update(damage)
            self.write_matrix(data)
            self.assertEqual(self.cli("show", "--run", RUN)[0], 5, damage)
        data = self.matrix()
        del data["spec_security"]
        self.write_matrix(data)
        self.assertEqual(self.cli("show", "--run", RUN)[0], 5)                                      # one of the two keys alone


class DraftedRunning(Running):
    """Running and checking cells of a matrix built from the skeleton: every result says `drafted`."""
    spec = "api/draft.json"
    extra_files = {"api/draft.json": drafted(secure_all=True)}

    def seed_owners(self):
        self.own("alice", "GET /api/notes/{id}", "n1")
        self.own("bob", "GET /api/notes/{id}", "n2")

    def setUp(self):
        super().setUp()
        for role in ("alice", "bob", None):
            self.target.served[("GET", "/api/notes/n1", role)] = 200
            self.target.served[("GET", "/api/notes/n2", role)] = 200

    def test_the_run_summary_the_candidates_and_their_evidence_say_drafted(self):
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        self.assertEqual((summary["spec"], summary["spec_security"]), ("drafted", "declared by the tester"))
        self.assertIn("no response schemas", " ".join(summary["notes"]))
        found = self.candidates()
        self.assertEqual(len(found), 4)                                                              # bob and anonymous read alice's note, and the reverse
        document = json.loads((self.run_dir / "candidates/api-matrix.json").read_text(encoding="utf-8"))
        self.assertEqual(document["spec"], "drafted")
        for candidate in found:
            self.assertEqual(candidate["invocation"]["spec_kind"], "drafted")
            evidence = json.loads((self.run_dir / candidate["evidence"][0]).read_text(encoding="utf-8"))
            self.assertEqual((evidence["spec"], evidence["note"]), ("drafted", api_results.DRAFT_NOTE))
        replay = api_results.replay(found[0], run_dir=self.run_dir)
        self.assertEqual(replay["spec"], "drafted")                                                  # the repeat is labelled too
        out = io.StringIO()
        cell = self.cell("GET /api/notes/{id}", "bob", "alice")
        with contextlib.redirect_stdout(out):
            code = role_matrix.main(["--root", str(self.root), "check", "--run", RUN, "--base", BASE, "--cell", cell])
        result = json.loads(out.getvalue())
        self.assertEqual((code, result["reproduced"], result["spec"], result["spec_security"]), (0, True, "drafted", "declared by the tester"))

    def test_results_json_of_a_green_run_on_a_drafted_spec_still_says_drafted(self):               # plan 6, B5 (B6 minor)
        for path in ("/api/notes/n1", "/api/notes/n2"):
            for role in ("alice", "bob", None):
                self.target.served[("GET", path, role)] = 200 if (role, path) in (("alice", "/api/notes/n1"), ("bob", "/api/notes/n2")) else 403
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        self.assertEqual(self.candidates(), [])                                                    # nothing leaked: the run is green
        results = self.results()
        self.assertEqual((results["spec"], results["spec_security"]), ("drafted", "declared by the tester"))
        self.assertEqual(results["schema"], "deep-qa/role-matrix-results@1")
        self.assertFalse({"spec_kind", "spec_notes"} & set(results))                              # the same two keys the other outputs carry, no more

    def test_a_candidate_on_a_drafted_spec_says_that_the_security_requirement_is_the_testers_claim(self):
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        found = self.candidates()
        self.assertEqual({c["oracle"] for c in found}, {"bola", "ignored-auth"})
        document = json.loads((self.run_dir / "candidates/api-matrix.json").read_text(encoding="utf-8"))
        self.assertEqual((document["spec"], document["spec_security"]), ("drafted", "declared by the tester"))
        for candidate in found:                                        # read from the candidate or its evidence alone, not from the run summary
            self.assertEqual((candidate["invocation"]["spec_kind"], candidate["invocation"]["spec_security"]),
                             ("drafted", "declared by the tester"))
            evidence = json.loads((self.run_dir / candidate["evidence"][0]).read_text(encoding="utf-8"))
            self.assertEqual(evidence["spec_security"], "declared by the tester")
            self.assertIn("declared by the tester, not read from the app", evidence["security_note"])
            self.assertEqual(evidence["note"], api_results.DRAFT_NOTE)                           # the responses note stays
        replayed = api_results.replay(found[0], run_dir=self.run_dir)
        self.assertEqual((replayed["spec"], replayed["spec_security"]), ("drafted", "declared by the tester"))

    def test_matrix_candidates_carry_the_security_statement_only_for_a_drafted_spec(self):
        hit = {"cell": "M-0123abcd", "oracle": "ignored-auth", "operation": "GET /api/notes/{id}", "method": "GET", "path": "/api/notes/n1",
               "base": BASE, "actor": "anonymous", "owner": "alice", "owner_status": 200, "actor_status": 200, "owner_excerpt": "x", "actor_excerpt": "y"}
        out = api_results.matrix_candidates(self.run_dir, [hit], cells=1, spec_kind="drafted", spec_security="none")
        self.assertEqual((out["spec"], out["spec_security"]), ("drafted", "none"))
        evidence = json.loads((self.run_dir / out["candidates"][0]["evidence"][0]).read_text(encoding="utf-8"))
        self.assertIn("declares no security requirement", evidence["security_note"])
        for kwargs in ({}, {"spec_security": "declared by the tester"}):                           # no draft: no statement, whatever is passed
            out = api_results.matrix_candidates(self.run_dir, [hit], cells=1, **kwargs)
            self.assertFalse({"spec", "spec_security"} & set(out))
            self.assertNotIn("spec_security", out["candidates"][0]["invocation"])
        out = api_results.matrix_candidates(self.run_dir, [hit], cells=1, spec_kind="drafted", spec_security="anything")
        self.assertNotIn("spec_security", out)                                                     # an unknown statement is not copied

    def test_a_write_on_a_draft_has_no_body_so_a_422_is_never_told_to_give_one_and_is_never_a_denial(self):
        rows = {r["id"]: r for r in self.matrix()["operations"]}
        self.assertFalse(rows["PATCH /api/notes/{id}"]["body"])                      # the draft declares no requestBody: nothing takes one
        self.target.served[("PATCH", "/api/notes/n1", "bob")] = 422
        self.target.served[("PATCH", "/api/notes/n1", "alice")] = 422
        cell = self.cell("PATCH /api/notes/{id}", "bob", "alice")
        code, summary = self.run_cells("--writes", "--cell", cell)
        self.assertEqual(code, 0, summary)
        foreign = self.rows(cell=cell)[0]
        self.assertEqual(foreign["outcome"], "inconclusive", foreign)                  # validation may run before the access check
        self.assertIn("before deciding access (HTTP 422)", foreign["reason"])
        self.assertIn("check the route by hand", foreign["reason"])
        self.assertNotIn("--body", foreign["reason"])
        own = self.rows(cell=self.cell("PATCH /api/notes/{id}", "alice", "alice"))[0]
        self.assertEqual(own["outcome"], "inconclusive")
        self.assertIn("may not perform this operation, or the id is wrong", own["reason"])       # the owner's own cell: the generic reason, never the hint
        self.assertNotIn("--body", own["reason"])
        self.assertEqual(self.candidates(), [])


class LoginTokens(Running):
    """Plan 6, B5: the tokens of a run that logs in (a store and a recipe) reach the cells and the stale-token note."""

    def recipe(self, role, scheme):
        import common
        common.write_login(self.run_dir, role, {"path": "/api/users/login", "fields": ["email", "password"], "token_field": "token", "scheme": scheme})

    def test_the_scheme_word_of_the_recipe_is_used_by_matrix_cells(self):
        self.recipe("alice", "JWT")
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        by_role = {}
        for call in self.target.calls:
            by_role.setdefault(call["role"], set()).add([l for l in call["text"].splitlines() if l.startswith("Authorization")][0] if call["role"] else None)
        self.assertEqual(by_role["alice"], {"Authorization: JWT {{token}}"})
        self.assertEqual(by_role["bob"], {"Authorization: Bearer {{token}}"})                    # bob has no recipe
        self.assertEqual(by_role[None], {None})                                                  # anonymous carries none
        for call in self.target.calls:
            self.assertEqual(api_cmd.check_hurl(call["text"]), "observe")
            self.assertEqual(mask_text_keep_refs(call["text"]), call["text"])
        self.assertEqual(role_matrix.cell_request({"method": "GET", "path": "/orders/{id}", "params": ["id"]}, "1", "alice", scheme="JWT")[0].splitlines()[1],
                         "Authorization: JWT {{token}}")
        self.assertEqual(role_matrix.cell_request({"method": "GET", "path": "/orders/{id}", "params": ["id"]}, "1", "alice")[0].splitlines()[1],
                         "Authorization: Bearer {{token}}")

    def test_a_run_reads_the_tokens_from_the_run_store_when_the_environment_has_none(self):
        import common
        for name in ("DEEP_QA_ALICE_TOKEN", "DEEP_QA_BOB_TOKEN"):
            common.write_role_token(self.run_dir, name, TOKENS[name])
            os.environ.pop(name)
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        self.assertEqual({c["role"] for c in self.target.calls}, {"alice", "bob", None})
        self.assertTrue(summary["ran"])

    def test_a_run_without_a_token_anywhere_says_to_log_in(self):
        os.environ.pop("DEEP_QA_BOB_TOKEN")
        code, out = self.run_cells("--actors", "alice,bob")
        self.assertEqual(code, 2)
        self.assertEqual(self.target.calls, [])
        self.assertIn("login", sys.stderr.getvalue())

    def test_the_matrix_says_tokens_may_be_stale_when_every_cell_answered_401(self):
        note = "every cell answered 401: tokens may be stale: run `api_cmd.py login --all`"
        self.target.answer = lambda method, path, role: 401
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        self.assertIn(note, summary["notes"])
        self.target.answer = lambda method, path, role: 401 if role == "bob" else FakeTarget.answer(self.target, method, path, role)
        code, summary = self.run_cells()
        self.assertNotIn(note, summary["notes"])                                                 # one cell was served: the tokens work
        self.target.answer = lambda method, path, role: 401
        anonymous = next(c for c in self.matrix()["cells"] if c["actor"] == "anonymous")
        code, summary = self.run_cells("--cell", anonymous["id"])
        self.assertEqual(code, 0, summary)
        self.assertNotIn(note, summary["notes"])                                                 # a 401 to anonymous is the right answer, not a stale token


class Plain(Running):
    def test_a_matrix_from_a_real_spec_is_not_labelled(self):
        self.target.served[("GET", "/orders/1001", "bob")] = 200
        code, summary = self.run_cells()
        self.assertEqual(code, 0, summary)
        self.assertFalse({"spec", "spec_security", "spec_notes"} & set(summary))
        document = json.loads((self.run_dir / "candidates/api-matrix.json").read_text(encoding="utf-8"))
        self.assertNotIn("spec", document)
        self.assertTrue(document["candidates"])
        self.assertTrue(all("spec_kind" not in c["invocation"] for c in document["candidates"]))
        results = self.results()
        self.assertFalse({"spec", "spec_security"} & set(results))                          # a real spec: results.json carries no label


if __name__ == "__main__":
    unittest.main()
