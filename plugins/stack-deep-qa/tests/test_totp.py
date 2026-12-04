from __future__ import annotations

import base64

from helpers import *  # noqa: F401,F403
import totp

RFC_SEED_B32 = base64.b32encode(b"12345678901234567890").decode()     # RFC 6238 appendix B, SHA1
RFC_SEED_256_B32 = base64.b32encode(b"12345678901234567890123456789012").decode()
RFC_SEED_512_B32 = base64.b32encode(b"1234567890123456789012345678901234567890123456789012345678901234").decode()


class Totp(unittest.TestCase):
    def test_totp_matches_rfc_6238_vectors(self):
        for at, want in ((59, "94287082"), (1111111109, "07081804"), (1111111111, "14050471"),
                         (1234567890, "89005924"), (2000000000, "69279037"), (20000000000, "65353130")):
            self.assertEqual(totp.code(RFC_SEED_B32, at, digits=8), want, at)

    def test_totp_matches_the_sha256_and_sha512_vectors(self):
        self.assertEqual(totp.code(RFC_SEED_256_B32, 59, digits=8, algorithm="SHA256"), "46119246")
        self.assertEqual(totp.code(RFC_SEED_512_B32, 59, digits=8, algorithm="SHA512"), "90693936")

    def test_totp_reads_a_spaced_lowercase_secret_without_padding(self):
        spaced = " ".join(RFC_SEED_B32.lower().rstrip("=")[i:i + 4] for i in range(0, len(RFC_SEED_B32), 4))
        self.assertEqual(totp.code(spaced, 59, digits=8), "94287082")

    def test_totp_six_digits_by_default(self):
        self.assertEqual(totp.code(RFC_SEED_B32, 59), "287082")

    def test_totp_refuses_bad_parameters(self):
        for kw in ({"digits": 5}, {"digits": 11}, {"period": 0}, {"algorithm": "MD5"}):
            with self.assertRaises(ValueError, msg=kw):
                totp.code(RFC_SEED_B32, 59, **kw)
        with self.assertRaises(ValueError):
            totp.code("", 59)

    def test_totp_never_prints_the_secret(self):
        root = make_project(self, {})
        ok = run_py(DEEPQA / "totp.py", "code", "--secret-env", "DEEP_QA_TOTP_SEED", cwd=root,
                    env={"DEEP_QA_TOTP_SEED": RFC_SEED_B32})
        self.assertRegex(ok.stdout.strip(), r"^[0-9]{6}$")
        bad = run_py(DEEPQA / "totp.py", "code", "--secret-env", "DEEP_QA_TOTP_SEED", cwd=root,
                     env={"DEEP_QA_TOTP_SEED": RFC_SEED_B32 + "!!"})
        self.assertEqual(bad.returncode, 2)
        self.assertNotIn(RFC_SEED_B32, ok.stdout + ok.stderr + bad.stdout + bad.stderr)
        self.assertIn("DEEP_QA_TOTP_SEED", bad.stderr)

    def test_totp_unset_variable_exits_2(self):
        root = make_project(self, {})
        env = {k: v for k, v in os.environ.items() if k != "DEEP_QA_TOTP_NOPE"}
        done = run_py(DEEPQA / "totp.py", "code", "--secret-env", "DEEP_QA_TOTP_NOPE", cwd=root, env=env)
        self.assertEqual(done.returncode, 2)
        self.assertIn("DEEP_QA_TOTP_NOPE", done.stderr)

    def test_totp_cli_options(self):
        root = make_project(self, {})
        done = run_py(DEEPQA / "totp.py", "code", "--secret-env", "DEEP_QA_TOTP_SEED", "--digits", "8",
                      "--period", "30", "--algorithm", "SHA1", cwd=root, env={"DEEP_QA_TOTP_SEED": RFC_SEED_B32})
        self.assertRegex(done.stdout.strip(), r"^[0-9]{8}$")


if __name__ == "__main__":
    unittest.main()
