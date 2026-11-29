#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generator: shell tests are visible to coverage, and entities under several masters
carry no undeclared field.

Run: python3 tests/test_render_coverage.py

Two defects found on a live project whose tests are bash suites:

  * **Coverage did not see shell.** `scan_tests` read only files with the extensions
    JS/TS/Python/Ruby. A scenario test written in bash or bats could not prove
    a case at all: 12.11 called every case of the project "not covered", however many
    tests there were. A test's name in shell is the first string argument of the call
    (`ok "C-04 …"`, `expect_fail "C-04 …"`) or `@test "…"` in bats.
  * **`master` in ARCHITECTURE.md.** With several masters the entities are grouped
    under a `**master:** …` heading, and each one carried `- **master:**` again. The label is not
    declared in doc-contracts.json, and 12.31 complained about every entity, in a
    generated file that a person cannot fix.
"""
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_DIR = os.path.dirname(HERE)
DOCS = os.path.join(PLUGIN_DIR, 'skills', 'documents', 'references')

sys.path.insert(0, DOCS)
import render                                                  # noqa: E402


def _write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


class ShellTestsCount(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)

    def test_bash_suite_title_names_a_case(self):
        _write(self.root, 'scripts/tests/e2e/onboarding.test.sh',
               'ok "C-04 colleague gets every account"\n'
               'expect_fail "C-05.a2 a second invite is refused" \'.x\' "refused"\n')
        hits = render.scan_tests(self.root)
        self.assertIn('C-04', hits)
        self.assertIn('C-05.a2', hits)
        self.assertEqual(hits['C-04'][0][0],
                         os.path.join('scripts', 'tests', 'e2e', 'onboarding.test.sh'))

    def test_bats_title_names_a_case(self):
        _write(self.root, 'test/scenario/sign.bats',
               '@test "C-07 a signed PDF carries the seal" {\n  run true\n}\n')
        self.assertIn('C-07', render.scan_tests(self.root))

    def test_shell_line_without_a_case_id_counts_nothing(self):
        _write(self.root, 'scripts/tests/run.test.sh',
               'echo "the read-only workflow"\nok "passes"\n')
        self.assertEqual(render.scan_tests(self.root), {})

    def test_plain_shell_script_is_not_a_test(self):
        _write(self.root, 'scripts/deploy.sh', 'ok "C-04 not a test file"\n')
        self.assertEqual(render.scan_tests(self.root), {})

    def test_js_titles_still_count(self):
        _write(self.root, 'tests/e2e/entry.spec.ts', "it('C-06 marks the session', () => {})\n")
        self.assertIn('C-06', render.scan_tests(self.root))


class SeveralMastersNoMasterBullet(unittest.TestCase):
    SPEC = {'entities': [
        {'id': 'candidate', 'name': 'Candidate', 'master': 'nocobase',
         'stores': [{'software': 'nocobase'}]},
        {'id': 'secret', 'name': 'Secret', 'master': 'infisical',
         'stores': [{'software': 'infisical'}]},
    ]}

    def test_entities_grouped_without_a_master_bullet(self):
        for lang in ('en', 'ru'):
            text = render.render_architecture(self.SPEC, lang)
            bullets = [l for l in text.split('\n') if l.startswith('- **master:**')]
            self.assertEqual(bullets, [], lang)
            self.assertIn('`nocobase`', text)
            self.assertIn('`infisical`', text)


if __name__ == '__main__':
    unittest.main()
