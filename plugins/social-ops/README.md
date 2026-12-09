# social-ops

Organic social posting for a product through a self-hosted [Postiz](https://github.com/gitroomhq/postiz-app):
the agent learns the brand from the product's site and code, plans a month, drafts a week, and a person approves
the week before anything is scheduled.

## What it needs

| Key | What |
|---|---|
| `POSTIZ_URL` | the Postiz instance, e.g. `https://postiz.example.com` |
| `POSTIZ_API_KEY` | the public API key of the Postiz organization (Settings → Public API) |

Both keys must come from the same place: the project's `.env`, `social/.env` or the environment, and the URL must be
https (a project file that sets only the URL cannot send a key kept elsewhere to its host). The MCP server `postiz`
of this plugin reads the same two from the session's environment. A dry run (`schedule` without `--yes`) needs no
keys.

## How publishing works

1. `setup-brand` creates `social/` in the project: `brand.md` (voice, topics, rules), `channels.json` (the Postiz
   channel ids this brand may use, nothing else).
2. `plan-month` writes `social/plan/YYYY-MM.md`; the person approves it.
3. `week-drafts` writes `social/drafts/YYYY-Www.json` and a readable `.md` twin. Drafts stay files; nothing is created
   in Postiz.
4. `approve` shows the dry run (every text, date, channel and picture, and an approval code), applies the person's
   edits, then runs `python3 scripts/social.py schedule social/drafts/YYYY-Www.json --yes --expect <code>`. The guard
   hook asks the person once for the whole week, naming the brand, the number of posts and the code; social.py sends
   only when the week still matches that code. A post whose send had no clear answer is marked `sending` and looked
   up in the Postiz calendar on the next run, never sent twice.
5. `health` checks the channels and the queue.

## The guard and the hard stops

`hooks/guard.py` runs before every Bash command and every tool of the `postiz` MCP server:

- `social.py schedule … --yes` and `social.py channels … --yes` ask the person; the question names the brand, the
  week file, the number of posts and the approval code (or the group) for one plain call and shows the whole command
  otherwise; both are denied when `SOCIAL_OPS_HEADLESS=1` (scheduled runs);
- outside social.py, a command that names the Postiz key or writes to the Postiz API (curl, wget, httpie) is denied,
  and any other command that names Postiz asks with the whole command shown (in auto mode this brings the person
  back); a direct use of the toolkit asks; in a scheduled run all of these are denied;
- only the reading tools of the Postiz MCP server pass (channel list, posts list, analytics, media list); every
  other tool is denied, including ones a later Postiz adds.

The guard reads command text, so it is a seatbelt for a session with a person: a script file that reads the key
itself is not seen. The hard stops are in the code and the setup: the Postiz client refuses every write when
`SOCIAL_OPS_HEADLESS` is set; a scheduled run is started without the Postiz key at all (drafting needs none);
`schedule --yes` sends only with the approval code of the texts the person read, and only to channels that sit in
the brand's own group in Postiz itself, whatever `channels.json` says.

## Skills

`setup-brand`, `plan-month`, `week-drafts`, `approve`, `health`, and `examples` for walkthroughs.

## Files

- `scripts/social.py` — the command line (`init`, `doctor`, `channels`, `schedule`, `health`).
- `scripts/socialkit/` — workspace, keys, Postiz client, brand boundary, week file, health.
- `tests/` — `python3 -B -m unittest discover -s tests`.
