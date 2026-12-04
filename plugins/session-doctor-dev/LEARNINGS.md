# LEARNINGS — session-doctor-dev

## 2026-12-01 — refresh: align with Claude Code 2.1.333

**Problem:** (1) The reported effort cap read only a model's own `modelSettings` entry, so a top-level `maxEffortLevel` (any settings file, lowest wins, `max` = no cap) was never shown. (2) The skill told the model to run the audit script itself whenever the data block failed, which would also run it after `disableSkillShellExecution` or a `PreSkillShellCommand` hook had refused the inline command.
**Fix:** `effort_cap()` in doctor_areas.py takes the lowest cap over all settings files; SKILL.md says not to run the command when execution was disabled or blocked.
**Source:** https://code.claude.com/docs/en/settings-reference (maxEffortLevel), https://code.claude.com/docs/en/skills (dynamic context), changelog 2.1.289–2.1.333. Transcript parsers still checked on 2.1.289.
