# The two eras of the protocol

An MCP server speaks the era of one of two wires, or both. Every call and every run says which one it was on.

| | legacy (every dated revision up to 2025-11-25) | modern (2026-07-28) |
|---|---|---|
| handshake | `initialize`, then `notifications/initialized`, a session id on HTTP | none: every request carries its protocol version, `server/discover` is the probe |
| list results | may vary by connection | carry `ttlMs` and `cacheScope`; deterministic order |
| server asks the client (roots, sampling, elicitation) | server-initiated requests | multi round trip results |

The Inspector's `--protocol-era` is `legacy` by default, so the plugin always sets it. `mcp_cmd.py inventory` asks `initialize` once with `auto`, reads `protocolVersion` from the answer
(`era_of`: `2026-07-28` is modern, any other dated revision is legacy) and pins that era for every later call: `tools/list`, `resources/list`, `resources/templates/list` and
`prompts/list` never use `auto`. The era is stored in `inventory/initialize.json` and in each call file.

A modern client against a legacy server fails, and that is not a defect of the server. `inventory --era modern` against such a server ends as a failed run: exit 4, a ledger note
`failed` with `era_mismatch`, and the hint to run `--era auto` or `--era legacy`. On a stdio bridge the hint also names the next step: `mcp_cmd.py down`, then
`mcp_cmd.py up --upstream modern`; nothing restarts by itself. An `era_mismatch` is read from the structured error code `-32022`, never from words in a message. Nothing is written as
the server's inventory and no candidate is made.

A conformance run follows the same rule. When its results say the protocol version is not supported, it is a failed run whose hint names the other requirement set. That is decided
only when every failing check of the run carries the error, or when the check of the lifecycle itself (initialize or discover) does. One check that quotes those words does not hide
the other failures of the run.

A dual-era server answers `initialize` in one era only, so the inventory shows one. Conformance covers both wires with two runs, one `--requirements` value each; a candidate carries the
revision of the run that produced it, so the same failing check under both wires is two candidates.

Candidate fields: `env.spec_revision` (the dated revision: the version the server answered, or the requirement set of the conformance run) and `env.protocol_era` (`legacy` or `modern`);
the evidence file has `protocolEra` and `specRevision`.
