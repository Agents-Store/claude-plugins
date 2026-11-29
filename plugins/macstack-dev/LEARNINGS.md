# LEARNINGS — macstack-dev

Accumulated feedback and fixes. Fixes use: date, type, Problem / Fix / Root cause /
Severity. Enhancements use: date, component, Feature / Implementation / Rationale.

## 2026-08-09 — initial release notes

- **Schema source of truth**: the bundled `macstack.schema.json` is a copy of the
  standard (then kept in a private ops repository, `docs/macstack/`). When the standard
  moves to its own repo/Software Directory, update the bundled copy AND this note.
- **Infisical CLI gotcha** (baked into infisical-env skill): the CLI keeps one ACTIVE
  instance; `--domain` is ignored on authenticated reads — always
  `infisical login --domain=…` before pulling from a different self-hosted instance.
  *(Obsolete since CLI 0.43.134 — see the 2026-10-03 entry at the end of this file.)*
- **Env rendering**: values must be written as `KEY='value'` (single quotes, POSIX
  escape for embedded quotes) or multiline PEM/JWT values break `source .env`.
- **Scaffold order is the product**: prototype → stack plugins → dev plugins. Every
  violation observed in testing produced files that contradicted the architecture.

## 2026-08-09 — first real init-project run (a directus+nextjs project)

- **Finding / Fix**: the audited project's `.mcp.json` contained HARDCODED credentials
  (an xc-mcp-token and a Figma API key). init-project's audit table already reads
  `.mcp.json` — added an explicit rule: flag any literal token/key found there as a
  SECURITY open_question (rotate + move to `${VAR}`). Root cause: real projects drift;
  the audit must treat `.mcp.json` as a secrets-scan surface, not just an MCP inventory.
  Severity: high.
- **Finding**: deep `grep` over `src/` can hang minutes on cloud-synced folders (iCloud
  file materialization). Fix baked into practice: derive entities from schemas/types
  with a timeout; on timeout record collection names as open_questions instead of
  blocking. Severity: medium.
- **Validation**: generated macstack.json passed schema + all integrity rules on the
  first run; legacy stack.json mapped cleanly (layers→software, plugins→context.plugins,
  parent→prototype candidate + open_question).

## 2026-08-09 — the standard moved to GitHub (v1.1.0)

- The canonical home is now **github.com/macstacks/macstack** (schema, examples,
  scripts/lint.py) + **github.com/macstacks/registry** (categories, software
  passports, entity/trigger/agent templates). All skills are GitHub-first with the
  bundled copies as offline fallbacks; the bundled schema's `$id` points at the raw
  URL. When the schema changes upstream, refresh the bundled copies in
  `skills/lint/references/` in the same PR.

## 2026-08-09 — v1.2.0: feedback loop + dual-source env

- **feedback skill/command added** (mirrors plugin-creator's loop, extended with
  routing): plugin problems → plugin skills; schema problems → macstacks/macstack
  (+ MANDATORY mirror sync: the bundled schema copy here and any project mirrors);
  registry problems → macstacks/registry. A fix applied to a mirror gets silently
  overwritten — always fix at the source, then sync mirrors in the same session.
- **infisical-env now collects variables from TWO sources**: macstack.json
  resources.accesses (architecture) ∪ the env tokens required by the project's
  enabled Claude plugins (settings.json enabledPlugins → stack plugin .mcp.json
  ${VAR} + .env.example + settings.local.json env block). .env.prod/.env.dev are
  always created; required-but-empty keys stay visible as KEY='' with a FILL ME
  comment. Cross-check keeps macstack.json the superset registry of tokens.

## 2026-08-21 — lint/references: schema mirror synced to rev 9 (retroactive entry)

**Problem:** the bundled `macstack.schema.json` was synced to upstream rev 9
(`identity.industry`, commit `036314f`) without a LEARNINGS entry, even though the
feedback skill requires one per change. The gap made the mirror's actual revision
invisible from inside the repo.
**Fix:** entry recorded here; the rev-10 sync below follows the rule.
**Root cause:** the sync was a `chore` commit and the rule lives in the `feedback`
skill, which a plain mirror refresh does not invoke.
**Severity:** Minor — but it is why the mirror's revision is only discoverable by a
network `diff`. A rev marker inside the schema would close this properly.

## 2026-08-24 — project-docs / docs-merge / docs-migrate: the `macstack/` folder

**Feature:** the plugin now owns a standardized `macstack/` folder, not just a lone
`macstack.json`. Beside the spec live the documents a project actually accumulates:
`USER-CASES.md` (cases per role, versioned), `BUSINESS-LOGIC.md`, `OPEN-QUESTIONS.md`
(§A owed by the client · §B deferred by us, each with the trigger that makes deferral
unsafe), `DECISIONS.md` plus dated rulings that each record their cost if wrong, an
immutable `inbox/` for client material, `deltas/`, `reviews/`, and an append-only
`log.md`. Incoming client edits go through a gated loop instead of being merged by
hand: intake → delta of contradictions and additions → owner rulings → cases → logic
→ spec → open questions → journal.

**Implementation:** three skills — `project-docs` (the standard: layout, path
resolution, ID spaces, anchors, language rule, invariants), `docs-merge` (the loop,
four human gates, plus a 3b bypass that skips the ceremony when there are no
contradictions), `docs-migrate` (`disable-model-invocation: true`; one-shot relocation
of a grown-organically `docs/`). Three commands: `/docs`, `/docs-merge`,
`/docs-migrate`. Structure is defined once in
`skills/project-docs/references/doc-contracts.json`, read by both the writer and the
linter, so the two cannot drift. `lint` gains rule group 12; `setup` gains a real
resolver (`macstack/macstack.json` → legacy `./macstack.json` → upward search; both
present is an error). Schema rev 10 adds `docs`, `$defs/{docRef,openItemRef,decisionRef}`,
`lifecycle.decisions[]` and `roles[].cases`, all additive with format still `"1.0"`.

**Rationale:** the loop was not invented here — it was reverse-engineered from a live
project that had already grown 25 markdown files in 15 days and was running the cycle
by hand. Three things that project taught, now enforced:

- **Prose does not belong in JSON.** Its `lifecycle.open_questions` had drifted into
  17 prose entries, several over 800 characters, and `needs_from_client` restated five
  of them — a second, uncontrolled copy that had already disagreed with the markdown
  once and needed manual reconciliation. Both are now pointer arrays; the text lives in
  `OPEN-QUESTIONS.md`, and `needs_from_client` is a derived view the linter can check.
- **Anchors, not headings.** Section anchors (`<!-- macstack:section=… -->`) are what
  make `docs.language` implementable: prose and headings translate freely, the linter
  greps the anchor. Fixed English headings would have forced every document into one
  language.
- **Homoglyphs are a real defect class, not a hypothetical.** The project's delta file
  numbered its contradictions with U+041A CYRILLIC CAPITAL KA, so `grep "K-1"` returned
  nothing at all — silently. ID tokens are now ASCII-only by rule, and lint 12.3 checks
  the codepoint rather than the glyph. Dogfooding caught this twice: the first draft of
  `project-docs` illustrated the trap by printing the Cyrillic character, which its own
  rule then flagged. The illustration now names the codepoint instead.

Also fixed in passing: `plugin.json` (1.3.0) and `marketplace.json` (1.2.0) had drifted
apart despite the plugin's own rule requiring parity — both are now 1.4.0;
`coverage-areas.json` was bundled but missing from the README's fallback list; the
`examples` skill still pointed at the pre-GitHub location of the canonical examples.

## 2026-08-24 — lint/references: the schema mirror was AHEAD of upstream · **CLOSED same day**

**Closed 2026-08-24:** rev 10 landed as `macstacks/macstack@65b76c7`, and rev 11
(`cecea1e`, the `tasks` and `changelog` entries) followed the same day. Mirror and
source are identical — verified through the API rather than the CDN-cached raw URL,
for the reason the entry below this one records. The
entry stays because the drift was real while it lasted and the reasoning is what makes
the next one recoverable.

**The drift, as it stood.** `skills/lint/references/macstack.schema.json`
carries rev 10 (the `docs` section, `$defs/{docRef,openItemRef,decisionRef}`,
`lifecycle.decisions[]`, `roles[].cases`) while
`github.com/macstacks/macstack@main` is still at rev 9 (`036314f`). The owner chose to
ship the plugin first and land the standard separately.

Nothing breaks while this holds: the schema has no `additionalProperties: false`, so a
`macstack.json` carrying the new fields validates against rev 9 too, and the rev-10
mirror validates every rev-9 file — verified against the four canonical examples with
upstream's own `scripts/lint.py` (0 warnings) plus two live project files.

**How it was closed** — the same recipe, kept for the next time the mirror leads:

```bash
git clone https://github.com/macstacks/macstack.git && cd macstack
cp <plugins>/macstack-dev/skills/lint/references/macstack.schema.json schema/macstack.schema.json
python3 scripts/lint.py examples/*.macstack.json    # must be OK, 0 warnings
git commit -am "feat(schema): the macstack/ folder — docs section and pointer-form lifecycle (rev 10)"
```

Then verify the mirror matches again, per the rule in `skills/feedback/SKILL.md`:
`curl -fsSL https://raw.githubusercontent.com/macstacks/macstack/main/schema/macstack.schema.json | diff - skills/lint/references/macstack.schema.json`

**Why this entry exists:** the mirror carries no rev marker, so drift is invisible from
inside the repo without a network diff — the same gap the retroactive rev-9 entry above
records. Until a rev marker exists in the schema itself, a LEARNINGS note is the only
thing that makes a known drift discoverable, and the only thing that says when it ended.

## 2026-08-24 — test-cases: TEST-CASES.md derived from the acceptance bullets

**Feature:** the folder gains a seventh document. `TEST-CASES.md` says **how** each
"Готово, если" bullet of `USER-CASES.md` is verified — at least one test per bullet,
each tagged `auto` (naming the test title that proves it) or `manual` (with
preconditions and steps a person can follow). Ids carry their case: `C-06.T3`, so
`grep 'C-06\.'` finds every check for that case. Section order mirrors USER-CASES so
the two read side by side. New skill `test-cases`, new command `/macstack-dev:test-cases`,
new contract entry, `docs.files.test_cases` in the schema, lint rules 12.11 and 12.12.

**Implementation:** derivation is incremental and id-addressed. An existing test keeps
its hand-refined steps — those are the point of the document and are never regenerated
over; a bullet with no test gets one appended; a test whose bullet is gone is struck,
not deleted. The header names the `USER-CASES.md` version it was derived from, and lint
warns when that falls behind. `docs-merge` now re-derives in the same pass that changes
an acceptance bullet, because a changed bullet leaves the coverage table lying.

**Rationale:** the chain already existed in practice but had a hole in the middle.
`USER-CASES.md` says what must be true; `reviews/*-conformance.md` records what was
found the day somebody checked. Nothing said how to check — so each audit re-invented
its own method, and the only record of a check was a dated review that nobody re-runs.
Three rules came out of reading real acceptance bullets rather than imagining them:

- **One case mixes both kinds.** C-06 in the live project asserts both
  "вернуть заказ без указания причины можно всегда" (a return can always be made without
  giving a reason — a machine can decide that) and
  "предупреждение написано спокойно: это не обвинение" (the warning is written calmly, it
  is not an accusation — only a person can). Splitting the document by automation
  would tear the case in half, so the tag lives on the test, not on the file.
- **`auto` describes how it is checked today**, not what could be automated one day.
  An aspirational tag is how a coverage table starts lying.
- **A prohibition needs two assertions**, not one: the platform refuses, and the refusal
  explains itself. A silent refusal passes a naive test and fails the case.

The sharpest rule is about what NOT to write: if verifying a bullet needs a fact the
case does not state — a threshold, a deadline, an exact message — the gap is in
`USER-CASES.md`, and it goes to `OPEN-QUESTIONS.md §A` or through `docs-merge` as a
contradiction. A test that invents its own acceptance criterion becomes a second
specification, which is the failure mode this whole folder exists to prevent.

## 2026-08-24 — project-docs / docs-merge / docs-migrate / lint: 15 defects from a dry run

**Problem:** the folder standard was written, reviewed and validated clean — and was
still not followable. An adversarial dry run that *actually executed* the instructions
(scratch project, the real 8-page client PDF through the full loop, lint group 12 walked
by hand, the path resolver tested in three physical scenarios) found 15 defects in ~45
tool calls. None had been visible to a reading review, including a formal validation
pass that reported no findings.

**Fix:** all 15 applied. The four that mattered most:

- **Case-id letters were a closed enum.** `^(X|C|T|O|S|Z)-[0-9]{2}$` with X, S and Z
  reserved leaves exactly C, T and O for every role a project can have — a fourth role
  had no legal id, and nothing said how a letter gets picked. The live project has three
  roles, so the ceiling was invisible. Now `^[A-Z]-[0-9]{2}$`, with the reserved set and
  the assignment rule stated.
- **Lint 12.1 passed vacuously.** It checked "every file named in `docs.files` exists",
  but `docs.files` is author-populated — list nothing and the rule approves an empty
  folder. Now it reads the contract's `documents` map: the checker is driven by the
  standard, not by the thing being checked.
- **Retiring a role produced a guaranteed lint error.** Apply struck the role's cases but
  never its section heading, and 12.4 requires every case-section letter to map to a
  role. Reproduced live.
- **A `versioned: true` document with no journal made 12.5 unevaluable.** Two documents
  carried a version they could never satisfy. They are living documents; the version came
  off rather than the rule being weakened.

The rest: an anchor asserted by one file and undefined by the contract; no documented
path from legacy prose `open_questions` to pointer form (lint warned, nothing remediated);
the layout diagram showing `macstack.json` inside the folder while creation never moved a
legacy root file; "stop" versus "ask which is canonical" for the same error; and prose
placeholders for the decision and open-item spaces, written with a hyphen their own
regexes do not allow — the dry run wrote
`D-1`, then had to self-correct against the pattern.

**Root cause:** every one of these is an instruction that reads correctly and executes
wrongly. A reviewer checks whether a sentence is true; only an executor discovers that a
rule cannot be satisfied, that two files disagree about the same step, or that a
constraint has no legal solution past the third role. The formal validation was not
wrong — it was answering a different question.

**Severity:** Major. Shipping 1.4.0 without this pass would have put a standard in front
of users that breaks on the fourth role and cannot drive its own linter to green.

**How to apply:** for anything whose product is *instructions* — a skill, a runbook, a
convention — one adversarial execution against real material is worth more than any
number of readings. Budget it as part of the work, not as a nicety, and give it the real
input rather than a toy: the defect ceiling only showed up because the live project has
exactly three roles.

## 2026-08-24 — tasks / changelog / status: the forward half of the folder

**Feature:** the folder could describe a project but not run one. Three additions close
that. `TASKS.md` holds milestones with falsifiable `done_when` checks and tasks whose
ids match the commit convention teams already use (`M11-T9`), every one of them
carrying a `tracker` id so the file and the team's own tracker cannot quietly diverge.
`log.md` becomes typed — `intake · merge · work · release` — and the `work` entry is
the development log the folder never had. `CHANGELOG.md` is its curated, client-facing
derivative: what reached the people who use the product, newest first. A new `status`
skill and `/macstack-dev:status` answer "where are we and what do I run next" by
computing the blockers from the artifacts rather than storing a list that goes stale.

**Implementation:** three skills (18 total), three commands, schema rev 11 adding
`docs.files.{tasks,changelog}`, `$defs/{taskRef,milestoneRef}`, `lifecycle.milestones[]`,
and lint rules 12.13–12.16. The tracker rule is deliberately product-agnostic: the
plugin never names a tracker, it reads the binding from `resources.bindings`, discovers
whatever tools the session exposes, and reconciles — reading both sides, showing a diff,
and refusing to pick a winner when both changed.

**Rationale:** an audit of the four things the owner asked for found that only one —
open questions — was genuinely built. The other three were absent in a way that was
worse than obvious:

- **`log.md` looked like a development log and was contractually forbidden from being
  one.** Its entry grammar admitted exactly `intake|merge` and all six required fields
  were client-merge artifacts. The folder appeared to have a log, so nobody noticed
  there was no record of the work.
- **`lifecycle.next_steps` was dead schema** — the only field in `lifecycle` with no
  description, referenced by zero skills, zero commands and zero lint rules. Somebody
  intended a task list, added the field, and never wired it.
- **`OPEN-QUESTIONS.md §B` cannot be a task list**, and reading its two required fields
  says why: both argue for *not* doing the work. It is a good debt register and a bad
  backlog. They stay separate, and an item is PROMOTED across with a strike and a
  pointer, so the argument for having deferred survives beside the decision to stop.
- **The staleness detector was self-defeating.** The only currency check compared
  `lifecycle.updated` against the newest `log.md` entry — and with no client input both
  freeze in agreement. A project could run for months, green.

**What the evidence changed about the design.** A live project already had working
conventions in the wrong containers: 420 lines of `## Recent Changes` inside a 116 KB
`CLAUDE.md`, ordered oldest-first and undated; and a real per-milestone ledger that
lived in a gitignored scratch directory and was **destroyed once by `git clean -fdx`**,
forcing a manual salvage of 26 rulings. Both are now first-class, committed files. Two
habits from that project were kept verbatim because they are better than the obvious
alternative: supersession in place rather than deletion, and §B bucketed by the
*trigger* that makes deferral unsafe rather than by P0/P1.

**Borrowed from a sibling project-runner pack**, with attribution to its ideas rather
than its code: the attention list is computed from predicates over existing artifacts
instead of stored; the status render ends with the exact next command; and `dropped`
is kept distinct from `todo`, because "deliberately not doing this" and "not yet
reached" are different states that a single glyph would hide. Deliberately not borrowed:
its git-tag checkpoint machinery, its weighted numeric quality score (two of four
inputs are subjective, and the critical-issue override is what actually does the work),
and its silence protocol — sensible for autonomous workers, wrong for a folder a human
edits.

**Also fixed, all found by the same audit:** lint 12.1 required every document in the
contract to exist including the ones whose path is a dated pattern, contradicting the
lazy-directory rule; 12.4 validated A-pointers but not B-pointers; 12.5 had to parse
"the last journal row" of a table whose shape was declared nowhere; `log.md` had no
`sections` so 12.2 could never fire on it; and two skills instructed users to write
prose into a JSON field the standard forbids — the plugin was generating its own
warnings.

## 2026-08-24 — feedback: the mirror check reports a false drift right after a push

**Problem:** the skill's own verification for "is the bundled mirror still identical to
the standard" is `curl -fsSL <raw-url> | diff - <bundled>`. Run immediately after
pushing a schema change, it prints a full diff — `raw.githubusercontent.com` is
CDN-cached for a few minutes and serves the previous revision while the commit is
already on `main`. Hit live while landing rev 11: the push reported
`65b76c7..cecea1e`, and the very next `curl | diff` claimed the mirror was ahead by
everything that had just been pushed.

**Fix:** the trap is now named in the skill, with the uncached alternative
(`gh api …/contents/<path>?ref=main`) beside it, and an explicit instruction not to
"repair" the mirror on that evidence.

**Root cause:** a verification that is correct at steady state and wrong for a few
minutes in exactly the situation it is prescribed for — right after a change.

**Severity:** Major. The failure mode is not a missed check but an inverted one: the
obvious response to that diff is to copy upstream back over the mirror, which silently
reverts the change that was just published. The instruction was wrong in the direction
that destroys work.

## 2026-08-24 — project-docs, sync-spec, screens: fold the folder into four, invert the direction

**Feature:** The `macstack/` folder was twelve files and five directories at its root with no
signal about which of them a human may edit. It is now six entries: `README.md`,
`macstack.json`, and four folders — `client/` (what a human writes and a client reads),
`generated/`, `inbox/`, `history/`. Two authored client documents were added:
`ROLES-AND-TASKS.md` in the format trigger → task → workflow, and `SCREENS.md`, whose last
column is what must NOT be visible on that screen.

**Implementation:** `doc-contracts.json` gained the four `dirs`, new paths for every document,
a `table` anchor and per-document `table_columns`; the schema gained `docs.dirs` and the
`roles_tasks` / `screens` keys. New: `skills/sync-spec` (+ command), `render-docs/references/
seed.py`, `docs-migrate/references/restructure.py`. Lint rules 12.21–12.23. `ROLES.md` stopped
being generated.

**Rationale:** The owner's complaint — "too many folders, too many files, badly sorted" — is the
same one Martin Fowler makes about spec-kit: a specification spread over many files becomes more
tedious to review than the code it describes. So the fix had to REDUCE the count, not re-sort it.
The second half is the inversion: a client cannot correct a generated file, and the client is the
one who knows whether a task belongs to a role or whether a number may appear on a screen. The
client documents are now the source; `sync-spec` reconciles the spec's business half against
their tables.

**Two things measured while building it.** Tables are read by POSITION, never by header text —
otherwise a project writing its documents in German would need a second parser. And `sync-spec`
refuses to create or delete: an id is referenced by workflows, tests and prose, so a machine that
invents one orphans a reference on the next rename. A rename therefore shows up as one addition
and one removal, and the report says so instead of guessing.

## 2026-08-24 — plan-changes: the missing link between a requirement and a code change

**Feature:** `/macstack-dev:plan-changes`. Finds the user cases nobody scheduled and no audit
confirmed, emits task skeletons pointing back at the case, and the agent fills `files` and
`acceptance` by reading the code. The handoff is a planning session reading a task that names
its requirement — not a prompt that repeats the requirement and records nothing.

**Implementation:** `skills/plan-changes/` with `references/uncovered.py` + command. The script
reads three inputs: USER-CASES, TASKS, and the newest `reviews/*-conformance.md`.

**Rationale:** The owner's process is client mess → readable document → filled by the client →
machine spec → detailed change plan → agent codes. Five links; four existed. Between "the spec
is updated" and "the agent starts" there was nothing, so each planning session re-explained the
requirement from scratch and no record survived of which change answered which requirement.

**Measured while building it.** The first version reported "63 cases with no plan" on a project
where 35 were already audited as implemented. True and useless: a work list nobody believes is
a work list nobody reads. Reading the audit's per-case verdict cut it to 8 — exactly the eight
cases added in user-cases v1.8, which is the right answer. The lesson generalises: a gap report
that ignores what has already been verified reports the size of the document, not the size of
the work.

## 2026-08-25 — the whole plugin: the table was the machine interface, and prose followed it there

**Problem:** The owner's complaint was that the plugin had become hard to work with and
its documents hard to read. Measured on the live project rather than argued about:
**56 tables across 20 documents**, cells up to **1353 characters**, one client-facing
document at **six columns by thirty-seven rows of 600–880 characters a row**. Sixty-three
of sixty-three cases printed twice — once as index rows, once as headings, with zero
divergence. Thirty-three decisions in three places. Two client documents in English under
`docs.language: ru`. Three documents empty of substance. And 17 commands, several of
which nobody could tell apart.

**Root cause — and it is not "somebody wrote a wide table".** v1 made the table the
machine interface *on purpose*: `table_rule` reads "Columns are identified by POSITION,
never by header text", because a heading follows `docs.language` and matching on its text
would break the moment a project wrote its documents in German. That reasoning was
correct. The consequence was not foreseen: once the grid is where the machine looks, every
piece of prose that needs to be machine-adjacent gets written into a cell. The document
degrades one paragraph at a time, and each individual paragraph looks reasonable when it
is added.

**Fix:** Anchor + YAML block instead of column position. An entity is a heading carrying
its id, its machine fields are one fenced `yaml` block, its prose is in anchored sections.
Same language independence — anchors and YAML keys are ASCII and never translated — with
nothing pulling prose into a grid. Tables go back to short values and are held to a budget
lint measures: 4 columns, 80 characters, 3 rows, no `<br>`, no bold past 40 characters.

**Severity:** Critical.

**The generalizable half:** a format decision propagates into content. Choosing where the
machine reads decides where humans write, and the second consequence arrives months after
the first and looks like a discipline problem rather than a design one.

## 2026-08-25 — migrate.py: four defects a dry run found that no reading would have

**Problem:** The v1→v2 converter passed review and then, run against a copy of the live
project, produced four wrong outputs — each of which read as correct in the code.

1. A pipe inside a code span split a row. `` `app | migrate | postgres` `` parsed as three
   cells, silently truncating the milestone that contained it. The row still looked like a
   row afterwards.
2. Bold inside a cell was banned outright, which failed a legitimate two-column priority
   legend (`| **критично** | без этого пилот не запускается |`). Bold on a short cell is a
   term; bold in a long one is prose in a grid. The rule needed a length, not a token.
3. The screens table's "who sees it" cell said **`все без входа`** — Russian prose, not
   ids. Splitting it on whitespace produced three role ids that exist nowhere. **A
   fabricated id is worse than an empty field**, because every cross-reference check
   downstream believes it and reports green.
4. Triggers were given slugs derived from their English titles while the spec already held
   their real ids.

**Fix:** code spans masked before splitting; the bold rule gated on cell length; role ids
taken only from the ones the spec declares, with anything else preserved verbatim in a
`_TODO —` marker; names matched against the spec before slugging.

**Severity:** Major — 3 and 1 are silent, which is the class that matters.

**This is the second time this lesson has been paid for.** The 2026-08-24 entry says a
reviewer checks whether a sentence is true and only an executor discovers that a rule
cannot be satisfied. The same holds for a converter: reading it confirms the transformation
is described correctly, and only running it on real material shows what the material
actually contains. Budget the run.

## 2026-08-25 — client-package: a positional id is not an address

**Problem:** v1 numbered acceptance bullets positionally *within each package*: `C-04.2`
meant "the second bullet in this file". Its own docstring defended this — safe because
`handoffs/` is immutable and `log.md` records which version went out. It is not safe. The
moment a bullet is inserted above another, the client's next package renumbers everything
below it, and a client quoting `C-04.2` from memory or from an earlier email points at a
different sentence. The immutability of the handoff protects the old comment; it does
nothing for the conversation that continues afterwards.

**Fix:** ids allocated from the document's own order (`C-04.a3`, `my-orders.f2`),
identical across rebuilds, verified by diffing the id set of two runs.

**Also fixed here:** the SKILL promised the package carried four documents and named why —
"handing over three of them and keeping the fourth back is how a client reviews a product
they have not seen". Its builder opened two. The gap survived three releases because the
sentence explaining the rule and the code implementing it were in different files and only
one of them was ever reread.

**Severity:** Major.

## 2026-08-25 — README, sync/, ROLES.md: what an inventory drifts into when nothing checks it

**Problem:** Nineteen structural defects found by auditing the plugin against itself.
The sharpest four:

- `README.md` was declared `generated` in the contract, `render-docs` promised to build it,
  the `/render` command named it — and no generator existed. Lint rule 12.18 ("re-render
  every generated document and compare") was therefore **unsatisfiable for that document
  across three releases**, which means it was either not firing or permanently red, and
  nobody could tell which.
- `skills/sync/` was an empty directory with no `SKILL.md`, while `/macstack-dev:sync`
  existed and carried its instructions inline.
- `ROLES.md`, deleted in v1.8, still lived in `plugin.json`, `commands/render.md` and
  `render-docs/SKILL.md`.
- The README listed 18 skills of 22 and 13 commands of 17; `plugin.json` and
  `marketplace.json` disagreed on keywords, 27 against 14, in a plugin whose own rules
  require parity.

**Fix:** all nineteen. The generators now exist for every document the contract calls
generated; the README is verified against `ls skills/` and `ls commands/` rather than
maintained by hand.

**Root cause:** every one of these is a claim about the plugin's own contents that nothing
checked. The plugin lints the projects it manages and lints nothing about itself.

**Severity:** Major.

**Idea worth building:** the check is three lines of Python — does every skill directory
hold a `SKILL.md` whose `name` matches it, does every path referenced in a skill exist,
does every document the contract calls `generated` have a generator, do the two manifests
agree. It belongs in `/macstack-dev:feedback` or in CI.

## 2026-08-27 — documents/lint: a format change carried only as far as the reader

**Problem:** v3 — pure markdown, no yaml, no tables — was implemented in the parser and
then abandoned. Six scripts still imported the v2 parser, which against a v3 document
filters by `Block.kind` and finds nothing. It returns **empty, not an error.** So
`/review` would have built a package with zero items, `/plan` would have called all 78
cases unplanned, `/sync` would have called every entity deleted, and `/start` would have
seeded yaml into a folder whose own rules forbid it. Nothing failed. Everything passed.

The same defect class then recurred five more times in one week: the port agents
reintroduced it twice; repointing the case pointers made 35 rules run over an empty list
and all 35 passed; rule 12.18 kept a stale copy of the render job list; rule 12.2 had no
implementation at all; rule 12.36 was documented in SKILL.md for three releases with no
code behind it; and the client package's own JS collected zero answers because it still
queried `tr[data-id]` after the switch to cards.

**Fix:** all six consumers ported. Rule 12.0 added as the guard: for every entity kind
the contract declares in a document, the loader must return at least one. Rules 12.36 and
12.38 implemented. A three-line cross-check now compares `@rule(...)` in the code against
the rule list in SKILL.md; before it, they differed by two.

**Root cause:** every parser here returns empty on a shape it does not recognise, and
empty is indistinguishable from "checked, and it was fine". A format change that cannot
break compilation must be made to break a rule instead.

**Generalisation worth keeping:** a check that can return "nothing to check" must be able
to say which of the two it means. Where it cannot, it is decoration — and decoration that
prints green is worse than no check, because it is believed.

**Severity:** Critical

## 2026-08-27 — client-package/commands: the loop existed, the command did not

**Problem:** the closed client loop was built and working — the page collects answers,
`read_answers` writes them into the ledger, the next package pre-fills them. But it was
explained to the owner as `package.py macstack --read answers.json`. The owner's reply:
"я тебя просил сделать понятные команды в плагине macstack-dev." Correct. A plugin whose
capability is reachable only by knowing a script path and its flags does not have that
capability in any sense that matters.

Alongside it, three documents stated things that were no longer true: `README.md`
described the v2 shape the owner had rejected, `client-package/SKILL.md` described
positional bullet numbers and told the reader to append to `history/log.md` (archived),
and the marketplace description advertised yaml blocks to buyers.

**Fix:** `/macstack-dev:review --read <file>` documented as the path, and it accepts text
pasted into the chat — written to `inbox/` first, so the correction has a traceable
source. `/macstack-dev:inbox` renamed `/macstack-dev:intake`: there are three sources and
"inbox" named one. README, SKILL and both manifests rewritten to v3; version 3.0.0.

**Root cause:** the work was measured by whether the code ran, not by whether a person
could reach it. Those are different questions, and only the second one is delivery.

**Severity:** Major

## 2026-08-27 — planning: a queue with an unfinishable item in it is not a queue

**Problem:** `TASKS.md` was allowed to hold a task that cannot be finished without an
answer from the client. The mechanism for it was deliberate — a `blocked` status and a
`blocked_by` field carrying `A<n>` ids, and `uncovered.py --emit` filled `blocked_by`
from the case's open items on purpose. The owner (in Russian, here in translation: the TASKS file must hold tasks that are already qualified and need no clarification from the client, so that TASKS can be worked through without blockers and without waiting for the client's answer):
*«в файле TASKS должны быть задачи, которые уже квалифицированы и не требуют уточнения у клиента… это надо, чтобы выполнять TASKS и не было блокеров, не ждать ответа от клиента»*.

They are right, and the failure is one a status field cannot reach. A person opens the
file, takes the top item and starts. `blocked_by` is discovered two hours in, if it is
read at all — by then the branch is open and the work is half-done. Measured on
a live project the same day: `M15-T7` sat as `backlog` next to twelve runnable
tasks, and its own text named `A20` and `A26`. Nothing on the row said so. Worse, this
project's `TASKS.md` uses the five Plane statuses (`backlog · todo · in_progress · done ·
cancelled`) and has **no `blocked` value at all**, so the escape hatch the standard
provided did not exist there — a project can adopt a tracker's vocabulary and silently
lose the one status the rule depended on.

**Fix:** a requirement that depends on an unanswered client question does not become a
task. `uncovered.py` splits the fourth state in two — *not planned and not checked* stays
the work, *awaiting the client* is reported separately, gets its own section naming the
`§A` ids, and **`--emit` withholds its skeleton and prints how many it withheld**. The
skeleton no longer carries `blocked_by` at all. `planning/SKILL.md` opens with the rule,
adds it as a fourth refusal, and routes such work to `§A`; `commands/plan.md` mirrors it;
`i18n.py` gains `cases_await` in all four languages. `blocked_by` survives for INTERNAL
blockers — another task, a fired `§B` trigger — because those a team can clear itself.

What keeps the work visible is the `§A` item's own *where the answer goes* line: it
already names the screens and behaviour the answer unlocks, so absence from `TASKS.md` is
not cancellation.

**Root cause:** the rule was written as a property of a ROW (`status: blocked`) when it
is a property of the FILE. `TASKS.md` is read as a queue — top item, start working — and
a queue is trusted or it is not used. Any design that makes the reader check a field
before trusting the list has already lost the property the list was for. Same class as
the positional-id defect of 2026-08-25: correct data, reachable only by somebody who
knew to look.

**Severity:** Major

## 2026-08-27 — uncovered.py: the document moved to v3, the reader did not

**Problem:** `/macstack-dev:plan` reported **8 cases with no plan** on a project whose
`TASKS.md` holds thirteen tasks — and all eight were already planned, by name. Had the
report been believed, it would have produced eight duplicate tasks pointing at cases that
already had one.

Cause: `uncovered.py` reads `TASKS.md` through `mdblocks.entities(blocks, 'task')`, which
needs the v2 shape — a `<!-- macstack:task=M15-T1 -->` anchor plus a fenced yaml block.
This project's file is already v3: `### M15-T1 · Название` with bullets. `entities()`
found nothing and returned an empty list **silently**, so every case looked unplanned.
The script's own docstring even records the decision — *"`TASKS.md` … still read through
`mdblocks` — they carry their own migration later"* — but nothing checked whether a given
file had migrated ahead of the reader.

Same failure class as the v3 port of `USER-CASES.md` two days earlier, which reported all
78 cases unplanned for exactly the same reason. It was fixed there and not generalised.

**Fix:** read `TASKS.md` through `v3.load` first and fall back to `mdblocks` only when v3
finds no task ids — the reverse order would keep the silent-empty path alive. The v3
shape carries the case link in the `Закрывает` / *Closes* bullet, which lands in
`fields['closes']`, so it is mapped onto `spec` for everything downstream. Verified on
the live corpus: `12 planned · 46 audited done · 20 partial · 0 unplanned`, and the four
numbers now sum to 78, which they did not before.

Also: a case whose only task was **withdrawn** still counts as planned — withdrawal is a
decision, and its reason is written in the struck task — but it is now printed in its own
`planned once, then withdrawn` section. Counting it silently would let cancelled work
vanish; counting it as unplanned would re-propose exactly what a human just withdrew.

**Root cause:** an empty result from a parser was treated as "nothing there" instead of
"I could not read this". A reader that cannot tell those two apart turns a format
migration into a wrong number, and the wrong number is confident. Where a probe can come
back empty for two different reasons, it must say which — the same rule lint 12.0 already
states for conventions that match zero files.

**Severity:** Major


## 2026-08-27 — client-package, one session on a live project: six defects, and five of them were silent

The session set out to build one review package and ended with six fixes. Every one of the
first five had the same shape: **the page told the client something the code did not do**,
and nothing in a test, a log or an exit code said so. That shape is the finding.

**1 · "Marked yellow: changed since the last package" marked nothing.** `since` is the
previous package's DATE, ledger rows are dated by day, and a package is rebuilt on the same
day the documents were edited — so `>` dropped every change made that day. Measured: 16
entities had genuinely moved (8 new, 8 with new text), `0 of 209` were marked, and the page
went on promising yellow. Fixed by comparing `>=`. A day is the whole precision available,
so an error is unavoidable; the error was chosen toward OVER-marking. A spurious mark costs
the client a second look at something already seen (2 of 18 on the same measurement); a
missed one costs an edit the client never reads, which is the entire reason the mark exists.
**Severity: Major.**

**2 · The scaffolder's own prompt was shipped to the client as content.** `seed.py` writes
each unfilled procedure as an italic hint. Until somebody writes the procedure, that hint is
the whole body — so an untouched `HANDBOOK.md` became a section of 41 headings each reading
*"describe the steps of this procedure"*, an instruction addressed to US, with no answer
field under any of them. `_is_stub` now drops an entity that holds nothing but its hint, and
only where the entity has no id, so no case, screen or question can pass through it. The
condition is deliberately narrow — an italic line among real text is the author's emphasis
and stays, because silently deleting words the client wrote is worse than a visible stub.
Nothing to remember and re-enable: `collect` already drops a section with no entities, so it
returns by itself the day the first procedure is written. Proven by mutation both ways.
**Severity: Major.**

**3 · An unknown flag was ignored in silence.** zsh does not word-split an unquoted
parameter, so a whole argument set reached the parser as one string, no flag was recognised,
and the command built the DEFAULT package under the DEFAULT slug and journalled it as a
completed round — moving the "changed since" baseline for the next one. The empty package is
visible; the moved baseline is not. Flag names are now checked against a whitelist and an
unknown one is refused, the way section names already were. **Severity: Major.**

**4 · §B reached the client only by accident of punctuation.** The questions section filtered
on "has an id", and §B — the work the team deferred — failed that test only because its
headings use `B1 — …` while §A uses `A1 · …`, and the id parser does not know the dash. The
first §B item ever typed with a middle dot would have gone to the client as a question about
our own backlog. It now selects on the pointer the contract already defines,
`lifecycle.needs_from_client`, which is the actual semantics: §A is what the client owes.
**Severity: Major.**

**5 · A one-section package spoke the whole package's language.** Splitting the package
(`--only` / `--skip`, added this session) made the questions a document of their own, and its
opening line still read *"each block is one claim about the platform — mark it right, not so
or a question"*, with the answer field labelled *"a comment, if you have one"*. Against
"give us your company's invoicing details" that is nonsense, and it is the first line the
reader sees. A section may now carry its own `howto_<section>` and field label; one without
falls back to the shared text. The same package also showed `USER-CASES.md`'s version — a
version that would not move when the questions themselves were rewritten. **Severity: Minor.**

**6 · The build output was the least clear thing in the loop.** Two consecutive `if artifact:`
blocks printed the same instruction in English and then in Russian, the header line was
English and the "next steps" block was Russian regardless of `docs.language`, and nothing
anywhere said the one thing that matters: `-artifact.html` is a body, not a page — it has no
`<html>` and no `<body>`, a browser will not render it, and it must never be sent to a
client. The output is now single-language, states what each file is and is not, prints the
exact `file_path` for the Artifact tool, and prints the command that records the returned URL
(`--record-url … --handoff …`) instead of leaving somebody to hand-edit a 200-line JSONL —
which happened three times in this one session, each time with a throwaway script nobody
reviewed. **Severity: Minor, and it is the one the user reported.**

**Root cause, common to 1, 2, 4 and 6:** the package is a document that makes CLAIMS about
itself — "yellow means changed", "these are the steps", "these are your questions", "here is
what to do next". Nothing checked a claim against what the code produced, so each stayed
wrong for as long as nobody read the output beside the input. Where a generated page asserts
something about its own contents, that assertion needs a test, or it is a comment that
happens to be printed.

**Residual:** the `--read` path has still never run on real client answers — 13 `handoff`
rows in that project's ledger and 0 `comment` rows. Everything about pre-filling a previous
verdict is therefore argued and not measured.

## 2026-08-27 — the plugin's tests reached into someone else's working project by an absolute path

**Problem.** `skills/documents/references/tests/test_v3_writer.py` looked for documents at
a path written into the code: `/Users/<name>/…/<client-project>/macstack/client`. A user
name and the name of a client project, in a public repository.

It broke in two ways at once, both measured:

- **On that machine** — 15 tests, one red. The census numbers were taken from the live
  documents on 2026-08-26, and documents legitimately grow: 61 triggers instead of 57,
  28 questions instead of 26, 39 screens instead of 37. A test that goes red because of
  normal work stops being read, and then it protects nothing.
- **On any other machine** — the directory is missing, `glob` is empty, `DOCS` is empty,
  and **twelve of the fifteen tests are simply never created**: they are generated from
  the documents. The run prints `Ran 3 tests ... OK`.

The second is worse than the first. The test did not fail on someone else's machine — it
silently ceased to exist, and the result looked like success.

**Fix.** A corpus of its own in `tests/corpus/`: an invented bicycle-rental business, six
documents, minimal but of the real shape — with all three kinds of pointer binding the
census was written for (identity, container, absence). The census was rebased onto it.
An empty corpus now **stops the run** with exit code 1 instead of three green tests.
`MACSTACK_FIXTURE` is kept — it runs the tests against a real project — but the census is
skipped there: it describes its own corpus, and turning it red on someone else's would be
noise, not signal. Plus an `assert` at load time: the contents of `corpus/` and of
`CENSUS` cannot drift apart silently.

**Root cause.** The same as for the whole entry above about `client-package`: an empty
read result was taken for "there is nothing there" instead of "I could not read it". The
only difference is that here it happened to the test suite itself, so there was nothing to
detect it with — a broken detector does not report its own breakage.

**Severity:** Major — on every machine but one, the test suite was decorative.

## 2026-08-27 — the "Собрать мои ответы" ("Collect my answers") button never worked once, and that explains the empty journal

**Problem.** The package's script read two constants — `PKG_DATE` and `COUNTED` — that the
builder never emitted into the page. The very first line of `save()` builds JSON with
`date: PKG_DATE`, so a click produced `ReferenceError: PKG_DATE is not defined` and died
BEFORE anything reached the field. Third, the element `id="cnt"`, into which the script
writes the number of collected answers, did not exist in the markup at all.

The result: the return half of the client loop did not work in any package this plugin
ever shipped.

**Why nobody noticed.** An exception in a click handler shows nothing to the person who
clicked: the field simply stays empty. And in the project's journal it looked like "the
client is not answering" — thirteen `handoff` rows and zero `comment` rows. The entry
earlier in this file calls zero answers a "residual risk: the `--read` path is not
measured". The real explanation was simpler and worse: there was nothing to send answers
back with, and we took a broken mechanism for the customer's silence.

**Fix.** The constants are declared before the script (`PKG_DATE`, `COUNTED`, plus `EMPTY`
for the "nothing ticked" case and `COPIED` — only after a confirmed copy). The `#cnt`
element was added to the markup and to the styles. The handler is attached from the
script rather than by an `onclick` attribute: an inline attribute is forbidden by a
security policy stricter than the one under which the script itself still runs, and the
button then goes silent again. Copying tries `execCommand`, then `navigator.clipboard`,
and in both cases the text is visible and selected — the message does not promise that it
was copied until that is confirmed.

**Checked in a real browser, both ways.** Before: `PKG_DATE is not defined`, the field
empty. After: 0 errors, the field filled, the caption "Собрано ответов: 3" ("Answers
collected: 3"). And for the first time the whole loop was walked end to end — what the
button produced was fed to `--read --dry`, which parsed three answers with the right
verdicts and a comment.

**Root cause.** The only part of this product that is EXECUTED at the reader's end, and
not merely read, was the only part nobody had ever executed. Every check of the package
worked on its text: counting items, looking for leaks, comparing markup. None of them
opened the page and pressed the button. Building HTML that contains a script requires a
run in a browser — otherwise it is the layout that is checked, not the function.

**Severity:** Critical — the mechanism the package exists for.

## 2026-08-27 — `client-package` had no tests at all, and no test run either

**Problem.** The button is fixed by a single edit (the entry above), but that gives no
guarantee it will not break again: `client-package` had no checks at all. And the two test
files the plugin did have were mentioned nowhere — not in the README, not in any skill. A
check that nobody runs is no different from its absence.

**Fix — fourteen tests and a shared runner.** The class of defect ("the script reads
something the page does not declare") is caught statically and in full, with no
dependencies:

- every UPPERCASE constant the script reads must be declared in the script itself — that
  is exactly `PKG_DATE`. A convention is checked, not a list of known names: a list would
  have to be remembered, and the next forgotten constant would pass just as silently;
- every `getElementById('x')` must find `id="x"` in the markup — that is `#cnt`;
- the handler is attached from the script, and there is no inline `onclick` in the markup;
- the `collect()` selector matches what the markup writes — last time they diverged during
  the move to cards, and the package collected zero answers;
- the script is syntactically valid (`node --check`, skipped without node — the only check
  with an outside executor, and therefore the only optional one);
- the artifact's body contains no `<html>`/`<body>`, the file does, and the button and the
  script are present in both;
- `--only` + `--skip` add up to a whole package; §B does not go to the client; the
  generator's placeholder does not count as content; an unknown key and an unknown section
  are rejected;
- the format the button prints is parsed by `read_answers` — the two halves of the loop
  are tied together by a check, not by intention.

**All eight proved by mutation**: remove the `PKG_DATE` declaration, remove `#cnt`,
restore `onclick`, let the selector diverge, break the syntax — each edit turns exactly
its own test red and only that one. The `run-tests.sh` runner was checked by breakage too:
on a broken `package.py` it returns 1.

**Three bugs in the runner itself, each caught on itself** — and all three of the same
class as those fixed today: `mapfile` (bash 4+, macOS ships 3.2); `for f in $(find …)`,
which split the plugin's path at the space in "CONTEXT PACKS" into two nonexistent files;
and `while` in a pipeline — it runs in a subshell, and the failure counter did not come
back out, so the runner would have reported success with failing tests.

**Root cause.** The only part of the product that is EXECUTED at the reader's end was the
only one nobody had ever executed. Everything that was checked was checked by reading the
text of the page.

**Severity:** Major — without this, the button fix holds only as long as nobody touches it
again.

## 2026-08-28 — `render.py` counted coverage over other people's branches, and `--help` created a directory

**Problem, the first.** `scan_tests` walked the project tree, excluding only
`node_modules`, `.git`, `.next` and `dist`. On a live project, `.claude/worktrees/`
held four agent worktrees — FULL checkouts of the same repository. The scanner walked
them as if they were the working tree, and lines like this ended up in
`generated/TEST-CASES.md`:

    - `X-01` Task feed … — `.claude/worktrees/agent-a52f8dda…/tests/e2e/panels.e2e.spec.ts`

The ugly path is the smaller half of the trouble. The bigger half: a case could come out
"verified" by a test from a branch that is not merged and perhaps never will be.
`TEST-CASES.md` is read by the customer as a readiness report.

**Problem, the second.** `main()` parsed its arguments by hand and put everything it did
not understand into `positional`, from which the project root was taken. `render.py
--help` created a directory named `--help` and wrote five documents into it. It happened
twice in one session, the second time already knowing about the first.

**Fix.** `SKIP_DIRS` was extended (`.claude`, `.codex`, `build`, `coverage`, `.turbo`,
`.venv`, `__pycache__`), and next to it a check for a nested `.git`: it catches a checkout
under any name, not only a familiar one. `main()` gained `USAGE`, handling of `-h/--help`
and a refusal on any unknown flag instead of silently turning it into a path.

**Test.** `tests/test_render_scan.py`, five cases. Three about what does not count
(`.claude`, `.codex`, a checkout under an ordinary name) and — necessarily — two about
what does count: the working tree and an ordinary workspace package. Without the last two,
the first three are green on a scanner that counts nothing. Proved by mutation: restoring
the old exclusion list turns exactly 3 of the 5 red.

**Root cause.** Both are the same: the input was guessed, not checked. The directory list
enumerated what was remembered on the day of writing and said nothing about the class
"nested checkout"; the argument parsing took for a path whatever it did not recognise. A
list goes stale silently, a refusal does not.

**Severity:** Major. False coverage in a document the customer reads as a readiness report
is not cosmetic: a decision is taken from it that something need not be checked.

## 2026-08-28 — an id prefix said nothing about the file, and the letter `T` meant two different things

**Problem.** The project owner read a report in which I referred to `A29`, `M15-T11` and
`C-14`, and could not tell what those records were or in which file to look for them. His
analysis was exact:

- `A27` is a question, but the file is called `OPEN-QUESTIONS.md`. Where does `A` come
  from?
- `M15-T11` is a task, but the file is `TASKS.md`. Where does `M` come from?
- `T-19` is a shop-team case, while the `T` in `M15-T11` is a task. **One letter, two
  namespaces.** From the id alone you could not tell what you were looking at.

He also proposed the solution: `CC`, `CT`, `CO` — a kind letter plus a role letter.

**Fix.** The prefix now names the file: `C` = case → `USER-CASES.md`, `Q` = question →
`OPEN-QUESTIONS.md`. The second letter keeps its former meaning. `M15-T11` did not
change: `M` names the MILESTONE, `T` a task inside it, both live in `TASKS.md`, and the
form was chosen to fit the commit convention. That is not an exception but a misread id —
and `SKILL.md` now says so.

The patterns were made **backward compatible** (`^C?[A-Z]-[0-9]{2}$`, `^Q?[AB][0-9]+$`): a
change without compatibility would have broken the lint in every existing project at
once. Verified — a live project on the old form gives the same 67 findings as before the
change.

**The migration script** — `migrate_ids.py`, and two measured lessons in it:

1. **A blind regex will not do.** `^[A-Z]-\d{2}$` also matches the ids of SOMEONE ELSE'S
   document: on a live project, the customer's German requirements spec is recorded in
   the same form (`E-05`, `A-08`, `NF-07`). The script reads the DECLARATIONS — the
   headings in the two client documents — and renames exactly those.
2. **The immutable material lies inside `macstack/`.** The first version compared the
   path with the start of the string, and `inbox/` and `history/handoffs/` were never cut
   off. The difference was measured: **9041 replacements against 2964** — two thirds of
   all matches sat in packages already sent to the customer, where the id is what he read.

**Test** — `tests/test_migrate_ids.py`, six cases, including two control ones (someone
else's id stays, a package already sent stays). Proved by mutation: removing the
protection of the immutable turns red exactly the test that is about it. The first
mutation turned NOTHING red — the protection turned out to be doubled, and that came out
only because the mutation was run rather than assumed.

**Root cause.** The naming scheme was designed for a program that greps by it, and was
never tried on a person who uses it to find a file. Both defects — `A` instead of `Q`,
and `T` in two meanings — are visible at a glance to whoever reads, and invisible to
whoever writes the regex.

**Severity:** Major. The documents are used by the project owner, not only by the plugin.

### Addendum of the same day: four missed regexes broke the migration

Moving a live project to the new form found what the first walk over the files did not.
**After the migration the lint gave 7 findings instead of 67 — and that was not a win but
a regression.** Rule `12.11` ("every promise is verified") reads
`generated/TEST-CASES.md` with the regex `^-\s+`([A-Z]-\d{2})`…` and with `CC-14` it
stopped matching altogether: sixty uncovered cases vanished from the report, and the
report looked better.

Three more fell off just as silently: the second regex in the same file, `reconcile.py`
in the `sync` skill, and `CASE_HEADING` in `uncovered.py`. The first grep did not catch
them because it looked for `[A-Z]-[0-9]{2}`, while they are written as `[A-Z]-\d{2}` —
the same form, a different notation.

**The rule that follows.** When you change an id format, "the lint got cleaner" is a
suspicion, not a result. What has to be compared is not the number of findings but their
COMPOSITION: after the complete fix the composition returned to the original
(`12.11×60, 12.17×4, 12.37×3`) with the new ids, and that is the proof that the migration
changed nothing in meaning.

**Two places that an id regex cannot see by definition:**

- **Exceptions by prefix.** `prose_required_except_prefix: {acceptance: ['Z']}` was
  compared through `startswith('Z')`, and the prohibition `CZ-01` stopped being a
  prohibition — the lint demanded an acceptance list from it, which a prohibition by
  design does not have. Fixed by comparing on the KIND letter (the character before the
  hyphen), as is already done in `rules_ids.py` for the role letter.
- **Patterns, not ids.** `roles[].cases` in `macstack.json` is `C-*`. The script did not
  touch them, and after the migration the lint reported "cases C-* belong to no role": a
  role lost its cases while the documents looked sound.

Both are closed by tests, both proved by mutation.

## 2026-08-29 — a plan written by another tool had nowhere to be linked (3.1.0 / 3.6.0)

- **Feature**: `docs` — an optional bullet on a TASKS.md **task** and on a **milestone**,
  listing repository-relative paths of every document that describes the work: a plan
  from `superpowers:writing-plans`, a design spec, the client PDF a requirement came
  out of. Label «Документы» / «Documents»; read-only aliases «План»/«Plan»/«Спека».
- **Problem**: planning a nine-task milestone produced a full plan in
  `docs/superpowers/plans/`, and `TASKS.md` had **no declared place to name it**. The
  contract's own `bullet_rule` says an undeclared bold-and-colon opening is prose, so a
  hand-written `- **План:**` would have been silently read as prose — a pointer nothing
  parses — and lint rule 12.21 errors on any bullet outside
  `bullets_required | bullets_optional | bullets_conditional`. Milestones were worse:
  `bullets_optional` was `[]`, so a milestone could carry no pointer at all.
- **Fix**: field declared in `fields`; added to `bullets_optional` of both `task` and
  `milestone`; `planning/SKILL.md` gained the rule («a plan file created during planning
  is ALWAYS linked, from the milestone and from every task it covers»); `format-rules.md`
  gained a worked TASKS.md example and now says a field value may be a PATH, not only ids.
- **Root cause**: `TASKS.md` says what the work IS and deliberately keeps milestone
  criteria short and falsifiable; the HOW has always lived elsewhere. Nothing in the
  contract joined the two, so the join existed only in the session that wrote both
  halves — and died with it. Aliases are read-only on purpose (same reasoning as `gate`):
  they rescue already-written documents without letting the writer emit two spellings.
- **Severity**: medium — nothing was corrupted, but every plan written by an external
  skill was unfindable from the one file that is supposed to be the queue.

- **Second defect, found while verifying the first**: `v3._value()` splits a comma list
  only when EVERY part matches `IDENT`, which does not know `/`. So
  `- **Документы:** \`a/b.md\`, \`c/d.pdf\`` came back as ONE string with the backticks
  still inside, while `screens` beside it split correctly. Fixed with a narrow `PATHISH`
  predicate (no whitespace, contains `/`) beside `IDENT` — deliberately tight, so the
  regression the predicate exists for stays fixed: cron `0 6 1,16 * *` contains spaces
  and is still text, and `buecher.price_unit` has no slash and stays a scalar. Guarded
  by `ValueSplitting` in `tests/test_v3_writer.py` (6 cases, proven by mutation: reverting
  `PATHISH` reddens exactly one). Severity: medium — a two-document bullet parsed to a
  single unusable token, and no test would have said so.

## 2026-08-29 — tests/test_manifest.py: the version is checked by a machine, not by memory (3.7.0)

**Feature:** the plugin's test run checks that `version` in `.claude-plugin/plugin.json`
equals `version` in this plugin's entry in the root `.claude-plugin/marketplace.json`.
Plus a check of `name` — a mismatched name looks like a missing entry, and without that
assertion a skip could not be told apart from success.

**Implementation:** `tests/test_manifest.py` (3 cases); `run-tests.sh` now looks for
`test_*.py` under `$ROOT/tests` as well, not only under `$ROOT/skills` — checking the
manifest is no skill's job. The catalogue is searched UP the tree, not at a fixed depth:
an installed plugin does not lie where the source does, and a missing catalogue is not a
failure but a `skipTest`. Only the plugin's own entry is checked: the run belongs to
`macstack-dev` and must not go red because of someone else's version.

**Rationale:** the number is written twice, and nothing compared the two. Checked on the
live CLI (v2.1.251) rather than assumed: `claude plugin validate .` on a plugin with a
1.0.0 versus 2.0.0 mismatch answers "Validation passed" — silently, with `--strict` too;
`claude plugin tag --help` promises "validating that plugin.json and any enclosing
marketplace entry agree", but reads only `plugin.json`; the schema at the `$schema`
address of the catalogue returns 404. Claude Code has no tool of its own for this.

Meanwhile the rule was written down THREE times — `plugin-creator:improve` step 6 ("Both
versions MUST be identical"), its step 8, and the `plugin-creator:validate` checklist
with a prepared error text. And still, of the repository's 51 plugins three had diverged
(`document-generator`, `nocobase`, `plane-ops` — in all three the catalogue lagged
behind). The conclusion this entry exists for: a rule addressed to a model is executed
only when someone invokes the skill. A fourth prose copy would have changed nothing; an
executable check does.

**Deliberately not done:** the duplicate was not removed from the catalogue, although the
documentation advises exactly that ("Avoid setting `version` in both places;
`plugin.json` takes precedence", and the official catalogue carries `version` in 14 of
291 entries). The reason: the same page, one line above, gives the opposite resolution
order ("1. Marketplace entry, 2. plugin.json"). Until the contradiction is resolved,
EQUALITY is the only state in which either reading gives the same answer; deleting the
field is a bet on one of two inconsistent statements.

## 2026-08-29 — validation: two copies of one threshold had already diverged, both silently (3.8.0)

A `/plugin-creator:validate` run over five questions — other people's names, hardcoding,
consistency, versions, scripts. Versions, structure, security and tests were clean; two
divergences turned up, and both lived exactly in the gap this file has already written
about three times.

**Problem, the first.** The schema describes `freshness_days` INSIDE `docRef` — that is,
per document, and the description says outright "Set it per document". Rule 12.17 and both
hooks read the single top-level `docs.freshness_days`, which the schema did not have at
all. The result: the setting the documentation promises did nothing, while an
undocumented one worked. The form of the failure is the worst possible: the file says
"ninety days", the linter measures thirty, and neither mentions the other.

**Problem, the second.** The linter took the date of the last review from the journal AND
from `archive/reviews/` — for projects reviewed before the verdicts moved into the
journal. The hook read only the journal. On such a project the linter stayed silent while
the hook at session start declared "never reviewed". This is exactly the divergence
`macstack_freshness.py` was written to prevent — its own docstring promises "two copies
of one rule would diverge silently" — happening inside the module itself.

**Fix.** `hooks/macstack_freshness.py` became the single owner of both calculations:
`budget()` (own term → common → 30) and `last_audit()` (journal + `reviews/` +
`archive/reviews/`). `rules_hygiene.py` imports it — the path is put there by
`lint_folder.py` in the same way it already put `documents/references`. The top-level
`docs.freshness_days` was added to the schema, and the per-document description was made
more precise.

**Root cause.** Not carelessness, but that the agreement of two implementations was
asserted nowhere — it rested on a comment asking not to break it. A comment is executed
only when someone reads it.

**Verification.** `tests/test_freshness.py` (13 assertions) checks not "both count the
same" but that the implementation is ONE: `rules_hygiene._latest_conformance_date is
macstack_freshness.last_audit`. A test for matching behaviour would have to be extended
for every new case, and it would fall behind. The same file holds the census of rules:
`_load_rule_modules` SWALLOWS an import error and carries on, so the cross-import made
reachable a path on which the linter answers "clean" having lost seven rules. The number
of rules (41) is now asserted, not implied.

**Severity:** Major (both).

### Other people's names — scrubbed

- **A real client's name** — 20 occurrences in 8 files, including two user-facing
  surfaces: the example journal row in `intake/SKILL.md` with the client's name in the
  PDF name, and a route `/<client>/firma` in `format-rules.md`. The entry of 2026-08-27 in
  this same file describes exactly this class of leak ("a user name and the name of a
  client project, in a public repository") — and the name still stayed in seven more
  places, because what had been found was removed instead of searching for the rest. The
  replacements keep the measurement ("measured on a live project"), losing only the name.
- **The organisation with prototypes** was written into the instructions as the first
  step of choosing software: `gh api "orgs/<org>/repos"` and `"prototype":
  "github:<org>/<repo>"`. For an outside user of the public plugin there is nothing
  there, and the "prototype first" step quietly degenerates into an empty list — which
  reads as "no prototypes exist", a different and wrong conclusion. The skill now asks
  where the prototypes are kept and honestly skips the step when there is no answer.

### The client package no longer loads anything from outside

`package.py` pulled three IBM Plex typefaces from a CDN. The package is promised to be
self-contained — it is opened from an email attachment and from a flash drive — but
something weightier matters more: a request for a font tells a third-party CDN the
client's IP and the moment they opened a document holding their own commercial
specification. The link was removed, IBM Plex stayed first in every stack (whoever has it
installed will see it), and the fallbacks were replaced with system ones THAT CARRY
CYRILLIC: a stack chosen for Latin would fall apart on the first Russian word.
**Severity:** Minor.

## 2026-08-29 — reconcile: the code → documents path, and task status as a dimension (3.9.0)

**Feature.** Three things that did not exist: `/macstack-dev:update` now brings the
CLIENT documents up to date as well, not only `generated/` and `history/`; a command
`/macstack-dev:reconcile --master=code|docs` appeared, which reconciles the whole
`macstack/` with the code tree in ONE DECLARED direction; task statuses move on audit
verdicts in every command that names the scope of work.

**Implementation.** The `reconcile` skill (five stages, of which `--master` reads only the
fourth), the `commands/reconcile.md` command, the script
`skills/planning/references/task_status.py` and `tests/test_task_status.py` (17
assertions). `update` was rewritten so that it CALLS `reconcile` for the document half
instead of carrying its own copy — the lesson of the previous entry in this same file.
`check` and `plan` call the same script without `--apply`.

**Rationale.** A path from the code back into the documents existed exactly once — the
first `/macstack-dev:start`. After that the code moved and the documents did not, and that
is exactly the failure the folder exists to prevent.

### The gate stayed; only its manual part went away

The temptation was to lift the prohibition "do not edit the client documents". It does not
exist out of caution: `client/` holds edits the client made personally, and silently
overwriting such a proposal devalues the journal, the review package and the `handoff`
rows all at once. That is why an edit from code to document goes through the same cycle
delta → ruling → apply → journal as `intake` — only the source of the delta changed. The
gate now has two owners and exactly two: `intake` for what the client sent, `reconcile`
for what turned up in the code. The rule is written in `documents` (the section "Who may
write into `client/`"), because that skill is read first.

Three things stop an edit in either direction, and the first is the main one: **a
statement the client has answered** (a `comment` row in the journal). The owner chose
exactly this behaviour when the task was set: ask, do not overwrite.

**`--master` is mandatory.** A default here would be a silent choice of winner in every
disagreement in the folder, while refusing to pick a winner silently is the one thing this
plugin does everywhere.

### The status vocabulary: three places, two vocabularies, zero checks

Found during implementation, and it blocked the very task "update statuses correctly".

| Where | Vocabulary | Who checks |
|---|---|---|
| `fields.status.enum` in the contract | `backlog · todo · in_progress · done · cancelled · …` | rule 12.14 on `TASKS.md` |
| `$defs/taskRef.status` and `milestoneRef.status` of the schema | `todo · doing · blocked · done · dropped` | JSON Schema on `macstack.json` |
| `documents.tasks.statuses` | `todo · doing · blocked · done · dropped` | **nobody** |

That is, one task has two statuses in two files, written in different vocabularies, and a
`macstack.json` that faithfully reflected the real `TASKS.md` would not have passed schema
validation. Meanwhile the glyph map documented `doing` and `blocked` — tokens for which
rule 12.14 raises an error: following the table in `planning/SKILL.md`, a person got a red
lint.

**Fix:** the schema enums were extended to the UNION (no existing file breaks), the keys
of the glyph map were brought to what 12.14 judges, the table in `planning/SKILL.md` was
corrected, and `task_status.py` reads the vocabulary from the contract and refuses to
write a token that is not there. Collapsing the duplicates (`doing`/`in_progress`,
`cancelled`/`dropped`) is a decision, not a default, and it is the owner's.

**Along the way:** the worked task example in `planning/SKILL.md` taught three things that
the same skill forbids — `status: doing`, `blocked_by: [A5]` on a CLIENT question (under
the rule "a task waiting for a client's answer is not created at all") and a v2 form with
`format: v3` in the contract. Rewritten.

### Reopening — the half without which the rest is a ratchet

`task_status.py` moves a status both ways. Closing on a verdict without reopening would
give a list of work that can only shrink, and it is the other side that is more dangerous:
a task stands `done`, the audit found `absent`, the list looks shorter than the truth —
and nobody looks at a closed task.

The freshness rule: a verdict is applied only if it is DATED LATER than the task's own
most recent date. Otherwise an audit run before the work would reopen, on every run, a
task closed after it — the script would argue with a person who has more information. The
same distinction as `reviewed` versus `updated` for documents.

**Found along the way, not fixed:** `v3.load_doc(path, lang)` with the project language
parses a separately translated document (`docs.files.<key>.language`) with another
language's label table and returns the document WITH NO FIELDS — not an error, but zero
entities. `task_status.py` therefore takes the language from the heading of the document
itself. `uncovered.py` still passes the project one: on a project with a translated
`TASKS.md` it will report that there are no tasks.
**Severity:** Minor, but silent.

## 2026-09-26 — lint: an example in coverage-areas referred to a renamed plugin

**Problem:** In `skills/lint/references/coverage-areas.json`, the `documentation` area gave the plugin `document-generator` as its example; it has been renamed `document-generator-ops`.
**Fix:** The example was updated, version 3.9.0 → 3.9.1 in `plugin.json` and in the catalogue.
**Root cause:** A reference to a neighbouring plugin by name; the rename happened in another plugin.
**Severity:** Minor

## 2026-09-27 — spec-authoring, infisical-env, lint, feedback: client names removed from the plugin

**Problem:** The canonical examples in `spec-authoring` were named after real clients, as were the workspace example in `infisical-env` and the example reference in the schema; `feedback` and the release note named the author's private ops repository.
**Fix:** The examples are described by role (the organisation root, a site, a support bot, a client BPMS), the organisation name in examples is the invented `acme`; the private repository is called "the ops repository". Version 3.9.1 → 3.9.2.
**Root cause:** The standard's examples were written from live stacks.
**Severity:** Minor

## 2026-10-03 — infisical-env, troubleshoot, hooks: named Infisical profiles; SessionStart after compact and fork

**Problem:** `infisical-env` and `troubleshoot` (and the entry of 2026-08-09 above) taught that the CLI keeps one active instance and that `--domain` is ignored on an authenticated read, so before reading you must check the active domain and run `infisical login --domain=…`. The `SessionStart` hook was set to `startup|resume|clear`: after a compaction the sentence about the "freshness" of the documents disappeared, and a forked session on Claude Code 2.1.214 reports the source `fork` instead of `resume`, so the hook stayed silent there too.
**Fix:** `setup.sh` now relies on the CLI's named profiles (>= 0.43.134): `infisical login --save-as <profile> --domain=<domain>` once per instance, `infisical profile bind <profile>` once per project, `infisical profile current` instead of checking the active domain, `--profile` / `INFISICAL_PROFILE` in the script. The order in which the instance is chosen is `--domain`, `INFISICAL_DOMAIN`, `domain` in `.infisical.json`, US Cloud; an explicit `--domain` for a different instance than the profile's ends the command with an error, so the script sets the domain from the registry (`INFISICAL_DOMAIN` or `--domain`) on every read. `troubleshoot` gained lines for a wrong profile, a domain mismatch and `unknown command "profile"` on an old CLI. The hook matcher: `startup|resume|clear|compact|fork`. Version 3.9.2 -> 3.9.3 in `plugin.json` and in the catalogue.
**Root cause:** the entry was written against CLI 0.43.9x; `domain` in `.infisical.json` and `INFISICAL_DOMAIN` appeared in 0.43.92, named profiles in 0.43.134. Checked against the `--help` of binary 0.43.138 and against the source (`packages/util/credentials.go`: `ErrProfileDomainMismatch`, `packages/cmd/root.go`: `resolveDomain`); not run against a live instance. The list of `SessionStart` sources in the Claude Code documentation: `startup`, `resume`, `clear`, `compact`, `fork` (https://code.claude.com/docs/en/hooks); the hook only reads project files and writes one sentence, so a repeated run is harmless.
**Severity:** Major (Infisical), Minor (hook)

**Also (rows 5–6 of the specification):** `best-practices`, `infisical-env` and `scaffold-project` install slash commands into a project as `.claude/skills/<name>/SKILL.md` (in the Claude Code documentation commands are merged into skills: `.claude/commands/x.md` and `.claude/skills/x/SKILL.md` both create `/x`; a skill adds a directory of files and control over invocation), the writing ones with `disable-model-invocation: true`; a `.claude/commands/` already in the project is neither touched nor duplicated. Rules that apply to a part of the code are told to use `paths:` (without it the rule is loaded at startup), and the limit for CLAUDE.md is "under 200 lines". README: the lower bound is Python 3.7 (`vermin`; the tests were run on 3.10, 3.11, 3.12) and `jsonschema` >= 4. The plugin's own "command + skill" pairs (D17) were not touched.

**Not done here, for the owner:** line `coverage-areas.json:150` in the upstream registry `macstacks/registry` is still `"document-generator"`, in the mirror it is already `"document-generator-ops"`. A PR to `macstacks/registry` is needed; the mirror was not touched.

## 2026-10-04 — lint, planning, sync, documents: the `Q`/`C` id prefixes and a seed against the plugin's own linter

**Problem:** (1) Schema rev 16 accepted `QA5` in `openItemRef` and `CA-03` in `cases[].id`, but the pointer `lifecycle.needs_from_client[]` stayed on `^A[0-9]+$`, and `prohibitions[].id` on `^Z-[0-9]{2}$`; `migrate_ids.py` rewrites `A5` to `QA5` and `Z-14` to `CZ-14`, and after the migration a valid macstack.json stopped passing the schema. (2) The id readers stayed on the old grammar: rules 12.3/12.4/12.6 (`rules_ids.py`) looked for `^[AB][0-9]+$` and `startswith('A')` — a repeated number `QA5`, a closed `~~QA9~~` in the showcase and an open `QA1` that is not in it were not found, and `blocked_by: QA5` on an existing item gave a false 12.4; `uncovered.py` did not see `QA5` in the text of a case (there is no word boundary between `Q` and `A`) and offered as work the cases that are waiting for the client; `reconcile.py` compared `CX` with `('X', 'S', 'Z')` and declared every cross-cutting case, scenario and prohibition an orphan. (3) A fresh `AUTOMATION.md` seed did not pass the plugin's linter on a schema-valid specification: `SOURCE_BY_TYPE` had no `email` and `queue` (two of the seven values of `triggers[].type`), so a trigger came out with no `source` (12.21); a machine task (without a `human` block) was written with `gate: none` and no role, while `none` is not in the schema's `human.gate`, and 12.22 says outright that the machine half does not belong to the document. (4) `sync-spec.py --apply` carried the gate over from the document as it was, and `gate: none` (the old seed wrote it) made macstack.json invalid; the prohibition `CZ-14` was cut off by `startswith('Z-')` and came out as an `add case` row.
**Fix:** The schema mirror was updated to rev 17 (`^Q?A[0-9]+$`, `^C?Z-[0-9]{2}$`), `coverage-areas.json` to 1.0.1 — byte for byte with the canon, checked with `sha256sum`; `software-categories.json` already matched. An open item is read as `^Q?[AB][0-9]+$` everywhere; in 12.3 the repeat key is the number without `Q`, so `A5` next to `QA5` is a repeat, while `QA5` and `QB5` are different numbers. `reconcile.py` takes the kind letter before the hyphen (`CX` -> `X`) — for a case and for the `roles[].cases` glob alike: `A-*` covers `CA-01`, `CA-*` covers `A-01` (a role and its cases do not migrate in one step). `seed.py`: `email` -> `integration`, `queue` -> `backend`; tasks without `human` do not get into the document, a task with `human` has exactly the gate that is in the specification; for a specification with only machine tasks the seed writes a separate line (ru, en). `sync-spec.py`: the gate is written only if it is in the schema's `human.gate` (the list is read from the built-in copy), otherwise the divergence stays in the report; prohibitions are cut off by `^C?Z-`. Tests: 31 new ones in five files (`lint/references/tests/test_id_prefixes.py`, `planning/references/tests/test_uncovered_q_ids.py`, `sync/references/tests/test_reconcile_reserved.py`, `documents/references/tests/test_seed_lint.py`, `sync/references/tests/test_sync_spec_ids_gate.py`), 19 of them red before the fix, the rest guarding the legacy form and the reverse cases. Version 3.9.3 -> 3.9.4 in `plugin.json` and in the catalogue.
**Root cause:** The id grammar was extended in the contract, the schema and the parser, but not in every reader: no reader had a test for the new form, so the migration switched checks off silently instead of breaking them. The seed and the linter were written independently and were never checked against each other on one specification; the list of `triggers[].type` and the list of gates lived in three places (schema, contract, seed) with no common check. The prefix `Q` names the file (`client/OPEN-QUESTIONS.md`), not a state: closedness is still read from the heading line (`~~QA6~~` and/or `CLOSED`) — this is written outright in `id_spaces.open_item`.
**Severity:** Major (silent switching off of 12.3/12.4/12.6, and a seed that was red from the first minute), Minor (the rest)

**Found along the way, not fixed (the owner's decision):**
- The `blocked_by` branch of rule 12.4 reads `history/TASKS.md` through `mdblocks` and sees only entries with the anchor `<!-- macstack:task= -->` and a yaml block. On a v3 file (headings and bullets, as the contract requires) it finds not a single task and stays silent, as rule 12.0 once stayed silent on an empty filter. It is worth fixing together with the label for `blocked_by` in `doc-contracts.json`: after that the branch will start firing on projects that already exist.
- The contract allows the gate `none`, the schema does not. `migrate.py` still writes `gate: none` for an empty cell of a v1 table. To remove `none` from the contract one has to decide what to do with the documents that already have it; for now they are red on 12.22.
- `lint_folder.Ctx.entity_kind` recognises pointer-less cases by `^[XSZ]-\d\d$`; `CX-01` without a pointer does not fall into that list (12.2 catches such a heading; on a document where all cases are like that, 12.0 "broken filter" is added to it).
- Rule 12.0 reads "no entity of kind `role_task`" as a broken filter, so the AUTOMATION.md of a project with no human tasks at all (machine ones only) will not pass it — the same as for a project with no triggers.
- 12.3 reduces `A5` and `QA5` to one number, but not `X-01` and `CX-01` (the `case` space): a repeat of one case in two spellings is not caught.
- Copies of the schema in other repositories of the ecosystem (mirrors of the plugin in neighbouring marketplaces and in the ops repository) were not touched by this change; they have to be synchronised separately, as the entry of 2026-08-09 says.

## 2026-10-04 — lint, documents, planning, sync, CI: wave 2 — schema rev 18, the status vocabulary, `gate: none`, `blocked_by` in v3, the canon guard

**The owner's decisions (2026-10-04), encoded here:**
1. **Task and milestone statuses.** The canon is the tracker's five: `backlog · todo · in_progress · done · cancelled`. `doing`, `blocked`, `dropped` remain allowed, but 12.14 warns about each and names the replacement: `doing` → `in_progress`, `dropped` → `cancelled`, `blocked` is not a status: keep a real one (`todo` / `in_progress`) and write the obstacle in `blocked_by`.
2. **`gate: none` is never written.** It is not in the schema's `human.gate`; a task without a human gets no `human` block in the spec and no "what is required from the human" bullet («что от человека требуется») in the document. A `gate: none` that is already there is a warning with a fix (12.22), not an error.
3. **The `blocked_by` branch of rule 12.4** reads v3 tasks and reports its findings as WARNINGS ("warnings first, errors later"); the text of the rule and the finding itself say so.

**Problem:** (1) The copy of the schema was updated to rev 18 (`ledger`, `requirements`, `review`, `inbox_manifest` in `docs.files`, `log` obsolete), and rule 12.1 builds its list of required entries from that copy: a live v3 project got three new errors (`ledger`, `requirements`, `inbox_manifest`), although the schema does not put them in `required`. `rules_process.py` read `c.text.get('log')` — a document that has not been in the contract since the journal became `ledger`; the function had no calls at all. (2) Three status vocabularies did not match: the contract knew the five, `dropped` and `planned · building · live`, but not `doing` and `blocked` (12.14 flagged them as an ERROR); the schema knows the five and `doing · blocked · dropped`, but not `planned · building · live` — a task with `status: live` passed the linter and did not pass the schema when mirrored; milestones had no vocabulary in the linter at all; `migrate.py` wrote `doing` / `blocked` / `dropped` to milestones. (3) `gate: none` was written by `migrate.py` (for every empty cell) and by the old seed, the contract allowed it, the schema did not, and 12.22 raised an error for it. (4) The `blocked_by` branch read `TASKS.md` through `mdblocks` and saw only the anchored v2 form; on a v3 file it stayed silent. (5) Tails of wave 1: `Ctx.entity_kind` recognised a pointer-less case by `^[XSZ]-\d\d$` and did not know `CX-01`; 12.3 reduced `A5` and `QA5` but not `X-01` and `CX-01`; 12.0 called the AUTOMATION.md of a project with no human tasks or no triggers a "broken filter". (6) P3: the contract declared `isolation` boolean, the schema a string; the reader returned `True` for "да" ("yes"), and `sync-spec.py --apply` wrote `true` into a string field. (7) P5: `technical` (rev 14) was described only for entities although the schema also gives it to `software[]` and `workflows[]`; `sync/SKILL.md` compared the code with `workflows[].location` when the path to the code is `workflows[].source` (rev 15); four texts described `triggers[].source` as a spec field (the schema does not have it; it is a document bullet derived from `type`) and there was a dead `source` entry in `TRIGGER_APPLIABLE`; `planning` referred to `lifecycle.tasks[]`, which does not exist (there are `lifecycle.next_steps[]` and `lifecycle.milestones[]`); `lint/SKILL.md` and `planning/SKILL.md` called `doing` / `blocked` statuses. (8) The primary cause of the drift: three files of the plugin are copies from other repositories, and nothing noticed that the canon had moved on.
**Fix:** (1) The schema mirror is byte for byte rev 18 (`sha256` checked). 12.1: the four rev 18 keys give a WARNING if the entry is missing, with a ready line to paste in; a key the schema knew before rev 18 stays an error; `log` is accepted as an alias of `ledger` and itself gives the warning "obsolete, replacement `ledger`". The dead `_log_entries()` was deleted. (2) The contract's `fields.status.enum` equals the union of the schema's (the five + `doing · blocked · dropped`), next to it `deprecated` with a correction for each token; `planned · building · live` were removed (no script wrote them, none read them, no skill taught them, they are in no list of the schema, they were not found in the live corpus). 12.14: an obsolete token is a warning, a token outside the vocabulary is an error for a task and a warning for a milestone. `task_status.py` writes only the five (`writable_statuses`); `plane.py` names the replacement when an obsolete status stops a sync; `migrate.py` converts milestone glyphs into the five, and writes `todo` for `⏸` and says so aloud (a milestone has no `blocked_by`). (3) `none` was removed from `fields.gate.enum` (the list equals the schema's `human.gate`); `migrate.py` writes no `gate` for an empty or unrecognised cell; 12.22 is a warning "`gate: none` is not written: set a gate from the spec / delete the entry of the machine task". (4) `_task_blockers()` reads a v3 document (the `blocked_by` label was already in the contract: ru, en, de), then the anchored v2 form; one task named by both is one finding; findings are warnings. (5) `entity_kind` is `^C?[XSZ]-\d\d$`; 12.3 reduces `CX-01` to `X-01` (and `CC-01` to `C-01`), `CA-01` and `A-02` stay different; 12.0 stays silent when the spec has no entity of the kind (`_spec_expects`) and fires when the spec expects one. (6) `isolation` in the contract is `text`; `compare_roles` reads the type from the schema and APPLIES only a string: a boolean yes/no is compared (yes agrees with any described isolation, no with its absence) and otherwise only reported. (7) Texts: `technical` in `spec-authoring` and in the architect agent for `software[]`, `entities[]`, `workflows[]`; `sync` — `workflows[].source`; a trigger's `source` is everywhere called a document bullet; `TRIGGER_APPLIABLE` without `source`; `planning` — the real paths; `lint` and `planning` — `in_progress`. (8) `scripts/check-macstack-canon.sh` downloads the three canonical files from `raw.githubusercontent.com` (`main`), compares `sha256`, names the file that differs with both hashes and the URL, and prints no content; `MACSTACK_CANON_OFFLINE=1` skips it; in CI a separate job `macstack-canon` in `scrub.yml` (not in `tests`: it needs a network). Version 3.9.4 → 3.10.0 in `plugin.json` and in the catalogue (the linter's behaviour changes).
**Root cause:** There is one common root: a vocabulary or list is written in several places (the canon, the contract, the scripts, the texts), and every reader checked itself against itself, not against the canon, so the divergence was silent — a file passed one check and failed the neighbouring one. The new tests read the vocabularies from the built-in schema (statuses, gates, the type of `isolation`, the keys of `docs.files`) and check the contract and the texts against it (`tests/test_docs_vs_schema.py`: every path of the form `a[].b` named in backticks must be in the schema). The drift of mirrors cannot be seen from inside the repository, because nothing in it changes when the canon changes; only a comparison with the canon itself sees it.
**Severity:** Major (12.1 went red on sound projects; `blocked_by` was silent on v3; `--apply` could make a spec invalid), Minor (the rest)

**After review (before the 3.10.0 release):**
- The canon guard was moved out of `scrub.yml` into its own workflow `macstack-canon.yml`: it runs only when the plugin or the guard itself changes, once a week (the canon moves in other repositories) and by hand. In `scrub.yml` it would turn other people's PRs red on any shift of the canon or network failure. On a download error a `curl:` line with the cause (404, 429, timeout) is now printed instead of the same "could not download".
- The plugin's test set (`run-tests.sh`) runs in CI for the first time, in the `tests` job of `scrub.yml`. Before 3.10.0 a regression passed CI if nobody ran the tests locally.
- The 12.22 hint for `gate: none` in the document AND in the specification no longer advises "set none": it points at `macstack.json`, because `none` in the specification is itself invalid by the schema.
- **Release note:** the task statuses `planned` · `building` · `live` were removed from the contract, and a task with such a status now gives a 12.14 ERROR, not a warning. This is deliberate: the schema never accepted them, no script wrote or read them, they are not on live projects. Unlike `doing` · `blocked` · `dropped`, these are not obsolete words but values that were already invalid by the schema.
- Tests added: migration of the words `doing`/`blocked`/`dropped` in a table cell (the same as the glyphs); the guard prints no content even on a match; the guard names the cause of a download failure; the CI wiring (a separate workflow with a path filter and a schedule, plugin tests in `tests`).

**Tests.** New files (red before the fix): `lint/references/tests/test_docs_files_keys.py` (4), `test_status_vocabulary.py` (12), `test_gate_none.py` (5), `test_blocked_by_v3.py` (8), `test_case_space_c_prefix.py` (4), `test_rule_12_0_empty_kinds.py` (4); `documents/references/tests/test_migrate_vocabulary.py` (3), `test_migrate_gate.py` (4); `sync/references/tests/test_sync_spec_isolation.py` (9); `tests/test_docs_vs_schema.py` (7); in the repository — `scripts/tests/test_check_macstack_canon.py` (9). Guard tests in every file keep the old findings alive: a really mismatching gate, an unknown status, a schema key from before rev 18, a missing human task — all of these are still errors.

**On a live client v3 project** (read-only): before — 101 findings, after — 104: exactly three new 12.1 warnings (`ledger`, `requirements`, `inbox_manifest`), not one new error. `blocked_by: QA29` on `M15-T2` resolves. To make sure the branch now sees v3, on a COPY of `TASKS.md` the value was replaced with `QA999`: the previous linter — "clean", the new one — one warning with line 84.

**Closed here from the "found along the way" of the entry above:** the `blocked_by` branch is blind on v3; `none` in the contract and in `migrate.py`; `entity_kind` and `CX-01`; 12.0 on an AUTOMATION.md with no human tasks; 12.3 for `X-01` / `CX-01`.

**Not done, for the owner:**
- **When `blocked_by` and the rev 18 keys become errors.** Right now both findings are warnings. I suggest this criterion: "zero 12.4 / 12.1 warnings on live projects for the duration of a release".
- **The canon guard is red until rev 18 is merged into the canon's `main`:** the copy here is rev 18, `main` is rev 17 (`sha256` differ). Expected; until the canon's PR is merged, the `macstack-canon` job will fail. The registry files match `main`. I did not add a periodic run (`schedule`): it would also have switched on the other jobs of `scrub.yml` on a schedule; without it a divergence is visible only on the next PR or push to `main`.
- **`planned · building · live`** were removed from the contract. If the owner wants such states (build, release), that is an edit of the canon (`taskRef.status` / `milestoneRef.status`), not of the plugin; I did not invent it.
- **`blocked_by` on a §A question.** `planning/SKILL.md` says "never §A", 12.4 accepts any open item; in the live client v3 project `M15-T2` names `QA29`. If you want it, that is the next warning.
- **`migrate_spec` does not add** `requirements`, `ledger`, `inbox_manifest` to `docs.files` (the `documents` skill now says to name them when the folder is created; for existing projects the line to paste in is printed in the warning itself).
- **One `fields.status` for everything.** The statuses of results, integrations and workflows (`$defs/status`: `planned · in_progress · implemented · partial · …`) are checked by nothing; it is a separate vocabulary, and right now it has no reader.
- **ARCHITECTURE.md writes only `location` for a workflow**, not `source` (rev 15); I did not touch it.
- **The plugin's `run-tests.sh` is not run in CI** (it is not in `scrub.yml`); only the guard job was added.
- Copies of the schema in neighbouring repositories of the ecosystem are still not synchronised by this change (see the entry of 2026-08-09).

## 2026-10-11 — render: shell tests invisible to coverage; `master` bullet under several masters

- **Problem 1**: on a project whose tests are bash suites, `scan_tests` found nothing —
  `TEST_EXT` listed only JS/TS/Python/Ruby, and `TEST_TITLE` only `it()`/`test()`. 12.11
  reported every case as unverified, and no scenario test written in shell could change
  that.
- **Fix**: `*.test.sh`, `*_test.sh`, `*.spec.sh` and `*.bats` are test files; their title
  is the first quoted argument of a call at line start (`ok "C-04 …"`) or bats'
  `@test "…"`. A line without a case id still counts nothing (COVERS filters it).
  Documented under 12.11 in `rules-group-12.md`; tests in `tests/test_render_coverage.py`.
- **Root cause**: the convention was lifted from one JS project and never generalised.
- **Note**: 12.11 itself stays right — a case still needs a scenario test under `e2e/`
  or `scenario`; the fix only makes such a test visible when it is written in shell.
- **Problem 2**: with more than one entity master, `render_architecture` grouped the
  entities under `**master:** …` AND gave each a `- **master:**` bullet. The label is not
  declared in `doc-contracts.json`, so 12.31 fired once per entity on a generated file
  nobody may edit.
- **Fix**: the per-entity bullet is gone; the group heading already says the master.
- **Severity**: medium — both produced lint errors the project could not fix itself.
