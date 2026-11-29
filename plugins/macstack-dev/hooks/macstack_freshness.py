# -*- coding: utf-8 -*-
"""How far the documents have fallen behind the code. One implementation for both hooks AND the linter.

Rule 12.17 and both hooks ask the same thing: how many days ago the documents were
last checked against the code, and whether they have outlived their budget. Three
answers to one question were counted as three separate pieces of code, and two of the copies drifted apart:

  * the threshold. The schema describes `freshness_days` INSIDE `docRef`, that is,
    per document (`docs.files.<key>.freshness_days`), while the linter and the hook
    read the single top-level `docs.freshness_days`, which the schema does not have.
    The setting the documentation promises did nothing; an undocumented one worked.
    Now `budget()` reads both: the document first, then the shared one, then 30.

  * the audit date. The linter advanced the clock from the ledger AND from `archive/reviews/`,
    for projects reviewed before the verdicts moved into the ledger. The hook read
    only the ledger. On such a project the linter stayed silent while the hook at session start said
    "never reconciled", which is exactly the divergence this module
    was written to prevent, happening inside the module itself.

Hence the rule: the counting happens here, callers come here. `rules_hygiene.py` imports this
file (`lint_folder.py` puts the path on sys.path, exactly as it already does for `documents/references`).
The divergence is now impossible not because someone watches for it but because the copy
no longer exists.
"""
import datetime
import io
import json
import os
import re

DEFAULT_DAYS = 30
# The documents contract: the same file the linter reads. The list of
# generated documents is NOT duplicated here: a copy would drift silently, and the first
# sign would be the hook counting six documents while the rule counts five.
_CONTRACT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         '..', 'skills', 'documents', 'references',
                         'doc-contracts.json')

_REVIEW_DATE = re.compile(r'^(\d{4}-\d{2}-\d{2})-.*-conformance\.md$')


def _load(path):
    try:
        with io.open(path, encoding='utf-8') as fh:
            return json.load(fh)
    except (IOError, ValueError):
        return None


def _date(value):
    """A date or None. Anything that is not a YYYY-MM-DD string is not a date.

    The value comes from a file that may not have passed schema validation: `reviewed:
    20260101` without quotes reads as a number and once killed rule 12.17 entirely.
    A hook that crashed on a bad value stays silent, and looks exactly like a hook
    with nothing to say.
    """
    try:
        return datetime.date(*[int(x) for x in str(value).split('-')])
    except (ValueError, TypeError):
        return None


def _generated_keys():
    c = _load(os.path.normpath(_CONTRACT)) or {}
    return set(k for k, d in (c.get('documents') or {}).items()
               if isinstance(d, dict) and d.get('generated'))


def _positive_int(value):
    """An integer above zero or None. `True` is not a number: bool inherits from int, and
    `freshness_days: true` would otherwise pass as a budget of one day."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def budget(docs, entry=None):
    """A document's shelf life in days: its own, then the shared one, then 30.

    The schema describes `freshness_days` per document, and that makes sense: business logic
    lives longer than user cases, and one shared budget gives either noise or
    false calm. The shared value remains as the default for the folder.
    """
    docs = docs if isinstance(docs, dict) else {}
    if isinstance(entry, dict):
        own = _positive_int(entry.get('freshness_days'))
        if own:
            return own
    return _positive_int(docs.get('freshness_days')) or DEFAULT_DAYS


def bad_budget_values(docs):
    """The `freshness_days` values that are set but are not a budget number:
    [(where, value)]. Rule 12.17 reports them; the hook quietly takes the default.

    A separate function because "a bad value" and "no value" are different
    events: the second is normal, the first means the person wanted to set a budget and
    missed, and the budget meanwhile quietly became thirty.
    """
    docs = docs if isinstance(docs, dict) else {}
    out = []
    top = docs.get('freshness_days')
    if top is not None and _positive_int(top) is None:
        out.append(('docs.freshness_days', top))
    for key in sorted((docs.get('files') or {})):
        entry = (docs.get('files') or {}).get(key)
        if not isinstance(entry, dict):
            continue
        own = entry.get('freshness_days')
        if own is not None and _positive_int(own) is None:
            out.append(('docs.files.%s.freshness_days' % key, own))
    return out


def last_audit(macstack_dir):
    """The day the documents were last checked against the code, or None.

    The meaning is ONE for the whole folder ("counts as a check"), not per document: the project
    is reviewed as a whole, and a verdict moves the clock for all documents at once.

    It is read from `history/ledger.jsonl`, rows of `kind: audit`. It used to be read from
    `history/reviews/<date>-*-conformance.md`; when the verdicts became ledger
    rows, the folder moved to `archive/`, and the read began returning None on every
    project, so the clock quietly stopped advancing. That is why `reviews/` and
    `archive/reviews/` are still read: without them the documents of a project
    reviewed before the move look as if they were never reconciled.

    The argument is the macstack/ folder, not the project root.
    """
    best = None
    led = os.path.join(macstack_dir, 'history', 'ledger.jsonl')
    if os.path.exists(led):
        try:
            with io.open(led, encoding='utf-8') as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        # One broken line must not cost the whole ledger: it is
                        # append-only and is appended to on a live project, so a
                        # truncated last line is routine, not a breakage.
                        continue
                    if not isinstance(row, dict) or row.get('kind') != 'audit':
                        continue
                    d = _date(row.get('date'))
                    if d and (best is None or d > best):
                        best = d
        except IOError:
            pass
    for reviews in (os.path.join(macstack_dir, 'history', 'reviews'),
                    os.path.join(macstack_dir, 'history', 'archive', 'reviews')):
        if not os.path.isdir(reviews):
            continue
        try:
            names = os.listdir(reviews)
        except OSError:
            continue
        for name in names:
            m = _REVIEW_DATE.match(name)
            if not m:
                continue
            d = _date(m.group(1))
            if d and (best is None or d > best):
                best = d
    return best


def survey(root, today=None):
    """(never_reconciled, [(name, days)], threshold), or None when there is nothing to measure with.

    `root` is the PROJECT root; the specification folder is looked up in it as `macstack/`.
    The threshold in the answer is the folder-wide one: the human-facing sentence is one for all documents, and
    each document's own budget was already applied when choosing which of them got into it.
    """
    macstack_dir = os.path.join(root, 'macstack')
    spec = _load(os.path.join(macstack_dir, 'macstack.json'))
    if spec is None:
        return None
    docs = spec.get('docs') or {}
    files = docs.get('files') or {}
    if not files:
        return None

    today = today or datetime.date.today()
    lift = last_audit(macstack_dir)
    generated = _generated_keys()

    never, old = [], []
    for key in sorted(files):
        entry = files[key]
        if not isinstance(entry, dict):
            continue
        # A generated document is not reconciled with the code: it is rebuilt, and rule 12.18
        # is responsible for that. Demanding a "last reconciled" date from it
        # means demanding a check that does not exist for it.
        if key in generated:
            continue
        d = _date(entry.get('reviewed'))
        if d is None:
            # A dash is not "fresh", it is "never reconciled", and that is worse
            # than stale: a stale document was at least correct once.
            never.append(key)
            continue
        if lift and lift > d:
            d = lift
        age = (today - d).days
        if age > budget(docs, entry):
            old.append((key, age))
    if not never and not old:
        return None
    return never, sorted(old, key=lambda x: -x[1]), budget(docs)


def sentence(root, today=None):
    """One sentence for a human, or None when there is nothing to say."""
    got = survey(root, today)
    if not got:
        return None
    never, old, limit = got
    parts = []
    if never:
        parts.append('never reconciled: %s' % ', '.join(never[:5])
                     + (' and %d more' % (len(never) - 5) if len(never) > 5 else ''))
    if old:
        parts.append('not reconciled for over %d days: %s'
                     % (limit, ', '.join('%s (%d)' % kv for kv in old[:4]))
                     + (' and %d more' % (len(old) - 4) if len(old) > 4 else ''))
    return ('Documents and code: %s. Reconcile with /macstack-dev:check --code; it writes '
            'a verdict per case to the journal and moves the dates.' % '; '.join(parts))
