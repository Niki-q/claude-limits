# claude-limits

Claude Code skill: check your Claude subscription rate limits (5-hour / 7-day
windows) and budget them during long autonomous work — the agent throttles
itself and waits for the reset instead of dying mid-task when tokens run out.

Self-contained: a single stdlib-only Python script calls `/api/oauth/usage`
with your profile's OAuth credentials and auto-refreshes an expired token.
No dependencies, no daemon.

## Install

Copy this directory into your Claude config's skills folder:

```
~/.claude/skills/claude-limits/
```

(or `$CLAUDE_CONFIG_DIR/skills/claude-limits/` for a non-default profile).

## Use

Claude picks it up automatically for limit/quota questions and long autonomous
runs. Manual check:

```bash
python ~/.claude/skills/claude-limits/scripts/limits.py
# 5h=49% reset_in=0h13m 7d=28% reset_in=1h33m
```

`--json` for raw data, `--wait five_hour` to block until the window resets
(meant for background execution so the agent wakes up on reset).

See [SKILL.md](SKILL.md) for the budgeting logic the agent follows.
