#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A session is starting: say so if the documents have not been checked against the code for a long time.

Why a separate hook and not Stop. Stop fires on every turn, and a sentence about
falling behind, repeated thirty times in a session, stops being read by the third.
SessionStart fires on a context boundary, not on a turn: start, resume,
/clear, fork and EVERY compaction. The sentence comes back once per stretch of
context, not once per whole session, and that is not a repeat: after a compaction
the earlier sentence is already gone from the context. The boundary still needs
no state file and no counter that could drift away from the truth.

Stop talks about falling behind too, but only when it has ALREADY earned the word:
the code changed and the folder was not touched. Then it is appropriate. Here it
is for when you have just sat down to work and have done nothing yet.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import macstack_freshness                                       # noqa: E402


def main():
    try:
        payload = json.load(sys.stdin) if not sys.stdin.isatty() else {}
    except (ValueError, OSError):
        payload = {}
    cwd = payload.get('cwd') or os.getcwd()

    root = cwd
    while True:
        if os.path.exists(os.path.join(root, 'macstack', 'macstack.json')):
            break
        parent = os.path.dirname(root)
        if parent == root:
            sys.exit(0)          # the project does not use the standard: stay silent
        root = parent

    try:
        line = macstack_freshness.sentence(root)
    except Exception:                                            # noqa: BLE001
        sys.exit(0)              # could not measure: silence is more honest than guessing
    if not line:
        sys.exit(0)

    json.dump({'hookSpecificOutput': {'hookEventName': 'SessionStart',
                                      'additionalContext': line}},
              sys.stdout, ensure_ascii=False)
    sys.stdout.write('\n')


if __name__ == '__main__':
    main()
