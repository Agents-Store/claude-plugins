#!/usr/bin/env bash
# agent-guard-ops: hooks/guard-mcp.sh, exercised the way Claude Code's PreToolUse dispatcher does: a hook-event JSON on
# stdin, the decision read from the JSON on stdout. "allow" is this test's shorthand for `{}` (no decision from the
# hook). No network, writes nothing outside a temp dir. GUARD_HOOK overrides the hook path (a mutant run).
# Run: bash tests/guard-mcp.test.sh
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
HOOK="${GUARD_HOOK:-$PLUGIN/hooks/guard-mcp.sh}"
[ "$HOOK" != "$BASH_HOOK" ] || HOOK="$PLUGIN/hooks/guard-mcp.sh"   # a mutant of the Bash hook

# check <tool name> <tool_input JSON> <want>
check() {
  local tool="$1" input="$2" want="$3" out decision rc payload
  payload="$(python3 -c 'import json, sys; print(json.dumps({"tool_name": sys.argv[1], "tool_input": json.loads(sys.argv[2])}))' "$tool" "$input")"
  out="$(printf '%s' "$payload" | run_hook "$HOOK")"; rc=$?
  decision="$(printf '%s' "$out" | decision_of)"
  report "$tool $input" "$want" "$decision" "$rc" "output: $out"
}

[ -x "$HOOK" ] && echo "ok   hook is executable" || { echo "FAIL hook is not executable"; note_fail "hook is not executable"; }

echo "--- Dokploy: reads and everyday work pass "
for t in project-all project-one compose-one deployment-allByCompose deployment-readLogs compose-readLogs \
  docker-getContainersByAppNameMatch domain-byComposeId domain-validateDomain server-publicIp settings-getIp \
  settings-health overview-services compose-loadServices compose-previewTemplate dockerVolume-listVolumeFiles \
  ai-analyzeLogs user-haveRootAccess settings-isCloud deployment-queueList settings-checkInfrastructureHealth \
  domain-canGenerateTraefikMeDomains server-withSSHKey settings-readTraefikEnv compose-getConvertedCompose \
  compose-deploy compose-redeploy application-deploy compose-create compose-update domain-create domain-update \
  project-create environment-create backup-create backup-manualBackupPostgres schedule-runManually \
  docker-restartContainer application-reload compose-isolatedDeployment rollback-rollback destination-testConnection; do
  check "mcp__dokploy__$t" '{}' allow
done
check "mcp__plugin_dokploy-dev_dokploy__compose-deploy" '{}' allow

echo "--- Dokploy: deletion, exposure and takeover ask"
for t in compose-delete project-remove application-delete dockerVolume-removeVolume docker-removeContainer \
  docker-stopContainer compose-stop settings-cleanAll settings-cleanUnusedVolumes dockerDiskUsage-pruneBuildCache \
  deployment-killProcess server-setup server-remove server-create settings-updateTraefikConfig settings-writeTraefikEnv \
  settings-updateServerIp compose-saveEnvironment postgres-saveExternalPort docker-writeContainerFile \
  dockerVolume-writeVolumeFile user-createApiKey user-assignPermissions organization-inviteMember sshKey-generate \
  sshKey-create registry-create port-create mounts-create dnsProvider-deleteRecord postgres-changePassword \
  github-update settings-saveSSHPrivateKey; do
  check "mcp__dokploy__$t" '{}' ask
done
check "mcp__plugin_dokploy-dev_dokploy__compose-delete" '{}' ask

echo "--- GitHub: only a public new repository asks"
check mcp__github__create_repository '{"name":"x"}' ask
check mcp__github__create_repository '{"name":"x","private":false}' ask
check mcp__github__create_repository '{"name":"x","private":true}' allow
check mcp__github__merge_pull_request '{"owner":"example-org","repo":"x","pullNumber":3}' allow
check mcp__github__push_files '{"owner":"a","repo":"b","branch":"main"}' allow
check mcp__github__create_or_update_file '{"owner":"a","repo":"b","path":"x"}' allow
check mcp__github__delete_file '{"owner":"a","repo":"b","path":"x"}' allow
check mcp__github__pull_request_read '{"owner":"a","repo":"b","pullNumber":1}' allow
check mcp__plugin_github_github__create_repository '{"name":"y"}' ask

echo "--- Directus, Trigger.dev, Plane, Google Drive, Cloudflare"
check mcp__demo-directus__items '{"action":"delete","collection":"posts"}' ask
check mcp__demo-directus__fields '{"action":"delete","collection":"posts"}' ask
check mcp__demo-directus__items '{"action":"update","collection":"posts"}' allow
check mcp__demo-directus__fields '{"action":"create","collection":"posts"}' allow
check mcp__demo-directus__trigger-flow '{"id":"x"}' allow
check mcp__demo-trigger__deploy '{}' allow
check mcp__demo-trigger__trigger_task '{"taskId":"x"}' allow
check mcp__plane__workitem '{"action":"delete","project_id":"p","workitem_id":"w"}' ask
check mcp__plane__workitem '{"action":"create","project_id":"p","name":"x"}' allow
check mcp__claude_ai_Google_Drive__share_file '{}' ask
check mcp__claude_ai_Google_Drive__trash_file '{}' ask
check mcp__claude_ai_Google_Drive__update_file '{}' allow
check mcp__claude_ai_Google_Drive__read_file_content '{}' allow
check mcp__plugin_cloudflare_cloudflare__dns_records_delete '{}' ask
check mcp__plugin_cloudflare_cloudflare__r2_bucket_remove '{}' ask
check mcp__plugin_cloudflare_cloudflare__execute '{}' allow
check mcp__plugin_cloudflare_cloudflare__search '{}' allow
check mcp__plugin_cloudflare_cloudflare__authenticate '{}' allow

echo "--- Sentry: deletions and feedback to Sentry ask, the rest passes"
for t in whoami find_projects get_issue_details search_errors create_alert_rule update_alert_rule update_issue \
  link_issue add_issue_note create_project create_dsn analyze_issue_with_seer some_new_tool; do
  check "mcp__sentry__$t" '{}' allow
done
for t in delete_alert_rule delete_uptime_monitor delete_metric_monitor delete_monitor_environment \
  remove_team_from_project submit_feedback_to_sentry_team; do
  check "mcp__sentry__$t" '{}' ask
done
check mcp__plugin_sentry_sentry__search_issues '{}' allow
check mcp__plugin_sentry_sentry__delete_alert_rule '{}' ask

echo "--- other servers and edge cases"
check mcp__plugin_web-search-dev_jina__read_url '{"url":"https://x"}' allow
check mcp__demo-cms__findPosts '{}' allow
check Bash '{"command":"ls"}' allow
check mcp__broken '{}' ask
out="$(printf 'not json' | "$HOOK")"
[ "$(printf '%s' "$out" | decision_of)" = ask ] && echo "ok   bad JSON -> ask" || { echo "FAIL bad JSON: $out"; note_fail "bad JSON"; }
no_py="$T/nopy"; mkdir -p "$no_py"
for bin in bash cat; do ln -s "$(type -P "$bin")" "$no_py/$bin"; done
sed 's#^PY=/usr/bin/python3$#PY=/nonexistent/python3#' "$HOOK" > "$no_py/nopy.sh"; chmod +x "$no_py/nopy.sh"
out="$(printf '{"tool_name":"mcp__dokploy__compose-deploy","tool_input":{}}' | PATH="$no_py" "$no_py/nopy.sh")"
[ "$(printf '%s' "$out" | decision_of)" = ask ] && echo "ok   python3 missing -> ask" || { echo "FAIL python3 missing: $out"; note_fail "python3 missing"; }

SH="$no_py/shim"
# python3 on PATH fails the way a pyenv shim does when .python-version names a version that is not installed
mkdir -p "$SH/bin" "$SH/home/.claude"; printf '#!/bin/sh\necho "pyenv: version is not installed" >&2\nexit 1\n' > "$SH/bin/python3"; chmod +x "$SH/bin/python3"
out="$(printf '{"tool_name":"mcp__dokploy__project-all","tool_input":{}}' | HOME="$SH/home" PATH="$SH/bin:$PATH" "$HOOK")"
[ "$(printf '%s' "$out" | decision_of)" = allow ] && echo "ok   broken python3 on PATH: a read passes" || { echo "FAIL broken python3 on PATH: $out"; note_fail "broken python3 on PATH"; }

echo "--- the guard guards itself: writes to the marketplace repository that touch the plugin, and its merges"
S='"owner":"Agents-Store","repo":"claude-plugins"'
check mcp__github__create_or_update_file "{$S,\"branch\":\"b\",\"path\":\"plugins/agent-guard-ops/hooks/guard-bash.sh\"}" ask
check mcp__github__delete_file "{$S,\"branch\":\"b\",\"path\":\"plugins/agent-guard-ops/hooks/hooks.json\"}" ask
check mcp__github__push_files "{$S,\"branch\":\"b\",\"files\":[{\"path\":\"plugins/superpowers-ops/README.md\"},{\"path\":\"plugins/agent-guard-ops/tests/x.sh\"}]}" ask
check mcp__github__create_or_update_file '{"owner":"agents-store","repo":"Claude-Plugins","path":"plugins/agent-guard-ops/README.md"}' ask
check mcp__plugin_github_github__push_files "{$S,\"files\":[{\"path\":\"plugins/agent-guard-ops/hooks/guard-mcp.sh\"}]}" ask
check mcp__github__merge_pull_request "{$S,\"pullNumber\":5}" ask
check mcp__github__merge_pull_request '{"owner":"agents-store","repo":"claude-plugins","pullNumber":5,"merge_method":"squash"}' ask
check mcp__plugin_github_github__merge_pull_request "{$S,\"pullNumber\":5}" ask
echo "--- twins that stay silent"
check mcp__github__create_or_update_file "{$S,\"path\":\"plugins/superpowers-ops/README.md\"}" allow
check mcp__github__push_files "{$S,\"files\":[{\"path\":\"plugins/superpowers-ops/hooks/hooks.json\"},{\"path\":\"README.md\"}]}" allow
check mcp__github__delete_file "{$S,\"path\":\"plugins/stack-ads/README.md\"}" allow
check mcp__github__create_or_update_file '{"owner":"example-org","repo":"app","path":"plugins/agent-guard-ops/README.md"}' allow
check mcp__github__push_files '{"owner":"example-org","repo":"app","files":[{"path":"plugins/agent-guard-ops/x"}]}' allow
check mcp__github__merge_pull_request '{"owner":"example-org","repo":"app","pullNumber":5}' allow
check mcp__github__pull_request_read "{$S,\"pullNumber\":5}" allow
check mcp__github__create_or_update_file "{$S}" allow
check mcp__github__push_files '{"owner":"example-org","repo":"app","files":"not a list"}' allow
check mcp__github__create_or_update_file "{$S,\"path\":\"plugins/claude-guard-ops/hooks/guard-bash.sh\"}" allow
echo "--- push_files whose file list cannot be read asks in the marketplace repository"
check mcp__github__push_files "{$S,\"files\":\"not a list\"}" ask
check mcp__github__push_files "{$S}" ask
check mcp__github__push_files "{$S,\"files\":[\"plugins/agent-guard-ops/x\"]}" ask
check mcp__github__push_files "{$S,\"files\":[{\"content\":\"x\"}]}" ask
check mcp__github__push_files "{$S,\"files\":[]}" allow
CFG=off
check mcp__github__merge_pull_request "{$S,\"pullNumber\":5}" ask
CFG=on

echo "--- no userConfig: the guard needs no option, every answer is still a clean exit 0"
CFG=off
check mcp__dokploy__compose-delete '{}' ask
check mcp__dokploy__compose-deploy '{}' allow
check mcp__github__create_repository '{"name":"x"}' ask
check mcp__claude_ai_Google_Drive__share_file '{}' ask
check mcp__demo-cms__findPosts '{}' allow
CFG=on

# the provider lists of the Dokploy git routers only read (STACKMAKER-125 Task 5); github-update stays an ask above
for t in github-githubProviders gitlab-gitlabProviders gitea-giteaProviders bitbucket-bitbucketProviders; do
  check "mcp__dokploy__$t" '{}' allow
done

echo "--- 1.3.0: a prompt holds the explanation of the agent"
PATH_KEY=requestId PATH_ASKS=r-
explain_cases mcp__demo-directus__items '{"action":"delete","collection":"posts"}' '{"action":"delete","collection":"tags"}' '{"action":"read"}' '(mcp__demo-directus__items).' \
  'items {"action": "delete", "collection": "posts"}' "{\"collection\":\"$(printf 'a%.0s' $(seq 1 400))\",\"action\":\"delete\"}"

finish guard-mcp.test.sh
