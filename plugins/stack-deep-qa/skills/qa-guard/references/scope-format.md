# scope.yml

The human writes `.deep-qa/scope.yml`. The guard reads it on every decision and never writes it.
An agent may propose a draft with `scope draft`, which writes `.deep-qa/scope.draft.yml` (or a new
`.yml` file inside `.deep-qa/` given by `--out`); the human reviews it and saves it as `scope.yml`. Until that file exists, every decision is `scope-missing`.

The file is a strict subset of YAML: block mappings and lists, flow lists such as `[observe, mutate]`
and one-line flow mappings such as `{rps: 1, burst: 2}`, plain or quoted scalars, comments. Tabs,
anchors, block scalars, duplicate keys and other YAML features are refused. `yes`, `no`, `on` and
`off` are plain strings, not booleans. A structural mistake fails the whole scope and names the line.
A mistake inside one target drops that target and is reported by `scope validate`; because a dropped
target changes what the file means, the guard treats such a scope as invalid until it is fixed.

## Example

```yaml
version: 1
project: acme-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: local
    kind: host
    match: localhost
    env: local
    classes: [observe, mutate, active-scan, exploit]
  - id: staging
    kind: url
    match: https://staging.example.test/api
    env: staging
    classes: [observe, mutate, active-scan]
    ownership: {method: well-known, token: deep-qa-example-token}
  - id: prod
    kind: host
    match: shop.example.test
    env: production
    classes: [observe, mutate]
    rate: {rps: 1, burst: 2}
  - id: lab
    kind: cidr
    match: 192.0.2.0/24
    env: staging
    classes: [observe]
  - id: app
    kind: app
    match: com.example.shop
    env: local
    classes: [observe, mutate, active-scan]
    platform: android
    backends: [https://shop.example.test]
third_party:
  - https://cdn.example.test
roles:
  - name: admin
    username: ${DEEP_QA_ADMIN_USER}
    secret: ${DEEP_QA_ADMIN_PASSWORD}
```

## Keys

| Key | Meaning |
|---|---|
| `version` | must be `1` |
| `project` | free text label |
| `capability_level` | `L0` (default), `L1` or `L2`; only `L2` allows `exploit` |
| `lease_budget_eur` | non-negative number, the spend limit for rented machines |
| `targets` | non-empty list; every `id` is unique |
| `third_party` | origins (scheme, host, optional port) that may be observed but never touched |
| `roles` | test accounts; every value except `name` is a `${VAR}` reference |

Credentials are never literal values: a role value that is not `${NAME}` makes the scope invalid.
`scope show` prints the references, never the values they resolve to.

A target has these keys, and no others:

| Key | Meaning |
|---|---|
| `id` | lower-case letters, digits and `-`, at most 63 characters, starting with a letter or digit |
| `kind` | `url`, `host`, `cidr`, `app`, `bot`, `mcp` or `cli` |
| `match` | what the target covers; may contain `${VAR}`, resolved from the environment (an unset variable drops the target) |
| `env` | `local`, `staging` or `production`; `local` is read from the address: a loopback, private (RFC 1918, link-local, unique-local) or reserved-name (`.test`, `.example`, `.invalid`, `.localhost`, `.local`, `.internal`, `.home.arpa`) match, or a prefix kind, otherwise the target is dropped and the scope is invalid; the cloud metadata addresses `169.254.169.254` and `fd00:ec2::254`, and a CIDR that contains one, are never local |
| `classes` | non-empty list of the classes the target allows |
| `rate` | optional `{rps, burst}`: tokens per second and bucket size; default `2` and `5` |
| `ownership` | optional `{method, token}`; method `well-known` or `dns`, token at least 8 characters |
| `platform` | `app` targets only, optional: `android` or `ios` |
| `backends` | `app` targets only, optional: the origins the app talks to (`scheme://host[:port]`, nothing else, kept without a trailing slash; `${VAR}` allowed). Each must be covered by a `host` target of the scope (any scheme and port of that host) or share the scheme, host and port of a `url` target, else the app target is dropped and the scope is invalid |

## Kinds and matching

The guard judges the host a client would really reach. A target string is normalised first: host
in lower case, a trailing dot dropped, IDNA converted, IPv4-mapped IPv6 unwrapped. It is refused
(`target-unparseable`) when it holds a backslash, whitespace or a control character, a path with
dot segments, encoded separators, a `;` or an encoded percent sign (`%25`), or a numeric host that is not a plain IP address. Userinfo
(`https://good.example.test@evil.example.test`) is ignored when choosing the host.

- `url`: scheme, host and effective port must equal the match; the path must equal the match path or
  continue it at a `/` boundary (`/api` covers `/api/orders`, not `/apix`). No query, fragment or
  credentials in the match.
- `host`: the exact host name, any scheme and port; `*.example.test` covers subdomains only, never
  the bare domain and never an IP address.
- `cidr`: IP literals inside the range (IPv4 or IPv6).
- `app`, `bot`, `mcp`, `cli`: written as `app:com.example.shop`, `bot:@shopbot`, `mcp:name`,
  `cli:name` in a target argument; a bot name starts with `@` and compares without case. For an `app` the
  match is the package or bundle id; the device host is never in the scope file. `platform` and `backends`
  are refused on any other kind. An Android draft also writes `device-loopback` (`host` `127.0.0.1`, classes
  `observe` and `mutate`): the host loopback a capture proxy listens on (`mitmdump --listen-host`), judged like any
  IP literal on a command line; it is not an emulator address and no `10.0.2.2` target is written.

When several targets match, the strictest verdict wins (deny over ask over allow).

## Decision rules, in order

1. A class that is not one of the five: deny `unknown-class`.
2. No scope file: deny `scope-missing`; an invalid scope: deny `scope-invalid`.
3. A target string that cannot be parsed: deny `target-unparseable`.
4. No target matches: on a `third_party` origin, `observe` is allowed (`third-party-observe`) and any
   other class is denied (`third-party-observe-only`); anywhere else deny `out-of-scope`.
5. For each matching target:
   1. the class is not in its `classes`: deny `class-not-allowed`
   2. `load` on production: deny `load-on-production`
   3. `active-scan` or `exploit` on a production target that is not a `url` and not a `host` without
      `*`: deny `production-needs-named-host`
   4. `active-scan` or `exploit` on a non-local target without a valid ownership proof: deny
      `ownership-unproven`
   5. `exploit` while `capability_level` is not `L2`: deny `capability-level`
   6. `mutate`, `active-scan` or `exploit` on production, and every `load`: ask `approval-required`
      unless a valid approval covers this run, target, class and flow
   7. otherwise allow `allowed`

`run` adds checks before and after the decision: `shell-wrapper`, `driver-code`, `class-too-low`,
`argv-out-of-scope` and `rate-limited`. All reason codes are listed in `guard-contract.md`.

## Drafting and checking

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/qa_guard.py" scope draft --surfaces "$SURFACES"
python3 "${CLAUDE_SKILL_DIR}/scripts/qa_guard.py" scope validate
python3 "${CLAUDE_SKILL_DIR}/scripts/qa_guard.py" --root "$PROJECT" scope show
```

A draft lists local targets only, at level `L0`, never `exploit` and never `production`. The human
adds staging and production targets, ownership tokens and role references.
