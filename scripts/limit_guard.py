#!/usr/bin/env python3
"""PreToolUse guard for 5h-window safety. Profile-agnostic — derives the profile
and session from the environment / hook input, so the SAME shared script works
on every profile and arms a relaunch for the CURRENT session (never a hardcoded
one). Two tiers:

  * 5h >= WAIT_AT (85%): block working tool calls (exit 2), funnel the agent into
    WAIT-AND-CONTINUE — run `limits.py --wait five_hour` in the BACKGROUND
    (allowlisted), end the turn; the harness re-invokes THIS chat at the reset.
  * 5h >= ARM_AT (90%): also ARM a one-shot dead-man relaunch (scheduled task at
    reset+3min) that resumes THIS session if it gets killed.
  * 5h <  WAIT_AT: healthy -> DISARM any pending relaunch (it survived), allow.

FAILS OPEN on any error. LIMIT_GUARD_OFF=1 disables; LIMIT_GUARD_WAIT /
LIMIT_GUARD_ARM override thresholds. The agent's own `limits.py` calls and
read-only diagnostics are never blocked.
"""
import json, os, re, subprocess, sys, time, tempfile, pathlib

WAIT_AT = int(os.environ.get("LIMIT_GUARD_WAIT", "85"))
ARM_AT = int(os.environ.get("LIMIT_GUARD_ARM", "90"))
TTL = 60
TMP = pathlib.Path(tempfile.gettempdir())
HERE = pathlib.Path(__file__).resolve().parent
LIMITS = HERE / "limits.py"
DEADMAN_PS = HERE / "deadman_relaunch.ps1"

CONFIG_DIR = os.environ.get("CLAUDE_CONFIG_DIR", "")
PROFILE = (os.path.basename(CONFIG_DIR.rstrip("/\\")).replace(".claude-", "") or "unknown")
TASK = f"claude-{PROFILE}-deadman"
CACHE = TMP / f"limit_guard_{PROFILE}.json"
ARMED_FLAG = TMP / f"{PROFILE}_deadman_armed.flag"


def allow():
    sys.exit(0)


def stdin_json():
    try:
        return json.load(sys.stdin)
    except Exception:
        return {}


# Блокировать надо работу, а не зрение: пока сюда попадали Read/BashOutput, агент
# физически не мог прочитать stdout упавшей фоновой команды («сама ошибка мне не
# видна») и вслепую перезапускал то же самое.
SEEING = {"Read", "BashOutput", "TaskOutput"}


def is_own_limit_call(data):
    cmd = (data.get("tool_input") or {}).get("command") or ""
    # hop-request — самоспасение, которое hop_line() же и подсказал; блокировать его
    # тем же гвардом — замкнутый круг (агент видит подсказку, пробует её выполнить,
    # получает тот же блок на саму curl-команду).
    return (data.get("tool_name") in SEEING
            or "limits.py" in cmd
            or "hop-request" in cmd)


def hop_line():
    """Внутри хаб-таба прыжок на свежий профиль дешевле ожидания: тот же контекст,
    ноль простоя. Агент действует по тому, что видит перед собой, — поэтому hop идёт
    ПЕРВЫМ, а --wait только запасным путём (в SKILL.md это было, в блокировке — нет)."""
    tid = os.environ.get("HUB_TERM_ID")
    if not tid:
        return ""
    curl = ("curl -s -X POST http://127.0.0.1:7788/api/multi/hop-request "
            "-H 'content-type: application/json' "
            '-d "{\\"term_id\\":\\"%s\\"}"' % tid)
    return ("FIRST, hop to a fresher subscription (you are in a claude-hub tab) -> "
            f'{curl}  --  {{"hopped":true}} means you are already being moved: end '
            'your turn now, nothing else. Only if it answers {"parked":true} (no '
            "fresher profile) fall through to: ")


def check():
    try:
        c = json.loads(CACHE.read_text())
        if time.time() - c["ts"] < TTL:
            return c["pct"], c.get("rmin")
    except Exception:
        pass
    try:
        out = subprocess.run([sys.executable, str(LIMITS)],
                             capture_output=True, text=True, timeout=20).stdout
        m = re.search(r"5h=(\d+)%\s+reset_in=(\d+)h(\d+)m", out)
        if m:
            pct, rmin = int(m.group(1)), int(m.group(2)) * 60 + int(m.group(3))
        else:
            m2 = re.search(r"5h=(\d+)%", out)
            if not m2:
                return None, None
            pct, rmin = int(m2.group(1)), None
        try:
            CACHE.write_text(json.dumps({"ts": time.time(), "pct": pct, "rmin": rmin}))
        except Exception:
            pass
        return pct, rmin
    except Exception:
        return None, None


def ps(cmd):
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                       capture_output=True, text=True, timeout=30)
    except Exception:
        pass


def arm(rmin, sid):
    if ARMED_FLAG.exists() or not sid or not CONFIG_DIR:
        return
    mins = (rmin if rmin is not None else 300) + 3
    inner = (f'-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{DEADMAN_PS}" '
             f'-Config "{CONFIG_DIR}" -Sid "{sid}" -Task "{TASK}" -Flag "{ARMED_FLAG}"')
    ps(
        f"$a=New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '{inner}';"
        f"$t=New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes({mins});"
        "$p=New-ScheduledTaskPrincipal -UserId \"$env:USERNAME\" -LogonType Interactive -RunLevel Limited;"
        "$s=New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 4);"
        f"Register-ScheduledTask -TaskName '{TASK}' -Action $a -Trigger $t -Principal $p -Settings $s -Force | Out-Null"
    )
    try:
        ARMED_FLAG.write_text(str(time.time()))
    except Exception:
        pass


def disarm():
    if not ARMED_FLAG.exists():
        return
    ps(f"Unregister-ScheduledTask -TaskName '{TASK}' -Confirm:$false -ErrorAction SilentlyContinue")
    try:
        ARMED_FLAG.unlink()
    except Exception:
        pass


def main():
    data = stdin_json()
    # per-chat override: hub's 🛡️ button writes 'on'/'off' into this file per session_id —
    # takes effect on the VERY NEXT hook call (this script is a fresh process every time, no
    # restart/hop needed). An explicit 'on' HAS TO beat LIMIT_GUARD_OFF: that env var is fixed
    # at process spawn (inherited from whatever the OS-level var was back then) and can be
    # silently stale for a long-lived session — a session spawned while it was set stays
    # blind for its whole life unless something can override it without a restart. Untouched
    # (no file) falls back to the env var, same as always.
    sid = data.get("session_id")
    state_file = TMP / f"limit_guard_state_{sid}.txt" if sid else None
    state = None
    if state_file:
        try:
            state = state_file.read_text().strip()
        except Exception:
            pass
    if state == "off" or (state != "on" and os.environ.get("LIMIT_GUARD_OFF")):
        allow()
    pct, rmin = check()
    if pct is None:
        allow()
    if pct < WAIT_AT:
        disarm()
        allow()
    if pct >= ARM_AT:
        arm(rmin, data.get("session_id"))
    if is_own_limit_call(data):
        allow()
    print(
        f"⏸ limit-guard [{PROFILE}]: 5h at {pct}%. Do NOT stop dead and do NOT push "
        f"more work. {hop_line()}"
        "Enter WAIT-AND-CONTINUE: run this in the BACKGROUND (allowlisted) "
        f'-> python "{LIMITS}" --wait five_hour  then end your turn with a one-line '
        "note. You'll be re-invoked in THIS SAME chat when the window resets. "
        f"{'(Dead-man relaunch armed as backup.) ' if pct >= ARM_AT else ''}"
        "(Override: LIMIT_GUARD_OFF=1.)",
        file=sys.stderr,
    )
    sys.exit(2)


try:
    main()
except SystemExit:
    raise
except Exception:
    allow()  # хук стоит на всех профилях: любая внутренняя поломка = разрешить
