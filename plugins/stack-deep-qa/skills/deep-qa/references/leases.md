# Leases: renting a machine for the Android emulator

The Android emulator needs KVM and never runs on the machine of the agent. A run that tests an Android app rents a bare-metal Linux
machine from Scaleway (Elastic Metal), tests there and deletes it. `scripts/lease.py` does all of it; `scripts/scw_api.py` is its client of
the Scaleway API (one host, bounded JSON, the key in one header and nowhere else). The owner's rule, which every choice below follows:
**every machine is deleted right after its tests, and an independent deadline deletes it if nothing else does.**

## Commands

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" offers
python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" create --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" create --run "$RUN" --zone fr-par-2 --ttl-minutes 240 --yes
python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" prepare --run "$RUN" --lease "$LEASE" --surface android
python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" delete --lease "$LEASE"
python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" status
python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" sweep
python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" sweep --delete
python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" delete --server "$SERVER" --zone fr-par-2 --yes
```

- `create` without `--yes` prints the offer it would order, the price of the minimum term, what the whole deadline can cost, and the Android SDK
  licence plan (`provision.py install --tool android-sdk` without `--yes`: licence ids, the address of the terms, `licence_sha256`, the packages),
  and exits 3. **`--yes` is the human's consent to that price and to those terms**: pass it only after the human agreed.
- Exit codes: 0 ok, 2 usage, 3 ask (consent missing), 4 refused or unavailable (no keys, no offer in stock, a budget that is used up, a machine that is not the
  plugin's own, a delete that did not work), 5 bad state or integrity.

## The environment

| Variable | Used for |
|---|---|
| `SCW_SECRET_KEY`, `SCW_DEFAULT_PROJECT_ID` | the API key and the id of the separate Scaleway project; the key touches only that project |
| `SCW_ACCESS_KEY` | the key's access half; checked by the doctor, not sent |
| `DEEP_QA_SSH_KEY` | the private key whose `.pub` is registered in the project; the project key is found by matching the public half, never by a name |

Values come from the environment only. No value is printed, written to `leases.json`, the ledger, the report or any command line.

## What `create` does

1. Reads the hourly offers of the zones (`fr-par-1`, `fr-par-2`, `nl-ams-1`, `nl-ams-2`, or the one `--zone`) and the OS list of each. It picks the cheapest
   `price_per_hour` among offers that are enabled, in stock (`low` or `available`), billed hourly in EUR, x86, without a GPU, with at least 6 cores, 32 GB of memory and
   only SSD or NVMe disks, and that can install Ubuntu 24.04 (found by name and version in `GET /os`; the login user is that OS record's own default).
2. Shows the price and the licence plan. Exit 3 without `--yes`.
3. Checks the budget (below). A budget of `0`, which the draft scope carries, refuses every create.
4. Orders the machine with the tags `deep-qa` and `run:<run id>`, the name `deepqa-<run id>-<random>`, Ubuntu 24.04 and the project's SSH key.
5. **Writes the record, then arms the deletion deadline, before anything waits** (the ledger entry `lease.created` follows).
6. Waits for the machine to be `ready` with its install `completed` (every 30 seconds, gives up at 60 minutes or at the deadline), then for SSH (back-off, 15 minutes).
7. Any failure after the order (a timeout, an install that errors, SSH that never answers, a ledger that cannot be written, a signal) runs the delete path before the command
   ends. An order that got no clear answer (a timeout or a 5xx) is looked for by name and tag and deleted.

`prepare` copies `deep-qa` and `qa-guard` to the machine (`tar | ssh`), runs `assets/lease/prepare-linux.sh` (the X11 and audio libraries the emulator needs, `unzip`, `python3-venv`, and
the login in the `kvm` group), opens a **new** SSH session and tests `/dev/kvm`, then runs `provision.py install --tool NAME --yes` there for each pinned tool of the surface that is not a
container. It refuses (and deletes the machine) when the lease record lacks the licence plan or carries a `licence_sha256` that differs from the lock's. A failed `prepare` deletes the machine too.

## Money

- Elastic Metal is billed per started hour while the machine exists, even powered off. `min_term_eur = price_per_hour x 1 + fee`.
- `create` reserves `ceil(ttl / 60) x price_per_hour + fee` (a 240-minute deadline can cost four times the minimum term) and writes it as `lease.created` with `--eur`.
- `lease_budget_eur` in `scope.yml` is cumulative per run: the sum of the run's earlier leases plus this reservation must stay within it, else exit 4. Per lease, the cost counts as the
  `lease.deleted` entry's `--eur` (`ceil(hours) x price + fee`, from the order to the deletion) when there is one, else what `lease.created` reserved.
- The report has a `Machines` section (lease, kind, lifetime, EUR, state); a machine with no deletion entry is flagged `RUNNING`.

## The deletion deadline

An independent deadline is armed when the machine exists, before the first wait:

- Where systemd exists, a transient `systemd-run --on-active=<seconds>` timer named `deepqa-lease-<lease id>` runs `lease.py delete`. The key reaches it through a mode-0600
  `EnvironmentFile` (`.deep-qa/leases/<lease id>.env`), never a command line or the unit. The service restarts every five minutes while the delete fails.
- Without systemd, a detached sleeper (`lease.py deadline-sleeper`, started in its own session) reads the same file, sleeps to the deadline and deletes, retrying every five minutes.
- If neither can be armed the machine is deleted at once and `create` exits 4.

The delete path removes the environment file and the private known-hosts file and stops the timer or the sleeper (a sleeper only by PID after its command line proves it is that lease's).
The timer is transient: **a reboot of the machine that runs the agent drops it.** The net is the sweep, and after a crash of that machine check the Scaleway console.

## Sweep and delete

- `sweep` lists this plugin's machines that exist at Scaleway: Elastic Metal by the `deep-qa` tag with a run tag, Apple silicon (which has no tags) by a `deepqa-<run id>-` name. Each is `known`
  (a live record names it) or `unknown`, and `overdue` when it is past its deadline. It only reads. Run it at the start of a run (Run step 1) and before a device step (4a): the doctor row
  `leases_remote` does the same whenever the Scaleway keys are set, without `--probe`.
- `sweep --delete` deletes the overdue machines that a record names. A machine that no record names is deleted only by `delete --server ID --zone ZONE --yes`, after a human has looked at the list.
- `delete` and `sweep` touch only machines that carry the plugin's tag and a run id (or the name prefix) and belong to the configured project; any other server is refused whatever its id.
  A Mac inside Apple's 24-hour minimum cannot be deleted yet: `delete` schedules the deletion (`PATCH schedule_deletion`) and reports `scheduled`; the machine still exists and the sweep still lists it.

## State

`.deep-qa/leases.json` holds one record per lease: `id`, `provider`, `kind`, `zone`, `run_id`, `server_id`, `name`, `ip`, `ssh_user`, `offer`, `price_per_hour`, `fee`, `estimated_eur`, `created_at`,
`deadline_at`, `deadline_how`, `deleted_at`, `licence_plan_shown`, `licence_sha256`, `known_hosts`, `env_file`. No password, no sudo password and no VNC data. `.deep-qa/leases/` (mode 0700) holds the
deadline's environment file and the known-hosts file; both are removed when the machine is deleted. SSH runs with `StrictHostKeyChecking=accept-new` and that private known-hosts file, `IdentitiesOnly`,
no agent and no shared connection.

## Checked live on 2026-12-10, and not yet checked

Read-only `GET`s recorded the fixtures in `tests/fixtures/scaleway/`: an offer carries `price_per_hour` and `fee` as money objects (`units`, `nanos`), `cpus`, `memories` and `disks` as lists
(a disk `type` is `SSD`, `NVMe`, `HDD` or `MMC`), `stock` and `enable`; the OS list names the system `Ubuntu` with the version `24.04 LTS (Noble Numbat)` and carries the login user; the project's SSH
keys carry the public key. An Elastic Metal machine of the `EM-B112X-SSD` type installed Ubuntu 24.04 in about 17 minutes and answered SSH about 4 minutes after `ready`; `/dev/kvm` was there.
Not checked until a paid run does it (Task 14): whether a tag with a colon (`run:<id>`) is accepted by the API (the fallback is `run-<id>`, and every reader accepts both), the server shape of a created
machine (`server-ready.json` is written from the SDK), the error a Mac gives before `deletable_at`, and how long a deletion takes.
