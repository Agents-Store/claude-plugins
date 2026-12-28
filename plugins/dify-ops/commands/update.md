---
description: Update self-hosted Dify — pre-flight (Weaviate migration gate), back up volumes with the stack down, merge a release tag into dev, sync env, pull images, verify
allowed-tools: ["Read", "Write", "Edit", "Bash", "Glob", "Grep"]
argument-hint: "[tag-or-version|main] [--yes] [--weaviate-staged]"
---

# Dify Update

Update a self-hosted Dify instance without losing data: read what the target release changes, stop the stack and archive `volumes/`, and only then merge the release tag into the local `dev` branch, sync environment variables, pull images and start. Nothing is changed before the plan in Step 3 is printed and confirmed.

The branch model, the backup rules and the rollback this command follows are written down in `${CLAUDE_PLUGIN_ROOT}/skills/update-workflow/SKILL.md`; read it before Step 1.

The Bash tool does not keep shell variables between calls. Step 2 prints `DIFY_ROOT`, `DOCKER_DIR`, `CUR`, `TGT`, `TARGET`, `TARGET_REF` and `STAGED`; carry them into the next block as plain assignments. Step 4 writes everything later steps need to `<backup-dir>/state.env` (paths, branch names, commit ids and the compose project — no secrets), and every block from Step 5 on starts with `set -a; . <backup-dir>/state.env; set +a`.

## Arguments

`$ARGUMENTS` — an optional target plus flags:

- a release tag such as `1.17.1`. Dify tags carry no `v` prefix; GitHub release titles read `v1.17.1`, so a leading `v` is dropped
- `main` — merge `origin/main`. Its deployment files track development and can drift from the latest release; use it only when asked
- empty — the latest stable tag (`MAJOR.MINOR.PATCH`). `rc`, `alpha` and `beta` tags are never picked
- `--yes` — apply right after printing the plan, without the confirmation question. It never skips the Weaviate STOP, the KnowledgeFS question, the dirty-tree question or conflict resolution
- `--weaviate-staged` — you already stepped the bundled Weaviate volume up to the version the target release pins (`1.39.2` for 1.17.1, `1.39.13` from 1.18.0) with the official runbook (Step 2, check 5). It lifts that one STOP and nothing else

## Step 1: Detect Working Directory

Determine whether the user is in `dify/` or in `dify/docker/`.

```bash
if [ -f "docker-compose.yaml" ] && [ -f ".env.example" ]; then
  DOCKER_DIR="$(pwd)"
  DIFY_ROOT="$(dirname "$(pwd)")"
elif [ -d "docker" ] && [ -f "docker/docker-compose.yaml" ]; then
  DOCKER_DIR="$(pwd)/docker"
  DIFY_ROOT="$(pwd)"
else
  echo "ERROR: Cannot find Dify Docker setup."
  echo "Run this from dify/ or dify/docker/ directory."
  exit 1
fi
echo "DIFY_ROOT=$DIFY_ROOT"
echo "DOCKER_DIR=$DOCKER_DIR"
```

## Step 2: Pre-flight (read-only)

Five checks. None of them changes the working tree, the containers or the volumes.

**1. Git state.** Run from `DIFY_ROOT`:

```bash
cd "$DIFY_ROOT"
git rev-parse --git-dir >/dev/null 2>&1 || { echo "ERROR: Not a git repo"; exit 1; }
START_BRANCH=$(git branch --show-current)          # empty = detached HEAD
START_COMMIT=$(git rev-parse HEAD)
DEV_TIP=$(git rev-parse -q --verify refs/heads/dev || echo "$START_COMMIT")   # dev's tip before the merge; dev is created from HEAD when absent
echo "Branch: ${START_BRANCH:-detached HEAD}   Commit: $START_COMMIT   dev tip: $DEV_TIP"
git show-ref --verify --quiet refs/heads/dev && echo "dev branch: present" || echo "dev branch: MISSING"
DIRTY=$(git status --porcelain)
[ -n "$DIRTY" ] && { echo "WARNING: Uncommitted changes:"; git status --short; }
```

- Dirty tree — ask: (1) commit first, (2) stash (`git stash`, run in Step 5 right before the merge; record `STASHED=true`), (3) abort.
- `dev` missing — the official `git clone --branch <tag>` leaves a detached HEAD and no `dev`. Tell the user Step 5 will run `git switch -c dev` before merging.
- The rollback resets `dev` to `DEV_TIP`, never to `HEAD`: when the update starts on `main` or on a detached HEAD, `HEAD` is not where `dev` is, and resetting `dev` to it would throw away the user's customization commits. It then returns to `START_BRANCH` (or `START_COMMIT`).

**2. Docker Compose >= 2.35.0** (1.19.0 raised the minimum: below it a root `.env` value does not override the defaults files of a service):

```bash
CV=$(docker compose version --short 2>/dev/null | sed 's/^v//')
[ "$(printf '%s\n' "$CV" 2.35.0 | sort -V | head -1)" = 2.35.0 ] || { echo "ERROR: Docker Compose >= 2.35.0 required (found: ${CV:-none})"; exit 1; }
```

**3. Docker project name** — read it from the labels of the running `api` container of this directory, never parse container names:

```bash
cd "$DOCKER_DIR"
PROJECT_NAME=$(docker ps --filter "label=com.docker.compose.service=api" \
  --filter "label=com.docker.compose.project.working_dir=$DOCKER_DIR" \
  --format '{{.Label "com.docker.compose.project"}}' 2>/dev/null | head -1)
echo "Docker project: ${PROJECT_NAME:-none running — compose default (directory name, usually docker)}"
```

If `PROJECT_NAME` is set, every `docker compose` call must run with `export COMPOSE_PROJECT_NAME="$PROJECT_NAME"`; without it a compose command in a block of its own addresses the default project (the directory name), and `down` stops nothing. Step 4 re-detects the project, exports it and saves it in `state.env`.

**4. Target and versions.** Resolve the tag, then read the Dify version from the compose file of the target and of the current checkout:

```bash
cd "$DIFY_ROOT"
git fetch origin --tags            # moves remote-tracking refs and tags, never the working tree
STABLE='^[0-9]+\.[0-9]+\.[0-9]+$'
REQ=""; YES=no; STAGED=no          # parsed from the arguments; an empty REQ means the latest stable tag
for a in $ARGUMENTS; do
  case "$a" in --yes) YES=yes ;; --weaviate-staged) STAGED=yes ;; *) REQ="$a" ;; esac
done
case "$REQ" in
  "")   TARGET=$(git tag --list | grep -E "$STABLE" | sort -V | tail -1); TARGET_REF="$TARGET" ;;
  main) TARGET=main; TARGET_REF=origin/main ;;
  *)    TARGET="${REQ#v}"; TARGET_REF="$TARGET" ;;
esac
git rev-parse -q --verify "$TARGET_REF^{commit}" >/dev/null || {
  echo "ERROR: '$TARGET_REF' not found. Latest stable tags:"
  git tag --list | grep -E "$STABLE" | sort -V | tail -5
  exit 1; }
TGT=$(git show "$TARGET_REF:docker/docker-compose.yaml" | grep -m1 -oE 'langgenius/dify-api:[0-9][^ ]*' | cut -d: -f2)
CUR=$(grep -m1 -oE 'langgenius/dify-api:[0-9][^ ]*' "$DOCKER_DIR/docker-compose.yaml" | cut -d: -f2)
echo "Current: ${CUR:-unknown}   Target: $TARGET (images $TGT)"
```

An explicit pre-release tag is allowed with a warning that it is not for production.

**5. Weaviate migration gate.** From Dify 1.17.1 the bundled Weaviate server moves from `1.27.0` to `1.39.2` (`1.39.13` from 1.18.0). An existing data volume cannot cross 12 minor versions in one step; pulling and restarting silently and permanently breaks vector search. The gate fires only for a bundled Weaviate that holds data, an update that crosses `1.17.1`, and no `--weaviate-staged`. A fresh install, an external Weaviate and every other `VECTOR_STORE` are not affected.

```bash
cd "$DOCKER_DIR"
VS=$(grep -E '^VECTOR_STORE=' .env 2>/dev/null | tail -1 | cut -d= -f2); VS=${VS:-weaviate}
WV_DATA=no
if [ -d volumes/weaviate ] && { [ -n "$(ls -A volumes/weaviate 2>/dev/null)" ] || [ ! -r volumes/weaviate ]; }; then WV_DATA=yes; fi
older() { [ "$(printf '%s\n' "$1" "$2" | sort -V | head -1)" != "$2" ]; }   # true when $1 < $2; an empty $1 counts as older
# CUR, TGT and STAGED come from check 4
if [ "$VS" = weaviate ] && [ "$WV_DATA" = yes ] && [ "$STAGED" != yes ] \
   && older "$CUR" 1.17.1 && { [ -z "$TGT" ] || ! older "$TGT" 1.17.1; }; then
  echo "STOP: this update crosses Dify 1.17.1 and the bundled Weaviate moves 1.27.0 -> 1.39.x."
  echo "An existing volume cannot jump 12 minor versions; a plain pull + up -d breaks vector search silently."
  echo "Nothing was changed. Runbook: https://docs.dify.ai/en/self-host/deploy/troubleshooting/weaviate-server-migration-path"
  exit 1
fi
echo "Weaviate gate: pass (VECTOR_STORE=$VS, volumes/weaviate data: $WV_DATA)"
```

On STOP do not run Step 4 or later: no merge, no `docker compose up -d`. Hand the user the runbook (summary in the `update-workflow` skill: back up the volume, step through every minor `1.27` → `1.38`, land on the version the target release pins (`1.39.2` for 1.17.1, `1.39.13` from 1.18.0 — not a newer patch), always stop with `docker compose stop -t -1 weaviate`, never `docker kill` or `rm -f`), then offer three ways forward and ask which one:

1. Follow the runbook, confirm with `/v1/meta` that the server reports the version the target pins, then run `/dify-ops:update <tag> --weaviate-staged`.
2. Update only to a release below `1.17.1` (for example `1.17.0`); the gate does not fire there.
3. Move to another vector store or an external Weaviate first (re-index the knowledge bases), then update.

If `CUR` or `TGT` could not be read the gate fails closed and stops the same way.

**Release notes for every step.** For each stable tag after `CUR` up to the target, show only the sections that matter (the headings vary by release: breaking changes, environment variable or configuration changes, database migrations, upgrade guide; since 1.21.0 the top-level headings are HTML `<h2>` tags, not `##` lines):

```bash
cd "$DIFY_ROOT"
git tag --list | grep -E "$STABLE" | sort -V | awk -v lo="$CUR" -v hi="$TARGET" 'p{print} $0==lo{p=1} $0==hi{exit}' | while read -r T; do
  echo "=== $T ==="
  gh release view "$T" -R langgenius/dify --json body -q .body 2>/dev/null \
    | awk 'BEGIN { N = "(breaking changes|environment variable changes|configuration and integration changes|database migrations|upgrade guide)" }
         { l = tolower($0) }
         l ~ ("^(##+ |<h[23][^>]*>)" N) { p = 1 }
         l ~ /^(## |<h2)/ && l !~ ("^(## |<h2[^>]*>)" N) { p = 0 }
         l ~ /^### (detailed changes|developer spotlight)/ { p = 0 }
         p'
done
```

Without `gh`, give the links `https://github.com/langgenius/dify/releases/tag/<tag>` instead. Summarise renamed or removed variables, changed defaults, new services, slow or irreversible migrations; the upgrade steps depend on the release.

**KnowledgeFS (target 1.21.1 or newer).** Community Edition 1.21.1 removes the bundled KnowledgeFS services. When `grep -cE '^COMPOSE_PROFILES=.*knowledge-fs' "$DOCKER_DIR/.env"` is not 0, name in IMPACT that they will not start again, ask the user to back up the KnowledgeFS database if it lives outside `volumes/`, and get an explicit go, also with `--yes`. Keep the profiles until Step 4 has stopped the stack, so `down` still removes those containers.

## Step 3: Plan (dry run)

Print the plan with all eight blocks, then stop and ask "Apply this plan?" unless `--yes` was given.

```text
DIFY UPDATE PLAN   <CUR> -> <TARGET>
TARGET    <DIFY_ROOT> · compose project <PROJECT_NAME> · merge <TARGET_REF> into dev
PRECHECK  tree clean · Compose >= 2.35.0 · Weaviate gate: pass | n/a (<VECTOR_STORE>) · release notes read
CHANGE    git merge <TARGET_REF> · env sync (.env, envs/) · docker compose pull, one-off DB migration, up -d
BACKUP    <backup-dir>: docker-compose.yaml, .env, volumes.tgz — the whole stack is down while volumes/ is archived
IMPACT    downtime from stop to up · running jobs finish first · DB migrations are one-way · <changed env defaults, new or removed services>
VALIDATE  docker compose ps · HTTP check · test retrieval in one knowledge base · model providers list
ROLLBACK  restore <backup-dir>, put dev back at <DEV_TIP>, return to <START_BRANCH> (command below)
APPLY     --yes, or the user's explicit go
```

Print the exact ROLLBACK command with the real values filled in — one runnable line, because git alone cannot undo a database migration:

```bash
export COMPOSE_PROJECT_NAME=<project> && cd <DOCKER_DIR> && docker compose down && git -C <DIFY_ROOT> checkout -f dev && git -C <DIFY_ROOT> reset --hard <dev-tip> && git -C <DIFY_ROOT> checkout <start-branch-or-commit> && cp -p <backup-dir>/.env .env && sudo mv volumes "volumes.failed-$(date +%s)" && mkdir volumes && sudo tar -xzpf <backup-dir>/volumes.tgz -C volumes && docker compose up -d
```

`<project>` is the compose project from Step 2 (the directory name when none was running). `<dev-tip>` is `DEV_TIP`, the commit `dev` pointed at before the merge. `<start-branch-or-commit>` is `START_BRANCH`, or `START_COMMIT` when the update started on a detached HEAD. `<backup-dir>` is the directory Step 4 creates. Drop `sudo` when running as root; if the update was stashed, run `git stash pop` afterwards.

## Step 4: Backup, stack down

Order matters: stop, archive, and only then change anything. The archive is taken from stopped containers, so postgres and Weaviate files are consistent.

Drain the workers first (the 1.21.1 upgrade guide asks for it): tell the user to stop submitting work and to let running workflows finish. The block stops nginx and Beat, then stops the API and workers without a timeout, so it can outlast the Bash tool's default limit: run it with a long timeout or in the background and wait for it to end.

```bash
cd "$DOCKER_DIR"
umask 077                                                  # the archive holds the database and the storage key
SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO=sudo
TARGET="<TARGET>"; TARGET_REF="<TARGET_REF>"               # from Step 2
# git state for the rollback — nothing has touched git yet
START_BRANCH=$(git -C "$DIFY_ROOT" branch --show-current)
START_COMMIT=$(git -C "$DIFY_ROOT" rev-parse HEAD)
DEV_TIP=$(git -C "$DIFY_ROOT" rev-parse -q --verify refs/heads/dev || echo "$START_COMMIT")
# compose project: detect it while the stack is still up, then pin it for every docker compose call below
PROJECT_NAME=$(docker ps --filter "label=com.docker.compose.service=api" \
  --filter "label=com.docker.compose.project.working_dir=$DOCKER_DIR" \
  --format '{{.Label "com.docker.compose.project"}}' 2>/dev/null | head -1)
[ -n "$PROJECT_NAME" ] && export COMPOSE_PROJECT_NAME="$PROJECT_NAME"
VS=$(grep -E '^VECTOR_STORE=' .env 2>/dev/null | tail -1 | cut -d= -f2); VS=${VS:-weaviate}
BACKUP_DIR="${DIFY_BACKUP_DIR:-$(dirname "$DIFY_ROOT")/dify-backups}/$(date +%Y%m%d-%H%M%S)"   # outside the git repository
mkdir -p "$BACKUP_DIR"
for V in DIFY_ROOT DOCKER_DIR BACKUP_DIR TARGET TARGET_REF START_BRANCH START_COMMIT DEV_TIP COMPOSE_PROJECT_NAME; do
  [ -n "${!V}" ] && printf '%s=%q\n' "$V" "${!V}"          # paths, branch names, commit ids: no secrets
done > "$BACKUP_DIR/state.env"
echo "BACKUP_DIR=$BACKUP_DIR   COMPOSE_PROJECT_NAME=${COMPOSE_PROJECT_NAME:-<default>}"
NEED=$($SUDO du -sk volumes | cut -f1); FREE=$(df -Pk "$BACKUP_DIR" | awk 'NR==2{print $4}')
[ "$FREE" -gt "$NEED" ] || { echo "ERROR: not enough free space for the backup (need ${NEED} KB, free ${FREE} KB)"; exit 1; }
cp -p docker-compose.yaml "$BACKUP_DIR/docker-compose.yaml"
[ -f .env ] && cp -p .env "$BACKUP_DIR/.env"               # copied, never printed
FRONT=$(docker compose config --services | grep -E '^(nginx|worker_beat)$' | tr '\n' ' ')
[ -n "$FRONT" ] && docker compose stop -t 120 $FRONT       # no new traffic, no new scheduled jobs
APP=$(docker compose config --services | grep -E '^(api|api_websocket|worker|worker_external_agents)$' | tr '\n' ' ')
[ -n "$APP" ] && docker compose stop -t -1 $APP            # no timeout: the workers finish the jobs they run
[ "$VS" = weaviate ] && docker compose stop -t -1 weaviate  # no timeout: a hard kill silently breaks vector search
docker compose down -t 120                                  # never add -v
# the archive is only consistent when nothing of this stack is running any more
LEFT=$(docker ps -q --filter "label=com.docker.compose.project.working_dir=$DOCKER_DIR"
       [ -n "$COMPOSE_PROJECT_NAME" ] && docker ps -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME")
[ -z "$LEFT" ] || { echo "ABORT: containers of this stack are still running (wrong compose project?). Nothing archived, nothing merged."; exit 1; }
$SUDO tar -czpf "$BACKUP_DIR/volumes.tgz" -C volumes . \
  && $SUDO tar -tzf "$BACKUP_DIR/volumes.tgz" >/dev/null \
  && echo "Backup OK" || { echo "BACKUP FAILED — nothing merged. Bring the stack back with: docker compose up -d"; exit 1; }
ls -l "$BACKUP_DIR"                                         # names and sizes only
```

Never `cat` or print `.env`, the archive listing or the backup directory contents; `volumes/app/storage` can hold the generated `SECRET_KEY`. Keep the backup until the update is verified healthy.

## Step 5: Merge

```bash
set -a; . <backup-dir>/state.env; set +a
cd "$DIFY_ROOT"
git show-ref --verify --quiet refs/heads/dev || git switch -c dev   # official clones are detached HEAD
[ "$(git branch --show-current)" = dev ] || git checkout dev
git merge "$TARGET_REF"
```

If the user chose to stash, run `git stash` right before this block.

**If merge conflicts occur:**

1. List conflicted files: `git diff --name-only --diff-filter=U`
2. Generated or template files — `docker/.env.example`, `docker/docker-compose.yaml`, `docker/docker-compose-template.yaml`, `docker/envs/**/*.defaults`, `docker/envs/**/*.env.example`: take upstream (`git checkout --theirs <path> && git add <path>`). `docker-compose.yaml` is generated by `generate_docker_compose` and a release can add services Dify needs — never keep the old file.
3. The user's customizations move out of those files: ports and most settings into `.env` (host ports are `EXPOSE_NGINX_PORT` and `EXPOSE_NGINX_SSL_PORT`), extra volumes or services into `docker/docker-compose.override.yaml` (Compose reads it automatically; upstream git ignores it), template-level changes into `docker-compose-template.yaml` followed by `./generate_docker_compose` in `docker/`.
4. Other files: show the diff, let the user decide.
5. Stage the resolved files by name and commit: `git add <each resolved path> && git commit -m "Merge <TARGET> into dev"`. Never `git add .`.

## Step 6: Sync env

```bash
set -a; . <backup-dir>/state.env; set +a
cd "$DOCKER_DIR"
if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env from .env.example — set DIFY_AGENT_LOCAL_SANDBOX_AUTH_TOKEN (openssl rand -hex 32) and review security-sensitive values"
elif [ -f dify-env-sync.sh ]; then
  bash dify-env-sync.sh 2>&1 | awk '
    { gsub(/\033\[[0-9;]*m/, "") }
    /^\[[0-9]+\] [A-Za-z_][A-Za-z0-9_]*$/ { key = $2; hide = 0; print; next }
    /^  \.env +[(]current[)]/ {
      val = $0; sub(/^[^:]*: ?/, "", val)
      hide = (key ~ /SECRET|PASSWORD|PASSWD|TOKEN|KEY|CREDENTIAL|DSN|AUTH|URL|URI|JSON|BASE64/) || (tolower(val) !~ /^(true|false|[0-9]+)?$/)
      if (hide) sub(/:.*/, ": ***")
      print; next }
    /^  \.env\.example/ { if (hide) sub(/:.*/, ": ***"); print; next }
    /^  [^ ]/ { if (!hide) print; next }
    /^\[(INFO|SUCCESS|WARNING|ERROR)\]/ { print; next }
    /^$/ { print; next }
    { next }'                                                  # anything else is a continuation line of a multi-line value (a PEM key): never printed
else
  echo "No official script — use the manual algorithm from the env-sync skill"
fi
```

What the official `dify-env-sync.sh` does depends on the release you just merged — the script in the working tree is the target's:

- **1.19.0 and newer:** it backs `.env` up to `env-backup/`, then only **appends** the keys that `.env.example` has and `.env` lacks. Your values, comments and extra keys stay; it names the extra keys it found. Since 1.19.0 the root `.env.example` is a short template (`COMPOSE_PROFILES` and `DIFY_AGENT_LOCAL_SANDBOX_AUTH_TOKEN`), so an old `.env` shows many "extra" keys: that is expected. It never touches `envs/`.
- **1.18.0 and older:** it **rebuilds `.env` from the new `.env.example`** and **drops every key that is not in it** — custom keys, keys that moved into `envs/` and keys removed upstream. Its closing "consider manually removing these variables" warning is misleading: they are already gone (the pre-sync copy is in `<backup-dir>/.env`).

Both versions print the current `.env` value of every differing key. The `awk` filter above shows a value only when it is a number, a boolean or empty and the key name does not look secret; everything else — passwords, tokens, credential-bearing URLs such as `CELERY_BROKER_URL` — prints as `***`. Any other line is the continuation of a multi-line value (a PEM key whose `\n` the script expands) and is dropped. Never run the script without it.

**Check for dropped keys** (a no-op on 1.19.0 and newer). List them by name (never values) and where each belongs:

```bash
set -a; . <backup-dir>/state.env; set +a
cd "$DOCKER_DIR"
DROPPED=$(comm -23 <(grep -oE '^[A-Z_][A-Z0-9_]*' "$BACKUP_DIR/.env" | sort -u) <(grep -oE '^[A-Z_][A-Z0-9_]*' .env | sort -u))
for K in $DROPPED; do
  T=$(grep -rlE "^#? ?$K=" envs --include='*.defaults' --include='*.env.example' 2>/dev/null | sed -E 's/\.(defaults|env\.example)$/.env/' | sort -u | paste -sd' ' -)
  if [ -n "$T" ]; then echo "$K -> $T"; else echo "$K -> .env   (no template declares it: custom, or removed upstream)"; fi
done
```

Ask the user which keys to restore. A key that a file under `envs/` declares goes into the matching `envs/**/*.env` override file (when several are listed, ask which; the file is created if missing); anything else goes into `.env`. A key that nothing declares and that the release notes list as removed stays dropped. Restore by copying the line from the backup, which prints nothing:

```bash
set -a; . <backup-dir>/state.env; set +a
cd "$DOCKER_DIR"
restore() { mkdir -p "$(dirname "$2")"; grep "^$1=" "$BACKUP_DIR/.env" | tail -1 >> "$2"; }   # restore <KEY> <target-file>
restore <KEY> <target-file>
```

Then check these, by key name only (full table in the `env-sync` skill):

- `COMPOSE_PROFILES` contains `collaboration`, or the `api_websocket` service never starts
- `DIFY_AGENT_LOCAL_SANDBOX_AUTH_TOKEN` (required from 1.18.0) is set and not empty; when it is missing or empty, offer to generate one without printing it: `sed -i '/^DIFY_AGENT_LOCAL_SANDBOX_AUTH_TOKEN=$/d' .env && printf 'DIFY_AGENT_LOCAL_SANDBOX_AUTH_TOKEN=%s\n' "$(openssl rand -hex 32)" >> .env`. Keep an existing value unchanged on every later update
- `DIFY_AGENT_API_TOKEN` (1.21.0: an empty token means HTTP 503 from `agent_backend`; Compose falls back to a development token) is set to your own non-empty value in `.env`; when it is missing or empty, offer to generate one without printing it: `sed -i '/^DIFY_AGENT_API_TOKEN=$/d' .env && printf 'DIFY_AGENT_API_TOKEN=%s\n' "$(openssl rand -hex 32)" >> .env`.
- `envs/core-services/shared.env` exists: from 1.20.0 no service loads it. Rename it to `api-worker.env`, or merge only the missing keys when `api-worker.env` exists (existing values win, empty ones included)
- `PLUGIN_DAEMON_KEY` and `PLUGIN_DIFY_INNER_API_KEY`, when you set them, belong in the root `.env` (1.19.0): set in a service file only, they cause HTTP 401 between the plugin daemon and its clients
- `EDITION` was renamed `DEPLOYMENT_EDITION` in 1.17.0
- `DIFY_AGENT_RUN_RETENTION_SECONDS`: the default dropped from 3 days to 2 hours in 1.17.1; an old pinned value only survives in `.env` (or `envs/core-services/dify-agent.env`), restore it there to keep the old retention
- `OPENAPI_ENABLED`: the default became `true` in 1.20.0 (`/openapi/v1/*` is reachable); set it to `false` in `.env` when you do not use personal access tokens, `difyctl` or MCP clients of `/openapi/v1/mcp`
- MCP sign-in (1.21.1): MCP clients sign in to `/openapi/v1/mcp` over OAuth, on by default, and can register themselves (`OAUTH_DYNAMIC_CLIENT_REGISTRATION_ENABLED=true`; an empty `OAUTH_CLIENT_METADATA_ALLOWED_HOSTS` allows any HTTPS host). Tell the user; `OPENAPI_MCP_ENABLED=false` in `.env` turns the endpoint off, together with its file transfers
- `COMPOSE_PROFILES` (1.21.1): remove `knowledge-fs`, `knowledge-fs-celery` and `knowledge-fs-unstructured`, and drop `knowledge-fs-unstructured-sandbox.compose.yaml` from custom Compose commands

Optional settings: each `envs/**/*.defaults` file is tracked, loaded automatically and replaced by the release; your override is the same name with `.env` (`envs/<group>/<name>.env`) and is never overwritten. For each existing `envs/**/*.env`, compare it with its paired `.defaults` (or, for an optional integration, `.env.example`) and only show new keys. Flag security-sensitive new keys (`*SECRET*`, `*PASSWORD*`, `*KEY*`, `*TOKEN*`) and development defaults (`*-for-dev-only`, `difyai123456`). Ask before appending anything.

## Step 7: Pull and start

The compose files have no `build:` sections (couchbase aside), so images are pulled, not built. The database migration runs as a one-off container of the `api` image, and the stack starts only when it succeeded (the 1.21.1 upgrade guide; older images support the same mode):

```bash
set -a; . <backup-dir>/state.env; set +a
cd "$DOCKER_DIR"
docker compose config -q \
  && docker compose pull \
  && docker compose run --rm -T -e MODE=migration -e MIGRATION_ENABLED=true api \
  && docker compose up -d
```

If it fails, do not start the new services: show the error and offer the ROLLBACK command. A deployment that runs migrations through its own process uses that instead of the one-off container.

Keep `MIGRATION_ENABLED=true` so the start-up check still runs; the first start after a release can take minutes. Apply every env-file change with `docker compose up -d`: `docker compose restart` does not reload env files. Dify's own notes for 1.18.0 and newer also ask for matching images of the API, workers, web and Agent services at the same release — a full `pull` and `up -d` does that.

Targets between 1.15 and 1.17.0, on an install upgraded from before 1.15, also need the one-time `flask data-migrate legacy-model-types` step from their upgrade notes (see the `update-workflow` skill); 1.17.1 and newer do it automatically.

## Step 8: Verify

```bash
set -a; . <backup-dir>/state.env; set +a
cd "$DOCKER_DIR"
sleep 15
docker compose ps
docker compose exec -T api flask db current    # 1.21.1: f4073687493a
PORT=$(grep -E '^EXPOSE_NGINX_PORT=' .env 2>/dev/null | tail -1 | cut -d= -f2); PORT=${PORT:-80}
curl -s -o /dev/null -w "HTTP %{http_code}" "http://localhost:${PORT}/" && echo " — Dify reachable" || echo " — not reachable yet (may still be starting)"
```

Every service is `Up` or `healthy`; `init_permissions` shows `Exited (0)` and that is normal. Then ask the user to run a test retrieval against a knowledge base (getting chunks back proves the vector index survived — an object count does not) and to confirm the model providers still list their models.

## Step 9: Summary

Print:

- Previous version and commit (`DEV_TIP`) → target version and commit
- Branch and merge source
- Backup directory and archive size
- New or changed env variables (count and any needing attention)
- Conflicts resolved (if any)
- Docker project name and container status
- The ROLLBACK command from Step 3 with a warning: it restores the volumes from the backup; database migrations are not reversible any other way

If stashed earlier: `git stash pop` and show the result.
