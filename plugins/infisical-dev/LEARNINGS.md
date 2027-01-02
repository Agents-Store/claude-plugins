# infisical-dev — Learnings

Accumulated fixes and discoveries for the Infisical CLI plugin. Newest first.

<!-- Format:
## [YYYY-MM-DD] — [skill-name]: Brief description
**Problem:** What went wrong
**Fix:** What was changed
**Root cause:** Why the original was wrong
**Severity:** Critical / Major / Minor
-->

## 2027-01-01 — refresh: CLI 0.46.5, `infisical kms` exists and `kmip` moved under it

**Problem:** the plugin said `infisical kms` is not a command and KMS is API/UI only, and taught the KMIP server as `infisical kmip start` / `kmip systemd install`. Both are outdated from CLI 0.46.5.
**Fix:** `cli-reference` and the agent name `kms` (`projects`, `keys`, `kmip`), the new `kms kmip install|uninstall` forms and the hidden legacy `kmip` ones; `kms` commands do not read the instance from the project config file; `troubleshoot` has a row for the older binary.
**Source:** https://github.com/Infisical/cli/releases/tag/v0.46.5 and https://github.com/Infisical/cli/pull/572, source diff v0.45.22...v0.46.5, `--help` of the 0.46.5 release binary (read 2027-01-01).
**Severity:** Major

## 2026-12-15 — refresh: CLI 0.46.00, `login status` with an unreadable keyring

**Problem:** the plugin was aligned with CLI 0.45.19. It did not say that `infisical login status` behaves differently from 0.46.00 when the system keyring cannot be read while a token session exists: older releases exit with the keyring error, newer ones report the session and warn.
**Fix:** the behaviour is in `cli-reference` and as a `troubleshoot` row; the stated CLI version is updated.
**Source:** https://github.com/Infisical/cli/releases/tag/v0.46.00 and https://github.com/Infisical/cli/pull/556, source diff v0.45.22...v0.46.00, `--help` of the 0.45.22 release binary (0.46.00 had no Linux binary yet; read 2026-12-15).
**Severity:** Minor

## 2026-12-06 — refresh: CLI 0.45 `secrets-manager` commands, `.infisical.yaml`, removed PAM command

**Problem:** the plugin was aligned with CLI 0.43.138. It taught the top-level `run` / `secrets` / `export` forms that are now hidden legacy commands, said `init` writes `.infisical.json`, listed `pam agentic access` (removed) and `agent-vault proxy --enrollment-token` (no longer used). Two examples were broken: `lease create --ttl=3600` asks for 3600 milliseconds, and `export --format=json | jq 'keys'` prints array indices.
**Fix:** examples use `infisical secrets-manager` (>= 0.45.2) with the legacy forms named; `secrets create` / `update` replace `set` there; deletes need `--yes` without a terminal; `.infisical.yaml` with the environment and folder resolution order; PAM, Agent Vault and `bootstrap --setup-token` updated; `--ttl=1h`, `jq 'map(.key)'`.
**Source:** release notes https://github.com/Infisical/cli/releases (v0.43.139 to v0.45.19), `--help` of the release binaries, https://infisical.com/docs/cli/project-config and https://infisical.com/docs/cli/reference (read 2026-12-06).
**Severity:** Major

## [2026-10-03] — cli-reference, setup, troubleshoot, ci-cd-auth, agent: `INFISICAL_DOMAIN`, `--domain` on login, vault backends
**Problem:** the plugin called the older API-URL variable the preferred way to pick an instance, said `--domain` on `login` is ignored, and listed `keychain` as a value of `infisical vault set`.
**Fix:** instance order is now `--domain`, `INFISICAL_DOMAIN` (or the older variable when it is unset), `domain` in `.infisical.json`, US Cloud. `--domain` is a global flag and the docs' own example is `infisical login --domain=https://eu.infisical.com`, so the "ignored" rows are gone; a `--domain` / `INFISICAL_DOMAIN` naming a different instance than the logged-in profile makes the command fail, and `agent` and `token renew` are called out as the two commands that do not follow the profile. `vault set` takes `file` or `auto` (checked with `infisical vault set --help`); `auto` falls back to `file` by itself, and switching drops every profile.
**Root cause:** written against CLI 0.43.9x; `domain` in `.infisical.json` landed in 0.43.92, `INFISICAL_DOMAIN` as an explicit instance choice in 0.43.130, named profiles in 0.43.134. Verified against the 0.43.138 release binary (`--help` only, nothing run against an instance).
**Severity:** Major

## [2026-10-03] — cli-reference: `infisical agent` is a command; command index was incomplete
**Problem:** the Deprecations list said `infisical kms` and `infisical agent` "are not current CLI commands".
**Fix:** `agent` exists (`infisical agent --config agent-config.yaml`; it ignores `--domain`, the instance is `infisical.address` in its config); `kms` does not. The command index now covers `agent`, `agent-vault`, `cert-manager`, `gateway`, `relay`, `proxy`, `pam`, `kmip`, `logout`, `org`, `profile`, `secrets agent-proxy` and `ssh issue-credentials|sign-key`, each with flags copied from `--help` of 0.43.138.
**Root cause:** the original reference was written when none of these existed and the "not commands" line was never re-checked against `infisical --help`.
**Severity:** Major

## [2026-10-03] — cli-reference, cli-recipes, ci-cd-auth, secret-scanning: flags that moved or are version-gated
**Problem:** `infisical secrets --plain` (listing) is deprecated in favour of `-o/--output`; `login --oidc-jwt` is deprecated for `--jwt`; `login --method` lacked `jwt-auth`; `run` lacked `--recursive` and `--watch-interval`; `export` lacked `--format dotenv-eval` and the directory form of `-o`; `export --template` was described with Sprig and a `secret` function that the Agent function set does not have; `scan` lacked `--confidence` and `--no-color`, and `--redact` read as if it cleaned reports. `run --path` was documented as "first wins" on conflicts; the docs say the last `--path` wins. `secrets delete` defaults to `--type personal`, so the recipe only removed a personal override.
**Fix:** all of the above corrected with the version that introduced each (`dotenv-eval` 0.43.98, `agent-vault` 0.43.132, profiles 0.43.134 and `profile create` 0.43.135 — it was `profile new` in 0.43.134 — `scan --confidence` 0.43.136). `--plain` stays valid on `secrets get`, `lease create` and `login`; only the first two have `-o/--output` (there is no output flag on `login`). `export` has no `--recursive` (only `run` and `secrets` do) and its `--path` is not repeatable.
**Root cause:** written against 0.43.9x help text; flag defaults and deprecations moved in 0.43.98 to 0.43.138.
**Severity:** Major

## [2026-10-03] — setup, troubleshoot: Cloudsmith repository retired, winget, named profiles
**Problem:** no mention that machines still using the Cloudsmith package repository stopped getting the CLI on 2026-09-16 (`apt-get update` then fails for the whole host); winget and named profiles were missing.
**Fix:** migration note with the removal commands and the `artifacts-cli.infisical.com` setup scripts; `winget install infisical`; a profiles section (`profile create|use|pin|bind`, `login --save-as`, `--profile`, `--org`) and troubleshoot rows for version-gated `unknown command` / `unknown flag` errors, which were reproduced with the older 0.43.91 binary.
**Root cause:** vendor change after the plugin was written.
**Severity:** Minor
