# The live suite

Tests that run the pinned tools of `stack-deep-qa` for real, on one machine, against a demo app that the suite starts itself.
Every test starts with `harness.require_live`: without `DEEP_QA_LIVE=1`, or without a Docker engine that answers, it is
skipped. The unit suite and CI never set the variable, so they never start a container here. Two modules
(`test_harness_cleanup.py`, `test_record.py`) need no Docker and always run.

## Run it

```bash
export DEEP_QA_TOOLS_DIR=<a folder you can delete afterwards>      # every install and database goes here
DEEP_QA_LIVE=1 python3 -B -m unittest discover -s tests/live -v     # from the plugin folder
```

| Variable | Meaning |
|---|---|
| `DEEP_QA_LIVE=1` | runs the live tests. It is also the consent to pull the two demo images (see below) |
| `DEEP_QA_SLOW=1` | not a live-suite variable: it belongs to the unit suite (`python3 -B -m unittest discover -s tests`). The default unit run proves linear time at small sizes and keeps the flood tests just over their caps; with this variable the full-size timing proofs (the hook's real 256 KiB limit, 1 MiB readers) and the floods at the real caps run too. Set it for the full run before a release |
| `DEEP_QA_TOOLS_DIR` | where the pinned tools and their databases live; set it, so nothing lands in `~/.cache` |
| `DEEP_QA_LIVE_RECORD=1` | also rewrites the recorded fixtures under `tests/fixtures/<tool>/live/` from this run (through `record.py`); off by default |
| `TMPDIR` | where the temporary project folders are made (default: the system temporary folder) |

A test that needs a tool that is not installed skips and names it. Install the tools first, each with the human's yes
(`DEEP_QA_LIVE=1` is not a consent for these):

```bash
for tool in python-slim debian-slim squid zap yq schemathesis hurl trivy osv-scanner syft zizmor betterleaks trufflehog \
            opengrep cats nuclei nuclei-templates dalfox ast-grep web-node playwright-chromium mitmproxy2swagger; do
  python3 skills/deep-qa/scripts/provision.py install --tool "$tool" --yes
done
```

The Trivy and OSV-Scanner vulnerability databases are downloaded by the first static-scanner test, through
`static_scan.py update-db --yes`, the one step that uses the network from a container. All tools and databases together take
about 5 GB (Trivy's databases alone are about 3.4 GB), the package-manager caches included: they stay in `<tools dir>/.cache/`.

`test_live_zap.py` runs the pinned ZAP image: without a network it lists the add-ons and checks `-notel`; on the demo app in the run's sandbox it
runs a baseline plan and a short, time-capped active scan through `qa_guard.py run` and the forwarder (a few minutes), and counts the
requests that reach a tiny server per second to check the scope's pace. The ZAP image is about 1 GB and is pulled by
`provision.py install --tool zap --yes`, like the others.

`test_live_nuclei.py` runs the pinned Nuclei image on the pinned templates (`provision.py install --tool nuclei --yes` and `--tool nuclei-templates --yes`;
the image is about 930 MB, Chromium included, and the templates unpack to 87 MB): without a network it validates the `dast` templates; on the sandbox it
runs `-dast` over a URL list and over an OpenAPI spec through `qa_guard.py run` and the forwarder (seconds each), proves with the
header-logging server that a `--role` run delivers the token on every request and a run without a role sends none, and counts the requests
per second at a scope rate of 0.5 and of 2 (two runs of one minute each, ended by their budget).

`test_live_dalfox.py` runs the pinned dalfox image (`provision.py install --tool dalfox --yes`, about 43 MB) and the replay command
`dast_cmd.py`: without a network it checks `--version` and that `scan --help` names every flag the wrapper passes; on the sandbox
it confirms the demo `xss` service's `/raw` page (it writes the `q` parameter into the HTML as it came) and finds nothing on `/safe` (the
same text escaped), through `qa_guard.py run` at class `exploit` and the forwarder; it shows that a role's token reaches dalfox on
every request through the private config file and a replay without a role sends none; it counts the requests per second at a scope rate of 2
and of 1.5; it replays a recorded Nuclei candidate (the Juice Shop error-based SQL injection) and a recorded ZAP candidate on Juice Shop
with their one template and their one rule; and it replays an XSS candidate with ZAP at half a request a second, where dalfox cannot
keep the pace. The harness scope for it (`with_exploit`) is level L2 with the class `exploit`: the human's step, played by the harness.

`test_live_egress.py` runs the egress proxy: the pinned `squid` image, two tiny servers and a client from `python-slim`, all on
two networks it creates for its own run. No traffic leaves Docker. The servers and the client are created by hand (labelled and
capped) because `python-slim` may not join the egress networks through `docker_argv`.

`test_live_dynamic.py` runs the dynamic tools as a whole on Juice Shop in the run's sandbox: a ten-minute ZAP full scan with its container sampled
(peak CPU and memory, and the used space of its home memory folder), Nuclei `-dast`, a dalfox confirmation and a ZAP replay of a passive
rule and of a stored-XSS candidate, the role x operation x foreign-object matrix on two real Juice Shop users (reads, then writes with
the sandbox reset), Schemathesis with two peers on a description with and without an OpenAPI link, and the doctor on the real engine.

`test_live_network.py` runs the scanner network with the real tools on fake hosts that exist only inside Docker
(`fake_staging/compose.yml`: the pinned Juice Shop as `staging.example.test`, a reflecting page `xss.example.test` and a redirecting
`other.example.test`, on an internal network of their own, to which the harness connects the run's proxy): the proxy lets the listed host through and refuses an unlisted host, an IP literal,
another port and a redirect to either; a tool with its proxy switched off has no route; no scanner network reaches a port of this host (the
test opens its own listener on an ephemeral port); Schemathesis, Hurl, CATS, ZAP, Nuclei and dalfox each scan the fake staging host
through the proxy; and `sandbox.py down` leaves nothing with the run label. The proxy of a staging run is removed when its scan ends, so the
harness follows its access log while a wrapper runs (`harness.ProxyLog`).

## The leased Android run (plan 4, Task 14)

`test_live_android.py` is one class on one rented Elastic Metal machine (an emulator needs KVM, and never runs on this machine): `lease_harness.py` orders the machine, checks that it
is ours (`lease.ours()` with the colon tags and the list API's name filter), prepares it, and, from a cleanup registered **before** the order, deletes it and runs a sweep by tag that must
find nothing of this run. Two demo apps, pinned in `android_targets.json`: App A is Damn Vulnerable Bank (MIT; its release APK by sha256, its backend built from the pinned source with a
base image by digest and a database password made at run time, in the run's sandbox on this machine and reached from the device through `ssh -R` plus `adb reverse`), App B is the Expo
blank template generated at test time from the pinned npm packages (the build path only). `test_05b` is an investigation of the device that Maestro loses (a control, Maestro run on the leased machine itself, a settle step) whose answer is the recording `fixtures/maestro/live/loss-investigation.json` and `fixtures/android/live/loss-evidence-*.txt`, not a pass or a fail. `test_live_deadline.py` is the proof that the deadline fires: one unprepared lease with the
shortest deadline `lease.py` allows, left alone until its own timer deletes it and the API answers 404.

```bash
set -a; . <the workspace .env>; set +a                       # SCW_ACCESS_KEY, SCW_SECRET_KEY, SCW_DEFAULT_PROJECT_ID
export DEEP_QA_SSH_KEY=<a private key whose .pub is registered in the Scaleway project> DEEP_QA_TOOLS_DIR=<a folder you can delete afterwards>
DEEP_QA_LIVE=1 DEEP_QA_LIVE_LEASE=1 python3 -B -m unittest discover -s tests/live -p test_live_android.py -v    # from the plugin folder
DEEP_QA_LIVE=1 DEEP_QA_LIVE_LEASE=1 python3 -B -m unittest discover -s tests/live -p test_live_deadline.py -v   # about 35 minutes, its own process
```

Both skip by themselves unless `DEEP_QA_LIVE=1`, `DEEP_QA_LIVE_LEASE=1`, the three `SCW_*` names and `DEEP_QA_SSH_KEY` (with its `.pub`) are set and an offer that meets the minimums is
in stock. (`python3 -m unittest tests.live.test_live_android` does not work where another package named `tests` is installed: use `discover`.) The tools the class needs on this
machine are installed first, each with the human's yes: `provision.py install --tool android-sdk --packages platform-tools,build-tools-36.0.0 --yes`, then `temurin-jdk`, `node`,
`maestro`, `jadx`, `mobsfscan`, `yq`, `python-slim`, `debian-slim`, `mobsf`, `mitmproxy2swagger`. The machine's own tools are installed by `lease.py prepare`.

| Variable | Meaning |
|---|---|
| `DEEP_QA_LIVE_LEASE=1` | the consent to spend money on one machine (about EUR 0.26 per started hour; the budget of the run's scope is one reservation plus EUR 1) |
| `DEEP_QA_LIVE_TTL_MINUTES` | the machine's deletion deadline, default 180 (the owner's ceiling is about three hours) |
| `DEEP_QA_LIVE_ZONE` | one zone instead of the cheapest in stock |
| `DEEP_QA_LIVE_RECORD=1` | keep the recorded outputs under `fixtures/<tool>/live/` (through `record.rewrite`; a recording that still holds the machine's address or login is refused) |
| `DEEP_QA_LIVE_LOCAL_ONLY=1` | development only, and it promises that no container and no port is started on this machine: every live test that brings a sandbox up (and so its loopback publisher) skips, `test_live_android.py` and `test_live_ios.py` included, through `harness.require_ports`; only `test_live_remote.py` has a local-only run (below), which orders no machine and starts no sandbox |

Everything free is done before the order (so a failure there costs nothing), the machine lives only as long as the class, and `docker ps -a --filter label=deep-qa.run` must print nothing afterwards.
No host, address or login of the machine is ever written: the recordings go through `record.rewrite` and are refused when they still hold either.

## One remote session on a Docker host (plan 6, task 9)

`test_live_remote.py` runs RS1 to RS6 of the remote session on one rented Docker host and settles the checks that waited for a port since plan 5: create, `prepare --purpose docker-host`,
`remote.py push`, `exec`, `status` and `pull`; the plugin's own web fixture (Playwright against the demo shop of `fixtures/remote_project`), an API fixture (Hurl), the http MCP fixture
target (`mcp_cmd.py up`, `inventory`, the `auth-boundary` and `dns-rebinding` probes) and the Mini App page in a browser, all on the machine's loopback; then the report, the pull (the run comes back without the derived `node_modules` link; the live test fails if the pull skipped anything or the pulled run holds a link), the
delete and a sweep. The four target steps (web fixture, API fixture, http MCP target, Mini App) are independent: each runs after the sandbox is up whatever an earlier one did, the report and the pull run even when one failed, and the test fails at the end with every failure listed (the inventory check reads the tool names from the `tools.json` that `mcp_cmd.py inventory` writes, because the command itself prints only a summary, and a failed check prints the names it found, the exit code and the end of stderr). It checks this machine before and after: no socket of the test's process tree, no container labelled `deep-qa.*` that publishes a port, no Docker object of ours left
here or on the machine, and the doctor's `no_open_port` row `ok`. The exact command line is in the file's docstring; the price rule is its own:

```bash
DEEP_QA_LIVE=1 DEEP_QA_LIVE_LEASE=1 SCW_ACCESS_KEY=... SCW_SECRET_KEY=... SCW_DEFAULT_PROJECT_ID=... DEEP_QA_SSH_KEY=<a private key whose .pub is registered in the Scaleway project> \
  python3 -B -m unittest discover -s tests/live -p test_live_remote.py -v      # from the plugin folder; orders one machine
DEEP_QA_LIVE=1 DEEP_QA_LIVE_LOCAL_ONLY=1 python3 -B -m unittest discover -s tests/live -p test_live_remote.py -v    # free: every step that needs no machine, against a local shell
```

| Variable | Meaning |
|---|---|
| `DEEP_QA_LIVE_REMOTE_MINUTES` | the planned minutes and the lease's deletion deadline, 30 to 720, default 90 |
| `DEEP_QA_LIVE_REMOTE_CAP_EUR` | lowers the cap of EUR 2; a larger value is ignored. The test prints the hourly price, the planned minutes and the cap, and refuses to order when price x minutes, the first started hour or the lease's reserve (started hours) is over the cap |
| `DEEP_QA_LIVE_LOCAL_ONLY=1` | development: the cost gate on a stand-in offer, every command line of the run checked against the parser of its script, the project, scope and flows, and push, remote run, confirmation, status, report and pull through `remote_live.FakeRemote` (a local shell stands in for the machine; no ssh, no port); the run folder there holds the layout the web steps leave (`web/project` with its `node_modules` link), so a pull that cannot bring such a run back fails here, for free |

The delete, the final sweep and the check of this machine run whatever failed (the original error propagates; the after-check problems are printed beside it), SIGTERM and SIGHUP are turned into an interrupt for the run (a background kill still deletes), and the check of this machine covers this run's own objects only (the server is shared).

A session killed after create still ends deleted: the cleanup is registered before the order, the deadline timer is armed (checked, and its firing is `test_live_deadline.py`), and a new
process finds the machine by the run's tags with `lease.py sweep` and deletes it. The helpers have their own tests (`test_remote_live_helpers.py`, always run).

## The MCP, CLI and TUI fixtures (plan 5, task 19)

`test_live_mcp_cli.py` runs the plan 5 surfaces on seeded pairs (a clean and a buggy one), each its own image built from the plugin's pinned `python-slim` by `mcp_cli_live.build_image` and tagged `dq-live-<fixture>:<tag>`:

| Fixture | What it is | Seeded in the buggy one |
|---|---|---|
| `fixtures/mcp_clean`, `mcp_buggy` | a FastMCP 4.2.9 stdio server (wheels installed by hash) | a command injection, a path traversal, an SSRF fetch, a poisoned description assembled at start-up, a rug pull after two listings, `execute_sql`; `server_wire.py` lists an invalid input schema |
| `fixtures/cli_clean`, `cli_buggy` | a Python argparse command line with argcomplete 3.9.1 | a crash on an empty argument, a hang, a trace on stderr with exit 0, a flag in code that the help hides, an OSC 52 write on benign input |
| `fixtures/cli_go` | a Go 1.27.4 Cobra 1.10.2 program, base image `golang` pinned in `tools.lock.json`. **The image build reads three modules (Cobra, pflag, mousetrap) from the Go module proxy**, checked against `go.sum` and the checksum database; the program and the plugin's fuzz run then use the vendored copy with `--network none` | `greet ""` panics (fuzz, `crash`, `binary:` mode) |
| `fixtures/tui_clean`, `tui_buggy` | a Python curses menu, tmux 3.5a from the image | an OSC 52 write at start, a crash on the key `x`; `probe_queries.py` asks the terminal four questions |

Nothing publishes a port: a stdio server, a command line and a terminal program need none, and the Compose file of each fixture only holds the image (`sleep`), because the target runner starts the program itself in its own
hardened container (`--network none`). The plugin's publisher (`publish.py`) is never used. The tools these tests need are installed first, each with the human's yes: `node`, `inspector`, `conformance`, `mcp-proxy`,
`tui-test`, `bats`, `bats-support`, `bats-assert`, `hypothesis`, `golang` (the pinned image), `python-slim` and `debian-slim`. A test skips, naming the tool, when one is missing.

```bash
DEEP_QA_LIVE=1 DEEP_QA_LIVE_RECORD=1 python3 -B -m unittest discover -s tests/live -p test_live_mcp_cli.py -v    # about 20 minutes; the images are built on the first run
docker rmi dq-live-mcp-clean:fastmcp-4.2.9 dq-live-mcp-buggy:fastmcp-4.2.9 dq-live-cli-clean:argcomplete-3.9.1 dq-live-cli-buggy:argcomplete-3.9.1 \
           dq-live-cli-go:cobra-1.10.2 dq-live-tui-clean:tmux dq-live-tui-buggy:tmux                                  # when you are done: by tag, never a prune
```

With `DEEP_QA_LIVE_RECORD=1` the outputs that answer an UNVERIFIED item are written to `tests/fixtures/{mcp,cli,tui}/live/` through `record.py`. What stays pending, and why, is in `LEARNINGS.md` (the table of TOOLS5 section 16 items).

## The Telegram fixtures (plan 5, task 20)

`test_live_telegram.py` has two classes. **The offline class** runs under `DEEP_QA_LIVE=1` alone: the plugin's relay in `record` mode (a fake Bot API, no outbound traffic), two aiogram 3.34.0 bots as Compose services, layer 1
(the generated seam tests, in the bot's own image with `--network none`), layer 2 (the plugin's own `tg_http.py run`), the static rules on all four frameworks' fixtures, the Mini App projects, and a few facts about the pinned libraries
(`@tma.js/init-data-node`, Telethon) and Docker (a network alias, a single-file mount, Compose and an existing network). **The test-DC class** (`TestDc`) is parked: Telegram's test DCs stopped provisioning accounts for 99966 numbers in 2026 (gotd/td `dcs/test.go`, mctl-telegram #854 and #987, a TDLib issue of 2026-10-26), so every test skips with that reason
and the sources, after the credential check (`DEEP_QA_LIVE_TELEGRAM=1`, `TG_TEST_API_ID` and `TG_TEST_API_HASH` are named first when missing, and setting them changes nothing); it never signs in. The bodies stay, and `PARKED = False` in
`test_live_telegram.py` resumes them. A live check goes through a driver bound to `~~tg-user`, and `LEARNINGS.md` records the items as parked.

| Fixture | What it is | Seeded in the buggy one |
|---|---|---|
| `fixtures/tg_bot_clean`, `tg_bot_buggy` | an aiogram 3.34.0 bot (wheels installed by hash) with a webhook route, an initData endpoint and an order button, on port 8080 inside the project's internal network. It reads its Bot API root from `TG_API_ROOT`, which the relay's override sets | a webhook built with no secret token; aiogram's `safe_parse_webapp_init_data` (the hash only, no age); a hand-written check that compares with `!=` and never reads `auth_date`; a user field in an HTML reply; a button whose data is built from two values (78 bytes); a callback served by id for anyone |
| `fixtures/tg_static/{grammy,telegraf,ptb}_{clean,buggy}` | a few dozen lines each, only read by the rules (`tg_rules.py scan`), never built or started | the same kinds of flaw in each framework's own idiom (`tg_static/README.md` lists them) |
| `fixtures/tg_miniapp` | a plain page that loads `telegram-web-app.js` and sends initData in a header | nothing: the three launch modes are written against it, a browser run is pending |

**Nothing here opens a port on this machine.** No `-p`, no host network, no listener of the harness, no publisher (`publish.py`): the Compose files have no `ports`, and whatever has to talk to a bot (the harness's probes, the plugin's own
`tg_http.py`) runs in a labelled container on the run's internal network (`tg_live.Session.plugin_in_container`: the plugin read-only, the project read-write, the token and the webhook phrase by name). `test_fixtures_static.py` holds
the module to that. The bot's token and webhook secret are random demo values made at run time, written to a mode-0600 file of the temporary project, and the test greps the run folder for both after each session.

```bash
DEEP_QA_LIVE=1 DEEP_QA_LIVE_RECORD=1 python3 -B -m unittest discover -s tests/live -p 'test_live_telegram.py' -v     # from the plugin folder; about 90 s, the images are built on the first run
docker rmi dq-live-tg-bot-clean:aiogram-3.34.0 dq-live-tg-bot-buggy:aiogram-3.34.0                                       # when you are done: by tag, never a prune
```

Tools: `python-slim`, `debian-slim`, `ast-grep`, `tma-node` and `telethon` (`provision.py install --tool NAME --yes`, with the human's yes). A browser run of a Mini App needs `web-node` and `playwright-chromium` and a port, and is pending.
What stays pending, and why, is in `LEARNINGS.md` (the table of TG section 11 items).

## The demo target and its consent

`targets.json` pins OWASP Juice Shop (MIT) and Mailpit (MIT), each by digest with its tag, licence and source. They are not in
`tools.lock.json`. The harness pulls them from Docker Hub, by digest only, when they are missing from the engine
(`ensure_demo_images`): **`DEEP_QA_LIVE=1` is the consent for these two pulls.** No other image is ever pulled by the suite;
the lock's images are pulled only by `provision.py install --yes`.

## What a run starts, limits, what it leaves

- A temporary project folder per test, with a scope that names only the sandbox's own loopback address, confirmed by the
  harness (it plays the human), and one run. Secrets for the secret scanners are generated into the temporary copy of the demo
  repo and never stored.
- Containers: the demo Compose project (Juice Shop, Mailpit, a small redirector, and a small server that prints whether each request carried an `Authorization` header: its scheme and length, never its value) and the tool containers, each capped at 4 CPUs
  and 8 GB by `provision.docker_argv`. Scanners reach only the demo app. The Playwright browser and `playwright-cli` run on this
  machine and are pointed at the sandbox's loopback ports (and, for the negative probes, a loopback name).
- Everything created carries the label `deep-qa.run=<run id>`. The cleanup of each test runs `sandbox.py down`, removes the
  run's tool containers, then anything still labelled with the run (containers, networks, volumes), then the temporary
  folder, even when the test fails or the project could not be built.
- Check afterwards, all three must print nothing:

  ```bash
  docker ps -a --filter label=deep-qa.run
  docker network ls --filter label=deep-qa.run
  docker volume ls --filter label=deep-qa.run
  ```

- What stays: the pulled images (the lock's ten and the two demo images) and `DEEP_QA_TOOLS_DIR`. Remove the folder to remove
  every install and database; remove the images with `docker rmi <image>@<digest>` for the digests you pulled.

## Recorded fixtures

`record.py` turns a real tool output into a committed fixture: loopback addresses become `shop.example.test` with a placeholder
port, absolute paths, run ids, UUIDs, mailboxes, tokens, long base64 bodies, real people's names and tool-owned web addresses
become demo values. `test_record.py` fails when a committed live fixture is not already in that form. A recorded fixture still
has to pass both scrub checks (`scripts/scrub-check.sh`) before it is committed.
