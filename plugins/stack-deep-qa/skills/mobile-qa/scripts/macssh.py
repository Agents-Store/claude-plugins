"""The iOS simulator of a run on a Mac reached over ssh (`--backend mac-ssh`): the Mac, the remote command forms, the simulator's own command line, the choice of the simulator, the one
reverse tunnel, and what is fetched back from the Mac.

The Mac is a `kvm.Host` like the host of `remote-kvm` (one ssh model: `DEEP_QA_MAC_SSH` is read like `DEEP_QA_KVM_SSH`, a lease record gives an alias in a run-private ssh
configuration, the same pinned options, the same refusal of a user configuration that forwards ports). Every process goes through the seams of `kvm.py` (`kvm.RUNNER`, `kvm.SPAWN`,
`kvm.KILL`, `kvm.CLOCK`, `kvm.SLEEP`, `kvm.PROC_ROOT`), so a test starts nothing.

Rules this module keeps:

- **The remote login shell is zsh** (macOS), where an unquoted `$VAR` is not split into words. So nothing here relies on word splitting. A command is one `argv` whose words are each `shlex.quote`d
  and joined into one line, and the line travels as the single quoted argument of `/bin/sh -c` (`sh_command`: zsh sees three words and no metacharacter of its own); a script of several lines is
  sent as `/bin/bash -s` with the text on standard input (`BASH_STDIN`). A unit test pins both forms.
- **A simulator is named by its UDID only.** `simctl_argv` refuses `booted`, `all` and a name: another simulator on the Mac is not this run's. Every call but `list` names the UDID.
- **An existing simulator is used, never created.** `choose_simulator` takes an available iPhone of the newest iOS runtime that is shut down; no runtime or no iPhone is a refusal that names the
  step that fixes it (`xcodebuild -downloadPlatform iOS`, which belongs to the prepare step of a Mac lease). `simctl create` is UNVERIFIED and never used.
- **The simulator shares the Mac's network**, so `localhost` on it is the Mac. The only thing that reaches back to this machine is one `ssh -N` with an `-R 127.0.0.1:P:127.0.0.1:P` for each
  published sandbox port P (`Host.tunnel(ports, adb=False)`), and each of them must listen on the Mac's loopback address only (`check_listeners`).
- Paths on the Mac are relative to the login's home (the folder an ssh command starts in), so the login's name is never on a command line, in the ledger or in a file here.
- The Mac is used and never shown: no message, file or ledger entry holds its address or login, and the text an ssh command printed is never repeated.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import re
import shlex
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from cmdkit import Stop  # noqa: E402
import cmdline  # noqa: E402
import common  # noqa: E402
from common import paths  # noqa: E402
import devstate  # noqa: E402
import kvm  # noqa: E402
import lease  # noqa: E402
import provision  # noqa: E402
import tools as guard_tools  # noqa: E402

ENV_VAR = "DEEP_QA_MAC_SSH"
SURFACE = "ios"
REMOTE_PLATFORM = "darwin-arm64"                    # the tools of a Mac are the pinned darwin-arm64 builds, whatever this machine is
LOOPBACK = kvm.LOOPBACK
SH = "/bin/sh"
BASH_STDIN = "/bin/bash -s"                         # the form of a script of several lines: the text goes on standard input
SIMCTL = ("xcrun", "simctl")
RUNTIME_PREFIX = "com.apple.CoreSimulator.SimRuntime.iOS-"
SSH_TIMEOUT_S = 120.0
BOOT_TIMEOUT_S = 600.0                              # `bootstatus -b` took 20 s on a Mac of 2026-12-12; a cold one may take minutes
LIST_TIMEOUT_S = 60.0
LISTEN_WAIT_S = 15.0
LISTEN_POLL_S = 1.0
TUNNEL_WAIT_S = 30.0
FOLDER = "deepqa-ios-%s"                            # the run's folder on the Mac: the built `.app` and the screenshots, removed by `down`
MAESTRO_FOLDER = "deepqa-maestro-%s-%d"             # one Maestro run's work folder on the Mac
FETCH_LIMIT = 256 * 1024 ** 2
FETCH_MEMBERS = 5000
DOWNLOAD_PLATFORM = "xcodebuild -downloadPlatform iOS (a step of the Mac's preparation, never run by this plugin's device wrapper)"
_UDID_RE = devstate.UDID_RE
_RUN_RE = paths.RUN_ID_RE
_SUBCOMMANDS_WITHOUT_UDID = frozenset(("list",))
_SUBCOMMANDS = frozenset(("list", "boot", "bootstatus", "shutdown", "install", "uninstall", "launch", "terminate", "openurl", "io", "keychain", "get_app_container"))
_NAME_RE = re.compile(r"iPhone (\d{1,3})(.*)")
_NETSTAT_RE = re.compile(r"^tcp[46]?\s+\d+\s+\d+\s+(\S+)\s+\S+\s+LISTEN\s*$")


# ---------------------------------------------------------------- the remote command forms (zsh is the login shell)

def sh_line(argv: Sequence[str]) -> str:
    """`argv` as one line of `/bin/sh`: every word `shlex.quote`d, so that no word is ever split, expanded or read as a metacharacter."""
    words = [str(word) for word in argv]
    if not words or any("\x00" in word or "\n" in word for word in words):
        raise ValueError("a remote command is words without a line break or a NUL")
    return " ".join(shlex.quote(word) for word in words)


def sh_command(argv: Sequence[str]) -> str:
    """The remote command of `argv` for an ssh call to a Mac: `/bin/sh -c '<the quoted line>'`. The login shell (zsh) sees three words and one single-quoted string, and `/bin/sh` reads the line
    with word splitting the way POSIX has it. The quoting is always on, so the form never depends on what the line holds."""
    return sh_command_line(sh_line(argv))


def sh_command_line(line: str) -> str:
    """`/bin/sh -c '<line>'` for a line the caller built (words quoted by `sh_line`, joined by its own `&&`): the same three words and one quoted string for the login shell."""
    if not isinstance(line, str) or not line or "\x00" in line or "\n" in line:
        raise ValueError("a remote command line is one line without a NUL")
    return "%s -c '%s'" % (SH, line.replace("'", "'\"'\"'"))


def script_command() -> str:
    """The remote command of a script that goes on standard input: `/bin/bash -s`."""
    return BASH_STDIN


# ---------------------------------------------------------------- the simulator's command line

def simctl_argv(*args: str) -> List[str]:
    """`xcrun simctl ARGS`: a known subcommand, and for every one but `list` the UDID of a simulator right after it (`booted`, `all`, a name and a missing id are ValueError)."""
    words = [str(word) for word in args]
    if not words or words[0] not in _SUBCOMMANDS:
        raise ValueError("an unknown simctl subcommand")
    if words[0] not in _SUBCOMMANDS_WITHOUT_UDID and (len(words) < 2 or _UDID_RE.fullmatch(words[1]) is None):
        raise ValueError("every simctl call names the simulator by its UDID: booted, all and a name are other simulators")
    return list(SIMCTL) + words


def list_argv() -> List[str]:
    return simctl_argv("list", "devices", "available", "-j")


def guarded_class(argv: Sequence[str]) -> str:
    """The class the guard gives a command that is run on the Mac (`mutate` for what it does not know)."""
    found = guard_tools.required_class(list(argv))
    return found if found is not None else "mutate"


# ---------------------------------------------------------------- choosing the simulator

@dataclass(frozen=True)
class Simulator:
    udid: str
    name: str
    runtime: str                  # the runtime identifier, `com.apple.CoreSimulator.SimRuntime.iOS-26-2`
    state: str

    @property
    def version(self) -> Tuple[int, ...]:
        return runtime_version(self.runtime) or ()

    @property
    def major(self) -> int:
        return self.version[0]


def runtime_version(identifier: str) -> Optional[Tuple[int, ...]]:
    """`(26, 2)` for `com.apple.CoreSimulator.SimRuntime.iOS-26-2`; None for another system (watchOS, tvOS, visionOS) or a name that is no runtime."""
    if not isinstance(identifier, str) or not identifier.startswith(RUNTIME_PREFIX):
        return None
    found = re.fullmatch(r"(\d{1,3})(?:-(\d{1,3}))*", identifier[len(RUNTIME_PREFIX):])
    if found is None:
        return None
    return tuple(int(part) for part in identifier[len(RUNTIME_PREFIX):].split("-"))


def parse_devices(text: str) -> List[Simulator]:
    """The simulators of `xcrun simctl list devices available -j`: a mapping keyed by runtime identifier whose values are lists of devices with a `name` and a `udid` (the real output
    wraps the mapping in an object under `devices`; both are read). A simulator of a system other than iOS is left out. Stop 4 for text that is no such list."""
    try:
        data = json.loads(text)
    except ValueError:
        raise Stop(4, "the list of simulators on the Mac is not JSON (xcrun simctl list devices available -j)") from None
    mapping = data.get("devices") if isinstance(data, dict) and isinstance(data.get("devices"), dict) else data
    if not isinstance(mapping, dict):
        raise Stop(4, "the list of simulators on the Mac has an unexpected shape")
    found: List[Simulator] = []
    for runtime, devices in mapping.items():
        if runtime_version(runtime) is None or not isinstance(devices, list):
            continue
        for device in devices:
            if not isinstance(device, dict) or device.get("isAvailable") is False:
                continue
            udid, name = device.get("udid"), device.get("name")
            if isinstance(udid, str) and _UDID_RE.fullmatch(udid) and isinstance(name, str) and 0 < len(name) <= 80:
                found.append(Simulator(udid, name, runtime, str(device.get("state") or "")))
    return found


def _model_rank(name: str) -> Tuple[int, int]:
    """Which iPhone of a runtime to take: the plain model of the highest number first (`iPhone 17`), then another variant (`iPhone 17 Pro`, `iPhone 16e`), the `SE` last."""
    found = _NAME_RE.fullmatch(name)
    if found is None:
        return (0, 0)
    return (1 if found.group(2).strip() else 2, int(found.group(1)))


def choose_simulator(simulators: Sequence[Simulator]) -> Simulator:
    """An existing, shut down iPhone of the newest iOS runtime that has one. Stop 4 with the step that fixes it when the Mac has no iOS runtime, or no iPhone that is free: nothing is created."""
    runtimes = {sim.runtime for sim in simulators}
    if not runtimes:
        raise Stop(4, "the Mac has no iOS simulator runtime: install one first (%s)" % DOWNLOAD_PLATFORM)
    iphones = [sim for sim in simulators if sim.name.startswith("iPhone")]
    if not iphones:
        raise Stop(4, "the Mac has an iOS runtime but no iPhone simulator for it: nothing is created here (%s, or create one yourself)" % DOWNLOAD_PLATFORM)
    free = [sim for sim in iphones if sim.state in ("Shutdown", "")]
    if not free:
        raise Stop(4, "every iPhone simulator of the Mac is already booted by someone else: shut one down, this plugin boots only a simulator that was off")
    newest = max(sim.version for sim in free)
    candidates = [sim for sim in free if sim.version == newest]
    return sorted(candidates, key=lambda sim: (tuple(-n for n in _model_rank(sim.name)), sim.name, sim.udid))[0]


_SDK_RE = re.compile(r"-sdk iphonesimulator(\d+(?:\.\d+)*)\s*$", re.M)


def simulator_sdk(text: str) -> Optional[str]:
    """The version of the iOS Simulator SDK in the output of `xcodebuild -showsdks` (`-sdk iphonesimulator26.1`), or None when there is none (no Xcode, or one without the iOS platform)."""
    found = _SDK_RE.findall(text or "")
    return max(found, key=lambda v: tuple(int(part) for part in v.split("."))) if found else None


# ---------------------------------------------------------------- the Mac

def host_from_env(root: Path, run_id: str, environ: Mapping[str, str]) -> kvm.Host:
    """The Mac in `DEEP_QA_MAC_SSH`, read like `DEEP_QA_KVM_SSH`. A bare IP address is refused: the guard reads an address on a command line as a target of its own."""
    host = kvm.host_from_env(root, run_id, environ, ENV_VAR)
    if cmdline.is_ip_literal(host.target):
        raise Stop(4, "the Mac is named by a bare IP address: the guard reads an address on a command line as a target of its own and refuses it; name the Mac as login@address or by a name "
                      "of your ssh configuration (%s)" % ENV_VAR)
    return host


def host_from_lease(root: Path, run_id: str, lease_id: str, environ: Mapping[str, str]) -> kvm.Host:
    """The Mac of a lease record (its alias goes into a run-private ssh configuration, so no address is on a guarded command line). A record of another kind is refused."""
    rec = lease.get_record(root, lease_id, need_server=True)
    if rec.get("run_id") != run_id:
        raise Stop(4, "that lease belongs to another run")
    if rec.get("deleted_at"):
        raise Stop(4, "that lease is already deleted")
    if rec.get("kind") == lease.KIND_NS:
        if not rec.get("prepared_at"):
            raise Stop(4, "that lease is not prepared: run lease.py prepare first (it switches the Mac's sshd on and installs the pinned tools)")
        facts = lease.ns_facts(rec, environ, root)                  # validated: the instance id, the cluster and every path of the ProxyCommand
        return kvm.Host("lease", lease_id, [], kvm.LOOPBACK, {"user": facts["user"], "key": facts["key"], "known_hosts": facts["known_hosts"]}, gateway=facts)
    if rec.get("kind") != lease.KIND_APPLE:
        raise Stop(4, "a simulator runs on a Mac lease (apple-silicon or namespace-macos)")
    if not rec.get("ip") or not rec.get("ssh_user"):
        raise Stop(4, "that lease has no address yet: its machine is not ready")
    facts = lease.ssh_facts(rec, environ, root)
    options = lease.ssh_options(facts, keepalive=15, clear_forwards=False)
    return kvm.Host("lease", lease_id, options, facts["address"], {"user": facts["user"], "key": facts["key"], "known_hosts": facts["known_hosts"]})


def host_of(root: Path, run_id: str, dev_or_lease: Any, environ: Mapping[str, str]) -> kvm.Host:
    """The Mac of a device record, of a lease id, or of `DEEP_QA_MAC_SSH` (None)."""
    if isinstance(dev_or_lease, devstate.Device):
        return host_from_lease(root, run_id, str(dev_or_lease.lease), environ) if dev_or_lease.ssh == "lease" else host_from_env(root, run_id, environ)
    return host_from_lease(root, run_id, dev_or_lease, environ) if dev_or_lease is not None else host_from_env(root, run_id, environ)


CONFIG_FILE = "ssh_config"


def write_alias_config(host: kvm.Host, folder: Path) -> Optional[str]:
    """For a lease's Mac: the run-private ssh configuration (mode 0600) in `folder`, so that a guarded command line names an alias and never the address. None for a Mac the user named."""
    if host.alias is None:
        return None
    path = Path(folder) / CONFIG_FILE
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(host.alias_config().encode("utf-8"))
    os.chmod(str(path), 0o600)
    return str(path)


def forget_alias_config(folder: Path) -> None:
    """Remove the run-private ssh configuration (it holds a lease's address); a file that is not there is fine."""
    try:
        os.unlink(str(Path(folder) / CONFIG_FILE))
    except OSError:
        pass


def ssh_argv(host: kvm.Host, config: Optional[str], remote: str) -> List[str]:
    """The ssh command line for one remote command: through the alias of a lease, else with the options of the user's host."""
    return host.alias_command(config, remote) if host.alias is not None and config is not None else host.command(remote)


def ssh_env(environ: Mapping[str, str]) -> Dict[str, str]:
    return kvm.ssh_env(environ)


def remote_run(host: kvm.Host, argv: Sequence[str], environ: Mapping[str, str], timeout: float = SSH_TIMEOUT_S, config: Optional[str] = None) -> Tuple[int, str]:
    """One command on the Mac, unguarded (the run's infrastructure): `(exit code, standard output)`. What ssh printed on the error stream is dropped."""
    code, out, _err = kvm.run(ssh_argv(host, config, sh_command(argv)), ssh_env(environ), timeout)
    return code, out


def remote_script(host: kvm.Host, text: str, environ: Mapping[str, str], timeout: float = SSH_TIMEOUT_S, config: Optional[str] = None) -> Tuple[int, str]:
    """A script of several lines on the Mac, as `/bin/bash -s` with the text on standard input (never as a quoted argument): `(exit code, standard output)`."""
    code, out, _err = kvm.run(ssh_argv(host, config, script_command()), ssh_env(environ), timeout, text)
    return code, out


SUDO_VAR = "DEEP_QA_MAC_SUDO_PASSWORD"


def sudo_password(environ: Mapping[str, str]) -> Optional[str]:
    """The sudo password of the Mac's login, when the user set `DEEP_QA_MAC_SUDO_PASSWORD` (a Mac that needs none, such as the one probed on 2026-12-12, leaves it unset). Stop 4 for one that holds a line
    break: it could not be one line of standard input."""
    value = environ.get(SUDO_VAR) or None
    if value is not None and any(c in value for c in "\r\n\x00"):
        raise Stop(4, "%s holds a line break, which a password on standard input cannot carry" % SUDO_VAR)
    return value


def remote_sudo(host: kvm.Host, argv: Sequence[str], environ: Mapping[str, str], timeout: float = SSH_TIMEOUT_S, config: Optional[str] = None) -> Tuple[int, str]:
    """`argv` as root on the Mac (unguarded: the Mac's own preparation, for instance `xcodebuild -runFirstLaunch`). The password goes on STANDARD INPUT only (`sudo -S -p ''`, one line); it is in no
    argument, no environment variable of a process here and no file. Without a password the command is `sudo -n`, which fails at once when the Mac asks for one."""
    password = sudo_password(environ)
    command = ["sudo", "-S", "-p", "", "--"] + list(argv) if password is not None else ["sudo", "-n", "--"] + list(argv)
    code, out, _err = kvm.run(ssh_argv(host, config, sh_command(command)), ssh_env(environ), timeout, None if password is None else password + "\n")
    return code, out


def ssh_failure(what: str, code: int) -> Stop:
    return kvm.ssh_failure(what, code)


def mac_of(root: Path, run_id: str, dev: devstate.Device, environ: Mapping[str, str]) -> Tuple[kvm.Host, Optional[str]]:
    """`(the Mac's host, the alias configuration of a lease or None)` of an iOS device; the configuration is written into the run's private `device` folder."""
    host = host_of(root, run_id, dev, environ)
    work = paths.run_dir(root, run_id) / "device"
    work.mkdir(mode=0o700, exist_ok=True)
    return host, write_alias_config(host, work)


def guarded_argv(root: Path, run_id: str, dev: devstate.Device, host: kvm.Host, config: Optional[str], argv: Sequence[str], *, timeout: float, cls: Optional[str] = None) -> List[str]:
    """The guard's command line for one command that acts on the app, run on the Mac: `qa_guard.py run --target app:<bundle> --surface ios --class <class> -- ssh ... /bin/sh -c '<argv>'`. The
    class is the guard's own reading of `argv` (`guarded_class`), so the wrapper and the gate always agree."""
    return common.guarded(Path(root), "app:" + dev.app, cls or guarded_class(argv), run_id, SURFACE, timeout, ssh_argv(host, config, sh_command(argv)))


# ---------------------------------------------------------------- the simulator: list, boot, shut down

def list_simulators(host: kvm.Host, environ: Mapping[str, str], config: Optional[str] = None) -> List[Simulator]:
    code, out = remote_run(host, list_argv(), environ, LIST_TIMEOUT_S, config)
    if code != 0:
        raise ssh_failure("xcrun simctl list", code)
    return parse_devices(out)


def boot_device(host: kvm.Host, udid: str, environ: Mapping[str, str], config: Optional[str] = None) -> None:
    """`simctl boot UDID` (infrastructure, not guarded). A failure leaves nothing for the caller to undo: the simulator is not this run's."""
    code, _out = remote_run(host, simctl_argv("boot", udid), environ, SSH_TIMEOUT_S, config)
    if code != 0:
        raise ssh_failure("xcrun simctl boot", code)


def wait_booted(host: kvm.Host, udid: str, environ: Mapping[str, str], config: Optional[str] = None) -> None:
    """`simctl bootstatus UDID -b`: it returns when the simulator is up (20 s on a Mac of 2026-12-12)."""
    code, _out = remote_run(host, simctl_argv("bootstatus", udid, "-b"), environ, BOOT_TIMEOUT_S, config)
    if code != 0:
        raise ssh_failure("xcrun simctl bootstatus", code)


def shutdown(host: kvm.Host, udid: str, environ: Mapping[str, str], config: Optional[str] = None) -> int:
    """`simctl shutdown UDID`; the exit code (a simulator that is off already is not a failure for `down`: the caller reads it as it likes)."""
    code, _out = remote_run(host, simctl_argv("shutdown", udid), environ, SSH_TIMEOUT_S, config)
    return code


def remove_folders(host: kvm.Host, run_id: str, environ: Mapping[str, str], config: Optional[str] = None) -> int:
    """Remove what this run put on the Mac: `deepqa-ios-<run>` and the `deepqa-maestro-<run>-<n>` folders. Nothing else is named, and the run id is checked first."""
    if _RUN_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    code, _out = remote_script(host, "cd \"$HOME\" && rm -rf -- %s %s\n" % (shlex.quote(FOLDER % run_id), shlex.quote("deepqa-maestro-%s-" % run_id) + "*"), environ, SSH_TIMEOUT_S, config)
    return code


# ---------------------------------------------------------------- the one reverse tunnel

def is_our_tunnel(words: Sequence[str]) -> bool:
    """The command line of the tunnel `Host.tunnel(ports, adb=False)` builds: `ssh`, `-N`, `ExitOnForwardFailure=yes`, at least one `-R` of a loopback port to the same port, and no `-L`."""
    words = list(words)
    if not words or os.path.basename(words[0]) != "ssh" or "-N" not in words or "ExitOnForwardFailure=yes" not in words:
        return False
    if "-L" in words or "-D" in words:
        return False
    remote = [words[i + 1] for i in range(len(words) - 1) if words[i] == "-R"]
    shape = re.compile(r"%s:(\d+):%s:(\d+)" % (re.escape(LOOPBACK), re.escape(LOOPBACK)))
    return bool(remote) and all(shape.fullmatch(value) is not None and shape.fullmatch(value).group(1) == shape.fullmatch(value).group(2) for value in remote)


def tunnel_alive(pids: Sequence[int]) -> bool:
    return bool(pids) and all(kvm.process_state(pid, is_our_tunnel) == "ours" for pid in pids)


def parse_listeners(text: str) -> Dict[int, List[str]]:
    """`{port: [address, ...]}` of the listening TCP sockets in the output of `netstat -an -p tcp` (macOS writes `127.0.0.1.3000`, `::1.3000`, `*.3000`)."""
    found: Dict[int, List[str]] = {}
    for line in text.splitlines():
        match = _NETSTAT_RE.match(line.strip())
        if match is None:
            continue
        address, _dot, port = match.group(1).rpartition(".")
        if port.isdigit() and address:
            found.setdefault(int(port), []).append(address)
    return found


def check_listeners(host: kvm.Host, ports: Sequence[int], environ: Mapping[str, str], config: Optional[str] = None, alive: Optional[Callable[[], bool]] = None) -> None:
    """Each `-R` port must listen on the Mac's loopback address only (a sshd with `GatewayPorts` would open it to the Mac's network). ssh asks for the remote forwards after it connects, so a
    port that is not listening yet is waited for (`LISTEN_WAIT_S`), unless the tunnel's process ended meanwhile (`alive` says so: the wait is then pointless); a listener on any other
    address fails at once."""
    if not ports:
        return
    deadline = kvm.CLOCK() + LISTEN_WAIT_S
    while True:
        if alive is not None and not alive():
            raise Stop(4, "the ssh tunnel ended before it was ready (a forward was refused or the login failed)")
        code, out = remote_run(host, ["netstat", "-an", "-p", "tcp"], environ, 30.0, config)
        if code != 0:
            raise Stop(4, "the listeners on the Mac could not be read (netstat exit %d): the tunnel's ports are not proven to be loopback only" % code)
        listening = parse_listeners(out)
        for port in ports:
            if any(address not in (LOOPBACK, "::1") for address in listening.get(port, ())):
                raise Stop(4, "port %d listens beyond the Mac's loopback address (sshd GatewayPorts is on): the tunnel is torn down" % port)
        absent = [port for port in ports if port not in listening]
        if not absent:
            return
        if kvm.CLOCK() >= deadline:
            raise Stop(4, "port %d is not listening on the Mac after the tunnel opened" % absent[0])
        kvm.SLEEP(LISTEN_POLL_S)


def start_tunnel(host: kvm.Host, ports: Sequence[int], environ: Mapping[str, str], config: Optional[str] = None) -> Optional[int]:
    """Open the one tunnel (`-R` per published port, no `-L`: a Mac has no adb server) and check that it stays up and listens on the loopback address only; None when no port is published.
    What ssh prints goes nowhere: it can name the Mac. The process is stopped when a check fails."""
    if not ports:
        return None
    pid = kvm.SPAWN(host.tunnel(sorted(ports), adb=False, config=config), env=dict(ssh_env(environ)), log=None)
    try:
        started = kvm.CLOCK()
        while kvm.process_state(pid, is_our_tunnel) == "ours" and kvm.CLOCK() - started < 1.0:
            kvm.SLEEP(0.5)
        if kvm.process_state(pid, is_our_tunnel) != "ours":
            raise Stop(4, "the ssh tunnel ended before it was ready (a forward was refused or the login failed)")
        check_listeners(host, ports, environ, config, alive=lambda: kvm.process_state(pid, is_our_tunnel) == "ours")
        if kvm.process_state(pid, is_our_tunnel) != "ours":
            raise Stop(4, "the ssh tunnel ended right after it opened")
    except BaseException:
        kvm.stop_process(pid, is_our_tunnel)
        raise
    return pid


# ---------------------------------------------------------------- what comes back from the Mac

def safe_untar(archive: Path, dest: Path, *, max_members: int = FETCH_MEMBERS, max_bytes: int = FETCH_LIMIT) -> int:
    """Unpack a tar that the Mac wrote into the new folder `dest`: regular files and folders only (a link, a device, a pipe or a hard link is refused), names that are relative paths of plain
    components, a bounded number and size, every file created new and without following a link. Stop 4 for anything else, and what was written is left to the caller to remove. The number of
    files."""
    count = total = 0
    base = os.path.realpath(str(dest))
    try:
        with tarfile.open(str(archive), "r:") as bundle:
            for member in bundle:
                count += 1
                if count > max_members:
                    raise Stop(4, "what the Mac sent back holds more than %d entries" % max_members)
                name = member.name
                parts = [part for part in name.split("/") if part not in ("", ".")]
                if not parts and member.isdir():
                    continue                                          # the folder's own entry (`./`)
                if not parts or name.startswith("/") or ".." in parts or any("\x00" in part or "\\" in part for part in parts):
                    raise Stop(4, "what the Mac sent back holds a name that leaves its folder")
                target = os.path.join(base, *parts)
                if os.path.commonpath([base, os.path.realpath(os.path.dirname(target))]) != base:
                    raise Stop(4, "what the Mac sent back would be written outside its folder")
                if member.isdir():
                    os.makedirs(target, mode=0o700, exist_ok=True)
                    continue
                if not member.isreg():
                    raise Stop(4, "what the Mac sent back holds something that is not a plain file or folder")
                total += member.size
                if total > max_bytes:
                    raise Stop(4, "what the Mac sent back is larger than %d bytes" % max_bytes)
                os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
                source = bundle.extractfile(member)
                if source is None:
                    raise Stop(4, "what the Mac sent back cannot be read")
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "wb") as out:
                    for block in iter(lambda: source.read(1 << 20), b""):
                        out.write(block)
    except (tarfile.TarError, EOFError):
        raise Stop(4, "what the Mac sent back is not a readable tar (it is empty, truncated or damaged)") from None
    return count


# ---------------------------------------------------------------- the toolchain on the Mac

def tools_env(lock: dict) -> Dict[str, str]:
    """The pinned darwin-arm64 JDK, Node and Maestro as they sit under the login's home on the Mac (`kvm.HOME_MARK` stands for it): `JAVA_HOME` and the folder of the `maestro` script, and the telemetry switches.
    NotInstalled becomes Stop 4."""
    try:
        home = {"HOME": kvm.HOME_MARK}
        java = provision.java_home(lock, home, REMOTE_PLATFORM)
        maestro = provision.release_target("maestro", lock, home, REMOTE_PLATFORM)
        bin_name = lock["tools"]["maestro"]["bins"]["maestro"]
    except (provision.NotInstalled, ValueError, KeyError) as exc:
        raise Stop(4, "no pinned toolchain for the Mac: %s" % exc)
    env = {"JAVA_HOME": str(java), "MAESTRO": str(maestro / bin_name)}
    env.update(provision.TELEMETRY_OFF)
    return env


def home_word(value: str) -> str:
    """`value` (with the stand-in home folder of `kvm`) as a word of a script on the Mac: the stand-in becomes `"$HOME"`, the rest is quoted."""
    return kvm._render(value)
