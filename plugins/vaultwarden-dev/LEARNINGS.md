# LEARNINGS — vaultwarden-dev

Fixes, corrections and discoveries made while using this plugin. Newest first.

## 2026-12-27 — refresh: Vaultwarden 1.38.0, bw 2026.11.2, warden-mcp 0.2.96

**Problem:** The plugin was aligned with Vaultwarden 1.37.5. Since 1.38.0 every user login needs the `Bitwarden-Client-Version` header, so the plugin's `curl` token examples failed. New accounts use V2 encryption, which `python-vaultwarden` and the Terraform `embedded` client cannot read. 1.38.0 is a security release, allows the Custom role behind a flag, requires Single Organization before account recovery by default and fixes the key-rotation 422. The offboarding walkthrough filtered an `accessAll` field that the member list does not return, so full-access members looked as if they had no collections.
**Fix:** Header in every user token example, version matrix and check-version floor 1.38.0, troubleshoot rows, member types, invite body and policy types, V2 note in sdk-patterns, offboarding filter on `type` and `permissions.editAnyCollection`, warden-mcp pin 0.2.96.
**Source:** https://github.com/dani-garcia/vaultwarden/releases/tag/1.38.0 · `src/api/identity.rs`, `src/db/models/organization.rs` at tag 1.38.0 · https://github.com/dani-garcia/vaultwarden/issues/8116 · https://github.com/bitwarden/clients/releases/tag/cli-v2026.11.2 · https://github.com/icoretech/warden-mcp/releases
**Severity:** Critical

## 2026-11-29 — refresh: Vaultwarden 1.37.5, bw 2026.11.1, warden-mcp 0.2.81, Terraform provider 0.24.0

**Problem:** The plugin was aligned with Vaultwarden 1.37.4, `bw` 2026.9, warden-mcp 0.2.50 and the Terraform provider 0.21.0. Vaultwarden 1.37.5 is a security release, needed by newer web vaults for two-step login toggles and emergency-access takeover, and it now refuses invalid config values at startup and in `POST /admin/config`. warden-mcp before 0.2.81 returned attachment and Send content even with `NOREVEAL=true`. The provider raised its minimum to Terraform 1.10 / OpenTofu 1.12 and fixed data-loss and log-leak bugs. After a key rotation, 1.37.4–1.37.5 refuse new items with 422 `Invalid key cipher`. `bw sm` (CLI 2026.11.1) is Secrets Manager and fails on Vaultwarden.
**Fix:** Version matrix (new client rows, pin to 2026.11.x, security floor 1.37.5), check-version verdict for servers below 1.37.5, troubleshoot rows for the config validation, the key-rotation 422 and `bw sm`, config-keys validation note, warden-mcp pin 0.2.81, provider `>= 0.24.0`, verified-against versions.
**Source:** https://github.com/dani-garcia/vaultwarden/releases/tag/1.37.5 · https://github.com/dani-garcia/vaultwarden/issues/7927 · https://github.com/bitwarden/clients/releases/tag/cli-v2026.11.1 · https://github.com/icoretech/warden-mcp/releases/tag/v0.2.81 · https://github.com/maxlaverse/terraform-provider-bitwarden/releases/tag/v0.24.0
**Severity:** Major
