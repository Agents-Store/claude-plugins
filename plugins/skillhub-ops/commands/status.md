---
description: Read-only report of a project's library skills - config, who the key belongs to, installed versions, available updates, local changes and unlisted library skills
argument-hint: "[--dir PROJECT]"
allowed-tools: ["Bash", "Read", "Skill"]
---

# SkillHub status

Read-only: this command changes nothing and needs no confirmation. Load `${CLAUDE_PLUGIN_ROOT}/skills/skillhub-library/SKILL.md` if the user asks what a line of the report means.

```bash
${CLAUDE_PLUGIN_ROOT}/scripts/skillhub-status.sh $ARGUMENTS
```

The report has four parts: the machine config (no secrets) with the key's expiry day and a WARNING line from 14 days ahead, `agents-store whoami` against the configured registry, each listed skill with the installed version, local changes and, for skills that follow the latest, whether an update exists (a pinned skill shows where it stands against its pin instead), and library skills that are installed but not listed.

Offer the matching next step only when it applies: an update is available - `/skillhub-ops:sync`; local changes - `/skillhub-ops:publish` or `/skillhub-ops:sync --force`; a skill that is not installed - `/skillhub-ops:sync`; a failing `whoami` - `/skillhub-ops:setup`; a key WARNING - a new key from the library administrator (`agents-store auth set <key>`, then the new `keyExpires`).
