# social-ops

Organic social posting for a product through a self-hosted [Postiz](https://github.com/gitroomhq/postiz-app):
the agent learns the brand from the product's site and code, plans a month, drafts a week, and a person approves
the week before anything is scheduled.

## What it needs

| Key | What |
|---|---|
| `POSTIZ_URL` | the Postiz instance, e.g. `https://postiz.example.com` |
| `POSTIZ_API_KEY` | the public API key of the Postiz organization (Settings → Public API) |

Keys are read from the project's `.env`, then `social/.env`, then the environment (the later wins). The MCP server
`postiz` of this plugin reads the same two from the session's environment.

## How publishing works

1. `setup-brand` creates `social/` in the project: `brand.md` (voice, topics, rules), `channels.json` (the Postiz
   channel ids this brand may use, nothing else).
2. `plan-month` writes `social/plan/YYYY-MM.md`; the person approves it.
3. `week-drafts` writes `social/drafts/YYYY-Www.json` and a readable `.md` twin. Drafts stay files; nothing is created
   in Postiz.
4. `approve` shows the week, applies the person's edits, then runs
   `python3 scripts/social.py schedule social/drafts/YYYY-Www.json --yes`. The guard hook asks the person once for
   the whole week; the batch then goes to Postiz.
5. `health` checks the channels and the queue.

## The guard

`hooks/guard.py` runs before every Bash command and every tool of the `postiz` MCP server:

- `social.py schedule … --yes` asks the person, and is denied when `SOCIAL_OPS_HEADLESS=1` (scheduled runs);
- a write to the Postiz API by any other command (`curl -X POST $POSTIZ_URL/...`) is denied;
- only the reading tools of the Postiz MCP server pass (channel list, posts list, analytics, media list); every
  other tool is denied.

## Files

- `scripts/social.py` — the command line (`init`, `doctor`, `channels`, `schedule`, `health`).
- `scripts/socialkit/` — workspace, keys, Postiz client, brand boundary, week file, health.
- `tests/` — `python3 -B -m unittest discover -s tests`.
