# skillhub-ops

Operate a SkillHub skills registry with the `agents-store` CLI. Publish a skill from any project folder, keep every project in sync with the library, add a library skill to a project, give a person a read-only key, and see what is installed and what can be updated.

The default registry is the AGENTS.STORE library at https://skills.agents.store. A team can run its own registry; the plugin reads it from a machine config and hard-codes no repository URL.

## Type

Operations (`-ops`), Level 1 - scripts, commands and knowledge, no MCP server, no environment variables of its own.

## Concepts

| Concept | Meaning |
|---|---|
| Shelf | A registry namespace with its own member list: one shared shelf, one shelf per client |
| Key | An API token (`sk_...`) issued at `<registry>/dashboard/tokens`, stored with `agents-store auth set <key> --registry <registry>`; carries its account's rights and can be read-only |
| Visibility | Skills are published `namespace-only`: shelf members see them, anonymous visitors get 403 |
| Version | Every publish is a new version; a project follows the latest or pins `@<version>` |
| Skills repository | A private git repository with `shelves.json` and `skills/<shelf>/<skill>/`. A server timer publishes every **signed** change on its `main` to the registry, so **publishing = pushing a signed commit** |
| Signing key | An SSH key whose public half is in the library's allowed-signers list. The publish signs its commit with it; commits signed by no listed key are not published |

## Commands

| Command | Description |
|---|---|
| `/skillhub-ops:setup [--registry URL] [--skills-repo URL] [--checkout PATH] [--signing-key PATH] [--yes]` | Check node, npm and the CLI, write the machine config, report the signing key (and print the line for the library administrator), explain how to store a key, run `whoami` |
| `/skillhub-ops:publish <skill-dir> [--shelf NAME] [--message TEXT] [--yes] [--allow-client-names] [--allow-files] [--overwrite-newer]` | Copy a skill into the skills repository checkout, commit (signed), verify the signature, push |
| `/skillhub-ops:sync [--dir PROJECT] [--force] [--no-preview] [--yes]` | Install and update the skills a project lists in `.agents-store-skills.json`; the dry run shows what each update changes |
| `/skillhub-ops:add <shelf>/<skill>[@version] [--dir PROJECT] [--yes]` | Add an entry to the list (sorted, unique) and run the sync |
| `/skillhub-ops:status [--dir PROJECT]` | Read-only: config, the key's expiry (warning from 14 days ahead), `whoami`, installed versions, updates, local changes, unlisted skills |

Writers are a dry run until `--yes` and print the eight-block plan (`TARGET`, `PRECHECK`, `CHANGE`, `BACKUP`, `IMPACT`, `VALIDATE`, `ROLLBACK`, `APPLY`) with a runnable rollback line.

## Skills

| Skill | Description |
|---|---|
| `skillhub-library` | The concepts, files, workflows and security notes of the library |
| `examples` | Four walkthroughs with demo data |

## Prerequisites

- Node.js and npm (for `npm install -g agents-store@^0.2.0`; `/skillhub-ops:setup` does it with `--yes`)
- `bash` 4.4 or newer (on macOS install it, the system `bash` is 3.2), `git` 2.34 or newer, `jq`, and OpenSSH's `ssh-keygen` (SSH commit signatures)
- `perl` (any perl 5, no modules) to show non-ASCII text in the sync preview; without it the preview shows only printable ASCII and every other byte as `?`
- A key for the registry, stored by you with `agents-store auth set <key> --registry <registry>`; the plugin never takes a key as an argument
- For publishing: write access to the skills repository, and an SSH signing key whose public half the library administrator has added to the allowed-signers list (`ssh-keygen -t ed25519 -f <path> -C <label>`; `/skillhub-ops:setup` prints the line to give them)

## Machine config

`~/.config/agents-store/skillhub.json` (override with the `SKILLHUB_CONFIG` variable):

```json
{
  "registry": "https://skills.example.com",
  "skillsRepo": "git@example.com:acme/skills.git",
  "checkout": "~/skills-repo",
  "signingKey": "~/.config/agents-store/skills-signing-key",
  "keyExpires": "2027-03-03"
}
```

`signingKey` (optional, needed to publish) is the path of an SSH private key file, or of a public key file whose private half ssh-agent holds. `~` is expanded and any other path must be absolute. The plugin never creates, copies or prints the key.

`keyExpires` (optional, `YYYY-MM-DD`) is the day this machine's library key runs out. A key cannot read its own expiry from the server, so the day is kept next to it; `/skillhub-ops:status` shows the days left and warns from 14 days ahead. `AGENTS_STORE_TOKEN_EXPIRES` in the environment wins over it.

## Environment

| Variable | Use |
|---|---|
| `SKILLHUB_CONFIG` | Path of the machine config instead of `~/.config/agents-store/skillhub.json` |
| `AGENTS_STORE_TOKEN` | A key for one run, read by the CLI itself; never printed. With `AGENTS_STORE_REGISTRY` (or `SKILLHUB_TOKEN` with `SKILLHUB_REGISTRY`) it also lets the sync dry run preview updates |
| `AGENTS_STORE_TOKEN_EXPIRES` | The expiry day (`YYYY-MM-DD`) of the key in use, for the status warning; wins over `keyExpires` |
| `SKILLHUB_DIFF_LINES` | Lines of diff the sync preview shows per skill (default 200) |
| `AGENTS_STORE_CLI` | Name of the CLI binary instead of `agents-store`; this is the hook the tests use to put a fake CLI in its place |

The registry comes from the config and is always passed to the CLI, even when `AGENTS_STORE_REGISTRY` is set in the environment. It must be an `https://` URL.

## Safety

- Commits are signed. `--yes` of the publish refuses without a usable `signingKey`, signs with `git -c gpg.format=ssh ... commit -S`, verifies the signature against the key's public half before the push, and undoes the local commit when it does not verify. Anyone who can merely push to the skills repository cannot get code published: the library takes only commits signed by a key in its allowed-signers list.
- The sync shows what an update changes: with a key, the dry run downloads each added or updated skill into a private temporary folder (mode 700, never into the project, removed on every way out; the CLI runs with a throwaway `HOME` so this machine's inventory is untouched) and prints the files added, removed and changed with a capped diff; `--yes` prints the same for what it installed. Symlinks, binary files and files over 256 KB are only named (the big ones with size and sha256), file names are shown escaped, downloaded text is decoded once and every control, C1, bidi and zero-width character is dropped (bytes that are not UTF-8 show as `?`), and a marker that is a symlink is never read. The download is cut off after `SKILLHUB_PREVIEW_TIMEOUT` seconds (default 120). The throwaway `HOME` holds a copy of the CLI's stored login while the preview runs; it is removed on every handled exit, but a `kill -9` or a power cut can leave it in the system temp folder (mode 700, owner only). The diff is capped, so it can hide later files: the file lists, and the list of executable and `scripts/` files, are complete, the diff is not. `--no-preview` keeps the dry run offline.
- Every writer is a dry run first; `--yes` applies. The printed ROLLBACK is one runnable line with quoted paths.
- The client-name guard stops a skill for the shared shelf that names a client shelf (exit 3). It is a text check (whole words, text files), not a security boundary. Secret-looking files (`.env*`, keys, `node_modules/`) stop the publish unless `--allow-files`.
- Git keeps the history of the skills repository, but it does not stop a publish from overwriting a newer change: the PRECHECK shows the last commit on the folder, and replacing a commit newer than your copy needs `--overwrite-newer`.
- The sync replaces an installed folder only when its files still match the hashes in its marker; an edited one is blocked unless `--force`. A folder without the CLI marker `.skillhub/metadata.json` is the project's own and is never touched.
- `--force` is never added unless the user passes it.
- The CLI runs with no stdin; anything shaped like `sk_...` and credentials inside URLs are masked in all output.
- A version that already reached the registry stays there after a revert; remove it with `agents-store skill remove <shelf>/<skill> --remote`.

## Tests

`python3 scripts/plugin_test.py --plugin skillhub-ops --strict` runs the shell suites under `tests/plugins/skillhub-ops/` (local bare repositories and a fake CLI, no network).
