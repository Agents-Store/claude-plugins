# Terminal programs (TUI)

`tui_cmd.py` starts a full-screen program of the CLI under test in a terminal that the runner owns, types into it, reads its screen and stops it. One container per session, `qa-<run>-tui`, started by
`target_run.argv` (read-only root, no capability, `--network none`, a non-root user, a PTY, `runs/<run>/cli/tui-scratch` as the only writable mount) inside
`qa_guard.py run --target cli:NAME --surface cli --class mutate`. `down` removes it by name and by label; a session that is killed halfway removes its container in the `finally` of `up`.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/tui_cmd.py" --root . up --run "$RUN" --target cli:shopctl --driver auto -- ui
python3 "${CLAUDE_SKILL_DIR}/scripts/tui_cmd.py" --root . step --run "$RUN" type "orders"
python3 "${CLAUDE_SKILL_DIR}/scripts/tui_cmd.py" --root . step --run "$RUN" press Enter
python3 "${CLAUDE_SKILL_DIR}/scripts/tui_cmd.py" --root . step --run "$RUN" expect-text "Orders" --timeout 10
python3 "${CLAUDE_SKILL_DIR}/scripts/tui_cmd.py" --root . snapshot --run "$RUN" --name orders
python3 "${CLAUDE_SKILL_DIR}/scripts/tui_cmd.py" --root . down --run "$RUN"
```

State is `runs/<run>/cli/tui/`: `session.json` (`deep-qa/tui-session@1`), `steps/<n>.json` and `snapshots/<name>.json` (`deep-qa/tui-snapshot@1`). Steps are `type TEXT` (1 to 256 characters, no control
character), `press KEY` (`Enter`, `Up`, `C-c`, `Ctrl+C`), `expect-text TEXT`, `wait-exit` and `expect-exit N`. Typed text is data for the program and goes through the guard like any word: a URL in it is
judged against the scope. With tmux it is sent as hex bytes (`send-keys -H`), so no character of it is tmux syntax (a trailing `;` is a command separator for tmux, and `send-keys -l` lost it). For the same reason the tmux driver refuses a program word that is or ends with `;`; the tui-test driver carries such a word as an ordinary argument. **The `tape` command of tui-test is never built** (a tape runs shell commands that are not sandboxed).

## Drivers

`--driver auto` (the default) takes tui-test when it is installed and its container stays up, else tmux, else stops with the reason of each.

- **tui-test** (Microsoft's, the pinned release archive, mounted read-only into the container). The container's main process is `tui-test --session <run> run <program>`; later commands are `docker exec` of one
  command each. The words of every command are in one table, `TUI_COMMANDS`, in `tui_cmd.py`. UNVERIFIED, settled by Task 19 from `tui-test agent-context` and recorded here: the names `type`, `press` and
  `get title`; the shape of `data` in `get viewport --json`; whether `run` stays in the foreground (if it returns, `up` says the container stopped and `auto` goes on to tmux); whether OSC 52 read
  queries are answered; whether anything escapes to a real terminal.
- **tmux** (fallback). Only when `tmux -V` in the image says 3.1 or later, else `unsupported: no tmux >= 3.1 in the image`. A private socket (`-L deepqa`), `-f /dev/null`, `set-clipboard off`,
  `allow-passthrough off`, `remain-on-exit on`, and `pipe-pane` writing the program's raw bytes to the scratch folder from its first output. tmux interprets what the program prints, so the raw capture is the
  only way to see that an OSC 52 was sent.

## Evidence

- `hostile-output`: with tui-test, a clipboard that holds something after the run is an OSC 52 write the emulator took (`get clipboard`), and the title is read with the same sanitizer; with tmux, the raw
  capture is counted by `termtext` (the first megabyte). The counts are kept in `session.json`, the bytes in `quarantine/tui-raw.bin` (mode 0600). Text typed by a step that carried the same kind of
  sequence makes the output an echo (informational, no candidate).
- `tui-crash` (1, high): the program ended in a crash signal, or ended with a panic or an uncaught trace on its last screen, whether or not a step (`wait-exit`, `expect-exit`) asked for the exit (`expected` in `session.json` only says the code is the one `expect-exit` asked for). One session carries one
  reproduction: the verifier replays `steps/`.
- `tui-snapshot-diff` (2, low): a snapshot differs from the baseline a human accepted. The baseline is the file `.deep-qa/snapshots/<target>/<name>.json` (the same schema as a snapshot, trailing blanks
  ignored); the plugin never writes there, and the hook asks before any hand-made change to that folder (like `.deep-qa/mcp-baseline/`): a human copies the snapshot they accept. A snapshot with no baseline is not compared, and the result says so.

A driver answer that cannot be read is an incomplete snapshot or step (`complete: false` in the session, exit 4), never an empty screen.

`down` reads the raw capture only after `docker rm -f` of the container is confirmed. When it is not, the session stays `up` with `complete: false` and the reason, `down` exits 4, and a second `down` tries again and restores the session if it works. Text to type must be valid UTF-8 (an argument with a byte that is not is a usage error).
