from __future__ import annotations

from helpers import *  # noqa: F401,F403
import cmdline
import execute
import qa_guard
import scope
import targets


class Split(unittest.TestCase):
    def test_moved_names_are_re_exported(self):
        for name in ("CLASSES", "ENVS", "KINDS", "LEVELS", "Rate", "Ownership", "Target", "TargetError",
                     "DEFAULT_RATE"):
            self.assertIs(getattr(scope, name), getattr(targets, name), name)
        for name in ("MAX_RPS", "MAX_BURST", "Parsed", "check_path", "effective_port", "is_ip", "is_local_match", "is_number",
                     "norm_host", "parse_bare", "parse_ownership", "parse_rate", "parse_target", "parse_url", "reject_chars",
                     "same_origin", "scope_parse", "target_matches", "validate_match"):
            self.assertIs(getattr(scope, name), getattr(targets, name), name)               # LEDGER:62: every public name moved
        for old_name, new_name in (("_SCHEMES", "_SCHEMES"), ("_Parsed", "Parsed"), ("_reject_chars", "reject_chars"),
                                   ("_norm_host", "norm_host"), ("_check_path", "check_path"), ("_parse_url", "parse_url"),
                                   ("_parse_bare", "parse_bare"), ("_parse_target", "parse_target"), ("_effective_port", "effective_port"),
                                   ("_same_origin", "same_origin"), ("_scope_parse", "scope_parse"), ("_target_matches", "target_matches"),
                                   ("_is_number", "is_number"), ("_validate_match", "validate_match"), ("_is_ip", "is_ip"),
                                   ("_parse_rate", "parse_rate"), ("_parse_ownership", "parse_ownership")):
            self.assertIs(getattr(scope, old_name), getattr(targets, new_name), old_name)
        self.assertIs(scope._VAR_RE, scope.VAR_RE)
        self.assertIs(qa_guard._argv_targets, cmdline.argv_targets)
        self.assertIs(qa_guard._is_ip_literal, cmdline.is_ip_literal)
        self.assertIs(qa_guard._guard_recursion, cmdline.guard_recursion)
        self.assertIn("`_execute`", (execute.__doc__ or ""))
        self.assertIs(scope._parse_target, targets.parse_target)
        self.assertIs(scope._parse_rate, targets.parse_rate)
        self.assertIs(qa_guard._candidates, cmdline.candidates)
        self.assertIs(qa_guard.redact_argv, cmdline.redact_argv)
        self.assertIs(qa_guard._execute, execute.execute)

    def test_rate_values_are_bounded(self):                                     # triage 147
        problems: list = []
        self.assertEqual(targets.parse_rate({"rps": 1000, "burst": 10000}, problems), targets.Rate(1000.0, 10000))
        self.assertEqual(problems, [])
        for bad in ({"rps": 1000.5, "burst": 1}, {"rps": 1, "burst": 10001}, {"rps": 0, "burst": 1},
                    {"rps": "1e400", "burst": 1}, {"rps": float("inf"), "burst": 1},
                    {"rps": float("nan"), "burst": 1}):
            problems = []
            self.assertEqual(targets.parse_rate(bad, problems), targets.DEFAULT_RATE, repr(bad))
            self.assertTrue(problems, repr(bad))

    def test_the_bounds_are_named_in_the_problem(self):
        problems: list = []
        targets.parse_rate({"rps": 1000.5, "burst": 1}, problems)
        targets.parse_rate({"rps": 1, "burst": 10001}, problems)
        self.assertEqual(problems, ["rate.rps must be at most 1000", "rate.burst must be at most 10000"])


class Local(unittest.TestCase):                                                 # security review: local from the address
    def test_the_cloud_metadata_addresses_are_never_local(self):                    # final review minor 5
        rows = [("host", "169.254.169.254", False), ("host", "fd00:ec2::254", False), ("host", "FD00:EC2:0::254", False),
                ("host", "::ffff:169.254.169.254", False), ("url", "http://169.254.169.254/latest/meta-data/", False),
                ("url", "http://[fd00:ec2::254]/", False), ("cidr", "169.254.169.254/32", False),
                ("cidr", "169.254.0.0/16", False), ("cidr", "fd00::/8", False), ("cidr", "fc00::/7", False),
                ("host", "169.254.169.253", True), ("host", "169.254.1.1", True), ("cidr", "169.254.1.0/24", True),
                ("cidr", "169.254.169.0/25", True), ("host", "fd00:ec2::255", True), ("cidr", "fd00:ec3::/32", True)]
        for kind, match, local in rows:
            self.assertIs(targets.is_local_match(kind, match), local, (kind, match))

    def test_local_is_derived_from_the_address(self):
        rows = [("host", "localhost", True), ("host", "app.localhost", True), ("host", "*.localhost", True),
                ("host", "127.0.0.1", True), ("host", "10.1.2.3", True), ("host", "172.16.0.5", True),
                ("host", "192.168.1.10", True), ("host", "169.254.1.1", True), ("host", "::1", True),
                ("host", "fd00::1", True), ("host", "fe80::1", True), ("host", "::ffff:127.0.0.1", True),
                ("host", "api.example.test", True), ("host", "shop.internal", True), ("host", "box.home.arpa", True),
                ("url", "http://localhost/", True), ("cidr", "10.0.0.0/8", True), ("cidr", "192.168.0.0/24", True),
                ("cidr", "10.0.0.0/7", False), ("host", "192.0.2.10", False), ("host", "100.64.0.1", False),
                ("host", "0.0.0.0", False), ("host", "2001:db8::1", False), ("host", "intranet", False),
                ("host", "deep-qa-canary", True), ("host", "Deep-QA-Canary", True), ("host", "deep-qa-canary2", False), ("host", "x.deep-qa-canary", False),
                ("host", "shop.example.com", False), ("host", "*.example.com", False),
                ("url", "https://shop.example.com/", False), ("cidr", "192.0.2.0/24", False)]
        for kind, match, local in rows:
            self.assertIs(targets.is_local_match(kind, match), local, (kind, match))
        for kind in ("app", "bot", "mcp", "cli"):
            self.assertTrue(targets.is_local_match(kind, "com.example.shop"))
