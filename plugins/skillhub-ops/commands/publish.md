---
description: Publish a skill folder to a shelf of the skills registry through the skills repository (a signed git commit and push), with a client-name guard and a rebase on a rejected push
argument-hint: "<skill-dir> [--shelf NAME] [--message TEXT] [--yes] [--allow-client-names] [--allow-files] [--overwrite-newer]"
allowed-tools: ["Bash", "Read", "Skill"]
---

# Publish a skill

Load `${CLAUDE_PLUGIN_ROOT}/skills/skillhub-library/SKILL.md` first. Publishing is a `git push` of a **signed commit** to the skills repository; a server timer then publishes every signed change on `main` to the registry, so the new version appears within a few minutes. The library publishes only commits signed with an SSH key from its allowed-signers list, so the machine config needs a `signingKey` (see below). The script is a **dry run unless `--yes` is present**: run it without `--yes`, show the plan, apply only after the user agrees.

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-publish.sh $ARGUMENTS
```

The plan has eight blocks; show them as they are:

- `TARGET` - the skill, the shelf, the source folder, the skills repository and the checkout.
- `PRECHECK` - `SKILL.md` has `name` and `description`, the name format, no symlinks, no secret-looking files, the shelf is listed in `shelves.json`, the client-name guard, the last commit on the skill's folder (author, date, subject) and a loud warning when that commit is newer than the copy the source was installed from, and the signing key: its path and fingerprint, or "--yes will refuse" when no usable key is configured.
- `CHANGE` - the file names added (A), modified (M) and deleted (D) under `skills/<shelf>/<name>/`, mode changes, the commit message and the signature (SSH, key fingerprint).
- `BACKUP` - the git history of the skills repository keeps the previous state, but the folder is replaced wholesale by your copy: git does not stop you from overwriting a newer change.
- `IMPACT` - members of the shelf see the new version after the server timer ran; projects that follow the latest version get it on their next sync, pinned ones keep theirs.
- `VALIDATE` - after a few minutes, `agents-store skill search <name>`, then `/skillhub-ops:status` in a project.
- `ROLLBACK` - after `--yes` the script prints the one runnable line with the real hash: `git -C <checkout> -c gpg.format=ssh -c user.signingkey=<key> revert -S --no-edit <sha> && git -C <checkout> push origin HEAD:main`. The revert is signed with the same key, because the server publishes only signed commits; an unsigned revert would be refused. A version that already reached the registry stays there; remove it with `agents-store skill remove <shelf>/<skill> --remote`.
- `APPLY` - the same command with `--yes`.

To apply after the user's yes:

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-publish.sh $ARGUMENTS --yes
```

## The signing key

The commit is made with `git -c gpg.format=ssh -c user.signingkey=<key> commit -S`, and before anything is pushed the script verifies the new commit's signature against the public half of that key (an allowed-signers file made in a private temporary folder). If it does not verify, the local commit is undone and nothing is pushed. A rebase after a rejected push signs and verifies the rewritten commit again.

`signingKey` is an optional field of the machine config (`~/.config/agents-store/skillhub.json`): the path of an SSH private key file, or of a public key file whose private half ssh-agent holds (use this for a key with a passphrase). `~` is expanded; any other path must be absolute (a relative one is refused: it would mean a different file in each folder). Without a usable key a dry run still works and its plan says `--yes` will refuse; `--yes` refuses before it clones, commits or pushes anything, and prints how to create a key:

```bash
ssh-keygen -t ed25519 -f ~/.config/agents-store/skills-signing-key -C <label>
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-setup.sh --signing-key ~/.config/agents-store/skills-signing-key --yes
```

Then the public line that `/skillhub-ops:setup` prints (`<label> namespaces="git" <public key>`) goes to the library administrator, who adds it to the server's allowed-signers list. Never create the key for the user without asking, and never print or copy the private half.

## Exit codes and what to do

- `3` - the skill text names a client shelf while the target is the shared shelf. Do not add `--allow-client-names` on your own: ask the user whether the skill belongs on that client's shelf (`--shelf <client>`), whether the name should be removed, or whether the mention is intended.
- `1` with "rebase was aborted" - someone changed the same skill. Tell the user the one reset command the script printed, then re-run.
- `1` with "replacing someone's newer change" - the folder was committed by someone after your copy was installed. Show the user the last commit and the diff, and let them decide; `--overwrite-newer` replaces it on purpose.
- `1` with "look like secrets" - a `.env`, key or `node_modules` file is in the folder. Remove it; `--allow-files` only when the user says it is meant to be published.
- `1` with "refused: no signingKey", "signingKey points to ... which does not exist", "is not an absolute path", "ssh-keygen is not installed" or "cannot read the git version" - no usable signing setup. Show the user the printed steps; do not create a key for them.
- `1` after a signed commit with "allowed-signers" in the hint - the server refused the push; its allowed-signers list must hold the key (the fingerprint is printed). A locked key without ssh-agent fails at once instead of waiting for a passphrase, and an interrupt (Ctrl-C, SIGTERM) puts the checkout back to where it was.
- `1` with "does not verify" - the commit was signed by something other than the configured key (for example ssh-agent offered another one). The local commit was undone; nothing was pushed. Check that `signingKey` is the key the library knows.
- `1` with "ahead of origin/main", "origin differs" or "upstream" - the cache checkout is not in a clean state; the script prints the one recovery line.
- A rejected push is rebased once automatically; a second failure prints the recovery line and exits 1.
