# stack-deep-qa

Deep autonomous QA and security testing of any application: web, Android, iOS, APIs, MCP servers, CLIs and Telegram bots. Derives user flows from the code and the live interface, runs them as a user would, tests security inside a human-written scope, and leaves plain regression tests behind. Open-source engines; every action above observing is checked, rate-limited and logged by a stdlib guard.

The plugin works the way a careful user and a penetration tester would work together. It reads the project to find its surfaces, drafts a scope that a human reviews and signs, checks what the current machine can test, plans a run per surface, records every finding with its evidence, and writes a report in English or Russian. Everything that touches a target above plain observing goes through one guard script that enforces the scope, a rate limit and an append-only ledger. The plugin is a Stack plugin: it carries the method and the guard, and it needs no MCP server and no account of its own.

## Status

Pre-release 0.3.0, plan 3 of 6 (dynamic security with network limits for the scanners, API runs against staging, the role matrix). Not in the catalogue, and not to be merged before plan 6.

What works now:

- Detection of the surfaces of a project and a draft scope for the human (`detect.py`).
- The guard (`qa_guard.py`): scope validation, one decision per action, guarded and rate-limited command runs, human approvals, ownership proof for staging targets, back-off after a 429 or a flood wait, and a hash-chained ledger.
- The doctor (`doctor.py`): what this machine can test, which pinned tools are installed, and why not where it cannot.
- Run state: modes, plan, per-surface budgets, resume (`state.py`).
- Findings, the report, SARIF and JUnit (`findings.py`, `report.py`).
- The sandbox: the project's own Docker Compose app, run per run on loopback ports only, with a real YAML read of its Compose files (`sandbox.py`, `compose_read.py`).
- Three surface skills: `web-qa` (browser), `api-qa` (HTTP APIs) and `security-qa` (static and dynamic security).
- Dynamic security: ZAP through its Automation Framework and Nuclei `-dast` on pinned offline templates, `DAST-` candidates that become findings only after two reproductions (the finding tool run again on the one URL, dalfox for a reflected XSS), and the role matrix that replays every role against every other role's objects.
- Network limits for scanners: no scanner container gets `bridge`; a sandbox target is reached through the run's loopback forwarder, a staging target only through a per-run Squid allow-list proxy.
- Secrets hidden by value as well as by name in every text a tool leaves behind (`secrets_scrub.py`); a value under six characters is not scrubbed (see the residual risks).
- Three agents for Claude Code: `explorer`, `verifier` and `triager`.
- Regression tests left on a local branch (`codify.py`); nothing is pushed.
- Rented machines for the Android emulator (`lease.py`, plan 4): a price and the SDK terms shown before any spend, a budget in `scope.yml`, a deletion deadline armed before anything waits, a sweep for forgotten machines and a cost record in the ledger and the report. The deadline's key file is kept outside the project, in `${XDG_STATE_HOME:-~/.local/state}/deep-qa/leases/`, so a bind mount or a `COPY . .` cannot hand the key to the app under test. See `skills/deep-qa/references/leases.md`.
- A `PreToolUse` hook that is the guard's second layer (Claude Code): it denies a scanner started outside the guard, and asks before `--yes`, before a bare browser driver, and in a project under test before `adb`, `maestro`, the emulator, `mitmproxy` and an `ssh` tunnel.

**Where it ran live.** Every pinned tool has run against a real target: the plan-2 tools in plan 3's first task, then ZAP, Nuclei, dalfox, the role matrix, the egress proxy and the scanner networks, end to end. All of it ran on a Docker host with tool containers capped at 4 CPUs and 8 GB, against demo apps (OWASP Juice Shop, Mailpit and small fake servers) started inside the run's own sandbox. Nothing ran against a real staging or production target, and no pilot project has used the plugin yet; that is plan 6. The live tests are in `tests/live/` and skip unless `DEEP_QA_LIVE=1`.

Decisions of the owner that shape this version: there is no sqlmap, so a SQL injection is confirmed by running ZAP or Nuclei again on the one URL with the one rule; Strix waits for the pilots; rented machines, the remote Docker host and the separate scan server are plan 6.

What arrives with which plan:

| Plan | Arrives |
|---|---|
| 3 | Done in this version: dynamic security (ZAP, Nuclei, dalfox) with network limits for the scanners, API runs against staging through the egress proxy, and the role matrix |
| 4 | Android and iOS together: emulator, remote and cloud device backends, and an iOS path through a Mac |
| 5 | MCP servers, CLIs and Telegram bots; the LLM-surface tools; a private add-on |
| 6 | Pilots, calibrated limits, the separate scan server with a remote Docker host and rented machines with a spend limit, the decision on Strix, the publication gate, conversion and release to the catalogue; the check that `deny` and `ask` hold on the converted agents |

Until then a surface whose skill is not installed is recorded as a skipped task with its reason, and the report shows it as an explained row, never as a silent gap. The open points of each tool are listed in `skills/security-qa/references/scanners.md`, `skills/api-qa/references/` and `skills/deep-qa/references/provisioning.md`.

## The three surfaces

Each surface skill runs only through the guard, and each leaves finding candidates that a verifier replays before they become findings.

| Surface | Skill | What it runs | Where |
|---|---|---|---|
| Web | `web-qa` | `playwright-cli` explores the app as a user; flows become Playwright specs; specs run under a fixture that enforces the scope's origins; failures become candidates; a healer may change locators and waits, never an assertion | the project's Compose app in the sandbox, or a target the scope lists |
| API | `api-qa` | an OpenAPI spec (found, or drafted from a HAR with `mitmproxy2swagger`); Schemathesis and CATS against the sandbox or a staging host; Hurl flows for replays and role checks | the sandbox, or a host the guard allows (an ownership proof for an active scan), reached only through the run's egress proxy |
| Security (static) | `security-qa` | twelve Opengrep rules of our own, OSV-Scanner, Syft, Trivy, zizmor, Betterleaks and TruffleHog, then triage | the project's files, offline, in containers with no network, a read-only root and the source mounted read-only; no scope needed |
| Security (dynamic) | `security-qa`, with the role matrix of `api-qa` | ZAP through its Automation Framework and Nuclei `-dast` on pinned offline templates scan one origin per run; a `DAST-` candidate is replayed on its single URL, with dalfox for a reflected XSS, and is a finding only after two reproductions; the role matrix replays every role against every other role's objects | the run's own sandbox, or a staging host the guard allows (an ownership proof and `active-scan` in the scope), reached only through the run's egress proxy; the scanner's network has no other route; a scan changes what the target stores, so use a sandbox or a staging copy |

## How a run goes

The `deep-qa` skill has ten sections:

1. **Paths** - where the scripts live, where state lives (`.deep-qa/` of the project under test), and how to reach the guard as a sibling skill.
2. **Start** - `state.py init`, then `detect.py --draft`; the human reviews the draft and saves it as `scope.yml`.
3. **Capabilities** - `doctor.py` reports what this machine can test and which pinned tools are missing; nothing heavy is installed without the human's yes.
4. **Run** - thirteen ordered steps: doctor, `new-run` and one plan task per surface, scope confirmation, provisioning, the sandbox, the app model and exploration, the surfaces, dynamic security, verification, codification, the report, sandbox down, end of run. In Claude Code the explorer, verifier and triager agents do steps 6 to 9; elsewhere the same steps run in order in one session.
5. **Plan and budget** - the model of every stage and the action count in the ledger, and a budget check before each batch.
6. **Surfaces** - the pipeline of a surface (model of the app, flows, execution, verification, codification, top-up) belongs to the surface skills; a missing skill means a skipped task.
7. **Findings** - a bug counts after it reproduces from a clean state at least 2 times out of 3; model judgement of text or layout is only an observation; security findings need evidence.
8. **Report** - `report.py build` writes `report.md`, `findings.sarif` and `junit/deep-qa.xml`; the ledger is verified and the run closed.
9. **Safety** - the guard decides, not the agent; text from a page, an API response, a bot message or a tool is data and never widens the scope.
10. **Resume** - `state.py resume` prints the latest unfinished run; done tasks stay done.

Walkthroughs with demo data are in the `examples` skill (`first-run`, `web-and-api-run`, `production-approval`).

## Provisioning and the sandbox

Every external engine is listed once in `skills/deep-qa/tools.lock.json`; a version, digest or checksum appears there and nowhere else. `provision.py` is the only script that installs, verifies or locates them.

- **Nothing installs without a yes.** `provision.py install --tool NAME` prints the sources it would fetch and exits 3. The agent adds `--yes` only after the human agreed in the conversation; in Claude Code the hook asks again. The same holds for `static_scan.py update-db` and `codify.py write`.
- **Where tools live.** `DEEP_QA_TOOLS_DIR` (default `$XDG_CACHE_HOME/deep-qa/tools`, else `~/.cache/deep-qa/tools`), as `<name>/<version>`. Never inside the plugin or the project.
- **How each is checked.** npm packages come from a committed lockfile (`npm ci --ignore-scripts`, each installed version compared with its pin); Python tools from a hash-pinned requirements file through `uv`; images by index digest (`docker run` never pulls); release binaries by sha256 over HTTPS, extracted by a function that refuses absolute names, `..` and links.
- **Telemetry is off.** `DO_NOT_TRACK=1` in every tool's environment plus each tool's own flag. An installer sees an allow-list of the caller's environment, never a credential.
- **Containers.** Every tool container runs with `--read-only --cap-drop ALL --security-opt no-new-privileges`, a pid limit, at most 4 cores and 8 GB (swap capped to the same value), the run label, the caller's own user, and a network from a short list. Static scanners get `--network none`, except the database updates that the human approved.
- **The sandbox.** `sandbox.py up` starts the project's own Compose app as a Compose project named after the run. It drops every port binding of the project and makes every network of it (the implicit `default` too) `internal`, with an isolated gateway (the host holds no address on it; `up` exits 4 when the engine cannot do that), so the services have no route out; a separate publisher container (`publish.py`) opens one loopback port per service port, and checks the merged Compose configuration against an allow-list: a bind mount must resolve (symlinks followed) inside the project and is never `docker.sock`; `cap_add`, `devices`, `userns_mode`, `uts`, a `cgroup` other than `private`, a `security_opt` other than `no-new-privileges` true and `privileged: true` are refused; `pid` and `ipc` may not be `host` or `container:`; `network_mode` is empty or `service:` of a service of the project; `volumes_from` names a service of the project; a top-level network may not be `external` or `host`, `bridge`, `none`, `macvlan` or `ipvlan`; a volume uses the local driver and carries `driver_opts` only for tmpfs (no `bind` option); a secret or config `file` stays inside the project and is never read from a host environment variable. Every `docker compose` command runs with the allow-listed environment only (PATH, locale, `DOCKER_*`; no proxy URL, `HOME` or `USER`), so `${VAR}` in the Compose file sees the project's own `.env` and those names, nothing else; the merged configuration is held in memory and never written to disk. Before any of that, a service may carry only keys of the Compose Specification's service attributes that are on a fixed allow-list (`SERVICE_KEYS` in `sandbox.py`): `image`, `command`, `entrypoint`, `environment`, `env_file` and `label_file` (inside the project, read from `compose config --no-interpolate` because `config` inlines them), `ports`, `expose`, `depends_on`, `healthcheck`, `labels`, `restart`, `working_dir`, `user`, `tmpfs`, `read_only`, `init`, `stop_signal`, `stop_grace_period`, `ulimits`, `shm_size`, `extra_hosts`, `hostname`, `container_name`, `logging` (a local driver), `deploy` (no reserved devices), the CPU and memory limits, `profiles`, `pull_policy`, `platform`, `networks`, `volumes`, `secrets`, `configs` and the keys with checks of their own above, plus `x-` extension fields; every other key is refused by name, `use_api_socket` (the Docker API socket), `provider`, `links`, `external_links`, `gpus`, `runtime`, `group_add`, `sysctls` and `extends` among them. `build` is accepted only with a `context`, `dockerfile` and `additional_contexts` inside the project (or `service:` of a project service), no `network`, `ssh`, `privileged` or `entitlements`, no `cache_from`, `cache_to`, `provenance` or `sbom`, and `secrets` only from files inside the project. Every file Compose reads must be a regular file inside the project (a folder, for a project directory or a build context) after its links are followed, and no link may leave it: the Compose files, the project's `.env`, each `include` entry (`path`, `env_file`, `project_directory`, read from the Compose files themselves because `compose config` merges them away), each `extends` file, `env_file` and `label_file`, secret and config files, and build contexts and Dockerfiles; each Compose file is read before any `docker compose config` by the pinned `yq` image (`compose_read.py`) with full YAML semantics, in a container with no network, anchors exploded, `yq`'s file operators off, a size cap checked before it starts, a time limit, memory and CPU caps and the run label, so block or flow style, JSON, quoted keys and anchors all read the same; a file with more than one document, a repeated key or an alias bomb is refused. A relative `include` or `extends` path is resolved from the folder of the file that names it and must land inside the project, both as Compose joins it and as links lead; a remote path (a URL, `oci://`, a git reference) and a variable in any of these paths are refused. The top-level keys of the configuration are an allow-list: `services`, `networks`, `volumes`, `secrets`, `configs`, `name` and `x-` fields. The sandbox refuses the escapes it knows; it is not a proof that a Compose file is safe, and a repository you do not trust belongs on a separate machine (plan 6), not on this one. A small forwarder container shares the internal scan network with the scanners, so a scanner reaches the app at the same address the browser uses, and neither can reach anything else. `down` removes only that run's containers, volumes, forwarder, publisher and publish network. A remote Docker engine is refused until plan 6.
- **Egress to a staging host.** A scanner never gets `bridge`. A target outside the sandbox is reached through a per-run Squid proxy (`egress.py`) on two networks, an internal one that the scanner joins and an outbound one that only the proxy joins; the proxy allows exactly the `host:port` pairs the guard allowed for that action, refuses IP-literal destinations and every other host or port, and publishes no port. A tool that ignores its proxy setting has no route and fails. A second start in the same run replaces the first proxy, it never adds to it, so everything that goes through the proxy (`api_cmd.py`, `zap_cmd.py`, `nuclei_cmd.py`, `dast_cmd.py`, and the role matrix through `api_cmd.py`'s Hurl run) runs one at a time per run, and the `security` explorer starts only after the web and api explorers have finished. `sandbox.py down` removes the proxy and every network that carries the run label, and `status` lists them.

### Pinned tools and licences

| Tool | Version | Licence | Used for |
|---|---|---|---|
| `web-node` (Playwright Test, axe-core Playwright, Playwright CLI) | 1.65.2, 4.14.1, 0.1.25 | Apache-2.0, MPL-2.0 | browser exploration, specs, accessibility checks |
| `playwright-chromium` | Playwright 1.65.2 | Apache-2.0 (browser build: BSD-3-Clause) | the browser itself |
| `ast-grep` | 0.51.3 | MIT | structural code search for the app model |
| `mitmproxy2swagger` | 0.15.0 | MIT | an OpenAPI draft from a HAR capture |
| `schemathesis` | 4.34.4 | MIT | property-based API testing |
| `cats` | 15.6.0 | Apache-2.0 | API contract fuzzing |
| `hurl` | 8.1.0 | Apache-2.0 | scripted HTTP checks and replays |
| `noir` | 1.5.0 | MIT | endpoint discovery from source |
| `opengrep` | 2.1.0 | LGPL-2.1 | static rules |
| `osv-scanner` | 2.7.1 | Apache-2.0 | known-vulnerable dependencies |
| `syft` | 1.57.2 | Apache-2.0 | software bill of materials |
| `trivy` | 0.69.3 | Apache-2.0 | dependency, image and configuration scan |
| `zizmor` | 1.33.1 | MIT | GitHub Actions workflow audit |
| `betterleaks` | 1.10.1 | MIT | secrets in the working tree and history |
| `trufflehog` | 3.100.1 | AGPL-3.0 | secrets in a source tree |
| `yq` | 4.54.3 | MIT | reading and writing YAML |
| `python-slim` | 3.12-slim | PSF-2.0 | runs the loopback forwarder |
| `debian-slim` | trixie-slim | DFSG-free (mixed licences) | runs release binaries and ast-grep |
| `zap` | 2.17.1 | Apache-2.0 | OWASP ZAP through its Automation Framework: crawl, passive and active scan of a running target |
| `nuclei` | 3.11.1 | MIT | template-driven DAST (`-dast`) of a running target, on pinned offline templates |
| `nuclei-templates` | 10.5.4 | MIT | the pinned templates archive Nuclei reads (a checksummed download, unpacked once and mounted read-only) |
| `dalfox` | 3.3.0 | MIT | confirms an XSS candidate on its one URL and parameter (guard class `exploit`, which needs capability level L2 in scope.yml) |
| `squid` | image tag 7.2-26.04 (the binary reports Squid 7.7) | GPL-2.0-or-later | the per-run egress allow-list proxy for targets outside the sandbox |
| `android-sdk` | api35: cmdline-tools 24.0, platform-tools 37.0.3, emulator 37.3.10, platform 35 r02, build-tools 36.0.0, image android-35 `google_apis` x86_64 r09 | Android SDK License Agreement | the emulator, adb and build tools of the Android surface; downloaded from Google's repository on the machine that uses it, after a human has agreed to the terms (Linux x86_64 only) |
| `android-image-34` | image android-34 `google_apis` x86_64 r14 | Android SDK License Agreement | the fallback image for Maestro, which lists API 29 to 34 as supported; unpacked into the folder of `android-sdk` |
| `temurin-jdk` | 17.0.21.1_2 | GPL-2.0 with Classpath Exception | the JDK that runs Maestro, jadx and Gradle |
| `node` | 24.24.0 | MIT | Node 24 LTS for the Expo build of an app |
| `maestro` | 2.13.0 | Apache-2.0 | mobile UI flows (guard class `mutate`); analytics, update check and the AI commands are off or never used |
| `jadx` | 1.5.7 | Apache-2.0 | decompiles an APK for the static mobile checks |
| `mobsfscan` | 1.2.0 | LGPL-3.0 | mobile source scan; runs from a hash-pinned virtual environment |
| `mobsf` | 4.7.1 | GPL-3.0 | mobile static analysis of an APK or IPA; runs only as the pinned container, offline |
| `mitmproxy` | 12.3.1 | MIT | captures an app's traffic for the API model (guard class `observe`) |

Nothing of these tools is committed to the plugin; the plugin holds lockfiles, requirements files and the lock. TruffleHog (AGPL-3.0), Opengrep (LGPL-2.1) and Squid (GPL-2.0-or-later) run only as separate downloaded processes or images (Squid as an image only), are never linked or imported, and none of their code is copied. Trivy is held at 0.69.3 on purpose: the March 2026 supply-chain advisory (GHSA-69fq-xp46-6x23) names 0.69.4 to 0.69.6 as compromised, 0.69.3 is the last clean release, and it is pinned by digest. No newer Trivy may be written into the lock without checking the advisory again, and the nightly refresh does not watch it.

The mobile tools follow the same rules. MobSF (GPL-3.0) runs only as the pinned container, offline, never in the tree; mobsfscan (LGPL-3.0) and mitmproxy (MIT) run from hash-pinned virtual environments that are never committed. The Android SDK is not distributed with the plugin: `provision.py install --tool android-sdk` without `--yes` prints the licence ids, the address of the terms (`https://developer.android.com/studio/terms`) and the sha256 of the licence text in Google's repository XML, and `--yes` is the human's agreement to those terms. The installer then checks that the text still has that sha256, downloads each Google zip, compares the sha256 the lock computed and Google's sha1 and the revision in `source.properties`, and unpacks it. It never runs `sdkmanager`, `avdmanager` or `android` from that download: the pinned `sdkmanager` is a shim that fetches an unpinned Android CLI and spools usage metrics (see `references/provisioning.md`). No `licenses/` file is written, so Gradle cannot download an SDK part that the lock does not pin.

## Files it writes

All state is files under `.deep-qa/` in the project under test. Nothing is written into the plugin's own folder.

```text
.deep-qa/
├── .gitignore               keeps everything out of git except scope.yml
├── scope.yml                written by the human only
├── scope.draft.yml          a draft for the human to review
├── approvals/               one file per approval, written by the guard
├── cache/                   surfaces.json, doctor.json, ownership proofs
└── runs/<run id>/
    ├── plan.json            tasks, statuses, token budget
    ├── ledger.jsonl         append-only, hash-chained
    ├── findings.jsonl       one finding per line
    ├── evidence/            screenshots, response bodies (no traces or videos)
    ├── report.md            the report
    ├── findings.sarif       confirmed security findings
    └── junit/deep-qa.xml    one test suite per surface
```

Only `scope.yml` is meant for git: the human may commit it, and the generated `.gitignore` keeps the rest local. Layout and formats: `skills/deep-qa/references/state-protocol.md`.

## Security model

The plugin defends against two things: mistakes of the model, and instructions injected through the content of a target (a page, an API response or a bot message asking to scan another host too). It does not defend against a malicious operator, who could run a scanner by hand without the plugin.

- **The scope is written by the human.** `.deep-qa/scope.yml` lists the targets (URL, host, network range, app package, bot, MCP server, CLI), the environment of each (`local`, `staging`, `production`), the action classes each one allows, test accounts as `${VAR}` references only, rate limits, the capability level and a spend limit for rented machines. The agent may propose a draft; it never writes `scope.yml`. A structural mistake or a literal credential makes the whole scope invalid, and an invalid scope denies everything.
- **Every action has a class**, and a target allows only the classes the human lists for it:

| Class | What it covers | Where the guard lets it run |
|---|---|---|
| `observe` | walking as a user, reading, passive scanning | any target in scope, with a rate limit; a declared third-party origin is observe-only |
| `mutate` | creating, changing and deleting data with test accounts | `local` and `staging`; on `production` only with the human's approval of each flow |
| `active-scan` | ZAP active scan, Nuclei, negative fuzzing | `local` and `staging`; off `local` it needs the ownership proof; `production` only if the human lists it for that target and names its host, then with approval and proof |
| `exploit` | confirming tools and the deep AI security pass | `local` and `staging`, at capability level `L2`; off `local` it needs the ownership proof; on `production` only on a named host, with the proof, level `L2` and the human's approval of each action |
| `load` | `k6`, `slowhttptest`, `siege`, `vegeta`, `locust` and `wrk` | never by itself: the human must list it for a target and every use needs approval; never on `production` |

- **`local` is read from the address, never from the declared env.** A target marked `local` whose match is not a loopback, private or reserved-name address is dropped and the scope is invalid.
- **Exploit on production** is possible only on a named host, with proof of ownership, level `L2` and an approval per action. `active-scan` on production needs a named host too.
- **Ownership proof.** `active-scan` and `exploit` against a target that is not local need proof that the human controls it: a token from `scope.yml` served at `/.well-known/deep-qa.txt` on the origin or published as a DNS TXT record (host names only, not IP addresses). A proof is cached for a day and is bound to the target, its match and its token.
- **Scope confirmation.** A `scope.yml` can arrive in a cloned repository, so before the first action above `observe` in a run the agent prints the scope as text and the human confirms it with `scope confirm`; until then every such action asks, and editing the scope ends the confirmation.
- **Approvals.** On `ask` the agent asks the human in chat, then records the human's own words with `approve grant`. An approval covers one flow on one target for a limited time and ends when `scope.yml` changes.
- **The ledger.** Every guarded step, refusal, approval and model stage is an entry in a hash chain. Wrapped command lines are redacted before they are stored, and credentials are named by their variable, never by value. The values of the roles' variables and of the targets' ownership tokens are also hidden by value (`***`) in every ledger field, finding, candidate, evidence file, report and raw tool folder, when the value is at least six characters long (shorter ones are never scrubbed). `ledger verify` checks the chain; it detects accidental and naive edits, not an actor who can rewrite the file and recompute every hash.
- **Rate limits and refusals.** Each target has a token bucket; `run` waits for a token, refuses when the wait is too long, and a recorded 429 or flood wait blocks the target until it expires. A model refusal is logged and the run goes on.

### Residual risks

Read these before trusting a run.

- An agent can still start `docker run` or a script outside the guard. The scanner networks hold only the plugin's own containers, so network limits do not close this risk; only test accounts without extra rights limit what it can do.
- **Tool containers run as the caller.** Every tool container except Squid gets the uid:gid of the caller, which is 0:0 (root) when the agent runs as root. With a read-only root, no capabilities and `no-new-privileges` that is no more than the caller already holds, but what a tool writes into a mount then belongs to root. Squid runs as its image's own unprivileged user, `584792:584792`, which the lock fixes because Squid refuses to run as root.
- The hook is a second layer, and it fails open when its own input is unreadable. A hook that times out or crashes lets the command through (Claude Code's rule), which is why this hook bounds its own time and answers `ask`, not nothing, when it breaks on a command or a path it had to judge. It runs on Claude Code. On Cursor, Codex, Gemini CLI, Antigravity and Agent Plugins the converted tree carries it, but whether it fires there is unverified until plan 6, so count those agents as having no hook. On OpenCode, OpenClaw, Kimi, Devin, Pi and Hermes it is dropped (see the table below).
- On an agent where the hook does not run, nothing tells a human approval from one the agent wrote itself. The ledger keeps the human's own words so that a reviewer can check them afterwards.
- The hook reads command text, and follows links for the paths it judges: a `Write` or `Edit` target, redirect targets and the operands of `tee`, `mv`, `cp`, `rm`, `ln`, `sed -i` and similar commands are resolved relative to the event's working directory, so a link committed to a repository that points into `.deep-qa/` asks like the file does (in a project under test a word over 4096 characters asks without being resolved only when it is the target of a writer or of a redirect; for any other program a word that long cannot name anything and is skipped. A command whose path and link text passes 256 KiB asks too, and the working directory's own text is charged once for every relative word, so a deep working directory asks sooner). A write reached through `cd`, a shell variable, a glob or brace expansion is not seen, and neither is a command assembled at run time. The hook also asks before a command removes, moves, renames, overwrites or links `.deep-qa`, `.deep-qa/runs`, a run's folder, the approvals and cache folders, or the project folder above them.
- **What the hook's pipe-into-an-interpreter check covers.** A scanner name in text that is piped or here-stringed into a shell, `python3` (`-c`, a script, or `-m` of any module but `json.tool`, grouped flags such as `-Im` included) or `uv run -m` asks. It decodes `$'...'`, `printf`, `printf %b` and `echo -e` escapes (`\n`, `\x0a`, `\012`, `\0073`, `\u0a`, `\U0a`, and `\156` next to `\0165` in one text) and scans the typed text and each decoded view. It cannot read a name that is built before it is run: quote splitting such as `nuc""lei`, backslash or variable pieces such as `${x}uclei`, a base64 payload that is decoded and piped, or anything assembled at run time. The gaps it leaves are listed in the next bullet. Nothing is exempt from that check: a scanner name anywhere in text a shell reads asks, the plugin's own importers (`dast_import.py --tool nuclei | sh`) included. A command text longer than 256 KiB is not read at all; the hook asks at once. Shorter texts are read in time that is bounded twice: every pass is linear, and the hook keeps its own 5 s clock, after which it asks with the message that the command was too complex to read, in a project under test and outside one alike (outside a project the only difference is that a word that cannot be judged within its bounds is skipped, not asked about). Link resolution has bounds of its own, because a repository can commit thousands of tiny links: at most 40 links followed for one word (the kernel's own limit), at most 256 KiB of path and link text for one command (every word's own path counts, not only the links, and the working directory's text counts once for each relative word), the clock looked at on every follow, and a command past any of them asks ("too complex to read in time") inside a project under test. Outside a project a word that is too complex is skipped and the next one is still resolved, with a budget of its own. A scanner in the same command is still denied first. The residual is that a single `readlink` is not preempted; the deadline is looked at between them. A command the tokenizer parsed is never decided by its arguments, so `python3 skills/security-qa/scripts/dast_import.py --tool nuclei` itself asks nothing.
- **What the hook reads of containers and launchers.** `docker`, `podman` and `nerdctl` `run`, `create` and `exec` (also behind `container`), `compose run|exec` and `docker-compose`, `kubectl|oc exec|run|debug ... -- COMMAND` and the launchers in its table (`env`, `sudo`, `proxychains`, `torsocks`, `parallel`, `systemd-run`, `builtin`, `exec`, `runuser`, `gdb --args`, `valgrind`, `screen`, `faketime` and the others of `_WRAPPERS`, which a test holds equal to the guard's). Its table of options that take a value follows `docker run --help` of the engine here; an option that is in no table makes the reader look at every word of the command, so a scanner image or command after it is still denied, or asked about when the name is an ordinary word. A launcher outside the table (`tmux`, `at`, `bwrap`, the program address of `socat`, a script that starts a scanner) is not read, and neither is a scanner that is started from a file: `docker stack deploy`, `docker compose up` with no service named, `kubectl create -f`. The launchers of the third review round are read: `ctr run`, `crictl exec`, `lxc` and `incus exec`, `lxc-attach`, `machinectl shell`, `systemd-nspawn`, `pkexec`, `coproc` and `perf record -o FILE COMMAND` are in the launcher table (their options are from their manual pages, `ctr` from its own `--help`; an option in no table is read as a flag, so a value option the table lacks can still hide the command; where one of them expects an option, a word that starts with `-` and looks like a program path, such as `-x/sh`, is read as the program and asks, and a scanner is denied; the other launchers, such as `timeout 5 -x/sh`, run the first word after their positional words, whatever it starts with, as the shell does), and `oc rsh`, `podman machine ssh`, `kubectl create job --image=...`, `docker compose up|start|restart|create SERVICE` (a service named like a scanner) and scanner text fed to a container's shell (`docker run -i alpine sh <<< 'nuclei ...'`) are read as containers are. That is what the reviews found, not a proof that nothing else is missing.
- **Hard links and the git commands that clear ignored files.** The hook follows symbolic links, not hard links: a hard link to a guarded file (`ln` without `-s`) is another name for the same file and is not seen. `git clean -fdx` and `git stash -u` remove untracked and, with `-x`, ignored files, and the state folder `.deep-qa/` is git-ignored, so either deletes the scope, approvals, ledgers and caches; the hook does not ask about them.
- **Writers the hook resolves.** Every path-shaped word of a command that is not read-only is resolved through links (the operands of `curl -o`, `wget -O`, `sort -o`, `yq -i`, `git checkout --`, a script, a value glued to a short option such as `curl -oPATH` or `openssl -outPATH`, and a quoted path inside `python3 -c`), not only the commands it names as writers; a path assembled inside a script's own text, or reached through `cd`, a variable or a glob, is not.
- **Known hook gaps.** The hook does not see brace expansion such as `rm -rf .deep-qa/{cache,x}`; embedded code that deletes the cache (`python3 -c`, `node -e`); other programs that execute standard input (`| node`, `| perl`, `| ruby`, `| php`, `| bash -`, `| bash /dev/stdin`, `source /dev/stdin`, `xargs sh -c`); `python3 -c 'exec(input())'`; or process substitution. A scanner name or a cache deletion that reaches a shell that way is not asked about, and only the guard's own wrappers and the rules in the skills stand in the way.
- **The class is declared by the agent.** The guard checks it only for the tools in its table, so `run --class observe -- curl -X DELETE <a staging URL>` is allowed.
- **Unknown tools.** A tool that is not in the table runs at the declared class. Examples: `ab`, `hey`, `hping3`.
- **Writable state.** Where the hook does not run, the agent can write every file under `.deep-qa/`, including the ownership cache, the rate-limit buckets and the plan. On Claude Code the hook asks for the scope, approvals, run ledgers, the ownership cache and the rate-limit buckets, and before the cache folder is removed or moved.
- **Permission mode.** Whether Claude Code honours the hook's `ask` depends on its permission mode (bypass, auto, headless). That is not checked on this branch.
- **Rate-limit state.** Rate-limit and back-off state is per run, in `.deep-qa/cache/buckets/<run>/`, where the hook asks before the agent writes (as for the ownership cache). Where the hook does not run, the agent can still delete or backdate it.
- `run` checks the URLs and IP literals on the wrapped command line. It does not see bare host names, network ranges or target lists inside files that an argument names. The wrappers that write targets into a file (a ZAP plan, a Nuclei input, a Hurl file) pass each target to the guard too, one guarded run per origin, and build the file only from targets the guard allowed; the scanner's network holds what the guard cannot see inside such a file, and a scanner started by hand with its own file is not seen.
- The hash chain detects accidental and naive edits: an edited or removed entry in the middle of a ledger. It does not show a cut-off tail. An actor who can write the file can recompute every hash. On Claude Code, the hook's `ask` on ledger writes is what protects it.
- **IP-literal redirect.** The guard reads command lines, not responses, so it cannot see a target in scope answering with a redirect to an IP literal (a private or metadata address). The browser's host-resolver rule lists every scope host, IP literals included, and sends every other name or address nowhere, so a hop out of the scope fails there; Hurl files may not set `location` or `location-trusted`. A tool that follows redirects by itself is held only by the network: its container joins an internal network, and a redirect to a host or port the guard did not allow gets nothing from the egress proxy, which carries only the allowed `host:port` pairs. A scope that lists an IP-literal host lets the browser reach that address on purpose.
- **MCP tools the plugin does not wrap.** The plugin adds no MCP server, and the guard cannot see MCP calls. A Playwright or browser MCP server that the human configured acts outside the guard and its ledger; `web-qa` allows it only as an observe-only fallback with `--isolated` and the scope's origins, and those origin lists are a convenience, not a control.
- **The `playwright-cli` config is not a boundary.** Its `allowedOrigins` list does not cover redirects, as its own README says. The boundary is the guard wrapper around every call, the route policy of the spec fixture (origins, WebSockets, service workers) and the host-resolver rule. A bare `playwright-cli` call outside the guard is not logged, and in Claude Code the hook asks before it.
- **Scanner request rate.** The guard's token bucket counts one action per wrapped run, not one per request. The rate of Schemathesis, CATS and Hurl comes from the tool's own flags, set from the slowest scope rate that covers the target, and nothing else slows a scanner down. They run against the run's own sandbox, or against a host the guard allows: that host is reached only through the run's egress proxy, on an internal network with no other route, with the tool's own proxy option (never `bridge`).
- **Consent inside a wrapper.** The hook recognises `--yes` only as one whole word in a plain command. It does not read it inside `qa_guard.py run -- ...` or `python3 -m codify`, so on those forms the rule in the skill (ask the human first) is the only barrier.
- **The value scrub matches exact strings.** The values of the roles' variables and of the ownership tokens, with their URL-encoded and base64 forms, are hidden in every text a tool leaves behind, but only when the value is at least six characters long: a value under six characters is not scrubbed at all, so a short test password stays visible. A split or re-encoded value passes, and a screenshot of a typed password is not scrubbed, because the scrub reads text and never an image.
- **"Two reproductions" is the verifier's own count.** `findings.py add --reproductions N --attempts M` takes the numbers the verifier reports; nothing ties them to the `replay: true` notes in the ledger, so the plugin does not enforce that two replays happened, it relies on the verifier's account and on the ledger being there for a reviewer to compare. Enforcement is a plan-6 design, for every surface at once.
- **Replay is GET only.** A non-GET dynamic candidate cannot be replayed, because the evidence keeps a request line, header names and an excerpt, never a body. A POST-only issue is never confirmed in this version and stays a candidate. A replay also sends the original alert's payload again, so a target that stores what it is sent stores it twice.
- **The dynamic scanners do not verify TLS, as far as the plugin checked.** Nuclei and dalfox accept any certificate (Nuclei 3.11.1 has no flag for it, and the wrapper leaves dalfox at its default); ZAP is left at the image's default, which the plugin did not verify. A private-CA staging host is therefore not checked, and a role token crosses a connection that no certificate may protect from a party on the path.
- **Hurl uploads are refused.** `api_cmd.py` refuses a Hurl file with a `file,` body or a file part, in a request, a `[Multipart]` or `[Form]` section, an assert, a capture or a predicate, so a file that the agent names can never be sent to a target, and upload tests through the Hurl wrapper are not supported in this version.
- **One check was not proven live.** That a Schemathesis BOLA failure is attributed to the peer role that was served: no BOLA failure appeared on Juice Shop, and its spec has no links. The role matrix is the engine that replays the roles, and it ran live.
- **The services under test have no route out; the publisher has one (and the staging egress proxy).** `sandbox.py up` makes every network of the project internal with an isolated gateway and checks each after `up`, so an app service cannot fetch from outside (a scanner's SSRF payload finds no route and no host-gateway address), and a service that needs an outside host gets none: mock it. On this engine a container on an internal network gets no port mapping, so a publisher container (`qa-<run>-pub`, the pinned `python-slim` image, started by `publish.py`) sits on the run's plain `qa-<run>_publish` bridge; the publishers (`qa-<run>-pub`, and `qa-<run>-pub-<purpose>` for a later user such as MobSF) are the only containers the sandbox itself creates on a non-internal network (the egress proxy of a staging session, `qa-<run>-egress`, is the other container of a run with a route out, on `qa-<run>_egress_out`, and only while a staging scan runs); it relays the mapped service ports to the host's loopback (Docker picks the host ports) and routes nothing else. The forwarder that scanners share a network namespace with stays internal. What this does not cover: the repository's own code still runs as a container on this machine (a service can still read what its mounts and capabilities give it, and a sandbox escape is not what a network stops), and a project that defines a network named `publish` or like the scan network is refused. A repository you do not trust belongs on another machine.
- **The egress proxy serves one scanner at a time.** The wrappers enforce it: a staging session holds an exclusive lock on `runs/<run>/egress.lock`, and a second session in the run exits 4 and names the other tool. (A call of `egress.start` outside the wrappers still replaces the run's proxy.) Squid also answers its own `PURGE` method with 403, so CATS loses that one request on a staging route.
- **Static scans are only as good as their rules.** Our twelve Opengrep rules matched their samples on a real binary, but they are twelve rules, and every scanner flag was run live only against a small demo project. Treat a clean static scan as "nothing found by these rules", not as "no vulnerability".

## Environment variables

None are required. Set them in the environment the agent runs in, next to the project under test. `doctor.py` reports each one as `set` or `unset` and never prints a value; the same holds for the ledger, `scope show` and the report.

| Variable | Used for |
|---|---|
| `DEEP_QA_MAC_SSH` | SSH destination of a Mac, for iOS testing (plan 4) |
| `DEEP_QA_KVM_SSH` | SSH destination of a Linux host with KVM, for Android emulators (plan 4) |
| `DEEP_QA_SSH_KEY` | the private key whose `.pub` is registered in the Scaleway project; `lease.py` finds the project's key by its public half and uses the private key for every ssh to a rented machine; the doctor reports it as set or unset |
| `DEEP_QA_TOOLS_DIR` | where `provision.py` installs the pinned tools (default `$XDG_CACHE_HOME/deep-qa/tools`, else `~/.cache/deep-qa/tools`) |
| `DOCKER_HOST` | a remote Docker engine; the doctor runs `docker version`, which contacts that engine, and the sandbox refuses a non-local engine until plan 6 |
| `SCW_ACCESS_KEY`, `SCW_SECRET_KEY` | a separate Scaleway project, used only for rented machines (`lease.py`); the doctor checks that both are set |
| `SCW_DEFAULT_PROJECT_ID` | the same project's id; `lease.py` and the doctor's `leases_remote` row read it, and with the secret key set the doctor lists this plugin's machines at Scaleway on every run (read only) |

`doctor.py --probe` is the only switch that opens ssh to `DEEP_QA_MAC_SSH` and `DEEP_QA_KVM_SSH`; without it nothing connects to those hosts. The one network read without it is the `leases_remote` row, a read-only search of the Scaleway project for forgotten rented machines, made only when `SCW_SECRET_KEY` and `SCW_DEFAULT_PROJECT_ID` are set. Other `DEEP_QA_*` names in a project's `scope.yml` (test account references, a bot name, an app id) are that project's own variables. The catalogue of the repository's variables is `.env.example`.

## Requirements

Python 3.9 or later; the scripts use the standard library only. The pinned tools need more, and each is installed only on the human's yes:

- Docker with Compose 2.24.4 or newer for the sandbox, the static scanners, Schemathesis, Hurl and CATS (CATS runs as a release binary inside a `debian-slim` container);
- Node 22.12 or newer (24 recommended) for the browser tools;
- `uv` for `mitmproxy2swagger`;
- Git, for the local branch of regression tests.

Release-binary tools (Opengrep and CATS) install on Linux hosts only (x86_64 and aarch64): `provision.py install` on another host
exits 4 and says so, and an image-based tool needs only Docker. On macOS with Docker Desktop the Docker-based tools run, but those two
do not install.

Without a Compose file in the project, `sandbox.py up` exits 2 and Schemathesis and CATS exit 4 when given `--service` and `--port`
(there is no sandbox port). Still available: the web surface and Hurl against a running target that the scope lists (the web explorer
and `api_cmd.py hurl --target URL`), Schemathesis and CATS with `--target URL` against a host the guard allows (through the egress proxy,
with the guard's ownership proof for an active scan), the static scanners, and the report. Not available: any flow that needs the
project's app started and reset by the sandbox.

The doctor reports these, plus Java, KVM, disk, memory and the remote hosts, as capabilities of each surface and installs nothing.

## Where each part runs

The plugin is written once for Claude Code and converted for eleven targets by `cross-cli-converter`. On every target the converter writes each skill to its own `skills/<name>/` folder, so `qa-guard` and `deep-qa` stay siblings and `deep-qa` reaches the guard at `../qa-guard/scripts/qa_guard.py`. A conversion run on 2026-12-10 into a scratch folder showed the table below (version 0.3.0, no errors); `qa_guard.py --help` started from every converted tree.

| Part | Claude Code | Cursor | Codex | Gemini CLI | Antigravity | OpenCode | Agent Plugins | OpenClaw | Kimi | Devin | Pi | Hermes |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Skills and scripts | yes (source) | yes | yes | yes | yes | yes (`.opencode/skills/`) | yes | yes | yes | yes | yes | yes |
| Agents (`explorer`, `verifier`, `triager`) | yes (source) | carried (name, description, model only) | carried as `agents/<n>.toml`, not auto-installed | carried (name, description, model only) | carried as `agents/<n>/agent.md` | carried in `.opencode/agents/` | carried, unverified (relocated verbatim, used only by clients that read the namespace) | no, dropped | no, dropped | no, dropped | no, dropped | no, dropped |
| `PreToolUse` hook | yes | carried, unverified | carried, unverified (run `/hooks` once to trust it) | carried, unverified | carried, unverified (hook schema unverified) | no, dropped | carried, unverified (relocated, used only by clients that read the namespace) | no, dropped | no, dropped | no, dropped | no, dropped | no, dropped |

`carried, unverified` for the hook means the converted tree carries the hook command and nothing more. The converted hook keeps Claude Code's matcher (`Bash|Write|Edit|MultiEdit|NotebookEdit`) and the guard reads Claude Code's event fields, so an agent whose tools carry other names may never call it, and nothing on this branch tested it outside Claude Code. The agents are carried as files and their behaviour was not tried outside Claude Code. On the targets that carry agents, Cursor, Codex, Gemini CLI and Antigravity drop each agent's `tools` and `color`, so an agent there inherits the caller's tools and the restriction that the verifier has no `Write` tool does not hold; the guard and the scripts' own refusals are what remain. The three agent descriptions stay within 1024 characters, so the converter raises no length warning for them. On the five targets without agents, the `deep-qa` skill's sequential path runs the same steps in one session. Checking `deny` and `ask` on Cursor, Codex, Gemini CLI and Agent Plugins is part of plan 6. GitHub Copilot CLI reads the Claude marketplace as it is and was not part of this check. On every target where the hook does not run, the rules in the `qa-guard` skill and the scope are the only barrier.
