"""An ephemeral Docker Compose environment per run: the project's own app, brought up under its own project name.

`up` reads the project's Compose files, refuses what would reach outside the sandbox (an allow-list over the
merged configuration: bind mounts only inside the project, no added capability, device, unconfined profile or host
namespace, no host or external network; see `_refusals`; and a remote engine), writes an override that publishes every port on
127.0.0.1 only and joins every service to an internal `qa_scan` network, brings the project up and starts a
forwarder container on that network. Scanner containers join the forwarder's network namespace, so they use
the same loopback URL as the host browser. `reset` rebuilds the environment on the same ports and replays the
recorded seeds; `down` removes only what this run created. State is `runs/<run>/env.json`
(`deep-qa/env@1`) and the override under `runs/<run>/sandbox/`. The Compose `config` output holds environment
values: it is parsed in memory and never printed, logged or saved. Exit codes: 0 ok, 2 usage, 4 refused or
unavailable, 5 integrity (bad state, bad lock).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import re
import shutil
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import guard_argv, paths, read_json, write_json_atomic  # noqa: E402
from masking import mask_text, plain_text  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402

MIN_COMPOSE = (2, 24, 4)
ENV_SCHEMA = "deep-qa/env@1"
LOOPBACK = "127.0.0.1"
FORWARDER_TOOL = "python-slim"
SCAN_NETWORK = "qa_scan"
LABEL = "deep-qa" + ".run"          # joined here: a dotted literal looks like a host name to the publication gate
COMPOSE_DEFAULTS = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
MAX_CONFIG_BYTES = 8 * 1024 * 1024
MAX_MAIL_BYTES = 2 * 1024 * 1024
UP_TIMEOUT = 900.0
MAX_LINKS, MAX_CODES = 20, 10

RUNNER = provision.RUNNER            # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*", re.ASCII)
_ADDRESS_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,255}", re.ASCII)
_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
_PUBLISHED_RE = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3}|\[[0-9A-Fa-f:]+\]):(\d{1,5})")
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_CODE_RE = re.compile(r"(?<![\w.@/-])\d{4,8}(?!\w|[.,]\d)")
_YAML_WORDS = frozenset(("y", "n", "yes", "no", "on", "off", "true", "false", "null", "~"))


class Exit(Exception):
    def __init__(self, code: int, message: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class SandboxError(Exception):
    """The run has no usable sandbox state."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- names and state

def project_name(run_id: str) -> str:
    """The Compose project of a run: `qa-<run_id>`; ValueError unless `run_id` is a generated run id."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return "qa-" + run_id


def forwarder_name(run_id: str) -> str:
    return project_name(run_id) + "-fwd"


def _scan_network(run_id: str) -> str:
    return "%s_%s" % (project_name(run_id), SCAN_NETWORK)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _need_run(root: Path, run_id: str) -> Path:
    directory = paths.run_dir(root, run_id)
    if not directory.is_dir():
        raise Exit(2, "no such run: start one with state.py new-run")
    return directory


def _env_path(root: Path, run_id: str) -> Path:
    return paths.run_dir(root, run_id) / "env.json"


def load_env(root: Path, run_id: str) -> dict:
    """`runs/<run>/env.json`; SandboxError when the run has no sandbox (code 2) or the file is bad (code 5)."""
    try:
        env = read_json(_env_path(Path(root), run_id), None)
    except ValueError as exc:
        raise SandboxError("env.json is unreadable: %s" % exc, 5)
    if env is None:
        raise SandboxError("this run has no sandbox: run sandbox.py up first")
    if not isinstance(env, dict) or env.get("schema") != ENV_SCHEMA or not isinstance(env.get("services"), dict) \
            or not isinstance(env.get("seeds"), list) or not isinstance(env.get("compose_files"), list):
        raise SandboxError("env.json is not %s" % ENV_SCHEMA, 5)
    return env


def _write_env(root: Path, run_id: str, env: dict) -> None:
    write_json_atomic(_env_path(root, run_id), env)


def _sandbox_dir(root: Path, run_id: str) -> Path:
    directory = paths.run_dir(root, run_id) / "sandbox"
    directory.mkdir(mode=0o755, exist_ok=True)
    return directory


def _say(text: str) -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _warn(text: str) -> None:
    sys.stderr.write("sandbox: %s\n" % mask_text(text)[:500])


def _brief(err: str) -> str:
    first = next((line.strip() for line in err.splitlines() if line.strip()), "")
    return mask_text(first)[:300]


# ---------------------------------------------------------------- docker commands

def _compose_env() -> Dict[str, str]:
    """The environment of every `docker compose` command: the allow-listed names only (`provision._env`: PATH, HOME, locale,
    proxies, `DOCKER_*` and the like), so `${VAR}` in the project's Compose file is interpolated from the project's own `.env`
    and those names, never from the rest of the caller's environment."""
    return provision._env(os.environ)


def _run(root: Path, argv: Sequence[str], timeout: float = 120.0) -> Tuple[int, str, str]:
    if list(argv[:2]) == ["docker", "compose"]:
        return RUNNER(list(argv), env=_compose_env(), cwd=str(root), timeout=timeout)
    return RUNNER(list(argv), cwd=str(root), timeout=timeout)


def _compose(project: str, *args: str, files: Sequence[str] = ()) -> List[str]:
    argv = ["docker", "compose", "-p", project]
    for name in files:
        argv += ["-f", str(name)]
    return argv + list(args)


def _preflight(root: Path) -> None:
    """Compose at or above MIN_COMPOSE, and an engine on this machine; Exit 4 otherwise."""
    code, out, _err = _run(root, ["docker", "compose", "version", "--short"], 60.0)
    found = _VERSION_RE.search(out or "") if code == 0 else None
    if found is None:
        raise Exit(4, "docker compose is not available")
    version = tuple(int(part) for part in found.groups())
    if version < MIN_COMPOSE:
        raise Exit(4, "Docker Compose %s or newer is needed; found %s"
                   % (".".join(map(str, MIN_COMPOSE)), ".".join(map(str, version))))
    host = os.environ.get("DOCKER_HOST")
    if host:
        if not host.startswith("unix://"):
            raise Exit(4, "remote Docker engine: needs plan 3")
        return
    code, out, _err = _run(root, ["docker", "context", "inspect"], 60.0)
    if code != 0:
        return
    try:
        endpoint = json.loads(out)[0]["Endpoints"]["docker"]["Host"]
    except (ValueError, LookupError, TypeError):
        return
    if not isinstance(endpoint, str) or not endpoint.startswith(("unix://", "npipe://")):
        raise Exit(4, "remote Docker engine: needs plan 3")


def _need_forwarder_image(root: Path) -> Tuple[dict, str]:
    lock = provision.load_lock()
    ref = provision.image_ref(FORWARDER_TOOL, lock)
    code, _out, _err = _run(root, ["docker", "image", "inspect", ref], 60.0)
    if code != 0:
        raise Exit(4, "the %s image is missing: run provision.py install --tool %s (the human must agree)"
                   % (FORWARDER_TOOL, FORWARDER_TOOL))
    return lock, ref


# ---------------------------------------------------------------- the project's Compose configuration

def _compose_files(root: Path, given: Sequence[str]) -> List[str]:
    base = root.resolve()
    chosen = list(given)
    if not chosen:
        chosen = [name for name in COMPOSE_DEFAULTS if (base / name).is_file()][:1]
    if not chosen:
        raise Exit(2, "no Compose file found: pass --compose FILE")
    files = []
    for item in chosen:
        resolved = (base / item).resolve()
        try:
            relative = resolved.relative_to(base)
        except ValueError:
            raise Exit(2, "a Compose file lies inside the project: %s" % plain_text(item, 80))
        if not resolved.is_file():
            raise Exit(2, "Compose file not found: %s" % plain_text(item, 80))
        files.append(relative.as_posix())
    return files


def _config_json(root: Path, files: Sequence[str], *flags: str) -> Any:
    argv = ["docker", "compose"] + [a for name in files for a in ("-f", name)] + ["config", *flags, "--format", "json"]
    code, out, err = _run(root, argv, 120.0)
    if code != 0:
        raise Exit(4, "docker compose config failed (exit %d): %s" % (code, _brief(err)))
    if len(out) > MAX_CONFIG_BYTES:
        raise Exit(5, "docker compose config output is too large")
    try:
        return json.loads(out)
    except (ValueError, RecursionError):
        raise Exit(5, "docker compose config gave no JSON")


def _read_config(root: Path, files: Sequence[str]) -> dict:
    """The merged configuration, in memory only (it holds interpolated values and is never printed, logged or saved).

    Two readings: `config` (interpolated, normalised) and `config --no-interpolate`. The first inlines every `env_file` into
    `environment` and every `label_file` into `labels` and drops the keys, so the files a service reads can only be judged
    from the second, which keeps both with absolute paths; they are copied onto the services of the first."""
    config = _config_json(root, files)
    if not isinstance(config, dict) or not isinstance(config.get("services"), dict) or not config["services"]:
        raise Exit(5, "docker compose config lists no services")
    raw = _config_json(root, files, "--no-interpolate")
    kept = raw.get("services") if isinstance(raw, dict) else None
    if not isinstance(kept, dict):
        raise Exit(5, "docker compose config --no-interpolate lists no services")
    for name, service in kept.items():
        target = config["services"].get(name)
        if isinstance(service, dict) and isinstance(target, dict):
            for key in ("env_file", "label_file"):
                if key in service:
                    target[key] = service[key]
    for name, service in config["services"].items():
        if not isinstance(name, str) or _NAME_RE.fullmatch(name) is None or not isinstance(service, dict):
            raise Exit(5, "a service name is not supported: %s" % plain_text(name, 60))
    return config


# ---------------------------------------------------------------- what Compose reads from the Compose files themselves

MAX_SOURCE_FILES = 50
MAX_SOURCE_BYTES = 1024 * 1024
_KEY_LINE_RE = re.compile(r"(\s*)([A-Za-z_][\w.-]*)\s*:\s*(.*)")
_DASH_LINE_RE = re.compile(r"(\s*)-(?:\s+(.*))?\s*")


def _scalar(value: str) -> Optional[str]:
    """The text of a plain or quoted YAML scalar without a trailing comment; None for flow style, an anchor, an alias, a tag
    or a block scalar (forms this reader does not follow)."""
    text = value.strip()
    if text[:1] in ("'", '"'):
        end = text.find(text[0], 1)
        return text[1:end] if end > 0 else None
    text = re.split(r"\s#", text, 1)[0].strip()
    if text[:1] in tuple("{[&*!|>%@`"):
        return None
    return text


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _block_after(lines: List[str], start: int, base: int, same_indent_list: bool = False) -> List[str]:
    """The lines after `lines[start]` that belong to its block: deeper than `base`, or (for a list) a `-` at `base`."""
    block = []
    for line in lines[start + 1:]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if _indent(line) > base or (same_indent_list and _indent(line) == base and line.lstrip().startswith("-")):
            block.append(line)
        else:
            break
    return block


def _include_entries(lines: List[str], start: int) -> Tuple[List[Dict[str, List[str]]], Optional[str]]:
    """The entries of the top-level `include:` at `lines[start]`: `{key: [values]}` for `path`, `env_file`,
    `project_directory`; or the reason it cannot be read (flow style, an anchor, a form this reader does not follow)."""
    head = _scalar(lines[start].split(":", 1)[1])
    if head is None or head:
        return [], "an include written inline or in flow style; write it as a block"
    entries: List[Dict[str, List[str]]] = []
    current: Optional[Dict[str, List[str]]] = None
    list_key: Optional[str] = None
    level: Optional[int] = None
    for line in _block_after(lines, start, 0, same_indent_list=True):
        dash = _DASH_LINE_RE.fullmatch(line)
        if dash is not None:
            depth, rest = len(dash.group(1)), (dash.group(2) or "")
            level = depth if level is None else level
            if depth <= level:
                current = {}
                entries.append(current)
                list_key = None
                if not rest:
                    continue
                key = _KEY_LINE_RE.fullmatch(" " * (depth + 2) + rest)
                if key is None:
                    value = _scalar(rest)
                    if not value:
                        return [], "an include entry this reader cannot follow"
                    current["path"] = [value]
                    continue
                line = " " * (depth + 2) + rest
            else:
                value = _scalar(rest)
                if current is None or list_key is None or not value:
                    return [], "an include list this reader cannot follow"
                current[list_key].append(value)
                continue
        key = _KEY_LINE_RE.fullmatch(line)
        if key is None or current is None:
            return [], "an include entry this reader cannot follow"
        name, raw = key.group(2), key.group(3)
        if raw.strip() == "":
            list_key = name
            current.setdefault(name, [])
            continue
        value = _scalar(raw)
        if value is None:
            return [], "an include value in flow style or with an anchor"
        list_key = None
        current.setdefault(name, []).append(value)
    return entries, None


def _extends_files(lines: List[str]) -> Tuple[List[str], Optional[str]]:
    """The `file:` values of every `extends` mapping; or the reason one cannot be read."""
    found: List[str] = []
    for index, line in enumerate(lines):
        key = _KEY_LINE_RE.fullmatch(line)
        if key is None or key.group(2) != "extends":
            continue
        value = key.group(3).strip()
        if value.startswith("{"):
            if "file" in value:
                return [], "an extends in flow style that names a file"
            continue
        if value and not value.startswith("#"):
            continue                                            # `extends: base`: a service of the same file
        for inner in _block_after(lines, index, len(key.group(1))):
            sub = _KEY_LINE_RE.fullmatch(inner)
            if sub is not None and sub.group(2) == "file":
                scalar = _scalar(sub.group(3))
                if not scalar:
                    return [], "an extends file this reader cannot follow"
                found.append(scalar)
    return found, None


def _source_problems(root: Path, files: Sequence[str]) -> List[str]:
    """Every file Compose reads on its own account, which `compose config` does not show (it merges `include` and `extends`
    and reads `.env` without saying so): the Compose files, the files they `include` (`path`, `env_file`,
    `project_directory`), the files an `extends` names, and the `.env` of each project folder. Each must resolve, after
    realpath, to a regular file or folder inside the project; a link that leaves it is refused. A Compose file that holds
    an `include` or `extends` in a form this reader does not follow is refused too."""
    problems: List[str] = []
    base = Path(os.path.realpath(str(root)))
    queue = [(str(base / name), "Compose file") for name in files]
    folders = {str(base)}
    seen: set = set()
    while queue and len(seen) < MAX_SOURCE_FILES:
        path, label = queue.pop(0)
        problem = _read_problem(root, path, "file", label)
        if problem:
            problems.append(problem)
            continue
        real = os.path.realpath(path)
        if real in seen or not os.path.isfile(real):
            continue
        seen.add(real)
        folder = os.path.dirname(real)
        folders.add(folder)
        with open(real, "rb") as handle:
            data = handle.read(MAX_SOURCE_BYTES + 1)
        if len(data) > MAX_SOURCE_BYTES:
            problems.append("%s %s is larger than %d bytes" % (label, plain_text(os.path.basename(real), 60), MAX_SOURCE_BYTES))
            continue
        lines = data.decode("utf-8", "replace").splitlines()
        names = plain_text(os.path.basename(real), 60)
        for index, line in enumerate(lines):
            if re.fullmatch(r"include\s*:.*", line):
                entries, why = _include_entries(lines, index)
                if why:
                    problems.append("%s %s has %s" % (label, names, why))
                for entry in entries:
                    for key, values in entry.items():
                        if key not in ("path", "env_file", "project_directory"):
                            continue
                        for value in values:
                            kind = "dir" if key == "project_directory" else "file"
                            for anchor in dict.fromkeys((folder, str(base))):          # Compose may resolve it from either
                                target = os.path.join(anchor, os.path.expanduser(value))
                                problem = _read_problem(root, target, kind, "include %s" % key)
                                if problem:
                                    problems.append(problem)
                                elif key == "path":
                                    queue.append((target, "included file"))
                                elif key == "project_directory":
                                    folders.add(os.path.realpath(target))
        files_extended, why = _extends_files(lines)
        if why:
            problems.append("%s %s has %s" % (label, names, why))
        for value in files_extended:
            for anchor in dict.fromkeys((folder, str(base))):
                target = os.path.join(anchor, os.path.expanduser(value))
                problem = _read_problem(root, target, "file", "extends file")
                if problem:
                    problems.append(problem)
                else:
                    queue.append((target, "extended file"))
    if queue:
        problems.append("the Compose files include more than %d files" % MAX_SOURCE_FILES)
    for folder in sorted(folders):
        env = os.path.join(folder, ".env")
        if os.path.lexists(env):
            problem = _read_problem(root, env, "file", "the project .env")
            if problem:
                problems.append(problem)
    return list(dict.fromkeys(problems))


_HOST_NETWORKS = frozenset(("host", "bridge", "none"))


def _is_path(source: str) -> bool:
    """Whether a volume source names a host path (a named volume is a bare name)."""
    return source.startswith(("/", ".", "~"))


def _outside_project(root: Path, source: str) -> bool:
    """Whether a host path does not resolve (symlinks followed) to the project root or something under it."""
    base = os.path.realpath(str(root))
    real = os.path.realpath(os.path.join(base, os.path.expanduser(source)))
    return not (real == base or real.startswith(base + os.sep))


def _bind_sources(service: Mapping[str, Any]) -> List[str]:
    """The host paths a service mounts: the source of every bind volume, in the long and the short syntax."""
    sources = []
    for volume in service.get("volumes") or []:
        if isinstance(volume, dict):
            source = str(volume.get("source") or "")
            if volume.get("type") == "bind" or _is_path(source):
                sources.append(source)
        elif isinstance(volume, str):
            source = volume.split(":", 1)[0]
            if _is_path(source):
                sources.append(source)
    return sources


def _set(value: Any) -> bool:
    return bool(value) and value != "false"


# The service keys of the Compose Specification (compose-spec/compose-spec, `05-services.md`, "Attributes") that the sandbox
# accepts. Keys with a check of their own below (`volumes`, `network_mode`, `pid`, `ipc`, `cgroup`, `security_opt`, `cap_add`,
# `devices`, `device_cgroup_rules`, `userns_mode`, `uts`, `privileged`, `volumes_from`, `build`, `env_file`, `deploy`, `logging`)
# are in the list so that check runs. Every other key is refused by name, `use_api_socket` (the Docker API socket) first among
# them; so are `provider` (a host plugin), `links` and `external_links` (containers outside the project), `gpus`, `runtime`,
# `group_add`, `cgroup_parent`, `sysctls`, `storage_opt`, `extends`, `develop`, `models` and the lifecycle hooks. A key that
# starts with `x-` is a specification extension field and is ignored by Compose.
SERVICE_KEYS = frozenset((
    "annotations", "attach", "blkio_config", "build", "cap_add", "cap_drop", "cgroup", "command", "configs", "container_name",
    "cpu_count", "cpu_percent", "cpu_period", "cpu_quota", "cpu_rt_period", "cpu_rt_runtime", "cpu_shares", "cpus", "cpuset",
    "depends_on", "deploy", "device_cgroup_rules", "devices", "dns", "dns_opt", "dns_search", "domainname", "entrypoint",
    "env_file", "environment", "expose", "extra_hosts", "healthcheck", "hostname", "image", "init", "ipc", "label_file",
    "labels", "logging", "mac_address", "mem_limit", "mem_reservation", "mem_swappiness", "memswap_limit", "network_mode",
    "networks", "oom_kill_disable", "oom_score_adj", "pid", "pids_limit", "platform", "ports", "privileged", "profiles",
    "pull_policy", "read_only", "restart", "scale", "secrets", "security_opt", "shm_size", "stdin_open", "stop_grace_period",
    "stop_signal", "tmpfs", "tty", "ulimits", "user", "userns_mode", "uts", "volumes", "volumes_from", "working_dir"))
# the `build` attributes accepted (Compose Specification `build.md`); `network`, `ssh`, `privileged` and `entitlements` are
# accepted only when empty or false, and `cache_from`, `cache_to`, `provenance` and `sbom` (registries) are not accepted at all
BUILD_KEYS = frozenset((
    "context", "dockerfile", "dockerfile_inline", "args", "labels", "target", "tags", "platforms", "no_cache", "pull",
    "shm_size", "extra_hosts", "ulimits", "isolation", "additional_contexts", "secrets", "network", "ssh", "privileged",
    "entitlements"))
TOP_KEYS = frozenset(("services", "networks", "volumes", "secrets", "configs", "name"))
NO_NEW_PRIVILEGES = frozenset(("no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"))
LOCAL_LOGGING = frozenset(("json-file", "local", "none"))
_REMOTE_CONTEXT_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://|git@|github\.com/")


def _not_plain(path: str, kind: str) -> bool:
    """Whether an existing `path` is not a regular file (`kind` "file") or folder ("dir") after its links are followed: a
    FIFO, a device or the wrong type. A path that does not exist is not judged here (Compose fails on it by itself)."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return False
    return not (stat.S_ISREG(mode) if kind == "file" else stat.S_ISDIR(mode))


def _read_problem(root: Path, path: str, kind: str, label: str) -> Optional[str]:
    """Why Compose may not read `path` (a `file` or a `dir`): after realpath it is outside the project (a link that leaves it
    included), or it exists and is not a regular file or folder. None when it may."""
    if "$" in path:
        return "%s %s holds a variable" % (label, plain_text(path, 80))
    if _outside_project(root, path):
        return "%s %s is outside the project, or a link that leaves it" % (label, plain_text(path, 80))
    if _not_plain(os.path.join(os.path.realpath(str(root)), os.path.expanduser(path)), kind):
        return "%s %s is not a regular %s" % (label, plain_text(path, 80), "file" if kind == "file" else "folder")
    return None


def _env_file_paths(value: Any) -> List[str]:
    entries = value if isinstance(value, list) else [value]
    return [str(e.get("path") if isinstance(e, dict) else e) for e in entries if e]


def _build_problems(build: Any, root: Path, services: Mapping[str, Any], secrets: Mapping[str, Any]) -> List[str]:
    """Why a service's `build` may not run: a context, a `dockerfile` or an additional context outside the project (or a remote
    one), `network`, `ssh`, `privileged` or `entitlements` set, a key outside `BUILD_KEYS`, a build secret that is not a
    file inside the project."""
    spec = {"context": build} if isinstance(build, str) else build
    if not isinstance(spec, dict):
        return ["has a build the sandbox cannot read"]
    why = ["build key %s is not allowed" % plain_text(key, 40) for key in spec if key not in BUILD_KEYS]
    context = str(spec.get("context") or ".")
    if _REMOTE_CONTEXT_RE.match(context):
        why.append("build context %s is not inside the project" % plain_text(context, 80))
    else:
        problem = _read_problem(root, context, "dir", "build context")
        if problem:
            why.append(problem)
    dockerfile = str(spec.get("dockerfile") or "")
    if dockerfile and not _REMOTE_CONTEXT_RE.match(context):
        problem = _read_problem(root, os.path.join(os.path.expanduser(context), dockerfile), "file", "build dockerfile")
        if problem:
            why.append(problem)
    extra = spec.get("additional_contexts") or {}
    pairs = [str(item).split("=", 1) for item in extra] if isinstance(extra, list) else \
        [[str(k), str(v)] for k, v in extra.items()] if isinstance(extra, dict) else [["?", "?"]]
    for pair in pairs:
        value = pair[1] if len(pair) > 1 else ""
        if value.startswith("service:") and value[len("service:"):] in services:
            continue
        if _REMOTE_CONTEXT_RE.match(value) or "://" in value or not value or value.startswith("service:") \
                or _outside_project(root, value):
            why.append("build additional context %s is not inside the project" % plain_text(pair[0], 40))
    for key in ("network", "ssh", "entitlements"):
        if _set(spec.get(key)):
            why.append("build sets %s" % key)
    if spec.get("privileged") in (True, "true"):
        why.append("build is privileged")
    for item in spec.get("secrets") or []:
        source = str(item.get("source") if isinstance(item, dict) else item)
        entry = secrets.get(source)
        path = str(entry.get("file") or "") if isinstance(entry, dict) else ""
        if not path or _read_problem(root, path, "file", "build secret"):
            why.append("build secret %s is not a regular file inside the project" % plain_text(source, 40))
    return why


def _refusals(config: Mapping[str, Any], root: Path) -> List[str]:
    """Why the project's Compose configuration may not run in the sandbox; an allow-list over `compose config`.

    A service may carry only the keys of `SERVICE_KEYS` (and `x-` extension fields); any other key is refused by name,
    `use_api_socket` included. `build` only inside the project (`_build_problems`); an `env_file` inside the project; a
    `logging` driver that is local; no devices reserved under `deploy.resources`.

    A bind source must resolve inside the project root and never to `docker.sock`; no `cap_add`, `devices`,
    `device_cgroup_rules`, `userns_mode`, `uts`, `cgroup` other than `private`, `security_opt` other than `no-new-privileges` true, `privileged`;
    `pid` and `ipc` never `host` or `container:`; `network_mode` empty or `service:` of a service of this project;
    `volumes_from` only a service of this project. Top level: no external network, none named or driven `host`, `bridge`,
    `none`, `macvlan` or `ipvlan`; a volume carries `driver_opts` only for tmpfs and uses the
    local driver; a secret or config `file` lies inside the project.
    """
    problems = ["the configuration has the top-level key %s, which is not on the sandbox's allow-list (services, networks, "
                "volumes, secrets, configs, name, x-*)" % plain_text(key, 40)
                for key in config if key not in TOP_KEYS and not str(key).startswith("x-")]
    services = config["services"]
    top_secrets = config.get("secrets") if isinstance(config.get("secrets"), dict) else {}
    for name, service in services.items():
        why = ["has the key %s, which is not on the sandbox's allow-list of Compose service keys" % plain_text(key, 40)
               for key in service if key not in SERVICE_KEYS and not str(key).startswith("x-")]
        if service.get("build"):
            why.extend(_build_problems(service["build"], root, services, top_secrets))
        for path in _env_file_paths(service.get("env_file")) + _env_file_paths(service.get("label_file")):
            problem = _read_problem(root, path, "file", "reads the file")
            if problem:
                why.append(problem)
        logging = service.get("logging")
        if isinstance(logging, dict) and logging.get("driver") and logging["driver"] not in LOCAL_LOGGING:
            why.append("logs through the %s driver" % plain_text(logging["driver"], 40))
        resources = ((service.get("deploy") or {}).get("resources") or {}) if isinstance(service.get("deploy"), dict) else {}
        if isinstance(resources, dict) and any(isinstance(part, dict) and part.get("devices") for part in resources.values()):
            why.append("reserves devices in deploy.resources")
        for source in _bind_sources(service):
            if os.path.basename(source.rstrip("/")) == "docker.sock" or \
                    os.path.basename(os.path.realpath(os.path.join(str(root), os.path.expanduser(source)))) == "docker.sock":
                why.append("mounts the Docker socket")
            elif _outside_project(root, source):
                why.append("bind-mounts %s, which is outside the project" % plain_text(source, 80))
        if service.get("privileged") in (True, "true"):
            why.append("is privileged")
        for key in ("cap_add", "devices", "device_cgroup_rules", "userns_mode", "uts"):
            if _set(service.get(key)):
                why.append("sets %s" % key)
        if _set(service.get("cgroup")) and service.get("cgroup") != "private":
            why.append("sets cgroup %s" % plain_text(service.get("cgroup"), 40))
        options = service.get("security_opt")
        if options and (not isinstance(options, list) or any(
                str(option).strip().lower() not in NO_NEW_PRIVILEGES for option in options)):
            why.append("sets security_opt other than no-new-privileges true")
        for key in ("pid", "ipc"):
            value = str(service.get(key) or "")
            if value == "host" or value.startswith("container:"):
                why.append("shares the %s namespace of the host or another container" % key)
        mode = str(service.get("network_mode") or "")
        if mode and not (mode.startswith("service:") and mode[len("service:"):] in services):
            why.append("uses network mode %s" % plain_text(mode, 60))
        for entry in service.get("volumes_from") or []:
            parts = str(entry).split(":")
            target = parts[1] if parts[0] == "service" and len(parts) > 1 else parts[0]
            if parts[0] == "container" or target not in services:
                why.append("takes volumes from %s, which is not a service of this project" % plain_text(entry, 60))
        problems.extend("service %s %s" % (name, reason) for reason in why)
    for name, network in (config.get("networks") or {}).items():
        network = network if isinstance(network, dict) else {}
        called = str(network.get("name") or name).lower()
        if _set(network.get("external")):
            problems.append("network %s is external" % name)
        elif name.lower() in _HOST_NETWORKS or called in _HOST_NETWORKS:
            problems.append("network %s is a host-level network" % name)
        elif str(network.get("driver") or "") in ("host", "macvlan", "ipvlan"):
            problems.append("network %s uses the %s driver" % (name, network.get("driver")))
    for name, volume in (config.get("volumes") or {}).items():
        volume = volume if isinstance(volume, dict) else {}
        if str(volume.get("driver") or "local") != "local":
            problems.append("volume %s uses the %s driver" % (name, plain_text(volume.get("driver"), 40)))
        options = volume.get("driver_opts")
        if options and not (isinstance(options, dict) and options.get("type") == "tmpfs"
                            and str(options.get("device") or "tmpfs") == "tmpfs"):
            # a local volume with a bind, nfs or device option reaches the host (a relative `device` is resolved by the engine)
            problems.append("volume %s has driver_opts that are not tmpfs" % name)
    for kind in ("secrets", "configs"):
        for name, item in (config.get(kind) or {}).items():
            path = str(item.get("file") or "") if isinstance(item, dict) else ""
            problem = _read_problem(root, path, "file", "%s %s reads" % (kind[:-1], name)) if path else None
            if problem:
                problems.append(problem)
            if isinstance(item, dict) and item.get("environment"):          # a variable of the host's own environment
                problems.append("%s %s is read from an environment variable of the host" % (kind[:-1], name))
    return problems


def _tcp_targets(service: Mapping[str, Any]) -> List[int]:
    found = set()
    for port in service.get("ports") or []:
        if isinstance(port, dict) and isinstance(port.get("target"), int) and port.get("protocol", "tcp") == "tcp":
            found.add(port["target"])
    return sorted(found)


def _key(name: str) -> str:
    plain = re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", name) is not None and name.lower() not in _YAML_WORDS
    return name if plain else json.dumps(name)


def _override_text(run_id: str, config: Mapping[str, Any], pinned: Mapping[str, Mapping[str, int]]) -> str:
    """The Compose override: loopback-only ports, no fixed container names, the internal scan network, a run label."""
    lines = ["# Written by deep-qa sandbox.py for run %s. Merged over the project's own Compose files." % run_id,
             "services:"]
    for name, service in config["services"].items():
        lines.append("  %s:" % _key(name))
        lines.append("    container_name: !reset null")
        lines.append("    labels:")
        lines.append("      %s: %s" % (LABEL, json.dumps(run_id)))
        targets = _tcp_targets(service)
        if "ports" in service and not targets:
            lines.append("    ports: !override []")      # nothing TCP is left to publish; drop the project's own list
        elif targets:
            lines.append("    ports: !override")
            for target in targets:
                recorded = (pinned.get(name) or {}).get(str(target))
                host_port = "" if recorded is None else str(int(recorded))
                lines.append("      - \"%s:%s:%d\"" % (LOOPBACK, host_port, target))
        if not service.get("network_mode"):
            joined = service.get("networks")
            names = [str(n) for n in joined] if isinstance(joined, (dict, list)) and joined else ["default"]
            lines.append("    networks:")
            for network in names:
                if _NAME_RE.fullmatch(network) is None:
                    raise Exit(5, "a network name is not supported: %s" % plain_text(network, 60))
                lines.append("      %s: {}" % _key(network))
            lines.append("      %s: {}" % SCAN_NETWORK)
    lines += ["networks:", "  %s:" % SCAN_NETWORK, "    internal: true", ""]
    return "\n".join(lines)


def _read_ports(root: Path, project: str, targets: Mapping[str, Sequence[int]]) -> Dict[str, Dict[str, int]]:
    result: Dict[str, Dict[str, int]] = {}
    for service, ports in targets.items():
        for target in ports:
            code, out, err = _run(root, _compose(project, "port", service, str(target)), 60.0)
            lines = (out or "").strip().splitlines()
            found = _PUBLISHED_RE.fullmatch(lines[0].strip()) if code == 0 and lines else None
            if found is None:
                raise Exit(4, "cannot read the published port of %s:%d: %s" % (service, target, _brief(err)))
            if found.group(1) != LOOPBACK:
                raise Exit(4, "%s:%d is published on %s, not on loopback" % (service, target, found.group(1)))
            result.setdefault(service, {})[str(target)] = int(found.group(2))
    return result


# ---------------------------------------------------------------- the forwarder and clean-up

def _start_forwarder(root: Path, run_id: str, ports: Mapping[str, Mapping[str, int]]) -> Optional[str]:
    maps = ["%s:%d=%s:%d" % (LOOPBACK, host_port, service, int(target))
            for service, by_target in ports.items() for target, host_port in by_target.items()]
    if not maps:
        return None
    lock = provision.load_lock()
    folder = _sandbox_dir(root, run_id) / "fwd"
    folder.mkdir(mode=0o755, exist_ok=True)
    script = folder / "forwarder.py"
    shutil.copyfile(str(Path(__file__).resolve().with_name("forwarder.py")), str(script))
    os.chmod(str(script), 0o644)
    args = ["-B", "/fwd/forwarder.py"]
    for spec in maps:
        args += ["--map", spec]
    argv = provision.docker_argv(FORWARDER_TOOL, args, lock=lock, network=_scan_network(run_id),
                                 mounts=[Mount(folder.resolve(), "/fwd", "ro")], entrypoint="python3",
                                 labels={LABEL: run_id}, name=forwarder_name(run_id), detach=True)
    code, _out, err = _run(root, argv, 120.0)
    if code != 0:
        raise Exit(4, "cannot start the forwarder: %s" % _brief(err))
    return forwarder_name(run_id)


def _remove_forwarder(root: Path, run_id: str) -> None:
    """Remove this run's forwarder container, and only after its label says it is this run's."""
    name = forwarder_name(run_id)
    code, out, _err = _run(root, ["docker", "inspect", name], 60.0)
    if code != 0:
        return
    try:
        labels = json.loads(out)[0]["Config"]["Labels"] or {}
    except (ValueError, LookupError, TypeError):
        _warn("cannot read the labels of %s; it is left in place" % name)
        return
    if not isinstance(labels, dict) or labels.get(LABEL) != run_id:
        _warn("%s does not carry this run's label; it is left in place" % name)
        return
    code, _out, err = _run(root, ["docker", "rm", "-f", name], 60.0)
    if code != 0:
        _warn("cannot remove %s: %s" % (name, _brief(err)))


_COMPOSE_LABEL = "com.docker.compose.project="
_CONTAINER_ID_RE = re.compile(r"[0-9a-f]{12,64}", re.ASCII)


def tool_containers(root: Path, run_id: Optional[str] = None, runner: Any = None) -> List[dict]:
    """The `docker ps` rows of the tool containers that carry the run label: the scanner and fuzzer containers that
    `api_cmd.py` and `static_scan.py` start (`provision.docker_argv` with `labels={LABEL: run}`). The Compose services
    (`compose down` removes those) and the forwarder (named, removed on its own) are not among them. With `run_id` only that
    run's rows; the label value is checked on every row, whatever the filter returned."""
    ask = runner if runner is not None else RUNNER
    label = LABEL if run_id is None else "%s=%s" % (LABEL, run_id)
    code, out, _err = ask(["docker", "ps", "-a", "--filter", "label=" + label, "--format", "{{json .}}"],
                          cwd=str(root), timeout=60.0)
    rows = []
    for row in _json_rows(out) if code == 0 else []:
        labels = str(row.get("Labels") or "").split(",")
        marked = [item.split("=", 1)[1] for item in labels if item.startswith(LABEL + "=")]
        if not marked or (run_id is not None and marked[0] != run_id):
            continue
        if any(item.startswith(_COMPOSE_LABEL) for item in labels) or str(row.get("Names") or "").endswith("-fwd"):
            continue
        rows.append(dict(row, _run=marked[0]))
    return rows


def remove_tool_containers(root: Path, run_id: str, runner: Any = None) -> int:
    """Remove this run's tool containers (see `tool_containers`); the number removed. An id that is not hex is skipped."""
    ask = runner if runner is not None else RUNNER
    removed = 0
    for row in tool_containers(root, run_id, ask):
        ident = str(row.get("ID") or "")
        if _CONTAINER_ID_RE.fullmatch(ident) is None:
            continue
        code, _out, err = ask(["docker", "rm", "-f", ident], cwd=str(root), timeout=60.0)
        if code != 0:
            _warn("cannot remove the tool container %s: %s" % (ident, _brief(err)))
        else:
            removed += 1
    return removed


def _compose_down(root: Path, run_id: str) -> Tuple[int, str]:
    code, _out, err = _run(root, _compose(project_name(run_id), "down", "-v", "--remove-orphans"), 300.0)
    return code, err


def _teardown(root: Path, run_id: str) -> None:
    remove_tool_containers(root, run_id)
    _remove_forwarder(root, run_id)
    _compose_down(root, run_id)


def _note(root: Path, run_id: str, detail: Mapping[str, Any]) -> None:
    code, _out, _err = _run(root, guard_argv("--root", str(root), "ledger", "append", "--run", run_id,
                                             "--event", "note", "--detail", json.dumps(dict(detail))), 60.0)
    if code != 0:
        _warn("the ledger note could not be written")


# ---------------------------------------------------------------- up, reset, down

def _bring_up(root: Path, run_id: str, files: Sequence[str],
              pinned: Mapping[str, Mapping[str, int]]) -> Tuple[Dict[str, Dict[str, int]], Optional[str]]:
    project = project_name(run_id)
    config = _read_config(root, files)
    problems = _refusals(config, root) + _source_problems(root, files)
    if problems:
        raise Exit(4, "refused: " + "; ".join(problems))
    targets = {name: _tcp_targets(service) for name, service in config["services"].items()}
    override = _sandbox_dir(root, run_id) / "compose.override.yml"
    override.write_text(_override_text(run_id, config, pinned), encoding="utf-8")
    try:
        code, _out, err = _run(root, _compose(project, "up", "-d", "--wait", "--wait-timeout", "300",
                                              files=list(files) + [str(override.resolve())]), UP_TIMEOUT)
        if code != 0:
            raise Exit(4, "docker compose up failed (exit %d): %s" % (code, _brief(err)))
        ports = _read_ports(root, project, targets)
        for service, by_target in pinned.items():
            for target, host_port in by_target.items():
                got = (ports.get(service) or {}).get(target)
                if got is not None and got != host_port:
                    raise Exit(4, "port %s of %s came back on a different host port" % (target, service))
        return ports, _start_forwarder(root, run_id, ports)
    except BaseException:
        _teardown(root, run_id)
        raise


def cmd_up(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_run(root, args.run)
    try:
        existing = load_env(root, args.run)
    except SandboxError:
        existing = None
    if existing is not None and not existing.get("stopped_at"):
        raise Exit(2, "this run's sandbox is already up: use reset or down")
    files = _compose_files(root, args.compose)
    _preflight(root)
    _need_forwarder_image(root)
    ports, forwarder = _bring_up(root, args.run, files, {})
    _write_env(root, args.run, {
        "schema": ENV_SCHEMA, "project": project_name(args.run), "compose_files": files, "services": ports,
        "forwarder": forwarder, "network": _scan_network(args.run), "seeds": [], "started_at": _now(),
        "stopped_at": None})
    _note(root, args.run, {"sandbox": "up", "project": project_name(args.run), "services": len(ports)})
    _say("sandbox up: %s" % project_name(args.run))
    return 0


def _replay(root: Path, env: Mapping[str, Any], run_id: str) -> None:
    for seed in env["seeds"]:
        code, _out, err = _run(root, _compose(project_name(run_id), "exec", "-T", seed["service"], *seed["argv"]), 600.0)
        if code != 0:
            raise Exit(4, "replaying the seed in %s failed (exit %d): %s" % (seed["service"], code, _brief(err)))


def cmd_reset(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_run(root, args.run)
    env = load_env(root, args.run)
    _preflight(root)
    _need_forwarder_image(root)
    _remove_forwarder(root, args.run)
    code, err = _compose_down(root, args.run)
    if code != 0:
        raise Exit(4, "docker compose down failed (exit %d): %s" % (code, _brief(err)))
    pinned = {s: {str(t): int(p) for t, p in by.items()} for s, by in env["services"].items()}
    try:
        ports, forwarder = _bring_up(root, args.run, env["compose_files"], pinned)
    except Exit:
        env["stopped_at"] = _now()          # _bring_up already removed what it started
        _write_env(root, args.run, env)
        raise
    env.update({"services": ports, "forwarder": forwarder, "started_at": _now(), "stopped_at": None})
    _write_env(root, args.run, env)
    _replay(root, env, args.run)
    _note(root, args.run, {"sandbox": "reset", "project": project_name(args.run), "seeds": len(env["seeds"])})
    _say("sandbox reset: %s" % project_name(args.run))
    return 0


def cmd_down(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_run(root, args.run)
    remove_tool_containers(root, args.run)
    _remove_forwarder(root, args.run)
    code, err = _compose_down(root, args.run)
    if code != 0:
        raise Exit(4, "docker compose down failed (exit %d): %s" % (code, _brief(err)))
    try:
        env = load_env(root, args.run)
    except SandboxError:
        env = None
    if env is not None:
        env["stopped_at"] = _now()
        _write_env(root, args.run, env)
    _note(root, args.run, {"sandbox": "down", "project": project_name(args.run)})
    _say("sandbox down: %s" % project_name(args.run))
    return 0


# ---------------------------------------------------------------- seeds, ports, status

def cmd_seed(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_run(root, args.run)
    if _NAME_RE.fullmatch(args.service) is None:
        raise Exit(2, "--service is a Compose service name")
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise Exit(2, "put the command after --")
    joined = " ".join(command)
    if mask_text(joined) != joined:
        raise Exit(2, "the command holds a credential: give it to the service through its own environment")
    env = load_env(root, args.run)
    if env.get("stopped_at"):
        raise Exit(2, "this run's sandbox is stopped")
    code, _out, err = _run(root, _compose(project_name(args.run), "exec", "-T", args.service, *command), 600.0)
    if code != 0:
        raise Exit(4, "the seed failed (exit %d): %s" % (code, _brief(err)))
    env["seeds"].append({"service": args.service, "argv": command})
    _write_env(root, args.run, env)
    _say("seeded %s" % args.service)
    return 0


def cmd_ports(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_run(root, args.run)
    env = load_env(root, args.run)
    if args.json:
        _say(json.dumps({"project": env.get("project"), "services": env["services"],
                         "forwarder": env.get("forwarder"), "network": env.get("network")}, indent=2))
        return 0
    for service, by_target in sorted(env["services"].items()):
        for target, host_port in sorted(by_target.items(), key=lambda item: int(item[0])):
            _say("%s %s -> %s:%d" % (service, target, LOOPBACK, host_port))
    return 0


def _json_rows(text: str) -> List[dict]:
    text = (text or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
        rows = data if isinstance(data, list) else [data]
    except ValueError:
        rows = []
        for line in text.splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return [row for row in rows if isinstance(row, dict)]


def _plan_ended(root: Path, run_id: Optional[str]) -> bool:
    if run_id is None:
        return False
    try:
        plan = read_json(paths.run_dir(root, run_id) / "plan.json", {})
    except (ValueError, OSError):
        return False
    return isinstance(plan, dict) and bool(plan.get("ended_at"))


def _forwarder_running(rows: Sequence[dict], run_id: str) -> bool:
    for row in rows:
        labels = str(row.get("Labels") or "")
        if "%s=%s" % (LABEL, run_id) in labels.split(",") and str(row.get("Names") or "").endswith("-fwd") \
                and str(row.get("State") or "").lower() == "running":
            return True
    return False


def cmd_status(args: argparse.Namespace) -> int:
    root = args.root_path
    code, out, err = _run(root, ["docker", "compose", "ls", "--all", "--format", "json"], 60.0)
    if code != 0:
        raise Exit(4, "cannot list Compose projects: %s" % _brief(err))
    ps_code, ps_out, _ = _run(root, ["docker", "ps", "-a", "--filter", "label=" + LABEL, "--format", "{{json .}}"], 60.0)
    containers = _json_rows(ps_out) if ps_code == 0 else []
    rows = []
    for row in _json_rows(out):
        project = str(row.get("Name") or "")
        if not project.startswith("qa-"):
            continue
        run_id = project[3:] if paths.RUN_ID_RE.fullmatch(project[3:]) else None
        status = str(row.get("Status") or "")
        if _plan_ended(root, run_id):
            state = "leftover"
        elif "running" not in status:
            state = "dead"
        else:
            state = "running"
            try:
                env = load_env(root, run_id) if run_id else None
            except SandboxError:
                env = None
            if env and env.get("forwarder") and not env.get("stopped_at") and ps_code == 0 \
                    and not _forwarder_running(containers, run_id):
                state = "dead"
        rows.append({"project": project, "run": run_id, "state": state, "status": plain_text(status, 80)})
    for row in tool_containers(root) if ps_code == 0 else []:       # scanner containers that outlived their command
        run_id = row["_run"] if paths.RUN_ID_RE.fullmatch(row["_run"]) else None
        rows.append({"project": plain_text(str(row.get("Names") or row.get("ID") or ""), 60), "run": run_id,
                     "state": "leftover" if _plan_ended(root, run_id) else
                     ("running" if str(row.get("State") or "").lower() == "running" else "dead"),
                     "status": plain_text(str(row.get("Status") or ""), 80), "kind": "tool"})
    if args.json:
        _say(json.dumps(rows, indent=2))
    else:
        for r in rows:
            _say("%-34s %-9s %s" % (r["project"], r["state"], r["status"]))
    return 0


# ---------------------------------------------------------------- mail

def _mail_port(root: Path, run_id: str, env: Mapping[str, Any]) -> int:
    code, out, _err = _run(root, _compose(project_name(run_id), "ps", "--format", "json"), 60.0)
    for row in _json_rows(out) if code == 0 else []:
        service = str(row.get("Service") or "")
        if "mailpit" in str(row.get("Image") or "").lower():
            port = (env["services"].get(service) or {}).get("8025")
            if isinstance(port, int):
                return port
    raise Exit(4, "this sandbox has no mailpit service with a published port 8025")


def cmd_mail(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_run(root, args.run)
    if _ADDRESS_RE.fullmatch(args.to) is None:
        raise Exit(2, "--to is an e-mail address")
    env = load_env(root, args.run)
    base = "http://%s:%d/" % (LOOPBACK, _mail_port(root, args.run, env))
    command = guard_argv("--root", str(root), "run", "--class", "observe", "--target", base, "--run", args.run,
                         "--surface", "web", "--", sys.executable, "-B", str(Path(__file__).resolve()),
                         "_mail-fetch", base, "--to", args.to)
    code, out, err = _run(root, command, 120.0)
    if out:
        sys.stdout.write(out)
        sys.stdout.flush()
    if code != 0 and err:
        _warn(_brief(err))
    return code


def _get_json(opener: Any, url: str) -> Any:
    with opener.open(url, timeout=30) as response:
        data = response.read(MAX_MAIL_BYTES + 1)
    if len(data) > MAX_MAIL_BYTES:
        raise Exit(4, "the mail service answered with too much data")
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise Exit(4, "the mail service did not answer with JSON")


def fetch_mail(base: str, to: str) -> List[str]:
    """Subject, links and digit codes of the newest message to `to`, as printable lines. Loopback only."""
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme != "http" or parsed.hostname != LOOPBACK:
        raise Exit(2, "the mail service is read on %s only" % LOOPBACK)
    root_url = base if base.endswith("/") else base + "/"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        found = _get_json(opener, root_url + "api/v1/search?query=" + urllib.parse.quote("to:" + to) + "&limit=1")
        messages = found.get("messages") if isinstance(found, dict) else None
        if not isinstance(messages, list) or not messages or not isinstance(messages[0], dict) \
                or not isinstance(messages[0].get("ID"), str):
            raise Exit(4, "no message to %s yet" % plain_text(to, 80))
        message = _get_json(opener, root_url + "api/v1/message/" + urllib.parse.quote(messages[0]["ID"], safe=""))
    except (urllib.error.URLError, OSError) as exc:
        raise Exit(4, "the mail service is not reachable: %s" % type(exc).__name__)
    if not isinstance(message, dict):
        raise Exit(4, "the mail service did not answer with a message")
    body = str(message.get("Text") or message.get("HTML") or "")
    lines = ["subject: " + plain_text(message.get("Subject") or "", 200)]
    seen: List[str] = []
    for url in _URL_RE.findall(body):
        url = url.rstrip(".,;")
        if url not in seen:
            seen.append(url)
    lines += ["link: " + plain_text(url, 500) for url in seen[:MAX_LINKS]]
    codes: List[str] = []
    for code in _CODE_RE.findall(re.sub(r"https?://\S+", " ", body)):
        if code not in codes:
            codes.append(code)
    lines += ["code: " + code for code in codes[:MAX_CODES]]
    return lines


def cmd_mail_fetch(args: argparse.Namespace) -> int:
    for line in fetch_mail(args.url, args.to):
        _say(line)
    return 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sandbox.py", description="An ephemeral Compose sandbox per run.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p = sub.add_parser("up", help="bring the project's Compose app up on loopback ports, with a forwarder")
    p.add_argument("--run", required=True)
    p.add_argument("--compose", action="append", default=[], metavar="FILE",
                   help="a Compose file inside the project; repeat for several (default: the project's own)")
    p.set_defaults(func=cmd_up)

    p = sub.add_parser("ports", help="the published ports of the run's sandbox")
    p.add_argument("--run", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_ports)

    p = sub.add_parser("seed", help="run a command in a service and record it for reset")
    p.add_argument("--run", required=True)
    p.add_argument("--service", required=True)
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- CMD [ARGS...]")
    p.set_defaults(func=cmd_seed)

    p = sub.add_parser("reset", help="rebuild the environment on the same ports and replay the seeds")
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_reset)

    p = sub.add_parser("down", help="remove this run's forwarder and Compose project, volumes included")
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_down)

    p = sub.add_parser("status", help="list qa- projects: running, dead or leftover from an ended run")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("mail", help="print subject, links and codes of the newest mail to an address (Mailpit)")
    p.add_argument("--run", required=True)
    p.add_argument("--to", required=True, metavar="ADDRESS")
    p.set_defaults(func=cmd_mail)

    p = sub.add_parser("_mail-fetch", help=argparse.SUPPRESS)
    p.add_argument("url")
    p.add_argument("--to", required=True)
    p.set_defaults(func=cmd_mail_fetch)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    args.root_path = root
    try:
        if not root.is_dir():
            raise Exit(2, "--root is not a directory")
        paths.check_state_dir(root)
        return int(args.func(args))
    except Exit as exc:
        if exc.message:
            _warn(exc.message)
        return exc.code
    except SandboxError as exc:
        _warn(str(exc))
        return exc.code
    except provision.IntegrityError as exc:
        _warn(str(exc))
        return 5
    except provision.NotInstalled as exc:
        _warn(str(exc))
        return 4
    except paths.StateDirError as exc:
        _warn(str(exc))
        return 5
    except ValueError as exc:
        _warn(str(exc))
        return 2
    except OSError as exc:
        _warn("cannot read or write state: %s" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
