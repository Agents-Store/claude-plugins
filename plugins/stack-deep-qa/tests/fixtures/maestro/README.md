# Maestro fixtures

These files are the documented shapes of what Maestro 2.13.0 leaves behind (TOOLS 2.5), written by hand. They are **not recordings**: Task 14 of
plan 4 runs Maestro on a real emulator and replaces each file with the recorded one. The demo app is `com.example.shop`, the emulator `emulator-5554`.

| File | What it stands for |
|---|---|
| `report.xml` | the JUnit file of `--format junit --output`: one `testcase` per flow, a `status` attribute, a `failure` child for a failed one |
| `commands.json` | `commands.json` of the flow `checkout`: one entry per command, `command` (one key) and `metadata` (`status`, `sequenceNumber`, `error`) |
| `manifest.json` | `manifest.json` of the flow `checkout`: the index of its files |
| `crash-report.txt` | `logs/crash-report.txt` of a flow whose app crashed |
| `anr-report.txt` | `logs/anr-report.txt` of a flow whose app did not respond |
| `monkey-crash.txt` | the output of `adb shell monkey ...` (stdout and stderr together, `-v -v`) when the app crashed: the `// CRASH:` block with its stack, `** Monkey aborted due to error.`, the event count and the trailing `** System appears to have crashed` line (UNVERIFIED that Monkey prints it after an app crash) |
| `monkey-anr.txt` | the same when the app did not respond: the `// NOT RESPONDING:` block with its `ANR in` and `Reason:` lines |
| `monkey-clean.txt` | the same for a run that ended on its own: `Events injected: N` and `// Monkey finished` |
