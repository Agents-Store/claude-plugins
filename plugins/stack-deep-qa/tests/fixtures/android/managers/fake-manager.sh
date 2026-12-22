#!/bin/sh
# A stand-in for the pinned pnpm and yarn: it installs nothing. It appends one line to `calls.log` beside itself with the name it was started as, its arguments, the folder it ran in,
# the first folder of PATH and the switches that keep a manager from fetching another version of itself, then exits 0.
log="$(dirname "$0")/calls.log"
line="$(basename "$0")"
for word in "$@"; do line="$line $word"; done
printf '%s | cwd=%s | path0=%s | pm_on_fail=%s | skip_check=%s\n' "$line" "$PWD" "${PATH%%:*}" "$pnpm_config_pm_on_fail" "$SKIP_YARN_COREPACK_CHECK" >> "$log"
exit 0
