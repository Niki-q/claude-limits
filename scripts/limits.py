#!/usr/bin/env python
"""Claude subscription limits — reads the abtop poller's cache, never the API itself.

Every session that fell back to /api/oauth/usage on its own (fanned out across
4 profiles and concurrent hub tabs) is what triggered a 429 storm on 2026-09-14 —
worse, the poller daemon turned out to not even be running, so EVERY session was
falling back constantly. Only the poller daemon (D:\\_dev\\personal\\abtop-mod\\
abtop-usage-poller.py, single-instance lock on 127.0.0.1:47615) is allowed to call
the usage API. This script only reads what it already wrote to
$CLAUDE_CONFIG_DIR/abtop-rate-limits.json, and pokes the daemon awake if it's dead
— it never calls the usage API directly.

Usage:
  limits.py                     one-line status, exit 0
  limits.py --json              raw JSON
  limits.py --wait five_hour    block until that window resets, then print
                                fresh status and exit (run via run_in_background)
"""
import json, os, random, shutil, socket, subprocess, sys, time

CFG = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
CACHE_FILE = os.path.join(CFG, "abtop-rate-limits.json")
CACHE_TTL = 300  # = poller tick; fresher than this, we never touch the poller either

POLLER_SCRIPT = r"D:\_dev\personal\abtop-mod\abtop-usage-poller.py"
POLLER_LOCK_PORT = 47615


def _poller_alive():
    try:
        with socket.create_connection(("127.0.0.1", POLLER_LOCK_PORT), timeout=1):
            return True
    except OSError:
        return False


def _start_poller():
    """Best-effort relaunch of the daemon (no argv -> bind_lock() + serve loop).
    True once the lock port is actually held, False if it couldn't be started."""
    if not os.path.exists(POLLER_SCRIPT):
        return False
    pythonw = shutil.which("pythonw") or os.path.expanduser(
        r"~\AppData\Local\Programs\Python\Python313\pythonw.exe")
    if not os.path.exists(pythonw):
        return False
    try:
        subprocess.Popen([pythonw, POLLER_SCRIPT],
                          creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True)
    except Exception:
        return False
    for _ in range(10):
        time.sleep(1)
        if _poller_alive():
            return True
    return False


def _from_cache(max_age=CACHE_TTL):
    """Цифры с диска в том же формате, что раньше отдавал parse(), или None.

    max_age=None — сгодится любой возраст (путь --wait: нужен только resets_at,
    а он не двигается).
    """
    try:
        j = json.load(open(CACHE_FILE))
        fh, sd = j["five_hour"], j["seven_day"]
    except Exception:
        return None
    if max_age is not None and time.time() - (j.get("fetched_at") or 0) > max_age:
        return None
    # Binding weekly: худшее из аккаунтного и per-model капа. Иначе с диска придёт
    # низкий 7d, а сессию убьёт скоупнутый лимит модели.
    week, scope = sd, None
    for s in j.get("scoped") or []:
        if (s.get("used_percentage") or 0) > (week.get("used_percentage") or 0):
            week, scope = s, s.get("label")
    def w(x, sc=None):
        return {"used_percentage": round(x.get("used_percentage") or 0),
                "resets_at": x.get("resets_at") or 0, "scope": sc}
    return {"updated_at": j.get("fetched_at") or int(time.time()),
            "five_hour": w(fh), "seven_day": w(week, scope)}


def fetch(cache_max_age=CACHE_TTL):
    """Return (data, err). Disk cache only — never calls the usage API itself.

    On a stale/missing cache: if the poller daemon is alive, it just hasn't ticked
    yet (err="poller-stale"); if it's dead, try to relaunch it and say so — this
    script itself must never become a second thing hitting the API.
    """
    d = _from_cache(cache_max_age)
    if d:
        return d, None
    if _poller_alive():
        return None, "poller-stale"
    if _start_poller():
        return None, "poller-was-down-restarted"
    return None, "poller-down-could-not-restart"


def dur(sec):
    sec = max(0, int(sec))
    h, m = divmod(sec // 60, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m"


def line(d):
    now = time.time()
    out = []
    for k, w in (("5h", "five_hour"), ("7d", "seven_day")):
        e = d[w]
        tag = f"({e['scope']})" if e.get("scope") else ""
        out.append(f"{k}={e['used_percentage']}%{tag} reset_in={dur(e['resets_at'] - now)}")
    return " ".join(out)


def _sleep_until(target):
    # Короткими шагами: процесс могут прибить, и следующий запуск должен просто
    # доспать остаток, а не начинать сначала.
    while time.time() < target:
        time.sleep(min(30, max(1, target - time.time())))


def wait(win):
    """Дождаться сброса окна, читая только кэш поллера — никогда не бьёт API сама.

    На пробуждении НЕ бросается проверять сброс немедленно: несколько сессий/
    профилей ждут один и тот же resets_at и просыпаются в одну секунду — синхронный
    fetch(cache_max_age=0) от каждой снова стал бы залпом параллельных запросов.
    Вместо этого ждём, пока поллер сам на своём тике подхватит сброс и обновит файл
    на диске; если кэш всё ещё не свежее target — просто копим misses и продолжаем
    ждать (fetch() сам поднимет поллер, если он вдруг умер), никогда не идём в API
    напрямую.
    """
    misses, delay, just_woke = 0, 300, False
    while True:
        if just_woke:
            just_woke = False
            d = None
            for _ in range(8):  # ~ один тик поллера (300с) + запас, вразнобой
                time.sleep(random.uniform(20, 50))
                try:
                    j = json.load(open(CACHE_FILE))
                    if (j.get("fetched_at") or 0) >= target:
                        d = _from_cache(None)
                        break
                except Exception:
                    pass
            if not d:
                d, err = fetch(cache_max_age=0)
                if err == "poller-down-could-not-restart":
                    print(f"error: {err} — poller not running and could not be "
                          "restarted. Check D:\\_dev\\personal\\abtop-mod manually.")
                    sys.exit(1)
            if d:
                print(f"reset done: {line(d)}"); return
            misses += 1
            if misses >= 5:
                print("reset probably done (poller cache never confirmed it)"); return
            time.sleep(delay)
            delay = min(delay * 2, 3600)
            continue
        d, err = fetch()
        if err == "poller-down-could-not-restart":
            print(f"error: {err} — poller not running and could not be restarted. "
                  "Check D:\\_dev\\personal\\abtop-mod manually.")
            sys.exit(1)
        target = (d or _from_cache(None) or {}).get(win, {}).get("resets_at", 0)
        if target and time.time() < target + 5:
            _sleep_until(target + 5)
            just_woke = True
            continue
        if d:
            print(f"reset done: {line(d)}"); return
        misses += 1
        if misses >= 5:  # poller stayed dark a long time — wake the agent, it'll recheck
            print(f"reset probably done (poller unreachable: {err})"); return
        time.sleep(delay)
        delay = min(delay * 2, 3600)


def main():
    args = sys.argv[1:]
    if "--wait" in args:
        wait(args[args.index("--wait") + 1]); return
    d, err = fetch()
    if not d:
        print(f"error: {err}"); sys.exit(1)
    print(json.dumps(d) if "--json" in args else line(d))


if __name__ == "__main__":
    main()
