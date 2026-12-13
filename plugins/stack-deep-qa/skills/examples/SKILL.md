---
name: examples
description: "Worked examples of deep QA runs with stack-deep-qa, from detection to the report and through a production approval. Use for 'show an example deep QA run', 'what does a deep QA report look like', 'how do approvals work in deep QA'."
---

# examples

Four scenarios for the `deep-qa` skill and its guard, with demo data only (`Acme Corp`, `*.example.test`,
run ids such as `20261203-120000-abcd`). Outputs are abbreviated and paths are relative to the project.

- [First run](references/scenarios/first-run.md): Acme Corp's shop (a Next.js site, an Expo app and a grammY
  Telegram bot in one repository) from `state.py init` to the report: detection, the draft scope, the human
  saving it, the capability check on a machine without Docker or KVM, a run whose surface tasks are skipped
  with their reasons, and the coverage table of the report.
- [Production approval](references/scenarios/production-approval.md): a data-changing flow on
  `https://shop.example.test` that the guard refuses until the human approves it: the `check` that exits 3,
  the question to the human, their own words recorded with `approve grant`, the guarded `run`, the ledger
  entries, and why editing the scope voids the approval.

- [Web and API run](references/scenarios/web-and-api-run.md): the same shop run end to end in its local sandbox:
  doctor, the scope the human confirms, the sandbox, the web and API explorers, static security, verification of
  a finding, the regression tests the human agrees to, and the report's flows, blocked origins and scanner tables.

- [Mobile run](references/scenarios/mobile-run.md): the shop's Expo app on an Android emulator that the plugin rents and deletes: the app target and the
  budget in the scope, the lease that asks for a price first, the build, the device, a Maestro flow whose failed assertion becomes a candidate, a lost device and its one re-run, the verifier's own
  count, and the machine deleted at the end.

To run the real thing, use [deep-qa](../deep-qa/SKILL.md); to look up a guard command, use
[qa-guard](../qa-guard/SKILL.md).
