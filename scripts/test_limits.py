#!/usr/bin/env python
"""Тесты скилла claude-limits: python test_limits.py (без фреймворков).

Покрывают ровно те пять багов, из-за которых агент умирал на лимите:
кэш с диска вместо лишнего похода в API, --wait переживающий 429, гвард
пропускающий зрение (Read/BashOutput) и подсказывающий hop в хаб-табе.
Сеть не трогается: _usage/fetch подменяются, у фейкового профиля нет creds.
"""
import contextlib, io, json, os, shutil, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import limits  # noqa: E402

TMP = tempfile.mkdtemp(prefix="claude_limits_test_")
GUARD = os.path.join(HERE, "limit_guard.py")
ok = 0


def check(cond, name):
    global ok
    assert cond, "FAIL: " + name
    ok += 1
    print("ok  " + name)


# ---------------------------------------------------------------- limits.py

def write_disk_cache(age_sec, pct=42, reset_in=600, scoped=None):
    """То, что пишет usage-poller хаба (lib/usage-poller.js)."""
    now = int(time.time())
    j = {"source": "test", "updated_at": now - age_sec, "fetched_at": now - age_sec,
         "five_hour": {"used_percentage": pct, "resets_at": now + reset_in},
         "seven_day": {"used_percentage": 7, "resets_at": now + 86400}}
    if scoped:
        j["scoped"] = scoped
    p = os.path.join(TMP, "abtop-rate-limits.json")
    with open(p, "w") as f:
        json.dump(j, f)
    limits.CACHE_FILE = p


def boom(*a, **k):
    raise AssertionError("API called, but the disk cache was fresh")


def test_fresh_cache_wins():
    write_disk_cache(age_sec=10, pct=42,
                     scoped=[{"label": "Opus", "used_percentage": 88, "resets_at": 1}])
    limits._usage = boom
    d, err = limits.fetch()
    check(err is None and d["five_hour"]["used_percentage"] == 42, "fresh disk cache beats API")
    check(set(d) == {"updated_at", "five_hour", "seven_day"}
          and set(d["five_hour"]) == {"used_percentage", "resets_at", "scope"},
          "--json structure unchanged")
    check(d["seven_day"]["used_percentage"] == 88 and d["seven_day"]["scope"] == "Opus",
          "scoped weekly cap is the binding one")


def test_stale_cache_goes_to_api():
    write_disk_cache(age_sec=9999)
    cred = os.path.join(TMP, ".credentials.json")
    with open(cred, "w") as f:
        json.dump({"claudeAiOauth": {"accessToken": "tok",
                                     "expiresAt": int(time.time() * 1000) + 10 ** 7}}, f)
    limits.CRED = cred
    seen = []
    limits._usage = lambda tok: (seen.append(tok), {
        "five_hour": {"utilization": 77, "resets_at": "2026-07-26T12:00:00Z"},
        "seven_day": {"utilization": 11, "resets_at": "2026-08-01T12:00:00Z"}})[1]
    d, err = limits.fetch()
    check(seen == ["tok"] and d["five_hour"]["used_percentage"] == 77,
          "stale disk cache falls through to API")


def run_wait(win="five_hour"):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        limits.wait(win)
    return buf.getvalue()


def test_wait_survives_429():
    now = time.time()
    done = {"updated_at": int(now),
            "five_hour": {"used_percentage": 3, "resets_at": now - 60, "scope": None},
            "seven_day": {"used_percentage": 7, "resets_at": now + 8600, "scope": None}}
    seq = [(None, "rate-limited-429"), (done, None)]
    limits.fetch = lambda *a, **k: seq.pop(0)
    limits._from_cache = lambda max_age=None: None
    slept, real = [], time.sleep
    time.sleep = slept.append
    try:
        out = run_wait()
    finally:
        time.sleep = real
    check("reset done" in out and slept, "429 on the first fetch does not kill --wait")


def test_wait_uses_cached_reset_without_api():
    target = time.time() + 3600
    now = time.time()
    done = {"updated_at": int(now),
            "five_hour": {"used_percentage": 3, "resets_at": now - 60, "scope": None},
            "seven_day": {"used_percentage": 7, "resets_at": now + 8600, "scope": None}}
    seq = [(None, "rate-limited-429"), (done, None)]
    limits.fetch = lambda *a, **k: seq.pop(0)
    limits._from_cache = lambda max_age=None: {"five_hour": {"resets_at": target}}
    woke = []
    limits._sleep_until = woke.append
    out = run_wait()
    check(woke and abs(woke[0] - (target + 5)) < 1 and "reset done" in out,
          "--wait sleeps to the resets_at cached on disk when the API is down")


def test_wait_gives_up_only_on_no_credentials():
    limits.fetch = lambda *a, **k: (None, "no-credentials")
    limits._from_cache = lambda max_age=None: None
    try:
        run_wait()
        check(False, "no-credentials exits 1")
    except SystemExit as e:
        check(e.code == 1, "no-credentials is the only fatal --wait error")


# ------------------------------------------------------------ limit_guard.py

CFG = os.path.join(TMP, ".claude-testprof")   # без .credentials.json -> limits.py не полезет в сеть
GCACHE = os.path.join(TMP, "limit_guard_testprof.json")


def guard(tool_name="Bash", tool_input=None, hub=None, stdin=None, pct=92):
    env = dict(os.environ)
    for k in ("TMPDIR", "TEMP", "TMP"):
        env[k] = TMP
    env["CLAUDE_CONFIG_DIR"] = CFG
    env["LIMIT_GUARD_WAIT"] = "85"
    env["LIMIT_GUARD_ARM"] = "200"        # чтобы тест не регистрировал scheduled task
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("LIMIT_GUARD_OFF", None)
    env.pop("HUB_TERM_ID", None)
    if hub:
        env["HUB_TERM_ID"] = hub
    if pct is None:
        if os.path.exists(GCACHE):
            os.remove(GCACHE)
    else:
        with open(GCACHE, "w") as f:
            json.dump({"ts": time.time(), "pct": pct, "rmin": 40}, f)
    if stdin is None:
        stdin = json.dumps({"tool_name": tool_name, "session_id": "s1",
                            "tool_input": tool_input or {"command": "npm test"}})
    p = subprocess.run([sys.executable, GUARD], input=stdin, env=env,
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    return p.returncode, (p.stderr or "")


def test_guard_lets_the_agent_see():
    for t in ("Read", "BashOutput", "TaskOutput"):
        rc, _ = guard(tool_name=t, tool_input={"file_path": "x.log"})
        check(rc == 0, f"{t} is not blocked at 92%")
    rc, err = guard(tool_name="Bash")
    check(rc == 2 and "limit-guard" in err, "working Bash call is blocked (exit 2)")
    rc, _ = guard(tool_name="Bash", tool_input={"command": "python limits.py"})
    check(rc == 0, "own limits.py call is not blocked")


def test_guard_hop_hint():
    rc, err = guard(hub="term-7")
    check(rc == 2 and "hop-request" in err and "term-7" in err,
          "hop command shown when HUB_TERM_ID is set")
    check(err.index("hop-request") < err.index("--wait"), "hop comes before --wait")
    rc, err = guard()
    check(rc == 2 and "hop-request" not in err, "no hop hint without HUB_TERM_ID")


def test_guard_fails_open():
    for name, stdin in (("broken json", "{not json"), ("empty stdin", "")):
        rc, err = guard(stdin=stdin)
        check(rc in (0, 2) and "Traceback" not in err, f"{name}: no crash")
    rc, err = guard(pct=None)      # нет кэша, нет creds -> процент неизвестен
    check(rc == 0 and "Traceback" not in err, "unknown usage fails open (allow)")


if __name__ == "__main__":
    try:
        for fn in (test_fresh_cache_wins, test_stale_cache_goes_to_api,
                   test_wait_survives_429, test_wait_uses_cached_reset_without_api,
                   test_wait_gives_up_only_on_no_credentials,
                   test_guard_lets_the_agent_see, test_guard_hop_hint,
                   test_guard_fails_open):
            fn()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{ok} checks passed")
