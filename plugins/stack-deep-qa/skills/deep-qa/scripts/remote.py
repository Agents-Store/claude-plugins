"""Run the plugin's own commands on a leased Docker host, and bring the run back.

A Docker host (`lease.py create --purpose docker-host`) is a rented machine whose Docker engine is never reached from here: no `DOCKER_HOST=ssh://`, no tunnel, no port on this server. The
work runs ON the lease. This script moves the project and the plugin there, runs the plugin's commands there over ssh, and fetches the run folder when it is done. The guard, its ledger
and the sandbox all run on the lease, so every port stays there.

    remote.py push    --lease ID --project DIR [--state]     the project's `git archive HEAD` and the plugin (`git archive HEAD`, or its regular files when installed without git), through `tar | ssh`
    remote.py secrets --lease ID (--names A,B | --env-file F) [--yes]   the named variables of THIS command's environment, or the values of a file in `.deep-qa/env/`, into `secrets.env` (mode 0600) over ssh stdin
    remote.py exec    --lease ID [--with-secrets] -- CMD...   CMD ({PLUGIN}, {SECRETS} words replaced) in the remote project, stdin closed, every output line cleaned, the exit code passed through
    remote.py pull    --lease ID --run RUN                    the run folder, into a new folder of the project's `.deep-qa/remote/<lease>`, safely unpacked, its ledger verified
    remote.py status  --lease ID                              the lease record, the remote disk and the count of labelled containers

The remote layout is `~/deep-qa-run/<lease>/{project,plugin,secrets.env}` under the login user.

- Every subcommand refuses a lease that is not in the local lease records, is not a Docker host, is deleted (exit 4) or is past its deadline (exit 4).
- ssh is built only by `lease.ssh_argv` (and the tar copy by `lease.PUSH`): the same options as every other lease call, the lease's private known-hosts file, one key, no agent, no forward.
- `push` puts the line `.deep-qa/` last in the root `.dockerignore` of the copy on the machine (made when the project has none) and in every `*.dockerignore` file of it (one whose last pattern is that line already is left as it is), so a
  build there never copies the state folder into an image; only the archive is changed, never the local project. The summary lists them as `ignore_lines`; a link named like an ignore file is not followed and is listed in `ignore_skipped`.
- `push` sends only what `git archive HEAD` holds, and refuses a project with untracked files. `.deep-qa/` never travels with the project; `--state` sends `.deep-qa/scope.yml` and the
  plain files of `.deep-qa/env/` except `pilot.env` (the Compose file and the seed of a pilot), all mode 0600 in a 0700 folder, and nothing else from `.deep-qa/`, so the run and its confirmation are made
  on the lease (`exec -- ... state.py new-run`, `qa_guard.py scope confirm`) in the controller's own session. The files of `env/` are plain files of a safe name and at most `MAX_SCOPE_BYTES` each, at most
  `MAX_ENV_FILES` of them, never a link or a folder; any other dot-name is skipped, but an env-like name (it ends in `.env` or holds `.env.`: `pilot.env.bak`, `local.env`, `.env`, a leftover `.pilot.env.<hex>.tmp` of an interrupted `pilot_env.py`) is refused (exit 2) before anything is sent: remove it by hand.
- `secrets` is a consent step: without `--yes` it prints the names it would send and exits 3. A value that has the shape of a live credential (`secrets_scrub.production_shaped`) is
  refused, and so is a name that changes how a command runs (`PATH`, `LD_*`, `GIT_*`, `DOCKER_*`, `SSH_*`, `DEEP_QA_*`, `SCW_*`, ...). Values travel on ssh's standard input only, never in an argument, a log or the ledger. A value that the strict env file form of `sandbox.py up --env-file` cannot hold (a single quote, a line break, a NUL) is refused with exit 2 before anything is sent, so the file `secrets` writes is always one that `up --env-file` accepts.
  `--env-file F` reads names and values from one plain file directly inside the project's `.deep-qa/env/` (no link on the path, at most `MAX_ENV_FILE_BYTES`, at most `MAX_ENV_FILE_NAMES` names; the lines are
  `NAME=value` or `NAME='value'`, `#` starts a comment) instead of the environment; the same refusals and the same `--yes` apply, and `--names` and `--env-file` exclude each other.
- `exec` takes an argument list and quotes every word with `shlex.quote`; it never hands a raw string to the remote shell. The word `{PLUGIN}` inside an argument is replaced by the
  remote plugin's path first (`DEEP_QA_PLUGIN` holds it too); the word `{SECRETS}` is replaced by the absolute path of the lease's `secrets.env` (a path, never a value: for `sandbox.py up --env-file {SECRETS}`,
  which reads the file itself), and the command is not run (exit 98) when that file is missing. All that the target and the remote machine print is untrusted: each line goes through `termtext.clean`, and one longer than 64 KiB is replaced by a marker line.
- `pull` leaves the derived folders of the run out at the source (`DERIVED_FOLDERS`: the web project's `node_modules` is a link to the provisioned install, made by `pw_project.py init`),
  and the run's `secrets/` folder (`SECRET_FOLDERS`, matched by its path below the run folder: the role tokens `api_cmd.py login` made on the machine; a token dies with the lease and is never copied),
  unpacks with explicit member checks (absolute and `..` paths, names twice and the size caps are refused; a link, a device or another entry that is not a plain file or folder is skipped, never
  created), into a new folder that must not exist, and verifies the pulled ledger with the guard's own `ledger.verify`. Its summary names what was left out and what was skipped. A chain that does not verify writes `incomplete.json`
  beside the run and exits 5.

Exit codes: 0 ok; 2 bad input or a lease that is refused; 3 `secrets` without `--yes`; 4 a refusal (deleted or expired lease, an unsafe archive) or a failed remote step; 5 unreadable state or a
ledger that does not verify. `exec` returns the remote command's own code instead (255 is ssh's own failure; 97 and 98 are this script's: no project folder, no `secrets.env`).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import io
import json
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import unicodedata
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import cmdkit  # noqa: E402
import envfile  # noqa: E402
from cmdkit import Stop  # noqa: E402
import common  # noqa: E402
from common import paths, write_json_atomic  # noqa: E402
import importkit  # noqa: E402
import lease  # noqa: E402
import ledger  # noqa: E402
from masking import plain_text  # noqa: E402
import secrets_scrub  # noqa: E402
import state as state_mod  # noqa: E402
import termtext  # noqa: E402

PLACEHOLDER = "{PLUGIN}"                       # inside an `exec` argument: the remote plugin's absolute path, put in before the word is quoted
SECRETS_PLACEHOLDER = "{SECRETS}"              # inside an `exec` argument: the absolute path of the lease's `secrets.env`, for a command that reads the file itself (`sandbox.py up --env-file`)
PLUGIN_VAR = "DEEP_QA_PLUGIN"
PROJECT = "project"
PLUGIN = "plugin"
SECRETS_FILE = "secrets.env"
INCOMPLETE = "incomplete.json"
SCHEMA_INCOMPLETE = "deep-qa/remote-incomplete@1"
SCHEMA_PULL = "deep-qa/remote-pull@1"
PLUGIN_ROOT = Path(__file__).resolve().parents[3]       # the plugin that is sent: `skills/deep-qa/scripts/remote.py` is three folders below it

MAX_ARCHIVE_BYTES = 512 * 1024 ** 2            # push: the most one `git archive` may hold
MAX_SCOPE_BYTES = 1024 * 1024
MAX_PULL_FILE_BYTES = 256 * 1024 ** 2          # pull: the most one file of the run may hold,
MAX_PULL_TOTAL_BYTES = 2 * 1024 ** 3           # the most all of them may hold,
MAX_PULL_MEMBERS = 50_000                      # the most entries the archive may have,
MAX_NAME_CHARS = 1024
MAX_DEPTH = 40
PUSH_TIMEOUT_S = 900.0
PULL_TIMEOUT_S = 1800.0
SMALL_TIMEOUT_S = 120.0
LINE_CAP = 64 * 1024                           # `exec` reads its output in lines of at most this many bytes
CHUNK = 1024 * 1024
ERROR_CAP = 64 * 1024                          # of a failed step's standard error, this much is kept
# Folders the plugin derives on the machine, never results: `pw_project.py init` links `web/project/node_modules` to the provisioned `web-node` install (a link out of the run folder, and an install if
# it were a copy). `pull` leaves a folder of this name out of the archive at the source and names it in its summary.
DERIVED_FOLDERS = ("node_modules",)
SECRET_FOLDERS = ("secrets",)          # plan 6, B5: `runs/<run>/secrets/` holds the role tokens a login made on this machine; matched by path below the run folder, never copied
MAX_LISTED = 50                                # of what a pull left out or skipped, this many are named in its summary (the total is given too)

_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}", re.ASCII)
_HOME_RE = re.compile(r"/[A-Za-z0-9._/+@=-]{1,300}", re.ASCII)
_SHA_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.ASCII)
MAX_NAMES = 50
MAX_ENV_FILE_NAMES = envfile.MAX_NAMES                       # `secrets --env-file`: a Compose stack names more variables than `--names` is meant for
MAX_ENV_FILE_BYTES = envfile.MAX_BYTES
MAX_ENV_FILES = 50                             # `push --state`: the most files of `.deep-qa/env/` that travel
ENV_FOLDER = "env"
PILOT_ENV = "pilot.env"                        # written by pilot_env.py; reaches the machine only through `secrets --env-file`
_ENV_FILE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)
# A secret is sourced with `set -a` into the one command that asks for it, so a name that changes how that command runs is a way to run something else (the list is `envfile`'s, shared with
# `sandbox.py up --env-file`); the key of the lease's own ssh login is refused here too.
REFUSED_NAME_PREFIXES = envfile.REFUSED_NAME_PREFIXES
REFUSED_NAMES = envfile.REFUSED_NAMES | frozenset((lease.SSH_KEY_VAR.upper(),))

# ---------------------------------------------------------------- patchable seams (a test never starts ssh)

SPAWN: Callable[..., Any] = subprocess.Popen   # starts every ssh process of this script, `argv` being what `lease.ssh_argv` built; the copy of `push` goes through `lease.PUSH`


# ---------------------------------------------------------------- the lease

def _lease(root: Path, lease_id: str) -> dict:
    """The record of a Docker host that may be used now. Exit 2 for an id that is not in the local records or a lease that is not a Docker host; exit 4 for one that is deleted or past its deadline."""
    rec = lease.get_record(root, lease_id, need_server=True)
    if rec.get("kind") != lease.KIND_METAL or rec.get("purpose") != "docker-host" or rec.get("engine") != "ssh":
        raise Stop(2, "lease %s is not a Docker host (create it with `lease.py create --purpose docker-host`)" % plain_text(lease_id, 40))
    if rec.get("deleted_at"):
        raise Stop(4, "lease %s is deleted" % plain_text(lease_id, 40))
    deadline = lease.parse_stamp(rec.get("deadline_at"))
    if deadline is None:
        raise Stop(4, "lease %s has no readable deadline: it is refused" % plain_text(lease_id, 40))
    if lease.CLOCK() >= deadline:
        raise Stop(4, "lease %s is past its deadline: its machine is being deleted" % plain_text(lease_id, 40))
    return rec


def _base(lease_id: str) -> str:
    """The lease's folder on the machine, relative to the login's home (where an ssh command starts)."""
    return "%s/%s" % (lease.REMOTE_DIR, lease_id)


def _ssh_env(environ: Mapping[str, str]) -> Dict[str, str]:
    return {k: environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL") if k in environ}


def _argv(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], command: str) -> List[str]:
    return lease.ssh_argv(rec, environ, command, root)


def _remote_text(data: bytes, limit: int = 200) -> str:
    """What the machine printed, as one line a reader can trust: cleaned of escape sequences, cut, and with the project's secret values hidden."""
    text = termtext.clean(data[-ERROR_CAP:]).text
    return secrets_scrub.scrub(plain_text(text.strip()[-limit:], limit))


def _ssh(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], command: str, *, data: Optional[bytes] = None,
         timeout: float = SMALL_TIMEOUT_S) -> Tuple[int, bytes, bytes]:
    """One ssh call with `command` as the remote command line: `(code, standard output, standard error)`. `data` goes to the remote standard input (a value never goes in an argument); with none the
    remote standard input is closed. A call that outlasts `timeout` is killed (code 124)."""
    argv = _argv(root, rec, environ, command)
    proc = SPAWN(argv, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_ssh_env(environ))
    try:
        out, err = proc.communicate(data, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return 124, b"", b"the call timed out"
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    return proc.returncode, out or b"", err or b""


def _step(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], command: str, what: str, *, data: Optional[bytes] = None, timeout: float = SMALL_TIMEOUT_S) -> bytes:
    """`_ssh` that must succeed: its standard output, or Stop 4 naming `what` and the cleaned end of its standard error."""
    code, out, err = _ssh(root, rec, environ, command, data=data, timeout=timeout)
    if code != 0:
        shown = _remote_text(err)
        raise Stop(4, "%s failed (exit %d)%s" % (what, code, ": " + shown if shown else ""))
    return out


def _note(root: Path, rec: Mapping[str, Any], detail: Mapping[str, Any]) -> None:
    """The ledger note of one step, on the lease's run and on no surface (infrastructure, like the sandbox's). A note the guard cannot write is a warning: the step has happened either way."""
    try:
        common.note(root, str(rec["run_id"]), dict(detail), surface=None)
    except common.LedgerNoteError:
        cmdkit.warn("the ledger note could not be written")


def _emit(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, indent=2) + "\n")


# ---------------------------------------------------------------- git

def _git_env() -> Dict[str, str]:
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL") if k in os.environ}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return env


def _git(folder: Path, *args: str, timeout: float = 300.0) -> Tuple[int, bytes, bytes]:
    argv = ["git", "-c", "core.fsmonitor=false", "-c", "core.quotepath=off", *args]
    try:
        done = subprocess.run(argv, cwd=str(folder), stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, env=_git_env())
    except FileNotFoundError:
        raise Stop(2, "git is not installed: the project and the plugin are sent as `git archive HEAD`") from None
    except subprocess.TimeoutExpired:
        raise Stop(4, "git did not finish in time") from None
    return done.returncode, done.stdout, done.stderr


def _head(folder: Path, what: str) -> str:
    code, out, _err = _git(folder, "rev-parse", "--verify", "HEAD")
    sha = out.decode("ascii", "replace").strip()
    if code != 0 or _SHA_RE.fullmatch(sha) is None:
        raise Stop(2, "%s is not a git work tree with a commit: only a commit is sent" % what)
    return sha


def _untracked(project: Path) -> List[str]:
    """The files of the project that git does not track and does not ignore (the state folder is not counted: it never travels with the project)."""
    code, out, err = _git(project, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", ".", ":(exclude).deep-qa")
    if code != 0:
        raise Stop(2, "git status failed in the project: %s" % plain_text(err.decode("utf-8", "replace").strip()[-200:], 200))
    found = []
    for entry in out.split(b"\0"):
        if entry.startswith(b"?? "):
            found.append(plain_text(entry[3:].decode("utf-8", "replace"), 120))
    return found


def _archive(folder: Path, target: Path, *pathspec: str) -> int:
    code, _out, err = _git(folder, "archive", "--format=tar", "-o", str(target), "HEAD", *(("--",) + pathspec if pathspec else ()))
    if code != 0:
        raise Stop(4, "git archive failed: %s" % plain_text(err.decode("utf-8", "replace").strip()[-200:], 200))
    size = os.stat(str(target)).st_size
    if size > MAX_ARCHIVE_BYTES:
        raise Stop(2, "the archive is larger than %d MiB: a project and a plugin that big are not copied" % (MAX_ARCHIVE_BYTES >> 20))
    return size


# ---------------------------------------------------------------- the state folder out of the build contexts

STATE_IGNORE_LINE = ".deep-qa/"
IGNORE_SUFFIX = ".dockerignore"
MAX_IGNORE_BYTES = 1024 * 1024
MAX_LISTED_IGNORE = 50                         # of the ignore files a push changed or left alone, this many are named in its summary (the total is given too)


def _last_pattern(text: str) -> Optional[str]:
    """The last line of an ignore file that is neither blank nor a comment, stripped; None when there is none."""
    last: Optional[str] = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            last = stripped
    return last


def _ignore_the_state(source: Path, target: Path) -> Tuple[List[str], List[str]]:
    """Copy the project archive `source` to `target`, with `.deep-qa/` as the last line of the root `.dockerignore` (made when the project has none) and of every `*.dockerignore` file of the copy, so a build on
    the machine never puts the guard's state folder (`push --state` puts `scope.yml` and `env/` there) into an image. A file whose last pattern is that line already is left as it is. Only the archive is
    changed: the local project never is. A link or another entry that is not a plain file named like an ignore file, or one over `MAX_IGNORE_BYTES`, is not followed or changed: it is listed as skipped
    (the sandbox on the machine refuses such an ignore file when it checks the build). Returns `(paths changed or made, paths skipped)`."""
    changed: List[str] = []
    skipped: List[str] = []
    seen_root = False
    with tarfile.open(str(source), "r:") as src, tarfile.open(str(target), "w", format=tarfile.PAX_FORMAT) as dst:
        for member in src:
            name = posixpath.normpath(member.name)
            if posixpath.basename(name).endswith(IGNORE_SUFFIX):
                if name == IGNORE_SUFFIX:
                    seen_root = True
                if not member.isreg() or member.size > MAX_IGNORE_BYTES:
                    skipped.append(name)
                else:
                    handle = src.extractfile(member)
                    data = handle.read() if handle is not None else b""
                    if _last_pattern(data.decode("utf-8", "replace")) != STATE_IGNORE_LINE:
                        data += (b"" if not data or data.endswith(b"\n") else b"\n") + STATE_IGNORE_LINE.encode() + b"\n"
                        member.size = len(data)
                        changed.append(name)
                    dst.addfile(member, io.BytesIO(data))
                    continue
            if member.isreg():
                dst.addfile(member, src.extractfile(member))
            else:
                dst.addfile(member)
        if not seen_root:
            made = tarfile.TarInfo(IGNORE_SUFFIX)
            body = (STATE_IGNORE_LINE + "\n").encode()
            made.size, made.mode, made.mtime = len(body), 0o644, 0
            dst.addfile(made, io.BytesIO(body))
            changed.append(IGNORE_SUFFIX)
    return changed, skipped


# ---------------------------------------------------------------- the plugin without git

PLUGIN_SKIP_DIRS = frozenset((".git", "__pycache__"))
PLUGIN_SKIP_SUFFIX = (".pyc",)
PLUGIN_TRACKED_FILE = "skills/deep-qa/scripts/remote.py"     # the plugin's own checkout tracks this file; an install copied out of a marketplace has no `.git`, or sits in somebody else's repository


def _plugin_is_checkout(folder: Path) -> bool:
    code, _out, _err = _git(folder, "ls-files", "--error-unmatch", "--", PLUGIN_TRACKED_FILE)
    return code == 0


def _plugin_files(folder: Path) -> List[Tuple[str, str]]:
    """`(relative path, absolute path)` of every regular file of an installed plugin, sorted; `.git`, `__pycache__` and `*.pyc` are skipped. A link, a device or any other kind of entry is refused."""
    found: List[Tuple[str, str]] = []
    for here, dirs, files in os.walk(str(folder), followlinks=False):
        kept = []
        for name in sorted(dirs):
            full = os.path.join(here, name)
            if name in PLUGIN_SKIP_DIRS:
                continue
            if os.path.islink(full):
                raise Stop(2, "refused: the plugin folder holds a link (%s): only regular files are sent" % plain_text(os.path.relpath(full, str(folder)), 120))
            kept.append(name)
        dirs[:] = kept
        for name in sorted(files):
            full = os.path.join(here, name)
            rel = os.path.relpath(full, str(folder)).replace(os.sep, "/")
            if name.endswith(PLUGIN_SKIP_SUFFIX):
                continue
            info = os.lstat(full)
            if not stat.S_ISREG(info.st_mode):
                raise Stop(2, "refused: the plugin folder holds %s that is not a regular file: only regular files are sent" % plain_text(rel, 120))
            found.append((rel, full))
    found.sort()
    return found


def _pack_plugin(folder: Path, target: Path) -> Tuple[str, int]:
    """A tar archive of an installed plugin without `.git`, and its identity: `sha256:` plus the sha256 of the canonical listing, which is the JSON array of `[path, mode, sha256 of the content]`
    of every file, sorted by path, the mode being 0755 for a file that anyone can execute and 0644 otherwise. Two installs of the same content have the same identity."""
    listing: List[List[str]] = []
    total = 0
    with tarfile.open(str(target), "w", format=tarfile.PAX_FORMAT) as archive:
        for rel, full in _plugin_files(folder):
            try:
                fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            except OSError:
                raise Stop(2, "refused: %s of the plugin folder cannot be read as a plain file" % plain_text(rel, 120)) from None
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise Stop(2, "refused: %s of the plugin folder is not a regular file" % plain_text(rel, 120))
                total += info.st_size
                if total > MAX_ARCHIVE_BYTES:
                    raise Stop(2, "the plugin is larger than %d MiB: it is not copied" % (MAX_ARCHIVE_BYTES >> 20))
                with os.fdopen(os.dup(fd), "rb") as handle:
                    data = handle.read()
            finally:
                os.close(fd)
            mode = 0o755 if info.st_mode & 0o111 else 0o644
            listing.append([rel, "%04o" % mode, hashlib.sha256(data).hexdigest()])
            member = tarfile.TarInfo(rel)
            member.size, member.mode, member.mtime, member.uid, member.gid, member.uname, member.gname = len(data), mode, 0, 0, 0, "", ""
            archive.addfile(member, io.BytesIO(data))
    identity = "sha256:" + hashlib.sha256(json.dumps(listing, separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()
    return identity, os.stat(str(target)).st_size


# ---------------------------------------------------------------- push

def _read_scope(project: Path) -> bytes:
    """`.deep-qa/scope.yml` of the project: a plain file (never a link), at most `MAX_SCOPE_BYTES`."""
    paths.check_state_dir(project)
    path = paths.scope_file(project)
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise Stop(2, "--state: the project has no .deep-qa/scope.yml (a link or a missing file does not count)") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SCOPE_BYTES:
            raise Stop(2, "--state: .deep-qa/scope.yml is not a plain file of at most %d bytes" % MAX_SCOPE_BYTES)
        chunks = []
        while True:
            block = os.read(fd, CHUNK)
            if not block:
                break
            chunks.append(block)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _env_like(name: str) -> bool:
    lowered = name.lower()
    return lowered.endswith(".env") or ".env." in lowered


def _read_env_files(project: Path) -> List[Tuple[str, bytes]]:
    """The plain files of `.deep-qa/env/` that travel with `--state`: every one except `pilot.env` and the names that start with a dot. Any other file whose lowercase name ends in `.env` or holds `.env.`
    (`pilot.env.bak`, `local.env`, `.env`) is `Stop(2)` before anything is sent: it may hold values that `--state` must never carry. A link, a folder, an odd name, a file over `MAX_SCOPE_BYTES` or more than
    `MAX_ENV_FILES` files is `Stop(2)`: nothing is sent."""
    paths.check_state_dir(project)
    folder = paths.state_dir(project) / ENV_FOLDER
    try:
        info = os.lstat(str(folder))
    except FileNotFoundError:
        return []
    except OSError:
        raise Stop(2, "--state: .deep-qa/env cannot be looked at") from None
    if not stat.S_ISDIR(info.st_mode):
        raise Stop(2, "--state: .deep-qa/env is a link or not a folder")
    try:
        with os.scandir(str(folder)) as scan:
            names = sorted(entry.name for entry in scan)
    except OSError:
        raise Stop(2, "--state: .deep-qa/env cannot be read") from None
    found: List[Tuple[str, bytes]] = []
    for name in names:
        if name != PILOT_ENV and _env_like(name):
            raise Stop(2, "--state: .deep-qa/env/%s looks like an env file (its name ends in .env or holds .env.): values go to a lease only through `secrets --env-file` from pilot.env, so rename or remove it; nothing was sent"
                       % plain_text(name, 60))
        if name == PILOT_ENV or name.startswith("."):
            continue
        if _ENV_FILE_NAME_RE.fullmatch(name) is None:
            raise Stop(2, "--state: .deep-qa/env holds a file whose name is not plain (%s): letters, digits, `.`, `_` and `-` only" % plain_text(name, 60))
        if len(found) >= MAX_ENV_FILES:
            raise Stop(2, "--state: .deep-qa/env holds more than %d files" % MAX_ENV_FILES)
        try:
            found.append((name, importkit.read_plain(folder / name, MAX_SCOPE_BYTES, base=project)))
        except importkit.Skip:
            raise Stop(2, "--state: .deep-qa/env/%s is not a plain file of at most %d bytes (a link or a folder does not count)" % (name, MAX_SCOPE_BYTES)) from None
    return found


def _scope_tar(target: Path, data: bytes, env_files: Sequence[Tuple[str, bytes]] = ()) -> int:
    """A tar archive of `scope.yml` and, when there are any, `env/<file>` (mode 0600; the folder `env` 0700), owned by nobody in particular."""
    with tarfile.open(str(target), "w") as archive:
        member = tarfile.TarInfo("scope.yml")
        member.size, member.mode, member.mtime, member.uid, member.gid, member.uname, member.gname = len(data), 0o600, 0, 0, 0, "", ""
        archive.addfile(member, io.BytesIO(data))
        if env_files:
            folder = tarfile.TarInfo(ENV_FOLDER)
            folder.type, folder.mode, folder.mtime, folder.uid, folder.gid, folder.uname, folder.gname = tarfile.DIRTYPE, 0o700, 0, 0, 0, "", ""
            archive.addfile(folder)
            for name, body in env_files:
                member = tarfile.TarInfo("%s/%s" % (ENV_FOLDER, name))
                member.size, member.mode, member.mtime, member.uid, member.gid, member.uname, member.gname = len(body), 0o600, 0, 0, 0, "", ""
                archive.addfile(member, io.BytesIO(body))
    return os.stat(str(target)).st_size


def _send(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], tar_file: Path, command: str, what: str) -> None:
    code, message = lease.PUSH(["cat", str(tar_file)], _argv(root, rec, environ, command), PUSH_TIMEOUT_S, _ssh_env(environ))
    if code != 0:
        raise Stop(4, "sending %s to the machine failed: %s" % (what, plain_text(message, 200)))


def cmd_push(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rec = _lease(root, args.lease)
    project = Path(os.path.abspath(args.project))
    if not project.is_dir():
        raise Stop(2, "--project is not a directory")
    project_sha = _head(project, "the project")
    checkout = _plugin_is_checkout(PLUGIN_ROOT)
    plugin_sha = _head(PLUGIN_ROOT, "the plugin") if checkout else None
    loose = _untracked(project)
    if loose:
        raise Stop(2, "refused: %d file(s) of the project are neither tracked nor ignored, and only `git archive HEAD` is sent: commit them or ignore them (%s%s)"
                   % (len(loose), ", ".join(loose[:5]), ", ..." if len(loose) > 5 else ""))
    scope = _read_scope(project) if args.state else None
    env_files = _read_env_files(project) if args.state else []
    base = _base(args.lease)
    run_dir = paths.run_dir(root, str(rec["run_id"]))
    try:
        state_mod.check_engine(run_dir, args.lease, "ssh")                    # before anything leaves: a run bound to another engine is refused here, a run without a plan too
    except state_mod.InputError as exc:
        raise Stop(2, str(exc))
    except ValueError:
        raise Stop(2, "the run %s has no readable plan.json: make the run again with state.py new-run" % plain_text(str(rec["run_id"]), 40)) from None
    sent = 0
    with tempfile.TemporaryDirectory(prefix="deepqa-push-") as scratch:
        folder = Path(scratch)
        project_tar, plugin_tar, scope_tar = folder / "project.tar", folder / "plugin.tar", folder / "scope.tar"
        _archive(project, project_tar, ".", ":(exclude).deep-qa")
        ignore_changed, ignore_skipped = _ignore_the_state(project_tar, folder / "project-ignored.tar")
        os.replace(str(folder / "project-ignored.tar"), str(project_tar))
        sent += os.stat(str(project_tar)).st_size
        if checkout:
            sent += _archive(PLUGIN_ROOT, plugin_tar)
        else:
            plugin_sha, plugin_size = _pack_plugin(PLUGIN_ROOT, plugin_tar)
            sent += plugin_size
        _send(root, rec, environ, project_tar,
              "mkdir -p {b}/{p} && find {b}/{p} -mindepth 1 -maxdepth 1 ! -name .deep-qa -exec rm -rf {{}} + && tar -xf - -C {b}/{p}".format(b=base, p=PROJECT), "the project")
        _send(root, rec, environ, plugin_tar, "rm -rf {b}/{g} && mkdir -p {b}/{g} && tar -xf - -C {b}/{g}".format(b=base, g=PLUGIN), "the plugin")
        if scope is not None:
            sent += _scope_tar(scope_tar, scope, env_files)
            folder_state = "{b}/{p}/.deep-qa".format(b=base, p=PROJECT)
            _send(root, rec, environ, scope_tar,
                  "umask 077 && mkdir -p {d} && chmod 700 {d} && rm -rf {d}/{e} && tar -xf - -C {d} --no-same-permissions && chmod 600 {d}/scope.yml"
                  " && if [ -d {d}/{e} ]; then chmod 700 {d}/{e} && find {d}/{e} -type f -exec chmod 600 {{}} +; fi".format(d=folder_state, e=ENV_FOLDER), "the scope")
    try:
        state_mod.bind_engine(run_dir, args.lease, "ssh")                      # only now: every archive was sent
    except state_mod.InputError as exc:
        raise Stop(2, str(exc))
    except ValueError:
        raise Stop(2, "the run %s has no readable plan.json: make the run again with state.py new-run" % plain_text(str(rec["run_id"]), 40)) from None
    detail = {"remote": "push", "lease": args.lease, "project_sha": project_sha, "plugin_sha": plugin_sha, "bytes": sent, "state": scope is not None, "ignore_lines": len(ignore_changed)}
    if ignore_skipped:
        detail["ignore_skipped"] = len(ignore_skipped)
    if env_files:
        detail["env_files"] = len(env_files)
    _note(root, rec, detail)
    shown: Dict[str, Any] = {"lease": args.lease, "project_sha": project_sha, "plugin_sha": plugin_sha, "bytes": sent,
                             "ignore_lines": [plain_text(path, 120) for path in ignore_changed[:MAX_LISTED_IGNORE]]}      # the files of the copy that got the `.deep-qa/` line
    if len(ignore_changed) > MAX_LISTED_IGNORE:
        shown["ignore_lines_total"] = len(ignore_changed)
    if ignore_skipped:
        shown["ignore_skipped"] = [plain_text(path, 120) for path in ignore_skipped[:MAX_LISTED_IGNORE]]            # links and the like: not followed, not changed
    if scope is not None:
        shown["state"] = ["scope.yml"] + ["%s/%s" % (ENV_FOLDER, name) for name, _body in env_files]
    _emit(shown)
    return 0


# ---------------------------------------------------------------- secrets

def _env_file_values(root: Path, given: str) -> Dict[str, str]:
    """The `NAME=value` pairs of one plain file directly inside the project's `.deep-qa/env/` (no link on the path), in file order. A value is the text after the first `=`, or the text between one pair of single
    quotes (`pilot_env.py` writes those); a blank line and a line that starts with `#` are skipped. A name twice, a line that is no assignment or a file over the caps is `Stop(2)`, never quoting the line."""
    real_root = Path(os.path.realpath(str(root)))
    absolute = Path(os.path.abspath(given))
    path = Path(os.path.realpath(str(absolute.parent))) / absolute.name
    if path.parent != real_root / paths.STATE_DIR / ENV_FOLDER:
        raise Stop(2, "--env-file must be a file directly inside the project's .deep-qa/%s/" % ENV_FOLDER)
    try:
        text = importkit.read_plain(path, MAX_ENV_FILE_BYTES, base=real_root).decode("utf-8")
    except importkit.Skip:
        raise Stop(2, "--env-file is not a plain file of at most %d bytes (a link on the path does not count)" % MAX_ENV_FILE_BYTES) from None
    except UnicodeDecodeError:
        raise Stop(2, "--env-file is not UTF-8 text") from None
    try:
        return envfile.parse(text, max_names=MAX_ENV_FILE_NAMES)
    except envfile.EnvFileError as exc:
        raise Stop(2, "--env-file %s" % exc) from None


def cmd_secrets(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rec = _lease(root, args.lease)
    if args.env_file is not None:
        values = _env_file_values(root, args.env_file)
        names = list(values)
    else:
        names = args.names.split(",") if args.names else []
        if not names or len(names) > MAX_NAMES or len(set(names)) != len(names) or any(_NAME_RE.fullmatch(n) is None for n in names):
            raise Stop(2, "--names is a comma-separated list of 1 to %d distinct variable names" % MAX_NAMES)
        values = {}
    for name in names:
        if name.upper() in REFUSED_NAMES or name.upper().startswith(REFUSED_NAME_PREFIXES):
            raise Stop(2, "refused: %s is a credential of this plugin's own or a setting that changes how a command runs (shell, loader, interpreter, git, docker, ssh): it never goes to a rented machine" % name)
    if args.env_file is None:
        missing = [n for n in names if not environ.get(n)]
        if missing:
            raise Stop(2, "not set in this command's environment: %s" % ", ".join(missing))
        values = {n: environ[n] for n in names}
    shaped = [(n, secrets_scrub.production_shape(values[n])) for n in names]
    shaped = [(n, label) for n, label in shaped if label is not None]
    if shaped:
        raise Stop(2, "refused: %s ha%s the shape of a live credential (%s): no production secret goes to a rented machine"
                   % (", ".join(n for n, _l in shaped), "s" if len(shaped) == 1 else "ve", ", ".join(sorted({label for _n, label in shaped}))))
    try:
        lines = [envfile.line_for(name, values[name]) for name in names]                   # a value that the strict form cannot hold is refused here, before anything is sent
    except envfile.EnvFileError as exc:
        raise Stop(2, "refused: %s" % exc) from None
    text = "".join(line + "\n" for line in lines)
    if not args.yes:
        _emit({"lease": args.lease, "would_send": names, "consent": "needed: run it again with --yes to send these to the machine"})
        cmdkit.warn("nothing was sent: --yes is the consent to put these %d value(s) on the rented machine" % len(names))
        return 3
    target = "%s/%s" % (_base(args.lease), SECRETS_FILE)
    _step(root, rec, environ, "umask 077 && mkdir -p {b} && cat > {t}.new && chmod 600 {t}.new && mv -f {t}.new {t}".format(b=_base(args.lease), t=target),
          "writing secrets.env", data=text.encode("utf-8"))
    _note(root, rec, {"remote": "secrets", "lease": args.lease, "names": names})
    _emit({"lease": args.lease, "sent": names})
    return 0


# ---------------------------------------------------------------- exec

def _word(text: str, plugin: str, secrets: str = "") -> str:
    return shlex.quote(text.replace(PLACEHOLDER, plugin).replace(SECRETS_PLACEHOLDER, secrets))


def exec_command(lease_id: str, home: str, argv: Sequence[str], with_secrets: bool) -> str:
    """The one command line the remote shell gets for `exec`: the plugin's path put into the words that name it, then every word quoted, behind `exec --` so that no word of `argv` is read as an option of `exec`. Nothing of `argv` is ever left for the shell to read."""
    base = "%s/%s" % (home, _base(lease_id))
    plugin = "%s/%s" % (base, PLUGIN)
    parts = ["%s=%s; export %s" % (PLUGIN_VAR, shlex.quote(plugin), PLUGIN_VAR), "cd %s || exit 97" % shlex.quote("%s/%s" % (base, PROJECT))]
    secrets_path = "%s/%s" % (base, SECRETS_FILE)
    secrets = shlex.quote(secrets_path)
    if with_secrets:
        parts.append("[ -r %s ] || exit 98; set -a; . %s; set +a" % (secrets, secrets))
    elif any(SECRETS_PLACEHOLDER in w for w in argv):
        parts.append("[ -r %s ] || exit 98" % secrets)                    # a command that is given the file's path needs the file; its own error would not say which one is missing
    parts.append("exec -- " + " ".join(_word(w, plugin, secrets_path) for w in argv))      # `--` first: bash's `exec` takes options (`-c`, `-l`, `-a NAME`), and a command word that starts with `-` must never be read as one
    return "; ".join(parts)


def _remote_home(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str]) -> str:
    out = _step(root, rec, environ, 'printf %s "$HOME"', "reading the login's home folder")
    home = out.decode("utf-8", "replace")
    if _HOME_RE.fullmatch(home) is None:
        raise Stop(4, "the machine's home folder is not a plain absolute path")
    return home


def _pump(pipe: Any, sink: Any, lock: threading.Lock, root: Path, stream: str = "stdout") -> None:
    """Copy `pipe` to `sink` line by line: each line cleaned of escape sequences and with the project's secret values hidden. A line is cleaned and scrubbed whole: one longer than `LINE_CAP`
    is never printed in pieces (a value or an escape sequence could straddle the cut), it is read to its end and replaced by one marker line that says how much was dropped."""
    while True:
        chunk = pipe.readline(LINE_CAP)
        if not chunk:
            return
        if len(chunk) >= LINE_CAP and not chunk.endswith(b"\n"):
            dropped = len(chunk)
            while True:
                more = pipe.readline(LINE_CAP)
                if not more:
                    break
                dropped += len(more) - (1 if more.endswith(b"\n") else 0)
                if more.endswith(b"\n"):
                    break
            text = "[deep-qa: a line of %s longer than %d bytes was dropped: %d bytes]\n" % (stream, LINE_CAP, dropped)
        else:
            text = secrets_scrub.scrub(termtext.clean(chunk).text, root)
            if not text.endswith("\n"):
                text += "\n"
        with lock:
            sink.write(text)
            sink.flush()


def cmd_exec(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rec = _lease(root, args.lease)
    words = list(args.command)
    if words and words[0] == "--":
        words = words[1:]
    if not words:
        raise Stop(2, "exec needs a command after --")
    home = _remote_home(root, rec, environ)
    command = exec_command(args.lease, home, words, args.with_secrets)
    proc = SPAWN(_argv(root, rec, environ, command), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_ssh_env(environ))
    lock = threading.Lock()
    pumps = [threading.Thread(target=_pump, args=(proc.stdout, sys.stdout, lock, root, "stdout"), daemon=True),
             threading.Thread(target=_pump, args=(proc.stderr, sys.stderr, lock, root, "stderr"), daemon=True)]
    try:
        for thread in pumps:
            thread.start()
        code = proc.wait()
        for thread in pumps:
            thread.join()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
    code = code if code >= 0 else 128 - code
    _note(root, rec, {"remote": "exec", "lease": args.lease, "command": plain_text(os.path.basename(words[0].replace(PLACEHOLDER, "")), 60), "words": len(words), "secrets": bool(args.with_secrets), "exit": code})
    return code


# ---------------------------------------------------------------- pull

def _ensure_private_dir(path: Path) -> None:
    """A real folder (never a link) of mode 0700, created when it is not there."""
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        os.mkdir(str(path), 0o700)
        return
    if not stat.S_ISDIR(info.st_mode):
        raise Stop(5, "%s is a link or not a folder" % plain_text(path.name, 60))


def _download(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], command: str, target: Path) -> int:
    """The standard output of `command` into `target`, at most `MAX_PULL_TOTAL_BYTES` + the archive's own overhead; the size, or Stop 4."""
    limit = MAX_PULL_TOTAL_BYTES + MAX_PULL_MEMBERS * 1024
    proc = SPAWN(_argv(root, rec, environ, command), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_ssh_env(environ))
    errors: List[bytes] = []

    def drain() -> None:
        errors.append(proc.stderr.read(ERROR_CAP) or b"")
        while proc.stderr.read(CHUNK):
            pass

    reader = threading.Thread(target=drain, daemon=True)
    timer = threading.Timer(PULL_TIMEOUT_S, proc.kill)
    total = 0
    try:
        reader.start()
        timer.start()
        with open(str(target), "wb") as handle:
            while True:
                block = proc.stdout.read(CHUNK)
                if not block:
                    break
                total += len(block)
                if total > limit:
                    proc.kill()
                    raise Stop(4, "refused: the run folder on the machine is larger than %d MiB" % (MAX_PULL_TOTAL_BYTES >> 20))
                handle.write(block)
        code = proc.wait()
        reader.join()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        timer.cancel()
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
    if code != 0:
        shown = _remote_text(errors[0] if errors else b"")
        raise Stop(4, "fetching the run folder failed (exit %d)%s" % (code, ": " + shown if shown else ""))
    return total


def _pull_command(lease_id: str, run_id: str) -> str:
    """The remote command that writes the run folder as a tar archive on standard output, without the derived folders (`tar` matches a name below any folder, `--no-anchored`)."""
    excluded = " ".join(["--exclude=%s" % shlex.quote(name) for name in DERIVED_FOLDERS]
                        + ["--exclude=%s" % shlex.quote("%s/%s" % (run_id, name)) for name in SECRET_FOLDERS])
    return "cd {b}/{p}/.deep-qa/runs && tar -cf - {x} -- {r}".format(b=_base(lease_id), p=PROJECT, x=excluded, r=run_id)


def _left_out(root: Path, rec: Mapping[str, Any], environ: Mapping[str, str], lease_id: str, run_id: str) -> List[str]:
    """What `_pull_command` leaves out of the run folder, as paths below it (what the machine says is data: only a path that starts with the run id is kept, cleaned and cut)."""
    names = " -o ".join(["-name %s" % shlex.quote(name) for name in DERIVED_FOLDERS]
                        + ["-path %s" % shlex.quote("%s/%s" % (run_id, name)) for name in SECRET_FOLDERS])
    command = "cd {b}/{p}/.deep-qa/runs 2>/dev/null && find {r} \\( {n} \\) -prune -print 2>/dev/null; true".format(b=_base(lease_id), p=PROJECT, r=run_id, n=names)
    found: List[str] = []
    for line in _step(root, rec, environ, command, "listing the derived folders of the run").decode("utf-8", "replace").splitlines():
        if line.startswith(run_id + "/"):
            found.append(plain_text(line[len(run_id) + 1:], 120))
    return sorted(found)


def _listed(items: Sequence[Any]) -> List[Any]:
    return list(items[:MAX_LISTED])


def _member_parts(name: str, run_id: str) -> Tuple[str, ...]:
    """The path of an archive member below the run folder, as a tuple of names; Stop 4 for anything that is not a plain relative path inside `<run id>/`."""
    if not name or len(name) > MAX_NAME_CHARS or name.startswith("/") or "\\" in name:
        raise Stop(4, "refused: the archive holds an absolute path or an unusable name")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or parts[0] != run_id or len(parts) > MAX_DEPTH:
        raise Stop(4, "refused: the archive holds a path outside the run folder")
    for part in parts:
        if part == ".." or any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in part):
            raise Stop(4, "refused: the archive holds a path with .. or a control character")
    return tuple(parts[1:])


def _kind_word(member: "tarfile.TarInfo") -> str:
    if member.issym() or member.islnk():
        return "link"
    if member.ischr() or member.isblk():
        return "device"
    if member.isfifo():
        return "fifo"
    return "other"


def _check_archive(archive: "tarfile.TarFile", run_id: str) -> Tuple[List[Tuple["tarfile.TarInfo", Tuple[str, ...]]], List[Dict[str, str]]]:
    """`(members, skipped)`, checked before anything is written. Members: regular files and folders, plain paths below the run folder, no name twice, the size caps. Skipped: a link, a device,
    a fifo or any other entry that is not a plain file or folder, as `{"path", "kind"}`: it is never created here, whatever it points at. A path that is not plain is refused whatever the entry is."""
    found: List[Tuple["tarfile.TarInfo", Tuple[str, ...]]] = []
    skipped: List[Dict[str, str]] = []
    seen = set()
    total = 0
    count = 0
    for member in archive:
        count += 1
        if count > MAX_PULL_MEMBERS:
            raise Stop(4, "refused: the archive holds more than %d entries" % MAX_PULL_MEMBERS)
        parts = _member_parts(member.name, run_id)
        if parts in seen:
            raise Stop(4, "refused: the archive holds one name twice (%s)" % plain_text("/".join(parts), 80))
        seen.add(parts)
        if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
            skipped.append({"path": plain_text("/".join(parts) or run_id, 120), "kind": _kind_word(member)})
            continue
        if member.isreg():
            if parts == (INCOMPLETE,):
                raise Stop(4, "refused: %s is this script's own marker, not a name a run may have" % INCOMPLETE)
            if member.size > MAX_PULL_FILE_BYTES:
                raise Stop(4, "refused: a file of the run is larger than %d MiB (%s)" % (MAX_PULL_FILE_BYTES >> 20, plain_text("/".join(parts), 80)))
            total += member.size
            if total > MAX_PULL_TOTAL_BYTES:
                raise Stop(4, "refused: the run folder holds more than %d MiB" % (MAX_PULL_TOTAL_BYTES >> 20))
        found.append((member, parts))
    if not found:
        raise Stop(4, "the machine sent no run folder")
    return found, skipped


def _unpack(archive: "tarfile.TarFile", members: Sequence[Tuple["tarfile.TarInfo", Tuple[str, ...]]], stage: Path) -> Tuple[int, int]:
    """Write the checked members below `stage`: new files only (`O_EXCL`, never through a link), mode 0600 for files and 0700 for folders, whatever the archive says. `(files, bytes)`."""
    files = written = 0
    for member, parts in members:
        target = stage.joinpath(*parts)
        if member.isdir():
            os.makedirs(str(target), mode=0o700, exist_ok=True)
            continue
        os.makedirs(str(target.parent), mode=0o700, exist_ok=True)
        source = archive.extractfile(member)
        if source is None:
            raise Stop(4, "refused: an entry of the archive has no content")
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as handle:
            left = member.size
            while left > 0:
                block = source.read(min(CHUNK, left))
                if not block:
                    raise Stop(4, "refused: the archive is cut short")
                handle.write(block)
                left -= len(block)
                written += len(block)
        files += 1
    return files, written


def cmd_pull(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rec = _lease(root, args.lease)
    if paths.RUN_ID_RE.fullmatch(args.run) is None:
        raise Stop(2, "invalid run id")
    folder = paths.state_dir(root) / "remote"
    parent = folder / args.lease / "runs"
    destination = parent / args.run
    try:
        taken = importkit.present(destination)
    except importkit.Skip:                                    # a place that cannot be looked at is not one that is free
        raise Stop(5, "cannot check whether %s exists" % os.path.relpath(str(destination), str(root))) from None
    if taken:
        raise Stop(2, "%s already exists: a pulled run is never overwritten (move it away to pull it again)" % os.path.relpath(str(destination), str(root)))
    for level in (folder, folder / args.lease, parent):
        _ensure_private_dir(level)
    stage = Path(tempfile.mkdtemp(prefix=".pull-%s-" % args.run, dir=str(parent)))              # a dot name: no run lookup sees it, and it is renamed into place only when complete
    try:
        archive_file = stage / ".archive.tar"
        left_out = _left_out(root, rec, environ, args.lease, args.run)
        _download(root, rec, environ, _pull_command(args.lease, args.run), archive_file)
        content = stage / "run"
        os.mkdir(str(content), 0o700)
        try:
            archive = tarfile.open(str(archive_file), "r:")
        except (tarfile.TarError, OSError):
            raise Stop(4, "refused: what the machine sent is not a tar archive") from None
        with archive:
            try:
                members, skipped = _check_archive(archive, args.run)
                files, size = _unpack(archive, members, content)
            except (tarfile.TarError, OSError) as exc:
                raise Stop(4, "refused: the archive does not unpack safely (%s)" % type(exc).__name__) from None
        os.unlink(str(archive_file))
        chain = _verify(content)
        complete = chain["ok"]
        if not complete:
            write_json_atomic(content / INCOMPLETE, {"schema": SCHEMA_INCOMPLETE, "lease": args.lease, "run": args.run, "reason": chain["message"], "entries": chain["entries"],
                                                      "bad_seq": chain["bad_seq"]})
        try:
            os.rename(str(content), str(destination))
        except OSError:
            raise Stop(4, "could not put the pulled run in place: %s" % os.path.relpath(str(destination), str(root))) from None
    finally:
        shutil.rmtree(str(stage), ignore_errors=True)
    shown = {"schema": SCHEMA_PULL, "lease": args.lease, "run": args.run, "dir": os.path.relpath(str(destination), str(root)), "files": files, "bytes": size,
             "ledger": {"ok": chain["ok"], "entries": chain["entries"], "message": chain["message"]}, "complete": complete,
             "left_out": _listed(left_out), "left_out_total": len(left_out), "skipped": _listed(skipped), "skipped_total": len(skipped)}
    _note(root, rec, {"remote": "pull", "lease": args.lease, "run": args.run, "files": files, "bytes": size, "complete": complete, "left_out": len(left_out), "skipped": len(skipped)})
    _emit(shown)
    if skipped:
        cmdkit.warn("pull of run %s skipped %d entr%s that %s not a plain file or folder (nothing was created for %s): %s"
                    % (args.run, len(skipped), "y" if len(skipped) == 1 else "ies", "is" if len(skipped) == 1 else "are", "it" if len(skipped) == 1 else "them",
                       plain_text(", ".join("%s (%s)" % (e["path"], e["kind"]) for e in skipped[:5]) + (", ..." if len(skipped) > 5 else ""), 400)))
    if not complete:
        cmdkit.warn("the pulled ledger of run %s does not verify (%s): %s/%s marks the run incomplete; its findings are not to be trusted"
                    % (args.run, plain_text(chain["message"], 120), shown["dir"], INCOMPLETE))
        return 5
    return 0


def _verify(content: Path) -> Dict[str, Any]:
    """The guard's own `ledger.verify` on the pulled ledger. A run always has at least its `run.start`, so a missing or empty ledger is not a clean one."""
    path = content / "ledger.jsonl"
    try:
        result = ledger.verify(path)
        message, entries, ok, bad = result.message, result.entries, result.ok, result.bad_seq
    except Exception as exc:                  # a ledger that cannot even be read is a ledger that does not verify
        message, entries, ok, bad = "the ledger could not be read (%s)" % type(exc).__name__, 0, False, None
    if ok and entries == 0:
        ok, message = False, "the run has no ledger entries"
    try:
        os.unlink(str(content / "ledger.jsonl.lock"))                  # the lock `verify` took; the pulled run is a copy to read, not a ledger to append to
    except OSError:
        pass
    return {"ok": ok, "entries": entries, "message": message, "bad_seq": bad}


# ---------------------------------------------------------------- status

_STATUS_COMMAND = (
    "d={d}; [ -d \"$d\" ] || d=.; df -Pk \"$d\" 2>/dev/null | awk 'NR==2 {{print \"disk_total_kb=\" $2; print \"disk_free_kb=\" $4}}'; "
    "for k in run tool; do if o=$(docker ps -q --filter \"label=deep-qa.$k\" 2>/dev/null); then n=$(printf %s \"$o\" | grep -c .); else n=unknown; fi; echo \"containers_$k=$n\"; done"
)
_STATUS_LINE_RE = re.compile(r"(disk_total_kb|disk_free_kb|containers_run|containers_tool)=([0-9]{1,15}|unknown)")


def cmd_status(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    rec = _lease(root, args.lease)
    out = _step(root, rec, environ, _STATUS_COMMAND.format(d=lease.REMOTE_DIR), "reading the machine's state")
    found: Dict[str, Optional[int]] = {}
    for line in out.decode("utf-8", "replace").splitlines():
        match = _STATUS_LINE_RE.fullmatch(line.strip())
        if match is not None:
            found[match.group(1)] = None if match.group(2) == "unknown" else int(match.group(2))
    deadline = lease.parse_stamp(rec.get("deadline_at"))
    record = {k: rec.get(k) for k in ("id", "kind", "zone", "run_id", "offer", "purpose", "engine", "surface", "created_at", "deadline_at", "prepared_at") if rec.get(k) is not None}
    if deadline is not None:
        record["minutes_left"] = max(0, int((deadline - lease.CLOCK()) // 60))
    _emit({"lease": record,
           "disk": {"total_kb": found.get("disk_total_kb"), "free_kb": found.get("disk_free_kb")},
           "containers": {"run": found.get("containers_run"), "tool": found.get("containers_tool")}})
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="remote.py", description="run the plugin's commands on a leased Docker host over ssh, and bring the run back", allow_abbrev=False)
    parser.add_argument("--root", help="project that holds the lease records (default: the current directory)")
    sub = parser.add_subparsers(dest="command_name", required=True)

    def add(name: str, func: Callable[..., int], help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_, allow_abbrev=False)
        p.add_argument("--lease", required=True, help="the Docker host's lease id (a record of this project, not deleted, before its deadline)")
        p.set_defaults(func=func)
        return p

    p = add("push", cmd_push, "send the project's and the plugin's `git archive HEAD` to the machine")
    p.add_argument("--project", required=True, help="the project to send (a git work tree; untracked files are refused)")
    p.add_argument("--state", action="store_true", help="also send .deep-qa/scope.yml and the plain files of .deep-qa/env/ except pilot.env (mode 0600), and nothing else from .deep-qa/; a file there whose name ends in .env or holds .env. (a backup, a leftover tmp of pilot_env.py, even a dot-name) is refused with exit 2 before anything is sent: remove it by hand")
    p = add("secrets", cmd_secrets, "write the named variables of this environment to the machine's secrets.env (needs --yes)")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--names", help="comma-separated variable names, read from this command's environment (at most %d)" % MAX_NAMES)
    which.add_argument("--env-file", metavar="FILE", help="a plain file directly inside the project's .deep-qa/env/ (NAME=value lines, at most %d names): the names and values are read from it, never from "
                                                          "the command line or the environment" % MAX_ENV_FILE_NAMES)
    p.add_argument("--yes", action="store_true", help="the human's consent to put these values on the rented machine")
    p = add("exec", cmd_exec, "run a command in the remote project (the word {PLUGIN} is the remote plugin's path, {SECRETS} the path of the lease's secrets.env)")
    p.add_argument("--with-secrets", action="store_true", help="load the machine's secrets.env into the command's environment")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- COMMAND [ARGS...]")
    p = add("pull", cmd_pull, "fetch a run folder into a new folder of .deep-qa/remote/<lease> and verify its ledger")
    p.add_argument("--run", required=True)
    add("status", cmd_status, "the lease record, the machine's disk and its labelled containers")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
