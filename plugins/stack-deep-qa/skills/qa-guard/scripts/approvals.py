"""Human approvals, one file each in `.deep-qa/approvals/<id>.json`.

An approval is bound to one run, one target, one action class, one flow and one scope hash:
change any of them (or edit `scope.yml`) and the approval no longer applies. It expires after
a TTL, capped at 24 hours when it is granted and again when it is used. Files that are not complete, well-formed approvals are skipped.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

from paths import FLOW_RE, ID_RE, RUN_ID_RE
from scope import CLASSES

DEFAULT_TTL_MINUTES = 120
MAX_TTL_MINUTES = 1440
FUTURE_SKEW_S = 300
APPROVAL_ID_RE = re.compile(r"^apr-[0-9a-f]{8}$", re.ASCII)
_FILE_RE = re.compile(r"^apr-[0-9a-f]{8}\.json$", re.ASCII)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", re.ASCII)
MAX_FILE_BYTES = 65536
FIELDS = ("id", "run_id", "target_id", "action_class", "flow", "answer", "granted_at", "expires_at",
          "scope_sha256")


@dataclass(frozen=True)
class Approval:
    id: str
    run_id: str
    target_id: str
    action_class: str
    flow: str
    answer: str
    granted_at: str
    expires_at: str
    scope_sha256: str

    def to_json(self) -> Dict[str, str]:
        return asdict(self)


def _fmt(epoch: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _epoch(stamp: str) -> int:
    return calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))


def _match(pattern: "re.Pattern[str]", value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _from_obj(obj: object) -> Optional[Approval]:
    """An Approval when `obj` is complete and well-formed, else None."""
    if not isinstance(obj, dict) or any(not isinstance(obj.get(k), str) for k in FIELDS):
        return None
    ok = (_match(APPROVAL_ID_RE, obj["id"]) and _match(RUN_ID_RE, obj["run_id"])
          and _match(ID_RE, obj["target_id"]) and obj["action_class"] in CLASSES
          and _match(FLOW_RE, obj["flow"]) and obj["answer"].strip() != ""
          and _match(TIME_RE, obj["granted_at"]) and _match(TIME_RE, obj["expires_at"])
          and _match(SHA256_RE, obj["scope_sha256"]))
    if not ok:
        return None
    try:
        _epoch(obj["granted_at"])
        _epoch(obj["expires_at"])
    except ValueError:
        return None
    return Approval(**{k: obj[k] for k in FIELDS})


def _load(path: Path) -> Optional[Approval]:
    if not _match(APPROVAL_ID_RE, path.stem) or path.name != path.stem + ".json":
        return None
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            return None
        obj = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    approval = _from_obj(obj)
    return approval if approval is not None and approval.id == path.stem else None


def list_all(approvals_dir: Path) -> List[Approval]:
    """Every well-formed approval, oldest grant first (ties by id). Only files named `apr-<8 hex>.json` are read."""
    try:
        names = sorted(os.listdir(str(approvals_dir)))
    except OSError:
        return []
    found = [a for a in (_load(Path(approvals_dir) / n) for n in names if _FILE_RE.fullmatch(n)) if a]
    return sorted(found, key=lambda a: (a.granted_at, a.id))


def grant(approvals_dir: Path, *, run_id: str, target_id: str, action_class: str, flow: str, answer: str,
          scope_sha256: str, ttl_minutes: int = DEFAULT_TTL_MINUTES,
          clock: Callable[[], float] = time.time) -> Approval:
    """Record a human's yes; ValueError when any bound field is malformed."""
    if not _match(RUN_ID_RE, run_id):
        raise ValueError("invalid run id")
    if not _match(ID_RE, target_id):
        raise ValueError("invalid target id")
    if action_class not in CLASSES:
        raise ValueError("invalid action class")
    if not _match(FLOW_RE, flow):
        raise ValueError("invalid flow")
    if not _match(SHA256_RE, scope_sha256):
        raise ValueError("scope_sha256 must be 64 lowercase hex characters")
    if not isinstance(answer, str) or answer.strip() == "":
        raise ValueError("answer must hold the human's words")
    if not isinstance(ttl_minutes, int) or isinstance(ttl_minutes, bool) or ttl_minutes < 1:
        raise ValueError("ttl_minutes must be a positive integer")
    ttl_minutes = min(ttl_minutes, MAX_TTL_MINUTES)
    now = int(clock())
    directory = Path(approvals_dir)
    if len(json.dumps(Approval("apr-00000000", run_id, target_id, action_class, flow, answer,
                               _fmt(now), _fmt(now + ttl_minutes * 60), scope_sha256).to_json(),
                      sort_keys=True)) > MAX_FILE_BYTES:
        raise ValueError("answer is too long: the approval would not fit in %d bytes" % MAX_FILE_BYTES)
    directory.mkdir(parents=True, exist_ok=True)
    while True:
        candidate = Approval("apr-" + os.urandom(4).hex(), run_id, target_id, action_class, flow, answer,
                             _fmt(now), _fmt(now + ttl_minutes * 60), scope_sha256)
        if _publish(directory, candidate):
            return candidate


def _publish(directory: Path, approval: Approval) -> bool:
    """Write the approval atomically; False (nothing written) when its file name is already taken."""
    fd, tmp_name = tempfile.mkstemp(dir=str(directory), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(approval.to_json(), sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp_name, str(directory / (approval.id + ".json")))  # never replaces an existing file
        except FileExistsError:
            return False
        return True
    finally:
        os.unlink(tmp_name)


def find_valid(approvals_dir: Path, *, run_id: str, target_id: str, action_class: str, flow: str,
               scope_sha256: str, clock: Callable[[], float] = time.time,
               approval_id: Optional[str] = None) -> Optional[Approval]:
    """The first unexpired approval bound to exactly these five values (or only `approval_id`)."""
    if approval_id is not None and not _match(APPROVAL_ID_RE, approval_id):
        return None
    now = clock()
    for a in list_all(approvals_dir):
        if approval_id is not None and a.id != approval_id:
            continue
        if (a.run_id, a.target_id, a.action_class, a.flow, a.scope_sha256) != \
                (run_id, target_id, action_class, flow, scope_sha256):
            continue
        granted, expires = _epoch(a.granted_at), _epoch(a.expires_at)
        if expires - granted > MAX_TTL_MINUTES * 60 or granted > now + FUTURE_SKEW_S:
            continue                        # a hand-edited file: the cap and the clock hold at use, not only at grant
        if now < expires:
            return a
    return None
