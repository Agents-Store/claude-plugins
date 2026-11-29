#!/bin/sh
# All the plugin's tests, in one command.
#
# The run exists because there were two tests and NOWHERE did it say that they
# existed. A check nobody runs is no different from its
# absence, and both defects found on 2026-08-27 lived exactly as long
# as this silence did.
#
# Files are searched for, not listed: a list would have to be extended, and a forgotten
# file would look like "there are no more tests", that is, like success.
#
# Three things here are done on purpose, and each already broke once:
#   /bin/sh without bashisms: `mapfile` exists only in bash 4+, and macOS ships 3.2;
#   reading paths line by line, not `for f in $(find …)`: the path to the plugin contains
#     a space, and the substitution split it into two non-existent files;
#   a failure counter through a marker file: a `while` in a pipeline runs in a subshell,
#     and a variable assigned there does not come back out: the run would report
#     success with failed tests.
set -u
ROOT=$(cd "$(dirname "$0")" && pwd)
LIST=$(mktemp)
MARK=$(mktemp)
trap 'rm -f "$LIST" "$MARK"' EXIT
# Both the skills' tests and the plugin's tests as a whole are searched for: reconciling the manifest with
# the marketplace catalog entry belongs to no skill. There is no `-maxdepth`
# on purpose: the directory depth differs between skills.
find "$ROOT/skills" "$ROOT/tests" -name 'test_*.py' 2>/dev/null | sort > "$LIST"

FOUND=$(wc -l < "$LIST" | tr -d ' ')
if [ "$FOUND" -eq 0 ]; then
    echo "тестов не найдено под $ROOT/skills — это ошибка, а не пустой прогон" >&2
    exit 1
fi

while IFS= read -r f; do
    printf '\n=== %s\n' "$(basename "$f")"
    # Each file is run from its own directory: they put neighbouring modules on
    # sys.path relative to themselves.
    ( cd "$(dirname "$(dirname "$f")")" && python3 -W ignore "$f" ) || echo x >> "$MARK"
done < "$LIST"

printf '\n'
if [ -s "$MARK" ]; then
    echo "ЕСТЬ ПАДЕНИЯ — см. выше" >&2
    exit 1
fi
# Declension by number (Russian grammar): the word "files" changes its form with the count, and
# a wrong form is not a typo in the output but a line read on every run; a small carelessness in it devalues the rest of the report.
case "$FOUND" in
    *1[1-4]) WORD=файлов ;;
    *1)      WORD=файл ;;
    *[2-4])  WORD=файла ;;
    *)       WORD=файлов ;;
esac
echo "все тесты плагина прошли ($FOUND $WORD)"
