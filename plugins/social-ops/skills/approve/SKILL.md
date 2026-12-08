---
name: approve
description: Use when the person reviews the drafted social posts of a brand and wants them scheduled - "show me the drafts", "approve the posts", "schedule the posts of this week", "change the second post and publish the rest", "покажи черновики", "одобряю посты". Shows the week, applies the person's edits, marks refused posts, then schedules the batch in Postiz behind the guard's question.
---

# Approve a week

`SOCIAL` means `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/social.py"`. Only a person approves: this skill is never
run in a scheduled run (the guard denies scheduling there).

1. Show `social/drafts/YYYY-Www.md` (pictures as files the person can open). Ask what to change.
2. Apply each change to the JSON and to the `.md` alike. A post the person does not want gets
   `"status": "rejected"`; it stays in the file and is never sent.
3. Run the dry run `SOCIAL schedule social/drafts/YYYY-Www.json` and fix every refusal with the person.
4. Run `SOCIAL schedule social/drafts/YYYY-Www.json --yes`. The guard hook asks the person once for the whole
   week; on a yes the batch goes to Postiz. Run it as one plain command, so the question names the file.
5. Report: scheduled, already scheduled, refused (with the reason). Each scheduled post now has `status:
   scheduled` and a `postizId`; running step 4 again sends nothing twice. Commit the week file.

A post that must change after it is scheduled is changed in Postiz itself (the dashboard), by the person.
