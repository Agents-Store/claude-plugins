"""Target strings and the per-target value types of the scope model.

Standard library only. `parse_target` reads a target string as a client would reach it,
`target_matches` judges it against one scope target, and `parse_rate` and `parse_ownership` read
the optional per-target fields. `scope` re-exports every name here, so existing imports keep working.
"""
from __future__ import annotations

import ipaddress
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, List, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

CLASSES = ("observe", "mutate", "active-scan", "exploit", "load")
ENVS = ("local", "staging", "production")
KINDS = ("url", "host", "cidr", "app", "bot", "mcp", "cli")
LEVELS = ("L0", "L1", "L2")

_SCHEMES = ("http", "https", "ws", "wss")
_DEFAULT_PORTS = {"http": 80, "ws": 80, "https": 443, "wss": 443}
_PREFIXES = ("app", "bot", "mcp", "cli")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9_-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9_-]*[a-z0-9])?)*$")
_NUMERIC_LABEL_RE = re.compile(r"^(0x[0-9a-f]*|[0-9]+)$")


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
    platform: Optional[str] = None            # an app target only: `android` or `ios`
    backends: Tuple[str, ...] = ()            # an app target only: the origins the app talks to, each covered by a `url` or `host` target


APP_PLATFORMS = ("android", "ios")


# `local` is read from the address, never from the declared env: these ranges and reserved names are the
# only addresses a scope may call local. `ipaddress.is_private` is not used: it also covers RFC 5737 and 100.64/10.
LOCAL_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "::1/128", "fc00::/7", "fe80::/10"))
# the cloud metadata services sit inside the link-local and unique-local ranges and hold credentials: never local, so a scope
# that lists one needs ownership proof like any other host, and a CIDR that contains one is not local either
NEVER_LOCAL = tuple(ipaddress.ip_network(n) for n in ("169.254.169.254/32", "fd00:ec2::254/128"))
LOCAL_SUFFIXES = (".test", ".example", ".invalid", ".localhost", ".local", ".internal", ".home.arpa")

DEFAULT_RATE = Rate(2.0, 5)
MAX_RPS = 1000.0
MAX_BURST = 10000


# ---------------------------------------------------------------- target strings

class Parsed(NamedTuple):
    kind: str                      # "net" or one of _PREFIXES
    scheme: Optional[str]          # net only; None for a bare host
    host: str                      # net: normalised host; otherwise unused
    ip: Any                        # net: ipaddress object when the host is an IP literal, else None
    port: Optional[int]
    path: str
    value: str                     # prefix kinds: the text after `app:` etc.
    extra: bool                    # net: the URL carried a query or a fragment


def reject_chars(text: str) -> None:
    for ch in text:
        if ch == "\\" or ch.isspace() or unicodedata.category(ch).startswith("C"):
            raise TargetError("whitespace, control characters and backslashes are not allowed")


def norm_host(host: str) -> Tuple[str, Any]:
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


def check_path(path: str) -> None:
    for seg in path.split("/"):
        low = seg.lower()
        if seg in (".", "..") or "%2e" in low or "%2f" in low or "%5c" in low or "%25" in low or ";" in seg:
            raise TargetError("dot segments, encoded separators, `;` and encoded percent signs are not allowed "
                              "in a path")


def parse_url(text: str, scheme: str) -> Parsed:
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
    host, ip = norm_host(hostname)
    check_path(parts.path)
    return Parsed("net", scheme, host, ip, port, parts.path, "", bool(parts.query or parts.fragment))


def parse_bare(text: str) -> Parsed:
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        ip = None
    if ip is not None:
        host, ipobj = norm_host(text)
        return Parsed("net", None, host, ipobj, None, "", "", False)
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
    host, ipobj = norm_host(hostname)
    return Parsed("net", None, host, ipobj, port, "", "", False)


def parse_target(target: str) -> Parsed:
    if not isinstance(target, str) or target == "":
        raise TargetError("empty target")
    reject_chars(target)
    if "://" in target:
        scheme = target.split("://", 1)[0].lower()
        if scheme not in _SCHEMES:
            raise TargetError("unsupported scheme")
        return parse_url(target, scheme)
    for prefix in _PREFIXES:
        if target.startswith(prefix + ":"):
            value = target[len(prefix) + 1:]
            if value == "":
                raise TargetError("empty identifier")
            return Parsed(prefix, None, "", None, None, "", value, False)
    return parse_bare(target)


def effective_port(p: Parsed) -> Optional[int]:
    if p.port is not None:
        return p.port
    return _DEFAULT_PORTS.get(p.scheme or "")


def same_origin(a: Parsed, b: Parsed) -> bool:
    return (a.kind == "net" and b.kind == "net" and a.scheme is not None and a.scheme == b.scheme
            and a.host == b.host and effective_port(a) == effective_port(b))


def scope_parse(match: str) -> Optional[Parsed]:
    try:
        return parse_target(match)
    except TargetError:
        return None   # cannot happen for a validated match; fail closed anyway


def target_matches(t: Target, p: Parsed) -> bool:
    if t.kind == "url":
        s = scope_parse(t.match)
        if s is None or not same_origin(s, p):
            return False
        base = s.path.rstrip("/")
        return base == "" or p.path == base or p.path.startswith(base + "/")
    if t.kind == "host":
        if p.kind != "net":
            return False
        if t.match.startswith("*."):
            suffix = t.match[1:]
            return len(p.host) > len(suffix) and p.host.endswith(suffix) and p.ip is None
        s = scope_parse(t.match)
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


# ---------------------------------------------------------------- is a match local?

def _ip_is_local(ip: Any) -> bool:
    if any(ip.version == n.version and ip in n for n in NEVER_LOCAL):
        return False
    return any(ip.version == n.version and ip in n for n in LOCAL_NETWORKS)


def _name_is_local(name: str) -> bool:
    name = name.lower()
    return name == "localhost" or any(name.endswith(suffix) for suffix in LOCAL_SUFFIXES)


def is_local_match(kind: str, match: str) -> bool:
    """True when the scope `match` of this kind lies on a loopback, private or reserved-name address.

    Read after `${VAR}` resolution. A prefix kind (app, bot, mcp, cli) has no network address and is local.
    A wildcard host is judged by its suffix; a single label such as `intranet` is not local.
    """
    if kind in _PREFIXES:
        return True
    try:
        if kind == "cidr":
            net = ipaddress.ip_network(match, strict=False)
            if any(net.version == n.version and net.overlaps(n) for n in NEVER_LOCAL):
                return False
            return any(net.version == n.version and net.subnet_of(n) for n in LOCAL_NETWORKS)
        if kind == "url":
            parsed = parse_target(match)
            return _ip_is_local(parsed.ip) if parsed.ip is not None else _name_is_local(parsed.host)
        if kind == "host":
            if match.startswith("*."):
                return _name_is_local("." + norm_host(match[2:])[0])
            host, ip = norm_host(match)
            return _ip_is_local(ip) if ip is not None else _name_is_local(host)
    except (TargetError, ValueError):
        return False
    return False


# ---------------------------------------------------------------- reading the per-target fields

def is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def validate_match(kind: str, match: str) -> Optional[str]:
    """None when `match` suits `kind`, else the problem."""
    if match == "":
        return "empty"
    try:
        reject_chars(match)
        if kind == "url":
            if "://" not in match:
                return "not a full URL"
            scheme = match.split("://", 1)[0].lower()
            if scheme not in _SCHEMES:
                return "scheme must be one of http, https, ws, wss"
            if "@" in match.split("://", 1)[1].split("/", 1)[0]:
                return "credentials do not belong in a URL"
            if parse_url(match, scheme).extra:
                return "a query or fragment is not part of a scope match"
        elif kind == "host":
            if match.startswith("*."):
                norm_host(match[2:])
                if is_ip(match[2:]):
                    return "a wildcard needs a host name suffix"
            else:
                norm_host(match)
        elif kind == "cidr":
            ipaddress.ip_network(match, strict=False)
        elif kind == "bot":
            if not match.startswith("@") or len(match) < 2:
                return "a bot name starts with @"
    except (TargetError, ValueError) as exc:
        return str(exc) or "invalid"
    return None


def is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text.strip("[]"))
    except ValueError:
        return False
    return True


def parse_rate(raw: Any, problems: List[str]) -> Rate:
    if raw is None:
        return DEFAULT_RATE
    if not isinstance(raw, dict) or any(k not in ("rps", "burst") for k in raw):
        problems.append("rate must be a mapping of rps and burst")
        return DEFAULT_RATE
    rps = raw.get("rps", DEFAULT_RATE.rps)
    burst = raw.get("burst", DEFAULT_RATE.burst)
    if not is_number(rps) or rps <= 0:
        problems.append("rate.rps must be a positive number")
        return DEFAULT_RATE
    if rps > MAX_RPS:
        problems.append("rate.rps must be at most %d" % MAX_RPS)
        return DEFAULT_RATE
    if isinstance(burst, bool) or not isinstance(burst, int) or burst < 1:
        problems.append("rate.burst must be a positive integer")
        return DEFAULT_RATE
    if burst > MAX_BURST:
        problems.append("rate.burst must be at most %d" % MAX_BURST)
        return DEFAULT_RATE
    return Rate(float(rps), burst)


def parse_ownership(raw: Any, problems: List[str]) -> Optional[Ownership]:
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
