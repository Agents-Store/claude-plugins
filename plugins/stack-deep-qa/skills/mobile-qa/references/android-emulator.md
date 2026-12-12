# The Android emulator of a run

`device.py` (`scripts/device.py`) is the only thing that starts, reaches and stops the emulator. This page says what it runs and which
facts wait for the first live run (Task 14 of plan 4); every line marked UNVERIFIED is documented behaviour that no run has proved yet,
and the code carries a named fallback for it.

## One device, one serial

The emulator is always the AVD `deepqa` on console port 5554, so its serial is `emulator-5554`. `devstate.py` refuses any other serial: a
phone on the local adb server, a network address or a second emulator is never used, and every adb command is `adb -s emulator-5554 ...`
(`adbtool.adb_argv`). The record is `runs/<run>/device.json` (schema `deep-qa/device@1`, mode 0600). It holds no host, no address and no
login: `ssh` says only whether the host came from `DEEP_QA_KVM_SSH` or a lease.

## What `up` runs

1. A check of the adb client: the pinned platform-tools (`adb version` must report the lock's revision). `remote-kvm` also reads the user's ssh
   configuration for `DEEP_QA_KVM_SSH` with `ssh -G` and refuses any forward or local command in it.
2. `local-kvm`: `/dev/kvm` readable and writable, `emulator -accel-check`, free memory and disk, free ports 5554 and 5555, the system image
   installed. `remote-kvm`: no adb server on this machine (port 5037 free: "no local adb server may run"), then one ssh check on the host
   for `/dev/kvm`, the emulator, the image and `avdmanager`.
3. `avdmanager create avd -n deepqa -k "system-images;android-<api>;google_apis;x86_64" -f`, the hardware-profile prompt answered `no`. The
   pinned `avdmanager` is a plain JVM start script, not the `sdkmanager` shim that fetches an unpinned Android CLI, so it is the one
   command-line tool of the SDK that runs; `sdkmanager` and `android` never do. `ANDROID_USER_HOME` and `ANDROID_AVD_HOME` sit inside the
   tools folder (`provision.mobile_env`), never in the user's `~/.android`.
4. `emulator -avd deepqa -no-window -no-audio -no-boot-anim -gpu swiftshader_indirect -accel on -port 5554`, detached; then a wait for
   `sys.boot_completed` (ten minutes at most).
5. `remote-kvm` only: one detached `ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -L <adb port> -R <port> ...`. The `-L`
   forwards this machine's adb port to the adb server on the host, so adb, Maestro and every other adb client here see the remote
   emulator. There is one `-R` per published sandbox port. What this ssh process prints is discarded, and `ControlMaster`, `ControlPath` and
   `ControlPersist` are switched off on every ssh call, so the tracked process owns the forwards. Then `ss -ltn` on the host (polled for ten seconds at
   most while a port has not appeared) proves each `-R` port listens on the host's loopback address only.
6. Through the guard (class `mutate`): `adb -s emulator-5554 shell settings put global http_proxy :0` and `adb -s emulator-5554 reverse --remove-all`, so that a persisted AVD never keeps a proxy or a reverse of an earlier run;
   a device that does not take them is exit 4 and the emulator is stopped again. Then `adb -s emulator-5554 reverse tcp:P tcp:P` for each published sandbox port P (from `env.json`, nothing else). With `--save-snapshot`,
   `adb -s emulator-5554 emu avd snapshot save clean`.

## How the device reaches the sandbox

Only through `adb reverse`: the device's own loopback port P is the sandbox's port P. The emulator's host alias (`10.0.2.2`) is never used,
because it would reach every loopback service of the machine and not only the sandbox's ports; the guard also judges a bare `10.0.2.2` argv
word as out of scope. On `remote-kvm` the reverse is made on the host's adb server, so the `-R` of the same port number carries it back to
this machine: the host's loopback port P listens (bound to loopback only, never to every interface) and relays to this machine's loopback
port P. A port in use on the host makes `ssh` exit (`ExitOnForwardFailure`), and `up` stops with the emulator and the tunnel removed.

## Exit codes

0 ok, 2 usage, 4 refused or unavailable, 5 bad state, 124 to 127 as the guard reports them. A serial in `device.json` that is not `emulator-<n>` (or any
other invalid field) is exit 5, an integrity failure of the run's own state, not 4: the file is refused whole and nothing runs.

## Reset

`reset` runs `adb -s emulator-5554 shell pm clear <package>` through the guard (class `mutate`). `reset --snapshot` loads the `clean`
snapshot instead, only for a device started with `up --save-snapshot`, and then makes the reverses again (a loaded snapshot restarts adbd).

## Screen files

`dump` and `screenshot` write a file on the device with a random name (`/sdcard/deepqa-window-<hex>.xml`, `/sdcard/deepqa-screen-<hex>.png`), pull it with
the guarded `adb pull` into a random temporary name in `runs/<run>/evidence/android/`, rename it over the real name (a link or an old file there is replaced,
never written through) and read the dump back without following links; a pull that left nothing, or a read that fails, is exit 4 and remove the device file afterwards with a plain `adb shell rm -f` that is not guarded, because the file is the wrapper's own.

`dump --screen NAME` hands what it read back to `app_model.import_hierarchy` (a function call) and prints the counts instead of the dump: the model keeps the
resource ids, classes and flags of the screen and never a `text` or a `content-desc`, and deletes `evidence/android/ui-dump.xml` after a successful import (after a failed
one it stays). A dump that is kept, with or without `--screen`, is masked before it gets its name: uiautomator writes an attribute XML-escaped (`P&ss"w` is `P&amp;ss&quot;w`), so the dump
is parsed, every attribute value and text node is masked by value on its decoded text (the scope's role and target secrets, then the credential shapes) and the tree is
written back with proper escaping. A dump that cannot be parsed or masked is removed and the command exits 4. Only values of six characters or more are masked
(the masker's own rule, so that it never hides ordinary words): a shorter role value stays in the dump.

## Stopping

`down` first undoes what a traffic capture that was killed left (its marker `mobile/traffic/active.json`: the device's proxy, the reverse, the private folders here and on the host) and deletes the capture's CA ([traffic.md](traffic.md)); when that fails it exits 4 and keeps the device record, so it can be run again. Then it reads `/proc/<pid>/cmdline` first and acts only when it shows the emulator program started with `-avd deepqa` (on a host the same check runs there, in
the script that stops it, and the program name is matched as well as the AVD): it asks the console to quit (`adb emu kill`) and then signals the
process. A pid that is another process is left alone and its console is not asked to quit. When the host's answer to the start could not be read, the
run goes on with no pid and `down` finds the process by the AVD name on the host, with the same check on each one it finds. `down` stops the tunnel only
when its command line is the one `device.py` built. An adb server (here for `local-kvm`, on the host for `remote-kvm`) is stopped only when `up` can prove it started it (`adb_started` in `device.json`): on
this machine `adb start-server` says "daemon not running" or "daemon started successfully" when it started one; on the host `pgrep` found none before. Every infrastructure adb call names the serial of the record, never a constant. A leased machine is not deleted: `lease.py delete` does that.

## Maestro and API 35

Maestro's own documentation lists Android API 29, 30, 31, 33 and 34 as supported. The default image is API 35 (`--api 35`), and `--api 34`
selects the fallback image of `android-image-34`. Task 14 decides whether the default becomes 34.

## UNVERIFIED, for the live run (Task 14)

- Whether `emulator -accel-check` exits 0 only when KVM works, on the leased machine's image.
- Whether the emulator console answers through the forwarded adb server: `adb emu kill` and `adb emu avd snapshot save|load clean`. If it
  does not, `down` falls back to the process id and `reset` stays `pm clear`.
- Whether the command line of the running emulator process on the host shows `-avd deepqa` (the host's stop script needs it).
- Whether `adb reverse` made through the forwarded server lands on the host's adb server and so on the host's `-R` listener, and whether
  `adb install` and `pull` stream through the tunnel.
- Whether Maestro finds the device when its adb server is the forwarded port 5037 and no server runs here.
- Whether an API 35 image boots in about the 45 seconds a cold boot took on the leased machine, and whether Maestro runs on it.
- Whether `adb start-server` prints "daemon not running" / "daemon started successfully" on stdout or stderr, and nothing when a daemon answered (both streams are
  read), and whether `ss -ltn` lists `LISTEN` rows in the column layout the parser expects on the host's iproute2.
- The exact list of libraries the emulator needs on a host that was prepared by hand (the lease's setup script installs a list that worked).
