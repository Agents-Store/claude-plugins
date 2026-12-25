"""The `NAME=value` file form shared by `remote.py secrets --env-file` and `sandbox.py up --env-file`."""
from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from helpers import DEEPQA  # noqa: F401  (puts the script folders on sys.path)

import envfile


class Parse(unittest.TestCase):
    def test_plain_quoted_comment_and_blank_lines(self):
        text = "# header\n\nQA_ONE=plain-value\nQA_TWO='two words'\nQA_THREE=\nQA_FOUR=a=b\n"
        self.assertEqual(envfile.parse(text), {"QA_ONE": "plain-value", "QA_TWO": "two words", "QA_THREE": "", "QA_FOUR": "a=b"})

    def test_a_line_that_is_no_assignment_a_bad_name_a_name_twice_and_no_names_are_refused(self):
        for text, word in (("QA_A=1\nnonsense\n", "line 2"), ("9A=1\n", "line 1"), ("QA_A=1\nQA_A=2\n", "twice"), ("# only\n\n", "no variable")):
            with self.assertRaises(envfile.EnvFileError, msg=text) as caught:
                envfile.parse(text)
            self.assertIn(word, str(caught.exception))
            self.assertNotIn("nonsense", str(caught.exception))                                  # a line's text is never quoted

    def test_the_names_cap(self):
        text = "".join("QA_V%03d=x\n" % i for i in range(envfile.MAX_NAMES))
        self.assertEqual(len(envfile.parse(text)), envfile.MAX_NAMES)
        with self.assertRaises(envfile.EnvFileError):
            envfile.parse(text + "QA_EXTRA=x\n")

    def test_strict_quotes_refuses_a_value_that_holds_a_quote_after_the_pair_is_taken_off(self):
        shell_quoted = "QA_A=" + "'a'\"'\"'b'" + "\n"                                            # what `shlex.quote` writes for a value with a quote
        self.assertEqual(envfile.parse(shell_quoted)["QA_A"], "'a'\"'\"'b'")
        with self.assertRaises(envfile.EnvFileError):
            envfile.parse(shell_quoted, strict_quotes=True)
        self.assertEqual(envfile.parse("QA_A='ab'\n", strict_quotes=True), {"QA_A": "ab"})


class LineFor(unittest.TestCase):
    def test_a_line_the_strict_reader_reads_back_to_the_same_value(self):
        for value in ("", "plain", "two words", "$a `b` \\ ; & | <> * ? ( ) #", "x=y", '"d"', "http://db:5432/demo?a=1&b=2", "tab\tinside", "ünïcode"):
            self.assertEqual(envfile.parse(envfile.line_for("QA_V", value) + "\n", strict_quotes=True), {"QA_V": value}, value)

    def test_a_value_it_cannot_hold_is_refused_by_name_without_the_value(self):
        for value in ("a'b", "'", "'wrapped'", "a\nb", "a\rb", "a\0b", "\n"):
            with self.assertRaises(envfile.EnvFileError) as caught:
                envfile.line_for("QA_V", value)
            self.assertIn("QA_V", str(caught.exception))
            self.assertNotIn("wrapped", str(caught.exception))


class Refused(unittest.TestCase):
    def test_the_names_that_change_how_a_command_runs(self):
        for name in ("PATH", "path", "LD_PRELOAD", "PYTHONPATH", "DOCKER_HOST", "GIT_SSH_COMMAND", "SSH_AUTH_SOCK", "DEEP_QA_PLUGIN", "SCW_SECRET_KEY", "BASH_ENV", "NODE_OPTIONS", "BASH_FUNC_x%%"):
            self.assertTrue(envfile.refused(name), name)
        for name in ("QA_ADMIN_PASSWORD", "DATABASE_URL", "APP_SECRET", "DEMO_API_KEY"):
            self.assertFalse(envfile.refused(name), name)

    def test_the_names_that_steer_a_trust_store_a_proxy_a_resolver_or_a_package_tool_are_refused_in_any_case(self):        # fw-remote: sec-remote-machines-I2 and M2
        for name in ("HTTPS_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "ssl_cert_file", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "AWS_CA_BUNDLE",
                     "NODE_EXTRA_CA_CERTS", "NODE_OPTIONS", "npm_config_script_shell", "NPM_CONFIG_REGISTRY", "PIP_INDEX_URL", "pip_require_virtualenv", "XDG_CONFIG_HOME", "XDG_DATA_DIRS",
                     "MALLOC_CONF", "MALLOC_PERTURB_", "HOSTALIASES", "LOCALDOMAIN", "RES_OPTIONS", "COMPOSE_FILE", "COMPOSE_PROJECT_NAME", "BUILDKIT_HOST", "BUILDX_BUILDER", "DOCKER_HOST",
                     "PYTHONSTARTUP", "PYTHONPATH", "PERL5OPT", "RUBYOPT", "BASH_ENV", "ENV", "PROMPT_COMMAND", "GCONV_PATH", "NLSPATH", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES"):
            self.assertTrue(envfile.refused(name), name)

    def test_the_locale_the_time_zone_and_ordinary_application_names_stay_allowed(self):
        for name in ("LANG", "LC_ALL", "LC_CTYPE", "TZ", "PROXY_ENABLED", "SSLMODE", "PIPELINE_MODE", "ENVIRONMENT", "NODE_ENV", "APP_ENV", "COMPOSER_HOME", "PORT", "PGHOST", "PGPASSWORD", "MALLOCATOR_NAME"):
            self.assertFalse(envfile.refused(name), name)

    def test_there_is_one_pattern_form_of_the_list_for_a_shell_and_it_agrees_with_refused(self):
        patterns = envfile.shell_case_patterns()
        self.assertIsInstance(patterns, str)
        self.assertNotIn("'", patterns)
        import fnmatch
        for name in ("HTTPS_PROXY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "NPM_CONFIG_REGISTRY", "PATH", "LD_PRELOAD", "COMPOSE_FILE", "XDG_CONFIG_HOME", "PIP_INDEX_URL"):
            self.assertTrue(any(fnmatch.fnmatchcase(name, p) for p in patterns.split("|")), name)         # compared in upper case, as `refused` does
        for name in ("LANG", "LC_ALL", "TZ", "DATABASE_URL", "QA_ADMIN_PASSWORD", "NODE_ENV"):
            self.assertFalse(any(fnmatch.fnmatchcase(name, p) for p in patterns.split("|")), name)


class ReadPrivate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def write(self, text="QA_ONE=1\n", mode=0o600, name="secrets.env"):
        path = self.dir / name
        path.write_text(text)
        path.chmod(mode)
        return str(path)

    def test_a_private_file_of_the_current_user_is_read(self):
        self.assertEqual(envfile.read_private(self.write()), {"QA_ONE": "1"})

    def test_a_group_or_other_bit_is_refused(self):
        for mode in (0o640, 0o604, 0o660, 0o644, 0o700 | 0o010):
            with self.assertRaises(envfile.EnvFileError, msg=oct(mode)) as caught:
                envfile.read_private(self.write(mode=mode))
            self.assertIn("permission", str(caught.exception))

    def test_a_link_at_the_last_component_a_folder_and_a_missing_file_are_refused(self):
        real = self.write()
        link = self.dir / "link.env"
        link.symlink_to(real)
        for target in (str(link), str(self.dir), str(self.dir / "absent.env")):
            with self.assertRaises(envfile.EnvFileError, msg=target):
                envfile.read_private(target)

    def test_a_fifo_is_refused_without_blocking(self):
        fifo = self.dir / "pipe.env"
        os.mkfifo(str(fifo), 0o600)
        with self.assertRaises(envfile.EnvFileError):
            envfile.read_private(str(fifo))

    def test_a_big_file_and_non_utf8_are_refused(self):
        with self.assertRaises(envfile.EnvFileError):
            envfile.read_private(self.write("QA_BIG=" + "x" * envfile.MAX_BYTES + "\n"))
        path = self.dir / "bin.env"
        path.write_bytes(b"QA_A=\xff\xfe\n")
        path.chmod(0o600)
        with self.assertRaises(envfile.EnvFileError):
            envfile.read_private(str(path))

    @unittest.skipUnless(os.geteuid() == 0 and hasattr(os, "chown"), "needs root to make a file of another user")
    def test_a_file_of_another_user_is_refused(self):
        path = self.write()
        os.chown(path, 12345, 12345)
        with self.assertRaises(envfile.EnvFileError) as caught:
            envfile.read_private(path)
        self.assertIn("owned", str(caught.exception))

    def test_a_message_never_holds_a_value(self):
        marker = "marker-value-" + "9f3c1e"
        path = self.write("QA_A=%s\nQA_A=%s\n" % (marker, marker))
        with self.assertRaises(envfile.EnvFileError) as caught:
            envfile.read_private(path)
        self.assertNotIn(marker, str(caught.exception))
        self.assertTrue(stat.S_ISREG(os.stat(path).st_mode))


if __name__ == "__main__":
    unittest.main()
