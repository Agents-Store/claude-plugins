#!/usr/bin/env bash
# Run one suite of this plugin the only way it may run: in a throwaway container, as an ordinary user, without network
# and without any folder of the host. The plugin is copied in through a pipe, nothing is mounted, so whatever a suite
# does by mistake ends with the container. Usage: bash tests/in-container.sh guard-bash.test.sh
set -euo pipefail
suite="${1:-}"
case "$suite" in
  guard-bash.test.sh|guard-mcp.test.sh|guard-files.test.sh|old-bash.test.sh|mutants.sh) ;;
  *) echo "usage: bash tests/in-container.sh guard-bash.test.sh|guard-mcp.test.sh|guard-files.test.sh|old-bash.test.sh|mutants.sh" >&2; exit 2 ;;
esac
plugin="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# the full Debian image of Python: the suites need bash, python3 and git
tar -C "$plugin" -cf - . | docker run --rm -i --network none --user 1000:1000 --cap-drop ALL \
  --security-opt no-new-privileges --env HOME=/tmp --env SUITE="$suite" --env ONLY="${ONLY:-}" --env JOBS="${JOBS:-4}" \
  --env SHARD="${SHARD:-}" --env CASES="${CASES:-}" \
  python:3.12-bookworm \
  bash -c 'mkdir /tmp/plugin && tar -C /tmp/plugin -xf - && cd /tmp/plugin && exec bash "tests/$SUITE"'
