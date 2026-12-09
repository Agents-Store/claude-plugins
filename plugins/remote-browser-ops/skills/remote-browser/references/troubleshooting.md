# Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| `start` says the debugging port did not open in 2 minutes | the browser image is still starting on a loaded host, or the host kernel blocks a syscall under the default profile | read the browser container's log (`docker logs` on the id from `docker ps -a --filter label=rbo.session=<id> -q`); on an old kernel try once with `--seccomp-unconfined` and note why |
| `start` fails with "refusing to leave it open" | the screen answered without a login | do not use the session; stop it; report it, because it means the basic auth did not engage (an image or variable change) |
| `start` warns the screen address did not answer yet | the quick tunnel's name has not propagated | wait a minute and run `rbrowser status <name>`; if it stays at "no answer", stop and start again |
| The person cannot open the link | a corporate proxy blocks the tunnel's domain, or the address was cut when copied | give the address on a line of its own; ask them to try a phone network; a new `start` gives a new address |
| The person sees the screen but the page is blank or slow | the screen streams video; a weak connection | ask them to close other tabs; the browser is capped at 4 GB and `--shm-size=1g` |
| `drive` prints `NOT FOUND` | the name is not the accessible name | run `drive <name> aria <region>` and read the real name; do not guess twice |
| `drive` prints `REFUSED` | the field takes a password, code, PIN or card number | ask the person to type it on the screen |
| `drive` prints `ERROR ... Timeout` | the page is still loading, or a dialog is open | `drive <name> shot now`, look at it, then `waitfor` a text or press Escape |
| `drive` prints `no tab whose address contains` | the person navigated away or the tab closed | `drive <name> tabs`, then pick another substring with `--tab` |
| `status` shows fewer containers than expected | a container exited | `stop` the session and start a new one; the person has to sign in again |
| Leftover containers after a crash | the session directory was deleted by hand | `rbrowser status` lists them as ORPHAN; `rbrowser stop --all-mine` removes them by label |
