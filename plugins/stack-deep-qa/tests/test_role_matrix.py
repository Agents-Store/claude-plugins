"""`role_matrix.py`: operations from an OpenAPI document, owners recorded by the agent, and the cells that derive from them.

No test here touches a real Docker engine: a YAML spec goes through a fake yq container that answers from the file's text."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from unittest import mock

from helpers import *  # noqa: F401,F403
import app_model
import role_matrix
import secrets_scrub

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

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": self.scope, "api/matrix.yaml": SPEC_YAML})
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

    def build(self, spec="api/matrix.yaml"):
        code, out, err = self.cli("build", "--run", RUN, "--spec", spec)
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


class Operations(Project):
    def test_operations_with_object_parameters_become_rows(self):      # path params only; collection routes skipped
        summary = self.build()
        rows = {r["id"]: r for r in self.matrix()["operations"]}
        self.assertEqual(sorted(rows), ["DELETE /orders/{id}", "GET /notes/{id}", "GET /orders/{id}", "GET /orders/{id}/invoice",
                                        "GET /products/{sku}", "GET /users/{userId}/orders/{orderId}"])
        self.assertEqual(rows["GET /orders/{id}"], {"id": "GET /orders/{id}", "method": "GET", "path": "/orders/{id}",
                                                    "params": ["id"], "secured": True})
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
        hand_edited["owners"] = [{"object": ORDER_OBJECT, "id": "a/b", "role": "alice"}]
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
        self.assertEqual(self.matrix()["owners"], [{"object": ORDER_OBJECT, "id": "2", "role": "alice"}])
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
        self.assertEqual(self.matrix()["owners"], [{"object": ORDER_OBJECT, "id": "1", "role": "alice"}])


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

    def test_the_file_is_the_documented_schema(self):
        matrix = self.matrix()
        self.assertEqual(list(matrix), ["schema", "operations", "roles", "owners", "cells"])
        self.assertEqual(matrix["schema"], "deep-qa/role-matrix@1")
        self.assertEqual(matrix["owners"], [{"object": ORDER_OBJECT, "id": "1", "role": "alice"}])
        self.assertEqual(stat_mode(self.run_dir / "api/matrix/matrix.json") & 0o022, 0)        # not writable by others
        self.assertEqual([p.name for p in (self.run_dir / "api/matrix").iterdir() if p.name != "matrix.json"], ["matrix.json.lock"])

    def test_an_unknown_version_or_shape_is_integrity_exit_5(self):
        good = self.matrix()
        edits = {
            "version": lambda m: m.update(schema="deep-qa/role-matrix@2"),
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
        path.write_text('{"schema": "deep-qa/role-matrix@1", "x": NaN}', encoding="utf-8")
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


if __name__ == "__main__":
    unittest.main()
