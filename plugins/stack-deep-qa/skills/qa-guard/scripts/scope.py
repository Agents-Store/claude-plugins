"""The scope model and the guard's decision: may this action run against this target?

Standard library only. `parse_scope` reads the human-written `.deep-qa/scope.yml` and fails
closed: a structural mistake raises ScopeError; a mistake inside one target drops that target
alone and records the reason in `Scope.errors`. `decide` then judges a target string and an
action class against the scope, and takes the strictest verdict when several targets match.
"""
from __future__ import annotations

import hashlib
import ipaddress
import math
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

import paths
import scope_yaml

CLASSES = ("observe", "mutate", "active-scan", "exploit", "load")
ENVS = ("local", "staging", "production")
KINDS = ("url", "host", "cidr", "app", "bot", "mcp", "cli")
LEVELS = ("L0", "L1", "L2")

_SCHEMES = ("http", "https", "ws", "wss")
_DEFAULT_PORTS = {"http": 80, "ws": 80, "https": 443, "wss": 443}
_PREFIXES = ("app", "bot", "mcp", "cli")
_VAR_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")
_VAR_ONLY_RE = re.compile(r"^\$\{[A-Z_][A-Z0-9_]*\}$")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9_-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9_-]*[a-z0-9])?)*$")
_NUMERIC_LABEL_RE = re.compile(r"^(0x[0-9a-f]*|[0-9]+)$")
_TARGET_KEYS = frozenset(("id", "kind", "match", "env", "classes", "rate", "ownership"))
_TOP_KEYS = frozenset(("version", "project", "capability_level", "lease_budget_eur", "targets",
                       "third_party", "roles"))
_RANK = {"allow": 0, "ask": 1, "deny": 2}


class ScopeError(ValueError):
    """The scope file is structurally invalid; nothing in it can be trusted."""


class TargetError(ValueError):
    """A target string cannot be judged (unparseable or ambiguous)."""


@dataclass(frozen=True)
class Rate:
    rps: float
    burst: int


@dataclass(frozen=True)
class Ownership:
    method: str
    token: str


@dataclass(frozen=True)
class Target:
    id: str
    kind: str
    match: str
    env: str
    classes: Tuple[str, ...]
    rate: Rate
    ownership: Optional[Ownership]


@dataclass(frozen=True)
class Scope:
    version: int
    project: str
    capability_level: str
    lease_budget_eur: float
    targets: Tuple[Target, ...]
    third_party: Tuple[str, ...]
    roles: Tuple[dict, ...]
    sha256: str
    errors: Tuple[str, ...]


@dataclass(frozen=True)
class Decision:
    verdict: str
    reason: str
    target_id: Optional[str]
    env: Optional[str]

    def to_json(self) -> dict:
        return {"verdict": self.verdict, "reason": self.reason,
                "target_id": self.target_id, "env": self.env}


DEFAULT_RATE = Rate(2.0, 5)


# ---------------------------------------------------------------- target strings

class _Parsed(NamedTuple):
    kind: str                      # "net" or one of _PREFIXES
    scheme: Optional[str]          # net only; None for a bare host
    host: str                      # net: normalised host; otherwise unused
    ip: Any                        # net: ipaddress object when the host is an IP literal, else None
    port: Optional[int]
    path: str
    value: str                     # prefix kinds: the text after `app:` etc.
    extra: bool                    # net: the URL carried a query or a fragment


def _reject_chars(text: str) -> None:
    for ch in text:
        if ch == "\\" or ch.isspace() or unicodedata.category(ch).startswith("C"):
            raise TargetError("whitespace, control characters and backslashes are not allowed")


def _norm_host(host: str) -> Tuple[str, Any]:
    """Normalise a host as a client would reach it: (host text, ip object or None)."""
    text = host
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.version == 6 and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return str(ip), ip
    text = text.lower()
    if text.endswith("."):
        text = text[:-1]
    if not text:
        raise TargetError("empty host")
    try:
        text = text.encode("idna").decode("ascii")
    except UnicodeError:
        raise TargetError("invalid host name")
    text = text.lower()
    if not _HOST_RE.match(text):
        raise TargetError("invalid host name")
    if _NUMERIC_LABEL_RE.match(text.rsplit(".", 1)[-1]):
        raise TargetError("ambiguous numeric host")
    return text, None


def _check_path(path: str) -> None:
    for seg in path.split("/"):
        low = seg.lower()
        if seg in (".", "..") or "%2e" in low or "%2f" in low or "%5c" in low or "%25" in low or ";" in seg:
            raise TargetError("dot segments, encoded separators, `;` and encoded percent signs are not allowed "
                              "in a path")


def _parse_url(text: str, scheme: str) -> _Parsed:
    try:
        parts = urlsplit(text)
        port = parts.port
        hostname = parts.hostname
    except ValueError:
        raise TargetError("malformed URL")
    if parts.scheme != scheme or not parts.netloc or not hostname:
        raise TargetError("malformed URL")
    if port == 0:
        raise TargetError("invalid port")
    host, ip = _norm_host(hostname)
    _check_path(parts.path)
    return _Parsed("net", scheme, host, ip, port, parts.path, "", bool(parts.query or parts.fragment))


def _parse_bare(text: str) -> _Parsed:
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        ip = None
    if ip is not None:
        host, ipobj = _norm_host(text)
        return _Parsed("net", None, host, ipobj, None, "", "", False)
    if any(c in text for c in "/?#@"):
        raise TargetError("a bare host cannot carry a path, userinfo, query or fragment")
    try:
        parts = urlsplit("//" + text)
        port = parts.port
        hostname = parts.hostname
    except ValueError:
        raise TargetError("malformed host")
    if not hostname or port == 0:
        raise TargetError("malformed host")
    host, ipobj = _norm_host(hostname)
    return _Parsed("net", None, host, ipobj, port, "", "", False)


def _parse_target(target: str) -> _Parsed:
    if not isinstance(target, str) or target == "":
        raise TargetError("empty target")
    _reject_chars(target)
    if "://" in target:
        scheme = target.split("://", 1)[0].lower()
        if scheme not in _SCHEMES:
            raise TargetError("unsupported scheme")
        return _parse_url(target, scheme)
    for prefix in _PREFIXES:
        if target.startswith(prefix + ":"):
            value = target[len(prefix) + 1:]
            if value == "":
                raise TargetError("empty identifier")
            return _Parsed(prefix, None, "", None, None, "", value, False)
    return _parse_bare(target)


def _effective_port(p: _Parsed) -> Optional[int]:
    if p.port is not None:
        return p.port
    return _DEFAULT_PORTS.get(p.scheme or "")


def _same_origin(a: _Parsed, b: _Parsed) -> bool:
    return (a.kind == "net" and b.kind == "net" and a.scheme is not None and a.scheme == b.scheme
            and a.host == b.host and _effective_port(a) == _effective_port(b))


# ---------------------------------------------------------------- scope matching

def _scope_parse(match: str) -> Optional[_Parsed]:
    try:
        return _parse_target(match)
    except TargetError:
        return None   # cannot happen for a validated match; fail closed anyway


def _target_matches(t: Target, p: _Parsed) -> bool:
    if t.kind == "url":
        s = _scope_parse(t.match)
        if s is None or not _same_origin(s, p):
            return False
        base = s.path.rstrip("/")
        return base == "" or p.path == base or p.path.startswith(base + "/")
    if t.kind == "host":
        if p.kind != "net":
            return False
        if t.match.startswith("*."):
            suffix = t.match[1:]
            return len(p.host) > len(suffix) and p.host.endswith(suffix) and p.ip is None
        s = _scope_parse(t.match)
        return s is not None and s.host == p.host
    if t.kind == "cidr":
        if p.kind != "net" or p.ip is None:
            return False
        try:
            net = ipaddress.ip_network(t.match, strict=False)
        except ValueError:
            return False
        return p.ip.version == net.version and p.ip in net
    if p.kind != t.kind:
        return False
    if t.kind == "bot":
        return p.value.lower() == t.match.lower()
    return p.value == t.match


def match_targets(scope: Scope, target: str) -> List[Target]:
    """Every scope target that covers `target`, in file order. Raises TargetError."""
    parsed = _parse_target(target)
    return [t for t in scope.targets if _target_matches(t, parsed)]


def is_third_party(scope: Scope, target: str) -> bool:
    """True when `target` lies on a declared third-party origin. Raises TargetError."""
    parsed = _parse_target(target)
    for origin in scope.third_party:
        o = _scope_parse(origin)
        if o is not None and _same_origin(o, parsed):
            return True
    return False


# ---------------------------------------------------------------- decision

def _check(callback: Callable[..., bool], *args: Any) -> bool:
    try:
        return bool(callback(*args))
    except Exception:
        return False   # a proof or approval that cannot be checked is not a proof


def _decide_one(scope: Scope, t: Target, cls: str, ownership_ok: Callable[[Target], bool],
                approval_ok: Callable[[Target, str], bool]) -> Decision:
    def make(verdict: str, reason: str) -> Decision:
        return Decision(verdict, reason, t.id, t.env)

    if cls not in t.classes:
        return make("deny", "class-not-allowed")
    if cls == "load" and t.env == "production":
        return make("deny", "load-on-production")
    if cls == "exploit" and t.env == "production":
        return make("deny", "exploit-on-production")
    if cls in ("active-scan", "exploit") and t.env != "local" and not _check(ownership_ok, t):
        return make("deny", "ownership-unproven")
    if cls == "exploit" and scope.capability_level != "L2":
        return make("deny", "capability-level")
    if ((cls in ("mutate", "active-scan") and t.env == "production") or cls == "load"):
        if _check(approval_ok, t, cls):
            return make("allow", "allowed")
        return make("ask", "approval-required")
    return make("allow", "allowed")


def decide(scope: Optional[Scope], target: str, action_class: str, *,
           ownership_ok: Callable[[Target], bool],
           approval_ok: Callable[[Target, str], bool]) -> Decision:
    """The guard's verdict for one action; `deny` unless the scope plainly allows it."""
    if action_class not in CLASSES:
        return Decision("deny", "unknown-class", None, None)
    if scope is None:
        return Decision("deny", "scope-missing", None, None)
    try:
        parsed = _parse_target(target)
    except TargetError:
        return Decision("deny", "target-unparseable", None, None)
    matched = [t for t in scope.targets if _target_matches(t, parsed)]
    if not matched:
        if is_third_party(scope, target):
            if action_class == "observe":
                return Decision("allow", "third-party-observe", None, None)
            return Decision("deny", "third-party-observe-only", None, None)
        return Decision("deny", "out-of-scope", None, None)
    best: Optional[Decision] = None
    for t in matched:
        d = _decide_one(scope, t, action_class, ownership_ok, approval_ok)
        if best is None or _RANK[d.verdict] > _RANK[best.verdict]:
            best = d
    assert best is not None
    return best


# ---------------------------------------------------------------- parsing the scope file

def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _validate_match(kind: str, match: str) -> Optional[str]:
    """None when `match` suits `kind`, else the problem."""
    if match == "":
        return "empty"
    try:
        _reject_chars(match)
        if kind == "url":
            if "://" not in match:
                return "not a full URL"
            scheme = match.split("://", 1)[0].lower()
            if scheme not in _SCHEMES:
                return "scheme must be one of http, https, ws, wss"
            if "@" in match.split("://", 1)[1].split("/", 1)[0]:
                return "credentials do not belong in a URL"
            if _parse_url(match, scheme).extra:
                return "a query or fragment is not part of a scope match"
        elif kind == "host":
            if match.startswith("*."):
                _norm_host(match[2:])
                if _is_ip(match[2:]):
                    return "a wildcard needs a host name suffix"
            else:
                _norm_host(match)
        elif kind == "cidr":
            ipaddress.ip_network(match, strict=False)
        elif kind == "bot":
            if not match.startswith("@") or len(match) < 2:
                return "a bot name starts with @"
    except (TargetError, ValueError) as exc:
        return str(exc) or "invalid"
    return None


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text.strip("[]"))
    except ValueError:
        return False
    return True


def _resolve_vars(text: str, environ: Mapping[str, str], problems: List[str]) -> str:
    def sub(m: "re.Match[str]") -> str:
        value = environ.get(m.group(1))
        if not value:
            problems.append("variable %s is not set" % m.group(1))
            return m.group(0)
        return value
    return _VAR_RE.sub(sub, text)


def _parse_target_entry(raw: Any, environ: Mapping[str, str]) -> Tuple[Optional[Target], List[str]]:
    """(target, []) when valid, else (None, problems)."""
    if not isinstance(raw, dict):
        return None, ["not a mapping"]
    problems: List[str] = []
    for key in raw:
        if key not in _TARGET_KEYS:
            problems.append("unknown key %s" % repr(key))
    tid = raw.get("id")
    if not isinstance(tid, str) or paths.ID_RE.fullmatch(tid) is None:
        problems.append("id must match [a-z0-9][a-z0-9-]{0,62}")
    kind = raw.get("kind")
    if kind not in KINDS:
        problems.append("unknown kind %s" % repr(kind))
    env = raw.get("env")
    if env not in ENVS:
        problems.append("unknown env %s" % repr(env))
    classes: List[str] = []
    raw_classes = raw.get("classes")
    if not isinstance(raw_classes, list) or not raw_classes:
        problems.append("classes must be a non-empty list")
    else:
        for c in raw_classes:
            if c in CLASSES and isinstance(c, str):
                classes.append(c)
            else:
                problems.append("unknown class %s" % repr(c))
    match = raw.get("match")
    resolved = ""
    if not isinstance(match, str):
        problems.append("match must be a string")
    else:
        resolved = _resolve_vars(match, environ, problems)
        if "${" in resolved:
            problems.append("malformed variable reference in match")
        elif kind in KINDS and not any(p.startswith("variable ") for p in problems):
            issue = _validate_match(kind, resolved)
            if issue is not None:
                problems.append("malformed match (%s)" % issue)
    rate = _parse_rate(raw.get("rate"), problems)
    ownership = _parse_ownership(raw.get("ownership"), problems)
    if problems:
        return None, problems
    assert isinstance(tid, str) and isinstance(kind, str) and isinstance(env, str)
    if kind == "host" and resolved.startswith("*."):
        resolved = "*." + _norm_host(resolved[2:])[0]          # matched against normalised hosts
    return Target(tid, kind, resolved, env, tuple(classes), rate, ownership), []


def _parse_rate(raw: Any, problems: List[str]) -> Rate:
    if raw is None:
        return DEFAULT_RATE
    if not isinstance(raw, dict) or any(k not in ("rps", "burst") for k in raw):
        problems.append("rate must be a mapping of rps and burst")
        return DEFAULT_RATE
    rps = raw.get("rps", DEFAULT_RATE.rps)
    burst = raw.get("burst", DEFAULT_RATE.burst)
    if not _is_number(rps) or rps <= 0:
        problems.append("rate.rps must be a positive number")
        return DEFAULT_RATE
    if isinstance(burst, bool) or not isinstance(burst, int) or burst < 1:
        problems.append("rate.burst must be a positive integer")
        return DEFAULT_RATE
    return Rate(float(rps), burst)


def _parse_ownership(raw: Any, problems: List[str]) -> Optional[Ownership]:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"method", "token"}:
        problems.append("ownership must be a mapping of method and token")
        return None
    method, token = raw["method"], raw["token"]
    if method not in ("well-known", "dns"):
        problems.append("ownership.method must be well-known or dns")
        return None
    if not isinstance(token, str) or len(token) < 8:
        problems.append("ownership.token must be a string of at least 8 characters")
        return None
    return Ownership(method, token)


def _parse_third_party(raw: Any, errors: List[str]) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ScopeError("third_party must be a list")
    kept: List[str] = []
    for i, entry in enumerate(raw):
        problem: Optional[str] = None
        if not isinstance(entry, str):
            problem = "must be an origin string"
        else:
            try:
                _reject_chars(entry)
                scheme = entry.split("://", 1)[0].lower() if "://" in entry else ""
                if scheme not in _SCHEMES:
                    problem = "scheme must be one of http, https, ws, wss"
                else:
                    parsed = _parse_url(entry, scheme)
                    if parsed.path not in ("", "/") or parsed.extra or "@" in entry.split("://", 1)[1].split("/", 1)[0]:
                        problem = "must be an origin: scheme, host and optional port only"
            except TargetError as exc:
                problem = str(exc)
        if problem is None:
            kept.append(entry)
        else:
            errors.append("third_party[%d]: %s" % (i, problem))
    return tuple(kept)


def _parse_roles(raw: Any) -> Tuple[dict, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ScopeError("roles must be a list")
    roles: List[dict] = []
    for i, role in enumerate(raw):
        if not isinstance(role, dict):
            raise ScopeError("roles[%d] must be a mapping" % i)
        name = role.get("name")
        if not isinstance(name, str) or not name:
            raise ScopeError("roles[%d].name is required" % i)
        for key, value in role.items():
            if key != "name" and not (isinstance(value, str) and _VAR_ONLY_RE.match(value)):
                raise ScopeError("roles[%d].%s must be a ${VAR} reference, never a literal value" % (i, key))
        roles.append(dict(role))
    return tuple(roles)


def parse_scope(text: str, environ: Mapping[str, str]) -> Scope:
    """Parse and validate scope text. ScopeError for structural faults; bad targets are
    dropped and listed in `errors`."""
    try:
        data = scope_yaml.loads(text)
    except scope_yaml.YamlSubsetError as exc:
        raise ScopeError(str(exc))
    if not isinstance(data, dict):
        raise ScopeError("the top level must be a mapping")
    for key in data:
        if key not in _TOP_KEYS:
            raise ScopeError("unknown top-level key %s" % repr(key))
    version = data.get("version")
    if isinstance(version, bool) or version != 1:
        raise ScopeError("version must be 1")
    project = data.get("project", "")
    if not isinstance(project, str):
        raise ScopeError("project must be a string")
    level = data.get("capability_level", "L0")
    if level not in LEVELS:
        raise ScopeError("capability_level must be one of %s" % ", ".join(LEVELS))
    budget = data.get("lease_budget_eur", 0)
    if not _is_number(budget) or budget < 0:
        raise ScopeError("lease_budget_eur must be a non-negative number")
    raw_targets = data.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ScopeError("targets must be a non-empty list")
    seen: set = set()
    for entry in raw_targets:
        tid = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(tid, str):
            if tid in seen:
                raise ScopeError("duplicate target id %s" % repr(tid))
            seen.add(tid)
    errors: List[str] = []
    targets: List[Target] = []
    for i, entry in enumerate(raw_targets):
        target, problems = _parse_target_entry(entry, environ)
        if target is not None:
            targets.append(target)
            continue
        label = entry.get("id") if isinstance(entry, dict) and isinstance(entry.get("id"), str) else "?"
        for problem in problems:
            errors.append("targets[%d] (%s): %s" % (i, label, problem))
    third_party = _parse_third_party(data.get("third_party"), errors)
    roles = _parse_roles(data.get("roles"))
    return Scope(1, project, level, float(budget), tuple(targets), third_party, roles,
                 hashlib.sha256(text.encode("utf-8")).hexdigest(), tuple(errors))


def load_scope(path: Path, environ: Mapping[str, str]) -> Optional[Scope]:
    """The scope at `path`, or None when the file does not exist."""
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ScopeError("cannot read the scope file: %s" % exc.strerror)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ScopeError("the scope file is not valid UTF-8")
    return parse_scope(text, environ)


# ---------------------------------------------------------------- views and drafts

def public_view(scope: Scope) -> dict:
    """The normalised scope as plain JSON types. Role values stay as their `${NAME}` text."""
    targets = []
    for t in scope.targets:
        targets.append({
            "id": t.id, "kind": t.kind, "match": t.match, "env": t.env, "classes": list(t.classes),
            "rate": {"rps": t.rate.rps, "burst": t.rate.burst},
            "ownership": None if t.ownership is None else {"method": t.ownership.method, "token": t.ownership.token},
        })
    return {"version": scope.version, "project": scope.project, "capability_level": scope.capability_level,
            "lease_budget_eur": scope.lease_budget_eur, "targets": targets,
            "third_party": list(scope.third_party), "roles": [dict(r) for r in scope.roles],
            "errors": list(scope.errors), "sha256": scope.sha256}


_DRAFT_HEADER = """# Draft scope - generated from the detected surfaces. A human reviews and edits it,
# then saves it as .deep-qa/scope.yml. Nothing is tested until that file exists.
#
# classes (what an action may do):
#   observe      read only
#   mutate       change state of the system under test
#   active-scan  send probing traffic
#   exploit      prove a vulnerability (needs capability_level L2; never on production)
#   load         generate load (always needs approval; never on production)
# env: local, staging or production
# capability_level: L0 (default), L1 or L2
#
# Credentials are references only, resolved from the environment at run time:
# roles:
#   - name: admin
#     username: ${DEEP_QA_ADMIN_USER}
#     secret: ${DEEP_QA_ADMIN_PASSWORD}
"""


def _plain_id(value: Any) -> Optional[str]:
    if isinstance(value, str) and value and not any(c.isspace() or ord(c) < 0x20 for c in value):
        return value
    return None


_PLAIN_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def draft_text(surfaces: dict) -> str:
    """A conservative scope draft for the detected surfaces: level L0, local targets only,
    never `exploit`, never `production`."""
    entries = [e for e in surfaces.get("surfaces", []) if isinstance(e, dict)]
    found = {e.get("surface") for e in entries}
    project = surfaces.get("project")
    targets: List[Dict[str, Any]] = []
    used: set = set()

    def add(base: str, kind: str, match: str, classes: List[str]) -> None:
        tid, n = base, 1
        while tid in used:
            n += 1
            tid = "%s-%d" % (base, n)
        used.add(tid)
        targets.append({"id": tid, "kind": kind, "match": match, "env": "local", "classes": classes})

    if found & {"web", "api", "mcp"}:
        add("local-host", "host", "localhost", ["observe", "mutate", "active-scan"])
        add("local-ip", "host", "127.0.0.1", ["observe", "mutate", "active-scan"])
    for e in entries:
        surface = e.get("surface")
        ids = e.get("ids") if isinstance(e.get("ids"), dict) else {}
        if surface in ("android", "ios"):
            add("%s-app" % surface, "app", _plain_id(ids.get(surface)) or "${DEEP_QA_APP_ID}", ["observe", "mutate"])
        elif surface == "telegram":
            add("telegram-bot", "bot", "${DEEP_QA_BOT_USERNAME}", ["observe", "mutate"])
        elif surface == "cli":
            add("cli", "cli", _plain_id(ids.get("cli")) or _plain_id(e.get("bin")) or "${DEEP_QA_CLI_NAME}",
                ["observe", "mutate"])
    name = project if isinstance(project, str) and project else "my-project"
    if _PLAIN_NAME_RE.fullmatch(name) is None:
        name = scope_yaml.ForcedQuotes(name)                 # anything but a plain name is written in quotes
    doc = {"version": 1, "project": name,
           "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [], "targets": targets}
    return _DRAFT_HEADER + "\n" + scope_yaml.dumps(doc)
