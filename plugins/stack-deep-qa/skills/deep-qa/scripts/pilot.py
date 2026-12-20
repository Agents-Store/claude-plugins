"""The tools of the pilot protocol that read a run and the owner's notes: an audit, calibration data and a comparison with the owner's own baseline.

    pilot.py audit     --run RUN [--dir DIR] [--scope FILE ...]   no action above `observe` on a production target, and a ledger that verifies
    pilot.py calibrate --run RUN [--dir DIR]                       `calibration.json` in the run folder: actions per second, backoffs, stage times, budget
    pilot.py compare   --findings FILE --baseline DIR [--out FILE] new, known and missed items against a folder of Markdown notes

The values for a pilot's local stack are `pilot_env.py`'s: it writes a file, so it is not an importer and has its own script. This one reads what a run or the owner left and sends nothing, and
it starts no process, so it is listed in `tools.IMPORTER_PATHS`; `calibrate` only reads the run and writes its own file in it. To audit a run that lives on a lease, run this script there
(`remote.py exec ... -- python3 <plugin>/skills/deep-qa/scripts/pilot.py audit --run RUN`) and read its JSON: there is no transport in this file.

- `audit` reads `env` from the scope the run confirmed: the sha256 of its last `scope.confirmed` entry before each action must be the hash of the current `.deep-qa/scope.yml` or of a text given by
  `--scope`; otherwise the actions above `observe` are listed as `scope-unavailable`. It prints sequence numbers and reason names, never the ledger's text.
- `calibrate` takes actions per second per target from the `action.start` times (the ledger's clock has whole seconds), the 429 count from `backoff` entries (the agent reports them), `duration_s`
  of each action per stage (a stage is a surface) and the budget from the run state. HTTP requests per second are not in the ledger and are not reported.
- `compare` reads Markdown files (headings and list items only) below the baseline folder and changes nothing there; it writes `compare.json` in a run folder and prints counts and item titles.
  An item matches a finding by the URL path, or by at least two shared lower-case words of four letters or more.

Exit codes: 0 ok; 2 bad input; 5 audit failed, or state that cannot be read or written.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import calendar
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
from common import paths, write_json_atomic  # noqa: E402
import importkit  # noqa: E402
import ledger  # noqa: E402
import scope_yaml  # noqa: E402
import state as state_mod  # noqa: E402

SCHEMA_AUDIT = "deep-qa/pilot-audit@1"
SCHEMA_CALIBRATION = "deep-qa/pilot-calibration@1"
SCHEMA_COMPARE = "deep-qa/pilot-compare@1"
THIRD_PARTY = "(third-party)"          # the key of the actions that name no target
TITLE_CHARS = 100                      # a baseline item is shown as a title of at most this many characters
MAX_SCOPE_BYTES = 262144
MAX_FINDINGS_BYTES = 8 * 1024 ** 2
MAX_NOTE_BYTES = 1048576
MAX_NOTE_FILES = 200
MAX_NOTE_DEPTH = 4
MAX_TOTAL_NOTE_BYTES = 20 * 1024 ** 2
OBSERVE = "observe"
SAFE_ENVS = ("local", "staging")
NO_WRITE_NAMES = frozenset(("ledger.jsonl", "findings.jsonl", "plan.json", "env.json", "flows.json"))


# ---------------------------------------------------------------- shared

def _run_folder(root: Path, run_id: str, folder: Optional[str]) -> Path:
    """The run's folder: `--dir` when given (a pulled run is kept below `.deep-qa/remote`), else the run's own folder of the project. Stop 2 when there is none."""
    if paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise Stop(2, "invalid run id")
    path = Path(os.path.abspath(folder)) if folder else paths.run_dir(root, run_id)
    if not path.is_dir() or path.is_symlink():
        raise Stop(2, "no such run")
    return path


def _emit(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, indent=2) + "\n")


def _read(path: Path, limit: int, what: str, base: Optional[Path] = None) -> bytes:
    try:
        return importkit.read_plain(path, limit, base=base)
    except importkit.Skip:
        raise Stop(2, "%s is not a plain file within %d bytes" % (what, limit)) from None


def _epoch(stamp: object) -> Optional[int]:
    try:
        return calendar.timegm(time.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# ---------------------------------------------------------------- audit

def _scope_envs(text: str) -> Dict[str, str]:
    """`{target id: env}` of a scope's text, read as the scope file's own data (variables unresolved: only the ids and the envs are used)."""
    try:
        data = scope_yaml.loads(text)
    except scope_yaml.YamlSubsetError:
        return {}
    targets = data.get("targets") if isinstance(data, dict) else None
    found: Dict[str, str] = {}
    for entry in targets if isinstance(targets, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            found[entry["id"]] = str(entry.get("env"))
    return found


def audit_run(run_folder: Path, root: Path, extra_scopes: Sequence[str] = ()) -> Dict[str, Any]:
    """The audit of one run folder as a report: sequence numbers and reason names only."""
    ledger_path = run_folder / "ledger.jsonl"
    result = ledger.verify(ledger_path)
    report: Dict[str, Any] = {"schema": SCHEMA_AUDIT, "run": run_folder.name, "clean": False, "checked": 0, "offending": [], "reasons": {},
                              "chain": {"ok": result.ok, "entries": result.entries, "bad_seq": result.bad_seq}}
    if not result.ok:
        return report
    if result.entries == 0:
        report["reasons"] = {"no-ledger": []}
        return report
    entries = ledger.read(ledger_path)
    texts: Dict[str, str] = {}
    sources = [paths.scope_file(root)] + [Path(os.path.abspath(name)) for name in extra_scopes]
    for index, source in enumerate(sources):
        try:
            raw = importkit.read_plain(source, MAX_SCOPE_BYTES)
        except importkit.Skip:
            if index > 0:
                raise Stop(2, "--scope is not a plain file within %d bytes" % MAX_SCOPE_BYTES) from None
            continue
        texts.setdefault(hashlib.sha256(raw).hexdigest(), raw.decode("utf-8", "replace"))
    envs: Dict[str, Dict[str, str]] = {}
    confirmed: Optional[str] = None
    reasons: Dict[str, List[int]] = {}
    checked = 0

    def flag(reason: str, seq: int) -> None:
        reasons.setdefault(reason, []).append(seq)

    for entry in entries:
        seq = entry.get("seq")
        if entry.get("event") == "scope.confirmed":
            confirmed = entry.get("scope_sha256") if isinstance(entry.get("scope_sha256"), str) else None
            continue
        if entry.get("event") != "action.start" or entry.get("class") == OBSERVE or not _is_int(seq):
            continue
        checked += 1
        target = entry.get("target_id")
        if not isinstance(target, str) or not target:
            flag("no-target", seq)
        elif confirmed is None:
            flag("no-confirmation", seq)
        elif confirmed not in texts:
            flag("scope-unavailable", seq)
        else:
            if confirmed not in envs:
                envs[confirmed] = _scope_envs(texts[confirmed])
            env = envs[confirmed].get(target)
            if env is None:
                flag("unknown-target", seq)
            elif env not in SAFE_ENVS:
                flag("production-target", seq)
    offending = sorted({seq for found in reasons.values() for seq in found})
    report.update(clean=not offending, checked=checked, offending=offending, reasons=reasons)
    return report


def cmd_audit(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    report = audit_run(_run_folder(root, args.run, args.dir), root, args.scope or [])
    _emit(report)
    return 0 if report["clean"] else 5


# ---------------------------------------------------------------- calibrate

def cmd_calibrate(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run = _run_folder(root, args.run, args.dir)
    ledger_path = run / "ledger.jsonl"
    result = ledger.verify(ledger_path)
    if not result.ok or result.entries == 0:
        raise Stop(5, "the ledger does not verify (%s): nothing to calibrate from" % (result.message if not result.ok else "empty"))
    entries = ledger.read(ledger_path)
    started: Dict[int, Tuple[str, str]] = {}
    per: Dict[str, Dict[str, Any]] = {}

    def slot(target: str) -> Dict[str, Any]:
        return per.setdefault(target, {"stamps": [], "backoffs": 0, "backoff_seconds": 0.0, "stages": {}})

    for entry in entries:
        event, seq = entry.get("event"), entry.get("seq")
        if event == "action.start" and _is_int(seq):
            target = entry.get("target_id") if isinstance(entry.get("target_id"), str) and entry.get("target_id") else THIRD_PARTY
            surface = entry.get("surface") if isinstance(entry.get("surface"), str) else "unknown"
            started[seq] = (target, surface)
            found = slot(target)
            when = _epoch(entry.get("ts"))
            if when is not None:
                found["stamps"].append(when)
            stage = found["stages"].setdefault(surface, {"actions": 0, "ended": 0, "duration_s": 0.0})
            stage["actions"] += 1
        elif event == "action.end" and entry.get("start_seq") in started:
            target, surface = started[entry["start_seq"]]
            stage = slot(target)["stages"][surface]
            stage["ended"] += 1
            seconds = entry.get("duration_s")
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds >= 0:
                stage["duration_s"] += seconds
        elif event == "backoff" and isinstance(entry.get("target_id"), str):
            found = slot(entry["target_id"])
            found["backoffs"] += 1
            seconds = entry.get("seconds")
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds >= 0:
                found["backoff_seconds"] += seconds
    targets: Dict[str, Any] = {}
    for target in sorted(per):
        found = per[target]
        stamps = sorted(found["stamps"])
        actions = sum(stage["actions"] for stage in found["stages"].values())
        window = (stamps[-1] - stamps[0]) if stamps else 0
        counts: Dict[int, int] = {}
        for stamp in stamps:
            counts[stamp] = counts.get(stamp, 0) + 1
        targets[target] = {
            "actions": actions, "first_start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamps[0])) if stamps else None, "window_s": window,
            "actions_per_s": round(actions / max(window, 1), 3), "peak_actions_per_s": max(counts.values(), default=0),
            "backoffs": found["backoffs"], "backoff_seconds": round(found["backoff_seconds"], 3),
            "stages": {name: {"actions": s["actions"], "ended": s["ended"], "duration_s": round(s["duration_s"], 3)} for name, s in sorted(found["stages"].items())}}
    try:
        budget = state_mod.budget(run)
    except (ValueError, state_mod.InputError) as exc:
        raise Stop(5, "the run state cannot be read: %s" % exc) from None
    report = {"schema": SCHEMA_CALIBRATION, "run": run.name, "targets": targets, "budget": budget,
              "notes": "actions per second come from whole-second ledger times; backoffs are the 429s the agent reported; HTTP requests per second are not recorded"}
    write_json_atomic(run / "calibration.json", report)
    _emit(report)
    return 0


# ---------------------------------------------------------------- compare

_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)[ \t#]*$")
_LIST_ITEM = re.compile(r"^[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+(.+?)[ \t]*$")
_URL_PATH = re.compile(r"https?://[^\s)>\]\"'`]+")
_BARE_PATH = re.compile(r"(?:^|(?<=[\s(\[`\"'<]))(/[A-Za-z0-9._~%/-]*[A-Za-z0-9_~%-])")
_WORD = re.compile(r"[^\W\d_]{4,}")


def _norm_path(path: str) -> Optional[str]:
    path = re.split(r"[?#]", path, 1)[0].rstrip("/").lower()
    return path if len(path) > 1 and path.startswith("/") else None


def paths_of(text: str) -> Set[str]:
    """The URL paths in a text: those of the URLs, and bare `/segment/...` words."""
    found: Set[str] = set()
    for url in _URL_PATH.findall(text):
        path = _norm_path(urlsplit(url).path)
        if path:
            found.add(path)
    for match in _BARE_PATH.finditer(_URL_PATH.sub(" ", text)):
        path = _norm_path(match.group(1))
        if path:
            found.add(path)
    return found


def words_of(text: str) -> Set[str]:
    return set(_WORD.findall(text.lower()))


def parse_items(text: str) -> List[Tuple[int, str, str]]:
    """`(line, kind, text)` of every heading and list item of a Markdown text, outside code fences. Nothing else of the text is read."""
    items: List[Tuple[int, str, str]] = []
    fence = False
    for number, line in enumerate(text.splitlines(), 1):
        if re.match(r"^ {0,3}(```|~~~)", line):
            fence = not fence
            continue
        if fence:
            continue
        match = _HEADING.match(line)
        if match:
            items.append((number, "heading", match.group(1)))
            continue
        match = _LIST_ITEM.match(line)
        if match:
            items.append((number, "list", match.group(1)))
    return items


def read_baseline(folder: Path) -> List[Dict[str, Any]]:
    """The items of every `.md` file below `folder` (no link is followed, at most `MAX_NOTE_FILES` files, `MAX_NOTE_BYTES` each): `{file, line, kind, text}`."""
    files: List[Path] = []

    def walk(path: Path, depth: int) -> None:
        try:
            with os.scandir(str(path)) as scan:
                entries = sorted(scan, key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False) and depth < MAX_NOTE_DEPTH:
                walk(Path(entry.path), depth + 1)
            elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".md"):
                files.append(Path(entry.path))

    walk(folder, 0)
    items: List[Dict[str, Any]] = []
    total = 0
    for path in files[:MAX_NOTE_FILES]:
        try:
            raw = importkit.read_plain(path, MAX_NOTE_BYTES, base=folder)
        except importkit.Skip:
            continue
        total += len(raw)
        if total > MAX_TOTAL_NOTE_BYTES:
            break
        shown = path.relative_to(folder).as_posix()
        for number, kind, text in parse_items(raw.decode("utf-8", "replace")):
            items.append({"file": shown, "line": number, "kind": kind, "text": text})
    return items


def _run_of(root: Path, path: Path) -> Optional[Path]:
    """The run folder that `path` lies in: the run folder of the project, or a pulled one below `.deep-qa/remote`; None for any other place."""
    try:
        parts = Path(os.path.realpath(str(path))).relative_to(Path(os.path.realpath(str(paths.state_dir(root))))).parts
    except ValueError:
        return None
    base = Path(os.path.realpath(str(paths.state_dir(root))))
    if len(parts) >= 3 and parts[0] == "runs" and paths.RUN_ID_RE.fullmatch(parts[1]):
        return base.joinpath(*parts[:2])
    if len(parts) >= 5 and parts[0] == "remote" and parts[2] == "runs" and paths.RUN_ID_RE.fullmatch(parts[3]):
        return base.joinpath(*parts[:4])
    return None


def _finding_rows(path: Path) -> List[Tuple[str, Dict[str, Any]]]:
    rows: List[Tuple[str, Dict[str, Any]]] = []
    text = _read(path, MAX_FINDINGS_BYTES, "the findings file").decode("utf-8", "replace")
    for number, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            raise Stop(5, "the findings file does not parse at line %d" % number) from None
        if not isinstance(row, dict):
            raise Stop(5, "the findings file holds no object at line %d" % number)
        label = row["id"] if isinstance(row.get("id"), str) else "line %d" % number
        rows.append((importkit.clip(label, 60), row))
    return rows


def cmd_compare(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    findings_path = Path(os.path.abspath(args.findings))
    run = _run_of(root, findings_path)
    out = Path(os.path.abspath(args.out)) if args.out else (findings_path.parent / "compare.json")
    out_run = _run_of(root, out.parent / "x")
    if run is None and not args.out:
        raise Stop(2, "--findings lies in no run folder: give --out inside one")
    if out_run is None or out.name in NO_WRITE_NAMES or out.is_dir():
        raise Stop(2, "--out must be a file of a run folder (never its ledger, findings or plan)")
    baseline = Path(os.path.abspath(args.baseline))
    if not baseline.is_dir() or baseline.is_symlink():
        raise Stop(2, "--baseline is not a folder")
    rows = _finding_rows(findings_path)
    items = read_baseline(baseline)
    for item in items:
        item["paths"], item["words"] = paths_of(item["text"]), words_of(item["text"])
    new: List[Dict[str, Any]] = []
    known: List[Dict[str, Any]] = []
    matched: Set[int] = set()
    for label, row in rows:
        title = row.get("title") if isinstance(row.get("title"), str) else ""
        route = row.get("route") if isinstance(row.get("route"), str) else ""
        where = row.get("location") if isinstance(row.get("location"), dict) else {}
        uri = where.get("uri") if isinstance(where.get("uri"), str) else ""
        wanted = paths_of(route if route.startswith(("/", "http")) else "") | paths_of(uri)
        if route.startswith("/"):
            normal = _norm_path(route)
            wanted |= {normal} if normal else set()
        words = words_of(title + " " + route)
        hits = [index for index, item in enumerate(items) if (wanted & item["paths"]) or len(words & item["words"]) >= 2]
        shown = {"id": label, "title": importkit.clip(title, TITLE_CHARS)}
        if hits:
            matched.update(hits)
            known.append(dict(shown, items=[{"file": items[i]["file"], "line": items[i]["line"], "title": importkit.clip(items[i]["text"], TITLE_CHARS)} for i in hits]))
        else:
            new.append(shown)
    missed = [{"file": item["file"], "line": item["line"], "kind": item["kind"], "title": importkit.clip(item["text"], TITLE_CHARS)}
              for index, item in enumerate(items) if index not in matched]
    report = {"schema": SCHEMA_COMPARE, "counts": {"new": len(new), "known": len(known), "missed": len(missed)}, "new": new, "known": known, "missed": missed}
    write_json_atomic(out, report)
    _emit(report)
    return 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pilot.py", allow_abbrev=False, description="The tools of the pilot protocol that read a run: an audit, calibration data and a comparison with the owner's baseline.")
    parser.add_argument("--root", help="the pilot project (default: the current directory)")
    sub = parser.add_subparsers(dest="command_name", required=True, metavar="COMMAND")

    def add(name: str, func: Callable[..., int], help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_, allow_abbrev=False)
        p.set_defaults(func=func)
        return p

    p = add("audit", cmd_audit, "no action above observe on a production target, and a ledger that verifies (exit 5 otherwise)")
    p.add_argument("--run", required=True)
    p.add_argument("--dir", metavar="DIR", help="the run folder, when it is a pulled one, below .deep-qa/remote")
    p.add_argument("--scope", action="append", metavar="FILE", help="a saved text of a scope the run confirmed (repeatable)")
    p = add("calibrate", cmd_calibrate, "write calibration.json in the run folder: actions per second, backoffs, stage times, budget")
    p.add_argument("--run", required=True)
    p.add_argument("--dir", metavar="DIR", help="the run folder, when it is a pulled one")
    p = add("compare", cmd_compare, "list new, known and missed items against a folder of Markdown notes")
    p.add_argument("--findings", required=True, metavar="FILE", help="the run's findings.jsonl")
    p.add_argument("--baseline", required=True, metavar="DIR", help="the folder of the owner's own reports and notes (read only)")
    p.add_argument("--out", metavar="FILE", help="default: compare.json beside the findings file; always inside a run folder")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
