# Triage

A candidate is a scanner's opinion about one rule at one file and line. A finding is what a person (or the triager agent)
decided to stand behind. Read the code at the candidate's `location` before deciding. Never decide from the title alone.

## Decisions

| Decision | When | Stored as |
|---|---|---|
| `accept` | the code is reachable in the shipped app and the weakness is real | a finding with status `new` |
| `known` | real, and the team already tracks it | a finding with status `known` |
| `reject` | not real or not shipped: a test fixture, a demo value, a rule that does not apply to this code | nothing; the reason goes to `triage.json` |

Write a reason of one sentence that names what you checked ("input reaches `subprocess.run` in app/jobs.py", "the file is
under tests/ and never deployed"). A reason is masked before it is saved, but never put a secret value in one.

## By oracle

- `sast` (Opengrep): follow the value. A `shell=True` call with a constant string is `reject`; one that takes a request
  field is `accept`. Our rules are listed in [rules](rules.md).
- `sca` (OSV-Scanner, Trivy): a vulnerable package that the app never loads (a build tool, a test dependency) is `known`
  or `reject`, with the reason. A fix version in the advisory is worth a line in the finding's `expected`.
- `iac` (zizmor, Trivy misconfiguration): a workflow or Dockerfile weakness counts when the file is used. Read the
  workflow trigger before you accept a template injection: a `push` to a protected branch is not an attacker.
- `secrets` (Betterleaks, TruffleHog): a placeholder, a documented example key or a test credential is `reject`
  ("demo value"). Anything that looks issued is `accept`, with severity `high` or more.

## A secret is reported without its value

The scanners can quote the secret; the importer never does.

- A secret candidate's title is `Secret detected: <rule>`, its signature is `rule|file|line`, and the scanner's own message
  is dropped. Evidence holds no snippet and no `Raw`.
- In your reason, the report and the chat, name the file, the line and the rule. Do not paste, quote or retype the
  value, a prefix of it or its length.
- `known` and `accept` do not rotate anything. A credential that was committed is not fixed by editing the file: tell the
  human to revoke it at its source. Reading git history for older copies is not part of this surface.
- If a value ended up in a place it should not, mask it and say so in the report instead of copying the text around.

## Limits

`skipped` counts files and lines the importer could not read; `over_limit` counts results beyond 2000 candidates (the most
severe stay). A scanner that was skipped or whose output could not be read is not a pass: say which in the report.
