"""Health of a brand's posting: stuck posts, failed posts, disconnected channels.

Fields, read in the Postiz code (v2.26.2):
- GET /public/v1/posts?startDate&endDate → {posts: [{id, content, publishDate, releaseURL, releaseId, state, error,
  group, integration: {id, providerIdentifier, name, picture}}]}; state is QUEUE, PUBLISHED, ERROR or DRAFT
  (enum State in schema.prisma); deleted posts and comments are left out by Postiz.
- GET /public/v1/integrations → [{id, name, identifier, picture, disabled, profile, customer}]. The public API of
  v2.26.2 does not return refreshNeeded or inBetweenSteps (the dashboard's "reconnect" flags); they are read when a
  later Postiz returns them. Until then an expired token shows as failed posts (kind "error").
"""
from dataclasses import dataclass
from datetime import timedelta

from .week import parse_date

STUCK_AFTER = timedelta(minutes=20)  # a queued post this late was not picked up by the Postiz workers
LOOK_BACK = timedelta(days=3)
LOOK_AHEAD = timedelta(hours=1)


@dataclass
class Problem:
    kind: str  # "stuck" | "error" | "disconnected"
    detail: str


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def check(client, allowed: dict, now) -> list:
    problems = []
    channels = {c.get("id"): c for c in client.integrations()}
    for cid, identifier in allowed.items():
        row = channels.get(cid)
        if row is None:
            problems.append(Problem("disconnected", f"{identifier} channel {cid} is no longer in Postiz"))
        elif row.get("disabled") or row.get("refreshNeeded") or row.get("inBetweenSteps"):
            problems.append(Problem("disconnected", f"{identifier} channel {row.get('name') or cid} needs to be "
                                                    "connected again (delete it in Postiz and add it anew)"))
    for p in client.posts(_iso(now - LOOK_BACK), _iso(now + LOOK_AHEAD)):
        cid = (p.get("integration") or {}).get("id")
        if cid not in allowed:
            continue
        name = (p.get("integration") or {}).get("name") or cid
        when = p.get("publishDate", "")
        state = p.get("state")
        if state == "ERROR":
            problems.append(Problem("error", f"post {p.get('id')} on {name} at {when} failed: "
                                             f"{str(p.get('error') or 'no message')[:200]}"))
        elif state == "QUEUE":
            try:
                late = now - parse_date(when) > STUCK_AFTER
            except (TypeError, ValueError):
                late = False
            if late:
                problems.append(Problem("stuck", f"post {p.get('id')} on {name} was due at {when} and is still "
                                                 "queued"))
    return problems
