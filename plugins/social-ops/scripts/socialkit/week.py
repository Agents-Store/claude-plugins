"""The week file `social/drafts/YYYY-Www.json` and its batch scheduling.

{"brand": str, "week": "2026-W51", "items": [{"id", "network": "facebook"|"instagram", "channel", "date": ISO-8601
UTC, "text", "images": [paths relative to social/], "status": "draft"|"rejected"|"scheduled", "postizId", "error"}]}

Drafts live only here until a person approves the week: nothing is created in Postiz before `schedule --yes`, so
there is no draft in Postiz that could publish by itself. A second run schedules nothing twice.
"""
import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import boundary
from .postiz import PostizError

NETWORKS = {"facebook": 63206, "instagram": 2200}  # this stage's networks and their text limits
NEEDS_IMAGE = {"instagram"}
MIN_LEAD = timedelta(minutes=10)
MAX_LEAD = timedelta(days=30)  # Facebook refuses a scheduled post further out
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


@dataclass
class ScheduleResult:
    scheduled: int = 0
    skipped: int = 0
    rejected: list = field(default_factory=list)  # (item id, reason)
    planned: list = field(default_factory=list)   # (item id, network, date, images) scheduled or would be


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


def validate(item: dict, allowed: dict, now: datetime, ws: Path = None) -> list:
    """Reasons this draft cannot be scheduled; empty when it can."""
    reasons = []
    network = item.get("network")
    if network not in NETWORKS:
        reasons.append(f"network {network!r} is not scheduled in this stage (facebook, instagram)")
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
    if network in NETWORKS and len(text) > NETWORKS[network]:
        reasons.append(f"text has {len(text)} characters, {network} takes {NETWORKS[network]}")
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


def schedule_week(path: Path, client, allowed: dict, now: datetime, dry_run: bool) -> ScheduleResult:
    path = Path(path)
    ws = path.parent.parent  # social/drafts/<week>.json → social/
    data = json.loads(path.read_text())
    items = data.get("items", [])

    # The brand boundary first: one foreign channel stops the whole week before any request.
    boundary.check([i.get("channel") for i in items], allowed)

    result = ScheduleResult()
    for item in items:
        status = item.get("status", "draft")
        if status in ("scheduled", "rejected"):
            result.skipped += 1
            continue
        reasons = validate(item, allowed, now, ws)
        if reasons:
            result.rejected.append((item["id"], "; ".join(reasons)))
            if not dry_run:
                item["error"] = "; ".join(reasons)
                _write_atomic(path, data)
            continue
        result.planned.append((item["id"], item["network"], item["date"], list(item.get("images") or [])))
        if dry_run:
            result.scheduled += 1
            continue
        try:
            media = [client.upload(picture_path(ws, img)[0]) for img in item.get("images") or []]
            post_id = client.create_post(item["channel"], allowed[item["channel"]], item["date"],
                                         item.get("text") or "", media)
        except PostizError as err:
            item["error"] = str(err)
            result.rejected.append((item["id"], str(err)))
            _write_atomic(path, data)
            continue
        item.update(status="scheduled", postizId=post_id, error=None)
        _write_atomic(path, data)
        result.scheduled += 1
    return result


def describe(result: ScheduleResult, dry_run: bool) -> str:
    head = "DRY RUN — nothing sent (the approve skill adds --yes)" if dry_run else "scheduled in Postiz"
    lines = [head]
    for item_id, network, date, images in result.planned:
        pictures = f"  pictures: {', '.join(images)}" if images else ""
        lines.append(f"  {'would schedule' if dry_run else 'scheduled'}  {item_id}  {network}  {date}{pictures}")
    for item_id, reason in result.rejected:
        lines.append(f"  refused  {item_id}: {reason}")
    lines.append(f"{result.scheduled} {'would be ' if dry_run else ''}scheduled, {result.skipped} already done "
                 f"or rejected by a person, {len(result.rejected)} refused")
    return "\n".join(lines)
