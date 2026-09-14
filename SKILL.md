---
name: claude-limits
description: Check Claude subscription rate limits (5-hour and 7-day windows) and budget them during long autonomous work. Use whenever the user mentions limits, quota, usage, rate limits, "сколько лимита", session budget, waiting for reset — AND proactively before/while running any long autonomous or looped task, so the agent throttles itself instead of dying when tokens run out.
---

# Claude Limits

One cheap command answers everything. The script never calls the usage API
itself — it only reads what the `abtop-usage-poller` daemon already wrote to
`$CLAUDE_CONFIG_DIR/abtop-rate-limits.json` (that daemon is the only thing
allowed to hit `/api/oauth/usage`; every session doing its own fetch is what
fanned out into a 429 storm on 2026-09-14). If the cache is stale and the
daemon looks dead, it tries to relaunch it — it never falls back to a direct
API call.

## Check

```bash
python "$CLAUDE_CONFIG_DIR/skills/claude-limits/scripts/limits.py"
```

Run this via the **Bash tool**, not PowerShell — PowerShell doesn't expand `$VAR`
(needs `$env:VAR`), so the bare `$CLAUDE_CONFIG_DIR` above resolves to nothing and
python fails with "No such file or directory". If you must use the PowerShell tool:

```powershell
python "$env:CLAUDE_CONFIG_DIR\skills\claude-limits\scripts\limits.py"
```

Output (one line): `5h=37% reset_in=0h21m 7d=27% reset_in=1h41m`

- `5h` — the 5-hour session window; resets fully at `reset_in`.
- `7d` — the weekly window; resets are gradual, treat ≥98% as a hard stop.
- `--json` for raw data, `--wait five_hour|seven_day` to block until reset.
- `error: poller-stale` — the poller daemon is alive but hasn't ticked since the
  cache went stale; check again in a bit, don't loop tightly.
- `error: poller-down-could-not-restart` — the daemon isn't running and couldn't be
  relaunched; tell the user, don't retry in a loop.
  (`--wait` tolerates both: it keeps sleeping on the reset time cached on disk.)

## One account, all agents

Fork-agents and sub-agents burn the **same** 5h window as the parent — the budget is
split between every live agent, not handed out per agent. Three parallel agents on a
50% budget still share one 50%. Count their spend as yours: check limits before
fanning out, and treat a fan-out as one big chunk of work, not free capacity.

## Hard stop — the rule that keeps you alive

**Your budget is a ceiling on current usage, not headroom to spend.** If your
FIRST check already shows `5h ≥ budget` (default 50%), you have **zero** budget
this window. Do NOT "just do a little recon". Do NOT "kick off a few cheap
background jobs first". There is no cheap call — every tool call spends tokens,
and one parallel batch at high usage can jump you to 100% and kill the session
mid-action. That is exactly how agents die.

At `5h ≥ 90%` you are in the red zone: assume the **next batch of calls could be
your last**. The only safe moves, in order:

1. Write a one-line progress note (where you are, what's left).
2. Arrange the reset — schedule the resume at `resets_at`, or start
   `--wait five_hour` in the background (see below).
3. **Stop.** Do not send another working tool call this window.

At `5h ≥ 95%` it's a hard stop — no more tool calls this window, period, even
mid-task. Re-checks lag reality: calls in the turn you're already in have spent
tokens the API hasn't billed back yet. Leave margin — treat **95% as 100%**.

## Budgeting long work

Default budget: **50% of the 5h window** unless the user set another number.

1. Check limits **before** the first heavy action. If already at/over budget,
   go to **Hard stop** above — do not start "warming up".
2. Re-check after every big chunk of work (roughly every 10–15 minutes of active
   tool use) — one cheap tool call, don't skip it.
3. While `5h < budget` and `7d < 98` — keep working.
4. Over budget → save progress (todo list / progress file), then wait for reset
   (below). Don't burn the remaining margin "finishing one more thing": the
   margin is what keeps the interactive user unblocked.
5. `7d ≥ 98` → waiting for the 5h reset won't help. Report to the user and stop
   instead of looping.

## Switching model instead of dying (weekly cap)

When the binding weekly is a per-model scoped cap — the check prints it as
`7d=NN%(Model)` — you don't have to stop: switch to a cheaper model and keep going.

1. **Native fallback** (automatic): each profile's `settings.json` has
   `"fallbackModel": ["claude-sonnet-5","claude-haiku-4-5"]`. Claude Code drops to
   these when the primary model is overloaded/unavailable. Covers overload; may not
   fire on a pure quota block — hence the steps below.
2. **Scoped weekly ≥ 95%(Model)** and that Model is the one you're running on →
   don't burn the rest of it. Do the heavy work in a **subagent on a cheaper model**
   (`Agent` tool with `model: sonnet` / `haiku`): the subagent bills the cheaper
   model's quota, not the capped one. Reserve the capped model for light steps.
3. If the whole session should move down, tell the user to run `/model` (you can't
   switch your own session's model from inside a tool call).
4. Only the account-wide `7d` (no model tag) at ≥ 98 is a true hard stop — a scoped
   cap just means "change model", not "quit".

## Waiting for reset without dying

**Inside a claude-hub multi tab (env `HUB_TERM_ID` is set):** ask the hub to hop you to a
fresher subscription before you consider waiting at all — it kills+resumes your session
under a different profile, same context, no idle time:

```bash
curl -s -X POST http://127.0.0.1:7788/api/multi/hop-request \
  -H 'content-type: application/json' -d "{\"term_id\":\"$HUB_TERM_ID\"}"
# {"ok":true,"hopped":true,"profile":"pine"}   → you're already moving, just end this turn
# {"ok":true,"hopped":false,"parked":true}     → no fresher profile either, fall through below
```

The PreToolUse guard puts this same curl first in its block message when `HUB_TERM_ID` is
set — hop first, wait only as a fallback.

If `HUB_TERM_ID` is unset (not a hub tab) or the hop response says `parked`, wait for reset
the normal way:

Never busy-wait in the foreground and never end the turn with "I'll continue
later" — the agent just dies. Instead start the wait as a background process;
when it exits, you are re-invoked automatically with zero tokens spent while
sleeping:

```bash
# Bash tool with run_in_background: true
python "$CLAUDE_CONFIG_DIR/skills/claude-limits/scripts/limits.py" --wait five_hour
```

(same PowerShell caveat as the Check section above — use `$env:CLAUDE_CONFIG_DIR` there.)

`--wait` exits 0 and never dies on a 429 or a network blip — it waits on the reset
time cached on disk. If it printed `error:` and exited instantly, that is a bug,
not a signal to relaunch it in a loop.

On wake-up: re-run the plain check first. If the window really reset — resume
from your saved progress. If not (the harness may kill long background
processes early), just start `--wait` again; this loop is self-healing.

If you are inside a /loop with ScheduleWakeup available, prefer scheduling the
wake-up at `resets_at` instead of a background sleep.
