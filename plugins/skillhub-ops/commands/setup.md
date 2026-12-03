---
description: Set up this machine for a SkillHub registry - check node, npm and the agents-store CLI, write the machine config, report the signing key of the publish, explain how to store a key, and run whoami
argument-hint: "[--registry URL] [--skills-repo URL] [--checkout PATH] [--signing-key PATH] [--yes]"
allowed-tools: ["Bash", "Read", "Skill"]
---

# SkillHub setup

Load `${CLAUDE_PLUGIN_ROOT}/skills/skillhub-library/SKILL.md` first: it explains the registry, shelves, keys and the skills repository. Then run the script with the user's arguments. It is a **dry run unless `--yes` is present**, so run it once without `--yes`, show the plan, and apply only after the user agrees.

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-setup.sh $ARGUMENTS
```

The script prints the eight blocks of the plan; show them to the user as they are:

- `TARGET` - the config file, the registry, the skills repository and the local checkout.
- `PRECHECK` - node, npm, the CLI, the existing config and the signing key (present with its fingerprint, missing, or not configured).
- `CHANGE` - the CLI install (only when it is missing) and the config write (registry, skillsRepo, checkout and, when set, signingKey).
- `BACKUP` - the old config is copied to `skillhub.json.bak.<timestamp>` first.
- `IMPACT` - the config file on this machine; with `--yes` the CLI is installed globally with npm when it is missing; the registry is contacted only after `--yes`.
- `VALIDATE` - `agents-store whoami --registry <registry>`, read-only, run only after `--yes` wrote the config.
- `ROLLBACK` - one runnable line: `mv -- <config>.bak.<timestamp> <config>`, or `rm -- <config>` when there was no config before. A CLI installed by the run is removed separately with `npm uninstall -g agents-store`.
- `APPLY` - the same command with `--yes`.

To apply after the user's yes:

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-setup.sh $ARGUMENTS --yes
```

## The signing key

The library publishes only commits signed with an SSH key from its allowed-signers list. The script never creates a key; it reports the one in `signingKey` of the config (or given with `--signing-key PATH`, which `--yes` writes into the config; an existing `signingKey` is kept when the config is rewritten). When the key is present it prints the public line for the library administrator:

```
<label> namespaces="git" <public key>
```

When it is missing or not configured it prints how to create one (`ssh-keygen -t ed25519 -f <path> -C <label>`), where to put it and why. Show this to the user and let them run `ssh-keygen` themselves; a passphrase-protected key must be held by ssh-agent and configured by its `.pub` file.

## Rules

- Never ask the user to paste a key into the chat and never pass one to the script. The key is stored by the user with `agents-store auth set <key> --registry <registry>` in their own terminal; it is issued at `<registry>/dashboard/tokens`. Do not suggest `agents-store login`: in 0.2.0 its browser device flow can hang when no token is stored.
- A failed `whoami` right after setup only means that no key is stored yet.
- Only an `https://` registry is accepted: the key is sent to it.
