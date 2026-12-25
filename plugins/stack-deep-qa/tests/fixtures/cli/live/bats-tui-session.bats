#!/usr/bin/env bats
# deep-qa/bats@1: written by stack-deep-qa from run 20260101-000000-0000. A regression test of the command line; it ran and passed before it was written.
# Dev dependencies, pinned to a commit (nothing is vendored into this project; install them yourself):
#   bats-core v1.14.0 at eb7f42f8d608ac693d7a4b67474f6714ea68cfc5
#   bats-support v0.3.0 at 24a72e14349690bcbf7c151b9d2d1cdd32d36eb1
#   bats-assert v2.2.4 at f1e9280eaae8f86cbe278a687e6ba755bc802c1a
# Point BATS_LIB_PATH at the folder that holds the bats-support and bats-assert folders, then run: bats tests/bats/deep-qa

bats_require_minimum_version 1.5.0
bats_load_library bats-support
bats_load_library bats-assert

QA_PROGRAM=('python3' '/usr/local/lib/acme/acme_tui.py')
TUI_TEST="${TUI_TEST:-tui-test}"

teardown() {
  "$TUI_TEST" '--session' 'qa-6f435557' 'close' '--json' >/dev/null 2>&1 || true
}

@test "tui tui-e73ae99f1bae" {
  run "$TUI_TEST" '--session' 'qa-6f435557' 'run' '--cols' '120' '--rows' '40' '--' "${QA_PROGRAM[@]}"
  assert_success
  run "$TUI_TEST" '--session' 'qa-6f435557' 'key' 'press' '--json' '--' 'j'
  assert_success
  run "$TUI_TEST" '--session' 'qa-6f435557' 'expect' 'text' '--timeout' '30000' '--json' '--' 'Customers'
  assert_success
  run "$TUI_TEST" '--session' 'qa-6f435557' 'key' 'press' '--json' '--' 'q'
  assert_success
  run "$TUI_TEST" '--session' 'qa-6f435557' 'wait' 'exit' '--timeout' '30000' '--json'
  assert_success
  run "$TUI_TEST" '--session' 'qa-6f435557' 'wait' 'exit' '--timeout' '30000' '--json'
  assert_success
  run "$TUI_TEST" '--session' 'qa-6f435557' 'state' '--json'
  assert_output --regexp '"exited":0[,}]'
}
