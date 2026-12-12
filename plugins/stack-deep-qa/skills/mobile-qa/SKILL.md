---
name: mobile-qa
description: "Android device of a deep QA run: start an emulator on a KVM machine, local or rented, reach the sandbox from it, run observe commands and reset the app. Use for 'test my Android app', 'start the emulator', 'run it on a device'."
---

# mobile-qa

The mobile surface of a deep QA run. This version carries the device, the build and the Maestro flows: `scripts/device.py` starts an Android emulator, brings the
sandbox's ports to it, runs observe commands on it, resets the app and stops everything; `scripts/build_app.py` makes the debug APK it runs; `scripts/maestro_cmd.py` installs it and runs
flows, and `scripts/mobile_results.py` turns their results into candidates. The other wrappers that drive the app (Monkey, static security, traffic) and the full instructions arrive with the
rest of plan 4; until then the orchestrator ([deep-qa](../deep-qa/SKILL.md)) records the surface as skipped with that reason. iOS comes last.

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
