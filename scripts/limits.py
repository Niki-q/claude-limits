#!/usr/bin/env python
"""Claude subscription limits — self-contained /api/oauth/usage client.

Reads OAuth creds from $CLAUDE_CONFIG_DIR/.credentials.json, refreshes the
access token only when expired or rejected (never rotates a still-valid token
out from under a live Claude Code session), and prints a one-line status.

Prefers the numbers the hub's usage-poller already wrote to disk, so the guard
on every profile doesn't add its own traffic to the usage API.

Usage:
  limits.py                     one-line status, exit 0
  limits.py --json              raw JSON
  limits.py --wait five_hour    block until that window resets, then print
                                fresh status and exit (run via run_in_background)
                                — survives an unreachable API, never exits 1
"""
import json, os, sys, time, tempfile, urllib.request, urllib.error
from datetime import datetime

CFG = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
CRED = os.path.join(CFG, ".credentials.json")
# CLAUDE_CONFIG_DIR — это и есть ~/.claude-<profile>, куда usage-poller хаба
# атомарно пишет свежие цифры (см. lib/usage-poller.js: rateLimitsPath/atomicWrite).
CACHE_FILE = os.path.join(CFG, "abtop-rate-limits.json")
CACHE_TTL = 300  # = TICK_MS поллера; свежее — в сеть не идём вообще
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"  # Claude Code public OAuth client
HDRS = {"anthropic-beta": "oauth-2025-04-20",
        "anthropic-version": "2023-06-01",
        "User-Agent": "claude-cli/2.1.191"}


def _save_creds(data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(CRED))
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, CRED)


def refresh(data):
    """Refresh access token in-place and persist. True on success."""
    rt = (data.get("claudeAiOauth") or {}).get("refreshToken")
    if not rt:
        return False
    body = json.dumps({"grant_type": "refresh_token", "refresh_token": rt,
                       "client_id": CLIENT_ID}).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, method="POST",
        headers={"Content-Type": "application/json", **HDRS})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            resp = json.loads(r.read().decode())
    except Exception:
        return False
    if not resp.get("access_token"):
        return False
    c = data["claudeAiOauth"]
    c["accessToken"] = resp["access_token"]
    if resp.get("refresh_token"):
        c["refreshToken"] = resp["refresh_token"]
    if resp.get("expires_in"):
        c["expiresAt"] = int(time.time() * 1000) + int(resp["expires_in"]) * 1000
    try:
        _save_creds(data)
    except Exception:
        pass  # token still usable this run even if persist failed
    return True


def _usage(tok):
    req = urllib.request.Request(USAGE_URL,
        headers={"Authorization": f"Bearer {tok}", **HDRS})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def _iso(s):
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()) if s else 0


def _win(pct, resets_at, scope=None):
    return {"used_percentage": round(pct or 0), "resets_at": _iso(resets_at), "scope": scope}


def parse(u):
    """Normalize the usage payload to five_hour/seven_day windows.

    The weekly figure is the *binding* weekly limit: the max of the account-wide
    weekly cap and any currently-active per-model ("scoped") weekly cap. Missing
    that scoped cap is what lets a session die despite a low seven_day number.
    Prefers the authoritative `limits` array; falls back to legacy top-level keys.
    """
    lims = u.get("limits")
    if isinstance(lims, list) and lims:
        def worst(group):
            xs = [x for x in lims if x.get("group") == group and x.get("percent") is not None]
            # For weekly, only weigh the account-wide cap + limits active for current
            # usage, so an unused model's stale scoped cap can't falsely throttle us.
            if group == "weekly":
                relevant = [x for x in xs if x.get("kind") == "weekly_all" or x.get("is_active")]
                xs = relevant or xs
            return max(xs, key=lambda x: x.get("percent") or 0) if xs else None
        sess, week = worst("session"), worst("weekly")
        if sess or week:
            sc = ((week or {}).get("scope") or {}).get("model") or {}
            return {
                "updated_at": int(time.time()),
                "five_hour": _win((sess or {}).get("percent"), (sess or {}).get("resets_at")),
                "seven_day": _win((week or {}).get("percent"), (week or {}).get("resets_at"),
                                  sc.get("display_name") if (week or {}).get("kind") != "weekly_all" else None),
            }
    # Legacy fallback: top-level windows, incl. any per-model weekly_* keys.
    weekly = [u.get("seven_day") or {}]
    weekly += [u.get(k) or {} for k in u if k.startswith("seven_day_") and isinstance(u.get(k), dict)]
    week = max(weekly, key=lambda x: x.get("utilization") or 0)
    fh = u.get("five_hour") or {}
    return {
        "updated_at": int(time.time()),
        "five_hour": _win(fh.get("utilization"), fh.get("resets_at")),
        "seven_day": _win(week.get("utilization"), week.get("resets_at")),
    }


def _from_cache(max_age=CACHE_TTL):
    """Цифры с диска в том же формате, что отдаёт parse(), или None.

    Гвард стоит на каждом tool-call каждого профиля, и параллельно по тому же API
    ходит поллер хаба — вместе они выбивают 429 ровно тогда, когда лимит и правда
    близко. Поллер уже держит свежие цифры на диске: берём их и не подливаем.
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
    # Тот же «binding weekly», что и в parse(): худшее из аккаунтного и per-model
    # капа. Иначе с диска придёт низкий 7d, а сессию убьёт скоупнутый лимит модели.
    # ponytail: поллер не пишет is_active для scoped — протухший чужой кап может
    # завысить 7d; чинить, когда это реально помешает (гвард смотрит только на 5h).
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
    """Return (data, err). Disk cache first, then API; token refresh on expiry/401."""
    d = _from_cache(cache_max_age)
    if d:
        return d, None
    try:
        data = json.load(open(CRED))
        c = data["claudeAiOauth"]
    except Exception:
        return None, "no-credentials"

    if c.get("expiresAt", 0) <= time.time() * 1000:
        refresh(data)
        c = data["claudeAiOauth"]
    try:
        u = _usage(c["accessToken"])
    except urllib.error.HTTPError as e:
        if e.code == 401 and refresh(data):
            try:
                u = _usage(data["claudeAiOauth"]["accessToken"])
            except Exception:
                return None, "auth-expired"
        elif e.code == 429:
            return None, "rate-limited-429"
        else:
            return None, f"http-{e.code}"
    except Exception:
        return None, "network-error"

    return parse(u), None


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
    """Дождаться сброса окна. Никогда не выходит с ошибкой (кроме no-credentials).

    Раньше --wait падал на первом же fetch(): на 90% usage API как раз отдаёт 429,
    то есть команда «подожди сброса» умирала ровно там, где нужна (наблюдалось три
    раза подряд). Ждать можно и без API: resets_at стабилен, берём его из кэша на
    диске любой свежести, а не достучались вообще — спим и пробуем снова.
    """
    misses, delay = 0, 300
    while True:
        d, err = fetch()
        if err == "no-credentials":
            print("error: no-credentials"); sys.exit(1)  # ждать нечего, не чинится
        target = (d or _from_cache(None) or {}).get(win, {}).get("resets_at", 0)
        if target and time.time() < target + 5:
            _sleep_until(target + 5)
            continue
        if d:
            # ponytail: цифры могут быть до CACHE_TTL старыми (поллер ещё не успел
            # обновиться после сброса) — агент по SKILL.md всё равно перечекивает.
            print(f"reset done: {line(d)}"); return
        misses += 1
        if misses >= 5:  # ~75 мин глухого API после сброса — будим агента, он перепроверит
            print(f"reset probably done (API unreachable: {err})"); return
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
