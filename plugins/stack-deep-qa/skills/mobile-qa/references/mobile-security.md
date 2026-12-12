# Mobile static security

Three tools read an app without running it and without a device: mobsfscan (source), MobSF (an APK or an IPA) and jadx (a
decompiler). `scripts/mobsec_cmd.py` runs each in a container, keeps a scrubbed result as evidence under
`runs/<run>/evidence/security/<tool>/` and writes one ledger note per tool. None of them touches a target, so none needs a scope or goes
through `qa_guard.py run` (the static scanners of [security-qa](../../security-qa/SKILL.md) do not either). Results become
`SEC-` candidates with oracle `sast` (`static_import.py candidates`), and the triager rules on them like any static candidate.

```bash
RUN=<run id>
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsfscan --run "$RUN"
python3 skills/mobile-qa/scripts/mobsec_cmd.py jadx --run "$RUN" --apk app/build/outputs/apk/debug/app-debug.apk
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsfscan --run "$RUN" --src .deep-qa/runs/$RUN/mobile/jadx/1/out
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsf --run "$RUN" --apk app/build/outputs/apk/debug/app-debug.apk
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsf --run "$RUN" --ipa build/Demo.ipa
python3 skills/security-qa/scripts/static_import.py candidates --run "$RUN"
```

## Install first, with the human's yes

`provision.py install --tool <name> --yes` for each of `mobsfscan` and `python-slim` (mobsfscan), `jadx`, `temurin-jdk` and `debian-slim` (jadx),
`mobsf` (MobSF, the pinned image; it runs with 6 GB and 2 CPUs). Nothing is pulled or downloaded by `mobsec_cmd.py`; a missing piece is exit 4
with the install commands named. `static_scan.py plan` lists mobsfscan only for a project that has an `android` or `ios` surface
(`detect.py --write` caches them; without the cache the detector runs); `static_scan.py run` then runs it with the other scanners.

## mobsfscan

`python3 -B -m mobsfscan --sarif -o /out/mobsfscan.sarif --no-fail /src` in the pinned `python-slim` image: `--network none`, a read-only root,
the project (or `--src DIR`) at `/src` read-only, one folder at `/out` read-write, the hash-pinned virtual environment at `/venv` read-only.
mobsfscan finds Semgrep by name, so the container puts `/venv/bin` first on `PATH` and `/venv/lib/python3.12/site-packages` on `PYTHONPATH`: the
pinned Semgrep is the one that runs. The lock's `home` (`/mobsfscan-home`) is its memory home; `SEMGREP_SEND_METRICS=off` and
`SEMGREP_ENABLE_VERSION_CHECK=0` are set. A crash is told from a finding by the missing `mobsfscan.sarif`, not by the exit code.

`--src DIR` is a folder of the project, or, inside the state folder, this run's own `mobile/jadx/<n>/out` and nothing else there (the ledger, the
scope and the other tools' raw output are not for a scanner to read). The SARIF loses every `snippet`, fix and location text and has its messages
masked (`static_scan.scrub_dir`), like any scanner's. A rule that names an OWASP MASTG test (`MASTG-TEST-nnnn` in its tags or help) has it as the
last part of the candidate's signature.

## jadx

`sh -c` over `/jadx/bin/jadx -d /out -r /in/app.apk` in `debian-slim`: `--network none`, the pinned JDK at `/jdk` and jadx at `/jadx` read-only, `JAVA_HOME=/jdk`, an explicit
heap (`JADX_OPTS=-Xmx3g`), the lock's `home` (`/jadx-home`), the APK as a staged copy (`build_app.stage`: not a link, a regular file, at most 1 GiB) mounted read-only,
and one read-write mount, `runs/<run>/mobile/jadx/<n>/out` at `/dest`. jadx does not write there: its tree goes to `/out`, a 2 GiB memory folder private to the container's
user (`tmpfs_limits`), and only when jadx has finished does the script check that the folder did not fill up (under 1 MiB free) and copy the tree to `/dest` (`cp -a`:
a link is copied as a link). The container has 6 GB (3 GiB heap, 2 GiB tree, about 1 GiB for the JVM), under the owner's ceiling of 8 GB and 4 CPUs. A full folder is
exit 97, a failed note `decompiled tree over 2 GiB`, and nothing of the partial tree is kept. The extension must be `.apk`. Afterwards:

- every link below the folder is removed (the link, never what it leads to), and nothing is read or removed unless the folder resolves inside the run;
- every file is scrubbed by value (`secrets_scrub.scrub_tree`: the role and target secret values; a binary that holds one is removed);
- the list of the decompiled files, masked and at most 20000 paths, is the evidence: `evidence/security/jadx/tree.txt`. The sources stay in
  `mobile/jadx/<n>/out` for `mobsfscan --src` and for the triager. They are the app's code, scrubbed by value only: treat them as sensitive and
  never copy them into a report. jadx exits 3 when it finished with errors (the demo APK has 13 classes it could not decompile) and still writes the rest; that is a `ran` note (a 1 with files in the tree is read the same way, a 1 without any file is a failed note).

## MobSF

The pinned image runs as `qa-<run>-mobsf` on `qa-<run>_mobsf`: an internal network (no route out) created with the gateway-isolation options
(the host has no address on its bridge either), with the run label and `deep-qa.tool=mobsf`; a read-only root, no capabilities, 6 GB, 2 CPUs, the lock's
`home` (`/mobsf-home`) as a memory folder, `MOBSF_API_ONLY=1`. It publishes no port. The one container that reaches into that network and out to the host is
the publisher `qa-<run>-pub-mobsf` (`publish.start(..., purpose="mobsf")`, on the run's plain `qa-<run>_publish` bridge): `publish.start` inspects every network
it joins and refuses one that is not this run's, internal and gateway-isolated, so a caller cannot skip the check.

- **The API key** is `secrets.token_hex(32)`, made for this one command. It goes into a mode-0600 file outside any `.deep-qa` folder that
  `docker run --env-file` reads (`MOBSF_API_KEY`); the file is deleted when the container has started. It is never on a command line, in the ledger,
  in the evidence or in an output, and the REST header is the only other place it is. For the length of the command the key is one more value of the scrubber
  (`secrets_scrub.hide`), so every writer masks it, and a text from the container is masked whole before it is cut.
- **The calls** are `POST /api/v1/upload` (the staged file, named `app.apk` or `app.ipa`), `scan`, `report_json` and `delete_scan`, to the publisher's loopback
  port, in that order. `ALLOWED_PATHS` is checked on every call: the dynamic, Frida and Corellium endpoints are never called. A MobSF that is not answering yet is
  waited for (5 minutes, a refused or closed connection only); any answer ends the wait.
- **The report** is read at most 64 MiB (the declared size is checked before anything is read, and the reader stops one byte over), as strict UTF-8, nested at
  most 64 levels. It is then reduced to a closed list (`static_scan.reduce_mobsf`): the app's identity, and the findings of `code_analysis`, `android_api`,
  `manifest_analysis`, `network_security`, `certificate_analysis` and iOS `ats_analysis` with a normalised severity (MobSF's `warning` is `medium`, `info` is
  `low`; `good`, `secure` and unknown rows are no finding), at most 5000 findings, 50 files a rule and 20 lines a file. The strings, URLs, e-mail addresses,
  Firebase URLs, permissions text and the secrets MobSF found in the app are dropped: only the number of possible secrets is kept. Every string kept is masked by
  value and by shape on its decoded text (JSON is decoded by the parser, HTML entities are decoded too, up to three layers), then every string once more
  by value, keys included. A string with no secret keeps its own spelling.
- **Cleanup.** On every path, the publisher, the container and the network are removed by their run label before the command ends (SIGTERM and SIGHUP
  unwind too): the order is the publisher, the container, the network. The sandbox's own publisher, the shared `qa-<run>_publish` network (it is `sandbox.py down`'s) and
  every other run's containers are not touched. A failed scan leaves no evidence and a `failed` note with the masked reason and the last lines MobSF printed.

## Exit codes and notes

`0` ran, `2` usage (a bad run, a file outside the project or a link, an extension other than `.apk` for `--apk` and `.ipa` for `--ipa`), `4` a tool or image is
missing or the tool failed, `5` bad state or a file that could not be cleaned of a secret, `124` a time limit. Each tool leaves `{"scanner", "status", "exit",
"results", "seconds"}` (`error` when it failed, `skipped` with the reason when it did not run); `results` is the number of findings kept (mobsfscan, MobSF) or
of decompiled files (jadx).

## What this does not hold

- **jadx's tree is capped at 2 GiB, not what it costs in time.** A decompilation bomb fills the memory folder, ends as a failed note and keeps nothing; it can still
  use the container's CPUs and memory until the 30-minute limit.
- **The decompiled sources are scrubbed by value only.** A secret the app itself holds is in them; the evidence (`tree.txt`) holds file names alone.
- **Time and memory of MobSF** are the lock's (6 GB, 2 CPUs) and the runner's (the scan call waits 40 minutes); a scan that outlives them is a failed run, and its
  container is removed.

## Unverified until plan 4 task 14

Each is a live check that records its result here. The code carries the documented behaviour and the fallback.

1. **Semgrep's native binary in `python-slim`**, and `python3 -m mobsfscan` as the entry point (the virtual environment's own scripts name a host interpreter, so they
   are not used). Fallback, built only if this fails: a host virtual environment run under `unshare -n`.
2. **MobSF as an arbitrary user on a read-only root**, with its home as a 512 MB memory folder: does it start, is the folder large enough for an app's unpacked
   sources, and where does `MOBSF_API_ONLY=1` leave the UI (nowhere). The start time (the wait is 5 minutes).
3. **MobSF's outbound lookups during a scan** (domain reputation and the like): the internal network makes them fail instead of leaving; does the scan still complete?
4. **The shapes**: the fixtures under `tests/fixtures/mobsfscan`, `mobsf` and `jadx` are the documented shapes, not recorded output; the SARIF of mobsfscan 1.2.0
   (is there a MASTG id in a rule's tags?), the `upload` and `report_json` answers of MobSF 4.7.1 (also for an `.ipa`: `ats_analysis`) and the folders jadx 1.5.7 writes with `-r`.
5. **jadx's Java requirement** with the pinned JDK 17, jadx in `debian-slim` with a read-only root and a memory `HOME`, `JADX_OPTS` as the way to set its heap, and `df`, `tr`, `cut` and `cp -a` in that image as the script uses them.
