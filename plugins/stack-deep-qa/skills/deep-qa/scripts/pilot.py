"""The tools of the pilot protocol: local values for a pilot's stack, an audit of a run, calibration data and a comparison with the owner's own baseline.

    pilot.py env       --compose FILE [--set NAME=VALUE ...] [--force]   the values a pilot's local stack needs, in `.deep-qa/env/pilot.env` (mode 0600); prints names only
    pilot.py audit     --run RUN [--dir DIR] [--scope FILE ...] [--remote LEASE]   no action above `observe` on a production target, and a ledger that verifies
    pilot.py calibrate --run RUN [--dir DIR]                           `calibration.json` in the run folder: actions per second, backoffs, stage times, budget
    pilot.py compare   --findings FILE --baseline DIR [--out FILE]     new, known and missed items against a folder of Markdown notes

`env` writes; it is not an importer. `audit` and `compare` read what a run or the owner left and send nothing (`--remote` hands the same audit to `remote.py exec`, where the plugin already is, and
reads its JSON), so this script is listed in `tools.IMPORTER_PATHS`; `calibrate` only reads the run and writes its own file in it.

- `env` reads the variable names of the Compose file (the `${NAME}` and `$NAME` it interpolates, as text; it follows no `include`, `extends` or `env_file`) and of `.env.example` or `.env.sample`
  (next to the Compose file and in the project root), and nothing else: **never** the project's own `.env` or `.env.*`. A secret gets `secrets.token_urlsafe(32)`, a URL or host the
  name of the Compose service on the sandbox's network (the service whose name or image fits the variable or the URL's scheme; a password inside the URL is the generated password of that
  service), a third party's key (a vendor's name in the variable's name, or `API_KEY`, `BOT_TOKEN`, `CLIENT_SECRET`...) an empty value, and any other name the default of the project's example
  or the process environment's value. `--set NAME=VALUE` is the agent's own choice for one name (a switch such as `SEND_UPDATES=false`). A default, a value of `--set` or a value taken
  from the process environment that has the shape of a live credential (`secrets_scrub.production_shaped`) is refused (exit 4, the variable's name and no value) and nothing is written.
  An existing file is not replaced without `--force`.
- `audit` reads `env` from the scope the run confirmed: the sha256 of its last `scope.confirmed` entry before each action must be the hash of the current `.deep-qa/scope.yml` or of a text given by
  `--scope`; otherwise the actions above `observe` are listed as `scope-unavailable`. It prints sequence numbers and reason names, never the ledger's text.
- `calibrate` takes actions per second per target from the `action.start` times (the ledger's clock has whole seconds), the 429 count from `backoff` entries (the agent reports them), `duration_s`
  of each action per stage (a stage is a surface) and the budget from the run state. HTTP requests per second are not in the ledger and are not reported.
- `compare` reads Markdown files (headings and list items only) below the baseline folder and changes nothing there; it writes `compare.json` in a run folder and prints counts and item titles.
  An item matches a finding by the URL path, or by at least two shared lower-case words of four letters or more.

Exit codes: 0 ok; 2 bad input; 4 refused (a live-shaped value, an existing file) or a failed remote step; 5 audit failed, or state that cannot be read or written.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import calendar
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import quote, urlsplit, urlunsplit

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
from common import paths, write_json_atomic  # noqa: E402
import importkit  # noqa: E402
import ledger  # noqa: E402
import scope_yaml  # noqa: E402
import secrets_scrub  # noqa: E402
import state as state_mod  # noqa: E402

SCHEMA_ENV = "deep-qa/pilot-env@1"
SCHEMA_AUDIT = "deep-qa/pilot-audit@1"
SCHEMA_CALIBRATION = "deep-qa/pilot-calibration@1"
SCHEMA_COMPARE = "deep-qa/pilot-compare@1"
THIRD_PARTY = "(third-party)"          # the key of the actions that name no target
ENV_FOLDER = "env"
ENV_FILE = "pilot.env"
TITLE_CHARS = 100                      # a baseline item is shown as a title of at most this many characters
MAX_COMPOSE_BYTES = 1048576
MAX_EXAMPLE_BYTES = 262144
MAX_SCOPE_BYTES = 262144
MAX_FINDINGS_BYTES = 8 * 1024 ** 2
MAX_NOTE_BYTES = 1048576
MAX_NOTE_FILES = 200
MAX_NOTE_DEPTH = 4
MAX_TOTAL_NOTE_BYTES = 20 * 1024 ** 2
REMOTE_TIMEOUT_S = 600.0
OBSERVE = "observe"
SAFE_ENVS = ("local", "staging")
NO_WRITE_NAMES = frozenset(("ledger.jsonl", "findings.jsonl", "plan.json", "env.json", "flows.json"))

REMOTE_PLUGIN_PATH = "{PLUGIN}/skills/deep-qa/scripts/pilot.py"


# ---------------------------------------------------------------- shared

def _run_folder(root: Path, run_id: str, folder: Optional[str]) -> Path:
    """The run's folder: `--dir` when given (a pulled run is kept below `.deep-qa/remote`), else the run's own folder of the project. Stop 2 when there is none."""
    if paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise Stop(2, "invalid run id")
    path = Path(os.path.abspath(folder)) if folder else paths.run_dir(root, run_id)
    if not path.is_dir() or path.is_symlink():
        raise Stop(2, "no such run")
    return path


def _emit(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, indent=2) + "\n")


def _read(path: Path, limit: int, what: str, base: Optional[Path] = None) -> bytes:
    try:
        return importkit.read_plain(path, limit, base=base)
    except importkit.Skip:
        raise Stop(2, "%s is not a plain file within %d bytes" % (what, limit)) from None


def _epoch(stamp: object) -> Optional[int]:
    try:
        return calendar.timegm(time.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# ---------------------------------------------------------------- env

NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_BRACED = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?+])([^${}]*))?\}")
_BARE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")
_EXAMPLE_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
VENDOR_WORDS = frozenset(("OPENAI", "ANTHROPIC", "GEMINI", "GOOGLE", "STRIPE", "LIQPAY", "PAYPAL", "TWILIO", "SENDGRID", "MAILGUN", "POSTMARK", "RESEND", "SENTRY", "AWS", "AZURE", "GITHUB",
                          "GITLAB", "SLACK", "DISCORD", "TELEGRAM", "FIREBASE", "FCM", "APNS", "CLOUDFLARE", "FACEBOOK", "META", "TIKTOK", "MAPBOX", "ALGOLIA"))
VENDOR_PARTS = ("API_KEY", "API_TOKEN", "BOT_TOKEN", "OAUTH", "CLIENT_ID", "CLIENT_SECRET")
SECRET_WORDS = frozenset(("SECRET", "PASSWORD", "PASSWD", "PASS", "TOKEN", "SALT", "PRIVATE", "SIGNING", "ENCRYPTION", "CREDENTIAL", "CREDENTIALS"))
NUMERIC_TAILS = frozenset(("TTL", "EXPIRY", "EXPIRES", "EXPIRATION", "LENGTH", "MIN", "MAX", "TIMEOUT", "ENABLED", "DISABLED", "ROUNDS", "COUNT", "SIZE", "FILE", "PATH", "DIR", "NAME", "TYPE",
                          "MODE", "LIMIT", "HEADER", "COOKIE", "FIELD", "PREFIX"))
URL_TAILS = frozenset(("URL", "URI", "ENDPOINT", "HOST", "HOSTNAME", "ADDR", "ADDRESS"))
LOCAL_HOSTS = frozenset(("localhost", "127.0.0.1", "0.0.0.0", "host.docker.internal"))
HOST_NAMES = frozenset(("PATH", "HOME", "USER", "PWD", "OLDPWD", "SHELL", "LOGNAME", "TMPDIR", "HOSTNAME", "LANG", "TERM", "DISPLAY", "LD_LIBRARY_PATH", "LD_PRELOAD"))
GENERIC_WORDS = frozenset(("url", "uri", "host", "hostname", "endpoint", "addr", "address", "base", "api", "internal", "server", "service", "local", "dev", "app", "main", "public", "private"))
SCHEME_TOKENS = {"postgres": ("postgres",), "postgresql": ("postgres",), "mysql": ("mysql", "mariadb"), "mariadb": ("mariadb", "mysql"), "mongodb": ("mongo",), "redis": ("redis",), "rediss": ("redis",),
                 "amqp": ("rabbit",), "amqps": ("rabbit",)}
SQL_SCHEMES = frozenset(("postgres", "postgresql", "mysql", "mariadb"))
_PLAIN_VALUE = re.compile(r"[A-Za-z0-9_@%+=:,./-]*")


def _words(name: str) -> List[str]:
    return [word for word in name.upper().split("_") if word]


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return re.split(r"\s+#", value, 1)[0].strip()


def example_defaults(text: str) -> Dict[str, str]:
    """`NAME=value` lines of an `.env.example`: the first line of a name wins; a commented-out line is no line."""
    found: Dict[str, str] = {}
    for line in text.splitlines():
        match = _EXAMPLE_LINE.match(line)
        if match and not line.lstrip().startswith("#") and match.group(1) not in found:
            found[match.group(1)] = _unquote(match.group(2))
    return found


def compose_names(text: str) -> Tuple[Dict[str, str], List[str]]:
    """`(defaults, names)` of a Compose file read as text: every `${NAME}`, `${NAME:-default}` and `$NAME` outside a `$$` escape. A default that holds another reference is no default."""
    flat = text.replace("$$", "")
    defaults: Dict[str, str] = {}
    names: List[str] = []
    for match in _BRACED.finditer(flat):
        name = match.group(1)
        names.append(name)
        if match.group(2) in ("-", ":-") and match.group(3) and name not in defaults:
            defaults[name] = match.group(3)
    names += _BARE.findall(_BRACED.sub("", flat))
    return defaults, sorted(set(names))


def compose_services(text: str) -> List[Tuple[str, str]]:
    """`(name, image)` of each service of a Compose file, read line by line under the top-level `services:` key. A file it cannot read this way gives none."""
    found: List[List[str]] = []
    inside = False
    child: Optional[int] = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            inside = stripped.rstrip() == "services:"
            child = None
            continue
        if not inside:
            continue
        if child is None:
            child = indent
        if indent == child:
            match = re.match(r"([A-Za-z0-9_.-]+):\s*(?:#.*)?$", stripped)
            if match:
                found.append([match.group(1), ""])
        elif indent > child and found:
            image = re.match(r"image:\s*['\"]?([^\s'\"#]+)", stripped)
            if image and not found[-1][1]:
                found[-1][1] = image.group(1)
    return [(name, image) for name, image in found]


def kind_of(name: str, default: str) -> str:
    """`third_party`, `url`, `secret` or `plain`: what kind of value a variable takes (by its name; a default shaped like a URL makes it a URL)."""
    words = _words(name)
    upper = name.upper()
    if set(words) & VENDOR_WORDS or any(part in upper for part in VENDOR_PARTS):
        return "third_party"
    if "PUBLIC" not in words and (words[-1:] and words[-1] in URL_TAILS or "://" in default):
        return "url"
    numeric = bool(re.fullmatch(r"\d+[smhd]?|true|false|yes|no|on|off", default, re.I))
    if (set(words) & SECRET_WORDS or words[-1:] == ["KEY"]) and not numeric and not (words[-1:] and words[-1] in NUMERIC_TAILS) and "PUBLIC" not in words:
        return "secret"
    return "plain"


def pick_service(services: Sequence[Tuple[str, str]], name: str, scheme: str) -> Optional[str]:
    """The service of the sandbox's network that a variable or a URL scheme points at: the first token (a word of the variable's name, the scheme's database names, `db`) that a service's name, then its image, holds."""
    tokens = [w.lower() for w in _words(name) if w.lower() not in GENERIC_WORDS]
    tokens += list(SCHEME_TOKENS.get(scheme, ()))
    if scheme in SQL_SCHEMES:
        tokens += ["db", "database"]
    for token in tokens:
        for index in (0, 1):
            for service in services:
                if token in service[index].lower():
                    return service[0]
    return None


def new_secret() -> str:
    """A fresh `secrets.token_urlsafe(32)` that does not happen to look like a live credential."""
    for _ in range(50):
        value = secrets.token_urlsafe(32)
        if not secrets_scrub.production_shaped(value):
            return value
    raise RuntimeError("could not generate a secret")


def _url_value(name: str, default: str, services: Sequence[Tuple[str, str]], generated: Mapping[str, str]) -> str:
    """The local form of a URL or host default: a loopback host becomes the service's name, and a password in it the generated one of that service."""
    if not default:
        return ""
    if "://" not in default:
        host = default
        if host.lower() in LOCAL_HOSTS:
            service = pick_service(services, name, "")
            return service or default
        return default
    parts = urlsplit(default)
    host = parts.hostname or ""
    if ":" in host:
        return default                                       # an IPv6 literal is left as it is
    scheme = parts.scheme.lower()
    service = pick_service(services, name, scheme) if host.lower() in LOCAL_HOSTS else None
    shown_host = service or host
    user = parts.username
    password = parts.password
    if password is not None:
        wanted = [service.upper().replace("-", "_")] if service else []
        wanted += [t.upper() for t in SCHEME_TOKENS.get(scheme, (scheme,))]
        candidates = [stem + tail for stem in wanted for tail in ("_PASSWORD", "_PASS", "_ROOT_PASSWORD")]
        if scheme in SQL_SCHEMES:
            candidates += ["DB_PASSWORD", "DATABASE_PASSWORD"]
        password = next((generated[c] for c in candidates if c in generated), None) or new_secret()
    netloc = ""
    if user is not None:
        netloc += quote(user, safe="") + ((":" + quote(password, safe="")) if password is not None else "") + "@"
    elif password is not None:
        netloc += ":" + quote(password, safe="") + "@"
    netloc += shown_host + ((":%d" % parts.port) if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _format_value(name: str, value: str) -> str:
    if "\n" in value or "\r" in value or "\0" in value:
        raise Stop(2, "the value of %s holds a line break" % name)
    if _PLAIN_VALUE.fullmatch(value):
        return value
    if "'" in value:
        raise Stop(2, "the value of %s holds a quote that an env file cannot carry" % name)
    return "'%s'" % value


def _read_example(root: Path, compose: Path) -> Dict[str, str]:
    """The defaults of `.env.example` or `.env.sample`, next to the Compose file and in the project root: those four names and no other file."""
    found: Dict[str, str] = {}
    seen: Set[Path] = set()
    for folder in (compose.parent, root):
        for name in (".env.example", ".env.sample"):
            path = folder / name
            if path in seen:
                continue
            seen.add(path)
            try:
                text = importkit.read_plain(path, MAX_EXAMPLE_BYTES, base=root).decode("utf-8", "replace")
            except importkit.Skip:
                continue
            for key, value in example_defaults(text).items():
                found.setdefault(key, value)
    return found


def _need_env_dir(root: Path) -> Path:
    state_mod.init_state(root)
    folder = paths.state_dir(root) / ENV_FOLDER
    try:
        mode = os.lstat(str(folder)).st_mode
    except FileNotFoundError:
        os.mkdir(str(folder), 0o700)
    else:
        if not stat.S_ISDIR(mode):
            raise Stop(5, ".deep-qa/env is a link or not a folder; it must be a real folder")
    os.chmod(str(folder), 0o700)
    return folder


def _write_private(folder: Path, name: str, text: str, force: bool) -> None:
    target = folder / name
    if not force:
        try:
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            raise Stop(4, "refused: .deep-qa/env/%s exists; use --force to replace it" % name) from None
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        return
    fd, temp = tempfile.mkstemp(prefix=name + ".", suffix=".tmp", dir=str(folder))
    try:
        os.chmod(temp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp, str(target))
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def cmd_env(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    real_root = Path(os.path.realpath(str(root)))
    given = Path(os.path.abspath(args.compose))
    compose = Path(os.path.realpath(str(given.parent))) / given.name
    try:
        compose.relative_to(real_root)
    except ValueError:
        raise Stop(2, "--compose must be a file inside the project") from None
    compose_text = _read(compose, MAX_COMPOSE_BYTES, "the Compose file", base=real_root).decode("utf-8", "replace")
    example = _read_example(real_root, compose)
    compose_defaults, compose_wanted = compose_names(compose_text)
    services = compose_services(compose_text)
    chosen: Dict[str, str] = {}
    for item in args.set or []:
        name, sep, value = item.partition("=")
        if not sep or NAME_RE.fullmatch(name) is None:
            raise Stop(2, "--set takes NAME=VALUE")
        chosen[name] = value
    names = sorted(set(compose_wanted) | set(example) | set(chosen))
    if not names:
        raise Stop(2, "the Compose file and the example name no variable")
    refused = sorted({name for name in names
                      if any(secrets_scrub.production_shaped(v) for v in (example.get(name), compose_defaults.get(name), chosen.get(name)))})
    values: Dict[str, str] = {}
    groups: Dict[str, List[str]] = {"generated": [], "third_party_empty": [], "urls": [], "defaults": [], "set": [], "from_environment": [], "empty": []}
    plain_taken: Dict[str, str] = {}
    for name in names:
        default = example.get(name) or compose_defaults.get(name) or ""
        if kind_of(name, default) == "plain" and name not in chosen and name not in HOST_NAMES and isinstance(environ.get(name), str) and environ[name]:
            plain_taken[name] = environ[name]
    refused = sorted(set(refused) | {name for name, value in plain_taken.items() if secrets_scrub.production_shaped(value)})
    if refused:
        raise Stop(4, "refused: the value of %s has the shape of a live credential; nothing was written (remove it from the example, the command or the environment)" % ", ".join(refused))
    folder = _need_env_dir(root)
    try:
        exists = importkit.present(folder / ENV_FILE)
    except importkit.Skip as exc:
        raise Stop(5, ".deep-qa/env/%s cannot be checked: %s" % (ENV_FILE, exc)) from None
    if exists and not args.force:
        raise Stop(4, "refused: .deep-qa/env/%s exists; use --force to replace it" % ENV_FILE)
    kinds = {name: kind_of(name, example.get(name) or compose_defaults.get(name) or "") for name in names}
    for name in names:                                                 # the secrets first: a URL reuses a service's password
        if name not in chosen and kinds[name] == "secret":
            values[name] = new_secret()
            groups["generated"].append(name)
    for name in names:
        default = example.get(name) or compose_defaults.get(name) or ""
        if name in chosen:
            values[name] = chosen[name]
            groups["set"].append(name)
        elif kinds[name] == "secret":
            continue
        elif kinds[name] == "third_party":
            values[name] = ""
            groups["third_party_empty"].append(name)
        elif kinds[name] == "url":
            values[name] = _url_value(name, default, services, values)
            groups["urls" if values[name] else "empty"].append(name)
        elif name in plain_taken:
            values[name] = plain_taken[name]
            groups["from_environment"].append(name)
        else:
            values[name] = default
            groups["defaults" if default else "empty"].append(name)
    if any(secrets_scrub.production_shaped(value) for value in values.values()):          # what is written is checked too, whatever the path it took
        raise Stop(4, "refused: a value has the shape of a live credential; nothing was written")
    lines = ["# local values of a pilot's stack, written by pilot.py env; never commit or copy this file to a lease"]
    lines += ["%s=%s" % (name, _format_value(name, values[name])) for name in sorted(values)]
    _write_private(folder, ENV_FILE, "\n".join(lines) + "\n", args.force)
    _emit({"schema": SCHEMA_ENV, "file": ".deep-qa/%s/%s" % (ENV_FOLDER, ENV_FILE), **{key: sorted(found) for key, found in groups.items()}})
    return 0


# ---------------------------------------------------------------- audit

def _scope_envs(text: str) -> Dict[str, str]:
    """`{target id: env}` of a scope's text, read as the scope file's own data (variables unresolved: only the ids and the envs are used)."""
    try:
        data = scope_yaml.loads(text)
    except scope_yaml.YamlSubsetError:
        return {}
    targets = data.get("targets") if isinstance(data, dict) else None
    found: Dict[str, str] = {}
    for entry in targets if isinstance(targets, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            found[entry["id"]] = str(entry.get("env"))
    return found


def audit_run(run_folder: Path, root: Path, extra_scopes: Sequence[str] = ()) -> Dict[str, Any]:
    """The audit of one run folder as a report: sequence numbers and reason names only."""
    ledger_path = run_folder / "ledger.jsonl"
    result = ledger.verify(ledger_path)
    report: Dict[str, Any] = {"schema": SCHEMA_AUDIT, "run": run_folder.name, "clean": False, "checked": 0, "offending": [], "reasons": {},
                              "chain": {"ok": result.ok, "entries": result.entries, "bad_seq": result.bad_seq}}
    if not result.ok:
        return report
    if result.entries == 0:
        report["reasons"] = {"no-ledger": []}
        return report
    entries = ledger.read(ledger_path)
    texts: Dict[str, str] = {}
    sources = [paths.scope_file(root)] + [Path(os.path.abspath(name)) for name in extra_scopes]
    for index, source in enumerate(sources):
        try:
            raw = importkit.read_plain(source, MAX_SCOPE_BYTES)
        except importkit.Skip:
            if index > 0:
                raise Stop(2, "--scope is not a plain file within %d bytes" % MAX_SCOPE_BYTES) from None
            continue
        texts.setdefault(hashlib.sha256(raw).hexdigest(), raw.decode("utf-8", "replace"))
    envs: Dict[str, Dict[str, str]] = {}
    confirmed: Optional[str] = None
    reasons: Dict[str, List[int]] = {}
    checked = 0

    def flag(reason: str, seq: int) -> None:
        reasons.setdefault(reason, []).append(seq)

    for entry in entries:
        seq = entry.get("seq")
        if entry.get("event") == "scope.confirmed":
            confirmed = entry.get("scope_sha256") if isinstance(entry.get("scope_sha256"), str) else None
            continue
        if entry.get("event") != "action.start" or entry.get("class") == OBSERVE or not _is_int(seq):
            continue
        checked += 1
        target = entry.get("target_id")
        if not isinstance(target, str) or not target:
            flag("no-target", seq)
        elif confirmed is None:
            flag("no-confirmation", seq)
        elif confirmed not in texts:
            flag("scope-unavailable", seq)
        else:
            if confirmed not in envs:
                envs[confirmed] = _scope_envs(texts[confirmed])
            env = envs[confirmed].get(target)
            if env is None:
                flag("unknown-target", seq)
            elif env not in SAFE_ENVS:
                flag("production-target", seq)
    offending = sorted({seq for found in reasons.values() for seq in found})
    report.update(clean=not offending, checked=checked, offending=offending, reasons=reasons)
    return report


def _spawn_remote(argv: List[str]) -> Tuple[int, str]:
    done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=REMOTE_TIMEOUT_S, errors="replace")
    return done.returncode, done.stdout


REMOTE_EXEC: Callable[[List[str]], Tuple[int, str]] = _spawn_remote          # patchable: argv -> (exit code, standard output)


def _remote_report(code: int, out: str, run_id: str) -> Optional[Dict[str, Any]]:
    """The report a lease sent back, rebuilt from the fields this side checks (what the other machine printed is untrusted), or None when it is not one that agrees with its exit code."""
    try:
        got = json.loads(out)
    except (ValueError, RecursionError):
        return None
    if not isinstance(got, dict) or got.get("schema") != SCHEMA_AUDIT or got.get("run") != run_id or not isinstance(got.get("clean"), bool):
        return None
    reasons, offending = got.get("reasons"), got.get("offending")
    chain = got.get("chain")
    if (not isinstance(reasons, dict) or not isinstance(offending, list) or not all(_is_int(n) for n in offending) or not isinstance(chain, dict)
            or not all(isinstance(k, str) and isinstance(v, list) and all(_is_int(n) for n in v) for k, v in reasons.items()) or not _is_int(got.get("checked"))):
        return None
    if (code, got["clean"]) not in ((0, True), (5, False)):
        return None
    return {"schema": SCHEMA_AUDIT, "run": run_id, "clean": got["clean"], "checked": got["checked"], "offending": list(offending),
            "reasons": {k: list(v) for k, v in reasons.items()},
            "chain": {"ok": bool(chain.get("ok")), "entries": chain.get("entries") if _is_int(chain.get("entries")) else None, "bad_seq": chain.get("bad_seq") if _is_int(chain.get("bad_seq")) else None}}


def cmd_audit(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    if args.remote:
        if paths.ID_RE.fullmatch(args.remote) is None:
            raise Stop(2, "invalid lease id")
        if paths.RUN_ID_RE.fullmatch(args.run) is None:
            raise Stop(2, "invalid run id")
        if args.scope or args.dir:
            raise Stop(2, "--remote runs the audit on the lease with the scope and the run it holds: --scope and --dir name local files")
        argv = [sys.executable, str(_HERE / "remote.py"), "--root", str(root), "exec", "--lease", args.remote, "--", "python3", REMOTE_PLUGIN_PATH, "audit", "--run", args.run]
        try:
            code, out = REMOTE_EXEC(argv)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Stop(4, "the audit could not run on the lease: %s" % type(exc).__name__) from None
        report = _remote_report(code, out, args.run)
        if report is None:
            raise Stop(4, "the lease gave no audit report that agrees with its exit code (%d)" % code)
        _emit(dict(report, remote=args.remote))
        return code
    report = audit_run(_run_folder(root, args.run, args.dir), root, args.scope or [])
    _emit(report)
    return 0 if report["clean"] else 5


# ---------------------------------------------------------------- calibrate

def cmd_calibrate(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run = _run_folder(root, args.run, args.dir)
    ledger_path = run / "ledger.jsonl"
    result = ledger.verify(ledger_path)
    if not result.ok or result.entries == 0:
        raise Stop(5, "the ledger does not verify (%s): nothing to calibrate from" % (result.message if not result.ok else "empty"))
    entries = ledger.read(ledger_path)
    started: Dict[int, Tuple[str, str]] = {}
    per: Dict[str, Dict[str, Any]] = {}

    def slot(target: str) -> Dict[str, Any]:
        return per.setdefault(target, {"stamps": [], "backoffs": 0, "backoff_seconds": 0.0, "stages": {}})

    for entry in entries:
        event, seq = entry.get("event"), entry.get("seq")
        if event == "action.start" and _is_int(seq):
            target = entry.get("target_id") if isinstance(entry.get("target_id"), str) and entry.get("target_id") else THIRD_PARTY
            surface = entry.get("surface") if isinstance(entry.get("surface"), str) else "unknown"
            started[seq] = (target, surface)
            found = slot(target)
            when = _epoch(entry.get("ts"))
            if when is not None:
                found["stamps"].append(when)
            stage = found["stages"].setdefault(surface, {"actions": 0, "ended": 0, "duration_s": 0.0})
            stage["actions"] += 1
        elif event == "action.end" and entry.get("start_seq") in started:
            target, surface = started[entry["start_seq"]]
            stage = slot(target)["stages"][surface]
            stage["ended"] += 1
            seconds = entry.get("duration_s")
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds >= 0:
                stage["duration_s"] += seconds
        elif event == "backoff" and isinstance(entry.get("target_id"), str):
            found = slot(entry["target_id"])
            found["backoffs"] += 1
            seconds = entry.get("seconds")
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds >= 0:
                found["backoff_seconds"] += seconds
    targets: Dict[str, Any] = {}
    for target in sorted(per):
        found = per[target]
        stamps = sorted(found["stamps"])
        actions = sum(stage["actions"] for stage in found["stages"].values())
        window = (stamps[-1] - stamps[0]) if stamps else 0
        counts: Dict[int, int] = {}
        for stamp in stamps:
            counts[stamp] = counts.get(stamp, 0) + 1
        targets[target] = {
            "actions": actions, "first_start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamps[0])) if stamps else None, "window_s": window,
            "actions_per_s": round(actions / max(window, 1), 3), "peak_actions_per_s": max(counts.values(), default=0),
            "backoffs": found["backoffs"], "backoff_seconds": round(found["backoff_seconds"], 3),
            "stages": {name: {"actions": s["actions"], "ended": s["ended"], "duration_s": round(s["duration_s"], 3)} for name, s in sorted(found["stages"].items())}}
    try:
        budget = state_mod.budget(run)
    except (ValueError, state_mod.InputError) as exc:
        raise Stop(5, "the run state cannot be read: %s" % exc) from None
    report = {"schema": SCHEMA_CALIBRATION, "run": run.name, "targets": targets, "budget": budget,
              "notes": "actions per second come from whole-second ledger times; backoffs are the 429s the agent reported; HTTP requests per second are not recorded"}
    write_json_atomic(run / "calibration.json", report)
    _emit(report)
    return 0


# ---------------------------------------------------------------- compare

_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)[ \t#]*$")
_LIST_ITEM = re.compile(r"^[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+(.+?)[ \t]*$")
_URL_PATH = re.compile(r"https?://[^\s)>\]\"'`]+")
_BARE_PATH = re.compile(r"(?:^|(?<=[\s(\[`\"'<]))(/[A-Za-z0-9._~%/-]*[A-Za-z0-9_~%-])")
_WORD = re.compile(r"[^\W\d_]{4,}")


def _norm_path(path: str) -> Optional[str]:
    path = re.split(r"[?#]", path, 1)[0].rstrip("/").lower()
    return path if len(path) > 1 and path.startswith("/") else None


def paths_of(text: str) -> Set[str]:
    """The URL paths in a text: those of the URLs, and bare `/segment/...` words."""
    found: Set[str] = set()
    for url in _URL_PATH.findall(text):
        path = _norm_path(urlsplit(url).path)
        if path:
            found.add(path)
    for match in _BARE_PATH.finditer(_URL_PATH.sub(" ", text)):
        path = _norm_path(match.group(1))
        if path:
            found.add(path)
    return found


def words_of(text: str) -> Set[str]:
    return set(_WORD.findall(text.lower()))


def parse_items(text: str) -> List[Tuple[int, str, str]]:
    """`(line, kind, text)` of every heading and list item of a Markdown text, outside code fences. Nothing else of the text is read."""
    items: List[Tuple[int, str, str]] = []
    fence = False
    for number, line in enumerate(text.splitlines(), 1):
        if re.match(r"^ {0,3}(```|~~~)", line):
            fence = not fence
            continue
        if fence:
            continue
        match = _HEADING.match(line)
        if match:
            items.append((number, "heading", match.group(1)))
            continue
        match = _LIST_ITEM.match(line)
        if match:
            items.append((number, "list", match.group(1)))
    return items


def read_baseline(folder: Path) -> List[Dict[str, Any]]:
    """The items of every `.md` file below `folder` (no link is followed, at most `MAX_NOTE_FILES` files, `MAX_NOTE_BYTES` each): `{file, line, kind, text}`."""
    files: List[Path] = []

    def walk(path: Path, depth: int) -> None:
        try:
            with os.scandir(str(path)) as scan:
                entries = sorted(scan, key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False) and depth < MAX_NOTE_DEPTH:
                walk(Path(entry.path), depth + 1)
            elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".md"):
                files.append(Path(entry.path))

    walk(folder, 0)
    items: List[Dict[str, Any]] = []
    total = 0
    for path in files[:MAX_NOTE_FILES]:
        try:
            raw = importkit.read_plain(path, MAX_NOTE_BYTES, base=folder)
        except importkit.Skip:
            continue
        total += len(raw)
        if total > MAX_TOTAL_NOTE_BYTES:
            break
        shown = path.relative_to(folder).as_posix()
        for number, kind, text in parse_items(raw.decode("utf-8", "replace")):
            items.append({"file": shown, "line": number, "kind": kind, "text": text})
    return items


def _run_of(root: Path, path: Path) -> Optional[Path]:
    """The run folder that `path` lies in: the run folder of the project, or a pulled one below `.deep-qa/remote`; None for any other place."""
    try:
        parts = Path(os.path.realpath(str(path))).relative_to(Path(os.path.realpath(str(paths.state_dir(root))))).parts
    except ValueError:
        return None
    base = Path(os.path.realpath(str(paths.state_dir(root))))
    if len(parts) >= 3 and parts[0] == "runs" and paths.RUN_ID_RE.fullmatch(parts[1]):
        return base.joinpath(*parts[:2])
    if len(parts) >= 5 and parts[0] == "remote" and parts[2] == "runs" and paths.RUN_ID_RE.fullmatch(parts[3]):
        return base.joinpath(*parts[:4])
    return None


def _finding_rows(path: Path) -> List[Tuple[str, Dict[str, Any]]]:
    rows: List[Tuple[str, Dict[str, Any]]] = []
    text = _read(path, MAX_FINDINGS_BYTES, "the findings file").decode("utf-8", "replace")
    for number, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            raise Stop(5, "the findings file does not parse at line %d" % number) from None
        if not isinstance(row, dict):
            raise Stop(5, "the findings file holds no object at line %d" % number)
        label = row["id"] if isinstance(row.get("id"), str) else "line %d" % number
        rows.append((importkit.clip(label, 60), row))
    return rows


def cmd_compare(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    findings_path = Path(os.path.abspath(args.findings))
    run = _run_of(root, findings_path)
    out = Path(os.path.abspath(args.out)) if args.out else (findings_path.parent / "compare.json")
    out_run = _run_of(root, out.parent / "x")
    if run is None and not args.out:
        raise Stop(2, "--findings lies in no run folder: give --out inside one")
    if out_run is None or out.name in NO_WRITE_NAMES or out.is_dir():
        raise Stop(2, "--out must be a file of a run folder (never its ledger, findings or plan)")
    baseline = Path(os.path.abspath(args.baseline))
    if not baseline.is_dir() or baseline.is_symlink():
        raise Stop(2, "--baseline is not a folder")
    rows = _finding_rows(findings_path)
    items = read_baseline(baseline)
    for item in items:
        item["paths"], item["words"] = paths_of(item["text"]), words_of(item["text"])
    new: List[Dict[str, Any]] = []
    known: List[Dict[str, Any]] = []
    matched: Set[int] = set()
    for label, row in rows:
        title = row.get("title") if isinstance(row.get("title"), str) else ""
        route = row.get("route") if isinstance(row.get("route"), str) else ""
        where = row.get("location") if isinstance(row.get("location"), dict) else {}
        uri = where.get("uri") if isinstance(where.get("uri"), str) else ""
        wanted = paths_of(route if route.startswith(("/", "http")) else "") | paths_of(uri)
        if route.startswith("/"):
            normal = _norm_path(route)
            wanted |= {normal} if normal else set()
        words = words_of(title + " " + route)
        hits = [index for index, item in enumerate(items) if (wanted & item["paths"]) or len(words & item["words"]) >= 2]
        shown = {"id": label, "title": importkit.clip(title, TITLE_CHARS)}
        if hits:
            matched.update(hits)
            known.append(dict(shown, items=[{"file": items[i]["file"], "line": items[i]["line"], "title": importkit.clip(items[i]["text"], TITLE_CHARS)} for i in hits]))
        else:
            new.append(shown)
    missed = [{"file": item["file"], "line": item["line"], "kind": item["kind"], "title": importkit.clip(item["text"], TITLE_CHARS)}
              for index, item in enumerate(items) if index not in matched]
    report = {"schema": SCHEMA_COMPARE, "counts": {"new": len(new), "known": len(known), "missed": len(missed)}, "new": new, "known": known, "missed": missed}
    write_json_atomic(out, report)
    _emit(report)
    return 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pilot.py", allow_abbrev=False, description="The tools of the pilot protocol: local values, audit, calibration and a comparison with the owner's baseline.")
    parser.add_argument("--root", help="the pilot project (default: the current directory)")
    sub = parser.add_subparsers(dest="command_name", required=True, metavar="COMMAND")

    def add(name: str, func: Callable[..., int], help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_, allow_abbrev=False)
        p.set_defaults(func=func)
        return p

    p = add("env", cmd_env, "write the local values of the pilot's stack to .deep-qa/env/pilot.env (names only on screen)")
    p.add_argument("--compose", required=True, metavar="FILE", help="the project's Compose file (inside the project)")
    p.add_argument("--set", action="append", metavar="NAME=VALUE", help="a value of your own for one name, such as a dev switch (repeatable)")
    p.add_argument("--force", action="store_true", help="replace an existing pilot.env")
    p = add("audit", cmd_audit, "no action above observe on a production target, and a ledger that verifies (exit 5 otherwise)")
    p.add_argument("--run", required=True)
    p.add_argument("--dir", metavar="DIR", help="the run folder, when it is a pulled one, below .deep-qa/remote")
    p.add_argument("--scope", action="append", metavar="FILE", help="a saved text of a scope the run confirmed (repeatable)")
    p.add_argument("--remote", metavar="LEASE", help="run the audit on the lease through remote.py exec")
    p = add("calibrate", cmd_calibrate, "write calibration.json in the run folder: actions per second, backoffs, stage times, budget")
    p.add_argument("--run", required=True)
    p.add_argument("--dir", metavar="DIR", help="the run folder, when it is a pulled one")
    p = add("compare", cmd_compare, "list new, known and missed items against a folder of Markdown notes")
    p.add_argument("--findings", required=True, metavar="FILE", help="the run's findings.jsonl")
    p.add_argument("--baseline", required=True, metavar="DIR", help="the folder of the owner's own reports and notes (read only)")
    p.add_argument("--out", metavar="FILE", help="default: compare.json beside the findings file; always inside a run folder")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
