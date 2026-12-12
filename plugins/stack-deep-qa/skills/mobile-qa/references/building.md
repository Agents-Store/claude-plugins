# Building the debug APK

`build_app.py` (`scripts/build_app.py`) turns the project into the debug APK that the device runs. It does nothing else: it never installs the
APK on a device (the Maestro wrapper does that, and it reads the package again with the same `package_of`), and it never installs, downloads or
accepts anything for the toolchain.

```bash
RUN=<run id>
python3 skills/mobile-qa/scripts/build_app.py preflight --run "$RUN"
python3 skills/mobile-qa/scripts/build_app.py build-android-debug --run "$RUN"
python3 skills/mobile-qa/scripts/build_app.py build-android-debug --run "$RUN" --where lease:LEASE_ID
python3 skills/mobile-qa/scripts/build_app.py build-android-debug --run "$RUN" --apk path/inside/the/project/app-debug.apk
```

`--app TARGET_ID` goes with every command when the scope has several Android app targets, with the same meaning as in `device.py`; when the run
already has a device (`device.json`), its app decides and a different `--app` is exit 2.

## What it writes

`runs/<run>/mobile/app.apk` and `runs/<run>/mobile/build.json`, and only when the package of the APK, read with `aapt2 dump badging`, is the scope's
app. Anything else exits 4 and writes nothing.

```json
{"schema": "deep-qa/build@1", "apk": "mobile/app.apk", "sha256": "...", "package": "com.example.shop", "framework": "expo",
 "where": "local", "dirty": false, "sdk": "pinned", "jdk": "pinned", "node": "user", "warnings": []}
```

`where` is `local`, `lease:<id>` or `supplied` (`--apk`). `dirty` is true when `git status --porcelain` lists anything but `.deep-qa`: the build is of
`git archive HEAD`, so uncommitted changes are not in it. `sdk`, `jdk` and `node` (only when a Node step ran) are each `user` or `pinned`, never a path. Flutter adds `flutter_version`. `warnings` holds
the preflight's warnings and the Gradle wrapper warning. No host, address, login or path of a lease is ever written.

## The copy, and what runs in it

The owner's tree is never built in. `git archive HEAD` is extracted into a new mode-0700 folder under `TMPDIR` (outside the project), `.deep-qa` is
removed from it before any step, and the folder is removed afterwards, on a failure too. `expo prebuild` deletes and recreates `android/` and
`ios/`: that happens in the copy only. git runs with `-c core.fsmonitor=false`.

| Framework (from `detect.py --write`) | Steps, in the copy |
|---|---|
| `expo` | `npm ci --ignore-scripts`, `node_modules/.bin/expo prebuild --platform android --no-install` (the project's own `expo`, never `npx`), `./gradlew assembleDebug` in `android/` |
| `react-native` | `npm ci --ignore-scripts`, `./gradlew assembleDebug` in `android/` |
| `flutter` | `flutter --suppress-analytics build apk --debug`, with the `flutter` on `PATH` (not pinned; its version is recorded) |
| native Android | `./gradlew assembleDebug` where the project's `gradlew` is |

Every Gradle run gets `--no-daemon` and `-Pandroid.builder.sdkDownload=false` (Flutter's through `GRADLE_OPTS` and
`ORG_GRADLE_PROJECT_android.builder.sdkDownload=false`), so Gradle cannot fetch SDK packages. `sdkmanager` and `android` are never run; the
preflight only checks that `cmdline-tools/latest/bin/sdkmanager` exists. The APK is found by glob (`android/app/build/outputs/apk/debug/*.apk`,
`build/app/outputs/flutter-apk/*debug.apk`, `<module>/build/outputs/apk/debug/*.apk`) and there must be exactly one.

Flutter's telemetry is switched off for the run only: every Flutter call gets `--suppress-analytics` (the version probe too) and every Flutter step gets
`FLUTTER_SUPPRESS_ANALYTICS=true`, locally and on a lease. The persistent `flutter --disable-analytics` is never used, because it writes the user's own settings.

The time limits are this plugin's: `npm ci` 20 minutes, the prebuild 10, Gradle or Flutter 60. A step past its limit is stopped with its own process
group and nothing else, and the command exits 124. The clock decides, not the exit code: a step that ran its whole limit timed out (on a lease, `timeout -k` may
end it with 137 after the limit, which is still a timeout); a step that dies by a signal before its limit (137 from an out-of-memory kill, or any other 128+n) is
exit 4, "killed (out of memory or stopped)", with the step's name. The preflight wants 10 GiB free on the filesystem of the build folder (TOOLS names no figure).

## The environment is an allow-list

A step sees `PATH`, `HOME`, `LANG`, `LC_ALL`, `TMPDIR`, `JAVA_HOME`, `ANDROID_HOME`, `ANDROID_SDK_ROOT` and `GRADLE_USER_HOME` (those that are set) and `CI=1`,
`EXPO_NO_TELEMETRY=1`, `DO_NOT_TRACK=1`, `GRADLE_OPTS=-Dorg.gradle.daemon=false` and the Gradle property above. Nothing else: no `SCW_*`, no
`DEEP_QA_*`, no token of the user's shell. A debug build that needs a secret (a signing key, a registry token) is therefore built by the user and
passed in with `--apk`.

## Local or on a lease

A local build runs the project's own code (its npm install and Gradle scripts, with the network open) as the user, with the user's files. A
repository you do not trust is built on a lease: `--where lease:ID` ships `git archive HEAD` over ssh into `~/deepqa-build-<run>` on the prepared
lease, builds there with the pinned SDK, fetches the APK, compares its sha256 with the lease's own `sha256sum` (a mismatch is exit 5) and removes the
folder. The lease's host, address and login never reach the output, `build.json` or the ledger. `aapt2` is needed on this machine too, because the
fetched APK is read here.

A local build decides each tool on its own, and a lease build always uses the pinned tools:

- SDK: your `ANDROID_HOME` (else `ANDROID_SDK_ROOT`) when set, else the pinned SDK.
- JDK: your `JAVA_HOME` when set and its `release` file says `JAVA_VERSION` 17 (the file is read, java is not run), else the pinned JDK 17. A JDK of
  another version is not a failure and not used: the preflight row says why.
- Node and npm: yours on `PATH` when both are there, else the pinned Node (its folder is put on `PATH` only then).

## aapt2 and the preflight

`aapt2` comes with the build-tools of the SDK in use (yours, or the pinned `build-tools-36.0.0`). A build on a lease needs it on this machine too, because the
fetched APK is read here. Without it both `--apk` and the build exit 4, because an APK whose package cannot be read is never accepted; `doctor.py` has an
`aapt2` row that warns and names the same install:

```bash
python3 -B skills/deep-qa/scripts/provision.py install --tool android-sdk --packages platform-tools,build-tools-36.0.0
```

`preflight` prints one row per check (`ok`, `WARN` or `FAIL`) and exits 4 when any is a `FAIL`; `build-android-debug` runs it first. The rows: the
project (a git repository with a commit, a detected Android project), the SDK (`ANDROID_HOME` with `sdkmanager`), JDK 17, the platform for the
project's `compileSdk`, `aapt2`, licences, `node` or `flutter`, free disk and the Gradle wrapper. `compileSdk` and the wrapper are read from the commit
that is built (`git show HEAD:<path>`), not from the working tree; `dirty` still says when the tree differs. Two rows only warn:

- licences: the pinned install writes no `licenses/` files on purpose, and this tool never accepts one. If Gradle refuses the build for a licence,
  accept it yourself.
- gradle wrapper: a `gradle-wrapper.properties` without `distributionSha256Sum` means Gradle downloads a distribution that nothing verifies. It is
  reported and never changed.

## Exit codes

| Exit | Case |
|---|---|
| 0 | built (or `--apk` accepted), or a preflight with no `FAIL` |
| 2 | usage: a bad option, `--apk` with `--where`, an unknown lease, `--app` that disagrees with the device, an `--apk` that is not a plain file of the project (a folder, a link that leaves it, a file of `.deep-qa`, over 1 GiB) |
| 4 | a failed preflight, an APK of another package, no or several APKs, a step killed before its limit, a missing `flutter`, `node` or `aapt2`, a failed build step |
| 5 | bad state, or the checksum of the fetched APK does not match |
| 124 | a step past its time limit |

## Unverified (Task 14)

- Whether Android Gradle Plugin builds with no `licenses/` files in the pinned SDK. The recorded fallback is to write only the hash files of the listed
  licence ids, which is a change to `provision.py`, not to this tool.
- That `ORG_GRADLE_PROJECT_android.builder.sdkDownload` (a variable name with dots) reaches Gradle through Flutter and Expo's own wrappers.
- That `expo prebuild` cleans by default at the pinned `@expo/cli`, and the output file names of Flutter and Gradle (the glob is the contract).
- The `aapt2` transcript in `tests/fixtures/android/aapt2-badging.txt` is written by hand; Task 14 replaces it with a recorded one.
