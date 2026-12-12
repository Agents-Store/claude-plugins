# No spec: an OpenAPI draft from a HAR

When the app has no OpenAPI file and serves none, the web exploration already recorded what the API looks like. The browser
fixture of [web-qa](../../web-qa/SKILL.md) saves `network.har` for each test (`recordHar` with `content: 'omit'`, so no bodies)
under the spec project's `test-results/`. Never save a HAR with bodies for this purpose: they hold test-account data and
tokens, and a HAR never leaves `.deep-qa/`.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/api_cmd.py" --root "$ROOT" har2openapi --run "$RUN" --har "$HAR" --prefix "$BASE" --keep '^/api/'
```

`--har` names a file inside the project (a file elsewhere is refused with exit 2: copy it into the project first, for example under `.deep-qa/`).
The command runs `mitmproxy2swagger` 0.15.0 in two passes and touches no network. The first pass lists every path it saw as an
`ignore:` line under `x-path-templates`; `--keep` is a regular expression, and each path it matches is turned into a real
template before the second pass writes the draft (`runs/<run>/api/openapi-from-har.yml`; the default keeps every path). It never
passes `-e/--examples` or `-hd/--headers`, which would copy bodies and headers into the spec.

The draft is a starting point, not a contract:

1. Read it. Replace guessed path parameters by their real names (`{orderId}`), because `--operation` and the candidates use the
   template as written.
2. Add `security` and the response schemas that the HAR could not show; a draft with no declared responses gives Schemathesis
   little to compare with, and `ignored_auth` needs the declared auth scheme.
3. Save the edited file in the project (a spec under `.deep-qa/` is fine) and pass it to `--spec`.
4. Say in the report that the spec was derived from traffic: an operation the browser never called is not tested.

## From a mobile app

An Android app has no browser to record, and the traffic that matters is the app's own. `traffic_cmd.py` (the [mobile-qa](../../mobile-qa/SKILL.md) skill) captures it from the run's
emulator through a proxy that lets only the scope's backends and third-party origins through, keeps a HAR with no body and no credential, and draws the same draft from it:

```bash
python3 skills/mobile-qa/scripts/traffic_cmd.py ca-install --run "$RUN"
python3 skills/mobile-qa/scripts/traffic_cmd.py capture --run "$RUN" --seconds 120 --flow flows/login.yaml
python3 skills/mobile-qa/scripts/traffic_cmd.py openapi --run "$RUN"
```

`openapi` runs `har2openapi` on `runs/<run>/api/device.har` with the backend that the capture saw most as the prefix and imports the operations into the app model, so steps 1 to 4
above apply to the draft in the same way. An app that pins its certificates cannot be captured: the note says `pinned` and there is no draft.
[traffic.md](../../mobile-qa/references/traffic.md) has the rules and what is still unverified.

When there is no HAR either, write Hurl flows for the operations the human names, or ask for the spec: a fuzzer without a
contract only finds crashes.
