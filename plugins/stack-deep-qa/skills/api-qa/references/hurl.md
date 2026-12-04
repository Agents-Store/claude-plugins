# Hurl

Hurl 8.1.0 (tag `8.1.0` of `Orange-OpenSource/hurl`, pinned in `tools.lock.json`) runs from its container image, entrypoint
`/usr/bin/hurl`, behind the guard. Source paths below are relative to the repository root at that tag.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/api_cmd.py" --root "$ROOT" hurl --run "$RUN" --target "$BASE" --file flows/orders.hurl --file flows/refunds.hurl --role alice
```

The guard class follows the methods in the files: `observe` for GET, HEAD and OPTIONS only, otherwise `mutate`. The target must be
a plain http(s) origin; a sandbox origin joins the run's forwarder network, any other target uses the bridge network. A
file may live outside the project: it is checked and copied to `runs/<run>/api/hurl/<n>/in/`, and the copy is what runs.

## The gate every file passes (`api_cmd.check_hurl`)

- A request line is a method from `GET HEAD OPTIONS POST PUT PATCH DELETE` and `{{base_url}}` followed by `/`, `?` or the end.
  No absolute URL, scheme-relative URL, other variable, `{{base_url}}.evil` or user-info host.
- A response line is `HTTP`, optionally with a version, and a status or `*`.
- A request header value is a `{{name}}` reference (`Authorization: Bearer {{token}}`), never a literal credential.
  `[BasicAuth]` and `[Cookies]` lines are a literal name, a colon and a reference.
- `[Options]` keys `location`, `location-trusted`, `proxy`, `unix-socket`, `connect-to`, `resolve`, `variable`, `repeat`, `retry`,
  `retry-interval`, `delay` and `user` are refused, and so is a capture named `base_url` and a line that starts with `--`.
- A refused file ends the command with exit 4 before anything runs.

## Every flag `api_cmd.py` passes

| Flag | Meaning | Source |
|---|---|---|
| `--test`, `--jobs 1` | test mode, one file at a time | `packages/hurl/src/cli/options/commands.rs` |
| `--variable base_url=URL` | the target origin | same |
| `--delay MS` | milliseconds before each request: 60000 divided by the scope's requests per minute, rounded up | `commands.rs` `delay()`; `docs/manual/hurl.md` |
| `--report-json /out` | writes `report.json` and `store/` into the run folder | `commands.rs`; `packages/hurl/src/report/json/mod.rs` |
| `--secrets-file /cfg/secrets.env` | `token=<value>` in a private mode-0600 file mounted read-only; the value is redacted from reports | `commands.rs`; `docs/manual/hurl.md` |

## What the reader takes from `report.json`

`report.json` is an array with one object per file (`packages/hurl/src/json/result.rs`): `filename`, `success`, `time`, `cookies`
and `entries`. Each entry has `index`, `line`, `calls` (request and response), `captures`, `asserts` and `curl_cmd`:

```json
[{"filename": "/in/orders.hurl", "success": false, "entries": [
  {"index": 2, "line": 5, "calls": [{"request": {"method": "GET", "url": "http://shop.example.test/orders/8"}}],
   "asserts": [{"success": true, "line": 6}, {"success": false, "line": 7, "message": "Assert failure ..."}]}]}]
```

Every assert with `"success": false` is a candidate: oracle `hurl-assert`, signature `<file name>:<line>` (the assert's own
line), severity medium, route from the entry's last request. A runtime error with no assert (a refused connection) is not an
assert and gives no candidate; read the run log for it. The candidate records `source`, the checked input of the run.

## Replays

`api_results.py replay` writes `runs/<run>/api/replay/<id>.hurl`. For `http-5xx`, `ignored-auth` and `bola` it holds one request,
`HTTP *` and an `[Asserts]` section (`status < 500`; `status >= 400` without credentials; `status >= 400` with
`Authorization: Bearer {{token}}`), and nothing else: the host is `{{base_url}}`, only the path and query of the original request
are kept, no body is kept, and the credential is `{{token}}`. A `bola` replay prints `"roles"`: run the file once per peer with
`--role`. A POST, PUT or PATCH candidate with a Schemathesis invocation and a seed is not replayed as a Hurl file (no body is kept): it gets
the seeded `schemathesis` command instead. For `hurl-assert` the replay is the checked input itself, so captures that earlier entries made still happen.

## Fixture

`tests/fixtures/hurl/report.json` has the single-line layout that `write_report` serializes, trimmed: one file, two entries, one
failed assert at line 7 of `orders.hurl`. Sources: `json/result.rs` and `report/json/mod.rs` at the tag.
