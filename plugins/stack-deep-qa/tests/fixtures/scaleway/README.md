# Scaleway fixtures

Recorded with read-only calls and rewritten to demo values: `offers.json`, `os.json`, `iam-ssh-keys.json` (Elastic Metal, 2026-12-10), `server-types.json`, `apple-os.json`, `catalogue-apple.json`
(Apple silicon and the public price list, 2026-12-12; ids replaced by `os-demo-N`).

Not recorded: `apple-server.json` and `server-ready.json`. A server object can only be read after a machine exists, and no Mac mini was in stock on 2026-12-12 (the Apple silicon live check is
pending). `apple-server.json` has the **documented** shape: the fields of the example answer in the Apple silicon API quickstart of the Scaleway developer documentation (`id`, `type`, `name`,
`project_id`, `organization_id`, `ip`, `vnc_url`, `ssh_username`, `sudo_password`, `status`, `created_at`, `updated_at`, `deletable_at`, `zone`) plus the fields of the SDK's server type (`os`,
`delivered`, `commitment`, `deletion_scheduled`, `vpc_status`, `kext_enabled`, `tags`). Every value is a demo value or a placeholder; the password and the VNC address are placeholders. Replace it
with a recording (rewritten) the first time a Mac mini is rented.
