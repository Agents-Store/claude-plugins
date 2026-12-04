# First run on Acme Corp's shop

Acme Corp keeps a Next.js shop, an Expo mobile app and a grammY Telegram bot in one repository. The human
asks for a deep QA pass. The agent works in the repository root, so no `--root` is needed. Outputs below are
abbreviated; commands use the paths of the `deep-qa` skill.

## 1. Initialise and detect

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" init
.deep-qa
$ python3 "${CLAUDE_SKILL_DIR}/scripts/detect.py" --draft
{
  "schema": "deep-qa/surfaces@1",
  "root": ".",
  "truncated": false,
  "surfaces": [
    {"surface": "android", "framework": "expo", "path": ".", "evidence": [{"file": "package.json", "signal": "npm:expo"}], "ids": {}},
    {"surface": "ios", "framework": "expo", "path": ".", "evidence": [{"file": "package.json", "signal": "npm:expo"}], "ids": {}},
    {"surface": "telegram", "framework": "grammy", "path": ".", "evidence": [{"file": "package.json", "signal": "npm:grammy"}], "ids": {}},
    {"surface": "web", "framework": "nextjs", "path": ".", "evidence": [{"file": "package.json", "signal": "npm:next"}], "ids": {}}
  ],
  "compose": []
}
{
  "draft": ".deep-qa/scope.draft.yml"
}
```

Detection found four surfaces from one `package.json`. The surface list is also saved as
`.deep-qa/cache/surfaces.json`, and `.deep-qa/.gitignore` keeps everything but `scope.yml` out of git.

## 2. The draft scope, reviewed by the human

The agent shows the surfaces and the draft, and asks the human to review it. The draft lists local targets
only; the two app targets and the bot hold `${VAR}` placeholders:

```yaml
version: 1
project: acme-shop
capability_level: L0
lease_budget_eur: 0
third_party: []
roles: []
targets:
  - id: local-host
    kind: host
    match: localhost
    env: local
    classes: [observe, mutate, active-scan]
  - id: android-app
    kind: app
    match: ${DEEP_QA_APP_ID}
    env: local
    classes: [observe, mutate]
  - id: telegram-bot
    kind: bot
    match: ${DEEP_QA_BOT_USERNAME}
    env: local
    classes: [observe, mutate]
```

The draft also holds a `127.0.0.1` host target and an `ios-app` target, left out here for space. The agent
says: "Review `.deep-qa/scope.draft.yml`, fill in the app id and the bot name, and save it as
`.deep-qa/scope.yml`. I will not write that file myself, and until it exists I only read code and check this
machine." The human puts `com.example.shop` and `@acmeshopbot` in the placeholders and saves the file.
Then the agent validates it:

```console
$ python3 "${CLAUDE_SKILL_DIR}/../qa-guard/scripts/qa_guard.py" scope validate
{
  "status": "ok",
  "errors": [],
  "targets": 5,
  "sha256": "668db0767e7123a7742038d7fe967c739182cfc9584774e68f8a43a3fb503032"
}
```

## 3. What this machine can test

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/doctor.py" --save --format text
Checks
  python        ok       Python 3.12
  tools_python  ok       python3 3.12
  node          ok       node 24
  java          missing  java not found
  docker        ok       engine 29.8.2
  compose       ok       compose 2.40.3
  uv            warn     uv not found, the Python scanners and Schemathesis need it
  tools         warn     18 of 18 provisioned tools not installed: web-node, playwright-chromium, ast-grep, mitmproxy2swagger, schemathesis, noir, osv-scanner, syft, trivy, zizmor and 8 more (provision.py install)
  kvm           missing  KVM not present
  disk          ok       245 GB free
  memory        ok       24.1 GB available
  mac_ssh       missing  DEEP_QA_MAC_SSH not set
  kvm_ssh       missing  DEEP_QA_KVM_SSH not set
  scaleway      missing  keys not set
  git           ok       git found
  state         ok       state folder writable
  guard         ok       guard doctor ok
  leases        ok       no leases recorded

Capabilities
  web       ok           [-] node: node 24 (skill not installed)
  android   unavailable  [-] no emulator backend: local needs KVM, Java 17+; or set DEEP_QA_KVM_SSH or the Scaleway keys (skill not installed)
  ios       limited      [static] iOS: static analysis only (skill not installed)
  api       ok           [-] node: node 24 (skill not installed)
  mcp       ok           [-] node: node 24 (skill not installed)
  cli       ok           [-] docker available (skill not installed)
  telegram  limited      [-] offline level only until plan 5 (skill not installed)
  security  ok           [-] docker available (skill not installed)
```

The agent tells the human: "Android cannot run here (no KVM and no Java), iOS can only be analysed
statically because there is no Mac, and no surface skill is installed in this version, so nothing will be
tested live. I will not install an Android SDK or emulator images without your yes."

## 4. The run

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" new-run --mode standard
{
  "run_id": "20261203-120000-abcd",
  "dir": ".deep-qa/runs/20261203-120000-abcd"
}
```

The agent adds one task per surface found (`t01` web, `t02` android, `t03` ios, `t04` telegram, `t05`
security). When the planning stage ends, it records the model that did the planning and the tokens it
spent. Planning belongs to no surface, so the entry has no `--surface` and counts against the run's
budget only; the stage of a surface is recorded the same way when that stage ends, with the surface's
own `--surface`, `--model` and `--tokens`:

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" plan add --run "$RUN" --surface web --title "Check the web surface"
t01
$ python3 "${CLAUDE_SKILL_DIR}/../qa-guard/scripts/qa_guard.py" ledger append --run "$RUN" --event model.stage --model "$MODEL" --tokens 18000
{
  "seq": 2,
  "event": "model.stage",
  "model": "example-model",
  "tokens": 18000,
  ...
}
```

No surface skill is installed, so every task is set to skipped with the same reason:

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" plan set --run "$RUN" --task t01 --status skipped --reason "no surface skill in this version"
{
  "id": "t01",
  "surface": "web",
  "title": "Check the web surface",
  "status": "skipped",
  "reason": "no surface skill in this version",
  "updated_at": "2026-12-03T12:00:30Z"
}
```

## 5. The report

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/report.py" build --run "$RUN" --lang en
{
  "report": ".deep-qa/runs/20261203-120000-abcd/report.md",
  "sarif": ".deep-qa/runs/20261203-120000-abcd/findings.sarif",
  "junit": ".deep-qa/runs/20261203-120000-abcd/junit/deep-qa.xml"
}
```

The top of `report.md`. The first line under the title is the verdict marker, which the agent replaces with
a verdict in the user's language:

```markdown
# Deep QA report 20261203-120000-abcd

<!-- verdict: written by the agent in the user's language -->
Confirmed: none. Observations: 0. Checked: none. Not done: web, android, ios, telegram, security.

## Coverage

| Surface | Detected | Capability | Status | Reason |
|---|---|---|---|---|
| web | yes | ok | skipped | no surface skill in this version |
| android | yes | unavailable | skipped | no surface skill in this version |
| ios | yes | limited | skipped | no surface skill in this version |
| api | no | ok | not run | not detected |
| mcp | no | ok | not run | not detected |
| cli | no | ok | not run | not detected |
| telegram | yes | limited | skipped | no surface skill in this version |
| security | yes | ok | skipped | no surface skill in this version |
```

The coverage table is the point of this run: nothing was tested, and the report says so surface by
surface instead of showing an empty list of findings. The agent writes a verdict such as "Nothing was
tested in this version: the web, mobile, bot and security skills arrive in later releases. Detection and the
scope are in place." Then it checks the ledger and closes the run:

```console
$ python3 "${CLAUDE_SKILL_DIR}/../qa-guard/scripts/qa_guard.py" ledger verify --run "$RUN"
{
  "ok": true,
  "entries": 2,
  "bad_seq": null,
  "message": "chain intact"
}
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" end-run --run "$RUN"
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" resume
```

`resume` prints nothing and exits 1: there is no unfinished run. Had the session stopped at step 4,
`resume` would have printed `20261203-120000-abcd` and the agent would have continued from `plan show`.
