"""Shared test helpers: paths on sys.path, temp projects, script runner."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, Optional

sys.dont_write_bytecode = True

PLUGIN = Path(__file__).resolve().parents[1]
GUARD = PLUGIN / "skills/qa-guard/scripts"
DEEPQA = PLUGIN / "skills/deep-qa/scripts"
WEBQA = PLUGIN / "skills/web-qa/scripts"
APIQA = PLUGIN / "skills/api-qa/scripts"
SECQA = PLUGIN / "skills/security-qa/scripts"
HOOKS = PLUGIN / "hooks"
REPO = PLUGIN.parents[1]
FIXTURES = PLUGIN / "tests/fixtures"
AGENTS = PLUGIN / "agents"

for _p in (GUARD, DEEPQA, WEBQA, APIQA, SECQA, HOOKS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

# Local test servers must never be reached through a proxy.
os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ["no_proxy"] = "127.0.0.1,localhost"


def make_project(test: unittest.TestCase, files: Dict[str, str]) -> Path:
    """Create a temp project directory holding `files`; removed when the test ends."""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def run_py(script: Path, *args: str, cwd: Path, env: Optional[Dict[str, str]] = None,
           stdin: Optional[str] = None, timeout: float = 60) -> "subprocess.CompletedProcess[str]":
    """Run `python3 -B script args` in `cwd`, capture both streams as text."""
    merged = dict(os.environ)
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, "-B", str(script), *args],
        cwd=str(cwd), env=merged, input=stdin, capture_output=True, text=True, timeout=timeout,
    )


def confirm_scope(root: Path, run_id: str) -> None:
    """Write the human's scope confirmation for `run_id` in-process, bound to the hash `scope show` reports."""
    import confirmations
    import paths
    import qa_guard
    scope = qa_guard.need_scope(Path(root))
    confirmations.confirm(paths.approvals_dir(Path(root)), run_id=run_id, scope_sha256=scope.sha256,
                          answer="yes, this scope is right (test helper)")
