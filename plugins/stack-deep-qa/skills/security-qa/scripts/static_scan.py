"""Static security scanners: seven open-source tools run in containers without a network, over a read-only copy of the project.

The tools are Opengrep (SAST, with our own rules), OSV-Scanner and Trivy (dependencies and misconfiguration), Syft
(an SBOM), zizmor (GitHub Actions workflows), and Betterleaks and TruffleHog (secrets). None of them touches a target,
so none needs a scope. Every container runs as `provision.docker_argv` builds it: `--network none`, a read-only root,
no capabilities, the project mounted `:ro` at `/src`, one folder mounted `:rw` at `/out`. The one networked run is
`update-db`: it downloads the vulnerability databases of Trivy and OSV-Scanner into `DEEP_QA_TOOLS_DIR`, and needs the
human's `--yes`; the scans then read those databases offline.

What a scanner wrote never goes to the run folder as it is. Each scanner writes into a private folder outside the
project (mode 0700, removed when the scan ends, even on failure), and `scrub_secrets` copies from there into
`runs/<run>/evidence/security/<tool>/`: SARIF loses every `snippet`, `contextRegion`, fix and logical location and
has its message texts masked; TruffleHog rows are rebuilt from an allowlist, so `Raw`, `RawV2`, `Redacted`,
`ExtraData`, `StructuredData` and `SecretParts` can never come through. A scanner that fails leaves nothing in evidence.

Every scanner container carries the run label (`deep-qa.run=<run>`), so `sandbox.py status` lists it and `down` removes it;
a scan that the runner stops at its timeout (exit 124) removes the containers of its run at once. (Static scans do not go through
`qa_guard.py run`: it needs a target and a scope, and these touch none.)

Each scanner leaves one ledger `note`: `{"scanner", "status", "exit", "results", "seconds"}` (`status` is `ran`, or `failed`
for an exit outside 0 and 1 or a missing report file: a failed scan counts as not run, keeps nothing in evidence and has an
`error` with the masked reason), or `{"scanner", "skipped"}` with the reason when it is not installed. Exit codes: 0 done, 2 usage, 3 needs `--yes`, 4 a tool, image or database is
missing or a download failed, 5 bad state, 124, 125, 126, 127 as the runner reports them.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import guard_argv, loads_bounded, paths, read_bounded_json, write_json_atomic  # noqa: E402
from masking import mask_text  # noqa: E402
import secrets_scrub  # noqa: E402
import provision  # noqa: E402
import sandbox  # noqa: E402
from provision import Mount  # noqa: E402
from secret_file import private_dir  # noqa: E402

SCANNERS = ("opengrep", "osv-scanner", "syft", "trivy", "zizmor", "betterleaks", "trufflehog")
SKILL_DIR = _HERE.parent
RULES_DIR = SKILL_DIR / "assets" / "opengrep"
EVIDENCE = ("evidence", "security")
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024
MAX_DEPTH = 64
MAX_ROWS = 200000
TIMEOUTS = {"opengrep": 1800.0}
DEFAULT_TIMEOUT = 900.0
UPDATE_TIMEOUT = 1800.0
GUARD_TIMEOUT = 60
# a tool whose report is its standard output: `run` writes what it printed into the raw folder under this name
STDOUT_REPORTS = {"zizmor": "zizmor.sarif", "trufflehog": "trufflehog.ndjson"}
# the file each scanner always writes when it ran; TruffleHog prints nothing when it found nothing, so none is expected of it
REPORT_FILES = {"opengrep": "opengrep.sarif", "osv-scanner": "osv.sarif", "syft": "sbom.cdx.json", "trivy": "trivy.sarif",
                "zizmor": "zizmor.sarif", "betterleaks": "betterleaks.sarif", "trufflehog": None}
# what each tool needs from the project, and the folder of the vulnerability database it reads
LOCKFILES = frozenset((
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb", "Pipfile.lock",
    "poetry.lock", "uv.lock", "pdm.lock", "requirements.txt", "go.mod", "go.sum", "Cargo.lock", "Gemfile.lock",
    "composer.lock", "gradle.lockfile", "packages.lock.json", "mix.lock", "pubspec.lock"))
SKIP_DIRS = frozenset(("node_modules", ".git", ".deep-qa", ".venv", "venv", "vendor", "dist", "build", "__pycache__"))
MAX_WALK_ENTRIES = 20000
MAX_WALK_DEPTH = 6
DB_DIR = {"trivy": "trivy-db", "osv-scanner": "osv-db"}
NEEDS_LOCKFILE = ("osv-scanner", "syft", "trivy")
# SARIF keys that can hold the matched text, a fix that quotes it, or file contents; dropped wherever they occur
DROP_KEYS = frozenset(("snippet", "contextRegion", "fixes", "insertedContent", "logicalLocations", "contents"))
MASKED_TEXT_HOLDERS = frozenset(("message", "shortDescription", "fullDescription", "help"))
# the only TruffleHog fields that are kept
TRUFFLEHOG_KEEP = ("SourceType", "SourceName", "DetectorType", "DetectorName", "DetectorDescription", "DecoderName",
                   "Verified")

RUNNER = provision.RUNNER            # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)


class Stop(Exception):
    """A command that cannot go on: carries the exit code."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _warn(text: str) -> None:
    sys.stderr.write("%s\n" % text)


# ---------------------------------------------------------------- the container commands

def _image_tool(name: str) -> str:
    """The lock entry whose image runs the scanner: Opengrep is a release binary that runs in the Debian image."""
    return "debian-slim" if name == "opengrep" else name


def _container_env(name: str) -> Dict[str, str]:
    """Constants that go into the container: `HOME` is a writable folder (the root is read-only, and a user without
    a passwd entry gets `/`), and each tool's own switch that turns its update check or its network off."""
    env = {"HOME": "/tmp"}
    if name == "osv-scanner":
        env["OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY"] = "/db"
    if name == "syft":
        env["SYFT_CHECK_FOR_APP_UPDATE"] = "false"
    return env


def _with_env(argv: List[str], ref: str, env: Mapping[str, str]) -> List[str]:
    """`argv` with `-e NAME=value` pairs for the constants of `env` in front of the image reference."""
    at = argv.index(ref)
    pairs: List[str] = []
    for key in sorted(env):
        pairs += ["-e", "%s=%s" % (key, env[key])]
    return argv[:at] + pairs + argv[at:]


def _run_docker(tool: str, args: Sequence[str], *, lock: dict, mounts: Sequence[Mount], env: Mapping[str, str],
                network: str = "none", entrypoint: Optional[str] = None, run: Optional[str] = None,
                tmpfs: Sequence[str] = ()) -> List[str]:
    """The `docker run` command; with `run` the container carries the run label, so `sandbox.py status` lists it and `down`
    (or a timed-out scan) removes it."""
    argv = provision.docker_argv(tool, args, lock=lock, network=network, mounts=mounts, entrypoint=entrypoint,
                                 labels={sandbox.LABEL: run} if run else None, tmpfs=tmpfs)
    return _with_env(argv, provision.image_ref(tool, lock), env)


def _rule_files() -> List[Path]:
    return sorted(RULES_DIR.glob("*.json"))


def scanner_argv(name: str, *, root: Path, out: Path, lock: dict, environ: Mapping[str, str],
                 run: Optional[str] = None) -> List[str]:
    """The `docker run` command of one scanner: no network, a read-only root, `root` at `/src` read-only, `out` at
    `/out` read-write. Nothing here needs the tool to be installed; `run` checks that."""
    if name not in SCANNERS:
        raise ValueError("unknown scanner %r: one of %s" % (name, ", ".join(SCANNERS)))
    mounts = [Mount(Path(root), "/src", "ro"), Mount(Path(out), "/out", "rw")]
    entrypoint: Optional[str] = None
    if name == "opengrep":
        # Opengrep 2.1.0 reads a rule file given by name, but `--config <folder>` takes `.yaml` and `.yml` files only
        # (Rule_file.is_valid_rule_filename), so each of our `.json` rules is a `--config` of its own. It has no
        # `--metrics` flag and never contacts a server.
        mounts += [Mount(provision.install_dir("opengrep", lock, environ), "/tools/opengrep", "ro"),
                   Mount(RULES_DIR, "/rules", "ro")]
        args: List[str] = ["/tools/opengrep/opengrep", "scan"]
        for rule in _rule_files():
            args += ["--config", "/rules/%s" % rule.name]
        args += ["--sarif", "-o", "/out/opengrep.sarif", "/src"]
    elif name == "osv-scanner":
        mounts.append(Mount(provision.tools_dir(environ) / DB_DIR[name], "/db", "ro"))
        args = ["scan", "source", "-r", "--offline", "--format", "sarif", "--output-file", "/out/osv.sarif", "/src"]
    elif name == "syft":
        args = ["scan", "dir:/src", "-o", "cyclonedx-json=/out/sbom.cdx.json"]
    elif name == "trivy":
        mounts.append(Mount(provision.tools_dir(environ) / DB_DIR[name], "/cache", "ro"))
        args = ["fs", "--scanners", "vuln,misconfig,license", "--format", "sarif", "-o", "/out/trivy.sarif",
                "--cache-dir", "/cache", "--skip-db-update", "--skip-java-db-update", "--skip-check-update",
                "--offline-scan", "--disable-telemetry", "--skip-version-check", "/src"]
    elif name == "zizmor":
        # the whole project, not its workflows folder: zizmor writes each file's path relative to the input it was given, so
        # `/src/.github/workflows` would name the file `ci.yml` and lose where it is (it finds the workflows itself)
        args = ["--offline", "--format", "sarif", "/src"]
    elif name == "betterleaks":
        # `--redact=100` hides the value in the findings the report is built from; `scrub_secrets` does not rely on it
        args = ["dir", "/src", "--report-format", "sarif", "--report-path", "/out/betterleaks.sarif", "--no-banner",
                "--redact=100"]
    else:
        # the image's own entrypoint is a bash wrapper that runs its last argument through `bash -c`: bypass it
        entrypoint = "trufflehog"
        args = ["filesystem", "/src", "--json", "--no-verification", "--no-update"]
    # The project's own `.deep-qa/` (runs, raw tool output, evidence) is the plugin's state, not the project's code: an empty
    # memory folder hides it from the scanner. Only when it exists: the engine cannot create a mount point inside a
    # read-only mount (a live check), and a project without the folder has nothing to hide.
    hidden = ["/src/%s" % paths.STATE_DIR] if (Path(root) / paths.STATE_DIR).is_dir() else []
    return _run_docker(_image_tool(name), args, lock=lock, mounts=mounts, env=_container_env(name),
                       entrypoint=entrypoint, run=run, tmpfs=hidden)


# ---------------------------------------------------------------- scrubbing what a scanner wrote

def _scrub_node(node: object) -> object:
    if isinstance(node, dict):
        out: Dict[str, object] = {}
        for key, value in node.items():
            if key in DROP_KEYS:
                continue
            if key in MASKED_TEXT_HOLDERS and isinstance(value, dict):
                value = {k: secrets_scrub.scrub(v) if k in ("text", "markdown") and isinstance(v, str) else v
                         for k, v in value.items()}
            out[key] = _scrub_node(value)
        return out
    if isinstance(node, list):
        return [_scrub_node(item) for item in node]
    return node


def _scrub_sarif(path: Path, dest: Path) -> int:
    document = read_bounded_json(path, MAX_OUTPUT_BYTES, MAX_DEPTH)
    if not isinstance(document, dict) or not isinstance(document.get("runs"), list):
        raise ValueError("%s is not a SARIF document with a runs list" % path.name)
    clean = secrets_scrub.scrub_json(_scrub_node(document))          # every other string loses a role's secret value too
    write_json_atomic(dest / path.name, clean)
    return sum(len(run["results"]) for run in clean["runs"]  # type: ignore[index]
               if isinstance(run, dict) and isinstance(run.get("results"), list))


def _trufflehog_row(row: object) -> Optional[dict]:
    """The allowlisted copy of one TruffleHog result, or None when it is not a result with a detector and a file."""
    if not isinstance(row, dict) or not isinstance(row.get("DetectorName"), str):
        return None
    data = row.get("SourceMetadata")
    data = data.get("Data") if isinstance(data, dict) else None
    where = data.get("Filesystem") if isinstance(data, dict) else None
    file, line = (where.get("file"), where.get("line")) if isinstance(where, dict) else (None, None)
    if not isinstance(file, str):
        return None
    has_line = isinstance(line, int) and not isinstance(line, bool)      # TruffleHog leaves out a zero or unknown line
    kept: Dict[str, object] = {}
    for key in TRUFFLEHOG_KEEP:
        value = row.get(key)
        if isinstance(value, str):
            kept[key] = secrets_scrub.scrub(value)
        elif isinstance(value, (bool, int)):
            kept[key] = value
    location: Dict[str, object] = {"file": file}
    if has_line:
        location["line"] = line
    kept["SourceMetadata"] = {"Data": {"Filesystem": location}}
    return kept


def _scrub_trufflehog(path: Path, dest: Path) -> Tuple[int, int]:
    with open(str(path), "rb") as handle:
        data = handle.read(MAX_OUTPUT_BYTES + 1)
    lines = data[:MAX_OUTPUT_BYTES].split(b"\n")
    if len(data) > MAX_OUTPUT_BYTES:
        lines = lines[:-1]                                  # the last line was cut: it is not a whole row
    rows: List[str] = []
    skipped = 1 if len(data) > MAX_OUTPUT_BYTES else 0
    for raw in lines:
        if not raw.strip():
            continue
        try:
            if len(raw) > MAX_LINE_BYTES or len(rows) >= MAX_ROWS:
                raise ValueError("too large")
            row = _trufflehog_row(loads_bounded(raw.decode("utf-8"), MAX_DEPTH))
        except (ValueError, UnicodeDecodeError):
            row = None
        if row is None:
            skipped += 1
            continue
        rows.append(json.dumps(row, sort_keys=True, separators=(",", ":")))
    if rows:
        (dest / path.name).write_text("\n".join(rows) + "\n", encoding="utf-8")
    return len(rows), skipped


def _copy_sbom(path: Path, dest: Path) -> int:
    document = read_bounded_json(path, MAX_OUTPUT_BYTES, MAX_DEPTH)
    components = document.get("components") if isinstance(document, dict) else None
    if not isinstance(components, list):
        raise ValueError("%s is not a CycloneDX document" % path.name)
    text = Path(path).read_text(encoding="utf-8")
    (dest / path.name).write_text(secrets_scrub.scrub_values(text), encoding="utf-8")
    return len(components)


def scrub_dir(tool: str, raw_dir: Path, dest: Path, root: Optional[Path] = None) -> Tuple[int, int]:
    """Copy what `tool` wrote into `raw_dir` to `dest`, without anything that can hold a secret value: returns
    `(results kept, files or rows skipped)`. A file that is a link, too large, too deep or not what its name says is
    skipped; nothing of it is copied. The secret values of the project are hidden in the copy: pass its `root`, or call
    inside `secrets_scrub.active(root)` (`NoProject` otherwise)."""
    if root is not None:
        with secrets_scrub.active(root):
            return scrub_dir(tool, raw_dir, dest)
    secrets_scrub.require_project()
    raw_dir = Path(raw_dir)
    kept = skipped = 0
    created = False
    for path in sorted(raw_dir.iterdir()):
        if path.is_symlink() or not path.is_file():
            skipped += 1
            continue
        if not created:
            os.makedirs(str(dest), mode=0o755, exist_ok=True)
            created = True
        try:
            if path.suffix == ".sarif":
                kept += _scrub_sarif(path, dest)
            elif path.suffix == ".ndjson":
                count, bad = _scrub_trufflehog(path, dest)
                kept, skipped = kept + count, skipped + bad
            elif path.name.endswith(".cdx.json"):
                kept += _copy_sbom(path, dest)
            else:
                skipped += 1
        except (ValueError, OSError):
            skipped += 1
    return kept, skipped


def scrub_secrets(tool: str, raw_dir: Path, dest: Path) -> int:
    """`scrub_dir` for a caller that only wants the number of results kept."""
    return scrub_dir(tool, raw_dir, dest)[0]


# ---------------------------------------------------------------- what applies

def find_lockfile(root: Path) -> Optional[str]:
    """The first lockfile of a supported ecosystem in the project (relative path), looking at most six folders deep
    and at 20000 entries, and never inside a dependency or state folder."""
    root = Path(root)
    seen = 0
    for folder, dirs, files in os.walk(str(root)):
        depth = len(Path(folder).relative_to(root).parts)
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS) if depth < MAX_WALK_DEPTH else []
        for name in sorted(files):
            seen += 1
            if name in LOCKFILES:
                return (Path(folder) / name).relative_to(root).as_posix()
        seen += len(dirs)
        if seen > MAX_WALK_ENTRIES:
            return None
    return None


def has_workflows(root: Path) -> bool:
    folder = Path(root) / ".github" / "workflows"
    try:
        return folder.is_dir() and any(p.suffix in (".yml", ".yaml") for p in folder.iterdir())
    except OSError:
        return False


def applies(name: str, root: Path) -> Tuple[bool, str]:
    """Whether a scanner has anything to read in the project, and why."""
    if name in NEEDS_LOCKFILE:
        found = find_lockfile(root)
        return (True, "lockfile %s" % found) if found else (False, "no lockfile of a supported ecosystem")
    if name == "zizmor":
        return (True, "GitHub Actions workflows") if has_workflows(root) else (False, "no .github/workflows file")
    return True, "every project"


def _database_ready(name: str, environ: Mapping[str, str]) -> bool:
    base = provision.tools_dir(environ) / DB_DIR[name]
    if name == "trivy":
        return (base / "db" / "trivy.db").is_file()
    return base.is_dir() and any(p.is_file() for p in base.rglob("*"))


# ---------------------------------------------------------------- commands

def _lock() -> dict:
    try:
        return provision.load_lock()
    except provision.IntegrityError as exc:
        raise Stop(5, "tools.lock.json: %s" % exc)


def _need_run(root: Path, run_id: str) -> Path:
    try:
        folder = paths.run_dir(root, run_id)
    except ValueError:
        raise Stop(2, "invalid run id")
    if not folder.is_dir():
        raise Stop(2, "no such run: start one with state.py new-run")
    return folder


def _image_present(root: Path, tool: str, lock: dict, environ: Mapping[str, str]) -> bool:
    code, _out, _err = RUNNER(["docker", "image", "inspect", provision.image_ref(tool, lock)],
                              env=provision._env(environ), cwd=str(root), timeout=60.0)
    return code == 0


def _note(root: Path, run_id: str, detail: Mapping[str, object]) -> None:
    argv = guard_argv("--root", str(root), "ledger", "append", "--run", run_id, "--event", "note",
                      "--surface", "security", "--detail", json.dumps(dict(detail)))
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=GUARD_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Stop(5, "the guard did not write the ledger note: %s" % type(exc).__name__)
    if done.returncode != 0:
        raise Stop(5, "the guard refused the ledger note (exit %d): %s" % (done.returncode, done.stderr.strip()[-200:]))


def _missing(name: str, root: Path, lock: dict, environ: Mapping[str, str]) -> List[Tuple[str, str]]:
    """Everything a scanner still needs before it can run, as `(kind, tool)`: `install` of a lock entry (Opengrep needs
    its own binary and the `debian-slim` image it runs in) or `update-db` of a database. Empty when it can run."""
    needs: List[Tuple[str, str]] = []
    if name == "opengrep":
        try:
            provision.release_path("opengrep", lock, environ)
        except (provision.NotInstalled, provision.IntegrityError):
            needs.append(("install", "opengrep"))
    image = _image_tool(name)
    if not _image_present(root, image, lock, environ):
        needs.append(("install", image))
    if name in DB_DIR and not _database_ready(name, environ):
        needs.append(("update-db", name))
    return needs


def _command(kind: str, tool: str) -> str:
    return ("provision.py install --tool %s" if kind == "install" else "static_scan.py update-db --tool %s") % tool


def _unavailable(name: str, root: Path, lock: dict, environ: Mapping[str, str]) -> Optional[str]:
    """Why a scanner cannot run now, or None."""
    if name == "opengrep" and not _rule_files():
        return "no Opengrep rule is installed under assets/opengrep"
    needs = _missing(name, root, lock, environ)
    if not needs:
        return None
    return "%s needs: %s (the human must agree to each)" % (name, "; ".join(_command(k, t) for k, t in needs))


def _fresh_folder(dest: Path) -> None:
    if dest.is_symlink():
        raise Stop(5, "%s is a link: remove it" % dest.name)
    if dest.is_dir():
        shutil.rmtree(str(dest))


def _scan(name: str, root: Path, run_dir: Path, lock: dict, environ: Mapping[str, str]) -> dict:
    """Run one scanner into a private folder and copy the scrubbed result into the run's evidence."""
    timeout = TIMEOUTS.get(name, DEFAULT_TIMEOUT)
    dest = run_dir.joinpath(*EVIDENCE) / name
    with private_dir() as raw:
        argv = scanner_argv(name, root=root, out=raw, lock=lock, environ=environ, run=run_dir.name)
        started = time.monotonic()
        code, out, err = RUNNER(argv, env=provision._env(environ), cwd=str(root), timeout=timeout)
        if code == 124:                   # the runner timed out and killed the docker client: the container may still scan
            sandbox.remove_tool_containers(root, run_dir.name, RUNNER)
        seconds = round(time.monotonic() - started, 1)
        if name in STDOUT_REPORTS and out:
            (raw / STDOUT_REPORTS[name]).write_bytes(out.encode("utf-8", "replace")[:MAX_OUTPUT_BYTES])
        wanted = REPORT_FILES[name]
        reasons = []
        if wanted is not None and not (raw / wanted).is_file():
            reasons.append("no report file %s" % wanted)
        _fresh_folder(dest)
        failed = code not in (0, 1) or bool(reasons)
        # a scanner that crashed, timed out or left no report did not scan: it counts as not run and leaves nothing
        results, skipped = (0, 0) if failed else scrub_dir(name, raw, dest)
    done = {"scanner": name, "status": "failed" if failed else "ran", "exit": code, "results": results,
            "seconds": seconds, "_skipped": skipped}
    if failed:
        tail = secrets_scrub.scrub(err.strip()[-300:])
        done["error"] = "; ".join(reasons + ([tail] if tail else []))
    return done


def cmd_run(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    with secrets_scrub.active(root, environ):
        return _run_scanners(args, root, environ)


def _run_scanners(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = _need_run(root, args.run)
    names = args.tool or []
    for name in names:
        if name not in SCANNERS:
            raise Stop(2, "unknown scanner %r: one of %s" % (name, ", ".join(SCANNERS)))
    lock = _lock()
    summary: List[dict] = []
    for name in SCANNERS:
        if names and name not in names:
            continue
        fits, why = applies(name, root)
        if not fits:
            if names:
                _note(root, args.run, {"scanner": name, "skipped": "does not apply: %s" % why})
                summary.append({"tool": name, "status": "not-applicable", "why": why})
            continue
        missing = _unavailable(name, root, lock, environ)
        if missing is not None:
            _note(root, args.run, {"scanner": name, "skipped": missing})
            summary.append({"tool": name, "status": "skipped", "why": missing})
            continue
        done = _scan(name, root, run_dir, lock, environ)
        _note(root, args.run, {k: v for k, v in done.items() if not k.startswith("_")})
        row = {"tool": name, "status": done["status"], "exit": done["exit"], "results": done["results"],
               "seconds": done["seconds"]}
        if done["_skipped"]:
            row["unreadable"] = done["_skipped"]
        if done.get("error"):
            row["error"] = done["error"]
        summary.append(row)
    sys.stdout.write(json.dumps({"run": args.run, "scanners": summary}) + "\n")
    return 0


def cmd_plan(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    _need_run(root, args.run)
    lock = _lock()
    rows = []
    for name in SCANNERS:
        fits, why = applies(name, root)
        row: Dict[str, object] = {"tool": name, "applies": fits, "why": why}
        if fits:
            # what is still missing, in the order to do it: an image before the database download that uses it
            row["missing"] = [_command(k, t) for k, t in _missing(name, root, lock, environ)]
        rows.append(row)
    sys.stdout.write(json.dumps({"run": args.run, "scanners": rows}) + "\n")
    return 0


def cmd_update_db(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    if not args.yes:
        raise Stop(3, "update-db downloads the %s vulnerability databases from the internet: ask the human, then pass "
                      "--yes" % args.tool)
    lock = _lock()
    if not _image_present(root, args.tool, lock, environ):
        raise Stop(4, "the %s image is missing: run provision.py install --tool %s (the human must agree)"
                   % (args.tool, args.tool))
    base = provision.tools_dir(environ) / DB_DIR[args.tool]
    os.makedirs(str(base), mode=0o755, exist_ok=True)
    env = _container_env(args.tool)
    unpack = base / "tmp"
    if args.tool == "trivy":
        # Trivy unpacks a downloaded archive next to its download, and the Java database is larger than the container's
        # 512 MB memory folder: its temporary files go to a folder of the cache mount instead (live run, plan 3 task 3)
        env["TMPDIR"] = "/cache/tmp"
        os.makedirs(str(unpack), mode=0o755, exist_ok=True)
        common = ["image", "--cache-dir", "/cache", "--no-progress", "--disable-telemetry", "--skip-version-check"]
        commands = [(common[:1] + ["--download-db-only"] + common[1:], [Mount(base, "/cache", "rw")]),
                    (common[:1] + ["--download-java-db-only"] + common[1:], [Mount(base, "/cache", "rw")])]
    else:
        commands = [(["scan", "source", "--offline-vulnerabilities", "--download-offline-databases", "-r", "/src"],
                     [Mount(root, "/src", "ro"), Mount(base, "/db", "rw")])]
    try:
        for command, mounts in commands:
            # no run owns a database update: its label value is `unscoped`, so `docker ps --filter label=<run label>` still finds it
            argv = _run_docker(args.tool, command, lock=lock, mounts=mounts, env=env, network="bridge",
                               run=provision.UNSCOPED_RUN)
            code, _out, err = RUNNER(argv, env=provision._env(environ), cwd=str(root), timeout=UPDATE_TIMEOUT)
            # OSV-Scanner exits 1 when the project has a known vulnerability: the download itself worked
            if code in (124, 125, 126, 127) or code not in (0, 1 if args.tool == "osv-scanner" else 0):
                _warn("%s database download failed (exit %d): %s" % (args.tool, code, mask_text(err.strip()[-300:])))
                return code if code in (124, 125, 126, 127) else 4
    finally:
        shutil.rmtree(str(unpack), ignore_errors=True)
    sys.stdout.write(json.dumps({"tool": args.tool, "database": str(base)}) + "\n")
    return 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="static_scan.py", description="Static security scanners in containers.",
                                     allow_abbrev=False)
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("plan", help="which scanners apply, and what each still needs installed", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_plan)
    p = sub.add_parser("update-db", help="download the Trivy or OSV-Scanner vulnerability database (needs --yes)",
                       allow_abbrev=False)
    p.add_argument("--tool", required=True, choices=sorted(DB_DIR))
    p.add_argument("--yes", action="store_true", help="the human agreed to the download")
    p.set_defaults(func=cmd_update_db)
    p = sub.add_parser("run", help="run the scanners that apply and keep their scrubbed results as evidence",
                       allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--tool", action="append", metavar="NAME", help="only this scanner; repeat for several")
    p.set_defaults(func=cmd_run)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    try:
        if not root.is_dir():
            raise Stop(2, "--root is not a directory")
        paths.check_state_dir(root)
        return int(args.func(args, root, os.environ))
    except Stop as exc:
        _warn(exc.message)
        return exc.code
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
