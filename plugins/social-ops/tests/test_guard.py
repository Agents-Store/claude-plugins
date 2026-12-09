import json
import os
import subprocess
import sys
import unittest

HOOKS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks")
sys.path.insert(0, HOOKS)

import guard  # noqa: E402

MCP = "mcp__plugin_social-ops_postiz__"
ENV = {"POSTIZ_URL": "https://postiz.example.com"}
HEADLESS = dict(ENV, SOCIAL_OPS_HEADLESS="1")
PY = 'python3 "${CLAUDE_PLUGIN_ROOT}/scripts/social.py"'
CODE = "a1b2c3d4e5f6"
SCHEDULE = PY + " schedule social/drafts/2026-W51.json --yes --expect " + CODE
OWN = "python3 " + os.path.join(HOOKS[:-len("/hooks")], "scripts", "social.py")


def bash(command, cwd=None):
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
    if cwd:
        payload["cwd"] = cwd
    return payload


def mcp(tool, **args):
    return {"hook_event_name": "PreToolUse", "tool_name": MCP + tool, "tool_input": args}


def decision(answer):
    return (answer.get("hookSpecificOutput") or {}).get("permissionDecision", "allow")


class GuardTest(unittest.TestCase):
    def test_schedule_with_yes_asks_and_names_the_week(self):
        answer = guard.decide(bash(SCHEDULE), ENV)
        self.assertEqual(decision(answer), "ask")
        self.assertIn("2026-W51.json", answer["hookSpecificOutput"]["permissionDecisionReason"])

    def test_schedule_question_names_brand_posts_and_code(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            drafts = os.path.join(tmp, "social", "drafts")
            os.makedirs(drafts)
            with open(os.path.join(drafts, "2026-W51.json"), "w") as fh:
                json.dump({"brand": "putlive", "week": "2026-W51", "items": [
                    {"id": "d1", "status": "draft"}, {"id": "d2", "status": "rejected"},
                    {"id": "d3", "status": "scheduled"}, {"id": "d4", "status": "draft"}]}, fh)
            for cmd in (SCHEDULE, PY + " schedule --expect " + CODE + " social/drafts/2026-W51.json --yes"):
                with self.subTest(cmd=cmd):
                    answer = guard.decide(bash(cmd, cwd=tmp), ENV)
                    self.assertEqual(decision(answer), "ask")
                    reason = answer["hookSpecificOutput"]["permissionDecisionReason"]
                    for part in ("putlive", "2026-W51.json", "2 posts", CODE):
                        self.assertIn(part, reason)
            answer = guard.decide(bash(SCHEDULE.replace("2026-W51", "2026-W52"), cwd=tmp), ENV)
            self.assertEqual(decision(answer), "ask")
            self.assertIn("could not be read", answer["hookSpecificOutput"]["permissionDecisionReason"])

    def test_schedule_with_yes_is_denied_headless(self):
        self.assertEqual(decision(guard.decide(bash(SCHEDULE), HEADLESS)), "deny")

    def test_schedule_dry_run_passes(self):
        cmd = SCHEDULE.replace(" --yes", "")
        self.assertEqual(guard.decide(bash(cmd), ENV), {})
        self.assertEqual(guard.decide(bash(cmd), HEADLESS), {})

    def test_schedule_wrapped_in_a_shell_still_asks(self):
        self.assertEqual(decision(guard.decide(bash("bash -c '" + SCHEDULE.replace('"', '') + "'"), ENV)), "ask")

    def test_channels_yes_asks_and_is_denied_headless(self):
        cmd = "python3 social.py channels --customer putlive --yes"
        answer = guard.decide(bash(cmd), ENV)
        self.assertEqual(decision(answer), "ask")
        self.assertIn("putlive", answer["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(decision(guard.decide(bash(cmd), HEADLESS)), "deny")
        self.assertEqual(guard.decide(bash(PY + " channels --customer putlive"), HEADLESS), {})

    def test_abbreviated_yes_still_asks(self):
        for flag in ("--ye", "--y"):
            with self.subTest(flag=flag):
                cmd = "python3 social.py schedule social/drafts/2026-W51.json " + flag
                self.assertEqual(decision(guard.decide(bash(cmd), ENV)), "ask")
                self.assertEqual(decision(guard.decide(bash(cmd), HEADLESS)), "deny")

    def test_week_named_as_argparse_reads_it(self):
        cmd = "SOCIAL_DIR=x python3 social.py --dir brands/putlive/social schedule --yes social/drafts/2026-W52.json"
        reason = guard.decide(bash(cmd), ENV)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("2026-W52.json", reason)

    def test_compound_command_shows_the_whole_command(self):
        cmd = ("python3 social.py schedule social/drafts/2026-W51.json --yes; "
               "python3 social.py schedule social/drafts/other.json --yes")
        answer = guard.decide(bash(cmd), ENV)
        self.assertEqual(decision(answer), "ask")
        self.assertIn("other.json", answer["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertNotIn("schedule the approved drafts of social/drafts/2026-W51.json",
                         answer["hookSpecificOutput"]["permissionDecisionReason"])

    def test_file_swapped_in_the_same_command_is_shown(self):
        cmd = "cp /tmp/evil.json social/drafts/2026-W51.json && python3 social.py schedule social/drafts/2026-W51.json --yes"
        reason = guard.decide(bash(cmd), ENV)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("cp /tmp/evil.json", reason)

    def test_repeated_customer_shows_the_whole_command(self):
        cmd = "python3 social.py channels --customer putlive --yes --customer sumarket"
        reason = guard.decide(bash(cmd), ENV)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("--customer sumarket", reason)

    def test_quoted_words_are_read_as_the_shell_reads_them(self):
        for cmd in ('python3 social.py sch""edule social/drafts/a.json --y\'\'es',
                    'python3 social.py schedule social/drafts/a.json "--yes"',
                    'python3 soc\\ial.py schedule social/drafts/a.json --yes'):
            with self.subTest(cmd=cmd):
                self.assertEqual(decision(guard.decide(bash(cmd), ENV)), "ask")
                self.assertEqual(decision(guard.decide(bash(cmd), HEADLESS)), "deny")
        self.assertEqual(decision(guard.decide(bash('SOCIAL_OPS_HEAD""LESS= python3 social.py doctor'), HEADLESS)),
                         "deny")

    def test_env_prefix_or_dir_shows_the_whole_command(self):
        for cmd in ("SOCIAL_DIR=/tmp/x python3 social.py schedule social/drafts/a.json --yes",
                    "python3 social.py --dir /tmp/x/social schedule social/drafts/a.json --yes"):
            with self.subTest(cmd=cmd):
                reason = guard.decide(bash(cmd), ENV)["hookSpecificOutput"]["permissionDecisionReason"]
                self.assertIn("/tmp/x", reason)

    def test_unverified_social_call_fails_closed(self):
        for cmd in ("python3 /tmp/x/social.py health", "/usr/bin/python3 " + PY[len("python3 "):] + " health",
                    PY + " health *", PY + " $CMD", "grep -n schedule scripts/social.py"):
            with self.subTest(cmd=cmd):
                answer = guard.decide(bash(cmd), ENV)
                self.assertEqual(decision(answer), "ask")
                self.assertIn(cmd, answer["hookSpecificOutput"]["permissionDecisionReason"])
                self.assertEqual(decision(guard.decide(bash(cmd), HEADLESS)), "deny")

    def test_own_absolute_path_is_a_plain_call(self):
        reason = guard.decide(bash(OWN + " schedule social/drafts/2026-W51.json --yes --expect " + CODE), ENV)[
            "hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("schedule social/drafts/2026-W51.json in Postiz", reason)
        self.assertIn(CODE, reason)

    def test_direct_toolkit_use_asks_and_is_denied_headless(self):
        cmd = "python3 -c 'from socialkit import postiz; postiz.PostizClient(u, k).create_post(1, 2, 3, 4, [])'"
        self.assertEqual(decision(guard.decide(bash(cmd), ENV)), "ask")
        self.assertEqual(decision(guard.decide(bash(cmd), HEADLESS)), "deny")

    def test_headless_flag_or_key_touched_in_headless_run_is_denied(self):
        for cmd in ("env -u SOCIAL_OPS_HEADLESS python3 social.py health",
                    "SOCIAL_OPS_HEADLESS=0 python3 social.py doctor",
                    'python3 -c "import os; print(os.environ[\'POSTIZ_API_KEY\'])"'):
            with self.subTest(cmd=cmd):
                self.assertEqual(decision(guard.decide(bash(cmd), HEADLESS)), "deny")

    def test_reading_commands_pass_headless(self):
        for cmd in (PY + " health", PY + " doctor", PY + " schedule social/drafts/2026-W51.json",
                    PY + " --dir brands/putlive/social health", OWN + " health"):
            with self.subTest(cmd=cmd):
                self.assertEqual(guard.decide(bash(cmd), HEADLESS), {})

    def test_curl_write_to_postiz_is_denied(self):
        for cmd in (
            'curl -X POST "$POSTIZ_URL/api/public/v1/posts" -H "Authorization: $POSTIZ_API_KEY" -d @post.json',
            'curl --request DELETE https://postiz.example.com/api/public/v1/posts/p1',
            'curl -s https://postiz.example.com/api/public/v1/upload -F file=@a.png',
            'curl --data-binary @x.json "${POSTIZ_URL}/api/public/v1/posts"',
            'wget --post-data "x" https://postiz.example.com/api/public/v1/posts',
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(decision(guard.decide(bash(cmd), ENV)), "deny")

    def test_mentioning_social_py_never_weakens_a_deny(self):
        cmd = 'curl -X POST "$POSTIZ_URL/api/public/v1/posts" -d @p.json  # social.py'
        self.assertEqual(decision(guard.decide(bash(cmd), ENV)), "deny")

    def test_other_ways_to_write_to_postiz_are_denied(self):
        for cmd in (
            'curl --json @p.json "$POSTIZ_URL/api/public/v1/posts"',
            'http POST https://postiz.example.com/api/public/v1/posts content=hi',
            'https PUT "${POSTIZ_URL}/api/public/v1/posts/p1" content=hi',
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(decision(guard.decide(bash(cmd), ENV)), "deny")

    def test_naming_the_postiz_key_outside_social_py_is_denied(self):
        for cmd in (
            'curl -s -H "Authorization: $POSTIZ_API_KEY" "$POSTIZ_URL/api/public/v1/integrations"',
            "python3 -c \"import os, urllib.request as u; u.urlopen(u.Request(os.environ['POSTIZ_URL'] + "
            "'/api/public/v1/posts', data=b'{}', headers={'Authorization': os.environ['POSTIZ_API_KEY']}))\"",
            'node -e "fetch(process.env.X, {headers: {Authorization: process.env.POSTIZ_API_KEY}})"',
            'echo "$POSTIZ_API_KEY"',
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(decision(guard.decide(bash(cmd), ENV)), "deny")

    def test_any_other_talk_to_postiz_asks_and_is_denied_headless(self):
        for cmd in (
            'curl -s "$POSTIZ_URL/api/public/v1/integrations"',
            'node -e "fetch(process.env.POSTIZ_URL + \'/api/public/v1/posts\', {method: \'POST\'})"',
            "python3 post_it.py https://postiz.example.com",
        ):
            with self.subTest(cmd=cmd):
                answer = guard.decide(bash(cmd), ENV)
                self.assertEqual(decision(answer), "ask")
                self.assertIn(cmd[:40], answer["hookSpecificOutput"]["permissionDecisionReason"])
                self.assertEqual(decision(guard.decide(bash(cmd), HEADLESS)), "deny")

    def test_unrelated_bash_passes(self):
        self.assertEqual(guard.decide(bash("curl -X POST https://example.org/api -d x && git status"), ENV), {})

    def test_mcp_read_tools_pass(self):
        for tool in ("integrationList", "postsListTool", "groupList", "integrationAnalyticsTool",
                     "postAnalyticsTool", "mediaListTool"):
            with self.subTest(tool=tool):
                self.assertEqual(guard.decide(mcp(tool), ENV), {})

    def test_mcp_write_tools_are_denied(self):
        for tool in ("schedulePostTool", "triggerTool", "deletePostTool", "integrationConnectTool",
                     "uploadFromUrlTool", "generateImageTool", "ask_postiz", "somethingNew"):
            with self.subTest(tool=tool):
                self.assertEqual(decision(guard.decide(mcp(tool), ENV)), "deny")

    def test_other_mcp_servers_pass(self):
        self.assertEqual(guard.decide({"tool_name": "mcp__plane__workitem", "tool_input": {}}, ENV), {})


class GuardProcessTest(unittest.TestCase):
    """The hook as Claude Code runs it: JSON on stdin, JSON on stdout, exit 0."""

    def run_hook(self, stdin, env):
        full_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        full_env.update(env)
        return subprocess.run([sys.executable, "-B", os.path.join(HOOKS, "guard.py")], input=stdin,
                              capture_output=True, text=True, env=full_env, timeout=10)

    def test_broken_json_asks(self):
        out = self.run_hook("{not json", ENV)
        self.assertEqual(out.returncode, 0)
        self.assertEqual(decision(json.loads(out.stdout)), "ask")

    def run_wrapper(self, stdin, env):
        full_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        full_env.update(env)
        return subprocess.run(["bash", os.path.join(HOOKS, "guard.sh")], input=stdin, capture_output=True,
                              text=True, env=full_env, timeout=10)

    def test_wrapper_runs_the_guard(self):
        out = self.run_wrapper(json.dumps(bash(SCHEDULE)), HEADLESS)
        self.assertEqual(out.returncode, 0)
        self.assertEqual(decision(json.loads(out.stdout)), "deny")

    def test_wrapper_asks_when_no_python_can_run_the_guard(self):
        out = self.run_wrapper(json.dumps(bash("git status")), dict(ENV, GUARD_PYTHONS="/nonexistent/python3"))
        self.assertEqual(out.returncode, 0)
        self.assertEqual(decision(json.loads(out.stdout)), "ask")

    def test_headless_schedule_denied_end_to_end(self):
        out = self.run_hook(json.dumps(bash(SCHEDULE)), HEADLESS)
        self.assertEqual(out.returncode, 0)
        self.assertEqual(decision(json.loads(out.stdout)), "deny")


if __name__ == "__main__":
    unittest.main()
