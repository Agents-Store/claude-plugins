"""A debug APK of the app under test, built after a preflight: `build_app.py preflight` and `build_app.py build-android-debug`.

The build never touches the owner's tree. `git archive HEAD` is extracted into a fresh mode-0700 folder outside the project (`.deep-qa` is
removed from it before any build step), the target's own steps run there, and the folder is removed afterwards, on a failure too. The steps
are the target's own scripts with the network open: a local build runs the project's code as the user, with the user's files, so a repository
you do not trust is built on a lease (`--where lease:ID`), a rented machine that is deleted afterwards. The environment of every step is an
allow-list (`build_env`); the plugin's own secrets never reach it.

- `expo`: `npm ci --ignore-scripts`, the project's own `node_modules/.bin/expo prebuild --platform android --no-install` (never `npx`), then
  `./gradlew assembleDebug` in `android/`. `react-native`: `npm ci --ignore-scripts`, then Gradle. `flutter`: `flutter build apk --debug` with the
  `flutter` on PATH (`--suppress-analytics` and `FLUTTER_SUPPRESS_ANALYTICS=true`, for this run only). A native project: Gradle where its wrapper is.
- Each tool of a local build is decided on its own: the user's `ANDROID_HOME` (else `ANDROID_SDK_ROOT`) when set, else the pinned SDK; the user's `JAVA_HOME` only when
  its `release` file says 17 (read, never run), else the pinned JDK; the user's node and npm on `PATH`, else the pinned Node. A lease build uses the pinned tools.
  `build.json` records `sdk`, `jdk` and `node` as `user` or `pinned`. The preflight reads `compileSdk` and the Gradle wrapper from `HEAD`, the commit that is built.
- Nothing is installed, downloaded or accepted: `sdkmanager` and `android` are never run (the preflight only looks for `sdkmanager`), every
  Gradle run gets `android.builder.sdkDownload=false` and no daemon, licences are reported and never accepted.
- The APK is found by glob and must be exactly one. Its package, read with `aapt2 dump badging` (`package_of`), must be the scope's app, or the
  command exits 4 and writes nothing. `runs/<run>/mobile/app.apk` and `build.json` are written only then. `--apk PATH` skips the build and goes
  through the same check.
- A build on a lease ships `git archive HEAD` over ssh into `~/deepqa-build-<run>`, builds there with the pinned SDK, fetches the APK and
  compares its sha256 with the lease's own `sha256sum` (a mismatch is exit 5). Every ssh command line comes from `kvm.Host`, and the host,
  address and login of the lease never reach an output: whatever text comes back from it is masked by value first (`mask_lease`).

Exit codes: 0 ok, 2 usage, 4 refused (a failed preflight, an APK of another package, a missing tool, a failed build step), 5 bad state or a checksum
mismatch, 124 a step past its time limit.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import glob
import hashlib
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
from common import paths, read_json, write_json_atomic  # noqa: E402
import devstate  # noqa: E402
from devstate import DeviceStateError  # noqa: E402
from execute import kill_group  # noqa: E402
import kvm  # noqa: E402
import lease  # noqa: E402
from masking import MIN_SECRET_LEN, mask_values, plain_text  # noqa: E402
import provision  # noqa: E402
import secrets_scrub  # noqa: E402

SCHEMA = "deep-qa/build@1"
FOLDER = "mobile"
APK_FILE = "app.apk"
RESULT_FILE = "build.json"
SURFACES_FILE = "surfaces.json"

# Free disk: TOOLS 6.5-6.6 name no figure for the build, so a floor of 10 GiB is used on the filesystem of the build folder (the Gradle caches, the
# copy, node_modules and the outputs are what fills it).
MIN_FREE_BYTES = 10 * 1024 ** 3
# Step time limits: TOOLS 6 names none, so these are this plugin's: 20 minutes for `npm ci`, 10 for the prebuild, 60 for Gradle or Flutter.
TIMEOUTS = {"npm ci": 1200.0, "expo prebuild": 600.0, "gradle assembleDebug": 3600.0, "flutter build apk": 3600.0}
COPY_TIMEOUT_S = 600.0
SHORT_TIMEOUT_S = 60.0
FETCH_TIMEOUT_S = 600.0
APK_LIMIT = 1 << 30
LOG_TAIL_BYTES = 3000

PASS_THROUGH = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "GRADLE_USER_HOME")
GRADLE_PROPERTY = "android.builder.sdkDownload"
FLUTTER_ENV = (("FLUTTER_SUPPRESS_ANALYTICS", "true"),)         # Flutter's telemetry is off for this run only (never the persistent --disable-analytics: that writes the user's settings)
FLUTTER = ("flutter", "--suppress-analytics")
ADDED_ENV = {"CI": "1", "EXPO_NO_TELEMETRY": "1", "DO_NOT_TRACK": "1", "GRADLE_OPTS": "-Dorg.gradle.daemon=false",
             "ORG_GRADLE_PROJECT_" + GRADLE_PROPERTY: "false"}
GRADLE_ARGS = ("assembleDebug", "--no-daemon", "-P%s=false" % GRADLE_PROPERTY)
BUILD_TOOLS_PACKAGE = "build-tools-36.0.0"
INSTALL_AAPT2 = "provision.py install --tool android-sdk --packages platform-tools,%s" % BUILD_TOOLS_PACKAGE
FRAMEWORKS = {"expo": "expo", "react-native": "react-native", "flutter": "flutter", "native-android": "native", "native": "native"}
WRAPPER_FILE = "gradle/wrapper/gradle-wrapper.properties"
# Where a framework's debug APK lands, relative to the project folder, and the glob that finds it. The output file name is UNVERIFIED per project
# (TOOLS 6.1-6.2): the glob, with exactly one match, is the contract.
APK_PLACE = {"expo": ("android/app/build/outputs/apk/debug", "*.apk"), "react-native": ("android/app/build/outputs/apk/debug", "*.apk"),
             "flutter": ("build/app/outputs/flutter-apk", "*debug.apk"), "native": ("build/outputs/apk/debug", "*.apk")}

_BADGING_RE = re.compile(r"^package: name='([^']*)'", re.M)
_SDK_RE = re.compile(r"\bcompileSdk(?:Version)?[ \t]*=?[ \t]*(\d+)\b")
_JAVA_RE = re.compile(r'version "(\d+)(?:\.(\d+))?')
_SUM_RE = re.compile(r"^[ \t]*distributionSha256Sum[ \t]*=[ \t]*[0-9a-fA-F]{64}[ \t]*$", re.M)
_NAME_RE = re.compile(r"[^\x00-\x1f\x7f/]{1,255}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_PLATFORM_RE = re.compile(r"android-(\d+)")
_TAIL_KEEP = ("\n", "\t")

# ---------------------------------------------------------------- the seams (a test never runs a build tool, ssh or the network)

Runner = Callable[..., Tuple[int, str, str]]
RUNNER: Runner = provision.run_command


def _step(argv: Sequence[str], env: Mapping[str, str], cwd: str, timeout: float, log: Path) -> int:
    """One build step: no stdin, its output in `log` (mode 0600), its own process group. Past `timeout` that group, and nothing else, is stopped and the
    result is 124. 127 and 126 are a command that is missing or cannot be executed."""
    fd = os.open(str(log), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        try:
            proc = subprocess.Popen(list(argv), env=dict(env), cwd=cwd, stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.STDOUT, start_new_session=True)
        except (FileNotFoundError, NotADirectoryError):
            return 127
        except PermissionError:
            return 126
    finally:
        os.close(fd)
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        return 124
    except BaseException:
        kill_group(proc)
        raise
    return code if code >= 0 else 128 - code


def _pipe(producer: Sequence[str], consumer: Sequence[str], env: Mapping[str, str], cwd: str, timeout: float) -> Tuple[int, str]:
    """`producer | consumer`, each in its own process group; `(code of the failing end, a short message)`, `(0, "")` when both ended well. What the consumer
    printed is never repeated (it may be an ssh to a lease)."""
    with tempfile.TemporaryFile() as first_err:
        try:
            first = subprocess.Popen(list(producer), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=first_err, start_new_session=True)
        except OSError:
            return 127, "the first command could not be started"
        try:
            second = subprocess.Popen(list(consumer), cwd=cwd, env=dict(env), stdin=first.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True)
        except OSError:
            kill_group(first)
            return 127, "the second command could not be started"
        except BaseException:
            kill_group(first)
            raise
        finally:
            if first.stdout is not None:
                first.stdout.close()
        try:
            second_code = second.wait(timeout=timeout)
            first_code = first.wait(timeout=30)
        except subprocess.TimeoutExpired:
            kill_group(second)
            kill_group(first)
            return 124, "the copy timed out"
        except BaseException:
            kill_group(second)
            kill_group(first)
            raise
        first_err.seek(0)
        said = clean_tail(first_err.read(LOG_TAIL_BYTES).decode("utf-8", "replace")).strip().splitlines()[-1:]
    if first_code > 0:
        return first_code, "the first command failed (exit %d)%s" % (first_code, ": " + said[0] if said else "")
    if second_code != 0:
        return second_code, "the second command failed (exit %d)" % second_code
    if first_code != 0:
        return 128 - first_code, "the first command was stopped"
    return 0, ""


def _fetch(argv: Sequence[str], dest: Path, env: Mapping[str, str], timeout: float) -> int:
    """Run `argv` with its standard output written to the new file `dest` (mode 0600); what it prints on the error stream is dropped."""
    fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            proc = subprocess.Popen(list(argv), env=dict(env), stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            return 127
    finally:
        os.close(fd)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        return 124
    except BaseException:
        kill_group(proc)
        raise


def _free_bytes(path: str) -> int:
    return shutil.disk_usage(path).free


STEP: Callable[[Sequence[str], Mapping[str, str], str, float, Path], int] = _step
PIPE: Callable[[Sequence[str], Sequence[str], Mapping[str, str], str, float], Tuple[int, str]] = _pipe
FETCH: Callable[[Sequence[str], Path, Mapping[str, str], float], int] = _fetch
FREE: Callable[[str], int] = _free_bytes
CLOCK: Callable[[], float] = time.monotonic
WHICH: Callable[..., Optional[str]] = shutil.which


# ---------------------------------------------------------------- small pure helpers

def clean_tail(text: str) -> str:
    """Text from a tool, safe to show: line ends are `\\n`, and every other control, format or separator character (an escape sequence, a bidi override)
    is a `?`."""
    text = text.replace("\r\n", "\n")
    return "".join(c if c in _TAIL_KEEP or unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Zl", "Zp") else "?" for c in text)


def mask_lease(text: str, values: Sequence[str]) -> str:
    """`text` with each of `values` (the lease's host, address and login) replaced by `***`. A value of `masking.MIN_SECRET_LEN` characters or more is hidden
    wherever it occurs; a shorter one (a login such as `bob`) only as a word, so that ordinary text around it stays readable."""
    present = [v for v in values if isinstance(v, str) and v]
    text = mask_values(text, present)
    for value in sorted((v for v in present if len(v) < MIN_SECRET_LEN), key=len, reverse=True):
        text = re.sub(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(value), "***", text)
    return text


def compile_sdk(text: str) -> Optional[int]:
    found = _SDK_RE.search(text or "")
    return int(found.group(1)) if found else None


def java_major(text: str) -> Optional[int]:
    """The major version a `java -version` banner names (`1.8.0` is 8), or None."""
    found = _JAVA_RE.search(text or "")
    if found is None:
        return None
    major, minor = int(found.group(1)), found.group(2)
    return int(minor) if major == 1 and minor is not None else major


def wrapper_warning(text: str) -> Optional[str]:
    """A warning when `gradle-wrapper.properties` carries no `distributionSha256Sum` (the build then downloads a distribution that nothing verifies);
    reported, never fixed."""
    if _SUM_RE.search(text or ""):
        return None
    return "gradle-wrapper.properties has no distributionSha256Sum: Gradle downloads a distribution that is not verified (reported, never changed)"


REMOTE_PLUGIN = lease.REMOTE_DIR                                    # where `lease.py prepare` put the plugin, relative to the login's home


def remote_dir(run_id: str) -> str:
    """`deepqa-build-<run>`, the build folder on a lease (under the login's home); ValueError unless `run_id` is exactly a generated run id."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return "deepqa-build-" + run_id


def _join(*parts: str) -> str:
    return posixpath.normpath(posixpath.join(*parts))


def _safe_relative(value: object) -> str:
    """A folder of the project as `detect.py` names it, relative and inside it; ValueError for anything else (an absolute path, `..`, a control
    character)."""
    if not isinstance(value, str) or not value or len(value) > 500 or any(ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value):
        raise ValueError("the project folder is not a plain relative path")
    clean = posixpath.normpath(value)
    if clean.startswith("/") or clean == ".." or clean.startswith("../") or "/../" in clean:
        raise ValueError("the project folder leaves the project")
    return clean


def _read_text(path: Path, limit: int = 200_000) -> str:
    try:
        with open(str(path), "r", encoding="utf-8", errors="replace") as handle:
            return handle.read(limit)
    except OSError:
        return ""


def _inside(base: Path, path: Path) -> bool:
    base_real, real = os.path.realpath(str(base)), os.path.realpath(str(path))
    return real == base_real or real.startswith(base_real + os.sep)


def _discard(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(str(path), ignore_errors=True)
    except OSError:
        pass


def read_tail(path: Path, limit: int = LOG_TAIL_BYTES) -> str:
    try:
        with open(str(path), "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - limit))
            data = handle.read()
    except OSError:
        return ""
    return clean_tail(data.decode("utf-8", "replace"))


# ---------------------------------------------------------------- the toolchain and the environment

@dataclass
class Toolchain:
    """The tools of a local build, each decided on its own (`toolchain`). `sdk`, `jdk` and `node` are `user`, `pinned` or (a Node, a JDK that this platform
    does not pin) `none`."""
    sdk: str
    jdk: str
    node: str
    env: Dict[str, str]                            # ANDROID_HOME, and JAVA_HOME unless there is no JDK
    node_dir: Optional[Path] = None                # the pinned Node's `bin`, when it is the one in use
    jdk_note: str = ""                             # why the user's JAVA_HOME is not the JDK in use

    @property
    def android_home(self) -> Path:
        return Path(self.env["ANDROID_HOME"])


def jdk_major(home: Path) -> Optional[int]:
    """The major version a JDK's `release` file names (`JAVA_VERSION="17.0.21"`); the file is read, java is never run. None when there is no readable line."""
    found = re.search(r'^JAVA_VERSION="?(\d+)(?:\.(\d+))?', _read_text(home / "release", 20_000), re.M)
    if found is None:
        return None
    major, minor = int(found.group(1)), found.group(2)
    return int(minor) if major == 1 and minor is not None else major


def toolchain(environ: Mapping[str, str], lock: dict) -> Toolchain:
    """Each tool of a local build on its own. The SDK: the user's `ANDROID_HOME` (else `ANDROID_SDK_ROOT`) when set, else the pinned one. The JDK: the user's
    `JAVA_HOME` when set and its `release` file says 17, else the pinned JDK 17 (a user's JDK of another version is not a failure, only not used). Node and npm: the
    user's on `PATH`, else the pinned Node."""
    own_sdk = environ.get("ANDROID_HOME") or environ.get("ANDROID_SDK_ROOT")
    env = {"ANDROID_HOME": own_sdk or str(provision.android_root("android-sdk", lock, environ))}
    jdk, note = "pinned", ""
    own_jdk = environ.get("JAVA_HOME")
    if own_jdk:
        major = jdk_major(Path(own_jdk))
        if major == 17:
            jdk, env["JAVA_HOME"] = "user", own_jdk
        else:
            note = "your JAVA_HOME is %s" % ("JDK %d" % major if major else "not a JDK whose release file can be read")
    if jdk == "pinned":
        try:
            env["JAVA_HOME"] = str(provision.java_home(lock, environ))
        except provision.NotInstalled:
            jdk = "none"
    path = environ.get("PATH", "")
    if WHICH("node", path=path) and WHICH("npm", path=path):
        node, node_dir = "user", None
    else:
        node_dir = pinned_node_dir(lock, environ)
        node = "pinned" if node_dir is not None else "none"
    return Toolchain("user" if own_sdk else "pinned", jdk, node, env, node_dir, note)


def pinned_node_dir(lock: dict, environ: Mapping[str, str]) -> Optional[Path]:
    """The `bin` folder of the pinned Node when it is installed (a file there is all that is looked for), else None."""
    try:
        folder = provision.release_target("node", lock, environ) / "bin"
    except (provision.NotInstalled, ValueError, KeyError, OSError):
        return None
    return folder if (folder / "node").is_file() else None


def build_env(environ: Mapping[str, str], tc: Toolchain) -> Dict[str, str]:
    """The environment of every command of a local build: the allow-listed part of `environ` (those that are set), the toolchain, the added switches
    and nothing else. No `SCW_*`, no `DEEP_QA_*`: the build runs the target's own scripts. The pinned Node's folder joins `PATH` only when it is the Node in use."""
    env = {name: environ[name] for name in PASS_THROUGH if environ.get(name)}
    env.update(tc.env)
    front = ([str(Path(env["JAVA_HOME"]) / "bin")] if env.get("JAVA_HOME") else []) + ([str(tc.node_dir)] if tc.node_dir is not None else [])
    env["PATH"] = ":".join(front + [env.get("PATH") or os.defpath])
    env.update(ADDED_ENV)
    return env


def find_aapt2(android_home: Optional[Path]) -> Optional[Path]:
    """The `aapt2` of the highest numbered folder of `build-tools` that holds one."""
    if android_home is None:
        return None
    best: Optional[Tuple[Tuple[int, ...], Path]] = None
    try:
        names = os.listdir(str(android_home / "build-tools"))
    except OSError:
        return None
    for name in names:
        if re.fullmatch(r"\d+(?:\.\d+)*", name) is None:
            continue
        candidate = android_home / "build-tools" / name / "aapt2"
        key = tuple(int(part) for part in name.split("."))
        if candidate.is_file() and (best is None or key > best[0]):
            best = (key, candidate)
    return best[1] if best else None


def need_aapt2(tc: Toolchain) -> Path:
    found = find_aapt2(tc.android_home)
    if found is None:
        where = "the build-tools of your SDK" if tc.sdk == "user" else "the pinned build-tools"
        raise Stop(4, "aapt2 is not in %s: it reads the package of an APK, and an APK whose package cannot be read is never accepted. "
                      "Install it with: %s" % (where, INSTALL_AAPT2))
    return found


def package_of(apk: Path, *, runner: Runner, aapt2: Any = "aapt2", env: Optional[Mapping[str, str]] = None) -> str:
    """The package name of `apk`, read with `aapt2 dump badging`; Stop 4 when it cannot be read (an APK whose package is unknown is never accepted)."""
    code, out, _err = runner([str(aapt2), "dump", "badging", str(apk)], env=None if env is None else dict(env), cwd=None, timeout=SHORT_TIMEOUT_S)
    found = _BADGING_RE.search(out) if code == 0 else None
    name = found.group(1) if found else ""
    if devstate.APP_RE.fullmatch(name) is None:
        raise Stop(4, "the package of the APK could not be read with aapt2 (exit %d): it is not accepted" % code)
    return name


# ---------------------------------------------------------------- the project

@dataclass
class Project:
    framework: str                                 # expo, react-native, flutter or native
    rel: str                                       # the project folder, relative to the project root
    gradle_rel: Optional[str]                      # where `./gradlew` runs (None for flutter)

    def wrapper_dirs(self) -> List[str]:
        return [self.gradle_rel] if self.framework == "native" and self.gradle_rel is not None else [_join(self.rel, "android")]

    def sdk_files(self) -> List[str]:
        if self.framework == "native":
            return [_join(self.rel, "build.gradle"), _join(self.rel, "build.gradle.kts")]
        base = _join(self.rel, "android")
        files = [_join(base, "app/build.gradle"), _join(base, "app/build.gradle.kts")]
        return files if self.framework == "flutter" else files + [_join(base, "build.gradle"), _join(base, "build.gradle.kts")]

    def apk_place(self) -> Tuple[str, str]:
        folder, pattern = APK_PLACE[self.framework]
        return _join(self.rel, folder), pattern


def find_project(root: Path, package: str, has_file: Callable[[str], bool]) -> Project:
    """The Android project of the scope's app, from `.deep-qa/cache/surfaces.json` (`detect.py --write`); Stop 4 when there is none or it cannot be built.
    `has_file(path)` says whether a file is in the commit that is built."""
    try:
        found = read_json(paths.cache_dir(root) / SURFACES_FILE, None)
    except ValueError:
        found = None
    if not isinstance(found, dict) or not isinstance(found.get("surfaces"), list):
        raise Stop(4, "no project was detected: run detect.py --write first, or build the APK yourself and pass it with --apk")
    entries = [e for e in found["surfaces"] if isinstance(e, dict) and e.get("surface") == "android"]
    named = [e for e in entries if isinstance(e.get("ids"), dict) and e["ids"].get("android") == package]
    chosen = named if named else (entries if len(entries) == 1 else [])
    if len(chosen) != 1:
        raise Stop(4, "detect.py found no single android project for the scope's app: build the APK yourself and pass it with --apk")
    entry = chosen[0]
    framework = FRAMEWORKS.get(str(entry.get("framework")))
    if framework is None:
        raise Stop(4, "building a %s project is not supported: build the debug APK yourself and pass it with --apk" % plain_text(entry.get("framework"), 40))
    try:
        rel = _safe_relative(entry.get("path"))
    except ValueError as exc:
        raise Stop(4, "the detected project folder is not usable: %s" % exc)
    gradle_rel: Optional[str] = _join(rel, "android")
    if framework == "flutter":
        gradle_rel = None
    elif framework == "native":
        gradle_rel = _wrapper_above(has_file, rel)
        if gradle_rel is None:
            raise Stop(4, "no gradlew was found in or above the app's folder: build the debug APK yourself and pass it with --apk")
    return Project(framework, rel, gradle_rel)


def _wrapper_above(has_file: Callable[[str], bool], rel: str) -> Optional[str]:
    """The folder of `rel` or the nearest one above it (up to the project root) that holds a `gradlew`."""
    folder = rel
    while True:
        if has_file(_join(folder, "gradlew")):
            return folder
        if folder == ".":
            return None
        folder = posixpath.dirname(folder) or "."


@dataclass(frozen=True)
class Step:
    name: str
    argv: Tuple[str, ...]
    cwd: str                                       # relative to the copy of the project
    timeout: float
    env: Tuple[Tuple[str, str], ...] = ()          # added to the environment of this step alone


def plan(project: Project) -> List[Step]:
    gradle = ("./gradlew",) + GRADLE_ARGS
    npm = Step("npm ci", ("npm", "ci", "--ignore-scripts"), project.rel, TIMEOUTS["npm ci"])
    if project.framework == "flutter":
        return [Step("flutter build apk", FLUTTER + ("build", "apk", "--debug"), project.rel, TIMEOUTS["flutter build apk"], FLUTTER_ENV)]
    assert project.gradle_rel is not None
    build = Step("gradle assembleDebug", gradle, project.gradle_rel, TIMEOUTS["gradle assembleDebug"])
    if project.framework == "expo":
        prebuild = Step("expo prebuild", ("node_modules/.bin/expo", "prebuild", "--platform", "android", "--no-install"), project.rel, TIMEOUTS["expo prebuild"])
        return [npm, prebuild, build]
    if project.framework == "react-native":
        return [npm, build]
    return [build]


# ---------------------------------------------------------------- the SDK parts a React Native build asks for

RN_CATALOG = "node_modules/react-native/gradle/libs.versions.toml"        # the version catalogue Expo and React Native builds read (`compileSdk`, `buildTools`, `ndkVersion`), present after `npm ci`
CMAKE_FOR_NDK = "cmake;3.22.1"                                              # React Native's native build asks for this CMake wherever it asks for an NDK
PARTS_ENTRY = "android-build"
PARTS_TIMEOUT_S = 3600.0
_CATALOG_RE = re.compile(r'^(compileSdk|buildTools|ndkVersion)\s*=\s*"([0-9][0-9.]*)"\s*$', re.M)


def sdk_asks(catalog: str) -> List[str]:
    """The sdkmanager paths of the parts a build asks for, from the text of the version catalogue: the platform of `compileSdk`, `build-tools;<buildTools>`, `ndk;<ndkVersion>` and, with an NDK,
    CMake. An empty list for a text with none of them (a build that names its own is not judged here)."""
    found = dict(_CATALOG_RE.findall(catalog))
    asks: List[str] = []
    if "compileSdk" in found:
        asks.append("platforms;android-%s" % found["compileSdk"])
    if "buildTools" in found:
        asks.append("build-tools;%s" % found["buildTools"])
    if "ndkVersion" in found:
        asks += ["ndk;%s" % found["ndkVersion"], CMAKE_FOR_NDK]
    return asks


def _plain_platform(path: str) -> str:
    return re.sub(r"^(platforms;android-[0-9]+)\.0$", r"\1", path)


def pinned_parts(asks: Sequence[str], lock: dict) -> Tuple[Dict[str, Tuple[str, str]], List[str]]:
    """`({ask: (lock entry, package name)}, asks that no entry pins)`: the packages of `android-sdk` and `android-build` that answer each ask (a platform `37.0` answers `android-37`)."""
    table: Dict[str, Tuple[str, str]] = {}
    for entry_name in ("android-sdk", PARTS_ENTRY):
        for name, spec in ((lock["tools"].get(entry_name) or {}).get("packages") or {}).items():
            table[_plain_platform(spec["path"])] = (entry_name, name)
    pinned = {ask: table[_plain_platform(ask)] for ask in asks if _plain_platform(ask) in table}
    return pinned, [ask for ask in asks if ask not in pinned]


def parts_script(paths_: Sequence[str]) -> str:
    """The shell text that echoes each sdkmanager path whose folder under `$ANDROID_HOME` holds a `source.properties`."""
    return "for p in %s; do d=$(echo \"$p\" | tr ';' '/'); test -f \"$ANDROID_HOME/$d/source.properties\" && echo \"$p\"; done; true" % " ".join(shlex.quote(p) for p in paths_)


def real_path(ask: str, pinned: Dict[str, Tuple[str, str]], lock: dict) -> str:
    """The folder path the lock gives a pinned ask (`platforms;android-37` is `platforms;android-37.0` on disk): what `provision.py` makes and what AGP looks for."""
    entry, name = pinned[ask]
    return lock["tools"][entry]["packages"][name]["path"]


def parts_message(missing: Sequence[str], command: str) -> str:
    return ("the build asks for SDK parts that are not installed here and that the lock pins (%s): install them with the human's agreement to the Android SDK terms, "
            "`%s`, or run this command again with --install-sdk-parts" % (", ".join(missing), command))


# ---------------------------------------------------------------- the preflight

@dataclass
class Row:
    name: str
    status: str                                    # ok, WARN or FAIL
    detail: str

    def line(self) -> str:
        return "%-4s %s: %s" % (self.status, self.name, self.detail)


def render(rows: Sequence[Row]) -> str:
    return "".join(row.line() + "\n" for row in rows)


def assemble(project: Optional[Project], project_error: str, facts: Mapping[str, Any], *, who: Mapping[str, str], remote: bool, sdk_number: Optional[int],
             aapt2_error: str, wrapper_text: Optional[str]) -> List[Row]:
    """The preflight rows, from the facts of the machine that builds (`local_facts` or `Lease.facts`). `who` says whose each tool is (`sdk`, `jdk`, `node`: user or pinned)."""
    where = "on the lease" if remote else "here"
    rows: List[Row] = []
    rows.append(Row("project", "ok", "%s project" % project.framework) if project is not None else Row("project", "FAIL", project_error))
    if not facts["sdkmanager"]:
        rows.append(Row("android sdk", "FAIL", "the SDK %s (%s) has no cmdline-tools/latest/bin/sdkmanager (it is only looked for, never run)%s"
                        % (where, who["sdk"], "" if who["sdk"] == "user" else ": provision.py install --tool android-sdk")))
    else:
        rows.append(Row("android sdk", "ok", "%s SDK: ANDROID_HOME holds cmdline-tools/latest/bin/sdkmanager" % who["sdk"]))
    note = who.get("jdk_note", "")
    if facts["java"] != 17:
        rows.append(Row("jdk", "FAIL", "no JDK 17 %s%s: provision.py install --tool temurin-jdk --yes" % (where, " (%s)" % note if note else "")))
    else:
        rows.append(Row("jdk", "ok", "JDK 17, %s%s" % (who["jdk"], " (%s, so the pinned JDK 17 is used)" % note if note else "")))
    platforms = facts["platforms"]
    if sdk_number is not None:
        rows.append(Row("platform", "ok", "platform android-%d is installed" % sdk_number) if sdk_number in platforms
                    else Row("platform", "FAIL", "platform android-%d (the project's compileSdk) is not installed %s" % (sdk_number, where)))
    else:
        rows.append(Row("platform", "ok", "a platform is installed (the project's compileSdk is not a plain number)") if platforms
                    else Row("platform", "FAIL", "no SDK platform is installed %s (the pinned one is platform-35: provision.py install --tool android-sdk --packages platform-35)" % where))
    rows.append(Row("aapt2", "FAIL", aapt2_error) if aapt2_error else Row("aapt2", "ok", "the build-tools of the SDK in use have an aapt2 on this machine"))
    rows.append(Row("licences", "ok", "licenses/android-sdk-license is on file") if facts["licences"] else
                Row("licences", "WARN", "no licenses/android-sdk-license %s: the pinned install writes none on purpose and this tool never accepts one; "
                                        "if Gradle refuses the build for a licence, accept it yourself" % where))
    if project is not None and project.framework in ("expo", "react-native"):
        rows.append(Row("node", "ok", "node and npm, %s" % who["node"]) if facts["node"] else
                    Row("node", "FAIL", "node and npm are not available %s (provision.py install --tool node --yes)" % where))
    if project is not None and project.framework == "flutter":
        rows.append(Row("flutter", "ok", "flutter is on PATH") if facts["flutter"] else
                    Row("flutter", "FAIL", "flutter is not available %s: it is not pinned, install it yourself, or pass an APK with --apk" % where))
    free = facts["free"]
    rows.append(Row("free disk", "ok", "%.1f GiB free" % (free / 1024 ** 3)) if free >= MIN_FREE_BYTES else
                Row("free disk", "FAIL", "%.1f GiB free %s, at least %d GiB is needed" % (free / 1024 ** 3, where, MIN_FREE_BYTES // 1024 ** 3)))
    if project is not None:
        if wrapper_text is None:
            rows.append(Row("gradle wrapper", "ok", "no gradle-wrapper.properties to read before the build (an Expo prebuild makes it): it is checked again right before Gradle runs"))
        else:
            message = wrapper_warning(wrapper_text)
            rows.append(Row("gradle wrapper", "WARN", message) if message else Row("gradle wrapper", "ok", "distributionSha256Sum is set"))
    return rows


def local_facts(tc: Toolchain, env: Mapping[str, str], work_parent: str) -> Dict[str, Any]:
    home = tc.android_home
    java: Optional[int] = None
    if env.get("JAVA_HOME"):
        java = jdk_major(Path(env["JAVA_HOME"]))
        if java is None and tc.jdk == "pinned" and (Path(env["JAVA_HOME"]) / "bin" / "java").is_file():
            java = 17                                                 # the pinned JDK is 17 by the lock, whatever its release file says
    try:
        platforms = {int(m.group(1)) for m in (_PLATFORM_RE.fullmatch(n) for n in os.listdir(str(home / "platforms"))) if m}
    except OSError:
        platforms = set()
    licence = home / "licenses" / "android-sdk-license"
    return {"sdkmanager": (home / "cmdline-tools/latest/bin/sdkmanager").is_file(), "java": java, "platforms": platforms,
            "licences": licence.is_file() and licence.stat().st_size > 0, "free": FREE(work_parent), "node": tc.node != "none",
            "flutter": WHICH("flutter", path=env.get("PATH", "")) is not None}


# ---------------------------------------------------------------- the lease

def _home_word(path: str) -> str:
    """`path` (with the stand-in home folder of `kvm`) as a shell word that the remote shell fills in."""
    return '"$HOME"'.join(shlex.quote(piece) if piece else "" for piece in path.split(kvm.HOME_MARK))


class Lease:
    """A prepared lease that builds: every command goes through `kvm`, and every text that comes back is masked by the lease's host, address and login."""

    def __init__(self, root: Path, run_id: str, lease_id: str, environ: Mapping[str, str], lock: dict) -> None:
        self.rdir = remote_dir(run_id)
        record = lease.get_record(root, lease_id, need_server=True)
        self.host = kvm.host_from_lease(root, run_id, lease_id, environ)
        self.secrets = [str(record.get("ip")), str(record.get("ssh_user")), str(self.host.target)]
        self.environ, self.lock, self.id = environ, lock, lease_id
        self.shipped = False                                              # set before the copy starts: from then on a folder may exist on the lease
        try:
            node = provision.release_target("node", lock, {"HOME": kvm.HOME_MARK}, kvm.REMOTE_PLATFORM) / "bin"
            self.prefix = "export PATH=%s:\"$PATH\"; " % _home_word(str(node))
        except (provision.NotInstalled, ValueError, KeyError):
            self.prefix = ""

    def mask(self, text: str) -> str:
        return mask_lease(text, self.secrets)

    def run(self, script: str, timeout: float) -> Tuple[int, str]:
        code, out = kvm.remote(self.host, self.lock, self.prefix + script, timeout, environ=self.environ)
        return code, self.mask(out)

    def env(self) -> Dict[str, str]:
        return kvm.ssh_env(self.environ)

    def facts(self) -> Dict[str, Any]:
        script = ('echo "sdkmanager=$(test -x "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" && echo 1 || echo 0)"; '
                  'echo "java=$("$JAVA_HOME/bin/java" -version 2>&1 | head -n 1)"; '
                  'echo "platforms=$(ls "$ANDROID_HOME/platforms" 2>/dev/null | tr \'\\n\' \' \')"; '
                  'echo "licences=$(test -s "$ANDROID_HOME/licenses/android-sdk-license" && echo 1 || echo 0)"; '
                  'echo "free_kb=$(df -Pk "$HOME" | awk \'NR==2 {print $4}\')"; '
                  'echo "node=$(command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1 && echo 1 || echo 0)"; '
                  'echo "flutter=$(command -v flutter >/dev/null 2>&1 && echo 1 || echo 0)"')
        code, out = self.run(script, SHORT_TIMEOUT_S + 30)
        if code != 0:
            raise kvm.ssh_failure("the preflight check", code)
        found = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        try:
            free_kb = int(found.get("free_kb", "0").strip())
        except ValueError:
            free_kb = 0
        return {"sdkmanager": found.get("sdkmanager", "0").strip() == "1", "java": java_major(found.get("java", "")),
                "platforms": {int(n) for n in _PLATFORM_RE.findall(found.get("platforms", ""))}, "licences": found.get("licences", "0").strip() == "1",
                "free": free_kb * 1024, "node": found.get("node", "0").strip() == "1", "flutter": found.get("flutter", "0").strip() == "1"}

    def ship(self, root: Path) -> None:
        self.shipped = True
        d = "$HOME/" + self.rdir
        script = ('rm -rf -- "%s" && mkdir -m 0700 -- "%s" && tar -x --no-same-owner -C "%s" && rm -rf -- "%s/.deep-qa"' % (d, d, d, d))
        code, message = PIPE(["git", "-c", "core.fsmonitor=false", "archive", "HEAD"], self.host.command(script), self.env(), str(root), COPY_TIMEOUT_S)
        if code != 0:
            raise Stop(124 if code == 124 else 4, "copying the project to the lease failed: %s" % self.mask(message))

    def step_script(self, step: Step) -> str:
        words = " ".join(shlex.quote("%s=%s" % item) for item in list(ADDED_ENV.items()) + list(step.env))
        inner = ('env -i HOME="$HOME" PATH="$PATH" JAVA_HOME="$JAVA_HOME" ANDROID_HOME="$ANDROID_HOME" %s %s' % (words, " ".join(shlex.quote(a) for a in step.argv)))
        return ('D="$HOME"/%s; L="$HOME"/%s.log; cd "$D"/%s || exit 97; timeout -k 10 %d %s > "$L" 2>&1; c=$?; tail -c %d "$L"; exit $c'
                % (self.rdir, self.rdir, shlex.quote(step.cwd), int(step.timeout), inner, LOG_TAIL_BYTES))

    def apk_names(self, folder: str, pattern: str) -> List[str]:
        script = ('cd "$HOME"/%s/%s 2>/dev/null || exit 0; for f in %s; do if [ -f "$f" ] && [ ! -L "$f" ]; then echo "$f"; fi; done'
                  % (self.rdir, shlex.quote(folder), pattern))
        code, out = self.run(script, SHORT_TIMEOUT_S + 30)
        if code != 0:
            raise kvm.ssh_failure("looking for the APK", code)
        return [line for line in out.splitlines() if _NAME_RE.fullmatch(line)]

    def sha256(self, folder: str, name: str) -> str:
        code, out = self.run('cd "$HOME"/%s/%s && sha256sum -- %s' % (self.rdir, shlex.quote(folder), shlex.quote(name)), SHORT_TIMEOUT_S + 30)
        found = out.split()[:1]
        if code != 0 or not found or _SHA_RE.fullmatch(found[0]) is None:
            raise kvm.ssh_failure("the checksum of the APK", code)
        return found[0]

    def fetch(self, folder: str, name: str, dest: Path) -> None:
        script = 'cd "$HOME"/%s/%s && head -c %d -- %s' % (self.rdir, shlex.quote(folder), APK_LIMIT + 1, shlex.quote(name))
        code = FETCH(self.host.command(script), dest, self.env(), FETCH_TIMEOUT_S)
        if code != 0:
            raise Stop(124 if code == 124 else 4, "fetching the APK from the lease failed (exit %d)" % code)
        if dest.stat().st_size > APK_LIMIT:
            raise Stop(4, "the APK is larger than %d bytes" % APK_LIMIT)

    def text(self, relative: str) -> str:
        code, out = self.run('head -c 20000 -- "$HOME"/%s/%s 2>/dev/null' % (self.rdir, shlex.quote(relative)), SHORT_TIMEOUT_S + 30)
        return out if code == 0 else ""

    def parts_present(self, paths_: Sequence[str]) -> List[str]:
        """The sdkmanager paths (of `paths_`: the lock's own, `platforms;android-37.0`, not the ask) whose folder on the lease holds a `source.properties`."""
        code, out = self.run(parts_script(paths_), SHORT_TIMEOUT_S + 30)
        if code != 0:
            raise kvm.ssh_failure("looking for the SDK parts", code)
        return [line.strip() for line in out.splitlines() if line.strip() in paths_]

    def install_parts(self, names: Sequence[str]) -> None:
        script = 'cd "$HOME"/%s/deep-qa/scripts && python3 -B provision.py install --tool %s --packages %s --yes' % (REMOTE_PLUGIN, PARTS_ENTRY, ",".join(names))
        code, out = self.run(script, PARTS_TIMEOUT_S)
        if code != 0:
            raise Stop(4, "installing the SDK parts on the lease failed (exit %d): %s" % (code, clean_tail(out)))

    def flutter_version(self) -> Optional[str]:
        code, out = self.run("%s %s --version --machine 2>/dev/null" % (" ".join("%s=%s" % item for item in FLUTTER_ENV), " ".join(FLUTTER)), SHORT_TIMEOUT_S + 30)
        return _flutter_version(out) if code == 0 else None

    def remove(self) -> None:
        code, _out = self.run('rm -rf -- "$HOME"/%s "$HOME"/%s.log' % (self.rdir, self.rdir), SHORT_TIMEOUT_S + 30)
        if code != 0:
            cmdkit.warn("the build folder on the lease could not be removed (exit %d): it goes with the lease" % code)


def _flutter_version(text: str) -> Optional[str]:
    try:
        found = json.loads(text)
    except ValueError:
        return None
    version = found.get("frameworkVersion") if isinstance(found, dict) else None
    return version if isinstance(version, str) and re.fullmatch(r"[0-9A-Za-z.+-]{1,40}", version) else None


# ---------------------------------------------------------------- one command's context

@dataclass
class Context:
    root: Path
    run_id: str
    package: str
    environ: Mapping[str, str]
    lock: dict
    tc: Toolchain
    env: Dict[str, str]
    lease_id: Optional[str] = None
    machine: Optional[Lease] = None
    install_parts: bool = False
    warnings: List[str] = field(default_factory=list)

    @property
    def where(self) -> str:
        return "lease:" + self.lease_id if self.lease_id else "local"

    def warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)


def resolve_app(root: Path, run_id: str, choice: Optional[str]) -> str:
    """The package of the scope's app. A device of this run decides (`--app` may only repeat it); without one, the scope's single Android target or `--app`."""
    try:
        dev = devstate.load(root, run_id)
    except DeviceStateError as exc:
        raise Stop(5, str(exc))
    if dev is None:
        return devstate.android_app(root, choice)
    if choice is not None and devstate.android_app(root, choice) != dev.app:
        raise Stop(2, "--app names another app than the device of this run: run device.py down first")
    return dev.app


def parse_where(value: Optional[str], apk: Optional[str] = None) -> Optional[str]:
    """None for a build here, the lease id for `lease:ID`; Stop 2 for anything else, or for a place named together with `--apk`."""
    if value is not None and apk is not None:
        raise Stop(2, "--apk skips the build: it takes no --where")
    if value in (None, "local"):
        return None
    if value.startswith("lease:") and devstate.LEASE_ID_RE.fullmatch(value[len("lease:"):]):
        return value[len("lease:"):]
    raise Stop(2, "--where is local or lease:ID")


def _context(root: Path, run_id: str, package: str, environ: Mapping[str, str], lease_id: Optional[str]) -> Context:
    lock = cmdkit.lock_or_stop()
    tc = toolchain(environ, lock)
    env = build_env(environ, tc)
    ctx = Context(root, run_id, package, environ, lock, tc, env, lease_id)
    if lease_id is not None:
        ctx.machine = Lease(root, run_id, lease_id, environ, lock)
    return ctx


def _git(ctx: Context, *args: str) -> Tuple[int, str]:
    code, out, _err = RUNNER(["git", "-c", "core.fsmonitor=false", *args], env=dict(ctx.env), cwd=str(ctx.root), timeout=SHORT_TIMEOUT_S)
    return code, out


def is_dirty(ctx: Context) -> bool:
    """True when `git status --porcelain` lists anything but `.deep-qa`."""
    code, out = _git(ctx, "status", "--porcelain", "--", ".", ":(exclude).deep-qa")
    if code != 0:
        raise Stop(4, "git could not read the project's state")
    return bool(out.strip())


def has_commit(ctx: Context) -> bool:
    return _git(ctx, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")[0] == 0


def head_text(ctx: Context, rel: str) -> str:
    """A file as the commit that is built has it (`git show HEAD:./<path>`, relative to the project folder); empty when it is not there."""
    code, out = _git(ctx, "show", "HEAD:./" + rel)
    return out[:200_000] if code == 0 else ""


def head_has(ctx: Context, rel: str) -> bool:
    return _git(ctx, "cat-file", "-e", "HEAD:./" + rel)[0] == 0


def work_parent(environ: Mapping[str, str]) -> str:
    folder = environ.get("TMPDIR") or tempfile.gettempdir()
    return folder if os.path.isdir(folder) else tempfile.gettempdir()


def collect_rows(ctx: Context) -> Tuple[List[Row], Optional[Project], Optional[int]]:
    """The preflight rows, the project and the compileSdk the rows were made for."""
    project: Optional[Project] = None
    error = ""
    if not has_commit(ctx):
        error = "the project is not a git repository with a commit: commit it (the build is of `git archive HEAD`), or build the APK yourself and pass it with --apk"
    else:
        try:
            project = find_project(ctx.root, ctx.package, lambda rel: head_has(ctx, rel))
        except Stop as exc:
            error = exc.message
    sdk_number: Optional[int] = None
    wrapper_text: Optional[str] = None
    if project is not None:                                              # the commit that is built is what is read, not the working tree
        for rel in project.sdk_files():
            sdk_number = compile_sdk(head_text(ctx, rel))
            if sdk_number is not None:
                break
        if project.framework != "expo":
            wrapper_text = head_text(ctx, _join(project.wrapper_dirs()[0], WRAPPER_FILE)) or None
    aapt2_error = ""
    try:
        need_aapt2(ctx.tc)
    except Stop as exc:
        aapt2_error = exc.message
    facts = ctx.machine.facts() if ctx.machine is not None else local_facts(ctx.tc, ctx.env, work_parent(ctx.environ))
    who = {"sdk": "pinned", "jdk": "pinned", "node": "pinned"} if ctx.machine is not None else {"sdk": ctx.tc.sdk, "jdk": ctx.tc.jdk, "node": ctx.tc.node,
                                                                                             "jdk_note": ctx.tc.jdk_note}
    rows = assemble(project, error, facts, who=who, remote=ctx.machine is not None, sdk_number=sdk_number, aapt2_error=aapt2_error, wrapper_text=wrapper_text)
    return rows, project, sdk_number


# ---------------------------------------------------------------- the build

@contextlib.contextmanager
def scratch(environ: Mapping[str, str]) -> Iterator[Path]:
    """A new mode-0700 folder outside the project, removed afterwards, whatever happens."""
    folder = Path(tempfile.mkdtemp(prefix="deepqa-build-", dir=work_parent(environ)))
    try:
        yield folder
    finally:
        shutil.rmtree(str(folder), ignore_errors=True)


def step_failure(step: Step, code: int, tail: str, root: Path, elapsed: float) -> Stop:
    """The Stop of a failed step: its name, its exit code and the tail of its log (text from a lease is masked already, by `Lease.run`). The clock decides what a
    death by signal was: a step that ran its whole time limit timed out (124, whatever its code, 137 after the kill included); a step that died before it
    (137 or any other 128+n, an out-of-memory kill) was killed, exit 4."""
    shown = secrets_scrub.scrub(tail, root).rstrip()
    if elapsed >= step.timeout:
        head, exit_code = "step %s ran past its time limit of %d minutes (exit 124)" % (step.name, int(step.timeout // 60)), 124
    elif 128 < code < 255:
        head, exit_code = "step %s was killed (out of memory or stopped) (exit %d)" % (step.name, code), 4
    else:
        head, exit_code = "step %s failed (exit %d)" % (step.name, code), 4
    return Stop(exit_code, head + ("\n" + shown if shown else ""))


def one_apk(names: Sequence[str]) -> str:
    if len(names) != 1:
        raise Stop(4, "the build left %s: exactly one debug APK is expected" % ("no APK" if not names else "%d APKs" % len(names)))
    return names[0]


def ensure_parts(ctx: Context, catalog: str) -> None:
    """Before Gradle: the parts the project's version catalogue asks for are installed here (or on the lease), the pinned ones named when they are missing and installed when the human
    agreed (`--install-sdk-parts`); an ask that no lock entry pins stops the build with its name."""
    asks = sdk_asks(catalog)
    if not asks:
        return
    pinned, unpinned = pinned_parts(asks, ctx.lock)
    if unpinned:
        raise Stop(4, "the build asks for SDK parts the lock does not pin: %s (gradle may not download them: sdkDownload is off)" % ", ".join(unpinned))
    real = {ask: real_path(ask, pinned, ctx.lock) for ask in pinned}
    if ctx.machine is not None:
        found = set(ctx.machine.parts_present(list(real.values())))
        have = {ask for ask in pinned if real[ask] in found}
    else:
        home = ctx.tc.android_home
        have = {ask for ask in pinned if (home.joinpath(*real[ask].split(";")) / "source.properties").is_file()}
    missing = [ask for ask in pinned if ask not in have]
    if not missing:
        return
    entries = {pinned[ask][0] for ask in missing}
    names = [pinned[ask][1] for ask in missing if pinned[ask][0] == PARTS_ENTRY]
    if entries != {PARTS_ENTRY}:
        raise Stop(4, "the build asks for parts of the pinned SDK that are missing (%s): install android-sdk first (provision.py install --tool android-sdk)" % ", ".join(missing))
    command = "provision.py install --tool %s --packages %s --yes" % (PARTS_ENTRY, ",".join(names))
    if not ctx.install_parts:
        raise Stop(4, parts_message(missing, command))
    ctx.warn("SDK parts installed for this build: %s" % ", ".join(missing))
    if ctx.machine is not None:
        ctx.machine.install_parts(names)
    else:
        code = provision.main(["install", "--tool", PARTS_ENTRY, "--packages", ",".join(names), "--yes"], environ=ctx.environ)
        if code != 0:
            raise Stop(4, "installing the SDK parts failed (exit %d)" % code)


def build_locally(ctx: Context, project: Project, work: Path) -> Tuple[Path, Optional[str]]:
    """Extract `git archive HEAD` into the scratch folder, run the steps, and return the one APK they left (and Flutter's version)."""
    src = work / "src"
    src.mkdir(mode=0o700)
    code, message = PIPE(["git", "-c", "core.fsmonitor=false", "archive", "HEAD"], ["tar", "-x", "--no-same-owner", "-C", str(src)], ctx.env, str(ctx.root), COPY_TIMEOUT_S)
    if code != 0:
        raise Stop(124 if code == 124 else 4, "copying the project failed: %s" % message)
    _discard(src / ".deep-qa")                                           # before any build step: the state folder never reaches the build
    log = work / "step.log"
    version: Optional[str] = None
    if project.framework == "flutter":
        found = RUNNER(list(FLUTTER) + ["--version", "--machine"], env={**ctx.env, **dict(FLUTTER_ENV)}, cwd=str(src), timeout=SHORT_TIMEOUT_S)
        version = _flutter_version(found[1]) if found[0] == 0 else None
    for step in plan(project):
        cwd = src / step.cwd
        if not cwd.is_dir() or not _inside(src, cwd):
            raise Stop(4, "step %s: its folder is not in the copy of the project" % step.name)
        if step.name == "gradle assembleDebug":
            message = wrapper_warning(_read_text(cwd / WRAPPER_FILE))
            if message:
                ctx.warn("gradle wrapper: " + message)
            ensure_parts(ctx, _read_text(src / project.rel / RN_CATALOG))
        started = CLOCK()
        code = STEP(step.argv, {**ctx.env, **dict(step.env)}, str(cwd), step.timeout, log)
        if code != 0:
            raise step_failure(step, code, read_tail(log), ctx.root, CLOCK() - started)
    folder, pattern = project.apk_place()
    found_apks = sorted(glob.glob(os.path.join(glob.escape(str(src / folder)), pattern)))
    chosen = Path(one_apk(found_apks))
    if chosen.is_symlink() or not chosen.is_file() or not _inside(src, chosen):
        raise Stop(4, "the build's APK is not a plain file inside the copy of the project")
    return chosen, version


def build_remotely(ctx: Context, project: Project, work: Path) -> Tuple[Path, Optional[str]]:
    machine = ctx.machine
    assert machine is not None
    machine.ship(ctx.root)
    for step in plan(project):
        if step.name == "gradle assembleDebug":
            message = wrapper_warning(machine.text(_join(step.cwd, WRAPPER_FILE)))
            if message:
                ctx.warn("gradle wrapper: " + message)
            ensure_parts(ctx, machine.text(_join(project.rel, RN_CATALOG)))
        started = CLOCK()
        code, tail = machine.run(machine.step_script(step), step.timeout + 120)
        if code != 0:
            raise step_failure(step, code, clean_tail(tail), ctx.root, CLOCK() - started)
    folder, pattern = project.apk_place()
    name = one_apk(machine.apk_names(folder, pattern))
    expected = machine.sha256(folder, name)
    dest = work / "fetched.apk"
    machine.fetch(folder, name, dest)
    if _sha256_file(dest) != expected:
        raise Stop(5, "the APK fetched from the lease does not match the checksum the lease computed: nothing was written")
    return dest, machine.flutter_version() if project.framework == "flutter" else None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def stage(run_dir: Path, source: Path) -> Tuple[Path, str]:
    """A private copy of `source` in the run's `mobile` folder under a new name, and its sha256 (the package is read from the copy, never from a file that
    may change meanwhile)."""
    folder = run_dir / FOLDER
    try:
        os.mkdir(str(folder), 0o700)
    except FileExistsError:
        pass
    if not stat.S_ISDIR(os.lstat(str(folder)).st_mode):
        raise Stop(5, "runs/<run>/%s is not a plain folder" % FOLDER)
    # The source is opened without following a link (a link put at its place after it was checked) and without blocking on a pipe, and what was opened is
    # checked: a plain file, at most `APK_LIMIT` bytes.
    try:
        src_fd = os.open(str(source), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise Stop(4, "the APK cannot be opened as a plain file (a link, or gone)") from None
    try:
        info = os.fstat(src_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > APK_LIMIT:
            raise Stop(4, "the APK is not a plain file of at most %d bytes" % APK_LIMIT)
    except BaseException:
        os.close(src_fd)
        raise
    temp = folder / (".app-%s.tmp" % secrets.token_hex(6))
    digest = hashlib.sha256()
    try:
        fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except BaseException:
        os.close(src_fd)
        raise
    try:
        with os.fdopen(fd, "wb") as out, os.fdopen(src_fd, "rb") as handle:
            src_fd = -1
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
                out.write(block)
    except BaseException:
        if src_fd >= 0:
            os.close(src_fd)
        _discard(temp)
        raise
    return temp, digest.hexdigest()


def finish(ctx: Context, run_dir: Path, source: Path, info: Mapping[str, Any]) -> int:
    """Check the package of `source`, then (only then) write `mobile/app.apk` and `mobile/build.json`, tell the ledger and print the result."""
    temp, sha = stage(run_dir, source)
    try:
        found = package_of(temp, runner=RUNNER, aapt2=need_aapt2(ctx.tc), env=ctx.env)
        if found != ctx.package:
            raise Stop(4, "that APK is of package %s, not of the scope's app %s: nothing was written" % (found, ctx.package))
        result: Dict[str, Any] = {"schema": SCHEMA, "apk": "%s/%s" % (FOLDER, APK_FILE), "sha256": sha, "package": found, "framework": info["framework"],
                                  "where": info["where"], "dirty": info["dirty"], "sdk": info["sdk"], "jdk": info["jdk"], "warnings": list(ctx.warnings)}
        if info.get("node"):
            result["node"] = info["node"]
        if info.get("flutter_version"):
            result["flutter_version"] = info["flutter_version"]
        os.replace(str(temp), str(run_dir / FOLDER / APK_FILE))
        write_json_atomic(run_dir / FOLDER / RESULT_FILE, result)
    finally:
        _discard(temp)
    cmdkit.ledger_note(ctx.root, ctx.run_id, {"build": "android-debug", "where": result["where"], "framework": result["framework"], "package": found,
                                              "sha256": sha, "dirty": result["dirty"]}, surface="android")
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    return 0


# ---------------------------------------------------------------- the commands

def cmd_preflight(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    package = resolve_app(root, args.run, args.app)
    ctx = _context(root, args.run, package, environ, parse_where(args.where))
    rows, _project, _sdk = collect_rows(ctx)
    sys.stdout.write(render(rows))
    return 4 if any(row.status == "FAIL" for row in rows) else 0


def cmd_build(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    package = resolve_app(root, args.run, args.app)
    lease_id = parse_where(args.where, args.apk)
    supplied = cmdkit.file_arg(root, args.apk, "--apk", APK_LIMIT) if args.apk is not None else None
    if supplied is not None and _inside(root / paths.STATE_DIR, supplied):
        raise Stop(2, "--apk is a file of the state folder (%s): that is never an APK" % paths.STATE_DIR)
    ctx = _context(root, args.run, package, environ, lease_id)
    ctx.install_parts = bool(getattr(args, "install_sdk_parts", False))
    if supplied is not None:
        need_aapt2(ctx.tc)
        return finish(ctx, run_dir, supplied, {"framework": None, "where": "supplied", "dirty": None, "sdk": None, "jdk": None})
    try:
        rows, project, _sdk = collect_rows(ctx)
        failed = [row for row in rows if row.status == "FAIL"]
        if failed or project is None:
            sys.stderr.write(render(rows))
            return 4
        for row in rows:
            if row.status == "WARN":
                ctx.warn("%s: %s" % (row.name, row.detail))
                cmdkit.warn("warning: %s: %s" % (row.name, row.detail))
        dirty = is_dirty(ctx)
        with scratch(environ) as work:
            if ctx.machine is not None:
                source, version = build_remotely(ctx, project, work)
            else:
                source, version = build_locally(ctx, project, work)
            local = ctx.machine is None
            return finish(ctx, run_dir, source, {"framework": project.framework, "where": ctx.where, "dirty": dirty, "sdk": ctx.tc.sdk if local else "pinned",
                                                 "jdk": ctx.tc.jdk if local else "pinned", "flutter_version": version,
                                                 "node": (ctx.tc.node if local else "pinned") if project.framework in ("expo", "react-native") else None})
    finally:
        if ctx.machine is not None and ctx.machine.shipped:
            ctx.machine.remove()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="build_app.py", allow_abbrev=False, description="A debug APK of the app under test: preflight and build-android-debug.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func, text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, allow_abbrev=False)
        p.set_defaults(func=func)
        p.add_argument("--run", required=True)
        p.add_argument("--app", metavar="TARGET_ID", help="the scope's android app target, when it has more than one")
        return p

    p = add("preflight", cmd_preflight, "check what a debug build needs, and name what is missing")
    p.add_argument("--where", help="local (default) or lease:ID, a prepared lease of this run")
    p = add("build-android-debug", cmd_build, "build the debug APK (or take one with --apk) and check that it is the scope's app")
    p.add_argument("--install-sdk-parts", action="store_true", help="the human agreed to the Android SDK terms: install the pinned parts a React Native build asks for (platform, build-tools, NDK, CMake) when they are missing")
    p.add_argument("--apk", metavar="PATH", help="an APK you built: skip the build, read its package, and keep it as the run's app (inside the project folder)")
    p.add_argument("--where", help="local (default) or lease:ID, a prepared lease of this run")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {DeviceStateError: 5})


if __name__ == "__main__":
    sys.exit(main())
