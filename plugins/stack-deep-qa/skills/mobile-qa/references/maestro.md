# Maestro flows

`maestro_cmd.py` (`scripts/maestro_cmd.py`) installs the run's APK on its device, reads a flow and runs it with the pinned Maestro. `mobile_results.py`
turns what the run left behind into `MOB-` finding candidates. A passing flow gives no finding. A failed assertion is a candidate, never a healed one:
the agent may adjust a locator or a wait in a flow, and the assertion stays as it is.

```bash
RUN=<run id>
python3 skills/mobile-qa/scripts/maestro_cmd.py install --run "$RUN"
python3 skills/mobile-qa/scripts/maestro_cmd.py check --run "$RUN" --flow flows/login.yaml
python3 skills/mobile-qa/scripts/maestro_cmd.py test --run "$RUN" --flow flows/login.yaml
python3 skills/mobile-qa/scripts/maestro_cmd.py test --run "$RUN" --flow flows --include-tags smoke --role alice
python3 skills/mobile-qa/scripts/mobile_results.py candidates --run "$RUN" --dir ".deep-qa/runs/$RUN/mobile/maestro/1"
```

Every command that touches the app goes through `qa_guard.py run --target app:<package> --surface android --class <class>`. `--dry-run` (on `install` and
`test`) prints the guarded commands and runs none; every one of them passes the real gate of the guard.

## Install

`install` reads the package of the APK again with `build_app.package_of` and runs `adb -s <serial> install -r -t <file>` (class `mutate`, never `-g`).

- Another package than the scope's app is exit 4 and nothing is installed.
- The default APK is `runs/<run>/mobile/app.apk`; its sha256 must be the one `mobile/build.json` holds, or the command exits 5. `--apk PATH` is read the way
  `build_app.py` reads it (a file inside the project, not a link, not in the state folder) and goes through the same package check.
- What is installed is a private copy of the file that was read and checked, removed afterwards: the file cannot change between the check and the install.

## What a flow may do

A flow is a header, `---`, and its commands. `check` (and `test`, before it runs anything) reads the file through the pinned `yq`, as two YAML documents, and
refuses everything outside this list.

- The header holds `appId`, `name`, and optionally `tags`, `properties` and `env`. `appId` is the scope's Android app. `name` is the file's stem
  (`login.yaml` is `name: login`; the stem is lower-case letters, digits, `.`, `_` and `-`), because the JUnit report names a flow by it. Hooks (`onFlowStart`,
  `onFlowComplete`) and anything else are refused.
- The commands: `launchApp`, `stopApp`, `killApp`, `clearState`, `tapOn`, `doubleTapOn`, `longPressOn`, `inputText`, `inputRandomText`, `inputRandomNumber`,
  `inputRandomEmail`, `inputRandomPersonName`, `eraseText`, `hideKeyboard`, `pressKey`, `back`, `scroll`, `scrollUntilVisible`, `swipe`, `assertVisible`,
  `assertNotVisible`, `takeScreenshot`, `waitForAnimationToEnd`, `extendedWaitUntil`, `openLink`, `runFlow`, `repeat` and `retry`. Nothing else.
- Refused, whatever the spelling: `runScript` and `evalScript` (they run JavaScript on this machine), every `*WithAI` command and `--analyze` (they send
  screenshots to a cloud), an `appId` of another app in `launchApp`, `stopApp`, `killApp` or `clearState`, an `openLink` that is neither an http(s) URL of a scope
  target nor a deep link of the app's own manifest (a custom scheme that a deep-link intent filter of the scope's app declares, and that filter's host where
  it names one, from the manifest `app_model.py import-android-manifest` put in the app model; with no manifest imported a custom scheme is refused, and
  `intent:`, `market:`, `tel:`, `sms:`, `mailto:`, `file:`, `content:` and `javascript:` are always refused, and so is any `http`, `https` or `ftp` link that is not
  written `scheme://host` or that the scope does not cover, whatever a filter declares), a `takeScreenshot` that names a path, a `when` or `while` condition with a
  `true:` expression, and a folder with a `config.yaml`.
- `runFlow` (or `file:` of `repeat` and `retry`) names a plain relative `.yaml` or `.yml` file inside the folder of the flow, links followed. That file is read and judged
  like the flow itself, and so are the files it runs, up to 50 files and 2000 commands.
- A flow and every subflow is read once, as a regular file (a link, on the file or on the way, is refused; a folder with a `.yaml` or `.yml` entry that is not a regular file is exit 4),
  checked, and written with the same layout into `<out>/flows/` (mode 0700). Maestro runs that copy, so an edit or a new link made after the check changes nothing, and a copy that
  differs from what was read is exit 5. `commands:` is a key of `runFlow`, `repeat` and `retry` only; any other command with it is refused.
- A `${...}` is allowed only as a role variable, `${MAESTRO_<NAME>}`. Any other `${...}` is a JavaScript expression that Maestro would evaluate here, and is refused
  in every string of the flow.

## Roles and secrets

`--role NAME` passes the values of one role of `scope.yml` to the flows. Each field of the role but `name` becomes a variable: a role with `username` and
`password` gives `MAESTRO_USERNAME` and `MAESTRO_PASSWORD`, and a flow types it with `inputText: ${MAESTRO_PASSWORD}`. The values are read from the variables the
scope names and reach Maestro only through its environment: never `-e` (a value in the command line), never a file of the project. A role field named like one of
Maestro's own switches (`cli_*`, `disable_*`, `driver_*`) is refused.

A flow that puts a role variable into `inputText` has typed a role value. Its screenshots cannot be scrubbed by text, so none is kept: `maestro_cmd.py test`
writes `typed.json` next to the report, and `mobile_results.py` keeps images only for a flow the file lists as clean (no file means no image). After the run every picture and recording (png, jpg, jpeg, gif, webp, mp4, mov) under `artifacts/` of a flow that typed a role value is deleted, and so is every one under `debug/` when any flow typed one;
with no `typed.json` all of them go. Everything else
Maestro wrote is cleaned of the role and target values after the run, and the run's output is masked before it is written.

## The Maestro process

The pinned `maestro` of `tools.lock.json` runs on the machine of the agent, with the pinned JDK 17, on the device of `device.json`: `maestro --device <serial>
test --format junit --output <out>/report.xml --test-output-dir <out>/artifacts --debug-output <out>/debug <flow>`. The global `--device` goes before `test`. The
installer script is never run and Maestro never updates itself.

Its environment is an allow-list: `PATH`, `HOME`, `LANG`, `LC_ALL` and `TMPDIR` of the caller, `JAVA_HOME`, the role's `MAESTRO_<NAME>` variables and the telemetry
switches `DO_NOT_TRACK=1`, `MAESTRO_CLI_NO_ANALYTICS=1` (any value, even `false`, switches the analytics off: never write `0` or `false`),
`MAESTRO_DISABLE_UPDATE_CHECK=true` and `MAESTRO_CLI_ANALYSIS_NOTIFICATION_DISABLED=true`. The adb server variables are dropped, so nothing points Maestro at another
server or device. On `remote-kvm` Maestro reaches the device through the forwarded adb server of the run, and the command refuses to start when the tunnel is gone.

A run writes `runs/<run>/mobile/maestro/<n>/` (mode 0700): `report.xml`, `artifacts/`, `debug/`, `typed.json`, `run.log` (masked), `logcat.txt` (masked, the last 4 MB of
`adb logcat -d`, taken through the guard at class `observe`) and a ledger note of the scanner `maestro`. Maestro exits 1 when a flow fails: that is a run that ran. A
driver that did not start is a failed run with the hint `try an API 34 emulator: device.py up --api 34` (the note carries `hint: driver-start`, and the report shows the
hint in its own language); it is never a finding.

## Results

`mobile_results.py candidates` reads one output folder and writes `candidates/mobile-<n>.json` (`{candidates, skipped, files, over_limit, other}`). A candidate id is `MOB-`
and 8 hex digits of the sha256 of `android|screen|oracle|signature`; Maestro names no screen, so the screen is the flow's name (`app` for a fatal exception of the logcat).

| Oracle | Level | From |
|---|---|---|
| `maestro-assertion` | 2 | a failed case of `report.xml` whose failing step in `commands.json` is an assertion, or whose message is `Assertion is false: ...` |
| `crash` | 1 | `logs/crash-report.txt` of a flow |
| `anr` | 1 | `logs/anr-report.txt` of a flow |
| `logcat-fatal` | 1 | a `FATAL EXCEPTION` in `logcat.txt` of a process of the app that started after the first start of the app in the capture (the clean start); another app's process and a crash before that start do not count |

A flow that failed on anything else (an element that was not found, a timeout) is a locator or a wait, listed under `other` and never a candidate. The evidence of a candidate is
`evidence/android/<sig16>.json` (the failing step with its index, the command and its arguments, and a masked excerpt of at most 2 KB) and the screenshot of the failing step
when the flow typed no role value. The importer reads only files that are plain and not links, with strict limits (4 MB of XML, 12 levels, 5000 cases, no `<!DOCTYPE` or `<!ENTITY`),
and replaces invalid UTF-8. `mobile_results.passed_flows(report.xml)` lists the names of the flows that passed, which are their files' stems.

## Unverified

Fixtures under `tests/fixtures/maestro/` are the documented shapes of Maestro 2.13.0's files, not recordings. Task 14 runs them live and replaces them. What it must settle:

- Whether Maestro 2.13.0 exposes the shell variables `MAESTRO_<NAME>` to a flow as `${MAESTRO_<NAME>}`. If it does not, the fallback is a mode-0600 copy of the flow with the values written
  in, removed after the run, with the same rule for images.
- Whether Maestro reaches the device through the forwarded adb server on `remote-kvm`, and whether it runs on an API 35 emulator at all (its documentation lists 29 to 34).
- The real shape of `manifest.json`, `commands.json` and the JUnit file (the `status` values, where a failure's text sits), and the exact message of a driver that did not start.
- The names of the files under `logs/` and `screenshots/`, and whether a flow's folder is named by its `name` or by its file.
