#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A task's status moves on the audit verdict, and in both directions.

Run: python3 tests/test_task_status.py

The "case -> task" link was read in exactly one direction: `uncovered.py` asked whether
a case has a task, so as not to propose work twice. The reverse question, whether the task itself
is still current, nobody asked, and both consequences are silent: the work list either
shows a volume that is not there or looks shorter than the truth.

The second is more dangerous, and that is why reopening is checked here on a par with closing.
A script that can only close is a ratchet: its work list
can be executed but cannot grow, and the first sign of breakage will be a task that
is counted as done while it is not in the code.

## What is pinned here besides the transitions themselves

  * **The status vocabulary comes from the contract.** Linter rule 12.14 judges by
    `fields.status.enum`; the map `documents.tasks.statuses` is read by nothing and carries
    tokens (`doing`, `blocked`) which that rule rejects. A script that
    wrote `doing` would pass silently and break the lint on the next run.
  * **Evidence is newer than the claim.** An audit run BEFORE the work must not
    reopen a task closed after it: otherwise the script argues with a human who
    has more information.
  * **A v2 file is an error, not an empty run.** v2 has no writer; a report "0
    divergences" on an unread file is indistinguishable from a clean run.
"""
import datetime
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_DIR = os.path.dirname(HERE)
PLANNING = os.path.join(PLUGIN_DIR, 'skills', 'planning', 'references')
CONTRACT = os.path.join(PLUGIN_DIR, 'skills', 'documents', 'references',
                        'doc-contracts.json')

sys.path.insert(0, PLANNING)
import task_status as ts                                       # noqa: E402

TODAY = datetime.date(2026, 8, 29)
OLD, NEW = '2026-08-01', '2026-08-28'


def task_md(ident, title, status, closes, opened=OLD, finished=None, started=None):
    out = ['<!-- macstack:ref=cases[id=%s] -->' % closes.split(',')[0].strip(),
           '### %s · %s' % (ident, title),
           '',
           '- **Состояние:** %s' % status,
           '- **Заведена:** %s' % opened,
           '- **Закрывает:** %s' % closes,
           '- **Тикет:** TRACK-1']
    if started:
        out.append('- **Взята:** %s' % started)
    if finished:
        out.append('- **Закрыта:** %s' % finished)
    out += ['', 'Проза задачи.', '']
    return '\n'.join(out)


class Fixture(unittest.TestCase):
    """A project with TASKS.md and a ledger, assembled for each test."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.ms = os.path.join(self.root, 'macstack')
        os.makedirs(os.path.join(self.ms, 'history'))
        os.makedirs(os.path.join(self.ms, 'client'))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write_tasks(self, *blocks):
        body = ('<!-- macstack:doc=tasks lang=ru version=1.0 -->\n'
                '# Задачи\n\n'
                '## Как читать этот документ\n\n'
                'Что будет сделано и в каком порядке.\n\n'
                '## Задачи\n\n') + '\n'.join(blocks)
        io.open(os.path.join(self.ms, 'history', 'TASKS.md'), 'w',
                encoding='utf-8').write(body)

    def write_audit(self, *rows):
        p = os.path.join(self.ms, 'history', 'ledger.jsonl')
        with io.open(p, 'w', encoding='utf-8') as fh:
            for case, verdict, date in rows:
                fh.write(json.dumps({'date': date, 'doc': 'client/USER-CASES.md',
                                     'item': case, 'kind': 'audit', 'now': verdict,
                                     'why': 'proof.spec.ts', 'by': 'claude'},
                                    ensure_ascii=False) + '\n')

    def run_it(self, apply=False):
        return ts.run(self.ms, apply=apply)

    def move_for(self, res, task):
        for m in res['moves']:
            if m['task'] == task:
                return m
        return None

    def held_for(self, res, task):
        for h in res['held']:
            if h['task'] == task:
                return h
        return None


class Closing(Fixture):
    def test_implemented_closes_an_open_task(self):
        self.write_tasks(task_md('M1-T1', 'Выдача', 'todo', 'K-01'))
        self.write_audit(('K-01', 'implemented', NEW))
        m = self.move_for(self.run_it(), 'M1-T1')
        self.assertIsNotNone(m, 'задача с подтверждённым кейсом осталась todo')
        self.assertEqual(m['now'], 'done')

    def test_all_cases_must_be_implemented(self):
        # The task closes two cases; one is built. To count it done would be to
        # declare fulfilled a promise nobody checked.
        self.write_tasks(task_md('M1-T2', 'Двое', 'todo', 'K-01, K-02'))
        self.write_audit(('K-01', 'implemented', NEW))
        self.assertIsNone(self.move_for(self.run_it(), 'M1-T2'))

    def test_a_case_with_no_verdict_is_named_not_ignored(self):
        self.write_tasks(task_md('M1-T3', 'Без вердикта', 'todo', 'K-09'))
        self.write_audit(('K-01', 'implemented', NEW))
        h = self.held_for(self.run_it(), 'M1-T3')
        self.assertIn('no audit verdict', h['why'])


class Reopening(Fixture):
    def test_absent_reopens_a_closed_task(self):
        self.write_tasks(task_md('M1-T1', 'Выдача', 'done', 'K-01', finished=OLD))
        self.write_audit(('K-01', 'absent', NEW))
        m = self.move_for(self.run_it(), 'M1-T1')
        self.assertIsNotNone(m, 'задача done с вердиктом absent не переоткрыта — '
                                'список работ короче правды, и это худшая сторона')
        self.assertEqual(m['now'], 'todo')

    def test_partial_reopens_into_in_progress(self):
        self.write_tasks(task_md('M1-T2', 'Частично', 'done', 'K-02', finished=OLD))
        self.write_audit(('K-02', 'partial', NEW))
        self.assertEqual(self.move_for(self.run_it(), 'M1-T2')['now'], 'in_progress')

    def test_absent_wins_over_partial(self):
        self.write_tasks(task_md('M1-T3', 'Оба', 'done', 'K-01, K-02', finished=OLD))
        self.write_audit(('K-01', 'partial', NEW), ('K-02', 'absent', NEW))
        self.assertEqual(self.move_for(self.run_it(), 'M1-T3')['now'], 'todo')

    def test_externally_blocked_does_not_reopen(self):
        # The code is finished, an external factor interferes. A reopened task would put back in the queue
        # work its taker cannot finish: exactly the refusal because of
        # which a case waiting for the client does not become a task at all.
        self.write_tasks(task_md('M1-T4', 'Ждёт счёт', 'done', 'K-01', finished=OLD))
        self.write_audit(('K-01', 'externally-blocked', NEW))
        self.assertIsNone(self.move_for(self.run_it(), 'M1-T4'))


class Freshness(Fixture):
    def test_a_verdict_older_than_the_task_is_stale(self):
        self.write_tasks(task_md('M1-T1', 'Выдача', 'done', 'K-01',
                                 opened=OLD, finished=NEW))
        self.write_audit(('K-01', 'absent', OLD))
        self.assertIsNone(self.move_for(self.run_it(), 'M1-T1'),
                          'аудит, прогнанный до работы, переоткрыл задачу, закрытую '
                          'после него — скрипт спорит с тем, кто знает больше')
        self.assertIn('stale evidence', self.held_for(self.run_it(), 'M1-T1')['why'])

    def test_the_newest_verdict_wins(self):
        self.write_tasks(task_md('M1-T2', 'Выдача', 'todo', 'K-01'))
        self.write_audit(('K-01', 'absent', '2026-08-10'),
                         ('K-01', 'implemented', NEW))
        self.assertEqual(self.move_for(self.run_it(), 'M1-T2')['now'], 'done')


class NeverTouched(Fixture):
    def test_a_decision_is_not_a_measurement(self):
        # cancelled/backlog are human decisions. The audit measures code and can say
        # nothing about a decision.
        self.write_tasks(task_md('M1-T1', 'Снята', 'cancelled', 'K-01'),
                         task_md('M1-T2', 'В бэклоге', 'backlog', 'K-01'))
        self.write_audit(('K-01', 'implemented', NEW))
        res = self.run_it()
        self.assertEqual(res['moves'], [])
        for t in ('M1-T1', 'M1-T2'):
            self.assertIn('is a decision', self.held_for(res, t)['why'])


class WritesAreLintValid(Fixture):
    def test_every_written_status_is_in_the_contract_enum(self):
        # Rule 12.14 judges by `fields.status.enum`. A `doing` hardcoded anywhere
        # would pass here silently and break the lint on the next run.
        allowed = set(json.load(io.open(CONTRACT, encoding='utf-8'))
                      ['fields']['status']['enum'])
        for want in ts.FROM_VERDICT.values():
            self.assertIn(want, allowed,
                          '%r не в enum контракта — линтер 12.14 отвергнет' % want)

    def test_apply_writes_the_file_and_journals_every_move(self):
        self.write_tasks(task_md('M1-T1', 'Выдача', 'todo', 'K-01'))
        self.write_audit(('K-01', 'implemented', NEW))
        res = self.run_it(apply=True)
        self.assertTrue(res['applied'])

        # What is asserted is the PARSED value, not the bytes of the string: the writer itself decides
        # whether to put an ASCII token in backticks, and rule 12.14 judges by the same
        # parsed value. A formatting test would break on a change of emitter,
        # saying nothing about whether the behaviour broke.
        path = os.path.join(self.ms, 'history', 'TASKS.md')
        sys.path.insert(0, os.path.join(PLUGIN_DIR, 'skills', 'documents',
                                        'references'))
        import v3                                              # noqa: PLC0415
        again = v3.load_doc(path).item('M1-T1')
        self.assertEqual(str(again.get('status')).strip().lower(), 'done')
        self.assertTrue(again.get('finished'),
                        'закрытая задача осталась без даты — следующий прогон не '
                        'отличит свежее доказательство от старого')

        text = io.open(path, encoding='utf-8').read()
        self.assertIn('Проза задачи.', text, 'писатель затёр прозу вместо того, '
                                             'чтобы пропатчить одну строку')

        rows = [json.loads(l) for l in io.open(
            os.path.join(self.ms, 'history', 'ledger.jsonl'), encoding='utf-8')
            if l.strip()]
        changed = [r for r in rows if r.get('kind') == 'changed']
        self.assertEqual(len(changed), 1, 'правка без строки в журнале — дефект, '
                                          'и правило 12.36 это говорит')
        self.assertEqual(changed[0]['item'], 'M1-T1')
        self.assertEqual((changed[0]['was'], changed[0]['now']), ('todo', 'done'))

    def test_a_second_run_finds_nothing_left_to_do(self):
        # A no-op run: an applied transition is not proposed again. Otherwise the report
        # would show the same work as undone every time.
        self.write_tasks(task_md('M1-T1', 'Выдача', 'todo', 'K-01'))
        self.write_audit(('K-01', 'implemented', NEW))
        self.run_it(apply=True)
        self.assertEqual(self.run_it()['moves'], [])


class LegacyFile(Fixture):
    def test_a_v2_tasks_file_is_an_error_not_a_clean_run(self):
        io.open(os.path.join(self.ms, 'history', 'TASKS.md'), 'w',
                encoding='utf-8').write(
            '# Tasks\n\n<!-- macstack:task=M1-T1 -->\n'
            '```yaml\nstatus: todo\nspec: client/USER-CASES.md#K-01\n```\n')
        self.write_audit(('K-01', 'implemented', NEW))
        res = self.run_it()
        self.assertIn('error', res)
        self.assertIn('migrate', res['error'])


class EveryCommandThatCountsWorkChecksTheStatuses(unittest.TestCase):
    """A command that names the volume of work must first reconcile the statuses.

    The requirement was worded as "all commands", and such a promise holds on
    memory exactly until the first new command. So what is checked is not the intention but the call:
    if a command prints a work list, its text contains `task_status.py`.

    `update` and `reconcile` APPLY it (`--apply`), `check` and `plan` only show.
    The difference is intentional: `check` is declared read-only in its first line, and a command
    that quietly began to write breaks the only thing known about it for certain.
    """

    COMMANDS = os.path.join(PLUGIN_DIR, 'commands')
    MUST_CALL = ('update.md', 'check.md', 'plan.md', 'reconcile.md')

    def _text(self, name):
        return io.open(os.path.join(self.COMMANDS, name), encoding='utf-8').read()

    def test_each_one_calls_the_reconciler(self):
        for name in self.MUST_CALL:
            self.assertIn('task_status.py', self._text(name),
                          '%s отчитывается о работе, не сверив статусы с вердиктами '
                          '— список либо раздут сделанным, либо короче правды' % name)

    def test_check_stays_read_only(self):
        self.assertNotIn('task_status.py" macstack --apply', self._text('check.md'),
                         'check заявлен read-only в первой строке и начал писать')

    def test_update_and_reconcile_apply(self):
        for name in ('update.md', 'reconcile.md'):
            self.assertIn('--apply', self._text(name),
                          '%s только показывает расхождение статусов, но не закрывает '
                          'его — цикл остаётся разомкнутым' % name)


if __name__ == '__main__':
    unittest.main(verbosity=2)
