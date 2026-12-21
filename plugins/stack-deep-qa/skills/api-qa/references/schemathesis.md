# Schemathesis

Schemathesis 4.34.4 (tag `v4.34.4` of `schemathesis/schemathesis`, pinned in `tools.lock.json`) runs from its container
image, behind the guard at class `active-scan`, against a port of the run's sandbox or a staging host. Source paths below are
relative to the repository root at that tag.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/api_cmd.py" --root "$ROOT" schemathesis --run "$RUN" --service "$SERVICE" --port 3000 --spec-path /openapi.json --role alice --operation "GET /orders/{orderId}" --seed 7
```

`--port` is the service's container port as `sandbox.py ports` lists it; the container joins the run's forwarder and
reaches the app on the same loopback URL as the host. `--spec FILE` and `--spec-path PATH` are exclusive.

`--target URL` replaces `--service` and `--port` (the two forms are exclusive, one is required). A loopback origin that is one of the
sandbox's published ports takes the route above. Any other host goes through `scanrun.choose_route`: the guard must allow it for
`active-scan` (an ownership proof, the scope's classes, a confirmed scope; for production also an approval), the run starts its Squid
egress proxy for exactly that `host:port`, and the container joins `qa-<run>_egress_in` with `--proxy http://qa-<run>-egress:3128`. The
schema fetched by `--spec-path` goes through the same proxy. The proxy and its two networks are removed when the run ends, after the
tool's container. `--dry-run` shows the command and starts nothing.

Schemathesis (and CATS) is a heavy scanner: it holds `runs/<run>/scanner.lock` for the whole run, on the sandbox route too, so a second heavy scanner of the run exits 4 with `another scanner (zap, started 17:05) holds this run; wait or stop it` (exit 4 and no container). Hurl and the role matrix are light and never take it; a scanner and a role run on one key share that key's rate limit. A dry run takes no lock.
`--spec` names a file inside the project (a file elsewhere is refused with exit 2: copy it into the project first, for example under `.deep-qa/`): it is mounted read-only and
`invocation.json` records its path relative to the project, which a later `--spec` resolves to the same file. `--spec-path` is where the app serves
its schema (`/openapi.json`) and is recorded as `spec_path`, never beside `spec`.

## Every flag `api_cmd.py` passes

| Flag | Meaning | Source |
|---|---|---|
| `--config-file PATH` (before `run`) | a `schemathesis.toml` written in the run folder, only when `--peers` is given | `cli/commands/__init__.py` |
| `run LOCATION` | the mounted spec, or the base URL plus `--spec-path` | `cli/commands/run/__init__.py` |
| `-u/--url` | the sandbox's loopback base URL, or the `--target` origin | `cli/options.py` BASE_URL |
| `--proxy URL` | only for a staging host: `http://qa-<run>-egress:3128`. "Set the proxy for all network requests"; the schema fetch (`schema_request_kwargs`, `proxies`) and every test request take it, so no request leaves outside the proxy | `cli/options.py` `PROXY`; `config/_projects.py` `schema_request_kwargs`, `proxy_for` (read at the tag `v4.34.4`) |
| `--report json,ndjson,junit` and `--report-dir /out` | the report files; the NDJSON is the one `api_results.py` reads | `cli/options.py`; `config/_report.py` (`ReportFormat`, files are `<format>-<timestamp>.<ext>`) |
| `--rate-limit N/m` | `N` is the scope target's requests per second times 60; the slowest covering target wins, the default rate when none covers it (`common.pace_for`: 2 a second is `120/m`, a drafted sandbox rate of 5 is `300/m`, the owner's ceiling of 10 is `600/m`; the same number as the guard's bucket for the target) | `cli/options.py`; `core/rate_limit.py` |
| `--auth-wfc FILE`, `--auth-wfc-user NAME` | the role's token as a `Bearer` header in a private mode-0600 JSON file mounted at `/cfg/auth.json`; the user is `--role` | `cli/options.py`; `docs/guides/auth.md` |
| `[auth.wfc] path, peers` in `schemathesis.toml` | the peers of the BOLA check; at least two; only a TOML file can set it | `config/_auth.py`; `docs/guides/object-level-authorization.md` |
| `--phases` | any of `examples`, `coverage`, `fuzzing`, `stateful` | `cli/commands/run/__init__.py` |
| `--checks` | check names, such as `object_level_authorization` | `cli/options.py`; `docs/reference/checks.md` |
| `--max-examples`, `--seed` | the size of the run and the seed a replay repeats | `cli/options.py` |
| `--include-name 'METHOD /path'` | one operation by its path template (the `--operation` option; repeats are de-duplicated, as duplicates are a usage error) | `cli/commands/run/filters.py` (a hidden option, absent from `--help`; accepted by 4.34.4 on a live run) |
| `--workdir /out` (docker) | a writable working folder under `--read-only`, because TraceCov writes `schema-coverage.html` into the cwd | `Dockerfile`; `docs/guides/coverage.md` |

## Rulings

- `--include-name` exists at 4.34.4, so no `--include-method` plus `--include-path` fallback is needed. It matches the
  spec's own path template, and `app_model.norm_path` keeps a named placeholder such as `{orderId}` as written, so a
  candidate's `route` goes back into `--operation` unchanged.
- The rate-limit flag exists; there is no `--workers` fallback.
- A role needs no extra mechanism: `--auth-wfc` and `--auth-wfc-user` exist.
- There is no telemetry or update-check option at 4.34.4 (searched in `src`); `DO_NOT_TRACK=1` is set anyway.
- The default report sanitization replaces credential headers with `[Filtered]`; the reader masks every text on top of that.

## What the reader takes from the NDJSON report

`api_results.py candidates --tool schemathesis` reads every `*.ndjson` file of the folder, line by line (64 MiB per file,
1 MiB per line, nesting at most 64, strict UTF-8). A line that fails is skipped and counted. It does not depend on event
names, which changed in 4.34.0. A check is any object with a `name` in the table below and a `status` of `failure` or
`failed`. The real `ScenarioFinished` event (`reporting/ndjson.py`, `engine/recorder.py`) keeps the context beside it:

```json
{"ScenarioFinished": {"label": "GET /orders/{id}", "status": "failure", "recorder": {
  "label": "GET /orders/{id}",
  "cases": {"c1a2b3": {"value": {"method": "GET", "path": "/orders/{id}", "id": "c1a2b3"}}},
  "checks": {"c1a2b3": [{"name": "not_a_server_error", "status": "failure",
                         "failure_info": {"failure": {"operation": "GET /orders/{id}", "case_id": "c1a2b3"}}}]},
  "interactions": {"c1a2b3": {"request": {"method": "GET", "uri": "http://shop.example.test/orders/7"},
                              "response": {"status_code": 500}}}}}}
```

- The route is the method and the normalised path template of the check's label, else the failure's `operation`, else the
  case's method and path, else the scenario's label.
- The status code is `interactions[<failing case id>].response.status_code`; the failing case of a BOLA failure is the
  peer's probe, the one in `failure.case_id`.
- The seed is the `seed` of the `Initialize` line and of no other event, kept for every candidate that follows: a later event or
  a nested object that carries a `seed` of its own does not replace it. A candidate with a seed can be replayed with the same
  `--seed`.
- A `bola` candidate carries `actor`, the `auth_identity` of the failing case (the peer that was served), when the failure names
  that case in `failure.case_id`. Without it the candidate has no actor.
- A flat object that carries its own `label`, `message`, `request` and `response` reads too.
- Response and request bodies are `{"$base64": ...}`; only a masked prefix of the response goes into the evidence file.

| Check | Oracle | Kind | CWE | Severity |
|---|---|---|---|---|
| `not_a_server_error` | `http-5xx` | bug | | high |
| `object_level_authorization` | `bola` | security | CWE-639 | high |
| `ignored_auth` | `ignored-auth` | security | CWE-287 | high |
| `use_after_free` | `use-after-free` | bug | | medium |
| `negative_data_rejection` | `negative-data-accepted` | bug | | medium |
| `status_code_conformance` | `status-code` | bug | | low |
| `response_schema_conformance` | `schema-violation` | bug | | low |

The signature is `oracle|route|status class` (`5xx`, `2xx`, or `none`), so a route that fails with 500 for a hundred inputs is
one candidate. The JSON and JUnit reports are not read: the NDJSON holds the same checks, and XML is never parsed.

## Fixture

`tests/fixtures/schemathesis/events.ndjson` is the shape above, trimmed to what the tests need and written the way the
serializer writes it (sources: `reporting/ndjson.py`, `engine/recorder.py`, `core/failures.py` at the tag). Two choices differ
from a real run: ids are short placeholders, and request headers are unsanitized (`Bearer x`) so that the masking tests have a
credential to find.

## Replays

A run with `--target` records `target` (and `service` and `port` as null) in `invocation.json`; its replay passes `--target` with the
same value, so the same route is chosen again. A run of `--service` and `--port` replays with those.

A replay of a Schemathesis candidate passes `--operation 'METHOD /path'`, `--seed` and `--checks` with the candidate's own check
(`not_a_server_error`, `ignored_auth`, `object_level_authorization`, ...), plus `--peers` for `bola`. POST, PUT and PATCH candidates of
`http-5xx`, `ignored-auth` and `bola` use this command instead of a body-less Hurl file, and so does a `bola` candidate with no
`actor`. A `bola` candidate that has an `actor` replays as a Hurl file run only as that role (`"roles": [actor]`): never as the
object's owner, who is always served and would make every replay "reproduce".
