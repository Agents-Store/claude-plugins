# The app model and the flows

The app model is one graph of what the application under test offers: pages, forms and API operations. It lives in
`.deep-qa/app-model.json` (schema `deep-qa/app-model@1`). The web and API skills pick what to test from it, and
the explorer fills it in. The flows of one run live in `.deep-qa/runs/<run id>/flows.json` (schema
`deep-qa/flows@1`) and name nodes of the model.

## Nodes and edges

A node is keyed by its id and holds `kind`, `surface`, `path`, `source`, `roles`, `risk`, `seen` and `where`; an
operation also holds `method`, a form its `form` name.

| Field | Values |
|---|---|
| `kind` | `page`, `form`, `operation` |
| `surface` | one of the plugin's surfaces: `web` for pages and forms, `api` for operations |
| `source` | `static` (read from the source), `dynamic` (seen in traffic or while exploring), `both` |
| `roles` | the roles seen using the node, sorted |
| `risk` | any of `auth`, `payment`, `data`, `admin`, sorted |
| `seen` | the latest dynamic sighting, UTC, or null |
| `where` | the first place it was found (`file:line`), masked and cut to 300 characters, or null |

An edge is `{from, to, kind}` with kind `links`, `submits`, `calls`, `reads`, `writes` or `requires-role`. `from`
is always a node. `to` is a node for `links`, `submits` and `calls`, and a plain name (an entity, a role) for the
other three.

## Id grammar

| Node | Id | Example |
|---|---|---|
| page | `<surface>:<path>` | `web:/checkout` |
| form | `<surface>:<path>#<form>` | `web:/checkout#payment` |
| operation | `<surface>:<METHOD>:<path>` | `api:GET:/orders/{id}` |

A path is normalised so that one route has one id: `:id`, `[id]` and `<id>` become `{id}`, a catch-all becomes
`{name*}`, a segment made only of digits, or a UUID, becomes `{id}`, and the query, a matrix parameter and a trailing
slash go. A segment that only starts with letters and ends with digits, such as `/p0`, stays as it is. Operations from
a framework that does not name the method have the method `ANY`.

Risk comes from the path, by keyword and case-insensitively: `login`, `auth`, `token`, `password`, `session`, `signup`,
`register`, `otp`, `2fa` give `auth`; `pay`, `checkout`, `order`, `invoice`, `billing`, `cart`, `subscription`,
`refund` give `payment`; `admin`, `manage`, `staff`, `internal` give `admin`; a POST, PUT, PATCH or DELETE gives
`data`. When two sightings meet, their roles and risks are united, the later `seen` wins, and the first `where` stays.

## Importers

Every importer reads at most 16 MiB of strict UTF-8 JSON, nested at most 64 levels, with at most 20000 entries
(exit 5 otherwise). An entry that lacks what it needs is skipped and counted. Each prints
`{"added": n, "updated": n, "skipped": n}`.

| Command | Reads | Tool |
|---|---|---|
| `import-noir FILE` | the JSON of `noir scan -f json` | Noir, in its pinned image |
| `import-openapi FILE` | an OpenAPI 3 document: `paths` times the eight methods | JSON directly; `.yml` and `.yaml` through the `yq` image |
| `import-pages DIR` | `app/` and `src/app/` (page and route files, route groups and slots dropped, intercepting and private folders skipped), `pages/` and `src/pages/` (`pages/api` is operations with method `ANY`; `_app`, `_document`, `_error`, `404`, `500` are skipped) | none, plain files; symlinks are not followed |
| `import-astgrep FILE [--src DIR]` | `ast-grep --json=stream` output of this plugin's two rules | ast-grep, in the `debian-slim` image |
| `import-har FILE --run RUN` | a HAR 1.2 file; only entries whose URL a target of `scope.yml` covers; HTML documents are pages, other requests operations, static assets are skipped | none |
| `add --node JSON` | one node, or `add --edge JSON` for one edge | none |

`import-har` turns an HTML document GET (response type `text/html`) into a `web` page node, so that a page seen in
traffic merges with the same page found in the source; every other entry (any other method or response type) becomes an
`api` operation node. Both are source `dynamic`, with `seen` set to the entry's start time.

`import-har` needs a valid `scope.yml`: without one it imports nothing and exits 4. A third-party call is never
imported, and the match is the guard's own target matching, not a comparison of origins.

The ast-grep rules sit in `assets/ast-grep/` and are strict YAML. `payload-collection` finds a collection config with a
`slug` next to `fields`; the importer turns each slug into Payload's REST routes: GET and POST on `/api/<slug>`, and
GET, PATCH and DELETE on `/api/<slug>/{id}`. `directus-endpoint` finds `router.<method>(<path>, ...)` inside
`defineEndpoint(...)`; the mount point is the extension's own `id` when the file declares one, else its folder name,
and `where` records the file so a wrong guess is visible.

## Extracting from the source

`extract` runs the three static steps on one source folder, in order, and writes a summary to
`runs/<run id>/extract.json`:

1. Noir: `noir scan /src -f json -o /out/noir.json` in its image, with `--network none`, the source mounted read-only
   and a private temporary folder for the output. Never a probe, export or AI flag.
2. The bundled ast-grep rules: the pinned platform binary mounted read-only into the `debian-slim` image, one run per
   rule, no network, source read-only.
3. `import-pages` on the folder.

Nothing is written into the source tree. A tool that is not installed skips its step with a line on stderr that names
it, and the command still exits 0; a tool that ran and failed makes the command exit 5 after the other steps ran.
Install a tool with `provision.py install --tool noir` only after the human agreed.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . extract --src ./src --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . import-openapi ./openapi.yaml
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . import-har ./network.har --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . show --json
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . validate
python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" --root . coverage --run "$RUN"
```

## Flows

A flow is `{id, surface, role, risk, class, title, steps: [{node, action, data}], status, result, spec}`. The id
follows the flow-id pattern of the guard, `class` is one of the guard's action classes, `risk` holds any of the four
risks, and `status` is `planned`, `running`, `passed`, `failed`, `blocked` or `skipped`.

`flows.py add` refuses (exit 2) a flow whose id is taken, whose step names a node that is not in the model, or whose
`data` holds a credential value. A `${VAR}` reference passes, a literal next to it does not. `list` orders by the
highest risk first (`auth`, `payment`, `data`, `admin`), a flow without risk last, then by id.

A flow, like a node, is passed as a file (`--file`; `app_model.py add` takes `--node-file` and `--edge-file`): write the JSON with a
file tool, so no text of a page is ever part of a command line. The file holds:

```json
{"id": "checkout-guest", "surface": "web", "role": "guest", "risk": ["payment"], "class": "mutate", "title": "Guest pays", "steps": [{"node": "web:/checkout", "action": "open", "data": null}]}
```

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/flows.py" --root . add --run "$RUN" --file "$FLOW_FILE"
python3 "${CLAUDE_SKILL_DIR}/scripts/flows.py" --root . list --run "$RUN" --status planned --json
python3 "${CLAUDE_SKILL_DIR}/scripts/flows.py" --root . set --run "$RUN" --flow checkout-guest --status passed --result "paid" --spec specs/checkout-guest.spec.ts
python3 "${CLAUDE_SKILL_DIR}/scripts/flows.py" --root . show --run "$RUN" --flow checkout-guest
```

`coverage --run` lists the nodes that no flow step refers to, highest risk first: the explorer's to-do list.

## The order the explorer fills the model in

1. `extract` on the source folder, when there is one: the static skeleton, cheap and read-only.
2. `import-openapi` for every specification the project ships.
3. Exploration of the running application: each page, form and call it sees goes in with `add --node` (source
   `dynamic`, the role it was seen as), links and submissions with `add --edge`. A browser capture goes in with
   `import-har`.
4. `coverage --run` after the flows are planned; the uncovered nodes with a risk come first.

Every write holds a lock and replaces the file atomically, so agents can fill the model in parallel.
