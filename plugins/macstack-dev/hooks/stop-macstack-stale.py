#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Work has ended, the code changed, the macstack/ folder did not. Say so.

Why a hook and not a linter rule. This plugin has rules and they are good, but
they all fire when someone TYPES `/macstack-dev:check` themselves. And the one
who does not type it is exactly the one in a hurry, that is, the one whose
documents drift from the code. A check you must remember to run catches only the
disciplined.

Soft and on purpose. It returns `additionalContext`: the agent gets feedback,
the turn is not interrupted, nothing is blocked. The hard variant, refusing to
let you commit, is reliable only until the first small edit, after which people
start working around it, and then it catches no one.

It stays silent whenever it is unsure: no git, no folder, nothing to compare. A
hook that speaks out of turn teaches people to ignore it, and then it does not
fire the one time it was needed.
"""
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import macstack_freshness                                       # noqa: E402

# Changes that do not alter the system's behaviour and are therefore no reason to
# touch the documents. The list is short on purpose: the longer it is, the more
# real edits slip past.
IGNORED_SUFFIX = ('.lock', '.log', '.snap')
IGNORED_PREFIX = ('.env', '.claude/', '.github/', 'node_modules/')
IGNORED_NAME = ('package-lock.json', 'pnpm-lock.yaml', 'yarn.lock',
                'poetry.lock', 'Cargo.lock', 'uv.lock')


def quiet(reason=''):
    """Silence is not an error. Exit with zero and no output."""
    if os.environ.get('MACSTACK_HOOK_DEBUG'):
        sys.stderr.write('macstack-hook: staying quiet (%s)\n' % (reason or 'nothing to say'))
    sys.exit(0)


def reminded_marker(session_id):
    """Marker file for "already reminded in this session". Without a session id there is no marker."""
    if not session_id or not re.match(r'^[A-Za-z0-9_-]+$', session_id):
        return None
    base = os.environ.get('XDG_CACHE_HOME') or os.path.join(os.path.expanduser('~'), '.cache')
    return os.path.join(base, 'macstack-dev', 'stop-reminded', session_id)


def mark_reminded(marker):
    """Set the marker and remove markers older than two weeks. Any error is silent."""
    try:
        d = os.path.dirname(marker)
        os.makedirs(d, exist_ok=True)
        open(marker, 'w').close()
        old = time.time() - 14 * 86400
        for name in os.listdir(d):
            f = os.path.join(d, name)
            if os.path.getmtime(f) < old:
                os.remove(f)
    except OSError:
        pass


def run(args, cwd):
    try:
        p = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    return p.stdout.decode('utf-8', 'replace')


def find_root(start):
    """The nearest directory upward that contains macstack/macstack.json."""
    d = os.path.abspath(start)
    while True:
        if os.path.exists(os.path.join(d, 'macstack', 'macstack.json')):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def interesting(path):
    if path.startswith('macstack/'):
        return False
    base = os.path.basename(path)
    if base in IGNORED_NAME or path.startswith(IGNORED_PREFIX):
        return False
    if path.endswith(IGNORED_SUFFIX):
        return False
    return True


def main():
    try:
        payload = json.load(sys.stdin) if not sys.stdin.isatty() else {}
    except (ValueError, OSError):
        payload = {}
    # A repeat entry of the same hook: a second hint about the same thing is superfluous.
    if payload.get('stop_hook_active'):
        quiet('already fired this turn')
    # Once per session: a reminder repeated on every turn stops being read, and in
    # parallel sessions with a perpetually dirty tree it went out on nearly every turn.
    marker = reminded_marker(payload.get('session_id'))
    if marker and os.path.exists(marker):
        quiet('already reminded in this session')

    cwd = payload.get('cwd') or os.getcwd()
    root = find_root(cwd)
    if not root:
        quiet('no macstack/ folder — the project does not use the standard')

    status = run(['git', 'status', '--porcelain'], root)
    if status is None:
        quiet('git does not answer or this is not a repository')

    changed = []
    for line in status.splitlines():
        if len(line) < 4:
            continue
        p = line[3:].strip().strip('"')
        if ' -> ' in p:                       # a rename
            p = p.split(' -> ')[-1]
        changed.append(p)
    if not changed:
        quiet('the working tree is clean')

    touched_macstack = [p for p in changed if p.startswith('macstack/')]
    if touched_macstack:
        quiet('macstack/ was already touched: %d' % len(touched_macstack))

    code = [p for p in changed if interesting(p)]
    if not code:
        quiet('only things that do not change behaviour have changed')

    shown = ', '.join(sorted(code)[:4]) + (' and %d more' % (len(code) - 4) if len(code) > 4 else '')
    msg = (
        'Uncommitted changes outside macstack/: %d (%s). The macstack/ folder has not '
        'been touched.\n'
        'If the behaviour of the system changed, run /macstack-dev:update: it '
        'reconciles the documents with the code, rebuilds generated/ and records for '
        'the client what changed.\n'
        'If an entity, route, job or role appeared that is not in the '
        'documents, run /macstack-dev:check --new.\n'
        'If this is an edit that does not change behaviour, just say so and move '
        'on — this is a reminder, not a prohibition.'
        % (len(code), shown)
    )
    # We talk about the documents falling behind ONLY here, together with a message
    # that has already been earned. A separate sentence about it on every turn would
    # be noise that is always the same, and such noise teaches people not to read
    # the rest either.
    stale_line = None
    try:
        stale_line = macstack_freshness.sentence(root)
    except Exception:                                            # noqa: BLE001
        stale_line = None
    if stale_line:
        msg += '\n' + stale_line
    if marker:
        mark_reminded(marker)
    json.dump({'hookSpecificOutput': {'hookEventName': 'Stop',
                                      'additionalContext': msg}},
              sys.stdout, ensure_ascii=False)
    sys.stdout.write('\n')
    sys.exit(0)


if __name__ == '__main__':
    main()
