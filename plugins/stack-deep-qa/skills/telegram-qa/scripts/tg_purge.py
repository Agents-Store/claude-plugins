"""The evidence policy of the Telegram test layer: message text is purged after the report.

    tg_purge.py purge --run R [--keep EVIDENCE ...] [--dry-run]

What a test account sends and what a bot answers is Telegram text. It stays in the run folder only as long as the run needs it, and after the report it goes (the owner allowed an LLM to read the test bot's
replies under Telegram's content-licensing terms on that one condition: `references/tos.md`). `purge` removes

- `runs/<run>/telegram/user/transcript.jsonl`, every `user/ops/<n>/result.json` and anything left in `user/io/` (the driver's own answer and arguments);
- the message text of every `evidence/telegram/*.json` whose evidence came from a transcript (`source.kind` is `transcript`), unless that file is the evidence of a CONFIRMED finding: its `transcript` and
  `excerpt` are taken out and `purged: true` is set (the file stays, so a finding that points at it still has its evidence file).

`--keep` names evidence files (`evidence/telegram/<name>.json`) that stay whole; with none, the evidence of the run's confirmed findings (`findings.is_confirmed`, read from `findings.jsonl`) stays. The recorded
Bot API calls of the relay (`recorded.jsonl`), the seam, HTTP, rule and Mini App results hold the project's own text, not Telegram's: they are not touched. This is no importer: it deletes and rewrites files
(an importer never does). A removal that fails makes exit 5 and names the file, and the run is not reported purged. Exit codes: 0 purged, 2 usage, 5 a removal failed or the state is bad.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import loads_bounded, write_json_atomic  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
import findings  # noqa: E402
from masking import plain_text  # noqa: E402

SURFACE = "telegram"
EVIDENCE_SCHEMA = "deep-qa/tg-evidence@1"
EVIDENCE_NAME_RE = re.compile(r"evidence/telegram/[A-Za-z0-9._-]+\.json", re.ASCII)
TEXT_KEYS = ("transcript", "excerpt")          # what an evidence file of a transcript holds that is Telegram's text
MAX_EVIDENCE_BYTES = 4 * 1024 * 1024
MAX_FILES = 20000


class PurgeError(Exception):
    """A removal or a rewrite failed: `.failures` names the files (never their content)."""

    def __init__(self, failures: Sequence[str]) -> None:
        super().__init__("; ".join(failures))
        self.failures = list(failures)


def _listing(folder: Path) -> List[Path]:
    """The entries of a real folder (a link or a missing one is empty), at most `MAX_FILES`."""
    try:
        if folder.is_symlink() or not folder.is_dir():
            return []
        return sorted(folder.iterdir())[:MAX_FILES]
    except OSError:
        return []


def _remove(path: Path, failures: List[str], run_dir: Path) -> int:
    """Unlink one regular file that is no link; 1 when it was removed, 0 when it was not there. A link is removed as a link (never followed); anything else is a failure."""
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        return 0
    except OSError:
        failures.append(_rel(path, run_dir))
        return 0
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
        failures.append(_rel(path, run_dir))
        return 0
    try:
        os.unlink(str(path))
    except OSError:
        failures.append(_rel(path, run_dir))
        return 0
    return 1


def _rel(path: Path, run_dir: Path) -> str:
    try:
        return path.relative_to(run_dir).as_posix()
    except ValueError:
        return path.name


def confirmed_evidence(run_dir: Path) -> Set[str]:
    """The evidence files of the confirmed findings of the run (`findings.is_confirmed`): `evidence/telegram/...` names only."""
    kept: Set[str] = set()
    try:
        rows = findings.load(run_dir)
    except (OSError, ValueError, findings.FindingError):
        raise PurgeError(["findings.jsonl cannot be read: the evidence of the confirmed findings cannot be told, nothing is purged"])
    for row in rows:
        if isinstance(row, dict) and findings.is_confirmed(row):
            kept |= {e for e in (row.get("evidence") or []) if isinstance(e, str) and EVIDENCE_NAME_RE.fullmatch(e)}
    return kept


def strip_evidence(path: Path, run_dir: Path) -> int:
    """Take the message text out of one evidence file that came from a transcript: 1 when it was rewritten, 0 when it holds none (another source, already purged, not JSON)."""
    try:
        info = os.lstat(str(path))
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_EVIDENCE_BYTES:
            return 0
        document = loads_bounded(path.read_bytes().decode("utf-8"), 32)
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return 0
    if not isinstance(document, dict) or document.get("schema") != EVIDENCE_SCHEMA:
        return 0
    source = document.get("source")
    if not (isinstance(source, dict) and source.get("kind") == "transcript") or not any(k in document for k in TEXT_KEYS):
        return 0
    for key in TEXT_KEYS:
        document.pop(key, None)
    document["purged"] = True
    write_json_atomic(path, document)
    return 1


def purge_transcripts(run_dir: Path, keep: Set[str]) -> int:
    """Remove the message text of a run (see the module text) except the evidence files named in `keep`; the number of files removed or rewritten. PurgeError when a removal or rewrite fails: the
    rest is still done, so the failures are all named at once."""
    run_dir = Path(run_dir)
    user = run_dir / SURFACE / "user"
    failures: List[str] = []
    count = _remove(user / "transcript.jsonl", failures, run_dir)
    for folder in _listing(user / "ops"):
        count += _remove(folder / "result.json", failures, run_dir)
    for name in ("args.json", "result.json"):
        count += _remove(user / "io" / name, failures, run_dir)
    for path in _listing(user / "io" / "files"):
        count += _remove(path, failures, run_dir)
    for path in _listing(run_dir / "evidence" / SURFACE):
        name = "evidence/telegram/" + path.name
        if name in keep or not path.name.endswith(".json"):
            continue
        try:
            count += strip_evidence(path, run_dir)
        except OSError:
            failures.append(name)
    if failures:
        raise PurgeError(failures)
    return count


def cmd_purge(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    for name in args.keep or []:
        if EVIDENCE_NAME_RE.fullmatch(name) is None:
            raise Stop(2, "--keep names an evidence file of this layer: evidence/telegram/<name>.json")
    try:
        keep = set(args.keep) if args.keep else confirmed_evidence(run_dir)
    except PurgeError as exc:
        raise Stop(5, plain_text(str(exc), 200))
    if args.dry_run:
        sys.stdout.write(json.dumps({"purge": "dry-run", "keep": sorted(keep)}) + "\n")
        return 0
    try:
        count = purge_transcripts(run_dir, keep)
    except PurgeError as exc:
        raise Stop(5, "message text could not be removed from: %s (the run is not purged)" % plain_text(", ".join(exc.failures[:10]), 300))
    sys.stdout.write(json.dumps({"purged": count, "kept": sorted(keep)}) + "\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tg_purge.py", allow_abbrev=False, description="Purge Telegram message text from a run after the report, except confirmed evidence.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("purge", help="remove the transcript, the operation results and the message text of unconfirmed evidence", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--keep", action="append", metavar="EVIDENCE", help="an evidence file that stays whole (default: the evidence of the run's confirmed findings)")
    p.add_argument("--dry-run", action="store_true", help="say which evidence stays and change nothing")
    p.set_defaults(func=cmd_purge)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
