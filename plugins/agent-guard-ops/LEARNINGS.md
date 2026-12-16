# LEARNINGS — agent-guard-ops

Fixes, corrections and discoveries made while using this plugin. Newest first.

## 2026-12-16 — hooks: a command inside a group, a subshell or a function body passed unread

**Problem:** the deletion of a system folder wrapped in `{ …; }`, `( … )`, a function body `f() { …; }`, a case arm,
`coproc` or `exec` passed without a prompt, while the same deletion alone asked. The splitter cut a command only at
`;`, `|`, `&&`, `||`, `&` and newlines, so the program word was `{` or `(rm`, which no check knows.
**Fix:** a bare `(` and `)` split the command too, and each piece carries its subshell depth; `$(`, `<(` and `>(`
stay inside their word as before. `{`, `}`, `function NAME`, `coproc` and `exec` are dropped in front of the command
they run, and a redirection in front of the command word is checked, then skipped: dropping `}` once turned
`} >/etc/hosts` into a program named `hosts`. The splitter knows `case … in … esac` (a pattern, `a|b)`, runs nothing
and is no pipe), keeps `[[ … ]]` whole and drops a `#` comment. What that model drops is hidden from every check, so
it is strict: a case is followed only at the nesting level where it opened, a comment starts only where bash starts
one (not after an escaped blank or a backtick), and a text that does not fit
(a case left open, a `)` where the case expects `in`, an operator in a pattern, a `[[` without `]]`) is read again
without the model. Where a subshell ends cannot always be told for sure,
and an unknown folder lets a command pass, so with a subshell in the text the guard reads it twice, a `cd` inside it
ended and kept, and asks if either reading asks; an empty piece between two sibling subshells carries the depth. The
pipe checks take a whole `( … )` or `{ …; }` group, with the redirections after it, as one stage, and find `psql`
inside a group. A shell that reads a heredoc inside a group still has its body read. The `&` of `2>&1` and `&>`
ends no command (in 1.0.4 `>/dev/null 2>&1 rm …` passed), the `|` of `>|` neither, and `|&` is a pipe. A `<<` or
`<>` in front of the command and a redirection in front of `cd` are read. The Python part now reaches the interpreter
through a descriptor, not as a `-c` argument: it grew past the 128 KiB Linux allows for one argument, and every
command asked (exit 126). 126 cases, 79 of them asks, and 35 mutants. `tests/mutants.sh` ended with
`! cat … | grep -q`, which could exit 0 with a surviving mutant (grep stops early, cat dies of SIGPIPE, pipefail);
grep now reads the verdicts itself.
**Found by:** the first version of this fix lost a redirection glued to `}`, `)` or `exec`, which 1.0.4 caught; the
code review (Opus) found it with the sibling subshells, the heredocs in groups, the `{ }` pipes and two false alarms
(`[[ … =~ (a|bash) ]]`, `case … in a|bash)`), all fixed here. Its re-review found that the case model could lose
track (`((case)); for … in …`, a case inside backticks, an `in` inside `$( )`) and hide the rest of the text, and that
an escaped blank before `#` opened a comment: both asked in 1.0.4, both fixed here by the strict model above.
**Root cause:** the guard was tested on simple commands and on the forms of a word, not on the compound commands of
the shell grammar.
**Severity:** High

## 2026-12-15 — tests: a case label ran its own sample command and deleted a system folder of a server

**Problem:** the sample commands stand in the bash source of `tests/guard-bash.test.sh`. A new case, not published yet,
had its label in double quotes with a command substitution in it. Bash ran that substitution while reading the line, as
root, on a live server, before the hook was called. The header of `common.sh` said no command of a test is executed.
**Fix:** `common.sh` and `mutants.sh` refuse to start as root or outside a container; `tests/in-container.sh` runs a
suite in a throwaway one (ordinary user, no network, no host folder), and CI uses it too.
**Root cause:** destructive text kept where a shell parses it, in a suite trusted to be harmless without isolation.
**When adding a case:** single quotes for the label and the command.
**Severity:** Critical

## 2026-12-01 — hooks: the Bash and MCP guards blocked every call on macOS /bin/bash 3.2

**Problem:** On a Mac without a newer bash on PATH, Claude Code runs a hook as `bash <hook>` with bash 3.2. There
`guard-bash.sh` and `guard-mcp.sh` did not even parse: bash exited 2 on a syntax error, Claude Code took exit 2 as a
block, and every Bash call (and every MCP call) of the session stopped with a hook error. `guard-files.sh` parsed only
by luck of its quotes.
**Fix:** the Python of each hook is read with `IFS= read -r -d '' py_script <<'PYEOF' || true` instead of
`py_script="$(cat <<'PYEOF' … )"`, and the fresh re-read after a failure looks for the new line.
`tests/old-bash.test.sh` runs every hook under bash 3.2 (skips where `/bin/bash` is newer; `OLD_BASH` points it at
one); the whole `guard-bash` suite was also run with the hooks under bash 3.2, with the same results as under bash 5.
**Root cause:** bash before 4.0 parses a heredoc inside `$(…)` as part of the substitution's shell text, so quotes and
parentheses of the Python (`(?<!<)` in guard-bash, `(^|/)` in guard-mcp) end the substitution early. Bash 4+ reads
the heredoc first.
**Severity:** Critical

## 2026-11-30 — guard-bash: nginx run with a configuration of its own, and `nginx -s stop`

**Problem:** An agent on a shared host checked a site config by running the host's nginx binary as root with a test
file (`nginx -t -c /tmp/…/n.conf`, then `nginx -c … -s stop`). The guard let it through. The test config named no
`user`, so nginx chowned its compiled-in temp folders (`client_body_temp_path`, `proxy_temp_path` and the rest) to `nobody`. The running
nginx (user `www-data`) could no longer buffer a response to disk, and every response larger than its memory buffers
was cut after about 64 KB: a web app behind it loaded as a blank page while its API still answered. The host's own
`nginx -s stop` and `-s quit` also passed silently, although the README promised that stopping nginx asks.
**Fix:** `check_infra` asks before `nginx`, `openresty` or `angie` with `-c`, `-p` or `-g` (read letter by letter, so
`-tc file` and `-c/tmp/x` count) and before `-s stop` / `-s quit`. The question points to a throwaway container for
testing a config. Tests and mutants in `tests/guard-bash.test.sh` and `tests/mutants.sh`.
**Root cause:** nginx creates and chowns its temp paths during startup even in `-t` mode, and as root it defaults its
worker user to `nobody` when the config has no `user` directive. A config test on the host is a write to the host.
**Severity:** Major
