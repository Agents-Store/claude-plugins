# LEARNINGS

Decisions of plan 2 (web, API and static security) that a later maintainer must keep or consciously reverse. One entry per skill; each line of **Fix** is one rule to act on.

## 2026-12-04 — deep-qa: pinned tools and the sandbox

**Problem:** Plan 2 pins every external tool and runs them in containers; each pin and each container option had a choice behind it that the code alone does not explain.
**Fix:**
- A pin that does not exist upstream is replaced by the latest stable release that does, recorded in `references/provisioning.md`; a mutable tag is never used.
- Trivy stays at 0.69.3 and is never set to a version the March 2026 advisory names (0.69.4, 0.69.5, 0.69.6).
- Every `@playwright/cli` release depends on the next Playwright alpha, so `web-node` nests a 1.66 alpha beside the pinned 1.65.2 runner; that is upstream's design, not a pin error, so do not "fix" it.
- `provision.docker_argv(tool, ...)` takes the tool first; the container name goes in as the keyword `name=`, because `name` is the container.
- `docker_argv` keeps `--user <caller uid>:<caller gid>`; a root caller gets uid 0 inside, which with a read-only root, no capabilities and `no-new-privileges` is no more than the caller already holds.
- Check every flag a script passes to a pinned tool against the tool's source or docs at the pinned tag, never by pulling an image or running a downloaded binary; the reference for that tool names the source of each flag.
- A change of a pin means re-reading its flags and its output shape at the new tag, then the refresh may update the lock.
**Root cause:** Pins, flags and fixtures were written from documentation because no tool may run in this plan (nothing installs without the owner's yes).
**Severity:** Major

## 2026-12-04 — deep-qa: consent flags, codify and the agents

**Problem:** `--yes` is the human's consent, and the code that checks for it, the agents and the local branch of regression tests each had a way to act without it.
**Fix:**
- A RED check of a consent flag must never call the command's handler: parse the arguments only (`build_parser().parse_args(...)`). The first RED check of Task 15 ran `provision.main(["install", "--tool", "opengrep", "--y"])` against the old code, where `--y` meant `--yes`, and downloaded about 155 MB into the tools directory.
- Every parser of a consent command sets `allow_abbrev=False`, at the top level and on the subcommand, because the hook reads only a whole `--yes` and a whole `--root`.
- The hook reads `--yes` as one whole word in a plain command; it does not see it inside `qa_guard.py run -- ...` or `python3 -m codify`, so the rule "ask the human in chat first" is the barrier there.
- The agents never pass `--yes`; the orchestrator does, after the human's yes in the conversation.
- `codify.py` writes tests only to a local branch `deep-qa/<run>` in a worktree: no push, fetch, remote, reset or checkout, and `package.json` is never edited.
- A copied test file must hold no secret-shaped text, but a `{{token}}` reference is allowed (`mask_text_keep_refs`); a `{{token}}-literal-part` is refused.
- `codify.py` refuses a spec or Hurl file name that is absolute or climbs out of the run folder; `flows.json` is hand-editable, so its paths are re-checked before any copy.
- The verifier stores every candidate it replayed at least once, below the 2-of-3 bar included, as unconfirmed; a candidate it never replayed stays a candidate.
- An `argv` replay is a list that never passes through a shell and is never pasted as text; run it with `subprocess.run(argv, cwd=<project root>)`.
- `state.py end-run` writes `run.end` once, outside the plan lock; a refused run end takes its mark back.
**Root cause:** Consent, hostile file contents and shell quoting are all places where a harmless-looking shortcut lets an action run that nobody agreed to.
**Severity:** Major

## 2026-12-04 — web-qa: the browser can reach only the scope

**Problem:** The browser policy has three layers, and the first two live on the fixture's `context` and `page`; the usual ways of writing a Playwright spec step around them.
**Fix:**
- The layers are a route allowlist on the fixture, closed WebSockets with no service workers, and a Chromium host-resolver rule; the playwright-cli config is no boundary.
- The fixture overrides `request`, so using it fails with a deep-qa message; `pw_project.py test` refuses a spec that destructures `request`, `browser` or `playwright`, or uses `.request`, `.browser()`, `newContext(`, `launch(`, `launchPersistentContext(` or `connectOverCDP(`.
- `pw_project.py test` also refuses an import, `require(` or `import(` whose source is not the deep-qa fixture, a relative helper under `specs/` or an allowed `node:` builtin, a non-literal `require(` argument, and a global `fetch(`, `XMLHttpRequest` or `new WebSocket(` outside a `page.evaluate`, `evaluateHandle` or `addInitScript` argument; `import type` of any source stays allowed.
- That static refusal is a net for accidents, not a boundary against deliberate evasion; the fixture's routes, the resolver rule and the guard are the boundary.
- The resolver rule excludes every target and third-party host, IP literals included, because Chromium maps a literal address to nothing as well; IPv6 is listed bare, without brackets.
- `origins.cli_config(policy, executable_path=None)` points playwright-cli at the Chromium that `playwright-chromium` installed (`browser.launchOptions.executablePath`), so both copies drive one build; with no single match the key is omitted and stderr says so.
- Attachment bodies in the Playwright JSON reporter are base64; decode them before reading.
**Root cause:** The plan's first design said IP literals need no resolver entry, and a spec written the usual way skipped the fixture; both were found in review and closed.
**Severity:** Critical

## 2026-12-04 — api-qa: tools that reach the network, and what they may read

**Problem:** Schemathesis, CATS and Hurl send traffic the guard reads only as one command line, and their input and output files are untrusted.
**Fix:**
- `api_cmd.py` reads the sandbox through `sandbox.load_env`; `--port` is the service's container port, looked up in `services[S][str(P)]`. No `env.json` or an unlisted port exits 4, a damaged `env.json` exits 5, and the container network is built from `sandbox.forwarder_name(run)`, never written as a literal.
- The guard's class check needs `qa-guard/scripts/tools.py` `_DOCKER_VALUE` to list every value-taking option that `docker_argv` emits (`--pids-limit` included), or it misreads a container command and loses the tool's class; a test runs `tool_of` and `required_class` over `docker_argv` output, and the hook's mirror of the table moves with it.
- A Hurl file is refused before it runs unless every request line is a listed method plus `{{base_url}}`; the options `location`, `location-trusted`, `proxy`, `unix-socket`, `connect-to`, `resolve`, `repeat`, `retry`, `retry-interval` and `delay` are refused, and so is any line that could be a custom-method request, because Hurl's reading of it could not be tested without running it.
- In `[BasicAuth]` and `[Cookies]` every line needs a literal name and a `{{reference}}` value (BasicAuth may be `{{u}}:{{p}}`), because the checked file is copied into `.deep-qa/runs/<run>/in/`.
- Every Hurl run passes `--delay` from the slowest scope rate covering the target (milliseconds = ceil(60000 / requests per minute)).
- `PAYLOAD_BOMB_FUZZERS` is built from the fuzzer names in CATS's source at the pin; `OverflowArraySizeFields` and `OverflowMapSizeFields` stay on because they test `maxItems` enforcement, which is a validation finding, not a payload bomb.
- `--spec` and `--file` may name files outside the project: a spec is mounted read-only, and a Hurl file is checked and copied first. (superseded 2026-12-09, see the entry at the end of this file)
- `invocation.json` must replay: `spec` is a path that a later `--spec` resolves to the same file (project-relative inside the project, absolute outside), and a URL spec is recorded as `spec_path`, never both. (the absolute-outside half is superseded 2026-12-09, see the entry at the end of this file)
- Importers follow the real output shape at the pin (Schemathesis 4.34.4 NDJSON, CATS 15.6.0 per-test JSON, Hurl 8.1.0 JSON report) and find a check by its `name` and `status`, never by event name.
- `candidates --dir` must resolve inside `runs/<run>/api/`; the reader skips symlinks and non-regular files and counts them in `skipped`.
- `replay` refuses an id that is not `API-` plus 8 lowercase hex, a method outside GET HEAD POST PUT PATCH DELETE OPTIONS, a control character, white space, `{{` or `}}` in a path or query, and a route or `invocation` value that is not a string or starts with `-`; only the path and query of `location.uri` are kept, so the host is always `{{base_url}}`.
- A `bola` replay returns `{"hurl": path, "roles": [...]}` (the peers in `invocation.peers`, else the candidate's own role, else a refusal) and the verifier runs the file once per role.
- A CATS candidate replays through `api_cmd.py cats ... --paths <its path>` (a path with a comma is refused); an `http-5xx`, `ignored-auth` or `bola` candidate with a body method, a Schemathesis invocation and a seed replays as the seeded Schemathesis argv; every Schemathesis replay passes `--checks` with the candidate's own check name.
- CATS severities: authentication bypass high, security headers low, other errors medium, a `warn` is an `info` observation.
**Root cause:** The traffic never passes the guard request by request, so refusals have to happen on the files before the run and on the output after it.
**Severity:** Critical

## 2026-12-04 — security-qa: scanners over untrusted files

**Problem:** Static scanners read the project's files and print results that can carry the very secret they found.
**Fix:**
- `scrub_secrets` drops every field the real output can carry a secret in (TruffleHog `Raw`, `RawV2`, `Redacted`, `ExtraData`; SARIF `snippet` and `contextRegion`; any result or rule property a tool fills with the match) and masks message texts; the fixtures put the fake value in each such field, and tests assert it reaches neither evidence nor candidates.
- Fixtures follow the real output at the pin, with demo values only; the flag table in `references/scanners.md` names the source of each flag (Opengrep `--metrics=off`, Syft's update-check variable, Betterleaks `--redact`, OSV-Scanner's offline database flags).
- Step 2 of the `security-qa` SKILL.md installs everything the scans and both `update-db` runs need, each applying scanner by its lock name; a test pins it.
- A scanner container is not labelled with the run, so `sandbox.py status` cannot list one that outlives a killed runner (the `--rm` container runs on until its scan ends); the whole-branch review decides on a run label for every `docker_argv` container.
- The default runner reads a scanner's whole standard output before it applies the 64 MiB cap.
- The zizmor fixture's `$schema` names schemastore, not the OASIS host that strict scope refuses; nothing reads `$schema`.
**Root cause:** A scanner is built to find secrets and print them; keeping them out of the evidence is the plugin's job, not the scanner's.
**Severity:** Major

## 2026-12-04 — deep-qa: manual checklist (tools the refresh does not watch)

**Problem:** The nightly refresh watches the upstream sources in `tests/plugins/stack-deep-qa/plugin-test.toml`; Trivy and the base images are not among them, and nothing has yet run against a live tool.
**Fix:**
- Trivy: before any change of its pin, read the March 2026 advisory (GHSA-69fq-xp46-6x23) again and read the digest from GHCR, Docker Hub and ECR Public; the owner decides, and 0.69.4, 0.69.5 and 0.69.6 are never written into the lock.
- Base images `python:3.12-slim` and `debian:trixie-slim`: at each refresh read the new index digest with `docker buildx imagetools inspect` and check the base image's security notes; no mutable tag.
- Betterleaks stays on 1.x while 2.0 exists only as release candidates.
- Base image `golang` 1.27.4-bookworm (the live Go Cobra fixture's base, `tests/live/fixtures/cli_go`; used by no wrapper): at each refresh read the new index digest with `docker buildx imagetools inspect`, rebuild the fixture (`go mod vendor` reads the modules pinned by its `go.sum`) and re-run the Go parts of `tests/live/test_live_mcp_cli.py`; no mutable tag.
- Squid (image `ubuntu/squid`, Canonical's build, GPL-2.0-or-later, image only): at each refresh read the new index digest with `docker buildx imagetools inspect`, record the version that the binary reports (`squid -v`, 7.7 for the tag 7.2-26.04) beside the tag, and re-run `tests/live/test_live_egress.py`; no upstream release is a source because the image tag is not Squid's own release number.
- Docker Engine and the Compose plugin of a leased Docker host (`docker-engine`, an `apt` pin, no upstream source: the nightly refresh does not read apt): at each refresh read Docker's signed index for Ubuntu 24.04 (`https://download.docker.com/linux/ubuntu/dists/noble/InRelease`, checked with the key from `https://download.docker.com/linux/ubuntu/gpg`) and its `stable/binary-amd64/Packages.gz`, take the highest version of `docker-ce`, `docker-ce-cli`, `containerd.io`, `docker-buildx-plugin` and `docker-compose-plugin` with `dpkg --compare-versions` (the file is not sorted), compare with the lock, and read the key's whole fingerprint with `gpg --show-keys --with-colons`; a changed fingerprint goes to the owner and never into the lock on its own. A new pin goes into **both** the lock entry and `assets/lease/prepare-docker.sh` (a test compares them), and the plan's live Docker-host run is repeated before it is released.
- Google's Android pieces (`android-sdk`, `android-image-34` and `android-build`, no upstream source: Google publishes only repository XML): at each refresh re-read `repository2-3.xml` and the system-image XML, compare every revision and sha1 with the lock, compute the new sha256 of each zip, and compare the sha256 of the `android-sdk-license` text with `licence_sha256`; a changed licence text goes to the owner, never into the lock on its own.
- Plan 5 pins the refresh does not read right: **the Inspector's npm `latest` tag is v2 today and `v1-latest` is the old line** (pin an exact version, never a tag); **the conformance suite is an alpha line** (0.2.0-alpha.12; its `latest` tag, 0.1.16, lacks the 2026-07-28 scenarios, so an update means reading the release notes for the era flags `--protocol-era` and `--requirements`); **tui-test** is a pre-1.0 Rust rewrite whose musl archive digests come from its GitHub release (the npm package `@microsoft/tui-test` is another artefact and is not pinned; its `beta` and `latest` tags differ); **Telethon** is archived on GitHub and developed on Codeberg (PyPI is what the refresh watches; read the Codeberg tags for a security note the refresh cannot see, and re-read which SOCKS library `telethon/network/connection/connection.py` imports, and whether `pyaes` has a wheel by then, at each bump). Also at each bump: bats-core's tags are annotated, so copy the peeled commit (`git ls-remote ... 'refs/tags/<tag>^{}'`).
- Plan 3 ran each of these live (done 2026-12-09, see the entry "the first live run of the plan-2 tools" below); the list is kept as it was written: CATS's native binary in `debian-slim` (shared libraries, `HOME`, the `--no-checkUpdate` spelling); Schemathesis under `--read-only` with `--workdir /out`; the importers on real Schemathesis NDJSON, CATS `Test*.json` and Hurl `report.json`; the twelve Opengrep rules on their bad and good samples; every scanner flag at its pin; the Trivy and OSV-Scanner offline databases on a read-only mount; `HOME=/tmp` with a read-only root; real SARIF and TruffleHog output through `scrub_secrets` and `static_import`.
**Root cause:** Plan 2 may not run a tool against anything, so the first real run belongs to plan 3.
**Severity:** Minor

## 2026-12-09 — deep-qa: the first live run of the plan-2 tools (plan 3, task 3)

**Problem:** Every tool of plan 2 had been wired from documentation and recorded fixtures; none had run. The live run on the demo app (OWASP Juice Shop and Mailpit, pinned by digest) found ten places where the code and the real tool disagreed.
**Fix:**
- ast-grep `payload-collection` also matched a Payload global and a block (both have a slug and fields): the rule now needs the collection type (`: CollectionConfig`, `satisfies`, `as`) or a place in the `collections` list.
- The Opengrep `eval` bad sample was hidden by constant propagation (`const code = "1 + 1"; eval(code);`); the other eleven rules matched their samples.
- Trivy's `update-db` filled the 512 MB `/tmp` with the Java database (now `TMPDIR=/cache/tmp`); zizmor read `/src/.github/workflows` and so named files `ci.yml` (now `/src`).
- The importers: Opengrep rule ids come as `rules.dq-...`; Trivy's `DS-0002` (with a hyphen) was `sca`, not `iac`; Schemathesis wrote a 1.07 MB line for one failed scenario and the 1 MB line limit skipped exactly that line.
- CATS empties its `-o` folder, which deleted `invocation.json`, so a CATS candidate could not be replayed (written again after the run); `docker run` exits 125 on an engine error, the guard's code, and the message blamed the guard (now names both causes).
- Playwright empties its output folder at every run, so the screenshot of a failed flow was gone before `pw_results.py` copied it (`--output` per flow and attempt).
- Confirmed unchanged: every flag of Schemathesis 4.34.4 (`--include-name`, `--auth-wfc`, the `[auth.wfc]` config, `--workdir /out` under `--read-only`), CATS 15.6.0 (native binary in `debian-slim`, `--no-checkUpdate`, the eight payload-bomb names), Hurl 8.1.0 (`--secrets-file`; the 48 option names equal the list in the code), mitmproxy2swagger 0.15.0, the scanner flags, the `scheme://host:*` origin form of playwright-cli, the resolver-rule block of a redirect hop, and `docker compose` with `HOME` dropped.
**Root cause:** A fixture follows what the author read; only a run shows what the tool writes and what it does to the folder it is given.
**Severity:** Major

## 2026-12-09 — api-qa, security-qa: file arguments lie inside the project

**Problem:** The 2026-12-04 api-qa entry above let `--spec`, `--file` and `--har` name files anywhere on the host, and mounted or read them as given. With ZAP's `--openapi` (plan 3) the same habit would hand a container any file of this host that the caller could name, and every new wrapper would have copied the check again.
**Fix:**
- Every file argument of the api-qa and security-qa wrappers (`--spec`, `--file`, `--har`, `--openapi`) must lie inside the project once its links are followed. `cmdkit.file_arg` refuses anything else with exit 2 and says "outside the project"; no tool is started and nothing is written.
- To use a file from elsewhere, copy it into the project first, for example under `.deep-qa/`.
- `invocation.json` records `spec` relative to the project, always; the absolute-path form is gone with the branch that wrote it.
- A new wrapper takes its run lookup, scope lookup, file arguments, numbered output folder and `main` skeleton from `skills/deep-qa/scripts/cmdkit.py`; it does not copy them.
**Root cause:** The first wrappers were written one at a time, each with its own file check, and the one that accepted outside files was copied.
**Severity:** Major

## 2026-12-09 — security-qa: Nuclei `-dast` on pinned templates (plan 3, task 7)

**Problem:** Nuclei sends each request to the server its input names, a template archive is not a binary, and a rate flag that is only whole requests a second would have sped up a slow scope.
**Fix:**
- The wrapper never lets a spec choose the target: `--openapi` is a copy whose `servers` (Swagger 2: `host`, `basePath`, `schemes`) are exactly the guarded target, with the servers of every path and operation removed; `--urls` keeps only the target's own origin and counts the rest. The guard sees one origin per run, the network holds the rest.
- The templates are a lock entry that is a platform-independent archive (`extract: true`, one sha256 for both platform keys, a member cap the entry may raise, up to 100000: the pinned archive has 15966 members and the default cap was 10000). `provision.py install --tool nuclei-templates --yes` unpacks it once; the wrapper mounts the folder read-only and passes `-t /templates/dast`.
- The pace is the scope's: `-rl N` for whole requests a second, else `-rl 1 -rld <ms>ms`. Nuclei's limiter (`projectdiscovery/ratelimit`) lets a window's whole count through at once, so a window of one request is what keeps a slow pace even. Measured on a tiny server in the run's sandbox: 0.5 a second gave 21 requests in 58 s, 2 a second gave 111. Unlike ZAP, no scope rate is refused.
- The token reaches Nuclei in a mode-0600 secrets file (`static: [{type: bearertoken, domains: [host[:port]], token}]`), mounted read-only; Nuclei matches `domains` against the request's `host:port` with `:80` and `:443` cut off. The live suite shows the header on every request of a `--role` run and on none of a run without one.
- `-bulk-size`, not `-bs`: the guard's ledger hides the word after `-b` (curl's cookie flag) and wrote `-b***` over the argument.
- The route, the proxy, the cleanup order (the tool's container by its labels, then the proxy and its networks), the guard outcomes (124, 125, 126, 127) and the ledger note are shared with ZAP in `skills/deep-qa/scripts/scanrun.py`; the URL helpers and the proxy check moved to `cmdkit.py`.
**Root cause:** The second wrapper would have copied the first one's route and cleanup code, and the fix of one would have missed the other.
**Severity:** Minor

## 2026-12-09 — security-qa: Nuclei fix round 1 (an ordinary spec, one shared end of a run)

**Problem:** Nuclei 3.11.1 sent nothing for an ordinary OpenAPI spec: a required parameter with no example (every `/items/{id}`) ended the run with exit 1, and a `security` requirement with no header value was fatal, or with `-sfv` a silent skip of every request (exit 0, 0 results, a `ran` note). The live specs had only optional parameters and no `security`, so they passed either way. Smaller things: the end of ZAP's and Nuclei's run was written twice; a failing container listing skipped the proxy cleanup; a guard exit never checked whether a file could be scrubbed; SIGTERM left the 0600 file of a credential; template ids that normalise alike shared one evidence file; one `#/route` URL refused a whole list.
**Fix:**
- `guarded_spec` fills a placeholder in every parameter and removes `security` (the secrets file supplies the header); a run whose log shows no `Targets loaded` (or no template) is `failed` with the reason.
- `scanrun.finish` is the one end of a run for ZAP and Nuclei (scrub, `run.log`, ledger note, printed JSON); a file that cannot be cleaned or removed is exit 5 whatever the guard said. `scanrun.session` removes the proxy in an inner `finally`. `cmdkit.run_main` turns SIGTERM and SIGHUP into `SystemExit`, so the private file goes; only SIGKILL leaves it.
- The oracle of a rewritten or cut template id ends in 6 hex digits of its sha256; a `#fragment` of a URL list is cut off and counted.
**Root cause:** The wrapper was tested with specs written to pass, and the second copy of the end-of-run code was never compared with the first.
**Severity:** Major

## 2026-12-09 — security-qa: replay of a dynamic candidate, dalfox (plan 3, task 8)

**Problem:** A dynamic candidate is one scan's claim. The first design printed a command for the verifier to run, which would have skipped the egress proxy's life cycle and the scrub after the run; ZAP attacked nothing in a context whose URL ended in a query; dalfox's pace flags do not mean what their names say; and dalfox confirmed more than one parameter.
**Fix:**
- `dast_cmd.py replay` runs the attempt itself through `scanrun` (route, one guarded run for the candidate's origin, cleanup, scrub, a ledger note with `"replay": true`) and prints `completed` and `reproduced`. Only a completed attempt counts in `--attempts`; dalfox exit 2 is a failure, never "clean".
- The ZAP replay plan has a context of the URL's path (no query) and a `requestor` job for the full URL. With the query in the context ZAP's active scan ended in 0 seconds with no request, with the default policy too (checked live, 2026-12-09). The policy has `defaultThreshold: Off` and one rule.
- dalfox: `-r` is whole requests a second and the only flag that holds a pace. One worker with `--delay 2000` still sent 7 requests in 6 seconds, so a scope under 1 request a second replays an XSS candidate with the scanner that found it. `--skip-mining` and the three `--skip-reflection-*` flags keep it on one parameter (21 requests against the demo page became 8; the others probed headers, cookies, the path and parameter names). A role goes through a private JSON config (`{"scan": {"headers": [...]}}`): dalfox has no other way to keep a header off the command line.
- The flags `--check-internet`, `--update` and `--ignore-proxy` that the research notes list under sqlmap do not exist in dalfox; its third-party flags are `--remote-payloads`, `--remote-wordlists`, `-b`, `--blind-oob` and `--custom-blind-xss-payload`.
- A candidate whose request is not a GET cannot be replayed: the evidence keeps a request line, header names and an excerpt, never a body.
**Root cause:** The plan was written from the tool's documentation; each of these only showed against the running tool. The pace flag and the context were checked with the demo service's own request log.
**Severity:** Major

## 2026-12-09 — security-qa: replay fix round 1 (plan 3, task 8)

**Problem:** A persistent XSS was replayed by a reflection check and could be confirmed by a reflection; the attempt's folder was reserved twice; a ZAP replay with an unexpected plan warning counted as a clean non-reproduction; a candidate without its evidence file spent its attempts and failed at `findings.py add`; and the docs did not say that a replay re-sends the original payload or that TLS is not verified.
**Fix:**
- dalfox confirms reflected XSS only (`zap-40012`, `dalfox-xss`, a Nuclei XSS template not stored, persistent, DOM or blind). `zap-40014` and `zap-40026` go to ZAP with their one rule, as a SQL injection does. The result names `reproduced_by`, and `findings.py add --reproduced-by ORACLE` records it as a step of the finding.
- `prepare` reserves the attempt's folder once, after every check, and builds the job for it (the first version asked twice and mounted the next number).
- ZAP exit 2 is completed only when the one warning is `Unrecognised active scan rule ID ... : <the plugin>`; another warning, a plan error, or that warning with nothing reproduced (a passive rule and an unknown id look the same) is not a completed attempt.
- A candidate with no readable evidence file is refused (exit 4) before anything runs.
- dalfox 3.3.0 makes no call but the target unless a flag asks it to: no update check or analytics; remote payloads and wordlists (the author's asset host, `--remote-payloads`, `--remote-wordlists`) and interactsh (`--blind-oob`) are the only others, and the wrapper passes none and its config file holds `headers` only.
- A replay re-sends the original alert's payload, on a target that stores what it is sent it stores it again. dalfox and Nuclei do not verify TLS by default; dalfox can (`--insecure=false`), Nuclei 3.11.1 has no flag, and the wrapper leaves both as they are (a private-CA staging host would fail every replay).
**Root cause:** The routing followed the plan's list of rule ids instead of what each tool can show; the first design of `prepare` kept its folder logic in the caller.
**Severity:** Major

## 2026-12-09 — api-qa: Schemathesis, CATS and Hurl against staging through the proxy (plan 3, task 11)

**Problem:** `schemathesis` and `cats` refused every target but the run's sandbox ("needs plan 3"), and `hurl` sent a remote target over `bridge`, the one scanner network that reaches this host's own ports. `scanrun`, which routes ZAP, Nuclei and dalfox, lived in `security-qa`, a skill `api-qa` should not import from.
**Fix:**
- `scanrun.py` moved to `skills/deep-qa/scripts/` (beside `cmdkit` and `common`); no behaviour change.
- `schemathesis` and `cats` take `--service S --port P` or `--target URL`; `hurl` always takes `--target`. All three go through `scanrun.choose_route` (the sandbox's forwarder, or `egress.allowed_for` + the proxy) and `scanrun.session` (the tool's container by label, then the proxy and its networks). The tool's own proxy option is a table, `api_cmd.PROXY_FLAGS`: Schemathesis `--proxy URL` (`cli/options.py` `PROXY`; the schema fetch uses it too), CATS `--proxyHost` and `--proxyPort` (`args/AuthArguments.java`, handed to OkHttp in `io/ServiceCaller.java`), Hurl `-x, --proxy URL` (`docs/manual/hurl.md`). A tool missing from the table is refused for staging (exit 4) before anything starts.
- `provision.BRIDGE_OK` is `{"trivy", "osv-scanner"}`. A loopback target that is not a sandbox port, a host outside the scope are exit 4 for Hurl as well (a declared third-party origin is served for `observe` reads, see J2 below); the guard still decides everything else (ownership proof, classes, approvals).
- `invocation.json` records `target` (and `service` and `port` as null); `api_results` replays a target invocation with the same `--target`, and a Hurl replay prints `target`.
**Root cause:** The wrappers were written for the sandbox and kept a stop-gap (`bridge` for Hurl) until the proxy existed.
**Guard (ruling J1, same task):** `qa_guard._gate` read every URL on the wrapped argv through `judge.decide`, and the run's own proxy URL `http://qa-<run>-egress:3128` (named by Schemathesis `--proxy`, Hurl `--proxy`, Nuclei `-proxy`, dalfox `--proxy`) is out of scope, so the real guard answered `argv-out-of-scope` (exit 125) to every staging command. All wrapper tests used a fake judge or runner, so none saw it. The argv-target loop now skips exactly that URL of the run in `--run` (at most one trailing `/`); `tests/test_guard_own_proxy.py` feeds real dry-run commands of the four tools through the real `_gate` and checks that near misses (another run, another port, `https`, a path, user-info, a query, another case) stay refused. A scheme-less `host:port` would not have worked (requests reads `qa-<run>-egress` as the scheme).
**Egress (ruling J2):** `egress.allowed_for` kept only targets with a `target_id`, so Hurl reads of a declared third-party origin (which the guard allows for `observe`) were refused. It now keeps a pair the guard allows with reason `third-party-observe`; every other class is denied by the guard for such an origin, so none gets a pair.
**Severity:** Major

## 2026-12-10 — plan 3: the process rulings

**Problem:** Plan 3 settled twenty-one questions while it was built that no code line explains: a set, a reader, an import direction, a cap. The next plan must keep or consciously reverse them.
**Fix:**
- Subagents are dispatched without a model parameter; the owner's CLAUDE.md overrides the skill's model choice (P1).
- `_check_network` uses explicit sets: `none` for every tool, `bridge` only for `BRIDGE_OK`, `container:qa-<run>-fwd` only for `SCAN_NET_TOOLS`, the two egress networks only for the proxy; surfaces and classes never decide a network (P2).
- `BRIDGE_OK` kept `hurl` until the staging route existed (Task 11), then shrank to `{"trivy", "osv-scanner"}` (P3).
- `docker_argv` reads an optional lock key `home`: a tmpfs at that absolute container path and `HOME` set to it, because a lock cannot hold `$HOME` and the home of an arbitrary `--user` is `/` or missing (P4).
- `compose_read` never imports `sandbox`; the path rule moved into it and `sandbox` imports it, so the reader has no circular import (P5).
- One hardened yq call (anchors exploded, file operators off, size cap, timeout, memory and CPU caps) is the only YAML reader, OpenAPI specs included, with its own 8 MiB cap for specs (P6).
- `egress.start` replaces a proxy the run already has instead of adding to it, so staging scanners run one at a time per run (P7).
- The values for the value scrub come from qa-guard: `masking.secret_values(scope, environ)`; the guard never imports from deep-qa and `secrets_scrub.values_of` delegates to it (P8).
- `common.rate_for(scope, url)` is the one pace for ZAP, Nuclei and dalfox, taken from the logic `api_cmd` used for Hurl; its class was renamed `Pace` so it does not shadow the guard's `Rate` (P9).
- Every scanner writes the same ledger note (`scanner`, `status`, `exit`, `results`, `seconds`) with the shared helper; the report's coverage rule reads those notes (P10).
- A secret reaches a container through a private env file of mode 0600 (`docker_argv(env_file=...)`), removed when the run ends, never on argv (P11).
- A spec never chooses a scanner's target: ZAP's `targetUrl` and Nuclei's copy of the spec carry exactly the guarded target (P12).
- A task that adds a command-line script adds it to `tests/test_docs.py` `PARSERS` in the same task, because the docs test skips unknown names (P13).
- A later task checks, and never rewrites, what an earlier task put into `agents/verifier.md` and `skills/api-qa/SKILL.md`; every agent description stays at or under 1,024 characters (P14).
- api-qa has no OpenAPI reader of its own: it uses `app_model.yaml_to_json` and `app_model.openapi_nodes` (P15).
- The hook loads `hooks/hook_tokens.py` by its file path next to `guard.py`; a load failure fails open as the hook does, and the converter copies every file under `hooks/` (P16).
- The fake staging host of the live suite runs a pinned image only (the lock's `python-slim` or the pinned Juice Shop digest) (P17).
- A live run's containers, networks, volumes and temporary folders are removed and checked empty by run label after each run; pulled images and offline databases stay until the plan ends (P18).
- A test the plan names with an empty body gets assertions that exercise the named behaviour; an assertion-free test is a defect (P19).
- A `tmpfs` of a lock or a caller is checked as a container path (absolute, normalised, no `..`, not `/`), not against the host-path mount rules; Squid's own run folder was the first case, and its lock entry ended with no tmpfs at all (P20).
- Each task that adds a tool also adds that tool's live smoke test and runs it once within the owner's limits, so a wrong flag shows in its own task and not in the last one (P21).
**Root cause:** A plan written before the code cannot know which of two reasonable shapes the code will need; each ruling picked one and recorded the cost of being wrong.
**Severity:** Minor

## 2026-12-10 — plan 3: task rulings that changed behaviour

**Problem:** Reviews and live runs of plan 3 turned up behaviour, docs and tests that the plan did not describe; each line below is one ruling of the plan's record that changed the plugin, its docs or its tests (rulings about review rounds and who builds what are left out, and so are the three parked hook and guard items, which get their lines with the final fix wave).
**Fix:**
- A project path holding `:` or `,` is a refusal (exit 4) of `sandbox up`, never a usage error (exit 2); a variable in a Compose path is refused and an unmountable path is a `ComposeReadError`.
- Static scanners never see the project's `.deep-qa/` (the plugin's own state made Betterleaks report 35 results instead of 3): an empty tmpfs masks it at its container path, or the scanner's own exclude flag does.
- Package-manager caches of every install stay inside `DEEP_QA_TOOLS_DIR`, so the plugin never writes the user's own caches and removing that folder removes everything it installed.
- The value scrub reaches every raw tool folder after each run (CATS `Test*.json` kept a role token from a 401; Hurl `store/` kept bodies), as `static_scan.scrub_dir` does for the static scanners.
- Exit 125 stays the guard's own refusal; a wrapped command's 125 (docker's engine error) is mapped like Hurl's 3 and 4 and reported as 123.
- The live harness removes its temporary project folder even when building the project fails, so a live run leaves no folder behind.
- `record.py` rewrites the target's free text in known fields (product descriptions, advisory credits, help text) to demo placeholders instead of matching names, so no real person's name is in any committed fixture or in the code.
- `bkimminich/juice-shop` in `tests/live/targets.json` stays: it is the image's official Docker Hub namespace, which the pull-by-digest reference needs.
- A tmpfs from `docker_argv` carries `uid=<uid>,gid=<gid>` of the resolved `--user`; on this engine a tmpfs over an image folder stays root:0755 and a non-root caller could not write ZAP's or Nuclei's home.
- The lock and the docs record what the Squid binary reports (7.7) beside the image tag (7.2-26.04), because the tag's number is not the binary's.
- A swallowed error that keeps unscrubbed text is a fail-open: when a Playwright report cannot be rewritten the file goes to `failed` and is removed.
- `{{token}}` replaces only a credential parameter name from a short exact list; any other secret-shaped query name becomes `***`, or the replay would send the role token as an unrelated parameter and never reproduce.
- A scope rate under 1 request a second is refused by `zap_cmd` with exit 4 and a reason: ZAP's network limiter holds whole requests a second, so only the active scan would slow down and the spiders and the import would outrun the scope. Nuclei has no such limit.
- A candidate id and its evidence file name hash the same string, so two candidates never share one evidence file.
- The ZAP, Nuclei and dalfox wrappers share one helper module, `cmdkit.py` (run and scope lookup, file arguments, numbered output folder, `main` skeleton), instead of each copying `api_cmd`'s.
- `common.Rate` was renamed `Pace` before the other wrappers imported it, so it does not shadow the guard's `targets.Rate`.
- `record.py` strips the upstream copyright line from recorded response bodies, and `test_record` covers the ZAP fixtures.
- The file arguments of every wrapper (`--spec`, `--file`, `--har`, `--openapi`, `--graphql`) must lie inside the project, for every wrapper alike, so a prompt-injected agent cannot hand a tool an arbitrary local file to send to a target.
- A test that needs a file outside the project root makes a temporary one; no test depends on a file that only some hosts have.
- LEARNINGS is a dated log: a later entry supersedes an earlier statement and marks the old line superseded; history is not rewritten.
- Nuclei's copy of the spec fills a placeholder example for every required parameter and drops `security`, so the private secrets file alone supplies the header; a run in which Nuclei skipped or sent nothing is noted `failed` with the reason, never `ran`.
- Five Nuclei and `scanrun` leftovers are closed: the proxy is removed in an inner `finally`, an unscrubbed file after guard exit 124 to 127 is removed or exit 5, SIGTERM and SIGHUP end the run through `SystemExit`, a rewritten or cut template id gets a short hash suffix, and a `#/route` URL is cut and counted instead of refusing the list.
- `dast_cmd.py replay` runs the attempt itself through `scanrun` instead of printing an argv, because a printed argv would skip the proxy's life cycle and the scrub after the run; dalfox joined `SCAN_NET_TOOLS`.
- `zap-40014` (persistent XSS) replays with ZAP like a SQL injection; dalfox confirms reflected XSS only, and a finding records which oracle reproduced it (`findings.py add --reproduced-by`).
- A ZAP replay with exit 2 counts as completed only when the one warning is "Unrecognised active scan rule ID" for the plugin's own rule and something reproduced; a candidate with no readable evidence file is refused before an attempt is spent; the docs say a replay re-sends the original payload.
- dalfox keeps its default TLS behaviour, like Nuclei 3.11.1 (no flag) and ZAP (the image's default, not checked); a private-CA staging host is therefore not checked (README, residual risks).
- Role-matrix cells run in-process through `api_cmd`'s Hurl path, so the guard, the proxy and the scrub apply to a cell as to any Hurl run.
- A cell whose owner request fails, and an owner or optional-auth mismatch of the expectation model, is inconclusive and never a candidate.
- A failed reset after a write cell stops the matrix run with exit 4, because the next cell would otherwise judge changed state.
- The matrix's run output, `show` and `references/role-matrix.md` state that multi-parameter routes get no cells, so a green matrix is not read as full coverage.
- A denied cell answered with a 5xx is inconclusive with its status, never ok; `check` refuses with exit 2 a candidate whose evidence path differs from the cell's derived path; a role that may see every object is declared with `role_matrix.py build --privileged ROLE`, and its foreign cells expect allow.
- `scanrun.py` moved to `skills/deep-qa/scripts/` before the API wrappers used it, so no skill imports another skill's private module.
- The guard's argv-target check skips exactly the run's own egress proxy origin, `http://qa-<run>-egress:3128` with the guarded run's id, and nothing near it (another run, port, scheme, path, user-info).
- `egress.allowed_for` keeps a pair the guard allows with reason `third-party-observe`; every other class is denied by the guard for a third-party origin.
- `check_hurl` refuses a `file,` body and a file part, so a mounted file, the role-token file included, never reaches an origin; upload tests through Hurl are not supported.
- That refusal holds in every section (`[Multipart]`, `[Form]`, `[Asserts]`, `[Captures]`) whatever the key spelling, escaped colons included, and for a predicate value.
- A body after `[Options]`, `[Cookies]` or `[BasicAuth]` (a JSON object, a backtick string, an XML body) ends the entries, because Hurl 8.1.0 parses such a file; a body line that opens like a header is still refused, and `references/hurl.md` says so.
- The coverage rule ignores role-matrix notes until the other API engines write notes of their own.
- A probe network that a timed-out create left is removed, an engine that does not answer gets its own doctor row, `gateway_isolation` is not reported unavailable when only the probe's removal failed, and the report appends `api-qa/scripts` to `sys.path` instead of inserting it first.
- The `[[unit]]` timeout in `plugin-test.toml` is 900 s: the suite ran 376 s under load and the old 300 s limit failed the gate. **Superseded:** the timeout is 1200 s since the release run (the entry "The L1 `[[unit]]` timeout is 1200 s since the release run" below says why).
- A path is not a tool: only container path-option values (`-v`, `-w`, `--mount`) are exempt in the guard's tool reader; a bare tool-named path outside docker options still reads as that tool.
- The hook asks when `playwright-cli.js` is executed directly and not only through node, and before `.deep-qa/cache` or anything under it is removed or moved; `mask_text` masks curl's attached cookie forms (`-bNAME=VALUE`, `-b"..."`) while `-bs 5` stays.
- No data-word relaxation applies inside text a shell reads; a glob component over 64 characters or with an unmatched `[` counts as matching the guarded names; python's grouped short flags ending in `m` and `uv run -m` read stdin; every escaped newline or semicolon spelling breaks a text scan; grouped `-b` cookie flags are masked.
- The hook scans text that a shell reads as typed and as decoded (bash `$'...'`, `printf`, `echo -e`) with a real escape decoder, and the importer relaxation needs the plugin's own script path.
- A pipe into a shell never gets the importer relaxation; `printf %b` gets a third, hybrid decoding view; no path function runs on a word longer than 4096 characters; cookie names with `+ ! ~ * ^ | & $ [ ]` and glued `-b` names with `% / :` are masked. (Superseded by Task 14 round 5: a cookie name may hold any character but whitespace; and by the final fix wave: whitespace too, see the last entry.)
- `echo nuclei | python3 -Bmjson.tool` (and `-I`, `-uB` clusters) stays unasked, like the ruled spaced form `python3 -m json.tool`, because json.tool parses its input and never runs it.
- The guard relaxes a scanner word only when the program word, found with the wrapper and interpreter option tables of `tools._resolve`, is an importer by exact plugin path; the hook asks at once for a command text over 256 KiB (about 0.5 s for the slowest shape) so it never meets its 10 s timeout, which Claude Code reads as no decision; a glued or grouped `-b` cookie value is masked whatever characters its name holds.
- The explorer's list of scripts that wrap the guard names every dynamic wrapper (`role_matrix.py`, `zap_cmd.py`, `nuclei_cmd.py`), because an agent instruction must name every wrapper the explorer is told to use.
- The live role-matrix test asserts that the role JWTs are absent from the run's files and prints no evidence excerpt, the host-port listener binds only the probed host address and not `0.0.0.0`, and the `--noproxy` and `host.hurl` assertions check the specific failure and not any non-zero exit.
- The fake staging hosts of the live suite sit on their own `--internal` network; the run's proxy is the only container with both a route out and a leg on it, and its allow list names only the fake hosts.
- No sqlmap (owner, 2026-12-09): a SQL injection candidate is confirmed by re-running ZAP or Nuclei on the one URL; Strix waits for the pilots.
**Root cause:** Each item was found by a reviewer or a live run, not by the plan: the first design was written from documentation and from tests that used a fake judge, runner or spec.
**Severity:** Major

## 2026-12-10 — plan 3: the final fix wave

**Problem:** The whole-plan review, the security review and the last live run of plan 3 found a hook that a command of about 45 KB could run into its 10 s timeout (Claude Code counts that as no decision), a guard rule with decoys, a docker reader that lost the image after any option it did not list, launchers and links the hook did not see, and one live test that failed under load.
**Fix:**
- Task 14 round 3 (docs ruling, recorded late): the README says what the hook's pipe check cannot read (quote splitting such as `nuc""lei`, backslash or variable pieces, a base64 payload) instead of implying it is complete; its cookie-cluster point is that curl's `-b` may be grouped with any number of letters, digits and `#` (`-LSsvkfsb`, `-4sb`, `-#sb`), which `cookie_flag` reads as one cluster whose value must look like a cookie.
- A1: the hook computes the stdin-reading answer once per segment and charges it to the work budget, keeps its own 5 s clock (the tokenizer and every `charge` check it) and then asks with "too complex to read", asks on an internal error in a call it judges, and the timing test is a table of hostile shapes at the real 256 KiB limit run as subprocesses; the README and the qa-guard SKILL no longer say a long text can never time the hook out, and the README says a hook that times out or crashes lets the command through.
- A2: the guard relaxes an importer's arguments only in a closed form (`python[3] [plain flags] IMPORTER` or the importer itself): no wrapper, no `NAME=value` prefix, no flag that takes a value, no `--option`; a test parses every documented importer command line and checks its class is unchanged.
- A3: the hook's table of `docker run|create` value options follows `docker run --help` (29.8.2) with the hidden aliases and the podman and nerdctl extras, and an option in no table makes the reader look at every word after it: a scanner image or command is denied, an ordinary scanner-like word asks.
- A4: the hook reads `docker|podman|nerdctl exec`, `compose run|exec`, `docker-compose`, `kubectl|oc exec|run|debug ... -- COMMAND` and thirty more launchers (`proxychains`, `torsocks`, `parallel`, `systemd-run`, `builtin`, `runuser`, `gdb --args`, `valgrind`, `screen` ...), with a single-dash long option (`-ex`) read as one option; the wrapper and docker tables stay equal to the guard's.
- A5: the hook resolves links, relative to the event's `cwd`, for the paths it judges (a Write or Edit target, redirect targets, the operands of `tee`, `mv`, `cp`, `rm`, `ln`, `sed -i` and the like); in a project with `.deep-qa/` a word over 4096 characters or more than 64 path words ask unresolved.
- A6: a command that removes, moves, overwrites or links `.deep-qa`, `.deep-qa/runs`, a run's folder (or its contents) or the project above them asks.
- B1: a secret flag's value keeps its backslash-escaped spaces in one word, for `mask_text` and for `redact_argv` (a glued or grouped `-b` masks everything after it, whitespace included); `-bs 5`, `ls -4lb x`, `-bs:1` and `-b/x` stay as they are.
- C1: `scanrun.session` holds an exclusive lock on `runs/<run>/egress.lock` for a whole staging session, so a second session in the run exits 4 and names the first instead of replacing the proxy under a running scanner.
- C2: the sandbox refuses a project network (or a service's `networks` entry) named like its scan network and, after `up` and `reset`, inspects the real scan network and tears down unless it is internal with no IPAM gateway.
- C3: the sandbox docstring and the README no longer say it "refuses what would reach outside": the services under test keep their own networks, so an SSRF payload can make the app fetch from outside, and a repository you do not trust belongs on another machine. Engine fact found on the way: a container on an `--internal` network gets no loopback port mapping on Docker 29.8.2, and `sandbox up` needs one, so a live demo project cannot simply be made internal.
- C4: a live test shows that from the run's scan network an external name does not resolve and the forwarder and a service resolve by name.
- E1: the live egress test failed because Squid logs a refusal as `TCP_DENIED_ABORTED/403` when the client hangs up before the error page is written (the client had its 403): the reader accepts both and waits for the denial lines themselves. Squid did refuse the request.
- D4: the doctor's `tools` row without a "not installed:" part is an empty list (`harness.tools_not_installed`).
**Root cause:** Each hook finding came from a shape the earlier rounds had not tried (a loop over here-strings, an option the table lacked, a launcher outside the table, a link, a folder above a guarded file); each was found by a reviewer reading the code against the hook's own bar, not by the plan.
**Severity:** Major

## 2026-12-10 — plan 3: the extra round after the final wave's re-review

**Problem:** The re-review of the final wave found a `--rootfs` entry that made the docker reader take the command for the image, link resolution that a repository of thousands of tiny links could run past the hook's timeout, a proxy lock that followed a planted link, and a closed list of writers for link resolution.
**Fix:**
- `--rootfs` is a boolean flag of podman and nerdctl, so it moved from the value tables of the hook and the guard to the hook's flag table; a test now checks that no known boolean of `run` and `create` stands in either value table, and a value given to a flag with `=` makes the reader look at every word.
- The hook resolves links with its own loop (40 follows a word, 64 KiB of link text for a command, the deadline checked on every follow) instead of `os.path.realpath`; past a bound a project under test asks with "too complex to read in time", and a scanner in the same command is still denied first. The README claim that a text "can no longer make the hook silent" is replaced by the bounds and the residual.
- `locking.py` opens every lock file with `O_NOFOLLOW` and requires a regular file (`LockUnsafe`, a `LockTimeout`), so a planted link, a dangling link or a folder at `egress.lock` or any `.lock` of the ledger, approvals and buckets is a refusal (exit 4 for the proxy lock) and never a write through the link.
- Every path-shaped word of a command that is not read-only (an operand, a `--option=PATH` value, a quoted path inside `python3 -c`) is resolved through links under the same caps, so `curl -o`, `wget -O`, `sort -o`, `yq -i`, `git checkout --` and the rest of an open list of writers ask on a link operand; read-only programs stay silent and 803 documented command lines gained no new ask or deny.
- The docs no longer call the list of what the hook cannot see exact: they name what the re-review found unread (`ctr run`, `crictl exec`, `lxc`, `machinectl shell`, `pkexec`, `coproc`, `kubectl create job`, `docker stack deploy`, scanner text fed to a container's shell), and the README says a hard link and `git clean -fdx` or `git stash -u` are not seen.
- The nested `find -exec`, `-ok`, `sh -c` shapes (2 to 4 s at 256 KiB, inside the 5 s clock) and the link maze are in the hook's timing tests.
**Root cause:** Each was a reading of the hook against the bar its own earlier round set (bounded time, fail closed, never weaker): a table entry copied from the wrong help text, a library call used where the bound mattered, a lock opened as a data file would be, and a list closed where the risk is open.
**Severity:** Major

## 2026-12-10 — plan 3: the closing fix of the extra round

**Problem:** The re-review of the extra round found that one word with more than 40 links ended the whole resolution loop outside a project under test, so every later path in the command went unresolved (a regression against the first wave), that a value glued to a short option (`curl -oPATH`) was skipped, that ordinary multi-file commands (`git add`, `pytest` on 70 files) now asked, and a README line that said "link text" for what the code counts as path and link text.
**Fix:**
- A word the hook cannot judge is skipped outside a project under test and the next word is still resolved, with a budget of its own; inside a project it still asks; the other `except` clauses around loops (`_scan`'s work budget, `_consent_command`, the body readers) end in an ask or in the text rule, not in silence.
- A value glued to a short option is resolved when what follows holds a `/` (every start within the first 16 characters, because `-outPATH` does not say where the option ends) or names something that exists in the working directory.
- The 64-word cap is gone: the budget (256 KiB of path and link text for a command) and the deadline bound the work, and a command past either asks inside a project; 70 and 500 ordinary files are silent.
- The README says what the budget counts, path and link text.
**Root cause:** A `try` placed around a loop instead of inside it, a skip rule written for `--option=value` only, and a word cap that was meant for time and was also counting ordinary arguments.
**Severity:** Major


## 2026-12-10 — plan 4, task 2: the safety-core carry-overs of plan 3

**Problem:** The plan 3 reviews left parked items in the hook, the guard's tool reader and the masker: launchers neither read (`ctr run`, `crictl exec`, `lxc` and `incus exec`, `lxc-attach`, `machinectl shell`, `systemd-nspawn`, `oc rsh`, `podman machine ssh`, `pkexec`, `coproc`, `perf record -o FILE COMMAND`, `kubectl create job --image=...`, `docker compose up SERVICE`, scanner text fed to a container's shell), an importer relaxation that trusted any path whose last component began with `python`, glued short-option values with a `=` or a longer slashless name, a second `--rootfs` and `exec --rootfs`, three masking tails, and four README and SKILL sentences that were true only in part.
**Fix:**
- C1: the launchers went into `_WRAPPERS` of the hook and of the guard (held equal by a test); a launcher that runs a command only after a subcommand (`lxc exec`, `ctr run`, `crictl exec`, `incus exec`, `machinectl shell`) is read only after that subcommand (`_LAUNCH_SUBCOMMANDS`, also held equal), so `lxc list` and `lxc launch ubuntu nuclei` stay silent; the options that stand between a launcher's positional words and its command are skipped (`perf record -o FILE nuclei`, `timeout 5 -- nuclei`, which were not read before); `oc rsh`, `kubectl create`, `podman machine ssh` and `docker compose up|start|restart|create SERVICE` are read through the container reader, and a here-string, heredoc or pipe that feeds a container's shell (`docker run -i alpine sh`) is read as the shell inside reads it. The SEC:44 rule that needs no list was not adopted: it would ask on `git commit -m nuclei`. `docker stack deploy` is not asserted either way (its image is in a file); the docs list it as unread. The options of the new launchers are from manual pages, `ctr` from its own `--help` (2.2.5); `lxc`, `incus`, `crictl`, `machinectl` and `systemd-nspawn` were not installed, so their value options are still unchecked.
- C2: `tools.is_plugin_python(word)` accepts a bare `python`, `python3` or `python3.N`, or an absolute path of one of those names whose real path is the interpreter the plugin runs on (or what those names resolve to on `PATH`); `python2`, `./python3` and `/tmp/evil/python3` get no importer relaxation. An absolute path to another interpreter of the same machine (`/usr/bin/python3` when the plugin runs on another) is now judged like any other command: use the bare name.
- C3: a word that holds `=` is read as a glued value too, not only as `--option=VALUE`, and every suffix of a slashless glued word that names something in the working directory is resolved (the last 255 characters at most, since a longer name cannot exist), with the deadline looked at on every word.
- C4: every `--rootfs` of a `run` is read again from after its path (the first eight), so two of them no longer ask where one denies; `exec` has no `--rootfs`, so there it is an option the reader does not know and looks at every word.
- C5 (recorded only, as the plan rules): malformed python flag clusters such as `-s-m-m` and `-exec` after `python3` are still read more loosely than at 456dbf0a; a decoder of last resort is not built.
- C6: `tests/engine_options_check.py` diffs `docker|podman|nerdctl run|create|exec --help` against `_DOCKER_VALUE` and `_DOCKER_FLAGS`; it is a script and not a unit test, because a unit suite must not depend on the engines of the build machine. On this machine podman and nerdctl are not installed ("not installed: unchecked"); docker was not run, by the task's rule. Still unchecked: the boolean-versus-value split of podman and nerdctl.
- D1: the masker reads a double-quoted value through `\"`, treats a backslash before a line break as part of the word (flag values, tokens, `Name: value` lines, `Bearer` credentials) and reads URL user-info up to the first unescaped `@`.
- E1 to E4: README and the qa-guard SKILL now say that the 4096-character rule asks only for the target of a writer or a redirect (any other word that long is skipped), that the 5 s clock asks outside a project under test too, that the working directory's text is charged once for every relative word, and what the hook reads and does not read after C1.
**Root cause:** Each item was a table or a reading written for the shapes the reviews had named, and a list written as "exact" (the unread launchers) that the next review outgrew; the importer match used a basename where the rule said a program name; the glued-value reader assumed the option letters end where a `/` or `=` begins.
**Severity:** Major

## 2026-12-10 — plan 4, task 2: the review of the carry-over fixes

**Problem:** The review of task 2 found a regression against b6fd46c8 (a program path that starts with `-` after a launcher's positional word, `timeout 5 -x/nuclei -u URL`, was denied before and silent now), a masking regression (URL user-info whose password ends in a backslash, `https://user:pass\@host`, was masked before and visible now), and four smaller things: `systemd-nspawn --private-users nuclei` (an option with an optional argument listed as one that takes a value), `coproc NAME nuclei` and `coproc NAME { nuclei; }` unread, a deadline test that could not fail, and backslash-CRLF in user-info.
**Fix:**
- The option scan after a launcher's positional words (`_skip_positional`) skips words the old reading took for the program. Where it skips something, the old reading is kept as another reading of the same segment (`_Peel.alts`, at most eight forks for one segment, past that every word is looked at); the hook judges every reading, the guard's `tool_of` returns a table tool or shell found by one. `coproc NAME COMMAND` and `coproc NAME { COMMAND; }` are read the same way (the word after `coproc` is the name or the command).
- User-info is read to the first unescaped `@`, and when there is none, to the first `@` as before; its escape is the one the flag values use, so a backslash before CR LF continues it.
- `--private-users` left the `systemd-nspawn` value table (its argument is given with `=`); `--ambient-capability`, `-Z`, `--selinux-context`, `-L` and `--selinux-apifs-context` joined it; a test lists the optional-argument options of the new launchers and checks none is a value option.
- The deadline test sets an expired clock after the command is read and checks that only the glued-path reading raises it (a deadline of 0 made the hook ask at its own check, so the test proved nothing); it fails when the check is removed.
**Root cause:** A rescan written as "skip what looks like an option" without keeping the older reading of the same words; a regular expression that read an escape where the old one read a plain character, without the old reading as a fallback; a table entry copied from a synopsis without checking whether the option's argument is optional; a test whose condition was met by an earlier check.
**Severity:** Major

## 2026-12-10 — plan 4, task 2: the second review of the carry-over fixes

**Problem:** The fix of the first review kept the old reading of a skipped launcher option as a second reading of the segment (`_Peel.alts`, up to eight forks). It never reached the stdin, here-string and heredoc readers (a dash-leading shell fed by a pipe, a here-string or a heredoc was decided less strictly than at b6fd46c8), a chain of launchers used the forks up and then looked at every remaining word without charging the work budget or the clock (a 256 KiB chain hit the hook's timeout, against 0.5 s before), and past the cap readings were dropped instead of failing closed.
**Fix:**
- The forks are gone, from the hook and from `tools._resolve`. Each launcher states one grammar. Kind A (`timeout`, `taskset`, `chrt`, `flock`, `faketime`, `chroot`): options stand before the positional words and the first word after them is the program, whatever it starts with (GNU `timeout 5 -x/sh` runs `-x/sh`), which is exactly the reading of b6fd46c8; a bare `--` right after the positional words ends the options. Kind B (`perf`, `ctr`, `lxc`, `incus`, `crictl`, `machinectl` and the other launchers read since plan 4): options may follow the subcommand, and a word that starts with `-` where an option is expected and whose basename is a name the reader looks through (a scanner, a launcher, a shell, an interpreter, an engine), or that holds a `/` and is no known option with its value attached, is read as the program and asks (a scanner basename is denied); for `perf`, which b6fd46c8 already read, the old program word stays the program.
- `coproc NAME COMMAND` is one reading: the word after `coproc` is the name when it is an identifier that is no program the reader knows.
- A heredoc or here-string that a shell reads only by a reading the hook did not make before (a launcher it did not know, a shell inside a container) is also read as text that is not run, so the ask that text had before stays.
- One linear pass: `_peel` has no recursion, and the work of the new readings is charged to the same budget.
**Root cause:** A second reading added to a reader that has three other consumers of the first one (here-strings, heredocs, pipes); a fallback that looked at every word without the budget; and a cap that dropped what it could not read where it had to ask.
**Severity:** Major

## 2026-12-10 — plan 4, task 3: app services without a route out, ports opened by a publisher (B1)

**Problem:** The services under test kept their project networks, with the internet and the host gateway of a default bridge, so an SSRF payload could make the app fetch from outside. Making them internal had failed in plan 3 because a container on an internal network gets no port mapping on Docker 29.8.2.
**Fix:**
- `sandbox._override_text` drops every port binding and marks every network of the run `internal: true` with the gateway-isolation options (the implicit `default` and each declared network too); after `compose up` every network that Compose labelled for the project is inspected and `up` exits 4 unless it is internal with no gateway. A project network named `publish` (or ending in `_publish`) is refused like `qa_scan`.
- `publish.py`: a container `qa-<run>-pub` (`qa-<run>-pub-<purpose>` for another user such as MobSF later) of the pinned `python-slim` image on the run's plain bridge `qa-<run>_publish`, one of the only containers the sandbox itself creates on a non-internal network (the egress proxy of a staging session is the other kind of container with a route out). It opens `-p 127.0.0.1::<slot>` (Docker picks the host port), runs `forwarder.py --listen 0.0.0.0` and is joined to `qa_scan` and every project network after it started. Live on 29.8.2: the mapping survives `docker network connect` of internal networks, and a service container has no default route, `connect` to a documentation address fails with ENETUNREACH and a name does not resolve.
- `provision.docker_argv(publish=...)`, `provision.Publish`, `provision.connect_argv`/`disconnect_argv` and the `_check_network` rule: the publish network only for `python-slim` under a publisher name of the same run; a scanner never joins it. `forwarder.py --listen` (`127.0.0.1` default, `0.0.0.0` for a publisher; a map must start with the listen address).
- A reset keeps the publisher (so the host ports do not move): it takes it off the project networks before `compose down` (an endpoint keeps a network from being removed) and joins it again after `up`; a publisher whose mappings changed is replaced. `publish.stop(purpose)` removes one publisher alone; only `sandbox down` (and a failed `up`/`reset`) removes the publish network.
**Root cause:** Publishing through Docker needs a non-internal network, and the scanners share the forwarder's network namespace, so the forwarder could not be the container with the route out.
**Severity:** Major

Live-suite notes: `mailpit version` checks for a release online, so the demo seed now passes `--no-release-check` (the service has no route out any more); Compose now reports no published port, `docker port qa-<run>-pub` does.

## 2026-12-10 — plan 4, task 3, fix round 2: networks are verified by label, a short container list fails closed

**Problem:** The review found that `connect_argv` accepted any plain network name after round 1, nothing checked whose network a publisher joined, a project network with an explicit `name:` is shared between two runs of a project, an empty or short `docker ps` made the network check pass on what it did not see, and an engine that could not be placed was assumed local.
**Fix:**
- Live on Docker 29.8.2 (Compose 5.2.0): a network created under an explicit `name:` carries Compose's project label (`<project>`), its network-key label and the labels the override adds; a second project that names it gets a warning (`a network with name X exists but was not created for project "Y"`) and adopts it when the configurations match, and with the run label differing it tries to recreate it and the engine answers `error while removing network: network X has active endpoints` (`up` exits 4). A network made by hand is refused by Compose (`found but has incorrect label ... set to "" (expected: <key>)`). Its `compose down` also reaches the adopted network by name.
- The override puts the run label on every network of the run (an explicit `name:` too) and `run_networks`/`down` clean by that label; `publish.start` inspects every network first (name equal, internal, this run's label or this run's Compose project label) for every caller; `_check_project_networks` applies the same rule after `up`.
- `_project_networks` fails closed: listing or inspecting errors, and fewer containers than `scale`/`deploy.replicas` (one by default) for a service of the merged configuration, are exit 4. `refuse_remote_engine` refuses an engine whose context it cannot read and names `DOCKER_HOST=unix://<socket path>`. A failed `compose up` now reports its last error line.
**Root cause:** Round 1 widened the connect rule for explicit names without a check of whose network it was, and read "no containers" as "nothing to check".
**Severity:** Major

## 2026-12-10 — plan 4, task 4: the pinned sdkmanager is a shim, so the SDK is unzipped by hand and no licence file is written

**Problem:** The plan expected `sdkmanager --licenses` to prompt per licence, so that an answer loop could say yes to listed ids only. A real run with the pinned Temurin 17 JDK printed "The --licenses option is no longer needed", exited 0 and asked nothing. The same `bin/sdkmanager` of cmdline-tools 24.0 is a shell shim that runs `bin/android`; on a call that does work (`--list_installed`) that binary printed "Downloading Android CLI...", wrote a 67 MB binary under `~/.android/bin/`, unpacked a bundled JRE, printed a usage-data notice that names `--no-metrics`, and spooled a metrics record. None of that is pinned, and the shim text offers no switch against it (its only variable, `ANDROID_CLI_BIN`, names another binary to run). `bin/avdmanager` and `bin/apkanalyzer` are classic start scripts that `exec` the JVM and do not use the shim.
**Fix:**
- `provision.py` never runs `sdkmanager`, `avdmanager` or `android`: each Google zip is downloaded, compared by sha256 (computed at pin time) and sha1 (Google's), unpacked into a new empty folder by `safe_extract_zip`, and its `Pkg.Revision` compared with the lock before it is moved into the SDK layout.
- Consent is the human's `--yes` on a plan that shows the licence ids, the address of the terms (`https://developer.android.com/studio/terms`) and `licence_sha256`; before anything is unpacked the installer fetches Google's repository XML and refuses (exit 5) when the licence text hashes differently. No `licenses/` folder is written, so Gradle cannot download a part the lock does not pin. If the first Gradle build needs one, the fallback (not built) is hash files for the listed ids with `android.builder.sdkDownload=false`.
- `sdkmanager --list_installed` does list hand-unzipped packages (a `source.properties` is enough), which answers TOOLS item 1 for listing; whether `sdkmanager --install` accepts them was not tried.
- The JDK and Node archives hold relative links, so `safe_extract` takes them only under `"links": "inside"`, after every file, and refuses one that resolves outside the folder. The pinned Node moved from the plan's 24.15.0 to 24.24.0 (LTS, 2026-12-07). Every other pin was unchanged on 2026-12-10; the MobSF digest was read with `docker buildx imagetools inspect`, no image was pulled.
- mobsfscan runs Semgrep as a child process named `semgrep`, so its virtual environment's `bin` must be first on `PATH`; libsast passes `--metrics=off`, and `mobile_env` also sets `SEMGREP_SEND_METRICS=off`.
**Root cause:** The plan was written from the 2025 behaviour of sdkmanager; Google replaced the tool's body with a shim in the 2026 cmdline-tools while keeping its name and options.
**Severity:** Major

## 2026-12-11 — plan 4, task 5: what the read-only Scaleway calls showed, and why a machine is deleted on every failure path

**Problem:** The plan wrote the lease module from the SDK sources and the public catalogue only. Three of its guesses were wrong, and one design point decides whether money is lost.
**Fix:**
- Read-only `GET`s of 2026-12-11 (offers in two zones, the OS list, the project's SSH keys) set the parser: prices and fees are money objects (`units`, `nanos`), not numbers; `cpus`, `memories` and `disks` are lists (two CPUs make 12 cores on the `EM-B112X-SSD`, memory is decimal bytes, a disk `type` is `SSD`, `NVMe`, `HDD` or `MMC`); the offer name is `EM-A610R-NVME`, not `NVMe`; the OS list names the system `Ubuntu` with the version `24.04 LTS (Noble Numbat)` (the plan's `version == "24.04"` matches nothing) and carries the login user as `user.default_value`, so the user is read from there and never written as a literal; the project's SSH key carries `public_key`, which is what `DEEP_QA_SSH_KEY.pub` is matched against.
- A machine is deleted on every path after the order: the deadline is armed before the first wait, any exception (a timeout, an install error, SSH that never answers, a ledger that cannot be written, a signal) runs the delete path, and an order that got no clear answer is looked for by name and tag. A GPU, ARM or RISC-V offer is never picked. `POST` is never repeated (it could rent twice); `GET` and `DELETE` are.
- A prepare script cannot test `/dev/kvm` in the session that added the group, so `lease.py prepare` reconnects first.
**Root cause:** The plan could not see a real answer before the first read-only call, and a spend control that depends on one happy path loses money on the others.
**Severity:** Major

Not yet checked live (needs a paid run): whether a tag with a colon is accepted, the exact shape of a created server, the error a Mac gives before `deletable_at`.

## 2026-12-11 — plan 4, task 5, fix round 1: an order whose answer is lost, and a deadline that does not need the state file

**Problem:** The review found two ways to pay for a machine nobody tracks. A signal (turned into `SystemExit`) or a cut connection that is not an `OSError` (`IncompleteRead`, `BadStatusLine`) while the order was on its way left a machine with no record and no deadline, and the one lookup by name could miss a machine that is listed late. Smaller: the deadline needed `leases.json`; a lost tag made `delete` refuse our own machine; the deadline could start one paid hour more than reserved; a missing ledger entry lowered the counted spend; a user timer dies at logout without linger.
**Fix:**
- The order is wrapped for `BaseException` and the client turns every `http.client.HTTPException` into "no answer". The lookup by exact name runs about a minute; the deadline is armed (and the money reserved) before a found machine is deleted, and armed anyway, by name, when none is found.
- The deadline's environment file carries the lease facts, so `delete --lease` and the sleeper work without `leases.json`; failure handlers use the record in memory.
- A machine is ours by tag and run id, or by the record's id and exact name; an answer without a project id is refused; a record is closed as gone only after a 404.
- The deadline is five minutes before the end of the last reserved hour, with `AccuracySec=1s`; a non-root user gets a system timer, else a user timer only with `Linger=yes`, else the sleeper.
- The spend per lease is the larger of the ledger's and the record's figure.
**Root cause:** The first version treated the order as one call that either answers or raises `ApiError`, and kept the only copy of what the deadline needs in the file the deadline was meant to outlive.
**Severity:** Critical

## 2026-12-11 — plan 4, task 5, fix round 2: arm first, then do anything that can fail or wait

**Problem:** Round 1 armed the deadline after the look for a lost machine, and the look sat in a handler that a signal could pass through (`except Exception`), could last minutes (each look was a GET with three attempts) and ran in the `except ApiError` branch that its `BaseException` sibling does not cover. The tag-mismatch delete ran before any record, deadline or ledger entry existed, and a signal between the order's answer and the first save was unguarded. A crash between the write and the replace of the environment file left a file with the key.
**Fix:**
- One critical section from before the order until the record is saved and a deadline is armed, with SIGINT, SIGTERM and SIGHUP blocked (`pthread_sigmask`) and no retry inside: a signal is raised after the section, with the deadline armed (by id when the order answered, by name when it did not). The mask alone is not enough: a signal sent to a process can be taken by another thread, and Python then runs the handler in the main thread at once (a full test run showed it), so the handlers are also swapped for one that only notes the signal. The detached sleeper is started with the mask cleared.
- After it: the ledger reservation, the tag check (a mismatching answer is recorded as the order's own, `trusted_id`, so the deadline can remove it), the look for a lost machine (90 seconds by the clock, one attempt per look), deletes and waits. A failed delete leaves the deadline in charge, and the message says so.
- The environment file is written through a temporary file removed in a `finally`; the delete path also removes a stray `<id>.env.new`; the deadline unit retries after 60 seconds; `prepare` refuses a lease that has no machine yet.
**Root cause:** The order of the steps put work that can fail, wait or be interrupted ahead of the one step that makes any of it safe.
**Severity:** Critical

## 2026-12-11 — plan 4, task 5, fix round 3: every failure of the arm is an arm error, and the sleeper does not give up

**Problem:** The arm step caught only `Stop`, `OSError` and `ValueError`; a lock that timed out (`LockTimeout` is a `RuntimeError`) or a `SubprocessError` escaped the section and the handler re-raised without deleting a machine that was already ordered. The sleeper's tries ended twelve minutes after the deadline once its pause was cut to a minute. The save in the delete path let the same lock error turn a successful delete into a "may still be running" warning.
**Fix:** every exception of the arm becomes the arm error, and a failing manager falls back to the sleeper; the handler no longer asks whether the order was sent (the server id is set only after it answered); the sleeper retries every minute for a day; the budget lock is taken before the signals are held and kept to the end of the section, and a signal noted right before the order stops it from being sent; every distinct noted signal is sent again; the look for a lost machine is measured with the monotonic clock; a test pins the sleeper's cleared signal mask.
**Root cause:** An exception list written from the failures seen so far, instead of "anything".
**Severity:** Major

## 2026-12-11 — plan 4, task 3b, fix round 1: the ignore reader is held to the engine, covers are labelled volumes, Compose's own reads are refused

**Problem:** The review built real images. `.deep-qa` then `!**/ledger.jsonl`, and `*` then `!**/*.md` (the allow-list idiom), shipped the run's files while the reader accepted them; a LINE SEPARATOR (U+2028/2029) and NEL (U+0085) split a pattern line in the reader but not in the engine, and `\d` was read as the letter d where the engine reads a digit class; a project `.env` that resolved into the state folder fed it to the app; the cover of a `volumes_from` source was an anonymous volume without the run label.
**Fix:**
- After the last line that excludes the folder, every `!` line refuses unless its leading plain path names cannot be the state folder or lead to it (`!src`, `!docs/*.md`); a `!` line starting with a wildcard, class, escape or `**` always refuses. Lines end at a line feed only, Go's white space is trimmed, `\` plus a character is the regular-expression escape (`\.`, `\d`), a bracket class is passed through, `+(){}|^` mean themselves, and a pattern the reader cannot place excludes nothing. `tests/live` builds about forty ignore files for real (`FROM scratch` + `COPY . /x`, local export, no image) and compares what shipped with the verdict; a scratch fuzz of 800 random ignore files found no accepted file that shipped state.
- `dockerfile_inline`: checked with `docker compose build`, BuildKit reads `<context>/.dockerignore` only (`Dockerfile.dockerignore` is ignored), and the reader follows it.
- The cover of a `volumes_from` source is a named volume `qa_cover_<hash>` (per service and path, `nocopy`, run label); a clean-up by label removes it; every service drops `SYS_ADMIN` (no unmount of a cover from inside, checked live: EPERM); `_override_text` needs `root`.
- `compose_read.walk` refuses a project `.env`, an `include` path, `env_file` or `project_directory`, and an `extends` file inside the state folder; messages name project paths and say what to do.
**Root cause:** The first reader judged re-includes on a few made-up child names, took the escape rules and line splitting from Python's habits, and nothing compared it with a real build.
**Severity:** Critical

## 2026-12-11 — plan 4, task 3b, fix round 2: BuildKit is asked, not the ignore file

**Problem:** The re-review built real images again. `*`, `!**/*.md`, `.deep-qa/` (exactly the line the refusal told the user to add) and `.deep-qa`, `!**/ledger.jsonl`, `.deep-qa` still shipped the run's files (BuildKit decides a child against its parent's result for each pattern, so "the last excluding line wins" is wrong), and `***/.deep-qa` shipped the state (Go reads `***` as `**` then `*`). An `extends` inside an included file is resolved by Compose from the include's `project_directory`, which the walk did not look at (checked with `docker compose config` 5.2.0: a link there into the state folder fed the state file's service to the project).
**Fix:**
- The static ignore reader is gone. `_ignore_problems` runs a probe build per build context and per additional context that holds a state path: `FROM scratch` + `COPY ["<path>", "/probe/"]`, `docker buildx build --no-cache --output type=local` into a 0700 folder outside the project, no image. Placement checked live for each kind: the probe Dockerfile has the service Dockerfile's name with its `<name>.dockerignore` copied beside it (it wins over the context's `.dockerignore`), an inline Dockerfile goes through stdin (`<context>/.dockerignore` only), an additional context is `--build-context name=dir` beside an empty main context (its own `.dockerignore` applies). "not found" on the path means kept out; success means refuse with the line to add; any other failure refuses. `.deep-qa/**` after `!**/*.md` is what fixes the bypass (`.deep-qa/` alone does not).
- `tests/live` holds each verdict to a full `COPY . /x` build (about fifty ignore files, the bypasses and `***` included) and to `docker compose build` for the default, named, inline and additional-context kinds, each with and without a Dockerfile-specific ignore file; the `SYS_ADMIN` test asserts the merged `cap_drop` of `compose config` and each container's `HostConfig.CapDrop` (a failed `umount` proves nothing: it fails without the drop too).
- `compose_read.walk` resolves `extends` from the file's folder and from the `project_directory` of the include that brought the file in (and passes it on to nested extends), and refuses a file that lands in the state folder.
**Root cause:** Re-implementing the engine's pattern rules in a second language; each review found another divergence that a real build showed.
**Severity:** Critical

## 2026-12-11 — plan 4, task 3b, follow-up F1: the probe exports nothing

**Problem:** The probe wrote a full copy of `.deep-qa` into a temporary folder (`--output type=local`) whenever the ignore file did not keep it out, and a SIGTERM during the probe left that copy behind; a `BUILDX_BUILDER` naming a remote builder would have received the state; the "cannot be checked" message quoted the first line of the build output (progress); an additional-context name reached the probe Dockerfile unchecked.
**Fix:** `--output type=cacheonly` (checked live: the same verdicts, nothing written), `--builder default`, the Compose allow-listed environment (no `BUILDX_*`), the last `ERROR:` line in the message, and the context name matched against `[A-Za-z0-9][A-Za-z0-9._-]{0,62}` (anything else refuses with "rename it" and no build).
**Severity:** Minor

## 2026-12-12 — plan 4, task 14: the first live Android run on a leased machine

**Problem:** Everything in the mobile surface had been built against documented behaviour and fakes. One Elastic Metal machine (EM-B112X-SSD, `fr-par-2`, about EUR 0.26 per started hour), one API 35 emulator, two
demo apps (Damn Vulnerable Bank, MIT; an Expo blank template) and the pinned tools answered the UNVERIFIED lists of tasks 4 to 13. Five things were wrong and are fixed, each with a test built from the recorded output:
- `avdmanager` refused the unpacked emulator (`"emulator" package must be installed!`): its zip has no `package.xml` and avdmanager's own loader writes one for every other package but not for it. The lock marks
  the emulator `package_xml: true` and `provision.py` writes that one file; a file of ours for the system image as well hid its details (`contains no system images`), so no other package gets one.
- jadx failed at its first directory in the read-only container: java takes `user.home` from the password file (`/root` for uid 0), not from `$HOME`; `JADX_OPTS` names `-Duser.home=/jadx-home`.
  And jadx 1.5.7 exits **3**, not 1, when it finished with errors and wrote its tree.
- MobSF answered 500 `no such table` on every scan: its entrypoint writes a Django migration into the application folder (read-only here) and it tries to download its own jadx at each start. A memory folder for
  `mobsf/StaticAnalyzer/migrations` and the pinned jadx mounted where MobSF 4.7.1 looks for it make an offline scan complete in about 30 seconds.
- The system-CA script failed with `bind mount into <pid>` when an app process of the zygote's children ended between the list and its bind; a process that is gone is skipped.
- The live harness itself: `lease.py create` prints the price and the licence plan before its JSON, a sweep right after a delete lists the machine as `deleting`, and a cleanup that is a `tearDownClass` line is
  skipped by a failed `setUpClass` (the first proof lease was deleted by its own cleanup for that reason: the cleanup is `addClassCleanup`, registered before the order).
**Fix:** `provision.py`, `tools.lock.json`, `mobsec_cmd.py`, `install-system-ca.sh`, `tests/live/lease_harness.py`; recordings under `tests/fixtures/*/live/` and the answers in the references of `mobile-qa`.
**Root cause:** Each of them was a fact of the real tool (a zip layout, a JVM default, an image entrypoint, a race with the device's processes) that a manual page does not state.
**Severity:** Major

## 2026-12-12 — plan 4, task 14: what the live run left open

**Problem:** (1) Maestro over the forwarded adb server was not steady: about half of the runs lost the device at the first `launchApp` (`device offline`, `Device server died`), a folder of two flows failed its second flow,
and the same flows passed in the next run; the emulator itself stayed online when idle. The live suite restarts the device and runs the flow again (at most three times) and counts the tries; the plugin does not. (2) The pinned SDK
(platform 35, build-tools 36.0.0) cannot build an Expo SDK 58 app: React Native 0.88 asks for compileSdk 37, build-tools 37.0.0, NDK 27.1.12297006 and CMake 3.22.1, and Gradle may not download them. (3) The demo backend has no
object ids in its paths, so the role matrix of its traffic has no cell to run. (4) `adb emu` (snapshots, the console) does not work through the forwarded server. (5) Not exercised because nothing crashed: Monkey's crash and
ANR text, `crash-report.txt`, a pinned app's handshake wording, `curl` on the image for the CA check. (6) `test_09` (`device.py dump --screen`, `flows.py add`, `codify.py plan` and `write`, then `maestro check` and a re-run of the written file) was
never run to a pass: the machine of the run was deleted by the class before it was fixed, and a second order was refused by Scaleway twice (`HTTP 403: quota(s) exceeded for this resource`, right after the delete), so the whole class has not run
green on one machine in one go (every other test passed on the machine, one after another).
**Fix:** none yet; each is written up in the reference it belongs to (`android-emulator.md`, `building.md`, `traffic.md`, `monkey.md`, `maestro.md`) with what a fix needs.
**Root cause:** (1) unknown; (2) the lock was written before an app was built; (3) the choice of a demo app; (4) the adb client connects to the console on its own machine.
**Severity:** Major for (1) and (2), Minor for the rest.

## 2026-12-12 — plan 4, task 14, fix round 1: what the second live session found

**Problem:** The second session (one lease, 13 tests, 33 minutes, EUR 0.263) was run to answer the list of the first one. It passed 8 tests, and the 5 that failed each found something that the unit tests had not:
(1) The guard refuses a check request from the device to a `third_party` https origin (`third-party-observe-only`; the request is class `mutate`), and `ca-install` read the refusal as a TLS failure and failed. The
CA's trust is therefore **still not verified**: the demo backend is http, no https request went through the proxy, and the refusal is now a `verified: false` note, not a failure.
(2) The NDK zip is not extractable by `provision.py`: it holds 35 relative symbolic links and two header files that differ in case alone. `build_app.py --install-sdk-parts` stopped with exit 5 and no message. The
lock entry says `"links": "inside"`, the zip extractor makes such links with the check of a tar link, and these Linux-only packages are compared case-exactly.
(3) Maestro's report said only `Unknown error` while its own log said `device offline`, so neither the plugin nor the live suite saw a lost device; both read `debug/.maestro/tests/*/maestro.log` now. The first
two runs after the first boot failed even with the driver stopped through the guard, and later runs passed with no restart, so stopping the driver is neither shown to be needed nor to be enough; the cause is not known.
(4) The tombstone's `>>> <package> <<<` line is 42 log lines after `Fatal signal` on the emulator (one `crash_dump64` line per thread), and the reader looked 11 on: a real `kill -SEGV` gave no candidate. The reader
looks 400 entries on and stops at the next `Fatal signal` line.
(5) `device.py up --save-snapshot` on `remote-kvm` is refused up front (the live suite's own step met the refusal).
**Fix:** `provision.py`, `tools.lock.json`, `traffic_cmd.py`, `maestro_cmd.py`, `mobile_results.py`, `device.py`, `tests/live/`; recordings `fixtures/android/live/logcat-*.txt`, `maestro/live/{report-unknown-error.xml,maestro-log-device-offline.txt}`.
**Root cause:** A fix made from documentation or from one session (a third-party origin as the CA check, a zip with no links, a report that names its cause, an 11-line window) is a guess until the next real run; the
Expo acceptance build and the CA's trust are still not proven on a machine.
**Severity:** Major

## 2026-12-12 — plan 4, task 14, fix round 2: the third live session

**Problem:** The third session (one lease, 14 tests, 75 minutes of tests) answered the re-review. Held: the NDK zip now unpacks and the Expo blank app builds on a lease (390 s, `com.example.expoblank`); test 02 (the
refusal of `--save-snapshot`) and test 09 pass. Not held: (1) The settle step (boot animation, background dexopt, quiet wait) added to `device.py up` did not stop the loss of the device under Maestro (3 of 3 runs lost after
it) and was removed again; the same loss happens with Maestro run on the leased machine itself, so the forwarded adb server is not the cause; at every loss the adb server logs `connection terminated: read failed` and the
device's `adbd` `write failed`, and a new transport appears 300 ms later. The cause is unknown. (2) The CA's trust is still not verified. (3) `test_08` failed once more because the capture's flow lost the device.
(4) My `test_10` fed whole logs to the reader and expected one oracle per window: a whole log holds all three (corrected, and re-run live in the fourth session: it passes, `crash_candidates` is `java: crash, native: native-crash, anr: none`).
Found offline on the way: a tombstone line was not tied to the signal's pid (a foreign crash could borrow the app's `>>> package <<<` line: a forged native-crash candidate); a lost run's report text, which is the app's, could demote
a real assertion finding, and `candidates()` did not know a run was lost (now: two exact line shapes of Maestro's own console and logs, a marker file, nothing built from a marked folder); the platform folder of the SDK parts check
was never found (`android-37.0` on disk, `android-37` asked); a zip link made early could be redirected by a later one (every link is resolved again after the last); case-exact names were allowed for every Android zip (now
only the NDK, by the lock); the doctor counted `android-build` as a missing tool.
**Fix:** `mobile_results.py`, `maestro_cmd.py`, `build_app.py`, `provision.py`, `tools.lock.json`, `doctor.py`, `tests/live/`; recordings `fixtures/android/live/loss-evidence-*.txt`, `fixtures/maestro/live/loss-investigation.json`.
**Root cause:** A cure guessed from one session (stop the driver, settle the boot) is a guess until it is measured: both were measured and neither held.
**Severity:** Major

## 2026-12-12 — plan 4, task 14, fix round 3: the size of the AVD

**Problem:** Maestro lost the device in most runs, in three sessions, and the cures tried (a driver stop, a settle step after the boot, `adb reconnect offline`, another renderer) did nothing. The fourth session ran
ten health-flow runs in a row for each candidate on a fresh boot (`fixtures/maestro/live/loss-rates.json`): the AVD's own RAM and cores passed 1 of 10, `adb reconnect offline` after each loss 1 of 10, `swangle_indirect` 1 of 10,
`guest` 0 of 10, and **4096 MB with 6 cores 10 of 10**. The loss rate alone understated it: 4 of the baseline's 9 failures carried neither line shape of a lost device, so the pass rate is the number to quote.
**Fix:** `device.py up` gives the emulator `-memory 4096 -cores 6` (all of the cores a local machine has when it has fewer than six; the free-memory preflight asks for 6 GB), with `--gpu`, `--memory-mb` and `--cores` to change them;
the note of a lost device tells the agent to check the device and run the flow once more through the guard, and the plugin never re-runs a flow itself.
**Root cause:** Not known beyond the size: the link between the emulator and the adb server drops and is made again on a small AVD. One measurement of ten runs per candidate, the winner last on a 24-core machine: it agrees
with every earlier session, and it is not a proof.
**Disclosure:** the answers file `fixtures/android/live/answers.json` is merged from the full run of the third session and this one (the stale whole-log `crash_candidates` is replaced by the re-run's); `flow-tries.json` says
what a retry means now (a run the plugin marked device-lost); the settle wait is recorded as tested and not helpful.
**Disclosure 2:** `flags: []` in `fixtures/maestro/live/loss-rates.json` means the AVD's own RAM and cores, as `device.py` worked before the 4096 MB and 6 cores defaults; the size itself was not recorded. `test_05c` could not reproduce that after the defaults (an empty list would have measured 4096 MB and 6 cores), so it now reads the AVD's size from `config.ini`, passes it to every candidate but the larger AVD as explicit flags, and records it as `avd_own` (`tests/live/android_apps.py` `loss_candidates`, unit-tested). Figures of the third session that the fourth session's recordings replaced (lease timings 921 s, 284 s, `prepare` 271 s; a tombstone 34 lines after the signal) are history in the references, with no fixture pointer.
**Severity:** Major

## 2026-12-12 — mobile-qa, deep-qa: the iOS live run on a Namespace Mac

**Problem:** A Scaleway Mac mini was not in stock, so the Apple silicon live check could not run; the first paid iOS run found four faults that the unit tests could not.
**Fix:** `lease.py` gained the kind `namespace-macos` (through `nsc`) and the Apple silicon kind at unit level. The live check ran on Namespace, six sessions of 4 to 6 minutes, each destroyed right after: `nsc create --ssh_key` takes the path of the `.pub` file (not its text); `nsc describe` prints `null` for a running ephemeral instance, so an instance is read from `nsc list` filtered by both labels (`cluster_id` is its id), and the id is also looked for under `cluster_id`; an Expo or React Native Debug build shows "No script URL provided" without a Metro server, so `build-ios-simulator` builds Release for them; a failed step's output now also shows the log lines that name an error (the tail alone ended in notes). Settled: Maestro runs over bare ssh with no GUI session, and MobSF takes a simulator `.ipa`.
**Root cause:** the documented shapes of `nsc` were guessed; the Debug configuration was chosen for Android's sake; the Expo SDK of the Android demo (58) needs a newer Xcode than the Namespace image's 26.1.1, so the iOS run uses SDK 54.
**Severity:** Major
**Pending:** the Scaleway Apple silicon live check (no stock on 2026-12-12; tests ran on Namespace).

## 2026-12-13 — mobile-qa, deep-qa, agents: the instructions for the mobile surface (plan 4, task 17)

**Problem:** The code of plan 4 ran live, but no instruction told an agent to use it: `mobile-qa` was a stub that said the full text arrives later, the Run steps had no place for a machine or a device, the Surfaces section still skipped
`android` and `ios` for "no surface skill", and the three agents knew only web, API and security.
**Fix:** `mobile-qa/SKILL.md` is the whole instruction (platforms and their limits, the device, the app, flows, Monkey, static security, traffic, verification, teardown). `deep-qa/SKILL.md` gained step 4a (a sweep that only lists, then the
price and the owner's budget for each of the three kinds, then `create`, `prepare` and the device after the sandbox) and step 12a (the device down, each lease deleted, a sweep that expects nothing left); the explorer takes `SURFACE` android or
ios, the verifier replays `MOB-` candidates (a Maestro run after `pm clear`, or the steps of `monkey_cmd.py replay` in order, stopping at the first failure) and counts them itself, the triager reads mobsfscan and MobSF candidates. The pins that said
leases and `remote-kvm` wait for plan 6 now say plan 4 and keep plan 6 for the remote Docker engine and the scan server.
**Root cause:** the tests of the earlier tasks pinned the plan-6 wording on purpose, so the docs could not move before the code did; the Expo SDK 58 build failure on Xcode 26.1.1 was recorded as a cause ("needs a newer Xcode") when it was one observation of one day, and
`ios-mac.md` now says so.
**Disclosure:** `lease.created` and `lease.deleted` wrote the surface `android` for every kind of lease until the 0.4.0 release prep, which fixed it (`lease.py` now passes the record's own surface, so an iOS lease is ledgered as `ios`); entries already in a hash-chained ledger stay as they were written.
**Severity:** Major

## 2026-12-13 — plan 4: the process rulings

**Problem:** Plan 4 settled questions while it was built that no code line explains: a budget, a deadline, a deferred tool, a name. The next plan must keep or consciously reverse them.
**Fix:**
- Plan 4 ran subagent-driven as plans 1 to 3 did, on `feat/stack-deep-qa` in its own worktree: no merge before plan 6, and a push only on the owner's word (Q1).
- A live run may rent at most EUR 20 of machine time: the live tests write `lease_budget_eur: 20` into their scope, while the plugin's own draft scope keeps `0`, so every `create` is refused until a human sets a budget. The budget is cumulative per run, the reserve of a new lease is the whole deadline (`ceil(ttl/60) x price + fee`) and the `lease.created` events already written count too (Q2).
- Every machine is deleted right after its tests and carries an independent deletion deadline from its creation. Elastic Metal is billed per started hour even powered off; a Scaleway Mac mini has Apple's 24 hour minimum and can be deleted only after `deletable_at`, so its deletion is scheduled right after the order and the live test ends at the schedule, with a follow-up sweep for the deletion itself (Q3).
- Macs for the iOS tests come from Namespace since 2026-12-12 (per minute, Xcode preinstalled, a server-side `--duration`); Scaleway Apple silicon stays in the code at unit level, its live check pending stock. The owner's standing yes to order a Mac is the price confirmation for the live test, within the budget (Q4).
- Deferred, with the cost if wrong in the plan: mobile-mcp, Appium and UiAutomator2, Frida (the pilots), `xz` archives and a provisioned Flutter SDK, cloud device backends and real iOS devices (they wait for a provider key), the split of `role_matrix.py`, a decoder of last resort for exotic python flag clusters, and autologin or a LaunchAgent on a Mac (Q5).
- A second container of the pinned image, `qa-<run>-pub`, is the only run container on a non-internal network and opens the loopback ports; the forwarder stays internal, because a scanner shares the forwarder's namespace and would inherit a default route. The app's services get internal networks only (Q6).
- The package id of an app lives in the app target's `match`; `kind: app` targets gain `platform` and `backends` (origins the app talks to, each covered by a `url` or `host` target), and the device host is never written into `scope.yml` (Q7).
- No new `pip` source kind: `pypi` gained a `python3 -m venv` plus `pip --require-hashes` fallback for a host without `uv` (a leased machine); the new kinds are `zip` and `android-sdk`. The Flutter SDK is not provisioned: `build_app.py` uses the `flutter` on `PATH` and records its version (Q8).
- The mitmproxy capture runs where the emulator runs; the device proxy is `127.0.0.1:P` after `adb reverse`, never a `10.0.2.2` target, and the allow-list addon of the device's origins is the control (Q9).
- The run steps of `deep-qa/SKILL.md` are not renumbered: the lease and device steps are `4a` and `10a` (it was `12a` until the final fix of plan 4 moved it before the report, so that the report shows the machines as deleted), so every citation of plan 3 stays valid (Q10).
- `create` prints the licence plan (`provision.py install --tool android-sdk` without `--yes`, with `licence_sha256`) beside the price, and `prepare` refuses without it, so the SDK terms are never accepted unseen (Q11).
- `sweep` and `delete` also match Scaleway Apple servers by the `deepqa-<run>-` name prefix, because a Mac has no tags, and refuse every other server; the doctor's `leases_remote` row lists machines read only whenever the Scaleway keys are set, without `--probe` (Q12).
- The deadline's environment file lives at a named 0600 path in the state home and is removed in the delete path; `DEEP_QA_SSH_KEY` is in the README table, `.env.example` and the doctor (Q13).
- The live harness registers its delete and sweep as a class cleanup before the create call, never only in `tearDownClass`, which is skipped when `setUpClass` raises after the machine exists (Q14).
- `monkey_cmd.verdict(signatures)` is real code (two of three identical signatures confirm) that `replay --attempts` documents for the verifier: a control named in the review focus must be something a test can fail (Q15).
- `passed_flows` returns the flow spec basenames and `check_flow` requires the flow's `name` to equal its file stem, so codify can never copy the wrong flow (Q16).
- Fixtures of a server that does not exist (`server-ready.json`, `apple-server.json`) are hand-written from the SDK shapes with placeholders until a live run records the real ones (Q17).
- A task adds its own `[[upstream.source]]` blocks (or `upstream: null` and a checklist line) when it adds a lock entry; the release task only checks them, and a task that edits README rows edits the pins in `test_docs` and `test_release` in the same commit (Q18).
**Root cause:** A plan written before the code, and a rented machine that costs money by the hour, cannot know which of two reasonable shapes the code will need; each ruling picked one and recorded the cost of being wrong.
**Severity:** Minor

## 2026-12-13 — plan 4: task rulings that changed behaviour

**Problem:** Reviews and live runs of plan 4 turned up behaviour, docs and tests that the plan did not describe; each line below is one ruling of the plan's record that changed the plugin, its docs or its tests.
**Fix:**
- Hook rows for developer tools: `adb`, `emulator`, `maestro` and the mitmproxy family stay in the guard's class table, but the hook asks about them only in a project under test (a working directory with `.deep-qa`) and is silent elsewhere; `ssh -L`, `-R`, `-D`, `-w` and the forwarding `-o` options ask under the same condition. This replaced the plan's global deny.
- The class of an adb command is an allow-list of read-only forms: an unknown subcommand is `mutate`, `monkey` anywhere in an adb command is `active-scan`, `dumpsys` is observe only for a read-only service, and the option reader models adb's own getopt (short clusters, abbreviated long options, a `-s` serial with a dot or colon is a target) and over-refuses when in doubt.
- A backend origin of an app target is covered by a `host` target, or by a `url` target of the same scheme, host and port whatever its path: backends are the app's own traffic seen by the capture proxy, while the scope still bounds our own requests by path.
- Every ssh command line of the plugin carries one shared option set from `sshopts.py` (`ControlMaster=no`, `ControlPath=none`, `HashKnownHosts=yes`, no agent or X11 forwarding, and `ClearAllForwardings=yes` on every call but the tunnel), and every connection to a rented machine adds `-F /dev/null`. Before the tunnel `ssh -G` must show no forward or `LocalCommand`, and after it `ss -ltn` must show every `-R` port on loopback only.
- The key of a lease lives outside the project, in the state home under a folder named by the hash of the project root; the timer and the sleeper need no project folder, a completed delete leaves a `.done` marker, a sleeper that ends without deleting leaves a `.lost` marker that `sweep` and the doctor report, and only `lease.py forget --lease ID --yes` clears a marker with no vouched facts.
- A machine is deleted on every failure path after the order: `POST` is never repeated, the span from just before the `POST` to a saved record and an armed deadline runs with SIGINT, SIGTERM and SIGHUP blocked, an order with no clear answer is looked for by name and tag, and a failed arm is an `arm_error`, never a reason to skip the delete.
- The pinned SDK is unzipped, never driven: `provision.py` runs no `sdkmanager`, `avdmanager` or `android` from the pinned cmdline-tools, checks sha256, sha1 and `Pkg.Revision`, shows the licence ids and the licence text's sha256 without `--yes` and re-reads the text with it; Task 7 later ran `avdmanager`, a plain JVM start script, with its homes under the tools folder.
- The commits that touch only `scripts/scrub_check.py` (vendor host suffixes for Node, Android and Scaleway, and a dotted quad followed by `+` or `%2B` read as a version's build metadata) ride the branch as their own commits so the owner can take them as a small PR of their own; the release task changes no gate file.
- Flutter's telemetry is switched off per run with `--suppress-analytics` and `FLUTTER_SUPPRESS_ANALYTICS=true`, never with the persistent `--disable-analytics`, which writes the user's own settings; a local build takes the user's `ANDROID_HOME`, `JAVA_HOME` (major 17 only) and node when set, and a lease always uses the pinned ones.
- Maestro never runs the user's flow folder in place: every flow and subflow is read once (`O_NOFOLLOW`, regular files, size-capped), checked on those bytes, written into a fresh 0700 folder of the run and run from that copy; `codify` writes the bytes that ran and passed, and a flow edited since its run is refused.
- A device UI dump is masked on its parsed form (parse with `xmlsafe`, mask every attribute and text by value, serialise) and an unparseable dump is removed; `masking.value_forms` gained the XML and HTML escaped forms, so every raw-byte scrub of a JUnit file, a MobSF report or a HAR sees them too.
- A Monkey `replay` prints `{"steps": [...]}` (the reset, then Monkey) with no top-level `argv`, so an old reader fails loudly instead of skipping the reset; the whole run sits in a `BaseException` handler that stops the device-side Monkey, and an empty `pidof` counts as no Monkey only when the device still answers `get-state`.
- jadx writes into a 2 GiB tmpfs inside its container and the tree is copied to the run folder only when it finishes, with a JVM heap and a memory limit inside the owner's 8 GB; an output that fills the tmpfs is a failed note and nothing partial is kept. The MobSF run key is registered with the scrubber for the command's lifetime, so a key straddling a cut edge is masked.
- For a lease, the guarded remote commands of the traffic capture reach the host through an alias (`Host deepqa-lease-<id>`) in a run-private 0600 ssh config, as `ssh -F <file> -- deepqa-lease-<id> <command>`, so no address ever reaches a command line the guard reads; a bare-IP `DEEP_QA_KVM_SSH` stays refused for capture.
- The capture's CA material lives only as long as the run's device (validity one day) and `device.py down` and `recover()` remove it on both sides; `recover()` checks every adb result, keeps its marker and warns unless the device is fully restored, and `down` with an active marker runs the full recovery before the emulator stops.
- The plugin never re-runs a flow by itself after a lost device (a hidden second `mutate` action): the note carries a hint telling the agent to check the device and re-run once through the guard, and the lost-device reading takes only Maestro's own stderr and logs in their exact shapes, never report or assertion text.
- An Expo app needs parts the first pin lacked (platform 37, build-tools 37.0.0, NDK 27.1.12297006, CMake 3.22.1): they are `android-build` lock packages verified like the others, installed only by `build_app.py ... --install-sdk-parts` (the human's agreement to Google's terms), and the preflight names the missing ones from the commit before Gradle runs.
- A Namespace Mac is the lease kind `namespace-macos`: the instance carries two labels (`app=deep-qa`, `deepqa-run=<run>`) and is ours only when the list filtered by both prints both; `nsc describe` prints `null` for a running ephemeral instance, so it can only prove an instance gone after a destroy; the deadline is the server's `--duration`, not a local timer.
- `xcrun simctl bootstatus UDID -b` is `mutate` because it boots the device, while `bootstatus` without `-b` stays `observe`; `nsc ssh <instance> <command...>` is a remote shell read like `ssh` by the hook, and every other `nsc` subcommand is not a scanner.
- The hook's contract for hostile padded shapes, "denied, or asked about, never waved through", is the accepted residual of the `nsc` reader: an agent that hides a scanner behind many distinct shell-syntax words gets a human prompt instead of a refusal.
- `lease.created` and `lease.deleted` carry the surface of the lease record (`android` for Elastic Metal, `ios` for a Mac) and no longer `android` for every kind; entries already in a hash-chained ledger stay as written.
- `lease.py sweep --kind namespace-macos` without `--run` lists every instance labelled `app=deep-qa` (a count and a count per run label, never an id or a cluster) and deletes nothing, and `--delete` still needs `--run`; the doctor's `leases_remote` row counts the same instances with `--probe` and says it could not check Namespace when `nsc` or its token file is absent.
**Root cause:** The plan could not see what a live machine, a real engine or a hostile command line would do; each line is the shape a review or a live session forced.
**Severity:** Major

## 2026-12-13 — plan 4 final fix wave: what the two whole-branch reviews forced

**Problem:** A code review ("with fixes") and a security review (two MEDIUM) over the whole branch of plan 4.
**Fix:**
- The mitmproxy family is read by its arguments, as `adb` is: only the plugin's own capture (loopback host, `allowlist.py`, a closed list of `--set` keys) is `observe`; replay, other addons, `--mode`, `mitmweb` and `mitmproxy` are `mutate`. The hook asks before `nsc create|run`, `scw ... create` and a write to the Scaleway or Namespace API, in every project.
- The run deletes its machines (step 10a) before it builds the report, because the report reads a deletion from the ledger; a lease closed as gone writes its `lease.deleted` entry once. A record in `leases.json` vouches for nothing: no key file, no voucher (`sweep` `unvouched`, `unproven`), and a `gone` on the record's word alone exits 4.
- Expo and React Native Android builds are `assembleRelease` (the debug keystore signs it; an unsigned APK is refused with the way out); the live proof (`tests/live/test_live_expo_release.py`) was written in that wave, did not run in it (the installer of the pinned local tools was refused), and then ran and passed at `15967a64` on one short lease: `assembleRelease` in 513 s, install, launch, one Maestro flow on the first try, no "No script URL provided" in logcat (all three tests; one Expo SDK and one blank template only, so a React Native app without Expo, Capacitor and other JavaScript frameworks stay unproven). `state.py end-run` refuses while a lease is open; the default suite asserts only the ratio of its timing tests.
- Smaller: codify reads the Android app from the scope, a role variable in any Maestro command marks the flow typed, a declaration inside CDATA is text, ANSI and zero-width characters are stripped before masking, mitmdump logs no line per flow, the sandbox refuses an explicit network name that is not its own, the hook asks past 32 launchers in front of a shell, the sandbox's notes carry no surface.
**Root cause:** Each is a shape that only a read of the whole branch (or a hostile one) shows: a table that read a program by name and not by arguments, an order of two steps, a record trusted because it was there.
**Severity:** Major


## 2026-12-13 — plan 5 task 1: the safety items that plan 4 carried over (N1, N2, B1, B2, B5)

**Problem:** The final review of plan 4 left five decisions weaker than they should be: `mitm_class` accepted any file named `allowlist.py` as the addon and any path for `hardump` and `confdir` at `observe` (N1); the paid reader failed open past the 32-launcher cap and for text piped into a shell (N2, B1); `curl -XGET` against the Scaleway API asked as if it wrote (B2); `lease.py forget --yes` had no ask (B5).
**Fix:**
- N1: `tools.mitm_class` accepts `-s` only when the file's real path is the plugin's own `skills/mobile-qa/assets/mitm/allowlist.py` (once, an absolute word, the answer kept per word), and requires `confdir`. The session files (`confdir`, `allowlist_file`, `hardump`) read `observe` only for the run the guard judges, and a path is not proof: the first version trusted the shape `<dir>/.deep-qa/runs/<id>/mobile/traffic/session-<hex>/`, and an agent can make such a folder anywhere (with a `conf/config.yaml` naming an addon, or an `allow.json` that lets any origin through). Now `required_class(argv, MitmContext(root, run_id, origins))` takes the project and the run from the gate (`qa_guard._mitm_context`), the folder's real path must be exactly `<root>/.deep-qa/runs/<run id>/mobile/traffic/session-<12 hex>` and a real folder, it may hold only `conf`, `allow.json` and `proxy.log`, `conf` only mitmproxy's CA files, `allow.json` the builder's document with origins of the scope only, and there is no `raw.har` yet; without a context (the hook) the form is `mutate`. The one other form is the capture on a host, `$HOME/.cache/deep-qa/traffic-<12 hex>/` with the addon in it, read only in a command of `ssh`; there the guard cannot look at the folder, which only an `ssh` command (itself `mutate`) can change. `traffic_cmd.py` builds exactly these forms: the local proxy loads the plugin's file by its real path, the session folder is in the run, and `recover` and the manual way out name it. The words of the guard's argv are not split again, so a project path with a space, a bracket, an ampersand or an apostrophe reads like any other; a control character in the path is refused by `traffic_cmd.py` before anything starts.
- The paid reader runs on text the hook cannot parse as commands: the rest of a chain past the unwrap cap (inside `_paid_command`, on `p.unreadable`), what a pipe feeds a shell, a text the tokenizer stopped on, a blown budget, and each line of a heredoc that no shell is known to run. It reads flat: `nsc` or `scw` followed anywhere by `create` or `run`, or an HTTP client next to a paid host and a writing word. A heredoc body is text, and not read as commands, only when its owner is a literal one (`cat`, `tee`, `git`, `gh`) and nothing in the whole command can run text (a shell, an interpreter, `eval`, `source`, `ssh`, `xargs`, a container or `su` launcher, an expansion used as a command, a command string or a command the reader could not unpack); then a commit or pull-request message, a note or a file written by `cat` is silent. Every other body is read: the owner is `ssh`, `sh -`, an interpreter or a program nobody listed, or the command also holds a runner (`cat <<'EOF' | ssh host`, `eval "$(cat <<'EOF' ...)"`, `bash <(cat <<'EOF' ...)`, `x=$(cat <<'EOF' ...); $x`, `cat > x.sh <<'EOF' ...; sh x.sh`). A line of a body that is read counts only when its program is `nsc` or `scw` with a paid verb (or an HTTP client that writes to a paid API), and each line read is charged to the budget. Known gap, not chased: a script written by one call (`cat > x.sh <<'EOF'`) and run by a later call is read only as far as the hook can see. The first version read a body only when a pipe fed a plain shell and failed open for the other forms; the second read every body and over-asked on commit messages.
- `csh` is a shell in the hook and in `tools.SHELLS`; `CONSENT` is a set of subcommands per script and `lease.py forget` is in it; in `_http_writes` the letters after `X` in a short cluster are the method, so `-XGET` is not a `-T`.
- The proof of "sends nothing" for the importers is now behavioural: their own suites run in a child process under an audit hook that records every spawn, exec, fork and socket event whose call stack passes through a listed script, and a second test shows the trap catches a script that spawns.
**Differential:** against 15967a64, re-run after the review fixes. Hook, `guard.decide`: 400,000 generated commands at two working directories (800,000 decisions; launchers 0 to 200 deep, shells including `csh`, `ssh`, `docker`, `xargs`, `awk`, `make`, pipes, heredocs quoted and not, commit and pull-request bodies, printf escapes, an unclosed tail): 6,615 weaker, all the intended `-XGET`, `-XHEAD` and `-XOPTIONS` forms, and 0 weaker when the old hook reads the same text spelled `-X GET`; the rest are equal or stricter. Guard table, `tools.required_class`, with and without a run context: 392,930 evaluations, 0 weaker, 95,403 stricter (mitmproxy forms and the new shell). The documented lines of the README, the SKILLs, the references and the agents: 1,025 lines at four working directories, 4,100 decisions, 0 weaker; the lines that gain an ask are the `lease.py forget --yes` lines (B5 itself) and one inline code span of `leases.md` that names `nsc create` and has an unbalanced quote, so the hook cannot read it.
**Root cause:** The plan 4 readers matched a shape by its name (`allowlist.py`, any `conf`) and each reader trusted the hook's own parse; text that the parse could not reach (a cap, a pipe, a heredoc, a quote) was only read for scanners, never for the paid commands.
**Severity:** Major


## 2026-12-13 — plan 5 task 6: guard rows and readers for the Inspector, conformance, mcp-proxy, tui-test, tmux and bats

**Problem:** Plan 5 drives six tools the guard did not know, and the task 1 review left three silent shapes in the hook: `git -c 'alias.x=!sh' x <<EOF` (and the `GIT_CONFIG_*` environment form and `gh alias`) run a shell while `git` and `gh` own a literal heredoc body; a bare backtick pair used as a command word got no segment, so its `$(...)` twin asked and it did not; `mksh`, `tcsh`, `ash`, `yash` and `rbash` were not shells.
**Fix:**
- Table rows named by the `bin` maps of the pinned packages (`npm view PACKAGE bin`, metadata only): `inspector` and `mcp-inspector` `observe`, `mcpdo` `mutate`, `conformance` `active-scan`, `mcp-proxy` `mutate`, `bats` `mutate`, `tui-test` and `tmux` `observe` (as `adb` is: the reader raises the class). `@microsoft/tui-test` has no `bin`; its command is the release archive's `tui-test`. `AMBIGUOUS_NAMES` gains the four names inspector, conformance, tmux and bats; the hook's `ATTACK_TOOLS` gains `conformance` (denied outside the guard), `DEV_TOOLS` the other seven (asked about in a project under test); the four places are held equal by tests.
- Readers: `inspector_class` (observe for the list methods, `resources/read`, `prompts/get`, `--list-stored-auth`; `active-scan` for any `--load*`; `mutate` for `tools/call`, any other method, no method, an unknown flag or a word with a shell metacharacter), `tmux_class`, `tui_test_class` (`tape` is `exploit`, so no wrapper uses it), and `_script_tool` (a `node` script named like a row, or inside its package, is that tool, also behind a container image). A bare ordinary word (an English sentence that mentions the inspector, a path such as `tests/conformance/`) is prose.
- Importers (PF-2), all at once: `READ_ONLY_SCRIPTS` and `IMPORTER_PATHS` list `mobile_results`, `mcp_results`, `mcp_lint`, `cli_results` and `tg_results`. A path whose file does not exist yet is inert. the `accept` subcommand of `mcp_baseline.py` with `--yes` is a `CONSENT` row, not an importer (PF-24). The audit-hook trap test keeps `IMPORTER_TESTS` for all ten and runs the suites of the scripts that exist.
- Hook: `git`/`gh` alias forms are text runners; the tokenizer gives a bare backtick pair after a leading keyword (or at the start, after `;`, `&&`, a pipe) a segment of its own, as the `$` of `$(...)` is, and the pipeline pass lets that segment neither join nor cut a chain; the five shells are shells in the hook and in `tools.SHELLS`.
- Decided and written down in `guard-contract.md`: `eval 'nsc create'` and `source <(...)` stay at parity with `lease.py create --yes` (not read; a known gap). A pair behind a launcher (`env A=1 `cmd``) stays an argument: giving it a word would turn `env `date` nuclei` from a denial into an ask.
**Differential:** against 15967a64, importer shapes exempt (PF-2). Results are in the task report.
**Root cause:** The readers matched a program by its name only; a tool that is ordinary work (a terminal multiplexer, a test runner) needs the words after it, and a tokenizer that drops a command word hides it from every reader behind it.
**Severity:** Major

### 2026-12-13 — plan 5 task 6, fix round 1: three corrections of the review

- **Hook weaker than base.** The first version appended the `HOLE` of a bare backtick pair to the keyword's segment (`{ `date` nuclei -u x; }`), so the scanner became an argument of `HOLE` and a denial turned into silence (26 of 6,000 generated commands; `k6`, `cats`, `adb`, `lease.py create --yes`). The pair is now a segment of its own and the words after it stay on the keyword's segment. The first generator never put a word after the pair inside a leading keyword: it only wrapped an atom in a pair. The generator now takes every reserved word that can lead a command times a backtick or `$(...)` pair times the scanner, developer-tool, Node-tool and paid words, and it finds all of those cases in the first version (1,258 weaker in 32,000 decisions) and none in this one.
- **`inspector_class` was not mode-aware.** The launcher reads its mode flag only from a prefix and defaults to the web interface; `--cli` must be the first word. Value flags read as the CLI reads them (`--cursor`, `--log-level`, `--event-name`, variadic pair flags).
- **The container branch of `_script_tool` was dead code** (`tool_of` reports the image for a container command). It is real now, and the guard and the hook agree on the `node_modules` forms.

## 2026-12-14 — plan 5 task 5: pins for the MCP, TUI, bats and Telegram tools, the `git` source and the `site` layout, the doctor rows

**Problem:** Plan 5 needs ten more pinned tools, two install shapes the provisioner did not have (a repository at one commit, wheels unpacked for a container's Python), and a doctor that says what each new surface can do.
**Fix:**
- Pins (`tools.lock.json`, the lockfiles and requirement files under `assets/`): `inspector` 2.19.0, `conformance` 0.2.0-alpha.12, `mcp-proxy` 6.11.8 and `tma-node` (`@tma.js/sdk` 3.3.0, `@tma.js/init-data-node` 2.0.8) as npm folders; `tui-test` 0.1.1 as the musl release archive (one executable at its root); `bats` 1.14.0, `bats-support` 0.3.0 and `bats-assert` 2.2.4 as git commits; `telethon` 1.46.0 and `hypothesis` 6.173.2 as sites. Guard classes equal the table of Task 6 (PF-22): `tui-test` is `observe`, not the brief's `mutate`. `ast-grep`, `node`, `debian-slim` and `python-slim` gain the new surfaces (PF-34).
- The lockfiles were computed with `npm install --package-lock-only --ignore-scripts` and every tarball they name was downloaded and hashed (307 packages, no mismatch); `bins` are the real `bin` maps read from the tarballs (PF-23) laid out as `node_modules/.bin/<bin>`, the shape `node_mounts` and `node_argv` read. `tests/fixtures/pins/plan5-artefacts.json` records what the downloads said, and the pin tests compare the lock to it (PF-33), so a changed character fails.
- The Inspector's `postinstall` (`scripts/install-clients.mjs`, read from the tarball) cascades `npm install` into the client folders of a source checkout and does nothing under `node_modules`: `npm_scripts` stays false and the UNVERIFIED item is settled by reading, not by running it.
- Telethon's sdist was read (PF-21): it imports `python_socks` (and falls back to `socks` of PySocks, not pinned) and imports `pyaes` unconditionally. **`pyaes` 1.6.1 has no wheel on PyPI** (a source archive only), so a wheels-only install cannot hold it. The lock entry's `unpack` names the archive by url and sha256; the provisioner copies the `.py` files of its package folder and its licence text, refuses any other kind of file, and never builds or runs anything. Hypothesis has compiled wheels only; the requirements list the cp312 and cp311 abi3 wheel of x86_64 and aarch64.
- `git` source: `git init --template=` and `git fetch --depth 1 <repo> <commit>`, `rev-parse HEAD` must be the commit, no hook, no link (`core.symlinks=false`), https only, `.git` removed. `site` layout: `pip install --target` with `--require-hashes --no-deps --only-binary :all:` and the container's Python and platform tags (`--python-version 3.12 --abi cp312 --platform manylinux2014_<arch>`), after the provisioner itself refused a requirements file with a range, a marker, an address or a missing hash.
- Every install that a container may read ends with a mode pass (`provision.open_up`: folders `o+rx`, files `o+r`), because the target and Node-tool containers run as 65534 when the caller is root; each install writes the same `.installed.json` marker `check_tool_mount` reads, and a test shows the check accepts a fresh install of all three Node tools made through `provision.install` (the fixture lock of Task 4 is the real lock now).
- Doctor rows `inspector conformance mcp_proxy tui_test bats telethon hypothesis tma_node` (each names the pins it needs, runtime included) and `telegram_creds` (set or unset by name; a value never reaches the report). `mcp` is `ok` with Docker and the pinned Inspector, `limited` (lint and probes only) without Docker; `telegram` is `limited` ("offline layers; the test-DC layer needs TG_TEST_API_ID and TG_TEST_API_HASH") until both are set. The "plan 5" sentence is gone from the doctor and from `first-run.md` (PF-4).
**Root cause:** The first plan-5 draft assumed every dependency of Telethon and Hypothesis had a pure-Python wheel and that the lock's integrity values could be copied from the research notes; a download showed otherwise for `pyaes` and for Hypothesis, and the values are only worth something when they are checked against the bytes.
**Severity:** Major

## 2026-12-14 — plan 5 task 12: bats regression files from CLI runs and deep-mode fuzzing

**Problem:** The CLI part of plan 5 had runs, oracles and a terminal driver, and nothing that kept what a run proved as the project's own tests or sent a great many inputs at the command line.
**Fix:**
- `codify.py plan` generates `tests/bats/deep-qa/<name>.bats` (`bats_text`) from the CLI runs whose expectation held and from terminal sessions whose steps all passed, stages them in `runs/<run>/cli/bats/candidates/`, and copies one only when the newest `cli_cmd.py regress` result that names it says it passed with the same SHA-256 (`_passed_bats`). **A `.bats` file is shell, and bats reads it line by line**: every value the CLI or the run said is one single-quoted word (`shell_word`), a NUL, newline, carriage return, other control, format or line-separator character drops the case (an expected output only loses its assertion), names and titles are letters, digits and `._:-`, and a file the masker would change is never written. The tests read every hostile fragment back with `shlex` and parse the preprocessed file with `bash -n` (never run).
- `cli_cmd.py regress` (spelled `bats` too): `call_built` is the one lifecycle of a runner call now (guard, pre-clear, stage, run, confirmed removal, harvest, clear), `execute` uses it. The project copy in the scratch folder is made by descriptor with `O_NOFOLLOW` (`copy_project`): no link is followed, nothing outside the project is read. The program runs in its own image only when it has bash (`test -x /bin/bash`; **a probe with `bash --version` is refused by the runner, which does not take a shell as a program**), else `unsupported: no bash in the image` (PF-27).
- `cli_fuzz.py`: `corpus` (seeds from the tree, built at run time from fragments and the run's nonce, nothing stored whole), `run` (deep mode only, exit 4 otherwise; Go `FuzzRun` over a blob split at NUL with `-fuzzminimizetime`, or a Hypothesis test over `main(argv)`; a copy of the project; `active-scan` declared by the wrapper), `crash_id`, and the oracle `fuzz-crash` in `cli_results.py` (minimized and reproduced twice in fresh containers). Output goes through `termtext.clean` and `importkit` (PF-28). A fuzz run that did not finish, or whose output cannot be read, is incomplete.
- The documentation writes `regress`, not `bats`: the guard reads the word `bats` wherever it stands among a wrapper's arguments, and the wrapper-documentation scan in `test_tools.py` refuses a documented line that carries a table name.
**Root cause:** A generator that writes code for the user to run turns every string of the program under test into a possible statement; the only safe forms are one that cannot hold syntax (a single-quoted word, a `\xNN` escape) and a refusal.
**Severity:** Major

## 2026-12-14 — plan 5 task 13: the Telegram relay, the test-DC pins and the networks

**Problem:** The Telegram surface needs a route out (the Bot API for the bot, TCP to the test data centres for the test user) while the bot, the app under test, is hostile and every other container of a run has no route at all.
**Fix:**
- `assets/telegram/relay_server.py` (standard library, run from the pinned `python-slim`, mounted read-only) is the one container with a route out, and says two things only: `GET`/`POST` of exactly `/bot<id>:<token>/test/<method>` to a constant host with a verified certificate, SNI and a public-address check (a redirect is returned, never followed), and SOCKS5 `CONNECT` with an IPv4 address from `test-dcs.json` on a pinned port. Every request is bounded (line, headers, 8 KiB query, 20 MiB body, timeouts, connection caps, a memory budget), judged on the raw target before any decoding, and one request per connection. The record mode answers a fake Bot API with no outbound network.
- `tg_relay.py up|attach|detach|status|down`: both networks and the container carry the run label; `down` confirms the objects are gone before it clears `relay.json` and the override. The relay can write only its two log files, each mounted alone, so the override file beside them is out of its reach (a relay that wrote a Compose override would be a way into the bot's service).
- `provision._check_network` admits `qa-<run>_tg_out` to `qa-<run>-tgrelay` alone and `qa-<run>_tg_in` to it and to `qa-<run>-tguser`, `_check_connect` takes the relay (and refuses a publisher on either), `docker_argv` takes `aliases` for the relay only. `sandbox.py` leaves the relay out of `tool_containers`, takes it off the project networks on a reset (a network with an endpoint cannot be removed) and removes it on `down`.
**Root cause:** A hostile app and a trusted tool share one relay: every limit the relay has must be its own, and the file it writes must not be a file anything else trusts. Log files that are capped and unclosed look complete unless they say so: the relay writes `{"incomplete": true}` at its cap and `{"end": true}` when closed cleanly, and `read_log_state` calls only that shape complete.
**Severity:** Major
- `recorded.jsonl` is hostile input for the importer of Task 17, which cleans and masks it on read. `test-dcs.json` holds public routable addresses: the strict scrub reports `public-ip` on its three lines (`sha256-2e1817d326ef`, `sha256-8bf79c2be1e5`, `sha256-dddecc1adc60`); the allow lines are the owner's call in a gate pull request.

## 2026-12-14 — plan 5 task 13, fix round 1: a project network may not name or derive a network of the plugin

**Problem:** `sandbox.py` refused a project network named like the scan or the publish network only. A Compose key `tg_out` derives `qa-<run>_tg_out`, exactly the relay's plain bridge, and an explicit `name:` of an existing network that carried this run's label was taken for the project's own: after `tg_relay.py up`, Compose could have adopted the network with a route out for a hostile service. The same gap was open for `egress_in`, `egress_out`, `mobsf` and `probe`.
**Fix:** `provision.NETWORK_SUFFIXES` is the one table of the networks the plugin creates (`owned_network_name` builds the names; the scan, publish, egress, MobSF, probe and relay code and the name regexes read it). `_refusals` refuses a project network, or a service that joins one, whose key or `name:` is any entry (either case, `<suffix>` or `..._<suffix>`), and `_explicit_network_problems` never accepts one as the project's own, whatever its labels say. Also: the chunked-body deadline of the relay is an idle time per line with `BODY_TOTAL` as the total, a refusal's body says the status it has (404 or 405), `sandbox.py status` lists the relay (`kind: relay`), and a forward-mode relay whose ledger note cannot be written is removed (the note also names the service and the variable).
**Root cause:** Two lists of the same fact (the names the plugin creates, the names a project is refused) drift apart; one table that both read cannot.
**Severity:** Major

## 2026-12-15 — plan 5 task 17: the Telethon driver, test accounts, the `~~tg-user` contract and the evidence policy

**Problem:** A black-box check of a Telegram bot needs a user account that sends messages, presses buttons (also with forged callback data) and reads replies, and every one of those is a send to the bot, text of a
hostile peer, and, on Telegram's side, content that may not be kept or fed to a model without limit.
**Fix:**
- `assets/telegram/tg_driver.py` is the whole of Telethon's reach: it runs in `qa-<run>-tguser` (`python-slim`, a read-only root, no capability, the `telethon` site and the driver mounted read-only, the session read-only,
  the network `qa-<run>_tg_in` and SOCKS5 through `tgrelay`, one chat only (`QA_TG_CHATS`)). Its logic runs over a seam (`Driver(client, tl, allowed)`), so the tests need no Telegram: a flood wait of up to 60 s is slept once,
  a longer one is returned, a forged callback goes through the raw `GetBotCallbackAnswerRequest`.
- `tg_user.py op` is class `mutate` for the one bot, through `qa_guard.py run`; the arguments travel in a mode-0600 file or on standard input and never on argv (PF-17). `exec` (what the guard starts) re-checks the scope, the
  confirmation and the approvals through `qa_guard.Judge`; a hand start of it is denied by the hook and read as `mutate` by the gate (`tools.TG_EXEC_CLASS` holds both `tg_http.py` and `tg_user.py` with the class of each, so
  the four places stay equal). The public driver refuses a bot target whose `env` is not `local` (exit 4).
- `tg_accounts.py` signs the accounts up (`99966XYYYY`, the digit code five times, six on a retry, a new number on a flood wait), keeps the session in a private folder (`secret_file.make_private_dir`) removed at `down`, makes the
  bot through BotFather or takes `TG_TEST_BOT_TOKEN`, and registers every secret by path or number in `.deep-qa/cache/tg-secrets.json`, which `secrets_scrub.tg_values` reads (with `TG_TEST_API_HASH` and `TG_TEST_BOT_TOKEN`).
- `tg_results.py` (the importer) judges the transcript by step bookkeeping (`ctx`) and takes the seam, HTTP, rule and Mini App results and the relay's record log; an unreadable, capped or incomplete input is incomplete, never
  clean, and a real finding in an incomplete case is reported with its incompleteness. `tg_purge.py` removes the message text after the report, except the evidence of confirmed findings.
**Root cause:** Telegram text is data of a third party and of a hostile bot at once: the only safe handling is to keep it for the length of the run, judge it by differentials against a control, and purge it. A guard that reads a
script name must read every script that sends, from one table.
**Severity:** Major
- UNVERIFIED until the live task: the DC port (443 or 80), the five or six digit code, `sign_up` with an operator's own `api_id`, Telethon through the relay's SOCKS5 with `rdns` off, the wording of the test BotFather.

## 2026-12-16 — plan 5 task 19: the MCP, CLI and TUI surfaces on seeded pairs, live on this server

**Problem:** Tasks 6 to 12 wrote the MCP bridge, the lint and probes, the command discovery, the oracles, the terminal driver, the bats files and the fuzz layer from the tools' manuals. Fourteen answers were UNVERIFIED. The
live run (`tests/live/test_live_mcp_cli.py`, DEEP_QA_LIVE=1; fixtures `tests/live/fixtures/{mcp,cli,tui}_*`: FastMCP 4.2.9 pair, argparse and argcomplete 3.9.1 pair, a Go 1.27.4 Cobra 1.10.2 program, a curses pair
with tmux 3.5a) found seven things wrong; each is fixed with a unit test built from the recorded output (`tests/fixtures/{mcp,cli,tui,astgrep}/live/`).
**Fix:**
- `conformance` wrote no result file: the suite saves `checks.json` only with `--output-dir`, and it refuses `--scenario` together with `--requirements`. The command now passes `--output-dir /out/results` and refuses `--scenario` (exit 2).
- `dns-rebinding-protection` failed on a clean stdio server behind `mcp-proxy` (the HTTP layer is the proxy's) and became a `protocol-violation` candidate: a bridged run now sets it aside as `skipped_bridge`.
- `parse_help` read none of the commands of an argparse program whose sub-parsers have a `metavar` (the tree held the root alone); a Cobra `Use: "greet NAME"` gave no positional; `-h` beside `--help` and a vendored Cobra's own flags were
  reported as flag drift. All four fixed in `cli_discover.py`.
- The fuzz seeds had no boundary values for positional arguments (`greet ""` was found by luck, one run in four), and the usage line's own options (`[-h]`, `[--shout]`) were read as positional arguments; a replay of a Go crash through `testing` says `[recovered, repanicked]` and no crash was ever confirmed ("crashed
  differently"): `go_signal` cuts the suffix.
- The tui-test driver was built on a wrong picture: `run` returns (the daemon holds the terminal), `get viewport` is the scroll position, `expect exit-code` fails for a `run` session and a value that starts with `-` needs `--` after
  the flags. The container's main process is now a `sleep`, the program starts in an exec, the screen is `text`, the exit code is `state`'s `exited`; the generated bats file for a terminal session follows. The tmux driver lost the
  first line of a crash trace to its own `Pane is dead` line (capture `-S -20`, status first, tail of the non-blank lines).
- `test_doctor` counted the machine's real installs of the plan 5 pins; it now takes them from the test's own list only.
**Root cause:** Every one of these was a guess about a tool's behaviour written down as code. A recorded answer is the only test that can fail when the tool says something else.
**Severity:** Major

TOOLS5 section 16 and the carries of Tasks 6 to 12, one row each (`settled` = answered live and recorded; `pending` = not tried, with the reason):

| Item | State | Answer, or why pending |
|---|---|---|
| 1 conformance 2026-07-28 through `mcp-proxy` with `--upstreamProtocol auto`, Python and TypeScript servers | settled for FastMCP, pending TypeScript | the bridge started by hand with `auto` served a modern FastMCP stdio server and started it once; both requirement sets ran through it. No TypeScript fixture was built (not cheap: it needs npm packages outside the approved list). The Python proxy (another program) stays unproven |
| 2 outbound calls of the runner, `--output json` | settled | no `--output json`; `--output-dir` is the way; no sign of an outbound attempt in the output (absence is not proof) |
| 3 `npm ci --ignore-scripts` and a scratch `HOME` | settled | the Inspector works without `postinstall`, `npm_scripts` stays false; with `HOME` a real folder nothing landed in it (`inspector-home-listing.txt`) |
| 4 does `--protocol-era auto` start a stdio target twice | settled, moot | the Inspector never starts the target here (it talks HTTP to the bridge); the proxy starts it once per bridge |
| 5 tui-test on a minimal image, offline; OSC 52 queries; the host terminal; signatures | settled | static musl binary ran offline, read-only, tmpfs HOME; the emulator answers OSC 52, colour, cursor and attribute queries; no escape reached the plugin's output; no signature published |
| 6 tmux `capture-pane -J`, `pipe-pane`, `allow-passthrough`, package version | settled on 3.5a, floors pending | 3.5a from Debian trixie; the 3.1 floor cannot be tried (no image with 3.1) |
| 9 `PYTHON_ARGCOMPLETE_OK`; Cobra `__complete`; clap; urfave v2/v3 | settled for argcomplete and Cobra; pending clap and urfave | no marker is needed; no Rust or urfave program was built |
| 12 FastMCP 4.2.9 eras | settled | both eras from one process |
| Compose image naming (Task 4) | settled | the target's image is read from the run-labelled container of the service (`service_image`); images are built beforehand and tagged `dq-live-<fixture>:<tag>` |
| http MCP targets: `--header` with Host and Origin, `dns-rebinding`, `auth-boundary`, the canary on an http target | pending | an http target needs the plugin's publisher to open a port; the owner's rule for this run forbids it on this server |
| generated MCP tests against the real packages | partly settled | the Python file ran against fastmcp 4.2.9 in memory with a stand-in for pytest (three tests passed); pytest-asyncio, the TypeScript file, vitest and the `@modelcontextprotocol` packages are outside the approved installs: pending. `Client.call_tool` raises `ToolError` for an error result, and the generated wrong-typed test handles it |
| the exact musl failure text of the bridge | pending | no musl image is in the approved list |
| ast-grep rules on real sources | settled for argparse and Cobra; Commander pending | recorded hits; two defects fixed (vendored code, `-h`) |
| bats: JUnit names, `bats_load_library`, a writable project copy, FD 3 | settled | four files passed with the pinned trio; the background job is gone with the new session start |
| Go fuzz output lines, seed names, replay, Hypothesis | settled for Go and the Python crash; pending the rest | the Go output lines, the `deepqa-seed-NNN` failure and the `[recovered, repanicked]` replay are recorded; Go `-timeout` over 600 s, the disk use of a one-hour build and Hypothesis on a failing explicit example or `Flaky` stay pending; a program that hangs inside `main` leaves the Python run incomplete |

PF-34 says the Go Cobra fixture builds "offline" from vendored modules. That holds for every RUN (the program, the plugin's fuzz run and the binary-mode build use `--network none` and the vendored copy) and not for the image BUILD: the modules cannot be committed (vendored Cobra and pflag fail the strict scrub), so `docker build` runs `go mod vendor`, which reads Cobra, pflag and mousetrap from the Go module proxy once, checked against `go.sum` and the checksum database (`GOFLAGS=-mod=mod`, the default sum database kept; a tampered `go.sum` line of Cobra fails the build, tried by hand). The owner approved the golang image for this one Go check; the build's network use is the same kind as the pip and apt reads of the other fixture images.

## 2026-12-16 — plan 5 task 20: Telegram, live on this server (the offline class ran, the test-DC class is pending)

**Problem:** Tasks 13 to 17 wrote the relay, the seam generator, the HTTP cases, the rules, the Mini App projects and the Telethon driver from documentation and a few unit stand-ins. This run (`tests/live/test_live_telegram.py`,
`DEEP_QA_LIVE=1`; fixtures `tests/live/fixtures/tg_bot_clean`, `tg_bot_buggy` (aiogram 3.34.0), `tg_static/*`, `tg_miniapp`; recordings under `tests/fixtures/telegram/live/`) started the relay in record mode, two real bots as Compose
services behind it, the seam tests in the bot's own image, the plugin's own `tg_http.py run` against the bots, the rules on eight bots of four frameworks and the pinned libraries. The owner's rules for the run: no port is opened on this
machine (no `-p`, no host network, no listener, no publisher), the only installs are `tma-node` and `telethon`, the relay's forward mode and anything outbound belong to the test-DC class. **The test-DC class did not run:
`TG_TEST_API_ID` and `TG_TEST_API_HASH` were not supplied (2026-12-16), so every item that needs the test environment is pending, never passed.** The live run found two things wrong:
**Fix:**
- The fake `getMe` of the relay's record mode (and `BOT_INFO` of the generated aiogram test) lacked nine of the fifteen fields that aiogram 3.34.0 requires of the answer (it validates `getMe` as `BotFullInfo`): the bot's own
  `get_me` raised `ClientDecodeError` and was retried for a minute. Both carry every flag now. Tests: `test_tg_live_recordings.GetMe` (the recorded list of required fields; it fails on the old code).
- `tg_http.py`'s `initdata-forgery` reported a high-confidence forgery on a correct bot: a parser that reads the last of two repeated `user` fields accepts `duplicate-keys-first` (the signed field comes last) and serves the string's own
  user. A repeated-field acceptance is now a note, and a finding only when the answer names the edited user's id (`names` in the variant). Tests: `test_tg_http_live.ForgeryAgainstALastWinsParser` (the recorded answers of the
  real bot replayed through the case, plus the same answers with the edited id), and the changed expectation of `test_tg_http` (a last-wins stand-in: `duplicate-keys-last` is the finding).
Fix round 1 (the review of this task) widened the second fix and wrote the test-DC bodies. The forgery oracle now judges the two repeated-user strings together: both accepted is a finding (the hash cannot cover `user`); an answer that
names the edited id is a finding whatever the spec's success rule says about the id; an accepted answer that names the signed id is a note; an accepted answer that names neither is a LOW finding that says "verify" (it reaches the report,
never a clean result). The four test-DC bodies are written (relay forward mode, BotFather, a polling bot, two accounts, a forged callback, pacing, purge); the bots poll (`TG_POLL=1`) and take their order owners from `ORDER_OWNER_A` and
`ORDER_OWNER_B`; the bodies cannot run without the owner's credentials, so they are still pending, and their arguments are held to the driver's own check (`test_fixtures_static.DcBodies`).
**Root cause:** Both were written from the documentation of the thing under test: Telegram's `getMe` has been growing flags for a year, and a duplicate-key variant is only a forgery when the app reads the other field.
**Severity:** Major (the first made every aiogram bot behind the relay retry `getMe` for a minute; the second reported a correct server as vulnerable)

What the run settled without a Telegram account (all with the owner's no-port rule kept): the relay's alias `tgrelay`, the single-file record log appended in a `--read-only` container and closed by a clean `docker stop`; the project's own
aiogram fixture reads `TG_API_ROOT`; the clean bot is `clean` on every HTTP case and the buggy bot gives exactly `webhook-no-secret` and `auth-date-unchecked`; the seam tests run in the bot's own image (the clean bot passes four, the buggy bot's
78-byte button fails `callback-data-bytes`); R1 to R7 give no false positive on four clean bots and miss no seeded flaw on four buggy ones; `@tma.js/init-data-node` 2.0.8 gives the committed hash and the empty `signature=` field is part of the
data-check-string; Telethon 1.46.0 holds every name the driver uses; Compose refuses a network of a derived name that it did not make.

Layer 2 ran from a labelled container on the run's internal network, because the bot's port is published nowhere: the plugin's real scripts, guard and scope, a different host. Layer 3 did not run in a browser (Playwright's Chromium is not an
approved install and the page would need a port); the three Mini App projects were written and checked.

TG section 11 and the carries to task 20, one row each (`settled` = answered and recorded; `pending` = not tried, with the reason; PF-31, read by task 23):

| Item | State | Answer, or why pending |
|---|---|---|
| TG 1 Telethon login on DC 2, port 443 or 80, code length, sign-up with the operator's `api_id`, Python 3.12/3.13/3.14 | parked: test DCs closed to new accounts (2026-12-17); 3.12 import and the connection settled | no account could be signed up (2026-12-17): the test DCs announce an SMS code of 5 digits and rejected `XXXXX` and `XXXXXX` on DC 1, 2 and 3; DC 2 answers on 443 and on 80; Telethon 1.46.0 imports under the pinned 3.12 image with every name the driver uses (`telethon-1.46.0-api-names.json`); 3.13 and 3.14 not tried |
| TG 2 mtcute | not run | out of the plan (mtcute is out) |
| TG 3 the test BotFather dialogue (prompts, username rules, bots per account, flood) | parked: test DCs closed to new accounts (2026-12-17) | no account could be signed up (2026-12-17), so BotFather was not reached |
| TG 4 FloodWait numbers on test | parked: test DCs closed to new accounts (2026-12-17) | same; about thirty code requests met no flood wait, and no send was made |
| TG 5 `getUpdates` on `/test/` for the update types of a flow; `setWebhook` and the secret header on test | parked: test DCs closed to new accounts (2026-12-17); framework side settled | no account could be signed up (2026-12-17), so no bot token exists. On aiogram 3.34.0 the secret header is enforced when configured and ignored when not (recorded 401/200 answers) |
| TG 6 a forged `GetBotCallbackAnswerRequest(data=...)` accepted for arbitrary data; the `BotCallbackAnswer` fields | parked: test DCs closed to new accounts (2026-12-17); names settled | no account could be signed up (2026-12-17); nothing was observed about a forged answer. The request names `peer`, `msg_id`, `game`, `data`, `password` and `Message.click(text=, data=)` exists |
| TG 7 a Stars balance on test, `sendInvoice` XTR, `refundStarPayment` | parked: test DCs closed to new accounts (2026-12-17) | an opt-in probe that needs an account's balance, not run; the Stars seams need no balance and were not run live (the fixture has no invoice) |
| TG 8 a real test client opening a local Mini App | parked: test DCs closed to new accounts (2026-12-17) | manual, not automated, and a test client needs a test account |
| TG 9 the `@tma.js/sdk` boot path, the stub served for the real script tag, `request.allHeaders()` | pending | needs a browser and a port; the three projects are written, the SDK build's size and sha256 match the lock (`miniapp-write-project.json`) |
| TG 10 R1 to R7 on all four frameworks with measured false positives | partly settled | on the plugin's own fixtures: 0 false positives on four clean bots, 0 missed seeded flaws on four buggy ones (`rules-matrix.json`, `rules.md`). These counts come from fixtures of a few dozen lines that the plugin wrote, not a rate over real projects. Pending: the Semgrep alternatives and `gh attestation verify` of the ast-grep release (an outbound call; not in the installs) |
| TG 11 a driver for production bots | not run | out of scope for the public plugin: a live check goes through a driver bound to `~~tg-user`, which may declare production; the plugin's own driver declares the test environment only, and the `~~tg-user` contract in `CONNECTORS.md` is the whole of the interface |
| TG 12 the English Terms of Service and the benchmarking clause | not run | the owner's reading, not a run |
| TG 13 `node-telegram-bot-api`, `grammy-emulate` | not run | not in the plan's installs |
| carry 373 `--network-alias`, `connect --alias`, single-file appended mounts, a clean stop closing the logs | settled | `relay-record-*.jsonl`, `single-file-session-mount.json` |
| carry 373 Telethon learning further DC addresses from `help.getConfig` | pending; connect-time half settled 2026-12-17 | `relay.refused.jsonl` stayed empty over the connect, the config read, the code request and the sign-in on DC 2; no run switched data centres, so a switch to an unpinned address stays open. The config lists DC 1 at another address than the pinned one, on port 80 only |
| carry 383 Compose and an existing network of a derived name | settled | it errors (`incorrect label`), `compose-existing-network.txt` |
| carry 397 the variable the aiogram fixture reads for its API root | settled | `TG_API_ROOT`; `from_base` is the production shape (`aiogram-api-server-urls.json`) |
| carry 397 PTB's private `_request` swap beyond 22.8, `block=False` handlers, webhook-secret probes beyond the pinned versions | pending | python-telegram-bot is not an approved install; no fixture |
| grammY and Telegraf seam tests run live | pending | Node bots need packages outside the approved installs; their static rules are measured (`rules.md`) (`references/frameworks.md`, last table) |
| carry 397 the bot's image holding pytest and its dependencies | settled | the seams ran in the bot's image |
| carry 397 the test-DC Stars balance and refund | pending | see TG 7 |
| carry 434 the committed initData vector against `@tma.js/init-data-node` 2.0.8; an empty `signature=` field | settled | same hash; the field is in the data-check-string (`tma-init-data-node-vector.json`) |
| carry 484 the stub for the real script tag in Chromium; `request.allHeaders()`; the SDK boot; a test-DC client | pending | see TG 8 and 9 |
| carry 504 DC port 443 or 80; 5 or 6 digits; `sign_up`; Telethon over SOCKS5 with `rdns` off; the BotFather wording | pending; port and SOCKS5 settled 2026-12-17 | DC 2 answers on 443 and on 80, DC 3 on 443, DC 1 on 443 (at the pinned address) and on 80 (at the address the config lists); Telethon over the relay's SOCKS5 with `rdns` off made its key and asked for a code; the code is announced as 5 digits and the documented one is rejected; `sign_up` and the BotFather wording not reached |
| carry 504 Docker's single-file session mount on a read-only root | settled | in-place writes work, nothing else can be made beside the file (`single-file-session-mount.json`) |
| carry 504 the Telethon 1.46.0 API names | settled | `telethon-1.46.0-api-names.json` |
| TOOLS5 7 and 8 (Cisco `mcp-scanner`, Snyk `agent-scan`) | not run | neither tool is in the plan's installs |
| TOOLS5 10 Atheris, cargo-fuzz, jazzer.js, Go argument types | pending | Task 19 settled Go and Hypothesis only |
| TOOLS5 11 Go, Java, C#, Kotlin, Rust and Swift MCP SDK support for 2026-07-28 | not run | a reading task, not a live one |
| TOOLS5 13 and 14 OWASP MCP identifiers, terminal escapes beyond xterm | not run | reading tasks |
| TOOLS5 15 package versions of tmux, bats and Node in the base image | settled | tmux 3.5a in Debian trixie (Task 19); bats and Node are pinned downloads |
| TOOLS5 1 to 6, 9, 12 | see the table of task 19 | settled or pending there |

## 2026-12-16 — plan 5: the process rulings

**Problem:** Plan 5 settled questions while it was built that no code line explains: an order, a scope, an owner's rule for the live runs, a deferred tool. The next plan must keep or consciously reverse them.
**Fix:**
- Plan 5 ran subagent-driven as plans 1 to 4 did, on `feat/stack-deep-qa` in its own worktree: no merge before plan 6 and a push only on the owner's word; a pre-flight scan of the plan against the spec found 34 items, and the rulings PF-1 to PF-34 amended the plan where the two differed (M1).
- Task 6 (the guard's rows and readers) ran before Task 5 (the pins), because the lock's classes fail the class-equals-table test until the table has the rows; every importer was added to the hook's list once, in Task 6, with an explicit "importer shapes only" exemption in its differential (M2).
- Three tasks were inserted for the time of the default suite, which crossed its 480 s line at 515 s under light load: S5 (profiling), S5b (`tools.required_class` back inside its bound on two 1 MiB shapes) and S5d (the heaviest default cases cheaper or behind `slow_only`); `assert_linear` warms the subject and takes the best of two on both sizes, which closed a false-pass hole in every linearity proof at the price of about 70 s (M3).
- Every commit of the plan names the model that made it in its trailer, a subagent's commit naming the subagent's model; from 2026-12-15 no session line follows it, and earlier commits were not rewritten (M4).
- Nothing in plan 5 is paid. A live run on this server opens no port (no `-p`, no host network, no listener, no publisher), so an http MCP target, the publisher and a browser run of a Mini App stay pending with that reason (M5).
- An install that the permission system refuses is recorded as pending and never retried or worked around: the Telegram live task installed `tma-node` and `telethon` only, and Playwright's Chromium was not one of them (M6).
- The owner's `api_id` and `api_hash` were not supplied on 2026-12-16, so every item that needs the Telegram test environment is recorded pending in the PF-31 table, never passed, and the README status names it (M7).
- The public plugin reaches only the Telegram test environment and knows no driver beyond the `~~tg-user` contract of `CONNECTORS.md` (M8).
- The LLM surfaces of the target (garak, PyRIT, promptfoo) moved to plan 6, so the README's row 5, the manifest and the marketplace entry no longer name them (M9).
- Fuzzing is Go native and Python (Hypothesis-driven argument lists) in `deep` mode only; Atheris is not provisioned (wheels only for cp312 to cp314 and an in-process harness), and Rust and JavaScript fuzzers wait for a pilot (M10).
- The MCP tools and the Telegram test layer run on the pinned `node` 24.24.0 mounted read-only into the pinned `debian-slim` with each npm folder beside it, and the host's own Node is never used (M11).
- A stdio MCP server is bridged inside its own container with `mcp-proxy --host 127.0.0.1`; the Inspector and the suite join that container's network namespace, so the bridge is reachable from nowhere else, and an image without glibc is `unsupported` (M12).
- Cisco `mcp-scanner` and Snyk `agent-scan` are not built (about 50 dependencies including litellm; a service that receives tool names and descriptions), nor is mtcute, nor a shipped tmux or Hypothesis binary: the plugin's own lint covers the need, and the tmux of the target's image is used (M13).
- Go fuzzing needs a vendored copy of the dependencies, and project-language tests (`go test`, pytest) are not generated: one pinned runner, bats, proves every regression file (M14).
- Telegram classes: forged and replayed initData, a webhook without a secret and forged callback data against the plugin's own sandbox are `active-scan`; every send from a test account is `mutate`; none is `exploit`, and Stars use synthetic updates only (M15).
- A test that can only pass is replaced by one that can fail, built from a known answer, a pipeline or the real argv (PF-33); a live run that finds a guessed shape wrong records the tool's answer under `tests/fixtures/*/live/` and the unit test is built from it (M16).
- A reply of the test bot may be read by an LLM agent during a QA run on test accounts (the owner's reading of the content-licensing text, 2026-12-13), and it stays in the run folder and is purged after the report (M17).
- The Go Cobra fixture runs offline in every RUN, but its image BUILD reads Cobra, pflag and mousetrap from the Go module proxy once, checked against `go.sum`, because the vendored copy cannot be committed (the strict scrub refuses it) (M18).
- The L1 `[[unit]]` timeout is 1200 s since the release run: two measurements passed 80% of the old 900 s, 741 s for the default suite at a load of 28.4 before and 18.7 after, and 735 s for the strict L1 run at a load of 23 to 28; the quiet reference is 376 s at a load of 4.6 at `5fe978d0`, the 480 s goal of the default suite is a quiet-machine figure, and a time is never recorded without its load (M19).
**Root cause:** A plan written before the code, on a server shared with other work and an owner who forbids open ports, cannot know which of two reasonable shapes the code will need; each ruling picked one and recorded the cost of being wrong.
**Severity:** Minor

## 2026-12-16 — plan 5: task rulings that changed behaviour

**Problem:** Reviews and live runs of plan 5 turned up behaviour, docs and tests that the plan did not describe; each line below is one ruling of the plan's record that changed the plugin, its docs or its tests.
**Fix:**
- `termtext.clean` shows Cf and Tags characters, zero-width, bidi and variation selectors as visible `<U+XXXX>` tokens and counts them as `hidden_format`; every importer cleans each string leaf after parsing, never the raw bytes, and an unterminated OSC keeps the text after its introducer, so a stray CP1252 byte cannot swallow evidence.
- Target and Node-tool containers never run as uid 0: an explicit `0`, `0:0` or `root` is refused, and the default is the caller's uid, or a fixed non-root id with its `HOME` tmpfs and scratch folder owned by it.
- A binary target is copied once per run into a run-owned 0700 folder (`O_NOFOLLOW`, regular file, executable bit kept) and that copy is mounted read-only, so a swap after the check cannot reach the run; it is copied again only when device, inode, size, mtime or sha256 change.
- `provision._ENV_VALUE_RE` accepts a single plain ASCII space, a trailing one included, because a Docker `-e NAME=VALUE` is one argument that no shell reads and argcomplete's `COMP_LINE` ends with a space; a tab or a newline is still refused.
- The names of an `mcp` or `cli` target may not start with `-` or `.`, because the name reaches argv, labels and paths; the scope refuses a command string handed to a shell or an interpreter (`-c`, `-e`, `--eval` and their glued forms), and a `cli` surface found in Python needs corroboration (a console entry point, a `__main__.py` or a root `cli.py`), an `argparse` import alone being evidence only.
- On a stdio target `mcp_cmd.py up` never passes `--upstreamProtocol auto`: it defaults to `legacy`, and an era mismatch is a failed run that names `up --upstream modern` as the next step, with no hidden restart that would start the target twice.
- Hostile output never reads as complete or clean: an inventory file skipped as oversize, a list reply without its list key or holding a non-list, and a conformance check with an unexpected status are failures, incomplete or unknown, and a listing cut past 64 levels or 200,000 values is a low P4 candidate.
- The lint ranks its candidates so that 500 high-severity low-confidence P4 candidates cannot push out a medium P7 or P11, and a word that mixes Latin letters with another script is a low P7 whatever the look-alike table holds.
- A probe never reports a pass it did not earn: `auth-boundary` is `not_run` unless the malformed-token call answered, `resource-limits` needs one answered probe and stops at the first timeout, and a canary log that overflowed its cap is `not_run`.
- The rug-pull baseline is written by `mcp_baseline.py accept --run R --yes`, which is not an importer and has a consent row, while `mcp_lint.py` only scans; a probe's marker is a file in the shared scratch mount that the plugin writes and reads, never a payload literal.
- A fuzz crash needs two identical reproductions, and `minimized` is a label on the finding, never a gate; a run that ended on a crash that does not reproduce twice is incomplete, more than one distinct seed name is incomplete, and the seed name `deepqa-seed-NNN` is compared as generated.
- `stack-trace` fires only when the exit status is 0 (a recovered trace); a non-zero exit with a trace is `crash` (PF-29), and a benign input that makes the target emit OSC 52 is a candidate.
- `cli_cmd.py regress` is the documented subcommand and `bats` an alias, because the wrapper-doc scan refuses a table name as a wrapper argument; bats runs in the target's own image when that has bash, in `debian-slim` for a binary, and is `unsupported: no bash in the image` otherwise.
- The suffixes of every network the plugin creates (scan, publish, egress, mobsf and the two Telegram networks) are one table that the creators and the Compose refusal both read, and a project network that names or derives one of them is refused before `compose up`.
- The relay's HTTP side forwards only `/bot<token>/test/<method>` and its SOCKS side connects only to the three pinned test-DC addresses and ports; its alias is `tgrelay` on both networks, and a bot under test can therefore open SOCKS to those three addresses through it.
- `tg_http.py exec` is `active-scan` while `run`, `judge` and `--help` carry no class; it refuses a bot or URL target whose classes lack `active-scan`, checks the run's scope confirmation and a production target's approval through the guard's own functions, and the reader in `tools.py` and the hook agree on every module spelling.
- The initData forgery case judges the two repeated-user strings together: both accepted is a finding (the hash cannot cover `user`), an answer that names the edited id is a finding, an accepted answer that names the signed id is a note, and one that names neither is a low finding that says to verify.
- The relay's fake `getMe` carries every flag that aiogram 3.34.0 requires of `BotFullInfo`; the nine it lacked made the bot's own `get_me` retry for a minute, and the recorded list of required fields is the test that fails on the old code.
- `tg_accounts.py provision` and `bot` are infrastructure outside `qa_guard.py run`, like `tg_relay.py up`: they talk only to the Telegram test environment, never to the bot under test, and each writes a ledger note.
- Telethon op arguments reach the driver through a mode-0600 file in the run folder or standard input, never argv; message text stays in the run folder, and `tg_purge.py` (not an importer) removes the transcripts after the report except the evidence of a confirmed finding.
- A self-hosted or vendored copy of `telegram-web-app.js` is no longer stubbed in the Mini App fixture, because stubbing a same-named file of the app's origin over-matches: initData still reaches the real script through the launch parameters, and method calls of such an app are not recorded.
- The tui-test driver of the first design was wrong: its container's main process is now a `sleep`, the program starts in an exec, the screen is `text`, the exit code is `state`'s `exited`, and the tmux driver reads the pane's status line first so that a crash trace keeps its first line.
- `conformance` writes `checks.json` only with `--output-dir`, so the command passes it, refuses `--scenario` together with `--requirements`, and sets `dns-rebinding-protection` aside as `skipped_bridge` behind `mcp-proxy`, where the HTTP layer is the proxy's.
- The floors of `tmux` and `tui-test` are `observe`, as `adb` is, and their readers raise the class: typing and `send-keys` are `mutate` and a tape is `exploit`, so no wrapper of the plugin runs one.
- A pure-Python dependency with no wheel (`pyaes`) installs by `unpack`: the archive is pinned by sha256, extraction refuses traversal, absolute names, links, devices and oversize members, and nothing is built or run.
- The wrapper-doc exemption of the `conformance` subcommand is proved through the production helper that the scan loop and the planted cases both call, so a test cannot pass on its own copy of the rule.
- The triager owns every static plan-5 oracle of `findings.STATIC_ORACLES` and goes straight to its step 5 when `security-static.json` is empty but other candidate files hold static candidates, because a static candidate has nothing for the verifier to replay.
**Root cause:** The plan could not see what a hostile target, a live tool or a reviewer's scratch copy would do; each line is the shape one of them forced.
**Severity:** Major

## 2026-12-16 — plan 5 task 23: release prep for 0.5.0, and what the release measured

**Problem:** The last task of plan 5 moves the versions to 0.5.0, writes the status from the PF-31 tables, and measures the default suite once more. The server was shared with other sessions, so no time below is a quiet one.
**Fix:**
- Measured on this server: the default suite ran 4,932 tests in 741 s at a load of 28 (19 at the end), 109 skipped; with `DEEP_QA_SLOW=1` 2,960 s at a load of 18 to 28, 74 skipped; `plugin_test.py --plugin stack-deep-qa --strict` (the L1 `[[unit]]` run included) 735 s at a load of 23 to 28, 0 fail, 0 warn. Earlier runs of this plan took 376 s at a load of 4.6 and 500 to 650 s at 9 to 22, against the 480 s line, so the numbers that crossed 720 s are loaded ones; the L1 timeout nevertheless went to 1200 s, which is the rule (M19) and leaves a loaded run room.
- The converter wrote the plugin to a scratch folder for 11 of 11 targets (6,542 files, 44 dropped, 13 warnings, as at 0.4.0), and each carried `mobile-qa`, `mcp-qa`, `cli-qa` and `telegram-qa`. The scrub reports only the three test-DC addresses of `test-dcs.json` and the safety pass only `lease.py:2747`; both are on main's allow lists and clear when the branch takes main.
- The README status is read from the PF-31 tables by a test: a pending row that needs credentials or a browser must be named there, and the carry-530 row moved out of the table; TG 11 stays, reworded.
**Root cause:** A release note written by hand drifts from the table it summarises; a test that reads both cannot.
**Severity:** Minor

## 2026-12-16 — plan 5, the final fix wave (two whole-branch reviews, one fixer)

- **The relay forwards the run's own test bot and no other (B1).** In forward mode it refused no token: any `<id>:<secret>` on a `/test/` path went to the Bot API, so a hostile bot on the internal network could send the read-only project mount to a test chat of its own, and SOCKS listened on `0.0.0.0`, a second route to the three test data centres from the bot's network. Now the relay is told the bot by a small file (`runs/<run>/telegram/relay-bind/allowed-bot.json`, mode 0600: the id and the SHA-256 of the token, never the token) in a folder mounted read-only at `/bind`, named by `TG_RELAY_BOT_FILE` (a variable, not an argument, so nothing about the bot is on a command line), read again on every request (a single-file mount would not see a replaced file, so the mount is the folder). Until it holds a bot every Bot API path is a 403. `tg_relay.py allow-bot` writes it; `up` does when `TG_TEST_BOT_TOKEN` is set; `tg_accounts.py bot` does once it has the token. SOCKS is bound to `--socks-listen auto`, the address the container's host name resolves to.
  **Settled live, offline (no byte left the machine):** `/etc/hosts` of a container created on `qa-<run>_tg_in` keeps that address when the container joins `tg_out` and the project network later, so `auto` is the driver-side address: a probe on the bot's network got a refused connection on the SOCKS port and a 403 for a foreign token and for the run's own token before binding, a probe on `tg_in` got the SOCKS greeting and reply 2 for a destination that is not pinned, and inside the relay its own loopback refuses the SOCKS port while the Bot API port answers there (`relay-forward-refusals.json`). **Not settled:** the forward mode's real traffic and Telethon through SOCKS (test-DC class, no credentials). The bot that holds the run's own token can still call any test-environment method as itself: that is the run's bot.
- **A variable that holds a secret has a name the plugin recognises (B2).** `token_env` and `webhook.secret_env` of the HTTP spec, and `allow-bot --token-env`, accept only `TG_TEST_*`, `QA_*` or a name the scope lists as `${NAME}`; before, a spec could name `GITHUB_TOKEN` and its value went as a header to the scope's URL. `TG_HOOK_PHRASE` became `TG_TEST_HOOK_PHRASE` in the docs and tests. (`tg_relay.py:85`, the finding's line, is `check_env_name` of the API-root variable, whose value is never read.)
- **The confirmed scope shows what runs (B3).** `scope show --format text` prints `run` (as a JSON list), `transport`, `service`, `binary`, `port`, `path` and an app's `platform` and `backends` under each target. A control character in a word of `run` is refused by the scope parser before it reaches that text.
- **A folder that cannot be searched is an incomplete run (B4).** `os.path.lexists` answers "not there" for every error, so a result folder with no search permission read as one with no results. `importkit.present` says absent for FileNotFoundError alone and raises `Skip` otherwise; the ten places use it. The tests run as root, so the error is injected into `os.lstat` for one path. `tui_cmd.read_raw` returns `(None, False)` for an unreadable capture exactly as for a missing one, and its callers already record a missing capture as a problem of the session, so that site changed no outcome.
- **The purge names what it could not judge (B5), the driver signs up test numbers only (B6), a failed unwind says so (B7), the private-name scan reads file and folder names (B8).** `strip_evidence` raises for an evidence file over 4 MiB or not valid JSON and the purge lists it in its failures (exit 5); `op_signup` requires `99966[123]\d{4}`; `tg_relay.py up` that fails and cannot remove its container or networks warns, names them and exits 4; the name scan of `test_docs.py` also fails on any file or folder whose name holds one of the needles its content scan looks for.
- The `[[unit]]` timeout line of the plan-3 entry is marked superseded by the 1200 s entry (B9).

## 2026-12-16 — plan 5, the final fix wave: the closing round

- **SOCKS starts only inside the subnet of `tg_in` (R2).** `own_address()` took any private, non-loopback IPv4 the host name resolved to; with fake resolvers it accepted 172.19.0.7, 10.20.0.3 and 192.168.5.9, so a Docker that ever resolved the name to the bot network's address would have put SOCKS where the bot can reach it. `tg_relay.py up` now reads the one IPv4 subnet of `qa-<run>_tg_in` from `docker network inspect` after creating it (none or several is exit 4 and the unwind) and passes `--socks-subnet`; `relay_server.socks_address` exits 2 unless the address lies inside it, and forward mode without a subnet does not start. The live `ForwardRelay` test is the regression check.
- **Four more `lexists` places (`api_results._read_hurl`, `cli_discover.read_tree`, `mcp_probe.read_tools`, `mcp_probe.write_candidates`) go through `importkit.present`.** An unreadable earlier `mcp-probe.json` is exit 5: it is never written over. `lexists` is still used for removal and ownership checks in `codify.py`, `lease.py`, `sandbox.py` and others, where "cannot tell" is acted on separately; they were not in the ruling.
- `tg_relay.py`'s header no longer says the bot token never passes through the wrapper: `allow-bot` and `up` read it from the environment and keep its id and SHA-256 only.

## 2026-12-16 — plan 5: the suite passes as a non-root user, as CI runs it

- **Problem:** the suite passed here (root) and failed in CI as the non-root `runner` user (12 failures, 65 errors, all reproduced as `nobody` with Python 3.12).
- **`provision._check_mount` crashed on a link it may not read.** `os.path.realpath("/proc/1/root")` raises `PermissionError` for anyone but root, so the mount check died instead of refusing. The path is now judged as written first, and a path whose links cannot be followed is `ValueError` ("cannot be resolved"), never mounted.
- **Tests that faked root (`os.geteuid` = 0) while the folders were really owned by the test user.** `target_run._private_dir` and `lease.arm_deadline` read the faked uid. Both now read a patchable `EUID` seam (as `tg_user` does); a test fakes the hand-over without faking who owns the real folders, and `lease` tests choose root or a user through `self.euid`. No guard got weaker: `_private_dir` has a test that another user's folder and a link are refused.
- **`hand_over` leaves the scratch folder to a caller that is not root** (it is the container user already): the two stage tests assert that for `.` when not root, and that it is handed over when root.
- **The generated MCP test imports `pytest`,** which CI does not install: the codify harness ships a stand-in beside its stand-in SDK (the marker and `skip` only; the harness calls each test itself).
- **Rule for the next test:** do not fake the uid of a process that also checks who owns real files; patch the seam of the one decision under test, and run the suite once as a user (`runuser -u nobody`) before pushing.

## 2026-12-17 — plan 5 task 20: the test-DC class ran with the owner's credentials and stopped at the login

- **Problem:** the owner supplied `TG_TEST_API_ID` and `TG_TEST_API_HASH`, and the five tests of `TestDc` ran on this machine with the relay in forward mode; all five failed at the sign-up of the first account, so nothing past the login was tried and no PF-31 TG row passed (T1).
- **What Telegram's test environment did:** it announced `SentCodeTypeSms` of 5 digits on DC 1, 2 and 3 and answered `PHONE_CODE_INVALID` to `XXXXX` and `XXXXXX` (X the DC digit), for fresh numbers and for the documented `9996621234`; DC 2 also refused the digits 0 to 4 repeated, and the sixth wrong attempt on one hash was `PHONE_CODE_EXPIRED` (T2).
- **Not the driver:** another project reported the same on 2026-10-26 (TDLib 1.8.69, DC 2, `22222`, an SMS of 5 digits). The documentation (core.telegram.org/api/auth, Telethon's test-server page) still says `XXXXX`. The accepted rule is unknown, so the check stays pending and the cause is outside the plugin (T3).
- **Fix:** a rejected code reported only `code_invalid`, which hid the announced kind and length; the driver now returns `PhoneCodeInvalidError SentCodeTypeSms length=5` as `detail` and `tg_accounts.py provision` puts it in its stop message, never the number or the code. Tests: `test_tg_user` (`test_a_rejected_code_says_what_telegram_announced_and_never_the_number_or_the_code`, `test_a_code_that_is_rejected_both_ways_stops_with_what_telegram_announced`) fail on the old code (T4).
- **Settled by the run:** Telethon over the relay's SOCKS5 with `rdns` off; the relay's pins reached on DC 1, 2 and 3; DC 2 on port 443 and on 80; `relay.refused.jsonl` empty over connect, config read, code request and sign-in; `help.getConfig` of the test DC says `test_mode` true and lists DC 1 at an address other than the pin, port 80 only (T5).
- **The pin of DC 1 was left alone:** the pinned address still answered on 443, so the pin is not wrong in effect; moving it to the address of the config (port 80 only there) needs a run that gets past the login. A relay that refuses an address Telethon takes from `help.getConfig` is still the safe default (T6).
- **Not tried, by rule:** other numbers than `99966XYYYY`, any production Telegram, a real device or a browser login, and a retry loop around the code: five wrong attempts on a hash already expire it. Nothing was recorded as a fixture, because `rec()` runs only after a passing assertion (T7).
- **To resume:** read Telegram's current test-account text, or sign in once with a real test client to see which code its own flow expects, then run `tests.live.test_live_telegram.TestDc` again with `DEEP_QA_LIVE_TELEGRAM=1`; the first test settles TG 1 and TG 3 and the other four follow from it (T8).

## 2026-12-18 — plan 6 task 3: the Python floor is 3.10

- **Decision (the author's, not the owner's and not the spec's):** the plugin's own scripts run on Python 3.10 or later. The README, the doctor's `python` row and the suite agree; CI runs 3.12. The floor was 3.9 in the README and the doctor while the suite already needed more, and plan 6 task 2 needs `os.path.realpath(strict=)`, which arrived in 3.10.
- **What stays 3.11+, by design:** the tools' Python (`tools_python`, the scanners, the offline Telegram capability, spec §11) is a separate row from the running Python and is unchanged; `_rmtree_at` keeps its fallback for a `shutil` with no `dir_fd`.
- **What 3.10 showed:** three tests failed on 3.10 and none of the code under test was wrong. `HttpSide` stubbed an `ssl` context without `verify_mode` and `check_hostname`, which `http.client` reads from 3.10; `RemovalNeverFollowsALink` reached the venv installer on an interpreter other than the pinned one and, with no `uv`, stopped at exit 4 before the link check it tests; `test_docs` ran the repository's `plugin_test.py` with the running interpreter, and that runner reads `tomllib` (3.11+). Each test got a setup that is correct on every supported Python; no assertion was weakened.
- **Guard:** `test_release.Release.test_python_floor_is_3_10_everywhere` fails on a 3.9 claim in the README, the doctor, the skills, the hooks, the agents or the tests, and pins the three documented 3.11+ lines of the doctor.

## 2026-12-18 — plan 6 task 4: the public Telegram surface is the offline layers, the test-DC class is parked

- **Decision (the owner's, 2026-12-17):** the public plugin checks Telegram through its offline layers only: relay record mode, HTTP and seam cases, Mini App `initData`. A live check, a Telegram account that writes to the bot, goes through a driver bound to `~~tg-user`, which the user brings.
- **Why:** since 2026 Telegram's test DCs do not make accounts for the reserved `99966XYYYY` numbers. The run of 2026-12-17 stopped at the sign-up (see the entry above), and three independent sources say the same: gotd/td's `telegram/dcs/test.go`, mctl-telegram issue #854 and its PR #987, and a TDLib issue of 2026-10-26.
- **What changed:** `TestDc.setUpClass` skips with `PARKED_REASON` whatever the environment holds, after the credential check (a missing switch or credential is named first); the bodies stay, and `PARKED = False` resumes them. The README, `deep-qa`, `telegram-qa`, its references, `tos.md` and the explorer describe the offline layers, with live checks through `~~tg-user`; the words "the Telegram test environment only" left the description. The PF-31 rows TG 1, 3, 4, 5, 6, 7 and 8 read "parked: test DCs closed to new accounts (2026-12-17)", and TG 11 says what a bound driver may declare.
- **Unchanged:** the relay's forward mode, its token binding and its SOCKS subnet stay for a driver that can use them. The manifest and the marketplace description are Task 17's. The doctor's `telegram` row still names `TG_TEST_API_ID` and `TG_TEST_API_HASH` for the test-DC layer; it is code, outside this task.
- **Guard:** `test_no_doc_promises_test_environment_accounts` fails on a document that promises accounts on the test environment without saying they are parked; the one sentence that stays true, the `tg_user.py` driver contract ("declares the test environment only and refuses a production bot target"), is excluded by that wording. `test_the_test_dc_class_is_parked_with_its_reason_and_sources` fails on a class that signs in, or that skips without the reason and the sources.

## 2026-12-19 — plan 6 task 8: the remote session in the orchestrator, the doctor and the docs

- **What it is:** a new `## Remote session` part of the `deep-qa` skill (steps RS1 to RS6, after "Plan and budget", so the thirteen Run steps keep their numbers): rent (`lease.py create --purpose docker-host`, price and the owner's yes first), prepare, `remote.py push` and `secrets`, the Run steps through `remote.py exec`, `pull`, then `lease.py delete` and `sweep` with a check that nothing of ours is left on either machine. The sandbox of a remote run (up, down, reset) goes through `exec` too, never locally.
- **No port on this server:** `publish.refuse_remote_engine` stays for a `DOCKER_HOST` set here, and `publish.REMOTE_ENGINE` now says `remote Docker engine: run the work on a leased Docker host (remote.py)`. The new text never suggests `-p`, a host network, a wildcard address, `ssh -L` or `DOCKER_HOST=ssh://`; the older backends (`remote-kvm`, `mac-ssh`) keep their forwards only with the owner's yes. `test_docs_never_suggest_a_port_or_tunnel_on_this_server` reads only the new text (the Remote session part of `SKILL.md`, `references/remote.md`, the `remote-run` scenario) and lets a mention pass only inside a refusal.
- **Doctor:** `docker_host` (can a Docker host be rented, which ones are open; reads `leases.json` and the environment by name only) and `no_open_port` (no container with a label of this plugin publishes a port, no `ssh -L` process built with the plugin's option set runs, no open publisher record in a local run; a read that could not be made is a `warn`, never `ok`). A run pulled under `.deep-qa/remote/` is not a record of this machine.
- **Telegram rows:** the doctor's `telegram` capability is `limited` with the offline layers whatever is set (the credentials and the pinned Telethon belonged to the parked test-DC class); `telegram_creds` still reports names set or unset. The first-run scenario shows the new rows.
- **Carried from the review of tasks 5 to 7:** the remote login shell must be bash (said in the README, the guard skill and contract, `remote.md` and `leases.md`; `prepare-docker.sh` now fails before installing anything unless the login user's shell, read with `getent`, is bash); every `apt-get` call of that script carries `LC_ALL=C` in its `env` list because the lock patterns are English; `leases.md` says the `:22` listener passes when its process list includes `systemd`, which is what the awk filter reads.
- **Guard:** `test_remote_session_steps_exist_and_parse`, `test_doctor_reports_leases_and_no_open_ports`, the `PrepareDockerScript` login-shell and locale tests and `PlanSixRemoteSessionRelease` fail on a missing step, a missing row, a script that installs before it checks the shell, or an apt call without `LC_ALL=C`.

## 2026-12-19 — plan 6 task 8, fix round 1: a row that cannot read says so

- **Doctor `no_open_port`:** a redirected state folder, an unreadable `runs/` (any error but a missing one) and an `env.json` that is not an object are `warn`, no longer "none"; `docker ps` text that is not JSON counts as unread lines and warns although docker exited 0; `ps` is asked `-ww` so `COLUMNS` cannot cut an `ssh -L` line short. The rule for every read of this row: what could not be read is never `ok`.
- **`telegram_creds`:** information only, always `ok`; the public Telegram layers need no credential.
- **Remote session text:** RS1 starts with `lease.py sweep` and `status`; RS6 is stated to run whatever happened in RS3 to RS5; RS6's block runs the doctor. The port-and-tunnel doc test now needs the refusal in the same clause as the mention.
