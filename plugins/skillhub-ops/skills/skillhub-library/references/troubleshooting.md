# Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `whoami` fails or says unauthorized | no key stored, wrong registry, or the key was revoked | issue a key at `<registry>/dashboard/tokens`, run `agents-store auth set <key>`, check `registry` in the config |
| publish exits 3 | the skill text names a client shelf and the target is the shared shelf | publish to that client's shelf (`--shelf`), remove the name, or pass `--allow-client-names` if the mention is intended |
| publish: "shelf ... is not in shelves.json" | typo, or the shelf was never created | add it to `shelves.json` in the skills repository first (a normal commit) |
| publish: "the rebase was aborted" | someone changed the same skill since your checkout | run the printed `git reset --hard origin/main` for the checkout, re-run the publish; the source folder is untouched |
| publish: "checkout has uncommitted changes" | the cache clone was edited by hand | discard or commit those edits in the checkout, re-run |
| published, but the registry shows the old version | the server timer has not run yet | wait a few minutes, then `agents-store skill search <name>` |
| sync: "local changes - publish them or re-run with --force" | the installed copy was edited in place | publish the edit, or re-run with `--force` to replace it |
| sync: CONFLICT on a skill | a folder with that name exists without the marker (the project's own skill), or from another shelf | rename the own skill or the entry; the sync never overwrites it |
| sync: "refused entry" | the list has an entry that is not `<shelf>/<skill>[@version]` | fix the line; nothing was changed |
| a pinned project does not get the new version | pinned on purpose | `/skillhub-ops:add <shelf>/<skill>@<new-version>` |
