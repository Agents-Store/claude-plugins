## 2026-12-09 — remote-browser: a tunnel whose lock was never proven must not stay up

**Problem:** The first version accepted a 401 from the public tunnel address but, for 000, 404, 502 and 530, only printed a warning and left the session running, so a tunnel could stay open with its login never proven.
**Fix:** `start` now proves the screen's lock on the loopback inside the browser's namespace (401 without the login, 200 with it) before any tunnel container exists, then requires 401 from the public address; every other outcome removes the tunnel and the session and exits non-zero. Tests cover a bad local answer (no tunnel container is created) and a public address that never answers 401 (everything is removed).
**Root cause:** The check was written as a convenience warning for slow DNS propagation instead of a gate; an unproven lock is the same as no lock.
**Severity:** Major

## 2026-12-09 — remote-browser: do not start the browser with seccomp=unconfined

**Problem:** The method that this plugin grew out of started the browser container with `--security-opt seccomp=unconfined`, which switches off Docker's default syscall filter for a container that holds a signed-in session.
**Fix:** The pinned browser image starts, serves its screen and opens the debugging port with the default profile (kernel 5.15, Docker 29), so the flag is gone by default. `rbrowser start --seccomp-unconfined` adds it to the browser container alone for hosts that need it, and `no-new-privileges` is set on every container.
**Root cause:** The flag was copied from older run examples. The image's own security documentation calls it a last resort for old kernels or libseccomp and says it disables a key Docker security layer.
**Severity:** Major

## 2026-12-09 — remote-browser: the browser image changed its base

**Problem:** The method was written against the Kasm-based image (a KasmVNC screen on port 3000).
**Fix:** The image has been Selkies-based since 2026 (the Kasm branch was deprecated in July). The plain-HTTP screen is still on port 3000, basic auth still comes from `CUSTOM_USER` and `PASSWORD`, and `CHROME_CLI` still takes Chromium flags, so the tunnel target and the debugging flag did not change. Added the image's hardening switches (`DISABLE_SUDO`, `DISABLE_TERMINALS`, `DISABLE_OPEN_TOOLS`, `SELKIES_ENABLE_SHARING=false`).
**Root cause:** `latest` moves under a script; the image is now pinned to a version tag and the pin is checked against the vendor's page when it is bumped.
**Severity:** Minor
