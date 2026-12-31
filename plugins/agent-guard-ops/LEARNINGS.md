# LEARNINGS — agent-guard-ops

Fixes, corrections and discoveries made while using this plugin. Newest first.

## 2026-12-31 — all hooks: the user could not tell from a prompt what would be done

**Problem:** a prompt showed the command (median 718 characters) and a dry English reason with the command in it again.
Of 157 prompts 101 had a description in the user's language, but many named the harmless part of the command only. The
agent does not know which part asks before the guard says so, and the reason of an `ask` never reaches it.
**Fix:** 1.3.0. An ask goes back to the agent first with the finding and how to explain it, then asks. The language
comes from the user's own messages in the transcript, never from an option.
**Watch out:** the transcript holds much that looks like the user: tool results, notifications, other agents, summaries,
pasted text, `[Request interrupted …]`, and rows of another `type` (`api-request-blob`) whose `message.role` is `user`.
The first draft missed the last kind and took the wrong language in 24% of the turns of real sessions; now 0 of 4089. A
fixture written by hand did not show it: measure on real transcripts. A subagent's hook gets the main session's one.
**A text in the chat is no channel:** the first draft asked the agent to write the explanation of an MCP or file call into
the chat. In five live tries none reached the user (a text between two calls is folded into the thinking). The
description of an `echo` worked in four of four.
**Never refuse for ever:** a key made of the call's own text is new for a call that changes with every try (a fresh
request id). Hence the count of refusals in a row.
**Asked by:** the owner (2026-12-31): «максимально user friendly», «на языке, на котором юзер общается».

## 2026-12-30 — guard-bash: nine days of prompts, every one approved, most of them avoidable

**Problem:** an audit of one server counted 157 prompts of the plugin in nine days. The user approved every one, 18 of
them after more than an hour. A release that was tuned on old commands would still have asked about nearly all of them.
**Fix:** 1.2.0. A command that is only written unclearly is refused with a hint the agent reads, instead of a prompt
(`Hint`). Temporary remote branches, a new branch with `switch -C`, `--ipc=host`, a transient timer, `core.editor=true`,
firewall listings, `sh -n` and `scp -i` pass.
**Root cause:** the reason of an `ask` reaches the user only. The agent never learned that `-R "$R"` was the trouble, so
it wrote the same command again the next day. A `deny` reason reaches the agent.
**When adding an ask:** if the agent could remove the doubt by writing the command differently, return a `Hint`.
**Severity:** Major

## 2026-12-19 — hooks (1.1.2): the owner approved the same key for the same host again and again

**Problem:** after 1.1.0 the guard still asked every time a key went to a vendor's API it does not know
(`$SCW_SECRET_KEY` to Scaleway's API: 5 of 48 prompts in two days). A list of vendor hosts in the code would be hard-
coded for one owner, and a list in a project file could be widened by any repository; the per-machine option
`trusted_api_hosts` needs the owner to edit settings for every new service.
**Fix:** the guard remembers the owner's yes. When it asks about a key and a host, it writes the pair under the tool
call's id in its data folder (`CLAUDE_PLUGIN_DATA`); the same hook, registered for PostToolUse, sees that the call ran
in a mode where its ask reached a person (default, acceptEdits, plan, auto; never bypassPermissions or dontAsk), so the
owner approved it, and adds the pair to `approved-sends.json` there. The ask names every pair a yes will remember. The
next send of that key to that host passes; another key, another host, or the pair next to an unapproved key still asks.
A refused call never runs and a failed run is not read as a yes; such a note is dropped after a day. The data folder
lies under Claude Code's plugins folder, which the guards already protect: a Bash or file write there asks (tested).
After every other call the wrapper exits before starting Python.
**Asked by:** the owner (2026-12-19): «я ж не буду постоянно говорить что доверено что нет? … зачем хардкодить».

## 2026-12-17 — hooks (1.1.1): docker stop on another daemon was judged by this machine's containers

**Problem:** the commit review of 1.1.0 (STACKMAKER-129) found that `docker -H ssh://<server> stop <name>`, `docker
--context <ctx> rm -f <name>` and `DOCKER_HOST=… docker …` were checked with `docker inspect` of this machine. A
container of the other server that is not here, or a young one with the same name here, counted as fresh, so stopping
production elsewhere passed. Present since the long-running check came in.
**Fix:** a docker command with a global `-H`/`--host`, `-c`/`--context` or `--config` (alone or in a cluster), or with
DOCKER_HOST, DOCKER_CONTEXT or DOCKER_CONFIG anywhere in the command, is judged like a command for another server
(REMOTE): every container or compose stack it names counts as long-lived and asks. 6 cases (5 asks), 3 mutants.
**Found by:** the security-guidance review of the 1.1.0 commit; the owner chose to close it at once.

## 2026-12-17 — hooks (1.1.0): the owner approved ~600 prompts per 20 sessions; most were false alarms

**Problem:** the audit of 20 parent sessions (2026-12-14, STACKMAKER-125) counted 609 prompts of these guards, every one
approved, most of them at night. 279 were `rm "${D:?}"`: the `?` of the expansion was read as a glob. The rest: a
scratch glob with its own prefix (`rm /tmp/build-run.*`), git in a scratch clone, psql dropping a test database, `nc -z`
probes, a script file piped into bash, example env files, a Sentry region host and the Dokploy provider lists. A replay
of 6000 commands of later sessions found more: chmod's mode read as a path (`chmod 700 f` in a production folder wrote
`<folder>/700`), `crontab -l 2>/dev/null`, `git config <key>` (a read) and the gh credential helper.
**Fix:** each of them passes, with an ask twin in the suite and a mutant: `${NAME:?}` is the variable; a glob passes
only in `/tmp`, `var/tmp` or a job's tmp, in the last component, with a prefix of 3+ characters that is not `tmp` or a
shared name (Claude Code's folders of other users included); git reset, clean and checkout pass in a clone with its own
`.git` directory (no link, no `core.worktree`) under `/tmp` or a job's tmp, named by `git -C <absolute path>` or the
folder the command starts in, when nothing in the command changes folder, links, moves or names a git dir; `DROP
DATABASE` passes for a literal name holding `test`, `e2e` or `ci` as a word; `nc -z` of a literal host without `-e`,
`-c`, `-l` or a proxy. A `${X:-${Y}}` default word that holds another expansion is not read; a path made of it asks.
Seven more shells (ash, mksh, yash, posh, csh, tcsh, fish), `su` and `script` are read like bash: their `-c` string,
their heredoc body and a pipe into them.
**Review before release:** a key sent to a host named after it (`$AIRTABLE_TOKEN` to Airtable's API host) passed in a
draft; anyone who registers `airtable.<tld>` could take the key, so it asks again: list such hosts in
`trusted_api_hosts`. A dry-run push passed too; `--no-dry-run` cancels it, so it asks again. So does a script file piped
into its interpreter (`cat gen.sh | bash`): four reviews in a row found a way to feed that `cat` something else (stdin,
a fifo, a device, a link). And a draft trusted a `cd` before git: a failed `cd` leaves `git clean -fdx` in the project.
A DROP or TRUNCATE inside a young test container passed in a draft too; every review found another way to point its psql
at another database, so it asks again.
**Not changed:** `gh pr merge -R $R` still asks (every way of following the variable produced parser differentials in
review; the ask says to write the repository literally), and Payload rewinds still ask (the config may read another
variable than `DATABASE_URI`).
**Measured:** 6000 Bash commands of recent sessions: 92 asks with 1.0.7, 43 with 1.1.0, none new; every one left was
read and is a real risk or a deliberate ask.
**Root cause:** checks that matched a command's words without what bash makes of them (a `?` in `${…}`, a mode).
**Severity:** Major

## 2026-12-16 — hooks (1.0.7): a heredoc's pipeline ended at a comment; a shell name from braces or a parameter

**Problem:** a third automated security review, of the 1.0.6 commit, found two more ways around the heredoc check. The
text after a body was matched line by line by hand, so a later line ending in `| # note` or `|&` ended the pipeline
before the `ssh host` it feeds. And a shell name was read only after quote removal: `{bash,-s} <<EOF` (brace expansion
makes it `bash -s`), `$'\x62ash'` inside an unclosed `$( … )` and `S=bash; $S <<EOF` were no shell. 1.0.5 and 1.0.6 let
all of them through. The probe that followed the fix found three more of the same kind: a stepped range
(`ba{s..s..1}h`), a backquoted program (`` `cat f` <<EOF ``), and `source /dev/stdin`, `.` and `eval "$(cat)"`, which
run the body. The review of that commit found one more: a parameter inside a name (`ba${X}sh`, `/bin/$S`, `bash$E`).
**Fix:** all the text after a body goes to the splitter, which already ends a pipeline where bash does (it joins a line
after `|`, `&&` or `||`, over comments and blank lines); the hand-made line matching is gone. A name is read after
`$'…'` is decoded and a brace list expanded (the innermost list first, a stepped range with every term of its range;
more than 256 words, or a range longer than that, counts as a shell without building it). A word with a parameter or a
substitution in it is read with a glob in its place, outside redirections; an argument that is only a parameter is not,
since `python3 - "$f" <<'PY'` is common and the parameter may be anything. A program word with a parameter, a
substitution or a backquote in it may be a shell, since what it holds is not known, and so may `eval`, `source` and `.`.
Measured on 6000 commands from the last sessions: one more ask, a script for a remote host written through `$S` (ssh in
a variable) whose body writes `/etc/…`; with `ssh` written out, 1.0.6 asks the same. 33 new cases (23 asks), 14 new
mutants.
**Found by:** the security-guidance reviews of the 1.0.6 and 1.0.7 commits, and the probe after the first fix. The
owner's ruling (2026-12-16): further findings of these reviews go to the tracker, not into another round of this
version.

## 2026-12-16 — hooks: ANSI-C quotes hid names and paths; 1.0.5 hid text after `$( … )#` and after `)]]`

**What happened.** The splitter of 1.0.5 learned comments and `[[ … ]]`, and an automated review of its merge found two
places where it dropped text that bash runs. After the `)` of `$( … )`, `<( … )` or `$(( … ))` it thought a new word
began, so in `echo $(true)#; rm …` it read the `#` as a comment; bash reads `$(true)#` as one word and runs the rest. A
test ended only at a `]]` after a blank, while bash also ends it at a `]]` after an operator: in `[[ ( -n x )]]; rm …;
echo ]]` the guard read everything up to the last `]]` as the test. 1.0.4 asked before both. The probe that followed
found an older hole, there since the first version: nothing in the guard knew ANSI-C quoting. `$'\x72m' -rf /etc`,
`rm -rf $'\057etc'` and `rm -rf $'/etc'` passed, and so did a command after `echo $'\''`, where the guard took the
escaped quote for the closing one and read the rest as quoted text. `$"…"` (a string the locale may translate) left
its `$` on the word.

**The first fix and its review.** The word went on after the `)` of a substitution, a test ended at the first `]]` after
a blank or an operator, and the splitter decoded `$'…'`. The code review of that fix found it unsafe in two ways.
`$$'…'` is the parameter `$$` and a plain quote, but the splitter opened an ANSI-C string there, so `echo $$'\' ; rm …
#'` passed. And the early end of a test is not always bash's end: a `]]` inside a regex group, an extglob group `@( … )`
or `$( … )` is text to bash, so `[[ x =~ (]] #) ]]; rm …` gave the guard a test, then a "comment" that hid the command.
The same review found older ways around the splitter: `\x{72}`, a line continuation between `$` and the quote, `\$'…'`
inside backticks, a substitution that `eval` or `sh -c` runs, a quoted `)` inside `"$( … )"`, a quote or an escaped
backtick inside backticks, `<<EOF` inside quotes or a comment, and a substitution in an unquoted heredoc body.

**Fix.** A comment no longer hides anything: the text the splitter drops as a comment is read as a command too, and so
is the inside of a test that holds another `]]` word (bash may have ended the test there). A test without one ends where
bash ends it and is not read, so `=~ (zsh|bash)` is no pipe into bash. `$` opens `$'…'` only when it is not the second
half of `$$`, also across a line continuation. `$'…'` decodes `\x{…}` as well, and inside backticks it ends at the
backtick. Inside backticks a quote ends at the first unescaped backtick, the text is unescaped the way bash does (`\$`,
`` \` ``, `\\`) and nested backticks are read. The end of `$( … )` is found a second time with quotes and comments
respected. `eval` and `sh -c` read the substitutions in their text, with and without the backslash before `$`. A `<<`
inside quotes or a comment opens no heredoc, and the substitutions in a body with an unquoted delimiter are read.

**The review of the fix.** It found three more ways through. The second reading of `$( … )` doubled the work at every
`$(')'`, so thirty of them kept the guard busy past its 15 seconds, and a hook that runs out of time decides nothing. A
heredoc inside `"$( … )"` was no longer taken out (1.0.5 took it out), so a `)` line in its body ended the substitution
early and hid the lines after it; the same mistake asked about Claude Code's own commit-message form, `git commit -m
"$(cat <<'EOF' … )"`. And the comment text read again was read from the starting folder, without the `cd` before it or
the `ssh` around it. It also found a `$( … )` end that missed `${…}` and case patterns, delimiters with more word after
them (`<<E-OF`, `<<EOF'X'`), `<<` inside `$(( … ))` or `${…}`, and `ssh host <<EOF` and `docker exec -i c sh <<EOF`
bodies taken for data.

**Fix, last round.** Substitutions are remembered per text, and a command that takes more than 10 seconds to read asks.
Heredocs are found two ways, line by line as in 1.0.5 and by a scan that follows quotes, `$( … )` inside double quotes,
backticks, comments, `${…}` and arithmetic, and the command asks if either reading asks. A body that `bash`, `sh`, `ssh`
or `docker exec … sh` reads is checked as commands. The text of a comment, and the inside of a doubtful test, are read
as commands in their place, one subshell deeper, so the folder and the remote server around them count; a substitution
after a `cd` is read in that folder. The end of `$( … )` knows `${…}`, case patterns and line continuations. 168 new
cases (115 asks), 2 changed, 73 mutants. Measured on 6000 commands from the last sessions here: the same 91 asks as
1.0.5, not one more. Still open, as before: a brace list (`rm -rf {/etc,/tmp/x}`) and a variable set earlier in the same
command (`X=/etc; rm -rf "$X"`) are not expanded.

**The security review of the commit** found the last three. Whether a shell reads a heredoc body was decided from the
text in front of `<<` on its own line only, so `<<EOF bash`, a `bash \` on the line before and `bash -c "$(cat)" <<EOF`
passed, as they did in 1.0.5; a `-c` anywhere on the line counted as "the shell reads no stdin"; and a broad `except
Exception` in a docker or git lookup could swallow the time limit. Now the pipeline the heredoc feeds decides, before
and after `<<` and across continued lines, `-c` or not, while a command beside it after `&&` or `;` does not (`bash x.sh
&& cat > notes <<EOF` writes a file); and the time limit is a BaseException.

**The second security review of the commit** found two more ways around it, and a probe of the fix a third. A shell name
was matched as written, so `b'a'sh`, `ba\sh`, `"bash"` and `/bin/b*sh` were no shell; the pipeline was read from the
heredoc's own line, so `cat <<EOF |` with `ssh host` on the line after the body, and a group or subshell closed after it
(`} | ssh host`), passed; and a heredoc in a group inside `$( … )` or backticks passed the same way. Now quotes and
backslashes are taken out of a name and a glob that matches a shell counts; the text after the body is added for the
splitter to decide (the next line, over blank, comment and continued lines, or all of it inside a group or an unclosed
`(` or backtick); and a `|`, `&&` or `||` at a line end joins the next line in the splitter itself, which also closes
`cat .env |` with `curl` on the next line.

**Found by:** the security-guidance review of the 1.0.5 merge (the first two); a probe of other quoting forms the
same afternoon (ANSI-C); the code review of the fix (the rest); its re-review (the last round); the two security reviews of the commit.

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
