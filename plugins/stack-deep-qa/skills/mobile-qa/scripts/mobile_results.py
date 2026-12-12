"""What a `maestro_cmd.py test` run left behind, turned into `MOB-` finding candidates.

`candidates(folder, *, run_dir)` reads one output folder of `maestro_cmd.py test` (`runs/<run>/mobile/maestro/<n>/`) and returns
`{candidates, skipped, files, over_limit, other}`. A passing flow gives nothing. What it reads, in this order:

- `report.xml`, Maestro's JUnit file: one `testcase` per flow with a `status`. A failed case whose failing step is an assertion is a
  `maestro-assertion` candidate (oracle level 2: the flow said what must be true). A case that failed on anything else (an element that
  was not found, a timeout) is a locator or a wait: the agent may adjust those in the flow, never an assertion, so it is listed under
  `other` and never becomes a candidate.
- `artifacts/**/<flow>/`: `manifest.json` (the index of the flow's files), `commands.json` (the failing step), `logs/crash-report.txt`
  (oracle `crash`) and `logs/anr-report.txt` (oracle `anr`), both level 1: the app broke, whatever the flow asserted.
- `logcat.txt`, the masked capture of `adb logcat -d` that `maestro_cmd.py test` took after the run: a `FATAL EXCEPTION` of the app's own
  process (oracle `logcat-fatal`, level 1). Only a process that started after the capture's first start of the app counts (the clean
  start): a crash that came before it, and the fatal exception of any other process, are not the app's.
- `typed.json`, which `maestro_cmd.py test` wrote from the flows' own text: which flows put a role variable into `inputText`.

A candidate id is `MOB-` and 8 hex digits of the sha256 of `android|screen|oracle|signature`; its evidence is
`evidence/android/<sig16>.json` (the failing step, a masked excerpt of at most 2 KB) and, for a flow that typed no role value, the
screenshot of the failing step under `evidence/android/<sig16>/`. A screenshot cannot be scrubbed by text, so a flow that typed a role
value keeps no image, and neither does a flow `typed.json` does not list (no sidecar means no image). Screens: Maestro names none, so
the screen is the flow's name; a fatal exception from the logcat has the screen `app`.

Everything read is tool output, so untrusted: the XML is read with the standard library only after a `<!DOCTYPE` or `<!ENTITY` was refused,
and is bounded in size, nesting and cases; invalid UTF-8 is read with replacement; a file that is a link or not regular is skipped; every text
passes `secrets_scrub.scrub` (`masking.mask_text` plus the value of every role and target secret). `passed_flows(junit)` is the list of
flow names that passed, for `codify` (a flow's name is its file's stem, `maestro_cmd.check_flow` sees to that). Exit codes: 0 ok, 2 usage, 5
nothing could be read.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import os
import re
import stat
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import confine_out, loads_bounded, paths, write_json_atomic  # noqa: E402
import devstate  # noqa: E402
import findings  # noqa: E402
import secrets_scrub  # noqa: E402

SURFACE = "android"
REPORT_FILE = "report.xml"
LOGCAT_FILE = "logcat.txt"
TYPED_FILE = "typed.json"
TYPED_SCHEMA = "deep-qa/maestro-typed@1"
EVIDENCE_SCHEMA = "deep-qa/android-evidence@1"
LIMITS = {"xml_bytes": 4 * 1024 ** 2, "xml_depth": 12, "xml_elements": 100000, "cases": 5000, "json_bytes": 8 * 1024 ** 2, "json_depth": 32,
          "commands": 20000, "text_bytes": 256 * 1024, "logcat_bytes": 4 * 1024 ** 2, "image_bytes": 5 * 1024 ** 2, "flow_dirs": 500}
MAX_CANDIDATES = 500
MAX_OTHER = 100
MAX_IMAGES = 2
MAX_EVIDENCE_BYTES = 100 * 1024 ** 2              # every image of the run's android evidence, as copies, together
EXCERPT_BYTES = 2048
SIGNATURE_CHARS = 200
TITLE_CHARS = 120
TEXT_CHARS = 300
FATAL_LINES = 40
SEVERITY = {"maestro-assertion": "high", "crash": "high", "anr": "medium", "logcat-fatal": "high"}
LEVEL = {"maestro-assertion": 2, "crash": 1, "anr": 1, "logcat-fatal": 1}
FAILED_STATUSES = ("ERROR", "FAILED", "FAILURE")
PASSED_STATUSES = ("SUCCESS", "PASSED")
PROBLEM_TAGS = ("failure", "error", "skipped")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg")
PURGE_SUFFIXES = IMAGE_SUFFIXES + (".gif", ".webp", ".mp4", ".mov")        # pictures and recordings: none can be scrubbed by text
MAX_DEPTH_DIRS = 4

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_DOCTYPE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)", re.I)
_XML_DECLARATION = re.compile(r"^\s*<\?xml[^>]*\?>")
_NUMBER = re.compile(r"(?<![A-Za-z_\d])\d+(?:\.\d+)?")
_HEX = re.compile(r"\b(?:0x[0-9a-f]+|(?=[0-9a-f]*\d)[0-9a-f]{8,})\b", re.I)
_FILE_NAME = re.compile(r"[^A-Za-z0-9._-]")
_EXCEPTION = re.compile(r"[\w.$]+(?:Exception|Error)\b.*")
_LOGCAT_LINE = re.compile(r"^\d\d-\d\d \d\d:\d\d:\d\d\.\d+\s+(\d+)\s+\d+\s+([VDIWEFS])\s+(.+?)\s*:\s?(.*)$")
_CAMEL_TYPING = re.compile(r"^input(?:Text|Random\w*)(?:Command)?$")


class _Skip(Exception):
    """A file that is not read."""


# ---------------------------------------------------------------- reading files that a tool wrote

def _chain_plain(base: Optional[Path], path: Path) -> None:
    """`_Skip` when a folder between `base` and `path` is a link: a flow's folder that leads out of the run is never read from."""
    if base is None:
        return
    try:
        parts = path.relative_to(base).parts[:-1]
    except ValueError:
        raise _Skip("outside the folder") from None
    here = base
    for part in parts:
        here = here / part
        try:
            if stat.S_ISLNK(os.lstat(str(here)).st_mode):
                raise _Skip("a link on the way")
        except OSError:
            raise _Skip("cannot be read") from None


def _read_plain(path: Path, limit: int, *, truncate: bool = False, base: Optional[Path] = None) -> bytes:
    """The bytes of a regular file that is not a link (and below `base` with no link on the way): at most `limit` of them (`_Skip` for a bigger file, unless
    `truncate` is set: then its first `limit`)."""
    _chain_plain(base, path)
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise _Skip("cannot be opened as a plain file") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (info.st_size > limit and not truncate):
            raise _Skip("not a plain file within the limit")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read(limit)
    finally:
        if fd >= 0:
            os.close(fd)


def _text(path: Path, limit: int, base: Optional[Path] = None) -> str:
    return _read_plain(path, limit, truncate=True, base=base).decode("utf-8", "replace")


def _json(path: Path, base: Optional[Path] = None) -> object:
    try:
        return loads_bounded(_read_plain(path, LIMITS["json_bytes"], base=base).decode("utf-8", "replace"), LIMITS["json_depth"])
    except (ValueError, RecursionError):
        raise _Skip("not JSON within the limits") from None


def _dict(value: object) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> List[Any]:
    return value if isinstance(value, list) else []


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


# ---------------------------------------------------------------- the JUnit file

@dataclass
class Case:
    name: str
    status: str
    message: str
    problem: Optional[str]             # failure, error or skipped: the child that says it

    @property
    def failed(self) -> bool:
        return self.problem in ("failure", "error") or self.status.upper() in FAILED_STATUSES

    @property
    def passed(self) -> bool:
        return not self.failed and self.problem is None and self.status.upper() in PASSED_STATUSES


def read_junit(path: Path) -> Tuple[List[Case], int]:
    """`(cases, cases beyond the limit)` of a JUnit file; `_Skip` for a file that is a link, too big, holds a `<!DOCTYPE` or `<!ENTITY`, nests deeper than
    `LIMITS["xml_depth"]`, holds too many elements or is not XML. The standard library parses it; invalid UTF-8 is replaced."""
    text = _read_plain(path, LIMITS["xml_bytes"]).decode("utf-8", "replace")
    if _DOCTYPE.search(text):
        raise _Skip("a document type declaration is never read")
    parser = ET.XMLPullParser(events=("start", "end"))
    stack: List[Dict[str, Any]] = []
    cases: List[Case] = []
    over = elements = 0
    text = _XML_DECLARATION.sub("", text, count=1)
    try:
        for offset in range(0, len(text) + 1, 1 << 16):                      # a block at a time: a document that breaks a limit is dropped at the block that shows it
            if offset < len(text):
                parser.feed(text[offset:offset + (1 << 16)])
            else:
                parser.close()
            for event, element in parser.read_events():
                tag = element.tag.rsplit("}", 1)[-1] if isinstance(element.tag, str) else ""
                if event == "start":
                    elements += 1
                    if len(stack) >= LIMITS["xml_depth"] or elements > LIMITS["xml_elements"]:
                        raise _Skip("nested too deeply or too many elements")
                    stack.append({"tag": tag, "attrib": dict(element.attrib), "problem": None, "message": ""})
                    continue
                node = stack.pop()
                if tag in PROBLEM_TAGS and stack:
                    stack[-1]["problem"] = stack[-1]["problem"] or tag
                    stack[-1]["message"] = stack[-1]["message"] or (element.get("message") or element.text or "")
                elif tag == "testcase":
                    if len(cases) >= LIMITS["cases"]:
                        over += 1
                    else:
                        attrib = node["attrib"]
                        name = _str(attrib.get("name")) or _str(attrib.get("id")) or _str(attrib.get("classname"))
                        cases.append(Case(name, _str(attrib.get("status")), node["message"], node["problem"]))
                element.clear()
    except ET.ParseError:
        raise _Skip("not XML") from None
    return cases, over


def passed_flows(junit: Path) -> List[str]:
    """The names of the flows that passed, from a JUnit file, sorted. A flow's name is its file's stem (`maestro_cmd.check_flow` requires it), so
    `codify` matches a name with the flows' `spec` basenames. ValueError for a file that cannot be read."""
    try:
        cases, _over = read_junit(Path(junit))
    except _Skip as exc:
        raise ValueError("the JUnit file cannot be read: %s" % exc) from None
    return sorted({case.name for case in cases if case.passed and case.name})


def failed_count(junit: Path) -> int:
    """How many cases of a JUnit file failed; ValueError for a file that cannot be read (`maestro_cmd.py test` counts its results with it)."""
    try:
        cases, _over = read_junit(Path(junit))
    except _Skip as exc:
        raise ValueError("the JUnit file cannot be read: %s" % exc) from None
    return sum(1 for case in cases if case.failed)


# ---------------------------------------------------------------- text, signatures and excerpts

def _clip(text: object, limit: int = TEXT_CHARS) -> str:
    shown = secrets_scrub.scrub_values(_ANSI.sub("", str(text)))
    return secrets_scrub.scrub(re.sub(r"\s+", " ", shown).strip())[:limit]


def signature(text: str) -> str:
    """A stable signature of a failure: the first non-empty line of `text`, without ANSI codes, with numbers and long hex ids written as N, white
    space collapsed, masked and cut to `SIGNATURE_CHARS`."""
    for line in _ANSI.sub("", secrets_scrub.scrub_values(text)).split("\n"):
        if line.strip():
            line = _HEX.sub("N", re.sub(r"\s+", " ", line.strip()))
            return secrets_scrub.scrub(_NUMBER.sub("N", line))[:SIGNATURE_CHARS]
    return "empty"


def _excerpt(text: str) -> str:
    """`text` masked, then cut to `EXCERPT_BYTES` bytes (masking first, so that a cut never leaves half of a secret)."""
    masked = secrets_scrub.scrub(_ANSI.sub("", text.replace("\r\n", "\n")))
    return masked.encode("utf-8")[:EXCERPT_BYTES].decode("utf-8", "ignore")


def _sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- one flow's artifacts

@dataclass
class Step:
    index: int
    command: str
    args: str
    status: str
    message: str


def _commands(folder: Path, base: Path) -> List[Dict[str, Any]]:
    try:
        document = _json(folder / "commands.json", base)
    except _Skip:
        return []
    return [_dict(entry) for entry in _list(document)[:LIMITS["commands"]]]


def _command_name(entry: Dict[str, Any]) -> Tuple[str, Any]:
    command = _dict(entry.get("command"))
    for key in command:
        return key, command[key]
    return "", None


def failing_step(entries: Sequence[Dict[str, Any]]) -> Optional[Step]:
    """The first command of `commands.json` that failed, or None."""
    for position, entry in enumerate(entries):
        meta = _dict(entry.get("metadata"))
        if _str(meta.get("status")).upper() != "FAILED" and not _dict(meta.get("error")):
            continue
        name, args = _command_name(entry)
        index = meta.get("sequenceNumber")
        message = _str(_dict(meta.get("error")).get("message"))
        return Step(index if isinstance(index, int) and not isinstance(index, bool) else position, name,
                    _clip(json.dumps(args, sort_keys=True, separators=(",", ":")), 200), "FAILED", message)
    return None


def typed_a_role_value(entries: Sequence[Dict[str, Any]]) -> bool:
    """Whether `commands.json` shows a typing command with a role variable or a hidden value in it (a second look next to `typed.json`, which is from the
    flow's own text: `commands.json` is scrubbed before it is read, so a value shows as `***`)."""
    for entry in entries:
        name, args = _command_name(entry)
        if _CAMEL_TYPING.match(name) is None:
            continue
        shown = json.dumps(args, sort_keys=True)
        if "MAESTRO_" in shown or secrets_scrub.MASK in shown or secrets_scrub.scrub_values(shown) != shown:
            return True
    return False


def _flow_dirs(base: Path) -> Dict[str, Path]:
    """`{flow name: folder}` for the folders below `base` that hold Maestro's files of one flow, never following a link; with the same name twice
    (two sessions), the one that sorts last."""
    found: Dict[str, Path] = {}
    try:
        if stat.S_ISLNK(os.lstat(str(base)).st_mode):
            return found
    except OSError:
        return found
    stack = [(base, 0)]
    visited = 0
    while stack and visited < LIMITS["flow_dirs"]:
        here, depth = stack.pop()
        try:
            names = sorted(os.listdir(str(here)))
        except OSError:
            continue
        if any(name in ("commands.json", "manifest.json", "logs") for name in names) and depth > 0:
            found[here.name] = here
        if depth < MAX_DEPTH_DIRS:
            for name in reversed(names):
                child = here / name
                try:
                    plain_dir = stat.S_ISDIR(os.lstat(str(child)).st_mode)
                except OSError:
                    continue
                if plain_dir:
                    visited += 1
                    stack.append((child, depth + 1))
    return found


def _screenshots(flow_dir: Path, step: Optional[Step], base: Path) -> List[Path]:
    """The screenshots of a flow's failing step: those the manifest names, else every picture in `screenshots/`. The ones for the failing step come
    first; at most `MAX_IMAGES`. A name that leaves the flow's folder is dropped."""
    names: List[str] = []
    try:
        manifest = _dict(_json(flow_dir / "manifest.json", base))
        names = [n for n in _list(_dict(manifest.get("files")).get("screenshots")) if isinstance(n, str)]
    except _Skip:
        pass
    if not names:
        try:
            _chain_plain(base, flow_dir / "screenshots" / "x")
            names = ["screenshots/" + n for n in sorted(os.listdir(str(flow_dir / "screenshots")))]
        except (OSError, _Skip):
            names = []
    found: List[Path] = []
    for name in names:
        parts = name.replace("\\", "/").split("/")
        if name.startswith("/") or ".." in parts or not name.lower().endswith(IMAGE_SUFFIXES):
            continue
        found.append(flow_dir.joinpath(*parts))
    if step is not None:
        mark = "step-%03d" % step.index
        found.sort(key=lambda p: mark not in p.name)
    return found[:MAX_IMAGES]


# ---------------------------------------------------------------- the collector

class _Collector:
    def __init__(self, run_dir: Path, folder: Path) -> None:
        self.run_dir = run_dir
        self.folder = folder
        self.root = secrets_scrub.root_of(run_dir)
        self.flows = _flow_dirs(folder / "artifacts")
        self.typed = self._typed_flows()
        self.built: Dict[str, dict] = {}
        self.other: List[dict] = []
        self.skipped = 0
        self.files = 0
        self.over = 0
        self.evidence_bytes = _tree_bytes(run_dir / "evidence" / SURFACE)
        dev = self._device()
        self.package = dev.app if dev is not None else None
        self.env = {"device": "%s api %d" % (dev.serial, dev.api)} if dev is not None else {}

    def _device(self) -> Optional["devstate.Device"]:
        if self.root is None:
            return None
        try:
            return devstate.load(self.root, self.run_dir.name)
        except devstate.DeviceStateError:
            return None

    def _typed_flows(self) -> Optional[Dict[str, bool]]:
        """`{flow: typed a role value}` from the sidecar, or None when there is none or it cannot be read (then no image is kept)."""
        try:
            document = _dict(_json(self.folder / TYPED_FILE))
        except _Skip:
            return None
        flows = _dict(document.get("flows"))
        if document.get("schema") != TYPED_SCHEMA or not all(isinstance(v, bool) for v in flows.values()):
            return None
        return {str(k): v for k, v in flows.items()}

    def images_allowed(self, flow: str, entries: Sequence[Dict[str, Any]]) -> bool:
        return self.typed is not None and self.typed.get(flow) is False and not typed_a_role_value(entries)

    # ---- one candidate
    def add(self, oracle: str, flow: str, screen: str, sig: str, *, title: str, expected: str, actual: str, step: Optional[Step], excerpt: str,
            images: Sequence[Path]) -> None:
        identity = "%s|%s|%s|%s" % (SURFACE, screen, oracle, sig)
        key = _sha16(identity)
        cid = "MOB-" + key[:8]
        if cid in self.built:
            return
        if len(self.built) >= MAX_CANDIDATES:
            self.over += 1
            return
        evidence = self._write_evidence(key, cid, oracle, flow, screen, sig, step, excerpt, images)
        steps = ["run flow %s" % flow] if flow else ["run the flows and read the device's logcat"]
        if step is not None:
            steps.append(_clip("step %d: %s %s" % (step.index, step.command, step.args), 200))
        raw: Dict[str, Any] = {"title": title[:TITLE_CHARS], "surface": SURFACE, "kind": "bug", "severity": SEVERITY[oracle], "oracle": oracle,
                               "route": screen, "signature": sig, "oracle_level": LEVEL[oracle], "steps": steps, "evidence": evidence,
                               "reproductions": {"passed": 1, "attempts": 1}, "confidence": "low"}
        if flow and paths.FLOW_RE.fullmatch(flow):
            raw["flow"] = flow
        if self.env:
            raw["env"] = dict(self.env)
        for name, value in (("expected", expected), ("actual", actual)):
            if value:
                raw[name] = value
        try:
            item = findings.normalize(raw)
        except findings.FindingError as exc:
            self.other.append({"flow": flow, "message": _clip("candidate refused: %s" % exc), "step": None})
            return
        item["id"] = cid
        self.built[cid] = item

    def _write_evidence(self, key: str, cid: str, oracle: str, flow: str, screen: str, sig: str, step: Optional[Step], excerpt: str,
                        images: Sequence[Path]) -> List[str]:
        names = ["evidence/%s/%s.json" % (SURFACE, key)]
        copied = self._copy_images(key, images)
        document = {"schema": EVIDENCE_SCHEMA, "id": cid, "oracle": oracle, "flow": flow, "screen": screen, "signature": sig,
                    "step": None if step is None else {"index": step.index, "command": step.command, "args": step.args, "status": step.status,
                                                       "message": _clip(step.message)},
                    "excerpt": _excerpt(excerpt), "images": copied}
        target = self.run_dir / "evidence" / SURFACE / (key + ".json")
        target.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(target, secrets_scrub.scrub_json(document))
        return names + copied

    def _copy_images(self, key: str, images: Sequence[Path]) -> List[str]:
        out: List[str] = []
        taken: Set[str] = set()
        for source in images:
            name = _FILE_NAME.sub("_", source.name)[:100].strip(".") or "image.png"
            while name in taken:
                name = "x" + name
            try:
                _chain_plain(self.folder, source)
                info = os.lstat(str(source))
                if not stat.S_ISREG(info.st_mode) or info.st_size > LIMITS["image_bytes"] or self.evidence_bytes + info.st_size > MAX_EVIDENCE_BYTES \
                        or secrets_scrub.file_holds_value(source):
                    self.skipped += 1
                    continue
                target = self.run_dir / "evidence" / SURFACE / key / name
                target.parent.mkdir(parents=True, exist_ok=True)
                _copy(source, target)
                self.evidence_bytes += info.st_size
            except (OSError, _Skip):
                self.skipped += 1
                continue
            taken.add(name)
            out.append("evidence/%s/%s/%s" % (SURFACE, key, name))
        return out

    # ---- the files
    def read_report(self) -> None:
        try:
            cases, over = read_junit(self.folder / REPORT_FILE)
        except _Skip:
            self.skipped += 1
            return
        self.files += 1
        self.over += over
        for case in cases:
            if case.failed:
                self.failed_case(case)

    def failed_case(self, case: Case) -> None:
        flow_dir = self.flows.get(case.name)
        entries = _commands(flow_dir, self.folder) if flow_dir is not None else []
        step = failing_step(entries)
        message = (step.message if step is not None and step.message else case.message) or "failed"
        is_assertion = (step is not None and step.command.lower().startswith("assert")) or message.lstrip().startswith("Assertion is false")
        if not is_assertion:
            if len(self.other) < MAX_OTHER:
                self.other.append({"flow": _clip(case.name, 100), "message": _clip(message), "step": None if step is None else step.index})
            return
        first = next((line for line in _ANSI.sub("", message).split("\n") if line.strip()), "")
        sig = signature("%s: %s" % (step.command, first) if step is not None and step.command else first)
        images = _screenshots(flow_dir, step, self.folder) if flow_dir is not None and self.images_allowed(case.name, entries) else []
        self.add("maestro-assertion", case.name, case.name, sig, title="maestro-assertion: %s" % sig, expected="the flow's assertion holds",
                 actual=_clip(first), step=step, excerpt=message, images=images)

    def read_flow_logs(self) -> None:
        for name, flow_dir in sorted(self.flows.items()):
            entries = _commands(flow_dir, self.folder)
            step = failing_step(entries)
            for oracle, file in (("crash", "crash-report.txt"), ("anr", "anr-report.txt")):
                try:
                    text = _text(flow_dir / "logs" / file, LIMITS["text_bytes"], self.folder)
                except _Skip:
                    continue
                if not text.strip():
                    continue
                self.files += 1
                lines = [ln for ln in _ANSI.sub("", text).split("\n") if ln.strip()]
                if oracle == "crash":
                    found = next((m.group(0) for ln in lines for m in [_EXCEPTION.search(ln)] if m), lines[0])
                else:
                    found = next((ln for ln in lines if ln.startswith("ANR in")), lines[0])
                sig = signature(found)
                images = _screenshots(flow_dir, step, self.folder) if self.images_allowed(name, entries) else []
                self.add(oracle, name, name, sig, title="%s: %s" % (oracle, sig),
                         expected="the app keeps running" if oracle == "crash" else "the app keeps responding",
                         actual=_clip(found), step=step, excerpt=text, images=images)

    def read_logcat(self) -> None:
        if self.package is None:
            return
        try:
            text = _text(self.folder / LOGCAT_FILE, LIMITS["logcat_bytes"])
        except _Skip:
            return                                       # a second look at the run, not a result: it does not count as a file read
        for block in logcat_fatals(text, self.package):
            sig = signature(block["exception"])
            self.add("logcat-fatal", "", "app", sig, title="logcat-fatal: %s" % sig, expected="the app's process never ends with an uncaught exception",
                     actual=_clip(block["exception"]), step=None, excerpt=block["text"], images=[])


def _tree_bytes(folder: Path) -> int:
    total = 0
    for here, _dirs, files in os.walk(str(folder), followlinks=False):
        for name in files:
            try:
                info = os.lstat(os.path.join(here, name))
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _copy(source: Path, target: Path) -> None:
    fd = os.open(str(source), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle, open(str(target), "wb") as out:
        os.chmod(str(target), 0o600)
        for block in iter(lambda: handle.read(1 << 20), b""):
            out.write(block)


def logcat_fatals(text: str, package: str) -> List[Dict[str, str]]:
    """The uncaught exceptions of the app's own process in a `logcat -v threadtime` capture, as `{exception, text}`. The clean start is the first
    `Start proc <pid>:<package>/` line: a process counts from its own start line on, so a crash before it and every other process are left out."""
    start = re.compile(r"Start proc (\d+):%s/" % re.escape(package))
    pids: Set[str] = set()
    lines: List[Tuple[str, str, str]] = []
    found: List[Dict[str, str]] = []
    for raw in text.split("\n"):
        match = _LOGCAT_LINE.match(raw.rstrip("\r"))
        if match is None:
            continue
        pid, _level, tag, message = match.groups()
        lines.append((pid, tag, message))
    index = 0
    while index < len(lines):
        pid, tag, message = lines[index]
        index += 1
        begun = start.search(message) if tag == "ActivityManager" else None
        if begun:
            pids.add(begun.group(1))
            continue
        if tag != "AndroidRuntime" or pid not in pids or not message.startswith("FATAL EXCEPTION"):
            continue
        block = [message]
        while index < len(lines) and len(block) < FATAL_LINES and lines[index][0] == pid and lines[index][1] == "AndroidRuntime":
            block.append(lines[index][2])
            index += 1
        exception = next((m.group(0) for ln in block[1:] for m in [_EXCEPTION.search(ln)] if m), block[1] if len(block) > 1 else message)
        found.append({"exception": exception, "text": "\n".join(block)})
    return found


def purge_images(folder: Path) -> int:
    """Delete the pictures and recordings (png, jpg, jpeg, gif, webp, mp4, mov) that a run left under `artifacts/` and `debug/` and that may show a typed role value:
    those of a flow `typed.json` lists as typed, and every one when `typed.json` is missing or unreadable (default deny). A picture under `artifacts/` is kept only
    when a folder on its way is named for a flow the sidecar lists as clean; `debug/` has no flow folders, so its pictures are kept only when no flow typed a role value.
    A link is removed, never followed. Returns how many files were deleted."""
    folder = Path(folder)
    try:
        document = _dict(_json(folder / TYPED_FILE, folder))
        flows = _dict(document.get("flows"))
        valid = document.get("schema") == TYPED_SCHEMA and all(isinstance(v, bool) for v in flows.values())
    except _Skip:
        valid, flows = False, {}
    clean = {n for n, v in flows.items() if v is False} if valid else set()
    typed = {n for n, v in flows.items() if v is True} if valid else set()
    deleted = 0
    for sub in ("artifacts", "debug"):
        base = folder / sub
        try:
            if stat.S_ISLNK(os.lstat(str(base)).st_mode):
                continue
        except OSError:
            continue
        for here, _dirs, files in os.walk(str(base), followlinks=False):
            parts = set(Path(here).relative_to(base).parts)
            keep = valid and ((not typed) if sub == "debug" else bool(parts & clean) and not parts & typed)
            for name in files:
                if keep or not name.lower().endswith(PURGE_SUFFIXES):
                    continue
                try:
                    os.unlink(os.path.join(here, name))
                    deleted += 1
                except OSError:
                    pass
    return deleted


def candidates(folder: Path, *, run_dir: Path) -> dict:
    """The candidates of one output folder of `maestro_cmd.py test`: `{candidates, skipped, files, over_limit, other}`. `files` counts the results that were
    read (the report and the app's own reports, not the logcat), `skipped` those that were not (and the images that were not copied), `over_limit` what the limits cut, `other` the failures that are not an
    assertion (a locator or a wait: not candidates)."""
    run_dir, folder = Path(run_dir), Path(folder)
    with secrets_scrub.active(secrets_scrub.root_of(run_dir)):
        collector = _Collector(run_dir, folder)
        collector.read_report()
        collector.read_flow_logs()
        collector.read_logcat()
        built = sorted(collector.built.values(), key=lambda c: (findings.SEVERITIES.index(c["severity"]), c["oracle"], c["signature"]))
        return {"candidates": built, "skipped": collector.skipped, "files": collector.files, "over_limit": collector.over,
                "other": sorted(collector.other, key=lambda o: (o["flow"], o["message"]))}


# ---------------------------------------------------------------- command line

def _need_folder(run_dir: Path, raw: str) -> Path:
    """The folder `--dir` names: a real folder inside `runs/<run>/mobile/maestro/`, links followed."""
    base = os.path.realpath(str(run_dir / "mobile" / "maestro"))
    target = os.path.realpath(os.path.abspath(raw))
    if target == base or not target.startswith(base + os.sep) or not os.path.isdir(target):
        raise ValueError("--dir is a folder of maestro_cmd.py test inside runs/<run>/mobile/maestro/")
    return Path(target)


def _listed_elsewhere(run_dir: Path, out: Path) -> Set[str]:
    """The ids of the other `candidates/mobile-*.json` files: `findings.find_candidate` refuses an id that two files carry."""
    ids: Set[str] = set()
    for other in sorted((run_dir / "candidates").glob("mobile-*.json")):
        if other.name == out.name:
            continue
        try:
            document = _dict(loads_bounded(_read_plain(other, LIMITS["json_bytes"]).decode("utf-8", "replace"), LIMITS["json_depth"]))
        except (_Skip, ValueError):
            continue
        ids |= {c.get("id") for c in _list(document.get("candidates")) if isinstance(c, dict) and isinstance(c.get("id"), str)}
    return ids


def cmd_candidates(args: argparse.Namespace) -> int:
    root = args.root_path
    run_dir = paths.run_dir(root, args.run)
    if not run_dir.is_dir():
        sys.stderr.write("no such run: %s\n" % args.run)
        return 2
    folder = _need_folder(run_dir, args.dir)
    default = "mobile-%s.json" % _FILE_NAME.sub("_", folder.name)
    out = confine_out(run_dir, args.out or str(run_dir / "candidates" / default))
    result = candidates(folder, run_dir=run_dir)
    already = _listed_elsewhere(run_dir, out)
    kept = [c for c in result["candidates"] if c["id"] not in already]
    dropped = len(result["candidates"]) - len(kept)
    result["candidates"] = kept
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(out, result)
    sys.stdout.write(json.dumps({"out": str(out), "candidates": len(kept), "already_listed": dropped, "other": len(result["other"]),
                                 "skipped": result["skipped"], "files": result["files"], "over_limit": result["over_limit"]}) + "\n")
    if result["files"] == 0:
        sys.stderr.write("no result of the run could be read: run maestro_cmd.py test first; a run that left no report is not a pass\n")
        return 5
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mobile_results.py", allow_abbrev=False, description="What a Maestro run left behind, as MOB- finding candidates.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("candidates", help="turn one output folder of maestro_cmd.py test into candidates", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--dir", required=True, metavar="DIR", help="the output folder maestro_cmd.py test printed (runs/<run>/mobile/maestro/<n>)")
    p.add_argument("--out", metavar="FILE", help="default: candidates/mobile-<n>.json in the run folder; any path must lie in the run's candidates/ or verify/")
    p.set_defaults(func=cmd_candidates)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    args.root_path = root
    try:
        paths.check_state_dir(root)
        with secrets_scrub.active(root):
            return int(args.func(args))
    except paths.StateDirError as exc:
        sys.stderr.write("%s\n" % exc)
        return 5
    except ValueError as exc:
        sys.stderr.write("%s\n" % exc)
        return 2
    except OSError as exc:
        sys.stderr.write("cannot read or write state: %s\n" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
