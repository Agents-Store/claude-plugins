# LEARNINGS — agent-guard-ops

Fixes, corrections and discoveries made while using this plugin. Newest first.

## 2026-11-30 — hooks: every call asked on Windows

**Problem:** On Windows (Claude Code runs hooks with Git Bash) the guards asked about every Bash command, and on many
hosts about every MCP call and file edit too; `~/.claude/guard-errors.log` filled with `guard-bash.sh failed twice
(exit 126)` and `failed twice (exit 49)`. Users approve prompts blindly when every call prompts.
**Fix:** The interpreter reads the analysis out of the hook file through a short bootstrap instead of receiving it as a
`-c` argument, and the interpreter lookup tries `python3` and then `python` on PATH, taking the first one that really
starts Python 3.7+. New suite `tests/guard-windows.test.sh` plays a Windows host (no system Python, the Microsoft Store
alias as `python3`, the 32,767-character cap on a command line) for all three hooks; three new mutants prove it.
**Root cause:** Two things only Windows has. (1) The Bash analysis is about 117,000 characters, and Windows caps a whole
command line at 32,767, so Python never started ("Argument list too long", exit 126); Linux caps one argument at 128 KiB,
so the same design was close to breaking there too. (2) There is no `/usr/bin/python3`, and `python3` on PATH is often
the Microsoft Store alias, which prints an install hint and exits 9009 (49 as a bash exit code), while the real
interpreter answers to `python`.
**Severity:** Major
