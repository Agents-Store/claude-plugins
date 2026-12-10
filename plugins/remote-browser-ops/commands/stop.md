---
description: Stop a remote browser session - remove its containers by label and delete its session directory (password, work files, screenshots)
argument-hint: "<name> | --all-mine"
allowed-tools: ["Bash", "Read"]
---

# Stop a remote browser

Run it as soon as the work is done. It removes the containers that carry the session's label (and only those), then
deletes the session directory. The browser profile lives on tmpfs, so the person's sign-in is gone with the
containers. Copy anything you want to keep out of the work directory first (`rbrowser path <name>`).

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/rbrowser stop $ARGUMENTS
```

Stop the sessions you started by name. `--all-mine` is a cleanup: it ends every session of this user, including those
that other agents started (on a server where every agent runs as one user, that means all of them), and also removes
labelled containers whose session directory is gone. It goes on past a session it cannot stop and exits non-zero at the end.
Afterwards `${CLAUDE_PLUGIN_ROOT}/scripts/rbrowser status` should say "no sessions". Tell the person the browser is
gone.
