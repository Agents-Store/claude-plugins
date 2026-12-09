# Hurl

Hurl 8.1.0 (tag `8.1.0` of `Orange-OpenSource/hurl`, pinned in `tools.lock.json`) runs from its container image, entrypoint
`/usr/bin/hurl`, behind the guard. Source paths below are relative to the repository root at that tag.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/api_cmd.py" --root "$ROOT" hurl --run "$RUN" --target "$BASE" --file flows/orders.hurl --file flows/refunds.hurl --role alice
```

The guard class follows the methods in the files: `observe` for GET, HEAD and OPTIONS only, otherwise `mutate`. The target must be
a plain http(s) origin. A port of the run's sandbox joins the run's forwarder network. Any other host must be one the guard allows for the
files' class (a host that is in the scope, or a third-party origin of the scope for `observe` reads only: the guard allows nothing else on it): the run starts its egress proxy for that `host:port`,
the container joins `qa-<run>_egress_in` and Hurl gets `--proxy http://qa-<run>-egress:3128`. Hurl never gets the `bridge` network, and a
loopback address that is not a sandbox port is refused with exit 4 (it would be this host's own service). A
file must live inside the project (a file elsewhere is refused with exit 2: copy it into the project first, for example under `.deep-qa/`): it is checked and copied to `runs/<run>/api/hurl/<n>/in/`, and the copy is what runs.

## The gate every file passes (`api_cmd.check_hurl`)

- A request line is a method from `GET HEAD OPTIONS POST PUT PATCH DELETE` and `{{base_url}}` followed by `/`, `?` or the end.
  No absolute URL, scheme-relative URL, other variable, `{{base_url}}.evil` or user-info host.
- A response line is `HTTP`, optionally with a version, and a status or `*`.
- A request header value is a `{{name}}` reference (`Authorization: Bearer {{token}}`), never a literal credential.
  `[BasicAuth]` and `[Cookies]` lines are a literal name, a colon and a reference.
- A section header is `[Name]`, optional blanks and an optional `# comment`, as Hurl reads it. Any other line that starts with `[`
  (an unclosed or padded header, a one-line JSON array) is refused, so no header can hide the lines under it.
- `[Options]` is an allow-list of the keys Hurl 8.1.0 accepts that cannot send traffic elsewhere or write a file (the match on the
  option name in `packages/hurl_core/src/parser/option.rs` at the tag lists 48 keys): `compressed`, `connect-timeout`,
  `fail-with-body`, `http1.0`, `http1.1`, `http2`, `http2-prior-knowledge`, `http3`, `ipv4`, `ipv6`, `limit-rate`, `max-redirs`,
  `max-time`, `no-header`, `no-jsonpath-coercion`, `skip`, `tls-max`, `tls-min`. The other 30 are refused, among them `location`,
  `location-trusted`, `proxy`, `connect-to`, `resolve`, `unix-socket`, `variable`, `output`, `user`, `header`, `cacert`, `cert`, `key`,
  `netrc*`, `insecure`, `verbose*`, `repeat`, `retry*` and `delay`. A capture named `base_url` is refused too, and so is a line that
  starts with `--`.
- The path after `{{base_url}}` follows the scope's path rule: no `.` or `..` segment, no `%2e`, `%2f`, `%5c` or `%25`, no `;`.
- A refused file ends the command with exit 4 before anything runs.

## Every flag `api_cmd.py` passes

| Flag | Meaning | Source |
|---|---|---|
| `--test`, `--jobs 1` | test mode, one file at a time | `packages/hurl/src/cli/options/commands.rs` |
| `--variable base_url=URL` | the target origin | same |
| `-x, --proxy URL` | only for a host outside the sandbox: `http://qa-<run>-egress:3128`. "Use the specified proxy" (it also reads `http_proxy`, `https_proxy` and `all_proxy`, which the container does not have); `proxy` in a file's `[Options]` stays refused by the gate | `docs/manual/hurl.md` (`#proxy`); `packages/hurl/src/cli/options/commands.rs` `proxy()`, read at the tag `8.1.0` |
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

Every assert with `"success": false` is a candidate: oracle `hurl-assert`, signature `<file>:<line>` (the assert's own
line), severity medium, route from the entry's last request. `<file>` is the project path that the run's `invocation.json` records
for the input (`paths`, parallel to `spec`), so two flow files of the same name in different folders (`flows/a/orders.hurl`,
`flows/b/orders.hurl`) have different candidate ids; a folder written before `paths` existed falls back to the file name. A runtime error with no assert (a refused connection) is not an
assert and gives no candidate; read the run log for it. The candidate records `source`, the checked input of the run.

## Replays

`api_results.py replay` writes `runs/<run>/api/replay/<id>.hurl`. For `http-5xx`, `ignored-auth` and `bola` it holds one request,
`HTTP *` and an `[Asserts]` section (`status < 500`; `status >= 400` without credentials; `status >= 400` with
`Authorization: Bearer {{token}}`), and nothing else: the host is `{{base_url}}`, only the path and query of the original request
are kept (square brackets such as `ids[]=1` included), no body is kept, and the credential is `{{token}}`. A `bola` replay prints
`"target"` when the run's `invocation.json` recorded one: run the file with `hurl --target` of that origin and it takes the same route again.
A `bola` replay prints
`"roles"`: only the candidate's `actor`, the role that was served another role's object. Run the file with that `--role` and never
as the object's owner, who is always served and would always "reproduce". A POST, PUT or PATCH candidate with a Schemathesis invocation and a seed is not replayed as a Hurl file (no body is kept): it gets
the seeded `schemathesis` command instead. For `hurl-assert` the replay is the checked input itself, so captures that earlier entries made still happen.

## Fixture

`tests/fixtures/hurl/report.json` has the single-line layout that `write_report` serializes, trimmed: one file, two entries, one
failed assert at line 7 of `orders.hurl`. Sources: `json/result.rs` and `report/json/mod.rs` at the tag.
