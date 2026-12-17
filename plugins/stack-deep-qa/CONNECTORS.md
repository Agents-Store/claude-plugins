# Connectors

## How tool references work

Plugin files use `~~capability` as a placeholder for whatever tool handles that action. A flow written once names the capability, and the agent resolves it at run time through a fallback chain. The plugin
ships no MCP server for it.

## The capability of this plugin

| Category | Placeholder | Fallback chain | Other options |
|----------|-------------|----------------|---------------|
| A Telegram account that talks to the bot under test | `~~tg-user` | the plugin's own driver (`skills/telegram-qa/scripts/tg_user.py`, Telethon on the Telegram TEST environment), then any driver the user binds that implements the contract in `skills/telegram-qa/references/tg-user-contract.md` | a driver for another Telegram client library, bound by the user |

### Reading the chain

- **The contract is the artefact.** `skills/telegram-qa/references/tg-user-contract.md` lists the operations (`describe`, `open_dialog`, `send_text`, `press_button`, `read_last`, `wait_reply`,
  `upload_file`, `read_entities`, `inline_query`), their result shapes, the error shape and the capability flags, once. A test flow is a list of steps of those operations and runs through whichever driver is
  bound.
- **Selection is by environment.** Every driver answers `describe` with `environments`. The first driver in the chain whose `environments` holds the target's Telegram environment is used; the plugin's own
  driver is asked first. A bot target of the scope with `env: local` is the Telegram test environment, any other `env` is production.
- **The plugin's own driver is test-only.** It declares `environments: ["test"]` and refuses a production bot target itself (exit 4: production is blocked by the public core). That refusal stays on when
  another driver is bound: it is a second line of defence, not the only one.
- **Every send is a guarded action.** Whatever the driver, a send is class `mutate` for the one bot target of the confirmed scope, through `qa_guard.py run --target bot:@NAME --class mutate --surface
  telegram`. A driver that cannot be started through the guard is not bound.
- **Unsupported is an answer.** A driver that lacks an operation answers `{error: "unsupported"}`; the step is recorded as not run, never as passed, and the next driver of the chain is not tried for a step
  that already ran on the first.

## FALLBACK Rule

1. Ask the plugin's own driver first (`tg_user.py describe`).
2. If its `environments` does not hold the target's environment, or it answers `unsupported` for the operation, try the next bound driver.
3. An error that is a refusal (`not_in_scope`, `forbidden_tool`, a guard refusal) ends the step: it is never retried on another driver to get round it.
4. A flood wait (`flood_wait`) is never retried in a loop: wait the `wait_seconds` it names, or stop.
5. A tool that is not in your tool list counts as an error: skip it and note it in the report.
