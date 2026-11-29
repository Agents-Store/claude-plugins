#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The linter and the hooks measure document freshness with ONE piece of code.

Run: python3 tests/test_freshness.py

Rule 12.17 and both hooks answer one question: how many days ago a document was
last checked against the code and whether it has outlived its budget. There were three answers, and two copies had
drifted apart; both breakages were found by the validation of 2026-08-29 and both were silent:

  * the schema describes `freshness_days` INSIDE `docRef`, that is, per document. Both
    the rule and the hook read the single top-level `docs.freshness_days`,
    which the schema did not have at all. The setting the documentation promises did
    nothing; an undocumented one worked. The file says "ninety days",
    the linter measures thirty, and neither mentions the other.

  * the date of the last check was advanced by the linter from the ledger AND from `archive/reviews/`,
    for projects reviewed before the verdicts moved into the ledger. The hook read only
    the ledger. On such a project the linter was silent, while the hook at session start said "never
    reconciled": the tools disagreed about freshness, and people would have gone to dig in
    the project's documents, not in the plugin's code.

Both defects live in the gap between two implementations, so what is checked is not
the behaviour of each but that the implementation is ONE. A test for "both count the same"
would have to be extended for every new case, and it would fall behind.

## Why the rule census is here too

`_load_rule_modules` catches any import exception, writes a line to stderr and
moves on. The rules of a module that failed to load are simply not registered, and the
linter answers "clean": an import error looks like a healthy project.
The cross import `rules_hygiene` -> `hooks/` made this path reachable,
so the number of rules is now asserted, not implied.
"""
import datetime
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_DIR = os.path.dirname(HERE)
LINT = os.path.join(PLUGIN_DIR, 'skills', 'lint', 'references')
HOOKS = os.path.join(PLUGIN_DIR, 'hooks')
SCHEMA = os.path.join(LINT, 'macstack.schema.json')

sys.path.insert(0, HOOKS)
import macstack_freshness as mf                                 # noqa: E402

EXPECTED_RULES = 41


def _load(path):
    with io.open(path, encoding='utf-8') as fh:
        return json.load(fh)


class OneOwner(unittest.TestCase):
    """Counted by one module, called from both places."""

    def test_lint_delegates_the_audit_date_to_the_hook_module(self):
        sys.path.insert(0, LINT)
        import rules_hygiene                                    # noqa: PLC0415
        self.assertIs(
            rules_hygiene._latest_conformance_date, mf.last_audit,
            'правило 12.17 снова считает дату аудита само — вторая копия '
            'разойдётся с хуковой ровно так же, как разошлась прошлая')

    def test_every_rule_module_loads(self):
        sys.path.insert(0, LINT)
        import lint_folder                                      # noqa: PLC0415
        got = sorted(set(r.rid for r in lint_folder._RULES),
                     key=lambda s: [int(x) for x in s.split('.')])
        self.assertEqual(
            len(got), EXPECTED_RULES,
            'зарегистрировано %d правил вместо %d: %s. Загрузчик глотает ошибку '
            'импорта и идёт дальше, так что непрогрузившийся модуль правил '
            'выглядит как чистый проект.' % (len(got), EXPECTED_RULES, ' '.join(got)))


class Budget(unittest.TestCase):
    """Shelf life: own -> shared -> 30."""

    def test_per_document_value_wins(self):
        self.assertEqual(mf.budget({'freshness_days': 60}, {'freshness_days': 7}), 7)

    def test_folder_wide_value_is_the_fallback(self):
        self.assertEqual(mf.budget({'freshness_days': 60}, {}), 60)

    def test_default_when_nothing_is_set(self):
        self.assertEqual(mf.budget({}, {}), mf.DEFAULT_DAYS)

    def test_junk_is_not_a_budget(self):
        # `true` inherits int and would pass as a budget of one day; the string "thirty"
        # once killed the whole rule. A specification that did not pass schema
        # validation still reaches this code all the same.
        for junk in ('thirty', True, 0, -5, None, [], {}):
            self.assertEqual(mf.budget({'freshness_days': junk}, {}), mf.DEFAULT_DAYS,
                             'значение %r принято за срок' % (junk,))

    def test_junk_is_reported_from_both_places(self):
        found = dict(mf.bad_budget_values({
            'freshness_days': 'thirty',
            'files': {'overview': {'freshness_days': 0},
                      'handbook': {'freshness_days': 90}},
        }))
        self.assertIn('docs.freshness_days', found)
        self.assertIn('docs.files.overview.freshness_days', found)
        self.assertNotIn('docs.files.handbook.freshness_days', found)


class ArchivedAuditStillCounts(unittest.TestCase):
    """A verdict lying in archive/reviews/ advances the clock for the hook too."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.ms = os.path.join(self.root, 'macstack')
        os.makedirs(os.path.join(self.ms, 'history', 'archive', 'reviews'))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _write_spec(self, reviewed):
        spec = {'docs': {'root': 'macstack',
                         'files': {'overview': {'path': 'client/OVERVIEW.md',
                                                'reviewed': reviewed}}}}
        with io.open(os.path.join(self.ms, 'macstack.json'), 'w',
                     encoding='utf-8') as fh:
            fh.write(json.dumps(spec, ensure_ascii=False))

    def test_archived_verdict_is_read(self):
        open(os.path.join(self.ms, 'history', 'archive', 'reviews',
                          '2026-08-20-whole-stack-conformance.md'), 'w').close()
        self.assertEqual(mf.last_audit(self.ms), datetime.date(2026, 8, 20),
                         'вердикт из archive/reviews/ не прочитан — на проекте, '
                         'отревьюенном до переезда вердиктов в журнал, хук снова '
                         'скажет «ни разу не сверяли», пока линтер молчит')

    def test_the_lift_makes_a_stale_document_fresh(self):
        # The document is marked reconciled a year ago, but the project as a whole was reviewed
        # yesterday: a verdict moves the clock for all documents at once.
        today = datetime.date(2026, 8, 29)
        self._write_spec('2025-08-01')
        self.assertIsNotNone(mf.survey(self.root, today),
                             'без вердикта документ обязан числиться устаревшим')
        open(os.path.join(self.ms, 'history', 'archive', 'reviews',
                          '2026-08-28-whole-stack-conformance.md'), 'w').close()
        self.assertIsNone(mf.survey(self.root, today),
                          'вердикт вчерашним числом не поднял часы')

    def test_a_broken_ledger_line_does_not_cost_the_whole_journal(self):
        # The ledger is append-only and is appended to on a live project: a truncated
        # last line is routine, not a reason to forget everything else.
        led = os.path.join(self.ms, 'history', 'ledger.jsonl')
        with io.open(led, 'w', encoding='utf-8') as fh:
            fh.write(u'{"kind":"audit","date":"2026-08-25"}\n')
            fh.write(u'{"kind":"audit","date":"2026-08-2\n')
        self.assertEqual(mf.last_audit(self.ms), datetime.date(2026, 8, 25))


class SchemaDocumentsWhatIsRead(unittest.TestCase):
    """A readable field is described, a described field is read."""

    def setUp(self):
        self.schema = _load(SCHEMA)

    def test_folder_wide_budget_is_in_the_schema(self):
        docs = self.schema['properties']['docs']['properties']
        self.assertIn('freshness_days', docs,
                      'линтер и хук читают docs.freshness_days, а схема о нём '
                      'молчит — работающая настройка снова недокументирована')

    def test_per_document_budget_is_in_the_schema(self):
        self.assertIn('freshness_days', self.schema['$defs']['docRef']['properties'])

    def test_the_two_defaults_agree_with_the_code(self):
        docs = self.schema['properties']['docs']['properties']['freshness_days']
        ref = self.schema['$defs']['docRef']['properties']['freshness_days']
        self.assertEqual(docs.get('default'), mf.DEFAULT_DAYS)
        self.assertEqual(ref.get('default'), mf.DEFAULT_DAYS)


class SessionStartSources(unittest.TestCase):
    """The freshness sentence returns after every event that erases it.

    Compaction throws away the start of the conversation, and since Claude Code 2.1.214 a forked
    session reports the source `fork` instead of `resume`, so the matcher
    `startup|resume|clear` left both situations without the sentence. The sources `compact` and
    `fork` are listed in the Claude Code documentation
    (https://code.claude.com/docs/en/hooks, the SessionStart section).
    """

    SOURCES = ('startup', 'resume', 'clear', 'compact', 'fork')

    def test_every_source_is_matched(self):
        hooks = _load(os.path.join(HOOKS, 'hooks.json'))
        matched = set()
        for group in hooks['hooks']['SessionStart']:
            matched.update(group['matcher'].split('|'))
        for source in self.SOURCES:
            self.assertIn(source, matched,
                          'SessionStart не срабатывает на «%s» — после этого '
                          'события фраза о свежести документов пропадает' % source)

    def test_rerunning_on_any_source_says_the_same_and_changes_nothing(self):
        # A repeated run is safe only while the hook reads and does not write, and
        # answers the same thing regardless of `source`: that is what allows
        # calling it on compact and fork without a state file or a counter.
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        os.makedirs(os.path.join(root, 'macstack'))
        with io.open(os.path.join(root, 'macstack', 'macstack.json'), 'w',
                     encoding='utf-8') as fh:
            fh.write(u'{"docs": {"files": {"overview": {}}}}')

        def tree():
            seen = {}
            for base, _dirs, names in os.walk(root):
                for name in names:
                    path = os.path.join(base, name)
                    with io.open(path, 'rb') as fh:
                        seen[path] = fh.read()
            return seen

        before = tree()
        answers = set()
        for source in self.SOURCES + ('compact',):
            proc = subprocess.run(
                [sys.executable, os.path.join(HOOKS, 'session-start-macstack-stale.py')],
                input=json.dumps({'source': source, 'cwd': root}).encode('utf-8'),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
            answers.add(proc.stdout)
        self.assertEqual(len(answers), 1, 'ответ хука зависит от source')
        self.assertIn(u'additionalContext'.encode('utf-8'), answers.pop(),
                      'на проекте с несверенным документом хук промолчал')
        self.assertEqual(tree(), before, 'хук изменил файлы проекта')


if __name__ == '__main__':
    unittest.main(verbosity=2)
