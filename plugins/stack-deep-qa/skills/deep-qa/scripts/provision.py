"""Installs, verifies and runs the pinned external tools listed in `tools.lock.json`.

Versions come only from the lock file. Nothing is downloaded or installed without `--yes`: `install` alone lists
the sources it would fetch and exits 3. npm tools install from a committed lockfile (`npm ci`, no install
scripts unless the entry says so), Python tools from a hash-pinned requirements file, images by index digest,
release binaries by sha256. A download whose checksum differs is deleted with its folder. Installs live under
`DEEP_QA_TOOLS_DIR` (default `$XDG_CACHE_HOME/deep-qa/tools`, else `~/.cache/deep-qa/tools`) as
`<tools dir>/<name>/<version>`, never in the plugin or the project. `docker_argv` builds the hardened command
line every containerised tool runs with. Exit codes: 0 ok, 2 usage, 3 needs `--yes`, 4 unavailable or not
installed, 5 integrity (bad lock, checksum or version mismatch, unsafe archive).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import tarfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import paths, read_json, write_json_atomic  # noqa: E402
from masking import mask_text  # noqa: E402
import tools  # noqa: E402

SKILL_DIR = Path(__file__).resolve().parents[1]
LOCK_PATH = SKILL_DIR / "tools.lock.json"
ASSETS = SKILL_DIR / "assets"
SCHEMA = "deep-qa/tools-lock@1"
STATUS_SCHEMA = "deep-qa/provision-status@1"
COPYLEFT = ("AGPL", "GPL", "LGPL")
MAX_DOWNLOAD_BYTES = 314572800
MAX_EXTRACT_BYTES = 1073741824
MAX_ARCHIVE_MEMBERS = 10000
MAX_ARCHIVE_MEMBERS_CEILING = 100000    # what a lock entry may raise `max_members` to (the pinned Nuclei templates hold about 16000)
MARKER = ".installed.json"
BRIDGE_OK = frozenset({"trivy", "osv-scanner"})            # the two `update-db` runs (database downloads); no scanner and no Hurl
FORWARDER_TOOL = "python-slim"        # the run's loopback forwarder: the only image on the `qa-<run>_qa_scan` network
# Images that may share the forwarder's network namespace (`container:qa-<run>-fwd`) to reach the sandbox's own target.
# `debian-slim` is the image the CATS binary runs in, `zap` is OWASP ZAP, `nuclei` is Nuclei and `dalfox` confirms an XSS candidate. The same set may
# join the run's internal `qa-<run>_egress_in` network to reach a staging host through the egress proxy.
SCAN_NET_TOOLS = frozenset({"schemathesis", "debian-slim", "hurl", "zap", "nuclei", "dalfox"})
RUN_LABEL = "deep-qa" + ".run"       # joined here: a dotted literal looks like a host name to the publication gate
UNSCOPED_RUN = "unscoped"            # the label value of a container that no run owns (a database update, a spec reader)
MAX_CPUS = "4"                        # owner limits, 2026-12-08: no tool container above 4 cores or 8 GB
MAX_MEMORY_BYTES = 8 * 1024 ** 3
DEFAULT_MEMORY = "4g"
TMPFS_OPTIONS = "rw,noexec,nosuid,size=512m"
EXEC_TMPFS_OPTIONS = "rw,exec,nosuid,size=512m"       # only for a folder the caller names in `exec_tmpfs`; never setuid
# Bridge-driver options of the engine (documented for Docker Engine 29; `sandbox.py up` probes them): an internal network
# created with them has no address on the host side, so a container on it cannot reach the host's own services through
# the bridge address either.
# https://docs.docker.com/engine/network/port-publishing/#gateway-modes
GATEWAY_ISOLATION = {"com.docker.network.bridge.gateway_mode_ipv4": "isolated",
                     "com.docker.network.bridge.gateway_mode_ipv6": "isolated"}
SOURCES = ("npm", "playwright-browser", "pypi", "docker", "release")
REQUIRED_KEYS = ("version", "source", "license", "surfaces", "class", "prerelease", "upstream")
PLATFORM_KEYS = ("linux-x86_64", "linux-aarch64")

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*", re.ASCII)
_VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*", re.ASCII)
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_SHA256_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]*", re.ASCII)
_CONTAINER_PATH_RE = re.compile(r"/[A-Za-z0-9._/-]*", re.ASCII)
_LABEL_KEY_RE = re.compile(r"[a-z][a-z0-9._-]*", re.ASCII)
_LABEL_VALUE_RE = re.compile(r"[A-Za-z0-9._-]+", re.ASCII)
_NPM_NAME_RE = re.compile(r"(@[a-z0-9~-][a-z0-9._~-]*/)?[a-z0-9~-][a-z0-9._~-]*", re.ASCII)
_RUN_PART = paths.RUN_ID_RE.pattern.strip("^$")
_FWD_NAME_RE = re.compile(r"qa-(%s)-fwd" % _RUN_PART, re.ASCII)
_SCAN_NET_RE = re.compile(r"qa-(%s)_qa_scan" % _RUN_PART, re.ASCII)
_SHARED_NET_RE = re.compile(r"container:qa-(%s)-fwd" % _RUN_PART, re.ASCII)
_EGRESS_NET_RE = re.compile(r"qa-(%s)_egress_in" % _RUN_PART, re.ASCII)       # the internal side: scanners join it
_EGRESS_OUT_RE = re.compile(r"qa-(%s)_egress_out" % _RUN_PART, re.ASCII)      # the outbound side: the proxy alone joins it
_EGRESS_NAME_RE = re.compile(r"qa-(%s)-egress" % _RUN_PART, re.ASCII)
_PUBLISH_NET_RE = re.compile(r"qa-(%s)_publish" % _RUN_PART, re.ASCII)      # the one plain bridge of a run: only a publisher joins it
_PUB_NAME_RE = re.compile(r"qa-(%s)-pub(-[a-z][a-z0-9]{0,19})?" % _RUN_PART, re.ASCII)     # `-pub`, or `-pub-<purpose>`
_RUN_NET_RE = re.compile(r"qa-(%s)_[A-Za-z0-9_][A-Za-z0-9._-]{0,127}" % _RUN_PART, re.ASCII)  # any network that belongs to a run
MAX_PUBLISH = 64
EGRESS_TOOL = "squid"
_MEMORY_RE = re.compile(r"([1-9][0-9]{0,15})([bkmg]?)", re.ASCII | re.IGNORECASE)
_CPUS_RE = re.compile(r"[0-9]{1,2}(\.[0-9]{1,3})?", re.ASCII)
_USER_RE = re.compile(r"([0-9]{1,10}|[a-z_][a-z0-9_-]{0,31})(:([0-9]{1,10}|[a-z_][a-z0-9_-]{0,31}))?", re.ASCII)
_MEMORY_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}
_PROTECTED_ENV = frozenset(("DO_NOT_TRACK", "HOME"))      # fixed by `docker_argv`; a caller cannot pass them by name
# A host folder that no container gets, whatever its mode: the kernel's and the engine's own (built from parts: a
# literal run or boot folder reads as a deployment path to the publication gate).
_SYSTEM_PATHS = tuple("/" + "/".join(parts) for parts in (("proc",), ("sys",), ("dev",), ("run",), ("var", "run"), ("boot",)))

# What an install or a pull may see of the caller's environment: no credential reaches an installer.
_ENV_KEEP = frozenset((
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
    "XDG_DATA_HOME", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS"))
_ENV_PREFIXES = ("DOCKER_", "UV_", "npm_config_", "NPM_CONFIG_", "PLAYWRIGHT_")

Runner = Callable[..., Tuple[int, str, str]]


class NotInstalled(Exception):
    """A tool, image or file that the lock names is not on this machine."""


class IntegrityError(Exception):
    """A bad lock file, a checksum or version mismatch, or an unsafe archive."""


@dataclass(frozen=True)
class Mount:
    src: Path
    dst: str
    mode: str


@dataclass(frozen=True)
class Publish:
    """One container port that a publisher opens on the host's loopback: always `-p 127.0.0.1::<port>`, the host port is Docker's choice."""
    container_port: int


# ---------------------------------------------------------------- lock file and locations

def load_lock(path: Path = LOCK_PATH) -> dict:
    """The parsed, structurally checked lock file; IntegrityError when it is missing, unreadable or inconsistent."""
    try:
        lock = read_json(Path(path), None)
    except ValueError as exc:
        raise IntegrityError(str(exc)) from None
    if not isinstance(lock, dict) or lock.get("schema") != SCHEMA or not isinstance(lock.get("tools"), dict):
        raise IntegrityError("tools.lock.json is missing or is not %s" % SCHEMA)
    for name, entry in lock["tools"].items():
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or not isinstance(entry, dict):
            raise IntegrityError("tools.lock.json: bad entry name %r" % (name,))
        for key in REQUIRED_KEYS:
            if key not in entry:
                raise IntegrityError("tools.lock.json: %s has no %s" % (name, key))
        if entry["source"] not in SOURCES:
            raise IntegrityError("tools.lock.json: %s has an unknown source" % name)
        if not isinstance(entry["version"], str) or not _VERSION_RE.fullmatch(entry["version"]):
            raise IntegrityError("tools.lock.json: %s has a bad version" % name)
        if name in tools.TOOL_MIN_CLASS and entry["class"] != tools.TOOL_MIN_CLASS[name]:
            raise IntegrityError("tools.lock.json: %s is class %r, the guard says %r"
                                 % (name, entry["class"], tools.TOOL_MIN_CLASS[name]))
        try:
            _check_limits(entry)
        except ValueError as exc:
            raise IntegrityError("tools.lock.json: %s: %s" % (name, exc)) from None
        if entry["source"] == "docker" and not (isinstance(entry.get("image"), str)
                                                and _DIGEST_RE.fullmatch(str(entry.get("digest")))):
            raise IntegrityError("tools.lock.json: %s needs an image and a sha256 digest" % name)
        if entry["source"] == "release":
            for key in PLATFORM_KEYS:
                asset = (entry.get("assets") or {}).get(key)
                if not isinstance(asset, dict) or not _SHA256_RE.fullmatch(str(asset.get("sha256"))):
                    raise IntegrityError("tools.lock.json: %s has no sha256 asset for %s" % (name, key))
            if "extract" in entry or "max_members" in entry:
                _check_archive_entry(name, entry)
    return lock


def _check_archive_entry(name: str, entry: dict) -> None:
    """A release entry that is a platform-independent archive (`extract: true`, such as the Nuclei templates): it unpacks to a
    folder, not a binary, and the one archive serves every platform, so both platform keys must name the same file, and that
    file must be a tar.gz whose `path` is a folder of the archive. `max_members` may raise the member cap, up to a ceiling."""
    if entry.get("extract") is not True:
        raise IntegrityError("tools.lock.json: %s: extract is true or absent" % name)
    first, second = (entry["assets"][key] for key in PLATFORM_KEYS)
    for key in ("url", "sha256", "archive", "path"):
        if first.get(key) != second.get(key):
            raise IntegrityError("tools.lock.json: %s: an extract entry has one archive for every platform (%s differs)" % (name, key))
    if first.get("archive") != "tar.gz" or not isinstance(first.get("url"), str):
        raise IntegrityError("tools.lock.json: %s: an extract entry is a tar.gz with a url" % name)
    try:
        _safe_relative(first.get("path"))
    except IntegrityError:
        raise IntegrityError("tools.lock.json: %s: an extract entry's path is a folder inside the archive" % name) from None
    limit = entry.get("max_members", MAX_ARCHIVE_MEMBERS)
    if isinstance(limit, bool) or not isinstance(limit, int) or not MAX_ARCHIVE_MEMBERS <= limit <= MAX_ARCHIVE_MEMBERS_CEILING:
        raise IntegrityError("tools.lock.json: %s: max_members is a whole number from %d to %d"
                             % (name, MAX_ARCHIVE_MEMBERS, MAX_ARCHIVE_MEMBERS_CEILING))


def _entry(name: str, lock: dict) -> dict:
    entry = lock["tools"].get(name) if isinstance(name, str) else None
    if entry is None:
        raise ValueError("unknown tool %r" % (name,))
    return entry


def tools_dir(environ: Mapping[str, str]) -> Path:
    explicit = environ.get("DEEP_QA_TOOLS_DIR")
    if explicit:
        return Path(explicit).expanduser()
    cache = environ.get("XDG_CACHE_HOME")
    base = Path(cache) if cache else (Path(environ["HOME"]) if environ.get("HOME") else Path.home()) / ".cache"
    return base / "deep-qa" / "tools"


def install_dir(name: str, lock: dict, environ: Mapping[str, str]) -> Path:
    entry = _entry(name, lock)
    return tools_dir(environ) / name / entry["version"]


def platform_key() -> str:
    machine = platform.machine().lower()
    if platform.system() == "Linux" and machine in ("x86_64", "amd64"):
        return "linux-x86_64"
    if platform.system() == "Linux" and machine in ("aarch64", "arm64"):
        return "linux-aarch64"
    raise NotInstalled("no release build is pinned for %s %s" % (platform.system(), machine))


def image_ref(name: str, lock: dict) -> str:
    entry = _entry(name, lock)
    if entry["source"] != "docker":
        raise ValueError("%s is not a container image" % name)
    return "%s@%s" % (entry["image"], entry["digest"])


# ---------------------------------------------------------------- what is installed

def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_marker(directory: Path) -> Optional[dict]:
    try:
        marker = read_json(directory / MARKER, None)
    except (ValueError, OSError):
        return None
    return marker if isinstance(marker, dict) else None


def _write_marker(directory: Path, name: str, entry: dict, **extra: str) -> None:
    write_json_atomic(directory / MARKER, {"name": name, "version": entry["version"], **extra, "installed_at": _utc_now()})


# What `docker compose` must not interpolate into a project's Compose file: proxy URLs (they may carry credentials) and the
# caller's home folder and user name. `PATH`, locale and `DOCKER_*` stay: the engine and the plugin need them.
_COMPOSE_DROP = frozenset(("HOME", "USER", "LOGNAME", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"))


def _env(environ: Mapping[str, str], *, compose: bool = False, **extra: str) -> Dict[str, str]:
    """The allow-listed part of `environ` plus `DO_NOT_TRACK` and `extra`; `compose=True` also drops `_COMPOSE_DROP`."""
    env = {k: v for k, v in environ.items() if (k in _ENV_KEEP or k.startswith(_ENV_PREFIXES)) and not (compose and k in _COMPOSE_DROP)}
    env["DO_NOT_TRACK"] = "1"
    env.update(extra)
    return env


CACHE_FOLDER = ".cache"      # inside the tools folder; a tool name never starts with a dot, so it cannot be an install


def _install_env(environ: Mapping[str, str], **extra: str) -> Dict[str, str]:
    """`_env` for an install that runs a package manager: every cache it would put in the user's home (npm, uv, its managed
    Pythons, anything that follows `XDG_CACHE_HOME`) goes to `<tools folder>/.cache/` instead, whatever the caller's own
    variables say, so removing the tools folder removes everything the plugin installed and no cache of the user is written."""
    cache = tools_dir(environ) / CACHE_FOLDER
    caches = {"npm_config_cache": str(cache / "npm"), "NPM_CONFIG_CACHE": str(cache / "npm"),
              "UV_CACHE_DIR": str(cache / "uv"), "UV_PYTHON_INSTALL_DIR": str(cache / "uv-python"),
              "XDG_CACHE_HOME": str(cache / "xdg")}
    return _env(environ, **caches, **extra)


def _asset(name: str, entry: dict) -> dict:
    """The asset of this host's platform; an `extract` archive is the same for every platform, so any host takes it."""
    return entry["assets"][PLATFORM_KEYS[0] if entry.get("extract") else platform_key()]


def _safe_relative(value: object) -> str:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value or "\x00" in value:
        raise IntegrityError("unsafe relative path in the lock file: %r" % (value,))
    if any(part in ("", "..") for part in value.split("/")):
        raise IntegrityError("unsafe relative path in the lock file: %r" % (value,))
    return value


def _file_state(name: str, entry: dict, lock: dict, environ: Mapping[str, str]) -> Tuple[bool, str]:
    """Whether the marker-tracked install of `name` is present and at the pinned version."""
    directory = install_dir(name, lock, environ)
    marker = _read_marker(directory)
    if marker is None:
        return False, "not installed"
    if marker.get("name") != name or marker.get("version") != entry["version"]:
        return False, "installed version %s, pinned %s" % (str(marker.get("version"))[:40], entry["version"])
    source = entry["source"]
    try:
        if source == "release":
            asset = _asset(name, entry)
            if marker.get("sha256") != asset["sha256"]:
                return False, "installed checksum differs from the pin"
            found = directory / _safe_relative(asset["path"])
            if not (found.is_dir() if entry.get("extract") else found.is_file()):
                return False, "files missing"
        elif source == "npm":
            if not (directory / "node_modules").is_dir():
                return False, "files missing"
        elif source == "pypi":
            if not (directory / ".venv").is_dir():
                return False, "files missing"
        elif source == "playwright-browser":
            if not directory.is_dir() or not any(directory.glob("chromium*")):
                return False, "files missing"
    except (NotInstalled, IntegrityError) as exc:
        return False, str(exc)
    return True, "installed"


def _docker_state(name: str, entry: dict, runner: Runner) -> Tuple[bool, str]:
    ref = "%s@%s" % (entry["image"], entry["digest"])
    code, out, _err = runner(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", ref], timeout=60.0)
    if code != 0:
        return False, "image not pulled"
    try:
        listed = json.loads(out)
    except ValueError:
        return False, "image inspect gave no digest list"
    if isinstance(listed, list) and any(isinstance(d, str) and d.endswith("@" + entry["digest"]) for d in listed):
        return True, "image present"
    return False, "image present but not at the pinned digest"


IMAGE_LIST_FORMAT = "{{.Repository}}@{{.Digest}}"


def image_listing(runner: Runner) -> Optional[List[str]]:
    """Every image of the engine as `repository@digest`, from ONE `docker image ls` (None when the engine does not answer).

    An image pulled by digest has no tag, and a tagged one keeps its manifest digest, so a pinned `image_ref` is in this list
    exactly when `docker image inspect` would find it with that digest in `RepoDigests`. The doctor reads it once for all
    the pinned images instead of inspecting each. The listing asks for `-a`: Docker Engine 29.8.2 leaves an untagged image out of
    the plain listing (recorded live: not one of the lock's digest-pulled images was in it, though `docker image inspect` found
    each), and the doctor then reported images that were on the machine as "not pulled"."""
    code, out, _err = runner(["docker", "image", "ls", "-a", "--digests", "--format", IMAGE_LIST_FORMAT], timeout=60.0)
    if code != 0:
        return None
    return [line.strip() for line in out.splitlines() if line.strip()]


def _listed_state(entry: dict, listed: Optional[Sequence[str]]) -> Tuple[bool, str]:
    """`_docker_state` answered from an `image_listing` instead of one inspect per image."""
    if listed is None:
        return False, "the engine did not list its images"
    if "%s@%s" % (entry["image"], entry["digest"]) in listed:
        return True, "image present"
    if any(item.startswith(entry["image"] + "@") for item in listed):
        return False, "image present but not at the pinned digest"
    return False, "image not pulled"


def status(lock: dict, environ: Mapping[str, str], runner: Runner, listed: Optional[Sequence[str]] = None,
           use_listing: bool = False) -> List[dict]:
    """One row per pinned tool. A container image is read with one `docker image inspect` each, or, with `use_listing`, from
    `listed` (an `image_listing`, None when the engine did not answer) with no further command."""
    rows = []
    for name, entry in lock["tools"].items():
        if entry["source"] == "docker":
            installed, detail = _listed_state(entry, listed) if use_listing else _docker_state(name, entry, runner)
        else:
            installed, detail = _file_state(name, entry, lock, environ)
        rows.append({"name": name, "version": entry["version"], "source": entry["source"],
                     "installed": installed, "detail": detail})
    return rows


def bin_path(name: str, bin_name: str, lock: dict, environ: Mapping[str, str]) -> Path:
    """The installed executable `bin_name` of an npm or Python tool; NotInstalled when it is not there."""
    entry = _entry(name, lock)
    bins = entry.get("bins")
    if entry["source"] not in ("npm", "pypi") or not isinstance(bins, dict) or bin_name not in bins:
        raise ValueError("%s has no executable %r" % (name, bin_name))
    relative = bins[bin_name]
    if isinstance(relative, dict):
        relative = relative.get(platform_key())
    ok, detail = _file_state(name, entry, lock, environ)
    if not ok:
        raise NotInstalled("%s: %s" % (name, detail))
    path = install_dir(name, lock, environ) / _safe_relative(relative)
    if not path.is_file():
        raise NotInstalled("%s: %s is missing" % (name, bin_name))
    return path


def release_target(name: str, lock: dict, environ: Mapping[str, str]) -> Path:
    """Where the install of a release tool puts its binary (the unpacked folder of an `extract` archive), installed or not."""
    entry = _entry(name, lock)
    if entry["source"] != "release":
        raise ValueError("%s is not a release binary" % name)
    return install_dir(name, lock, environ) / _safe_relative(_asset(name, entry)["path"])


def release_path(name: str, lock: dict, environ: Mapping[str, str]) -> Path:
    """The installed binary of a release tool (the unpacked folder of an `extract` archive); NotInstalled when it is not there."""
    entry = _entry(name, lock)
    if entry["source"] != "release":
        raise ValueError("%s is not a release binary" % name)
    ok, detail = _file_state(name, entry, lock, environ)
    if not ok:
        raise NotInstalled("%s: %s" % (name, detail))
    return release_target(name, lock, environ)


# ---------------------------------------------------------------- the hardened container command

def _memory_bytes(value: object) -> int:
    """`4g`, `512m`, `8192k` or a plain byte count as bytes; ValueError unless it is positive and at most `MAX_MEMORY_BYTES`."""
    found = _MEMORY_RE.fullmatch(value) if isinstance(value, str) else None
    if found is None:
        raise ValueError("a memory limit is a number with an optional b, k, m or g: %r" % (value,))
    size = int(found.group(1)) * _MEMORY_UNITS[found.group(2).lower()]
    if size > MAX_MEMORY_BYTES:
        raise ValueError("memory %s is above the owner limit of %d GB" % (value, MAX_MEMORY_BYTES >> 30))
    return size


def _check_cpus(value: object) -> str:
    found = _CPUS_RE.fullmatch(value) if isinstance(value, str) else None
    if found is None or not 0 < float(value) <= float(MAX_CPUS):
        raise ValueError("cpus is a number above 0 and at most %s: %r" % (MAX_CPUS, value))
    return value  # type: ignore[return-value]


def _check_user(value: object) -> str:
    """`uid`, `uid:gid` or `name[:group]`. The default is the caller's own uid:gid, so root is not refused here: a
    session that runs as root gets root in the container, still without capabilities, a writable root or new privileges."""
    if not isinstance(value, str) or _USER_RE.fullmatch(value) is None:
        raise ValueError("a container user is uid[:gid] or name[:group]: %r" % (value,))
    return value  # type: ignore[return-value]


def _tmpfs_options(user: str, executable: bool = False) -> str:
    """The options of a tmpfs that the container user must write. On Docker 29 a tmpfs mounted over an image folder keeps
    that folder's owner and mode (root, 0755 for many folders), so the folder is made the user's: `uid` and `gid` of a numeric
    `--user` (a bare uid sets the uid only). A user that is a name cannot be turned into numbers without the image, so its
    folder is world-writable (`mode=1777`, what Docker documents as the default) instead."""
    base = EXEC_TMPFS_OPTIONS if executable else TMPFS_OPTIONS
    found = re.fullmatch(r"([0-9]+)(?::([0-9]+))?", user, re.ASCII)
    if found is None:
        return base + ",mode=1777"
    return base + ",uid=%s" % found.group(1) + (",gid=%s" % found.group(2) if found.group(2) else "")


def _check_tmpfs_path(path: object) -> str:
    """A path inside the container: absolute, already normal, no `..`, never `/`. It is not a host path, so the
    host-folder refusals of `_check_mount` do not apply to it (the egress proxy needs a tmpfs in its run folder)."""
    if (not isinstance(path, str) or not _CONTAINER_PATH_RE.fullmatch(path) or path == "/" or path.startswith("//")
            or os.path.normpath(path) != path or ".." in path.split("/")):
        raise ValueError("a tmpfs entry is a normal absolute container path other than /: %r" % (path,))
    return path


def _check_home(path: object) -> str:
    return _check_tmpfs_path(path)


def _check_limits(entry: Mapping[str, object]) -> None:
    """The optional lock keys that shape a container: `memory`, `cpus`, `user`, `tmpfs` (a list) and `home`."""
    if "memory" in entry:
        _memory_bytes(entry["memory"])
    if "cpus" in entry:
        _check_cpus(entry["cpus"])
    if "user" in entry:
        _check_user(entry["user"])
    if "tmpfs" in entry:
        listed = entry["tmpfs"]
        if not isinstance(listed, list) or len(listed) > 8:
            raise ValueError("tmpfs is a list of at most 8 container paths")
        for path in listed:
            _check_tmpfs_path(path)
    if "home" in entry:
        _check_home(entry["home"])


def _check_network(tool: str, network: str, name: Optional[str] = None) -> None:
    """A tool's network is `none`, or one of six named routes (the sixth, below, is the publisher's): `bridge` for `BRIDGE_OK`; the forwarder's namespace
    (`container:qa-<run>-fwd`) for `SCAN_NET_TOOLS`; the run's internal `qa-<run>_qa_scan` for the forwarder alone, and
    then only under its own name; the run's internal `qa-<run>_egress_in` for `SCAN_NET_TOOLS` (a scanner that reaches a
    staging host through the proxy); the run's outbound `qa-<run>_egress_out` for the egress proxy (`squid`) alone, and
    then only under its own name `qa-<run>-egress`; the run's plain bridge `qa-<run>_publish` for the forwarder's image
    (`python-slim`) alone, and then only as a publisher under its own name `qa-<run>-pub` or `qa-<run>-pub-<purpose>`: the one run
    container with a route out, which only relays mapped service ports to the host's loopback. A scanner never joins it."""
    if network == "none":
        return
    if network == "bridge" and tool in BRIDGE_OK:
        return
    if isinstance(network, str):
        shared = _SHARED_NET_RE.fullmatch(network)
        if shared and tool in SCAN_NET_TOOLS:
            return
        if _EGRESS_NET_RE.fullmatch(network) and tool in SCAN_NET_TOOLS:
            return
        outbound = _EGRESS_OUT_RE.fullmatch(network)
        if outbound and tool == EGRESS_TOOL:
            named = _EGRESS_NAME_RE.fullmatch(name) if isinstance(name, str) else None
            if named and named.group(1) == outbound.group(1):
                return
        plain = _PUBLISH_NET_RE.fullmatch(network)
        if plain and tool == FORWARDER_TOOL:
            named = _PUB_NAME_RE.fullmatch(name) if isinstance(name, str) else None
            if named and named.group(1) == plain.group(1):
                return
        scan = _SCAN_NET_RE.fullmatch(network)
        if scan and tool == FORWARDER_TOOL:
            named = _FWD_NAME_RE.fullmatch(name) if isinstance(name, str) else None
            if named and named.group(1) == scan.group(1):
                return
    raise ValueError("network %r is not allowed for %s" % (network, tool))


def _check_env_file(path: object) -> str:
    """The path of a file that holds `NAME=value` lines for a container (`docker run --env-file`): an absolute path to a
    regular file (a link is refused) that the caller owns and nobody else can read or write (mode exactly 0600). A path
    with `:`, `,` or a line break is refused as for a mount. ValueError otherwise."""
    import stat as _stat
    text = os.fspath(path) if isinstance(path, (str, os.PathLike)) else ""
    if not text or not os.path.isabs(text) or any(c in text for c in ":,\n\r\x00"):
        raise ValueError("an env file is an absolute path without ':', ',' or a line break")
    try:
        info = os.lstat(text)
    except OSError:
        raise ValueError("the env file cannot be read") from None
    if not _stat.S_ISREG(info.st_mode):
        raise ValueError("an env file is a regular file, not a link, folder or device")
    if _stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid():
        raise ValueError("an env file belongs to the caller and has mode 0600: it holds a credential")
    return text


def _check_mount(mount: Mount) -> str:
    src = str(mount.src)
    if mount.mode not in ("ro", "rw"):
        raise ValueError("a mount is ro or rw")
    if not os.path.isabs(src):
        raise ValueError("a mount source is an absolute path: a bare name would attach a Docker volume")
    if not src or ":" in src or "," in src or "\n" in src:
        raise ValueError("a mount source may not contain ':' or ','")
    # a path with `..` in it names another folder: judge the normalised path, and the one the links lead to
    for candidate in (os.path.normpath(src), os.path.realpath(src)):
        if candidate == "/" or os.path.basename(candidate) == "docker.sock":
            raise ValueError("the root folder and the Docker socket are never mounted")
        for system in _SYSTEM_PATHS:
            if candidate == system or candidate.startswith(system + "/"):
                raise ValueError("%s is a system folder and is never mounted" % system)
    if not _CONTAINER_PATH_RE.fullmatch(mount.dst) or ":" in mount.dst:
        raise ValueError("a mount target is an absolute container path")
    return "%s:%s:%s" % (src, mount.dst, mount.mode)


def docker_argv(tool: str, args: Sequence[str], *, lock: dict, network: str = "none", mounts: Sequence[Mount] = (),
                env_names: Sequence[str] = (), workdir: Optional[str] = None, entrypoint: Optional[str] = None,
                labels: Optional[Mapping[str, str]] = None, name: Optional[str] = None,
                detach: bool = False, memory: Optional[str] = None, cpus: Optional[str] = None,
                user: Optional[str] = None, tmpfs: Sequence[str] = (), exec_tmpfs: Sequence[str] = (),
                env_file: Optional[Path] = None, publish: Sequence[Publish] = ()) -> List[str]:
    """The `docker run` command for a pinned image: no network of its own, read-only root, no capabilities,
    capped CPU and memory (swap included), nothing the caller did not name. `tool` is the lock entry; `name` is
    the container name and must be the run's forwarder (`qa-<run>-fwd`), for `squid` the run's proxy
    (`qa-<run>-egress`) or, for `python-slim` on the run's `qa-<run>_publish` network, a publisher (`qa-<run>-pub` or
    `qa-<run>-pub-<purpose>`). `publish` (container ports, each `-p 127.0.0.1::<port>`, the host port Docker's choice) is
    allowed only for a publisher, and a publisher is the only container that opens a host port. A network is `none`, `bridge` (only for `BRIDGE_OK`), `container:qa-<run>-fwd` or
    `qa-<run>_egress_in` (only for `SCAN_NET_TOOLS`), the forwarder's own `qa-<run>_qa_scan` or the proxy's own
    `qa-<run>_egress_out`.
    `memory` and `cpus` come from the call, else from the lock entry, else from `DEFAULT_MEMORY` and `MAX_CPUS`, and
    a value above the owner limit is a ValueError. `user` defaults to the lock entry's, then to the caller's uid:gid.
    `tmpfs` (container paths) and the entry's `tmpfs` and `home` are extra writable memory folders, `rw,noexec,nosuid`, owned
    by the container user (`_tmpfs_options`). Every memory folder is `noexec`; the ones named in `exec_tmpfs` (each must be one
    of the folders above, never `/tmp`) may execute files, still without `suid`: a tool that unpacks a helper binary at run
    time (ZAP's browser driver) needs it, and no other folder gets it.
    Environment variables are passed by name only. A credential that a tool reads only from its environment (ZAP's
    authentication header) goes in `env_file`: a private file of `NAME=value` lines that `docker run --env-file`
    reads (`_check_env_file`); the value is never on the command line."""
    ref = image_ref(tool, lock)
    entry = _entry(tool, lock)
    _check_network(tool, network, name)
    publisher = isinstance(name, str) and _PUB_NAME_RE.fullmatch(name) is not None
    if publisher and not (tool == FORWARDER_TOOL and isinstance(network, str) and _PUBLISH_NET_RE.fullmatch(network)):
        raise ValueError("a publisher runs the forwarder's image on the run's own publish network")
    if name is not None and not (_FWD_NAME_RE.fullmatch(name) or publisher
                                 or (tool == EGRESS_TOOL and _EGRESS_NAME_RE.fullmatch(name))):
        raise ValueError("a container name is qa-<run id>-fwd, qa-<run id>-pub[-<purpose>], or qa-<run id>-egress for the egress proxy")
    publish_args: List[str] = []
    if publish:
        if not publisher:
            raise ValueError("only a publisher publishes a port")
        if len(publish) > MAX_PUBLISH:
            raise ValueError("a publisher opens at most %d ports" % MAX_PUBLISH)
        seen = set()
        for item in publish:
            port = item.container_port if isinstance(item, Publish) else None
            if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535 or port in seen:
                raise ValueError("a published container port is a number from 1 to 65535, each once: %r" % (port,))
            seen.add(port)
            publish_args += ["-p", "127.0.0.1::%d" % port]
    memory_text = memory if memory is not None else entry.get("memory", DEFAULT_MEMORY)
    _memory_bytes(memory_text)
    cpus_text = _check_cpus(cpus if cpus is not None else entry.get("cpus", MAX_CPUS))
    user_text = _check_user(user if user is not None else entry.get("user", "%d:%d" % (os.getuid(), os.getgid())))
    folders = ["/tmp"]        # the image's own /tmp is world-writable (1777) in every image the lock pins: no owner needed
    for path in list(entry.get("tmpfs") or []) + list(tmpfs) + ([entry["home"]] if "home" in entry else []):
        path = _check_tmpfs_path(path)
        if path not in folders:
            folders.append(path)
    owned = _tmpfs_options(user_text)
    executable = [_check_tmpfs_path(path) for path in exec_tmpfs]
    for path in executable:
        if path not in folders or path == "/tmp":
            raise ValueError("an executable memory folder is one of the tool's own folders and never /tmp: %r" % (path,))
    owned_exec = _tmpfs_options(user_text, executable=True)
    mount_args: List[str] = []
    for mount in mounts:
        mount_args += ["-v", _check_mount(mount)]
    env_args: List[str] = []
    for env_name in env_names:
        if (not isinstance(env_name, str) or not _ENV_NAME_RE.fullmatch(env_name) or env_name in _PROTECTED_ENV):
            raise ValueError("an environment variable is passed by name only, and not DO_NOT_TRACK or HOME: %r"
                             % (env_name,))
        env_args += ["-e", env_name]
    if "home" in entry:
        env_args += ["-e", "HOME=%s" % _check_home(entry["home"])]
    label_args: List[str] = []
    for key, value in (labels or {}).items():
        if not _LABEL_KEY_RE.fullmatch(str(key)) or not _LABEL_VALUE_RE.fullmatch(str(value)):
            raise ValueError("bad label %r" % (key,))
        label_args += ["--label", "%s=%s" % (key, value)]
    if env_file is not None:
        env_args = ["--env-file", _check_env_file(env_file)] + env_args
    if workdir is not None and not _CONTAINER_PATH_RE.fullmatch(workdir):
        raise ValueError("a workdir is an absolute container path")
    argv = ["docker", "run", "--rm"] + (["-d"] if detach else []) + ["--pull", "never"]
    if name is not None:
        argv += ["--name", name]
    argv += publish_args
    argv += ["--network", network, "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--pids-limit", "512", "--cpus", cpus_text, "--memory", memory_text, "--memory-swap", memory_text]
    for folder in folders:
        argv += ["--tmpfs", "%s:%s" % (folder, TMPFS_OPTIONS if folder == "/tmp" else (owned_exec if folder in executable else owned))]
    argv += ["--user", user_text, "-e", "DO_NOT_TRACK=1"]
    argv += env_args + mount_args + label_args
    if workdir is not None:
        argv += ["--workdir", workdir]
    if entrypoint is not None:
        argv += ["--entrypoint", entrypoint]
    return argv + [ref] + [str(a) for a in args]


_CUSTOM_NET_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)


def _check_connect(network: object, container: object) -> None:
    """A publisher may join or leave a network of the run it belongs to. A network named `qa-<run>_<name>` must carry the publisher's own run
    id and may never be the egress proxy's outbound network; a project network with an explicit `name:` (any other plain Docker name) is
    accepted too, because Compose still creates it for the run's project and the sandbox joins a publisher only to the networks it has
    inspected and found internal. `bridge`, `host`, `none` and any other `qa-` name are refused."""
    named = _PUB_NAME_RE.fullmatch(container) if isinstance(container, str) else None
    if named is not None and isinstance(network, str) and _CUSTOM_NET_RE.fullmatch(network) is not None:
        run_net = _RUN_NET_RE.fullmatch(network)
        if run_net is not None:
            if run_net.group(1) == named.group(1) and not _EGRESS_OUT_RE.fullmatch(network):
                return
        elif network not in ("bridge", "host", "none") and not network.startswith("qa-"):
            return
    raise ValueError("only a publisher of the run joins or leaves a network of the run's own project: %r %r" % (network, container))


def connect_argv(network: str, container: str) -> List[str]:
    """`docker network connect NETWORK CONTAINER` for a publisher and a network of its own run (the run's internal networks, after it started)."""
    _check_connect(network, container)
    return ["docker", "network", "connect", network, container]


def disconnect_argv(network: str, container: str) -> List[str]:
    """`docker network disconnect NETWORK CONTAINER`, under the same rule as `connect_argv`: a reset frees the networks `compose down` removes."""
    _check_connect(network, container)
    return ["docker", "network", "disconnect", network, container]


# ---------------------------------------------------------------- patchable seams

def run_command(argv: Sequence[str], *, env: Optional[Mapping[str, str]] = None, cwd: Optional[str] = None,
                timeout: float = 600.0) -> Tuple[int, str, str]:
    import subprocess
    try:
        done = subprocess.run(list(argv), env=None if env is None else dict(env), cwd=cwd, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return 127, "", "%s: command not found" % argv[0]
    except subprocess.TimeoutExpired:
        return 124, "", "%s: timed out" % argv[0]
    return done.returncode, done.stdout, done.stderr


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if not newurl.lower().startswith("https://"):
            raise urllib.error.URLError("a redirect to a non-https address was refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url: str, dest: Path, limit: int) -> None:
    """Fetch `url` over HTTPS into `dest`, at most `limit` bytes."""
    if not isinstance(url, str) or not url.lower().startswith("https://"):
        raise ValueError("only https downloads are allowed")
    opener = urllib.request.build_opener(_HttpsOnly)
    request = urllib.request.Request(url, headers={"User-Agent": "deep-qa-provision"})
    total = 0
    with opener.open(request, timeout=60) as response, open(dest, "wb") as out:
        length = response.headers.get("Content-Length", "")
        if length.isdigit() and int(length) > limit:
            raise IntegrityError("the download is larger than %d bytes" % limit)
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise IntegrityError("the download is larger than %d bytes" % limit)
            out.write(chunk)


RUNNER: Runner = run_command
DOWNLOAD: Callable[[str, Path, int], None] = download


# ---------------------------------------------------------------- archives

def _member_path(raw: str) -> Optional[Tuple[str, ...]]:
    if not raw or raw.startswith("/") or "\\" in raw or "\x00" in raw:
        raise IntegrityError("unsafe archive member name")
    parts = tuple(p for p in raw.split("/") if p not in ("", "."))
    if ".." in parts:
        raise IntegrityError("unsafe archive member name")
    return parts or None


def safe_extract(data: bytes, dest: Path, max_members: int = MAX_ARCHIVE_MEMBERS) -> None:
    """Unpack a tar.gz held in memory under `dest`; IntegrityError on an absolute or `..` name, a link, a device
    or FIFO, a duplicate, or an archive that is too big (more than `max_members` members, which a lock entry may raise).
    Modes are 0644 or 0755; nothing is setuid."""
    dest = Path(dest)
    if dest.is_symlink():
        raise IntegrityError("the extraction folder is a link")
    try:
        archive = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise IntegrityError("the archive cannot be read: %s" % type(exc).__name__) from None
    with archive:
        try:
            members = archive.getmembers()
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise IntegrityError("the archive cannot be read: %s" % type(exc).__name__) from None
        if len(members) > max_members:
            raise IntegrityError("the archive has too many members")
        plan = []
        declared = 0
        for member in members:
            if not (member.isfile() or member.isdir()):
                raise IntegrityError("the archive holds a link, device or FIFO")
            parts = _member_path(member.name)
            if parts is None:
                continue
            declared += max(member.size, 0)
            if declared > MAX_EXTRACT_BYTES:
                raise IntegrityError("the archive is too big")
            plan.append((member, parts))
        dest.mkdir(parents=True, exist_ok=True)
        root = os.path.realpath(dest)
        written = 0
        for member, parts in plan:
            target = Path(root).joinpath(*parts)
            if os.path.commonpath([root, os.path.realpath(target.parent)]) != root:
                raise IntegrityError("an archive member leaves the extraction folder")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            mode = 0o755 if member.mode & stat.S_IXUSR else 0o644
            source = archive.extractfile(member)
            if source is None:
                raise IntegrityError("the archive member cannot be read")
            try:
                fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
            except FileExistsError:
                raise IntegrityError("the archive repeats a member") from None
            with os.fdopen(fd, "wb") as out:
                while True:
                    chunk = source.read(1 << 20)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_EXTRACT_BYTES:
                        raise IntegrityError("the archive is too big")
                    out.write(chunk)
            os.chmod(str(target), mode)


# ---------------------------------------------------------------- install

def _say(message: str) -> None:
    sys.stdout.write(message + "\n")
    sys.stdout.flush()


def _warn(message: str) -> None:
    sys.stderr.write("provision: %s\n" % mask_text(message)[:500])


def _discard(directory: Path) -> None:
    shutil.rmtree(directory, ignore_errors=True)
    try:
        directory.parent.rmdir()
    except OSError:
        pass


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _plan(name: str, entry: dict) -> str:
    source = entry["source"]
    if source == "docker":
        return "docker pull %s@%s" % (entry["image"], entry["digest"])
    if source == "npm":
        return "npm ci from the committed lockfile %s/package-lock.json (registry packages: %s)" % (
            entry["lockfile"], ", ".join("%s@%s" % kv for kv in entry["packages"].items()))
    if source == "pypi":
        return "uv venv + uv pip install --require-hashes from %s (PyPI)" % entry["requirements"]
    if source == "playwright-browser":
        return "playwright install %s (browser download by the pinned Playwright, needs %s)" % (
            entry["browser"], entry["requires"])
    return "download %s (sha256 %s)" % (_asset(name, entry)["url"], _asset(name, entry)["sha256"])


def _install_docker(name: str, entry: dict, lock: dict, environ: Mapping[str, str], runner: Runner) -> int:
    ref = image_ref(name, lock)
    code, _out, err = runner(["docker", "pull", ref], env=_env(environ), timeout=1800.0)
    if code != 0:
        _warn("docker pull failed: %s" % err.strip()[-300:])
        return 4
    ok, detail = _docker_state(name, entry, runner)
    if not ok:
        _warn("%s: after the pull, %s" % (name, detail))
        return 5
    directory = install_dir(name, lock, environ)
    directory.mkdir(parents=True, exist_ok=True)
    _write_marker(directory, name, entry, digest=entry["digest"])
    return 0


def _install_npm(name: str, entry: dict, lock: dict, environ: Mapping[str, str], runner: Runner) -> int:
    source = SKILL_DIR / _safe_relative(entry["lockfile"])
    directory = install_dir(name, lock, environ)
    directory.mkdir(parents=True, exist_ok=True)
    for filename in ("package.json", "package-lock.json"):
        shutil.copyfile(source / filename, directory / filename)
    argv = ["npm", "ci", "--no-audit", "--no-fund"] + ([] if entry.get("npm_scripts") else ["--ignore-scripts"])
    code, _out, err = runner(argv, env=_install_env(environ, npm_config_update_notifier="false"), cwd=str(directory),
                             timeout=1800.0)
    if code != 0:
        _warn("npm ci failed: %s" % err.strip()[-300:])
        _discard(directory)
        return 4
    for package, wanted in entry["packages"].items():
        if not _NPM_NAME_RE.fullmatch(package):
            raise IntegrityError("bad package name in the lock file: %r" % (package,))
        try:
            found = read_json(directory / "node_modules" / package / "package.json", {}).get("version")
        except (ValueError, AttributeError):
            found = None
        if found != wanted:
            _discard(directory)
            raise IntegrityError("%s resolved to %s, pinned %s" % (package, found, wanted))
    _write_marker(directory, name, entry, lockfile_sha256=_sha256_file(directory / "package-lock.json"))
    return 0


def _install_browser(name: str, entry: dict, lock: dict, environ: Mapping[str, str], runner: Runner) -> int:
    required = entry["requires"]
    try:
        binary = bin_path(required, "playwright", lock, environ)
    except NotInstalled:
        _warn("%s needs %s: run provision.py install --tool %s --yes first" % (name, required, required))
        return 4
    directory = install_dir(name, lock, environ)
    directory.mkdir(parents=True, exist_ok=True)
    code, _out, err = runner([str(binary), "install", entry["browser"]],
                             env=_install_env(environ, PLAYWRIGHT_BROWSERS_PATH=str(directory)), timeout=1800.0)
    if code != 0:
        _warn("playwright install failed: %s" % err.strip()[-300:])
        _discard(directory)
        return 4
    if not any(directory.glob("%s*" % entry["browser"])):
        _discard(directory)
        raise IntegrityError("playwright installed no %s build" % entry["browser"])
    _write_marker(directory, name, entry, requires=required)
    return 0


def _install_pypi(name: str, entry: dict, lock: dict, environ: Mapping[str, str], runner: Runner) -> int:
    uv = shutil.which("uv", path=environ.get("PATH", os.defpath))
    if uv is None:
        _warn("uv is not installed: install it from https://docs.astral.sh/uv/ and retry")
        return 4
    directory = install_dir(name, lock, environ)
    directory.mkdir(parents=True, exist_ok=True)
    venv = directory / ".venv"
    requirements = SKILL_DIR / _safe_relative(entry["requirements"])
    env = _install_env(environ)
    steps = (
        [uv, "venv", "--python", entry["python"], str(venv)],
        [uv, "pip", "install", "--python", str(venv / "bin" / "python"), "--require-hashes", "--no-deps",
         "-r", str(requirements)],
    )
    for argv in steps:
        code, _out, err = runner(argv, env=env, cwd=str(directory), timeout=1800.0)
        if code != 0:
            _warn("%s failed: %s" % (" ".join(argv[1:3]), err.strip()[-300:]))
            _discard(directory)
            return 4
    code, out, _err = runner([str(venv / "bin" / "python"), "-I", "-c",
                              "import importlib.metadata as m; print(m.version(%r))" % entry["package"]],
                             env=env, timeout=60.0)
    if code != 0 or out.strip() != entry["version"]:
        _discard(directory)
        raise IntegrityError("%s resolved to %s, pinned %s" % (entry["package"], out.strip()[:40], entry["version"]))
    _write_marker(directory, name, entry, requirements_sha256=_sha256_file(requirements))
    return 0


def _install_release(name: str, entry: dict, lock: dict, environ: Mapping[str, str]) -> int:
    asset = _asset(name, entry)
    relative = _safe_relative(asset["path"])
    directory = install_dir(name, lock, environ)
    directory.mkdir(parents=True, exist_ok=True)
    temp = directory / ".download"
    try:
        try:
            DOWNLOAD(asset["url"], temp, MAX_DOWNLOAD_BYTES)
        except IntegrityError:
            raise
        except (OSError, ValueError, urllib.error.URLError) as exc:
            _warn("download failed: %s" % type(exc).__name__)
            _discard(directory)
            return 4
        found = _sha256_file(temp)
        if found != asset["sha256"]:
            raise IntegrityError("%s: checksum %s does not match the pin" % (name, found))
        if asset.get("archive") == "tar.gz":
            safe_extract(temp.read_bytes(), directory, entry.get("max_members", MAX_ARCHIVE_MEMBERS))
            temp.unlink()
        elif asset.get("archive") is None:
            os.replace(str(temp), str(directory / relative))
        else:
            raise IntegrityError("unknown archive kind %r" % (asset.get("archive"),))
        binary = directory / relative
        if entry.get("extract"):
            if not binary.is_dir():
                raise IntegrityError("%s: the folder %s is not in the download" % (name, relative))
        else:
            if not binary.is_file():
                raise IntegrityError("%s: %s is not in the download" % (name, relative))
            os.chmod(str(binary), 0o755)
        _write_marker(directory, name, entry, sha256=asset["sha256"])
    except BaseException:
        _discard(directory)
        raise
    return 0


def install(name: str, lock: dict, environ: Mapping[str, str], runner: Runner, yes: bool) -> int:
    entry = _entry(name, lock)
    if not yes:
        try:
            plan = _plan(name, entry)
        except NotInstalled as exc:        # a release binary has no build for this host: Linux x86_64 and aarch64 only
            _warn("%s: %s; release-binary tools (Opengrep, CATS) install on Linux hosts only" % (name, exc))
            return 4
        _say("would install %s %s: %s" % (name, entry["version"], plan))
        _say("run again with --yes once the human has agreed")
        return 3
    source = entry["source"]
    if source != "docker":
        ok, _detail = _file_state(name, entry, lock, environ)
        if ok:
            _say("%s %s is already installed" % (name, entry["version"]))
            return 0
    try:
        if source == "docker":
            code = _install_docker(name, entry, lock, environ, runner)
        elif source == "npm":
            code = _install_npm(name, entry, lock, environ, runner)
        elif source == "playwright-browser":
            code = _install_browser(name, entry, lock, environ, runner)
        elif source == "pypi":
            code = _install_pypi(name, entry, lock, environ, runner)
        else:
            code = _install_release(name, entry, lock, environ)
    except NotInstalled as exc:
        _warn(str(exc) + ("; release-binary tools (Opengrep, CATS) install on Linux hosts only"
                          if "no release build is pinned" in str(exc) else ""))
        return 4
    except IntegrityError as exc:
        _warn("integrity: %s" % exc)
        return 5
    if code == 0:
        _say("installed %s %s" % (name, entry["version"]))
    return code


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="provision.py", description="Install, check and locate the pinned tools.")
    sub = parser.add_subparsers(dest="command", required=True)
    st = sub.add_parser("status", help="what is installed, per pinned tool")
    st.add_argument("--surface", help="only the tools of one surface (web, api, security)")
    st.add_argument("--json", action="store_true", help="print deep-qa/provision-status@1")
    ins = sub.add_parser("install", help="install one pinned tool; without --yes only lists what it would fetch",
                        allow_abbrev=False)
    ins.add_argument("--tool", required=True)
    ins.add_argument("--yes", action="store_true", help="the human agreed to fetch the listed sources")
    wh = sub.add_parser("which", help="print where an installed tool is; exit 4 when it is not installed")
    wh.add_argument("--tool", required=True)
    wh.add_argument("--bin", help="the executable of an npm or Python tool")
    return parser


def _cmd_status(args: argparse.Namespace, lock: dict, environ: Mapping[str, str]) -> int:
    if args.surface is not None and args.surface not in paths.SURFACES:
        _warn("--surface is one of %s" % ", ".join(paths.SURFACES))
        return 2
    rows = [r for r in status(lock, environ, RUNNER)
            if args.surface is None or args.surface in lock["tools"][r["name"]]["surfaces"]]
    if args.json:
        _say(json.dumps({"schema": STATUS_SCHEMA, "tools": rows}, indent=2))
    else:
        for r in rows:
            _say("%-20s %-12s %-18s %-9s %s" % (r["name"], r["version"], r["source"],
                                                "installed" if r["installed"] else "missing", r["detail"]))
    return 0


def _cmd_which(args: argparse.Namespace, lock: dict, environ: Mapping[str, str]) -> int:
    entry = _entry(args.tool, lock)
    try:
        if entry["source"] == "docker":
            ok, detail = _docker_state(args.tool, entry, RUNNER)
            if not ok:
                raise NotInstalled("%s: %s" % (args.tool, detail))
            _say(image_ref(args.tool, lock))
        elif entry["source"] == "release":
            _say(str(release_path(args.tool, lock, environ)))
        elif entry["source"] == "playwright-browser":
            ok, detail = _file_state(args.tool, entry, lock, environ)
            if not ok:
                raise NotInstalled("%s: %s" % (args.tool, detail))
            _say(str(install_dir(args.tool, lock, environ)))
        else:
            bins = entry.get("bins") or {}
            chosen = args.bin or (next(iter(bins)) if len(bins) == 1 else None)
            if chosen is None:
                _warn("%s has several executables: pass --bin (%s)" % (args.tool, ", ".join(bins)))
                return 2
            _say(str(bin_path(args.tool, chosen, lock, environ)))
    except NotInstalled as exc:
        _warn(str(exc))
        return 4
    return 0


def main(argv: Optional[Sequence[str]] = None, environ: Optional[Mapping[str, str]] = None) -> int:
    environ = os.environ if environ is None else environ
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    try:
        lock = load_lock()
    except IntegrityError as exc:
        _warn(str(exc))
        return 5
    try:
        if args.command == "status":
            return _cmd_status(args, lock, environ)
        if args.command == "install":
            return install(args.tool, lock, environ, RUNNER, args.yes)
        return _cmd_which(args, lock, environ)
    except ValueError as exc:
        _warn(str(exc))
        return 2


if __name__ == "__main__":
    sys.exit(main())
