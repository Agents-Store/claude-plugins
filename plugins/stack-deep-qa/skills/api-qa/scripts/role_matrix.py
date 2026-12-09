"""The role matrix: which role may do which operation to whose object, and who actually owns what.

`build` reads an OpenAPI document (JSON, or YAML through the plugin's one hardened yq reader) and the roles of `scope.yml`, and
writes `runs/<run>/api/matrix/matrix.json`, schema `deep-qa/role-matrix@1`. `own` records that a role owns one object, by the
operation that addresses it and the object's id. `show` prints what the file holds. Nothing here sends a request: Task 10's
`run` turns the cells into Hurl files and compares what each actor gets with `expect`.

The schema (every key is required, no other key is allowed; `validate` refuses anything else with exit 5):

    {"schema": "deep-qa/role-matrix@1",
     "operations": [{"id": "GET /orders/{id}", "method": "GET", "path": "/orders/{id}", "params": ["id"], "secured": true}],
     "roles": ["alice", "bob", "anonymous"],
     "owners": [{"object": "/orders/{}", "id": "1001", "role": "alice"}],
     "cells": [{"id": "M-0a1b2c3d", "operation": "GET /orders/{id}", "actor": "bob", "object": "/orders/{}",
                "owner": "alice", "expect": "deny"}]}

- An **operation** is a row when its path holds at least one `{param}` (a collection route has no object and is left out). Its `id`
  is `METHOD /path/{param}`, the string `own --operation` takes. `secured` comes from the operation's own `security` when it has
  one (an empty list, or a list with an empty requirement `{}`, means the operation is public), else from the document's.
- An **object** is named by the path up to and including the segment that holds the parameter, with the parameter written `{}`:
  `/orders/{id}` and `/orders/{id}/invoice` address the same object `/orders/{}`. Owners are unique per object and role: recording
  the same role and object again replaces the id. Only an operation with exactly one path parameter has cells, since one id fills
  one parameter; an operation with several is kept as a row and never has a cell.
- **roles** are the roles of `scope.yml`, in its order, then `anonymous` (never a role of the scope). Role secrets are not read here.
- A **cell** is one actor (a role or `anonymous`) against one operation on one owned object. `expect` is `allow` when the actor owns
  the object or the operation is not secured, else `deny`. The cell id is `M-` and 8 hex digits of the sha256 of
  `operation|actor|object|owner`, so a cell keeps its id when the owner's object id changes (a collision takes the next counter).
  `cells` is always derived from the other three keys, and `validate` refuses a file whose cells differ from that derivation.

Every bound is a constant below. An owner id is object data, not a secret, but it must be a plain path segment (letters, digits and
`._~@:+=,-`, no `..`, at most `MAX_ID_LEN` characters), must not hold the value of a role or target secret, and must not look like a
credential to `masking.mask_text`. Every text the commands print goes through `secrets_scrub`.

Exit codes: 0 ok, 2 usage (no run, no matrix yet, an operation or role that does not exist, a refused id or a file outside the
project), 4 the yq reader is not installed or the matrix is locked, 5 a document or matrix that cannot be read or breaks its bounds.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import loads_bounded, write_json_atomic  # noqa: E402
import app_model  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
import locking  # noqa: E402
import provision  # noqa: E402
import secrets_scrub  # noqa: E402

SCHEMA = "deep-qa/role-matrix@1"
ANONYMOUS = "anonymous"
EXPECTATIONS = ("allow", "deny")
MAX_OPERATIONS = 2000
MAX_PARAMS = 8
MAX_PATH_LEN = 300
MAX_ROLES = 32
MAX_OWNERS = 500
MAX_CELLS = 40000
MAX_ID_LEN = 128
MAX_MATRIX_BYTES = 32 * 1024 * 1024
MATRIX_PARTS = ("api", "matrix")
MATRIX_NAME = "matrix.json"
LOCK_TIMEOUT_S = 10.0

_ROLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", re.ASCII)
_PATH_RE = re.compile(r"/[A-Za-z0-9._~!$&'()*+,=:@/{}-]{0,%d}" % (MAX_PATH_LEN - 1), re.ASCII)
_PARAM_RE = re.compile(r"\{([A-Za-z0-9_.-]{1,64})\}", re.ASCII)
_ID_RE = re.compile(r"[A-Za-z0-9._~@:+=,-]{1,%d}" % MAX_ID_LEN, re.ASCII)
_OPERATION_RE = re.compile(r"([A-Za-z]+) (/\S*)", re.ASCII)
_CELL_RE = re.compile(r"M-[0-9a-f]{8}", re.ASCII)
_OPERATION_KEYS = frozenset(("id", "method", "path", "params", "secured"))
_OWNER_KEYS = frozenset(("object", "id", "role"))
_CELL_KEYS = frozenset(("id", "operation", "actor", "object", "owner", "expect"))
_TOP_KEYS = frozenset(("schema", "operations", "roles", "owners", "cells"))


# ---------------------------------------------------------------- operations

def path_params(path: str) -> Optional[List[str]]:
    """The parameter names of a path template, in order; None when the path is not one this module can use: a character outside
    the allowed set, a `.` or `..` segment, an unbalanced or empty brace, a repeated name, or more than `MAX_PARAMS` names."""
    if not isinstance(path, str) or _PATH_RE.fullmatch(path) is None:
        return None
    if any(segment in (".", "..") for segment in path.split("/")):
        return None
    names = _PARAM_RE.findall(path)
    rest = _PARAM_RE.sub("", path)
    if "{" in rest or "}" in rest or len(set(names)) != len(names) or len(names) > MAX_PARAMS:
        return None
    return names


def object_key(path: str) -> str:
    """The object a path addresses: the path up to and including its last segment that holds a parameter, parameters written `{}`."""
    segments = path.split("/")
    last = max((i for i, segment in enumerate(segments) if "{" in segment), default=len(segments) - 1)
    return _PARAM_RE.sub("{}", "/".join(segments[:last + 1]))


def operation_id(method: str, path: str) -> str:
    return "%s %s" % (method, path)


def _requirements(value: object, where: str) -> Optional[bool]:
    """Whether a `security` value demands a credential: True, or False for an empty list or a list with an empty requirement
    (anonymous access is allowed then); None when the key is absent. Stop 5 for a value that is not a list of objects."""
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise Stop(5, "%s: security is a list of requirement objects" % where)
    return bool(value) and all(len(item) > 0 for item in value)


def operations_of(document: object) -> Tuple[List[dict], Dict[str, int]]:
    """`(rows, counts)` for an OpenAPI document: one row per operation whose path holds a parameter, sorted by id, and
    `{"collections": routes without a parameter, "invalid": entries that could not be read, "multi_parameter": rows with more than
    one parameter}`. Stop 5 when the document has no paths object or has more than `MAX_OPERATIONS` rows."""
    paths_object = document.get("paths") if isinstance(document, dict) else None
    if not isinstance(paths_object, dict):
        raise Stop(5, "the OpenAPI document has no paths object")
    default = _requirements(document.get("security"), "the document")
    rows: Dict[str, dict] = {}
    counts = {"collections": 0, "invalid": 0, "multi_parameter": 0}
    for path, item in paths_object.items():
        params = path_params(path)
        if params is None or not isinstance(item, dict):
            counts["invalid"] += 1
            continue
        for method in app_model.HTTP_METHODS:
            operation = item.get(method.lower())
            if operation is None:
                continue
            if not isinstance(operation, dict):
                counts["invalid"] += 1
                continue
            if not params:
                counts["collections"] += 1
                continue
            own = _requirements(operation.get("security"), operation_id(method, path))
            secured = default if own is None else own
            rows[operation_id(method, path)] = {"id": operation_id(method, path), "method": method, "path": path,
                                                "params": params, "secured": bool(secured)}
            if len(rows) > MAX_OPERATIONS:
                raise Stop(5, "the OpenAPI document has more than %d operations with an object parameter" % MAX_OPERATIONS)
            if len(params) > 1:
                counts["multi_parameter"] += 1
    return [rows[key] for key in sorted(rows)], counts


# ---------------------------------------------------------------- roles and owners

def scope_roles(scope: object) -> List[str]:
    """The role names of the scope, in its order, then `anonymous`. ValueError (exit 2) for a name that is not plain, a repeated
    name, `anonymous` itself or more than `MAX_ROLES` roles. No secret is read."""
    names: List[str] = []
    for role in getattr(scope, "roles", ()):
        name = role.get("name") if isinstance(role, Mapping) else None
        if not isinstance(name, str) or _ROLE_RE.fullmatch(name) is None:
            raise ValueError("scope.yml: a role name holds letters, digits, '.', '_' and '-' only")
        if name.lower() == ANONYMOUS:
            raise ValueError("scope.yml: the role name %s is reserved for the unauthenticated actor" % ANONYMOUS)
        if name in names:
            raise ValueError("scope.yml: the role %s is listed twice" % name)
        names.append(name)
    if len(names) + 1 > MAX_ROLES:
        raise ValueError("scope.yml has more than %d roles" % (MAX_ROLES - 1))
    return names + [ANONYMOUS]


def check_owner_id(value: str, root: Optional[Path] = None) -> str:
    """`value` when it may be recorded as the id of an owned object; ValueError (exit 2) otherwise. It is a plain path segment, not
    `.` or `..` and without `..`, at most `MAX_ID_LEN` characters, holds no secret value of the project and does not look like a
    credential. The message never repeats the value."""
    if not isinstance(value, str) or _ID_RE.fullmatch(value) is None or ".." in value or value == ".":
        raise ValueError("an owner id is 1 to %d characters of letters, digits and ._~@:+=,- (no '/', '..', '%%', white space, "
                         "control or other character): it becomes one path segment of a request" % MAX_ID_LEN)
    if secrets_scrub.holds_value(value, root) or secrets_scrub.scrub(value, root) != value:
        raise ValueError("that id holds a secret value or looks like a credential: record the id of an object, never a token")
    return value


# ---------------------------------------------------------------- cells

def derive_cells(operations: Sequence[Mapping[str, Any]], roles: Sequence[str], owners: Sequence[Mapping[str, Any]]) -> List[dict]:
    """Every actor of `roles` against every operation with one parameter on every owned object of that operation, sorted by
    operation, object, owner, actor."""
    cells: List[dict] = []
    taken = set()
    for operation in sorted(operations, key=lambda row: row["id"]):
        if len(operation["params"]) != 1:
            continue
        key = object_key(operation["path"])
        for owner in sorted((o for o in owners if o["object"] == key), key=lambda o: o["role"]):
            for actor in roles:
                expect = "allow" if (not operation["secured"] or actor == owner["role"]) else "deny"
                base = "%s|%s|%s|%s" % (operation["id"], actor, key, owner["role"])
                counter = 0
                while True:
                    digest = hashlib.sha256((base if counter == 0 else "%s|%d" % (base, counter)).encode("utf-8")).hexdigest()
                    cell_id = "M-" + digest[:8]
                    if cell_id not in taken:
                        break
                    counter += 1
                taken.add(cell_id)
                cells.append({"id": cell_id, "operation": operation["id"], "actor": actor, "object": key,
                              "owner": owner["role"], "expect": expect})
                if len(cells) > MAX_CELLS:
                    raise Stop(2, "the matrix would hold more than %d cells: record fewer owners or narrow the spec" % MAX_CELLS)
    return cells


def assemble(operations: Sequence[dict], roles: Sequence[str], owners: Sequence[dict]) -> Dict[str, Any]:
    return {"schema": SCHEMA, "operations": list(operations), "roles": list(roles), "owners": list(owners),
            "cells": derive_cells(operations, roles, owners)}


# ---------------------------------------------------------------- the file

def _bad(reason: str) -> Stop:
    return Stop(5, "the role matrix is not usable (%s): remove it and run build again" % reason)


def validate(data: object) -> Dict[str, Any]:
    """`data` when it is a well-formed `deep-qa/role-matrix@1`; Stop 5 for an unknown version, a missing or extra key, a value of
    the wrong type, a count over a bound, an owner that does not fit the operations or roles, or cells that are not what the
    other keys derive."""
    if not isinstance(data, dict):
        raise _bad("not an object")
    if data.get("schema") != SCHEMA:
        raise Stop(5, "the role matrix has the schema %s, not %s" % (secrets_scrub.scrub(str(data.get("schema"))[:60]), SCHEMA))
    if set(data) != _TOP_KEYS:
        raise _bad("keys differ from the schema")
    operations, roles, owners, cells = data["operations"], data["roles"], data["owners"], data["cells"]
    if not all(isinstance(v, list) for v in (operations, roles, owners, cells)):
        raise _bad("operations, roles, owners and cells are lists")
    if len(operations) > MAX_OPERATIONS or len(owners) > MAX_OWNERS or len(cells) > MAX_CELLS or not 1 <= len(roles) <= MAX_ROLES:
        raise _bad("a list is over its bound")
    if not all(isinstance(r, str) and (r == ANONYMOUS or _ROLE_RE.fullmatch(r)) for r in roles) or roles[-1] != ANONYMOUS \
            or len(set(roles)) != len(roles) or any(r.lower() == ANONYMOUS for r in roles[:-1]):
        raise _bad("roles are the scope's roles, then anonymous once")
    seen_ops = set()
    for row in operations:
        if not isinstance(row, dict) or set(row) != _OPERATION_KEYS or not isinstance(row["secured"], bool) \
                or row["method"] not in app_model.HTTP_METHODS or not isinstance(row["path"], str) \
                or path_params(row["path"]) != row["params"] or not row["params"] \
                or row["id"] != operation_id(row["method"], row["path"]) or row["id"] in seen_ops:
            raise _bad("an operation row is malformed")
        seen_ops.add(row["id"])
    objects = {object_key(row["path"]) for row in operations}
    seen_owners = set()
    for owner in owners:
        if not isinstance(owner, dict) or set(owner) != _OWNER_KEYS or owner["role"] not in roles[:-1] \
                or owner["object"] not in objects or not isinstance(owner["id"], str) \
                or _ID_RE.fullmatch(owner["id"]) is None or ".." in owner["id"] or owner["id"] == "." \
                or (owner["object"], owner["role"]) in seen_owners:
            raise _bad("an owner record is malformed")
        seen_owners.add((owner["object"], owner["role"]))
    for cell in cells:
        if not isinstance(cell, dict) or set(cell) != _CELL_KEYS or not isinstance(cell["id"], str) \
                or _CELL_RE.fullmatch(cell["id"]) is None or cell["expect"] not in EXPECTATIONS:
            raise _bad("a cell is malformed")
    try:
        derived = derive_cells(operations, roles, owners)
    except Stop:
        raise _bad("more cells than the bound")
    if derived != cells:
        raise _bad("the cells are not what the operations, roles and owners derive")
    return data


def matrix_path(run_dir: Path) -> Path:
    return run_dir.joinpath(*MATRIX_PARTS) / MATRIX_NAME


def load(run_dir: Path, required: bool = True) -> Optional[Dict[str, Any]]:
    """The validated matrix of the run. Missing: Stop 2 telling to run `build` first (`required`), else None. A file that is a
    link, not a regular file, larger than `MAX_MATRIX_BYTES`, not strict UTF-8 JSON or not valid: Stop 5."""
    path = matrix_path(run_dir)
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        if required:
            raise Stop(2, "no role matrix yet: run role_matrix.py build --run <run> --spec <openapi file> first")
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MATRIX_BYTES:
        raise Stop(5, "the role matrix is not a regular file of at most %d bytes" % MAX_MATRIX_BYTES)
    try:
        data = loads_bounded(path.read_bytes().decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise Stop(5, "the role matrix is not valid JSON: remove it and run build again")
    return validate(data)


def save(run_dir: Path, matrix: Dict[str, Any]) -> Path:
    """Validate and write the matrix atomically."""
    validate(matrix)
    if secrets_scrub.holds_value(json.dumps(matrix)):
        raise Stop(5, "the matrix would hold the value of a role or target secret (a path or an id): nothing was written")
    path = matrix_path(run_dir)
    os.makedirs(str(path.parent), mode=0o755, exist_ok=True)
    write_json_atomic(path, matrix)
    return path


def read_spec(path: Path, run: str) -> object:
    """The OpenAPI document at `path` as parsed JSON: a `.yaml` or `.yml` file through the hardened yq reader, anything else as
    strict UTF-8 JSON. Stop 4 when yq is not installed, Stop 5 for a document that cannot be read."""
    if path.suffix.lower() in (".yml", ".yaml"):
        try:
            return app_model.yaml_to_json(path, run)
        except app_model.Exit as exc:
            raise Stop(exc.code, exc.message)
        except provision.NotInstalled as exc:
            raise Stop(4, str(exc))
    try:
        return loads_bounded(path.read_bytes().decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise Stop(5, "the spec is not valid JSON or YAML text")


def _say(payload: object) -> None:
    sys.stdout.write(secrets_scrub.scrub(json.dumps(payload, indent=2)) + "\n")


# ---------------------------------------------------------------- commands

def cmd_build(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    roles = scope_roles(cmdkit.need_scope(root))
    spec = cmdkit.file_arg(root, args.spec, "--spec", app_model.MAX_SPEC_BYTES)
    operations, counts = operations_of(read_spec(spec, args.run))
    path = matrix_path(run_dir)
    with locking.locked(path, LOCK_TIMEOUT_S):
        before = load(run_dir, required=False)
        objects = {object_key(row["path"]) for row in operations if len(row["params"]) == 1}
        kept, dropped = [], 0
        for owner in (before or {}).get("owners", []):
            if owner["role"] in roles[:-1] and owner["object"] in objects:
                kept.append(owner)
            else:
                dropped += 1
        save(run_dir, assemble(operations, roles, kept))
        matrix = load(run_dir)
    _say({"matrix": "/".join(MATRIX_PARTS + (MATRIX_NAME,)), "operations": len(matrix["operations"]), "roles": matrix["roles"],
          "owners": len(matrix["owners"]), "cells": len(matrix["cells"]), "dropped_owners": dropped, **{
              "collections_left_out": counts["collections"], "invalid_entries": counts["invalid"],
              "multi_parameter_rows_without_cells": counts["multi_parameter"]}})
    return 0


def _operation_arg(value: str) -> str:
    found = _OPERATION_RE.fullmatch(value.strip()) if isinstance(value, str) else None
    if found is None:
        raise ValueError("--operation is 'METHOD /path/{param}', for example 'GET /orders/{id}'")
    return operation_id(found.group(1).upper(), found.group(2))


def cmd_own(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    roles = scope_roles(cmdkit.need_scope(root))
    wanted = _operation_arg(args.operation)
    object_id = check_owner_id(args.id, root)
    with locking.locked(matrix_path(run_dir), LOCK_TIMEOUT_S):
        matrix = load(run_dir)
        if matrix["roles"] != roles:
            raise Stop(2, "the roles of scope.yml changed since build: run build again")
        if args.role not in roles[:-1]:
            raise Stop(2, "no such role in scope.yml: %s (anonymous owns nothing)" % secrets_scrub.scrub(str(args.role)[:60]))
        row = next((r for r in matrix["operations"] if r["id"] == wanted), None)
        if row is None:
            raise Stop(2, "the matrix has no operation %s: it lists operations whose path holds a parameter, see show" %
                       secrets_scrub.scrub(wanted[:120]))
        if len(row["params"]) != 1:
            raise Stop(2, "%s has %d path parameters: an owner records the id of one" % (secrets_scrub.scrub(wanted[:120]),
                                                                                        len(row["params"])))
        key = object_key(row["path"])
        owners = [o for o in matrix["owners"] if not (o["object"] == key and o["role"] == args.role)]
        owners.append({"object": key, "id": object_id, "role": args.role})
        if len(owners) > MAX_OWNERS:
            raise Stop(2, "the matrix holds at most %d owners" % MAX_OWNERS)
        owners.sort(key=lambda o: (o["object"], o["role"]))
        save(run_dir, assemble(matrix["operations"], roles, owners))
        matrix = load(run_dir)
    _say({"owner": {"object": key, "id": object_id, "role": args.role}, "owners": len(matrix["owners"]),
          "cells": len(matrix["cells"])})
    return 0


def cmd_show(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    matrix = load(cmdkit.need_run(root, args.run))
    expected: Dict[str, int] = {}
    for cell in matrix["cells"]:
        expected[cell["expect"]] = expected.get(cell["expect"], 0) + 1
    shown = {"schema": matrix["schema"], "roles": matrix["roles"], "operations": matrix["operations"],
             "owners": matrix["owners"], "cell_count": len(matrix["cells"]), "expect": expected}
    if args.cells:
        shown["cells"] = matrix["cells"]
    _say(shown)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="role_matrix.py", allow_abbrev=False,
                                     description="The role x operation x foreign-object matrix of an API.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("build", help="operations from an OpenAPI document, roles from scope.yml; keeps the owners that still fit",
                       allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--spec", required=True, metavar="FILE", help="OpenAPI JSON or YAML inside the project")
    p.set_defaults(func=cmd_build)
    p = sub.add_parser("own", help="record that a role owns the object an operation addresses", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--role", required=True, help="a role of scope.yml")
    p.add_argument("--operation", required=True, metavar="'METHOD /path/{param}'", help="an operation row of the matrix")
    p.add_argument("--id", required=True, metavar="VALUE", help="the id of the owned object (one plain path segment)")
    p.set_defaults(func=cmd_own)
    p = sub.add_parser("show", help="print the matrix: roles, operations, owners and counts", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--cells", action="store_true", help="also print every cell")
    p.set_defaults(func=cmd_show)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {locking.LockTimeout: 4})


if __name__ == "__main__":
    sys.exit(main())
