# Scaleway fixtures

Recorded with read-only calls and rewritten to demo values: `offers.json`, `os.json`, `iam-ssh-keys.json` (Elastic Metal, 2026-12-10), `server-types.json`, `apple-os.json`, `catalogue-apple.json`
(Apple silicon and the public price list, 2026-12-12; ids replaced by `os-demo-N`).

Not recorded: `apple-server.json` and `server-ready.json`. A server object can only be read after a machine exists, and no Mac mini was in stock on 2026-12-12 (the Apple silicon live check is
pending). `apple-server.json` has the **documented** shape: the fields of the example answer in the Apple silicon API quickstart of the Scaleway developer documentation (`id`, `type`, `name`,
`project_id`, `organization_id`, `ip`, `vnc_url`, `ssh_username`, `sudo_password`, `status`, `created_at`, `updated_at`, `deletable_at`, `zone`) plus the fields of the SDK's server type (`os`,
`delivered`, `commitment`, `deletion_scheduled`, `vpc_status`, `kext_enabled`, `tags`). Every value is a demo value or a placeholder; the password and the VNC address are placeholders. Replace it
with a recording (rewritten) the first time a Mac mini is rented.

`offers-sized.json` is demo data written by hand (not recorded): eight offers in `fr-par-2` for the sizing tests, copies of one recorded offer with other sizes and prices (EUR per hour): 4 cores/8 threads/16 GB SSD 0.08, 4 cores/8 threads/96 GB SATA 0.12, 6/12/32 SSD 0.15, 8/16/32 SSD 0.17, 8/16/64 NVMe 0.19, 16/32/64 NVMe 0.31, an ARM one at 0.05 and a GPU one at 0.04 (the last two are never candidates).
