"""The week file `social/drafts/YYYY-Www.json` and its batch scheduling.

{"brand": str, "week": "2026-W51", "items": [{"id", "network": "facebook"|"instagram"|"x", "channel", "date": ISO-8601
UTC, "text", "images": [paths relative to social/], "status": "draft"|"rejected"|"sending"|"scheduled", "postizId",
"error"}]}

Drafts live only here until a person approves the week: nothing is created in Postiz before `schedule --yes`, so
there is no draft in Postiz that could publish by itself.

- The person approves what the dry run printed: every text, date, channel and picture, summed up in an approval
  code. The real run sends only when its code still matches (`--expect`), so a file changed after the reading is
  refused, not sent.
- Nothing is sent twice. A post is marked `sending` (written to the file) before its request; only a clear answer
  moves it on: a postId → `scheduled`, a 4xx refusal → back to `draft`. Anything else (no answer, 5xx, a proxy's 499,
  a broken answer, the process killed) leaves it `sending`, and the next run looks for it in the Postiz calendar
  instead of sending it again.
- Every channel is checked in channels.json and then in Postiz itself: it must sit in the brand's own group.
"""
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import boundary
from .postiz import HeadlessRefused, PostizError

NETWORKS = {"facebook": 63206, "instagram": 2200, "x": 280}  # this stage's networks and their text limits
NEEDS_IMAGE = {"instagram"}
# X counts a link, with or without https://, as 23 characters, and a character outside these ranges (an emoji, a
# CJK character) as 2 (twitter-text v3). A word that only looks like a domain (Node.js) counts as a link too:
# that can refuse a text X would take, never send one X refuses.
X_LINK = 23
X_LINK_RE = re.compile(r"https?://\S+|(?<![\w@.-])(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?:/\S*)?")
X_SINGLE = ((0x0000, 0x10FF), (0x2000, 0x200D), (0x2010, 0x201F), (0x2032, 0x2037))
MIN_LEAD = timedelta(minutes=10)
MAX_LEAD = timedelta(days=30)  # Facebook refuses a scheduled post further out
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


DONE = ("scheduled", "rejected")
CLEAN_REFUSALS = range(400, 500)
UNCLEAR_4XX = {408, 499}  # a timeout and a proxy's "client closed": the request may have been carried out


class NotApproved(Exception):
    """The real run without the approval code of the dry run the person read, or with a stale one."""


class NotInDrafts(Exception):
    """A week file outside a workspace's drafts/ folder."""


@dataclass
class ScheduleResult:
    scheduled: int = 0
    skipped: int = 0
    rejected: list = field(default_factory=list)  # (item id, reason)
    planned: list = field(default_factory=list)   # (item id, network, date, images, text) scheduled or would be
    code: str = ""


def workspace_of(path: Path) -> Path:
    """social/drafts/<week>.json → social/. A week file belongs to the workspace it sits in."""
    path = Path(path)
    if path.parent.name != "drafts":
        raise NotInDrafts(f"{path} is not in a workspace's drafts/ folder")
    return path.parent.parent


def approval_code(path: Path) -> str:
    """12 hex characters over everything the real run would send: per pending post its id, network, channel, date,
    text and the bytes of its pictures, and the week's brand."""
    path = Path(path)
    return code_of(json.loads(path.read_text()), path.parent.parent)


def code_of(data: dict, ws: Path, digests: dict = None) -> str:
    """The approval code of week data already read. `digests`, when given, receives {picture: sha256} of the bytes
    hashed, so the real run uploads only those bytes."""
    digests = {} if digests is None else digests
    digest = hashlib.sha256(json.dumps(data.get("brand"), ensure_ascii=False).encode() + b"\n")
    for item in data.get("items", []):
        if item.get("status", "draft") in DONE:
            continue
        pictures = []
        for img in item.get("images") or []:
            full, _ = picture_path(ws, img)
            digests[img] = hashlib.sha256(full.read_bytes()).hexdigest() if full else None
            pictures.append([img, digests[img]])
        fields = [item.get(k) for k in ("id", "network", "channel", "date")] + [item.get("text") or "", pictures]
        digest.update(json.dumps(fields, ensure_ascii=False, sort_keys=True).encode() + b"\n")
    return digest.hexdigest()[:12]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_date(value: str) -> datetime:
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("date has no time zone")
    return dt.astimezone(timezone.utc)


def picture_path(ws: Path, img: str):
    """(resolved path, None) for a picture inside social/media/, else (None, reason). Only files there are ever
    uploaded: a path in a week file must not send anything else from the machine to Postiz."""
    if not isinstance(img, str) or not img or Path(img).is_absolute():
        return None, f"picture {img!r} must be a path inside social/media/"
    if (Path(ws) / "media").is_symlink():
        return None, "social/media is a link to another folder; pictures must sit in social/media itself"
    media = Path(ws).resolve() / "media"
    full = (Path(ws) / img).resolve()
    if not full.is_relative_to(media):
        return None, f"picture {img} is outside social/media/"
    if full.suffix.lower() not in IMAGE_SUFFIXES:
        return None, f"picture {img} is not a png, jpg, gif or webp file"
    if not full.is_file():
        return None, f"picture {img} not found"
    return full, None


def text_length(network: str, text: str) -> int:
    """The length the network counts; X weighs links and wide characters."""
    if network != "x":
        return len(text)

    def chars(part):
        return sum(1 if any(lo <= ord(ch) <= hi for lo, hi in X_SINGLE) else 2 for ch in part)

    total, last = 0, 0
    for match in X_LINK_RE.finditer(text):
        link = match.group().rstrip(".,;:!?)'\"")
        total += chars(text[last:match.start()]) + X_LINK
        last = match.start() + len(link)
    return total + chars(text[last:])


def validate(item: dict, allowed: dict, now: datetime, ws: Path = None) -> list:
    """Reasons this draft cannot be scheduled; empty when it can."""
    reasons = []
    network = item.get("network")
    if network not in NETWORKS:
        reasons.append(f"network {network!r} is not scheduled in this stage ({', '.join(NETWORKS)})")
    channel = item.get("channel")
    identifier = allowed.get(channel, "")
    if network in NETWORKS and identifier and not identifier.startswith(network):
        reasons.append(f"channel {channel} is a {identifier} channel, not {network}")
    try:
        when = parse_date(item.get("date"))
        if when < now + MIN_LEAD:
            reasons.append("date is in the past or less than 10 minutes ahead")
        elif when > now + MAX_LEAD:
            reasons.append("date is more than 30 days ahead")
    except (TypeError, ValueError):
        reasons.append(f"date {item.get('date')!r} is not an ISO-8601 time with a zone")
    text = item.get("text") or ""
    images = item.get("images") or []
    if network in NETWORKS and text_length(network, text) > NETWORKS[network]:
        reasons.append(f"text has {text_length(network, text)} characters as {network} counts them, "
                       f"{network} takes {NETWORKS[network]}")
    if network in NEEDS_IMAGE and not images:
        reasons.append(f"{network} needs a picture")
    if not text and not images:
        reasons.append("empty post")
    if ws is not None:
        for img in images:
            _, problem = picture_path(ws, img)
            if problem:
                reasons.append(problem)
    return reasons


def _write_atomic(path: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".week-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _clean_refusal(err: PostizError) -> bool:
    return isinstance(err.status, int) and err.status in CLEAN_REFUSALS and err.status not in UNCLEAR_4XX


def _find_in_postiz(client, item: dict):
    """The id of the post Postiz holds for this item's channel at its exact time, or None."""
    when = parse_date(item["date"])
    window = [(when - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
              (when + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")]
    for post in client.posts(*window):
        try:
            same_time = parse_date(post.get("publishDate")) == when
        except (TypeError, ValueError):
            continue
        if same_time and (post.get("integration") or {}).get("id") == item["channel"]:
            return post.get("id")
    return None


def schedule_week(path: Path, client, allowed: dict, now: datetime, dry_run: bool, brand: str = None,
                  expect: str = None) -> ScheduleResult:
    path = Path(path)
    ws = path.parent.parent  # social/drafts/<week>.json → social/
    data = json.loads(path.read_text())
    items = data.get("items", [])
    pending = [i for i in items if i.get("status", "draft") not in DONE]

    # The brand boundary first: one foreign channel stops the whole week before any request.
    if brand is not None and data.get("brand") != brand:
        raise boundary.ForeignBrand(data.get("brand"), brand)
    boundary.check([i.get("channel") for i in items], allowed)

    digests = {}
    result = ScheduleResult(code=code_of(data, ws, digests))  # over the very data read above, never a second read
    if not dry_run:
        if not expect or expect != result.code:
            raise NotApproved("the real run needs --expect with the approval code of the dry run the person read; "
                              + ("none was given" if not expect else "the week has changed since that dry run")
                              + ": run the dry run again and show it")
        boundary.check_in_postiz([i.get("channel") for i in pending], client.integrations(),
                                 brand if brand is not None else data.get("brand", ""))

    for item in items:
        status = item.get("status", "draft")
        if status in DONE:
            result.skipped += 1
            continue
        if status == "sending":
            if dry_run:
                result.rejected.append((item["id"], "an earlier send had an unclear outcome; the real run looks for "
                                                    "it in the Postiz calendar first"))
                continue
            post_id = _find_in_postiz(client, item)
            if post_id:
                item.update(status="scheduled", postizId=str(post_id), error=None)
                result.skipped += 1
            else:
                item["error"] = ("an earlier send had an unclear outcome and Postiz shows no post for this channel "
                                 "at this time; check the Postiz calendar, then set status to draft to send it again")
                result.rejected.append((item["id"], item["error"]))
            _write_atomic(path, data)
            continue
        reasons = validate(item, allowed, now, ws)
        if reasons:
            result.rejected.append((item["id"], "; ".join(reasons)))
            if not dry_run:
                item["error"] = "; ".join(reasons)
                _write_atomic(path, data)
            continue
        result.planned.append((item["id"], item["network"], item["date"], list(item.get("images") or []),
                               item.get("text") or ""))
        if dry_run:
            result.scheduled += 1
            continue
        try:  # an upload creates no post: a failure here is clean
            media = []
            for img in item.get("images") or []:
                full = picture_path(ws, img)[0]
                content = full.read_bytes() if full else b""
                if not full or hashlib.sha256(content).hexdigest() != digests.get(img):
                    raise PostizError(0, f"picture {img} changed after the approval; run the dry run again")
                media.append(client.upload(full, content))  # the approved bytes, read once
        except PostizError as err:
            item["error"] = str(err)
            result.rejected.append((item["id"], str(err)))
            _write_atomic(path, data)
            continue
        item.update(status="sending", error=None)
        _write_atomic(path, data)
        try:
            post_id = client.create_post(item["channel"], allowed[item["channel"]], item["date"],
                                         item.get("text") or "", media)
        except PostizError as err:
            if _clean_refusal(err):
                item.update(status="draft", error=str(err))
                result.rejected.append((item["id"], str(err)))
            else:
                item["error"] = f"outcome unclear ({err}); the next run looks for it in the Postiz calendar"
                result.rejected.append((item["id"], item["error"]))
            _write_atomic(path, data)
            continue
        except HeadlessRefused:
            item["status"] = "draft"  # refused before any request
            _write_atomic(path, data)
            raise
        item.update(status="scheduled", postizId=post_id, error=None)
        _write_atomic(path, data)
        result.scheduled += 1
    return result


def describe(result: ScheduleResult, dry_run: bool) -> str:
    head = "DRY RUN — nothing sent. Show the person every text below." if dry_run else "scheduled in Postiz"
    lines = [head]
    for item_id, network, date, images, text in result.planned:
        pictures = f"  pictures: {', '.join(images)}" if images else ""
        lines.append(f"  {'would schedule' if dry_run else 'scheduled'}  {item_id}  {network}  {date}{pictures}")
        if dry_run:
            lines.extend("      | " + line for line in text.splitlines() or [""])
    for item_id, reason in result.rejected:
        lines.append(f"  refused  {item_id}: {reason}")
    lines.append(f"{result.scheduled} {'would be ' if dry_run else ''}scheduled, {result.skipped} already done "
                 f"or rejected by a person, {len(result.rejected)} refused")
    if dry_run:
        lines.append(f"approval code {result.code}: after the person's yes, schedule with --yes --expect {result.code}"
                     " (it fails if the week changes in between)")
    return "\n".join(lines)
