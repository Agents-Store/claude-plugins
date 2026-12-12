# iOS simulator on a Mac (`mac-ssh`)

`device.py up --backend mac-ssh` boots an iOS simulator on a Mac reached over ssh and gives it the sandbox's ports. Everything in this chapter is
written against documented behaviour and the facts of one probe of a Mac (2026-12-12: macOS 26.3.1 arm64, Xcode 26.1.1 installed as
`/Applications/Xcode_<version>.app` with `xcode-select -p` naming the default, runtimes iOS 26.0, 26.1 and 26.2, 25 iPhone simulators available, no password
for `sudo`, Node, npm, CocoaPods, Homebrew and git present, Java, Maestro and Flutter absent). Nothing here has run against a Mac yet: the list of what a first live
session must check is at the end, and the unit tests use the documented shapes in `tests/fixtures/ios/`.

## The Mac

The Mac is a host like the host of `remote-kvm`, with the same ssh model (`kvm.Host`): it comes from `DEEP_QA_MAC_SSH` (a name of your ssh configuration or `login@host`,
never a bare IP address) or from a Mac lease record (`--lease ID`, reached through an alias in a run-private ssh configuration, so that no address is on a command line the guard
reads; `down` removes that file). The same shared ssh options apply (`sshopts.py`), your configuration for `DEEP_QA_MAC_SSH` may not forward ports or run a local command, and the
host, the address and the login are never printed, written to a file of the run or put in the ledger. `device.py` does not rent, prepare or delete the Mac; `down` never deletes a leased one. A Mac is rented, prepared and deleted by
`lease.py` (below).

### A leased Mac

A Mac for the tests comes from a lease: `lease.py create --kind namespace-macos --run "$RUN" --shape 6x14 --minutes 90` (a Namespace macOS instance, billed per minute, USD per minute 0.06 prepaid / 0.09 overage for `6x14`
on 2026-12-12; the consent shows the total at the overage price) or `--kind apple-silicon` (a Scaleway Mac mini, with Apple's 24 hour minimum). Both are described in [leases.md](../../deep-qa/references/leases.md), with the
deadline (the server's own `--duration` for Namespace) and the prerequisites: `nsc` on `PATH` and either `nsc login` or a token file named by `NSC_TOKEN_FILE`, made with `nsc token create --user` and instance grants.

```bash
# --yes is the human's consent to the price; delete right after the tests
python3 skills/deep-qa/scripts/lease.py create --kind namespace-macos --run "$RUN" --shape 6x14 --minutes 90 --yes
python3 skills/deep-qa/scripts/lease.py prepare --run "$RUN" --lease "$LEASE" --surface ios
python3 skills/mobile-qa/scripts/device.py up --run "$RUN" --backend mac-ssh --lease "$LEASE"
python3 skills/deep-qa/scripts/lease.py delete --lease "$LEASE"
```

`prepare` runs `assets/lease/prepare-macos.sh`: the Xcode licence and first launch (`sudo -n` on a Namespace Mac; a Scaleway Mac's password goes to `sudo -S` on standard input only), and `xcodebuild -downloadPlatform iOS` **unless an iOS
runtime is present** (it says so when it skips), then the pinned darwin-arm64 JDK and Maestro. A Namespace Mac is reached through its gateway: a `ProxyCommand` hop that `kvm.Host` carries in the run-private ssh configuration (`HostKeyAlias`,
`ProxyCommand`; the instance id, the cluster and every path are validated), and the simulator's `-R` tunnel goes through the Mac's own sshd behind it. Namespace bills per minute; make sure your use fits Apple's macOS licence.

The login shell of a Mac is zsh, where an unquoted `$VAR` is not split into words. So nothing relies on word splitting:

- a command is one list of words, each quoted for `/bin/sh` and sent as `/bin/sh -c '<line>'` (the login shell sees three words and one quoted string);
- a script of several lines is sent as `/bin/bash -s` with the text on standard input;
- a path on the Mac is relative to the login's home (the folder an ssh command starts in), so the login's name is never on a command line.

Anything the Mac's own preparation needs as root (`xcodebuild -runFirstLaunch`) goes through `macssh.remote_sudo`: the password is `DEEP_QA_MAC_SUDO_PASSWORD`, sent on standard input only (`sudo -S -p ''`), never in an argument or a
file; unset means `sudo -n`, which fails at once if the Mac asks (the Mac probed on 2026-12-12 asks for none).

`doctor.py --probe` adds the row `mac_ios`: it runs `xcrun simctl list devices available -j` on the Mac and reports only how many iOS runtimes and iPhone simulators it saw. The
`ios` capability lists `mac-ssh` only when `DEEP_QA_MAC_SSH` is set and that row has not failed.

## The simulator

```bash
RUN=<run id>
python3 skills/mobile-qa/scripts/device.py up --run "$RUN" --backend mac-ssh
python3 skills/mobile-qa/scripts/device.py status --run "$RUN"
python3 skills/mobile-qa/scripts/device.py screenshot --run "$RUN" --out ".deep-qa/runs/$RUN/evidence/ios/home.png"
python3 skills/mobile-qa/scripts/device.py launch --run "$RUN"
python3 skills/mobile-qa/scripts/device.py reset --run "$RUN"
python3 skills/mobile-qa/scripts/device.py down --run "$RUN"
```

- `up` lists the simulators (`simctl list devices available -j`), takes an existing iPhone of the newest iOS runtime that is shut down (the plain model of the highest number first),
  boots it and waits for it (`simctl boot`, `simctl bootstatus -b`), then opens one `ssh -N` with an `-R 127.0.0.1:P:127.0.0.1:P` for each published sandbox port P. The simulator shares the
  Mac's network, so `localhost` on it is the Mac: there is no `adb reverse`, no adb server and no `-L`. Each port must listen on the Mac's loopback address only (`netstat -an -p tcp`);
  sshd's `GatewayPorts` makes it listen on every address, and then `up` tears the tunnel down, shuts the simulator down and exits 4.
- Nothing is created: no `simctl create` (UNVERIFIED), and a Mac without an iOS runtime, or without an iPhone for it, or whose iPhones are all booted by someone else, is a refusal that names the
  step that fixes it (`xcodebuild -downloadPlatform iOS`, a step of the Mac's preparation that this wrapper never runs).
- `device.json` of a simulator has `backend` `mac-ssh`, no `serial` and no `adb_server`, `udid` (the simulator), `api` (the iOS major version) and `app` (the bundle id of the scope's iOS
  app target, `platform: ios`); `ssh` says where the Mac comes from, never the Mac.
- `screenshot`, `launch` and `reset` act on the app and go through the guard: `qa_guard.py run --target app:<bundle id> --surface ios --class <class> -- ssh ... /bin/sh -c '<xcrun simctl ...>'`.
  The class is the guard's own reading of the `xcrun simctl` command (below), so the wrapper and the gate always agree. `reset` terminates the app and uninstalls it (the data goes with it);
  install it again with `maestro_cmd.py install`. `shell` and `dump` are Android's and exit 2.
- Booting, shutting down, the tunnel and the listener check are the run's infrastructure and are not guarded. `down` shuts the simulator down, stops the tunnel and removes `deepqa-ios-<run>` and
  `deepqa-maestro-<run>-*` from the Mac.

### The guard's table for `xcrun`

| Class | `xcrun` forms |
|---|---|
| `observe` | no word; `simctl list` with only `devices`, `runtimes`, `devicetypes`, `pairs`, `available`, `booted`, `shutdown`, `-j`, `--json`, `-v`, `-e` and UDIDs; `simctl bootstatus UDID` (also `-d`); `simctl io UDID screenshot [--type=T] FILE` |
| `mutate` | `simctl install`, `launch`, `openurl`, `terminate`, `uninstall`, `keychain`, `boot`, `shutdown` and every other subcommand nobody listed; `bootstatus UDID -b` (it boots the device); a simulator named by anything but its UDID (`booted`, `all`, a name); every other program run through `xcrun`; any word cut at a shell metacharacter |

`simctl_argv` (`macssh.py`) builds only the forms of a closed list of subcommands and refuses a missing, `booted`, `all` or name simulator: every call names the UDID. The hook asks, in a
project under test, about an `xcrun` that is not run through the guard, as it does about `adb`.

## The app

```bash
python3 skills/mobile-qa/scripts/build_app.py build-ios-simulator --run "$RUN"
python3 skills/mobile-qa/scripts/build_app.py build-ios-simulator --run "$RUN" --where mac:LEASE_ID --scheme Shop
python3 skills/mobile-qa/scripts/maestro_cmd.py install --run "$RUN"
```

- Xcode needs a Mac, so the build runs there and nowhere else. `--where mac` (the default) is the Mac of the run's iOS device, else `DEEP_QA_MAC_SSH`; `mac:ID` is a Mac lease of the run.
- `git archive HEAD | ssh mac tar -x` puts the tracked files only into `deepqa-build-<run>` on the Mac (`.deep-qa` is removed from the copy first); the owner's tree is never built in, and the folder
  is removed afterwards, on a failure too.

| Framework (from `detect.py --write`) | Steps, in the copy on the Mac |
|---|---|
| `expo` | `npm ci --ignore-scripts`, the project's own `node_modules/.bin/expo prebuild --platform ios --no-install`, `pod install` in `ios/`, `xcodebuild` |
| `react-native` | `npm ci --ignore-scripts`, `pod install` in `ios/`, `xcodebuild` |
| `flutter` | `flutter --suppress-analytics build ios --simulator` (Flutter is not pinned: install it on the Mac) |
| native iOS | `pod install` when the project has a Podfile, `xcodebuild` |

- `xcodebuild -workspace W -scheme S -configuration Debug -sdk iphonesimulator -derivedDataPath deepqa-derived CODE_SIGNING_ALLOWED=NO` (`-project` when there is no workspace). The workspace is the
  one `.xcworkspace` of the folder (`Pods.xcworkspace` never counts), the scheme is its name unless `--scheme` says otherwise. Each step runs under `env -i` with an allow-listed environment
  (`CI=1`, `EXPO_NO_TELEMETRY=1`, `DO_NOT_TRACK=1`, `COCOAPODS_DISABLE_STATS=true`, a UTF-8 locale); no `SCW_*` and no `DEEP_QA_*` reach it. macOS has no `timeout`: the limit is `perl`'s alarm
  (`npm ci` 20 minutes, the prebuild 10, `pod install` 30, `xcodebuild` and Flutter 60), and a step that ran its whole limit also has what it started stopped by the folder's exact name; exit 124.
- The `.app` is found by glob under `Build/Products/Debug-iphonesimulator/` (Flutter: `build/ios/iphonesimulator/`) and must be exactly one. Its `CFBundleIdentifier` is read with `plutil` on the Mac and
  again with `plistlib` on the fetched `.ipa`: it must equal the scope's iOS app, or the command exits 4 and writes nothing.
- `runs/<run>/mobile/app.ipa` is the `.app` zipped as `Payload/<App>.app` (for MobSF), compared by sha256 with the Mac's own `shasum` (a mismatch is exit 5); `ios-build.json` records the bundle id,
  the framework, `where`, `dirty` and `app_on_mac` (`deepqa-ios-<run>/<App>.app`, relative to the login's home: the `.app` that `install` puts on the simulator). No host, address or login is written.
- `maestro_cmd.py install` reads the bundle id of that `.app` again on the Mac and runs `simctl install` only when it is the device's app (exit 4 otherwise); `--apk` is refused.

## The flows

```bash
python3 skills/mobile-qa/scripts/maestro_cmd.py test --run "$RUN" --flow flows/login.yaml --where mac
```

- On a simulator Maestro runs on the Mac against the simulator's UDID: `maestro --device <udid> test --format junit --output ... --test-output-dir ... --debug-output ... FLOW`, the pinned
  darwin-arm64 build under `~/.cache/deep-qa/tools` with the pinned JDK 17 (`provision.py install --tool temurin-jdk` and `--tool maestro` on the Mac; the lock pins both for `darwin-arm64` by URL and sha256).
- The flows are read and checked here first, exactly as for Android (the same closed list of commands, no script, no `*WithAI`, `appId` is the scope's app); the checked private copy is shipped to
  `deepqa-maestro-<run>-<n>` on the Mac (mode 0700). A custom-scheme `openLink` is refused on iOS: no Info.plist is imported into the app model, so no deep link can be judged.
- A role's values reach Maestro only through `env.sh` in that folder (written from standard input under `umask 077`, sourced by the run, never on a command line); the folder is removed whatever
  happens, and the report and the artifacts are fetched back as a tar, cut on the Mac at the size limit (`head -c`) and unpacked by `macssh.safe_untar` (regular files and folders only, no link, bounded) into a new folder that joins the run's only when the whole tar was good: an oversized, empty, truncated or damaged tar is a failed run whose warning names the check, and keeps nothing. A flow that typed a role value keeps no image.
- The results are the same files as on Android (`report.xml`, `artifacts/`), so `mobile_results.py candidates` reads them; a run on a simulator is the surface `ios` and its candidate ids and evidence
  (`evidence/ios/`) are its own. A driver that never started is a failed run with a hint, never a finding. The device-lost marker and the logcat capture are Android's.

## Static iOS

```bash
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsfscan --run "$RUN"
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsf --run "$RUN" --ipa .deep-qa/runs/$RUN/mobile/app.ipa
```

- `mobsfscan` reads the project's source (Swift, Objective-C, the Info.plist) and needs no Mac. `mobsf --ipa FILE` takes an `.ipa`: it must hold exactly one `Payload/<App>.app/Info.plist` (read, never
  unpacked) and, when the scope names an iOS app, be that app (exit 4 otherwise). MobSF's static analysis of an `.ipa` runs on Linux in the offline container; whether it accepts a simulator build is
  UNVERIFIED.

## The first live session (plan 4 task 16)

Each item is a named live check; the code carries the documented behaviour and the fallback in the second column.

| Item | Fallback |
|---|---|
| `simctl install` and `simctl io screenshot` take a path relative to the ssh command's folder | an absolute path read from the Mac once per run (it names the login: the guard's ledger would hold it) |
| `bsdtar` of macOS takes `--no-same-owner` and `--exclude` as used | `-o`, and a list of names instead of `--exclude` |
| `xcodebuild` finds the scheme named like the workspace (Expo and React Native), and `-sdk iphonesimulator` alone builds a simulator `.app` | `--scheme`, and `-destination 'generic/platform=iOS Simulator'` (documented for `platform=iOS Simulator,name=...` only) |
| `expo prebuild --no-install` leaves the `ios/` folder for `pod install`, and does not delete files that the copy needs | `--no-clean` is not used: the copy is always new |
| Maestro's iOS driver builds and runs over bare ssh, with no GUI session (Maestro 2.12.0 notes that Xcode 27 ships without Simulator.app) | a logged-in session on the Mac (VNC or autologin) and a LaunchAgent |
| the iOS driver of Maestro is left on the simulator after a run (Android's two packages are force-stopped) | `simctl terminate` of its bundle id, once it is known |
| `simctl bootstatus -b` after `simctl boot` returns in about 20 s on a Mac with a warm runtime; `perl -e 'alarm shift; exec @ARGV'` kills only its own child | a longer `BOOT_TIMEOUT_S`; `pkill` by the build folder's name |
| a Mac behind a gateway that refuses `-R` (the `-R` tunnel is the only way the sandbox reaches the simulator) | a gateway lease adds `ProxyCommand` through `Host.alias_extra` (Task 16); without a way to forward, a sandbox on this machine cannot be reached from that Mac |
| `netstat -an -p tcp` lists the `-R` listeners the way `parse_listeners` reads them | `lsof -nP -iTCP -sTCP:LISTEN` |
| MobSF takes a simulator build as an `.ipa` | a device build is not possible without signing: report "not supported" |
