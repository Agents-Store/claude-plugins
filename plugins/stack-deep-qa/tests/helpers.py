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


# ---------------------------------------------------------------- a fake yq container for tests that hold real YAML text

def mounted_source(argv) -> Optional[str]:
    """The host path that a `docker run` command mounts at `/in/...` (the document a yq container reads), else None."""
    words = list(argv)
    for index, word in enumerate(words[:-1]):
        if word == "-v" and ":/in/" in words[index + 1]:
            return words[index + 1].split(":/in/", 1)[0]
    return None


def is_yq_run(argv) -> bool:
    return list(argv[:2]) == ["docker", "run"] and mounted_source(argv) is not None


def _yaml_documents(data: bytes) -> list:
    """Every document of `data` as Python values: PyYAML when it is installed, else the plugin's own subset parser
    (block style only). SkipTest when the second cannot read the text, so a test that needs real YAML says so."""
    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml is not None:
        return list(yaml.safe_load_all(data))
    import scope_yaml
    try:
        return [scope_yaml.loads(data.decode("utf-8"))]
    except (ValueError, UnicodeDecodeError):
        raise unittest.SkipTest("PyYAML is not installed and the subset parser cannot read this text")


def yq_from_text(argv, **_kw):
    """What the pinned yq container answers for the document it is given: every YAML document as indented JSON, one after
    another (as yq prints them), exit 1 and an error text when the text is not YAML. Never touches Docker."""
    import json
    source = mounted_source(argv)
    try:
        documents = _yaml_documents(Path(source).read_bytes())
    except unittest.SkipTest:
        raise
    except Exception as exc:                       # a YAML error of any kind: yq exits 1
        return 1, "", "Error: bad file: %s" % type(exc).__name__
    return 0, "".join(json.dumps(doc, indent=2, default=str) + "\n" for doc in documents), ""


# ---------------------------------------------------------------- the project a writer scrubs for

def module_scrub_scope():
    """`(setUpModule, tearDownModule)` for a test module that calls a writer's helper (`findings.normalize`, `pw_results.signature`,
    ...) directly. The writers refuse to scrub without a project (`secrets_scrub.NoProject`); this names an empty one (a folder with
    no scope, so no secret value), which is the honest setting for a test that has no roles."""
    held = {}

    def up():
        import secrets_scrub
        held["tmp"] = tempfile.TemporaryDirectory()
        held["cm"] = secrets_scrub.active(Path(held["tmp"].name))
        held["cm"].__enter__()

    def down():
        held["cm"].__exit__(None, None, None)
        held["tmp"].cleanup()

    return up, down
