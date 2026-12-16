# remote-browser-ops

A throwaway Chrome for an agent on a remote Linux server. A person signs in to it through a screen link that asks for an e-mail
one-time code first and a password second, then the agent (or a subagent) drives the signed-in browser over CDP and removes everything at the end.

Built for consoles that only a person can sign in to: a store console, a cloud console, a SaaS admin panel. The agent
runs on a server with no display, so Claude in Chrome (which needs the person's own Chrome) is not an option, and the
Playwright MCP servers do not start as root.

## Type

Operations (`-ops`), Level 1 - scripts, commands, a subagent and knowledge; no MCP server and no environment variables.

## How it works

```
person's browser ──https──> quick tunnel ──> [ browser container ]   screen (basic auth)  :3000
                                                   │  same network namespace
                                    [ tunnel ]  [ driver ]  ── CDP (loopback only) ──> Chrome
```

| Container | Image (pinned) | Role |
|---|---|---|
| browser | `lscr.io/linuxserver/chromium` | Chromium with a web screen; profile on tmpfs; debugging port on loopback |
| tunnel | `cloudflare/cloudflared` | quick tunnel to the screen only |
| driver | `node` + `playwright-core` | runs `drive.mjs` commands against the debugging port |

All three carry the label `rbo.session=<id>`; nothing is published with `-p`.

## Commands

| Command | Description |
|---|---|
| `/remote-browser-ops:start --allowed-mail ADDRESS [--name N] [--url U] [--lang L] [--tz Z] [--ttl H]` (or `--password-only`, or `--no-tunnel`) | Start a session, then hand the link to the person |
| `/remote-browser-ops:status [name]` | Containers, time left, the screen address, a lock check |
| `/remote-browser-ops:stop <name> \| --all-mine` | Remove the containers (by label) and the session directory; `--all-mine` is a cleanup that also ends other agents' sessions of the same user |

The script behind them: `scripts/rbrowser` (`start`, `link`, `drive`, `status`, `path`, `stop`). `rbrowser help` lists
the options.

## Skills and agent

| Name | What it is |
|---|---|
| `remote-browser` | The whole flow: start, hand over the link, wait for the sign-in, work, stop; the safety model |
| `browser-driving` | How to drive the page well: accessible names, aria snapshots of one region, verify every write |
| `examples` | Four walkthroughs with demo data |
| `browser-operator` (agent, `sonnet`) | Takes a session name and a task, drives only through `rbrowser drive`, reports what it did |

## Safety in short

- **Two locks on the screen link.** By default the tunnel itself asks for an e-mail address from `--allowed-mail` and then a
  one-time code sent there (Cloudflare Access, no account needed, an interactive browser); only then does the screen's
  own login with a random password appear. A link without `--allowed-mail` is refused unless `--password-only` is
  given on purpose; `start` fails closed when the public address does not show the gate.
- The password is random, lives in a 0600 file mounted read-only into the browser (image `FILE__PASSWORD`; not in `docker inspect`, not in the env file), and is shown only when asked
  (`rbrowser link <name> --password`).
- The debugging port is never published or tunnelled; the tunnel targets only the screen; `start` fails closed: the screen must prove its
  login on the loopback before the tunnel starts, and the public address must show the e-mail gate after (the screen's 401 there means the gate is missing), otherwise everything is removed.
- Teardown removes containers by the session label only; never by name, never `kill`, never `prune`.
- The profile is tmpfs: nothing of the sign-in survives `stop`. Sessions also expire (`--ttl`, default 4 hours,
  enforced the next time `rbrowser` runs).
- Images and `playwright-core` are pinned; no `seccomp=unconfined` by default.
- **The link plus the password give full control of a browser signed in as the person.** The e-mail gate means a stranger
  with the link also needs the person's mailbox. Share them only with that person; stop the session as soon as the work is done. Details: `skills/remote-browser/references/safety-model.md`.

## Prerequisites

`docker`, `curl` and `bash` 4.4 or newer on the host; outbound access to the image registries, the npm registry (the
driver installs `playwright-core` once per session) and the tunnel service. A session state directory is created under
`${XDG_STATE_HOME:-~/.local/state}/remote-browser-ops/` (override with `RBROWSER_STATE_DIR`).

## Settings (environment variables of the script)

| Variable | Default | Meaning |
|---|---|---|
| `RBROWSER_STATE_DIR` | `${XDG_STATE_HOME:-~/.local/state}/remote-browser-ops` | where sessions live (mode 0700) |
| `RBROWSER_MEMORY` | `4g` | memory cap of the browser container |
| `RBROWSER_TTL_HOURS` | `4` | default session lifetime, `0` for none |
| `RBROWSER_BROWSER_IMAGE`, `RBROWSER_TUNNEL_IMAGE`, `RBROWSER_DRIVER_IMAGE` | the pinned tags | an override must carry a version tag (`RBROWSER_ALLOW_UNPINNED=1` for a throwaway test) |

## Tests

`tests/plugins/remote-browser-ops/` in the repository: `rbrowser.test.sh` (Docker and curl stubbed; the safety
properties), `lib.test.mjs` (the driver's pure helpers). A real smoke run needs Docker.
