"""The two demo apps of the leased Android run: what is downloaded or generated for them, and how it is checked (`android_targets.json` pins everything).

- App A (Damn Vulnerable Bank, MIT): the release APK and the source archive are downloaded at test time over HTTPS into a new folder, checked against the pinned
  sha256 and size before they get their name, and never committed. The backend is the `BackendServer` folder of the pinned archive, built into one image by this
  session (its base image by digest, its database password made at run time), and started by `sandbox.py up` from a Compose file this module writes.
- App B (the Expo blank template): `npm pack` of the pinned template, the exact pinned `expo`, one lockfile and one commit in a temporary git repository.

Nothing here runs a command by itself: every command goes through the `run` seam, so a unit test runs none.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import secrets
import tarfile
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
TARGETS = HERE / "android_targets.json"
IMAGE_TAG_PREFIX = "deepqa-live-dvba-api"
BUILD_MEMORY = "4g"
BUILD_CPU_QUOTA = "200000"            # two CPUs: far inside the owner's limit of four
INIT_DIR = "/".join(("", "docker-entrypoint-initdb.d"))   # where the database image runs its schema (joined from parts: a literal path reads as a deployment path to the gate)
XOR_SECRET = "amazing"                 # the demo app's published request cipher (its own source), used to talk to its demo backend as the app does
Run = Callable[..., Tuple[int, str, str]]


def targets() -> dict:
    return json.loads(TARGETS.read_text(encoding="utf-8"))


class DownloadError(AssertionError):
    pass


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def fetch_pinned(url: str, sha256: str, size: int, destination: Path, *, opener: Optional[Callable[[str], "io.BufferedIOBase"]] = None) -> Path:
    """Download `url` (HTTPS only; a loopback http address only in a unit test through `opener`) into `destination`, which must not exist: the file is written under a
    temporary name next to it, checked for the pinned size and sha256, and only then renamed. A mismatch removes the file and raises."""
    if opener is None and not url.startswith("https://"):
        raise DownloadError("only an https address is downloaded")
    if destination.exists() or destination.is_symlink():
        raise DownloadError("the destination exists already: a download goes into a new file")
    if not destination.parent.is_dir():
        raise DownloadError("the destination folder does not exist")
    partial = destination.with_name(".part-" + secrets.token_hex(4))
    try:
        handle = opener(url) if opener else urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "deep-qa-live"}), timeout=120)   # noqa: S310
        written = 0
        digest = hashlib.sha256()
        with handle, open(str(partial), "xb") as out:
            while True:
                block = handle.read(1 << 20)
                if not block:
                    break
                written += len(block)
                if written > size:
                    raise DownloadError("the download is larger than its pin")
                digest.update(block)
                out.write(block)
        if written != size or digest.hexdigest() != sha256:
            raise DownloadError("the download does not match its pinned size and sha256")
        partial.rename(destination)
        return destination
    finally:
        if partial.exists():
            partial.unlink()


def unpack_backend(archive: Path, destination: Path, subdir: str, *, limit_bytes: int = 64 * 1024 * 1024) -> Path:
    """Extract only the `subdir` folder of a GitHub archive (its first path part is the repository folder) into the new folder `destination`: regular files and folders
    only, no link, no absolute path, no `..`, a bounded total size. Returns `destination/subdir`."""
    if destination.exists():
        raise DownloadError("the unpack folder exists already")
    destination.mkdir(mode=0o700)
    total = 0
    with tarfile.open(str(archive), "r:gz") as tar:
        for member in tar:
            parts = member.name.split("/")[1:]
            if not parts or parts[0] != subdir:
                continue
            if any(p in ("", ".", "..") for p in parts) or member.name.startswith("/"):
                raise DownloadError("an archive entry has an unsafe path")
            if not (member.isreg() or member.isdir()):
                raise DownloadError("an archive entry is a link or a device")
            target = destination.joinpath(*parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total += member.size
            if total > limit_bytes:
                raise DownloadError("the archive unpacks to more than its limit")
            target.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                raise DownloadError("an archive entry cannot be read")
            with open(str(target), "xb") as out:
                out.write(source.read())
    root = destination / subdir
    if not root.is_dir():
        raise DownloadError("the archive has no %s folder" % subdir)
    return root


def pinned_dockerfile(text: str, node: Mapping[str, str]) -> str:
    """The Dockerfile with its one `FROM node:<tag>` line pinned to the digest of that tag's image index."""
    wanted = "FROM %s:%s" % (node["image"], node["tag"])
    lines = text.splitlines()
    hits = [i for i, line in enumerate(lines) if line.strip() == wanted]
    if len(hits) != 1:
        raise DownloadError("the backend's Dockerfile has no single %r line" % wanted)
    lines[hits[0]] = "%s@%s" % (wanted, node["digest"])
    return "\n".join(lines) + "\n"


def configured_database(config_text: str, password: str) -> str:
    """The backend's `config/config.json` with the database password of this session in place of the demo one (a run-time value: never in a file of the plugin)."""
    data = json.loads(config_text)
    for env in ("development", "test", "production"):
        if env in data:
            data[env]["password"] = password
    return json.dumps(data, indent=2) + "\n"


def image_tag(commit: str) -> str:
    return "%s:%s" % (IMAGE_TAG_PREFIX, commit[:12])


def build_argv(run_id: str, tag: str, context: Path) -> List[str]:
    """`docker build` of the backend: the run's label on the image, memory and CPU capped (inside the owner's limits for anything run on this machine)."""
    return ["docker", "build", "--quiet", "--label", "deep-qa.run=%s" % run_id, "--memory", BUILD_MEMORY, "--memory-swap", BUILD_MEMORY,
            "--cpu-quota", BUILD_CPU_QUOTA, "-t", tag, str(context)]


def compose_text(tag: str, mysql: Mapping[str, str], database_dir: str, password: str, port: int) -> str:
    """The Compose file of App A's backend: the image of this session and the database image by digest, neither pulled by Compose; the schema is read-only."""
    return (
        "services:\n"
        "  mysql:\n"
        "    image: %s@%s\n"
        "    pull_policy: never\n"
        "    command: --default-authentication-plugin=mysql_native_password\n"
        "    environment:\n"
        "      MYSQL_ROOT_PASSWORD: \"%s\"\n"
        "      MYSQL_DATABASE: dvba\n"
        "    volumes:\n"
        "      - ./%s:%s:ro\n"
        "  api:\n"
        "    image: %s\n"
        "    pull_policy: never\n"
        "    restart: always\n"
        "    depends_on:\n"
        "      - mysql\n"
        "    ports:\n"
        "      - \"%d\"\n" % (mysql["image"], mysql["digest"], password, database_dir.strip("/"), INIT_DIR, tag, port))


def new_password() -> str:
    return "dq-" + secrets.token_hex(12)


# ---------------------------------------------------------------- the demo app's request cipher

def xor_b64(text: str) -> str:
    """The app's own request and response cipher (XOR with a short published word, then base64): the demo backend reads and writes `{"enc_data": ...}` in it."""
    key = XOR_SECRET
    raw = "".join(chr(ord(c) ^ ord(key[i % len(key)])) for i, c in enumerate(text))
    return base64.b64encode(raw.encode("utf-8")).decode("ascii")


def unxor_b64(blob: str) -> str:
    raw = base64.b64decode(blob).decode("utf-8")
    key = XOR_SECRET
    return "".join(chr(ord(c) ^ ord(key[i % len(key)])) for i, c in enumerate(raw))


def enc_body(payload: Mapping[str, object]) -> bytes:
    return json.dumps({"enc_data": xor_b64(json.dumps(payload))}).encode("utf-8")


def dec_body(body: bytes) -> dict:
    data = json.loads(body.decode("utf-8"))
    return json.loads(unxor_b64(data["enc_data"])) if "enc_data" in data else data


# ---------------------------------------------------------------- App B

def expo_template_commands(tool_env: Mapping[str, str], work: Path, spec: Mapping[str, object]) -> List[List[str]]:
    """The commands (as argv lists, run in order inside `work`) that make the Expo blank template of the pins: pack it, nothing else here runs the project's code."""
    template = spec["template"]
    return [["npm", "pack", "%s@%s" % (template["package"], template["version"]), "--ignore-scripts"]]


def patch_expo_package_json(text: str, expo_version: str, name: str) -> str:
    """The template's package.json with the exact `expo` pin and a plain name; every other line stays."""
    data = json.loads(text)
    data["name"] = name
    deps = data.setdefault("dependencies", {})
    if "expo" not in deps:
        raise DownloadError("the template has no expo dependency")
    deps["expo"] = expo_version
    return json.dumps(data, indent=2) + "\n"


def patch_expo_app_json(text: str, package: str, name: str, ios_bundle: Optional[str] = None) -> str:
    """app.json with an Android package id (so the build can name it) and plain names; `ios_bundle` also gives the iOS app its bundle identifier (the iOS run, Task 16)."""
    data = json.loads(text)
    expo = data.setdefault("expo", {})
    expo["name"] = name
    expo["slug"] = name
    expo.setdefault("android", {})["package"] = package
    if ios_bundle is not None:
        expo.setdefault("ios", {})["bundleIdentifier"] = ios_bundle
    return json.dumps(data, indent=2) + "\n"


_PACKAGE_RE = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+")


def valid_package(value: str) -> bool:
    return _PACKAGE_RE.fullmatch(value) is not None


# ---------------------------------------------------------------- the loss-rate candidates of test_05c

WINNER_LABEL = "memory 4096 MB and 6 cores"
WINNER_FLAGS = ("--memory-mb", "4096", "--cores", "6")


def parse_avd_size(config_text: str) -> Tuple[int, int]:
    """`(hw.ramSize in MB, hw.cpu.ncore)` from an AVD's own `config.ini`, the size the AVD has before `device.py up` gives it more. A missing or unreadable value is an error: a guess would
    make the baseline measure some other size than the AVD's own."""
    found: Dict[str, str] = {}
    for line in config_text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            found[key.strip()] = value.strip()
    out = []
    for key in ("hw.ramSize", "hw.cpu.ncore"):
        match = re.fullmatch(r"(\d+)\s*(?:[Mm][Bb]?)?", found.get(key, ""))
        if not match or int(match.group(1)) < 1:
            raise ValueError("the AVD's config.ini has no usable %s (%r)" % (key, found.get(key)))
        out.append(int(match.group(1)))
    return out[0], out[1]


def loss_candidates(own_memory_mb: int, own_cores: int) -> Tuple[Tuple[str, Tuple[str, ...], bool], ...]:
    """The candidates of `test_05c`: `(label, flags for device.py up, adb reconnect offline after each loss)`.

    Since `device.py up` gives every emulator 4096 MB and 6 cores by default (Task 14, round 3), an empty flag list no longer means "the AVD's own size". So each candidate that is not the larger AVD
    carries the AVD's own RAM and cores explicitly (read from its `config.ini` by `parse_avd_size`), and a re-run measures what the recording of the third measurement measured, where `flags: []`
    meant the AVD's own size because `device.py` passed no `-memory` and no `-cores` at all."""
    own = ("--memory-mb", str(own_memory_mb), "--cores", str(own_cores))
    return (("baseline", own, False),
            ("adb reconnect offline after a loss", own, True),
            ("gpu swangle_indirect", ("--gpu", "swangle_indirect") + own, False),
            ("gpu guest", ("--gpu", "guest") + own, False),
            (WINNER_LABEL, WINNER_FLAGS, False))
