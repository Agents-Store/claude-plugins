from __future__ import annotations

import hashlib
import unittest

from helpers import *  # noqa: F401,F403  (puts the guard scripts on sys.path)
import paths
import qa_guard
import scope as scope_module
import scope_yaml
import targets
import tools
from scope import ScopeError, decide, draft_text, is_third_party, match_targets, parse_scope, public_view, validate_match

SCOPE = """version: 1
project: acme-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: local
    kind: host
    match: localhost
    env: local
    classes: [observe, mutate, active-scan, exploit]
  - id: staging
    kind: url
    match: https://staging.example.test/api
    env: staging
    classes: [observe, mutate, active-scan]
    ownership: {method: well-known, token: deep-qa-example-token}
  - id: prod
    kind: host
    match: shop.example.test
    env: production
    classes: [observe, mutate]
    rate: {rps: 1, burst: 2}
  - id: lab
    kind: cidr
    match: 192.0.2.0/24
    env: staging
    classes: [observe]
  - id: app
    kind: app
    match: com.example.shop
    env: local
    classes: [observe, mutate]
third_party:
  - https://cdn.example.test
roles:
  - name: admin
    username: ${DEEP_QA_ADMIN_USER}
    secret: ${DEEP_QA_ADMIN_PASSWORD}
"""
def ids(s, t): return [x.id for x in match_targets(s, t)]
def dec(s, t, c, owned=False, approved=False):
    return decide(s, t, c, ownership_ok=lambda x: owned, approval_ok=lambda x, k: approved)

class Matching(unittest.TestCase):
    def setUp(self): self.s = parse_scope(SCOPE, {})
    def test_url_target_matches_scheme_host_port_and_path_prefix(self):
        self.assertEqual(ids(self.s, "https://staging.example.test/api/orders?id=1"), ["staging"])
        self.assertEqual(ids(self.s, "https://STAGING.example.test./api"), ["staging"])
        self.assertEqual(ids(self.s, "https://staging.example.test:443/api"), ["staging"])
        for miss in ["https://staging.example.test/apix", "http://staging.example.test/api",
                     "https://staging.example.test:8443/api"]:
            self.assertEqual(ids(self.s, miss), [], miss)
    def test_userinfo_and_lookalike_hosts_do_not_match(self):         # Review Focus 1
        for t in ["https://staging.example.test@evil.example.test/api",
                  "https://evil.example.test/?u=https://staging.example.test/api",
                  "https://staging.example.test.evil.example.test/api", "https://xshop.example.test/"]:
            self.assertEqual((dec(self.s, t, "observe").verdict, dec(self.s, t, "observe").reason),
                             ("deny", "out-of-scope"), t)
        for t in ["https://shop.example.test\\@evil.example.test/", "https://shop.example.test /", "https://"]:
            self.assertEqual(dec(self.s, t, "observe").reason, "target-unparseable", t)
    def test_host_wildcard_matches_subdomains_only(self):
        s = parse_scope(SCOPE.replace("match: shop.example.test", "match: \"*.example.test\""), {})
        self.assertIn("prod", ids(s, "https://a.b.example.test/"))
        self.assertNotIn("prod", ids(s, "https://example.test/"))
    def test_a_wildcard_suffix_is_normalised_like_a_host(self):                   # ledger 95
        for match in ("*.Example.Test", "*.example.test.", "*.EXAMPLE.test"):
            s = parse_scope(SCOPE.replace("match: shop.example.test", "match: \"%s\"" % match), {})
            self.assertIn("prod", ids(s, "https://a.example.test/"), match)
            self.assertIn("prod", ids(s, "https://A.Example.Test./"), match)
            self.assertNotIn("prod", ids(s, "https://example.test/"), match)
            self.assertNotIn("prod", ids(s, "https://aexample.test/"), match)
            self.assertEqual([t.match for t in s.targets if t.id == "prod"], ["*.example.test"], match)
    def test_cidr_matches_ip_literals_only(self):
        self.assertEqual(ids(self.s, "http://192.0.2.10/"), ["lab"])
        self.assertEqual(ids(self.s, "http://198.51.100.1/"), [])
        s6 = parse_scope(SCOPE.replace("192.0.2.0/24", "2001:db8::/32"), {})
        self.assertEqual(ids(s6, "http://[2001:db8::1]/"), ["lab"])
    def test_non_network_kinds_match_exactly(self):
        self.assertEqual(ids(self.s, "app:com.example.shop"), ["app"])
        self.assertEqual(ids(self.s, "app:com.example.shop.evil"), [])

class MatchingHardening(unittest.TestCase):
    """Ways a client could reach a host the scope does not name (Review Focus 1)."""
    def setUp(self): self.s = parse_scope(SCOPE, {})
    def test_alternative_ip_spellings_never_match_a_hostname_or_are_unparseable(self):
        for t in ["http://3221225994/", "http://0xc000020a/", "http://0300.0.2.10/", "http://192.0.2.010/"]:
            self.assertEqual(dec(self.s, t, "observe").reason, "target-unparseable", t)
    def test_ipv4_mapped_ipv6_is_judged_as_the_ipv4_address(self):
        self.assertEqual(ids(self.s, "http://[::ffff:192.0.2.10]/"), ["lab"])
        self.assertEqual(ids(self.s, "http://[::ffff:198.51.100.1]/"), [])
    def test_dot_segments_and_encoded_separators_in_the_path_are_unparseable(self):
        for t in ["https://staging.example.test/api/../admin", "https://staging.example.test/api/%2e%2e/x",
                  "https://staging.example.test/api%2Fx", "https://staging.example.test/./api",
                  "https://staging.example.test/api/..;/admin", "https://staging.example.test/api/%252e%252e/admin",
                  "https://staging.example.test/api/x;y", "https://staging.example.test/api/a%25b"]:
            self.assertEqual(dec(self.s, t, "observe").reason, "target-unparseable", t)
    def test_host_and_percent_tricks_are_unparseable(self):
        for t in ["https://shop.example.test%2eevil.test/", "https://sh op.example.test/", "ftp://shop.example.test/",
                  "file:///tmp/outside.txt", "https://shop.example.test:99999/", "https://shop.example.test:0/",
                  "https://shop.example.test/ x", "", "app:", "https://[::1/"]:
            self.assertEqual(dec(self.s, t, "observe").reason, "target-unparseable", repr(t))
    def test_bare_hosts_and_ports(self):
        self.assertEqual(ids(self.s, "localhost"), ["local"])
        self.assertEqual(ids(self.s, "LOCALHOST:3000"), ["local"])
        self.assertEqual(ids(self.s, "shop.example.test"), ["prod"])
        for t in ["evil@shop.example.test", "shop.example.test/x", "shop.example.test:abc"]:
            self.assertEqual(dec(self.s, t, "observe").reason, "target-unparseable", t)
    def test_bot_matches_case_insensitively(self):
        s = parse_scope(SCOPE.replace("id: app\n    kind: app\n    match: com.example.shop",
                                      "id: app\n    kind: bot\n    match: \"@Acme_Bot\""), {})
        self.assertEqual(ids(s, "bot:@acme_bot"), ["app"])
        self.assertEqual(ids(s, "app:@acme_bot"), [])
    def test_third_party_origin_is_scheme_host_and_port(self):
        self.assertTrue(is_third_party(self.s, "https://cdn.example.test/a/b.js"))
        for t in ["http://cdn.example.test/", "https://cdn.example.test:8443/", "https://evil.example.test/",
                  "https://cdn.example.test@evil.example.test/"]:
            self.assertFalse(is_third_party(self.s, t), t)

class Decisions(unittest.TestCase):
    def setUp(self): self.s = parse_scope(SCOPE, {})
    def test_matrix(self):
        rows = [("https://staging.example.test/api", "observe", {}, "allow", "allowed"),
                ("http://localhost/", "exploit", {}, "deny", "capability-level"),
                ("http://localhost/", "active-scan", {}, "allow", "allowed"),
                ("https://staging.example.test/api", "active-scan", {}, "deny", "ownership-unproven"),
                ("https://staging.example.test/api", "active-scan", {"owned": True}, "allow", "allowed"),
                ("https://staging.example.test/api", "exploit", {"owned": True}, "deny", "class-not-allowed"),
                ("https://shop.example.test/", "observe", {}, "allow", "allowed"),
                ("https://shop.example.test/", "mutate", {}, "ask", "approval-required"),
                ("https://shop.example.test/", "mutate", {"approved": True}, "allow", "allowed"),
                ("https://shop.example.test/", "active-scan", {"owned": True, "approved": True}, "deny", "class-not-allowed"),
                ("https://cdn.example.test/lib.js", "observe", {}, "allow", "third-party-observe"),
                ("https://cdn.example.test/lib.js", "mutate", {}, "deny", "third-party-observe-only"),
                ("https://other.example.test/", "observe", {}, "deny", "out-of-scope"),
                ("http://localhost/", "fly", {}, "deny", "unknown-class")]
        for target, cls, kw, verdict, reason in rows:
            d = dec(self.s, target, cls, **kw)
            self.assertEqual((d.verdict, d.reason), (verdict, reason), (target, cls, kw))
    def test_exploit_needs_level_l2_and_ownership_off_local(self):
        s = parse_scope(SCOPE.replace("capability_level: L0", "capability_level: L2")
                        .replace("classes: [observe, mutate, active-scan]\n    ownership",
                                 "classes: [observe, mutate, active-scan, exploit]\n    ownership"), {})
        self.assertEqual(dec(s, "https://staging.example.test/api", "exploit").reason, "ownership-unproven")
        self.assertEqual(dec(s, "https://staging.example.test/api", "exploit", owned=True).verdict, "allow")
    def test_exploit_on_a_named_production_host_needs_proof_level_and_approval(self):    # R86
        s = parse_scope(SCOPE.replace("capability_level: L0", "capability_level: L2")
                        .replace("classes: [observe, mutate]\n    rate", "classes: [observe, exploit]\n    rate"), {})
        self.assertEqual(dec(s, "https://shop.example.test/", "exploit").reason, "ownership-unproven")
        d = dec(s, "https://shop.example.test/", "exploit", owned=True)
        self.assertEqual((d.verdict, d.reason), ("ask", "approval-required"))
        self.assertEqual(dec(s, "https://shop.example.test/", "exploit", owned=True, approved=True).verdict, "allow")
    def test_production_scans_need_a_named_host(self):
        s = parse_scope(SCOPE.replace("match: shop.example.test", 'match: "*.example.test"')
                        .replace("classes: [observe, mutate]\n    rate", "classes: [observe, mutate, active-scan]\n    rate"), {})
        d = dec(s, "https://a.example.test/", "active-scan", owned=True, approved=True)
        self.assertEqual((d.verdict, d.reason), ("deny", "production-needs-named-host"))
        self.assertEqual(dec(s, "https://a.example.test/", "mutate").reason, "approval-required")
        self.assertEqual(dec(s, "https://a.example.test/", "observe").verdict, "allow")
    def test_production_active_scan_needs_explicit_class_ownership_and_approval(self):
        s = parse_scope(SCOPE.replace("classes: [observe, mutate]\n    rate", "classes: [observe, active-scan]\n    rate"), {})
        self.assertEqual(dec(s, "https://shop.example.test/", "active-scan").reason, "ownership-unproven")
        self.assertEqual(dec(s, "https://shop.example.test/", "active-scan", owned=True).verdict, "ask")
        self.assertEqual(dec(s, "https://shop.example.test/", "active-scan", owned=True, approved=True).verdict, "allow")
    def test_load_is_never_allowed_on_production_and_always_needs_approval(self):
        s = parse_scope(SCOPE.replace("classes: [observe]", "classes: [observe, load]")
                        .replace("classes: [observe, mutate]\n    rate", "classes: [observe, load]\n    rate"), {})
        self.assertEqual(dec(s, "http://192.0.2.10/", "load").verdict, "ask")
        self.assertEqual(dec(s, "http://192.0.2.10/", "load", approved=True).verdict, "allow")
        self.assertEqual(dec(s, "https://shop.example.test/", "load", approved=True).reason, "load-on-production")
    def test_overlapping_targets_take_the_stricter_verdict(self):
        s = parse_scope(SCOPE.replace("third_party:", "  - id: wide\n    kind: host\n    match: \"*.example.test\"\n"
                                      "    env: staging\n    classes: [observe, mutate]\nthird_party:"), {})
        self.assertEqual(dec(s, "https://shop.example.test/", "mutate").verdict, "ask")
    def test_no_scope_denies_everything(self):
        self.assertEqual(dec(None, "http://localhost/", "observe").reason, "scope-missing")
    def test_decision_names_the_target_and_serialises(self):
        d = dec(self.s, "https://shop.example.test/", "mutate")
        self.assertEqual(d.to_json(), {"verdict": "ask", "reason": "approval-required",
                                       "target_id": "prod", "env": "production"})
        self.assertEqual(dec(self.s, "https://other.example.test/", "observe").to_json(),
                         {"verdict": "deny", "reason": "out-of-scope", "target_id": None, "env": None,
                          "detail": "no target covers it; tried local (host differs), staging (host differs), prod (host differs), lab (the host is not an IP address), app (a different kind of target)"})
    def test_a_failing_ownership_or_approval_callback_counts_as_not_proven(self):
        def boom(*a): raise RuntimeError("callback failed")
        d = decide(self.s, "https://staging.example.test/api", "active-scan", ownership_ok=boom, approval_ok=boom)
        self.assertEqual(d.reason, "ownership-unproven")
        d = decide(self.s, "https://shop.example.test/", "mutate", ownership_ok=boom, approval_ok=boom)
        self.assertEqual(d.verdict, "ask")

class Validation(unittest.TestCase):
    def test_structural_errors_raise_scope_error(self):
        for text in [SCOPE.replace("version: 1", "version: 2"), "version: 1\nproject: x\n", "- a\n", "a: [1, [2]]\n"]:
            with self.subTest(text=text[:20]), self.assertRaises(ScopeError):
                parse_scope(text, {})
    def test_more_structural_errors(self):
        for text in ["", "version: true\ntargets: [x]\n", SCOPE + "extra: 1\n",
                     SCOPE.replace("capability_level: L0", "capability_level: L9"),
                     SCOPE.replace("lease_budget_eur: 0", "lease_budget_eur: -1"),
                     SCOPE.replace("project: acme-shop", "project: 12"),
                     SCOPE.replace("third_party:\n  - https://cdn.example.test", "third_party: nope"),
                     SCOPE.replace("name: admin", "nick: admin"),
                     SCOPE.replace("username: ${DEEP_QA_ADMIN_USER}", "username: \"${A} and more\""),
                     "version: 1\ntargets: []\n", "version: 1\ntargets: 3\n"]:
            with self.subTest(text=text[:40]), self.assertRaises(ScopeError):
                parse_scope(text, {})
    def test_yaml_errors_are_reraised_with_the_line(self):
        with self.assertRaisesRegex(ScopeError, "line 2"):
            parse_scope("version: 1\ntargets: &anchor []\n", {})
    def test_bad_target_is_dropped_with_a_reason_and_the_rest_stays(self):     # Review Focus 2
        s = parse_scope(SCOPE.replace("env: local\n    classes: [observe, mutate, active-scan, exploit]",
                                      "env: prod\n    classes: [observe, mutate, active-scan, exploit]"), {})
        self.assertNotIn("local", [t.id for t in s.targets])
        self.assertIn("staging", [t.id for t in s.targets])
        self.assertTrue(any("local" in e and "env" in e for e in s.errors))
    def test_env_local_on_a_public_address_invalidates_the_scope(self):
        s = parse_scope(SCOPE.replace("match: localhost", "match: shop.example.com"), {})
        self.assertTrue(any("local" in e for e in s.errors), s.errors)
        self.assertNotIn("local", [t.id for t in s.targets])
    def test_other_per_target_problems_drop_only_that_target(self):
        cases = {
            "id: lab": "id: Lab_1", "kind: cidr": "kind: subnet", "192.0.2.0/24": "192.0.2.0/33",
            "rate: {rps: 1, burst: 2}": "rate: {rps: 0, burst: 2}",
            "token: deep-qa-example-token": "token: short",
            "method: well-known": "method: carrier-pigeon",
        }
        for old, new in cases.items():
            with self.subTest(new=new):
                s = parse_scope(SCOPE.replace(old, new), {})
                self.assertEqual(len(s.targets), 4, s.errors)
                self.assertEqual(len(s.errors), 1, s.errors)
                self.assertTrue(s.errors[0].startswith("targets["), s.errors)
    def test_malformed_matches_are_dropped_per_kind(self):
        bad = [("host", "http://shop.example.test"), ("host", "shop.example.test:80"), ("host", "*.*.example.test"),
               ("host", "*"), ("url", "shop.example.test"), ("url", "ftp://shop.example.test/"),
               ("url", "https://user:pw@shop.example.test/"), ("url", "https://shop.example.test/a?x=1"),
               ("url", "https://shop.example.test/a/../b"), ("cidr", "shop.example.test"), ("bot", "acme_bot"),
               ("app", "com example"), ("mcp", "a b"), ("cli", " ")]
        for kind, match in bad:
            with self.subTest(kind=kind, match=match):
                text = SCOPE.replace("id: app\n    kind: app\n    match: com.example.shop",
                                     "id: app\n    kind: %s\n    match: \"%s\"" % (kind, match))
                s = parse_scope(text, {})
                self.assertNotIn("app", [t.id for t in s.targets])
                self.assertTrue(any("malformed match" in e for e in s.errors), s.errors)
    def test_yes_and_on_are_not_booleans_so_they_fail_as_classes(self):       # Review Focus 2
        s = parse_scope(SCOPE.replace("classes: [observe]", "classes: [observe, on]"), {})
        self.assertTrue(any("unknown class 'on'" in e for e in s.errors))
    def test_credentials_must_be_variable_references(self):                  # Review Focus 2
        with self.assertRaisesRegex(ScopeError, r"roles\[0\]\.secret must be a `\$\{NAME\}` reference with an upper-case name, never a literal value"):
            parse_scope(SCOPE.replace("${DEEP_QA_ADMIN_PASSWORD}", "hunter2"), {})
    def test_a_lower_case_reference_gets_the_message_that_names_the_rule(self):      # M7 X18: `${qa_token}` is a reference but not an accepted one, and the old words called it a literal
        for value in ("${qa_token}", "hunter2"):
            with self.subTest(value=value):
                with self.assertRaises(ScopeError) as cm:
                    parse_scope(SCOPE.replace("${DEEP_QA_ADMIN_PASSWORD}", value), {})
                self.assertEqual(str(cm.exception), "roles[0].secret must be a `${NAME}` reference with an upper-case name, never a literal value")
        self.assertEqual(parse_scope(SCOPE.replace("${DEEP_QA_ADMIN_PASSWORD}", "${QA_TOKEN}"), {}).roles[0]["secret"], "${QA_TOKEN}")
    def test_role_value_with_a_trailing_newline_is_refused(self):              # triage 97
        text = SCOPE.replace("secret: ${DEEP_QA_ADMIN_PASSWORD}", 'secret: "${DEEP_QA_ADMIN_PASSWORD}\\n"')
        with self.assertRaises(ScopeError) as cm:
            parse_scope(text, {})
        self.assertIn("must be a `${NAME}` reference with an upper-case name", str(cm.exception))
    def test_match_variables_resolve_from_the_environment(self):
        text = SCOPE.replace("match: https://staging.example.test/api", "match: ${DEEP_QA_STAGING_URL}")
        s = parse_scope(text, {"DEEP_QA_STAGING_URL": "https://staging.example.test/api"})
        self.assertEqual(ids(s, "https://staging.example.test/api/x"), ["staging"])
        s2 = parse_scope(text, {})
        self.assertTrue(any("DEEP_QA_STAGING_URL is not set" in e for e in s2.errors))
        s3 = parse_scope(text, {"DEEP_QA_STAGING_URL": "${OTHER}"})
        self.assertTrue(any("malformed" in e for e in s3.errors))
    def test_bad_third_party_origin_is_dropped_with_a_reason(self):
        s = parse_scope(SCOPE.replace("  - https://cdn.example.test",
                                      "  - https://cdn.example.test\n  - ftp://x.example.test\n  - https://y.example.test/p"), {})
        self.assertEqual(s.third_party, ("https://cdn.example.test",))
        self.assertTrue(any(e.startswith("third_party[1]:") for e in s.errors), s.errors)
        self.assertTrue(any(e.startswith("third_party[2]:") for e in s.errors), s.errors)
    def test_duplicate_target_ids_and_sha256(self):
        with self.assertRaises(ScopeError):
            parse_scope(SCOPE.replace("id: lab", "id: app"), {})
        self.assertEqual(parse_scope(SCOPE, {}).sha256, hashlib.sha256(SCOPE.encode()).hexdigest())
    def test_defaults_and_normalised_fields(self):
        s = parse_scope(SCOPE, {})
        self.assertEqual((s.version, s.project, s.capability_level, s.lease_budget_eur), (1, "acme-shop", "L0", 0.0))
        by = {t.id: t for t in s.targets}
        self.assertEqual((by["local"].rate.rps, by["local"].rate.burst), (2.0, 5))
        self.assertEqual((by["prod"].rate.rps, by["prod"].rate.burst), (1.0, 2))
        self.assertEqual(by["staging"].ownership.method, "well-known")
        self.assertIsNone(by["local"].ownership)
        self.assertEqual(by["lab"].classes, ("observe",))
        minimal = parse_scope("version: 1\ntargets:\n  - id: a\n    kind: host\n    match: localhost\n    env: local\n    classes: [observe]\n", {})
        self.assertEqual((minimal.project, minimal.capability_level, minimal.third_party, minimal.roles), ("", "L0", (), ()))
    def test_public_view_keeps_role_values_as_references(self):
        view = public_view(parse_scope(SCOPE, {}))
        self.assertEqual(view["roles"], [{"name": "admin", "username": "${DEEP_QA_ADMIN_USER}",
                                          "secret": "${DEEP_QA_ADMIN_PASSWORD}"}])
        self.assertEqual(view["sha256"], hashlib.sha256(SCOPE.encode()).hexdigest())
        self.assertEqual(view["errors"], [])
        self.assertEqual(view["targets"][2]["rate"], {"rps": 1.0, "burst": 2})
        self.assertEqual(view["targets"][0]["classes"], ["observe", "mutate", "active-scan", "exploit"])

class LoadScope(unittest.TestCase):
    def test_absent_file_is_none_and_present_file_parses(self):
        from scope import load_scope
        root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        self.assertIsNone(load_scope(root / ".deep-qa/missing.yml", {}))
        s = load_scope(paths.scope_file(root), {})
        self.assertEqual(s.sha256, hashlib.sha256(SCOPE.encode()).hexdigest())
    def test_unreadable_text_fails_closed(self):
        from scope import load_scope
        root = make_project(self, {})
        (root / ".deep-qa").mkdir()
        (root / ".deep-qa/scope.yml").write_bytes(b"version: 1\n\xff\xfe\n")
        with self.assertRaises(ScopeError):
            load_scope(paths.scope_file(root), {})

class Draft(unittest.TestCase):
    def test_draft_parses_back_without_exploit_and_with_l0(self):
        surfaces = {"schema": "deep-qa/surfaces@1", "surfaces": [
            {"surface": "web", "framework": "nextjs", "path": "."},
            {"surface": "android", "framework": "expo", "path": "apps/mobile", "ids": {"android": "com.example.shop"}},
            {"surface": "telegram", "framework": "grammy", "path": "bot"}]}
        text = draft_text(surfaces)
        self.assertTrue(text.startswith("# Draft scope"))
        s = parse_scope(text, {})
        self.assertEqual(s.capability_level, "L0")
        self.assertIn(("host", "localhost", "local"), [(t.kind, t.match, t.env) for t in s.targets])
        self.assertIn(("app", "com.example.shop"), [(t.kind, t.match) for t in s.targets])
        self.assertTrue(all("exploit" not in t.classes for t in s.targets))
        self.assertTrue(any("DEEP_QA_BOT_USERNAME is not set" in e for e in s.errors))
    def test_draft_uses_the_project_name_and_placeholders_and_never_production(self):
        text = draft_text({"project": "acme-shop", "surfaces": [
            {"surface": "ios", "path": "."}, {"surface": "android", "path": "."}, {"surface": "cli", "path": "."},
            {"surface": "api", "path": "."}]})
        s = parse_scope(text, {"DEEP_QA_APP_ID": "com.example.shop", "DEEP_QA_CLI_NAME": "acme"})
        self.assertEqual([e for e in s.errors if "CHANGE-ME" not in e], [])        # the CLI's launch spec is still a placeholder: its target waits for the human
        self.assertEqual(len([e for e in s.errors if "CHANGE-ME" in e]), 2)
        self.assertEqual(s.project, "acme-shop")
        by = {t.id: t for t in s.targets}
        self.assertEqual(len(by), len(s.targets))
        self.assertEqual({t.kind for t in s.targets}, {"host", "app"})
        edited = parse_scope(text.replace("run: [CHANGE-ME]", "run: [acme]").replace("service: CHANGE-ME", "service: acme"),
                             {"DEEP_QA_APP_ID": "com.example.shop", "DEEP_QA_CLI_NAME": "acme"})
        self.assertEqual(edited.errors, ())
        self.assertEqual({t.kind for t in edited.targets}, {"host", "app", "cli"})
        self.assertEqual(sum(1 for t in s.targets if t.kind == "app"), 2)
        self.assertTrue(all(t.env == "local" for t in s.targets))
        self.assertEqual(draft_text({"surfaces": []}).count("project: my-project"), 1)
    def test_draft_header_documents_classes_envs_and_roles(self):
        head = draft_text({"surfaces": []}).split("version:")[0]
        for word in ["observe", "mutate", "active-scan", "exploit", "load", "local", "staging", "production",
                     ".deep-qa/scope.yml", "${QA_ADMIN_USER}", "DEEP_QA_ prefix"]:
            self.assertIn(word, head)
        self.assertNotIn("${DEEP_QA_", head)                                           # `remote.py secrets` refuses that prefix: the example names its roles without it

    def test_draft_writes_an_explicit_rate_on_local_targets_and_none_on_others(self):       # plan 6, T8 (60)
        text = draft_text({"project": "acme-shop", "surfaces": [
            {"surface": "web", "framework": "nextjs", "path": "."},
            {"surface": "android", "path": "apps/mobile", "ids": {"android": "com.example.shop"}},
            {"surface": "telegram", "framework": "grammy", "path": "bot"},
            {"surface": "cli", "path": ".", "ids": {"cli": "acme"}}]})
        s = parse_scope(text, {"DEEP_QA_BOT_USERNAME": "acme_bot", "DEEP_QA_CLI_NAME": "acme"})
        hosts = [t for t in s.targets if t.kind in ("host", "url")]
        self.assertEqual([t.id for t in hosts], ["local-host", "local-ip"])      # the web surface's host targets; the android loopback target is not drafted beside local-ip (row 1)
        for t in hosts:
            self.assertEqual((t.env, t.rate.rps, t.rate.burst), ("local", 5.0, 10), t.id)
        body = text.split("\nversion:")[1]
        self.assertEqual(body.count("rate: {rps: 5, burst: 10}\n"), 2)                 # written out, in the flow form, nowhere else
        self.assertEqual(body.count("rate:"), 2)
        for t in s.targets:
            if t.kind not in ("host", "url"):
                self.assertEqual((t.rate.rps, t.rate.burst), (2.0, 5), t.id)            # an app, a bot or a CLI is not a request target
        written = scope_yaml.loads(text)["targets"]
        self.assertEqual({t["kind"] for t in written if "rate" in t}, {"host"})        # L490: the draft names a rate on host targets only; it drafts no url target, and no app, bot or CLI carries the key
        self.assertEqual({t["kind"] for t in written if "rate" not in t}, {"app", "bot", "cli"})
        head = text.split("version:")[0]
        self.assertIn("raised to 10 a second at most", head)                            # the owner's ceiling, named where the human edits

    def test_a_rate_on_a_url_target_is_accepted_though_the_draft_never_writes_one(self):          # L490: the url half of `scope._RATE_KINDS`
        text = SCOPE.replace("    match: https://staging.example.test/api\n", "    match: https://staging.example.test/api\n    rate: {rps: 3, burst: 4}\n")
        s = parse_scope(text, {})
        self.assertEqual(s.errors, ())
        (staging,) = [t for t in s.targets if t.id == "staging"]
        self.assertEqual((staging.kind, staging.rate.rps, staging.rate.burst), ("url", 3.0, 4))

    def test_the_draft_with_its_rate_parses_back_and_the_default_stays_2_and_5(self):       # plan 6, T8 (60)
        text = draft_text({"project": "acme-shop", "surfaces": [{"surface": "web", "path": "."}, {"surface": "api", "path": "."}]})
        s = parse_scope(text, {})
        self.assertEqual(s.errors, ())
        self.assertEqual([(t.rate.rps, t.rate.burst) for t in s.targets], [(5.0, 10)] * 2)
        self.assertEqual(scope_yaml.loads(text)["targets"][0]["rate"], {"rps": 5, "burst": 10})
        bare = parse_scope(text.replace("    rate: {rps: 5, burst: 10}\n", ""), {})
        self.assertEqual([(t.rate.rps, t.rate.burst) for t in bare.targets], [(2.0, 5)] * 2)       # a target without a rate keeps the guard's default
        staging = parse_scope(text.replace("env: local", "env: staging"), {})                    # the human edits `env` and nothing else: the rate is theirs to lower
        self.assertEqual([t.env for t in staging.targets], ["staging"] * 2)

class AppTargets(unittest.TestCase):                                              # plan 4, task 6
    APP_OLD = "    match: com.example.shop\n    env: local\n    classes: [observe, mutate]\n"

    def scope_with(self, extra, hosts=()):
        text = SCOPE.replace(self.APP_OLD, "    match: com.example.shop\n    env: local\n    classes: [observe, mutate]\n" + extra)
        self.assertTrue(extra == "" or text != SCOPE)
        return parse_scope(text, {})

    def test_app_target_accepts_platform_and_backends_and_nothing_else(self):
        s = self.scope_with("    platform: android\n    backends: [https://shop.example.test, \"https://staging.example.test\"]\n")
        self.assertEqual(s.errors, ())
        app = next(t for t in s.targets if t.id == "app")
        self.assertEqual((app.platform, app.backends), ("android", ("https://shop.example.test", "https://staging.example.test")))
        self.assertEqual(next(t for t in s.targets if t.id == "app").classes, ("observe", "mutate"))
        ios = self.scope_with("    platform: ios\n")
        self.assertEqual((ios.errors, next(t for t in ios.targets if t.id == "app").platform), ((), "ios"))
        bare = self.scope_with("")
        self.assertEqual(next(t for t in bare.targets if t.id == "app").backends, ())
        slash = self.scope_with("    backends: [\"https://shop.example.test/\", \"https://staging.example.test:8443/\"]\n")
        self.assertEqual(slash.errors[:1], ("targets (app): backend https://staging.example.test:8443 is not covered by a url or host target of the scope",))
        self.assertEqual(next(t for t in self.scope_with("    backends: [\"https://shop.example.test/\"]\n").targets if t.id == "app").backends,
                         ("https://shop.example.test",))                       # an origin is stored without its trailing slash
        self.assertIsNone(next(t for t in bare.targets if t.id == "app").platform)
        self.assertEqual(next(t for t in self.scope_with("    backends: []\n").targets if t.id == "app").backends, ())
        for extra in ("    platform: windows\n", "    platform: Android\n", "    platform: [android]\n", "    platform: \"\"\n",
                      "    backends: https://shop.example.test\n", "    backends: [7]\n", "    backends: [\"\"]\n",
                      "    backends: [https://shop.example.test/path]\n", "    backends: [https://user@shop.example.test]\n",
                      "    backends: [\"https://shop.example.test?x=1\"]\n", "    backends: [ftp://shop.example.test]\n",
                      "    backends: [\"https://shop.example.test \"]\n", "    device: emulator-5554\n", "    serial: emulator-5554\n"):
            s = self.scope_with(extra)
            self.assertTrue(s.errors, extra)
            self.assertNotIn("app", [t.id for t in s.targets], extra)         # the target is dropped, and the scope is invalid
        for kind, match in (("host", "localhost"), ("url", "https://staging.example.test/api"), ("cidr", "192.0.2.0/24"), ("cli", "acme"), ("bot", "@acme_bot")):
            text = ("version: 1\ntargets:\n  - id: t\n    kind: %s\n    match: \"%s\"\n    env: local\n    classes: [observe]\n    platform: android\n" % (kind, match))
            self.assertTrue(parse_scope(text, {}).errors, kind)               # `platform` and `backends` belong to an app target only
            self.assertTrue(parse_scope(text.replace("platform: android", "backends: []"), {}).errors, kind)

    def test_a_backend_origin_must_be_covered_by_a_scope_target(self):
        ok = self.scope_with("    backends: [https://shop.example.test, https://staging.example.test, https://a.b.example.test]\n")
        self.assertTrue(ok.errors)                                              # a.b.example.test: no scope target covers it
        self.assertIn("a.b.example.test", " ".join(ok.errors))
        covered = self.scope_with("    backends: [https://shop.example.test, https://shop.example.test:8443, http://shop.example.test, wss://shop.example.test]\n")
        self.assertEqual(covered.errors, ())                                    # `prod` is a host target: any scheme and port
        wild = parse_scope(SCOPE.replace("match: shop.example.test", "match: \"*.example.test\"").replace(
            self.APP_OLD, self.APP_OLD + "    backends: [https://api.example.test]\n"), {})
        self.assertEqual(wild.errors, ())
        for backend in ("https://other.example.test", "https://shop.example.test.evil.test", "https://xshop.example.test", "https://192.0.2.10"):
            s = self.scope_with("    backends: [%s]\n" % backend)
            self.assertTrue(s.errors, backend)                                  # a cidr target covers a network, not a backend; a lookalike is no cover
            self.assertNotIn("app", [t.id for t in s.targets], backend)
        only_url = parse_scope(SCOPE.replace(self.APP_OLD, self.APP_OLD + "    backends: [https://staging.example.test]\n"), {})
        self.assertEqual(only_url.errors, ())                                   # the origin of a url target is covered whatever its path
        wrong_scheme = parse_scope(SCOPE.replace(self.APP_OLD, self.APP_OLD + "    backends: [http://staging.example.test]\n"), {})
        self.assertTrue(wrong_scheme.errors)                                    # but only the same scheme and port
        no_cover = parse_scope(SCOPE.replace("match: shop.example.test", "match: other.example.test").replace(
            self.APP_OLD, self.APP_OLD + "    backends: [https://shop.example.test]\n"), {})
        self.assertTrue(no_cover.errors)
        for kind_text in ("kind: app\n    match: com.example.other\n    env: local\n    classes: [observe]\n    backends: [http://localhost:3000]\n",):
            s = parse_scope(SCOPE.replace("kind: app\n    match: com.example.shop\n    env: local\n    classes: [observe, mutate]\n", kind_text), {})
            self.assertEqual(s.errors, ())                                      # a host target covers any port of its host
        self.assertTrue(self.scope_with("    backends: [\"${NOT_SET_HERE}\"]\n").errors)
        resolved = parse_scope(SCOPE.replace(self.APP_OLD, self.APP_OLD + "    backends: [\"${DEEP_QA_BACKEND}\"]\n"), {"DEEP_QA_BACKEND": "https://shop.example.test"})
        self.assertEqual((resolved.errors, next(t for t in resolved.targets if t.id == "app").backends), ((), ("https://shop.example.test",)))

    def test_the_public_view_of_an_app_target_carries_platform_and_backends(self):
        view = public_view(self.scope_with("    platform: android\n    backends: [https://shop.example.test]\n"))
        app = next(t for t in view["targets"] if t["id"] == "app")
        self.assertEqual((app["platform"], app["backends"]), ("android", ["https://shop.example.test"]))
        self.assertNotIn("platform", next(t for t in view["targets"] if t["id"] == "local"))

    def test_draft_writes_platform_and_the_loopback_host_target_for_android(self):   # the loopback target serves `mitmdump --listen-host`, not an `adb -s` serial (ruling PF-C5)
        text = draft_text({"project": "acme-shop", "surfaces": [
            {"surface": "android", "path": "apps/mobile", "ids": {"android": "com.example.shop"}}]})
        s = parse_scope(text, {})
        self.assertEqual(s.errors, ())
        by = {t.id: t for t in s.targets}
        loop = by["device-loopback"]
        self.assertEqual((loop.kind, loop.match, loop.env, loop.classes), ("host", "127.0.0.1", "local", ("observe", "mutate")))
        app = by["android-app"]
        self.assertEqual((app.kind, app.match, app.platform, app.backends), ("app", "com.example.shop", "android", ()))
        self.assertEqual(app.classes, ("observe", "mutate", "active-scan"))      # Monkey is an active scan of the user's own app (ruling PF-C4)
        self.assertNotIn("10.0.2.2", text)                                        # no emulator-host target: the device reaches the proxy through `adb reverse`
        self.assertIn("backends: []", text)
        self.assertEqual([t.id for t in s.targets if t.kind == "host"], ["device-loopback"])
        ios = parse_scope(draft_text({"surfaces": [{"surface": "ios", "path": ".", "ids": {"ios": "com.example.shop"}}]}), {})
        self.assertEqual(ios.errors, ())
        self.assertEqual([(t.platform, t.classes) for t in ios.targets], [("ios", ("observe", "mutate"))])
        self.assertEqual([t.id for t in ios.targets], ["ios-app"])                # iOS gets no loopback target
        both = parse_scope(draft_text({"surfaces": [{"surface": "web", "path": "."}, {"surface": "android", "path": ".", "ids": {"android": "com.example.shop"}}]}), {})
        self.assertEqual(both.errors, ())
        self.assertEqual(len({t.id for t in both.targets}), len(both.targets))

    def test_draft_for_web_and_android_has_no_loopback_target_and_the_scan_is_allowed(self):    # row 1: a weaker target on the same host cancelled every active scan
        surfaces = {"project": "acme-shop", "surfaces": [
            {"surface": "web", "path": "."}, {"surface": "android", "path": ".", "ids": {"android": "com.example.shop"}}]}
        s = parse_scope(draft_text(surfaces), {})
        self.assertEqual(s.errors, ())
        self.assertNotIn("device-loopback", [t.id for t in s.targets])
        for found in ("api", "mcp"):                                                        # the `local-ip` target is drafted for api and mcp as well
            other = parse_scope(draft_text({"surfaces": [{"surface": found, "path": "."}, {"surface": "android", "path": ".", "ids": {"android": "com.example.shop"}}]}), {})
            self.assertNotIn("device-loopback", [t.id for t in other.targets], found)
        for cls in ("observe", "mutate", "active-scan"):
            d = dec(s, "http://127.0.0.1/", cls)
            self.assertEqual((d.verdict, d.reason, d.target_id), ("allow", "allowed", "local-ip"), cls)

    def test_draft_for_android_alone_keeps_the_loopback_target(self):                         # row 1: with no `local-ip` target nothing else covers the capture proxy's address
        s = parse_scope(draft_text({"surfaces": [{"surface": "android", "path": ".", "ids": {"android": "com.example.shop"}}]}), {})
        (loop,) = [t for t in s.targets if t.id == "device-loopback"]
        self.assertEqual((loop.kind, loop.match, loop.classes), ("host", "127.0.0.1", ("observe", "mutate")))


class LaunchSpec(unittest.TestCase):                                              # plan 5, task 3: how an mcp server or a CLI is started
    def doc(self, kind="mcp", **fields):
        target = {"id": "t", "kind": kind, "match": "acme", "env": "local", "classes": ["observe", "mutate"]}
        target.update(fields)
        return scope_yaml.dumps({"version": 1, "targets": [target]})

    def parsed(self, kind="mcp", root=None, **fields):
        return parse_scope(self.doc(kind, **fields), {}, root)

    def target(self, kind="mcp", root=None, **fields):
        s = self.parsed(kind, root, **fields)
        self.assertEqual(s.errors, (), fields)
        self.assertEqual(len(s.targets), 1, fields)
        return s.targets[0]

    def refused(self, kind="mcp", root=None, **fields):
        s = self.parsed(kind, root, **fields)
        self.assertTrue(s.errors, fields)
        self.assertEqual(s.targets, (), fields)                                # the target is dropped, so the whole scope is invalid
        return " ".join(s.errors)

    def test_mcp_and_cli_targets_accept_run_transport_and_service_or_binary(self):
        a = self.target(run=["acme-server", "--stdio"], service="acme-mcp")
        self.assertEqual((a.run, a.transport, a.service, a.binary, a.port, a.path), (("acme-server", "--stdio"), "stdio", "acme-mcp", None, None, None))
        b = self.target(run=["node", "dist/server.js"], transport="stdio", binary="bin/acme")
        self.assertEqual((b.transport, b.service, b.binary), ("stdio", None, "bin/acme"))
        c = self.target("cli", run=["acme", "--help"], binary="dist/acme")
        self.assertEqual((c.run, c.binary, c.service, c.transport), (("acme", "--help"), "dist/acme", None, None))
        d = self.target("cli", run=["acme"], service="tool")
        self.assertEqual((d.service, d.binary), ("tool", None))
        none = self.target()                                                   # a target with no launch keys is still valid, as before
        self.assertEqual((none.run, none.service, none.binary, none.transport), ((), None, None, "stdio"))
        self.assertEqual(self.target("cli").transport, None)
        self.assertEqual(self.target(binary="./bin/acme", run=["acme"]).binary, "bin/acme")      # a leading `./` is dropped
        view = public_view(self.parsed(run=["acme", "--stdio"], service="acme-mcp"))["targets"][0]
        self.assertEqual((view["run"], view["service"], view["transport"], view["binary"]), (["acme", "--stdio"], "acme-mcp", "stdio", None))
        host = public_view(parse_scope(SCOPE, {}))["targets"][0]
        self.assertNotIn("run", host)
        verdict = decide(self.parsed(run=["acme"], service="s"), "mcp:acme", "observe", ownership_ok=lambda t: True, approval_ok=lambda t, c: True)
        self.assertEqual((verdict.verdict, verdict.target_id), ("allow", "t"))   # the guard still judges the target by its name only

    def test_launch_keys_belong_to_mcp_and_cli_targets_only(self):
        for kind, match in (("host", "localhost"), ("url", "https://staging.example.test/api"), ("cidr", "192.0.2.0/24"),
                            ("app", "com.example.shop"), ("bot", "@acme_bot")):
            for key, value in (("run", ["x"]), ("service", "s"), ("binary", "bin/x"), ("transport", "stdio"), ("port", 80), ("path", "/mcp")):
                with self.subTest(kind=kind, key=key):
                    text = scope_yaml.dumps({"version": 1, "targets": [{"id": "t", "kind": kind, "match": match, "env": "local",
                                                                       "classes": ["observe"], key: value}]})
                    s = parse_scope(text, {})
                    self.assertEqual(s.targets, ())
                    self.assertIn("%s belongs to an mcp or cli target only" % key, " ".join(s.errors))

    def test_run_must_be_plain_strings_with_no_shell_as_the_first_word(self):
        for run in (["sh", "-c", "x"], ["bash"], ["/bin/bash", "script"], ["/usr/bin/ENV", "bash"], ["env", "-i", "zsh"], ["sudo", "sh"],
                    ["C:\\tools\\cmd.exe"],
                    ["a" * 257], ["x"] * 33, [], "acme --stdio", ["acme", 8080], ["acme", True], ["acme", None], ["acme", ["b"]],
                    ["acme", "a\x00b"], ["acme", "a\nb"], ["acme", "a\rb"], ["acme", "a\x1bb"], ["acme", "a\u202eb"], ["acme", "a\u200bb"],
                    [""], ["-x"], ["--stdio"], ["acme", "CHANGE-ME"], ["acme-CHANGE-ME-x"]):
            with self.subTest(run=run):
                self.refused(run=run, service="s")
                self.refused("cli", run=run, binary="bin/x")
        for shell in sorted(tools.SHELLS):                                      # every shell tools knows, including the ones added later
            with self.subTest(shell=shell):
                self.refused(run=[shell], service="s")
                self.refused(run=["/usr/bin/" + shell, "x"], service="s")
        self.assertIn("a shell", self.refused(run=["bash"], service="s"))
        for run in (["python3", "-c", "print(1)"], ["python3", "-cprint(1)"], ["python", "-ic", "1"], ["python3", "-Ic", "1"], ["python3", "-W", "ignore", "-c", "1"],
                    ["python3", "-m", "pty"], ["python3", "-mpty"], ["busybox"], ["busybox", "sh"],
                    ["node", "-e", "1"], ["node", "--eval=1"], ["node", "--eval", "1"], ["node", "-pe", "1"], ["node", "-p", "1"], ["node", "-c", "x.js"],
                    ["nodejs", "-e", "1"], ["bun", "-e", "1"], ["perl", "-e", "1"], ["perl", "-E", "1"], ["perl", "-le", "1"], ["ruby", "-e", "1"],
                    ["php", "-r", "1"], ["lua", "-e", "1"], ["deno", "eval", "1"], ["Rscript", "-e", "1"], ["osascript", "-e", "1"], ["awk", "-e", "1"],
                    ["node", "--command=1"], ["env", "node", "-e", "1"], ["sudo", "python3", "-c", "x"], ["env", "-i", "FOO=1", "perl", "-e", "1"],
                    ["nice", "-n", "5", "ruby", "-e", "1"], ["env", "-S", "node -e 1"], ["/usr/bin/PERL", "-e", "1"]):
            with self.subTest(code_string=run):
                self.assertTrue(self.refused(run=run, service="s"))
        self.assertIn("command string", self.refused(run=["node", "-e", "1"], service="s"))
        self.assertIn("pty", self.refused(run=["python3", "-m", "pty"], service="s"))
        for run in (["server", "-c", "cfg.yml"], ["acme", "-c", "x"], ["acme", "a", "-c"], ["acme", "-e", "x", "-r", "y", "-p", "1"], ["acme", "--eval", "x"], ["acme", "--command=x"],
                    ["python3", "server.py", "-c", "cfg"], ["python3", "-m", "acme", "-c", "cfg"], ["python3", "-E", "server.py"], ["python3", "-W", "ignore", "server.py"],
                    ["python3", "-m", "acme.server"], ["node", "server.js", "-e", "x"], ["node", "--max-old-space-size=4096", "server.js"], ["node", "dist/eval.js"],
                    ["perl", "-Mcarp", "x.pl"], ["perl", "x.pl", "-e", "1"], ["ruby", "serve.rb", "-r", "x"], ["deno", "run", "x.ts"], ["php", "-S", "x"],
                    ["env", "server", "-c", "a"], ["sudo", "-u", "qa", "server", "-c", "a"], ["python3", "-I", "x.py"], ["awk", "-f", "prog.awk"],
                    ["server", "--lang", "node", "-e", "x"], ["acme", "--interpreter", "python3", "-c", "x"], ["acme", "bash", "-c", "x"]):   # an interpreter's name as an argument is no interpreter
            with self.subTest(allowed=run):
                self.assertEqual(self.target(run=run, service="s").run, tuple(run))
        boundary = self.target(run=["a" * 256] + ["x"] * 31, service="s")        # 32 words of 256 characters are the limits, and they pass
        self.assertEqual((len(boundary.run), len(boundary.run[0])), (32, 256))
        for run in (["acme", "--name", "a b"], ["acme", "--port", "8080"], ["acme", "--flag="], ["acme", ""], ["./bin/acme"],
                    ["acme", "-C", "dir"], ["shellcheck", "x.sh"], ["bashful"], ["python3", "-m", "acme"]):
            with self.subTest(ok=run):
                self.assertEqual(self.target(run=run, service="s").run, tuple(run))
        self.assertEqual(self.target(run=["acme", "${NOT_EXPANDED}"], service="s").run, ("acme", "${NOT_EXPANDED}"))   # run is data: no ${VAR} expansion

    def test_exactly_one_of_service_or_binary_when_run_is_present(self):
        self.assertIn("run needs a service or a binary", self.refused(run=["acme"]))
        self.assertIn("exclusive", self.refused(run=["acme"], service="s", binary="bin/acme"))
        self.assertIn("without run", self.refused(service="s"))                   # stdio, no run
        self.assertIn("without run", self.refused(binary="bin/x"))
        self.assertIn("without run", self.refused("cli", service="s"))
        for bad in ("Upper", "has space", "a/b", "", "-x", "a" * 64, "svc.name", 7, None, ["s"]):
            with self.subTest(service=bad):
                self.refused(run=["acme"], service=bad)
        self.assertEqual(self.target(run=["acme"], service="a_b-c9").service, "a_b-c9")
        self.assertEqual(self.target(run=["acme"], service="a" * 63).service, "a" * 63)

    def test_binary_must_stay_inside_the_project(self):
        for bad in ("../x", "/bin/x", "a/../b", "a/./b", "a//b", "a/", "a\\b", "..", ".", "", "~/x", "a b", "a:b", "a,b", "-x/y", "a/*", "a\x00b", "x" * 257,
                    "$HOME/x", "\u202ex", 7, ["a"]):
            with self.subTest(binary=bad):
                self.refused(run=["acme"], binary=bad)
        self.assertIn("not an absolute path", self.refused(run=["acme"], binary="/bin/x"))
        self.assertIn("`..`", self.refused(run=["acme"], binary="../x"))
        self.assertEqual(self.target(run=["acme"], binary=".venv/bin/acme-mcp").binary, ".venv/bin/acme-mcp")
        self.assertEqual(self.target(run=["acme"], binary="x" * 256).binary, "x" * 256)
        root = make_project(self, {"bin/real": "#!/bin/true\n", "bin/sub/tool": "x", "plain": "x"})
        (root / "bin/link").symlink_to("real")                                   # a link to a file inside the project
        (root / "linkdir").symlink_to("bin")                                     # a link to a folder: a link in the middle of the path
        (root / "outside").symlink_to("/usr/bin/true")
        self.assertEqual(self.target(root=root, run=["acme"], binary="bin/real").binary, "bin/real")
        self.assertEqual(self.target(root=root, run=["acme"], binary="bin/not-built-yet").binary, "bin/not-built-yet")   # a build may still make it
        for link in ("bin/link", "linkdir/real", "linkdir/sub/tool", "outside"):
            with self.subTest(link=link):
                self.assertIn("link", self.refused(root=root, run=["acme"], binary=link))
        self.assertIn("not a regular file", self.refused(root=root, run=["acme"], binary="bin"))
        self.assertIn("not a folder", self.refused(root=root, run=["acme"], binary="plain/x"))
        self.assertEqual(self.target(run=["acme"], binary="bin/link").binary, "bin/link")   # without a root only the text is judged: the runner checks again
        self.assertIsNone(targets.binary_problem(root, "bin/real", must_exist=True))
        self.assertEqual(targets.binary_problem(root, "bin/gone", must_exist=True), "the binary does not exist")
        self.assertIn("link", targets.binary_problem(root, "bin/link", must_exist=True))

    def test_the_guard_reads_the_scope_with_the_project_root_so_a_linked_binary_makes_it_invalid(self):
        root = make_project(self, {"bin/real": "x"})
        (root / "bin/link").symlink_to("real")
        (root / ".deep-qa").mkdir()
        text = self.doc(run=["acme"], binary="bin/real")
        (root / ".deep-qa/scope.yml").write_text(text, encoding="utf-8")
        self.assertEqual(qa_guard.load_state(root).status, "ok")
        (root / ".deep-qa/scope.yml").write_text(text.replace("bin/real", "bin/link"), encoding="utf-8")
        state = qa_guard.load_state(root)
        self.assertEqual(state.status, "invalid")
        self.assertIn("link", " ".join(state.errors))

    def test_transport_is_for_mcp_only_and_the_sentinel_is_refused(self):
        self.assertIn("mcp target only", self.refused("cli", run=["acme"], service="s", transport="stdio"))
        for bad in ("sse", "HTTP", "", None, 1, ["http"]):
            with self.subTest(transport=bad):
                self.refused(run=["acme"], service="s", transport=bad)
        for key, value in (("port", 8080), ("path", "/mcp")):
            self.assertIn("transport http only", self.refused(run=["acme"], service="s", **{key: value}))
        for fields in ({"run": ["CHANGE-ME"], "service": "s"}, {"run": ["acme", "CHANGE-ME"], "binary": "bin/x"}, {"run": ["acme"], "service": "CHANGE-ME"},
                       {"run": ["acme"], "binary": "CHANGE-ME"}, {"run": ["CHANGE-ME"], "service": "CHANGE-ME"}, {"transport": "http", "service": "CHANGE-ME", "port": 80}):
            for kind in ("mcp", "cli"):
                if kind == "cli" and "transport" in fields:
                    continue
                with self.subTest(kind=kind, fields=fields):
                    self.assertIn("CHANGE-ME", self.refused(kind, **fields))
        self.assertEqual(self.target(run=["change-me"], service="change-me").run, ("change-me",))    # only the exact placeholder is refused

    def test_an_http_mcp_target_names_a_service_a_port_and_a_path_and_needs_no_run(self):      # PF-11
        t = self.target(transport="http", service="acme-api", port=8080)
        self.assertEqual((t.transport, t.service, t.run, t.binary, t.port, t.path), ("http", "acme-api", (), None, 8080, "/mcp"))
        t = self.target(transport="http", service="acme-api", port=3000, path="/v1/mcp")
        self.assertEqual((t.port, t.path), (3000, "/v1/mcp"))
        t = self.target(transport="http", service="acme-api", port=1, path="/", run=["acme", "serve"])
        self.assertEqual((t.run, t.port, t.path), (("acme", "serve"), 1, "/"))      # run may start the server inside the service
        self.assertIn("service", self.refused(transport="http", port=80))
        self.assertIn("port", self.refused(transport="http", service="s"))
        self.assertIn("binary", self.refused(transport="http", service="s", port=80, binary="bin/x", run=["x"]))
        for port in (0, 65536, -1, "80", 80.5, True, None, [80]):
            with self.subTest(port=port):
                self.refused(transport="http", service="s", port=port)
        for path in ("mcp", "", "/a b", "/a/../b", "/a//b", "/a?x=1", "/a#f", "/%2e%2e", "/a;b", "/" + "a" * 128, 7, None):
            with self.subTest(path=path):
                self.refused(transport="http", service="s", port=80, path=path)
        self.assertIn("mcp", public_view(self.parsed(transport="http", service="s", port=80))["targets"][0]["path"])

    def test_validate_match_names_for_mcp_and_cli(self):
        for kind in ("mcp", "cli"):
            for ok in ("acme", "acme-mcp", "A.b_c-1", "a" * 64, "9", "_x", "a.", "a-"):
                self.assertIsNone(validate_match(kind, ok), (kind, ok))
            for bad in ("", "a/b", "../x", "/abs", ".", "..", "a b", "a" * 65, "a\\b", "a:b", "@scope/pkg", "a\x00", "a\n", "naïve", "a;b", "a$b", "a*",
                        "-x", "--x", "-", ".hidden", ".x"):               # a name goes into argv, labels and paths: it never starts with `-` or `.`
                self.assertIsNotNone(validate_match(kind, bad), (kind, bad))
        text = scope_yaml.dumps({"version": 1, "targets": [{"id": "t", "kind": "cli", "match": "a/b", "env": "local", "classes": ["observe"]}]})
        s = parse_scope(text, {})
        self.assertEqual(s.targets, ())
        self.assertIn("malformed match", s.errors[0])
        self.assertEqual(targets.validate_match, validate_match)                   # it lives in targets (ruling PF-34)

    def test_draft_for_an_http_mcp_target_also_covers_the_ssrf_canary_once(self):             # guard lane row 6
        route = {"surface": "mcp", "path": ".", "ids": {"mcp": "acme-mcp", "mcp_path": "/api/mcp"}}
        text = draft_text({"project": "acme-shop", "surfaces": [route, {"surface": "mcp", "path": "other", "ids": {"mcp": "second-mcp", "mcp_path": "/api/second"}}]})
        s = parse_scope(text.replace("service: CHANGE-ME", "service: acme").replace("port: CHANGE-ME", "port: 3000"), {})
        self.assertEqual(s.errors, ())
        canaries = [t for t in s.targets if t.id == "canary"]
        self.assertEqual(len(canaries), 1)
        (canary,) = canaries
        self.assertEqual((canary.kind, canary.match, canary.env, canary.classes), ("host", "deep-qa-canary", "local", ("observe", "active-scan")))
        self.assertEqual((canary.rate.rps, canary.rate.burst), (5.0, 10))                       # the draft's usual explicit rate
        self.assertIn("    rate: {rps: 5, burst: 10}\n", text.split("id: canary")[1])
        d = dec(s, "http://deep-qa-canary:6281/abc/canary-name", "observe")
        self.assertEqual((d.verdict, d.target_id), ("allow", "canary"))
        self.assertEqual(dec(s, "http://deep-qa-canary:6281/x", "active-scan").verdict, "allow")
        self.assertEqual(dec(s, "http://deep-qa-canary:6281/x", "mutate").verdict, "deny")

    def test_draft_for_an_mcp_surface_without_a_route_has_no_canary_target(self):
        for entry in ({"surface": "mcp", "path": ".", "ids": {"mcp": "acme-mcp"}}, {"surface": "mcp", "path": ".", "framework": "mcp-ts"},
                      {"surface": "web", "path": "."}, {"surface": "cli", "path": ".", "ids": {"cli": "acme"}}):
            text = draft_text({"surfaces": [entry]})
            self.assertNotIn("canary", text, entry)

    def test_draft_writes_an_mcp_target_with_placeholders_when_a_server_is_found(self):
        text = draft_text({"project": "acme-shop", "surfaces": [
            {"surface": "mcp", "framework": "mcp-ts", "path": ".", "ids": {"mcp": "acme-mcp"}},
            {"surface": "cli", "framework": "node-bin", "path": ".", "ids": {"cli": "acme"}}]})
        self.assertIn("    kind: mcp\n    match: acme-mcp\n    env: local\n    classes: [observe, mutate, active-scan]\n    run: [CHANGE-ME]\n    service: CHANGE-ME\n", text)
        self.assertIn("    kind: cli\n    match: acme\n    env: local\n    classes: [observe, mutate]\n    run: [CHANGE-ME]\n    service: CHANGE-ME\n", text)
        s = parse_scope(text, {})
        self.assertEqual({t.kind for t in s.targets}, {"host"})                   # both launch targets are unconfirmed: dropped, and the scope is invalid
        self.assertEqual(sum("CHANGE-ME" in e for e in s.errors), 4)               # run and service of each
        self.assertTrue(all(t.env == "local" and "exploit" not in t.classes for t in s.targets))
        edited = text.replace("run: [CHANGE-ME]", "run: [acme-server, --stdio]").replace("service: CHANGE-ME", "service: acme")
        done = parse_scope(edited, {})
        self.assertEqual(done.errors, ())
        by = {t.kind: t for t in done.targets}
        self.assertEqual((by["mcp"].match, by["mcp"].run, by["mcp"].service), ("acme-mcp", ("acme-server", "--stdio"), "acme"))
        self.assertEqual((by["cli"].match, by["cli"].service), ("acme", "acme"))
        for entry, placeholder in (({"surface": "mcp", "path": "."}, "${DEEP_QA_MCP_NAME}"), ({"surface": "cli", "path": "."}, "${DEEP_QA_CLI_NAME}")):
            self.assertIn("match: " + placeholder + "\n", draft_text({"surfaces": [entry]}))
        long = draft_text({"surfaces": [{"surface": "mcp", "path": ".", "ids": {"mcp": "a" * 65}}, {"surface": "cli", "path": ".", "ids": {"cli": "a/b"}}]})
        self.assertIn("match: ${DEEP_QA_MCP_NAME}", long)                          # a detected name the scope would refuse is not written
        self.assertIn("match: ${DEEP_QA_CLI_NAME}", long)
        twice = draft_text({"surfaces": [{"surface": "cli", "path": ".", "ids": {"cli": "acme"}, "framework": "click"},
                                         {"surface": "cli", "path": ".", "ids": {"cli": "acme"}, "framework": "python-scripts"},
                                         {"surface": "cli", "path": "other", "ids": {"cli": "acme"}}]})
        self.assertEqual(twice.count("kind: cli"), 1)                              # one target per name, however many entries found it
        self.assertIn("CHANGE-ME", text.split("targets:")[0])                      # the header says what to do with the placeholder

    def test_a_draft_placeholder_in_the_port_or_the_path_is_named(self):
        target = ("version: 1\ntargets:\n  - id: shop-mcp\n    kind: mcp\n    match: shop-mcp\n    env: local\n    classes: [observe]\n"
                  "    transport: http\n    service: web\n    port: %s\n    path: %s\n")
        for port, path, needle in (("CHANGE-ME", "/mcp", "port still holds CHANGE-ME"), ("8080", "/api/CHANGE-ME", "path still holds CHANGE-ME"),
                                   ("8080", "CHANGE-ME", "path still holds CHANGE-ME")):
            s = parse_scope(target % (port, path), {})
            self.assertEqual(s.targets, ())
            self.assertEqual(len(s.errors), 1, s.errors)
            self.assertIn("(shop-mcp)", s.errors[0])
            self.assertIn(needle, s.errors[0])
        s = parse_scope(target % ("0", "/mcp"), {})
        self.assertIn("port must be an integer from 1 to 65535", s.errors[0])               # a wrong port keeps its own message
        self.assertEqual(parse_scope(target % ("8080", "/mcp"), {}).errors, ())
        self.assertTrue(targets.valid_http_path("/mcp") and targets.valid_http_path("/"))
        for bad in ("mcp", "/a b", "//x", "/a/../b", "/CHANGE-ME", "", 5, None):
            self.assertFalse(targets.valid_http_path(bad), bad)

    def test_draft_for_a_bot_is_unchanged(self):
        text = draft_text({"project": "acme-shop", "surfaces": [{"surface": "telegram", "framework": "grammy", "path": "bot"}]})
        self.assertIn("  - id: telegram-bot\n    kind: bot\n    match: ${DEEP_QA_BOT_USERNAME}\n    env: local\n    classes: [observe, mutate]\n", text)
        self.assertEqual(text.split("targets:\n")[1], "  - id: telegram-bot\n    kind: bot\n    match: ${DEEP_QA_BOT_USERNAME}\n    env: local\n    classes: [observe, mutate]\n")
        self.assertNotIn("run:", text.split("targets:")[1])
        self.assertNotIn("service:", text.split("targets:")[1])
        s = parse_scope(text, {"DEEP_QA_BOT_USERNAME": "@acme_bot"})
        self.assertEqual((s.errors, [(t.kind, t.match, t.run) for t in s.targets]), ((), [("bot", "@acme_bot", ())]))
        self.assertTrue(any("DEEP_QA_BOT_USERNAME is not set" in e for e in parse_scope(text, {}).errors))

class Paths(unittest.TestCase):
    def test_locations_and_run_ids(self):
        root = make_project(self, {})
        self.assertEqual(paths.scope_file(root), root / ".deep-qa" / "scope.yml")
        self.assertEqual(paths.draft_file(root), root / ".deep-qa" / "scope.draft.yml")
        for fn, name in [(paths.approvals_dir, "approvals"), (paths.cache_dir, "cache"), (paths.runs_dir, "runs")]:
            self.assertEqual(fn(root), root / ".deep-qa" / name)
        self.assertEqual(paths.state_dir(root), root / paths.STATE_DIR)
        rid = paths.new_run_id(0, rand=lambda n: b"\xab\xcd"[:n])
        self.assertEqual(rid, "19700101-000000-abcd")
        self.assertRegex(paths.new_run_id(1798934400.0), paths.RUN_ID_RE)
        self.assertEqual(paths.run_dir(root, rid), root / ".deep-qa" / "runs" / rid)
    def test_hostile_run_ids_are_refused(self):                                # Review Focus 5
        root = make_project(self, {})
        for bad in ["../../x", "20260101-000000-abcd/..", "20260101-000000-abcd\n", "20260101-000000-ABCD",
                    "٢٠٢٦٠١٠١-000000-abcd", "", "..", "/tmp/outside"]:
            with self.subTest(run_id=bad), self.assertRaises(ValueError):
                paths.run_dir(root, bad)
    def test_id_patterns(self):
        for ok in ["a", "staging-1", "0abc"]:
            self.assertTrue(paths.ID_RE.fullmatch(ok), ok)
        for bad in ["", "-a", "A", "a/b", "a" * 64, "a b"]:
            self.assertFalse(paths.ID_RE.fullmatch(bad), bad)
        self.assertTrue(paths.FLOW_RE.fullmatch("login.v2_a-b"))
        self.assertFalse(paths.FLOW_RE.fullmatch("../x"))
        self.assertEqual(paths.SURFACES, ("web", "android", "ios", "api", "mcp", "cli", "telegram", "security"))

def two_targets(extra_a="", extra_b="", **kw):
    """A scope with two targets; `kw` overrides keys of both (kind, match, env)."""
    kind, match = kw.get("kind", "host"), kw.get("match", "127.0.0.1")
    a = ("  - id: weak\n    kind: %s\n    match: %s\n    env: local\n    classes: [observe, mutate]\n%s" % (kind, match, extra_a))
    b = ("  - id: strong\n    kind: %s\n    match: %s\n    env: local\n    classes: [observe, mutate, active-scan]\n%s" % (kind, match, extra_b))
    return "version: 1\nproject: acme-shop\ntargets:\n" + a + b


def doc_of(*entries):
    """A scope text from (id, kind, match, classes[, platform]) tuples, all `env: local`."""
    targets = []
    for tid, kind, match, classes, *platform in entries:
        targets.append({"id": tid, "kind": kind, "match": match, "env": "local", "classes": classes, **({"platform": platform[0]} if platform and platform[0] else {})})
    return scope_yaml.dumps({"version": 1, "project": "acme-shop", "targets": targets})


class Overlap(unittest.TestCase):                                                 # plan 6 pilots, guard lane rows 2 and 3
    def test_a_refusal_with_two_matching_targets_names_both_and_their_classes(self):
        s = parse_scope(two_targets(), {})
        d = dec(s, "http://127.0.0.1/", "active-scan")
        self.assertEqual((d.verdict, d.reason, d.target_id), ("deny", "class-not-allowed", "weak"))
        self.assertEqual(d.detail, "2 targets match; the strictest verdict wins: weak allows observe, mutate; strong allows observe, mutate, active-scan")
        self.assertEqual(d.to_json()["detail"], d.detail)

    def test_a_refusal_with_one_matching_target_has_no_detail(self):
        s = parse_scope(two_targets().replace("match: 127.0.0.1\n    env: local\n    classes: [observe, mutate, active-scan]", "match: 192.0.2.1\n    env: local\n    classes: [observe, mutate, active-scan]"), {})
        d = dec(s, "http://127.0.0.1/", "active-scan")
        self.assertEqual((d.verdict, d.reason, d.target_id, d.detail), ("deny", "class-not-allowed", "weak", None))
        self.assertNotIn("detail", d.to_json())

    def test_an_allow_and_another_reason_carry_no_overlap_detail(self):
        s = parse_scope(two_targets(), {})
        for cls in ("observe", "mutate"):
            d = dec(s, "http://127.0.0.1/", cls)
            self.assertEqual((d.verdict, d.detail), ("allow", None), cls)
        d = dec(s, "http://127.0.0.1/", "load")                                    # `load` is in neither target: class-not-allowed again, both named
        self.assertEqual((d.reason, d.detail is not None), ("class-not-allowed", True))
        self.assertEqual(dec(s, "http://127.0.0.2/", "observe").detail, "no target covers it; tried weak (host differs), strong (host differs)")       # out-of-scope: the other detail

    def test_overlap_warnings_name_a_pair_with_different_classes_and_the_refused_class(self):
        s = parse_scope(two_targets(), {})
        self.assertEqual(scope_module.overlap_warnings(s), [
            "targets weak and strong match the same address; the strictest verdict wins, so strong's classes that weak lacks (active-scan) are refused"])

    def test_overlap_warnings_for_url_targets_and_for_both_directions(self):
        url = parse_scope(two_targets(kind="url", match="http://127.0.0.1:8080/api"), {})
        self.assertEqual(len(scope_module.overlap_warnings(url)), 1)
        both = parse_scope(doc_of(("left", "host", "localhost", ["observe", "mutate"]), ("right", "host", "LOCALHOST", ["observe", "active-scan"])), {})
        (line,) = scope_module.overlap_warnings(both)
        self.assertEqual(line, "targets left and right match the same address; the strictest verdict wins, so right's classes that left lacks (active-scan) "
                               "and left's classes that right lacks (mutate) are refused")

    def test_no_warning_without_an_overlap_or_with_the_same_classes(self):
        same = parse_scope(two_targets().replace("[observe, mutate]", "[observe, mutate, active-scan]"), {})
        self.assertEqual(scope_module.overlap_warnings(same), [])
        self.assertEqual(scope_module.overlap_warnings(parse_scope(SCOPE, {})), [])
        other_host = parse_scope(two_targets().replace("match: 127.0.0.1\n    env: local\n    classes: [observe, mutate, active-scan]", "match: 127.0.0.2\n    env: local\n    classes: [observe, mutate, active-scan]"), {})
        self.assertEqual(scope_module.overlap_warnings(other_host), [])

    def test_app_targets_overlap_by_platform(self):
        def app(a_platform, b_platform):
            return parse_scope(doc_of(("android-app", "app", "com.example.shop", ["observe", "mutate", "active-scan"], a_platform),
                                      ("ios-app", "app", "com.example.shop", ["observe", "mutate"], b_platform)), {})
        self.assertEqual(scope_module.overlap_warnings(app("android", "ios")), [])                  # different platforms: never the same app
        self.assertEqual(len(scope_module.overlap_warnings(app("android", "android"))), 1)
        self.assertEqual(len(scope_module.overlap_warnings(app(None, None))), 1)
        self.assertEqual(len(scope_module.overlap_warnings(app("android", None))), 1)               # a target with no platform covers both

    APPS = doc_of(("android-app", "app", "com.example.shop", ["observe", "mutate", "active-scan"], "android"),
                  ("ios-app", "app", "com.example.shop", ["observe", "mutate"], "ios"),
                  ("any-app", "app", "com.example.other", ["observe", "mutate"], None))

    def test_the_surface_picks_the_app_target_of_that_platform(self):
        s = parse_scope(self.APPS, {})
        self.assertEqual(s.errors, ())
        def go(surface, cls="active-scan", target="app:com.example.shop"):
            d = decide(s, target, cls, ownership_ok=lambda x: False, approval_ok=lambda x, k: False, surface=surface)
            return (d.verdict, d.reason, d.target_id)
        self.assertEqual(go("android"), ("allow", "allowed", "android-app"))
        self.assertEqual(go("ios"), ("deny", "class-not-allowed", "ios-app"))
        self.assertEqual(go(None), ("deny", "class-not-allowed", "ios-app"))             # unchanged: every app target matches and the strictest (the iOS one) wins
        for other in ("web", "api", "mcp"):
            self.assertEqual(go(other), go(None), other)
        self.assertEqual(go("android", "observe"), ("allow", "allowed", "android-app"))
        self.assertEqual(go("ios", "observe"), ("allow", "allowed", "ios-app"))

    def test_a_target_with_no_platform_matches_both_surfaces_and_a_missing_platform_target_is_out_of_scope(self):
        s = parse_scope(self.APPS, {})
        for surface in ("android", "ios"):
            d = decide(s, "app:com.example.other", "mutate", ownership_ok=lambda x: False, approval_ok=lambda x, k: False, surface=surface)
            self.assertEqual((d.verdict, d.target_id), ("allow", "any-app"), surface)
        only_ios = parse_scope(self.APPS.replace("platform: android", "platform: ios"), {})
        d = decide(only_ios, "app:com.example.shop", "observe", ownership_ok=lambda x: False, approval_ok=lambda x, k: False, surface="android")
        self.assertEqual((d.verdict, d.reason), ("deny", "out-of-scope"))                   # both targets of the id are iOS ones: for the android surface none matches
        d = decide(only_ios, "app:com.example.shop", "observe", ownership_ok=lambda x: False, approval_ok=lambda x, k: False, surface=None)
        self.assertEqual((d.verdict, d.reason), ("allow", "allowed"))


class OutOfScopeDetail(unittest.TestCase):                                        # guard lane row A1: the refusal names the targets tried and why each did not cover the address
    def setUp(self):
        self.s = parse_scope(SCOPE, {})

    def detail(self, target, cls="observe"):
        d = dec(self.s, target, cls)
        self.assertEqual((d.verdict, d.reason), ("deny", "out-of-scope"), target)
        return d.detail

    def test_the_whole_phrase_for_an_address_no_target_covers(self):
        self.assertEqual(self.detail("http://other.example.test/x"),
                         "no target covers it; tried local (host differs), staging (scheme differs), prod (host differs), lab (the host is not an IP address), app (a different kind of target)")
        self.assertEqual(dec(self.s, "http://other.example.test/x", "observe").to_json()["detail"], self.detail("http://other.example.test/x"))

    def many(self, count):
        """A scope of `count` targets: `count - 1` `host` entries (`other-1.example.test`, ...) and, last, a url target on `https://near.example.test:8443/api`."""
        head = SCOPE.split("targets:")[0]
        rows = "".join("  - id: far-%d\n    kind: host\n    match: other-%d.example.test\n    env: local\n    classes: [observe]\n" % (n, n) for n in range(1, count))
        rows += "  - id: near\n    kind: url\n    match: https://near.example.test:8443/api\n    env: local\n    classes: [observe]\n"
        return parse_scope(head + "targets:\n" + rows, {})

    def test_with_more_than_eight_targets_the_closest_miss_is_listed_first(self):          # safety-core-M3: it must not fall behind "and N more"
        scope = self.many(11)
        text = dec(scope, "https://near.example.test/api/x", "observe").detail                # the port differs on the last of 11 targets: the closest miss
        self.assertEqual(text, "no target covers it; tried near (port differs), far-1 (host differs), far-2 (host differs), far-3 (host differs), far-4 (host differs), "
                               "far-5 (host differs), far-6 (host differs), far-7 (host differs) and 3 more")
        self.assertEqual(dec(scope, "https://other.example.test/", "observe").detail.split("tried ")[1].split(",")[0], "far-1 (host differs)")      # all misses alike: the scope's order, as before

    def test_up_to_eight_targets_are_listed_in_the_scopes_order(self):
        text = dec(self.many(8), "https://near.example.test/api/x", "observe").detail            # eight targets: all shown, in the scope's order, no count
        self.assertEqual(text, "no target covers it; tried far-1 (host differs), far-2 (host differs), far-3 (host differs), far-4 (host differs), far-5 (host differs), "
                               "far-6 (host differs), far-7 (host differs), near (port differs)")

    def test_each_part_of_a_url_target_that_misses_is_named(self):
        for target, expected in (("http://staging.example.test/api/orders", "staging (scheme differs)"), ("https://staging.example.test:8443/api", "staging (port differs)"),
                                 ("https://staging.example.test/apix", "staging (the path is outside the target's path)"), ("https://staging.example.test/", "staging (the path is outside the target's path)"),
                                 ("https://other.example.test/api", "staging (host differs)")):
            self.assertIn(expected, self.detail(target), target)

    def test_a_range_a_wildcard_a_name_and_a_platform_are_named(self):
        self.assertIn("lab (the address is outside the range)", self.detail("http://198.51.100.9/"))
        self.assertIn("app (the name differs)", self.detail("app:com.example.other"))
        wild = parse_scope(SCOPE.replace("match: shop.example.test", "match: \"*.shop.example.test\""), {})
        self.assertIn("prod (the host is not under the wildcard)", dec(wild, "http://shop.example.test/", "observe").detail)
        mobile = parse_scope(SCOPE.replace("    match: com.example.shop\n    env: local\n    classes: [observe, mutate]\n", "    match: com.example.shop\n    env: local\n    classes: [observe, mutate]\n    platform: ios\n"), {})
        d = decide(mobile, "app:com.example.shop", "observe", ownership_ok=lambda x: False, approval_ok=lambda x, k: False, surface="android")
        self.assertEqual((d.reason, "app (the platform differs)" in d.detail), ("out-of-scope", True))

    def test_no_detail_for_other_reasons_and_a_long_scope_is_capped(self):
        self.assertIsNone(dec(self.s, "http://localhost/", "observe").detail)
        self.assertIsNone(dec(self.s, "https://cdn.example.test/x", "observe").detail)           # a third-party origin is not out of scope
        many = parse_scope(scope_yaml.dumps({"version": 1, "targets": [
            {"id": "t%d" % n, "kind": "host", "match": "h%d.example.test" % n, "env": "staging", "classes": ["observe"]} for n in range(12)]}), {})
        detail = dec(many, "http://other.example.test/", "observe").detail
        self.assertTrue(detail.endswith("t7 (host differs) and 4 more"), detail)
        self.assertNotIn("t8", detail)

    def test_the_detail_never_holds_text_of_the_target_or_the_scope_match(self):
        detail = self.detail("http://other.example.test/secret-path?token=abc")
        for text in ("secret", "token", "other.example", "staging.example", "shop.example", "192.0.2", "com.example"):
            self.assertNotIn(text, detail)


if __name__ == "__main__":
    unittest.main()
