# LEARNINGS — session-doctor-dev

## 2026-12-01 — refresh: align with Claude Code 2.1.333

**Problem:** (1) The reported effort cap read only a model's own `modelSettings` entry, so a top-level `maxEffortLevel` (any settings file, lowest wins, `max` = no cap) was never shown. (2) The skill told the model to run the audit script itself whenever the data block failed, which would also run it after `disableSkillShellExecution` or a `PreSkillShellCommand` hook had refused the inline command.
**Fix:** `effort_cap()` in doctor_areas.py takes the lowest cap over all settings files; SKILL.md says not to run the command when execution was disabled or blocked.
**Source:** https://code.claude.com/docs/en/settings-reference (maxEffortLevel), https://code.claude.com/docs/en/skills (dynamic context), changelog 2.1.289–2.1.333. Transcript parsers still checked on 2.1.289.

## 2026-12-14 — refresh: effort attribution and instruction loading for Claude Code 2.1.347

**Problem:** (1) `modelSettings` is keyed by the canonical model ID, not the family name, but per-model caps were looked up by family name only, and per-model levels missed `[1m]`, dated and provider IDs. (2) A top-level `effortLevel` in user settings was treated as ignored for Opus only; Sonnet 5.5, Haiku 5.5, Fable 5.2 and newer ignore it too, while Opus 5 does not. (3) A per-model entry in any file beat a top-level `effortLevel` in a higher-precedence file. (4) The managed `lockedEffortLevel` setting (2.1.340) was not read. (5) With another `CLAUDE_CONFIG_DIR`, `~/.claude/CLAUDE.md` above the start directory was reported as not loaded, although since 2.1.347 it is not meant to load. (6) A `mcp_tool` hook on `Setup` passed as valid, but it is always skipped.
**Fix:** doctor_areas.py: `model_entry()`, `effort_setting()` and `ignores_user_effort()`; the managed lock is named as the effort source and silences EFFORT_ALWAYS_MAX; the home `.claude/CLAUDE.md` is not a candidate under another profile; `Setup` accepts only command hooks. Regression checks added to the plugin's test.
**Source:** https://code.claude.com/docs/en/settings-reference (effortLevel, modelSettings), https://code.claude.com/docs/en/hooks (Setup, SessionStart), https://code.claude.com/docs/en/changelog (2.1.340, 2.1.347). `lockedEffortLevel` is in the changelog only: its value and precedence are read from the release note and the CLI's own field description, and only the top-level managed key is read. Transcript parsers still checked on 2.1.289.
