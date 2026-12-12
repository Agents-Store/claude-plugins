---
name: mobile-qa
description: "Mobile device of a deep QA run: an Android emulator on a KVM machine, or an iOS simulator on a Mac over ssh; reach the sandbox from it, run observe commands, reset the app. Use for 'test my Android app', 'test my iOS app', 'start the emulator', 'run it on a device'."
---

# mobile-qa

The mobile surface of a deep QA run. This version carries the device, the build and the Maestro flows: `scripts/device.py` starts an Android emulator, brings the
sandbox's ports to it, runs observe commands on it, resets the app and stops everything; `scripts/build_app.py` makes the debug APK it runs; `scripts/maestro_cmd.py` installs it and runs
flows, and `scripts/mobile_results.py` turns their results into candidates; `scripts/monkey_cmd.py` runs Monkey with a seed and replays a candidate by it; `scripts/mobsec_cmd.py` reads an app without running it (mobsfscan, an offline MobSF, jadx); `scripts/traffic_cmd.py` captures the app's traffic through an allowlisted proxy and draws its API. The
full instructions arrive with the rest of plan 4; until then the orchestrator ([deep-qa](../deep-qa/SKILL.md)) records the surface as skipped with that reason. An iOS simulator on a Mac over ssh (`--backend mac-ssh`) is the
same device with its own build and Maestro on the Mac: [references/ios-mac.md](references/ios-mac.md).

## The device

```bash
RUN=<run id>
python3 skills/mobile-qa/scripts/device.py up --run "$RUN" --backend local-kvm
python3 skills/mobile-qa/scripts/device.py status --run "$RUN"
python3 skills/mobile-qa/scripts/device.py shell --run "$RUN" -- getprop ro.build.version.sdk
python3 skills/mobile-qa/scripts/device.py reset --run "$RUN"
python3 skills/mobile-qa/scripts/device.py down --run "$RUN"
```

- Every command that touches the app goes through `qa_guard.py run --target app:<package> --surface android`; the class of an adb
  command comes from the guard's own table. `shell` takes observe commands only.
- Starting the emulator, the tunnel and `adb reverse` are the run's infrastructure and are not guarded.
- The emulator never runs on the machine of the agent unless it is `local-kvm`; the rented machines are made and deleted by
  [lease.py](../deep-qa/references/leases.md), and `down` does not delete one.
- [references/backends.md](references/backends.md) names what each backend needs, [references/android-emulator.md](references/android-emulator.md)
  the emulator's flags, the ports and what is still unverified.
- `--backend mac-ssh` boots an existing iPhone simulator on the Mac in `DEEP_QA_MAC_SSH` (or a Mac lease) and forwards the published sandbox ports with one `ssh -N -R`; the commands on the app are
  `qa_guard.py run --surface ios` around `ssh ... /bin/sh -c '<xcrun simctl ...>'` (the guard reads `xcrun simctl` by its subcommand). `screenshot`, `launch` and `reset` work on it; `shell` and `dump` do not.
  `build_app.py build-ios-simulator` builds on the Mac, `maestro_cmd.py test --where mac` runs Maestro there, and `mobsec_cmd.py mobsf --ipa` reads the `.ipa` it makes ([references/ios-mac.md](references/ios-mac.md)).

## The app

```bash
python3 skills/mobile-qa/scripts/build_app.py preflight --run "$RUN"
python3 skills/mobile-qa/scripts/build_app.py build-android-debug --run "$RUN"
```

- `build-android-debug` builds `git archive HEAD` in a temporary copy (Expo, React Native, Flutter or a native Gradle project), checks that the
  package of the APK is the scope's app, and writes `runs/<run>/mobile/app.apk` and `build.json`. It installs nothing and accepts no licence.
- A local build runs the project's own code as the user. A repository you do not trust is built on a lease (`--where lease:ID`); a debug build that
  needs a secret is built by the user and passed in with `--apk`. [references/building.md](references/building.md) has the steps, the environment
  the build sees, the exit codes and what is still unverified.

## The flows

```bash
python3 skills/mobile-qa/scripts/maestro_cmd.py install --run "$RUN"
python3 skills/mobile-qa/scripts/maestro_cmd.py test --run "$RUN" --flow flows/login.yaml
python3 skills/mobile-qa/scripts/mobile_results.py candidates --run "$RUN" --dir ".deep-qa/runs/$RUN/mobile/maestro/1"
```

- `install` reads the package of the APK again and installs it only when it is the scope's app. `test` reads every flow first (a closed list of commands; no script, no `*WithAI`, no
  `${...}` but a role variable) and runs the pinned Maestro through the guard; a failed assertion becomes a `MOB-` candidate and is never healed.
  [references/maestro.md](references/maestro.md) has the rules, the environment, the evidence and what is still unverified.

## Monkey

```bash
python3 skills/mobile-qa/scripts/monkey_cmd.py run --run "$RUN" --seed 1234 --count 500
python3 skills/mobile-qa/scripts/monkey_cmd.py replay --run "$RUN" --candidate MOB-0a1b2c3d
```

- `run` is Monkey restricted to the app's package (`-p`), at class `active-scan` through the guard: at most 5000 events and a throttle of at least `max(200, ceil(1000 / rps))` ms of the
  scope's rate. A crash, a hang or a native crash of the app's own process becomes a level 1 `MOB-` candidate; a crash of another process is ignored, and a lost emulator is a failed run.
- `replay` prints one document, `{"steps": [...]}`: the reset of the app and then the same run, to be run in order, from the candidate's own evidence and never from an argument. Two of three replays with the same
  signature confirm a candidate (`monkey_cmd.verdict`); a replay that does not crash is "not reproduced", never "fixed". [references/monkey.md](references/monkey.md) has the rules, the pipe that
  runs the pair and what is still unverified.

## Static security

```bash
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsfscan --run "$RUN"
python3 skills/mobile-qa/scripts/mobsec_cmd.py jadx --run "$RUN" --apk app/build/outputs/apk/debug/app-debug.apk
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsf --run "$RUN" --apk app/build/outputs/apk/debug/app-debug.apk
python3 skills/security-qa/scripts/static_import.py candidates --run "$RUN"
```

- No device, no target, no scope: each tool runs in a container with `--network none` (MobSF on an internal network with no route out, reached only through
  the run's publisher), read-only mounts and the run label. `--apk` and `--ipa` are files inside the project with those extensions; the tool reads a staged copy.
- What each tool reports is the app's text: it is read bounded, masked by value and by shape on its decoded text, and kept as evidence in a closed shape
  (MobSF's strings, URLs and the secrets it found are dropped). A secret value is never in a candidate. The candidates are `SEC-` with oracle `sast`; the
  [triager](../../agents/triager.md) rules on them. [references/mobile-security.md](references/mobile-security.md) has the commands, the networks, the
  limits, the cleanup and what is still unverified.

## Traffic

```bash
python3 skills/mobile-qa/scripts/traffic_cmd.py ca-install --run "$RUN"
python3 skills/mobile-qa/scripts/traffic_cmd.py capture --run "$RUN" --seconds 120 --flow flows/login.yaml
python3 skills/mobile-qa/scripts/traffic_cmd.py openapi --run "$RUN"
```

- `ca-install` puts a CA of the run into the emulator's system trust store (`adb root`, a `google_apis` image) and verifies it through the proxy; a failure is a failed note that says to use the API 34 image.
- `capture` runs the pinned `mitmdump` where the emulator runs (this machine, or the host), on that machine's loopback address, through the guard at class `observe`. The device reaches it
  through `adb reverse` and the global proxy `127.0.0.1:P`; the addon kills a connection to anything but the app's `backends` and the scope's `third_party` origins. The proxy setting is cleared and the raw
  flows are deleted on every path; `runs/<run>/api/device.har` has no body and no credential. An app that pins its certificates is reported as pinned and claims nothing.
- `openapi` draws an OpenAPI draft from that file (`api_cmd.py har2openapi`) and puts its operations into the app model (`app_model.py import-har`): the app's API joins the api surface and the role matrix.
  [references/traffic.md](references/traffic.md) has the rules and what is still unverified.
