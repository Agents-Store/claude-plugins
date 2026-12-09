# Safety model

## What a session is

Three containers on the host's default Docker network, all labelled `rbo.managed=1`, `rbo.session=<id>` and
`rbo.owner=<uid>`. They share one network namespace (`--network container:<browser>`), so the tunnel and the driver
reach the browser at `127.0.0.1` and no network of their own is created.

## Controls, and the test that holds each one

| Control | How | Tested in `tests/plugins/remote-browser-ops/rbrowser.test.sh` |
|---|---|---|
| Random password | 28 letters and digits from `/dev/urandom`, per session | length, character set, two sessions differ |
| Password never on a command line | written to `<session dir>/env` (mode 0600) and passed with `--env-file`; `link` hides it unless `--password` | the password is in no argument of any docker or curl call; `link` output |
| The debugging port is never published or tunnelled | no `-p`, `--publish`, `-P`; the tunnel targets only the screen address; Chrome binds the debugging port to loopback | no publish flags; the tunnel call never mentions the port |
| The screen refuses strangers, proven twice, fail closed | before any tunnel exists, `start` checks the screen on the loopback inside the browser's namespace (401 without the login, 200 with it, within 2 minutes); only then the tunnel starts, and the public address must answer 401 (within about 50 seconds). Any other result, including no answer, removes the tunnel and the whole session and exits non-zero; it never leaves a tunnel running with a warning. `status` repeats the public probe | a non-401 or non-200 local answer: no tunnel container is ever created; a public address stuck at 000, 404, 502 or 530 or answering 200: the session is removed |
| Teardown by label only | `docker ps -aq --filter label=rbo.session=<id>`, then `docker rm -f -v` on those ids; never by name, never `kill`, never `prune` | look-alike names, another session's container and an unrelated container survive |
| Session directory removal is guarded | `${dir:?}`, a path under the state root, a marker file; the session name is validated | bad names, a session without an id, a symlinked session |
| No profile on disk | `/config` is tmpfs; the only mount is the driver's work directory | the tmpfs flag; no `-v` for the browser |
| Pinned versions | image tags and `playwright-core` pinned, the driver installs from a lock file with `--ignore-scripts`; a `:latest` or untagged override is refused | tags, lock integrity, override refusal |
| No caller environment inside | containers get their environment from the env file only; `drive` forwards a short list of `RB_*` variables | the caller's secret appears nowhere |
| Hardened containers | `no-new-privileges` on all three; the driver and the tunnel drop all capabilities and run with a read-only root; memory and process caps on all three | flags of the run calls |
| Sudo and terminals off inside the browser | `DISABLE_SUDO`, `DISABLE_TERMINALS`, `DISABLE_OPEN_TOOLS`; sharing links off | the env file |
| Cleanup on failure and on a time limit | a failed `start` removes what it made; `--ttl` sessions are reaped when `rbrowser` next runs | start failures; expiry |

## `seccomp=unconfined`: not used

The image's own documentation lists `--security-opt seccomp=unconfined` as a last resort for old kernels or old
libseccomp, and calls it a disabled security layer. The previous version of this method used it. This plugin does
not: the pinned image starts and serves its screen and the debugging port with the default Docker profile on a
5.15 kernel with Docker 29. If a host really needs it, `rbrowser start --seccomp-unconfined` adds it to the
browser container only; say why in the session notes. Chrome's own `--no-sandbox` is not a replacement and is not
safer: the image already starts Chromium with it, which is one more reason to keep the container itself locked down.

## What remains your risk

- **The link and the password are a key.** Anyone holding both controls a browser that is signed in as the person,
  for as long as the session runs. The quick tunnel address is random but not secret by design; the password is the
  lock. Send them only to the person, stop the session when the work is done.
- **The password passes through the conversation** (the agent shows it to the person) and `docker inspect` shows it
  to anyone with Docker access on the host. The host's administrators are inside the trust boundary.
- **Egress.** The browser container can reach whatever a container on the default bridge can reach, including the
  host's bridge address. Do not run a session on a host where that matters without a firewall rule of your own.
- **`eval` and `run` are not filtered.** `drive` refuses to type into password, code, PIN and card fields, but a
  snippet can do anything the page can. The rules of the agent, and the person watching the screen, are the guard.
- **Tunnel service.** The quick tunnel runs through a third party's network and has no uptime guarantee (the
  vendor's documentation says so). Traffic to the screen is encrypted to the tunnel's edge; inside the
  host it is plain HTTP on loopback.
- **Terms of service.** A console may forbid automated use. The person who signs in remains responsible for what is
  done in their account.
