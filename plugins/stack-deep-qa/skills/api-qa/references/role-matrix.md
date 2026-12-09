# Role matrix

The role x operation x foreign-object replay (spec section 8.3) covers what Schemathesis' BOLA check cannot: writes and cases with
several roles. `role_matrix.py` builds the matrix and records who owns what. It sends no request and invents no request body;
a later step runs the cells.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" build --run "$RUN" --spec .deep-qa/openapi.yaml
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" own --run "$RUN" --role alice --operation 'GET /orders/{id}' --id 1001
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" own --run "$RUN" --role bob --operation 'GET /orders/{id}' --id 1002
python3 "${CLAUDE_SKILL_DIR}/scripts/role_matrix.py" --root "$ROOT" show --run "$RUN" --cells
```

## Steps

1. `build` reads the OpenAPI document (JSON, or YAML through the pinned yq reader, so a YAML spec needs the `yq` image) and the
   roles of `scope.yml`. The spec must lie inside the project (exit 2 otherwise). Run it again after the spec or the scope's roles
   change: it keeps the owners that still fit and reports `dropped_owners`.
2. `own` records, once per role and object, which object that role owns: the object the operation addresses and its id. The id comes
   from the sandbox seed or from an object a flow created (read it from the flow's own response, never guess). Recording the same
   role and object again replaces the id. Do this for at least two roles; one role gives no foreign actor.
3. `show` prints the roles, operations, owners and counts; `--cells` adds every cell.

## What is in `runs/<run>/api/matrix/matrix.json`

Schema `deep-qa/role-matrix@1`. Every key below is required and no other key is allowed.

| Key | Content |
|---|---|
| `schema` | `deep-qa/role-matrix@1` |
| `operations` | `{id, method, path, params, secured}` per operation whose path holds a `{param}`; `id` is `METHOD /path/{param}` |
| `roles` | the roles of `scope.yml` in order, then `anonymous` |
| `owners` | `{object, id, role}`: the object (the path up to its parameter, parameters written `{}`, so `/orders/{id}/invoice` is the object `/orders/{}`), its id and the role that owns it |
| `cells` | `{id, operation, actor, object, owner, expect}`: one actor against one operation on one owned object |

- `secured` is the operation's own `security` when it has one, else the document's. An empty list, or a list with an empty
  requirement `{}`, means public. A `security` value that is not a list of objects ends `build` with exit 5.
- `expect` is `allow` when the actor owns the object or the operation is not secured, otherwise `deny`. A public operation
  therefore expects success for everyone, anonymous included: it is never "ignored authentication".
- A cell id is `M-` and 8 hex digits of the sha256 of `operation|actor|object|owner`: it does not change when an owner's id changes.
- Only an operation with exactly one path parameter has cells (one id fills one parameter). An operation with several is a row
  that never has a cell; `build` counts them as `multi_parameter_rows_without_cells`, and `own` refuses them with exit 2.
- Collection routes (no parameter) are left out and counted as `collections_left_out`.

## Refusals and bounds

| Input | Result |
|---|---|
| a spec outside the project, a missing file, an operation not in the matrix, a role not in the scope, `anonymous` as an owner | exit 2 |
| no matrix yet (`own`, `show` before `build`) | exit 2, the message names `build` |
| an owner id with `/`, `..`, `%`, white space, a control character, a character outside letters, digits and `._~@:+=,-`, over 128 characters, or the value of a role or target secret | exit 2 |
| a role named `anonymous`, a repeated role name or more than 31 roles in `scope.yml` | exit 2 |
| a matrix with another version, a missing or extra key, a wrong type, a link, over 32 MiB, or cells that are not what the other keys derive | exit 5 |
| a spec that is not JSON or YAML text, has no `paths`, or has more than 2000 operations with an object parameter | exit 5 |
| a matrix that would hold the value of a role secret, or more than 500 owners or 40000 cells | exit 5 for a secret in the spec, exit 2 for the counts |
| the yq image is not installed | exit 4 |

An owner id is object data, not a secret. It still goes through the project's value scrub, and so does every text the command prints.
Task 10 of the plan builds on this file: it turns the cells into Hurl requests under each role (anonymous cells carry no
credential) and compares the status each actor gets with `expect`.
