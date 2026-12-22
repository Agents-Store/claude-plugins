# Hurl

Hurl 8.1.0 (tag `8.1.0` of `Orange-OpenSource/hurl`, pinned in `tools.lock.json`) runs from its container image, entrypoint
`/usr/bin/hurl`, behind the guard. Source paths below are relative to the repository root at that tag.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/api_cmd.py" --root "$ROOT" hurl --run "$RUN" --target "$BASE" --file flows/orders.hurl --file flows/refunds.hurl --role alice
```

The guard class follows the methods in the files: `observe` for GET, HEAD and OPTIONS only, otherwise `mutate` (TRACE too: it is allowed only so that a replay can send the TRACE request that made a Schemathesis check fail; CONNECT and every other method stay refused; a write that you send by hand over a plain client, such as `curl -X PUT` or `http POST`, needs `mutate` too). The target must be
a plain http(s) origin. A port of the run's sandbox joins the run's forwarder network. Any other host must be one the guard allows for the
files' class (a host that is in the scope, or a third-party origin of the scope for `observe` reads only: the guard allows nothing else on it): the run starts its egress proxy for that `host:port`,
the container joins `qa-<run>_egress_in` and Hurl gets `--proxy http://qa-<run>-egress:3128`. Hurl never gets the `bridge` network, and a
loopback address that is not a sandbox port is refused with exit 4 (it would be this host's own service). A
file must live inside the project (a file elsewhere is refused with exit 2: copy it into the project first, for example under `.deep-qa/`): it is checked and copied to `runs/<run>/api/hurl/<n>/in/`, and the copy is what runs.

## The gate every file passes (`api_cmd.check_hurl`)

- A request line is a method from `GET HEAD OPTIONS POST PUT PATCH DELETE TRACE` and `{{base_url}}` followed by `/`, `?` or the end.
  No absolute URL, scheme-relative URL, other variable, `{{base_url}}.evil` or user-info host.
- A response line is `HTTP`, an optional version (`HTTP/1.0`, `HTTP/1.1`, `HTTP/2`, `HTTP/3`), blanks and a status or `*`. Hurl 8.1.0
  itself refuses `HTTP evil`, `HTTP <url>`, `HTTP GET <url>`, `HTTP 20x`, a bare `HTTP`, `HTTP/2` without a status and `HTTP/2.0 200`
  (parse error, exit 2), and so does the gate.
- A request header value is a `{{name}}` reference (`Authorization: Bearer {{token}}`), never a literal credential.
  `[BasicAuth]` and `[Cookies]` lines are a literal name, a colon and a reference. Hurl 8.1.0 accepts a literal there and sends it
  (`[BasicAuth]` as an `Authorization: Basic` header, though its error message does not list the section), so the refusal is the gate's
  own rule: the checked file is copied into the run folder, and a credential belongs in the secrets file.
- A section header is `[Name]`, optional blanks and an optional `# comment`, as Hurl reads it: leading blanks are spaces or tabs, no
  blank inside the brackets, names are case-sensitive. The name must be one Hurl accepts at that place: `Query`, `Form`, `Multipart`,
  `Cookies`, `Options`, `BasicAuth` after a request line (before its body), `Captures`, `Asserts` after a response line; any other
  name, a lower-case name and a header before the first request are refused.
- A JSON array body is accepted: after a request line, its headers and its sections, or after a response line and its sections, a
  line that starts with `[` and is no clean header is body text (`[{"id": 1}]`, a multi-line array, an array with nested `[1, 2]` and
  `[3]` lines). Hurl tries a section only where a body starts, so `[3]`, `[true]` and `[null]` as the first line of a body are a
  parse error in Hurl and are refused here; write `[3, 4]` or split the array over lines. A line that opens like a header (`[Options`,
  `[ Options ]`, `[Options]x`, `[Options]]`) is refused wherever it stands, and a line that starts with `[` before the first request
  is refused, so no header can hide the lines under it. A request line is read wherever it stands, body or not: Hurl starts a new
  entry at one, so a body cannot carry a second request to another host.
- The gate decides what the plugin lets through, not what Hurl runs: Hurl parses a whole file before it sends the first request, and a
  file the gate accepts can still be a parse error there (a section twice, an object body followed by a section, two lines in
  `[BasicAuth]`, `[1]x`), which ends with Hurl's exit 2 and no traffic. A line in a multi-line string (backticks) or XML body that
  looks like a request line, a header or an option is read as one and may be refused.
- File bodies are refused everywhere: a line that starts with `file,` (a request or response body, in `[Options]`, `[Cookies]` or any
  other place) and, in `[Multipart]`, `[Form]`, `[Asserts]` and `[Captures]`, any `file,<path>;` value whatever the key spelling (a key may hold an
  escaped colon, `a\:b: file,/x;`, so the match is on the value, not on a key shape), a predicate value such as `body == file,/x;`
  included. Hurl 8.1.0 reads the named file and sends it, the run
  gives it no `--file-root`, and a file mounted into the container (the private role-token file) must never reach a target, so upload
  tests through the Hurl wrapper are not supported in this version; send an upload from your own test code. A field called `file`, `profile,x` and a quoted string such as `"file,x"` or a JSON string containing `file,` are no file
  values and pass.
- **Free text is refused too.** The gate matches the text, not Hurl's grammar, so this is an over-refusal on purpose: free text that holds
  `file,` (`see file, then`) in a `[Multipart]` or `[Form]` value, in an `[Asserts]` predicate or in a `[Captures]` query is refused
  with exit 4, like a real file value. Only a quote, a backtick or a word character directly before `file` exempts a value; reword the
  text or quote it.
- A body that follows a section's entries is body text, not an option: after `[Options]`, `[Cookies]` or `[BasicAuth]` (with or without a
  blank line) a line that starts with `{` (not `{{`), `<`, a backtick, `base64,` or `hex,` ends the entries. Hurl 8.1.0 parses
  `[Options]` + `compressed: true` + `{"a": 1}` as the option and a JSON body; `{{name}}: value` stays a cookie entry there and is
  checked as one. A body that starts with a JSON string, a bare number, `true` or `null` after a section is refused (the gate does not know it as a
  body start; a quoted cookie name is a parse error in Hurl anyway).
- How these rules were checked: Hurl 8.1.0 has no dry-run option, so each case ran in the pinned image on a container with no network
  (`hurl --test --variable base_url=...`, and `hurlfmt --out json` for the parsed structure). Exit 2 is a parse error; exit 3 with
  "Could not resolve host" is a clean parse that found no route, so nothing was sent. Re-check a rule the same way after a Hurl bump.
- `[Options]` is an allow-list of the keys Hurl 8.1.0 accepts that cannot send traffic elsewhere or write a file (the match on the
  option name in `packages/hurl_core/src/parser/option.rs` at the tag lists 48 keys): `compressed`, `connect-timeout`,
  `fail-with-body`, `http1.0`, `http1.1`, `http2`, `http2-prior-knowledge`, `http3`, `ipv4`, `ipv6`, `limit-rate`, `max-redirs`,
  `max-time`, `no-header`, `no-jsonpath-coercion`, `skip`, `tls-max`, `tls-min`. The other 30 are refused, among them `location`,
  `location-trusted`, `proxy`, `connect-to`, `resolve`, `unix-socket`, `variable`, `output`, `user`, `header`, `cacert`, `cert`, `key`,
  `netrc*`, `insecure`, `verbose*`, `repeat`, `retry*` and `delay`. A capture named `base_url` is refused too, and so is a line that
  starts with `--`.
- The path after `{{base_url}}` follows the scope's path rule: no `.` or `..` segment, no `%2e`, `%2f`, `%5c` or `%25`, no `;`.
- A refused file ends the command with exit 4 before anything runs.

## Writing a flow

- **The gate reads lines; it does not parse Hurl.** A file that passes the gate can still be a parse error for Hurl itself (exit 2 when it runs, nothing sent). Check a new file by hand before its first run: sections in the order above, one request line
  per request, a response line after every request that has asserts or captures.
- **A failed assert ends the file.** Hurl stops at the first failure: no later request is sent, and no cleanup request (the `DELETE` at the end of a flow that created an object) runs, so an object that the flow made stays in the sandbox.
- **A flow gets two variables: `base_url` and `token`.** There is no `--var` option, and the gate refuses any other variable in a request line; a value a later request needs comes from `[Captures]`.
- **A wrong credential is tested with a captured, non-secret value.** A header value must be a `{{name}}` reference, so a literal bad token is refused. Capture something the app returned that is no secret (an id, a name) and send it as the credential:
  `[Captures]` `wrong: jsonpath "$.id"`, then `Authorization: Bearer {{wrong}}`. The real token, the one of another role included, is never typed into a file.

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
