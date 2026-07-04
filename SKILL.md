---
name: claude-limits
description: Check Claude subscription rate limits (5-hour and 7-day windows) and budget them during long autonomous work. Use whenever the user mentions limits, quota, usage, rate limits, "сколько лимита", session budget, waiting for reset — AND proactively before/while running any long autonomous or looped task, so the agent throttles itself instead of dying when tokens run out.
---

# Claude Limits

One cheap command answers everything. The script is self-contained: it calls
the usage API directly with the profile's OAuth creds and auto-refreshes an
expired token.

## Check

```bash
python "$CLAUDE_CONFIG_DIR/skills/claude-limits/scripts/limits.py"
```

Output (one line): `5h=37% reset_in=0h21m 7d=27% reset_in=1h41m`

- `5h` — the 5-hour session window; resets fully at `reset_in`.
- `7d` — the weekly window; resets are gradual, treat ≥90% as a hard stop.
- `--json` for raw data, `--wait five_hour|seven_day` to block until reset.
- `error: rate-limited-429` — don't retry in a loop; check again after a few minutes.

## Budgeting long work

Default budget: **50% of the 5h window** unless the user set another number.

1. Check limits before starting heavy work.
2. Re-check after every big chunk of work (roughly every 10–15 minutes of active
   tool use) — one cheap tool call, don't skip it.
3. While `5h < budget` and `7d < 90` — keep working.
4. Over budget → save progress (todo list / progress file), then wait for reset
   (below). Don't burn the remaining margin "finishing one more thing": the
   margin is what keeps the interactive user unblocked.
5. `7d ≥ 90` → waiting for the 5h reset won't help. Report to the user and stop
   instead of looping.

## Waiting for reset without dying

Never busy-wait in the foreground and never end the turn with "I'll continue
later" — the agent just dies. Instead start the wait as a background process;
when it exits, you are re-invoked automatically with zero tokens spent while
sleeping:

```bash
# Bash tool with run_in_background: true
python "$CLAUDE_CONFIG_DIR/skills/claude-limits/scripts/limits.py" --wait five_hour
```

On wake-up: re-run the plain check first. If the window really reset — resume
from your saved progress. If not (the harness may kill long background
processes early), just start `--wait` again; this loop is self-healing.

If you are inside a /loop with ScheduleWakeup available, prefer scheduling the
wake-up at `resets_at` instead of a background sleep.
