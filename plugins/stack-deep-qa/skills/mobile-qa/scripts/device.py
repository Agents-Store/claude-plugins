"""The Android device of a run: start an emulator on this machine or on a host reached over ssh, give it the sandbox's ports, run observe
commands and reset the app on it, and stop it.

`up` starts the emulator (`--backend local-kvm`, or `remote-kvm` on the host in `DEEP_QA_KVM_SSH` or on a lease), waits for
`sys.boot_completed`, and saves `runs/<run>/device.json` (`devstate.py`). On `remote-kvm` the adb server runs on the host; one
`ssh -N` forwards this machine's adb port to it, so no adb server may run here, and one `-R` per published sandbox port brings the
sandbox to the host. On both backends `adb reverse tcp:P tcp:P` makes the sandbox's port P the device's own loopback port P: the
device reaches nothing else of this machine and never uses the emulator's host alias.

What starts, forwards or stops the device is the run's infrastructure and is not wrapped; `shell`, `dump`, `screenshot` and `reset`
touch the app and every one of their commands is `qa_guard.py run --target app:<package> --surface android --class <class> -- adb -s
<serial> ...` (`adbtool.guarded`). `--dry-run` prints those commands and runs none. `shell` allows `observe` commands only. `dump --screen NAME` hands the hierarchy to `app_model.import_hierarchy`
(a function call) and prints the counts instead of the dump: the page `android:/NAME` keeps resource ids, classes and flags, never a `text` or `content-desc`, and the
dump file is deleted after a successful import. A dump that is kept is parsed and masked by the scope's secret values, on the decoded text of each attribute and text node, before it gets its name.

The host is never shown: not in a message, a file (the tunnel's ssh output goes nowhere, and the known-hosts file of the run holds hashed names) or
the ledger. Exit codes: 0 ok, 2 usage, 4 refused or unavailable, 5 bad state, 124-127 as the guard reports them. A serial in `device.json` that is not
`emulator-<n>` is exit 5, an integrity failure of the run's own state, not 4. The temporary file `dump` and `screenshot` leave on the device is the
wrapper's own, and its removal is a plain adb call, not an action on the app.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import secrets
import stat
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import List, Mapping, Optional, Sequence

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import adbtool  # noqa: E402
import app_model  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
from common import paths, read_json  # noqa: E402
import devstate  # noqa: E402
from devstate import Device, DeviceStateError  # noqa: E402
import kvm  # noqa: E402
from locking import LockTimeout  # noqa: E402
import provision  # noqa: E402
import sandbox  # noqa: E402
import secrets_scrub  # noqa: E402
import xmlsafe  # noqa: E402

SURFACE = "android"
DRY_SCHEMA = "deep-qa/device-dry-run@1"
APP_TIMEOUT_S = 120.0
SNAPSHOT_TIMEOUT_S = 300.0
EVIDENCE_FOLDER = "evidence"


# ---------------------------------------------------------------- helpers

def _need_device(root: Path, run_id: str) -> Device:
    cmdkit.need_run(root, run_id)
    try:
        dev = devstate.load(root, run_id)
    except DeviceStateError as exc:
        raise Stop(5, str(exc))
    if dev is None:
        raise Stop(4, "this run has no device: run device.py up first")
    return dev


def _published_ports(root: Path, run_id: str) -> List[int]:
    try:
        found = sandbox.published_ports(root, run_id)
    except sandbox.SandboxError as exc:
        raise Stop(5, "the sandbox's env.json cannot be used: %s" % exc)
    return sorted(found or ())


def _note(root: Path, run_id: str, event: str, dev: Device) -> None:
    cmdkit.ledger_note(root, run_id, {"device": event, "backend": dev.backend, "serial": dev.serial, "api": dev.api}, surface=SURFACE)


def _host(root: Path, run_id: str, dev_or_choice, environ: Mapping[str, str]) -> kvm.Host:
    """The host of a remote device (a `Device`) or of an `up` that names a lease (a lease id, or None for `DEEP_QA_KVM_SSH`)."""
    if isinstance(dev_or_choice, Device):
        if dev_or_choice.ssh == "lease":
            return kvm.host_from_lease(root, run_id, str(dev_or_choice.lease), environ)
        return kvm.host_from_env(root, run_id, environ)
    if dev_or_choice is not None:
        return kvm.host_from_lease(root, run_id, dev_or_choice, environ)
    return kvm.host_from_env(root, run_id, environ)


def _tools_env(root: Path, run_id: str, environ: Mapping[str, str]) -> dict:
    return kvm.local_env(cmdkit.lock_or_stop(), environ)


def _need_tunnel(dev: Device) -> None:
    if dev.backend == "remote-kvm" and not kvm.tunnel_alive(dev.tunnels):
        raise Stop(4, "the ssh tunnel to the host is not running: without it adb would start a server of its own here; run device.py down, then up again")


def _scrub(text: str, root: Path) -> str:
    return secrets_scrub.scrub(text, root)


def _emit(code: int, out: str, err: str, root: Path) -> int:
    if out:
        sys.stdout.write(_scrub(out, root))
    if err:
        sys.stderr.write(_scrub(err, root))
    return code


def _guard_run(root: Path, run_id: str, dev: Device, args: Sequence[str], timeout: float, environ: Mapping[str, str]):
    """One guarded adb command through `kvm.RUNNER`; `(code, out, err)`. The tunnel of a remote device must be alive first."""
    _need_tunnel(dev)
    argv = adbtool.guarded(root, run_id, dev, args, timeout=timeout)
    return kvm.run(argv, _tools_env(root, run_id, environ), timeout)


def _dry(commands: List[List[str]]) -> int:
    sys.stdout.write(json.dumps({"schema": DRY_SCHEMA, "commands": commands}, indent=2) + "\n")
    return 0


def evidence_file(run_dir: Path, raw: str) -> Path:
    """The file `--out` names, inside `runs/<run>/evidence/` (resolved, links followed); Stop 2 otherwise."""
    base = os.path.realpath(str(run_dir / EVIDENCE_FOLDER))
    target = os.path.abspath(raw)
    parent = os.path.realpath(os.path.dirname(target))
    name = os.path.basename(target)
    inside = parent == base or parent.startswith(base + os.sep)
    if not inside or not name.endswith(".png") or os.path.islink(target) or os.path.isdir(target):
        raise Stop(2, "--out must be a new or plain .png file inside runs/<run>/evidence/")
    return Path(os.path.join(parent, name))


# ---------------------------------------------------------------- up

def cmd_up(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    try:
        existing = devstate.load(root, args.run)
    except DeviceStateError as exc:
        raise Stop(5, str(exc))
    if existing is not None:
        raise Stop(4, "this run already has a device: run device.py down first")
    if args.lease is not None and args.backend != "remote-kvm":
        raise Stop(2, "--lease goes with --backend remote-kvm")
    if args.save_snapshot and args.backend == "remote-kvm":
        raise Stop(2, "--save-snapshot is for local-kvm: on remote-kvm the emulator console is on the host, and adb emu through the forwarded server connects to this machine's port 5554 "
                      "(live run, Task 14); reset on a remote device is pm clear")
    app = devstate.android_app(root, args.app)
    lock = cmdkit.lock_or_stop()
    ports = _published_ports(root, args.run)
    work = run_dir / "device"
    if args.backend == "remote-kvm":
        return _up_remote(args, root, environ, lock, app, ports, work)
    return _up_local(args, root, environ, lock, app, ports, work)


def _folder(work: Path) -> None:
    work.mkdir(mode=0o700, exist_ok=True)


def _up_remote(args, root: Path, environ, lock: dict, app: str, ports: List[int], work: Path) -> int:
    kvm.require_no_local_adb_server()
    host = _host(root, args.run, args.lease, environ)
    env = _tools_env(root, args.run, environ)
    kvm.check_adb(lock, env)
    kvm.check_ssh_config(host, environ)
    kvm.remote_preflight(host, args.api, lock, environ)
    _folder(work)
    pid: Optional[int] = None
    tunnel: Optional[int] = None
    emulator_started = False
    adb_started = False
    try:
        kvm.remote_create_avd(host, args.api, lock, environ)
        emulator_started = True                                          # from here on the host may run an emulator: a failure stops it
        pid, adb_started, code = kvm.remote_start_emulator(host, args.run, lock, environ)
        if code != 0:
            raise kvm.ssh_failure("starting the emulator", code)
        kvm.wait_booted(lambda: kvm.remote_booted(host, lock, environ), "the host")
        if not args.no_settle:
            _settle(lambda command, timeout: kvm.remote(host, lock, "adb -s %s shell %s" % (kvm.SERIAL, command), timeout, environ=environ))
        tunnel = kvm.start_tunnel(host, ports, environ)
        kvm.check_reverse_listeners(host, ports, lock, environ)
        dev = Device("remote-kvm", kvm.SERIAL, args.api, kvm.ADB_PORT, app, host.source, host.lease_id, [tunnel], pid, None, ports, False, adb_started)
        _clear_stale(root, args.run, dev, env)
        kvm.reverse_ports(ports, env)
        state = kvm.adb_state(env)
        if state != "device":
            raise Stop(4, "the device is not online through the tunnel (adb state %s)" % state)
        if args.save_snapshot:
            dev.snapshot = _save_snapshot(env, dev.serial)
        devstate.save(root, args.run, dev)
    except BaseException:
        if tunnel is not None:
            kvm.stop_process(tunnel, kvm.is_our_tunnel)
        if emulator_started:
            kvm.remote_stop_emulator(host, pid, lock, environ, adb_started=adb_started)
        raise
    _note(root, args.run, "up", dev)
    return _report(dev)


def _settle(shell) -> None:
    """The wait after the boot (`kvm.settle`): what it took goes to stderr, what did not end in time is a warning, and nothing makes `up` fail."""
    result = kvm.settle(shell)
    cmdkit.warn("settled after the boot (%s)" % ", ".join("%s %ss" % item for item in result["seconds"].items()))
    for note in result["notes"]:
        cmdkit.warn("settle: " + note)


def _up_local(args, root: Path, environ, lock: dict, app: str, ports: List[int], work: Path) -> int:
    env = _tools_env(root, args.run, environ)
    kvm.check_adb(lock, env)
    kvm.local_preflight(args.api, lock, environ, env, root)
    _folder(work)
    pid: Optional[int] = None
    adb_started = False
    try:
        kvm.local_create_avd(args.api, env)
        adb_started = kvm.local_start_adb(env)
        pid = kvm.local_spawn_emulator(env, work / "emulator.log")
        kvm.wait_booted(lambda: kvm.local_booted(env), "this machine")
        if not args.no_settle:
            _settle(lambda command, timeout: kvm.run(["adb", "-s", kvm.SERIAL, "shell"] + command.split(), env, timeout)[:2])
        dev = Device("local-kvm", kvm.SERIAL, args.api, kvm.ADB_PORT, app, None, None, [], pid, None, ports, False, adb_started)
        _clear_stale(root, args.run, dev, env)
        kvm.reverse_ports(ports, env)
        if args.save_snapshot:
            dev.snapshot = _save_snapshot(env, dev.serial)
        devstate.save(root, args.run, dev)
    except BaseException:
        if pid is not None or adb_started:
            kvm.local_stop_emulator(pid, env, adb_started=adb_started)
        raise
    _note(root, args.run, "up", dev)
    return _report(dev)


def _clear_stale(root: Path, run_id: str, dev: Device, env: Mapping[str, str]) -> None:
    """Right after the boot, before the run's own reverses: no proxy and no reverse that a persisted AVD kept from an earlier run (guarded adb commands, class `mutate`). Stop 4 when
    the device does not take them away: a capture would otherwise go through a proxy that is not its own."""
    for args in (["shell", "settings", "put", "global", "http_proxy", ":0"], ["reverse", "--remove-all"]):
        code, _out, _err = kvm.run(adbtool.guarded(root, run_id, dev, args, timeout=APP_TIMEOUT_S), env, APP_TIMEOUT_S)
        if code != 0:
            raise Stop(4, "the device kept a setting of an earlier run that could not be cleared (%s, exit %d)" % (" ".join(args[:3]), code))


def _save_snapshot(env: Mapping[str, str], serial: str) -> bool:
    """Save the `clean` snapshot; a console that does not answer through the forwarded server is only a warning (UNVERIFIED: Task 14)."""
    code, _out, _err = kvm.run(["adb", "-s", serial, "emu", "avd", "snapshot", "save", kvm.SNAPSHOT], env, SNAPSHOT_TIMEOUT_S)
    if code != 0:
        cmdkit.warn("the emulator console did not save the snapshot (exit %d): reset will use pm clear" % code)
        return False
    return True


def _report(dev: Device) -> int:
    sys.stdout.write(json.dumps({"schema": "deep-qa/device-up@1", "backend": dev.backend, "serial": dev.serial, "api": dev.api, "app": dev.app,
                                 "ports": dev.ports, "snapshot": dev.snapshot}, indent=2) + "\n")
    return 0


# ---------------------------------------------------------------- down and status

def cmd_down(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    dev = _need_device(root, args.run)
    lock = cmdkit.lock_or_stop()
    problems: List[str] = []
    stopped = True
    if os.path.lexists(str(paths.run_dir(root, args.run).joinpath(*devstate.MARKER_PARTS))):
        import traffic_cmd                                                   # a capture that was killed: the device's proxy, the reverse, both sides' folders and the CA, while the device is up
        traffic_cmd.recover_run(root, args.run, environ)                      # Stop 4 keeps the record, so that `down` can be run again
    if not devstate.forget_authority(root, args.run):                       # the CA of the traffic capture lives as long as the device that trusts it
        problems.append("the capture's CA could not be removed")
    if dev.backend == "remote-kvm":
        host = _host(root, args.run, dev, environ)
        if kvm.remote_stop_emulator(host, dev.emulator_pid, lock, environ, dev.serial, dev.adb_started) != 0:
            stopped = False
            problems.append("the emulator on the host could not be stopped")
    else:
        stopped = kvm.local_stop_emulator(dev.emulator_pid, _tools_env(root, args.run, environ), dev.serial, dev.adb_started)
        if not stopped:
            problems.append("the emulator could not be stopped")
    left = [pid for pid in dev.tunnels if not kvm.stop_process(pid, kvm.is_our_tunnel)]
    if left:
        problems.append("a tunnel process could not be stopped")
    if problems:
        remaining = Device(**{**dev.__dict__, "tunnels": left, "emulator_pid": dev.emulator_pid if not stopped else None})
        devstate.save(root, args.run, remaining)
        raise Stop(4, "; ".join(problems) + ": run device.py down again")
    devstate.remove(root, args.run)
    _note(root, args.run, "down", dev)
    sys.stdout.write("device stopped\n")
    if dev.lease:
        sys.stdout.write("the leased machine still runs and is billed: delete it with lease.py delete --lease %s\n" % dev.lease)
    return 0


def cmd_status(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    dev = _need_device(root, args.run)
    info = dev.to_json()
    info["tunnels_alive"] = [kvm.process_state(pid, kvm.is_our_tunnel) == "ours" for pid in dev.tunnels]
    if dev.backend == "remote-kvm" and not kvm.tunnel_alive(dev.tunnels):
        info["adb_state"] = "tunnel-down"
    else:
        info["adb_state"] = kvm.adb_state(_tools_env(root, args.run, environ), dev.serial)
    sys.stdout.write(json.dumps(info, indent=2) + "\n")
    return 0


# ---------------------------------------------------------------- the commands on the app

def cmd_shell(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    dev = _need_device(root, args.run)
    words = list(args.command)
    if words[:1] == ["--"]:
        words = words[1:]
    if not words:
        raise Stop(4, "shell takes one observe command after --")
    needed = adbtool.required_class(adbtool.adb_argv(dev, "shell", *words))
    if needed != "observe":
        raise Stop(4, "shell allows observe commands only: that one needs %s (use device.py reset, or a guarded wrapper for what changes the app)" % needed)
    if args.dry_run:
        return _dry([adbtool.guarded(root, args.run, dev, ["shell"] + words, timeout=APP_TIMEOUT_S)])
    code, out, err = _guard_run(root, args.run, dev, ["shell"] + words, APP_TIMEOUT_S, environ)
    return _emit(code, out, err, root)


def _evidence_dir(root: Path, run_id: str) -> Path:
    return paths.run_dir(root, run_id) / EVIDENCE_FOLDER / SURFACE


def _device_file(kind: str, extension: str) -> str:
    """A file name on the device that no other run and no app can guess: the wrapper writes it, pulls it and removes it."""
    return "/sdcard/deepqa-%s-%s.%s" % (kind, secrets.token_hex(6), extension)


def _temp_name(folder: Path, kind: str) -> Path:
    """A new name in the evidence folder that nothing planted can be waiting at: `adb pull` writes here, and the result is renamed over the real name."""
    return folder / (".%s-%s.tmp" % (kind, secrets.token_hex(6)))


def _discard(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
    except OSError:
        pass


def _adopt(temp: Path, final: Path) -> bool:
    """Rename the pulled file over `final` (a link or an old file there is replaced, never written through). False when nothing regular was pulled."""
    try:
        mode = os.lstat(str(temp)).st_mode
    except OSError:
        return False
    if not stat.S_ISREG(mode):
        _discard(temp)
        return False
    os.replace(str(temp), str(final))
    return True


def _read_plain(path: Path) -> Optional[str]:
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as handle:
        return handle.read(4 << 20)


def _remove_device_file(dev: Device, remote_file: str, root: Path, run_id: str, environ: Mapping[str, str]) -> None:
    """Best effort: the temporary file the wrapper made on the device. Plain adb (the file is the wrapper's own, not the app's)."""
    if dev.backend == "remote-kvm" and not kvm.tunnel_alive(dev.tunnels):
        return
    kvm.run(["adb", "-s", dev.serial, "shell", "rm", "-f", remote_file], _tools_env(root, run_id, environ), 30.0)


def _pull_steps(make: Sequence[str], remote_file: str, local: Path) -> List[List[str]]:
    return [list(make), ["pull", remote_file, str(local)]]


def _run_steps(root: Path, args: argparse.Namespace, dev: Device, steps: List[List[str]], environ: Mapping[str, str]) -> int:
    if args.dry_run:
        return _dry([adbtool.guarded(root, args.run, dev, step, timeout=APP_TIMEOUT_S) for step in steps])
    for step in steps:
        code, out, err = _guard_run(root, args.run, dev, step, APP_TIMEOUT_S, environ)
        if code != 0:
            return _emit(code, out, err, root)
    return 0


DUMP_LIMIT = 4 << 20            # the most of a dump that is read, masked and kept
DUMP_DEPTH = 200
DUMP_ELEMENTS = 100000


def _mask_pulled(temp: Path, root: Path, what: str) -> None:
    """Mask the role and target secret values of the scope in a file that was just pulled, before it gets its name. uiautomator writes an attribute XML-escaped
    (`P&ss"w` is `P&amp;ss&quot;w` in the file), so the dump is parsed (`xmlsafe`), every attribute value and text node is masked on its decoded text (values, then the
    credential shapes, as `secrets_scrub.scrub` does) and the tree is written back with proper escaping; a dump that holds no value is left as it was pulled. Then
    `secrets_scrub.scrub_file` runs over the file as well, for any plain spelling the tree walk cannot see (a comment). Only a clean or rewritten result is kept: a file that
    is missing, a link, not regular, too big, not XML or not maskable is removed and the command exits 4."""
    refusal = Stop(4, "the %s could not be masked, so it was not kept" % what)
    try:
        info = os.lstat(str(temp))
    except OSError:
        raise Stop(4, "the pull left no file: the view hierarchy was not dumped") from None
    if not stat.S_ISREG(info.st_mode) or info.st_size > DUMP_LIMIT:
        _discard(temp)
        raise refusal
    try:
        fd = os.open(str(temp), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            text = handle.read(DUMP_LIMIT + 1).decode("utf-8", "replace")
        tree = xmlsafe.parse(text, max_depth=DUMP_DEPTH, max_elements=DUMP_ELEMENTS)
    except (OSError, xmlsafe.XmlRefused):
        _discard(temp)
        raise refusal from None
    changed = False
    for element in tree.iter():
        for key, value in list(element.attrib.items()):
            masked = secrets_scrub.scrub(value, root)
            if masked != value:
                element.set(key, masked)
                changed = True
        for field in ("text", "tail"):
            value = getattr(element, field)
            if value:
                masked = secrets_scrub.scrub(value, root)
                if masked != value:
                    setattr(element, field, masked)
                    changed = True
    if changed:
        data = ET.tostring(tree, encoding="utf-8", xml_declaration=True)
        side = temp.with_name(temp.name + ".masked")
        try:
            fd = os.open(str(side), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(str(side), str(temp))
        except OSError:
            _discard(side)
            _discard(temp)
            raise refusal from None
    outcome, _why = secrets_scrub.scrub_file(temp, root)
    if outcome not in ("clean", "scrubbed"):                        # removed, failed or skipped: refused, whatever the reason
        _discard(temp)
        raise refusal


def _import_screen(root: Path, text: str, screen: str) -> None:
    """Hand the dump's text to the app model (`app_model.import_hierarchy`, a function call, never a shell-out) and print what it counted: the importer keeps
    resource ids, classes and flags, never a `text` or `content-desc`, so the hierarchy itself is not printed."""
    try:
        counts = app_model.import_hierarchy(root, text, screen)
    except app_model.Exit as exc:
        raise Stop(exc.code, exc.message)
    except (ValueError, LockTimeout):                       # a model file that is not valid, or one that stays locked
        raise Stop(5, "the app model cannot take the hierarchy: app-model.json is not valid or stays locked") from None
    sys.stdout.write(json.dumps(counts) + "\n")


def cmd_dump(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    if args.screen is not None:
        try:
            app_model.screen_name(args.screen)
        except app_model.Exit as exc:
            raise Stop(exc.code, exc.message)
    dev = _need_device(root, args.run)
    folder = _evidence_dir(root, args.run)
    local = folder / "ui-dump.xml"
    temp = _temp_name(folder, "ui-dump")
    remote_file = _device_file("window", "xml")
    steps = _pull_steps(["shell", "uiautomator", "dump", remote_file], remote_file, temp)
    if args.dry_run:
        return _run_steps(root, args, dev, steps, environ)
    folder.mkdir(mode=0o755, parents=True, exist_ok=True)
    try:
        code = _run_steps(root, args, dev, steps, environ)
        if code != 0:
            return code
        _mask_pulled(temp, root, "view hierarchy")                  # before it gets its name: the role values typed on the screen never land on disk
        if not _adopt(temp, local):
            raise Stop(4, "the pull left no file: the view hierarchy was not dumped")
    finally:
        _discard(temp)
        _remove_device_file(dev, remote_file, root, args.run, environ)
    text = _read_plain(local)
    if text is None:
        raise Stop(4, "the dump could not be read back (a link or a missing file at its place)")
    if args.screen is not None:
        _import_screen(root, text, args.screen)
        _discard(local)                                              # the model has what it keeps; the dump itself is not left behind
        return 0
    sys.stdout.write(_scrub(text, root))
    return 0


def cmd_screenshot(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    dev = _need_device(root, args.run)
    run_dir = paths.run_dir(root, args.run)
    target = evidence_file(run_dir, args.out)
    temp = _temp_name(target.parent, "screen")
    remote_file = _device_file("screen", "png")
    steps = _pull_steps(["shell", "screencap", "-p", remote_file], remote_file, temp)
    if args.dry_run:
        return _run_steps(root, args, dev, steps, environ)
    target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    try:
        code = _run_steps(root, args, dev, steps, environ)
        if code != 0:
            return code
        if not _adopt(temp, target):
            raise Stop(4, "the pull left no file: the screenshot was not taken")
    finally:
        _discard(temp)
        _remove_device_file(dev, remote_file, root, args.run, environ)
    sys.stdout.write(json.dumps({"screenshot": str(target)}) + "\n")
    return 0


def cmd_reset(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    dev = _need_device(root, args.run)
    if args.snapshot:
        if not dev.snapshot:
            raise Stop(4, "this device has no clean snapshot: start it with up --save-snapshot, or reset without --snapshot (pm clear)")
        step = ["emu", "avd", "snapshot", "load", kvm.SNAPSHOT]
    else:
        step = ["shell", "pm", "clear", dev.app]
    if args.dry_run:
        return _dry([adbtool.guarded(root, args.run, dev, step, timeout=SNAPSHOT_TIMEOUT_S if args.snapshot else APP_TIMEOUT_S)])
    code, out, err = _guard_run(root, args.run, dev, step, SNAPSHOT_TIMEOUT_S if args.snapshot else APP_TIMEOUT_S, environ)
    if code != 0:
        return _emit(code, out, err, root)
    if not args.snapshot and "Failed" in out:
        sys.stderr.write("pm clear did not succeed\n")
        return 4
    if args.snapshot:
        kvm.wait_booted(lambda: kvm.remote_booted(_host(root, args.run, dev, environ), cmdkit.lock_or_stop(), environ, dev.serial) if dev.backend == "remote-kvm"
                        else kvm.local_booted(_tools_env(root, args.run, environ), dev.serial), "the device")
        kvm.reverse_ports(dev.ports, _tools_env(root, args.run, environ), dev.serial)        # a loaded snapshot restarts adbd: the reverses are made again
    sys.stdout.write(json.dumps({"reset": "snapshot" if args.snapshot else "pm-clear", "app": dev.app}) + "\n")
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="device.py", allow_abbrev=False,
                                     description="The Android emulator of a run: up, down, status, shell, dump, screenshot, reset.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func, text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, allow_abbrev=False)
        p.set_defaults(func=func)
        p.add_argument("--run", required=True)
        return p

    p = add("up", cmd_up, "start the emulator, wait for the boot, forward the sandbox's ports")
    p.add_argument("--backend", choices=devstate.BACKENDS, required=True)
    p.add_argument("--api", type=int, choices=devstate.APIS, default=devstate.APIS[0], help="Android API level (default 35; 34 is the fallback image)")
    p.add_argument("--lease", help="the lease whose machine runs the emulator (remote-kvm); without it the host is DEEP_QA_KVM_SSH")
    p.add_argument("--app", metavar="TARGET_ID", help="the scope's android app target, when it has more than one")
    p.add_argument("--save-snapshot", action="store_true", help="save the clean snapshot after the boot, for reset --snapshot")
    p.add_argument("--no-settle", action="store_true", help="do not wait for the emulator to finish its own boot work (boot animation, background dexopt, a quiet wait) after sys.boot_completed")
    add("down", cmd_down, "stop the emulator and the tunnel of this run's device")
    add("status", cmd_status, "show the device record and whether its tunnel and adb answer")
    p = add("shell", cmd_shell, "run one observe command on the device (anything else exits 4)")
    p.add_argument("--dry-run", action="store_true", help="print the guarded command and run nothing")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- COMMAND [ARGS...]")
    p = add("dump", cmd_dump, "dump the screen's view hierarchy (uiautomator dump)")
    p.add_argument("--screen", metavar="NAME", help="put the screen into the app model as the page android:/NAME (and its form) instead of printing the dump")
    p.add_argument("--dry-run", action="store_true")
    p = add("screenshot", cmd_screenshot, "take a screenshot into runs/<run>/evidence/")
    p.add_argument("--out", required=True, help="a new .png file inside runs/<run>/evidence/")
    p.add_argument("--dry-run", action="store_true")
    p = add("reset", cmd_reset, "clear the app's data (pm clear), or load the clean snapshot")
    p.add_argument("--snapshot", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {DeviceStateError: 5})


if __name__ == "__main__":
    sys.exit(main())
