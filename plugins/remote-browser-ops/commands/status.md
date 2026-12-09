---
description: Read-only report of remote browser sessions - containers, time left, the screen address and a check that the screen asks for a login
argument-hint: "[name]"
allowed-tools: ["Bash", "Read"]
---

# Remote browser status

Read-only, except that it ends sessions whose time limit has passed. For each session it shows the containers that run
against those expected, the time left, the screen address and a lock check (the address must show the e-mail gate;
with `--password-only` the screen must answer 401 without the login). Labelled containers without a session directory are listed as ORPHAN.

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/rbrowser status $ARGUMENTS
```

Offer the next step only when it applies: a lock check that is not OK - `/remote-browser-ops:stop <name>` and report it;
an ORPHAN line - `/remote-browser-ops:stop --all-mine` (it ends every session of this user, other agents' too); a session
nobody uses - `/remote-browser-ops:stop <name>`.
