"""What this machine can test: tools, KVM, disk, memory, remote hosts, and the surfaces that follow from them.

Prints `deep-qa/doctor@1` as JSON or text. Environment variables are only ever tested for presence: no value,
no raw command output and no host name taken from the environment reaches the output or `doctor.json`, because
every detail is a parsed version or a fixed phrase. Without `--save` nothing is written under `--root`;
`--save` stores `.deep-qa/cache/doctor.json`. `--probe` also opens an ssh connection to `DEEP_QA_MAC_SSH` and
`DEEP_QA_KVM_SSH` and reports only ssh's exit status. Exit codes: 0 ok, 2 bad argument, 5 state could not be written.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import guard_argv, paths, read_json, write_json_atomic  # noqa: E402
import provision  # noqa: E402
from sandbox import MIN_COMPOSE  # noqa: E402
from state import init_state  # noqa: E402

SCHEMA = "deep-qa/doctor@1"
DEFAULT_SKILLS_DIR = Path(__file__).resolve().parents[2]
KVM_DEVICE = "/dev/kvm"
MEMINFO = "/proc/meminfo"
DISK_OK_GB, DISK_WARN_GB = 30.0, 10.0
MEM_OK_GB, MEM_WARN_GB = 8.0, 4.0
MAX_LEASE_IDS = 10
LEASES_HINT = "check the provider console for running machines"
ENV_MAC, ENV_KVM, ENV_DOCKER = "DEEP_QA_MAC_SSH", "DEEP_QA_KVM_SSH", "DOCKER_HOST"
ENV_SCW = ("SCW_ACCESS_KEY", "SCW_SECRET_KEY")
SKILL_OF = {"web": "web-qa", "android": "mobile-qa", "ios": "mobile-qa", "api": "api-qa", "mcp": "mcp-qa",
            "cli": "cli-qa", "telegram": "telegram-qa", "security": "security-qa"}
MAX_MISSING_TOOLS = 10
CHECK_IDS = ("python", "tools_python", "node", "java", "docker", "compose", "uv", "tools", "kvm", "disk", "memory",
             "mac_ssh", "kvm_ssh", "scaleway", "git", "state", "guard", "leases")
RANK = {"ok": 2, "warn": 1}

Runner = Callable[[List[str]], Tuple[int, str]]
Check = Dict[str, str]


# ---------------------------------------------------------------- host and commands

@dataclass(frozen=True)
class Host:
    system: str
    kvm: str                      # "rw" | "no-access" | "absent" | "n/a"
    disk_free_gb: float
    mem_available_gb: Optional[float]

    @classmethod
    def detect(cls, root: Path) -> "Host":
        system = platform.system()
        if system != "Linux":
            kvm = "n/a"
        elif not os.path.exists(KVM_DEVICE):
            kvm = "absent"
        else:
            kvm = "rw" if os.access(KVM_DEVICE, os.R_OK | os.W_OK) else "no-access"
        try:
            disk = shutil.disk_usage(str(root)).free / 1024 ** 3
        except OSError:
            disk = 0.0
        return cls(system, kvm, disk, _mem_available_gb() if system == "Linux" else None)


def _mem_available_gb() -> Optional[float]:
    try:
        with open(MEMINFO, encoding="ascii", errors="replace") as f:
            for line in f:
                found = re.fullmatch(r"MemAvailable:\s+(\d+) kB\s*", line)
                if found:
                    return int(found.group(1)) / 1024 ** 2
    except OSError:
        pass
    return None


def run_cmd(argv: List[str], timeout: float = 10.0) -> Tuple[int, str]:
    """Run `argv` with stdin closed; (exit code, stdout and stderr joined). Never raises: 127 not found, 124 timeout, 126 other."""
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=timeout)
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, ""
    except OSError:
        return 126, ""
    return done.returncode, done.stdout.decode("utf-8", "replace")


# ---------------------------------------------------------------- the checks

def _check(status: str, detail: str) -> Check:
    return {"status": status, "detail": detail}


def _value(environ: Mapping[str, str], name: str) -> str:
    return (environ.get(name) or "").strip()


def _version(text: str, pattern: str) -> Optional[Tuple[int, int]]:
    found = re.search(pattern, text)
    return (int(found.group(1)), int(found.group(2) or 0)) if found else None


def _python_check() -> Check:
    v = sys.version_info
    return _check("ok" if v >= (3, 9) else "fail", "Python %d.%d%s" % (v[0], v[1], "" if v >= (3, 9) else " (3.9+ needed)"))


def _tools_python_check(which: Callable[[str], Optional[str]], runner: Runner) -> Check:
    if which("python3") is None:
        return _check("missing", "python3 not found")
    code, out = runner(["python3", "--version"])
    ver = _version(out, r"Python (\d+)\.(\d+)")
    if code != 0 or ver is None:
        return _check("warn", "python3 version not recognized")
    detail = "python3 %d.%d" % ver
    return _check("ok", detail) if ver >= (3, 11) else _check("warn", detail + ", scanners want 3.11+")


def _node_check(which: Callable[[str], Optional[str]], runner: Runner) -> Check:
    if which("node") is None:
        return _check("missing", "node not found")
    code, out = runner(["node", "--version"])
    ver = _version(out, r"v?(\d+)\.(\d+)")
    if code != 0 or ver is None:
        return _check("warn", "node version not recognized")
    if ver >= (22, 12):
        return _check("ok", "node %d.%d, 24 recommended" % ver if ver[0] < 24 else "node %d" % ver[0])
    if ver[0] >= 20:
        return _check("warn", "node %d.%d, 22.12+ needed, 24 recommended" % ver)
    return _check("missing", "node %d is too old, 20+ needed" % ver[0])


def _java_check(which: Callable[[str], Optional[str]], runner: Runner) -> Check:
    if which("java") is None:
        return _check("missing", "java not found")
    code, out = runner(["java", "-version"])
    ver = _version(out, r'version "(\d+)(?:\.(\d+))?')
    if code != 0 or ver is None:
        return _check("warn", "java version not recognized")
    major = ver[1] if ver[0] == 1 else ver[0]          # "1.8.0" means Java 8
    return _check("ok", "java %d" % major) if major >= 17 else _check("warn", "java %d, Maestro needs Java 17+" % major)


def _docker_check(which: Callable[[str], Optional[str]], runner: Runner, environ: Mapping[str, str]) -> Check:
    if which("docker") is None:
        return _check("missing", "docker not found")
    remote = " (remote engine)" if _value(environ, ENV_DOCKER) else ""
    code, out = runner(["docker", "version", "--format", "{{.Server.Version}}"])
    if code != 0:
        return _check("warn", "engine unreachable" + remote)
    version = out.strip()
    if re.fullmatch(r"\d+(\.\d+){0,3}", version):
        return _check("ok", "engine %s%s" % (version, remote))
    return _check("ok", "engine answers" + remote)


def _compose_check(which: Callable[[str], Optional[str]], runner: Runner) -> Check:
    if which("docker") is None:
        return _check("missing", "docker not found")
    need = ".".join(str(part) for part in MIN_COMPOSE)
    code, out = runner(["docker", "compose", "version", "--short"])
    found = re.search(r"v?(\d+)\.(\d+)\.(\d+)", out)
    if code != 0 or found is None:
        return _check("warn", "docker compose not available, %s+ needed for the sandbox" % need)
    version = tuple(int(part) for part in found.groups())
    detail = "compose %s" % ".".join(str(part) for part in version)
    return _check("ok", detail) if version >= MIN_COMPOSE else _check("warn", "%s, %s+ needed for the sandbox" % (detail, need))


def _uv_check(which: Callable[[str], Optional[str]]) -> Check:
    if which("uv") is not None:
        return _check("ok", "uv found")
    return _check("warn", "uv not found, the Python scanners and Schemathesis need it")


def _tools_check(environ: Mapping[str, str], runner: Runner) -> Check:
    """The pinned tools `provision.py install` provides; the doctor installs nothing."""
    def provision_runner(argv: List[str], timeout: float = 10.0) -> Tuple[int, str, str]:
        code, out = runner(argv)                        # run_cmd's own fixed timeout applies
        return code, out, ""
    try:
        rows = provision.status(provision.load_lock(), environ, provision_runner)
    except (provision.IntegrityError, ValueError, OSError, KeyError):
        return _check("warn", "the tools lock could not be read")
    where = "DEEP_QA_TOOLS_DIR %s" % ("set" if _value(environ, "DEEP_QA_TOOLS_DIR") else "unset")   # never the value
    missing = [row["name"] for row in rows if not row.get("installed")]
    if not missing:
        return _check("ok", "all %d provisioned tools installed (%s)" % (len(rows), where))
    shown = ", ".join(missing[:MAX_MISSING_TOOLS])
    more = " and %d more" % (len(missing) - MAX_MISSING_TOOLS) if len(missing) > MAX_MISSING_TOOLS else ""
    return _check("warn", "%d of %d provisioned tools not installed: %s%s (provision.py install; %s)"
                  % (len(missing), len(rows), shown, more, where))


def _kvm_check(host: Host) -> Check:
    if host.system != "Linux" or host.kvm == "n/a":
        return _check("n/a", "KVM is Linux only")
    if host.kvm == "rw":
        return _check("ok", "KVM readable and writable")
    if host.kvm == "no-access":
        return _check("warn", "KVM present but not accessible to this user")
    return _check("missing", "KVM not present")


def _disk_check(host: Host) -> Check:
    gb = host.disk_free_gb
    detail = "%.0f GB free" % gb
    if gb >= DISK_OK_GB:
        return _check("ok", detail)
    return _check("warn" if gb >= DISK_WARN_GB else "fail", detail)


def _memory_check(host: Host) -> Check:
    gb = host.mem_available_gb
    if host.system != "Linux" or gb is None:
        return _check("n/a", "memory is read on Linux only")
    detail = "%.1f GB available" % gb
    if gb >= MEM_OK_GB:
        return _check("ok", detail)
    return _check("warn" if gb >= MEM_WARN_GB else "fail", detail)


def _ssh_check(name: str, environ: Mapping[str, str], runner: Runner, probe: bool) -> Check:
    value = _value(environ, name)
    if not value:
        return _check("missing", "%s not set" % name)
    if not probe:
        return _check("ok", "set, not probed (use --probe)")
    code, _ = runner(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "--", value, "true"])
    return _check("ok", "set, ssh answered") if code == 0 else _check("fail", "set, ssh exit %d" % code)


def _scaleway_check(environ: Mapping[str, str]) -> Check:
    absent = [name for name in ENV_SCW if not _value(environ, name)]
    if not absent:
        return _check("ok", "both keys set")
    if len(absent) == len(ENV_SCW):
        return _check("missing", "keys not set")
    return _check("warn", "%s not set" % absent[0])


def _state_check(root: Path) -> Check:
    try:
        paths.check_state_dir(root)
    except paths.StateDirError as exc:
        return _check("fail", str(exc))
    state = paths.state_dir(root)
    if state.is_dir():
        ok = os.access(str(state), os.W_OK | os.X_OK)
        return _check("ok" if ok else "fail", "state folder writable" if ok else "state folder not writable")
    ok = os.access(str(root), os.W_OK | os.X_OK)
    return _check("ok" if ok else "fail", "state folder creatable" if ok else "project folder not writable")


def _guard_check(root: Path, runner: Runner) -> Tuple[Check, Optional[dict]]:
    code, out = runner(guard_argv("--root", str(root), "doctor"))
    try:
        parsed = json.loads(out)
    except ValueError:
        parsed = None
    data = parsed if isinstance(parsed, dict) else None
    check = _check("ok", "guard doctor ok") if code == 0 else _check("fail", "guard doctor exit %d" % code)
    return check, data


def _leases_check(root: Path) -> Check:
    try:
        paths.check_state_dir(root)
    except paths.StateDirError:
        return _check("warn", "the state folder is redirected, leases are not read")
    try:
        entries = read_json(paths.state_dir(root) / "leases.json", None)
    except (ValueError, OSError):
        return _check("warn", "leases.json unreadable, " + LEASES_HINT)
    if entries is None:
        return _check("ok", "no leases recorded")
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        return _check("warn", "leases.json malformed, " + LEASES_HINT)
    live = [e for e in entries if not e.get("deleted_at")]
    if not live:
        return _check("ok", "no live leases")
    names = []
    for entry in live[:MAX_LEASE_IDS]:
        ident = entry.get("id")
        names.append(ident if isinstance(ident, str) and paths.ID_RE.fullmatch(ident) else "(unnamed)")
    more = " and %d more" % (len(live) - MAX_LEASE_IDS) if len(live) > MAX_LEASE_IDS else ""
    return _check("warn", "%d live lease(s) not deleted: %s%s" % (len(live), ", ".join(names), more))


def run_checks(root: Path, environ: Mapping[str, str], *, which: Callable[[str], Optional[str]] = shutil.which,
               runner: Runner = run_cmd, host: Optional[Host] = None, skills_dir: Path = DEFAULT_SKILLS_DIR,
               probe: bool = False) -> dict:
    """The doctor report: every check, the capabilities they allow and the guard's own doctor output."""
    root = Path(root)
    host = host if host is not None else Host.detect(root)
    guard_check, guard_data = _guard_check(root, runner)
    checks: Dict[str, Check] = {
        "python": _python_check(),
        "tools_python": _tools_python_check(which, runner),
        "node": _node_check(which, runner),
        "java": _java_check(which, runner),
        "docker": _docker_check(which, runner, environ),
        "compose": _compose_check(which, runner),
        "uv": _uv_check(which),
        "tools": _tools_check(environ, runner),
        "kvm": _kvm_check(host),
        "disk": _disk_check(host),
        "memory": _memory_check(host),
        "mac_ssh": _ssh_check(ENV_MAC, environ, runner, probe),
        "kvm_ssh": _ssh_check(ENV_KVM, environ, runner, probe),
        "scaleway": _scaleway_check(environ),
        "git": _check("ok", "git found") if which("git") else _check("missing", "git not found"),
        "state": _state_check(root),
        "guard": guard_check,
        "leases": _leases_check(root),
    }
    return {"schema": SCHEMA, "checks": checks, "capabilities": capabilities(checks, environ, Path(skills_dir)),
            "guard": guard_data}


# ---------------------------------------------------------------- the capability rules

def _cap(status: str, reason: str, backends: Optional[List[str]] = None) -> dict:
    return {"status": status, "backends": backends or [], "reason": reason}


def _best_of(checks: dict, names: Sequence[str]) -> dict:
    """ok when one named check is ok, limited when the best is warn, else unavailable; the deciding check is named."""
    best = max(names, key=lambda n: RANK.get(checks[n]["status"], 0))      # max keeps the first of equals
    rank = RANK.get(checks[best]["status"], 0)
    status = {2: "ok", 1: "limited", 0: "unavailable"}[rank]
    return _cap(status, "%s: %s" % (best, checks[best]["detail"]))


def _android(checks: dict, configured: Callable[[str], bool]) -> dict:
    backends = []
    lacking = [label for name, label in (("kvm", "KVM"), ("java", "Java 17+"), ("disk", "30 GB free disk"))
               if checks[name]["status"] != "ok"]
    if not lacking:
        backends.append("local-kvm")
    if configured("kvm_ssh"):
        backends.append("remote-kvm")
    if configured("scaleway"):
        backends.append("remote-kvm (lease)")
    if backends:
        return _cap("ok", "emulator backend available", backends)
    reason = "no emulator backend: local needs %s; or set %s or the Scaleway keys" % (", ".join(lacking), ENV_KVM)
    return _cap("unavailable", reason)


def _ios(configured: Callable[[str], bool]) -> dict:
    backends = ["static"]
    if configured("mac_ssh"):
        backends.append("mac-ssh")
    if configured("scaleway"):
        backends.append("mac-ssh (lease)")
    if len(backends) > 1:
        return _cap("ok", "Mac backend available", backends)
    return _cap("limited", "iOS: static analysis only", backends)


def _web(checks: dict) -> dict:
    """Exploring a running target needs Node; the Compose sandbox that the Run section starts needs Docker and Compose too."""
    cap = _best_of(checks, ["node"])
    if checks["docker"]["status"] != "ok" or checks["compose"]["status"] != "ok":
        cap["reason"] += "; the Compose sandbox needs docker and compose, exploring a running target does not"
    return cap


def _api(checks: dict) -> dict:
    """Every API engine (Schemathesis, CATS, Hurl) runs in a container, so Docker is needed; the sandbox needs Compose."""
    if checks["docker"]["status"] != "ok":
        return _cap("unavailable", "docker: an engine is needed, Schemathesis, CATS and Hurl run in containers")
    cap = _best_of(checks, ["node", "tools_python"])
    if checks["compose"]["status"] != "ok" and cap["status"] != "unavailable":
        return _cap("limited", "compose: the Compose sandbox needs Docker Compose %s+; Hurl against a listed running target still works"
                    % ".".join(str(part) for part in MIN_COMPOSE))
    return cap


def capabilities(checks: dict, environ: Mapping[str, str], skills_dir: Path) -> dict:
    """The surfaces this machine can test, derived from `checks`; `environ` says which remote hosts are configured."""
    env_of = {"mac_ssh": ENV_MAC, "kvm_ssh": ENV_KVM}

    def configured(name: str) -> bool:
        if name == "scaleway":
            present = all(_value(environ, key) for key in ENV_SCW)
        else:
            present = bool(_value(environ, env_of[name]))
        return present and checks[name]["status"] != "fail"

    docker_ok = checks["docker"]["status"] == "ok"
    caps = {
        "web": _web(checks),
        "android": _android(checks, configured),
        "ios": _ios(configured),
        "api": _api(checks),
        "mcp": _best_of(checks, ["node", "tools_python"]),
        "cli": _cap("ok", "docker available") if docker_ok
        else _cap("limited", "no Docker"),
        "telegram": _cap("limited", "offline level only until plan 5") if checks["tools_python"]["status"] == "ok"
        else _cap("unavailable", "tools_python: python3 3.11+ needed"),
        "security": _cap("ok", "docker available") if docker_ok
        else _cap("unavailable", "docker: engine needed for the scanners"),
    }
    for surface, cap in caps.items():
        cap["skill_installed"] = (Path(skills_dir) / SKILL_OF[surface] / "SKILL.md").is_file()
    return caps


# ---------------------------------------------------------------- output

def render_text(result: dict) -> str:
    lines = ["Checks"]
    for check_id, c in result["checks"].items():
        lines.append("  %-13s %-8s %s" % (check_id, c["status"], c["detail"]))
    lines.append("")
    lines.append("Capabilities")
    for surface, c in result["capabilities"].items():
        backends = ", ".join(c["backends"]) or "-"
        skill = "skill installed" if c["skill_installed"] else "skill not installed"
        lines.append("  %-9s %-12s [%s] %s (%s)" % (surface, c["status"], backends, c["reason"], skill))
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="doctor.py", description="report what this machine can test")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    parser.add_argument("--format", choices=("json", "text"), default="json", help="output format (default json)")
    parser.add_argument("--probe", action="store_true", help="also open ssh to DEEP_QA_MAC_SSH and DEEP_QA_KVM_SSH")
    parser.add_argument("--save", action="store_true", help="write .deep-qa/cache/doctor.json")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root) if args.root else Path.cwd()
    if not root.is_dir():
        sys.stderr.write("doctor: --root is not a directory\n")
        return 2
    result = run_checks(root, os.environ, probe=args.probe)
    if args.save:
        try:
            init_state(root)
            write_json_atomic(paths.cache_dir(root) / "doctor.json", result)
        except paths.StateDirError as exc:
            sys.stderr.write("doctor: %s\n" % exc)
            return 5
        except OSError as exc:
            sys.stderr.write("doctor: cannot write state: %s\n" % type(exc).__name__)
            return 5
    sys.stdout.write(render_text(result) if args.format == "text" else json.dumps(result, indent=2) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
