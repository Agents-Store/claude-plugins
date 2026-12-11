---
name: mobile-qa
description: "Android device of a deep QA run: start an emulator on a KVM machine, local or rented, reach the sandbox from it, run observe commands and reset the app. Use for 'test my Android app', 'start the emulator', 'run it on a device'."
---

# mobile-qa

The mobile surface of a deep QA run. This version carries the device: `scripts/device.py` starts an Android emulator, brings the
sandbox's ports to it, runs observe commands on it, resets the app and stops everything. The wrappers that drive the app (Maestro
flows, Monkey, static security, traffic) and the full instructions arrive with the rest of plan 4; until then the orchestrator
([deep-qa](../deep-qa/SKILL.md)) records the surface as skipped with that reason. iOS comes last.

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
