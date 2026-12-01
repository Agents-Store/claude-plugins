# LEARNINGS — agent-guard-ops

Fixes, corrections and discoveries made while using this plugin. Newest first.

## 2026-11-30 — guard-bash: nginx run with a configuration of its own, and `nginx -s stop`

**Problem:** An agent on a shared host checked a site config by running the host's nginx binary as root with a test
file (`nginx -t -c /tmp/…/n.conf`, then `nginx -c … -s stop`). The guard let it through. The test config named no
`user`, so nginx chowned its compiled-in temp folders (`client_body_temp_path`, `proxy_temp_path` and the rest) to `nobody`. The running
nginx (user `www-data`) could no longer buffer a response to disk, and every response larger than its memory buffers
was cut after about 64 KB: a web app behind it loaded as a blank page while its API still answered. The host's own
`nginx -s stop` and `-s quit` also passed silently, although the README promised that stopping nginx asks.
**Fix:** `check_infra` asks before `nginx`, `openresty` or `angie` with `-c`, `-p` or `-g` (read letter by letter, so
`-tc file` and `-c/tmp/x` count) and before `-s stop` / `-s quit`. The question points to a throwaway container for
testing a config. Tests and mutants in `tests/guard-bash.test.sh` and `tests/mutants.sh`.
**Root cause:** nginx creates and chowns its temp paths during startup even in `-t` mode, and as root it defaults its
worker user to `nobody` when the config has no `user` directive. A config test on the host is a write to the host.
**Severity:** Major
