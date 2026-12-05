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
MARKER = ".installed.json"
BRIDGE_OK = frozenset({"hurl", "trivy", "osv-scanner"})   # Hurl against a remote target; the two `update-db` runs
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
_FWD_NAME_RE = re.compile(r"qa-%s-fwd" % _RUN_PART, re.ASCII)
_SCAN_NET_RE = re.compile(r"qa-%s_qa_scan" % _RUN_PART, re.ASCII)
_SHARED_NET_RE = re.compile(r"container:qa-%s-fwd" % _RUN_PART, re.ASCII)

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
        if entry["source"] == "docker" and not (isinstance(entry.get("image"), str)
                                                and _DIGEST_RE.fullmatch(str(entry.get("digest")))):
            raise IntegrityError("tools.lock.json: %s needs an image and a sha256 digest" % name)
        if entry["source"] == "release":
            for key in PLATFORM_KEYS:
                asset = (entry.get("assets") or {}).get(key)
                if not isinstance(asset, dict) or not _SHA256_RE.fullmatch(str(asset.get("sha256"))):
                    raise IntegrityError("tools.lock.json: %s has no sha256 asset for %s" % (name, key))
    return lock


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


def _env(environ: Mapping[str, str], **extra: str) -> Dict[str, str]:
    env = {k: v for k, v in environ.items() if k in _ENV_KEEP or k.startswith(_ENV_PREFIXES)}
    env["DO_NOT_TRACK"] = "1"
    env.update(extra)
    return env


def _asset(name: str, entry: dict) -> dict:
    return entry["assets"][platform_key()]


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
            if not (directory / _safe_relative(asset["path"])).is_file():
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


def status(lock: dict, environ: Mapping[str, str], runner: Runner) -> List[dict]:
    rows = []
    for name, entry in lock["tools"].items():
        if entry["source"] == "docker":
            installed, detail = _docker_state(name, entry, runner)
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


def release_path(name: str, lock: dict, environ: Mapping[str, str]) -> Path:
    """The installed binary of a release tool; NotInstalled when it is not there."""
    entry = _entry(name, lock)
    if entry["source"] != "release":
        raise ValueError("%s is not a release binary" % name)
    ok, detail = _file_state(name, entry, lock, environ)
    if not ok:
        raise NotInstalled("%s: %s" % (name, detail))
    return install_dir(name, lock, environ) / _safe_relative(_asset(name, entry)["path"])


# ---------------------------------------------------------------- the hardened container command

def _check_network(tool: str, network: str) -> None:
    if network == "none":
        return
    if network == "bridge" and tool in BRIDGE_OK:
        return
    if isinstance(network, str) and (_SCAN_NET_RE.fullmatch(network) or _SHARED_NET_RE.fullmatch(network)):
        return
    raise ValueError("network %r is not allowed for %s" % (network, tool))


def _check_mount(mount: Mount) -> str:
    src = str(mount.src)
    if mount.mode not in ("ro", "rw"):
        raise ValueError("a mount is ro or rw")
    if not os.path.isabs(src):
        raise ValueError("a mount source is an absolute path: a bare name would attach a Docker volume")
    if not src or ":" in src or "," in src or "\n" in src:
        raise ValueError("a mount source may not contain ':' or ','")
    resolved = Path(os.path.realpath(src))
    for candidate in (Path(src), resolved):
        if str(candidate) == "/" or candidate.name == "docker.sock":
            raise ValueError("the root folder and the Docker socket are never mounted")
    if not _CONTAINER_PATH_RE.fullmatch(mount.dst) or ":" in mount.dst:
        raise ValueError("a mount target is an absolute container path")
    return "%s:%s:%s" % (src, mount.dst, mount.mode)


def docker_argv(tool: str, args: Sequence[str], *, lock: dict, network: str = "none", mounts: Sequence[Mount] = (),
                env_names: Sequence[str] = (), workdir: Optional[str] = None, entrypoint: Optional[str] = None,
                labels: Optional[Mapping[str, str]] = None, name: Optional[str] = None,
                detach: bool = False) -> List[str]:
    """The `docker run` command for a pinned image: no network of its own, read-only root, no capabilities,
    nothing the caller did not name. `tool` is the lock entry; `name` is the container name and must be the
    run's forwarder (`qa-<run>-fwd`); a network is `none`, `bridge` (only for `BRIDGE_OK`), `container:qa-<run>-fwd`
    or the run's own `qa-<run>_qa_scan`. Environment variables are passed by name only."""
    ref = image_ref(tool, lock)
    _check_network(tool, network)
    if name is not None and not _FWD_NAME_RE.fullmatch(name):
        raise ValueError("a container name is qa-<run id>-fwd")
    mount_args: List[str] = []
    for mount in mounts:
        mount_args += ["-v", _check_mount(mount)]
    env_args: List[str] = []
    for env_name in env_names:
        if not isinstance(env_name, str) or not _ENV_NAME_RE.fullmatch(env_name):
            raise ValueError("an environment variable is passed by name only: %r" % (env_name,))
        env_args += ["-e", env_name]
    label_args: List[str] = []
    for key, value in (labels or {}).items():
        if not _LABEL_KEY_RE.fullmatch(str(key)) or not _LABEL_VALUE_RE.fullmatch(str(value)):
            raise ValueError("bad label %r" % (key,))
        label_args += ["--label", "%s=%s" % (key, value)]
    if workdir is not None and not _CONTAINER_PATH_RE.fullmatch(workdir):
        raise ValueError("a workdir is an absolute container path")
    argv = ["docker", "run", "--rm"] + (["-d"] if detach else []) + ["--pull", "never"]
    if name is not None:
        argv += ["--name", name]
    argv += ["--network", network, "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--pids-limit", "512", "--memory", "4g", "--tmpfs", "/tmp:rw,noexec,nosuid,size=512m",
             "--user", "%d:%d" % (os.getuid(), os.getgid()), "-e", "DO_NOT_TRACK=1"]
    argv += env_args + mount_args + label_args
    if workdir is not None:
        argv += ["--workdir", workdir]
    if entrypoint is not None:
        argv += ["--entrypoint", entrypoint]
    return argv + [ref] + [str(a) for a in args]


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


def safe_extract(data: bytes, dest: Path) -> None:
    """Unpack a tar.gz held in memory under `dest`; IntegrityError on an absolute or `..` name, a link, a device
    or FIFO, a duplicate, or an archive that is too big. Modes are 0644 or 0755; nothing is setuid."""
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
        if len(members) > MAX_ARCHIVE_MEMBERS:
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
    code, _out, err = runner(argv, env=_env(environ, npm_config_update_notifier="false"), cwd=str(directory),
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
                             env=_env(environ, PLAYWRIGHT_BROWSERS_PATH=str(directory)), timeout=1800.0)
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
    env = _env(environ)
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
            safe_extract(temp.read_bytes(), directory)
            temp.unlink()
        elif asset.get("archive") is None:
            os.replace(str(temp), str(directory / relative))
        else:
            raise IntegrityError("unknown archive kind %r" % (asset.get("archive"),))
        binary = directory / relative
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
