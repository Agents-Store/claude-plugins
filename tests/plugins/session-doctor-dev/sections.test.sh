#!/usr/bin/env bash
# tests/plugins/session-doctor-dev/sections.test.sh — tests of the new sections of session-doctor-dev
# (doctor_events and later). Its own fixture Claude Code profile: the main transcript + a subagent.
# Fake tokens are assembled by concatenation at runtime — there is not a single secret literal in the file.
# No network, no writes outside temp. Run: bash tests/plugins/session-doctor-dev/sections.test.sh
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
SCRIPTS="$ROOT/plugins/session-doctor-dev/skills/audit/scripts"
SCRIPT="$SCRIPTS/session_doctor.py"

PASS=0
FAIL=0

ok()  { PASS=$((PASS + 1)); printf '  ✓ %s\n' "$1"; }
bad() { FAIL=$((FAIL + 1)); printf '  ✗ %s\n' "$1"; }

assert_contains() { case "$2" in *"$1"*) ok "$3" ;; *) bad "$3 — not found: $1" ;; esac; }
assert_missing()  { case "$2" in *"$1"*) bad "$3 — false positive: $1" ;; *) ok "$3" ;; esac; }
assert_eq()       { if [ "$1" = "$2" ]; then ok "$3"; else bad "$3 — expected '$1', got '$2'"; fi; }

for bin in python3 jq; do
  command -v "$bin" >/dev/null 2>&1 || { echo "  ✗ $bin is required"; exit 1; }
done

T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT

SID="aaaaaaaa-1111-""2222-3333-444444444444"
SID2="bbbbbbbb-1111-""2222-3333-444444444444"
SID3="cccccccc-1111-""2222-3333-444444444444"
SID4="dddddddd-1111-""2222-3333-444444444444"
SID5="eeeeeeee-1111-""2222-3333-444444444444"
SID6="ffffffff-1111-""2222-3333-444444444444"
USERID="550e8400-e29b-""41d4-a716-446655440000"   # path fragment of a request URL; split for the gate
PROJ="$T/projects/demo"
CFG="$T/home/.claude-test"
SLUG="$(printf '%s' "$PROJ" | sed 's/[^A-Za-z0-9]/-/g')"
TR="$CFG/projects/$SLUG/$SID.jsonl"
TR2="$CFG/projects/$SLUG/$SID2.jsonl"
TR3="$CFG/projects/$SLUG/$SID3.jsonl"
TR4="$CFG/projects/$SLUG/$SID4.jsonl"
TR5="$CFG/projects/$SLUG/$SID5.jsonl"
TR6="$CFG/projects/$SLUG/$SID6.jsonl"
TOKB="ghp""_$(printf 'B%.0s' {1..36})"        # secret inside a Bash stdout, runtime-built
TOKH="ghp""_$(printf 'H%.0s' {1..36})"        # secret in a request URL / userinfo, runtime-built
TOKA="ghp""_$(printf 'A%.0s' {1..36})"        # assembled at runtime, never a literal credential
TOKREJ="ey""J""$(printf 'r%.0s' {1..14})"".""$(printf 'e%.0s' {1..14})"".""$(printf 'j%.0s' {1..10})"   # JWT-shaped, rejected (401)
TOKOK="okkey_""$(printf 'K%.0s' {1..24})"     # accepted (200), sent as x-api-key
TOKVAR="cmsval_""$(printf 'V%.0s' {1..20})"   # lives only in the fixture settings env as CMS_TOKEN
TOKLIT="qqqpa"'$'"sw0rd""$(printf 'S%.0s' {1..8})""Tail9"   # LITERAL credential with a $ inside (not a variable)
TOKQ1="quoteaa""$(printf 'a%.0s' {1..8})"     # two adjacent quoted runs of ONE header value:
TOKQ2="quotebb""$(printf 'b%.0s' {1..8})"     #   'x-api-key: <Q1>'"<Q2>" — neither is a substring of the joined value
TOKW="webonly_""$(printf 'W%.0s' {1..20})"    # query secret in a WebFetch url only: scrubbed, never a row

TOKTG="123456789:""AAH""$(printf 'd%.0s' {1..32})"   # Telegram bot token shape, runtime-built
LKPW="Pw9""$(printf 'x%.0s' {1..12})"                # DB_PASSWORD value in a Write content
LKEXP="ex9""$(printf 'y%.0s' {1..12})"               # export MY_SECRET_THING value
LKOLD="ol9""$(printf 'z%.0s' {1..12})"               # password in an Edit old_string
LKBODY="bd9""$(printf 'q%.0s' {1..12})"              # api_key in a curl -d body

# ── fixtures ────────────────────────────────────────────────────────────
make_events_fixture() {
  mkdir -p "$PROJ" "$CFG/projects/$SLUG/$SID/subagents"
  cat > "$TR" <<JSONL
{"type":"user","sessionId":"$SID","cwd":"$PROJ","version":"2.1.289","timestamp":"2026-10-04T10:00:00.000Z","message":{"role":"user","content":"<command-message>model</command-message>\n<command-name>/model</command-name>"}}
{"type":"attachment","timestamp":"2026-10-04T10:00:01.000Z","attachment":{"type":"skill_listing","names":["local-skill","hooky:greet"]}}
{"type":"attachment","timestamp":"2026-10-04T10:00:02.000Z","attachment":{"type":"unknown_command_fallback","commandName":"nope:cmd"}}
{"type":"attachment","timestamp":"2026-10-04T10:00:03.000Z","attachment":{"type":"deferred_tools_delta","needsAuthMcpServers":["x"],"failedMcpServers":[{"name":"cms","errorCode":"INVALID_CONFIG","error":"bad url"}]}}
{"type":"attachment","timestamp":"2026-10-04T10:00:04.000Z","attachment":{"type":"invoked_skills","skills":[{"name":"local-skill","path":"/p/SKILL.md","content":"BODYMARK"}]}}
{"type":"assistant","timestamp":"2026-10-04T10:00:05.000Z","message":{"id":"m1","content":[{"type":"text","text":"go"}]}}
{"type":"assistant","timestamp":"2026-10-04T10:00:05.100Z","message":{"id":"m1","content":[{"type":"tool_use","id":"t1","name":"WebFetch","input":{"url":"https://example.test/x"}}]}}
{"type":"assistant","timestamp":"2026-10-04T10:00:05.200Z","message":{"id":"m1","content":[{"type":"tool_use","id":"t1","name":"WebFetch","input":{"url":"https://example.test/x"}}]}}
{"type":"user","timestamp":"2026-10-04T10:00:06.000Z","toolUseResult":{"code":404,"url":"https://example.test/x"},"message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"t1","is_error":true,"content":"Request failed with status code 404 token=$TOKA"}]}}
{"type":"user","isMeta":true,"timestamp":"2026-10-04T10:00:07.000Z","message":{"role":"user","content":[{"type":"text","text":"Base directory for this skill: /p/skills/local-skill\n\nbody"}]}}
{"type":"system","subtype":"api_error","timestamp":"2026-10-04T10:00:08.000Z","retryAttempt":2,"error":{"status":529,"message":"overloaded"}}
{"type":"assistant","timestamp":"2026-10-04T10:00:09.000Z","isApiErrorMessage":true,"apiErrorStatus":429,"error":"rate_limit","message":{"id":"m2","content":[{"type":"text","text":"API Error"}]}}
{"type":"assistant","timestamp":"2026-10-04T10:00:09.500Z","message":{"id":"m3","content":[{"type":"tool_use","id":"t9","name":"Bash","input":{"command":"env"}}]}}
{"type":"user","timestamp":"2026-10-04T10:00:09.600Z","toolUseResult":{"stdout":"LEAKMARK $TOKB","stderr":"","interrupted":false,"durationMs":12},"message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"t9","content":"ok"}]}}
{"type":"assistant","timestamp":"2026-10-04T10:00:09.700Z","message":{"id":"m4","content":[{"type":"tool_use","id":"t8","name":"mcp__x__y","input":{}}]}}
{"type":"user","timestamp":"2026-10-04T10:00:09.800Z","toolUseResult":"Error: boom token=$TOKB","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"t8","is_error":true,"content":"Error: boom"}]}}
{"type":"user","timestamp":"2026-10-04T10:00:09.900Z","message":{"role":"user","content":"<command-name>/clear</command-name>\n<command-message>clear</command-message>"}}
{"type":"user","timestamp":"2026-10-04T10:00:09.950Z","message":{"role":"user","content":"look: <command-name>/quoted</command-name>"}}
{"type":"file-history-snapshot","messageId":"x"}
JSONL
  local sub="$CFG/projects/$SLUG/$SID/subagents/agent-abc123"
  cat > "$sub.jsonl" <<'JSONL'
{"type":"assistant","isSidechain":true,"timestamp":"2026-10-04T10:00:05.500Z","message":{"id":"s1","content":[{"type":"tool_use","id":"u1","name":"Bash","input":{"command":"ls"}}]}}
{"type":"user","isSidechain":true,"timestamp":"2026-10-04T10:00:05.600Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"u1","content":[{"type":"text","text":"file.txt"}]}]}}
JSONL
  printf '{"agentType":"reviewer","description":"Review"}\n' > "$sub.meta.json"
}

# A profile where more than half of the entries are unrecognized: 3 of 4.
make_garbage_fixture() {
  cat > "$TR2" <<JSONL
{"type":"user","sessionId":"$SID2","cwd":"$PROJ","timestamp":"2026-10-04T10:00:00.000Z","message":{"role":"user","content":"hi"}}
{"type":"weird-one","timestamp":"2026-10-04T10:00:01.000Z"}
{"type":"weird-two","timestamp":"2026-10-04T10:00:02.000Z"}
{"type":"weird-three","timestamp":"2026-10-04T10:00:03.000Z"}
JSONL
}

# A skills profile: a user slash command, a model Skill, a subagent Skill, built-in commands, a quotation.
make_skills_fixture() {
  mkdir -p "$CFG/projects/$SLUG/$SID3/subagents"
  cat > "$TR3" <<JSONL
{"type":"user","sessionId":"$SID3","cwd":"$PROJ","timestamp":"2026-10-04T11:00:00.000Z","message":{"role":"user","content":"<command-message>model</command-message>\n<command-name>/model</command-name>"}}
{"type":"attachment","timestamp":"2026-10-04T11:00:01.000Z","attachment":{"type":"skill_listing","names":["listed-skill","dual"]}}
{"type":"user","timestamp":"2026-10-04T11:00:01.500Z","message":{"role":"user","content":"<command-name>/clear</command-name>\n<command-message>clear</command-message>"}}
{"type":"user","timestamp":"2026-10-04T11:00:01.600Z","message":{"role":"user","content":"<command-message>compact</command-message>\n<command-name>/compact</command-name>"}}
{"type":"user","timestamp":"2026-10-04T11:00:02.000Z","message":{"role":"user","content":"<command-message>plugin-dev:create-plugin</command-message>\n<command-name>/plugin-dev:create-plugin</command-name>"}}
{"type":"user","isMeta":true,"timestamp":"2026-10-04T11:00:03.000Z","message":{"role":"user","content":[{"type":"text","text":"Base directory for this skill: /p/skills/create-plugin\n\nbody"}]}}
{"type":"user","timestamp":"2026-10-04T11:00:04.000Z","message":{"role":"user","content":"<command-name>/listed-skill</command-name>"}}
{"type":"user","timestamp":"2026-10-04T11:00:05.000Z","message":{"role":"user","content":"<command-name>/dual</command-name>"}}
{"type":"assistant","timestamp":"2026-10-04T11:00:06.000Z","message":{"id":"a1","content":[{"type":"tool_use","id":"k1","name":"Skill","input":{"skill":"superpowers:brainstorming"}}]}}
{"type":"user","timestamp":"2026-10-04T11:00:06.500Z","toolUseResult":{"success":true,"commandName":"superpowers:brainstorming"},"message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"k1","content":"Launching skill"}]}}
{"type":"assistant","timestamp":"2026-10-04T11:00:07.000Z","message":{"id":"a2","content":[{"type":"tool_use","id":"k2","name":"Skill","input":{"skill":"superpowers:brainstorming"}}]}}
{"type":"user","timestamp":"2026-10-04T11:00:07.500Z","toolUseResult":{"success":true},"message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"k2","content":"Launching skill"}]}}
{"type":"assistant","timestamp":"2026-10-04T11:00:08.000Z","message":{"id":"a3","content":[{"type":"tool_use","id":"k3","name":"Skill","input":{"skill":"forky"}}]}}
{"type":"user","timestamp":"2026-10-04T11:00:08.500Z","toolUseResult":{"success":true,"status":"forked","commandName":"forky"},"message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"k3","content":"forked"}]}}
{"type":"assistant","timestamp":"2026-10-04T11:00:09.000Z","message":{"id":"a4","content":[{"type":"tool_use","id":"k4","name":"Skill","input":{"skill":"broken-skill"}}]}}
{"type":"user","timestamp":"2026-10-04T11:00:09.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"k4","is_error":true,"content":"Unknown skill"}]}}
{"type":"assistant","timestamp":"2026-10-04T11:00:09.700Z","message":{"id":"a5","content":[{"type":"tool_use","id":"k5","name":"Skill","input":{"skill":"dual"}}]}}
{"type":"user","timestamp":"2026-10-04T11:00:09.800Z","toolUseResult":{"success":true},"message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"k5","content":"ok"}]}}
{"type":"attachment","timestamp":"2026-10-04T11:00:10.000Z","attachment":{"type":"invoked_skills","skills":[{"name":"compacted-skill","path":"/p/c/SKILL.md","content":"X"},{"name":"superpowers:brainstorming","path":"/p/b/SKILL.md"}]}}
{"type":"user","timestamp":"2026-10-04T11:00:11.000Z","message":{"role":"user","content":[{"type":"text","text":"see <command-name>/foo</command-name> in docs"}]}}
{"type":"user","timestamp":"2026-10-04T11:00:12.000Z","message":{"role":"user","content":"pasted: <command-name>/foo</command-name> in docs"}}
JSONL
  local sub="$CFG/projects/$SLUG/$SID3/subagents/agent-def456"
  cat > "$sub.jsonl" <<'JSONL'
{"type":"assistant","isSidechain":true,"timestamp":"2026-10-04T11:00:06.200Z","message":{"id":"r1","content":[{"type":"tool_use","id":"r1t","name":"Skill","input":{"skill":"review-skill"}}]}}
{"type":"user","isSidechain":true,"timestamp":"2026-10-04T11:00:06.300Z","toolUseResult":{"success":true},"message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"r1t","content":"ok"}]}}
JSONL
  printf '{"agentType":"reviewer","description":"Review"}\n' > "$sub.meta.json"
}

# An HTTP profile: curl with and without a code, WebFetch 404/err, MCP 401, a chain with git/npm, a curl error, gh, python, api_error with retries.
make_http_fixture() {
  cat > "$TR4" <<JSONL
{"type":"user","sessionId":"$SID4","cwd":"$PROJ","timestamp":"2026-10-04T12:00:00.000Z","message":{"role":"user","content":"go"}}
{"type":"assistant","timestamp":"2026-10-04T12:00:01.000Z","message":{"id":"h1","content":[{"type":"tool_use","id":"c1","name":"Bash","input":{"command":"curl -s -w '%{http_code}' -o /dev/null https://api.example.test/v1/x"}}]}}
{"type":"user","timestamp":"2026-10-04T12:00:01.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"c1","content":"200"}]}}
{"type":"assistant","timestamp":"2026-10-04T12:00:02.000Z","message":{"id":"h2","content":[{"type":"tool_use","id":"c2","name":"Bash","input":{"command":"curl https://api.example.test/v1/y"}}]}}
{"type":"user","timestamp":"2026-10-04T12:00:02.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"c2","content":"{\"ok\":true,\"n\":404}"}]}}
{"type":"assistant","timestamp":"2026-10-04T12:00:03.000Z","message":{"id":"h3","content":[{"type":"tool_use","id":"w1","name":"WebFetch","input":{"url":"https://docs.example.test/page"}}]}}
{"type":"user","timestamp":"2026-10-04T12:00:03.500Z","toolUseResult":{"code":404,"url":"https://docs.example.test/page"},"message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"w1","content":"Not found"}]}}
{"type":"assistant","timestamp":"2026-10-04T12:00:04.000Z","message":{"id":"h4","content":[{"type":"tool_use","id":"m1","name":"mcp__gh__get","input":{}}]}}
{"type":"user","timestamp":"2026-10-04T12:00:04.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"m1","is_error":true,"content":"Request failed with status code 401"}]}}
{"type":"assistant","timestamp":"2026-10-04T12:00:05.000Z","message":{"id":"h5","content":[{"type":"tool_use","id":"c3","name":"Bash","input":{"command":"git push && npm install && curl -sI https://api.example.test/v1/items/12345 | head -1"}}]}}
{"type":"user","timestamp":"2026-10-04T12:00:05.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"c3","content":"HTTP/2 503"}]}}
{"type":"assistant","timestamp":"2026-10-04T12:00:06.000Z","message":{"id":"h6","content":[{"type":"tool_use","id":"c4","name":"Bash","input":{"command":"curl -s https://nowhere.invalid/x"}}]}}
{"type":"user","timestamp":"2026-10-04T12:00:06.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"c4","content":"curl: (6) Could not resolve host: nowhere.invalid"}]}}
{"type":"assistant","timestamp":"2026-10-04T12:00:07.000Z","message":{"id":"h7","content":[{"type":"tool_use","id":"s1","name":"WebSearch","input":{"query":"something"}}]}}
{"type":"user","timestamp":"2026-10-04T12:00:07.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"s1","content":"results"}]}}
{"type":"system","subtype":"api_error","timestamp":"2026-10-04T12:00:08.000Z","retryAttempt":1,"error":{"status":529,"message":"overloaded"}}
{"type":"system","subtype":"api_error","timestamp":"2026-10-04T12:00:09.000Z","retryAttempt":2,"error":{"status":529,"message":"overloaded"}}
{"type":"system","subtype":"api_error","timestamp":"2026-10-04T12:00:10.000Z","retryAttempt":3,"error":{"status":529,"message":"overloaded"}}
{"type":"assistant","timestamp":"2026-10-04T12:00:11.000Z","message":{"id":"h8","content":[{"type":"tool_use","id":"g1","name":"Bash","input":{"command":"gh api repos/octo/demo/pulls/7"}}]}}
{"type":"user","timestamp":"2026-10-04T12:00:11.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"g1","content":"gh: Not Found (HTTP 404)"}]}}
{"type":"assistant","timestamp":"2026-10-04T12:00:12.000Z","message":{"id":"h9","content":[{"type":"tool_use","id":"p1","name":"Bash","input":{"command":"python3 -c \"import requests; requests.post('https://api.example.test/v1/z', json={})\""}}]}}
{"type":"user","timestamp":"2026-10-04T12:00:12.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"p1","content":"done"}]}}
{"type":"assistant","timestamp":"2026-10-04T12:00:13.000Z","message":{"id":"h10","content":[{"type":"tool_use","id":"w2","name":"WebFetch","input":{"url":"https://flaky.example.test/a"}}]}}
{"type":"user","timestamp":"2026-10-04T12:00:13.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"w2","is_error":true,"content":"fetch failed: ECONNRESET"}]}}
{"type":"assistant","timestamp":"2026-10-04T12:00:14.000Z","message":{"id":"h11","content":[{"type":"tool_use","id":"c5","name":"Bash","input":{"command":"curl -s -X POST -u admin:$TOKH -H 'Authorization: Bearer $TOKH' 'https://admin:$TOKH@secure.example.test/v1/users/$USERID?api_key=$TOKH' -d '{\"a\":1}'"}}]}}
{"type":"user","timestamp":"2026-10-04T12:00:14.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"c5","content":"HTTP/1.1 201 Created"}]}}
{"type":"assistant","timestamp":"2026-10-04T12:00:15.000Z","message":{"id":"h12","content":[{"type":"tool_use","id":"c6","name":"Bash","input":{"command":"git clone https://github.com/octo/demo && echo hi"}}]}}
{"type":"user","timestamp":"2026-10-04T12:00:15.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"c6","content":"Cloning"}]}}
{"type":"attachment","timestamp":"2026-10-04T12:00:20.000Z","attachment":{"type":"deferred_tools_delta","failedMcpServers":[{"name":"cms","errorCode":"502","error":"bad gateway"}]}}
{"type":"attachment","timestamp":"2026-10-04T12:00:21.000Z","attachment":{"type":"deferred_tools_delta","failedMcpServers":[{"name":"cms","errorCode":"502","error":"bad gateway"}]}}
{"type":"attachment","timestamp":"2026-10-04T12:00:22.000Z","attachment":{"type":"deferred_tools_delta","failedMcpServers":[{"name":"cms","errorCode":"502","error":"bad gateway"}]}}
JSONL
}

# A tokens profile: 401, 200, $VAR from settings env, $VAR without a value, WebFetch with a secret in the query.
make_tokens_fixture() {
  printf '{"env":{"CMS_TOKEN":"%s","SHORT_TOKEN":"abc123"}}\n' "$TOKVAR" > "$CFG/settings.json"
  cat > "$TR5" <<JSONL
{"type":"user","sessionId":"$SID5","cwd":"$PROJ","timestamp":"2026-10-04T13:00:00.000Z","message":{"role":"user","content":"go"}}
{"type":"assistant","timestamp":"2026-10-04T13:00:01.000Z","message":{"id":"k1","content":[{"type":"tool_use","id":"a1","name":"Bash","input":{"command":"curl -s -i -H \"Authorization: Bearer $TOKREJ\" https://rej.example.test/v1/items"}}]}}
{"type":"user","timestamp":"2026-10-04T13:00:01.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"a1","content":"HTTP/1.1 401 Unauthorized"}]}}
{"type":"assistant","timestamp":"2026-10-04T13:00:02.000Z","message":{"id":"k2","content":[{"type":"tool_use","id":"a2","name":"Bash","input":{"command":"curl -s -i -H \"x-api-key: $TOKOK\" https://ok.example.test/v1/ping"}}]}}
{"type":"user","timestamp":"2026-10-04T13:00:02.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"a2","content":"HTTP/2 200"}]}}
{"type":"assistant","timestamp":"2026-10-04T13:00:03.000Z","message":{"id":"k3","content":[{"type":"tool_use","id":"a3","name":"Bash","input":{"command":"curl -s -H \"Authorization: Bearer \$CMS_TOKEN\" https://cms.example.test/items"}}]}}
{"type":"user","timestamp":"2026-10-04T13:00:03.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"a3","content":"{\"data\":[]}"}]}}
{"type":"assistant","timestamp":"2026-10-04T13:00:04.000Z","message":{"id":"k4","content":[{"type":"tool_use","id":"a4","name":"Bash","input":{"command":"curl -s -H \"X-Directus-Token: \$GONE_TOKEN\" https://gone.example.test/z"}}]}}
{"type":"user","timestamp":"2026-10-04T13:00:04.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"a4","content":"{}"}]}}
{"type":"assistant","timestamp":"2026-10-04T13:00:05.000Z","message":{"id":"k5","content":[{"type":"tool_use","id":"a5","name":"WebFetch","input":{"url":"https://web.example.test/p?access_token=$TOKW"}}]}}
{"type":"user","timestamp":"2026-10-04T13:00:05.500Z","toolUseResult":{"code":200,"url":"https://web.example.test/p"},"message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"a5","content":"ok"}]}}
{"type":"assistant","timestamp":"2026-10-04T13:00:06.000Z","message":{"id":"k6","content":[{"type":"tool_use","id":"a6","name":"Bash","input":{"command":"curl -s -H \"x-api-key: $TOKLIT\" https://lit.example.test/a"}}]}}
{"type":"user","timestamp":"2026-10-04T13:00:06.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"a6","content":"{}"}]}}
{"type":"assistant","timestamp":"2026-10-04T13:00:07.000Z","message":{"id":"k7","content":[{"type":"tool_use","id":"a7","name":"Bash","input":{"command":"curl -s -H 'x-api-key: $TOKQ1'\"$TOKQ2\" https://q.example.test/b"}}]}}
{"type":"user","timestamp":"2026-10-04T13:00:07.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"a7","content":"{}"}]}}
{"type":"assistant","timestamp":"2026-10-04T13:00:08.000Z","message":{"id":"k8","content":[{"type":"tool_use","id":"a8","name":"Bash","input":{"command":"curl -s -H \"Authorization: Bearer \$SHORT_TOKEN\" https://short.example.test/c"}}]}}
{"type":"user","timestamp":"2026-10-04T13:00:08.500Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"a8","content":"{}"}]}}
JSONL
}

# A leaks profile (final review): a Telegram token in a URL, secrets in Write/Edit/export/-d, a long chain
# of keywords, an MCP success with "error": null. All values are assembled by concatenation at runtime.
make_leak_fixture() {
  TOKTG="$TOKTG" LKPW="$LKPW" LKEXP="$LKEXP" LKOLD="$LKOLD" LKBODY="$LKBODY" \
  LKCHAIN="$(python3 -c "print('my-token-'*889)")" \
  SID6="$SID6" PROJ="$PROJ" TR6="$TR6" python3 - <<'PY'
import json, os
E = os.environ
def tool(i, ts, name, inp):
    return {"type": "assistant", "timestamp": "2026-10-04T14:00:%02d.000Z" % ts,
            "message": {"id": "m" + i, "content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}}
def result(i, ts, text, err=False):
    blk = {"type": "tool_result", "tool_use_id": i, "content": text}
    if err:
        blk["is_error"] = True
    return {"type": "user", "timestamp": "2026-10-04T14:00:%02d.500Z" % ts,
            "message": {"role": "user", "content": [blk]}}
recs = [
    {"type": "user", "sessionId": E["SID6"], "cwd": E["PROJ"], "timestamp": "2026-10-04T14:00:00.000Z",
     "message": {"role": "user", "content": "go"}},
    tool("l1", 1, "Bash", {"command": "curl -s https://api.telegram.org/bot" + E["TOKTG"] + "/getMe"}),
    result("l1", 1, '{"ok":true}'),
    tool("l2", 2, "Write", {"file_path": "/tmp/app.env", "content": "DB_PASSWORD=" + E["LKPW"] + "\nDEBUG=1\n"}),
    result("l2", 2, "File created"),
    tool("l3", 3, "Bash", {"command": "export MY_SECRET_THING=" + E["LKEXP"] + " && echo done"}),
    result("l3", 3, "done"),
    tool("l4", 4, "Edit", {"file_path": "/tmp/app.py", "old_string": "password = '" + E["LKOLD"] + "'",
                           "new_string": "password = os.environ['PW']"}),
    result("l4", 4, "ok"),
    tool("l5", 5, "Bash", {"command": "curl -s -X POST https://api.example.test/v1/login -d 'api_key=" + E["LKBODY"] + "'"}),
    result("l5", 5, "HTTP/2 200"),
    tool("l6", 6, "Bash", {"command": E["LKCHAIN"]}),
    result("l6", 6, "done"),
    tool("l7", 7, "mcp__srv__ping", {}),
    result("l7", 7, '{"error": null, "data": 1}'),
    tool("l8", 8, "mcp__srv__bad", {}),
    result("l8", 8, '{"error": "boom"}'),
]
with open(E["TR6"], "w") as f:
    for r in recs:
        f.write(json.dumps(r) + "\n")
PY
}

make_events_fixture
make_garbage_fixture
make_skills_fixture
make_http_fixture
make_tokens_fixture
make_leak_fixture

doctor() {
  timeout 60 env -i HOME="$T/home" PATH="$PATH" PYTHONIOENCODING=utf-8 \
    CLAUDE_CONFIG_DIR="$CFG" CLAUDE_CODE_SESSION_ID="${SESSION:-$SID}" \
    python3 "$SCRIPT" --cwd "$PROJ" "$@"
}

py() { (cd "$SCRIPTS" && env -i HOME="$T/home" PATH="$PATH" PYTHONIOENCODING=utf-8 PYTHONDONTWRITEBYTECODE=1 \
  python3 -c "$1" 2>&1); }

# ═══ section: events ═════════════════════════════════════════════════════════
echo "▸ doctor_events"
JSON="$(doctor --json)"
EV="$(printf '%s' "$JSON" | jq '.events.events | length')"
assert_eq "yes" "$([ "${EV:-0}" -ge 6 ] && echo yes || echo no)" "events are collected from main and the subagent"
assert_eq "0" "$(printf '%s' "$JSON" | jq '[.findings[]|select(.id=="EVENTS_FORMAT")]|length')" "a valid transcript — no EVENTS_FORMAT"

ek() { printf '%s' "$JSON" | jq -r "$1"; }
assert_eq "1" "$(ek '[.events.events[]|select(.kind=="tool" and .name=="WebFetch")]|length')" "tool_use is deduplicated by id"
assert_eq "404 true" "$(ek '.events.events[]|select(.kind=="tool" and .name=="WebFetch")|"\(.tool_result.code) \(.is_error)"')" "toolUseResult and is_error are bound to tool_use"
assert_missing "$TOKA" "$JSON" "the token in result_text did not reach the report"
assert_eq "reviewer" "$(ek '.events.events[]|select(.kind=="tool" and .input.command=="ls")|.actor')" "the subagent actor is agentType from meta.json"
assert_eq "file.txt" "$(ek '.events.events[]|select(.input.command=="ls")|.result_text')" "a result that is a list of blocks is joined into text"
assert_eq "/model /clear" "$(ek '[.events.events[]|select(.kind=="slash")|.command]|join(" ")')" "slash: <command-message> and <command-name> first; a quotation in the middle is ignored"
assert_missing "LEAKMARK" "$JSON" "a long stdout from toolUseResult did not reach --json"
assert_missing "$TOKB" "$JSON" "a secret from stdout/a string toolUseResult did not reach --json"
assert_eq "12" "$(ek '.events.events[]|select(.name=="Bash" and .input.command=="env")|.tool_result.durationMs')" "toolUseResult is reduced to scalars (durationMs remains)"
assert_eq "null" "$(ek '.events.events[]|select(.name=="Bash" and .input.command=="env")|.tool_result.stdout')" "stdout is not stored"
assert_eq "Error: boom token=***" "$(ek '.events.events[]|select(.name=="mcp__x__y")|.tool_result.text')" "a string toolUseResult -> {text} with redaction"
assert_eq "local-skill hooky:greet" "$(ek '.events.events[]|select(.kind=="listing")|.names|join(" ")')" "listing: skill names"
assert_eq "nope:cmd" "$(ek '.events.events[]|select(.kind=="unknown_command")|.command')" "unknown_command_fallback"
assert_eq "cms INVALID_CONFIG" "$(ek '.events.events[]|select(.kind=="mcp_connect")|"\(.name) \(.error_code)"')" "mcp_connect from failedMcpServers"
assert_eq "local-skill /p/SKILL.md" "$(ek '.events.events[]|select(.kind=="invoked_skills")|.skills[0]|"\(.name) \(.path)"')" "invoked_skills: name and path"
assert_missing "BODYMARK" "$JSON" "the body of invoked_skills is not stored"
assert_eq "1" "$(ek '[.events.events[]|select(.kind=="skill_body")]|length')" "skill_body is found by Base directory"
assert_eq "529:2 429:" "$(ek '[.events.events[]|select(.kind=="api_error")|"\(.status):\(.retry_attempt // "")"]|join(" ")')" "api_error: system and isApiErrorMessage"
assert_eq "yes" "$(ek '.events.events|map(.ts)|. == sort|if . then "yes" else "no" end')" "events are sorted by time"
assert_eq "yes" "$([ "$(ek '.events.skipped')" = "0" ] && echo yes || echo no)" "service records are not counted as skipped"

OUT="$(py "
import doctor_events
class C: transcript_path=None
print(doctor_events.iter_session_files(C()), doctor_events.collect_events(C()))")"
assert_eq "[] {'events': [], 'skipped': 0, 'total': 0}" "$OUT" "no transcript — an empty result"

# ═══ section: events format ══════════════════════════════════════════════════
echo "▸ EVENTS_FORMAT"
JSON2="$(SESSION="$SID2" doctor --json)"
assert_eq "1" "$(printf '%s' "$JSON2" | jq '[.findings[]|select(.id=="EVENTS_FORMAT")]|length')" "3 of 4 records unrecognized — EVENTS_FORMAT"
assert_eq "medium" "$(printf '%s' "$JSON2" | jq -r '.findings[]|select(.id=="EVENTS_FORMAT")|.severity')" "EVENTS_FORMAT — medium"
assert_eq "0" "$(find "$SCRIPTS" -name __pycache__ | wc -l | tr -d ' ')" "__pycache__ was not created"

# ═══ section: skills invoked ═════════════════════════════════════════════════
echo "▸ doctor_skills"
J="$(SESSION="$SID3" doctor --json)"
sk() { printf '%s' "$J" | jq -r "$1"; }
assert_contains "plugin-dev:create-plugin" "$(sk '.skills_invoked_v2.skills[].name')" "the user's skill is in the list"
assert_eq "user" "$(sk '.skills_invoked_v2.skills[]|select(.name=="plugin-dev:create-plugin")|.caller')" "a slash command with a skill body — caller user"
assert_contains "superpowers:brainstorming" "$(sk '.skills_invoked_v2.skills[]|select(.caller=="model").name')" "the model's skill is in the list"
assert_eq "0" "$(sk '[.skills_invoked_v2.skills[]|select(.name=="model")]|length')" "the built-in /model is not a skill"
assert_eq "2" "$(sk '[.events.events[]|select(.kind=="slash" and (.command=="/clear" or .command=="/compact"))]|length')" "fixture: /clear and /compact are among the slash events"
assert_eq "0" "$(sk '[.skills_invoked_v2.skills[]|select(.name=="clear" or .name=="compact")]|length')" "built-in commands are not skills"
assert_eq "1" "$(py "
import doctor_events
class C: transcript_path='$TR3'
a=doctor_events.events(C()); c=C(); b1=doctor_events.events(c); b2=doctor_events.events(c)
print(int(b1 is b2))")" "events(ctx) is memoized: one parse per ctx"
assert_contains "reviewer" "$(sk '.skills_invoked_v2.skills[].caller')" "a skill call by a subagent is attributed"
assert_eq "reviewer" "$(sk '.skills_invoked_v2.skills[]|select(.name=="review-skill")|.caller')" "review-skill was called by reviewer"
assert_eq "2 ok" "$(sk '.skills_invoked_v2.skills[]|select(.name=="superpowers:brainstorming")|"\(.count) \(.outcome)"')" "repeated calls are grouped; invoked_skills does not duplicate"
assert_eq "forked" "$(sk '.skills_invoked_v2.skills[]|select(.name=="forky")|.outcome')" "status forked -> forked"
assert_eq "error" "$(sk '.skills_invoked_v2.skills[]|select(.name=="broken-skill")|.outcome')" "is_error -> error"
assert_eq "after-compact model" "$(sk '.skills_invoked_v2.skills[]|select(.name=="compacted-skill")|"\(.outcome) \(.caller)"')" "invoked_skills without its own call -> after-compact"
assert_eq "user" "$(sk '.skills_invoked_v2.skills[]|select(.name=="listed-skill")|.caller')" "a slash command without a body but with the name in listing -> skill"
assert_eq "user 2" "$(sk '.skills_invoked_v2.skills[]|select(.name=="dual")|"\(.caller) \(.count)"')" "user is more specific than model; the counter is summed"
assert_eq "0" "$(sk '[.skills_invoked_v2.skills[]|select(.name=="foo")]|length')" "<command-name> in a quotation is not a call"
assert_eq "yes" "$([ "$(sk '.skills_invoked_v2.skills[0].first_ts | type')" = "number" ] && echo yes || echo no)" "first_ts is filled"
DIG="$(SESSION="$SID3" doctor)"
assert_contains "SKILLS INVOKED" "$DIG" "the SKILLS INVOKED section in the digest"
TABLE="$(printf '%s\n' "$DIG" | awk '/^SKILLS INVOKED/{p=1;print;next} p&&/^  /{print;next} {p=0}')"
assert_contains "plugin-dev:create-plugin" "$TABLE" "the table contains the skill"
assert_missing "foo" "$TABLE" "the quotation did not reach the table"
assert_eq "0" "$(printf '%s\n' "$TABLE" | awk 'NR>1 && $1=="model"' | wc -l | tr -d ' ')" "the built-in /model did not reach the table"
assert_eq "0" "$(printf '%s' "$J" | jq '.errors|map(select(startswith("skills_invoked_v2")))|length')" "the skills_invoked_v2 collector did not fail"

# ═══ section: http ═══════════════════════════════════════════════════════════
echo "▸ doctor_http"
J="$(SESSION="$SID4" doctor --json)"
hq() { printf '%s' "$J" | jq -r "$1"; }
assert_contains "200" "$(hq '.http.lines[]|select(.source=="curl")|.codes|keys[]')" "curl 200 is recognized (-w %{http_code})"
assert_eq "?" "$(hq '.http.lines[]|select(.path=="/v1/y")|.codes|keys[]')" "curl with a JSON body and no code — ?"
assert_contains "404" "$(hq '.http.lines[]|select(.source=="WebFetch")|.codes|keys[]')" "WebFetch 404"
assert_contains "401" "$(hq '.http.lines[]|select(.source=="mcp")|.codes|keys[]')" "MCP 401 from the text"
assert_eq "gh get" "$(hq '.http.lines[]|select(.source=="mcp")|"\(.host) \(.path)"')" "MCP: host is the server, path is the tool"
assert_eq "503 1" "$(hq '.http.lines[]|select(.path=="/v1/items/:id")|"\(.codes|keys[0]) \(.count)"')" "git/npm are not requests; HTTP/2 503; a numeric id -> :id"
assert_eq "HEAD" "$(hq '.http.lines[]|select(.path=="/v1/items/:id")|.method')" "curl -I — HEAD"
assert_eq "curl:6" "$(hq '.http.lines[]|select(.host=="nowhere.invalid")|.codes|keys[0]')" "a curl network error is curl:N, not an HTTP code"
assert_eq "true" "$(hq '.http.lines[]|select(.host=="nowhere.invalid")|.has_error')" "curl:N — has_error"
assert_eq "false" "$(hq '.http.lines[]|select(.path=="/v1/x")|.has_error')" "200 is not an error"
assert_eq "ok" "$(hq '.http.lines[]|select(.source=="WebSearch")|.codes|keys[0]')" "WebSearch ok"
assert_eq "1 3" "$(hq '.http.lines[]|select(.source=="api")|"\(.count) \(.retries)"')" "api_error retries are collapsed into one line"
assert_eq "529" "$(hq '.http.lines[]|select(.source=="api")|.codes|keys[0]')" "api: the code from status"
assert_eq "404 api.github.com /repos/octo/demo/pulls/:id" "$(hq '.http.lines[]|select(.source=="gh")|"\(.codes|keys[0]) \(.host) \(.path)"')" "gh api: the path and the code from (HTTP 404)"
assert_eq "POST" "$(hq '.http.lines[]|select(.source=="python")|.method')" "python requests.post is found in -c"
assert_eq "err" "$(hq '.http.lines[]|select(.host=="flaky.example.test")|.codes|keys[0]')" "WebFetch ECONNRESET — err"
assert_eq "201 POST secure.example.test /v1/users/:id" "$(hq '.http.lines[]|select(.host=="secure.example.test")|"\(.codes|keys[0]) \(.method) \(.host) \(.path)"')" "userinfo and query are removed, uuid -> :id, -d gives POST"
assert_eq "0" "$(hq '[.http.lines[]|select(.host=="github.com")]|length')" "git clone is not a request"
assert_missing "$TOKH" "$(hq '.http')" "a token from the URL/-u/-H did not reach .http (the raw input lives only in .events)"
DIG="$(SESSION="$SID4" doctor)"
FULL="$(SESSION="$SID4" doctor --full)"
assert_contains "HTTP REQUESTS" "$DIG" "the HTTP REQUESTS section in the digest"
assert_contains "api.example.test/v1/x" "$FULL" "full: requests by time"
assert_missing "$TOKH" "$DIG$FULL" "the token did not reach the digest and full"
assert_eq "0" "$(printf '%s' "$J" | jq '.errors|map(select(startswith("http")))|length')" "the http collector did not fail"
assert_eq "1" "$(py "
import doctor_http as h
print(int(h.parse_curl('curl -k -XPUT -H \"X-A: b\" -u me:pw --url https://h.test/p')=={'method':'PUT','url':'https://h.test/p','headers':{'x-a':'b'},'user':'me:pw','insecure':True}))")" "parse_curl: short flags, --url, lower-case headers"
assert_eq "1" "$(py "
import doctor_http as h
print(int(h.parse_curl('curl --version') is None and h.parse_curl('curl \$BASE/x')['url']=='\$BASE/x'))")" "parse_curl: no URL — None; a \$VAR URL is accepted"

assert_eq "1" "$(hq '[.http.lines[]|select(.source=="mcp-connect" and .host=="cms")]|length')" "a failed MCP is one line, not three"
assert_contains "502" "$(hq '.http.lines[]|select(.source=="mcp-connect")|.codes|keys[]')" "errorCode in the line"
assert_eq "1 true" "$(hq '.http.lines[]|select(.source=="mcp-connect" and .host=="cms")|"\(.count) \(.has_error)"')" "mcp-connect: count 1, has_error"
assert_contains "cms" "$(SESSION="$SID4" doctor)" "a failed MCP is visible in the short digest"

# ═══ section: tokens ═════════════════════════════════════════════════════════
echo "▸ doctor_tokens"
J="$(SESSION="$SID5" doctor --json)"
tk() { printf '%s' "$J" | jq -r "$1"; }
ids_of() { printf '%s' "$1" | jq -r '.findings[].id'; }
assert_contains "❌" "$(tk '.tokens.tokens[]|select(.codes["401"])|.verdict')" "a token with 401 is not accepted"
assert_contains "TOKEN_REJECTED" "$(ids_of "$J")" "finding TOKEN_REJECTED"
assert_eq "high" "$(tk '.findings[]|select(.id=="TOKEN_REJECTED")|.severity')" "TOKEN_REJECTED — high"
assert_contains "✅" "$(tk '.tokens.tokens[]|select(.codes["200"])|.verdict')" "a token with 200 was accepted"
assert_contains "CMS_TOKEN" "$(tk '.tokens.tokens[].var')" "a token from \$VAR is identified by the variable name"
assert_eq "yes" "$([ "$(tk '.tokens.tokens[]|select(.var=="CMS_TOKEN")|.fp|length')" = "8" ] && echo yes || echo no)" "\$VAR from settings env is resolved: fp of 8 hex"
assert_contains "no code for this token" "$(tk '.tokens.tokens[]|select(.var=="CMS_TOKEN")|.verdict')" "a resolved token without a code — no code for the token"
assert_eq "bearer-jwt x-api-key x-api-key x-api-key" "$(tk '[.tokens.tokens[]|select(.var==null and .fp!=null)|.kind]|sort|join(" ")')" "kind by the shape of the value"
assert_eq "gone.example.test null" "$(tk '.tokens.tokens[]|select(.var=="GONE_TOKEN")|"\(.hosts[0]) \(.fp)"')" "an unresolved \$VAR: the name is there, fp is null"
assert_contains "not checkable" "$(tk '.tokens.tokens[]|select(.var=="GONE_TOKEN")|.verdict')" "an unresolved \$VAR without a code — cannot be verified from the session"
assert_eq "0" "$(tk '[.tokens.tokens[]|select(.fp==null and .var==null)]|length')" "no value and no name — not a row"
assert_eq "0" "$(tk '[.tokens.tokens[]|select(.hosts|index("web.example.test"))]|length')" "a token only in WebFetch is not a row"
assert_eq "7" "$(tk '.tokens.tokens|length')" "exactly seven tokens: 401, 200, CMS_TOKEN, GONE_TOKEN, a literal with \$, two pieces, SHORT_TOKEN"
assert_contains "TOKEN_UNVERIFIED" "$(ids_of "$J")" "finding TOKEN_UNVERIFIED for tokens without a code"
assert_eq "info" "$(tk '.findings[]|select(.id=="TOKEN_UNVERIFIED")|.severity')" "TOKEN_UNVERIFIED — info"
# the big one: no value, anywhere (--json includes the raw tool input)
assert_missing "$TOKREJ" "$J" "the value of a rejected token is not printed (--json)"
assert_missing "$TOKOK" "$J" "the value of a working token is not printed (--json)"
assert_missing "$TOKVAR" "$J" "the value of a token from settings env is not printed (--json)"
assert_missing "$TOKW" "$J" "a secret from a WebFetch query is erased from --json"
# fix round 1: a literal with a $ inside is a literal, not a variable; quote-concatenated values are scrubbed
assert_missing "$TOKLIT" "$J" "a literal with \$ inside is not printed (--json)"
assert_missing "sw0rd" "$J" "neither the tail nor the middle of a literal with \$ is printed (--json)"
assert_eq "0" "$(tk '[.tokens.tokens[]|select(.var!=null and (.var|test("sw0rd|SSSS|Tail9")))]|length')" "var does not contain part of the literal value"
assert_eq "CMS_TOKEN GONE_TOKEN SHORT_TOKEN" "$(tk '[.tokens.tokens[].var // empty]|sort|join(" ")')" "var holds only real variable names"
assert_eq "1" "$(tk '[.tokens.tokens[]|select(.hosts==["lit.example.test"] and .var==null and (.fp|length)==8)]|length')" "a literal with \$ is a row with fp and without var"
assert_missing "$TOKQ1" "$J" "the first piece of a two-quote value is not printed (--json)"
assert_missing "$TOKQ2" "$J" "the second piece of a two-quote value is not printed (--json)"
assert_eq "1" "$(tk '[.tokens.tokens[]|select(.hosts==["q.example.test"] and (.fp|length)==8)]|length')" "a two-quote value is one row"
assert_eq "null" "$(tk '.tokens.tokens[]|select(.var=="SHORT_TOKEN")|.fp')" "a value shorter than 8 — the row exists, fp is null"
DIG="$(SESSION="$SID5" doctor)"
FULL="$(SESSION="$SID5" doctor --full)"
assert_missing "$TOKLIT" "$DIG$FULL" "a literal with \$ is not in the digest and full"
assert_missing "sw0rd" "$DIG$FULL" "the tail of the literal is not in the digest and full (TOKEN_REJECTED/section)"
assert_missing "$TOKQ1" "$DIG$FULL" "piece 1 is not in the digest and full"
assert_missing "$TOKQ2" "$DIG$FULL" "piece 2 is not in the digest and full"
assert_contains "TOKENS" "$DIG" "the TOKENS section in the digest"
assert_contains "❌ rejected" "$DIG" "digest: a line with the ❌ verdict"
assert_missing "$TOKREJ" "$DIG$FULL" "the value of a rejected token is not in the digest and full"
assert_missing "$TOKOK" "$DIG$FULL" "the value of a working token is not in the digest and full"
assert_missing "$TOKVAR" "$DIG$FULL" "the value of a token from settings env is not in the digest and full"
assert_eq "0" "$(printf '%s' "$J" | jq '.errors|map(select(startswith("tokens")))|length')" "the tokens collector did not fail"
assert_eq "0" "$(py "
import doctor_tokens as t
print(sum(1 for m in ('urllib.request','socket','http.client') if m in __import__('sys').modules))")" "doctor_tokens does not pull in network modules"
assert_eq "0" "$(find "$SCRIPTS" -name __pycache__ | wc -l | tr -d ' ')" "__pycache__ was not created"

# ═══ section: leaks (final review) ═══════════════════════════════════════════
echo "▸ leaks: redaction of digest / --full / --json"
start_ms="$(date +%s%N)"
LJ="$(SESSION="$SID6" doctor --json)"
LEXIT=$?
end_ms="$(date +%s%N)"
LDIG="$(SESSION="$SID6" doctor)"
LFULL="$(SESSION="$SID6" doctor --full)"
assert_eq "0" "$LEXIT" "the audit with an 8000-character my-token- chain finished with code 0"
assert_eq "yes" "$([ $(( (end_ms - start_ms) / 1000000 )) -lt 3000 ] && echo yes || echo no)" "an 8000-character chain of keywords does not hang the audit (faster than 3 s)"
assert_eq "0" "$(printf '%s' "$LJ" | jq '.errors|length')" "leak fixture: no collector failed"
leak_absent() {  # $1 value, $2 label — no 8-char window of the value in digest, --full or --json
  local v="$1" i frag bad_hit=""
  for ((i = 0; i + 8 <= ${#v}; i++)); do
    frag="${v:i:8}"
    case "$LDIG$LFULL$LJ" in *"$frag"*) bad_hit="$frag"; break ;; esac
  done
  if [ -z "$bad_hit" ]; then ok "$2: no 8-character fragment is in the digest/full/--json"; else bad "$2 — fragment leaked: $bad_hit"; fi
}
leak_absent "$TOKTG" "Telegram token in /bot<token>/getMe"
leak_absent "$LKPW" "Write content DB_PASSWORD=..."
leak_absent "$LKEXP" "Bash export MY_SECRET_THING=..."
leak_absent "$LKOLD" "Edit old_string with a password"
leak_absent "$LKBODY" "curl -d 'api_key=...' body"
assert_contains "/bot***/getMe" "$LJ$LFULL" "Telegram: the path is masked as /bot***/getMe"
assert_eq "/bot***/getMe" "$(py "
import doctor_common as c
print(c.redact('/bot' + '$TOKTG' + '/getMe'))")" "redact(): a token right after bot is masked"
assert_eq "ok" "$(printf '%s' "$LJ" | jq -r '.http.lines[]|select(.source=="mcp" and (.path=="ping"))|.codes|keys[0]')" "an MCP success with \"error\": null is ok, not error"
assert_eq "error" "$(printf '%s' "$LJ" | jq -r '.http.lines[]|select(.source=="mcp" and (.path=="bad"))|.codes|keys[0]')" "MCP with a truthy error is error"
assert_eq "yes" "$(printf '%s' "$LJ" | jq -r '[.events.events[]|select(.kind=="tool" and .name=="Bash")|.input.command|length]|max < 2100|if . then "yes" else "no" end')" "--json: input strings are truncated (<=2000)"
assert_eq "1" "$(py "
import json, doctor_events as e
class C: pass
c = C(); c.transcript_path = '$TR6'
raw = e.events(c)
rep = e.collect_events(c)
cmds = [x['input'].get('command', '') for x in raw['events'] if x.get('kind') == 'tool' and x['name'] == 'Bash']
print(int(any('$TOKTG' in x for x in cmds) and e.events(c) is raw and '$TOKTG' not in json.dumps(rep)))")" "raw events on ctx are untouched, the returned copy is redacted"
assert_eq "yes" "$(py "
import time, doctor_common as c
t = time.time(); c.redact(('my-token-' * 889)[:4000]); print('yes' if time.time() - t < 3 else 'no')")" "redact() at the 4000-character ceiling is fast"

# ── SKILL.md: the report contract (Task 8) ──────────────────────────────────────
SKILLMD="$SCRIPTS/../SKILL.md"
S="$(cat "$SKILLMD")"
SHEAD="$(sed -n '1,8p' "$SKILLMD")"
assert_contains "name: audit" "$SHEAD" "SKILL.md: frontmatter name: audit"
assert_contains "### Skills" "$S" "report template: the Skills table"
assert_contains "### HTTP" "$S" "report template: the HTTP table"
assert_contains "### Tokens" "$S" "report template: the Tokens table"
assert_contains "This audit makes no network requests; token status is read from the codes requests already received in this session. A token value is never printed." "$S" "guarantee: no network, a token value is never printed"
assert_contains "about 90 lines" "$S" "the report length limit is raised to ~90 lines"
assert_eq "audit" "$(jq -r .skill_name "$SCRIPTS/../evals/evals.json")" "evals.json: skill_name == audit"
DIG="$(SESSION="$SID3" doctor)"
assert_contains "TOKENS" "$DIG" "the fixture digest has the TOKENS section"
assert_contains "HTTP" "$DIG" "the fixture digest has the HTTP section"
assert_contains "SKILLS" "$DIG" "the fixture digest has the SKILLS section"

assert_contains "SKILLS INVOKED" "$S" "SKILL.md: the SKILLS INVOKED block label"
assert_contains "HTTP REQUESTS" "$S" "SKILL.md: the HTTP REQUESTS block label"
assert_contains "never infer or guess a token's validity" "$S" "SKILL.md: the token status comes only from codes"
AREAS="$(cat "$SCRIPTS/doctor_areas.py")"
assert_contains "run /session-doctor-dev:audit again" "$AREAS" "TRANSCRIPT_MISSING: fix names /session-doctor-dev:audit"
assert_missing "/session-doctor again" "$AREAS" "TRANSCRIPT_MISSING: no outdated /session-doctor command"

# ═══ end of sections ═════════════════════════════════════════════════════════
printf '\n  total: %d ✓, %d ✗\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
