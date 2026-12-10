---
description: Start a throwaway Chrome on this server with a screen link (e-mail code gate, then a password) for a person to sign in, plus a driver for the agent
argument-hint: "--allowed-mail ADDRESS [--allowed-mail ...] [--name N] [--url SIGN-IN-ADDRESS] [--lang L] [--tz ZONE] [--ttl HOURS] | --password-only | --no-tunnel"
allowed-tools: ["Bash", "Read", "Skill"]
---

# Start a remote browser

Load the `remote-browser` skill first and follow its flow. Ask the person once for the e-mail address they can read
right now and pass it as `--allowed-mail`: without it (or an explicit `--password-only`, only when the person says they
want no e-mail gate) a screen link is refused. `--no-tunnel` needs neither. This command creates three throwaway containers (a Chromium
with a web screen, a quick tunnel to that screen, a node driver), all carrying one session label, nothing published
on the host, the profile on tmpfs. The first run pulls the pinned images.

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/rbrowser start $ARGUMENTS
```

Then, in this order:

1. Show the person the plain-words warning from the skill.
2. Run `${CLAUDE_PLUGIN_ROOT}/scripts/rbrowser link <name> --password` and give the person the screen address, the
   steps (their e-mail address, the code from the e-mail, then the screen login) and the password in one message, and
   nobody else.
3. Ask the person to write «signed in» when they see the account's first page, then check with
   `${CLAUDE_PLUGIN_ROOT}/scripts/rbrowser drive <name> tabs`.

The first start pulls three images and installs the driver, which can take several minutes: run the command with a Bash
timeout of about 10 minutes (600000 ms), or pull the pinned images first. If a start was cut off by a timeout, run
`${CLAUDE_PLUGIN_ROOT}/scripts/rbrowser status`, then `${CLAUDE_PLUGIN_ROOT}/scripts/rbrowser stop <name>`, and start again.

If the user gave no name, use the one the script printed. Without `--no-tunnel` the start fails closed: a screen that
answers without the e-mail gate (or, with `--password-only`, without a login) is torn down at once. With `--no-tunnel` there is no link and nobody can sign in.
End the work with `/remote-browser-ops:stop <name>`.
